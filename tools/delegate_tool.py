#!/usr/bin/env python3
"""
Delegate Tool -- Subagent Architecture

Spawns child AIAgent instances with a fresh conversation, their own task_id
(terminal session, file-ops cache), the parent's toolsets minus child-blocked
tools, and a focused system prompt (goal and context are the first user turn). Single-task and
batch (parallel) modes; top-level model calls run in the background while
orchestrator children wait for their own workers. The parent only ever sees
the delegation call and the summary result, never the child's intermediate
tool calls or reasoning.
"""

import logging
import time
import weakref
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from utils import is_truthy_value

logger = logging.getLogger(__name__)

# The delegate_tool_* siblings hold the pieces split out of this module; the names this module's code uses, and the
# ones callers reach as ``tools.delegate_tool.<name>``, are imported here. Config readers are patched in their owner,
# ``tools.delegate_tool_config``. Mutable flag globals live only in their owning module.
from tools import delegate_tool_config
from tools.delegate_tool_child_run import (
    _ChildRun, _attach_child, _build_child_goal_message, _close_child, _detach_child, _build_result_entry, _dump_subagent_timeout_diagnostic, _fabricated_entry,
    _lease_child_credential, _merge_late_steer, _register_child, _reserve_child_transcript, _Heartbeat, _validate_child_output_schema,
)
from tools.delegate_tool_config import (
    _DEFAULT_MAX_CONCURRENT_CHILDREN, _get_max_concurrent_children,
    _get_max_spawn_depth, _get_oneshot_max_children, _get_orchestrator_enabled, _get_model_profiles,
    _inherit_parent_capabilities, _merge_request_overrides, _resolve_child_credential_pool,
    _resolve_child_runtime, _resolve_delegation_credentials,
    _subagent_auto_approve, _subagent_auto_deny,
)
from tools.delegate_tool_dispatch import _Batch, _announce_batch, _capture_origin, _run_batch
from tools.delegate_tool_progress import (
    SUBAGENT_FAILURE_STATUSES, _build_child_progress_callback,
    _build_child_system_prompt, _clean_error_text, _emit_parent_console, _quiet, _resolve_workspace_hint,
    _safe_progress, format_batch_tag, format_subagent_failure_line,
)
from tools.delegate_tool_registry import (
    _CONTROL_ACTIONS, _active_subagents, _active_subagents_lock, _capture_gateway_steer_authority,
    _handle_control_action, _is_descendant_of, _owns_subagent_record, _register_subagent, _unregister_subagent,
    get_subagent_attribution, interrupt_subagent, is_spawn_paused, list_active_subagents, set_spawn_paused,
    steer_subagent,
)
from tools.delegate_tool_tasks import (
    _MAX_TASK_IMAGES, _coerce_task_images, _coerce_task_schemas, _normalize_task_images, _normalize_task_list,
)
from tools.delegate_tool_tuning import pin_child_service_tier
from tools.delegate_tool_toolsets import (
    DELEGATE_BLOCKED_TOOLS, _expand_parent_toolsets, _resolve_child_toolsets, _strip_blocked_tools,
)
from tools.delegate_tool_results import (
    _apply_summary_budget, _build_child_preserving_parent_tools, _run_child_lifecycle, _summarize_tool_arguments,
)

_ROLES = frozenset({"leaf", "orchestrator"})


def _parent_live_home(parent_agent: Any) -> Optional[Path]:
    """Resolve the live transcripts' profile home from parent-owned state.

    The parent's per-profile SessionDB sits directly under its profile home
    (``<home>/state.db``), so the db path's parent IS the home. Returns None
    when the parent exposes no usable SessionDB — the caller then falls back
    to the ambient resolve, which is exactly the #91996 failure mode, so the
    skip is logged rather than silent.
    """
    parent_db = getattr(getattr(parent_agent, "_session_db", None), "db_path", None)
    # Concrete str/Path only — NOT the os.PathLike protocol: MagicMock (and any
    # duck-typed test double) registers __fspath__ and so IS PathLike, which is
    # how a Mock "home" slipped through and transcripts landed at
    # str(<MagicMock>) paths (PR #131931 side-effect screen).
    if isinstance(parent_db, (str, Path)):
        return Path(parent_db).parent
    if parent_db is not None:
        logger.debug(
            "delegate_task: parent _session_db.db_path is %r (not a str/Path); "
            "live-transcript home pinning skipped, falling back to ambient "
            "HERMES_HOME resolve (transcripts may land in a different profile, #91996)",
            parent_db,
        )
        return None
    logger.warning(
        "delegate_task: parent agent exposes no _session_db; live-transcript "
        "home pinning skipped, falling back to ambient HERMES_HOME resolve "
        "(transcripts may land in a different profile, #91996)"
    )
    return None


# Nested delegation is granted by depth/role in _build_child_agent, never by the
# model naming toolsets (there is no model-facing toolsets argument).
def _normalize_role(r: Optional[str]) -> str:
    """'leaf' | 'orchestrator'; None/empty/unknown -> 'leaf' (unknown warns)."""
    r_norm = str(r).strip().lower() if r else "leaf"
    if r_norm not in _ROLES:
        logger.warning("Unknown delegate_task role=%r, coercing to 'leaf'", r)
        return "leaf"
    return r_norm

DEFAULT_MAX_ITERATIONS = 250

def check_delegate_requirements() -> bool:
    """Delegation has no external requirements -- always available."""
    return True


def _open_child_session_db(parent_agent) -> Any:
    """DEDICATED SessionDB handle for the child, or None: the parent's handle can be closed by its own lifecycle while
    a background child still flushes (transcript silently dropped). It MUST open the same db FILE as the parent's
    handle (non-launch profiles), else lineage / session_search break; released by the child's close() via
    _owns_session_db."""
    # Each child gets a DEDICATED SessionDB connection instead of the parent's live object. The parent's
    # handle is owned by the parent's lifecycle (cron run_job's finally block, gateway session end, /new)
    # and can be closed while a fire-and-forget background child is still flushing on a daemon thread —
    # every subsequent flush then hits the closed handle and the child's transcript is silently dropped
    # (#81267). It MUST point at the same database FILE as the parent's handle: parents can hold non-default
    # per-profile handles (tui_gateway opens SessionDB(db_path=<profile>/ state.db) for non-launch
    # profiles), and a bare SessionDB() would write the child's transcript into the launch profile's db,
    # breaking parent_session_id lineage and session_search. AsyncSessionDB wrappers (gateway) forward
    # .db_path via __getattr__, so this works through them.
    from agent.runtime_session_store import RuntimeSessionStore, WorkerPersistenceError, is_worker_process
    parent_session_db = getattr(parent_agent, "_session_db", None)
    if is_worker_process() or isinstance(parent_session_db, RuntimeSessionStore):
        # Missing db_path on a scoped store is NOT permission to open the launch profile: the
        # owner reserves the child's row and execution under the parent's own (#141793).
        if not isinstance(parent_session_db, RuntimeSessionStore):
            raise WorkerPersistenceError('worker_child_registration_required')
        from agent.runtime_session_child import reserve_child_store
        return reserve_child_store(parent_session_db)
    if parent_session_db is None:
        return None
    with _quiet("subagent: failed to open dedicated SessionDB; child persistence disabled", exc_info=True):
        from hermes_state_registry import acquire
        _parent_db_path = getattr(parent_session_db, "db_path", None)
        return acquire(_parent_db_path) if _parent_db_path is not None else acquire()
    return None

def _apply_child_cache_ttl(child) -> None:
    """A delegated child never uses the 1h cache tier. The tier is priced for a person who steps
    away between turns (2x write vs 1.25x for 5m, #14971); a subagent calls every few seconds for
    minutes and is gone, so it pays the 2x on every tool result and never collects the retention.
    Caching itself stays exactly as configured (disabled stays disabled)."""
    if getattr(child, "_cache_ttl", None) == "1h":
        child._cache_ttl = "5m"

_CHILD_CAP_MIN = 16_000  # below this a child compresses on every call; treat as a config error


def _child_compression_cap_tokens(raw) -> int | None:
    """Validated ``delegation.compression_threshold_tokens``: an int >= 16000, or None for "no cap".

    Unset / ``0`` / ``false`` / ``null`` mean no subagent-specific cap: the child compacts at the
    same ratio trigger as everyone else (0.50 x window). A bool ``true`` (YAML) would coerce to 1
    and make every call compress; a string like ``"200k"`` would silently read as no cap. Both are
    config errors: warn and treat as unset so a typo never changes compaction behaviour."""
    if raw is None or raw is False or raw == 0:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or int(raw) < _CHILD_CAP_MIN:
        logger.warning(
            "delegation.compression_threshold_tokens=%r is not a token count >= %d; ignoring it "
            "(children keep the ratio trigger).", raw, _CHILD_CAP_MIN,
        )
        return None
    return int(raw)


