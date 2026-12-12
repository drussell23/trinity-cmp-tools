import subprocess, sys, os
root = sys.argv[1]
C, P, S, R, E, G = "cmp/current.py", "cmp/promote.py", "cmp/sizer.py", "cmp/reuse.py", "cmp/engine.py", "cmp/graph.py"
M = [
 (C, "standing ignores invalid", 'if not verdict.get("valid") or verdict.get("drift"):\n        return "the run is not whole', 'if False:\n        return "the run is not whole'),
 (C, "standing ignores drift", 'if not verdict.get("valid") or verdict.get("drift"):\n        return "the run is not whole', 'if not verdict.get("valid"):\n        return "the run is not whole'),
 (C, "standing ignores key parts", 'if verdict.get("key_parts") != settings.key_parts():', 'if False:'),
 (C, "no base accepted", '    if not verdict.get("base_commit"):\n        return "the run recorded no base', '    if False:\n        return "the run recorded no base'),
 (C, "missing main side kept", 'return sides if record.get("base_summary") == "MISSING" else', 'return sides if False else'),
 (C, "range reach ignored", '        why = span.reaches(file, reach)\n        if why:', '        why = ""\n        if why:'),
 (C, "closure ignored", 'if reuse.closure(snap, file, reach, depth) & set(span.changed):', 'if False:'),
 (C, "missing records judged", '        if not record.get("missing"):', '        if True:'),
 (C, "span refusal dropped", 'reasons = [span.why] if span.why else []', 'reasons = []'),
 (C, "overlap ignored", 'both = sorted(branch_changed(tree, base, branch_tree) & set(span.changed))', 'both = []'),
 (C, "unseen tests ignored", 'unseen = sorted(t for t in span.changed if sizer.is_test(t) and t not in judged)', 'unseen = []'),
 (C, "judged tests unseen too", 'if sizer.is_test(t) and t not in judged)', 'if sizer.is_test(t))'),
 (C, "no rules accepted", 'why = standing(verdict, settings) or ("" if rules else "the policy has no complete cmp_cache section")', 'why = standing(verdict, settings)'),
 (C, "unmoved not current", '    if snap.commit == base:\n        return True,', '    if False:\n        return True,'),
 (C, "absent tree passes", '    if not holds(tree, branch_tree):\n        return False,', '    if False:\n        return False,'),
 (C, "cli exit always 0", '    return 0 if current else INVALID', '    return 0'),
 (C, "holds always true", 'capture_output=True).returncode == 0', 'capture_output=True).returncode >= 0'),
 (P, "blocked ignored", '    if blocked:\n        return f"the run found', '    if False:\n        return f"the run found'),
 (P, "standing skipped", '        return f"the run found {\', \'.join(blocked)} failures"\n    return current.standing(verdict, settings)', '        return f"the run found {\', \'.join(blocked)} failures"\n    return ""'),
 (P, "same tree judged anyway", '    if verified == snap.tree_id:\n        return {}', '    if False:\n        return {}'),
 (P, "no rules passes", 'if settings.rules is None or not current.holds(snap.tree, verified):', 'if not current.holds(snap.tree, verified):'),
 (P, "absent tree passes", 'if settings.rules is None or not current.holds(snap.tree, verified):', 'if settings.rules is None:'),
 (P, "range refusal ignored", '    if span.why:\n        raise ValueError(f"{unlike}, and what the merge', '    if False:\n        raise ValueError(f"{unlike}, and what the merge'),
 (P, "unheld ignored", '    if unheld:\n        raise', '    if False:\n        raise'),
 (P, "added not skipped", '    if record["file"] in added:', '    if False:'),
 (S, "loader rule gone", '    if reach.get("children") != "followed" and named & set(reach.get("modules", ())):\n        return "a module it loads', '    if False:\n        return "a module it loads'),
 (S, "hits gone", '    if _hits(reach, files, sections, kinds):\n        return "its runtime', '    if False:\n        return "its runtime'),
 (S, "unique names not unique", 'return {name for name, count in counts.items() if count == 1}', 'return set(counts)'),
 (S, "unique names none", '    needles: Set[str] = _unique_names(tree, changed, head)', '    needles: Set[str] = set()'),
 (S, "python names counted", 'data = {path.rsplit("/", 1)[-1] for path in changed if not path.endswith(".py") and path != POLICY_PATH}', 'data = {path.rsplit("/", 1)[-1] for path in changed}'),
 (S, "focused no named", '"runtime_reverse": runtime_reverse(profiles, tests, changed, sections, kinds, naming(tree, changed, ".")),', '"runtime_reverse": runtime_reverse(profiles, tests, changed, sections, kinds),'),
 (S, "doc no named", '"runtime_reverse": runtime_reverse(profiles, tests, changed, set(), set(), naming(tree, changed, ".")),', '"runtime_reverse": runtime_reverse(profiles, tests, changed, set(), set()),'),
 (R, "against ignored", '        self.against = against or since', '        self.against = since'),
 (R, "refusal against ignored", 'if sizer.changed_sections(snap.tree, against or since, changed, snap.head) is None:', 'if sizer.changed_sections(snap.tree, since, changed, snap.head) is None:'),
 (R, "reaches picked ignored", '        if file in self.picked:\n            return "sizing the range picks it"', '        if False:\n            return "sizing the range picks it"'),
 (E, "key parts drop caps", 'return [self.python_digest, self.packages, list(self.args), sorted([k, v] for k, v in self.caps.items())]', 'return [self.python_digest, self.packages, list(self.args)]'),
 (C, "unknown passes", '            unknown = unknown or f"no {side} footprint was recorded"', '            unknown = unknown'),
 (C, "picked ignored", '    if file in span.picked:\n        return "sizing the range picks it", True', '    if False:\n        return "sizing the range picks it", True'),
 (C, "nothing changed reaches all", '    if not span.changed:\n        return {}, {}', '    if False:\n        return {}, {}'),
 (C, "unknown counted known", '            (hits if known else unknown).update', '            hits.update'),
 (C, "reached drops unknown", '    return {**unknown, **hits}', '    return hits'),
 (C, "waiting gets branch side", '    sides = [] if record.get("waiting") else [("branch"', '    sides = [] if False else [("branch"'),
 (C, "waiting missing ignored", '{"base_reach": sizer.reach_of(profiles, file)} if file in held', '{"base_reach": sizer.reach_of(profiles, file)} if True'),
 (C, "job no rules current", '    if rules is None:\n        return "unknown", ["the policy', '    if False:\n        return "unknown", ["the policy'),
 (C, "job waiting ignored", '        listed = [*records, *waiting_records(tree, base, waiting, profiles)]', '        listed = [*records]'),
 (C, "job unknown is current", '    return ("unknown", _listed(unknown)) if unknown else', '    return ("current", _listed(unknown)) if unknown else'),
 (C, "job verdict hits ignored", '        hits, unknown = ({}, {}) if span.why else assess(span, snap, listed)', '        hits, unknown = {}, {}'),
 (C, "verdict hits ignored", '    hits = {} if span.why else reached(span, snap, records)', '    hits = {}'),
 (S, "side ignores head", '    return ["--cached"] if head is None else [head]', '    return ["--cached"]'),
 (S, "sections ignore head", '_yaml_at(tree, f"{head or \'\'}:{POLICY_PATH}")', '_yaml_at(tree, f":{POLICY_PATH}")'),
 (S, "grep prefix kept", '    prefix = f"{head}:" if head is not None else ""', '    prefix = ""'),
 (S, "unique names ignore head", '    listed = ["ls-files", "-z", "--cached"] if head is None else', '    listed = ["ls-files", "-z", "--cached"] if True else'),
 (S, "changed tests ignore present", '(p in present if present is not None else Path(tree, p).is_file())', 'Path(tree, p).is_file()'),
 (R, "snapshot ignores commit", '        ref = self.head or "HEAD"', '        ref = "HEAD"'),
 (R, "range ignores head", 'self.changed = sizer.changed_files(snap.tree, self.against, snap.head)', 'self.changed = sizer.changed_files(snap.tree, self.against)'),
 (R, "graph ignores head", '        self.edges = graph.build(tree, self.head)', '        self.edges = graph.build(tree)'),
 (G, "graph head blob column", 'blobs[path] = meta.split()[1 if head is None else 2]', 'blobs[path] = meta.split()[1]'),
 (C, "job catch narrowed", '    except Exception as exc:                               # a run must never end', '    except (OSError, ValueError) as exc:                               # a run must never end'),
 (G, "graph keeps non-python", '        if path.endswith(".py"):\n            blobs[path]', '        if True:\n            blobs[path]'),
]
T = ["tests/test_cmp_current.py", "tests/test_cmp_promote.py", "tests/test_cmp_sizer.py", "tests/test_cmp_reuse.py"]
# The child-process probe (follow-up 1) and branch-side carry (follow-up 2), added for the install check.
M += [
 ("cmp/sizer.py", "naming guess on followed footprints", 'if reach.get("children") != "followed" and named & set(', 'if named & set('),
 ("cmp/plugin/cmp_probe.py", "children not marked followed", ', "spine_reader": spine, "children": "followed"}', ', "spine_reader": spine}'),
 ("cmp/plugin/cmp_probe.py", "children footprints not merged", 'for entry in sorted(os.listdir(folder)) if os.path.isdir(folder) else ():', 'for entry in ():'),
 ("cmp/plugin/cmp_probe.py", "child spine read ignored", '            spine = spine or bool(child.get("spine_reader"))', '            spine = spine'),
 ("cmp/plugin/cmp_probe.py", "spawned files ignored", '            _on_spawn(args[at], args[cwd] if cwd is not None else None)', '            pass'),
 ("cmp/plugin/cmp_probe.py", "children not led", '    os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [CHILD_SITE, os.environ.get("PYTHONPATH", "")]))', '    pass'),
 ("cmp/plugin/cmp_probe.py", "child leaves nothing", '    _write(os.path.join(folder, f"{os.getpid()}-{time.monotonic_ns()}.json"), report())', '    pass'),
 ("cmp/plugin/cmp_probe.py", "text-read source dropped", '"opened": sorted(SEEN["opened"] - set(modules))', '"opened": sorted(s for s in SEEN["opened"] - set(modules) if not s.endswith(".py"))'),
 ("cmp/branchcarry.py", "carry from another base", '    if verdict.get("base_commit") != job["base_commit"]:', '    if False:'),
 ("cmp/branchcarry.py", "carry with no rules", '    if settings.rules is None:\n        return "carrying is off', '    if False:\n        return "carrying is off'),
 ("cmp/branchcarry.py", "carry over split trees", '    if not job.get("branch_id"):', '    if False:'),
 ("cmp/branchcarry.py", "carry from missing record", 'if record is None or record.get("missing") or not all(name in record for name in reuse.REACH):', 'if record is None:'),
 ("cmp/branchcarry.py", "carry over changed digest", 'if reuse.digest(self.old_snap, file, record, parts, depth) != reuse.digest(self.new_snap, file, record, parts, depth):', 'if False:'),
 ("cmp/branchcarry.py", "carry where the change reaches", '        if file in hits or file in unknown:', '        if False:'),
 ("cmp/branchcarry.py", "audit never samples", '        return point < float(self.settings.rules["audit_sample_ratio"])', '        return False'),
 ("cmp/branchcarry.py", "audit drift ignored", 'if held is not None and self.drift is None and reuse.outcome(held) != reuse.outcome(fresh):', 'if False:'),
]
T += ["tests/test_cmp_probe.py", "tests/test_cmp_branchcarry.py", "tests/test_cmp_engine.py"]

