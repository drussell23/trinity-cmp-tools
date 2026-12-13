"""A branch's next tree reuses what its earlier run proved, where the change between the two trees
cannot reach (cmp.branchcarry)."""
import json, os, sys
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cleanroom_stub import ROOM  # noqa: E402
from cmp import engine, governor
from test_cmp_promote import POLICY, PY, RULES, commit, git, world  # noqa: F401  (world is the shared fixture)


def rerun(tmp, base, branch, name, branch_from, rules=RULES):
    job = {"name": name, "priority": 0, "lane": "", "branch_trees": branch, "base_trees": base,
           "list": str(tmp / "list.txt"), "out": str(tmp / f"out_{name}"), "branch_from": str(branch_from)}
    job["branch_earlier"] = __import__("cmp.branchcarry", fromlist=["x"]).earlier(job)
    Path(job["out"]).mkdir(exist_ok=True)
    Path(job["out"], "records.jsonl").write_text("")
    gov = governor.Governor(governor.Limits.of(POLICY), lambda: governor.machine(None))
    run = engine.Run(engine.Settings(PY, POLICY, rules, "off", cleanroom=ROOM), [job], gov, tmp / "profiles.json", None)
    run.load()
    run.loop()
    rc = engine.report(run)
    records = [json.loads(line) for line in Path(job["out"], "records.jsonl").read_text().splitlines()]
    return rc, json.loads(Path(job["out"], "verdict.json").read_text()), {r["file"]: r for r in records}


def first_run(world):
    tmp, base, branch, go = world
    run, rc, doc = go("pr")
    assert rc == 0 and doc["valid"]
    for tree in branch:                                        # worktrees share one object store
        git(tree, "fetch", "-q", base[0], "HEAD")
    return tmp, base, branch, doc


def test_a_branch_change_nothing_reaches_carries_every_record(world):
    tmp, base, branch, doc = first_run(world)
    for tree in branch:
        commit(tree, {"notes/plan.md": "later\n"})
    rc, again, records = rerun(tmp, base, branch, "pr2", tmp / "out_pr")
    assert rc == 0 and again["valid"] and again["files"] == doc["files"]
    assert again["branch_side"]["carried"] == 4 and again["branch_side"]["ran"] == 0, again["branch_side"]
    assert all(r["branch_carried"] == doc["branch_tree_id"] for r in records.values())
    assert again["pre-existing"] == doc["pre-existing"] and again["branch_tree_id"] != doc["branch_tree_id"]


def test_a_changed_test_file_runs_and_the_rest_carry(world):
    tmp, base, branch, doc = first_run(world)
    for tree in branch:
        commit(tree, {"tests/test_ok.py": "def test_a():\n    assert 1\n"})
    rc, again, records = rerun(tmp, base, branch, "pr2", tmp / "out_pr")
    assert again["valid"] and again["branch_side"]["carried"] == 3 and again["branch_side"]["ran"] == 1
    assert "branch_carried" not in records["tests/test_ok.py"] and "branch_carried" in records["tests/test_pre.py"]


def test_rerunning_into_the_same_folder_reads_the_earlier_run_first(world):
    tmp, base, branch, doc = first_run(world)
    for tree in branch:
        commit(tree, {"notes/plan.md": "later\n"})
    rc, again, records = rerun(tmp, base, branch, "pr", tmp / "out_pr")
    assert again["valid"] and again["branch_side"]["carried"] == 4


def test_an_earlier_run_that_cannot_stand_carries_nothing_and_says_why(world):
    tmp, base, branch, doc = first_run(world)
    rc, again, records = rerun(tmp, base, branch, "pr2", tmp / "nowhere")
    assert again["valid"] and again["branch_side"] == {"carried": 0, "why_not": "no readable earlier run", "ran": 0}
    for tree in base:
        commit(tree, {"notes/main.md": "moved\n"})
    for tree in branch:
        git(tree, "fetch", "-q", base[0], "HEAD")
    rc, other, _ = rerun(tmp, base, branch, "pr3", tmp / "out_pr")
    assert other["branch_side"]["why_not"] == "the earlier run is on another base"