def _apply_child_compression_cap(child, delegation_cfg: dict) -> None:
    """Pin the child's brief through compaction, then the optional absolute cap on its compaction trigger, ``delegation.compression_threshold_tokens``
    (lower of it and any global ``compression.threshold_tokens``). Off by default: a 1M-window child
    compacts where its parent does. The compressor applies the cap on first window resolution, which
    happens after construction, so setting it here is exactly equivalent to config."""
    from agent.context_compressor import ContextCompressor

    cc = getattr(child, "context_compressor", None)
    if not isinstance(cc, ContextCompressor):
        return
    cc.pin_task_turn = True  # the brief (goal, context, output contract) is the first user turn
    cap = _child_compression_cap_tokens((delegation_cfg or {}).get("compression_threshold_tokens"))
    if cap is None:
        return
    existing = cc.threshold_tokens_cap
    cc.threshold_tokens_cap = min(cap, existing) if isinstance(existing, int) and existing > 0 else cap
    if cc._threshold_tokens is not None:  # already resolved: re-clamp now
        cc._apply_threshold_tokens_cap()


def _build_child_agent(
    task_index: int,
    goal: str,
    context: Optional[str],
    toolsets: Optional[list[str]],
    model: Optional[str],
    max_iterations: int,
    task_count: int,
    parent_agent,
    # Credential overrides from delegation config
    override_provider: Optional[str] = None,
    override_base_url: Optional[str] = None,
    override_api_key: Optional[str] = None,
    override_api_mode: Optional[str] = None,
    override_request_overrides: Optional[dict[str, Any]] = None,

    # ACP transport overrides from trusted delegation config.
    override_acp_command: Optional[str] = None,
    override_acp_args: Optional[list[str]] = None,
    # Configuration block that owns the selected provider/model route. Internal
    # callers such as /review pass auxiliary.review here so fallback policy is
    # not accidentally read from the general delegation block.
    routing_cfg: Optional[dict[str, Any]] = None,
    # delegation.models profile that sets reasoning_effort (WB-1211); None = delegation.reasoning_effort.
    reasoning_cfg: Optional[dict[str, Any]] = None,
    # Legacy; accepted for wire compat but ignored (capability is depth-derived).
    role: str = "leaf",
    # Per-task route from the delegation provider (tools/delegate_tool_routes.py): a reasoning
    # effort that beats delegation.reasoning_effort, and the profile home the child runs as.
    override_reasoning_effort: Any = None,
    profile_home: Optional[Path] = None,
    override_service_tier: Optional[str] = None,  # a route's checked speed tier (tools/delegate_tool_tuning.py)
    # action='continue' rebuilds a finished child under its own id and session (tools/delegate_tool_continue.py).
    subagent_id: Optional[str] = None,
    session_id: Optional[str] = None,
    expect_endpoint: Optional[tuple] = None,  # endpoint_identity it first ran on; a different one refuses
    # WB-1260 (delegation.auto), all None/True = unchanged: ``drop_fallback(provider, base_url, model)``
    # removes matching (trial) entries from the child's fallback chain (vertraulich); ``subagent_id`` reuses
    # an id already handed out (fallback child of a trial run); ``attach_to_parent=False`` keeps a child
    # built inside an async unit out of the parent's interrupt fan-out (the unit owns its stop).
    drop_fallback: Optional[Callable[..., bool]] = None,
    attach_to_parent: bool = True,
):
    """Build (don't run) a child AIAgent on the main thread. override_* (from delegation config) replace parent
    inheritance so children can run on a different provider:model pair. ``profile_home`` builds (and later runs,
    see ``_ChildRun.await_child``) the child inside that profile's scope; it never shares the parent's pool."""
    import uuid as _uuid
    from run_agent import AIAgent
    from agent.delegation_context import delegated_child_context
    from tools.delegate_tool_resumable import endpoint_identity
    from tools.delegate_tool_routes import delegated_profile_scope
    # Role is depth-derived: a child may delegate iff the kill switch is on and
    # depth budget remains below max_spawn_depth. The `role` arg is ignored.
    child_depth = getattr(parent_agent, "_delegate_depth", 0) + 1
    max_spawn = _get_max_spawn_depth()
    effective_role = "orchestrator" if _get_orchestrator_enabled() and child_depth < max_spawn else "leaf"

    # One subagent_id shared by the progress callback, spawn_requested event and
    # the live registry; parent_id is set when THIS parent is itself a subagent.
    subagent_id = subagent_id or f"sa-{task_index}-{_uuid.uuid4().hex[:8]}"
    parent_subagent_id = getattr(parent_agent, "_subagent_id", None)

    # General delegation behavior (reasoning, compression, capabilities) stays
    # global. Only fallback policy follows the owner of a per-call route such
    # as auxiliary.review.
    delegation_cfg = delegate_tool_config._load_config()
    child_toolsets, child_disabled_toolsets = _resolve_child_toolsets(parent_agent, toolsets, effective_role)
    child_prompt = _build_child_system_prompt(
        workspace_path=_resolve_workspace_hint(parent_agent), role=effective_role,
        max_spawn_depth=max_spawn, child_depth=child_depth,
    )
    parent_api_key = getattr(parent_agent, "api_key", None)
    if (not parent_api_key) and hasattr(parent_agent, "_client_kwargs"):
        parent_api_key = parent_agent._client_kwargs.get("api_key")

    # Shared ref: session_id once the child exists, delegation_id once
    # delegate_task stamps it — both ride on every relayed event.
    child_session_ref: dict[str, Any] = {}
    child_progress_cb = _build_child_progress_callback(
        task_index, goal, parent_agent, task_count, subagent_id=subagent_id, parent_id=parent_subagent_id,
        depth=max(0, child_depth - 1),  # 0 = first-level child for the UI
        model=model or getattr(parent_agent, "model", None), toolsets=child_toolsets, session_ref=child_session_ref,
    )
    with delegated_profile_scope(profile_home):
        rt = _resolve_child_runtime(
            parent_agent, delegation_cfg, parent_api_key, model=model, override_provider=override_provider,
            override_base_url=override_base_url, override_api_key=override_api_key, override_api_mode=override_api_mode,
            override_acp_command=override_acp_command,
            override_acp_args=override_acp_args,
            routing_cfg=routing_cfg, override_reasoning_effort=override_reasoning_effort, reasoning_cfg=reasoning_cfg,
        )
        if drop_fallback is not None:
            from tools.delegation_auto import drop_trial_fallbacks
            rt["fallback_model"] = drop_trial_fallbacks(rt.get("fallback_model"), drop_fallback)
        # An inherited route re-resolves from the parent, which may have switched provider since: its transcript
        # must not continue on another backend (or send another provider's key to its endpoint).
        if expect_endpoint is not None and endpoint_identity(rt["provider"], rt["base_url"]) != tuple(expect_endpoint):
            raise ValueError(
                f"Subagent '{subagent_id}' ran on provider '{expect_endpoint[0]}', and its route now resolves to "
                f"provider '{rt['provider']}' or a different endpoint (the parent switched since), so its "
                "conversation cannot continue on the same backend. Spawn a new task instead."
            )
        if override_service_tier:
            rt["service_tier"] = override_service_tier
        if override_request_overrides is not None:
            # honored whenever set, incl. the inherit branch where
            # _resolve_delegation_credentials already merged OVER the parent's
            request_overrides = dict(override_request_overrides)
        else:
            request_overrides = {} if override_provider else dict(getattr(parent_agent, "request_overrides", {}) or {})
        parent_sid = getattr(parent_agent, "session_id", None)
        child_session_db = _open_child_session_db(parent_agent)
        # Children run provider-less. Under compression.checkpoint_required the child arms the same gate
        # (read inside the delegated profile scope, as the child reads it) and would die at its first
        # compaction, so it inherits the provider, scoped as a fork. Cost: one initialize() per spawn.
        from agent.conversation_compression_checkpoint import checkpoint_required_from_config

        child_checkpoint_required = checkpoint_required_from_config()
        with delegated_child_context():
            try:
                child = AIAgent(
                    **rt, max_iterations=max_iterations, prefill_messages=getattr(parent_agent, "prefill_messages", None),
                    enabled_toolsets=child_toolsets, disabled_toolsets=child_disabled_toolsets, quiet_mode=True,
                    ephemeral_system_prompt=child_prompt, log_prefix=f"[subagent-{task_index}]", platform="subagent",
                    side_agent=True,
                    skip_context_files=True, skip_memory=not child_checkpoint_required,
                    memory_agent_context="subagent", clarify_callback=None,
                    thinking_callback=(
                        (lambda text: _safe_progress(child_progress_cb, "_thinking", text) if text else None)
                        if child_progress_cb else None
                    ),
                    session_db=child_session_db, parent_session_id=parent_sid, request_overrides=request_overrides,
                    session_id=session_id or getattr(child_session_db, "reserved_session_id", None),
                    tool_progress_callback=child_progress_cb,
                    iteration_budget=None,  # fresh budget per subagent
                    # A profile route carries that profile's identity (its SOUL.md under the bound home).
                    **({"load_soul_identity": True} if profile_home is not None else {}),
                )
            except BaseException:
                # No child close() will ever run: release the dedicated handle here.
                if child_session_db is not None:
                    with _quiet(None):
                        from hermes_state_registry import release_or_close
                        release_or_close(child_session_db)
                raise
        # Shared pool lets children rotate credentials on rate limits. A profile child loads ITS profile's pool
        # (inside the scope) and never shares the launching parent's.
        child_pool = _resolve_child_credential_pool(
            rt["provider"], None if profile_home is not None else parent_agent, rt["base_url"],
            effective_requested_provider=rt.get("requested_provider"),
        )
    child._print_fn = getattr(parent_agent, "_print_fn", None)
    _apply_child_cache_ttl(child)
    if child_session_db is not None:
        child._owns_session_db = True  # released by the child's close(), never by the parent
    _reserve_child_transcript(child)
    # Ownership transfer for the dedicated handle: the child's close() must release it (nothing else holds a
    # reference), and no parent teardown can close it out from under a background child (#81267).
    child_session_ref["session_id"] = getattr(child, "session_id", "") or ""
    child._progress_identity_ref = child_session_ref
    # WB-1309: the relay was made before the runtime was resolved (model_profile, delegation
    # provider, delegation.auto) — every relayed event names the model and provider the child got.
    if child_progress_cb is not None:
        for _name in ("model", "provider"):
            _value = getattr(child, _name, None)
            if isinstance(_value, str) and _value:
                setattr(child_progress_cb, _name, _value)
    child._delegate_depth, child._delegate_role = child_depth, effective_role  # post-degrade role
    # Plugins see one conversation per delegation tree.
    from agent.prompt_cache_scope import conversation_id, sibling_cache_scope
    child._inherited_conversation_id = conversation_id(parent_agent)
    child._delegate_context = context  # rides the first user turn, not the system prompt
    child._inherited_cache_scope = sibling_cache_scope(parent_agent)
    child._subagent_id, child._parent_subagent_id = subagent_id, parent_subagent_id
    _apply_child_compression_cap(child, delegation_cfg)
    # Ownership chain for action=list/steer/stop; weakref so a finished parent
    # can be collected while a detached child record lingers in the registry.
    try:
        child._delegate_parent_ref = weakref.ref(parent_agent)
    except TypeError:
        child._delegate_parent_ref = None  # non-weakref-able test doubles
    # Sidebar marker: subagent sessions stay out of session pickers even when a
    # parent delete orphans them (mirrors /branch's ``_branched_from``). The
    # subagent_id lets a viewer find the stored transcript once the live registry
    # has forgotten the child (``delegate_tool_sessions``).
    if parent_sid and getattr(child, "_session_init_model_config", None) is not None:
        from tools.delegate_tool_sessions import SUBAGENT_ID_KEY
        child._session_init_model_config["_delegate_from"] = parent_sid
        child._session_init_model_config[SUBAGENT_ID_KEY] = subagent_id
    child._delegate_profile_home = profile_home  # _ChildRun.await_child runs the conversation in this scope
    child._delegate_resume = {  # for action='continue'
        "goal": goal, "context": context, "toolsets": list(child_toolsets),
        "endpoint": endpoint_identity(rt["provider"], rt["base_url"]),  # a digest: the URL may carry a key
    }
    if child_pool is not None:
        child._credential_pool = child_pool

    if attach_to_parent:
        _attach_child(parent_agent, child)  # interrupt propagation
    # spawn_requested now — the child may queue for seconds when the pool is
    # saturated — then the subagent_start lifecycle hook.
    _safe_progress(child_progress_cb, "subagent.spawn_requested", preview=goal)
    with _quiet("subagent_start hook invocation failed", exc_info=True):
        from hermes_cli.lifecycle import invoke_hook as _invoke_hook
        _invoke_hook(
            "subagent_start", parent_session_id=parent_sid,
            parent_turn_id=getattr(parent_agent, "_current_turn_id", "") or "", parent_subagent_id=parent_subagent_id,
            child_session_id=getattr(child, "session_id", None), child_subagent_id=subagent_id,
            child_role=effective_role, child_goal=goal,
        )
    return child

