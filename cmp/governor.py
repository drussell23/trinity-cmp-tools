"""How many workers the machine can carry now.

AIMD: one more worker after each calm look, half as many after a look that
shows the machine short (paging in, little memory free, or busier than its
cores). The bounds and thresholds come from the policy; nothing is fixed here.

The readings are the Sovereign Observer's own (``backend.core.sovereign_observer``:
the platform backend's ``memory()``), read directly: the observer process
itself only runs beside JARVIS, and comparisons wait while JARVIS runs. Where
no backend loads, the load average alone is used.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional


@dataclass(frozen=True)
class Limits:
    min_lanes: int
    max_lanes: int
    max_pageins_per_s: float
    min_free_mem_mb: float
    max_load_per_core: float
    look_every_s: float

    @classmethod
    def of(cls, policy: Dict[str, Any]) -> "Limits":
        """From the policy's ``comparison`` section. A missing value is an error, not a default."""
        want = ("min_lanes", "max_lanes", "max_pageins_per_s", "min_free_mem_mb", "max_load_per_core", "look_every_s")
        missing = [name for name in want if name not in policy]
        if missing:
            raise ValueError(f"policy comparison section lacks: {', '.join(missing)}")
        made = cls(int(policy["min_lanes"]), int(policy["max_lanes"]), *(float(policy[n]) for n in want[2:]))
        if not 1 <= made.min_lanes <= made.max_lanes or made.look_every_s <= 0:
            raise ValueError("policy comparison section: need 1 <= min_lanes <= max_lanes and look_every_s > 0")
        return made


def machine(backend: Any = None) -> Dict[str, float]:
    """What the machine says now: load, cores, and (with a backend) memory."""
    found = {"load": os.getloadavg()[0], "cores": float(os.cpu_count() or 1)}
    if backend is not None:
        memory = backend.memory()
        # What can be had without paging: free, plus what the kernel gives back at once.
        found["available_mb"] = sum(memory.get(f"{name}_mb", 0.0) for name in ("free", "inactive", "speculative", "purgeable"))
        found["pageins"] = float(memory["counters"]["pageins"])
        found["pressure_level"] = float(memory.get("pressure_level", 1))
    return found


def load_backend(repo: str) -> Any:
    """The observer's backend for this OS from the checkout at *repo*, or ``None``."""
    import importlib
    import sys
    if repo not in sys.path:
        sys.path.insert(0, repo)
    try:
        return importlib.import_module("backend.core.sovereign_observer.platform_backend").load()[0]
    except Exception:  # noqa: BLE001 -- no backend is an answer, not a failure
        return None


class Governor:
    def __init__(self, limits: Limits, read: Callable[[], Dict[str, float]], clock: Callable[[], float] = time.monotonic) -> None:
        self.limits, self._read, self._clock = limits, read, clock
        self.lanes = limits.min_lanes
        self._last: Optional[Dict[str, float]] = None
        self._at = clock()
        self.why = ""

    def _short(self, now: Dict[str, float], dt: float) -> str:
        """Why the machine is short now, or ""."""
        limits = self.limits
        if "available_mb" in now and now["available_mb"] < limits.min_free_mem_mb:
            return f"available {now['available_mb']:.0f} MB < {limits.min_free_mem_mb:.0f}"
        if self._last and "pageins" in now and "pageins" in self._last and dt > 0:
            rate = (now["pageins"] - self._last["pageins"]) / dt
            if rate > limits.max_pageins_per_s:
                return f"page-ins {rate:.0f}/s > {limits.max_pageins_per_s:.0f}"
        if now["load"] > limits.max_load_per_core * now["cores"]:
            return f"load {now['load']:.1f} > {limits.max_load_per_core:g} x {now['cores']:.0f} cores"
        return ""

    def look(self) -> int:
        """Read the machine if a look is due; the number of workers allowed now."""
        at = self._clock()
        dt = at - self._at
        if self._last is not None and dt < self.limits.look_every_s:
            return self.lanes
        now = self._read()
        self.why = self._short(now, dt)
        if self.why:
            self.lanes = max(self.limits.min_lanes, self.lanes // 2)
        elif self._last is not None:
            self.lanes = min(self.limits.max_lanes, self.lanes + 1)
        self._last, self._at = now, at
        return self.lanes
