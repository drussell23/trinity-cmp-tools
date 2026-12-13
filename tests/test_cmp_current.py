"""Whether a verdict still holds after main moves (cmp.current), and promotion of a branch whose merge
brought main's later changes with it."""
import json, os, sys
from pathlib import Path
import pytest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cmp import current, engine, promote, reuse
from test_cmp_promote import RULES, advance, commit, git, merged, world  # noqa: F401  (world is the shared fixture)

ADDED = {"tests/test_added.py": "def test_x():\n    pass\n"}


def verified(world):
    """A clean comparison of the branch, with its verified tree's objects in main's repositories (as worktrees share them)."""
    tmp, base, branch, go = world
    run, rc, doc = go("pr")
    for tree in base:
        git(tree, "fetch", "-q", branch[0], "HEAD")
    return tmp, base, branch, run, doc


def judge(tmp, base, run, rules=RULES):
    return current.judge(tmp / "out_pr", base[0], run.settings, rules)


def test_a_verdict_is_current_while_main_has_not_moved(world):
    tmp, base, branch, run, doc = verified(world)
    assert judge(tmp, base, run) == (True, ["main has not moved since the run"])


@pytest.mark.parametrize("change", [{"notes/plan.md": "a plan\n"}, {"backend/unused.py": "X = 1\n"}])
def test_a_change_nothing_the_run_judged_reaches_leaves_it_current(world, change):
    tmp, base, branch, run, doc = verified(world)
    advance(base, change)
    ok, why = judge(tmp, base, run)
    assert ok and "1 file(s) changed, none reaches the 4 file(s) the run judged" in why[0]


def test_a_change_a_judged_file_rests_on_makes_it_stale_and_names_the_file(world):
    tmp, base, branch, run, doc = verified(world)
    advance(base, {"tests/test_ok.py": "def test_a():\n    assert 1\n"})
    ok, why = judge(tmp, base, run)
    assert not ok and any(line.startswith("tests/test_ok.py: ") for line in why)
    assert not any(line.startswith("tests/test_pre.py") for line in why)
    assert not any("did not judge" in line for line in why)              # the run judged it: only reached, never unseen


def test_a_test_main_added_that_the_run_never_judged_makes_it_stale(world):
    tmp, base, branch, run, doc = verified(world)
    advance(base, {"tests/test_new_on_main.py": "def test_n():\n    pass\n"})
    ok, why = judge(tmp, base, run)
    assert not ok and any("did not judge: tests/test_new_on_main.py" in line for line in why)


def test_main_changing_a_file_the_branch_changed_makes_it_stale(world):
    tmp, base, branch, run, doc = verified(world)
    advance(base, {"tests/test_added.py": "def test_x():\n    assert 2\n"})
    ok, why = judge(tmp, base, run)
    assert not ok and any("the branch changed too: tests/test_added.py" in line for line in why)


def test_an_always_full_file_or_too_many_merges_since_makes_it_stale(world):
    tmp, base, branch, run, doc = verified(world)
    advance(base, {"pytest.ini": "[pytest]\n# x\n"})
    assert judge(tmp, base, run) == (False, ["pytest.ini changed since (always_full_globs)"])
    for n in range(RULES["max_merge_hops"]):
        advance(base, {f"notes/{n}.md": "x\n"})
    ok, why = judge(tmp, base, run, {**RULES, "sizing": {**RULES["sizing"], "always_full_globs": []}})
    assert not ok and "merges since (max_merge_hops 3)" in why[0]


@pytest.mark.parametrize("change, said", [
    ({"valid": False}, "not whole and valid"), ({"drift": {"file": "x"}}, "saw drift"),
    ({"branch_tree_id": None}, "no branch tree"), ({"base_commit": None}, "no base commit"),
    ({"key_parts": ["other"]}, "pytest arguments or caps differ")])
def test_a_verdict_that_cannot_stand_is_never_current(world, change, said):
    tmp, base, branch, run, doc = verified(world)
    Path(tmp, "out_pr", "verdict.json").write_text(json.dumps({**doc, **change}))
    ok, why = judge(tmp, base, run)
    assert not ok and said in why[0]


def test_without_carrying_rules_or_the_verified_tree_nothing_is_current(world):
    tmp, base, branch, go = world
    run, rc, doc = go("pr")
    advance(base, {"notes/plan.md": "x\n"})
    assert judge(tmp, base, run, None) == (False, ["the policy has no complete cmp_cache section"])
    ok, why = judge(tmp, base, run)                      # the branch's tree was never fetched here
    assert not ok and "is not in this repository" in why[0]


