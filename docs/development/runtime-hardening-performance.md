# Runtime hardening performance evidence

## Workshop selection churn

Five sequential runs per revision on the same Apple M4 ARM64 host, APFS SSD,
Darwin 27.2.0, Python 3.14.11. Each run allocated a fresh temporary tree.
The benchmark used the actual Steam client and a local SteamCMD shell mock.
The requested base size was 1 MiB per item, with fixture-controlled variation
and multiple PAKs. Capture includes the mock shell and filesystem time.
Warm tests ran after the cold activation on the same volume with the OS cache
left warm. No CPU quota or cache-flush procedure was applied.

Replay the same harness on both revisions because the original harness lacked
the churn case. The baseline churn gate is expected to fail.

```bash
git worktree add --detach /tmp/conand-baseline 7ac5d53200a7a207b97a7ee1a501b843cf0d8105
cp tests/integration/workshop_cache_delta.py /tmp/conand-baseline/tests/integration/
for run in 1 2 3 4 5; do
  (cd /tmp/conand-baseline && python3.14 tests/integration/workshop_cache_delta.py \
    --item-bytes 1048576 --json "/tmp/conand-baseline-${run}.json")
  python3.14 tests/integration/workshop_cache_delta.py \
    --item-bytes 1048576 --json "/tmp/conand-candidate-${run}.json"
done
```

| Observation | Original main median (min–max) | Durable store median (min–max) |
| --- | ---: | ---: |
| Cold 49-item sync, s | 2.385 (2.245–2.430) | 2.514 (2.347–2.530) |
| Warm unchanged 49-item sync, s | 0.037 (0.034–0.039) | 0.040 (0.037–0.042) |
| 18 transitions plus restore, s | 3.232 (3.107–3.279) | 0.252 (0.249–0.276) |
| Final 49-item restore, s | 2.189 (2.091–2.228) | 0.119 (0.119–0.132) |
| Item requests during 18 transitions | 16 | 0 |
| Item requests during final restore | 46 | 0 |
| Mock bytes written by final transfers | 82,837,504 | 0 |
| Logical state-directory bytes after restore | 94,691,296 (94,691,293–94,691,297) | 188,042,854 (188,042,853–188,042,859) |

Raw observations in sample order, seconds rounded to milliseconds.

| Revision | Run | Cold | Warm | Cycle | Final restore | Final state bytes |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Original | 1 | 2.430 | 0.039 | 3.232 | 2.189 | 94691293 |
| Original | 2 | 2.385 | 0.037 | 3.258 | 2.212 | 94691296 |
| Original | 3 | 2.394 | 0.038 | 3.279 | 2.228 | 94691296 |
| Original | 4 | 2.245 | 0.034 | 3.125 | 2.091 | 94691297 |
| Original | 5 | 2.285 | 0.036 | 3.107 | 2.112 | 94691296 |
| Durable | 1 | 2.525 | 0.042 | 0.276 | 0.132 | 188042855 |
| Durable | 2 | 2.514 | 0.040 | 0.274 | 0.129 | 188042854 |
| Durable | 3 | 2.530 | 0.041 | 0.249 | 0.119 | 188042859 |
| Durable | 4 | 2.414 | 0.037 | 0.251 | 0.119 | 188042853 |
| Durable | 5 | 2.347 | 0.038 | 0.252 | 0.119 | 188042854 |

Candidate measurements used the durable-store changes in `d1f486c` with the
same harness on both trees. The disk figure is logical bytes across the mod
state directory, including two generations at the end. macOS exercised byte
copies, so this comparison gives no evidence for Linux reflink allocation.
Original G9 failed on the request count. All six candidate integration gates
passed. The smaller transfer count costs an extra cache write on cold sync and
permanent cache storage. Focused work-count tests measure one hash per active
PAK, zero copies and zero Workshop requests on an unchanged start. Both
revisions completed the add/remove/reorder gate. The candidate fetched just
the requested add-one and same-size corruption repair items. The harness does
not simulate Steam network latency or the customer's multi-GB I/O profile.

## Backup microbenchmark

One synthetic run on the same host with the existing tool.