def _run_single_child(
    task_index: int, goal: str, child=None, parent_agent=None, *, owner_session_id: Optional[str] = None,
    owner_transport: Any = None, owner_session_record: Any = None, **_kwargs,
) -> dict[str, Any]:
    """Run a pre-built child agent (called from a worker thread) and return its result entry.

    Contract, derived from the child's structured completion fields:
      status      ∈ {completed, interrupted, failed} — a structured failure
                    (failed=True / non-empty error) or an invalid terminal state
                    is "failed" even when a summary exists.
      exit_reason ∈ {completed, max_iterations, interrupted, error} —
                    "max_iterations" only for genuine budget exhaustion
                    (completed=False with no failure fields), never for errors.
      truncated   == (exit_reason == "max_iterations").

    * ``"completed"``       — normal finish. See #97655.
    """
    child_progress_cb = getattr(child, "tool_progress_callback", None)
    try:
        child_pool, leased_cred_id = _lease_child_credential(child)
        # Heartbeat keeps the parent's _last_activity_ts moving so the gateway inactivity timeout doesn't fire while
        # the child works; once the child looks stale (see _HEARTBEAT_STALE_CYCLES_*) it also ends await_child's wait.
        heartbeat = _Heartbeat(child, parent_agent, task_index)
        # TUI/RPC registry entry (kill/pause/status by subagent_id); None for test
        # doubles without a stable id. Unregistered in the finally block.
        _subagent_id = _register_child(
            child, parent_agent, goal, owner_session_id=owner_session_id, owner_transport=owner_transport,
            owner_session_record=owner_session_record,
        )
    except BaseException:
        # Nothing below runs, so a continued child's durable claim is handed back here.
        from tools.delegate_tool_resumable import release_unstarted
        release_unstarted(child)
        raise
    run = _ChildRun(child, parent_agent, task_index, goal, _subagent_id, child_progress_cb, heartbeat=heartbeat)
    # Set when a timed-out Future still owns the child: closing it from this
    # thread before the worker settles races the conversation's finally path.
    _child_close_deferred = False
    try:
        heartbeat.start()
        _safe_progress(child_progress_cb, "subagent.start", preview=goal)
        run.seed_workspace()
        if isinstance(cancelled := getattr(child, "_delegate_auto_cancelled", None), str):  # the parent's stop won
            run.worktree_info = None  # still the parent's to keep or release; finalizing it here could prune it
            # Never ran: not a terminal outcome. A cancel reports nothing; a failed start stays owed (next attempt or
            # its give-up is the one report). ``unstarted_auto`` keeps the completion silent, ledger included.
            entry = {**_fabricated_entry(task_index, "interrupted", cancelled, child), "unstarted_auto": True}
            return run.settle(run.finish_failed(entry, run.close_steering(), preview=cancelled, summary=cancelled))
        result, failure_entry, _child_close_deferred = run.await_child()
        if failure_entry is not None:
            return run.settle(failure_entry)
        run.turn_exit_reason = result.get("turn_exit_reason") if isinstance(result, dict) else None

        schema = _validate_child_output_schema(child, result, task_index, run.child_task_id, run.relay_text)
        _merge_late_steer(result, _subagent_id, child)
        # Flush any remaining batched progress to gateway
        if child_progress_cb and hasattr(child_progress_cb, "_flush"):
            with _quiet("Progress callback flush failed: %s"):
                child_progress_cb._flush()

        duration = run.elapsed()
        entry = _build_result_entry(child, result, task_index, duration, schema)
        run.append_sibling_write_reminder(entry)
        run.account_background_processes(entry)
        run.emit_complete(result, entry, duration)
        return run.settle(run.attach_worktree(entry))
    except Exception as exc:
        # Close steer acceptance before any completion callback (see _merge_late_steer).
        _late_pending_steer = run.close_steering()
        logging.exception(f"[subagent-{task_index}] failed")
        # Entry status "error" (contract), progress event status "failed" (UI vocabulary).
        return run.settle(run.finish_failed(
            _fabricated_entry(task_index, "error", str(exc), child, run.elapsed()), _late_pending_steer,
            preview=str(exc), summary=str(exc), status="failed",
        ))
    finally:
        run.cleanup(heartbeat=heartbeat, child_pool=child_pool, leased_cred_id=leased_cred_id, close_deferred=_child_close_deferred)


