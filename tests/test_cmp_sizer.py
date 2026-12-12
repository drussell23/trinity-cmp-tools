"""The sizer: DOC_ONLY / FULL / FOCUSED from the diff, the base's policy and the reverse index."""
import json, os, subprocess, sys
from pathlib import Path
import pytest
import yaml
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cmp import graph, sizer
from cmp import profiles as profile_store

P = sizer.POLICY_PATH
SIZING = {"doc_only_globs": ["*.md", "docs/*"], "always_full_globs": ["*/conftest.py", "conftest.py", "pytest.ini"],
          "full_suite_fan_in_ratio": 0.6, "max_package_folder_files": 2,
          "static_reach_depth": 1, "reverse_index_max_age_commits": 3, "anchor_every_n_focused_merges": 2, "canary_budget_s": 1.0}
FILES = {
    P: yaml.safe_dump({"alpha": {"k": 1}, "beta": {"k": 2}, "cmp_sizing": SIZING}),
    sizer.SPINE_PATH: 'KINDS = ("a.one", "b.two")\n',
    "backend/__init__.py": "", "backend/core/__init__.py": "",
    "backend/pkg/__init__.py": "", "backend/pkg/a.py": "X = 1\n", "backend/pkg/b.py": "from . import a\n",
    "backend/other/__init__.py": "", "backend/other/c.py": "def f():\n    from backend.pkg import b\n",
    "backend/third/__init__.py": "", "backend/third/d.py": "Y = 'a.one'\n",
    "docs/guide.md": "hello\n", "pytest.ini": "[pytest]\n", "tests/conftest.py": "import backend.pkg.a\n",
    "tests/test_imports_a.py": "from backend.pkg import a\n",
    "tests/test_imports_b.py": "import backend.pkg.b\n",
    "tests/test_imports_c.py": "from backend.other import c\n",
    "tests/test_runs_a.py": "CMD = ['python', '-m', 'backend.pkg.a']\n",
    "tests/test_doc.py": "def test_x():\n    pass\n",
    "tests/test_names_doc.py": "DOC = 'docs/guide.md'\n",               # names the doc: run on a doc change
    "tests/pkg/test_one.py": "", "tests/pkg/test_two.py": "",
    "tests/big/test_a_family.py": "", "tests/big/test_x1.py": "", "tests/big/test_x2.py": "",
    "tests/test_policy_alpha.py": "", "tests/test_policy_all.py": "",
    "tests/test_policy_beta.py": f"PATH = '{P}'\n",                     # names the policy file: no reach by that
    "tests/big/test_big_init.py": "",
    "tests/test_kind.py": "", "tests/test_reader.py": "", "tests/test_plain.py": "",
}
VETTED = sorted(p for p in FILES if p.startswith("tests/") and p.rsplit("/", 1)[-1].startswith("test_"))


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def write(root, files):
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
        git(root, "add", rel)


def reach(commit, **over):
    return {"commit": commit, "modules": [], "opened": [], "policy": [], "kinds": [], "spine_reader": False, **over}


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(graph, "STATE", tmp_path / "graph.json")
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    write(root, FILES)
    git(root, "commit", "-q", "-m", "base")
    base = git(root, "rev-parse", "HEAD")
    profiles = {t: {"duration_s": 5.0, "reach": reach(base)} for t in VETTED}
    profiles["tests/test_imports_a.py"]["reach"]["modules"] = ["backend/pkg/a.py"]
    profiles["tests/test_doc.py"]["reach"]["opened"] = ["docs/guide.md"]
    profiles["tests/test_policy_alpha.py"]["reach"]["policy"] = ["alpha"]
    profiles["tests/test_policy_all.py"]["reach"]["policy"] = ["*"]
    profiles["tests/test_policy_beta.py"]["reach"]["policy"] = ["beta"]
    profiles["tests/test_policy_beta.py"]["reach"]["opened"] = [P]           # opened by policy_file: sections decide
    profiles["tests/test_kind.py"]["reach"]["kinds"] = ["a.one"]
    profiles["tests/test_reader.py"]["reach"]["spine_reader"] = True
    profiles["tests/test_plain.py"]["duration_s"] = 0.4
    profiles["tests/pkg/test_one.py"]["duration_s"] = 0.5
    def decide(files, prof=None):
        write(root, files)
        return sizer.classify(str(root), base, VETTED, prof if prof is not None else profiles)
    return root, base, profiles, decide


