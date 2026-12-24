"""fork: werkbank (WB-1834) — a refused ``skill_manage`` call leaves symlinks and untouched skills alone.

The growth limit turned the rollback from an accident into an everyday path. It followed symlinks, so every
rollback replaced the links of a skill by copies, and a SKILL.md that is itself a link kept the refused text
in the file it points to.
"""
import json
import os

import pytest

from hermes_constants import get_hermes_home
from tools import skill_manager_batch
from tools.registry import registry
from tools.skill_manager_tool import skill_manage  # noqa: F401 — registers the tool

FAILS = {"action": "write_file", "file_path": "nowhere/x.md", "file_content": "x"}  # refused before any write
CHANGES = {"action": "patch", "old_string": "Step 1.", "new_string": "Step ONE."}


def text(name):
    return f"---\nname: {name}\ndescription: Use when testing the rollback. Short.\n---\n\n# {name}\n\nStep 1.\n"


def call(*ops):
    return json.loads(registry.dispatch("skill_manage", {"operations": list(ops)}))


def refused(*ops):
    out = call(*ops)
    assert out["success"] is False and "all touched skills rolled back" in out["error"], out
    return out


@pytest.fixture
def seed():
    def make(name):
        folder = get_hermes_home() / "skills" / name
        (folder / "references").mkdir(parents=True)
        (folder / "SKILL.md").write_text(text(name), encoding="utf-8")
        (folder / "references" / "more.md").write_text("more", encoding="utf-8")
        return folder
    return make


def links(folder):
    return {p.relative_to(folder).as_posix(): os.readlink(p) for p in folder.rglob("*") if p.is_symlink()}


@pytest.mark.require_symlinks
def test_rollback_keeps_every_kind_of_link(seed, tmp_path):
    skill = seed("probe")
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared" / "note.md").write_text("shared", encoding="utf-8")
    (skill / "references" / "main.md").symlink_to("../SKILL.md")
    (skill / "references" / "shared").symlink_to(tmp_path / "shared", target_is_directory=True)
    (skill / "references" / "gone.md").symlink_to("not-there.md")
    before = links(skill)
    refused({"name": "probe", **CHANGES}, {"name": "probe", **FAILS})
    assert links(skill) == before and len(before) == 3
    assert (skill / "SKILL.md").read_text(encoding="utf-8") == text("probe")


@pytest.mark.require_symlinks
@pytest.mark.parametrize("relative", [True, False])
def test_a_skill_md_outside_the_skill_gets_its_text_back(seed, tmp_path, relative):
    skill = seed("probe")
    real = tmp_path / "elsewhere.md"
    # Bytes a text round trip would change: a BOM and Windows line ends.
    original = b"\xef\xbb\xbf" + text("probe").replace("\n", "\r\n").encode()
    real.write_bytes(original)
    real.chmod(0o640)
    (skill / "SKILL.md").unlink()
    (skill / "SKILL.md").symlink_to(os.path.relpath(real, skill) if relative else real)
    before = links(skill)
    refused({"name": "probe", **CHANGES}, {"name": "probe", **FAILS})
    assert real.read_bytes() == original and real.stat().st_mode & 0o777 == 0o640
    assert links(skill) == before and list(before) == ["SKILL.md"]


@pytest.mark.require_symlinks
def test_a_failed_restore_of_the_linked_file_keeps_its_saved_text(seed, tmp_path, monkeypatch):
    skill = seed("probe")
    real = tmp_path / "elsewhere.md"
    (skill / "SKILL.md").rename(real)
    (skill / "SKILL.md").symlink_to(real)

    def full(*_args, **_kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(skill_manager_batch, "atomic_write_bytes", full, raising=False)
    out = call({"name": "probe", **CHANGES}, {"name": "probe", **FAILS})
    assert "ROLLBACK FAILED for 'probe' (disk full)" in out["error"]
    kept = out["error"].split("snapshot preserved at '")[1].split("'")[0]
    saved = [p for p in type(skill)(kept).parent.iterdir() if p.is_file()]
    assert [p.read_text(encoding="utf-8") for p in saved] == [text("probe")]


def test_a_call_that_wrote_nothing_puts_nothing_back(seed):
    """What somebody else changes meanwhile must survive a call that changed nothing."""
    skill = seed("probe")
    inode = skill.stat().st_ino
    refused({"name": "probe", **FAILS})
    assert skill.stat().st_ino == inode


def test_only_the_skills_the_call_wrote_are_put_back(seed):
    written, untouched = seed("written"), seed("untouched")
    inodes = written.stat().st_ino, untouched.stat().st_ino
    refused({"name": "written", **CHANGES}, {"name": "untouched", **FAILS})
    assert untouched.stat().st_ino == inodes[1] and written.stat().st_ino != inodes[0]
    assert (written / "SKILL.md").read_text(encoding="utf-8") == text("written")


def test_a_removed_file_comes_back(seed):
    skill = seed("probe")
    refused({"name": "probe", "action": "remove_file", "file_path": "references/more.md"}, {"name": "probe", **FAILS})
    assert (skill / "references" / "more.md").read_text(encoding="utf-8") == "more"
