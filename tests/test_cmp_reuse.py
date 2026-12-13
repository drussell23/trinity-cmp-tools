"""Carrying a main-side result across merges: every condition, the cumulative window, the audit and drift."""
import json, os, subprocess, sys
from pathlib import Path
import pytest
import yaml
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cleanroom_stub  # noqa: E402
from cleanroom_stub import ROOM  # noqa: E402
from cmp import cache, engine, graph, reuse, sizer

P = sizer.POLICY_PATH
SIZING = {"doc_only_globs": ["*.md", "docs/*"], "always_full_globs": ["*/conftest.py", "conftest.py", "pytest.ini"],
          "full_suite_fan_in_ratio": 0.6, "max_package_folder_files": 2,
          "static_reach_depth": 2, "reverse_index_max_age_commits": 3, "anchor_every_n_focused_merges": 2, "canary_budget_s": 1.0}
CACHE = {"max_merge_hops": 3, "audit_sample_ratio": 0.0}
FILES = {
    P: yaml.safe_dump({"alpha": {"k": 1}, "beta": {"k": 2}, "cmp_sizing": SIZING, "cmp_cache": CACHE}),
    "pytest.ini": "[pytest]\n", "docs/guide.md": "hello\n", "data/fixture.txt": "hello\n",
    "backend/__init__.py": "", "backend/pkg/__init__.py": "", "backend/pkg/a.py": "X = 1\n",
    "backend/pkg/b.py": "from . import a\n", "backend/pkg/child.py": "Y = 2\n",
    "backend/lone/__init__.py": "", "backend/lone/loaded.py": "Z = 3\n",
    "backend/lone/spawner.py": "CMD = ['python', '-m', 'backend.pkg.child']\n",
    "backend/far/__init__.py": "", "backend/far/unrelated.py": "W = 4\n",
    "tests/conftest.py": "", "tests/unit/test_plain.py": "def test_x():\n    pass\n",
    "tests/unit/test_uses_b.py": "import backend.pkg.b\n",
    "tests/lone/test_folder.py": "def test_y():\n    pass\n",              # the changed module's test folder
    "tests/unit/test_names_child.py": "CMD = 'backend.pkg.child'\n",          # names a module it never imports
    "backend/odd dir/spawn two.py": "CMD = ['python', '-m', 'backend.pkg.child']\n",
}
PLAIN, USES_B = "tests/unit/test_plain.py", "tests/unit/test_uses_b.py"
PARTS = ["py", "pk", ["-m", "pytest"], []]


def entry(**over):
    return {"failures": [], "signatures": {}, "summary": "1 passed", "tests": 1, "rc": 0,
            "modules": ["backend/__init__.py", "backend/lone/__init__.py", "backend/lone/loaded.py"],
            "opened": ["data/fixture.txt"], "policy": ["alpha"], "kinds": [], "spine_reader": False, **over}


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def commit(root, files=None):
    for rel, text in (files or {}).items():
        (Path(root) / rel).parent.mkdir(parents=True, exist_ok=True)
        (Path(root) / rel).write_text(text)
    git(root, "add", "--", *files) if files else None
    git(root, "commit", "-q", "--allow-empty", "-m", "x")
    return git(root, "rev-parse", "HEAD")