def test_a_file_with_no_recorded_footprint_is_reached_and_one_main_lacked_has_no_main_side(world):
    tmp, base, branch, run, doc = verified(world)
    lines = Path(tmp, "out_pr", "records.jsonl").read_text().splitlines()
    added = [json.loads(line) for line in lines if json.loads(line)["file"] == "tests/test_added.py"][0]
    assert added["base_summary"] == "MISSING" and [side for side, _ in current._footprints(added)] == ["branch"]
    lines = [line for line in lines if json.loads(line)["file"] != "tests/test_added.py"]
    first = json.loads(lines[0])
    first.pop("base_reach")
    Path(tmp, "out_pr", "records.jsonl").write_text("\n".join([json.dumps(first), *lines[1:]]) + "\n")
    advance(base, {"notes/plan.md": "x\n"})
    ok, why = judge(tmp, base, run)
    assert not ok and why == [f"{first['file']}: no main footprint was recorded"]


def test_the_command_line_says_current_or_stale_with_its_exit(world, capsys, monkeypatch):
    tmp, base, branch, run, doc = verified(world)
    advance(base, {"notes/plan.md": "x\n"})
    capsys.readouterr()                                   # the comparison's own output
    monkeypatch.setattr(current, "judge", lambda out, tree, settings, rules: (True, ["fine"]))
    monkeypatch.setattr(engine, "settings_of", lambda python, policy_file, doc, *rest: run.settings)
    (Path(base[0]) / "backend/core/ouroboros/governance").mkdir(parents=True, exist_ok=True)
    (Path(base[0]) / current.sizer.POLICY_PATH).write_text("comparison: {}\n")
    assert current.main(["--out", str(tmp / "out_pr"), "--tree", base[0], "--python", sys.executable]) == 0
    assert capsys.readouterr().out == "CURRENT\n  - fine\n"
    monkeypatch.setattr(current, "judge", lambda out, tree, settings, rules: (False, ["no"]))
    assert current.main(["--out", str(tmp / "out_pr"), "--tree", base[0], "--python", sys.executable]) == current.INVALID
    assert capsys.readouterr().out == "STALE\n  - no\n"
    assert current.main(["--out", str(tmp / "absent"), "--tree", base[0], "--python", sys.executable]) == current.INVALID


# ------------------------------------------------------------------ promotion when the merge brought main's changes along
def test_a_merge_that_also_brought_unread_changes_still_promotes_every_file(world):
    tmp, base, branch, run, doc = verified(world)
    advance(base, {"notes/plan.md": "x\n"})
    advance(base, ADDED)                                  # the branch merges onto the moved main
    assert engine.tree_id(base[0]) != doc["branch_tree_id"]
    assert promote.promote(tmp / "out_pr", base[0], run.settings, tmp / "profiles.json") == {"promoted": 4}


def test_a_file_the_merge_added_changes_reach_is_left_for_main_to_run(world):
    tmp, base, branch, run, doc = verified(world)
    advance(base, {"tests/test_ok.py": "def test_a():\n    assert 1\n"})
    advance(base, ADDED)
    said = promote.promote(tmp / "out_pr", base[0], run.settings, tmp / "profiles.json")
    assert said["promoted"] == 3 and sum(n for k, n in said.items() if k.startswith("skipped: what the merge added reaches it")) == 1


def test_main_that_does_not_hold_the_branchs_files_as_verified_is_refused_whole(world):
    tmp, base, branch, run, doc = verified(world)
    advance(base, {"notes/plan.md": "x\n"})              # moved, but the branch is not merged
    with pytest.raises(ValueError, match="does not hold 1 of the branch's files as verified"):
        promote.promote(tmp / "out_pr", base[0], run.settings, tmp / "profiles.json")
    advance(base, {"tests/test_added.py": "def test_x():\n    assert 3\n"})   # merged differently
    with pytest.raises(ValueError, match="does not hold 1 of the branch's files"):
        promote.promote(tmp / "out_pr", base[0], run.settings, tmp / "profiles.json")


def test_a_merge_with_an_always_full_change_or_no_rules_is_refused_whole(world):
    tmp, base, branch, run, doc = verified(world)
    advance(base, {"pytest.ini": "[pytest]\n# y\n"})
    advance(base, ADDED)
    with pytest.raises(ValueError, match="cannot be judged: pytest.ini changed since"):
        promote.promote(tmp / "out_pr", base[0], run.settings, tmp / "profiles.json")
    run.settings.rules, run.settings.rules_off = None, "carrying is off here"
    with pytest.raises(ValueError, match="is not the verified tree .*, and carrying is off here"):
        promote.promote(tmp / "out_pr", base[0], run.settings, tmp / "profiles.json")


