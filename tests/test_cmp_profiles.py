"""Profiles are kept one entry per test file (cmp/profiles.py).

The engine used to rewrite one document of every profile after each finished
batch (84 MB at 2,917 test files), and two engines each wrote back their own
copy, so the last writer dropped the other's updates.
"""
import json, os, stat
from pathlib import Path

from cmp import profiles

ONE = {"duration_s": 1.5, "modules": ["backend/a.py"], "reach": {"commit": "c1", "modules": ["backend/a.py"]}}
TWO = {"duration_s": 7.0, "rss_mb": 300.0}


def test_what_is_put_is_loaded(tmp_path):
    path = tmp_path / "test_profiles.json"
    profiles.put(path, "tests/test_one.py", ONE)
    profiles.put(path, "tests/test_two.py", TWO)
    assert profiles.load(path) == {"tests/test_one.py": ONE, "tests/test_two.py": TWO}


def test_putting_one_file_writes_only_its_entry(tmp_path):
    path = tmp_path / "test_profiles.json"
    profiles.put(path, "tests/test_one.py", ONE)
    profiles.put(path, "tests/test_two.py", TWO)
    store = profiles.store_of(path)
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in store.iterdir()}
    profiles.put(path, "tests/test_two.py", {**TWO, "duration_s": 8.0})
    after = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in store.iterdir()}
    assert set(before) == set(after) and len(after) == 2
    changed = [name for name in after if after[name] != before[name]]
    assert len(changed) == 1 and json.loads(after[changed[0]][0])["file"] == "tests/test_two.py"
    assert not path.exists()                      # no single document is written at all


def test_two_writers_never_drop_each_others_updates(tmp_path):
    path = tmp_path / "test_profiles.json"
    profiles.put(path, "tests/test_one.py", ONE)
    mine, theirs = profiles.load(path), profiles.load(path)       # two engines, each with its own copy
    mine["tests/test_one.py"] = {**ONE, "duration_s": 2.0}
    profiles.put(path, "tests/test_one.py", mine["tests/test_one.py"])
    theirs["tests/test_two.py"] = TWO
    profiles.put(path, "tests/test_two.py", TWO)
    assert profiles.load(path) == {"tests/test_one.py": {**ONE, "duration_s": 2.0}, "tests/test_two.py": TWO}


def test_the_old_single_file_is_split_once_and_never_written(tmp_path):
    path = tmp_path / "test_profiles.json"
    path.write_text(json.dumps({"tests/test_one.py": ONE, "tests/test_two.py": TWO, "bad": 3, "": {}}))
    old = path.read_bytes()
    assert profiles.load(path) == {"tests/test_one.py": ONE, "tests/test_two.py": TWO, "": {}}
    assert len(list(profiles.store_of(path).iterdir())) == 3     # a profile that is not a mapping is not carried over
    path.write_text(json.dumps({"tests/test_three.py": TWO}))       # once split, the old file is not read again
    assert "tests/test_three.py" not in profiles.load(path)
    profiles.put(path, "tests/test_four.py", ONE)
    assert path.read_text() == json.dumps({"tests/test_three.py": TWO}) and old != path.read_bytes()


def test_an_old_file_that_is_not_a_document_gives_nothing(tmp_path):
    for i, body in enumerate(("", "not json", "[1, 2]", "null")):
        path = tmp_path / f"p{i}.json"
        path.write_text(body)
        assert profiles.load(path) == {}
    assert profiles.load(tmp_path / "absent.json") == {}


def test_a_broken_or_foreign_entry_is_skipped(tmp_path):
    path = tmp_path / "test_profiles.json"
    profiles.put(path, "tests/test_one.py", ONE)
    store = profiles.store_of(path)
    (store / "torn.json").write_text('{"file": "tests/x.py", "prof')
    (store / "no_file.json").write_text(json.dumps({"profile": TWO}))
    (store / "not_dict.json").write_text(json.dumps({"file": "tests/y.py", "profile": [1]}))
    (store / "notes.txt").write_text("ignored")
    assert profiles.load(path) == {"tests/test_one.py": ONE}


def test_entries_are_private(tmp_path):
    path = tmp_path / "state" / "test_profiles.json"
    profiles.put(path, "tests/test_one.py", ONE)
    store = profiles.store_of(path)
    assert stat.S_IMODE(store.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in store.iterdir())


def test_the_store_is_the_folder_named_like_the_old_file(tmp_path):
    assert profiles.store_of(Path("/x/test_profiles.json")) == Path("/x/test_profiles")
    assert profiles.store_of(Path("/x/store")) == Path("/x/store")
    names = {profiles._entry(tmp_path, f).name for f in ("tests/a.py", "tests/b.py", "tests/a.py ")}
    assert len(names) == 3 and all(len(n) == 37 for n in names)


def test_only_entry_files_are_read_never_a_writers_leftover(tmp_path):
    path = tmp_path / "test_profiles.json"
    profiles.put(path, "tests/test_one.py", ONE)
    store = profiles.store_of(path)
    (store / ".w-k2j3h4").write_text(json.dumps({"file": "tests/test_ghost.py", "profile": TWO}))   # a write that never landed
    assert profiles.load(path) == {"tests/test_one.py": ONE}
