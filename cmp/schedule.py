"""What to run next.

Every file of every job is run; only the order is chosen:

1. the higher priority job first (0 before 1);
2. within a job, files that load a module the branch changed first (so a
   real regression shows in minutes), from what earlier runs recorded;
3. then the longest first, so the long files do not all end up at the tail;
4. but never a file whose recorded memory does not fit beside what is running
   now, while one that fits is waiting: a heavy file runs beside light ones.

A file with no record yet is taken as average in time and memory.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set


@dataclass(frozen=True)
class Task:
    job: str
    priority: int
    file: str
    duration_s: float
    rss_mb: float
    touched: bool                          # it loads a module the branch changed


def profile_of(profiles: Dict[str, Any], file: str) -> Dict[str, Any]:
    found = profiles.get(file)
    return found if isinstance(found, dict) else {}


def _average(profiles: Dict[str, Any], files: Sequence[str], name: str) -> float:
    known = [float(profile_of(profiles, f)[name]) for f in files if name in profile_of(profiles, f)]
    return sum(known) / len(known) if known else 0.0


def tasks_for(job: str, priority: int, files: Sequence[str], profiles: Dict[str, Any], changed: Iterable[str]) -> List[Task]:
    """The job's files as tasks, in the order they should be offered."""
    changed_set: Set[str] = set(changed)
    time_avg, rss_avg = _average(profiles, files, "duration_s"), _average(profiles, files, "rss_mb")
    made = []
    for file in files:
        seen = profile_of(profiles, file)
        touched = file in changed_set or bool(changed_set & set(seen.get("modules") or ()))
        made.append(Task(job, priority, file, float(seen.get("duration_s", time_avg)), float(seen.get("rss_mb", rss_avg)), touched))
    return sorted(made, key=lambda t: (not t.touched, -t.duration_s, t.file))


@dataclass
class Pool:
    """Every job's waiting tasks. :meth:`take` gives the next one that fits."""
    waiting: List[Task] = field(default_factory=list)

    def add(self, tasks: Iterable[Task]) -> None:
        self.waiting.extend(tasks)
        self.waiting.sort(key=lambda t: t.priority)          # stable: each job keeps its own order

    def take(self, room_mb: Optional[float], running: int, held: Iterable[str] = ()) -> Optional[Task]:
        """The first waiting task of the highest waiting priority that fits in
        *room_mb* (``None``: memory is not known, anything fits). With nothing
        running, the first one is given whatever its size: a file larger than
        the room must still run, alone. A job in *held* (its lane is paused)
        is passed over, and does not hold back the jobs behind it."""
        skip = set(held)
        open_tasks = [(at, task) for at, task in enumerate(self.waiting) if task.job not in skip]
        if not open_tasks:
            return None
        top = open_tasks[0][1].priority
        for at, task in open_tasks:
            if task.priority != top:
                break
            if room_mb is None or task.rss_mb <= room_mb or running == 0:
                return self.waiting.pop(at)
        return None
