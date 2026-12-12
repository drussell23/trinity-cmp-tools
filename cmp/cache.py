"""The shared main-side cache, and who is filling which entry.

An entry is what one test file gave on one base: keyed by everything that
could change the answer (:func:`key`). A branch is judged against it; two
branches on the same base run the main side once.

A claim says "this process is running that entry now". It names the pid and
when that process started, so a claim left by a process that died (or whose
pid was reused) is seen as stale and taken over. A second worker that wants
the same entry waits for the first instead of running it again.

Files are 0600 in a 0700 folder, written whole and moved into place.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence

SCHEMA = 1


def folder() -> Path:
    path = Path(os.environ.get("CMP_CACHE_DIR") or Path.home() / ".jarvis/tools/state/base_cache")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def key(base_tree: str, file: str, python: str, packages: str, args: Sequence[str], env: Dict[str, str]) -> str:
    """One name for one (base tree, file, interpreter, packages, arguments, worker settings)."""
    parts = [SCHEMA, base_tree, file, python, packages, list(args), sorted(env.items())]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def file_digest(path: str) -> str:
    """The interpreter's own bytes (a rebuilt or swapped python is another python)."""
    digest = hashlib.sha256()
    with open(os.path.realpath(path), "rb") as src:
        for block in iter(lambda: src.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def packages_digest(python: str) -> str:
    """What is installed for *python*: every distribution and its version."""
    code = ("from importlib import metadata as m;"
            "print('\\n'.join(sorted(f'{d.metadata[\"Name\"]}=={d.version}' for d in m.distributions())))")
    listed = subprocess.run([python, "-c", code], capture_output=True, text=True, check=True).stdout
    return hashlib.sha256(listed.encode()).hexdigest()


def _write(path: Path, doc: Dict[str, Any]) -> None:
    handle, temp = tempfile.mkstemp(dir=str(path.parent), prefix=".w-")
    try:
        with os.fdopen(handle, "w") as out:
            json.dump(doc, out)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def _read(path: Path) -> Optional[Dict[str, Any]]:
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def get(name: str) -> Optional[Dict[str, Any]]:
    """The entry *name*, when it is whole and of this schema."""
    doc = _read(folder() / f"{name}.json")
    if doc is None or doc.get("schema") != SCHEMA or not isinstance(doc.get("failures"), list):
        return None
    return doc


def put(name: str, result: Dict[str, Any]) -> None:
    _write(folder() / f"{name}.json", {**result, "schema": SCHEMA})


def started(pid: int) -> str:
    """When *pid* started, as the system tells it ("" when there is no such process)."""
    found = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True)
    return found.stdout.strip() if found.returncode == 0 else ""


def _live(claim: Optional[Dict[str, Any]], started_of: Callable[[int], str]) -> bool:
    if not claim or not isinstance(claim.get("pid"), int) or not claim.get("started"):
        return False
    return started_of(claim["pid"]) == claim["started"]


def claim(name: str, pid: Optional[int] = None, started_of: Callable[[int], str] = started) -> bool:
    """Take the right to fill *name*. False when a live process holds it."""
    pid = os.getpid() if pid is None else pid
    path = folder() / f"{name}.claim"
    mine = {"pid": pid, "started": started_of(pid)}
    for _ in range(2):
        try:
            handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            held = _read(path)
            if _live(held, started_of):
                return held == mine
            path.unlink(missing_ok=True)             # stale: its process is gone
            continue
        with os.fdopen(handle, "w") as out:
            json.dump(mine, out)
        return True
    return False


def release(name: str, pid: Optional[int] = None, started_of: Callable[[int], str] = started) -> None:
    """Give the claim back, if it is this process's."""
    pid = os.getpid() if pid is None else pid
    path = folder() / f"{name}.claim"
    if _read(path) == {"pid": pid, "started": started_of(pid)}:
        path.unlink(missing_ok=True)


def wait_for(name: str, poll_s: float, sleep: Callable[[float], None] = time.sleep,
             started_of: Callable[[int], str] = started) -> Optional[Dict[str, Any]]:
    """The entry another process is filling, once it is there; ``None`` when
    that process stopped without filling it (the caller then claims it)."""
    while True:
        found = get(name)
        if found is not None:
            return found
        if not _live(_read(folder() / f"{name}.claim"), started_of):
            return get(name)
        sleep(poll_s)