def _credential_overrides(creds: dict[str, Any], routing_cfg: dict[str, Any]) -> dict[str, Any]:
    """``_build_child_agent`` override kwargs for a resolved credential bundle (delegate_task and the lifecycle API)."""
    return {
        "override_provider": creds["provider"], "override_base_url": creds["base_url"],
        "override_api_key": creds["api_key"], "override_api_mode": creds["api_mode"],
        "override_request_overrides": creds.get("request_overrides"),
        "override_acp_command": creds.get("command"),
        "override_acp_args": creds.get("args"),
        "override_service_tier": creds.get("service_tier"),
        "routing_cfg": routing_cfg,
    }


# fork: werkbank (WB-1211) — older name of the same helper (delegation_auto and tests import it).
_child_overrides = _credential_overrides


def _route_overrides(route: Any) -> dict[str, Any]:
    """``_build_child_agent`` kwargs for one task route (``tools.delegate_tool_routes.TaskRoute``)."""
    return {
        **_credential_overrides(route.creds, route.routing_cfg),
        "override_reasoning_effort": route.reasoning_effort, "profile_home": route.profile_home,
    }


# fork: werkbank (WB-1211/1260) — task keys of delegation.models / delegation.auto. They are core keys of this
# fork, not delegation-provider parameters: stripped before upstream's backend routing (which refuses keys it
# does not declare) and applied on top of the default backend's routes by ``_apply_model_profiles``.
_FORK_TASK_KEYS = ("model_profile", "schwierigkeit", "vertraulich")


def _without_fork_task_keys(task_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in t.items() if k not in _FORK_TASK_KEYS} if isinstance(t, dict) else t for t in task_list]


def _fork_task_route(route: dict[str, Any], backend: str = "default") -> Any:
    """A ``delegation.models`` route (``{"name", "creds", "routing_cfg", "reasoning_cfg"}``) as the
    :class:`TaskRoute` child construction consumes. Its reasoning rides ``reasoning_cfg`` (see ``_build_children``)."""
    from tools.delegate_tool_routes import TaskRoute
    return TaskRoute(route["creds"], route["routing_cfg"], None, None, None, backend)


def _apply_model_profiles(task_list: list[dict[str, Any]], cfg: dict[str, Any], parent_agent: Any,
                          routes: list[Any]) -> tuple[list[Any], Optional[list], Optional[str]]:
    """``(routes, task_routes, error)``: ``tasks[].model_profile`` / ``delegation.auto`` (WB-1211/1260) replace the
    default backend's route per task. Another ``delegation.backend`` owns its routes alone: a task asking for
    ``model_profile`` there is a tool error, never a silent drop."""
    asked = any(isinstance(t, dict) and t.get("model_profile") is not None for t in task_list)
    if not routes or any(r.backend != "default" for r in routes):
        if asked:
            return routes, None, ("model_profile needs delegation.backend 'default' (delegation.models); "
                                  "this session's delegation backend routes tasks itself.")
        return routes, None, None
    base = next((r for r in routes if not r.error), None)
    task_routes, err = _resolve_task_model_profiles(task_list, cfg, parent_agent, base.creds if base else None)
    if err:
        return routes, None, err
    if not any(task_routes):
        return routes, None, None
    merged = []
    for r, fr in zip(routes, task_routes):
        if fr is not None and r.error:
            _release_auto_slots([fr])  # refused task (e.g. a waiting duplicate): its planned trial slot goes back
        merged.append(r if fr is None or r.error else _fork_task_route(fr, r.backend))
    return merged, task_routes, None


def _resolve_task_model_profiles(
    task_list: List[Dict[str, Any]], cfg: Dict[str, Any], parent_agent, creds: Optional[Dict[str, Any]] = None,
) -> tuple[List[Optional[Dict[str, Any]]], Optional[str]]:
    """Per-task route for ``tasks[].model_profile`` (WB-1211): ``([route_or_None, ...], None)`` or ``([], error)``.

    A route is ``{"name", "creds", "routing_cfg", "reasoning_cfg"}``. The profile is resolved by the same
    ``_resolve_delegation_credentials`` as ``delegation.provider``/``base_url`` and is the routing owner of the
    child (fallback chain: pinned profile → only its own ``fallback_providers``; ``{}`` → parent's, like any
    unpinned child). Unknown names and unresolvable profiles fail the whole call before any child spawns —
    never a silent fallback onto another model. Tasks without a profile get None (today's route).

    ``model_profile: "auto"`` (WB-1260, only with ``delegation.auto``) picks the profile by difficulty, trial
    profiles first (see ``tools.delegation_auto``); such a route also carries an ``"auto"`` dict. A task with
    ``vertraulich: true`` (or a vertraulich delegating agent) never runs on a trial route (explicit profile,
    call-wide pin or inherited parent); trial = WB-1216 policy plus every ``delegation.auto.bevorzugt`` route."""
    from tools import delegation_auto as _auto
    auto_cfg = _auto.get_auto_config(cfg)
    std_auto = _auto.standard_auto(auto_cfg)
    if not std_auto and not any(isinstance(t, dict) and t.get("model_profile") is not None for t in task_list):
        routes: List[Optional[Dict[str, Any]]] = [None] * len(task_list)
    else:
        routes, err = _resolve_profile_routes(task_list, cfg, parent_agent, auto_cfg, std_auto)
        if err:
            return [], err
    _, is_trial = _confidential_plan(task_list, cfg, parent_agent)
    err = _confidential_route_error(task_list, routes, creds, parent_agent, is_trial)
    if err:
        _release_auto_slots(routes)
        return [], err
    return routes, None


def _confidential_plan(task_list, cfg, parent_agent) -> tuple[List[bool], Callable[..., bool]]:
    """``([vertraulich per task], is_trial)``: a task is vertraulich by its own flag or because the delegating
    agent is a child of a vertraulich task (grandchildren inherit); ``is_trial(provider, base_url, model)``."""
    from tools import delegation_auto as _auto
    flags = [_auto.is_confidential(t, parent_agent) for t in task_list]
    return flags, _auto.trial_route_check(_auto.get_auto_config(cfg), _get_model_profiles(cfg))


def _resolve_profile_routes(task_list, cfg, parent_agent, auto_cfg, std_auto):
    from tools import delegation_auto as _auto
    profiles = _get_model_profiles(cfg)
    resolved: Dict[str, Dict[str, Any]] = {}
    routes: List[Optional[Dict[str, Any]]] = []

    def _route(name: str) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
        if name not in resolved:
            profile = profiles[name]
            try:
                creds = _resolve_delegation_credentials(profile, parent_agent)
            except ValueError as exc:
                return None, f"model_profile {name!r}: {exc}"
            resolved[name] = {
                "name": name, "creds": creds, "routing_cfg": profile,
                "reasoning_cfg": profile if "reasoning_effort" in profile else None,
            }
        return resolved[name], None

    auto_checked = False
    for i, t in enumerate(task_list):
        raw = t.get("model_profile")
        if raw is None and std_auto:
            raw = _auto.AUTO_PROFILE
        if raw is None:
            routes.append(None)
            continue
        name = raw.strip() if isinstance(raw, str) else ""
        if not name:
            _release_auto_slots(routes)
            return [], f"Task {i} 'model_profile' must be a profile name (string)."
        if name == _auto.AUTO_PROFILE and auto_cfg and name not in profiles:
            if not auto_checked:
                err = _auto.validate_auto_config(auto_cfg, profiles)
                if err:
                    return [], err
                auto_checked = True
            route, err = _plan_auto_route(i, t, auto_cfg, _route, parent_agent)
            if err:
                _release_auto_slots(routes)
                return [], err
            routes.append(route)
            continue
        if not profiles:
            return [], (
                f"Task {i} asks for model_profile {name!r}, but delegation.models is not configured. "
                "Drop model_profile or define the profile in config.yaml."
            )
        if name not in profiles:
            _release_auto_slots(routes)
            return [], (
                f"Task {i} has unknown model_profile {name!r}. "
                f"Configured profiles (delegation.models): {', '.join(profiles)}."
            )
        route, err = _route(name)
        if err:
            _release_auto_slots(routes)
            return [], err
        routes.append(route)
    return routes, None


