"""Every test file starts through the tree's cleanroom launcher: nothing of the engine's own
environment reaches it but what ``ci.runtime_env`` declares (cmp.engine.Cleanroom)."""
import json, os, sys
from pathlib import Path
import pytest
import yaml
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cleanroom_stub  # noqa: E402
from cmp import engine, sizer  # noqa: E402

PY = sys.executable
POLICY = {"file_cap_s": 60, "test_timeout_s": 30, "claim_poll_s": 0.05, "thread_caps": {"OMP_NUM_THREADS": 1},
          "disabled_plugins": []}
SEEN = ("import json, os\n"
        "def test_e():\n"
        "    names = ('UNDECLARED_SECRET', 'DRIFT_FILE', 'HOME', 'TZ', 'JARVIS_NATIVE_CACHE_DIR')\n"
        "    open(os.environ['DRIFT_FILE'], 'w').write(json.dumps({n: os.environ.get(n) for n in names}))\n")


def _tree(root: Path, extra=None) -> engine.Settings:
    room = cleanroom_stub.make(root, POLICY)
    for rel, text in {"tests/test_env.py": SEEN, "pytest.ini": "[pytest]\n", **(extra or {})}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return engine.settings_of(PY, room.policy_file, yaml.safe_load(Path(room.policy_file).read_text()))


def test_only_the_declared_names_reach_a_test(tmp_path, monkeypatch):
    seen = tmp_path / "seen.json"
    monkeypatch.setenv("UNDECLARED_SECRET", "must-not-arrive")
    monkeypatch.setenv("DRIFT_FILE", str(seen))
    settings = _tree(tmp_path / "tree")
    result = engine.run_once(settings, str(tmp_path / "tree"), "tests/test_env.py")
    got = json.loads(seen.read_text())
    assert result["summary"].startswith("1 passed"), result
    assert got["UNDECLARED_SECRET"] is None and got["TZ"] == "UTC" and got["DRIFT_FILE"] == str(seen)
    assert got["HOME"] != os.environ["HOME"] and got["JARVIS_NATIVE_CACHE_DIR"] is None


def test_a_tree_with_a_native_builder_hands_its_products_folder_through(tmp_path, monkeypatch):
    seen, cache_root = tmp_path / "seen.json", tmp_path / "native-products"
    monkeypatch.setenv("DRIFT_FILE", str(seen))
    builder = f"def cache_root():\n    return {str(cache_root)!r}\n"
    settings = _tree(tmp_path / "tree", {"backend/__init__.py": "", "backend/core/__init__.py": "",
                                         engine.Cleanroom.NATIVE_BUILDER: builder})
    engine.run_once(settings, str(tmp_path / "tree"), "tests/test_env.py")
    assert json.loads(seen.read_text())["JARVIS_NATIVE_CACHE_DIR"] == str(cache_root)


def test_a_native_builder_that_cannot_answer_is_refused(tmp_path):
    with pytest.raises(ValueError, match="native builder"):
        _tree(tmp_path / "tree", {"backend/__init__.py": "", "backend/core/__init__.py": "",
                                  engine.Cleanroom.NATIVE_BUILDER: "raise SystemExit(3)\n"})


@pytest.mark.parametrize("broken", ["outside a tree", "no launcher", "no declaration"])
def test_a_tree_that_cannot_start_tests_cleanly_is_refused(tmp_path, broken):
    room = cleanroom_stub.make(tmp_path / "tree", POLICY)
    doc = yaml.safe_load(Path(room.policy_file).read_text())
    policy = room.policy_file
    if broken == "outside a tree":
        policy = str(tmp_path / "elsewhere.yaml")
        Path(policy).write_text(yaml.safe_dump(doc))
    elif broken == "no launcher":
        Path(tmp_path / "tree" / engine.Cleanroom.LAUNCHER).unlink()
    else:
        doc.pop("ci")
    with pytest.raises(ValueError, match="no cleanroom"):
        engine.settings_of(PY, policy, doc)


def test_another_launcher_or_declaration_is_another_key(tmp_path):
    one = cleanroom_stub.make(tmp_path / "one", POLICY)
    two = cleanroom_stub.make(tmp_path / "two", POLICY, runtime_env={**cleanroom_stub.RUNTIME_ENV, "set": {"TZ": "UTC"}})
    three = cleanroom_stub.make(tmp_path / "three", POLICY)
    (tmp_path / "three" / engine.Cleanroom.LAUNCHER).write_text(cleanroom_stub.LAUNCHER + "# another launcher\n")
    three = engine.Cleanroom(three.policy_file, yaml.safe_load(Path(three.policy_file).read_text()), "")
    keys = {engine.Settings(PY, POLICY, cleanroom=room).key("t", "f", {}) for room in (one, two, three)}
    assert len(keys) == 3
    assert engine.Settings(PY, POLICY, cleanroom=one).key("t", "f", {}) == engine.Settings(
        PY, POLICY, cleanroom=cleanroom_stub.make(tmp_path / "again", POLICY)).key("t", "f", {})
