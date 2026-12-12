#!/usr/bin/env python3
"""Lane-scoped control for the comparison runners.

One JSON file (0600, replaced atomically) says which lanes may run:

    {"global_pause": false, "poll_s": 20,
     "lanes": {"<id>": {"state": "active|draining|paused", "priority": 0, "match": "<text>"}}}

A runner calls ``gate`` before each file. ``gate`` returns when the runner's lane may run.
A lane that is ``draining`` has just finished a file when it reaches the gate, so the gate
records it as ``paused`` and holds it. ``global_pause`` holds every lane.

A runner's lane is ``$CMP_LANE``, or else the first lane whose ``match`` text is in the
command line of this process or one of its ancestors (so a chain script started before this
file existed is still recognised). A runner in no lane obeys only ``global_pause``.

No control file means no control: every lane runs. A control file that cannot be read HOLDS
the runner and says so on stderr; it never lets a paused lane through.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional

STATES = ("active", "draining", "paused")
HELD = ("draining", "paused")
DEFAULT_POLL_S = 20.0
LOCK_STALE_S = 30.0


def control_path() -> Path:
    return Path(os.environ.get("RUNNER_CONTROL") or Path.home() / ".jarvis/tools/state/runner_control.json")


def read(path: Path) -> Optional[Dict[str, Any]]:
    """The control document, ``None`` when there is none. Raises ``ValueError`` when unreadable."""
    try:
        doc = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"control file unreadable: {path}: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("lanes", {}), dict):
        raise ValueError(f"control file is not a control document: {path}")
    return doc


def write(path: Path, doc: Dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".rc-")
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(doc, out, indent=2, sort_keys=True)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class Locked:
    """A read-modify-write of the control file by one process at a time (a lock file, made
    exclusively; one older than ``LOCK_STALE_S`` belongs to a process that died)."""

    def __init__(self, path: Path) -> None:
        self.lock = path.with_suffix(".lock")

    def __enter__(self) -> "Locked":
        self.lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        while True:
            try:
                os.close(os.open(self.lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
                return self
            except FileExistsError:
                self._clear_if_stale()
                time.sleep(0.05)

    def _clear_if_stale(self) -> None:
        try:
            if time.time() - self.lock.stat().st_mtime > LOCK_STALE_S:
                self.lock.unlink(missing_ok=True)
        except FileNotFoundError:
            pass

    def __exit__(self, *exc: Any) -> None:
        self.lock.unlink(missing_ok=True)


def update(path: Path, change) -> Dict[str, Any]:
    with Locked(path):
        doc = read(path) or {"global_pause": False, "poll_s": DEFAULT_POLL_S, "lanes": {}}
        change(doc)
        write(path, doc)
        return doc


def ancestry(pid: int) -> list:
    """Command lines of *pid* and its ancestors, nearest first."""
    out = []
    while pid > 1:
        got = subprocess.run(["ps", "-o", "ppid=,command=", "-p", str(pid)], capture_output=True, text=True)
        line = got.stdout.strip()
        if got.returncode != 0 or not line:
            break
        parent, _, command = line.partition(" ")
        out.append(command.strip())
        pid = int(parent) if parent.isdigit() else 0
    return out


def lane_of(doc: Dict[str, Any], pid: int) -> str:
    named = os.environ.get("CMP_LANE", "")
    if named:
        return named
    commands = ancestry(pid)
    for lane, spec in sorted(doc.get("lanes", {}).items()):
        match = str(spec.get("match") or "")
        if match and any(match in c for c in commands):
            return lane
    return ""


def held(doc: Dict[str, Any], lane: str) -> str:
    """Why *lane* may not run now, or ``""``."""
    if doc.get("global_pause"):
        return "global_pause"
    state = str(doc.get("lanes", {}).get(lane, {}).get("state", "active")) if lane else "active"
    if state not in STATES:
        return f"unknown state {state!r}"
    return state if state in HELD else ""


def _settle(path: Path, lane: str, pid: int) -> None:
    def change(doc: Dict[str, Any]) -> None:
        spec = doc.get("lanes", {}).get(lane)
        if spec and spec.get("state") == "draining":
            spec.update(state="paused", paused_at=int(time.time()), paused_pid=pid)
    update(path, change)


def gate(path: Path, pid: int, sleep=time.sleep) -> str:
    """Block until this runner's lane may run. Returns the lane."""
    said = ""
    while True:
        try:
            doc = read(path)
        except ValueError as exc:
            doc, why = {}, str(exc)
        else:
            if doc is None:
                return ""
            lane = lane_of(doc, pid)
            why = held(doc, lane)
            if not why:
                return lane
            if why == "draining":
                _settle(path, lane, pid)
        if why != said:
            print(f"runner_control: held ({why})", file=sys.stderr, flush=True)
            said = why
        sleep(float(doc.get("poll_s") or DEFAULT_POLL_S))


def _set_lane(args: argparse.Namespace) -> None:
    def change(doc: Dict[str, Any]) -> None:
        spec = doc.setdefault("lanes", {}).setdefault(args.lane, {"state": "active", "priority": 1, "match": ""})
        for key in ("state", "priority", "match"):
            if getattr(args, key) is not None:
                spec[key] = getattr(args, key)
        if spec["state"] != "paused":
            spec.pop("paused_at", None), spec.pop("paused_pid", None)
    update(control_path(), change)


def _pause_below(args: argparse.Namespace) -> None:
    """Drain every active lane whose priority number is above *args.priority* (0 is highest)."""
    def change(doc: Dict[str, Any]) -> None:
        for spec in doc.get("lanes", {}).values():
            if int(spec.get("priority", 1)) > args.priority and spec.get("state") == "active":
                spec["state"] = "draining"
    update(control_path(), change)


def _global(args: argparse.Namespace) -> None:
    update(control_path(), lambda doc: doc.update(global_pause=args.value == "on"))


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("gate")
    sub.add_parser("show")
    sub.add_parser("lane")
    s = sub.add_parser("set-lane")
    s.add_argument("lane")
    s.add_argument("--state", choices=STATES)
    s.add_argument("--priority", type=int)
    s.add_argument("--match")
    b = sub.add_parser("pause-below")
    b.add_argument("priority", type=int)
    g = sub.add_parser("global-pause")
    g.add_argument("value", choices=("on", "off"))
    return p


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    path = control_path()
    if args.cmd == "gate":
        gate(path, os.getpid())
    elif args.cmd == "lane":
        print(lane_of(read(path) or {}, os.getpid()))
    elif args.cmd == "show":
        print(json.dumps(read(path) or {}, indent=2, sort_keys=True))
    else:
        {"set-lane": _set_lane, "pause-below": _pause_below, "global-pause": _global}[args.cmd](args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