def _plan_auto_route(i: int, task: Dict[str, Any], auto_cfg: Dict[str, Any], resolve_route, parent_agent=None):
    """Route for one ``model_profile: "auto"`` task: the stage profile, or a healthy trial profile first."""
    from tools import delegation_auto as _auto
    stufe, quelle, err = _auto.task_stage(task)
    if err:
        return None, f"Task {i} {err}"
    base, err = resolve_route(str(auto_cfg[stufe]).strip())
    if err:
        return None, err
    chosen, trial, slot, hinweis = base, None, None, None
    trials = _auto.trial_profiles(auto_cfg)
    if trials and stufe not in _auto.trial_stages(auto_cfg):
        hinweis = f"Stufe {stufe} nicht in delegation.auto.fuer"
    elif trials and _auto.is_confidential(task, parent_agent):
        hinweis = "vertraulich: kein Trial"
    elif trials:
        cooldown_s = _auto.cooldown_seconds(auto_cfg)
        for tname in trials:
            t_route, t_err = resolve_route(tname)
            reason = (
                (f"Trial {tname} nicht auflösbar: {t_err}" if t_err else None)
                or _auto.trial_cooldown_reason(tname, cooldown_s)
                or _auto.side_tasks_refusal(t_route["creds"].get("provider"), t_route["creds"].get("base_url"))
                or _auto.pool_refusal(t_route["creds"].get("provider") or "", t_route["creds"].get("model"), cooldown_s)
            )
            if reason is None:
                limit = _auto.trial_parallel(auto_cfg)
                slot = _auto.try_acquire_slot(tname, limit)
                if slot is None:
                    reason = f"Trial {tname}: delegation.auto.trial_parallel={limit} erreicht"
            if reason is None:
                chosen, trial = t_route, tname
                break
            hinweis = reason
        if trial is not None:
            hinweis = None
    auto = {"stufe": stufe, "quelle": quelle, "hinweis": hinweis, "trial": trial, "slot": slot,
            "fallback": base if trial is not None else None}
    return {**chosen, "auto": auto}, None


def _release_auto_slots(routes) -> None:
    """Give back trial slots planned for a call that will not run its children."""
    from tools import delegation_auto as _auto
    for route in routes or []:
        auto = route.get("auto") if isinstance(route, dict) else None
        if isinstance(auto, dict) and auto.get("slot") is not None:
            _auto.release_slot(auto.get("trial"), auto.get("slot"))
            auto["slot"] = None


def _confidential_route_error(task_list, routes, creds, parent_agent, is_trial) -> Optional[str]:
    """A vertraulich task never runs on a trial PRIMARY route, whoever picked it (its fallback chain is
    filtered at child construction, see ``_build_children``)."""
    from tools import delegation_auto as _auto
    for i, t in enumerate(task_list):
        if not _auto.is_confidential(t, parent_agent):
            continue
        route = routes[i] if i < len(routes) else None
        bundle = (route or {}).get("creds") or creds or {}
        provider, base_url, model = bundle.get("provider"), bundle.get("base_url"), bundle.get("model")
        if not provider and not base_url:
            provider, base_url = getattr(parent_agent, "provider", None), getattr(parent_agent, "base_url", None)
            model = model or getattr(parent_agent, "model", None)
        if is_trial(provider, base_url, model):
            return (f"Task {i} is vertraulich (own flag or a vertraulich parent task) but would run on the trial route "
                    f"({provider or base_url}). Pick a non-trial model_profile (or 'auto').")
    return None



def _build_children(
    task_list: list[dict[str, Any]], task_schemas: list[Optional[dict[str, Any]]], routes: list[Any], *,
    top_role: str, max_iterations: int, parent_agent,
    live_deleg_id: Optional[str], live_writers: list, task_images: Optional[list[Optional[list[str]]]] = None,
    rebuild: Optional[list[dict[str, Any]]] = None,
    task_routes: Optional[list[Optional[dict[str, Any]]]] = None, transparent: bool = False,
    confidential: Optional[list[bool]] = None, is_trial: Optional[Callable[..., bool]] = None,
) -> tuple[list[tuple], Optional[str]]:
    """Build every child on the main thread (construction is not thread-safe), each on its task's route;
    ``(children, None)`` or ``([], error)`` on an explicit-pin preflight failure. ``rebuild`` (action='continue')
    gives per-task builder kwargs (toolsets, model, subagent_id, session_id) that replace the spawn defaults.
    fork (WB-1211/1260): ``task_routes[i]`` (from ``_apply_model_profiles``) is the delegation.models route of task
    i (its profile name, reasoning and delegation.auto plan); ``transparent`` (delegation.auto configured): every
    result entry names model + provider; ``confidential[i]`` (vertraulich): the child's fallback chain loses every
    ``is_trial`` entry and the child is marked ``_delegate_confidential`` so its own children inherit the flag."""
    from tools.delegation_output_schema import append_output_contract
    children = []
    for i, t in enumerate(task_list):
        route = routes[i]
        if route.error:
            continue  # refused by its backend: no child; its result entry is the refusal
        _route = task_routes[i] if task_routes and i < len(task_routes) else None
        _task_schema = task_schemas[i] if i < len(task_schemas) else None
        _child_context = t.get("context")
        if _task_schema is not None:
            _child_context = append_output_contract(_child_context, _task_schema)
        _t_images = task_images[i] if task_images and i < len(task_images) else None
        _writer = live_writers[i] if i < len(live_writers) else None
        _conf = bool(confidential and i < len(confidential) and confidential[i])

        def _make(fork_route, *, fallback_von=None, i=i, t=t, ctx=_child_context, schema=_task_schema,
                  images=_t_images, writer=_writer, conf=_conf, route=route, **extra):
            if conf and is_trial is not None:
                extra["drop_fallback"] = is_trial
            task_route = _fork_task_route(fork_route, route.backend) if fork_route else route
            reasoning = fork_route.get("reasoning_cfg") if fork_route else None
            child = _build_child_preserving_parent_tools(
                task_index=i, goal=t["goal"], context=ctx, max_iterations=max_iterations,
                task_count=len(task_list), parent_agent=parent_agent, role=_normalize_role(t.get("role") or top_role),
                **_route_overrides(task_route),
                **({"reasoning_cfg": reasoning} if reasoning is not None else {}),
                # A spawn always inherits the parent's toolsets; a continued child keeps its own.
                **{"toolsets": None, "model": task_route.creds["model"], **(rebuild[i] if rebuild else {}), **extra},
            )
            pin_child_service_tier(child, task_route.creds)
            if isinstance(getattr(child, "_delegate_resume", None), dict):
                child._delegate_resume["route"] = task_route
            if task_route.report() is not None:
                child._delegate_route = task_route.report()
            _decorate_child(child, i, fork_route, schema, images, writer, live_deleg_id, fallback_von=fallback_von)
            if transparent:
                child._delegate_transparent = True
            if conf:
                child._delegate_confidential = True
            return child

        try:
            child = _make(_route)
        except ValueError as exc:
            # An owner refusal can land mid-batch: the siblings built so far hold reservations.
            for _, _, built in children:
                _detach_child(parent_agent, built)
                _close_child(built, "Failed to close child after a refused sibling")
            return [], str(exc)
        _auto = _route.get("auto") if isinstance(_route, dict) else None
        if isinstance(_auto, dict):
            _fb = _auto.get("fallback")
            child._delegate_auto = {
                **{k: v for k, v in _auto.items() if k != "fallback"},
                "rebuild": (lambda _fb=_fb, _make=_make, _from=_auto.get("trial"), **kw: _make(_fb, fallback_von=_from, **kw))
                if _fb else None,
            }
        children.append((i, t, child))
    return children, None


def _decorate_child(child, i, route, schema, images, writer, live_deleg_id, *, fallback_von=None) -> None:
    """Per-task attachments of a freshly built child: profile name, output schema, images, live transcript tee."""
    from tools.delegation_live_log import wrap_progress_callback
    if route:
        child._delegate_model_profile = route["name"]
    if schema is not None:
        with _quiet("Could not attach output schema to child %d", i):
            child._delegate_output_schema = schema
    # Validated per-task images; absent on image-less tasks, which keep the text-only goal turn.
    if images:
        with _quiet("Could not attach images to child %d", i):
            child._delegate_images = images
    # Tee progress events into the live transcript (wrapper keeps the
    # _flush contract and swallows writer failures).
    if writer is not None:
        child.tool_progress_callback = wrap_progress_callback(getattr(child, "tool_progress_callback", None), writer)
        child._live_transcript_path = str(writer.path)
        if route:
            # The model the child was actually built with (resolved profile, or the parent's for `{}`).
            with _quiet("Could not note model in live transcript %d", i):
                writer.event("model", f"{getattr(child, 'model', None) or '?'} via "
                             f"{getattr(child, 'provider', None) or '?'} (model_profile: {route['name']})"
                             + (f" (fallback_von: {fallback_von})" if fallback_von else ""))
    if live_deleg_id:
        setattr(child, "_delegation_id", live_deleg_id)
        _ident_ref = getattr(child, "_progress_identity_ref", None)
        if isinstance(_ident_ref, dict):
            _ident_ref["delegation_id"] = live_deleg_id



def _routes_for(task_list: list[dict[str, Any]], cfg: dict[str, Any], credentials_cfg: Optional[dict[str, Any]],
                parent_agent: Any) -> tuple[list[Any], Optional[str]]:
    """Per-task routes: an internal caller's explicit ``credentials_cfg`` (e.g. /review → auxiliary.review) owns
    every task's route; otherwise the active delegation provider decides each one."""
    from tools.delegate_tool_routes import resolve_task_routes, route_for_config
    if credentials_cfg is None:
        return resolve_task_routes(_without_fork_task_keys(task_list), cfg, parent_agent)
    try:
        route = route_for_config(credentials_cfg, parent_agent)
    except ValueError as exc:
        return [], str(exc)
    return [route] * len(task_list), None


