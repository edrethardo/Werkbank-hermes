"""fork: werkbank (WB-1834) — ``skills.growth_limit_chars``: over the limit a SKILL.md may not get longer.

Judged per ``skill_manage`` call, never per op: the file before the call against the file after its last
op. The refusal tells the agent to shorten and add in ONE call, so a per-op comparison would refuse the
very thing it asks for.
"""
import json
import logging
import os
import subprocess
from contextlib import contextmanager

import pytest

from hermes_constants import get_hermes_home
from tools.registry import registry
from tools.skill_manager_guards import _reset_background_review_read_marks, mark_background_review_skill_read
from tools.skill_manager_tool import _edit_skill, apply_skill_pending
from tools.skill_provenance import BACKGROUND_REVIEW, reset_current_write_origin, set_current_write_origin

LIMIT = 40_000
ADD = "ADD: one more rule."
CUT = "CUT: " + "old rule " * 120
# Umlauts make every file longer in bytes than in characters; the limit counts characters.
FILLER = "Füllzeile ohne Bedeutung, nur für die Länge.\n"
ROUTES = ["patch", "patch SKILL.md", "rewrite", "write_file"]


def skill_md(name, chars, filler=FILLER):
    """A valid SKILL.md of exactly *chars* characters, with one line to extend and one to shorten."""
    head = (f"---\nname: {name}\ndescription: Use when testing the growth limit. Short.\n---\n\n"
            f"# {name}\n\n{ADD}\n{CUT}\n")
    return head + (filler * (chars // len(filler) + 1))[:chars - len(head)]


def resize(delta):
    """The targeted patch that changes a ``skill_md`` text by *delta* characters (0 = reworded only)."""
    if delta < 0:
        return {"action": "patch", "old_string": CUT, "new_string": CUT[:delta]}
    return {"action": "patch", "old_string": ADD, "new_string": ADD.upper() + "!" * delta}


def change(route, name, before, after):
    """One op that takes *name*'s SKILL.md from *before* to *after* characters by the named route."""
    text = skill_md(name, after, FILLER.swapcase())
    return {"name": name, **{
        "patch": resize(after - before),
        "patch SKILL.md": {**resize(after - before), "file_path": "SKILL.md"},
        "rewrite": {"action": "patch", "content": text},
        "write_file": {"action": "write_file", "file_path": "SKILL.md", "file_content": text},
    }[route]}


def call(*ops):
    """The advertised shape: one skill_manage call with an operations array."""
    return json.loads(registry.dispatch("skill_manage", {"operations": list(ops)}))


def call_flat(op):
    """The legacy shape: a single op as top-level arguments (old transcripts, staged replays)."""
    return json.loads(registry.dispatch("skill_manage", op))


def assert_refused(out, before, after):
    assert out["success"] is False, out
    for part in (f"{before:,}", f"{LIMIT:,}", f"+{after - before:,}", "skills.growth_limit_chars",
                 "In the same call, first shorten or remove an existing rule or move details to "
                 "references/, then add the new one"):
        assert part in out["error"], out["error"]


class Skills:
    """The profile's skills folder as its own git repository, next to a real config.yaml."""

    def __init__(self, home):
        self.home, self.root = home, home / "skills"
        self.git("init", "-q")
        (self.root / ".gitignore").write_text("/.*\n!/.gitignore\n", encoding="utf-8")
        self._commit("init")

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(self.root), *args],
            capture_output=True, text=True, check=True, timeout=30).stdout.strip()

    def _commit(self, message):
        self.git("add", ".")
        self.git("commit", "-qm", message)

    def configure(self, value):
        """*value* is the raw YAML scalar, so a test can write what an owner could write."""
        (self.home / "config.yaml").write_text(f"skills:\n  growth_limit_chars: {value}\n", encoding="utf-8")

    def file(self, name):
        return self.root / name / "SKILL.md"

    def seed(self, name, chars):
        self.file(name).parent.mkdir(parents=True)
        self.file(name).write_text(skill_md(name, chars), encoding="utf-8")
        assert self.chars(name) == chars
        self._commit(f"seed {name}")

    def chars(self, name):
        return len(self.file(name).read_text(encoding="utf-8"))

    def head(self):
        return self.git("rev-parse", "HEAD")

    def state(self):
        """What a refused call must leave alone: the last commit, a clean tree and every file's bytes."""
        files = {p.relative_to(self.root).as_posix(): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        return (self.head(), self.git("status", "--porcelain"),
                {rel: data for rel, data in files.items() if not rel.startswith(".")})


@pytest.fixture
def skills():
    return Skills(get_hermes_home())  # the per-test home of tests/conftest.py


@contextmanager
def background_review(*read):
    """Run as the review fork, which has loaded the files in *read*."""
    token = set_current_write_origin(BACKGROUND_REVIEW)
    _reset_background_review_read_marks()
    try:
        for path in read:
            mark_background_review_skill_read(path)
        yield
    finally:
        _reset_background_review_read_marks()
        reset_current_write_origin(token)


# ------------------------------------------------------------------- off ---

@pytest.mark.parametrize("value", [None, "0"], ids=["no key", "zero"])
@pytest.mark.parametrize("route", ROUTES)
def test_without_a_limit_a_90000_character_skill_keeps_growing(skills, caplog, value, route):
    if value is not None:
        skills.configure(value)
    skills.seed("big", 90_000)
    out = call(change(route, "big", 90_000, 90_500))
    assert out["success"] is True, out
    assert skills.chars("big") == 90_500
    assert "growth_limit_chars" not in caplog.text


@pytest.mark.parametrize("value", ["forty", '"40000"', "-1", "", "true", "40.000"])
def test_an_unusable_value_switches_the_limit_off_with_one_warning(skills, caplog, value):
    """``40.000`` is how a German writes forty thousand; YAML reads the float 40.0 and must not brake at 40."""
    skills.configure(value)
    skills.seed("big", 50_000)
    skills.seed("huge", 60_000)
    out = call({"name": "big", **resize(1)}, {"name": "huge", **resize(1)})
    assert out["success"] is True, out
    assert (skills.chars("big"), skills.chars("huge")) == (50_001, 60_001)
    warnings = [r for r in caplog.records if "skills.growth_limit_chars" in r.getMessage()]
    assert [r.levelno for r in warnings] == [logging.WARNING]


# ----------------------------------------------------------- a single op ---

@pytest.mark.parametrize("send", [call, call_flat], ids=["operations", "flat"])
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("before, after", [(50_000, 50_001), (39_990, 40_010)])
def test_growth_over_the_limit_is_refused_and_leaves_no_trace(skills, send, route, before, after):
    skills.configure(LIMIT)
    skills.seed("big", before)
    untouched = skills.state()
    assert_refused(send(change(route, "big", before, after)), before, after)
    assert skills.state() == untouched
    # Refused before the write: no ledger row and no usage record for a change that never happened.
    assert not [n for n in (".curator_ledger.jsonl", ".usage.json") if (skills.root / n).exists()]


@pytest.mark.parametrize("send", [call, call_flat], ids=["operations", "flat"])
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("before, after", [(50_000, 49_999), (50_000, 50_000), (39_000, 39_900), (39_990, 40_000)])
def test_shorter_equal_or_within_the_limit_passes(skills, send, route, before, after):
    skills.configure(LIMIT)
    skills.seed("big", before)
    head = skills.head()
    out = send(change(route, "big", before, after))
    assert out["success"] is True, out
    assert skills.chars("big") == after
    assert skills.head() != head


@pytest.mark.parametrize("send", [call, call_flat], ids=["operations", "flat"])
def test_a_new_skill_over_the_limit_is_refused(skills, send):
    skills.configure(LIMIT)
    untouched = skills.state()
    out = send({"action": "create", "name": "fresh", "content": skill_md("fresh", 45_000)})
    assert_refused(out, 0, 45_000)
    assert skills.state() == untouched
    assert not (skills.root / "fresh").exists()


# ------------------------------------------------- several ops, one call ---

@pytest.mark.parametrize("deltas", [(-300, 300), (300, -300), (-500, 200), (200, -500)])
def test_a_call_is_judged_by_its_end_state(skills, deltas):
    skills.configure(LIMIT)
    skills.seed("big", 50_000)
    out = call(*({"name": "big", **resize(delta)} for delta in deltas))
    assert out["success"] is True, out
    assert skills.chars("big") == 50_000 + sum(deltas)


def test_a_shorter_rewrite_makes_room_for_a_new_rule(skills):
    skills.configure(LIMIT)
    skills.seed("big", 50_000)
    out = call(change("rewrite", "big", 50_000, 49_000), {"name": "big", **resize(1_000)})
    assert out["success"] is True, out
    assert skills.chars("big") == 50_000


def test_two_names_for_one_skill_share_its_length(skills):
    """A skill answers to its folder name and to ``category/name``; the limit follows the file."""
    skills.configure(LIMIT)
    skills.seed("ops/big", 50_000)
    out = call({"name": "ops/big", **resize(300)}, {"name": "big", **resize(-300)})
    assert out["success"] is True, out
    assert skills.chars("ops/big") == 50_000


def test_a_new_skill_may_be_cut_below_the_limit_by_a_later_op(skills):
    skills.configure(LIMIT)
    out = call({"action": "create", "name": "fresh", "content": skill_md("fresh", 40_500)},
               {"name": "fresh", **resize(-600)})
    assert out["success"] is True, out
    assert skills.chars("fresh") == 39_900


@pytest.mark.parametrize("deltas", [(-300, 301), (301, -300)])
def test_a_call_that_ends_up_longer_is_rolled_back_completely(skills, deltas):
    skills.configure(LIMIT)
    skills.seed("big", 50_000)
    untouched = skills.state()
    assert_refused(call(*({"name": "big", **resize(delta)} for delta in deltas)), 50_000, 50_001)
    assert skills.state() == untouched


@pytest.mark.parametrize("order", [("small", "big"), ("big", "small")])
def test_one_offender_rolls_back_every_skill_of_the_call(skills, order):
    skills.configure(LIMIT)
    skills.seed("small", 10_000)
    skills.seed("big", 50_000)
    untouched = skills.state()
    out = call(*({"name": name, **resize(1)} for name in order))
    assert_refused(out, 50_000, 50_001)
    assert "'big'" in out["error"]
    assert skills.state() == untouched


def test_growth_followed_by_a_supporting_file_is_refused(skills):
    """The offending write is not the last op, so only the check after the last op can catch it."""
    skills.configure(LIMIT)
    skills.seed("big", 50_000)
    untouched = skills.state()
    out = call({"name": "big", **resize(1)},
               {"action": "write_file", "name": "big", "file_path": "references/more.md", "file_content": "x"})
    assert_refused(out, 50_000, 50_001)
    assert skills.state() == untouched


# ------------------------------------------------- which files, which way ---

@pytest.mark.parametrize("path", ["references/details.md", "references/SKILL.md"])
def test_supporting_files_are_not_limited(skills, path):
    skills.configure(LIMIT)
    skills.seed("big", 50_000)
    out = call({"action": "write_file", "name": "big", "file_path": path, "file_content": skill_md("x", 60_000)},
               {"name": "big", **resize(500), "file_path": path})
    assert out["success"] is True, out
    assert len((skills.root / "big" / path).read_text(encoding="utf-8")) == 60_500


@pytest.mark.require_symlinks
def test_a_symlink_to_skill_md_is_no_way_around_the_limit(skills):
    skills.configure(LIMIT)
    skills.seed("big", 50_000)
    link = skills.root / "big" / "references" / "main.md"
    link.parent.mkdir()
    link.symlink_to("../SKILL.md")
    assert_refused(call({"name": "big", **resize(1), "file_path": "references/main.md"}), 50_000, 50_001)
    assert skills.chars("big") == 50_000
    assert link.is_symlink() and os.readlink(link) == "../SKILL.md"


@pytest.mark.require_symlinks
@pytest.mark.parametrize("later", [
    {"action": "write_file", "file_path": "references/more.md", "file_content": "x"}, resize(-1)],
    ids=["supporting file", "too little cut"])
def test_a_skill_md_that_is_a_link_is_rolled_back_where_it_points(skills, tmp_path, later):
    """The growing write is not the last op, so the text already stands in the linked file when the call fails."""
    skills.configure(LIMIT)
    skills.seed("big", 50_000)
    real = tmp_path / "elsewhere.md"
    skills.file("big").rename(real)
    skills.file("big").symlink_to(real)
    text = real.read_bytes()
    assert call({"name": "big", **resize(2)}, {"name": "big", **later})["success"] is False
    assert real.read_bytes() == text
    assert skills.file("big").is_symlink() and os.readlink(skills.file("big")) == str(real)


def test_a_nested_skill_counts_as_a_new_skill(skills):
    """write_file accepts ``<x>/SKILL.md``, which is the root file of a skill of its own."""
    skills.configure(LIMIT)
    skills.seed("big", 10_000)
    out = call({"action": "write_file", "name": "big", "file_path": "nested/SKILL.md",
                "file_content": skill_md("nested", 45_000)})
    assert_refused(out, 0, 45_000)
    assert not (skills.root / "big" / "nested" / "SKILL.md").exists()


@pytest.mark.parametrize("delta, allowed", [(1, False), (-1, True)])
def test_the_background_review_is_held_to_the_limit(skills, delta, allowed):
    skills.configure(LIMIT)
    skills.seed("big", 50_000)
    with background_review(skills.file("big")):
        out = call({"name": "big", **resize(delta)})
    assert out["success"] is allowed, out
    assert skills.chars("big") == (50_000 + delta if allowed else 50_000)


def test_an_approved_staged_write_is_judged_when_it_lands(skills):
    skills.configure(LIMIT)
    skills.seed("big", 50_000)
    untouched = skills.state()
    out = json.loads(apply_skill_pending({"action": "batch", "operations": [{"name": "big", **resize(1)}]}))
    assert_refused(out, 50_000, 50_001)
    assert skills.state() == untouched


def test_the_users_own_editor_is_not_limited(skills):
    """The dashboard and /journey editors call the handler directly; only skill_manage calls are limited."""
    skills.configure(LIMIT)
    skills.seed("big", 50_000)
    assert _edit_skill("big", skill_md("big", 50_001))["success"] is True
    assert skills.chars("big") == 50_001
