"""footprint_watch.py [--every S] [--out FILE] [--config FILE] [--once] [--summary FILE]

What JARVIS really costs over a live session, as measurements. Read-only: it
starts nothing but its own short reads (ps, vm_stat, sysctl, pmset, lsof),
signals no process, and writes one 0600 file of JSON lines.

One record per line, each with ``t`` (epoch seconds) and ``kind``:

  meta     what was recorded, by which configuration, and what could not be
  proc     one JARVIS process: role, footprint, rss, cpu, wakeups, page-ins, disk
  system   the Mac: free memory, pressure level, swap, compressor, page-ins, disk
  context  the largest other apps, by bundle (names and sizes only)
  power    Low Power Mode and thermal limits
  libs     which heavy library families and model files a process has mapped
  stage    a boot stage the kernel logged (its name only)
  stall    an event-loop stall the stall recorder captured (loop, seconds)
  lag      an O+V loop-lag event (milliseconds)
  call     a paid call that closed (provider, model, job, duration, cost)
  gc_pause     one long garbage collection in a JARVIS process (generation, ms)
  gc_totals    a process's running collection counts and times, by generation
  first_token  how long a model took to start answering (model, ms)
  fault    a reading that failed (never fatal: the other readings go on)
  gap      the sampler itself was not running (the Mac slept, or was starved):
           rates across a gap are averages over it and are marked by this row

Every bound, pattern, path and period is in the configuration file beside
this script (``footprint_watch.json``); nothing is fixed in code. Under memory
pressure the process and system readings speed up to the configured fast
period. ``--summary FILE`` reads a capture back as a report.
"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import glob
import hashlib
import json
import os
import re
import signal
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
Row = Dict[str, Any]
MB = float(2 ** 20)


# --------------------------------------------------------------------------- configuration

def load_config(path: Path) -> Dict[str, Any]:
    """The whole configuration, or a clear error naming what is missing."""
    cfg = json.loads(Path(path).read_text())
    needed = ("schema", "periods_s", "pressure", "timeouts_s", "faults", "tail", "roles",
              "library_families", "paths", "patterns", "context_top", "unavailable", "gap_factor")
    missing = [key for key in needed if key not in cfg]
    if missing:
        raise SystemExit(f"{path}: missing {', '.join(missing)}")
    cfg["digest"] = hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:12]
    return cfg


def expand(text: str) -> str:
    return os.path.expanduser(os.path.expandvars(text))


# --------------------------------------------------------------------------- native readings

class RusageInfoV2(ctypes.Structure):
    _fields_ = [("ri_uuid", ctypes.c_uint8 * 16)] + [(n, ctypes.c_uint64) for n in (
        "ri_user_time", "ri_system_time", "ri_pkg_idle_wkups", "ri_interrupt_wkups", "ri_pageins",
        "ri_wired_size", "ri_resident_size", "ri_phys_footprint", "ri_proc_start_abstime",
        "ri_proc_exit_abstime", "ri_child_user_time", "ri_child_system_time",
        "ri_child_pkg_idle_wkups", "ri_child_interrupt_wkups", "ri_child_pageins",
        "ri_child_elapsed_abstime", "ri_diskio_bytesread", "ri_diskio_byteswritten")]


class _Timebase(ctypes.Structure):
    _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]


_libc = ctypes.CDLL("libc.dylib", use_errno=True)


def _ticks_to_ms() -> float:
    """Milliseconds per mach tick (rusage times are in ticks on Apple silicon)."""
    base = _Timebase()
    if _libc.mach_timebase_info(ctypes.byref(base)) != 0 or not base.denom:
        return 1e-6
    return base.numer / base.denom / 1e6


TICK_MS = _ticks_to_ms()


def rusage(pid: int) -> Optional[RusageInfoV2]:
    """Apple's own accounting of *pid*, or None when it cannot be read."""
    info = RusageInfoV2()
    if _libc.proc_pid_rusage(int(pid), 2, ctypes.byref(info)) != 0:
        return None
    return info


def counters(info: RusageInfoV2) -> Dict[str, float]:
    """The cumulative figures a rate is taken from."""
    return {
        "cpu_ms": (info.ri_user_time + info.ri_system_time) * TICK_MS,
        "wakeups": float(info.ri_pkg_idle_wkups + info.ri_interrupt_wkups),
        "pageins": float(info.ri_pageins),
        "disk_read_mb": info.ri_diskio_bytesread / MB,
        "disk_write_mb": info.ri_diskio_byteswritten / MB,
    }


