"""Which lines of a pytest run are failures -- one rule for a run being parsed now and for a result
kept from before (2026-12-11: a captured ``ERROR    asyncio:...`` log line was counted as a failure
and became a false BRANCH-ONLY).

pytest names a failure ``FAILED <node id>`` or ``ERROR <node id or file>``; a node id is a path, then
``::``; a collection error is ``ERROR <file>.py`` with or without `` - <message>``. Anything else that
starts with the word is a log line. The engine adds its own names for a run that went wrong
(``TIMEOUT``, ``NOSUMMARY``, ``NOTESTS``, ``UNLISTED``); those are always failures.
"""
import re
from typing import Any, Dict, List, Optional

FAILED = re.compile(r"^(FAILED|ERROR) [^\s:]+(::|\.py( - |$))")
COUNTED = re.compile(r"([0-9]+) (failed|errors?)\b")
OWN = ("TIMEOUT ", "NOSUMMARY ", "NOTESTS ", "UNLISTED ")


def unlisted(summary: str, named: int) -> bool:
    """Does the summary count more failures and errors than lines name? (Then one would be lost.)"""
    return sum(int(n) for n, _ in COUNTED.findall(summary)) > named


def current(entry: Dict[str, Any], file: str) -> Dict[str, Any]:
    """A kept result read by today's rule: log lines it once counted are dropped, and a failure its
    summary counts but no line names is ``UNLISTED`` -- the same answer a run parsed now gives."""
    named = [f for f in entry["failures"] if FAILED.match(f)]
    own = [f for f in entry["failures"] if f.startswith(OWN)]
    if not any(f.startswith("UNLISTED ") for f in own) and unlisted(entry.get("summary", ""), len(named)):
        own.append(f"UNLISTED {file}")
    failures = named + own
    if failures == entry["failures"]:
        return entry
    said: Optional[Dict[str, Any]] = entry.get("signatures") if isinstance(entry.get("signatures"), dict) else None
    signatures = None if said is None else {f: said.get(f, "") for f in failures}
    return {**entry, "failures": failures, "signatures": signatures}

