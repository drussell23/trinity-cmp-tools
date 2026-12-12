"""Loaded into each test process (``-p cmp_probe``). When the session ends it writes to
``$CMP_PROBE_OUT`` what the file reached, for the comparison sizer's runtime reverse index:

- ``modules``      repository modules loaded;
- ``opened``       repository files it opened that it did not import: data, docs, yaml, and Python
                   source read as text (a scanner, a source-text assertion);
- ``policy``       top-level policy sections read: through ``policy_file.section``, or from any
                   parsed copy of the file (``sections()``, or a module that parses the yaml
                   itself), which records each key looked up. ``"*"`` when the whole file was
                   read: every key iterated, the copy copied or serialised whole, or the file
                   opened by anything else and never parsed (read as text);
- ``kinds``        event-spine kinds published;
- ``spine_reader`` whether it read the spine (``read``, ``find``, ``follow_into_log``);
- ``threads``      threads alive at the end;
- ``children``     ``"followed"``: every Python process the test started ran the probe too (this folder's
                   ``child/sitecustomize.py`` on their path) and its footprint is merged in; a file named on
                   any child's command line (a compiler's input) counts as opened.

Wrapping is transparent (the original is called with the same arguments). Never fails a run."""
from __future__ import annotations

import atexit
import functools
import importlib.abc
import json
import os
import shutil
import sys
import threading
import time

POLICY_FILE = "brain_selection_policy.yaml"
CHILDREN = "CMP_PROBE_CHILDREN"         # the folder followed child processes leave their footprints in
ROOT_ENV = "CMP_PROBE_ROOT"             # the repository root, as the test process saw it
CHILD_SITE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "child")
ROOT = os.path.realpath(os.environ.get(ROOT_ENV) or os.getcwd()) + os.sep
#: ``out``: where this test process reports (taken out of the environment, so no child reports there);
#: ``installed``: hooks are in; ``lead``: this is the test process, not a followed child.
STATE = {"out": None, "installed": False, "lead": False}
SEEN = {"opened": set(), "policy": set(), "kinds": set(), "spine_reader": False}
#: The policy file's path once seen opened; direct opens not yet matched by a parse.
POLICY = {"path": None, "keys": None, "pending": 0, "self": False}


class _Read(dict):
    """A parsed copy of the policy: a key looked up is that section read;
    iterating, copying or serialising it whole is every section read."""

    def _one(self, key):
        SEEN["policy"].add(str(key))

    def _all(self):
        SEEN["policy"].add("*")

    def __getitem__(self, key):
        self._one(key)
        return dict.__getitem__(self, key)

    def get(self, key, default=None):
        self._one(key)
        return dict.get(self, key, default)

    def __contains__(self, key):
        self._one(key)
        return dict.__contains__(self, key)

    def setdefault(self, key, default=None):
        self._one(key)
        return dict.setdefault(self, key, default)

    def pop(self, key, *default):
        self._one(key)
        return dict.pop(self, key, *default)

    def __iter__(self):
        self._all()
        return dict.__iter__(self)

    def keys(self):
        self._all()
        return dict.keys(self)

    def values(self):
        self._all()
        return dict.values(self)

    def items(self):
        self._all()
        return dict.items(self)

    def copy(self):
        self._all()
        return dict(dict.items(self))

    def __eq__(self, other):
        self._all()
        return dict.__eq__(self, other)

    __hash__ = None

    def __reduce_ex__(self, protocol):
        self._all()
        return dict, (dict(dict.items(self)),)


def _policy_keys():
    if POLICY["keys"] is None and POLICY["path"]:
        import yaml
        POLICY["self"] = True
        try:
            with open(POLICY["path"], encoding="utf-8") as src:
                found = yaml.load(src, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))  # noqa: S506
            POLICY["keys"] = frozenset(found) if isinstance(found, dict) else frozenset()
        finally:
            POLICY["self"] = False
    return POLICY["keys"]


def _tracked(result):
    """*result*, as a recording copy when it is the policy file parsed."""
    if type(result) is not dict or not result or frozenset(result) != _policy_keys():
        return result
    return _Read(result)