async def run(cmd: List[str], timeout: float) -> str:
    """One of this tool's own short reads; ended if it outlives *timeout*."""
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    return out.decode(errors="replace")


# --------------------------------------------------------------------------- the process table

@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    command: str
    path: str


def parse_table(args_text: str, comm_text: str) -> Dict[int, Proc]:
    """``ps`` output (pid ppid command; pid comm) as one table."""
    paths: Dict[int, str] = {}
    for line in comm_text.splitlines():
        pid, _, path = line.strip().partition(" ")
        if pid.isdigit():
            paths[int(pid)] = path.strip()
    table: Dict[int, Proc] = {}
    for line in args_text.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            pid = int(parts[0])
            table[pid] = Proc(pid, int(parts[1]), parts[2], paths.get(pid, ""))
    return table


async def process_table(timeout: float) -> Dict[int, Proc]:
    args_text, comm_text = await asyncio.gather(
        run(["ps", "-axo", "pid=,ppid=,command="], timeout),
        run(["ps", "-axo", "pid=,comm="], timeout))
    return parse_table(args_text, comm_text)


def child_name(proc: Proc) -> str:
    """What a child process is, without its arguments' contents."""
    name = os.path.basename(proc.path) or "?"
    if name.lower().startswith("python"):
        found = re.search(r"-m\s+([\w.]+)|([\w./-]+\.py)(?:\s|$)", proc.command)
        if found:
            name = found.group(1) or os.path.basename(found.group(2))
    return name[:48]


def app_name(path: str) -> str:
    """The app a process belongs to: its bundle, else its executable."""
    found = re.search(r"/([^/]+)\.app/", path)
    return found.group(1) if found else (os.path.basename(path) or "?")


class Roles:
    """Which processes are JARVIS's: those a pattern names, and their descendants."""

    def __init__(self, patterns: Dict[str, str]) -> None:
        self._patterns = [(name, re.compile(text)) for name, text in patterns.items()]

    def root(self, command: str) -> str:
        for name, pattern in self._patterns:
            if pattern.search(command):
                return name
        return ""

    def assign(self, table: Dict[int, Proc]) -> Dict[int, str]:
        roles = {pid: role for pid, proc in table.items() if (role := self.root(proc.command))}
        for pid in list(table):
            self._inherit(pid, table, roles)
        return roles

    @staticmethod
    def _inherit(pid: int, table: Dict[int, Proc], roles: Dict[int, str]) -> None:
        chain: List[int] = []
        cur = pid
        while cur in table and cur not in roles and cur not in chain:
            chain.append(cur)
            cur = table[cur].ppid
        owner = roles.get(cur, "")
        if not owner:
            return
        for member in chain:
            roles[member] = f"{owner.split('/')[0]}/{child_name(table[member])}"


class Rates:
    """Cumulative counters per process, turned into per-second rates."""

    def __init__(self) -> None:
        self._last: Dict[int, Tuple[float, Dict[str, float]]] = {}

    def of(self, pid: int, now: float, current: Dict[str, float]) -> Dict[str, Optional[float]]:
        before = self._last.get(pid)
        self._last[pid] = (now, current)
        if before is None or now <= before[0]:
            return {f"{key}_per_s": None for key in current}
        span = now - before[0]
        return {f"{key}_per_s": round(max(0.0, current[key] - before[1][key]) / span, 3)
                for key in current}

    def keep(self, alive: Iterable[int]) -> None:
        """Forget processes that ended, so this never grows past what runs."""
        live = set(alive)
        for pid in [pid for pid in self._last if pid not in live]:
            del self._last[pid]


@dataclass
class Shared:
    """What one reading learns that the others reuse (one owner each)."""
    table: Dict[int, Proc] = field(default_factory=dict)
    roles: Dict[int, str] = field(default_factory=dict)
    pressured: bool = False
    started: float = field(default_factory=time.time)


# --------------------------------------------------------------------------- following files