def run(args):
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args], cwd=root,
                          capture_output=True, text=True, timeout=1800, start_new_session=True)
if __name__ == "__main__":
    only = set(sys.argv[2:])
    # SHARD=k/n (CI): this machine takes every n-th mutant from the k-th; the unmodified suite is checked
    # by its own job first, so a shard runs mutants only.
    shard = os.environ.get("SHARD", "")
    if shard:
        k, n = (int(x) for x in shard.split("/"))
        only = {name for i, (_, name, _, _) in enumerate(M) if i % n == k}
    base = run(T) if not only else None
    if base is not None:
        print("baseline", base.stdout.strip().splitlines()[-1], flush=True); assert base.returncode == 0
    alive = []
    for path, name, a, b in M:
        if only and name not in only: continue
        p = os.path.join(root, path); orig = open(p).read()
        assert orig.count(a) == 1, name
        open(p, "w").write(orig.replace(a, b))
        try:
            r = run(["-x", *T])
            last = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else r.stderr.strip()[-80:]
            killed = r.returncode == 1 and " failed" in last
        finally:
            open(p, "w").write(orig)
        print(f"{name:34s} {'killed' if killed else 'ALIVE'}  {last[:60]}", flush=True)
        if not killed: alive.append(name)
    print("mutants", len(M) if not only else len(only), "survivors", len(alive), alive)
    sys.exit(1 if alive else 0)
