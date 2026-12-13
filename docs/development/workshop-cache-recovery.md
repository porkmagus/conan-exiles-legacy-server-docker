# Workshop cache recovery

## Findings and decisions

Baseline PR #24 was `78afb199e630f3a32a6d0585a871513f578f8abc`. The
regression file produced six failures against that runtime on Linux/Python
3.14. Missing and same-size damaged PAKs remained damaged after interrupted
migration. Selecting an inactive item with an equivalent surviving generation
requested it from SteamCMD. Administrative pruning listed active and saved
lockfile versions as cleanup candidates. Automatic generation pruning could
delete the last intact copy while the durable pointer still resolved.
The pointer-loss and rollback test also failed against `a90b490` before
the migration guard began consulting the last selected identity.

| Finding | Trigger and remediation | Regression evidence |
| --- | --- | --- |
| WS-06 P1 | `WorkshopStore.migrate` accepted a parseable pointer without verifying its PAKs. Migration v2 proves the existing bytes and repairs the matching version from a verified generation before normal activation. A missing pointer can use the last selected identity in the index. A different older version cannot substitute for a damaged newer version. | Interruption after PAK rename, pointer rename, and before and after marker rename. Existing v1 marker, explicit empty and unchanged selection. Missing and same-size damaged bytes and a surviving older version with or without a current record. |
| WS-07 P1 | `ModManager.stage` stopped searching after its first damaged source, and `_finish` skipped repairing locally reused items when the pointer existed. Search exact equivalents, verify every reused PAK, and repair the object before activation. Equivalent repairs preserve current record provenance. | Active and inactive corruption, missing item record, bad JSON, wrong app, symlink, lost index, two ordered PAKs and forced lock mismatch. One item transfers when every equivalent copy fails. |
| WS-08 P1 | `ModManager._prune` could drop the last usable generation. `WorkshopStore.report` could offer an active or saved lockfile object for deletion. Automatic pruning verifies durable replacements before releasing a generation. Offline cache prune protects active and saved lockfile versions, damaged slots and current items. | Damaged current object, active and saved lockfile protections, read-only inventory, interruption during prune, deterministic retry and current-byte verification. |

The durable schema and mount layout are unchanged. Migration v2 rescans
surviving manifests once, including after an older runtime's v1 marker.
Allocation errors leave the previous modlist and migration sources in place.
A successful local hash verifies identity and carries no new evidence of
upstream freshness. Explicit refresh and pinned verification still apply.
Older releases can continue to use retained generations after downgrade.

`conand storage cleanup` has its own inactive-generation enumeration. Its
integration must apply `WorkshopStore.can_discard_generation` to valid candidates
while holding lifecycle exclusion. Use the read-only mode for listing and
`commit=True` when rechecking before deletion. The automatic `ModManager`
prune and the `conand mods cache --prune` paths are covered here.

## Reproduction

Run the same commands in each scratch checkout on Linux AMD64 with
Python 3.14, the repository's hash-locked dependencies and the ordinary test
dependencies from CI. Use a dedicated temporary root on the filesystem being
measured.

```sh
ruff check src tests tools
python -m compileall -q src/cond
python -m pytest -o addopts="" -q tests/unit/test_modcache.py tests/unit/test_mods.py \
  tests/unit/test_modlock.py tests/unit/test_mod_check_freshness.py
python -m pytest -o addopts="" -q -n 2 --dist worksteal
python tests/integration/workshop_cache_delta.py --item-bytes 1048576 --json /tmp/workshop.json
```

The mock harness drives production SteamClient subprocesses and ModManager
activation. It uses synthetic PAKs with a second small PAK per item. Its
transfer byte ledger counts the variable sized payload, excluding short
headers and the extra PAK. Copy counts cover production verified placement
calls and include reflink attempts or byte-copy fallback.

## Validation

At code revision `4c53b4501b76af7c55a845e13b1786120bfcaaa1`, the 92 focused
tests and all six mock SteamClient gates passed. Ruff, Python compilation,
documentation and Compose settings checks passed. The mock gates verify the
actual modlist and ordered file identities. They do not exercise the native
Legacy game, Steam's live network, or client acceptance.

The first full run with age available timed out in the crash-loop daemon
test. The case passed separately on both the baseline and recovery trees.
A later full run put its fixtures on a 7.5 GiB temporary filesystem and
correctly hit the fresh install's 10 GiB preflight. That run passed the other
784 tests. The full suite requires a scratch filesystem with sufficient
free space.

## Linux measurements

The isolated AMD64 runner used Python 3.14.4, ext4 on a nonrotational block device, and four
logical CPUs. A reflink probe on that filesystem returned operation not
supported, so the harness exercised the copy fallback. The OS page cache
was left in its normal state. The test host had concurrent work, and the
samples were run in baseline and recovery groups. Wall time cannot isolate
the effect of the patch or establish a native startup speedup.

Three 1 MiB base-item samples per revision. The recovery sample was
`a90b4905c06ce8bfcecbaf25aee16f8bd0d309c6`. All six gates passed in
every measured sample. Times in seconds below are median and min–max.

| Phase | PR baseline | Recovery |
| --- | ---: | ---: |
| Cold sync | 6.882 (6.854–9.199) | 13.436 (6.399–25.586) |
| Unchanged sync | 0.318 (0.253–0.495) | 0.340 (0.326–0.472) |
| Selection cycle including final restore | 6.262 (4.082–6.401) | 9.152 (7.064–13.854) |
| Final restore | 3.045 (2.729–3.354) | 4.059 (2.914–5.277) |
| Final state directory logical bytes | 188,042,858 (188,042,855–188,042,860) | 188,042,859 (188,042,855–188,042,861) |
| Harness maximum RSS in KiB | 33,984 (33,864–34,208) | 38,020 (37,944–39,372) |

The candidate also rebuilds the actual durable store in G2 and performs a
second corruption case. Whole-harness CPU and wall times for the two
revisions cover different work. The prune guard adds real SHA-256 reads
before retiring generations. The unchanged start still hashes each active
PAK once, with zero copies and zero requests.

| Recovery scenario | Requested items | Mock payload bytes | PAK placements |
| --- | ---: | ---: | ---: |
| Cold 49-item pack | 49 | 89,915,392 | 196 |
| Legacy migration with intact generation | 0 | 0 | 98 |
| Unchanged start | 0 | 0 | 0 |
| Remove one item | 0 | 0 | 96 |
| Re-add retained item | 0 | 0 | 0 |
| Add one item | 1 | 1,310,720 | 102 |
| Reorder 49 items | 0 | 0 | 98 |
| Refresh one changed item | 1 | 2,097,152 | 100 |
| Repair via equivalent local source | 0 | 0 | 1 |
| Repair without a verified local source | 1 | 2,097,152 | 2 |
| 18 selection transitions | 0 | 0 | 62 |
| Restore the original hashes after churn | 0 | 0 | 98 |

Final restore transferred zero items at both revisions in this comparison.
The earlier 46-request result used the pre-durable-cache runtime. This
benchmark confirms the new recovery rules preserve the no-transfer behavior.

A separate 16 MiB base-item run completed the 49-item cold activation
(190.9 s in the daemon's activation log), legacy migration (65.7 s after
staging), unchanged reuse, removal, re-add, add-one, reorder, and local and
transfer corruption repair. A cache snapshot after the change held 102
PAKs, 1,493,173,703 logical bytes and 1,493,594,112 allocated bytes. The
larger run was stopped before the final restore completed to release disk
for the candidate image build. The three smaller runs above supply the
completed churn evidence. The pending ext4 full-suite retry was also
stopped. These were synthetic checks without a Wine or game process.