class Tail:
    """New complete lines of one file, across truncation and replacement."""

    def __init__(self, path: str, from_start: bool, max_bytes: int) -> None:
        self.path, self._max = path, int(max_bytes)
        self._ino: Optional[int] = None
        self._pos, self._rest = 0, b""
        if not from_start:
            try:
                st = os.stat(path)
                self._ino, self._pos = st.st_ino, st.st_size
            except OSError:
                pass

    def read(self) -> List[str]:
        try:
            st = os.stat(self.path)
        except OSError:
            return []
        if st.st_ino != self._ino or st.st_size < self._pos:
            self._ino, self._pos, self._rest = st.st_ino, 0, b""
        with open(self.path, "rb") as fh:
            fh.seek(self._pos)
            data = fh.read(self._max)
        self._pos += len(data)
        lines = (self._rest + data).split(b"\n")
        self._rest = lines.pop()[-self._max:]
        return [line.decode(errors="replace") for line in lines]


class Follow:
    """The newest file matching a pattern; a file born after the start is read whole."""

    def __init__(self, pattern: str, max_bytes: int, started: float) -> None:
        self._pattern, self._max, self._started = pattern, max_bytes, started
        self._tail: Optional[Tail] = None

    def read(self) -> List[str]:
        newest, when = "", -1.0
        for path in glob.glob(self._pattern):
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_mtime > when:
                newest, when, born = path, st.st_mtime, getattr(st, "st_birthtime", st.st_mtime)
        if not newest:
            return []
        if self._tail is None or self._tail.path != newest:
            self._tail = Tail(newest, born >= self._started, self._max)
        return self._tail.read()


# --------------------------------------------------------------------------- readings

class Reading:
    """One kind of measurement. ``adaptive`` readings speed up under pressure."""
    name = ""
    adaptive = False

    def __init__(self, cfg: Dict[str, Any], shared: Shared) -> None:
        self.cfg, self.shared = cfg, shared
        self.timeout = float(cfg["timeouts_s"]["command"])

    async def collect(self) -> List[Row]:
        raise NotImplementedError


class Procs(Reading):
    name, adaptive = "procs", True

    def __init__(self, cfg: Dict[str, Any], shared: Shared) -> None:
        super().__init__(cfg, shared)
        self._roles, self._rates = Roles(cfg["roles"]), Rates()

    async def collect(self) -> List[Row]:
        table = await process_table(self.timeout)
        roles = self._roles.assign(table)
        roles[os.getpid()] = "sampler"
        self.shared.table, self.shared.roles = table, roles
        now = time.time()
        rows = [row for pid, role in sorted(roles.items()) if (row := self._row(pid, role, now))]
        self._rates.keep(roles)
        return rows

    def _row(self, pid: int, role: str, now: float) -> Optional[Row]:
        info = rusage(pid)
        if info is None:
            return None
        row: Row = {"kind": "proc", "pid": pid, "role": role,
                    "footprint_mb": round(info.ri_phys_footprint / MB, 1),
                    "rss_mb": round(info.ri_resident_size / MB, 1)}
        row.update(self._rates.of(pid, now, counters(info)))
        return row


def parse_vm_stat(text: str) -> Tuple[int, Dict[str, int]]:
    """``vm_stat`` as (page size, counters by lower-cased name)."""
    size = re.search(r"page size of (\d+)", text)
    pages = {key.strip().strip('"').lower(): int(value)
             for key, value in re.findall(r"^([^:\n]+):\s+(\d+)\.?\s*$", text, re.M)}
    return (int(size.group(1)) if size else 0), pages


def parse_swap(text: str) -> Dict[str, float]:
    """``vm.swapusage`` as megabytes."""
    return {key: float(value) for key, value in re.findall(r"(total|used|free) = ([\d.]+)M", text)}


