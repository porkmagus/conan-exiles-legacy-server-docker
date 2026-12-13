# Workshop mods

Conan Exiles Legacy loads mods listed in `ConanSandbox/Mods/modlist.txt`. Each
line is a path to a `.pak` file; order is load order. This runtime treats that
file as the activation switch and everything else as staging.

## Sources

| Source | Behaviour |
| --- | --- |
| neither `MOD_IDS` nor `MOD_COLLECTION_ID` | **Preserve.** The runtime never touches `modlist.txt`. Hand-managed lists, local `.pak` files and manual load order keep working. |
| `MOD_IDS=` (empty) | **Managed empty.** Writes an empty `modlist.txt` — this is how you remove all managed mods. |
| `MOD_IDS=111,222` | **Managed list.** Downloads those Workshop items and activates them in the given order. |
| `MOD_COLLECTION_ID=3051482503` | **Managed collection.** Resolves the public collection through Steam, then behaves like a managed list. |

`MOD_IDS` and `MOD_COLLECTION_ID` are mutually exclusive; setting both is a
configuration error, including when `MOD_IDS` is empty. Present-but-empty
`MOD_COLLECTION_ID` is treated as unset and only produces a warning, so an empty
value can never delete a working mod set. `CONANEXILES_MODS` remains a legacy
alias for `MOD_IDS` when `MOD_IDS` is unset.

Presence is what counts. In `.env`, `#MOD_IDS=` is "not set"; `MOD_IDS=` is
"manage an empty list".

A third source exists for reproducible packs: `MOD_LOCK_FILE` pins the ordered
ids **and** the exact pak hashes. It is mutually exclusive with the two above
and is covered in [mod-locks.md](mod-locks.md), together with `conand mods lock`,
`compare`, `import` and `rollback`.

## Collections

A public collection needs no Steam account and no API key. The runtime calls two
official endpoints over HTTPS:

* `ISteamRemoteStorage/GetCollectionDetails` for the children and their
  `sortorder`;
* `ISteamRemoteStorage/GetPublishedFileDetails` for `result`, `title`,
  `consumer_app_id` and `creator_app_id`.

What the runtime enforces:

* **Order is the author's order.** Children are sorted by ascending `sortorder`
  with API order as a stable tie-break. The real API produces gaps (1, 3, 4, …);
  that is normal. The list is never sorted by id, title or popularity.
* **Duplicates are removed deliberately.** The first occurrence in author order
  wins, and the count is reported.
* **Nested collections are rejected.** Collections are created in Steam app 766,
  so a child with `creator_app_id == 766` is one. It is listed as
  `nested-collection`, never flattened silently.
* **Wrong app is explicit.** A child whose `consumer_app_id` is not `440900` is
  not a Conan Exiles Workshop item. It is reported as `wrong-app`.
* **Unavailable is explicit.** `result != 1` (9 means missing or private) is
  reported as `unavailable`.
* **Bounded.** 500 items maximum, 100 ids per metadata request, 2 MiB per
  response, 10 second timeout, two retries with capped backoff, no redirects.
* **Order can still be pinned.** If you need an authoritative load order that
  cannot change underneath you, resolve the collection once and copy the printed
  `MOD_IDS`.

`conand mods collection <id>` is a read-only preview. It never downloads a mod
and never touches a live world.

```bash
docker compose exec conan conand mods collection 3051482503
docker compose exec conan conand mods collection 3051482503 --json
docker compose exec conan conand mods collection 3051482503 --offline   # last validated cache
```

The preview lists every child with its status, the ordered ids, duplicates,
warnings and the exact `MOD_IDS` equivalent. The last validated resolution is
cached atomically in `/conanexiles/conand/collection-cache.json`; a cached
response is used for previews and diagnostics only and never authorises a new
active generation.

### Empty collections and unusable items

A collection that resolves to nothing is not permission to wipe your mods. The
activation is refused and the daemon blocks launch if the collection cannot be
resolved or applied. The same applies to a lockfile with no items. To run
vanilla deliberately, set `MOD_IDS: ""`.