def test_nothing_changed_is_undecided(world):
    root, base, profiles, decide = world
    with pytest.raises(sizer.Undecided):
        decide({})


def test_a_doc_only_change_runs_only_what_opened_or_names_the_doc(world):
    d = world[3]({"docs/guide.md": "changed\n"})
    assert d["tier"] == "DOC_ONLY" and d["files"] == ["tests/test_doc.py", "tests/test_names_doc.py"]


def test_one_code_file_beside_a_doc_is_not_doc_only(world):
    d = world[3]({"docs/guide.md": "changed\n", "backend/third/d.py": "Y = 2\n"})
    assert d["tier"] == "FOCUSED"


def test_an_always_full_file_decides_full_and_says_why(world):
    d = world[3]({"tests/conftest.py": "import backend.pkg.b\n"})
    assert d["tier"] == "FULL" and d["files"] == VETTED and any("tests/conftest.py" in r for r in d["reasons"])


def test_a_focused_list_is_the_union_of_every_kind_of_reach(world):
    root, base, profiles, decide = world
    d = decide({"backend/pkg/a.py": "X = 2\n"})
    assert d["tier"] == "FOCUSED"
    files = set(d["files"])
    assert "tests/test_imports_a.py" in files                  # static, depth 1 (and runtime)
    assert "tests/test_imports_b.py" not in files              # two steps away; static_reach_depth is 1
    assert "tests/test_runs_a.py" in files                     # names the module for a subprocess
    assert {"tests/pkg/test_one.py", "tests/pkg/test_two.py"} <= files      # its folder's mirror, small enough
    assert "tests/test_plain.py" in files                      # the canary ring: fastest of tests/, within budget
    assert "tests/test_policy_all.py" not in files and "tests/test_kind.py" not in files
    assert d["breakdown"]["total"] == len(files) and set(d["breakdown"]) >= {"static", "runtime_reverse", "package_folder", "canary"}


def test_a_folder_bigger_than_the_limit_gives_way_to_the_modules_family(world):
    d = world[3]({"backend/big/__init__.py": "", "backend/big/a.py": "Z = 1\n"})
    files = set(d["files"])
    assert "tests/big/test_a_family.py" in files and "tests/big/test_x1.py" not in files


def test_a_changed_section_reaches_its_readers_and_whole_file_readers_only(world):
    doc = {"alpha": {"k": 9}, "beta": {"k": 2}, "cmp_sizing": SIZING}
    d = world[3]({P: yaml.safe_dump(doc)})
    files = set(d["files"])
    assert {"tests/test_policy_alpha.py", "tests/test_policy_all.py"} <= files and "tests/test_policy_beta.py" not in files
    assert d["sections"] == ["alpha"]


def test_a_changed_kind_reaches_its_publishers_and_the_spines_readers(world):
    d = world[3]({"backend/third/d.py": "Y = 'a.one'  # moved\n"})
    files = set(d["files"])
    assert {"tests/test_kind.py", "tests/test_reader.py"} <= files and d["kinds"] == ["a.one"]
    plain = world[3]({"backend/third/d.py": "Y = 'a.one'\nZ = 3\n"})
    assert plain["kinds"] == []                               # a kind only on unchanged lines changes nothing


def test_a_test_the_branch_adds_is_always_run(world):
    d = world[3]({"tests/test_new.py": "def test_n():\n    pass\n", "backend/third/d.py": "Y = 3\n",
                  "tests/test_plain.py": "# changed\n"})
    assert {"tests/test_new.py", "tests/test_plain.py"} <= set(d["files"])
    assert d["breakdown"]["changed_tests"] == 2


@pytest.mark.parametrize("why", ["missing", "foreign", "old"])
def test_an_index_in_doubt_decides_full(world, why):
    root, base, profiles, decide = world
    prof = json.loads(json.dumps(profiles))
    if why == "missing":
        del prof["tests/test_plain.py"]["reach"]
    elif why == "foreign":
        prof["tests/test_plain.py"]["reach"]["commit"] = "0" * 40
    else:
        for n in range(4):
            git(root, "commit", "-q", "--allow-empty", "-m", f"later {n}")
        base_now = git(root, "rev-parse", "HEAD")
        write(root, {"backend/third/d.py": "Y = 3\n"})
        d = sizer.classify(str(root), base_now, VETTED, prof)
        assert d["tier"] == "FULL" and "commits old" in d["reasons"][0]
        return
    d = decide({"backend/third/d.py": "Y = 3\n"}, prof)
    assert d["tier"] == "FULL" and d["reasons"][0].startswith("runtime reverse index not usable")


