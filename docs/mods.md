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

A collection that resolves to nothing is not permission to wipe your mods:

* `MOD_ALLOW_EMPTY=false` (default) refuses the activation. With an existing
  generation the server keeps running on it; on a fresh install the runtime
  fails closed with an actionable error.
* `MOD_ALLOW_EMPTY=true` is the explicit opt-in to activate an empty managed set.

An item that becomes unavailable is handled the same way:

* `MOD_SKIP_UNAVAILABLE=false` (default) fails the activation and keeps the
  previous generation.
* `MOD_SKIP_UNAVAILABLE=true` activates the remaining items and reports exactly
  which ids were skipped.

A transient Steam failure never clears or replaces the active generation.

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
6. The previous generation is kept (see `MOD_KEEP_GENERATIONS`), so a bad stack
   can be reverted by pointing the modlist back at it.

A failure at any step leaves the previous `modlist.txt` and the previous
generation untouched. If there is no previous modlist (a fresh install), the
runtime refuses to start rather than run a server the operator did not ask for.

Nothing outside the generation and `modlist.txt` is ever deleted. Locally placed
paks in `ConanSandbox/Mods` are never touched.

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

Every start records the exact identity of each item's paks (path, size, SHA-256)
against the generation that holds them. A sync therefore resolves the requested
selection against **verified local bytes first** and asks SteamCMD only for the
difference:

| Situation | Workshop content transfer |
| --- | --- |
| Server restart, unchanged selection and build | none |
| Recreated container, same volumes | none |
| One item added to a 49-item pack | that one item |
| One item removed | none |
| Load order changed | none |
| Removed item re-added while its generation is retained | none |
| One pak corrupted on disk | that one item |
| Upstream content of one item changed, metadata noticed | that one item |
| `conand mods apply --force` | every selected item (explicit) |

The startup line states what was proven rather than what SteamCMD was asked:
`Workshop | 50 requested | 49 locally verified | 1 needs download`, then
`[WORKSHOP] 50/50 verified | 1 newly fetched | 49 reused locally | 0 failed |
generation <id> activated`. Every file is hash-verified before it is reused, so
a same-size edit, a symlink or a half-written pak is downloaded again instead of
being trusted.

`SteamCMD`'s `validate` argument is only sent on an explicit refresh: it
re-checksums the whole item and re-fetches whatever does not match, which is the
expensive thing an operator asks for deliberately, never a side effect of a
start.

The reuse index lives at `/conanexiles/conand/mods/cache/index.json`. It holds
**no pak bytes** — only the identity of the retained generations — so it costs no
extra volume and never becomes a second copy of the Workshop content. It is
bounded by `MOD_KEEP_GENERATIONS`: a generation the index points at is protected
from pruning, and the index never pins more generations than that setting
already allows. A corrupt or missing index costs one download, never a wrong
activation.

### Polling

* `MOD_UPDATE_CHECK=false` (default): mods are prepared on start or when a game
  update restarts the server. Local reuse is always allowed, so this costs no
  bandwidth when nothing changed.
* `MOD_UPDATE_CHECK=true`: every update tick asks Steam's public metadata for
  each item's `time_updated` and compares it with the record from the last check.
  Only items whose hint moved are fetched; everything else keeps its verified
  local bytes. This is a change *hint*, not proof: the content hashes still
  decide what activates.
* `MOD_CHECK_INTERVAL=1800` (optional): the same check on an independent cadence,
  for collections as well as manual lists.
* When Steam metadata is unavailable the answer is `freshness unknown`: the last
  verified bytes are preserved and nothing is downloaded. A missing endpoint is
  not evidence that the mods changed.
* To re-fetch regardless of hints, including a full SteamCMD re-validation:
  `docker compose exec conan conand mods apply --force`.

An existing volume that predates the reuse index is bootstrapped from the
generations it already has on disk, so the upgrade costs no full-pack download.

A change is activated only through the single lifecycle owner: the server stops,
the generation is staged and hashed, and the daemon restarts once. No SteamCMD
download runs concurrently with a live game.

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
| `has N unusable entries` | private/removed/nested/wrong-app item | remove it from the collection, or set `MOD_SKIP_UNAVAILABLE=true` deliberately |
| `resolves to no usable mods` | empty collection | fix the collection, or set `MOD_ALLOW_EMPTY=true` deliberately |
| `MOD_IDS and MOD_COLLECTION_ID are mutually exclusive` | both set | keep one source of truth |
| `Workshop item N produced no .pak file` | private, removed, or not a mod; anonymous SteamCMD cannot fetch it | remove the id, or place the pak manually in preserve mode |
| `mod preparation failed; keeping the previous modlist` | Steam unreachable or download error | server keeps running on the old set; check network, then `conand mods plan` |
| Mods not loading | no source set and `modlist.txt` empty | check `conand mods status`, or fix the manual list |
| Load order wrong | order comes from `MOD_IDS` or the collection's `sortorder` | reorder the ids, or resolve and pin `MOD_IDS` |
| Server crash-loops after adding a mod | incompatible or corrupt mod | remove the id, restart; the previous generation is still on disk |

More: [automation.md](automation.md) for maintenance, [troubleshooting.md](troubleshooting.md)
for runtime states.