def rules(**over):
    return reuse.rules_of({"cmp_cache": {**CACHE, **over}, "cmp_sizing": SIZING})[0]


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("CMP_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(graph, "STATE", tmp_path / "graph.json")
    path = tmp_path / "main"
    path.mkdir()
    git(path, "init", "-q")
    commit(path, FILES)
    return path


def keep(root, file=PLAIN, made=None):
    """Keep *made* as the entry of HEAD's tree, and make it the file's lineage."""
    snap = reuse.Snapshot(str(root))
    name = f"e-{snap.tree_id}-{file.replace('/', '_')}"
    cache.put(name, made or entry())
    assert reuse.Carry(snap, rules()).record(file, PARTS, name, made or entry())
    return name


def ask(root, file=PLAIN, made_rules=None):
    found, held, why = reuse.Carry(reuse.Snapshot(str(root)), made_rules or rules()).candidate(file, PARTS)
    return found, why


# ------------------------------------------------------------------ what carries and what does not
def test_a_change_nothing_of_the_file_rests_on_carries_it(root):
    keep(root)
    commit(root, {"backend/far/unrelated.py": "W = 5\n", "docs/guide.md": "bye\n"})
    found, why = ask(root)
    assert why == "" and found["summary"] == "1 passed"


@pytest.mark.parametrize("path, text", [("backend/lone/loaded.py", "Z = 4\n"), ("data/fixture.txt", "changed\n")])
def test_a_change_to_a_module_it_loaded_or_a_file_it_opened_is_run_fresh(root, path, text):
    keep(root)
    commit(root, {path: text})
    assert ask(root) == (None, "its runtime footprint meets the change")


def test_a_change_its_static_imports_reach_is_run_fresh_though_it_never_loaded_it(root):
    keep(root, USES_B, entry(modules=[], opened=[], policy=[]))
    commit(root, {"backend/pkg/a.py": "X = 2\n"})
    assert ask(root, USES_B) == (None, "sizing the range picks it")


def test_a_change_to_a_file_a_loaded_module_names_is_run_fresh(root):
    """A module it loads starts ``python -m backend.pkg.child``: the child's change reaches it."""
    keep(root, made=entry(modules=["backend/lone/spawner.py"], opened=[], policy=[]))
    commit(root, {"backend/pkg/child.py": "Y = 3\n"})
    assert ask(root) == (None, "a module it loads names a changed file")


@pytest.mark.parametrize("file, path", [("tests/lone/test_folder.py", "backend/lone/loaded.py"),
                                        ("tests/unit/test_names_child.py", "backend/pkg/child.py")])
def test_a_test_in_the_changed_modules_folder_or_naming_it_is_run_fresh(root, file, path):
    keep(root, file, entry(modules=[], opened=[], policy=[]))
    commit(root, {path: "CHANGED = 1\n"})
    assert ask(root, file) == (None, "sizing the range picks it")


def test_a_loaded_module_whose_path_has_spaces_still_counts_as_naming_a_change(root):
    keep(root, made=entry(modules=["backend/odd dir/spawn two.py"], opened=[], policy=[]))
    commit(root, {"backend/pkg/child.py": "Y = 3\n"})
    assert ask(root) == (None, "a module it loads names a changed file")


def test_a_changed_test_file_is_run_fresh(root):
    keep(root)
    commit(root, {PLAIN: "def test_x():\n    assert 1\n"})
    assert ask(root) == (None, "sizing the range picks it")


def test_only_the_policy_sections_it_read_count(root):
    keep(root)
    doc = yaml.safe_load(FILES[P])
    commit(root, {P: yaml.safe_dump({**doc, "beta": {"k": 3}})})
    assert ask(root)[1] == ""
    commit(root, {P: yaml.safe_dump({**doc, "beta": {"k": 3}, "alpha": {"k": 9}})})
    assert ask(root) == (None, "its runtime footprint meets the change")


def test_a_reader_of_the_whole_policy_is_run_fresh_for_any_section(root):
    keep(root, made=entry(policy=["*"]))
    commit(root, {P: yaml.safe_dump({**yaml.safe_load(FILES[P]), "beta": {"k": 3}})})
    assert ask(root) == (None, "its runtime footprint meets the change")


@pytest.mark.parametrize("path", ["pytest.ini", "tests/conftest.py"])
def test_an_always_full_file_in_the_range_runs_everything_fresh(root, path):
    keep(root)
    commit(root, {path: "# changed\n"})
    found, why = ask(root)
    assert found is None and why == f"{path} changed since (always_full_globs)"


def test_a_policy_that_does_not_parse_runs_everything_fresh(root):
    keep(root)
    commit(root, {P: "alpha: [unclosed\n"})
    assert ask(root) == (None, "the policy file does not parse on one side of the range")


# ------------------------------------------------------------------ the whole window, never only the last merge
def test_a_change_two_merges_back_still_refuses_after_a_harmless_merge(root):
    """M0 recorded; M1 changes what it loaded; M2 is harmless. At M2 the range M0..M2 is judged."""
    keep(root)
    commit(root, {"backend/lone/loaded.py": "Z = 4\n"})
    commit(root, {"backend/far/unrelated.py": "W = 5\n"})
    assert ask(root) == (None, "its runtime footprint meets the change")


def test_a_change_undone_before_the_next_main_carries(root):
    keep(root)
    commit(root, {"backend/lone/loaded.py": "Z = 4\n"})
    commit(root, {"backend/lone/loaded.py": FILES["backend/lone/loaded.py"]})
    assert ask(root)[1] == ""


def test_more_merges_than_the_policy_allows_run_fresh(root):
    keep(root)
    for n in range(3):
        commit(root, {"backend/far/unrelated.py": f"W = {n}\n"})
    assert ask(root, made_rules=rules(max_merge_hops=3))[1] == ""
    assert ask(root, made_rules=rules(max_merge_hops=2)) == (None, "3 merges since (max_merge_hops 2)")


def test_hops_are_first_parent_merges_not_the_commits_a_merge_brings(root):
    keep(root)
    git(root, "checkout", "-q", "-b", "side")
    for n in range(3):
        commit(root, {"docs/guide.md": f"side {n}\n"})
    git(root, "checkout", "-q", "-")
    git(root, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    assert ask(root, made_rules=rules(max_merge_hops=1))[1] == ""


def test_an_entry_recorded_on_a_commit_main_does_not_hold_is_run_fresh(root):
    git(root, "checkout", "-q", "-b", "side")
    commit(root, {"docs/guide.md": "side\n"})
    keep(root)
    side = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-q", "-")
    commit(root, {"backend/far/unrelated.py": "W = 5\n"})
    assert ask(root) == (None, f"{side[:10]} is not an ancestor of {git(root, 'rev-parse', 'HEAD')[:10]}")


# ------------------------------------------------------------------ the entry itself
def test_an_entry_whose_input_digest_differs_is_run_fresh(root):
    name = keep(root)
    held = reuse.lineage_get(reuse.lineage_name(PLAIN, PARTS))
    cache._write(reuse._lineage_folder() / f"{reuse.lineage_name(PLAIN, PARTS)}.json", {**held, "digest": "0" * 64})
    commit(root, {"backend/far/unrelated.py": "W = 5\n"})
    assert ask(root) == (None, "its input digest changed") and cache.get(name) is not None


def test_an_entry_that_is_gone_without_a_footprint_or_without_signatures_is_run_fresh(root):
    snap = reuse.Snapshot(str(root))
    lineage = {"commit": snap.commit, "tree": snap.tree_id, "name": "held", "digest": "d"}
    reuse.lineage_put(reuse.lineage_name(PLAIN, PARTS), lineage, snap.descends)
    assert ask(root) == (None, "the earlier entry is gone")
    cache.put("held", {k: v for k, v in entry().items() if k != "opened"})
    assert ask(root) == (None, "the earlier entry has no runtime footprint")
    cache.put("held", entry(failures=["FAILED tests/unit/test_plain.py::t"], signatures=None))
    assert ask(root) == (None, "the earlier entry's failures have no signatures")


def test_no_lineage_no_rules_or_drift_seen_runs_fresh(root):
    assert ask(root) == (None, "no earlier entry")
    keep(root)
    snap = reuse.Snapshot(str(root))
    assert reuse.Carry(snap, None, "no section").candidate(PLAIN, PARTS)[2] == "no section"
    cache._write(cache.folder() / reuse.FLAG, {"reason": "drift"})
    assert reuse.Carry(snap, rules()).candidate(PLAIN, PARTS)[2].startswith("carrying is turned off")


def test_a_lineage_never_moves_back_to_an_older_commit(root):
    keep(root)
    old = reuse.Snapshot(str(root))
    commit(root, {"backend/far/unrelated.py": "W = 5\n"})
    keep(root)
    new_commit = reuse.lineage_get(reuse.lineage_name(PLAIN, PARTS))["commit"]
    assert not reuse.Carry(old, rules()).record(PLAIN, PARTS, "older", entry())
    assert reuse.lineage_get(reuse.lineage_name(PLAIN, PARTS))["commit"] == new_commit != old.commit
    assert not reuse.Carry(old, rules()).record(PLAIN, PARTS, "x", {k: v for k, v in entry().items() if k != "kinds"})


# ------------------------------------------------------------------ the digest
def test_the_digest_follows_every_input_and_nothing_else(root):
    snap = reuse.Snapshot(str(root))
    first = reuse.digest(snap, PLAIN, entry(), PARTS, 2)
    assert reuse.digest(snap, PLAIN, entry(), PARTS, 2) == first
    assert reuse.digest(snap, PLAIN, entry(), PARTS[:3] + [[["OMP_NUM_THREADS", "1"]]], 2) != first
    assert reuse.digest(snap, PLAIN, entry(policy=["beta"]), PARTS, 2) != first
    for path, text in [("backend/lone/loaded.py", "Z = 9\n"), ("data/fixture.txt", "x\n"), ("tests/conftest.py", "#\n"), (PLAIN, "#\n")]:
        commit(root, {path: text})
        now = reuse.digest(reuse.Snapshot(str(root)), PLAIN, entry(), PARTS, 2)
        assert now != first, path
        first = now
    opened_policy = entry(opened=["data/fixture.txt", P])
    first = reuse.digest(reuse.Snapshot(str(root)), PLAIN, opened_policy, PARTS, 2)
    commit(root, {"backend/far/unrelated.py": "W = 9\n", P: yaml.safe_dump({**yaml.safe_load(FILES[P]), "beta": 7})})
    assert reuse.digest(reuse.Snapshot(str(root)), PLAIN, opened_policy, PARTS, 2) == first


def test_the_digest_follows_static_imports_to_the_policys_depth_and_whole_policy_readers_the_file(root):
    bare = entry(modules=[], opened=[], policy=["*"])
    before = {d: reuse.digest(reuse.Snapshot(str(root)), USES_B, bare, PARTS, d) for d in (0, 1, 2)}
    commit(root, {"backend/pkg/a.py": "X = 5\n"})
    snap = reuse.Snapshot(str(root))
    assert reuse.digest(snap, USES_B, bare, PARTS, 2) != before[2]       # b imports a: two steps
    assert reuse.digest(snap, USES_B, bare, PARTS, 1) == before[1]
    commit(root, {P: yaml.safe_dump({**yaml.safe_load(FILES[P]), "beta": 7})})
    assert reuse.digest(reuse.Snapshot(str(root)), USES_B, bare, PARTS, 1) != before[1]
    assert reuse.depth_of(snap) == 2


@pytest.mark.parametrize("value", [None, "2", True, -1])
def test_a_snapshot_without_a_usable_depth_follows_no_static_imports(root, value):
    sizing = {**SIZING, "static_reach_depth": value} if value is not None else None
    commit(root, {P: yaml.safe_dump({"cmp_sizing": sizing} if sizing else {"alpha": 1})})
    assert reuse.depth_of(reuse.Snapshot(str(root))) == 0


# ------------------------------------------------------------------ the rules
@pytest.mark.parametrize("over, why", [
    ({"max_merge_hops": None}, "complete cmp_cache"), ({"max_merge_hops": -1}, "max_merge_hops"),
    ({"max_merge_hops": True}, "max_merge_hops"), ({"max_merge_hops": 1.5}, "max_merge_hops"),
    ({"audit_sample_ratio": 1.5}, "audit_sample_ratio"), ({"audit_sample_ratio": -0.1}, "audit_sample_ratio"),
    ({"audit_sample_ratio": True}, "audit_sample_ratio"), ({"audit_sample_ratio": "0.1"}, "audit_sample_ratio")])
def test_rules_that_are_missing_or_out_of_bounds_turn_carrying_off(over, why):
    section = {k: v for k, v in {**CACHE, **over}.items() if v is not None}
    found, said = reuse.rules_of({"cmp_cache": section, "cmp_sizing": SIZING})
    assert found is None and why in said


def test_rules_need_the_sizing_they_lean_on_and_keep_bounds_at_the_edges():
    assert reuse.rules_of({"cmp_cache": CACHE})[0] is None
    assert reuse.rules_of({"cmp_cache": CACHE, "cmp_sizing": {"doc_only_globs": []}})[0] is None
    edge, _ = reuse.rules_of({"cmp_cache": {"max_merge_hops": 0, "audit_sample_ratio": 1}, "cmp_sizing": SIZING})
    assert edge == {"max_merge_hops": 0, "audit_sample_ratio": 1.0, "sizing": SIZING}
    assert reuse.rules_of({})[0] is None


# ------------------------------------------------------------------ the audit
def test_the_sample_is_the_same_every_time_and_follows_the_ratio(root):
    snap = reuse.Snapshot(str(root))
    files = [f"tests/test_{n}.py" for n in range(400)]
    half = [reuse.Carry(snap, rules(audit_sample_ratio=0.5)).sampled(f) for f in files]
    assert half == [reuse.Carry(snap, rules(audit_sample_ratio=0.5)).sampled(f) for f in files]
    assert 150 < sum(half) < 250
    assert not any(reuse.Carry(snap, rules(audit_sample_ratio=0.0)).sampled(f) for f in files)
    assert all(reuse.Carry(snap, rules(audit_sample_ratio=1.0)).sampled(f) for f in files)
    assert not reuse.Carry(snap, None, "off").sampled(files[0])


def test_an_audit_agrees_calls_two_differing_fresh_runs_flaky_and_a_stable_mismatch_drift(root):
    carry = reuse.Carry(reuse.Snapshot(str(root)), rules())
    held = entry(failures=["FAILED t::a"], signatures={"FAILED t::a": "E|1"})
    assert carry.audit(PLAIN, held, dict(held), lambda: pytest.fail("no second run")) == "agreed"
    assert carry.audit(PLAIN, held, entry(), lambda: dict(held)) == "flaky" and reuse.flagged() is None
    assert carry.audit(PLAIN, held, entry(failures=["FAILED t::a"], signatures={"FAILED t::a": "E|2"}),
                       lambda: entry(failures=["FAILED t::a"], signatures={"FAILED t::a": "E|2"})) == "drift"
    assert carry.drift["file"] == PLAIN and reuse.flagged()["file"] == PLAIN
    assert carry.audit("other", held, entry(), entry) == "drift" and carry.drift["file"] == PLAIN


def test_outcomes_compare_signatures_only_where_a_side_has_them():
    plain = entry(failures=["FAILED t::a"], signatures=None)
    assert reuse.outcome(plain) == [["FAILED t::a", None]]
    assert reuse.outcome(entry(failures=["b", "a"], signatures={"a": "1", "b": "2"})) == [["a", "1"], ["b", "2"]]


def test_clearing_drift_needs_a_reason_and_is_kept(root, capsys):
    assert reuse.main(["status"]) == 0 and '"carrying": "on"' in capsys.readouterr().out
    assert reuse.main(["clear", "--reason", "nothing to clear"]) == 0 and "already on" in capsys.readouterr().out
    cache._write(cache.folder() / reuse.FLAG, {"reason": "drift", "file": PLAIN})
    assert reuse.main(["status"]) == 0 and PLAIN in capsys.readouterr().out
    assert reuse.main(["clear", "--reason", "audited by hand"]) == 0 and reuse.flagged() is None
    kept = json.loads((cache.folder() / "reuse_cleared.json").read_text())
    assert kept == {"reason": "audited by hand", "cleared": {"reason": "drift", "file": PLAIN}}


def test_notes_count_each_kind_and_why_main_ran(root):
    carry = reuse.Carry(reuse.Snapshot(str(root)), rules())
    carry.note("a", "carried")
    carry.note("a", "fresh", "no earlier entry")
    carry.note("b", "exact")
    assert carry.counts["a"] == {"carried": 1, "fresh": 1, "fresh because: no earlier entry": 1}
    assert carry.counts["b"] == {"exact": 1}


# ------------------------------------------------------------------ recording a main tree's existing entries
def test_record_points_lineages_at_a_trees_entries_and_skips_the_rest(root, tmp_path):
    settings = engine.Settings(sys.executable, {"file_cap_s": 1, "test_timeout_s": 1, "claim_poll_s": 1,
                                                "thread_caps": {}, "disabled_plugins": []}, cleanroom=ROOM)
    snap = reuse.Snapshot(str(root))
    cache.put(settings.key(snap.tree_id, PLAIN, {}), entry())
    said = reuse.record_tree(str(root), [PLAIN, USES_B], settings, rules())
    assert said == {"recorded": 1, "skipped": 1}
    held = reuse.lineage_get(reuse.lineage_name(PLAIN, settings.parts({})))
    assert held["commit"] == snap.commit and held["name"] == settings.key(snap.tree_id, PLAIN, {})


def test_the_record_command_refuses_an_unclean_tree(root, tmp_path, capsys):
    (tmp_path / "list.txt").write_text(PLAIN + "\n")
    (root / "backend/far/unrelated.py").write_text("dirty\n")
    room = cleanroom_stub.make(tmp_path / "room", {"file_cap_s": 1, "test_timeout_s": 1, "claim_poll_s": 1,
                                                   "thread_caps": {}, "disabled_plugins": []})
    policy = room.policy_file
    args = ["record", "--tree", str(root), "--list", str(tmp_path / "list.txt"), "--policy", str(policy), "--python", sys.executable]
    assert reuse.main(args) == reuse.INVALID and "uncommitted" in capsys.readouterr().err
    git(root, "checkout", "--", ".")
    assert reuse.main(args) == 0 and json.loads(capsys.readouterr().out) == {"skipped": 1}


@pytest.mark.parametrize("missing", ["modules", "opened", "policy", "kinds", "spine_reader"])
def test_an_entry_lacking_any_reach_field_has_no_footprint(missing):
    assert reuse.has_reach(entry())
    assert not reuse.has_reach({k: v for k, v in entry().items() if k != missing})
    if missing != "spine_reader":
        assert not reuse.has_reach(entry(**{missing: "not a list"}))


@pytest.mark.parametrize("drop", ["commit", "tree", "name", "digest"])
def test_a_lineage_record_missing_any_part_is_no_lineage(root, drop):
    keep(root)
    path = reuse._lineage_folder() / f"{reuse.lineage_name(PLAIN, PARTS)}.json"
    held = json.loads(path.read_text())
    cache._write(path, {k: v for k, v in held.items() if k != drop})
    assert reuse.lineage_get(reuse.lineage_name(PLAIN, PARTS)) is None
    assert ask(root) == (None, "no earlier entry")


def test_the_digest_follows_conftests_even_with_no_static_steps(root):
    before = reuse.digest(reuse.Snapshot(str(root)), PLAIN, entry(), PARTS, 0)
    commit(root, {"tests/conftest.py": "# changed\n"})
    assert reuse.digest(reuse.Snapshot(str(root)), PLAIN, entry(), PARTS, 0) != before


def test_a_range_changing_a_test_and_a_module_picks_both_the_test_and_the_modules_importers(root):
    keep(root, USES_B, entry(modules=[], opened=[], policy=[]))
    commit(root, {"backend/pkg/a.py": "X = 2\n", PLAIN: "def test_x():\n    assert 2\n"})
    assert ask(root, USES_B) == (None, "sizing the range picks it")


def test_an_entry_without_a_footprint_or_signatures_never_becomes_a_lineage(root):
    carry = reuse.Carry(reuse.Snapshot(str(root)), rules())
    assert not carry.record(PLAIN, PARTS, "n", {k: v for k, v in entry().items() if k != "modules"})
    assert not carry.record(PLAIN, PARTS, "n", entry(failures=["FAILED tests/unit/test_plain.py::t"], signatures=None))
    assert reuse.lineage_get(reuse.lineage_name(PLAIN, PARTS)) is None


# ------------------------------------------------------------------ kept results read by today's failure rule
LOGGED = "ERROR    asyncio:base_events.py:1785 Unclosed client session"


def test_a_carried_entry_is_read_by_todays_failure_rule(root):
    old = entry(failures=["FAILED tests/unit/test_plain.py::t", LOGGED], summary="1 failed in 0.1s",
                signatures={"FAILED tests/unit/test_plain.py::t": "E|1", LOGGED: "|2"})
    keep(root, made=old)
    commit(root, {"backend/far/unrelated.py": "W = 5\n"})
    found, why = ask(root)
    assert why == "" and found["failures"] == ["FAILED tests/unit/test_plain.py::t"]
    assert found["signatures"] == {"FAILED tests/unit/test_plain.py::t": "E|1"}


def test_usable_reads_by_todays_rule_and_still_refuses_unsigned_failures():
    logged = entry(failures=[LOGGED], signatures={LOGGED: "|2"})
    assert reuse.usable(logged, PLAIN)["failures"] == []
    assert reuse.usable(entry(failures=[LOGGED], signatures=None), PLAIN)["failures"] == []
    assert reuse.usable(entry(failures=["FAILED tests/unit/test_plain.py::t"], signatures=None), PLAIN) is None
    assert reuse.usable(None, PLAIN) is None