def test_an_anchor_falls_due_before_the_index_is_refused(world):
    root, base, profiles, decide = world
    for n in range(2):
        git(root, "commit", "-q", "--allow-empty", "-m", f"later {n}")
    write(root, {"backend/third/d.py": "Y = 3\n"})
    d = sizer.classify(str(root), git(root, "rev-parse", "HEAD"), VETTED, profiles)
    assert d["tier"] == "FOCUSED" and d["anchor_due"] and d["index_age"] == 2


def test_a_change_across_many_packages_is_sized_by_what_it_reaches_not_by_how_many(world):
    d = world[3]({"backend/pkg/a.py": "X = 5\n", "backend/other/c.py": "Q = 1\n", "backend/third/d.py": "Y = 9\n"})
    assert d["tier"] == "FOCUSED" and d["reasons"] == []
    assert {"tests/test_imports_a.py", "tests/test_imports_c.py"} <= set(d["files"])
    assert "tests/test_policy_alpha.py" not in d["files"]                # nothing it reaches: not run


def test_a_list_too_large_a_share_of_the_suite_is_full(world):
    root, base, profiles, decide = world
    prof = json.loads(json.dumps(profiles))
    for test in VETTED:
        prof[test]["reach"]["modules"] = ["backend/third/d.py"]
    d = decide({"backend/third/d.py": "Y = 3\n"}, prof)
    assert d["tier"] == "FULL" and "fan-in" in d["reasons"][0]


def test_the_branch_cannot_loosen_its_own_sizing(world):
    loose = {**SIZING, "always_full_globs": []}
    doc = {"alpha": {"k": 1}, "beta": {"k": 2}, "cmp_sizing": loose}
    d = world[3]({P: yaml.safe_dump(doc), "tests/conftest.py": "import backend.pkg.b\n"})
    assert d["tier"] == "FULL"


def test_a_policy_file_that_does_not_parse_decides_full(world):
    d = world[3]({P: "alpha: [unclosed\n"})
    assert d["tier"] == "FULL" and "does not parse" in d["reasons"][0]


def test_a_base_without_the_section_is_undecided(world):
    root, base, profiles, decide = world
    write(root, {P: yaml.safe_dump({"alpha": {}})})
    git(root, "commit", "-q", "-m", "no sizing")
    write(root, {"backend/third/d.py": "Y = 3\n"})
    with pytest.raises(sizer.Undecided):
        sizer.classify(str(root), git(root, "rev-parse", "HEAD"), VETTED, profiles)


def test_the_command_writes_the_list_and_its_reasons(world, tmp_path, capsys):
    root, base, profiles, decide = world
    write(root, {"backend/third/d.py": "Y = 3\n"})
    (tmp_path / "vetted.txt").write_text("\n".join(VETTED))
    for test, profile in profiles.items():                  # the engine's store: one entry per test file
        profile_store.put(tmp_path / "profiles.json", test, profile)
    out = tmp_path / "list.txt"
    rc = sizer.main(["--tree", str(root), "--base", base, "--vetted", str(tmp_path / "vetted.txt"),
                     "--out", str(out), "--profiles", str(tmp_path / "profiles.json")])
    said = json.loads(Path(str(out) + ".json").read_text())
    assert rc == 0 and said["tier"] == "FOCUSED" and out.read_text().splitlines() == sorted(out.read_text().splitlines())
    assert "Comparison tier **FOCUSED**" in capsys.readouterr().out
    assert sizer.main(["--tree", str(root), "--base", base, "--vetted", str(tmp_path / "absent.txt"), "--out", str(out),
                       "--profiles", str(tmp_path / "profiles.json")]) == sizer.INVALID


