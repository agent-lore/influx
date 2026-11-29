"""HTTP failure handling in the production filter scorer (issue #325).

The provider intermittently rejects an ordinary batch with HTTP 400
"Invalid prompt: your prompt was flagged ..."; the identical request
succeeds when sent again.  The scorer retries that one rejection inside
the slot's attempt budget, keeps every other 4xx fatal, and logs the
response body of any HTTP failure.
"""

from __future__ import annotations

import json
import logging
from typing import Any
from unittest.mock import patch

import pytest

from influx.config import AppConfig, load_config
from influx.filter import (
    FilterScorerError,
    is_transient_prompt_rejection,
    make_default_batch_scorer,
)
from influx.http_client import FetchResult
from influx.source import Candidate, ScoredCandidate

_FLAGGED_MESSAGE = (
    "Invalid prompt: your prompt was flagged as potentially violating our "
    "usage policy. Please try again with a different prompt: "
    "https://platform.openai.com/docs/guides/reasoning#advice-on-prompting"
)
_FLAGGED_BODY = {
    "error": {
        "message": _FLAGGED_MESSAGE,
        "code": 400,
        "metadata": {"provider_name": "OpenAI"},
    }
}
_MAX_RETRIES = 2
_ATTEMPTS = _MAX_RETRIES + 1


def _response(
    status: int, payload: dict[str, Any], headers: dict[str, str] | None = None
) -> FetchResult:
    return FetchResult(
        body=json.dumps(payload).encode("utf-8"),
        status_code=status,
        content_type="application/json",
        final_url="https://example.test/v1/chat/completions",
        headers=headers or {},
    )


def _error(
    status: int, message: str = "nope", headers: dict[str, str] | None = None
) -> FetchResult:
    return _response(status, {"error": {"message": message}}, headers)


def _scored() -> FetchResult:
    results = {"results": [{"id": "x", "score": 8, "tags": [], "reason": "r"}]}
    return _response(200, {"choices": [{"message": {"content": json.dumps(results)}}]})


def _config(influx_config_env: Any) -> AppConfig:
    config = load_config(check_api_keys=False)
    config.models["filter"] = config.models["filter"].model_copy(
        update={"max_retries": _MAX_RETRIES}
    )
    return config


class _Provider:
    """Stands in for the HTTP layer: replays *responses* and records waits."""

    def __init__(self, responses: list[FetchResult]) -> None:
        self._responses = list(responses)
        self.posts = 0
        self.sleeps: list[float] = []

    def post(self, *_args: Any, **_kwargs: Any) -> FetchResult:
        self.posts += 1
        return self._responses.pop(0)

    async def score(self, config: AppConfig) -> dict[str, ScoredCandidate]:
        scorer = make_default_batch_scorer(config)
        assert scorer is not None
        with (
            patch("influx.filter.guarded_post_json_fetch", side_effect=self.post),
            patch("influx.filter._sleep", side_effect=self.sleeps.append),
        ):
            return await scorer(
                [Candidate("x", "T", "A", "https://e.test")], "ai-robotics", "P"
            )


async def test_flagged_prompt_rejection_is_retried_and_the_batch_scores(
    influx_config_env: Any,
) -> None:
    config = _config(influx_config_env)
    provider = _Provider([_response(400, _FLAGGED_BODY), _scored()])

    scores = await provider.score(config)

    assert scores["x"].score == 8
    assert provider.posts == 2
    assert provider.sleeps == [float(config.resilience.backoff_base_seconds)]


async def test_flagged_prompt_rejection_gives_up_after_the_attempt_budget(
    influx_config_env: Any,
) -> None:
    config = _config(influx_config_env)
    provider = _Provider([_response(400, _FLAGGED_BODY)] * _ATTEMPTS)

    with pytest.raises(FilterScorerError, match=f"after {_ATTEMPTS} attempts"):
        await provider.score(config)

    assert provider.posts == _ATTEMPTS


async def test_other_4xx_is_not_retried(influx_config_env: Any) -> None:
    config = _config(influx_config_env)
    provider = _Provider([_error(400, "Unsupported parameter: 'temperature'")])

    with pytest.raises(FilterScorerError, match="filter slot HTTP 400"):
        await provider.score(config)

    assert provider.posts == 1
    assert provider.sleeps == []


async def test_rate_limit_and_server_errors_are_still_retried(
    influx_config_env: Any,
) -> None:
    config = _config(influx_config_env)
    provider = _Provider([_error(429), _error(503), _scored()])

    scores = await provider.score(config)

    assert scores["x"].score == 8
    assert provider.posts == 3
    assert len(provider.sleeps) == 2


