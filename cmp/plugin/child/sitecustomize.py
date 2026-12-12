"""On the path of every process a probed test starts (``cmp_probe.lead``): the probe follows the
process, then whatever ``sitecustomize`` would have run without this one runs as before."""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))


def _follow() -> None:
    import importlib.util
    if not os.environ.get("CMP_PROBE_CHILDREN"):
        return
    module = sys.modules.get("cmp_probe")
    if module is None:
        spec = importlib.util.spec_from_file_location("cmp_probe", os.path.join(os.path.dirname(_HERE), "cmp_probe.py"))
        module = importlib.util.module_from_spec(spec)
        sys.modules["cmp_probe"] = module
        spec.loader.exec_module(module)
    module.follow()


def _chain() -> None:
    """The next ``sitecustomize`` on the path, run as Python's own site would run it."""
    import importlib.machinery
    import importlib.util
    rest = [entry for entry in sys.path if os.path.abspath(entry or os.curdir) != _HERE]
    spec = importlib.machinery.PathFinder.find_spec("sitecustomize", rest)
    if spec is not None and spec.loader is not None:
        module = importlib.util.module_from_spec(spec)
        sys.modules["sitecustomize"] = module
        spec.loader.exec_module(module)


for _step in (_follow, _chain):
    try:
        _step()
    except Exception as _exc:  # noqa: BLE001 -- as site.py: a failing sitecustomize never stops the process
        print(f"Error in sitecustomize; set PYTHONVERBOSE for traceback:\n{type(_exc).__name__}: {_exc}", file=sys.stderr)