# ------------------------------------------------------------------ the import graph
def test_imports_are_found_wherever_they_are_and_however_they_are_written():
    src = ("import a.b\nfrom c import d, e\nfrom . import f\nfrom ..g import h\n"
           "def x():\n    import lazy\n    importlib.import_module('dyn.mod')\n    __import__('dunder')\n")
    found = set(graph.imports_of(src, "backend/pkg/sub/m.py"))
    assert {"a.b", "c", "c.d", "c.e", "backend.pkg.sub", "backend.pkg.sub.f", "backend.pkg.g", "backend.pkg.g.h",
            "lazy", "dyn.mod", "dunder"} <= found
    assert graph.imports_of("def (:\n", "x.py") == []


def test_a_backend_module_is_known_by_both_names_and_a_package_by_its_folder():
    assert graph.module_names("backend/core/x.py") == ["backend.core.x", "core.x"]
    assert graph.module_names("backend/core/__init__.py") == ["backend.core", "core"]
    assert graph.module_names("tests/t.py") == ["tests.t"]


def test_a_test_depends_on_its_conftests_and_each_blob_is_parsed_once(world, monkeypatch):
    root = world[0]
    edges = graph.build(str(root))
    assert "tests/conftest.py" in edges["tests/pkg/test_one.py"]
    assert "backend/pkg/a.py" in edges["backend/pkg/b.py"] and "backend/pkg/__init__.py" in edges["backend/pkg/b.py"]
    assert {"backend/__init__.py", "backend/pkg/__init__.py", "backend/pkg/b.py"} <= edges["tests/test_imports_b.py"]
    monkeypatch.setattr(graph, "imports_of", lambda *a: (_ for _ in ()).throw(AssertionError("parsed again")))
    assert graph.build(str(root)) == edges
    assert oct(graph.STATE.stat().st_mode)[-3:] == "600"


def test_the_canary_ring_takes_the_fastest_of_each_folder_within_its_budget():
    prof = {"t/a/test_1.py": {"duration_s": 0.2}, "t/a/test_2.py": {"duration_s": 0.1},
            "t/b/test_3.py": {"duration_s": 0.5}, "t/c/test_4.py": {"duration_s": 0.9}, "t/d/test_5.py": {}}
    assert sizer.canary(prof, prof, 0.7) == {"t/a/test_2.py", "t/b/test_3.py"}
    assert sizer.canary(prof, prof, 0.05) == set()


def test_tests_helpers_and_the_policy_file_beside_code_stay_focused(world):
    doc = {"alpha": {"k": 9}, "beta": {"k": 2}, "cmp_sizing": SIZING}
    d = world[3]({"backend/pkg/a.py": "X = 7\n", "backend/other/c.py": "Q = 1\n", "tests/helper.py": "", P: yaml.safe_dump(doc)})
    assert d["tier"] == "FOCUSED" and "tests/test_policy_alpha.py" in d["files"]


def test_a_package_change_runs_the_packages_family_when_its_folder_is_too_big(world):
    d = world[3]({"backend/big/__init__.py": "# changed\n"})
    assert "tests/big/test_big_init.py" in d["files"] and "tests/big/test_x1.py" not in d["files"]


def test_static_reach_never_steps_through_a_conftest():
    edges = {"tests/conftest.py": {"backend/m.py"}, "tests/test_any.py": {"tests/conftest.py"},
             "tests/test_direct.py": {"backend/m.py"}}
    tests = {"tests/test_any.py", "tests/test_direct.py"}
    assert sizer.static_reverse(edges, ["backend/m.py"], tests, 3) == {"tests/test_direct.py"}
    assert sizer.static_reverse(edges, ["tests/test_direct.py"], tests, 3) == set()      # never its own reach


def test_the_rules_may_come_from_another_commit_but_never_the_branchs_index(world):
    root, base, profiles, decide = world
    write(root, {P: yaml.safe_dump({"alpha": {}})})
    git(root, "commit", "-q", "-m", "a base without the section")
    bare = git(root, "rev-parse", "HEAD")
    write(root, {"backend/third/d.py": "Y = 3\n"})
    with pytest.raises(sizer.Undecided):
        sizer.classify(str(root), bare, VETTED, profiles)
    assert sizer.classify(str(root), bare, VETTED, profiles, rules=base)["tier"] == "FOCUSED"
    write(root, {P: yaml.safe_dump({"alpha": {}, "cmp_sizing": SIZING})})   # the branch's index has usable rules
    for index in (":", "::", ":0", ":1", "no-such-ref"):
        with pytest.raises(sizer.Undecided):
            sizer.classify(str(root), bare, VETTED, profiles, rules=index)