class System(Reading):
    name, adaptive = "system", True

    def __init__(self, cfg: Dict[str, Any], shared: Shared) -> None:
        super().__init__(cfg, shared)
        self._last: Optional[Tuple[float, Dict[str, int]]] = None

    async def collect(self) -> List[Row]:
        vm_text, ctl = await asyncio.gather(
            run(["vm_stat"], self.timeout),
            run(["sysctl", "-n", "hw.memsize", "kern.memorystatus_vm_pressure_level",
                 "kern.memorystatus_level", "vm.swapusage"], self.timeout))
        size, pages = parse_vm_stat(vm_text)
        lines = ctl.splitlines() + [""] * 4
        row = self._memory(size, pages, int(lines[0] or 0))
        row.update(pressure_level=int(lines[1] or 0), memorystatus_pct=int(lines[2] or 0),
                   swap_mb=parse_swap(lines[3]), load=round(os.getloadavg()[0], 2))
        row.update(self._rates(pages), disk_free_gb=self._disk_free())
        limits = self.cfg["pressure"]
        self.shared.pressured = (row["pressure_level"] > limits["level_above"]
                                 or (row.get("pageins_per_s") or 0) > limits["pageins_per_s"])
        row["pressured"] = self.shared.pressured
        return [row]

    @staticmethod
    def _memory(size: int, pages: Dict[str, int], total: int) -> Row:
        def mb(name: str) -> float:
            return round(pages.get(name, 0) * size / MB, 1)
        free = pages.get("pages free", 0) + pages.get("pages inactive", 0) + pages.get("pages speculative", 0)
        return {"kind": "system", "free_pct": round(100 * free * size / total, 1) if total else None,
                "wired_mb": mb("pages wired down"), "active_mb": mb("pages active"),
                "compressor_mb": mb("pages occupied by compressor"),
                "compressed_mb": mb("pages stored in compressor")}

    def _rates(self, pages: Dict[str, int]) -> Row:
        now, before = time.time(), self._last
        self._last = (now, pages)
        names = ("pageins", "pageouts", "swapins", "swapouts")
        if before is None or now <= before[0]:
            return {f"{name}_per_s": None for name in names}
        span = now - before[0]
        return {f"{name}_per_s": round(max(0, pages.get(name, 0) - before[1].get(name, 0)) / span, 1)
                for name in names}

    def _disk_free(self) -> Optional[float]:
        try:
            st = os.statvfs(expand(self.cfg["paths"]["disk"]))
        except OSError:
            return None
        return round(st.f_bavail * st.f_frsize / 2 ** 30, 1)


class Context(Reading):
    """The largest other apps, by bundle: sizes only, for context."""
    name = "context"

    async def collect(self) -> List[Row]:
        apps: Dict[str, List[float]] = {}
        for pid, proc in self.shared.table.items():
            if pid in self.shared.roles:
                continue
            info = rusage(pid)
            if info is not None:
                apps.setdefault(app_name(proc.path), []).append(info.ri_phys_footprint / MB)
        if not apps:
            return []
        ranked = sorted(apps.items(), key=lambda item: -sum(item[1]))[: int(self.cfg["context_top"])]
        return [{"kind": "context", "apps": [
            {"name": name, "footprint_mb": round(sum(sizes), 1), "procs": len(sizes)}
            for name, sizes in ranked]}]


class Power(Reading):
    name = "power"

    async def collect(self) -> List[Row]:
        settings, therm = await asyncio.gather(
            run(["pmset", "-g"], self.timeout), run(["pmset", "-g", "therm"], self.timeout))
        low = re.search(r"lowpowermode\s+(\d)", settings)
        limits = {key: int(value) for key, value in re.findall(r"(\w+_Limit)\s*=\s*(\d+)", therm)}
        return [{"kind": "power", "low_power": bool(int(low.group(1))) if low else None,
                 "thermal_limits": limits}]


class Libs(Reading):
    """Which heavy library families and model files each JARVIS process has mapped."""
    name = "libs"

    def __init__(self, cfg: Dict[str, Any], shared: Shared) -> None:
        super().__init__(cfg, shared)
        self._families = [(name, re.compile(text)) for name, text in cfg["library_families"].items()]
        self._seen: Dict[int, Tuple[str, ...]] = {}

    def families(self, listing: str) -> Tuple[Tuple[str, ...], int]:
        names = [line[1:] for line in listing.splitlines() if line.startswith("n/")]
        found = sorted({family for family, pattern in self._families
                        if any(pattern.search(name) for name in names)})
        return tuple(found), len(names)

    async def collect(self) -> List[Row]:
        rows: List[Row] = []
        for pid, role in sorted(self.shared.roles.items()):
            if pid == os.getpid():
                continue
            found, count = self.families(await run(["lsof", "-p", str(pid), "-Fn"], self.timeout))
            if count and self._seen.get(pid) != found:
                self._seen[pid] = found
                rows.append({"kind": "libs", "pid": pid, "role": role,
                             "families": list(found), "open_files": count})
        for pid in [pid for pid in self._seen if pid not in self.shared.roles]:
            del self._seen[pid]
        return rows


