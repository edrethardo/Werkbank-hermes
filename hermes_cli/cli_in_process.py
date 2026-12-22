"""``hermes chat -q`` as its own process: the turn runs HERE, not in the shared gateway.

The classic CLI is a client: the one gateway of the host runs every turn. That is wrong for a run a
dispatcher owns (a Werkbank board worker, WB-1801). Its identity (ticket, run id, capability) is this
process' environment, its limits are this process' cgroup, and killing it must end its tools. In the
gateway none of that holds: tools get no identity, or the one of whichever worker happened to start the
gateway, and a gateway restart ends every worker.

Such a run therefore builds ``run_agent.AIAgent`` on the profile's own ``state.db`` in this process, as
cron's external worker does (``cron/scheduler.py``). It never dials, starts or falls back to a gateway.

What selects it (:func:`in_process_run`):

- ``WERKBANK_RUN_ID`` / ``WERKBANK_CAPABILITY`` in the environment. A worker's own nested ``hermes chat``
  inherits them, so it stays inside the run too.
- ``HERMES_CHAT_IN_PROCESS=1``, for any other dispatcher.
- ``--sandbox-config`` (WB-1176): its strict-Docker pin is process-wide and would not reach a gateway turn.

Only finite runs (``-q`` / ``--query-file`` / ``--image``) are supported; :func:`refusal` names the rest.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import MutableMapping

from hermes_constants import RUN_IDENTITY_ENV

logger = logging.getLogger("cli")

ENV_FLAG = "HERMES_CHAT_IN_PROCESS"
# Either one marks a run a Werkbank board dispatched (its host_proof.WORKER_MARKERS).
RUN_MARKERS = ("WERKBANK_RUN_ID", "WERKBANK_CAPABILITY")
# ``AIAgent`` call kwargs only the gateway-backed stand-in (``GatewayAgent``) knows.
_GATEWAY_ONLY_KWARGS = ("push_reasoning", "connection_update_callback", "model_confirm_callback",
                        "modal_withdraw_callback", "one_turn", "one_turn_reasoning", "one_turn_alias")

_forced = False


def force() -> None:
    """Select the in-process run for the rest of this process (``--sandbox-config``)."""
    global _forced
    _forced = True


def in_process_run() -> bool:
    from utils import is_truthy_value
    return (_forced or is_truthy_value(os.environ.get(ENV_FLAG))
            or any(os.environ.get(name, "").strip() for name in RUN_MARKERS))


def refusal(args) -> str | None:
    """Why this launch cannot run in-process, else None. Refused, never handed to the gateway: there the
    run would lose its identity and limits without a word."""
    if getattr(args, "tui", False) or getattr(args, "tui_native", False):
        return "--tui"
    if getattr(args, "safe_mode", False) or getattr(args, "ignore_user_config", False):
        return "--safe-mode / --ignore-user-config"
    if not any(getattr(args, name, None) for name in ("query", "query_file", "image")):
        return "a launch without -q, --query-file or --image"
    return None


def refuse(what: str) -> None:
    print(f"Error: {what} is not available in a dispatched run (WERKBANK_RUN_ID, {ENV_FLAG} or "
          "--sandbox-config is set). Use: hermes chat --oneshot -q <prompt>", file=sys.stderr)
    sys.exit(2)


def without_run_identity(env: MutableMapping[str, str]) -> MutableMapping[str, str]:
    """Drop one dispatched run's identity from a daemon's environment, in place; returns *env*."""
    for name in RUN_IDENTITY_ENV:
        env.pop(name, None)
    return env


def drop_run_identity() -> None:
    """A gateway starting in THIS process: every later session would inherit the identity it was
    launched with (``hermes gateway run`` typed in a worker's shell). Call before plugins and tools load."""
    without_run_identity(os.environ)


def session_store():
    """This process' writer on the profile's ``state.db``."""
    from hermes_state_registry import acquire
    return acquire()


def create_titled_session(title: str) -> str | None:
    """``chat -c <title> --create-if-missing``: a fresh row with a user-provenance title, or None."""
    from hermes_state_ids import new_session_id
    try:
        db = session_store()
        try:
            session_id = new_session_id()
            db.create_session(session_id, source="cli")
            db.set_session_title(session_id, title)
            return session_id
        finally:
            db.close()
    except Exception:  # health: allow BLE001 -- the caller prints the "could not be created" copy and exits 1
        logger.exception("Failed to create titled session %r", title)
        return None


def default_toolsets(config) -> list[str]:
    """The profile's CLI toolsets (the gateway resolves them for its own sessions)."""
    from hermes_cli.tools_config import _get_platform_tools
    return sorted(_get_platform_tools(config, "cli"))


def worktree_note(info: dict) -> str:
    return (f"\n\n[System note: You are working in an isolated git worktree at {info['path']}. "
            f"Your branch is `{info['branch']}`. Changes here do not affect the main working tree or "
            "other agents. Remember to commit and push your changes, and create a PR if appropriate. "
            f"The original repo is at {info['repo_root']}.]")


def build_agent(cli, **kwargs):
    """The real agent for ``HermesCLI._init_agent``'s call, once this process' MCP servers are up."""
    from hermes_cli.mcp_startup import ensure_mcp_discovery_before_agent_build
    from run_agent import AIAgent
    ensure_mcp_discovery_before_agent_build(
        logger=logger, single_query=getattr(cli, "_single_query_mode", False))
    for name in _GATEWAY_ONLY_KWARGS:
        kwargs.pop(name, None)
    return AIAgent(**kwargs)


def expand_references(cli, message: str) -> tuple[str, str | None]:
    """``(message, refusal)``: the prompt's ``@file:`` / ``@diff`` references, expanded in the run's folder
    (the gateway does this for its own turns)."""
    if "@" not in message:
        return message, None
    import asyncio
    from agent.model_metadata import get_model_context_length
    from gateway.session_context_refs import expand_references as expand
    length = get_model_context_length(
        cli.model, base_url=cli.base_url or "", api_key=cli.api_key or "", provider=cli.provider or "",
        config_context_length=getattr(cli.agent, "_config_context_length", None))
    cwd = os.environ.get("TERMINAL_CWD") or os.getcwd()
    return asyncio.run(expand(message, cwd=cwd, context_length=length))


def cleanup_steps() -> tuple:
    """Exit steps for what this process owns and a gateway client does not."""
    from hermes_cli.cli_shutdown import _interrupt_async_delegations, _shutdown_mcp_servers
    return ((_interrupt_async_delegations, Exception), (_shutdown_mcp_servers, BaseException))