@pytest.mark.parametrize("missing", sizer.KEYS)
def test_a_section_lacking_any_setting_is_undecided(world, missing):
    root, base, profiles, decide = world
    write(root, {P: yaml.safe_dump({"alpha": {"k": 1}, "cmp_sizing": {k: v for k, v in SIZING.items() if k != missing}})})
    git(root, "commit", "-q", "-m", f"without {missing}")
    partial = git(root, "rev-parse", "HEAD")
    write(root, {"backend/third/d.py": "Y = 3\n"})
    with pytest.raises(sizer.Undecided):
        sizer.classify(str(root), partial, VETTED, profiles)


@pytest.mark.parametrize("why", ["always_full", "fan_in"])
def test_a_full_list_also_runs_the_branchs_own_new_tests(world, why):
    root, base, profiles, decide = world
    new = {"tests/test_brand_new.py": "def test_x():\n    pass\n"}
    prof = None
    if why == "always_full":
        change = {"tests/conftest.py": "import backend.pkg.b\n"}
    else:
        prof = json.loads(json.dumps(profiles))
        for test in VETTED:
            prof[test]["reach"]["modules"] = ["backend/third/d.py"]
        change = {"backend/third/d.py": "Y = 3\n"}
    d = decide({**change, **new}, prof)
    assert d["tier"] == "FULL" and d["files"] == sorted(VETTED + ["tests/test_brand_new.py"])
    assert d["breakdown"]["total"] == len(VETTED) + 1


# ------------------------------------------------------------------ a data file is reached through the module that names it
LOADER = {"backend/pkg/zones.yaml": "a: 1\n", "backend/pkg/zones_gate.py": "M = __file__.replace('_gate.py', '.yaml')  # zones.yaml\n",
          "tests/test_gate_user.py": "", "tests/test_gate_bystander.py": ""}


def _with_loader(world):
    root, base, profiles, decide = world
    write(root, LOADER)
    git(root, "commit", "-q", "-m", "loader")
    head = git(root, "rev-parse", "HEAD")
    tests = VETTED + ["tests/test_gate_bystander.py", "tests/test_gate_user.py"]
    prof = {t: {"duration_s": 5.0, "reach": reach(head)} for t in tests}
    prof["tests/test_gate_user.py"]["reach"]["modules"] = ["backend/pkg/zones_gate.py"]   # never opened the yaml itself
    return root, head, tests, prof


def test_a_data_file_reaches_the_tests_that_load_a_module_naming_it(world):
    root, head, tests, prof = _with_loader(world)
    write(root, {"backend/pkg/zones.yaml": "a: 2\n"})
    d = sizer.classify(str(root), head, sorted(tests), prof)
    assert d["tier"] == "FOCUSED" and "tests/test_gate_user.py" in d["files"]
    assert "tests/test_gate_bystander.py" not in d["files"]
    assert sizer.meets(prof["tests/test_gate_user.py"]["reach"], {"backend/pkg/zones.yaml"}, set(), set(),
                       sizer.naming(str(root), ["backend/pkg/zones.yaml"], ".")) == "a module it loads names a changed file"


def test_a_shared_file_name_is_matched_only_by_its_path(world):
    root, head, tests, prof = _with_loader(world)
    write(root, {"backend/other/zones.yaml": "b: 1\n"})
    git(root, "commit", "-q", "-m", "a second zones.yaml")
    head = git(root, "rev-parse", "HEAD")
    write(root, {"backend/pkg/zones.yaml": "a: 3\n"})
    assert "backend/pkg/zones_gate.py" not in sizer.naming(str(root), ["backend/pkg/zones.yaml"], ".")
    assert sizer._unique_names(str(root), ["backend/pkg/zones.yaml"]) == set()


def test_a_python_or_policy_change_adds_no_file_name_needle(world):
    root, head, tests, prof = _with_loader(world)
    assert sizer._unique_names(str(root), ["backend/pkg/zones_gate.py", P]) == set()
    assert sizer._unique_names(str(root), ["backend/pkg/zones.yaml"]) == {"zones.yaml"}