class Stages(Reading):
    """Boot stages the kernel logged: the stage's name, never the line."""
    name = "stages"

    def __init__(self, cfg: Dict[str, Any], shared: Shared) -> None:
        super().__init__(cfg, shared)
        paths = cfg["paths"]
        pattern = os.path.join(expand(paths["log_dir"]), paths["kernel_log_glob"])
        self._follow = Follow(pattern, cfg["tail"]["max_bytes_per_tick"], shared.started)
        self._patterns = [re.compile(text) for text in cfg["patterns"]["stage"]]

    def rows(self, lines: Iterable[str]) -> List[Row]:
        found: List[Row] = []
        for line in lines:
            for pattern in self._patterns:
                match = pattern.search(line)
                if match:
                    clock = re.match(r"\s*(\d\d:\d\d:\d\d(?:\.\d+)?)", line)
                    found.append({"kind": "stage", "name": match.group("name").strip(),
                                  "clock": clock.group(1) if clock else None})
                    break
        return found

    async def collect(self) -> List[Row]:
        return self.rows(await asyncio.to_thread(self._follow.read))


class Stalls(Reading):
    """Event-loop stalls (both loops) and O+V's loop-lag events: numbers only."""
    name = "stalls"

    def __init__(self, cfg: Dict[str, Any], shared: Shared) -> None:
        super().__init__(cfg, shared)
        paths, limit = cfg["paths"], cfg["tail"]["max_bytes_per_tick"]
        log_dir = expand(paths["log_dir"])
        self._tails = {loop: Tail(os.path.join(log_dir, name), False, limit)
                       for loop, name in paths["stall_logs"].items()}
        self._debug = Follow(expand(paths["ov_debug_glob"]), limit, shared.started)
        self._stall = re.compile(cfg["patterns"]["stall"])
        self._lag = re.compile(cfg["patterns"]["lag"])
        self._collector = re.compile(cfg["patterns"]["stall_collector"])

    def stall_rows(self, loop: str, lines: Iterable[str]) -> List[Row]:
        """One row per dump; the dump's own line about the collector is kept with it."""
        rows: List[Row] = []
        for line in lines:
            match = self._stall.search(line)
            if match:
                rows.append({"kind": "stall", "loop": loop, "seconds": float(match.group("seconds"))})
            elif rows and (said := self._collector.match(line)):
                rows[-1]["collector"] = said.group("what")
        return rows

    def lag_rows(self, lines: Iterable[str]) -> List[Row]:
        return [{"kind": "lag", "loop": "ov", "ms": float(match.group("ms"))}
                for line in lines if (match := self._lag.search(line))]

    async def collect(self) -> List[Row]:
        rows: List[Row] = []
        for loop, tail in self._tails.items():
            rows += self.stall_rows(loop, await asyncio.to_thread(tail.read))
        return rows + self.lag_rows(await asyncio.to_thread(self._debug.read))


def closed_calls(path: str, since: float) -> List[Row]:
    """Paid calls that closed after *since*, from the spend ledger, read-only."""
    if not os.path.exists(path):
        return []
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
    try:
        found = db.execute(
            "SELECT provider, model, job, mode, state, created_at, closed_at, actual_usd "
            "FROM holds WHERE closed_at > ? ORDER BY closed_at", (since,)).fetchall()
    finally:
        db.close()
    return [{"kind": "call", "provider": p, "model": m, "job": j, "mode": mode, "state": s,
             "duration_s": round(closed - opened, 3), "usd": usd, "closed_at": closed}
            for p, m, j, mode, s, opened, closed, usd in found]


class Calls(Reading):
    name = "calls"

    def __init__(self, cfg: Dict[str, Any], shared: Shared) -> None:
        super().__init__(cfg, shared)
        self._path, self._since = expand(cfg["paths"]["spend_ledger"]), shared.started

    async def collect(self) -> List[Row]:
        rows = await asyncio.to_thread(closed_calls, self._path, self._since)
        if rows:
            self._since = max(row["closed_at"] for row in rows)
        return rows