```bash
python3.14 tools/bench_backup.py --small-mb 8 --big-mb 32 --entropy-mb 24 --sparse-gb 1
```

The 35 MB SQLite snapshot took 0.04 s. SHA-256 read the 1,074 MB sparse
fixture at 2,802 MB/s. For the 35 MB fixture, gzip levels 1/3/6/9 took
0.03/0.03/0.07/0.30 s and produced ratios of 80.57/83.84/114.57/121.87.
For the 25 MB entropy fixture, all four levels took 0.31–0.32 s with ratios
rounding to 1.00. Tool-reported RSS reached 66 MiB through archive checks and
322 MiB after an in-memory S3 upload fixture. This is one sample per case,
with no real world data, network or concurrent game. Compression defaults
were preserved.

## Image measurements

The hosted candidate inventory measured **2,698,553,439 unpacked bytes**.
Its runtime inventory reports Ubuntu 26.04.1, Python 3.14.4 and Ubuntu Wine
10.0. The published Linux/amd64 manifests total **990,377,222 compressed
layer bytes** for 1.4.0 and **990,431,293** for 1.5.0, each with 12 layers.
These totals exclude manifests and attestations. The draft CI candidate is
a local CI image, so a comparable compressed registry value was unavailable.
[Hosted inventory](https://github.com/porkmagus/conan-exiles-legacy-server-docker/actions/runs/49090674668).

```bash
docker buildx imagetools inspect ghcr.io/porkmagus/conanexileslegacy:1.5.0
docker buildx imagetools inspect --raw \
  ghcr.io/porkmagus/conanexileslegacy@sha256:257abdac85bdd2958a17e72635a3ff4db3ea59de1909c067ca007ba1d2c30840 |
  python3.14 -c 'import json,sys; print(sum(l["size"] for l in json.load(sys.stdin)["layers"]))'
```

## Outstanding measurements

Native Steam metadata and transfer latency, Wine/UE4 boot, effective cache
allocation and reflink coverage on production filesystems, game RSS, idle CPU
and real A2S latency need an isolated AMD64 host. A representative world and
a short save and backup exercise can measure workload interference.
Candidate image builds and vulnerability results come from hosted CI.
Compressed registry size and unpacked image size require distinct reports at
the same digest. No image-size or native start-time improvement is asserted.

## PR #24 recovery transaction comparison

The same isolated Linux AMD64 host ran both exports with Python 3.14.4,
four logical CPUs, 15 GiB RAM and ext4 on a nonrotational block device.
The test used mixed-entropy 32 MiB synthetic SQLite fixtures and gzip level 9.
It left ordinary OS page caching enabled.

```bash
export TMPDIR=/path/to/disposable/ext4-directory
python tools/bench.py --trials 3 --size-mb 32 --phase backup --phase restore \
  --phase worker --compression-level 9 --entropy mixed --cache-state warm \
  --json-out "$TMPDIR/backup-restore.json"
```

Baseline `78afb19` and remediation `6b0e530` had three samples each. Times
are in seconds except submission latency, which is in milliseconds. Raw
values are in trial order and the median is the middle ordered sample.

| Synthetic phase | Baseline raw samples | Remediation raw samples | Median baseline → remediation |
| --- | --- | --- | --- |
| Backup creation | 1.2978, 1.8752, 1.1267 | 1.3413, 2.1613, 1.2876 | 1.2978 → 1.3413 |
| Restore | 0.6497, 0.8338, 1.0405 | 1.6693, 2.1697, 1.7312 | 0.8338 → 1.7312 |
| Background submit | 0.0238, 0.0123, 0.0133 | 0.0190, 0.0144, 0.0131 | 0.0133 → 0.0144 |

Restoration now verifies member hashes, keeps a durable undo copy and syncs
each replacement. That increased elapsed time on this fixture. The small
backup and worker differences are within observed spread. No compression,
Wine or game performance improvement is claimed. Workload timing here does
not include live gameplay, Steam network time, or a real world save.
Use the [Workshop report](workshop-cache-recovery.md#linux-measurements) for
copy counts, logical and allocated bytes, mock transfer counts and process RSS.