def loaded(root: str) -> list:
    root = os.path.realpath(root) + os.sep
    found = set()
    for module in list(sys.modules.values()):
        path = getattr(module, "__file__", None)
        if path and os.path.realpath(path).startswith(root) and "site-packages" not in path:
            found.add(os.path.realpath(path)[len(root):])
    return sorted(found)


def _from_policy_file() -> bool:
    frame = sys._getframe(2)
    while frame is not None:
        if frame.f_globals.get("__name__") == "backend.core.policy_file":
            return True
        frame = frame.f_back
    return False


def _on_open(path) -> None:
    if not isinstance(path, (str, bytes, os.PathLike)):
        return
    name = os.fsdecode(path)
    if name.startswith("<"):
        return
    full = os.path.realpath(name)
    if not full.startswith(ROOT) or full.endswith(".pyc") or "__pycache__" in full:
        return
    rel = full[len(ROOT):]
    if rel.startswith((".jarvis", ".git" + os.sep)):
        return
    SEEN["opened"].add(rel)
    if rel.endswith(POLICY_FILE) and not POLICY["self"]:
        POLICY["path"] = POLICY["path"] or full
        if not _from_policy_file():
            POLICY["pending"] += 1


def _on_spawn(argv, cwd) -> None:
    """A file a child is handed on its command line is a file the test reached (a compiler's input)."""
    if isinstance(argv, (str, bytes, os.PathLike)):
        argv = [argv]
    for token in argv or ():
        if isinstance(token, (str, bytes, os.PathLike)):
            name = os.fsdecode(token).split("=", 1)[-1]
            path = name if os.path.isabs(name) else os.path.join(os.fsdecode(cwd or os.getcwd()), name)
            if os.path.isfile(path):
                _on_open(path)


SPAWNS = {"subprocess.Popen": (1, 2), "os.posix_spawn": (1, None), "os.exec": (1, None)}


def _audit(event: str, args: tuple) -> None:
    try:
        if event == "open":
            _on_open(args[0])
        elif event in SPAWNS:
            at, cwd = SPAWNS[event]
            _on_spawn(args[at], args[cwd] if cwd is not None else None)
    except Exception:  # noqa: BLE001 -- a probe never fails a test
        pass


def _wrap(owner, name: str, note) -> None:
    original = getattr(owner, name, None)
    if original is None or getattr(original, "_cmp_probe", False):
        return

    @functools.wraps(original)
    def wrapper(*args, **kwargs):
        try:
            note(args, kwargs)
        except Exception:  # noqa: BLE001
            pass
        return original(*args, **kwargs)
    wrapper._cmp_probe = True
    setattr(owner, name, wrapper)


def _wrap_result(owner, name: str, change) -> None:
    original = getattr(owner, name, None)
    if original is None or getattr(original, "_cmp_probe", False):
        return

    @functools.wraps(original)
    def wrapper(*args, **kwargs):
        result = original(*args, **kwargs)
        try:
            return change(result)
        except Exception:  # noqa: BLE001
            return result
    wrapper._cmp_probe = True
    setattr(owner, name, wrapper)


def _parsed(result):
    """A parse by anything but policy_file: matched to the open it read."""
    if POLICY["self"] or isinstance(result, _Read) or _from_policy_file():
        return result
    found = _tracked(result)
    if found is not result and POLICY["pending"] > 0:
        POLICY["pending"] -= 1
    return found


def _kind(args, kwargs, at: int):
    return kwargs.get("kind", args[at] if len(args) > at else None)


def _patch_policy(module) -> None:
    _wrap(module, "section", lambda a, k: SEEN["policy"].add(str(k.get("name", a[0] if a else ""))))
    _wrap_result(module, "sections", _tracked)


def _patch_yaml(module) -> None:
    for name in ("safe_load", "load", "full_load", "unsafe_load"):
        _wrap_result(module, name, _parsed)
    # A recording copy is written back as the mapping it is (every section read).
    for name in ("SafeRepresenter", "Representer", "SafeDumper", "Dumper", "CSafeDumper", "CDumper"):
        owner = getattr(module, name, None)
        if owner is not None:
            owner.add_representer(_Read, module.representer.SafeRepresenter.represent_dict)


