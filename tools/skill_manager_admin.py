"""fork: werkbank (WB-1541) — skill_manage is for admin sessions only.

Spec 2026-11-14 (Wissen und Gedächtnis) §3.5: skills are the ONE place for
procedures and lessons, shared by every profile; only admins change them.
Subagents, dispatched Werkbank workers, Kanban workers and cron runs write
their lesson into their report under „## Gelernt“, the admin carries it over.

The decision is fail-closed: any known non-admin marker refuses, and an error
while reading the markers refuses too. Interactive sessions (CLI, TUI, the
gateway chat of an admin) carry none of these markers and keep writing.

Switch: ``skills.admin_only_writes: false`` in config.yaml turns the gate off
(upstream behaviour). A config that cannot be read keeps the gate ON.
"""
from __future__ import annotations

import os

SPERR_HINWEIS = ("skill_manage ist nur für Admin-Sitzungen freigegeben — diese Sitzung ist "
                 "{grund}. Lehre in den Bericht unter ## Gelernt schreiben (Ziel-Skill + Text); "
                 "der Admin übernimmt sie in den gemeinsamen Skill.")

_WORKER_ENV = ("WERKBANK_RUN_ID", "WERKBANK_CAPABILITY")


def _env(name: str) -> str:
    """Session-scoped value first (gateway ContextVars), then the process env."""
    try:
        from gateway.session_context import get_session_env
        value = get_session_env(name, "")
    except Exception:  # standalone/tests: the process env is the fallback
        value = os.environ.get(name, "")
    return str(value or "").strip()


def _truthy(value: str) -> bool:
    return value.lower() in {"1", "true", "yes", "on"}


def gate_enabled() -> bool:
    """``skills.admin_only_writes`` (default True). Unreadable config → True."""
    try:
        from agent.skill_utils import _skills_cfg_get
        raw = _skills_cfg_get("admin_only_writes")
    except Exception:
        return True
    if raw is None:
        return True
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def non_admin_reason() -> str:
    """Why this execution may NOT write skills, or ``""`` when it may.

    Order does not matter — any one marker refuses. Errors refuse (fail-closed)."""
    try:
        from agent.delegation_context import is_delegated_child_process_context
        if is_delegated_child_process_context():
            return "ein Subagent (delegate_task-Kind)"
        for key in _WORKER_ENV:
            if os.environ.get(key, "").strip() or _env(key):
                return f"ein Werkbank-Worker ({key} gesetzt)"
        if _truthy(_env("HERMES_CRON_SESSION")):
            return "ein Cron-Lauf"
        if _env("HERMES_KANBAN_TASK"):
            return "ein Kanban-Worker"
    except Exception as exc:  # noqa: BLE001 — unknown role is no admin
        return f"nicht als Admin erkennbar (Rollenprüfung fehlgeschlagen: {type(exc).__name__})"
    return ""


def refusal() -> dict | None:
    """The tool's refusal payload, or None when the write may proceed."""
    if not gate_enabled():
        return None
    grund = non_admin_reason()
    if not grund:
        return None
    return {"success": False, "error": SPERR_HINWEIS.format(grund=grund), "admin_only": True}
