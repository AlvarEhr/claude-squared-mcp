"""Per-user defaults for new pairs (v0.8.0+).

Stored at ``~/.claude/pairs/defaults.json``, filelock-protected (reuses
``filelock`` like ``registry.py``). Each field is optional — None means "use
the hardcoded default" so a fresh install with no defaults file behaves
identically to pre-v0.8.0.

Read at the API boundary by ``pair_create`` to fill missing args; written by
``pair_settings_set``. Per-call args ALWAYS override defaults (preserves the
"intent always wins" principle from historian's design pass).

Hardcoded fallbacks (when neither the call nor the defaults file specifies):
    backend = inferred from the model ("claude" unless the model is a Codex id)
    model = "opus" (Claude) / the dynamic current-generation Codex default
    effort = "high" (model-coerced: Haiku 4.5 → None)
    permission_mode = "auto"
    context_window = "default"
    persistent = False
    extra_dirs = None

The special model value ``"match-parent"`` triggers JSONL-based detection of
the calling Claude Code session's model (see ``server.py``'s
``_resolve_match_parent``). Effort under match-parent mode uses
``default_effort_for_model`` for the detected model, NOT the parent's effort
(env-based effort detection is unreliable from a long-lived MCP child whose
``os.environ`` is frozen at spawn time).
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Literal

from filelock import FileLock
from pydantic import BaseModel, Field, PrivateAttr, ValidationError, field_validator

from claude_squared.models import (
    BACKENDS,
    coerce_effort_for_model,
    normalize_context_window,
    normalize_permission,
    premium_model_note,
)
from claude_squared.registry import pairs_dir

logger = logging.getLogger(__name__)
DEFAULT_STEER_BACKGROUND_SECONDS = 60
MAX_STEER_BACKGROUND_SECONDS = 3600


class PairDefaults(BaseModel):
    """User-configurable defaults applied to ``pair_create`` when fields are unset.

    Each field is Optional. Unset (None) means "use the hardcoded default."
    """

    # Keys from the file this process can't use — unknown (written by a newer
    # server) or invalid here — kept verbatim and written back on every save
    # (backend seam, 2026-12-30; design review): a whole-file validation used to
    # drop the lot and the next pair_settings_set saved a near-empty file
    # over everyone's defaults. Setting a field drops its preserved value.
    _preserved: dict[str, Any] = PrivateAttr(default_factory=dict)

    # v0.13.0: default backend for pairs created without a model or backend.
    # None → "claude" (or inferred from ``model`` when that is a Codex id).
    backend: str | None = None
    codex_runtime: Literal["exec", "appserver"] | None = None
    # Model defaults. Special string "match-parent" triggers JSONL detection.
    model: str | None = None
    # Effort can be explicitly set, or auto-derive from model via
    # ``default_effort_for_model`` if None. Validated per backend/model at
    # apply time (not a hard Literal — Codex has ``ultra``).
    effort: str | None = None
    # Neutral permission level (old spellings accepted). The setter REJECTS
    # ``unrestricted`` (= bypassPermissions) as a default value (foot-gun: every
    # new pair would silently have no guardrails). Pass it per-pair on
    # pair_create where the decision is visible.
    permission_mode: str | None = None
    # v0.13.0: "default" | "1m" for new pairs.
    context_window: str | None = None
    # Whether new pairs should be marked persistent by default.
    persistent: bool | None = None
    # v0.9.10: Whether new pairs should default to Ultracode mode ("xhigh
    # effort + dynamic workflow orchestration"). The adapter appends
    # ``--settings '{"ultracode": true}'`` at spawn when this is True.
    # Mirrors ``PairSpec.ultracode``; None means "use the False hardcoded
    # fallback" so existing pre-v0.9.10 defaults files load unchanged.
    ultracode: bool | None = None
    # v0.11.0: default ``--fallback-model`` for new pairs (comma-separated list
    # the CLI tries in order when the primary is overloaded/unavailable). Mirrors
    # ``PairSpec.fallback_model``; None = the False/no-fallback hardcoded
    # behavior, so pre-v0.11.0 defaults files load unchanged. Not a foot-gun —
    # a fallback only kicks in when the primary is already failing.
    fallback_model: str | None = None
    # Extra --add-dir paths to whitelist on every new pair.
    extra_dirs: list[str] | None = None
    # Default allow-list for ``pair_invoke``. Mirrors ``PairSpec.allowed_invocations``.
    # The setter REJECTS empty list ``[]`` as a default (foot-gun: deny-all default
    # would silently break every fresh pair). Pass ``[]`` per-pair on pair_create
    # where the lockdown intent is explicit. To disable the field, omit it.
    allowed_invocations: list[str] | None = None
    # v0.16.0: triage of self-woken INTERIM turns (a turn that ends while
    # background work is still pending). "auto" (None) = the CLI's own
    # post_turn_summary, Haiku only when that is missing/unusable; "haiku" =
    # always the isolated Haiku classifier; "off" = none.
    interim_triage: str | None = None
    # v0.16.0: wait.py's context alert fires this many tokens before the
    # estimated auto-compaction point (window - 30k, measured on 1M Opus
    # windows). None = max(15% of the window, 40k).
    context_alert_headroom: int | None = None
    # v0.23: advisory on send acks/completion notices for ALL pairs. None =
    # 0.40 of the window; 0 disables. Does not change wait.py's alert threshold.
    context_advisory_at: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    # v0.25: append a one-time note to a Claude pair's pair_send_async message
    # telling it how to SendMessage this server's manager session mid-turn
    # (manager_messages). None = on; False = never. Applies to ALL pairs.
    manager_messages: bool | None = None
    # Read on each Claude steer, including for existing pairs. Zero disables.
    steer_background_after_seconds: int | None = Field(default=None, ge=0, le=MAX_STEER_BACKGROUND_SECONDS)
    # v0.27: quiet self-update (self_update). None = on; False = every server
    # keeps the code it loaded until restarted. Server-wide, read per check.
    auto_update: bool | None = None

    def ignored_fields(self) -> list[str]:
        """Known settings whose stored value this process could not use (kept
        in the file, treated as unset). pair_create refuses when one of them
        would otherwise have decided ``backend`` or ``permission_mode``
        (review 2026-12-30): unset there means Claude / ``auto``, which a
        newer or restrictive value never asked for."""
        return sorted(k for k in self._preserved if k in type(self).model_fields)

    def unknown_keys(self) -> list[str]:
        """Keys this process does not know (a newer server's), kept in the file."""
        return sorted(k for k in self._preserved if k not in type(self).model_fields)

    @field_validator("interim_triage")
    @classmethod
    def _check_interim_triage(cls, v: str | None) -> str | None:
        if v is None:
            return None
        mode = str(v).strip().lower()
        if mode not in ("auto", "haiku", "off"):
            raise ValueError(f"interim_triage must be auto, haiku or off (got {v!r})")
        return mode

    @field_validator("context_alert_headroom")
    @classmethod
    def _check_headroom(cls, v: int | None) -> int | None:
        if v is not None and int(v) < 0:
            raise ValueError("context_alert_headroom must be >= 0 tokens")
        return v

    @field_validator("permission_mode")
    @classmethod
    def _refuse_bypass_as_default(cls, v: str | None) -> str | None:
        if v is None:
            return None
        level = normalize_permission(v)  # ValueError on unknown names
        if level == "unrestricted":
            raise ValueError(
                "permission_mode='unrestricted' (bypassPermissions) cannot be set as a "
                "global default — every new pair would silently have no guardrails. Pass "
                "it per-pair on pair_create where the decision is visible."
            )
        return level

    @field_validator("backend")
    @classmethod
    def _check_backend(cls, v: str | None) -> str | None:
        if v is None:
            return None
        b = str(v).strip().lower()
        if b not in BACKENDS:
            raise ValueError(f"backend must be one of {list(BACKENDS)} (got {v!r})")
        return b

    @field_validator("context_window")
    @classmethod
    def _check_context_window(cls, v: str | None) -> str | None:
        return None if v is None else normalize_context_window(v)

    @field_validator("allowed_invocations")
    @classmethod
    def _refuse_deny_all_as_default(cls, v: list[str] | None) -> list[str] | None:
        # Empty-list (deny-all) as a global default is a foot-gun: every new pair
        # would refuse all pair_invoke calls until the user noticed. Same principle
        # as the bypassPermissions guard above — force the explicit decision to
        # happen per-pair where it's visible.
        if v is not None and len(v) == 0:
            raise ValueError(
                "allowed_invocations=[] (deny-all) cannot be set as a global default — "
                "every new pair would silently refuse pair_invoke calls. Pass [] per-pair "
                "on pair_create where the lockdown intent is visible. To disable this "
                "default, omit the field or call pair_settings_reset."
            )
        return v


def defaults_path() -> Path:
    return pairs_dir() / "defaults.json"


def defaults_lock_path() -> Path:
    return pairs_dir() / "defaults.json.lock"


def _load_unlocked() -> PairDefaults:
    """Read defaults from disk; on any failure fall back to empty defaults
    (i.e. all hardcoded fallbacks). Logs a warning on corruption — never
    raises so a malformed file can't brick the entire MCP."""
    p = defaults_path()
    if not p.exists():
        return PairDefaults()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
    except (json.JSONDecodeError, ValueError, OSError) as e:
        logger.warning(
            "defaults.json at %s is corrupt or unreadable (%s); falling back to "
            "hardcoded defaults. Inspect or delete the file to fix.",
            p, e,
        )
        return PairDefaults()
    # Per key: one bad or unknown value no longer costs the others.
    usable: dict[str, Any] = {}
    preserved: dict[str, Any] = {}
    for key, value in data.items():
        if key not in PairDefaults.model_fields:
            preserved[key] = value
            continue
        if key == "steer_background_after_seconds" and isinstance(value, int) \
                and not isinstance(value, bool) and value > MAX_STEER_BACKGROUND_SECONDS:
            # Older setters allowed arbitrarily large integers.
            value = MAX_STEER_BACKGROUND_SECONDS
        try:
            usable[key] = getattr(PairDefaults.model_validate({key: value}), key)
        except (ValidationError, ValueError, TypeError) as e:
            logger.warning("defaults.json at %s: ignoring %s=%r (%s); it is kept in the file.",
                           p, key, value, e)
            preserved[key] = value
    d = PairDefaults.model_construct(**usable)
    d._preserved = preserved
    return d


def _save_unlocked(d: PairDefaults) -> None:
    p = defaults_path()
    tmp = p.with_suffix(".tmp")
    data = json.loads(d.model_dump_json(exclude_none=True))
    for key, value in d._preserved.items():
        data.setdefault(key, value)
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(p)


@contextmanager
def locked_defaults() -> Iterator[PairDefaults]:
    """Read-modify-write under filelock. Persists if the in-memory object
    changed during the context."""
    lock = FileLock(str(defaults_lock_path()), timeout=30)
    with lock:
        d = _load_unlocked()
        before = (d.model_dump_json(), json.dumps(d._preserved, sort_keys=True, default=str))
        yield d
        after = (d.model_dump_json(), json.dumps(d._preserved, sort_keys=True, default=str))
        if before != after:
            _save_unlocked(d)


def load_defaults() -> PairDefaults:
    """Read defaults without holding the lock (read-only views)."""
    lock = FileLock(str(defaults_lock_path()), timeout=10)
    with lock:
        return _load_unlocked()


def update_defaults(**fields) -> tuple[PairDefaults, list[str]]:
    """Apply ``fields`` to the stored defaults. Unknown fields → ValueError
    (don't silently drop). Returns ``(new_defaults, change_messages)`` where
    ``change_messages`` describes coercions/auto-resets done.

    Single-field UX: changing model alone may auto-reset effort to a
    model-appropriate default (high; Haiku→None) — silent field clearing would
    surprise the user, so we surface the auto-reset in change_messages.
    """
    valid_fields = set(PairDefaults.model_fields.keys())
    unknown = set(fields.keys()) - valid_fields
    if unknown:
        raise ValueError(
            f"Unknown defaults field(s): {sorted(unknown)}. Valid fields: "
            f"{sorted(valid_fields)}."
        )

    messages: list[str] = []
    with locked_defaults() as d:
        # If model is changing and effort isn't being explicitly set in the
        # same call, auto-reset effort to the new model's appropriate default
        # so the agent doesn't end up with a stale incompatible (model, effort)
        # combo. Surface this so the user sees what happened.
        new_model = fields.get("model")
        # v0.12.0: a premium family as the GLOBAL default is the highest-stakes
        # version of this warning — every subsequent pair_create would silently
        # land on it. Still not blocked (unlike bypassPermissions above): the
        # user may genuinely want it, and pair_create re-warns per pair.
        if new_model is not None:
            premium_msg = premium_model_note(new_model)
            if premium_msg:
                messages.insert(0, f"{premium_msg} Set as the DEFAULT, this "
                                   f"applies to every new pair until changed.")
        explicit_effort = "effort" in fields
        if new_model is not None and not explicit_effort and new_model != d.model:
            # Only auto-reset if the current effort is incompatible with the new model.
            from claude_squared.models import default_effort_for_model
            current_effort = d.effort
            coerced, _ = coerce_effort_for_model(new_model, current_effort)
            new_default = default_effort_for_model(new_model)
            if coerced != current_effort:
                fields["effort"] = new_default
                messages.append(
                    f"effort auto-reset to '{new_default}' (was '{current_effort}', "
                    f"incompatible with new default model '{new_model}')."
                )

        # Apply explicit effort coercion + transparency message.
        if "effort" in fields:
            target_model = fields.get("model") or d.model or "opus"
            coerced, msg = coerce_effort_for_model(target_model, fields["effort"])
            if msg:
                messages.append(msg)
            fields["effort"] = coerced

        for k, v in fields.items():
            setattr(d, k, v)
            d._preserved.pop(k, None)  # a set value replaces a kept invalid one

        # Pydantic re-validates on assignment by default? No — BaseModel
        # doesn't unless validate_assignment=True. Validate manually by
        # round-tripping through model_validate.
        validated = PairDefaults.model_validate(d.model_dump())
        for k in fields:
            setattr(d, k, getattr(validated, k))
        return d.model_copy(), messages


def reset_defaults() -> None:
    """Remove the defaults file entirely; subsequent loads return empty
    defaults (all hardcoded fallbacks)."""
    p = defaults_path()
    lock = FileLock(str(defaults_lock_path()), timeout=10)
    with lock:
        if p.exists():
            p.unlink()
