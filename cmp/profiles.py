"""What each test file costs and reaches, kept one small file per test file.

A run used to rewrite one document of every profile (84 MB at 2,917 test
files) after each finished batch: the run's saving grew with the square of
its size, and two engines running at once each wrote back their own copy, so
the last one to write dropped the other's updates.

Now each test file's profile is its own entry, written whole and moved into
place (``cache._write``), so a finished test writes only its own few
kilobytes and two engines never write the same document. ``path`` names the
store as the old single file did (``test_profiles.json``); the entries live
in the folder beside it with the same name (``test_profiles/``). The first
load of a store that does not exist yet splits the old single file into it,
so no profile is lost; the old file is never written again.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict

from . import cache


def store_of(path: Path) -> Path:
    """The folder of entries for the store named *path* (``x.json`` -> ``x/``)."""
    return path.with_suffix("") if path.suffix == ".json" else path


def _entry(store: Path, file: str) -> Path:
    return store / (hashlib.sha256(file.encode()).hexdigest()[:32] + ".json")


def put(path: Path, file: str, profile: Dict[str, Any]) -> None:
    """Keep *file*'s profile: its entry alone is written."""
    store = store_of(path)
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    cache._write(_entry(store, file), {"file": file, "profile": profile})


def _split(path: Path) -> None:
    """Move the old single document's profiles into entries, once."""
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return
    for file, profile in (doc.items() if isinstance(doc, dict) else ()):
        if isinstance(file, str) and isinstance(profile, dict):
            put(path, file, profile)


def load(path: Path) -> Dict[str, Any]:
    """Every kept profile, by test file."""
    store = store_of(path)
    if not store.is_dir() and path.is_file():
        _split(path)
    found: Dict[str, Any] = {}
    for entry in sorted(store.glob("*.json")) if store.is_dir() else ():
        doc = cache._read(entry)
        if doc is not None and isinstance(doc.get("file"), str) and isinstance(doc.get("profile"), dict):
            found[doc["file"]] = doc["profile"]
    return found
