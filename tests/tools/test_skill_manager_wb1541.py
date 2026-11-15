"""fork: werkbank (WB-1541) — skill_manage only for admins, one git commit per skill change.

Spec 2026-11-14 §3.5: subagents, Werkbank workers, Kanban workers and cron
runs are refused (fail-closed) with the hint to report the lesson under
„## Gelernt“; every successful change in a git skills root is one commit.
"""
import json
import subprocess
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from tools import skill_manager_admin
from tools.skill_manager_tool import skill_manage

SKILL = """\
---
name: {name}
description: Use when testing the WB-1541 gate. Short.
---

# {name}

Step 1: {step}
"""

MARKERS = ["HERMES_DELEGATED_CHILD_CONTEXT", "WERKBANK_RUN_ID", "WERKBANK_CAPABILITY",
           "HERMES_CRON_SESSION", "HERMES_KANBAN_TASK", "WERKBANK_TICKET_ID"]
_REAL_GATE = skill_manager_admin.gate_enabled


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in MARKERS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(skill_manager_admin, "gate_enabled", lambda: True)


@contextmanager
def _skills(root: Path):
    with patch("tools.skill_manager_tool.SKILLS_DIR", root), \
         patch("agent.skill_utils.get_all_skills_dirs", return_value=[root]):
        yield


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                          check=True).stdout


def _repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    (root / ".gitignore").write_text("/.*\n!/.gitignore\n", encoding="utf-8")
    _git(root, "add", ".gitignore")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return root


def _count(root):
    return int(_git(root, "rev-list", "--count", "HEAD").strip())


def _create(name="probe-skill", step="one"):
    return json.loads(skill_manage(action="create", name=name,
                                   content=SKILL.format(name=name, step=step)))


# ------------------------------------------------------------------ gate ---

@pytest.mark.parametrize("key,value,grund", [
    ("HERMES_DELEGATED_CHILD_CONTEXT", "/x/.hermes", "Subagent"),
    ("WERKBANK_RUN_ID", "run-1", "Werkbank-Worker"),
    ("WERKBANK_CAPABILITY", "tok", "Werkbank-Worker"),
    ("HERMES_CRON_SESSION", "1", "Cron"),
    ("HERMES_KANBAN_TASK", "t1", "Kanban"),
])
def test_non_admin_refused_with_gelernt_hint(tmp_path, monkeypatch, key, value, grund):
    monkeypatch.setenv(key, value)
    with _skills(tmp_path):
        out = _create()
    assert out["success"] is False and out.get("admin_only") is True
    assert "## Gelernt" in out["error"] and grund in out["error"]
    assert not (tmp_path / "probe-skill").exists()


def test_batch_refused_for_subagent(tmp_path, monkeypatch):
    monkeypatch.setenv("WERKBANK_RUN_ID", "run-1")
    with _skills(tmp_path):
        out = json.loads(skill_manage(action="", name="", operations=[
            {"action": "create", "name": "probe-skill",
             "content": SKILL.format(name="probe-skill", step="x")}]))
    assert out["success"] is False and "## Gelernt" in out["error"]
    assert not (tmp_path / "probe-skill").exists()


def test_in_process_delegate_child_refused(tmp_path):
    from agent.delegation_context import delegated_child_context
    with _skills(tmp_path), delegated_child_context():
        out = _create()
    assert out["success"] is False and "Subagent" in out["error"]


def test_role_check_error_fails_closed(tmp_path, monkeypatch):
    def boom():
        raise RuntimeError("kaputt")
    monkeypatch.setattr("agent.delegation_context.is_delegated_child_process_context", boom)
    with _skills(tmp_path):
        out = _create()
    assert out["success"] is False and "Rollenprüfung fehlgeschlagen" in out["error"]


def test_admin_session_may_write(tmp_path):
    with _skills(tmp_path):
        out = _create()
    assert out["success"] is True
    assert (tmp_path / "probe-skill" / "SKILL.md").is_file()


def test_switch_off_restores_upstream(tmp_path, monkeypatch):
    monkeypatch.setattr(skill_manager_admin, "gate_enabled", lambda: False)
    monkeypatch.setenv("WERKBANK_RUN_ID", "run-1")
    with _skills(tmp_path):
        assert _create()["success"] is True


def test_gate_default_on_without_config(monkeypatch):
    monkeypatch.setattr("agent.skill_utils._skills_cfg_get", lambda key: None)
    assert _REAL_GATE() is True
    monkeypatch.setattr("agent.skill_utils._skills_cfg_get", lambda key: False)
    assert _REAL_GATE() is False
    monkeypatch.setattr("agent.skill_utils._skills_cfg_get", lambda key: "off")
    assert _REAL_GATE() is False

    def boom(key):
        raise OSError("unlesbar")
    monkeypatch.setattr("agent.skill_utils._skills_cfg_get", boom)
    assert _REAL_GATE() is True


# ------------------------------------------------------------------- git ---

def test_each_change_is_one_commit(tmp_path, monkeypatch):
    root = _repo(tmp_path / "skills")
    monkeypatch.setenv("WERKBANK_TICKET_ID", "WB-77")
    with _skills(root):
        out = _create()
        assert out["success"] and out["git_commit"]["sha"]
        assert _count(root) == 2
        assert _git(root, "log", "-1", "--format=%s").strip() == "skill create: probe-skill"
        body = _git(root, "log", "-1", "--format=%B")
        assert "Skill: probe-skill" in body and "Ticket: WB-77" in body
        out = json.loads(skill_manage(action="patch", name="probe-skill",
                                      old_string="Step 1: one", new_string="Step 1: two"))
        assert out["success"] and _count(root) == 3
        assert "Step 1: two" in _git(root, "show", "HEAD:probe-skill/SKILL.md")
        out = json.loads(skill_manage(action="delete", name="probe-skill"))
        assert out["success"] and _count(root) == 4
        assert _git(root, "ls-tree", "-r", "--name-only", "HEAD").split() == [".gitignore"]
    assert _git(root, "status", "--porcelain").strip() == ""


def test_only_the_skill_dir_is_committed(tmp_path):
    root = _repo(tmp_path / "skills")
    (root / "stray.txt").write_text("not mine\n", encoding="utf-8")
    with _skills(root):
        assert _create()["success"]
    assert "stray.txt" not in _git(root, "ls-tree", "-r", "--name-only", "HEAD")


def test_batch_is_one_commit_and_rollback_none(tmp_path):
    root = _repo(tmp_path / "skills")
    ops = [{"action": "create", "name": n, "content": SKILL.format(name=n, step="s")}
           for n in ("alpha-skill", "beta-skill")]
    with _skills(root):
        out = json.loads(skill_manage(action="", name="", operations=ops))
        assert out["success"] and out["git_commit"]["sha"]
        assert _count(root) == 2
        bad = [{"action": "create", "name": "gamma-skill", "content": SKILL.format(name="gamma-skill", step="s")},
               {"action": "patch", "name": "gamma-skill", "old_string": "NOT THERE", "new_string": "x"}]
        out = json.loads(skill_manage(action="", name="", operations=bad))
        assert out["success"] is False
    assert _count(root) == 2
    assert not (root / "gamma-skill").exists()


def test_no_repo_no_commit(tmp_path):
    root = tmp_path / "skills"
    root.mkdir()
    with _skills(root):
        out = _create()
    assert out["success"] and "git_commit" not in out