# ------------------------------------------------------------------ a running job, judged from commits alone
def _job(world):
    """A finished comparison, then main moved; the tree is put back at the old base, as an engine's base trees sit."""
    tmp, base, branch, run, doc = verified(world)
    records = current.load(tmp / "out_pr")[1]
    profiles_now = {r["file"]: {"reach": r["base_reach"]} for r in records if r.get("base_reach")}
    return tmp, base, run, doc, records, profiles_now


def _at_old_base(base, doc):
    main_now = git(base[0], "rev-parse", "HEAD")
    git(base[0], "checkout", "-q", "--detach", doc["base_commit"])
    return main_now


def test_a_job_whose_trees_sit_at_the_old_base_is_judged_from_commits_alone(world):
    tmp, base, run, doc, records, prof = _job(world)
    advance(base, {"notes/plan.md": "x\n"})
    main_now = _at_old_base(base, doc)
    state, why = current.judge_job(base[0], doc["base_commit"], main_now, doc["branch_tree_id"], records, [], prof, RULES)
    assert state == "current" and "none reaches the 4 file(s)" in why[0]
    assert git(base[0], "rev-parse", "HEAD") == doc["base_commit"]           # nothing was checked out


def test_a_job_is_stale_when_main_reaches_a_finished_or_a_waiting_file(world):
    tmp, base, run, doc, records, prof = _job(world)
    advance(base, {"tests/test_ok.py": "def test_a():\n    assert 1\n"})
    main_now = _at_old_base(base, doc)
    done = [r for r in records if r["file"] != "tests/test_ok.py"]
    state, why = current.judge_job(base[0], doc["base_commit"], main_now, doc["branch_tree_id"], done, ["tests/test_ok.py"], prof, RULES)
    assert state == "stale" and any(line.startswith("tests/test_ok.py: ") for line in why)


def test_a_waiting_file_with_no_footprint_is_unknown_and_one_main_lacked_is_judged(world):
    tmp, base, run, doc, records, prof = _job(world)
    advance(base, {"notes/plan.md": "x\n"})
    main_now = _at_old_base(base, doc)
    done = [r for r in records if r["file"] not in ("tests/test_ok.py", "tests/test_added.py")]
    without = {k: v for k, v in prof.items() if k != "tests/test_ok.py"}
    state, why = current.judge_job(base[0], doc["base_commit"], main_now, doc["branch_tree_id"], done,
                                   ["tests/test_ok.py", "tests/test_added.py"], without, RULES)
    assert state == "unknown" and why == ["tests/test_ok.py: no main footprint was recorded"]
    held = current.waiting_records(base[0], doc["base_commit"], ["tests/test_added.py", "tests/test_ok.py"], prof)
    assert held[0] == {"file": "tests/test_added.py", "waiting": True, "base_summary": "MISSING"}
    assert held[1]["base_reach"] == prof["tests/test_ok.py"]["reach"] and current._footprints(held[1])[0][0] == "main"


def test_a_job_that_cannot_be_judged_is_unknown_never_stale(world):
    tmp, base, run, doc, records, prof = _job(world)
    args = (base[0], doc["base_commit"], "no-such-commit", doc["branch_tree_id"], records, [], prof)
    assert current.judge_job(*args, RULES)[0] == "unknown"
    assert current.judge_job(*args, None) == ("unknown", ["the policy has no complete cmp_cache section"])
    same = current.judge_job(base[0], doc["base_commit"], doc["base_commit"], doc["branch_tree_id"], records, [], prof, RULES)
    assert same == ("current", ["main has not moved since the base"])


def test_a_snapshot_of_a_commit_reads_that_commit_not_the_checkout(world):
    tmp, base, run, doc, records, prof = _job(world)
    advance(base, {"tests/test_late.py": "import os\n"})
    main_now = _at_old_base(base, doc)
    snap = reuse.Snapshot(base[0], main_now)
    assert snap.commit == main_now and "tests/test_late.py" in snap.blobs and "tests/test_late.py" in snap.edges
    assert "tests/test_late.py" not in reuse.Snapshot(base[0]).blobs
    span = reuse.Range(snap, doc["base_commit"], RULES)
    assert span.changed == ["tests/test_late.py"] and "tests/test_late.py" in span.picked


