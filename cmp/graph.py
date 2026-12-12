"""The static import graph of a worktree's index: which repository files each file imports.

Built from what git holds in the index (so a staged change counts), one parse per blob:
each blob's imports are kept under its id in ``state/import_graph.json`` (0600). Every
``import`` and ``from ... import`` anywhere in a file counts (also inside functions), and
so does a literal ``importlib.import_module("...")`` / ``__import__("...")``. A module
under ``backend/`` is also known by its name without the ``backend.`` prefix (code that
puts ``backend`` on the path imports it that way). Importing ``a.b.c`` loads ``a`` and
``a.b`` too, so they are edges as well. A test file also depends on every ``conftest.py``
from its folder up to the root.
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set

from . import cache

STATE = Path(os.environ.get("CMP_GRAPH_CACHE", str(Path.home() / ".jarvis/tools/state/import_graph.json")))
LOADERS = {"import_module", "__import__"}


def index_blobs(tree: str, head: Optional[str] = None) -> Dict[str, str]:
    """Every Python file in *tree*'s index -- or, given *head*, in that commit of its object store -- with its blob id."""
    args = ["ls-files", "-s", "--", "*.py"] if head is None else ["ls-tree", "-r", head]
    out = subprocess.run(["git", "-C", tree, *args], capture_output=True, text=True, check=True).stdout
    blobs = {}
    for line in out.splitlines():
        meta, path = line.split("\t", 1)
        if path.endswith(".py"):
            blobs[path] = meta.split()[1 if head is None else 2]
    return blobs


def module_names(path: str) -> List[str]:
    """The dotted names *path* is imported by."""
    parts = path[:-3].split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    names = [".".join(parts)] if parts else []
    if len(parts) > 1 and parts[0] == "backend":
        names.append(".".join(parts[1:]))
    return names


def _package_of(path: str) -> List[str]:
    parts = path[:-3].split("/")
    return parts[:-1] if parts[-1] != "__init__" else parts[:-1]


def _from_target(node: ast.ImportFrom, path: str) -> Optional[str]:
    if not node.level:
        return node.module
    package = path[:-3].split("/")[:-1]
    if node.level > 1:
        package = package[: len(package) - (node.level - 1)]
    return ".".join(package + ([node.module] if node.module else []))


def _literal_load(node: ast.Call) -> Optional[str]:
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    if name in LOADERS and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
        return node.args[0].value
    return None


def imports_of(source: str, path: str) -> List[str]:
    """Every dotted name *source* (the file at *path*) may import: ``a.b`` and, for ``from a import b``, ``a.b``."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    found: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            target = _from_target(node, path)
            if target:
                found.add(target)
                found.update(f"{target}.{alias.name}" for alias in node.names if alias.name != "*")
        elif isinstance(node, ast.Call):
            loaded = _literal_load(node)
            if loaded:
                found.add(loaded)
    return sorted(found)


def _read_blobs(tree: str, blobs: Iterable[str]) -> Dict[str, str]:
    wanted = list(blobs)
    if not wanted:
        return {}
    done = subprocess.run(["git", "-C", tree, "cat-file", "--batch"], input="\n".join(wanted).encode() + b"\n",
                          capture_output=True, check=True).stdout
    texts, at = {}, 0
    for blob in wanted:
        end = done.index(b"\n", at)
        size = int(done[at:end].split()[2])
        texts[blob] = done[end + 1:end + 1 + size].decode("utf-8", "replace")
        at = end + 1 + size + 1
    return texts


def _kept() -> Dict[str, List[str]]:
    try:
        doc = json.loads(STATE.read_text())
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def imported_names(tree: str, blobs: Dict[str, str]) -> Dict[str, List[str]]:
    """Each file's imported names, parsing only blobs not kept before."""
    kept = _kept()
    missing = {blob: path for path, blob in blobs.items() if blob not in kept}
    for blob, text in _read_blobs(tree, missing).items():
        kept[blob] = imports_of(text, missing[blob])
    if missing:
        STATE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        cache._write(STATE, kept)
    return {path: kept[blob] for path, blob in blobs.items()}


def _files_by_name(paths: Iterable[str]) -> Dict[str, str]:
    by_name: Dict[str, str] = {}
    for path in paths:
        for name in module_names(path):
            by_name.setdefault(name, path)
    return by_name


def _resolve(name: str, by_name: Dict[str, str]) -> Set[str]:
    """The files importing *name* loads: the module (or package) and every package above it."""
    parts = name.split(".")
    return {by_name[".".join(parts[:n])] for n in range(1, len(parts) + 1) if ".".join(parts[:n]) in by_name}


def _conftests(path: str, present: Set[str]) -> Set[str]:
    folders = path.split("/")[:-1]
    return {c for n in range(len(folders) + 1) for c in ["/".join(folders[:n] + ["conftest.py"])] if c in present}


def build(tree: str, head: Optional[str] = None) -> Dict[str, Set[str]]:
    """file -> the repository files it imports (and, for a test file, its conftests), in the index or at *head*."""
    blobs = index_blobs(tree, head)
    names = imported_names(tree, blobs)
    by_name = _files_by_name(blobs)
    present = set(blobs)
    edges: Dict[str, Set[str]] = {}
    for path, imported in names.items():
        found = set().union(*(_resolve(name, by_name) for name in imported)) if imported else set()
        edges[path] = (found | _conftests(path, present)) - {path}
    return edges