def test_a_doc_read_by_name_runs_its_loaders_too(world):
    root, base, profiles, decide = world
    prof = json.loads(json.dumps(profiles))
    prof["tests/test_plain.py"]["reach"]["modules"] = ["backend/third/d.py"]
    write(root, {"backend/third/d.py": "Y = 'a.one'  # guide.md\n"})
    git(root, "commit", "-q", "-m", "d names the guide")
    head = git(root, "rev-parse", "HEAD")
    for t in prof:
        prof[t]["reach"]["commit"] = head
    write(root, {"docs/guide.md": "again\n"})
    d = sizer.classify(str(root), head, VETTED, prof)
    assert d["tier"] == "DOC_ONLY" and "tests/test_plain.py" in d["files"]


def test_meets_says_nothing_for_an_unrelated_footprint():
    assert sizer.meets(reach("c", modules=["x.py"]), {"y.py"}, {"alpha"}, {"a.one"}, {"z.py"}) == ""
    assert sizer.meets(reach("c", opened=["y.py"]), {"y.py"}, set(), set(), set()) == "its runtime footprint meets the change"


def test_reading_at_a_commit_gives_what_the_index_gives(world):
    root, base, profiles, decide = world
    change = {"backend/pkg/a.py": "X = 9\n", "docs/guide.md": "moved\n", "tests/test_imports_a.py": "from backend.pkg import a\n# x\n",
              P: yaml.safe_dump({"alpha": {"k": 5}, "beta": {"k": 2}, "cmp_sizing": SIZING})}
    write(root, change)
    staged = (sizer.changed_files(str(root), base), sizer.changed_sections(str(root), base, list(change)),
              sizer.naming(str(root), ["docs/guide.md", "backend/pkg/a.py"], "."), sizer._unique_names(str(root), ["docs/guide.md"]))
    git(root, "commit", "-q", "-m", "change")
    head = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-q", "--detach", base)                       # the checkout is the old base again
    at = (sizer.changed_files(str(root), base, head), sizer.changed_sections(str(root), base, list(change), head),
          sizer.naming(str(root), ["docs/guide.md", "backend/pkg/a.py"], ".", head), sizer._unique_names(str(root), ["docs/guide.md"], head))
    assert at == staged and all(not p.startswith(head) for p in at[2])
    assert sizer.changed_tests(str(root), at[0], {"tests/test_imports_a.py"}) == {"tests/test_imports_a.py"}
    assert sizer.changed_tests(str(root), at[0], set()) == set()
    assert graph.build(str(root), head)["tests/test_imports_a.py"] == graph.build(str(root))["tests/test_imports_a.py"]


def test_a_file_name_is_unique_or_shared_at_the_commit_sized_not_in_the_checkout(world):
    """Sizing a commit reads that commit's files: a name shared only in the checkout is still unique there."""
    root, head, tests, prof = _with_loader(world)
    sized = git(root, "rev-parse", "HEAD")
    write(root, {"backend/other/zones.yaml": "b: 1\n"})
    git(root, "commit", "-q", "-m", "a second zones.yaml")
    assert sizer._unique_names(str(root), ["backend/pkg/zones.yaml"]) == set()
    assert sizer._unique_names(str(root), ["backend/pkg/zones.yaml"], sized) == {"zones.yaml"}


def test_the_import_graph_reads_the_same_python_files_from_a_commit_as_from_the_index(world):
    """The graph of a commit and of a clean checkout of it are one graph: Python files only, either way."""
    root, head, tests, prof = _with_loader(world)
    from_index = graph.index_blobs(str(root))
    from_commit = graph.index_blobs(str(root), git(root, "rev-parse", "HEAD"))
    assert from_commit == from_index and "backend/pkg/zones.yaml" not in from_commit


def test_a_footprint_that_followed_child_processes_is_not_guessed_at_by_name(world):
    """The name guess stands in for reads the probe could not see; a footprint that followed children saw them."""
    root, head, tests, prof = _with_loader(world)
    write(root, {"backend/pkg/zones.yaml": "a: 2\n"})
    named = sizer.naming(str(root), ["backend/pkg/zones.yaml"], ".")
    unfollowed = prof["tests/test_gate_user.py"]["reach"]
    followed = {**unfollowed, "children": "followed"}
    assert sizer.meets(unfollowed, {"backend/pkg/zones.yaml"}, set(), set(), named) == "a module it loads names a changed file"
    assert sizer.meets(followed, {"backend/pkg/zones.yaml"}, set(), set(), named) == ""