def test_a_judging_failure_of_any_kind_is_unknown_never_raised(world, monkeypatch):
    tmp, base, run, doc, records, prof = _job(world)
    broken = {**RULES, "sizing": {}}                                    # present but malformed: KeyError inside
    advance(base, {"backend/x.py": "X = 1\n"})
    main_now = _at_old_base(base, doc)
    state, why = current.judge_job(base[0], doc["base_commit"], main_now, doc["branch_tree_id"], records, [], prof, broken)
    assert state == "unknown" and why[0].startswith("cannot be judged (KeyError)")


# ------------------------------------------------------------------ a footprint alone decides
def _footprint(**given):
    return {"modules": [], "opened": [], "policy": [], "kinds": [], "spine_reader": False, **given}


def _range_at_main(world, change):
    tmp, base, branch, run, doc = verified(world)
    advance(base, change)
    snap = reuse.Snapshot(base[0])
    return snap, reuse.Range(snap, doc["base_commit"], RULES)


def test_a_file_the_sizer_does_not_pick_is_reached_by_what_its_footprint_opened(world):
    snap, span = _range_at_main(world, {"data/table.csv": "a,b\n"})
    assert "tests/test_ok.py" not in span.picked                         # only the footprint can tell
    opened = {"file": "tests/test_ok.py", **_footprint(opened=["data/table.csv"]), "base_reach": _footprint()}
    unread = {"file": "tests/test_ok.py", **_footprint(), "base_reach": _footprint()}
    assert current.reached(span, snap, [opened]) == {"tests/test_ok.py": "its runtime footprint meets the change (branch)"}
    assert current.reached(span, snap, [unread]) == {}
    main_side = {"file": "tests/test_ok.py", **_footprint(), "base_reach": _footprint(opened=["data/table.csv"])}
    assert current.reached(span, snap, [main_side]) == {"tests/test_ok.py": "its runtime footprint meets the change (main)"}


def test_a_record_missing_part_of_its_footprint_cannot_be_judged(world):
    snap, span = _range_at_main(world, {"data/table.csv": "a,b\n"})
    partial = {"file": "tests/test_ok.py", **{k: v for k, v in _footprint().items() if k != "kinds"}, "base_reach": _footprint()}
    assert current.assess(span, snap, [partial]) == ({}, {"tests/test_ok.py": "no branch footprint was recorded"})


def test_a_file_sizing_picks_is_judged_reached_even_without_a_footprint(world):
    """Sizing the range is enough to know: no footprint is needed, so the file is never filed as unjudgeable."""
    snap, span = _range_at_main(world, {"tests/test_ok.py": "def test_a():\n    assert 1\n"})
    bare = {"file": "tests/test_ok.py"}
    assert current.assess(span, snap, [bare]) == ({"tests/test_ok.py": "sizing the range picks it"}, {})


def test_a_record_of_a_file_the_branch_lacks_is_not_judged(world):
    """A MISSING record ran nothing, so it has nothing for a change to reach and nothing to be unsure of."""
    snap, span = _range_at_main(world, {"data/table.csv": "a,b\n"})
    gone = {"file": "tests/test_gone.py", "missing": True, "summary": "MISSING"}
    assert current.assess(span, snap, [gone]) == ({}, {})


def test_main_deleting_a_judged_file_its_footprint_never_listed_reaches_it(world):
    """A test that failed to import leaves no module of its own in its footprint, and sizing does not pick a test
    main deleted: the file's own closure is what still sees the change."""
    tmp, base, branch, run, doc = verified(world)
    for tree in base:
        git(tree, "rm", "-q", "tests/test_ok.py")
        git(tree, "commit", "-q", "-m", "drop a test")
    snap = reuse.Snapshot(base[0])
    span = reuse.Range(snap, doc["base_commit"], RULES)
    assert "tests/test_ok.py" not in span.picked
    unlisted = {"file": "tests/test_ok.py", **_footprint(), "base_reach": _footprint()}
    assert current.reached(span, snap, [unlisted]) == {"tests/test_ok.py": "a file it rests on changed (branch)"}


def test_a_range_with_no_change_reaches_nothing_and_is_unsure_of_nothing(world):
    tmp, base, branch, run, doc = verified(world)
    snap = reuse.Snapshot(base[0])
    span = reuse.Range(snap, doc["base_commit"], RULES)
    assert span.changed == []
    assert current.assess(span, snap, [{"file": "tests/test_ok.py"}]) == ({}, {})
