# How big a PR's comparison is

Operator decision, 2026-12-09. Applies from Wave 2 on. Every code PR gets a strict
main-vs-branch comparison: one pytest process per file, the shared main-side cache, and
a live back-to-back (main, branch) rerun of any file with a branch-only failure. What
the tier decides is which files are in the list. It never relaxes the judging.

The tier is computed from `git diff --name-only <base>...HEAD`, the policy keys the diff
changes, and the runtime reverse index. All thresholds and globs live in
`brain_selection_policy.yaml` under `cmp_sizing`. Nothing here is decided by judgement.

## The three tiers, checked in this order

1. **DOC_ONLY.** Every changed file matches `cmp_sizing.doc_only_globs`. No comparison
   runs. Only the fast doc and status consistency tests run. A single file that does not
   match (`.py`, `.yaml`, `.json`, `.sh`, `.cpp`, anything) sends the PR to step 2.

2. **FULL** (the whole vetted list) when any of these holds:
   - a changed file matches `cmp_sizing.always_full_globs` (conftest files, `pytest.ini`,
     `pyproject.toml`, requirements, `native/CMakeLists.txt`: files every test rests on);
   - the files or policy keys changed reach at least `cmp_sizing.full_suite_fan_in_ratio`
     of the suite in the runtime reverse index;
   - the reverse index is missing, unreadable, or older than
     `cmp_sizing.reverse_index_max_age_commits` (fail closed: upward, never down).

3. **FOCUSED.** The list is the union of:
   - the **static reverse reach**: tests whose import graph reaches a changed module;
   - the **runtime reverse index**: tests that loaded a changed module, opened a changed
     file, read a changed policy key, or published or subscribed to an event-spine kind the
     change touches, as recorded in their last full run -- and tests that loaded a module
     that **names** a changed file (its path, its module name, or for a data file its file
     name when no other tracked file shares it). That last part is how a data file read in a
     child process, or found beside its reader (`Path(__file__).with_name("zones.yaml")`),
     reaches its tests: the probe cannot see a child's reads, but it sees the reader loaded;
   - the **whole test folder** of each changed package;
   - the **canary ring**: a small set of fast cross-package tests.

   The PR text prints the breakdown: static, runtime_reverse, package_folder, canary,
   and total.

## The anchor

After `cmp_sizing.anchor_every_n_focused_merges` focused merges, and at the end of every
wave, one full-suite run on main:
- catches interactions between PRs that each passed a focused list;
- refreshes the main-side cache;
- refreshes the runtime reverse index (`~/.jarvis/tools/state/test_profiles.json`).

## What stays the same in every tier

- One process per file.
- The live paired rerun on any branch-only failure.
- The engine fails closed (exit 70) when a job did not run every file in its list.

## As built (2026-12-09)

- **Commands.**
  - Size: `cd ~/.jarvis/tools && ~/.jarvis/venv/bin/python -m cmp.sizer --tree <branch wt> --base <commit> --vetted <list> --out <list> [--rules <ref>]`.
  - Anchor: an engine job with `"anchor": true` and no branch trees.
- **Where the rules come from.** `cmp_sizing` is read at `--rules`, which defaults to the base, and never from the branch's index. While the base predates the section, name a commit that has it.
- **Runtime reverse index.** The probe (`cmp/plugin/cmp_probe.py`) records, per test file:
  - `modules` loaded;
  - `opened` repository files that are not Python source (an audit hook);
  - `policy` sections read through `policy_file.section`, or `*` for `sections()` or any direct open of the policy file;
  - `kinds` published on the spine;
  - `spine_reader`, whether it read the spine.

  Only main-side runs are recorded, under `reach` in `test_profiles.json`, stamped with the base commit.
- **Static reach is bounded.** Followed transitively, the governance modules import each other in one large cycle, so every module reaches about 4,330 tests and the list would be meaningless. The sizer therefore:
  - follows imports to `static_reach_depth` steps (never through a conftest);
  - adds **text reach**: tests that name a changed file's path or dotted module, which catches `python -m` subprocesses the in-process probe cannot see.
- **Package folder is bounded.** `tests/governance` holds 2,231 of the 2,863 vetted files, so it cannot be run whole for every governance change. A changed file's mirror folder (`tests/**/<its folder's name>`) is run whole only up to `max_package_folder_files`; past that, its own family `test_<module>*.py`.
- **Known blind spots, caught only by the anchor.**
  - A data file read by a subprocess.
  - A section read by a module that opens the policy file itself (recorded as `*`, so over-included, never missed).
  - Code paths main never executed and that sit more than `static_reach_depth` imports away.

Main-side results are reused across merges by the rule in REUSE.md (operator rule 2026-12-10).

## Sizing by reach, not by count (operator, 2026-12-11)

Two blunt rules were replaced by what they stood in for:
- `max_focused_packages` (and `package_depth`, which only fed it): a change across many packages
  is sized by what it reaches. A change whose reach is wide still goes FULL through
  `full_suite_fan_in_ratio`, which measures that reach directly.
- `protected_zones.yaml` left `always_full_globs`: it is sized like any data file, by the tests
  measured opening it and the tests that load a module naming it (`protected_zones.py`). On
  2026-12-11, 53 of 2,916 test files opened it and 391 loaded its reader.

Both keys are gone from the policy; the sizer no longer asks for them.
