# Main-side reuse across merges

Operator rule, 2026-12-10. It replaces the 12-08 rule that main-side results are reused only per exact base commit.

A comparison judges a branch file by file against main's result for the same file. Main's result for a file comes from the first of these that applies:

1. **Exact.** The cache already holds an entry for this main tree: run earlier on this tree, or promoted.
2. **Carried.** The file's last entry is carried across the merges since it was recorded, if the rules below allow it. A sampled share is audited.
3. **Fresh.** Main is run now. The result is kept and becomes the file's lineage.

Every branch failure is still matched against main's failure. A match counts only if the failure *signature* is the same. A signature is the exception type plus a hash of the message, after removing the tree's own path, temp folders and memory addresses. A mismatch is settled by the live pair (main, then the branch again), exactly like a new failure.

## 1. Promotion: a verified branch becomes main's cache at no cost

```
python -m cmp.promote --out <job out> --tree <clean worktree at the merged main> --python <venv python>
```

Each comparison records the tree its branch trees held from the first file to the last (`branch_tree_id`), using `write-tree`. The trees must have no unstaged changes or untracked files. When the branch merges and `main^{tree}` equals that tree, its branch results are main's results. A merge commit that changed anything is a different tree, and promotion is refused.

Promotion is refused as a whole (exit 70, nothing written) unless all of these hold:
- the run is whole and valid, and saw no drift;
- it found no BRANCH-ONLY or changed failures;
- main's tree here is the verified tree;
- the interpreter, packages, pytest arguments and caps are the ones the run used.

Some records are not promoted, so main runs fresh for those files when next needed:
- flake records;
- records without a runtime footprint;
- records with failures but no signatures.

Each promoted entry is stamped `recorded_at` main's commit and `promoted_from` the run. It becomes the file's lineage, and its reach becomes the profiles' reach.

## 2. Carrying: an earlier entry stands for a later main

A file's *lineage* is its last kept entry for the same interpreter, packages, pytest arguments and caps: everything in the cache key except the tree. It is kept in `base_cache/lineage/` as the commit, tree, entry name and input digest. It never moves back to a commit that is not a descendant.

Carrying needs every one of these:

| Condition | Source |
|---|---|
| The lineage's commit is an ancestor of this main, at most `cmp_cache.max_merge_hops` first-parent commits back | policy |
| The **whole range** since that commit (never only the last merge) touches no `cmp_sizing.always_full_globs` file, and the policy parses on both sides | policy |
| The entry holds its whole runtime footprint (every probe reach field), and signatures for any failures | entry |
| Sizing the range as if it were a PR would not pick the file. This uses the sizer's own functions: the file's runtime footprint against the changed files, policy sections and spine kinds; static reach; text reach; its package folder; a changed test file | sizer |
| No file in its runtime footprint names a changed file or module (for example a child process started with `python -m`) | `sizer.naming` over the whole repo |
| Its **input digest** is the same at both commits | blobs |

The input digest is a sha256 over:
- the blob of every file in the closure: the test, its conftests, every module it loaded and file it opened, and its static imports to `cmp_sizing.static_reach_depth`, which is read from that commit's own policy;
- the value of every policy section it read, or the whole policy file's blob if it read the whole policy;
- the interpreter, packages, arguments and caps.

A change that is undone before the next main carries, because the digest is the same again.

A carried entry is written under this tree's exact key, with `recorded_at` set to this main and `carried_from` naming the original entry. The file's lineage then moves to this main, so the next range is short.

An anchor job never carries: it runs main fresh, as the wave-boundary sweep requires.

## 3. Audit and drift

A carried file is run fresh anyway at `cmp_cache.audit_sample_ratio`. Which files are audited is chosen by hashing the file and main's commit, so every job makes the same choice. The audit compares failures and their signatures, with three outcomes:
- **agreed:** the fresh result is kept;
- **flaky:** two fresh runs differ from each other; this is not drift;
- **drift:** both fresh runs agree, and they differ from the carried result.

Drift means some input outside the rule changed, for example a file read outside the repository. When drift is seen:
- `base_cache/reuse_disabled.json` is written, and carrying is off on this machine;
- the job that saw it is INVALID (exit 70);
- it stays off until the operator clears it with `python -m cmp.reuse clear --reason "<why>"`; the clearing is kept in `reuse_cleared.json`.

`python -m cmp.reuse status` says whether carrying is on.

## 4. Seeding lineages from an existing anchor

```
python -m cmp.reuse record --tree <clean tree at the anchor's commit> --list <files> --policy <yaml> --python <venv python>
```

This points each file's lineage at the entry the tree already has in the cache. Entries recorded before signatures existed and that have failures are filled again the first time they are needed: one main run each, once.

## 5. What every verdict says

`verdict.json` records:
- `main_side`: counts of exact, carried, fresh, and audit agreed / flaky / drift, plus each reason main ran fresh;
- `drift`;
- `branch_tree_id` and `branch_why`;
- `key_parts`;
- `base_commit`.

`changed` lists failures that main also has but the branch fails differently. Like BRANCH-ONLY, a changed failure blocks the merge until it is read.

## 7. Is a verdict still current? (operator, 2026-12-11)

