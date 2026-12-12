"""footprint_report.py FILE: a capture from footprint_watch.py, read back as a report.

Plain text, grouped by the question each part answers. A figure that was not
recorded is shown as "-" and the capture's own ``unavailable`` notes are
printed, so nothing missing reads as zero.
"""
from __future__ import annotations

import json
import math
import sys
import time
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

Row = Dict[str, Any]


def load(path: str) -> List[Row]:
    """Every well-formed row; a torn last line (a killed session) is skipped."""
    rows: List[Row] = []
    with open(path) as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and "kind" in row:
                rows.append(row)
    return rows


def of(rows: Iterable[Row], kind: str) -> List[Row]:
    return [row for row in rows if row.get("kind") == kind]


def quantile(values: Sequence[float], q: float) -> Optional[float]:
    """Nearest-rank quantile; None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, min(len(ordered), math.ceil(q * len(ordered))) - 1)]


def mean(values: Sequence[float]) -> Optional[float]:
    return sum(values) / len(values) if values else None


def show(value: Any, digits: int = 1) -> str:
    if value is None:
        return "-"
    return f"{value:.{digits}f}" if isinstance(value, float) else str(value)


def fixed(value: Optional[float], digits: int) -> Optional[str]:
    """A figure that needs more than one decimal (seconds, dollars)."""
    return None if value is None else f"{value:.{digits}f}"


def table(title: str, header: Sequence[str], body: Sequence[Sequence[Any]]) -> str:
    """One aligned text table, or a line saying nothing was recorded."""
    if not body:
        return f"\n{title}\n  nothing recorded\n"
    cells = [[show(cell) for cell in line] for line in body]
    widths = [max(len(str(h)), *(len(line[i]) for line in cells)) for i, h in enumerate(header)]
    def fmt(line: Sequence[str]) -> str:
        return "  " + "  ".join(str(cell).ljust(width) for cell, width in zip(line, widths)).rstrip()
    rule = "  " + "  ".join("-" * width for width in widths)
    return "\n".join(["", title, fmt(header), rule, *(fmt(line) for line in cells), ""])


def most(values: Sequence[float]) -> Optional[float]:
    return max(values) if values else None


def least(values: Sequence[float]) -> Optional[float]:
    return min(values) if values else None


def numbers(rows: Iterable[Row], key: str) -> List[float]:
    return [float(row[key]) for row in rows if isinstance(row.get(key), (int, float))]


def by_role(rows: List[Row]) -> str:
    groups: Dict[str, List[Row]] = defaultdict(list)
    for row in of(rows, "proc"):
        groups[row["role"]].append(row)
    body = []
    for role, found in groups.items():
        sizes = numbers(found, "footprint_mb")
        body.append((role, max(sizes), mean(sizes), sizes[-1], mean(numbers(found, "cpu_ms_per_s")),
                     mean(numbers(found, "wakeups_per_s")), most(numbers(found, "pageins_per_s"))))
    body.sort(key=lambda line: -line[1])
    return table("Each JARVIS process (MB; cpu is ms of CPU per second)",
                 ("role", "peak", "mean", "last", "cpu", "wakeups/s", "peak page-ins/s"), body)


def totals(rows: List[Row]) -> List[Tuple[float, float]]:
    """(time, total JARVIS footprint) per sampling instant, the sampler excluded."""
    at: Dict[float, float] = defaultdict(float)
    for row in of(rows, "proc"):
        if row["role"] != "sampler":
            at[round(row["t"])] += row["footprint_mb"]
    return sorted(at.items())


def footprint_after(points: List[Tuple[float, float]], when: float) -> Optional[float]:
    for at, size in points:
        if at >= when:
            return size
    return None


def by_stage(rows: List[Row]) -> str:
    points, body, before = totals(rows), [], None
    for stage in of(rows, "stage"):
        size = footprint_after(points, stage["t"])
        grew = None if size is None or before is None else size - before
        body.append((stage.get("clock") or "-", stage["name"][:56], size, grew))
        before = size if size is not None else before
    return table("Boot stages (total JARVIS MB at the first reading after each)",
                 ("clock", "stage", "total", "change"), body)


def libraries(rows: List[Row]) -> str:
    latest: Dict[Tuple[int, str], Row] = {}
    for row in of(rows, "libs"):
        latest[(row["pid"], row["role"])] = row
    body = [(role, pid, ", ".join(row["families"]) or "none of the listed families", row["open_files"])
            for (pid, role), row in sorted(latest.items(), key=lambda item: item[0][1])]
    return table("Heavy libraries and model files mapped, per process",
                 ("role", "pid", "families", "open files"), body)


def system(rows: List[Row]) -> str:
    found = of(rows, "system")
    if not found:
        return table("The Mac", ("reading", "value"), [])
    swap = [row["swap_mb"].get("used") for row in found if row.get("swap_mb", {}).get("used") is not None]
    pressured = sum(1 for row in found if row.get("pressured")) / len(found)
    body = [("least free memory %", least(numbers(found, "free_pct"))),
            ("highest pressure level (1 normal, 2 warn, 4 critical)", most(numbers(found, "pressure_level"))),
            ("share of readings under pressure %", 100 * pressured),
            ("most swap used MB", most(swap)),
            ("peak page-ins per second", most(numbers(found, "pageins_per_s"))),
            ("peak swap-outs per second", most(numbers(found, "swapouts_per_s"))),
            ("largest compressor MB", most(numbers(found, "compressor_mb"))),
            ("least free disk GB", least(numbers(found, "disk_free_gb"))),
            ("highest load average", most(numbers(found, "load")))]
    return table("The Mac", ("reading", "value"), body)


def other_apps(rows: List[Row]) -> str:
    peak: Dict[str, float] = defaultdict(float)
    for row in of(rows, "context"):
        for app in row["apps"]:
            peak[app["name"]] = max(peak[app["name"]], app["footprint_mb"])
    body = sorted(peak.items(), key=lambda item: -item[1])[:12]
    return table("Other apps, for context (peak MB; observed only)", ("app", "peak"), body)


def stalls(rows: List[Row]) -> str:
    body = []
    for loop in sorted({row["loop"] for row in of(rows, "stall")}):
        seconds = [row["seconds"] for row in of(rows, "stall") if row["loop"] == loop]
        during = sum(1 for row in of(rows, "stall") if row["loop"] == loop and "RUNNING NOW" in row.get("collector", ""))
        body.append((f"{loop} loop stalls", len(seconds), fixed(max(seconds), 2), fixed(quantile(seconds, 0.5), 2), during))
    lags = [row["ms"] / 1000 for row in of(rows, "lag")]
    if lags:
        body.append(("ov loop-lag events", len(lags), fixed(max(lags), 2), fixed(quantile(lags, 0.5), 2), None))
    return table("Event-loop stalls (seconds)", ("what", "count", "worst", "median", "caught mid-collection"), body)


def spent_collecting(found: List[Row]) -> Tuple[Optional[float], Optional[float]]:
    """(seconds in the collector, share of the time between the first and last totals in %)."""
    if len(found) < 2:
        return None, None
    first, last = found[0], found[-1]
    seconds = (sum(last["total_ms"]) - sum(first["total_ms"])) / 1000.0
    span = (last["at"] or 0) - (first["at"] or 0)
    return seconds, (100 * seconds / span if span > 0 else None)


def collector(rows: List[Row]) -> str:
    body = []
    for pid in sorted({row["pid"] for row in of(rows, "gc_totals")}):
        found = [row for row in of(rows, "gc_totals") if row["pid"] == pid]
        pauses = [row["ms"] for row in of(rows, "gc_pause") if row["pid"] == pid]
        seconds, share = spent_collecting(found)
        last = found[-1]
        body.append((last["role"], pid, "/".join(str(n) for n in last["count"]), fixed(max(last["max_ms"]), 1),
                     len(pauses), fixed(seconds, 2), fixed(share, 2)))
    return table("Garbage collection (counts by generation young/middle/full; longest since the process began)",
                 ("role", "pid", "collections", "longest ms", "long pauses", "seconds in capture", "% of time"), body)


def first_token(rows: List[Row]) -> str:
    groups: Dict[str, List[float]] = defaultdict(list)
    for row in of(rows, "first_token"):
        groups[row["model"]].append(row["ms"] / 1000.0)
    body = [(model, len(found), fixed(quantile(found, 0.5), 2), fixed(quantile(found, 0.9), 2), fixed(max(found), 2))
            for model, found in sorted(groups.items())]
    return table("Time to first token (seconds)", ("model", "samples", "median", "p90", "worst"), body)


def calls(rows: List[Row]) -> str:
    groups: Dict[Tuple[str, str], List[Row]] = defaultdict(list)
    for row in of(rows, "call"):
        groups[(row["provider"], row["model"])].append(row)
    body = []
    for (provider, model), found in sorted(groups.items()):
        spans = numbers(found, "duration_s")
        body.append((provider, model, len(found), fixed(quantile(spans, 0.5), 2),
                     fixed(quantile(spans, 0.9), 2), fixed(sum(numbers(found, "usd")), 4)))
    return table("Paid calls (whole-call seconds)",
                 ("provider", "model", "calls", "median", "p90", "usd"), body)


def power(rows: List[Row]) -> str:
    found = of(rows, "power")
    low = [row for row in found if row.get("low_power")]
    limits = sorted({f"{key}={value}" for row in found for key, value in row.get("thermal_limits", {}).items()})
    body = [("readings", len(found)), ("in Low Power Mode", len(low)),
            ("thermal limits seen", ", ".join(limits) or "none recorded")]
    return table("Power", ("reading", "value"), body if found else [])


def notes(rows: List[Row]) -> str:
    lines = ["", "Not recorded"]
    if not of(rows, "gc_totals"):
        lines.append("  garbage collection: JARVIS wrote no collection record in this capture "
                     "(it is running code without gc_timing, or its policy section is missing)")
    for head in of(rows, "meta")[:1]:
        lines += [f"  {name}: {why}" for name, why in head.get("unavailable", {}).items()]
    gaps = [row["seconds"] for row in of(rows, "gap") if row["reading"] == "procs"]
    if gaps:
        lines.append(f"  the sampler was not running {len(gaps)} time(s), {sum(gaps):.0f} s in all "
                     "(the Mac slept or was starved); rates across those are averages")
    faults = of(rows, "fault")
    for name in sorted({row["reading"] for row in faults}):
        last = [row for row in faults if row["reading"] == name][-1]
        lines.append(f"  reading '{name}' failed {last['count']} time(s); last: {last['error']}")
    return "\n".join(lines) + "\n"


def header(rows: List[Row], path: str) -> str:
    stamps = [row["t"] for row in rows if "t" in row]
    if not stamps:
        return f"{path}: no rows\n"
    span = max(stamps) - min(stamps)
    began = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(min(stamps)))
    peak = max((size for _, size in totals(rows)), default=None)
    return (f"{path}\nbegan {began}, {span / 60:.1f} minutes, {len(rows)} rows\n"
            f"peak total JARVIS footprint: {show(peak)} MB\n")


SECTIONS = (by_role, by_stage, libraries, system, other_apps, stalls, collector, first_token, calls, power, notes)


def report(rows: List[Row], path: str) -> str:
    return header(rows, path) + "".join(section(rows) for section in SECTIONS)


def main(path: str) -> None:
    print(report(load(path), path))


if __name__ == "__main__":
    main(sys.argv[1])