def _settle_refused_transcripts(refused: list[dict[str, Any]], live_deleg_id: Optional[str], live_writers: list,
                                live_home: Any) -> None:
    from tools.delegation_live_log import update_manifest_statuses
    for entry in refused:
        _writer = live_writers[entry["task_index"]] if entry["task_index"] < len(live_writers) else None
        if _writer is not None:
            with _quiet("Live transcript finalize failed", exc_info=True):
                _writer.finalize(entry)
    update_manifest_statuses(live_deleg_id, refused, home=live_home, completed=False)


def _oneshot_spawn_budget(parent_agent: Any, requested: int) -> Optional[str]:
    """Charge *requested* children against the finite one-shot session's total (delegation.oneshot_max_children);
    the error text tells the model to do the work inline. Interactive and gateway sessions are never charged."""
    from agent.oneshot_footprint import is_single_query_session
    if not is_single_query_session():
        return None
    cap = _get_oneshot_max_children()
    if cap <= 0:
        return None
    spent = getattr(parent_agent, "_oneshot_children_spawned", 0)
    if spent + requested > cap:
        return (
            f"Delegation budget for this one-shot run is exhausted ({spent}/{cap} subagents used; "
            f"delegation.oneshot_max_children). Do the remaining work yourself in this session — reviewing "
            f"your own diff and running the tests inline is expected here, not a delegated review."
        )
    parent_agent._oneshot_children_spawned = spent + requested
    return None


def delegate_task(
    goal: Optional[str] = None, context: Optional[str] = None, tasks: Optional[list[dict[str, Any]]] = None,
    max_iterations: Optional[int] = None, role: Optional[str] = None, background: Optional[bool] = None,
    output_schema: Optional[dict[str, Any]] = None, images: Optional[list[str]] = None, action: Optional[str] = None,
    subagent_id: Optional[str] = None, message: Optional[str] = None, parent_agent=None,
    credentials_cfg: Optional[dict[str, Any]] = None,
) -> str:
    """Spawn child agents (single ``goal`` or ``tasks=[...]`` batch) or control running ones. ``action``
    list/steer/stop run synchronously and bypass the pause gate, depth limit and async dispatch. ``role`` is legacy
    (per-task beats top-level; capability is depth-derived). Returns JSON with one results entry per task, or a
    dispatch handle when running in the background."""
    if parent_agent is None:
        return tool_error("delegate_task requires a parent agent context.")
    from tools.hosted_tool_policy import host_feature_refusal
    if refusal := host_feature_refusal("delegation", "delegate_task"):  # /review reaches here outside a tool call
        return tool_error(refusal)

    normalized_action = (action or "").strip().lower()
    if normalized_action == "continue":
        from tools.delegate_tool_continue import continue_subagent
        return continue_subagent(subagent_id, message, parent_agent, background=is_truthy_value(background, default=False))
    if normalized_action in _CONTROL_ACTIONS:
        return _handle_control_action(normalized_action, subagent_id, message, parent_agent)
    if normalized_action and normalized_action != "spawn":
        return tool_error(f"Unknown action '{action}'. Use spawn (default), list, steer, stop, or continue.")

    # Operator kill switch (TUI / delegation.pause RPC): blocks NEW spawns only.
    if is_spawn_paused():
        return tool_error(
            "Delegation spawning is paused. Clear the pause via the TUI "
            "(`p` in /agents) or the `delegation.pause` RPC before retrying."
        )

    top_role = _normalize_role(role)
    # background applies to single tasks AND batches: a batch is ONE async unit
    # that joins on every child and re-enters as a single consolidated message.
    background = is_truthy_value(background, default=False) if background is not None else False

    depth = getattr(parent_agent, "_delegate_depth", 0)
    max_spawn = _get_max_spawn_depth()
    if depth >= max_spawn:
        return tool_error(
            f"Delegation depth limit reached (depth={depth}, max_spawn_depth={max_spawn}). Raise "
            f"delegation.max_spawn_depth in config.yaml if deeper nesting is required (no hard ceiling, but each level "
            f"multiplies API cost)."
        )

    cfg = delegate_tool_config._load_config()
    default_max_iter = cfg.get("max_iterations", DEFAULT_MAX_ITERATIONS)
    # Caller-supplied max_iterations is ignored: the config value is authoritative
    # so budgets stay predictable (kwarg kept for internal callers/tests).
    if max_iterations is not None and max_iterations != default_max_iter:
        logger.debug(
            "delegate_task: ignoring caller-supplied max_iterations=%s; using delegation.max_iterations=%s from config",
            max_iterations, default_max_iter,
        )
    max_children = _get_max_concurrent_children()
    task_list, err = _normalize_task_list(goal, context, tasks, output_schema, top_role, max_children)
    if not err:
        task_schemas, err = _coerce_task_schemas(task_list, output_schema)
    if not err:
        task_images, err = _coerce_task_images(task_list, images)
    if not err:
        # One route per task from the active delegation provider (delegation.backend), or from credentials_cfg
        # (internal callers only, e.g. /review → auxiliary.review: a per-call routing owner shaped like the
        # delegation section, kept together with its fallback policy through child construction). Explicit-pin
        # preflight failures (e.g. pinned delegation.command missing from PATH) refuse the spawn loudly (#80450).
        routes, err = _routes_for(task_list, cfg, credentials_cfg, parent_agent)
    if err:
        return tool_error(err)
    from tools.delegate_tool_auto_resume import refuse_waiting_duplicates
    routes = refuse_waiting_duplicates(task_list, routes, parent_agent)
    # fork (WB-1211/1260): delegation.models / delegation.auto routes on top of the default backend's.
    task_routes = None
    if credentials_cfg is None:
        routes, task_routes, err = _apply_model_profiles(task_list, cfg, parent_agent, routes)
        if err:
            return tool_error(err)
    # Fail closed per task: a task its backend cannot route is refused alone (its entry carries the error); the call
    # is a tool error only when no task can run.
    runnable = [r for r in routes if not r.error]
    if not runnable:
        _release_auto_slots(task_routes)
        return tool_error(" ".join(dict.fromkeys(r.error for r in routes)))
    refused = [r.refused_entry(i) for i, r in enumerate(routes) if r.error]
    # Batch-level model/provider labels (transcript headers, completion block): blank when tasks took different
    # routes, so each child reports what it actually runs on.
    creds = runnable[0].creds if all(r.creds == runnable[0].creds for r in runnable) else dict.fromkeys(runnable[0].creds)
    # Trial slots planned above belong to this call until the batch owns its children; any early return or
    # exception on the way (budget, transcripts, build) gives them back (WB-1260).
    handed_over = False
    try:
        err = _oneshot_spawn_budget(parent_agent, len(runnable))
        if err:
            return tool_error(err)

        overall_start = time.monotonic()
        # Live transcripts: cache/delegation/live/<id>/task-<n>.log per task, a side channel with zero effect on message
        # content or prompt caching. Best-effort: on failure live_paths is empty and delegation proceeds.
        #
        # The transcripts' profile home is resolved from stable parent-owned
        # state (the parent's per-profile SessionDB path), NOT ambient
        # get_hermes_dir(): this thread may have crossed a raw threading.Thread
        # boundary that dropped the session's _HERMES_HOME_OVERRIDE ContextVar,
        # and process-wide HERMES_HOME is unstable under concurrent
        # multi-profile workers — either way transcripts could land in the
        # wrong profile (#91996). state.db sits directly under the home, so
        # its parent IS the home; None falls back to today's ambient resolve
        # (with a warning — that fallback is exactly the #91996 failure mode).
        _live_home = _parent_live_home(parent_agent)

        from tools.delegation_live_log import create_live_transcripts
        live_deleg_id, live_writers, live_paths = create_live_transcripts(
            task_list, context, model=creds.get("model"), provider=creds.get("provider"),
            home=_live_home,
            parent_session=getattr(parent_agent, "session_id", None),  # fork: werkbank (WB-1338)
        )
        if refused:  # settled before anything runs: transcripts and manifest show the refusal (async units skip them)
            _settle_refused_transcripts(refused, live_deleg_id, live_writers, _live_home)
        _announce_batch(parent_agent, len(task_list), live_deleg_id)
        origin = _capture_origin()

        from tools.delegation_auto import get_auto_config
        confidential, is_trial = _confidential_plan(task_list, cfg, parent_agent)
        children, err = _build_children(
            task_list, task_schemas, routes, top_role=top_role, max_iterations=default_max_iter,
            parent_agent=parent_agent, live_deleg_id=live_deleg_id,
            live_writers=live_writers, task_images=task_images, task_routes=task_routes,
            transparent=get_auto_config(cfg) is not None, confidential=confidential, is_trial=is_trial,
        )
        if err:
            return tool_error(err)
        batch = _Batch(
            task_list, children, parent_agent, creds, context, top_role, max_children,
            live_deleg_id, live_writers, live_paths, *origin, overall_start,
            live_home=_live_home, refused=refused,
        )
        handed_over = True
    finally:
        if not handed_over:
            _release_auto_slots(task_routes)
    return _run_batch(batch, background)