def collector_row(line: str, roles: Dict[int, str]) -> Optional[Row]:
    """One line of JARVIS's collection record as a row, or None when it is not one."""
    try:
        got = json.loads(line)
        pid, kind = int(got["pid"]), got["kind"]
    except (ValueError, KeyError, TypeError):
        return None
    row: Row = {"pid": pid, "role": roles.get(pid, "?"), "at": got.get("t")}
    if kind == "pause":
        return {**row, "kind": "gc_pause", "generation": got.get("generation"), "ms": got.get("ms")}
    if kind == "totals":
        return {**row, "kind": "gc_totals", "count": got.get("count"), "total_ms": got.get("total_ms"),
                "max_ms": got.get("max_ms"), "dropped": got.get("dropped")}
    return None


class Collector(Reading):
    """How long the garbage collector stopped each JARVIS process (its own record)."""
    name = "collector"

    def __init__(self, cfg: Dict[str, Any], shared: Shared) -> None:
        super().__init__(cfg, shared)
        paths = cfg["paths"]
        path = os.path.join(expand(paths["log_dir"]), paths["gc_log"])
        self._tail = Tail(path, False, cfg["tail"]["max_bytes_per_tick"])

    async def collect(self) -> List[Row]:
        lines = await asyncio.to_thread(self._tail.read)
        return [row for line in lines if (row := collector_row(line, self.shared.roles))]


def first_tokens(state: Any, since: float, seen: set) -> List[Row]:
    """Samples of the observer's state newer than *since* and not yet given."""
    rows: List[Row] = []
    samples = state.get("samples") if isinstance(state, dict) else None
    for model, kept in (samples.items() if isinstance(samples, dict) else ()):
        for sample in kept if isinstance(kept, list) else ():
            try:
                at, ms = float(sample["sample_unix"]), float(sample["ttft_ms"])
            except (KeyError, TypeError, ValueError):
                continue
            if at > since and (model, at) not in seen:
                seen.add((model, at))
                rows.append({"kind": "first_token", "model": str(model), "ms": ms, "at": at})
    return sorted(rows, key=lambda row: row["at"])


class FirstToken(Reading):
    """Time to first token per model, from the file JARVIS's own observer keeps."""
    name = "first_token"

    def __init__(self, cfg: Dict[str, Any], shared: Shared) -> None:
        super().__init__(cfg, shared)
        self._path = expand(cfg["paths"]["first_token_state"])
        self._changed, self._seen = -1, set()

    def _read(self) -> List[Row]:
        try:
            changed = os.stat(self._path).st_mtime_ns
        except OSError:
            return []
        if changed == self._changed:
            return []
        with open(self._path) as fh:
            state = json.load(fh)                            # a torn read fails this tick and is retried
        self._changed = changed
        return first_tokens(state, self.shared.started, self._seen)

    async def collect(self) -> List[Row]:
        return await asyncio.to_thread(self._read)


READINGS = (Procs, System, Context, Power, Libs, Stages, Stalls, Calls, Collector, FirstToken)


# --------------------------------------------------------------------------- the schedule

class Backoff:
    """A failing reading slows down and says so; it never stops the others."""

    def __init__(self, faults: Dict[str, Any]) -> None:
        self._cfg, self.count = faults, 0

    def ok(self) -> None:
        self.count = 0

    def failed(self, name: str, exc: BaseException) -> List[Row]:
        self.count += 1
        if self.count != 1 and self.count % int(self._cfg["report_every"]):
            return []
        return [{"kind": "fault", "reading": name, "count": self.count,
                 "error": f"{type(exc).__name__}: {str(exc)[:200]}"}]

    def delay(self, period: float) -> float:
        if not self.count:
            return period
        return min(float(self._cfg["backoff_max_s"]),
                   period * float(self._cfg["backoff_factor"]) ** min(self.count, 16))


def period_of(reading: Reading, cfg: Dict[str, Any], shared: Shared) -> float:
    base = float(cfg["periods_s"][reading.name])
    if reading.adaptive and shared.pressured:
        return min(base, float(cfg["pressure"]["fast_period_s"]))
    return base