async def test_rate_limit_retry_waits_for_retry_after(
    influx_config_env: Any,
) -> None:
    config = _config(influx_config_env)
    provider = _Provider([_error(429, headers={"Retry-After": "7"}), _scored()])

    await provider.score(config)

    assert provider.sleeps == [7.0]


async def test_fatal_http_failure_logs_the_response_body(
    influx_config_env: Any, caplog: pytest.LogCaptureFixture
) -> None:
    config = _config(influx_config_env)
    provider = _Provider([_error(402, "Insufficient credits")])

    with (
        caplog.at_level(logging.WARNING, logger="influx.filter"),
        pytest.raises(FilterScorerError),
    ):
        await provider.score(config)

    assert "HTTP 402" in caplog.text
    assert "Insufficient credits" in caplog.text


async def test_retried_http_failure_logs_the_response_body(
    influx_config_env: Any, caplog: pytest.LogCaptureFixture
) -> None:
    config = _config(influx_config_env)
    provider = _Provider([_response(400, _FLAGGED_BODY), _scored()])

    with caplog.at_level(logging.WARNING, logger="influx.filter"):
        await provider.score(config)

    assert "flagged as potentially violating" in caplog.text


async def test_logged_response_body_is_truncated(
    influx_config_env: Any, caplog: pytest.LogCaptureFixture
) -> None:
    config = _config(influx_config_env)
    provider = _Provider([_error(400, "x" * 5_000 + "TAIL")])

    with (
        caplog.at_level(logging.WARNING, logger="influx.filter"),
        pytest.raises(FilterScorerError),
    ):
        await provider.score(config)

    assert "x" * 400 in caplog.text
    assert "x" * 501 not in caplog.text
    assert "TAIL" not in caplog.text


class TestIsTransientPromptRejection:
    def test_true_for_the_flagged_prompt_400(self) -> None:
        assert is_transient_prompt_rejection(400, json.dumps(_FLAGGED_BODY))

    def test_matches_the_message_regardless_of_case(self) -> None:
        body = '{"error": {"message": "Prompt was FLAGGED AS POTENTIALLY VIOLATING"}}'

        assert is_transient_prompt_rejection(400, body)

    def test_false_for_any_other_400(self) -> None:
        body = json.dumps({"error": {"message": "Unsupported parameter"}})

        assert not is_transient_prompt_rejection(400, body)

    def test_false_when_the_status_is_not_400(self) -> None:
        assert not is_transient_prompt_rejection(403, json.dumps(_FLAGGED_BODY))

    def test_true_when_the_provider_text_is_under_metadata_raw(self) -> None:
        body = json.dumps(
            {
                "error": {
                    "message": "Provider returned error",
                    "code": 400,
                    "metadata": {"raw": _FLAGGED_MESSAGE, "provider_name": "OpenAI"},
                }
            }
        )

        assert is_transient_prompt_rejection(400, body)

    @pytest.mark.parametrize(
        "raw",
        [
            pytest.param(
                json.dumps({"error": {"message": _FLAGGED_MESSAGE}}), id="json-string"
            ),
            pytest.param({"error": {"message": _FLAGGED_MESSAGE}}, id="object"),
        ],
    )
    def test_true_when_metadata_raw_holds_the_upstream_error(self, raw: Any) -> None:
        body = json.dumps(
            {"error": {"message": "Provider returned error", "metadata": {"raw": raw}}}
        )

        assert is_transient_prompt_rejection(400, body)

    def test_false_when_the_phrase_is_only_echoed_outside_the_error_text(self) -> None:
        body = json.dumps(
            {
                "error": {
                    "message": "Unsupported parameter: 'reasoning_effort'",
                    "code": 400,
                    "metadata": {"echoed_input": _FLAGGED_MESSAGE},
                },
                "request": {"prompt": _FLAGGED_MESSAGE},
            }
        )

        assert not is_transient_prompt_rejection(400, body)

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param(f"<html>{_FLAGGED_MESSAGE}</html>", id="not-json"),
            pytest.param(json.dumps([_FLAGGED_MESSAGE]), id="json-array"),
            pytest.param(json.dumps({"error": _FLAGGED_MESSAGE}), id="error-is-string"),
            pytest.param(
                json.dumps({"error": {"message": {"text": _FLAGGED_MESSAGE}}}),
                id="message-is-object",
            ),
            pytest.param(
                json.dumps({"error": {"message": "x", "metadata": _FLAGGED_MESSAGE}}),
                id="metadata-is-string",
            ),
            pytest.param("", id="empty"),
            pytest.param("[" * 100_000, id="too-deeply-nested"),
            pytest.param(json.dumps({"error": None}), id="error-is-null"),
        ],
    )
    def test_false_when_the_body_is_not_the_provider_error_shape(
        self, body: str
    ) -> None:
        assert not is_transient_prompt_rejection(400, body)