An item that becomes unavailable (private, removed, nested or for another app)
fails the activation and keeps the previous generation; remove the id from the
selection. A requested item is only satisfied without a download by exact,
locally verified bytes.

A transient Steam failure never clears or replaces the active generation.
`MOD_ALLOW_EMPTY` and `MOD_SKIP_UNAVAILABLE` were retired: they could loosen
these rules and are now ignored with a warning (see
[retired settings](configuration.md#retired-settings)).

## What happens in managed mode

1. The ordered ids are fixed from `MOD_IDS` or the resolved collection.
2. SteamCMD downloads the items into a staging directory under
   `/conanexiles/conand/mods/staging`.
3. Every item must produce at least one `.pak`; nested directories are searched
   recursively and sorted, so items that ship several paks or put them in
   subdirectories work deterministically.
4. A per-item SHA-256 is computed, then a **generation** directory is
   materialised: `/conanexiles/conand/mods/gens/<id>/<workshop-id>/<file>.pak`
   with a `manifest.json` recording ids, paths, sizes and hashes.
5. Only after every item succeeded is `modlist.txt` replaced — atomically, in a
   single rename, pointing at the generation.
6. The previous generation is kept (the active and one previous verified
   generation are retained, plus any a lockfile references), so a bad stack can
   be reverted by pointing the modlist back at it.

Mod preparation failures preserve the previous `modlist.txt`. An unapplied
selection blocks launch. During maintenance, a failed refresh may relaunch the
same ordered manual selection after verifying the retained bytes and current
lockfile. A failed background check leaves the running game alone. Status
records the configured `requested_ids`, the retained `ids`, and the failure
reason. An unresolved collection has unknown requested IDs.

To explicitly recover the previous selection, restore its ordered IDs in
Compose and recreate the container. If the exact historical bytes are required,
use the retained generation and its matching lockfile. An unset managed
selection preserves the existing modlist, including local PAK entries.

## Change plans and updates

A new collection, a new timestamp or a successful download is a **candidate**,
not permission to replace the running generation. The runtime compares the
staged content with the active generation by SHA-256 and produces a deterministic
plan:

| Result | Meaning |
| --- | --- |
| `added` | id is not in the active generation |
| `removed` | id was active and is no longer selected |
| `changed` | id is active but its pak content hash differs |
| `reordered` | id is unchanged but its load-order position moved |
| `unchanged` | id and content are identical |
| `unavailable` | id could not be staged and policy allowed the rest to proceed |

The plan is logged and stored in `/conanexiles/conand/mods-state.json`. Metadata
timestamps are only a cheap hint; they are never proof that content is unchanged.

```bash
docker compose exec conan conand mods plan            # stage + compare, do not activate
docker compose exec conan conand mods plan --json
```

### Incremental sync: what costs a transfer

The runtime verifies local PAK bytes against their recorded SHA-256 before
reuse. It asks SteamCMD for items with no verified local candidate.

| Situation | Workshop content transfer |
| --- | --- |
| Server restart, unchanged selection and build | none |
| Recreated container, same volumes | none |
| One item added to a 49-item pack | that one item |
| One item removed | none |
| Load order changed | none |
| Removed item re-added after its generation is pruned | none |
| One pak corrupted on disk | that one item |
| Upstream content of one item changed, metadata noticed | that one item |
| `conand mods apply --force` | every selected item (explicit) |

The startup line states what was proven rather than what SteamCMD was asked:
`Workshop | 50 requested | 49 locally verified | 1 needs download`, then
`[WORKSHOP] 50/50 verified | 1 newly fetched | 49 reused locally | 0 failed |
generation <id> activated`. Every reused file is hash-verified. If a PAK is
missing or changed, an equivalent verified local copy repairs it. SteamCMD
fetches the item when no verified local source matches the expected version.

`SteamCMD`'s `validate` argument is only sent on an explicit refresh: it
re-checksums the whole item and re-fetches whatever does not match, which is the
expensive thing an operator asks for deliberately, never a side effect of a
start.

The durable store lives under
`/conanexiles/conand/mods/cache/content/440900`. Each item has a committed
record binding the Workshop app and ID to ordered relative PAK names, sizes and
SHA-256 digests, with local provenance. The existing index supplies metadata
hints for polling. Deleting or corrupting that index has no effect on the
durable item records. Normal reuse starts with the active version for an
active item and the durable current version for an inactive one. Recovery
uses another local source only if its ordered names, sizes and digests
match that identity. If an inactive item's record is missing or unreadable,
the last selected identity in the index or the newest surviving manifest
can identify the expected version. Missing metadata and missing PAKs can
still require SteamCMD. A successful local repair preserves existing
provenance and supplies no new upstream freshness evidence. Collection
resolution and forced checks still use Steam, and the configured lockfile
is checked before activation.

Generation retention (the active and one previous) controls only rollback
history. The cache has no
automatic age or size eviction. File placement uses a verified copy or a
verified Linux copy-on-write reflink when the filesystem supports it. The
cache and the game never share a writable inode. On filesystems without
reflinks, budget a separate cache copy plus retained generations and temporary
staging. Keep sufficient free space to copy the largest PAK and to complete
the new generation. Allocation failures stop activation with the old modlist
preserved. Unchanged warm starts hash the active PAKs and copy zero PAKs.

Use the read-only inventory before cleaning up. The prune command takes the
server volume's lifecycle lock and removes only superseded object versions
whose current replacement still verifies. It preserves current items,
including deselected ones, and preserves object versions referenced by the
active generation or a saved local mod lock. If the current record or its
PAKs fail verification, every object in that slot is kept for recovery.
Automatic pruning during activation also keeps rollback generations when a
durable replacement cannot be verified. After repair the rollback budget
applies again.

```bash
docker compose exec conan conand mods cache
docker compose stop conan
docker compose run --rm --no-deps conan mods cache --prune
```

Logical bytes sum the PAK lengths. Allocated bytes sum filesystem block counts
and can count shared reflink extents more than once.

### Polling

Workshop updates are checked **when the server starts or restarts**, never in
the background, and a mod update never restarts the server by itself.

* Every start counts: `docker restart` / `docker compose restart conan`,
  `docker compose up` (including a recreate), `conand maintenance request`, a
  scheduled restart, and a game-update restart.
* At each start (with `AUTO_UPDATE` true, the default), one request to Steam's
  public metadata compares each managed item's `time_updated` with the value
  recorded when its bytes were verified. Only items whose date moved are
  downloaded; everything else is reused from the verified cache. The date is a
  change *hint*, not proof: the content hashes still decide what activates.
  A collection's membership is resolved from Steam at every start as well.
* While the server runs, nothing is checked. Players keep playing on the
  verified mods until the next restart. To pick up a mod update now, restart
  the container: `docker compose restart conan`.
* If the updated item cannot be downloaded or verified, the server starts on the
  verified version it already has, logs a warning, and tries again next start.
* `AUTO_UPDATE: "false"` freezes the game and the managed mods together. A
  `MOD_LOCK_FILE` is never checked or updated: take a new lock to move it.
* `MOD_UPDATE_CHECK` and `MOD_CHECK_INTERVAL` were retired and are ignored with
  a warning.
* When Steam metadata is unavailable the answer is `freshness unknown`: the last
  verified bytes are preserved and nothing is downloaded. A missing endpoint is
  not evidence that the mods changed.
* To re-fetch regardless of hints, including a full SteamCMD re-validation:
  stop the server and run
  `docker compose run --rm --no-deps conan mods apply --force`.

An existing volume seeds the store from surviving verified generations before
the first managed activation. The recovery update repeats this scan once
on volumes marked migrated by older builds. That scan can read the retained
PAKs and repair the store, including when the selection is unchanged or
explicitly empty. Interrupted seeding is retryable and leaves rollback
sources in place. Already pruned bytes require another verified source.
Older runtimes can launch the existing generation layout after downgrade.
They ignore the durable cache and may re-download items pruned from rollback
history. Keep the cache directory so an upgrade can reuse it again.

The background check can prepare candidates while the game runs. Activation
happens after the game stops. Standalone `mods apply` requires the daemon to be
stopped and holds the volume lifecycle lock through the operation.

## Diagnostics

```bash
docker compose exec conan conand mods status
docker compose exec conan conand mods status --json
docker compose exec conan conand mods status --verify   # re-hash every active pak
docker compose exec conan conand mods status --online   # look up titles on Steam
```

`status` is read-only: it takes no Steam lock, changes no files and works while
the server is running. It reports:

* mode and source (`manual`, `collection`, `preserved`);
* active generation, its directory and the load order;
* per mod: order, id, name when known, file count, disk size, verification state
  (`recorded`, `verified`, `missing`, `mismatch`, `not-materialised`), known
  wrong app and unavailable flags;
* the result of the last managed operation, including the error summary.

`--json` is stable enough to feed a monitor. Secrets never appear.

## Manual modlists

Leave both `MOD_IDS` and `MOD_COLLECTION_ID` out and manage the file yourself:

```bash
docker compose exec conan bash
vi /conanexiles/ConanSandbox/Mods/modlist.txt   # Z:/path/to/mod.pak per line
exit
docker compose restart conan
```

Paths may be absolute inside the container (`Z:/conanexiles/...`), which is what
SteamCMD-installed mods look like, or point at paks you copied into
`ConanSandbox/Mods`. If you want the runtime to handle download and ordering,
use managed mode; inside managed mode the modlist is generated and manual edits
to it are overwritten on the next activation. Combining both is not supported:
pick one.

## Compatibility

SteamCMD can tell you that a file downloaded. It cannot tell you that a mod is
compatible with the Legacy branch, or with the other mods in your list. The
public metadata cannot distinguish Legacy from Enhanced either; both use app
440900. The runtime checks what is checkable (item exists, app id, produced a
`.pak`, hashes stable, list ordered) and reports the rest honestly: a mod that
crashes the server shows up as a crash loop with the game log, not as a
compatibility verdict.

### Test a modded client before you commit

1. Take a backup: `conand backup --reason before-mods`.
2. Clone the world for the test:
   ```bash
   docker compose stop
   docker compose run --rm conan conand backups list
   # copy the newest archive to a scratch instance with its own volumes and ports
   ```
3. Start the scratch instance with `MOD_COLLECTION_ID` (or the new `MOD_IDS`) and
   alternate ports, for example `GAME_PORT=7877`, `PINGER_PORT=7878`,
   `QUERY_PORT=27715`.
4. Join with a Legacy client that has subscribed to the same mods. A client
   without the mods will usually be rejected or see missing content; that is the
   test, not a server bug.
5. Only after a clean join and a character load, move the change to the real
   world: stop it, update its environment, start it again.

Removing a mod from `modlist.txt` does not remove its data from the world
database. Conan leaves orphaned state behind and that can produce odd behaviour.
If you are removing a significant mod, take a backup first and expect to test the
world afterwards. This is a property of the game, not of the container.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `collection ... could not be resolved` | private, deleted, or not a collection id | make it public, or use `MOD_IDS` |
| `has N unusable entries` | private/removed/nested/wrong-app item | remove it from the collection |
| `resolves to no usable mods` | empty collection | fix the collection, or set `MOD_IDS: ""` to run vanilla deliberately |
| `MOD_IDS and MOD_COLLECTION_ID are mutually exclusive` | both set | keep one source of truth |
| `Workshop item N produced no .pak file` | private, removed, or not a mod; anonymous SteamCMD cannot fetch it | remove the id, or place the pak manually in preserve mode |
| `mod preparation failed; previous modlist preserved` | configured set could not be applied | check requested and retained IDs, restore the previous ordered selection or resolve the failure, then recreate |
| Mods not loading | no source set and `modlist.txt` empty | check `conand mods status`, or fix the manual list |
| Load order wrong | order comes from `MOD_IDS` or the collection's `sortorder` | reorder the ids, or resolve and pin `MOD_IDS` |
| Server crash-loops after adding a mod | incompatible or corrupt mod | remove the id, restart; the previous generation is still on disk |

More: [automation.md](automation.md) for maintenance, [troubleshooting.md](troubleshooting.md)
for runtime states.