async def measure(reading: Reading, cfg: Dict[str, Any], wait: Backoff) -> List[Row]:
    """One tick of one reading: its rows, or a fault row."""
    try:
        rows = await asyncio.wait_for(reading.collect(), float(cfg["timeouts_s"]["collector"]))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 -- recorded as a fault row, with back-off
        return wait.failed(reading.name, exc)
    wait.ok()
    return rows


def gap_row(name: str, last: Optional[float], now: float, expected: float, factor: float) -> List[Row]:
    """A row saying this reading was late by far more than its period."""
    if last is None or now - last <= expected * factor:
        return []
    return [{"kind": "gap", "reading": name, "seconds": round(now - last, 1)}]


async def drive(reading: Reading, cfg: Dict[str, Any], out: "asyncio.Queue[Optional[Row]]",
                stop: asyncio.Event) -> None:
    """Run one reading on its own period until told to stop."""
    wait, last, planned = Backoff(cfg["faults"]), None, 0.0
    while not stop.is_set():
        began, wall = time.monotonic(), time.time()      # the wall clock keeps counting while the Mac sleeps
        rows = gap_row(reading.name, last, wall, planned, float(cfg["gap_factor"]))
        for row in rows + await measure(reading, cfg, wait):
            row["t"] = round(time.time(), 3)
            out.put_nowait(row)
        last, planned = wall, wait.delay(period_of(reading, cfg, reading.shared))
        remaining = began + planned - time.monotonic()
        try:
            await asyncio.wait_for(stop.wait(), max(0.0, remaining))
        except asyncio.TimeoutError:
            pass


async def write(out: "asyncio.Queue[Optional[Row]]", fh: Any) -> None:
    """The one writer: a line per row, flushed, so a killed session keeps every row."""
    while True:
        row = await out.get()
        if row is None:
            return
        fh.write(json.dumps(row, separators=(",", ":")) + "\n")
        fh.flush()


def meta(cfg: Dict[str, Any], readings: Iterable[Reading]) -> Row:
    return {"kind": "meta", "t": round(time.time(), 3), "schema": cfg["schema"],
            "config": cfg["digest"], "readings": [reading.name for reading in readings],
            "periods_s": cfg["periods_s"], "unavailable": cfg["unavailable"]}


def open_private(path: Path) -> Any:
    """A new 0600 file in a 0700 directory; an existing file is never overwritten."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w")


async def once(readings: List[Reading], cfg: Dict[str, Any], fh: Any) -> None:
    """Every reading one time, in order (the process table first)."""
    for reading in readings:
        for row in await measure(reading, cfg, Backoff(cfg["faults"])):
            row["t"] = round(time.time(), 3)
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")


async def session(cfg: Dict[str, Any], out_path: Path, single: bool) -> None:
    shared = Shared()
    readings = [kind(cfg, shared) for kind in READINGS]
    with open_private(out_path) as fh:
        fh.write(json.dumps(meta(cfg, readings), separators=(",", ":")) + "\n")
        if single:
            return await once(readings, cfg, fh)
        stop, out = asyncio.Event(), asyncio.Queue()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        writer = asyncio.create_task(write(out, fh))
        await asyncio.gather(*(drive(reading, cfg, out, stop) for reading in readings))
        out.put_nowait(None)
        await writer


def arguments() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default=str(HERE / "footprint_watch.json"))
    ap.add_argument("--every", type=float, help="seconds between process and system readings")
    ap.add_argument("--out", help="the capture file (default: a new file in the configured folder)")
    ap.add_argument("--once", action="store_true", help="take every reading one time and exit")
    ap.add_argument("--summary", metavar="FILE", help="read a capture back as a report")
    return ap.parse_args()


def main() -> None:
    args = arguments()
    if args.summary:
        import footprint_report
        return footprint_report.main(args.summary)
    cfg = load_config(Path(args.config))
    if args.every:
        cfg["periods_s"].update(procs=args.every, system=args.every)
    out = Path(args.out) if args.out else (
        Path(expand(cfg["paths"]["out_dir"])) / f"{time.strftime('%Y%m%d-%H%M%S')}.jsonl")
    print(f"writing {out}; Ctrl+C ends", file=sys.stderr)
    asyncio.run(session(cfg, out, args.once))
    print(f"wrote {out}\nreport: python3 {Path(__file__).name} --summary '{out}'", file=sys.stderr)


if __name__ == "__main__":
    main()