def _patch_spine(module) -> None:
    _wrap(module, "publish", lambda a, k: SEEN["kinds"].add(str(_kind(a, k, 0))))
    spine = getattr(module, "Spine", None)
    if spine is not None:
        _wrap(spine, "publish", lambda a, k: SEEN["kinds"].add(str(_kind(a, k, 1))))
    for name in ("read", "find", "follow_into_log"):
        _wrap(module, name, lambda a, k: SEEN.__setitem__("spine_reader", True))


PATCHES = {"backend.core.policy_file": _patch_policy, "backend.core.event_spine": _patch_spine, "yaml": _patch_yaml}


class _Loader(importlib.abc.Loader):
    def __init__(self, inner, patch) -> None:
        self.inner, self.patch = inner, patch

    def create_module(self, spec):
        return self.inner.create_module(spec)

    def exec_module(self, module) -> None:
        self.inner.exec_module(module)
        try:
            self.patch(module)
        except Exception:  # noqa: BLE001
            pass


class _Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name not in PATCHES:
            return None
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(name, path, target)
            if spec is not None and spec.loader is not None:
                spec.loader = _Loader(spec.loader, PATCHES[name])
                return spec
        return None


def install() -> None:
    if STATE["installed"]:
        return
    STATE["installed"] = True
    for name, patch in PATCHES.items():
        if name in sys.modules:
            patch(sys.modules[name])
    sys.meta_path.insert(0, _Finder())
    sys.addaudithook(_audit)


def lead(out: str) -> None:
    """This is the test process: report to *out*, and have every child process follow (its own footprint
    left in a folder beside *out*, merged at the end). *out* leaves the environment so no child overwrites it."""
    STATE.update(out=out, lead=True)
    os.environ.pop("CMP_PROBE_OUT", None)
    folder = out + ".children"
    os.makedirs(folder, exist_ok=True)
    os.environ[CHILDREN], os.environ[ROOT_ENV] = folder, ROOT.rstrip(os.sep)
    os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [CHILD_SITE, os.environ.get("PYTHONPATH", "")]))
    install()


def follow() -> None:
    """A followed child process: record it too, and leave its footprint in the children folder at exit
    (a process that ends by ``os._exit`` -- a forked worker -- leaves none)."""
    if STATE["lead"] or STATE["installed"]:
        return
    install()
    atexit.register(_leave)


def _leave() -> None:
    folder = os.environ.get(CHILDREN)
    if STATE["lead"] or not folder or not os.path.isdir(folder):
        return
    _write(os.path.join(folder, f"{os.getpid()}-{time.monotonic_ns()}.json"), report())


def _write(path: str, doc: dict) -> None:
    temp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(temp, "w") as dst:
            json.dump(doc, dst)
        os.replace(temp, path)
    except Exception:  # noqa: BLE001 -- a probe never fails a test
        pass


def report() -> dict:
    modules = loaded(ROOT)
    return {"modules": modules, "threads": threading.active_count(), "opened": sorted(SEEN["opened"] - set(modules)),
            "policy": sorted(SEEN["policy"] | ({"*"} if POLICY["pending"] else set())), "kinds": sorted(SEEN["kinds"]),
            "spine_reader": SEEN["spine_reader"]}


def merged(own: dict, folder: str) -> dict:
    """*own* footprint with every followed child's: names joined, the spine read by any."""
    found = {name: set(own[name]) for name in ("modules", "opened", "policy", "kinds")}
    spine = own["spine_reader"]
    for entry in sorted(os.listdir(folder)) if os.path.isdir(folder) else ():
        try:
            with open(os.path.join(folder, entry)) as src:
                child = json.load(src)
            for name in found:
                found[name] |= set(child.get(name, ()))
            spine = spine or bool(child.get("spine_reader"))
        except (OSError, ValueError, TypeError):
            continue
    found["opened"] -= found["modules"]
    return {**own, **{name: sorted(values) for name, values in found.items()}, "spine_reader": spine, "children": "followed"}


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001
    out = STATE["out"]
    if not out:
        return
    folder = out + ".children"
    _write(out, merged(report(), folder))
    shutil.rmtree(folder, ignore_errors=True)


if os.environ.get("CMP_PROBE_OUT"):
    lead(os.environ["CMP_PROBE_OUT"])