# ── OpenAI function-calling schema ──────────────────────────────────────────

def _build_top_level_description(*, independent_completions=None) -> str:
    """delegate_task description: ONLY guidance stated nowhere else in the schema
    (limits live in the 'tasks' parameter description, rebuilt per get_definitions())."""
    try:
        orchestration_available = _get_max_spawn_depth() >= 2 and _get_orchestrator_enabled()
    except Exception:
        orchestration_available = False
    # Mention recursion only where it's actually available. send_message is deliberately not named (gateway-internal
    # vocabulary); model_tools session-filters the list to tools the session has.
    if orchestration_available:
        restrictions_rule = (
            "- Children cannot call clarify, memory, or cronjob.\n"
            f"- Children can themselves delegate while depth remains (max_spawn_depth={_get_max_spawn_depth()}); the "
            "runtime derives this from depth automatically.\n"
        )
    else:
        restrictions_rule = "- Children cannot call delegate_task, clarify, memory, or cronjob.\n"
    from tools.delegate_tool_config import _get_independent_completions

    if independent_completions is None:
        independent_completions = _get_independent_completions()
    delivery = _DELIVERY_INDEPENDENT if independent_completions else _DELIVERY_JOINED
    return _DESCRIPTION_HEAD.format(delivery=delivery) + restrictions_rule + _DESCRIPTION_TAIL

# The independent variant states the dispatch-time choice and its cost: a parent that meant to answer once but left
# tasks ungrouped is woken per result and spends a filler turn on each.
_DELIVERY_JOINED = " (one message per call)"
_DELIVERY_INDEPENDENT = (
    ", one message per `group`. Choose at dispatch: if you will respond only once ALL tasks are done, give every "
    "task the same `group`; give a task its own `group` only when you will act on its result the moment it lands, "
    "because each separate result re-enters alone and costs a turn"
)

_DESCRIPTION_DELIVERY = (
    "Sessions without a later-result consumer (including one-shot CLI and cron) join parallel children "
    "and return results in this tool call. "
    "Otherwise runs in the background: dispatch returns live transcript paths and results re-enter "
    "as a new message when subagents finish{delivery}. Background results are delivered only "
    "BETWEEN your turns: finish whatever does not depend on them, then give a one-line status and END YOUR TURN. Never "
    "wait or poll on transcripts, artifact files, or CI for a child.\n\n"
)
_ONESHOT_DESCRIPTION_DELIVERY = "Parallel children are joined and their results return in this tool call.\n\n"
_DESCRIPTION_HEAD = (
    "Spawn isolated subagents. Each gets its own conversation, terminal session, and toolset, and only its final "
    "summary returns to you.\n\n"
    + _DESCRIPTION_DELIVERY +
    "USE FOR: reasoning-heavy subtasks, work that would flood your context, or independent parallel workstreams.\n"
    "DO NOT USE FOR (use these instead):\n"
    "- Mechanical multi-step work with no reasoning needed -> execute_code\n"
    "- A single tool call -> call the tool directly\n"
    "- Tasks needing user interaction -> subagents cannot ask questions\n"
    "- Durable work that must survive this session -> cronjob or terminal(background=True, notify=True); /stop, /new, "
    "or process exit halts running subagents (whole tree); each returns an 'interrupted' completion with partial output.\n\n"
    "RULES:\n"
    "- Children know nothing of this conversation: pass everything needed via 'context', including any required "
    "output language, tone, or style (e.g. \"respond in Chinese\").\n"
    "- Child summaries are SELF-REPORTS, not verified facts: a child claiming \"uploaded successfully\" or "
    "\"file written\" may be wrong. For external side effects (uploads, remote writes, publishing), require a "
    "verifiable handle (URL, ID, absolute path) and verify it yourself before telling the user the operation "
    "succeeded.\n"
    "- Children cannot close tracked work: a child asked to close it returns findings instead; "
    "the parent applies the transition.\n"
)
_DESCRIPTION_TAIL = (
    "- Children inherit the parent model unless pinned via delegation.provider / delegation.model in config.yaml."
)

def _build_tasks_param_description() -> str:
    """Compose the 'tasks' parameter description with current concurrency limit."""
    try:
        max_children = _get_max_concurrent_children()
    except Exception:
        max_children = _DEFAULT_MAX_CONCURRENT_CHILDREN
    return (
        f"One entry per subagent; several run in parallel, up to {max_children} for this user (set via "
        "delegation.max_concurrent_children). Required when spawning."
    )

def _build_dynamic_schema_overrides() -> dict:
    """Per-call schema overrides (ToolEntry.dynamic_schema_overrides): every
    get_definitions() pass rewrites the descriptions to the user's actual limits."""
    from tools.delegate_tool_config import _get_independent_completions

    independent_completions = _get_independent_completions()
    overrides_params = {**DELEGATE_TASK_SCHEMA["parameters"]}
    # Copy properties so the static schema dict is never mutated.
    overrides_params["properties"] = {k: dict(v) for k, v in DELEGATE_TASK_SCHEMA["parameters"]["properties"].items()}
    overrides_params["properties"]["tasks"]["description"] = _build_tasks_param_description()

    tasks = overrides_params["properties"]["tasks"]
    if independent_completions:
        tasks["items"] = {**tasks["items"], "required": ["goal", "group"]}
    else:
        tasks["items"] = {**tasks["items"], "properties": {
            k: v for k, v in tasks["items"]["properties"].items() if k != "group"
        }}

    # The active delegation provider's per-task parameters and guidance (delegation.backend; none for the
    # built-in default). Built from config with the rest of the definition, never per turn.
    from tools.delegate_tool_routes import schema_extension
    delegation_cfg = delegate_tool_config._load_config()
    extra_params, addendum = schema_extension(delegation_cfg)
    if extra_params:
        tasks = overrides_params["properties"]["tasks"]
        tasks["items"] = {**tasks["items"], "properties": {**tasks["items"]["properties"], **extra_params}}
    description = _build_top_level_description(independent_completions=independent_completions)
    if addendum:
        description = f"{description}\n{addendum}"
    # fork (WB-1211/1260): delegation.models / delegation.auto, only on the default backend (no provider params).
    profiles = _get_model_profiles(delegation_cfg) if not extra_params else {}
    if profiles:
        # Advertised only when configured: without delegation.models the schema stays byte-identical.
        from tools.delegation_auto import get_auto_config
        auto_cfg = get_auto_config(delegation_cfg)
        tasks = overrides_params["properties"]["tasks"]
        extra = {"model_profile": _model_profile_param(profiles, auto=auto_cfg is not None)}
        if auto_cfg is not None:
            extra.update(_auto_task_params())
        tasks["items"] = {**tasks["items"], "properties": {**tasks["items"]["properties"], **extra}}
        description += _DESCRIPTION_MODEL_PROFILE
        if auto_cfg is not None:
            description += _DESCRIPTION_AUTO
    return {"description": description, "parameters": overrides_params}


_DESCRIPTION_MODEL_PROFILE = (
    "\n- Per task, `model_profile` picks a configured model (see its description); omitted = the default above."
)


_DESCRIPTION_AUTO = (
    "\n- `model_profile: \"auto\"` picks the model by difficulty (`schwierigkeit`, else a fixed heuristic); "
    "mark tasks with private/customer data `vertraulich: true` (never sent to the free trial model)."
)


def _auto_task_params() -> dict:
    """tasks[].schwierigkeit / tasks[].vertraulich, offered only with delegation.auto (WB-1260)."""
    return {
        "schwierigkeit": _p(
            "string",
            "Optional difficulty for model_profile 'auto': leicht (lookup, listing, summary), mittel (normal "
            "implementation), schwer (review, security, architecture, long context). Omit = heuristic.",
            enum=["leicht", "mittel", "schwer"],
        ),
        "vertraulich": _p(
            "boolean",
            "true = this task carries private, customer or secret data and must never run on a trial endpoint.",
        ),
    }