def test_branch_trees_that_differ_carry_nothing_and_say_why(world):
    """A record is carried for the branch's one tree; when its copies hold different trees there is no
    one tree to carry for, so every file runs."""
    tmp, base, branch, doc = first_run(world)
    assert len(branch) > 1
    commit(branch[0], {"notes/plan.md": "only in one copy\n"})
    rc, again, records = rerun(tmp, base, branch, "pr2", tmp / "out_pr")
    assert again["branch_side"]["why_not"] == "this run's branch trees do not hold one tree"
    assert again["branch_side"]["carried"] == 0
    assert not any("branch_carried" in r for r in records.values())


def test_an_audited_file_whose_outcome_changed_voids_the_run(world):
    tmp, base, branch, doc = first_run(world)
    for tree in branch:
        commit(tree, {"notes/plan.md": "later\n"})
    (tmp / "drift.txt").write_text("fail")                       # an input no footprint can see
    rc, again, records = rerun(tmp, base, branch, "pr2", tmp / "out_pr", rules={**RULES, "audit_sample_ratio": 1.0})
    assert rc == engine.INVALID and not again["valid"] and again["drift"]["file"] == "tests/test_env.py"
    assert again["branch_side"]["carried"] == 0 and again["branch_side"]["ran"] == 4


def _edit_records(out, file, change):
    """Rewrite one earlier record (as an older or damaged run would have kept it)."""
    path = Path(out, "records.jsonl")
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    path.write_text("".join(json.dumps(change(r) if r["file"] == file else r) + "\n" for r in rows))


def test_with_carrying_off_nothing_is_carried_and_it_says_so(world):
    tmp, base, branch, doc = first_run(world)
    for tree in branch:
        commit(tree, {"notes/plan.md": "later\n"})
    rc, again, records = rerun(tmp, base, branch, "pr2", tmp / "out_pr", rules=None)
    assert again["branch_side"]["carried"] == 0
    assert again["branch_side"]["why_not"].startswith("carrying is off"), again["branch_side"]


def test_a_file_whose_main_footprint_was_never_kept_runs(world):
    """A change nothing reaches still cannot be judged against a side with no footprint: the file runs."""
    tmp, base, branch, doc = first_run(world)
    _edit_records(tmp / "out_pr", "tests/test_pre.py", lambda r: {k: v for k, v in r.items() if k != "base_reach"})
    for tree in branch:
        commit(tree, {"notes/plan.md": "later\n"})
    rc, again, records = rerun(tmp, base, branch, "pr2", tmp / "out_pr")
    assert "branch_carried" not in records["tests/test_pre.py"]
    assert again["branch_side"]["carried"] == 3 and again["branch_side"]["ran"] == 1


def test_a_record_of_a_missing_file_is_never_carried(world):
    tmp, base, branch, doc = first_run(world)
    _edit_records(tmp / "out_pr", "tests/test_ok.py",
                  lambda r: {"file": r["file"], "missing": True, "summary": "MISSING", "branch_tree_id": r.get("branch_tree_id")})
    for tree in branch:
        commit(tree, {"notes/plan.md": "later\n"})
    rc, again, records = rerun(tmp, base, branch, "pr2", tmp / "out_pr")
    assert again["valid"] and "branch_carried" not in records["tests/test_ok.py"]
    assert again["branch_side"]["carried"] == 3


def test_a_whole_policy_reader_runs_when_only_a_comment_changed(world):
    """No section changed, so no footprint meets the change; the file read the whole policy file, whose bytes
    did change: only its input digest sees it, and it runs."""
    tmp, base, branch, go = world
    policy = "backend/core/ouroboros/governance/brain_selection_policy.yaml"
    for tree in branch:
        commit(tree, {policy: "# first\nsome_section:\n  value: 1\n"})
    tmp, base, branch, doc = first_run((tmp, base, branch, go))
    _edit_records(tmp / "out_pr", "tests/test_ok.py", lambda r: {**r, "policy": ["*"]})
    for tree in branch:
        commit(tree, {policy: "# second\nsome_section:\n  value: 1\n"})
    rc, again, records = rerun(tmp, base, branch, "pr2", tmp / "out_pr")
    assert "branch_carried" not in records["tests/test_ok.py"]
    assert again["branch_side"]["carried"] == 3 and again["branch_side"]["ran"] == 1, again["branch_side"]
