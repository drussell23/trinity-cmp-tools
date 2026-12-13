"""The engine's side of carrying: failure signatures, the tie-break, branch trees, carrying end to end,
drift, and promoting a verified branch's results once it has merged."""
import json, os, subprocess, sys
from pathlib import Path
import pytest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cleanroom_stub  # noqa: E402
from cleanroom_stub import ROOM  # noqa: E402
from cmp import cache, engine, governor, graph, profiles, promote, reuse, sizer

PY = sys.executable
POLICY = {"min_lanes": 1, "max_lanes": 2, "max_pageins_per_s": 1e9, "min_free_mem_mb": 0, "max_load_per_core": 1e9, "look_every_s": 0.05,
          "file_cap_s": 60, "test_timeout_s": 30, "claim_poll_s": 0.05, "thread_caps": {"OMP_NUM_THREADS": 1}, "disabled_plugins": []}
SIZING = {"doc_only_globs": ["*.md"], "always_full_globs": ["pytest.ini"], "full_suite_fan_in_ratio": 0.6,
          "max_package_folder_files": 2, "static_reach_depth": 1, "reverse_index_max_age_commits": 3,
          "anchor_every_n_focused_merges": 2, "canary_budget_s": 1.0}
RULES = {"max_merge_hops": 3, "audit_sample_ratio": 0.0, "sizing": SIZING}
BASE = {"tests/test_ok.py": "def test_a():\n    assert True\n",
        "tests/test_pre.py": "def test_old():\n    assert False, 'old reason'\n",
        "tests/test_env.py": "import os\ndef test_e():\n    assert open(os.environ['DRIFT_FILE']).read() == 'pass'\n",
        "pytest.ini": "[pytest]\n", ".gitignore": "__pycache__/\n"}


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def commit(root, files):
    for rel, text in files.items():
        (Path(root) / rel).parent.mkdir(parents=True, exist_ok=True)
        (Path(root) / rel).write_text(text)
    if not (Path(root) / ".git").exists():
        git(root, "init", "-q")
    git(root, "add", "--", *files) if files else None
    git(root, "commit", "-q", "--allow-empty", "-m", "x")
    return str(root)


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("CMP_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("RUNNER_CONTROL", str(tmp_path / "rc.json"))
    monkeypatch.setenv("DRIFT_FILE", str(tmp_path / "drift.txt"))
    monkeypatch.delenv("OMP_NUM_THREADS", raising=False)
    monkeypatch.setattr(engine, "jarvis_running", lambda: False)
    monkeypatch.setattr(graph, "STATE", tmp_path / "graph.json")
    (tmp_path / "drift.txt").write_text("pass")
    base = [commit(tmp_path / n, BASE) for n in ("base", "base2")]
    branch = [commit(tmp_path / n, {**BASE, "tests/test_added.py": "def test_x():\n    pass\n"}) for n in ("branch", "branch2")]
    files = sorted([*BASE, "tests/test_added.py"])
    files = [f for f in files if f.startswith("tests/")]
    (tmp_path / "list.txt").write_text("\n".join(files) + "\n")

    def go(name, rules=RULES, base_trees=base, branch_trees=branch):
        job = {"name": name, "priority": 0, "lane": "", "branch_trees": branch_trees, "base_trees": base_trees,
               "list": str(tmp_path / "list.txt"), "out": str(tmp_path / f"out_{name}")}
        Path(job["out"]).mkdir(exist_ok=True)
        Path(job["out"], "records.jsonl").write_text("")
        gov = governor.Governor(governor.Limits.of(POLICY), lambda: governor.machine(None))
        run = engine.Run(engine.Settings(PY, POLICY, rules, "off", cleanroom=ROOM), [job], gov, tmp_path / "profiles.json", None)
        run.load()
        run.loop()
        rc = engine.report(run)
        return run, rc, json.loads(Path(job["out"], "verdict.json").read_text())
    return tmp_path, base, branch, go


def advance(trees, files):
    """A merge on main: the same new commit content in every base tree."""
    for tree in trees:
        commit(tree, files)


# ------------------------------------------------------------------ signatures and the tie-break
def test_a_signature_is_the_exception_and_its_message_without_tree_temp_or_address_noise():
    one = engine.signature("FAILED t.py::a - ValueError: bad /w/tree1/x.py at 0x7f00aa in /tmp/pytest-of-u/pytest-12/f", "/w/tree1")
    two = engine.signature("FAILED t.py::a - ValueError: bad /w/tree2/x.py at 0x7f00bb in /tmp/pytest-of-u/pytest-99/f", "/w/tree2")
    assert one == two and one.startswith("ValueError|")
    assert engine.signature("FAILED t.py::a - ValueError: bad 1", "") != engine.signature("FAILED t.py::a - ValueError: bad 2", "")
    assert engine.signature("FAILED t.py::a - assert 1 == 2").startswith("|")
    assert engine.signature("FAILED t.py::a") == engine.signature("FAILED t.py::b")
    assert engine.signature("ERROR t.py::a - KeyError: 'k'").startswith("KeyError|")
    priv = engine.signature("FAILED t::a - OSError: /private/var/folders/ab/T/x1 gone", "")
    assert priv == engine.signature("FAILED t::a - OSError: /var/folders/zz/T/x2 gone", "")


def test_parse_keeps_a_signature_for_every_failure_it_names():
    text = "FAILED t.py::a - ValueError: x\nERROR t.py::b - KeyError: y\n1 failed, 1 error in 0.1s\n"
    result = engine.parse(text, 1, False, "t.py")
    assert set(result["signatures"]) == set(result["failures"]) == {"FAILED t.py::a", "ERROR t.py::b"}
    assert result["signatures"]["FAILED t.py::a"].startswith("ValueError|")
    timed = engine.parse("", -9, True, "t.py")
    assert timed["signatures"] == {"TIMEOUT t.py": ""}
    assert engine.parse("", 0, False, "t.py")["signatures"] == {"NOSUMMARY t.py": ""}


@pytest.mark.parametrize("main, first, again, said", [
    ("A", "A", "A", "pre-existing"), ("A", "B", "A", "pre-existing"), ("A", "B", "B", "changed"),
    ("A", "B", "C", "flake"), ("A", "B", None, "flake"), (None, "B", "B", "BRANCH-ONLY"), (None, "B", None, "flake")])
def test_each_failure_is_judged_by_live_main_and_the_branchs_second_run(main, first, again, said):
    def result(sig):
        return {"failures": ["F"] if sig else [], "signatures": {"F": sig} if sig else {}}
    assert engine.verdict("F", result(main), result(first), result(again)) == said


def test_a_cached_failure_the_branch_fails_differently_is_settled_live_and_called_changed(world):
    tmp, base, branch, go = world
    go("first")
    for tree in branch:
        commit(tree, {"tests/test_pre.py": "def test_old():\n    assert False, 'new reason'\n"})
    run, rc, doc = go("second")
    assert doc["changed"] == ["FAILED tests/test_pre.py::test_old"] and doc["pre-existing"] == []
    assert set(doc) == {"job", "base_tree_id", "base_commit", "files", "expected", "valid", "passed", "paired_files", "pre-existing",
                        "BRANCH-ONLY", "changed", "flake", "main_side", "drift", "branch_tree_id", "branch_why", "key_parts",
                        "branch_side"}
    assert rc == 0 and doc["paired_files"] == 1


def test_a_cached_failure_the_branch_fails_the_same_way_is_pre_existing_without_a_live_pair(world):
    tmp, base, branch, go = world
    run, rc, doc = go("first")
    assert doc["pre-existing"] == ["FAILED tests/test_pre.py::test_old"] and doc["paired_files"] == 0


# ------------------------------------------------------------------ branch trees
def test_a_branch_tree_is_one_tree_only_when_nothing_is_unstaged_or_untracked(world):
    tmp, base, branch, go = world
    one, why = engine.branch_state(branch)
    assert why == "" and one == git(branch[0], "rev-parse", "HEAD^{tree}")
    Path(branch[0], "tests/test_ok.py").write_text("# staged\n")
    git(branch[0], "add", "tests/test_ok.py")
    assert engine.branch_state(branch[:1]) == (git(branch[0], "write-tree"), "")
    assert engine.branch_state(branch) == (None, "its branch trees do not hold one tree")
    Path(branch[0], "tests/test_ok.py").write_text("# not staged\n")
    assert engine.branch_state(branch[:1])[1].endswith("has unstaged or untracked changes")
    git(branch[0], "checkout", "HEAD", "--", "tests/test_ok.py")
    Path(branch[0], "stray.txt").write_text("x")
    assert engine.branch_state(branch[:1])[0] is None


# ------------------------------------------------------------------ carrying end to end
def test_after_a_merge_that_reaches_nothing_main_is_carried_not_run(world, monkeypatch):
    tmp, base, branch, go = world
    run, rc, first = go("first")
    assert first["main_side"]["fresh"] == 3 and first["branch_tree_id"] == git(branch[0], "rev-parse", "HEAD^{tree}")
    advance(base, {"docs/notes.md": "a merge that reaches no test\n"})
    ran = []
    real = engine.run_once
    monkeypatch.setattr(engine, "run_once", lambda s, tree, f: ran.append((tree, f)) or real(s, tree, f))
    run, rc, doc = go("second")
    assert rc == 0 and doc["main_side"] == {"carried": 3}
    assert not [t for t, _ in ran if t in base]
    head = git(base[0], "rev-parse", "HEAD")
    kept = cache.get(run.settings.key(engine.tree_id(base[0]), "tests/test_ok.py", run.settings.caps))
    assert kept["recorded_at"] == head and kept["carried_from"]["commit"] != head
    assert profiles.load(tmp / "profiles.json")["tests/test_ok.py"]["reach"]["commit"] == head
    assert reuse.lineage_get(reuse.lineage_name("tests/test_ok.py", run.settings.parts(run.settings.caps)))["commit"] == head
    run, rc, doc = go("third")
    assert doc["main_side"] == {"exact": 3}


def test_a_merge_that_reaches_a_test_runs_that_tests_main_fresh_and_says_why(world):
    tmp, base, branch, go = world
    go("first")
    advance(base, {"tests/test_ok.py": "def test_a():\n    assert 1\n"})
    run, rc, doc = go("second")
    assert doc["main_side"] == {"carried": 2, "fresh": 1, "fresh because: sizing the range picks it": 1}


def test_without_rules_main_is_exact_or_fresh_and_an_anchor_never_carries(world):
    tmp, base, branch, go = world
    go("first", rules=None)
    advance(base, {"docs/notes.md": "x\n"})
    run, rc, doc = go("second", rules=None)
    assert doc["main_side"] == {"fresh": 3, "fresh because: off": 3}
    advance(base, {"docs/notes.md": "y\n"})
    job = {"name": "anchor", "priority": 0, "lane": "", "anchor": True, "branch_trees": [], "base_trees": base,
           "list": str(tmp / "list.txt"), "out": str(tmp / "out_anchor")}
    Path(job["out"]).mkdir()
    Path(job["out"], "records.jsonl").write_text("")
    run = engine.Run(engine.Settings(PY, POLICY, RULES, "", cleanroom=ROOM), [job], governor.Governor(governor.Limits.of(POLICY), lambda: governor.machine(None)),
                     tmp / "profiles.json", None)
    run.load()
    run.loop()
    assert engine.report(run) == 0
    assert json.loads(Path(job["out"], "verdict.json").read_text())["main_side"]["fresh because: an anchor runs main fresh"] == 3


def test_a_carried_result_an_audit_cannot_reproduce_twice_is_drift_and_the_run_is_invalid(world):
    tmp, base, branch, go = world
    go("first")
    advance(base, {"docs/notes.md": "x\n"})
    (tmp / "drift.txt").write_text("fail")                       # an input outside the repository changed
    run, rc, doc = go("second", rules={**RULES, "audit_sample_ratio": 1.0})
    assert rc == engine.INVALID and not doc["valid"] and doc["drift"]["file"] == "tests/test_env.py"
    kinds = {k: v for k, v in doc["main_side"].items() if not k.startswith("fresh because")}
    assert doc["main_side"]["audit drift"] == 1 and sum(kinds.values()) == 3 and "carried" not in kinds
    assert reuse.flagged()["file"] == "tests/test_env.py"
    advance(base, {"docs/notes.md": "y\n"})
    run, rc, doc = go("third")
    assert doc["main_side"]["fresh"] == 3


def test_an_entry_with_failures_and_no_signatures_is_filled_again(world):
    tmp, base, branch, go = world
    run, rc, doc = go("first")
    name = run.settings.key(engine.tree_id(base[0]), "tests/test_pre.py", run.settings.caps)
    cache.put(name, {k: v for k, v in cache.get(name).items() if k != "signatures"})
    run, rc, doc = go("second")
    assert doc["main_side"] == {"exact": 2, "fresh": 1, "fresh because: no earlier entry": 1} or doc["main_side"]["fresh"] == 1
    assert isinstance(cache.get(name)["signatures"], dict)


# ------------------------------------------------------------------ promotion
def merged(base, branch):
    """Main takes the branch: the base trees now hold exactly the branch's tree."""
    advance(base, {"tests/test_added.py": "def test_x():\n    pass\n"})
    assert engine.tree_id(base[0]) == git(branch[0], "rev-parse", "HEAD^{tree}")


def test_a_verified_branch_becomes_mains_cache_once_main_holds_its_tree(world):
    tmp, base, branch, go = world
    run, rc, doc = go("pr")
    with pytest.raises(ValueError, match="is not the verified tree"):
        promote.promote(tmp / "out_pr", base[0], run.settings, tmp / "profiles.json")
    merged(base, branch)
    said = promote.promote(tmp / "out_pr", base[0], run.settings, tmp / "profiles.json")
    assert said == {"promoted": 4}
    head, tree = git(base[0], "rev-parse", "HEAD"), engine.tree_id(base[0])
    entry = cache.get(run.settings.key(tree, "tests/test_added.py", run.settings.caps))
    assert entry["recorded_at"] == head and entry["promoted_from"] == str(tmp / "out_pr") and "verdicts" not in entry
    kept = profiles.load(tmp / "profiles.json")["tests/test_added.py"]
    assert kept["reach"]["commit"] == head and kept["duration_s"] > 0      # reach is added to what was kept, never replaces it
    held = reuse.lineage_get(reuse.lineage_name("tests/test_added.py", run.settings.parts(run.settings.caps)))
    assert held["commit"] == head
    run, rc, doc = go("next")
    assert doc["main_side"] == {"exact": 4}
    assert promote.promote(tmp / "out_pr", base[0], run.settings, tmp / "profiles.json") == {"already kept": 4}


@pytest.mark.parametrize("change, why", [
    ({"valid": False}, "not whole and valid"), ({"drift": {"file": "x"}}, "saw drift"),
    ({"BRANCH-ONLY": ["F"]}, "BRANCH-ONLY"), ({"changed": ["F"]}, "changed"),
    ({"branch_tree_id": None, "branch_why": "dirty"}, "recorded no branch tree (dirty)"),
    ({"key_parts": ["other"]}, "pytest arguments or caps differ")])
def test_promotion_is_refused_whole_when_the_run_cannot_be_trusted(world, change, why):
    tmp, base, branch, go = world
    run, rc, doc = go("pr")
    merged(base, branch)
    Path(tmp, "out_pr", "verdict.json").write_text(json.dumps({**doc, **change}))
    with pytest.raises(ValueError, match=why.replace("(", r"\(").replace(")", r"\)")):
        promote.promote(tmp / "out_pr", base[0], run.settings, tmp / "profiles.json")
    assert cache.get(run.settings.key(engine.tree_id(base[0]), "tests/test_added.py", run.settings.caps)) is None


def test_a_record_that_was_not_clean_or_lacks_its_footprint_is_left_for_main_to_run(world):
    tmp, base, branch, go = world
    run, rc, doc = go("pr")
    merged(base, branch)
    records = [json.loads(line) for line in Path(tmp, "out_pr", "records.jsonl").read_text().splitlines()]
    records[0]["verdicts"] = {"FAILED x": "flake"}
    records[1].pop("opened")
    records[2].update(failures=["FAILED x::y"], signatures=None, verdicts={"FAILED x::y": "pre-existing"})
    records.append({"file": "tests/gone.py", "missing": True, "failures": [], "verdicts": {}})
    Path(tmp, "out_pr", "records.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    said = promote.promote(tmp / "out_pr", base[0], run.settings, tmp / "profiles.json")
    assert said["skipped: a failure that was not pre-existing"] == 1 and said["skipped: no runtime footprint"] == 1
    assert said["skipped: not on the branch"] == 1
    assert said["skipped: failures without signatures"] == 1 and said["promoted"] == 1


def test_the_promote_command_refuses_with_70_and_promotes_with_0(world, capsys):
    tmp, base, branch, go = world
    run, rc, doc = go("pr")
    for tree in base:
        commit(tree, cleanroom_stub.files(POLICY))
    argv = ["--out", str(tmp / "out_pr"), "--tree", base[0], "--python", PY, "--profiles", str(tmp / "profiles.json")]
    assert promote.main(argv) == engine.INVALID and "REFUSED" in capsys.readouterr().err
    for tree in branch:
        commit(tree, cleanroom_stub.files(POLICY))
    run, rc, doc = go("pr")
    merged(base, branch)
    capsys.readouterr()
    assert promote.main(argv) == 0 and json.loads(capsys.readouterr().out) == {"promoted": 4}


def test_a_branch_tree_changed_during_the_run_cannot_be_promoted(world, monkeypatch):
    tmp, base, branch, go = world
    real = engine.run_once
    def touching(settings, tree, file):
        if tree == branch[0]:
            Path(tree, "tests/test_ok.py").write_text("def test_a():\n    assert True  # touched\n")
        return real(settings, tree, file)
    monkeypatch.setattr(engine, "run_once", touching)
    run, rc, doc = go("pr")
    assert doc["branch_tree_id"] is None and doc["branch_why"] == "its branch trees changed during the run"


def test_promotion_onto_a_main_tree_with_uncommitted_changes_is_refused(world):
    tmp, base, branch, go = world
    run, rc, doc = go("pr")
    merged(base, branch)
    Path(base[0], "tests/test_ok.py").write_text("# edited, not committed\n")
    with pytest.raises(ValueError, match="uncommitted"):
        promote.promote(tmp / "out_pr", base[0], run.settings, tmp / "profiles.json")


def test_a_failure_naming_its_own_tree_matches_mains_though_the_trees_differ(world, monkeypatch):
    """The message holds the file's path, which differs between the main and branch worktrees. Real
    worktrees are not under a temp folder, so only the tree's own path may be taken out here."""
    tmp, base, branch, go = world
    monkeypatch.setattr(engine, "NOISE", engine.re.compile(r"0x[0-9a-fA-F]+"))
    monkeypatch.setenv("COLUMNS", "1000")          # pytest cuts a summary line to the width; keep the path whole
    for tree in [*base, *branch]:
        commit(tree, {"tests/test_path.py": "def test_p():\n    assert False, __file__\n"})
    (tmp / "list.txt").write_text((tmp / "list.txt").read_text() + "tests/test_path.py\n")
    run, rc, doc = go("pr")
    assert "FAILED tests/test_path.py::test_p" in doc["pre-existing"] and doc["changed"] == [] and doc["paired_files"] == 0


def test_parse_takes_the_trees_own_path_out_of_each_signature():
    one = engine.parse("FAILED t.py::a - AssertionError: /w/one/tests/t.py\n1 failed in 0.1s\n", 1, False, "t.py", "/w/one")
    two = engine.parse("FAILED t.py::a - AssertionError: /w/two/tests/t.py\n1 failed in 0.1s\n", 1, False, "t.py", "/w/two")
    assert one["signatures"] == two["signatures"]
