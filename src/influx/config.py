"""Configuration and environment loading.

Influx is configured by a TOML file (``influx.toml``).  This module
defines pydantic v2 schema models for the full v0.7 config structure
and a ``load_config()`` entry point that reads TOML, validates via
pydantic, and returns a typed ``AppConfig``.
"""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path
from typing import Any, ClassVar, Literal
from urllib.parse import urlparse

from dotenv import load_dotenv
from pydantic import (
    BaseModel,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from influx.errors import ConfigError
from influx.prompts import load_prompt, validate_prompt_variables
from influx.slugs import slugify_feed_name

__all__ = [
    # v0.7 pydantic schema models
    "AppConfig",
    "ArchivePolicyConfig",
    "ArxivSourceConfig",
    "ExtractionConfig",
    "FeedbackConfig",
    "FilterTuningConfig",
    "InboxConfig",
    "InfluxSectionConfig",
    "LithosConfig",
    "ModelSlotConfig",
    "NotificationsConfig",
    "NotificationEventMode",
    "NotificationRunKind",
    "NotificationWebhookConfig",
    "NotificationWebhookType",
    "ProfileConfig",
    "ProfileSources",
    "ProfileThresholds",
    "PromptEntryConfig",
    "PromptsConfig",
    "ProviderConfig",
    "RepairConfig",
    "ResilienceConfig",
    "RssSourceEntry",
    "ScheduleConfig",
    "SecurityConfig",
    "StorageConfig",
    "TelemetryConfig",
    # Config loading API
    "find_config_path",
    "is_lithos_agent_id",
    "load_config",
]

# Validation-context key: ``False`` skips checks that a configured directory
# exists on this machine (see ``load_config(check_host_paths=...)``).
_CHECK_HOST_PATHS = "check_host_paths"

# Lithos's agent-id rule: kebab-case, at most 64 characters.  Lithos refuses
# a new id that breaks it (``invalid_agent_id``).
_LITHOS_AGENT_ID_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")
_LITHOS_AGENT_ID_MAX_LENGTH = 64


def is_lithos_agent_id(agent_id: str) -> bool:
    """True when Lithos accepts *agent_id* as a new agent id."""
    return len(agent_id) <= _LITHOS_AGENT_ID_MAX_LENGTH and bool(
        _LITHOS_AGENT_ID_RE.fullmatch(agent_id)
    )


# ══════════════════════════════════════════════════════════════════════
# v0.7 pydantic v2 schema models (US-004)
# ══════════════════════════════════════════════════════════════════════


class InfluxSectionConfig(BaseModel):
    """``[influx]`` top-level settings."""

    note_schema_version: int = 1


class ScheduleConfig(BaseModel):
    """``[schedule]`` cron schedule for ingestion runs."""

    cron: str = "0 6 * * *"
    timezone: str = "UTC"
    misfire_grace_seconds: int = 3600
    shutdown_grace_seconds: int = 30
    # Issue #87: avoid arXiv hour-boundary 429 clusters.  ``initial_jitter_seconds``
    # introduces a uniform random delay in ``[0, N]`` at the start of each
    # cron tick so the request pattern is not perfectly aligned with the
    # cron expression (e.g. ``:00:00`` of every hour).
    # ``inter_profile_gap_seconds`` runs profiles sequentially within a
    # single tick with the configured gap between them, so two profiles
    # configured on the same cron expression no longer hit shared upstreams
    # (arXiv categories, RSS feeds) within the same wall-clock second.
    # Both default to ``0`` to preserve historical behaviour; operators
    # opt in via ``[schedule]`` in ``influx.toml``.
    initial_jitter_seconds: int = 0
    inter_profile_gap_seconds: int = 0

    @field_validator("initial_jitter_seconds", "inter_profile_gap_seconds")
    @classmethod
    def _non_negative(cls, v: int) -> int:
        if v < 0:
            raise ConfigError(
                "schedule.initial_jitter_seconds and "
                "schedule.inter_profile_gap_seconds must be non-negative"
            )
        return v


class InboxConfig(BaseModel):
    """``[inbox]`` manual-submission inbox settings.

    Opt-in (default ``enabled=False``) intake of agent-submitted URLs via
    Lithos tasks tagged ``influx:inbox``.  See ``docs/plans/inbox.md``.
    The task tag is a fixed protocol constant — not operator-tunable — so
    it lives as a class attribute rather than a config field.
    """

    TASK_TAG: ClassVar[str] = "influx:inbox"

    enabled: bool = False
    poll_cron: str = "*/5 * * * *"
    timezone: str = "UTC"
    max_items_per_tick: int = 20
    agent_id: str = "influx-inbox"
    # v2 (docs/plans/inbox.md §16): root directory under which submitted
    # ``kind="pdf"`` ``local_path`` values must resolve.  ``None`` (the
    # default) disables local-PDF intake — such tasks complete terminally
    # with ``error: pdf_root_not_configured``.
    pdf_root: str | None = None
    # #292: when *every* candidate profile's filter call fails for an item
    # (an LLM-slot outage — HTTP 402/5xx, network), the item has no verdict
    # and is deferred rather than completed as ``filtered_out``.  The tick
    # records the attempt in task metadata and skips the task until an
    # exponential backoff (``backoff_minutes * 2**(attempt-1)``, capped at
    # ``backoff_max_minutes``) has elapsed; after ``max_retries`` deferred
    # attempts it completes terminally with ``error: filter_unavailable`` so a
    # poison item cannot spin forever (§5.6).  The defaults (15 min doubling
    # to a 4 h ceiling, 48 retries) keep an item alive for roughly a week.
    filter_unavailable_max_retries: int = 48
    filter_unavailable_backoff_minutes: int = 15
    filter_unavailable_backoff_max_minutes: int = 240

    @field_validator("poll_cron")
    @classmethod
    def _valid_cron(cls, v: str) -> str:
        # Fail fast at config-load time rather than at scheduler start.
        from apscheduler.triggers.cron import CronTrigger

        try:
            CronTrigger.from_crontab(v)
        except (ValueError, TypeError) as exc:
            raise ConfigError(
                f"inbox.poll_cron is not a valid cron expression: {v!r}"
            ) from exc
        return v

    @field_validator("agent_id")
    @classmethod
    def _valid_agent_id(cls, v: str) -> str:
        # Every claim/update/complete goes out under this id, and Lithos
        # refuses a malformed one: fail at boot, not on every tick.
        if not is_lithos_agent_id(v):
            raise ConfigError(
                f"inbox.agent_id {v!r} is not a Lithos agent id: use lowercase "
                f"letters, digits and hyphens, starting and ending with a letter "
                f"or digit, at most {_LITHOS_AGENT_ID_MAX_LENGTH} characters"
            )
        return v

    @field_validator("max_items_per_tick")
    @classmethod
    def _positive(cls, v: int) -> int:
        if v < 1:
            raise ConfigError("inbox.max_items_per_tick must be >= 1")
        return v

    @field_validator("filter_unavailable_max_retries")
    @classmethod
    def _non_negative_retries(cls, v: int) -> int:
        # 0 is a legitimate operator choice: no deferral, complete terminally
        # (with the honest ``filter_unavailable`` outcome) on the first
        # all-profile filter failure.
        if v < 0:
            raise ConfigError("inbox.filter_unavailable_max_retries must be >= 0")
        return v

    @field_validator("filter_unavailable_backoff_minutes")
    @classmethod
    def _positive_backoff(cls, v: int) -> int:
        if v < 1:
            raise ConfigError("inbox.filter_unavailable_backoff_minutes must be >= 1")
        return v

    @model_validator(mode="after")
    def _backoff_cap_not_below_base(self) -> InboxConfig:
        if (
            self.filter_unavailable_backoff_max_minutes
            < self.filter_unavailable_backoff_minutes
        ):
            raise ConfigError(
                "inbox.filter_unavailable_backoff_max_minutes must be >= "
                "inbox.filter_unavailable_backoff_minutes"
            )
        return self

    @field_validator("pdf_root")
    @classmethod
    def _valid_pdf_root(cls, v: str | None, info: ValidationInfo) -> str | None:
        # When set, must name an existing directory; canonicalise to an
        # absolute path so the per-task path-trust check (§16.3) compares
        # against a stable root.  ``None`` leaves local-PDF intake off.
        if v is None:
            return None
        # Resolve before the directory check so the stored value is the same
        # canonical path the per-task containment check compares against
        # (independent of the process CWD at config-load time).
        p = Path(v).expanduser().resolve()
        check = (info.context or {}).get(_CHECK_HOST_PATHS, True)
        if check and not p.is_dir():
            raise ConfigError(f"inbox.pdf_root is not a directory: {v!r}")
        return str(p)


class ArchivePolicyConfig(BaseModel):
    """``[storage.archive_policy]`` domain-aware archive policy overrides (#149).

    Maps domain (host suffix) → operator-facing diagnostic note for
    each policy mode.  Built-in defaults already cover staging hot
    offenders (``science.org``, ``alignmentforum.org``, …); these
    operator-supplied entries are *merged on top* so a domain can be
    promoted from ``blocked`` to ``skip``, or a new domain added
    without code changes.

    Modes:

    * ``blocked``: attempt the download but expect HTTP 403 / WAF
      challenge.  Failures are tagged ``influx:archive-blocked`` so
      the repair sweep can stop re-attempting the same doomed path.
    * ``rate_limited``: attempt but expect HTTP 429.  Failures are
      tagged ``influx:archive-rate-limited``; the repair sweep applies
      a bounded cool-down on this kind.
    * ``skip``: do not attempt the download.  The note is tagged
      ``influx:archive-skipped-by-policy`` and ``influx:archive-missing``
      and never produces a network call.  Still contributes to the
      run-level ``archive_acquisition`` degraded reason — the operator
      explicitly declared the domain as "skip and surface as a missing
      archive."
    * ``unsupported``: (issue #161) do not attempt the download and
      treat the domain as having no archive surface at all.  The note
      is tagged ``influx:archive-unsupported`` (and
      ``influx:archive-terminal``) but NOT ``influx:archive-missing``,
      so the run is not degraded by domains that systematically refuse
      archive acquisition (e.g. ``openai.com``).  Use this for domains
      where 403 is the expected, permanent contract — distinct from
      ``skip`` which still wants the operator to see "this acquisition
      did not happen" as a flagged event.

    ``include_defaults = false`` opts out of the built-in
    staging-defaults set — primarily a test-injection lever.
    """

    blocked: dict[str, str] = Field(default_factory=dict)
    rate_limited: dict[str, str] = Field(default_factory=dict)
    skip: dict[str, str] = Field(default_factory=dict)
    # Issue #161: per-domain "this domain does not support archive
    # acquisition" overrides — like ``skip`` but never contributes to
    # the run-level ``archive_acquisition`` degraded reason.
    unsupported: dict[str, str] = Field(default_factory=dict)
    include_defaults: bool = True


class StorageConfig(BaseModel):
    """``[storage]`` archive storage settings."""

    archive_dir: str = "/archive"
    state_dir: str = "/state"
    retain_days: int = 3650
    max_download_bytes: int = 52_428_800
    download_timeout_seconds: int = 30
    # Issue #149: per-domain archive acquisition policy overrides.
    # Defaults to an empty override set plus the built-in staging
    # offender list; see :class:`ArchivePolicyConfig` for the shape.
    archive_policy: ArchivePolicyConfig = Field(default_factory=ArchivePolicyConfig)


class NotificationsConfig(BaseModel):
    """``[notifications]`` webhook notification settings."""

    webhook_url: str = ""
    timeout_seconds: int = 5
    webhooks: list[NotificationWebhookConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_unique_webhook_names(self) -> NotificationsConfig:
        names = [webhook.name for webhook in self.webhooks]
        duplicates = {name for name in names if names.count(name) > 1}
        if duplicates:
            raise ConfigError(
                "Duplicate notification webhook name(s): "
                f"{', '.join(sorted(duplicates))}"
            )
        return self


class LithosConfig(BaseModel):
    """``[lithos]`` Lithos MCP connection settings (§19)."""

    url: str = ""
    transport: str = "sse"


class SecurityConfig(BaseModel):
    """``[security]`` SSRF guard and security settings."""

    allow_private_ips: bool = False
    allow_remote_admin: bool = False


NotificationWebhookType = Literal[
    "generic_digest",
    "agent_zero_message_async",
    "agent_zero_notification_create",
    "agent_zero_rfc_message",
    "openclaw_agent",
]
NotificationEventMode = Literal["digest", "article"]
NotificationRunKind = Literal["scheduled", "manual", "backfill", "inbox"]


_WEBHOOK_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


class NotificationWebhookConfig(BaseModel):
    """One configured outbound notification sink."""

    name: str
    type: NotificationWebhookType
    url: str
    enabled: bool = True
    notify_on: list[NotificationRunKind] = Field(
        default_factory=lambda: ["manual", "scheduled"]
    )
    event_mode: NotificationEventMode = "digest"
    min_score: int | None = None
    auth_token_env: str = ""
    context: str = ""
    rfc_module: str = ""
    rfc_function: str = ""
    rfc_password_env: str = ""
    deliver: bool = False
    wake_mode: str = ""
    channel: str = ""
    sender_name: str = "Influx"

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        if not _WEBHOOK_NAME_RE.match(v):
            raise ConfigError(
                f"Notification webhook name {v!r} is invalid; "
                r"must match ^[a-z0-9][a-z0-9-]{0,63}$"
            )
        return v

    @field_validator("url")
    @classmethod
    def _url_must_be_http(cls, v: str) -> str:
        parsed = urlparse(v)
        if parsed.scheme not in ("http", "https"):
            raise ConfigError(
                "Notification webhook URL must use http or https scheme, "
                f"got {parsed.scheme!r}"
            )
        return v

    @field_validator("notify_on")
    @classmethod
    def _notify_on_must_not_be_empty(
        cls, v: list[NotificationRunKind]
    ) -> list[NotificationRunKind]:
        if not v:
            raise ConfigError("Notification webhook notify_on must not be empty")
        return v

    @model_validator(mode="after")
    def _validate_type_specific_fields(self) -> NotificationWebhookConfig:
        if self.type == "generic_digest" and self.event_mode != "digest":
            raise ConfigError(
                f"Notification webhook {self.name!r}: generic_digest only supports "
                "event_mode='digest'"
            )
        if (
            self.type == "agent_zero_notification_create"
            and self.event_mode != "article"
        ):
            raise ConfigError(
                f"Notification webhook {self.name!r}: "
                "agent_zero_notification_create only supports event_mode='article'"
            )
        if self.type == "agent_zero_message_async" and self.context == "":
            raise ConfigError(
                f"Notification webhook {self.name!r}: context is required for "
                "agent_zero_message_async"
            )
        if self.type == "agent_zero_rfc_message":
            if self.context == "":
                raise ConfigError(
                    f"Notification webhook {self.name!r}: context is required for "
                    "agent_zero_rfc_message"
                )
            if not self.rfc_module:
                raise ConfigError(
                    f"Notification webhook {self.name!r}: rfc_module is required for "
                    "agent_zero_rfc_message"
                )
            if not self.rfc_function:
                raise ConfigError(
                    f"Notification webhook {self.name!r}: rfc_function is required for "
                    "agent_zero_rfc_message"
                )
            if not self.rfc_password_env:
                raise ConfigError(
                    f"Notification webhook {self.name!r}: rfc_password_env is "
                    "required for agent_zero_rfc_message"
                )
        if self.type == "openclaw_agent" and not self.sender_name:
            raise ConfigError(
                f"Notification webhook {self.name!r}: sender_name must not be empty"
            )
        return self


# ── Profiles ─────────────────────────────────────────────────────────


class ProfileThresholds(BaseModel):
    """``[profiles.thresholds]`` score thresholds per profile."""

    relevance: int = 7
    full_text: int = 8
    deep_extract: int = 9
    notify_immediate: int = 8
    lcma_edge_score: float = 0.75


class ArxivSourceConfig(BaseModel):
    """``[profiles.sources.arxiv]`` arXiv source settings."""

    enabled: bool = True
    categories: list[str] = Field(
        default_factory=lambda: [
            "cs.AI",
            "cs.RO",
            "cs.MA",
            "cs.NE",
            "cs.CL",
            "cs.LO",
        ]
    )
    max_results_per_category: int = 200
    # Default 3 (not 1): arxiv has natural release gaps (weekends,
    # holidays, low-activity days).  A 1-day window returns zero
    # candidates for ~2 days every week which is rarely intended; a
    # 3-day window tolerates that without changing the throttling
    # story for the deep-extract path (cache-dedup catches re-fetched
    # items so the LLM cost is paid once per item).  See #49 / the
    # 2026-05-02 staging investigation.
    lookback_days: int = 3


class RssSourceEntry(BaseModel):
    """``[[profiles.sources.rss]]`` one RSS feed entry.

    Unknown fields are rejected via a ``mode='before'`` validator so
    that the error surfaces as ``ConfigError`` rather than a generic
    pydantic ``ValidationError``.
    """

    name: str
    url: str
    source_tag: Literal["rss", "blog"]

    @model_validator(mode="before")
    @classmethod
    def _reject_unknown_fields(cls, data: Any) -> Any:
        if isinstance(data, dict):
            known = {"name", "url", "source_tag"}
            unknown = set(data.keys()) - known
            if unknown:
                raise ConfigError(
                    "Unknown field(s) on RSS source entry: "
                    f"{', '.join(sorted(unknown))}"
                )
        return data

    @field_validator("name")
    @classmethod
    def _name_must_slugify(cls, v: str) -> str:
        if not slugify_feed_name(v):
            raise ConfigError(
                f"RSS feed name {v!r} produces an empty slug "
                "after FR-ST-2 slugification"
            )
        return v

    @field_validator("url")
    @classmethod
    def _url_must_be_http(cls, v: str) -> str:
        parsed = urlparse(v)
        if parsed.scheme not in ("http", "https"):
            raise ConfigError(
                f"RSS feed URL must use http or https scheme, got {parsed.scheme!r}"
            )
        return v


class ProfileSources(BaseModel):
    """``[profiles.sources]`` source configuration per profile."""

    arxiv: ArxivSourceConfig = Field(default_factory=ArxivSourceConfig)
    rss: list[RssSourceEntry] = Field(default_factory=list)


_PROFILE_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


class ProfileConfig(BaseModel):
    """``[[profiles]]`` one interest profile."""

    name: str
    description: str = ""
    thresholds: ProfileThresholds = Field(default_factory=ProfileThresholds)
    sources: ProfileSources = Field(default_factory=ProfileSources)

    @field_validator("name")
    @classmethod
    def _validate_profile_name(cls, v: str) -> str:
        if not _PROFILE_NAME_RE.match(v):
            raise ConfigError(
                f"Profile name {v!r} is invalid; "
                r"must match ^[a-z][a-z0-9-]{0,31}$"
            )
        return v


# ── Providers & Models ───────────────────────────────────────────────


class ProviderConfig(BaseModel):
    """``[providers.*]`` LLM provider connection info."""

    base_url: str
    api_key_env: str = ""
    extra_headers: dict[str, str] = Field(default_factory=dict)


ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]


class ModelSlotConfig(BaseModel):
    """``[models.*]`` LLM model slot configuration (FR-CFG-6)."""

    provider: str
    model: str
    temperature: float = 0.0
    max_tokens: int | None = None
    request_timeout: int = 30
    max_retries: int = 2
    json_mode: bool = False
    # When true, the slot's caller (e.g. ``tier3_extract``) sends the
    # OpenAI ``response_format = {"type": "json_schema", "strict": true}``
    # variant pinning its Pydantic output schema.  Constrains the model
    # to emit conforming JSON or fail at the API boundary, eliminating
    # the validate-stage failures that PR #11/#13 were forced to absorb
    # downstream (issue #16).  Requires an OpenAI-compatible provider
    # that supports structured outputs; falls back to ``json_object``
    # mode automatically when the slot has no associated schema class.
    json_schema_strict: bool = False
    # Reasoning-model effort selector, sent as ``reasoning_effort`` on the
    # chat-completions request when set.  GPT-6 Luna defaults to
    # ``medium`` reasoning, which bills hidden reasoning tokens against
    # ``max_tokens`` and rejects ``temperature``; OpenAI's GPT-4.x
    # migration guide says to start at ``"none"``.  Leave unset for
    # models without a reasoning mode (GPT-4.1, most local models).
    reasoning_effort: ReasoningEffort | None = None


# ── Prompts ──────────────────────────────────────────────────────────


class PromptEntryConfig(BaseModel):
    """One prompt entry — inline ``text`` or file ``path``."""

    text: str | None = None
    path: str | None = None

    @model_validator(mode="after")
    def _check_exactly_one_source(self) -> PromptEntryConfig:
        if self.text is not None and self.path is not None:
            raise ConfigError(
                "Prompt specifies both 'text' and 'path'; exactly one is required"
            )
        if self.text is None and self.path is None:
            raise ConfigError(
                "Prompt specifies neither 'text' nor 'path'; exactly one is required"
            )
        return self


class PromptsConfig(BaseModel):
    """``[prompts]`` all three canonical prompt keys required (FR-CFG-7).

    Unknown top-level keys are rejected via a ``mode='before'``
    validator so that the error surfaces as ``ConfigError``.
    """

    filter: PromptEntryConfig
    tier1_enrich: PromptEntryConfig
    tier3_extract: PromptEntryConfig

    @model_validator(mode="before")
    @classmethod
    def _validate_prompt_keys(cls, data: Any) -> Any:
        if isinstance(data, dict):
            known = {"filter", "tier1_enrich", "tier3_extract"}
            unknown = set(data.keys()) - known
            if unknown:
                raise ConfigError(
                    f"Unknown key(s) under [prompts]: {', '.join(sorted(unknown))}"
                )
            missing = known - set(data.keys())
            if missing:
                raise ConfigError(
                    f"Missing required prompt key(s): {', '.join(sorted(missing))}"
                )
        return data


# ── Tuning sections ──────────────────────────────────────────────────


class FilterTuningConfig(BaseModel):
    """``[filter]`` filter batch and scoring parameters."""

    batch_size: int = 25
    min_score_in_results: int = 6
    negative_example_max_title_chars: int = 200


class ExtractionConfig(BaseModel):
    """``[extraction]`` text extraction quality gates."""

    min_html_chars: int = 1000
    min_web_chars: int = 500
    # Issue #166: thin-summary suppression threshold.  When an item's
    # archive fetch fails AND the (post-extraction-fallback) summary
    # is shorter than this value, the source adapter drops the item
    # entirely rather than writing a summary-only note.  Setting this
    # to ``0`` disables the length rule only — title-equality and
    # boilerplate-pattern suppression continue to fire.
    min_summary_chars: int = 80
    strip_tags: list[str] = Field(
        default_factory=lambda: [
            "script",
            "iframe",
            "object",
            "embed",
        ]
    )


class ResilienceConfig(BaseModel):
    """``[resilience]`` retry and backoff settings."""

    # Issue #129: defaults bumped from the historical 3/10 to the
    # staging-recommended 5/30 so a fresh deployment is production-ready
    # without operator-side tuning.  Operator overrides in
    # ``influx.toml`` continue to win.
    max_retries: int = 5
    backoff_base_seconds: int = 1
    arxiv_request_min_interval_seconds: int = 3
    arxiv_429_backoff_seconds: int = 30
    # Issue #129: cap the per-attempt 429 backoff so progressive doubling
    # (``arxiv_429_backoff_seconds * 2**attempt``) and any honoured
    # ``Retry-After`` header cannot push the run beyond a known wall-clock
    # ceiling.  120s gives roughly four progressive doublings starting
    # from the default 30s before the cap binds.
    arxiv_429_backoff_max_seconds: int = 120
    # Issue #129: separate retry budget for HTTP 429.  Distinct from
    # ``max_retries`` (network / 5xx) because 429 is a soft, recoverable
    # rate-limit signal that warrants more patience than a hard network
    # failure — the API is healthy, it's just asking us to slow down.
    arxiv_429_max_retries: int = 5
    # Issue #146: adaptive cooldown for repeated arXiv 429 bursts.
    #
    # The in-fetch retry budget above absorbs individual 429s but does
    # nothing about a *scheduled* burst of 429-dominated runs back to
    # back — each run starts cold, immediately tries arXiv again, and
    # eats its full 429 budget before giving up.  The cooldown adds a
    # process-local state machine on top of the existing retry path:
    #
    # * Each *exhausted* 429 final failure (the retry loop gave up)
    #   increments a streak counter.
    # * When the streak reaches ``arxiv_429_cooldown_threshold`` the
    #   source enters COOLDOWN: subsequent fetches are skipped quickly
    #   for ``arxiv_429_cooldown_seconds`` and surfaced as a *separate*
    #   degraded reason (``source_cooldown_skip``) so operators can tell
    #   "we backed off on purpose" apart from "we tried and failed".
    # * Cooldown clears on either ``arxiv_429_cooldown_seconds`` elapse
    #   *or* the next successful arXiv fetch (whichever comes first).
    #   A successful fetch also resets the streak counter.
    # * Setting ``arxiv_429_cooldown_threshold`` to 0 disables the
    #   feature entirely without touching the rest of the retry path.
    #
    # The cooldown is *process-local* — distinct deployments and
    # restarts do not share the streak counter or the active deadline.
    # This is documented as a caveat: a freshly restarted process will
    # try arXiv once on first request even if the cooldown was active
    # right before the restart.
    arxiv_429_cooldown_threshold: int = 3
    arxiv_429_cooldown_seconds: int = 900
    # Issue #163: per-feed cooldown for repeated RSS timeouts.
    #
    # A single flaky RSS feed (e.g. the staging-observed "Two Stop
    # Bits" aggregator) emitting ``httpx.ReadTimeout`` on every fetch
    # degrades every scheduled run with the same
    # ``source_acquisition`` reason.  The cooldown adds a per-feed-URL
    # state machine layered on the existing fetch path:
    #
    # * Each *timeout* (``NetworkError.kind == "timeout"``) on the
    #   feed-bytes fetch increments a streak counter for that URL.
    # * When the streak reaches ``rss_timeout_cooldown_threshold`` the
    #   feed enters COOLDOWN: subsequent fetches are skipped quickly
    #   for ``rss_timeout_cooldown_seconds`` and surfaced as a
    #   ``source_cooldown_skip`` degraded reason rather than the noisy
    #   per-run ``source_acquisition`` stack trace.
    # * Cooldown clears on either ``rss_timeout_cooldown_seconds``
    #   elapse *or* the next successful fetch.  Successful fetch also
    #   resets the streak counter.
    # * Setting ``rss_timeout_cooldown_threshold`` to 0 disables the
    #   feature entirely.
    # * Only ``timeout`` failures count.  Other failure kinds (DNS,
    #   network, content_type_mismatch, …) do NOT enter the cooldown
    #   path so a single transport hiccup cannot quarantine a healthy
    #   feed.
    #
    # State is per-feed-URL and process-local — separate feeds in the
    # same profile and on the same domain are tracked independently,
    # and a restart resets every deadline.
    rss_timeout_cooldown_threshold: int = 3
    rss_timeout_cooldown_seconds: int = 1800
    lithos_write_conflict_max_retries: int = 1
    # Issue #165 follow-up: dedicated timeout for the arXiv API
    # *discovery* fetch (``export.arxiv.org/api/query``), independent of
    # ``storage.download_timeout_seconds`` which governs PDF/archive
    # downloads.  The arXiv query endpoint is materially slower than a
    # CDN PDF fetch and was the dominant driver of ``source_acquisition``
    # timeout degradations at the shared 30s value.  A longer, separate
    # timeout lets a slow-but-responsive query complete instead of
    # exhausting the retry budget on read timeouts, without making PDF
    # downloads wait as long.  Applies to connect+read+write+pool.
    arxiv_api_timeout_seconds: int = 60

    @field_validator(
        "max_retries",
        "backoff_base_seconds",
        "arxiv_request_min_interval_seconds",
        "arxiv_429_backoff_seconds",
        "arxiv_429_backoff_max_seconds",
        "arxiv_429_max_retries",
        "arxiv_429_cooldown_threshold",
        "arxiv_429_cooldown_seconds",
        "rss_timeout_cooldown_threshold",
        "rss_timeout_cooldown_seconds",
        "lithos_write_conflict_max_retries",
    )
    @classmethod
    def _non_negative(cls, v: int) -> int:
        if v < 0:
            raise ConfigError(
                "resilience.* retry and backoff fields must be non-negative"
            )
        return v

    @field_validator("arxiv_api_timeout_seconds")
    @classmethod
    def _positive_timeout(cls, v: int) -> int:
        # A zero/negative read timeout would make every arXiv discovery
        # fetch fail instantly — require a real, positive value.
        if v <= 0:
            raise ConfigError("resilience.arxiv_api_timeout_seconds must be positive")
        return v


class FeedbackConfig(BaseModel):
    """``[feedback]`` negative-example injection settings."""

    negative_examples_per_profile: int = 20
    recalibrate_after_runs: int = 7


class RepairConfig(BaseModel):
    """``[repair]`` repair/upgrade batch limits.

    Distinct from ``[feedback]``; controls repair pipeline limits.
    """

    max_items_per_run: int = 100


class TelemetryConfig(BaseModel):
    """``[telemetry]`` OTEL observability settings."""

    enabled: bool = False
    console_fallback: bool = False
    service_name: str = "influx"
    environment: str | None = None
    export_interval_ms: int = 30000


# ── Root model ───────────────────────────────────────────────────────


class AppConfig(BaseModel):
    """Root configuration model for the full v0.7 TOML schema."""

    influx: InfluxSectionConfig = Field(default_factory=InfluxSectionConfig)
    lithos: LithosConfig = Field(default_factory=LithosConfig)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    profiles: list[ProfileConfig] = Field(default_factory=list)
    providers: dict[str, ProviderConfig] = Field(default_factory=dict)
    models: dict[str, ModelSlotConfig] = Field(default_factory=dict)
    prompts: PromptsConfig
    filter: FilterTuningConfig = Field(default_factory=FilterTuningConfig)
    extraction: ExtractionConfig = Field(default_factory=ExtractionConfig)
    resilience: ResilienceConfig = Field(default_factory=ResilienceConfig)
    feedback: FeedbackConfig = Field(default_factory=FeedbackConfig)
    repair: RepairConfig = Field(default_factory=RepairConfig)
    telemetry: TelemetryConfig = Field(default_factory=TelemetryConfig)
    inbox: InboxConfig = Field(default_factory=InboxConfig)


# ══════════════════════════════════════════════════════════════════════
# Config loading (US-005)
# ══════════════════════════════════════════════════════════════════════


def _default_config_candidates() -> list[Path]:
    """Return filesystem candidates checked when INFLUX_CONFIG is unset."""
    return [
        Path.cwd() / "influx.toml",
        Path.home() / ".influx" / "influx.toml",
        Path("/etc/influx/influx.toml"),
    ]


def find_config_path() -> Path:
    """Return the first existing ``influx.toml`` in the discovery order.

    Order: ``INFLUX_CONFIG`` env var, then ``./influx.toml``, then
    ``~/.influx/influx.toml``, then ``/etc/influx/influx.toml``.
    Raises ``ConfigError`` if none are found.
    """
    load_dotenv()
    explicit = os.environ.get("INFLUX_CONFIG", "")
    if explicit:
        p = Path(explicit).expanduser()
        if not p.exists():
            raise ConfigError(f"INFLUX_CONFIG points at {p}, but no file exists there")
        return p

    candidates = _default_config_candidates()
    for p in candidates:
        if p.exists():
            return p

    joined = "\n  ".join(str(p) for p in candidates)
    raise ConfigError(
        "No influx.toml found. Set INFLUX_CONFIG or create one of:\n  " + joined
    )


def _parse_bool_env(value: str) -> bool:
    """Parse a boolean environment variable string."""
    return value.lower() in ("true", "1", "yes")


def _apply_env_overrides(raw: dict[str, Any]) -> dict[str, Any]:
    """Apply supported environment variable overrides to the parsed TOML."""
    overrides: list[tuple[str, str, str, type]] = [
        ("LITHOS_URL", "lithos", "url", str),
        ("LITHOS_MCP_TRANSPORT", "lithos", "transport", str),
        ("INFLUX_ARCHIVE_DIR", "storage", "archive_dir", str),
        ("INFLUX_OTEL_ENABLED", "telemetry", "enabled", bool),
        ("INFLUX_OTEL_CONSOLE_FALLBACK", "telemetry", "console_fallback", bool),
        ("INFLUX_ENVIRONMENT", "telemetry", "environment", str),
    ]

    for env_var, section, key, value_type in overrides:
        value = os.environ.get(env_var)
        if value is None:
            continue
        raw.setdefault(section, {})
        if value_type is bool:
            raw[section][key] = _parse_bool_env(value)
        else:
            raw[section][key] = value

    return raw


def _validate_provider_api_keys(cfg: AppConfig) -> None:
    """Validate that provider api_key_env vars are set in the environment.

    For every configured ``[providers.*]`` block, if ``api_key_env`` is
    non-empty the named env var must be set and non-empty (FR-CFG-8,
    AC-01-E).  ``api_key_env = ''`` skips the check (keyless providers
    like Ollama).
    """
    for name, provider in cfg.providers.items():
        if provider.api_key_env and not os.environ.get(provider.api_key_env):
            raise ConfigError(
                f"Provider {name!r}: api_key_env={provider.api_key_env!r} "
                "is not set or empty in the environment"
            )


def _resolve_prompt_paths(raw: dict[str, Any], *, config_dir: Path) -> None:
    """Resolve relative prompt paths against the config directory in-place."""
    prompts = raw.get("prompts")
    if not isinstance(prompts, dict):
        return
    for entry in prompts.values():
        if not isinstance(entry, dict):
            continue
        prompt_path = entry.get("path")
        if not isinstance(prompt_path, str):
            continue
        p = Path(prompt_path).expanduser()
        if not p.is_absolute():
            p = config_dir / p
        entry["path"] = str(p)


def _validate_prompts(cfg: AppConfig) -> None:
    """Load every configured prompt and validate its template variables."""
    for key, prompt in (
        ("filter", cfg.prompts.filter),
        ("tier1_enrich", cfg.prompts.tier1_enrich),
        ("tier3_extract", cfg.prompts.tier3_extract),
    ):
        text = load_prompt(text=prompt.text, path=prompt.path)
        validate_prompt_variables(key, text)


def load_config(
    path: Path | None = None,
    *,
    check_api_keys: bool = True,
    check_host_paths: bool = True,
) -> AppConfig:
    """Load, validate, and return the v0.7 ``AppConfig``.

    Reads TOML via stdlib ``tomllib``, validates the raw dict through
    the pydantic schema, and returns a typed ``AppConfig`` instance.
    Environment variable overrides (§19) are applied before validation.

    Parameters
    ----------
    path:
        Explicit path to ``influx.toml``; ``None`` uses discovery.
    check_api_keys:
        When ``True`` (default), raise ``ConfigError`` if any
        provider's ``api_key_env`` is unset.  Set to ``False`` for
        long-running ``serve`` mode where the background probe loop
        (``probes.py``) monitors credential presence instead.
    check_host_paths:
        When ``True`` (default), raise ``ConfigError`` if a directory
        the running service needs (``inbox.pdf_root``) does not exist.
        Set to ``False`` for tools that only read a deployment's config
        from another machine, such as the eval harness.
    """
    load_dotenv()
    config_path = path if path is not None else find_config_path()

    try:
        with config_path.open("rb") as fh:
            raw: dict[str, Any] = tomllib.load(fh)
    except OSError as exc:
        raise ConfigError(f"Could not read {config_path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{config_path}: invalid TOML: {exc}") from exc

    _apply_env_overrides(raw)
    _resolve_prompt_paths(raw, config_dir=config_path.parent)

    try:
        cfg = AppConfig.model_validate(
            raw, context={_CHECK_HOST_PATHS: check_host_paths}
        )
    except ValidationError as exc:
        raise ConfigError(f"{config_path}: {exc}") from exc

    if check_api_keys:
        _validate_provider_api_keys(cfg)
    _validate_prompts(cfg)

    return cfg