```
python -m cmp.current --out <job out> --tree <clean worktree at main now> --python <venv python>
```

A verdict judges a branch against one main commit. Main moving does not by itself make it stale.
`cmp.current` says **CURRENT** (exit 0) when what main changed since the run reaches none of the
files the run judged, on either side:
- the **main side**: each file's recorded main footprint (`base_reach`); a file main did not have has none;
- the **branch side**: each file's own recorded footprint;

by the carrying rules of section 2 (`reuse.Range`: sizing the range picks the file, its footprint
meets the change, a module it loads names a changed file) and the blobs of its closure. A merge of
documents no test reads is the common case. A code merge that nothing the run judged depends on is the
same case, decided the same way.

**STALE** (exit 70), with every reason, when:
- the verdict is not whole and valid, or ran under another interpreter, packages, arguments or caps;
- main no longer descends from its base, or is more than `cmp_cache.max_merge_hops` past it;
- the range touches an `always_full_globs` file, or the policy does not parse;
- main changed a file the branch changed too;
- main added or changed a test file the run did not judge;
- any judged file is reached on either side, or has no footprint recorded;
- the verified tree is not in this repository.

Use it before a merge instead of "main has not moved".

**While a run is going** (the slot ledger asks each time main's commit changes):
`current.judge_job(tree, base, main, branch_tree, records, waiting, profiles, rules)` judges the same
way from **commits alone**: `tree` is any worktree of the repository, used only as the object store,
so an engine whose base trees sit at the old base needs nothing checked out (`reuse.Snapshot(tree, commit)`
and the sizer's readers take a commit in place of the index). Finished files are judged by their
records on both sides; a file still waiting by its main footprint in the profiles (none when the base
lacks it) and by what sizing the range picks. It answers `current`, `stale` (anything in the job's
list is reached, or a range rule holds) or `unknown` (nothing is reached, but a file has no footprint
or git cannot say). The hop bound is `cmp_cache.max_merge_hops`; no second number is needed. **Promotion** uses the same judgement: when a
merge brought main's later changes along, main's tree is the verified tree plus those changes. Every
file they do not reach is promoted; a file they reach is left for main to run. Promotion is refused
whole when main does not hold every file the branch changed exactly as verified (not merged, or merged
differently), when the range touches an `always_full_globs` file, or when there are no carrying rules.

## 6. Which lines are failures (2026-12-11)

`cmp/lines.py` holds one rule, used for a run parsed now and for every kept result read back.
- A failure line is pytest's own: `FAILED <node id>` or `ERROR <node id or test file>`. A captured log
  line that starts with the same word (`ERROR    asyncio:...`) is not a failure. One once became a
  false BRANCH-ONLY in attach's comparison.
- When the summary counts more failures and errors than lines name, the file gets `UNLISTED <file>`,
  so a failure in an unexpected format is never lost.
- A kept result (exact, carried or promoted) is read through `reuse.usable(entry, file)`, which applies
  the same rule to its stored failure ids and summary. A result kept under the old rule therefore reads
  exactly as if it were parsed today. The audit never sees a rule change as drift, and no entry has to
  be run again.

## Known limits

- **Inputs outside the repository** are not in the digest: files outside the tree, the network, the clock, environment variables beyond the caps. The audit is the guard against them.
- **Child processes.** What a child process loads is not recorded by the probe. The name check above covers a child started by module or path name.
- **Signatures see a prefix.** A signature is built from pytest's short summary line, which pytest cuts to the terminal width (80 columns when writing to a file). A difference late in a long message is not seen. The exception type and the start of the message are.
- **Probe changes.** Changing the probe changes every cache key, because the probe's digest is part of the key. A probe change therefore needs a new anchor.

## 8. Carrying a branch side to the branch's next tree (operator, 2026-12-12)

The cache holds main sides only, so a rerun after a one-file branch fix used to run every branch side
again (2,924 files for #71312's one test edit). A job may now name its earlier run:
`"branch_from": "<out dir>"` (its own `out` is fine; it is read before the folder is cleared).
`cmp/branchcarry.py` judges each file the way section 7 judges main's range, with the old branch tree in
the role of the old main: commit objects are made for both branch trees (`git commit-tree`, no ref, no
checkout), and a file's earlier record stands only when the change between the two trees does not reach it
on either side, sizing that change would not pick it, no always-full file changed, and its input digest is
equal at both trees. The earlier run must be valid, whole, on the same base commit, with the same key parts,
and must have recorded its branch tree. A share (`audit_sample_ratio`) runs anyway; an outcome that differs
from the earlier record makes the run not valid (`drift`). The verdict says what happened:
`"branch_side": {"carried": n, "ran": m, "why_not": ""}`; a carried record carries `branch_carried`.

## 9. What the probe sees (operator, 2026-12-12)

The probe follows every Python process a test starts (`plugin/child/sitecustomize.py`, put on their path by
`cmp_probe.lead`; any other `sitecustomize` still runs), counts a file named on any child's command line as
opened, and records Python source read as text (opened minus imported). Such a footprint says
`"children": "followed"`; the sizer's naming guess ("a module it loads names a changed file") is made only for
footprints without it, recorded before this probe. Changing the probe changes `python_digest`, so every
cache entry misses once after it is installed.