def _model_profile_param(profiles: Dict[str, Dict[str, Any]], *, auto: bool = False) -> dict:
    """tasks[].model_profile: enum of the delegation.models names, each named with its model."""
    def _label(route: Dict[str, Any]) -> str:
        model = str(route.get("model") or "").strip()
        provider = str(route.get("provider") or "").strip()
        if not model and not provider:
            return "your own model"
        return f"{model or 'default model'}" + (f" via {provider}" if provider else "")
    choices = "; ".join(f"{name} = {_label(route)}" for name, route in profiles.items())
    names = list(profiles)
    if auto and "auto" not in profiles:
        choices += "; auto = chosen by difficulty (schwierigkeit), free trial model first where it fits"
        names.append("auto")
    return _p(
        "string",
        f"Optional model for THIS child, by profile name ({choices}). Omit to use the default subagent "
        "model. Unknown names are rejected.",
        enum=names,
    )

def _p(type_: str, description: str, **extra) -> dict:
    return {"type": type_, **extra, "description": description}

DELEGATE_TASK_SCHEMA = {
    "name": "delegate_task",
    # description / tasks.description are placeholders: the real text is built per get_definitions() call by
    # _build_dynamic_schema_overrides() so the model sees the user's actual max_concurrent_children / max_spawn_depth.
    # Lazy (not at import) so cli.CLI_CONFIG isn't forced to load before the test conftest redirects HERMES_HOME.
    "description": (
        "Spawn one or more subagents in isolated contexts. "
        "Description is rebuilt at every get_definitions() call to reflect the user's current delegation limits."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            # The handler also accepts the legacy single-goal shape (top-level `goal`/`context`/`output_schema`),
            # wrapped into a one-entry batch at dispatch, and a per-task `role` (legacy, ignored: capability is
            # depth-derived). Both unadvertised on purpose (old transcripts only); do not re-add. No maxItems — the
            # runtime limit (delegation.max_concurrent_children) is enforced with a clear error in delegate_task().
            "tasks": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "goal": _p(
                            "string",
                            "What this subagent should accomplish. Be specific and self-contained.",
                        ),
                        "context": _p(
                            "string",
                            "Background THIS child needs: file paths, error messages, constraints. Each child "
                            "sees only its own context — repeat shared background in every task that needs it.",
                        ),
                        "output_schema": _p(
                            "object",
                            "JSON Schema this child's final answer must validate against (told to the "
                            "child up front; parent validates with one bounded correction retry; result gains "
                            "schema_valid, plus schema_errors on failure — the child's raw text is still returned "
                            "as summary, never discarded). Keep it forgiving — require only fields you will read.",
                        ),
                        "images": _p(
                            "array",
                            "Images this child must SEE (max 8): local file paths or http(s) URLs — e.g. a "
                            "screenshot the user sent, a design mock, a chart. Vision-capable children receive the "
                            "pixels on their first turn; non-vision children get path hints for vision_analyze. Text "
                            "files do NOT belong here — put paths in 'context' instead.",
                            items={"type": "string"},
                        ),
                        "group": _p(
                            "string",
                            "Result-delivery bucket. Tasks sharing a group return together in ONE message once all of "
                            "them finish; a task with its own group returns alone when it finishes. Does not order "
                            "execution; if B needs A's output, dispatch B after A returns.",
                        ),
                    },
                    "required": ["goal"],
                },
                "description": "(rebuilt at get_definitions() time)",
            },
            # `background` (bool) is also accepted — DEPRECATED, ignored: top-level
            # delegations always run in the background. Unadvertised; do not re-add.
            "action": _p(
                "string",
                "Default 'spawn'. Live control of running children: "
                "'list' = ids/goals/status/transcripts; 'steer' = queue "
                "course-correction text into one child without stopping it; 'stop' = end one child "
                "early (partial result still returns); 'continue' = give a FINISHED child a follow-up: "
                "it resumes its own conversation and returns like a spawn. "
                "Control actions return immediately; tasks are ignored unless spawning.",
                enum=["spawn", "list", "steer", "stop", "continue"],
            ),
            "subagent_id": _p("string", "Required for action='steer'/'stop'/'continue' (ids from the spawn response or action='list')."),
            "message": _p(
                "string",
                "Required for action='steer': the course correction, appended to "
                "the child's next tool result mid-run. Be directive and specific. "
                "For 'continue': the child's next instruction.",
            ),
        },
        "required": [],
    },
}


_LIVE_CONTROL_PARAMS = frozenset({"action", "subagent_id", "message"})


def oneshot_delegate_function(function: dict) -> dict:
    """A built delegate_task definition minus live control and ``group``, for a one-shot or inline-gateway session
    (agent/oneshot_footprint.py): its children are joined inside the call, so ``action`` list/steer/stop never has a
    running child to reach, ``group`` never changes delivery, and the background-delivery paragraph never applies.
    The handler still accepts those arguments."""
    description = function.get("description") or ""
    for delivery in (_DELIVERY_INDEPENDENT, _DELIVERY_JOINED):
        description = description.replace(_DESCRIPTION_DELIVERY.format(delivery=delivery), _ONESHOT_DESCRIPTION_DELIVERY)
    params = function["parameters"]
    properties = {k: v for k, v in params["properties"].items() if k not in _LIVE_CONTROL_PARAMS}
    items = properties["tasks"]["items"]
    properties["tasks"] = {**properties["tasks"], "items": {
        **items, "properties": {k: v for k, v in items["properties"].items() if k != "group"},
        "required": [k for k in items["required"] if k != "group"],
    }}
    return {**function, "description": description, "parameters": {**params, "properties": properties}}


def session_joins_delegation(agent: Any) -> bool:
    """Whether *agent*'s top-level delegations join in the call because the ``delegate_task`` the model sees is the
    joined variant (a gateway session with ``delegation.gateway_mode`` inline). Dispatch follows the schema bytes,
    which ride the session's tools[] pin: a config change can never leave the model reading "results return in
    this tool call" while children detach, or the reverse. One-shot sessions keep their own fallback (and note)."""
    if getattr(agent, "_oneshot_session", None) is True:
        return False
    for tool in getattr(agent, "tools", None) or ():
        function = tool.get("function") if isinstance(tool, dict) else None
        if isinstance(function, dict) and function.get("name") == "delegate_task":
            return _ONESHOT_DESCRIPTION_DELIVERY in (function.get("description") or "")
    return False


def adopt_session_delegation_mode(agent: Any) -> None:
    """Re-freeze *agent*'s inline decision (``agent_joins_delegation``) from the ``delegate_task`` it carries once a
    fresh agent has restored its session's tools[] pin, so the pin is authoritative: a later rebuild from fresh
    definitions (compaction boundary, ``/reload-mcp``, Bot Chat refresh) derives the session's variant, not the one
    the current config would build."""
    tools = getattr(agent, "tools", None) or ()
    if any(isinstance(tool, dict) and (tool.get("function") or {}).get("name") == "delegate_task" for tool in tools):
        agent._delegation_inline = session_joins_delegation(agent)


# --- Registry ---
from tools.registry import registry, tool_error

def _model_background_value(args: dict, parent_agent=None) -> bool:
    """Background flag for the MODEL-facing dispatch path (registry fallback). Top-level delegations always run in the
    background — the model does not choose — for single tasks and fan-out batches alike (one async unit, one
    consolidated result); an orchestrator subagent (depth > 0) is the exception since it needs its workers' results
    within its own turn. The live path is ``run_agent._dispatch_delegate_task``; this mirrors it for the rare case
    the intercept is bypassed. Direct Python callers keep the synchronous default."""
    return not getattr(parent_agent, "_delegate_depth", 0) > 0

_MODEL_HIDDEN_TASK_FIELDS = {"acp_command", "acp_args"}

def _strip_model_hidden_task_fields(tasks: Any) -> Any:
    """Drop trusted-config-only task fields from model-supplied tasks (same list object back when nothing changed)."""
    if not isinstance(tasks, list) or not any(isinstance(t, dict) and _MODEL_HIDDEN_TASK_FIELDS & t.keys() for t in tasks):
        return tasks
    return [{k: v for k, v in t.items() if k not in _MODEL_HIDDEN_TASK_FIELDS} if isinstance(t, dict) else t for t in tasks]


registry.register(
    name="delegate_task",
    toolset="delegation",
    schema=DELEGATE_TASK_SCHEMA,
    handler=lambda args, **kw: delegate_task(
        goal=args.get("goal"), context=args.get("context"), tasks=_strip_model_hidden_task_fields(args.get("tasks")),
        max_iterations=args.get("max_iterations"), role=args.get("role"),
        background=_model_background_value(args, kw.get("parent_agent")), output_schema=args.get("output_schema"),
        images=args.get("images"), action=args.get("action"), subagent_id=args.get("subagent_id"), message=args.get("message"),
        parent_agent=kw.get("parent_agent"),
    ),
    check_fn=check_delegate_requirements,
    emoji="🔀",
    dynamic_schema_overrides=_build_dynamic_schema_overrides,
    # The single-task top-level shape, kept for old transcripts.
    compat_args=("goal", "context", "images", "max_iterations", "output_schema", "role"),
)
