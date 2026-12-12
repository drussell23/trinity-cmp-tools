"""The comparison engine: one pytest process per file, a shared main-side cache, a governor.

    cache.py     what a (base tree, file, interpreter, packages, arguments) run gave; claims
    governor.py  how many workers the machine can carry now (the observer's own readings)
    schedule.py  what to run next: changed-first, longest-first, memory-aware
    plugin/cmp_probe.py  in each test process: which modules it loaded
    engine.py    the pool, the paired tie-breaker, the verdicts
"""
