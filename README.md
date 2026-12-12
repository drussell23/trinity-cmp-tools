# trinity-cmp-tools

The comparison tool that judges a JARVIS branch against main on the operator's Mac
(`cmp/`: sizer, engine, cache, promote), with its tests. This copy exists so changes to the
tool are checked on GitHub before they are installed: `.github/workflows/check.yml` runs the
whole suite, then `mutants.py` (deliberate bugs, each of which a test must catch) in parallel.
The Mac's own job launchers are not part of it.
