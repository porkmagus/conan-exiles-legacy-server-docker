# Configuration reference

Everything is configured with environment variables. `ADMIN_PASSWORD` is the
only one you must set; everything else has a working default.

**The list of settings is [docker-compose.yml](../docker-compose.yml).** Every
supported variable appears there once, active or commented, with its default,
accepted values or range, units, what empty or unset means, and what it needs
or conflicts with. `tools/check_compose_settings.py` keeps that file in step
with the code: it fails CI when a supported setting is missing, a retired one
returns, a stated default or range differs from what the runtime does, or an
entry has no annotation. This page explains the rules that apply to all of them.

The runtime validates the whole environment at startup and refuses to start on a
bad value, listing every problem at once. It never guesses, and it never writes a
value you did not ask for.

## Where the settings go

Use [docker-compose.yml](../docker-compose.yml) on the command line or in Arcane.
For the Portainer web editor use [the named-volume stack](../deploy/portainer/stack.yml),
which keeps the same names and semantics. Both work without an `.env` file.

Only the password, server identity, ports, file ownership and the stop budget
are active. Every other setting is a commented line showing its default; delete
the leading `# ` and edit the value to use it.

For entries written as `${NAME:-default}`, Compose reads the shell first and then
the project `.env` file for interpolation. A literal in `environment` takes
priority over both. An unset or empty interpolation value selects the fallback.

### Writing a literal password

Replace the whole `"${ADMIN_PASSWORD:?…}"` value with a single-quoted literal:

```yaml
      ADMIN_PASSWORD: 'REPLACE-with-your-own-$$-password'
```

Compose interpolates `$` even in literals, so write `$$` for each `$` (the
example above reaches the container as `REPLACE-with-your-own-$-password`). Single
quotes keep backslashes and `#` literal. The same applies to `SERVER_PASSWORD`,
`RCON_PASSWORD` and a Discord webhook URL. Never commit a file that contains a
real password.

### Keeping an existing `.env`

The service has an optional `env_file`:

```yaml
    env_file:
      - path: .env
        required: false
```

When a project `.env` exists, every variable in it reaches the container, as it
did for the 1.1 Compose file. When it does not exist, nothing is required. A
value written under `environment:` wins over the same name in `.env`, so an
existing deployment keeps its settings whether they were interpolated into an
active line or only present in `.env`. Commenting a line in the Compose file
does not unset a value that `.env` still provides: remove it from `.env` too.

## Two rules that explain the rest

1. **Presence matters.** A variable that is *absent* (commented out in `.env` or
   in the Compose file) means "leave the existing setting alone". A variable
   that is *present and empty* means "set it to empty". The difference matters
   most for `MOD_IDS`.
2. **The INI files belong to the operator.** Only the specific key a variable
   maps to is rewritten. Comments, ordering, unknown sections and keys this project
   knows nothing about survive byte for byte.

Precedence, highest first:

1. `CONANEXILES_<File>_<Section>_<Key>` (the upstream-compatible escape hatch)
2. A convenience variable (`SERVER_NAME`, `PVP_ENABLED`, …)
3. The value already in the INI file
4. The server's own defaults, applied by the game on first load

A fresh install additionally gets a minimal `ServerSettings.ini` with
`AdminPassword` and `PVPEnabled` only. The game fills in every other key with
its own defaults, so this project cannot pin you to a stale snapshot of somebody
else's gameplay values.

## Value syntax

* Booleans accept `true/false`, `1/0`, `yes/no`, `on/off` in any case. Anything
  else is a configuration error.
* `SERVER_PASSWORD` and `RCON_PASSWORD` are taken verbatim (no trimming).
  `ADMIN_PASSWORD` must differ from both, and is never written to a log.
* Durations are whole seconds unless the Compose annotation says otherwise.
* Secrets have `_FILE` alternatives (`RCON_PASSWORD_FILE`,
  `DISCORD_WEBHOOK_URL_FILE`, `BACKUP_ENCRYPTION_RECIPIENT_FILE`,
  `BACKUP_REMOTE_*_KEY_FILE`). Setting both forms is a configuration error.
  Mount the files read-only and make them readable by `PUID`/`PGID`.
* Offsite storage credentials come from the `BACKUP_REMOTE_*_FILE` inputs, or
  from the standard AWS variables (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`,
  `AWS_SESSION_TOKEN`, or `AWS_SHARED_CREDENTIALS_FILE` with `AWS_PROFILE`),
  never both. Other AWS SDK variables are not part of this project's contract.

## Retired settings

These are no longer read. A container that still sets one starts normally and
logs `NAME is retired and ignored: …` with the replacement. Delete them from the
Compose file and `.env` when you see the warning.

| Setting | What happens now | If you relied on the old value |
| --- | --- | --- |
| `MOD_SKIP_UNAVAILABLE` | An item that cannot be downloaded stops the change and keeps the active mods. Items with exact, locally verified bytes are never re-downloaded. | Remove the unavailable id from `MOD_IDS` or the collection. |
| `MOD_ALLOW_EMPTY` | A collection or lockfile that resolves to no items stops the change. | Set `MOD_IDS: ""` to run vanilla deliberately. |
| `MOD_UPDATE_CHECK` | Managed `MOD_IDS` and `MOD_COLLECTION_ID` items are checked for updates whenever the server starts or restarts (with `AUTO_UPDATE` true, the default). Nothing polls in the background, and a mod update never restarts the server by itself. | Restart the container (`docker compose restart conan`) to pick up a mod update. To keep mods frozen, pin them with `MOD_LOCK_FILE` (`conand mods lock`), or set `AUTO_UPDATE: "false"` to freeze game and mods together. |
| `MOD_CHECK_INTERVAL` | There is no background mod check any more. | Restarts, scheduled with `RESTART_SCHEDULE` if you like, are when mods update. |
| `MOD_KEEP_GENERATIONS` | The active and one previous verified generation are kept; generations referenced by a lockfile stay protected. A value above 2 (up to the old maximum of 10) is still honoured, with a deprecation warning, so the upgrade prunes no history. | Take a lock (`conand mods lock`) of any generation you want to keep, then remove the setting. |

`CONANEXILES_MODS` (for `MOD_IDS`) and `CRAFTING_COST_MULTIPLIER` (for
`CRAFTING_MULTIPLIER`) are still accepted as aliases for old deployments but are
not listed in the Compose file; use the canonical names.

### Ports

`GAME_PORT` and `QUERY_PORT` are passed on the command line **and** written to
the INI files, so the INI and the process agree. If `GAME_PORT` is not set and an
existing `Engine.ini` already contains a different `Port`, the runtime keeps the
existing value and warns — it does not silently move a running world to another
port. Publish the ports you actually use.

The server reserves `GAME_PORT + 1` (UDP) for the server-list pinger and this
cannot be changed by configuration; publish it too.

## Crash recovery

The runtime relaunches a crashed game process with a capped exponential backoff
(15 s doubling to 5 minutes). A burst of crashes trips a **brake** that stops the
relaunches, which is what keeps a broken mod or a bad build from melting the box
at 2 a.m.

| Variable | Default | Accepted | Effect |
| --- | --- | --- | --- |
| `CRASH_BRAKE_ENABLED` | `true` | boolean | `false` clears any persisted lockout at boot and keeps retrying with bounded backoff |
| `CRASH_BRAKE_MAX_CRASHES` | `5` | 1–1000 | Crashes inside the window that engage the brake |
| `CRASH_BRAKE_WINDOW_SECONDS` | `1800` | 60–604800 | The counting window |

The brake decision is persisted (`/conanexiles/conand/crash-state.json`) so an
external auto-healer restarting the container does not silently reset it. While
it is engaged the container **stays up** with no game process: `conand status`,
`doctor`, `diagnostics` and the container log all keep working, and the
supervisor keeps listening for the one recovery command.

```bash
docker exec -it <container> conand crash-brake reset
```

That single command:

* queues one authenticated-by-file-permissions request in the volume
  (`/conanexiles/conand/maintenance-request.json`, mode `0600`);
* the live supervisor acknowledges it, clears the **in-memory** lockout, clears
  the persisted one and launches the verified game **once**;
* the command prints the supervisor's own outcome — `accepted: the game is
  starting`, `brake cleared; the game was already running and was not
  restarted`, or `not resumed: …` with the reason — and exits non-zero if the
  request was queued but never acknowledged.

Variants, all documented in `conand crash-brake reset --help`:

| Command | Use |
| --- | --- |
| `conand crash-brake reset` | The normal path. Live supervisor when there is one, persisted reset when there is not. |
| `conand crash-brake reset --resume` | The same thing, said out loud; useful in scripts that want the intent recorded. |
| `conand crash-brake reset --offline` | Never send a request. Use when the container is stopped, or when you want the next start to read a cleared state. |
| `conand crash-brake reset --timeout 30` | Wait longer for the acknowledgment on a slow host. |

`conand crash-brake status` reports the policy in force, the crash count, the
lock time, whether a supervisor is running, and the exact recovery command.

Notes that matter:

* **Resetting does not repair anything.** It clears the lockout and the backoff;
  it never touches the world, the active mod generation, the install or the
  backups. If the crash was a bad mod or a bad build, fix that first.
* **Turning the brake off is a policy, not a bypass.** With
  `CRASH_BRAKE_ENABLED=false` a previously persisted lockout is ignored, crash
  evidence is still recorded, and retries continue with the same bounded
  backoff. A configuration, branch, integrity or permission failure still stops
  the runtime — the brake never authorised an unsafe launch, and disabling it
  does not either.
* **A healthy server is never bounced.** `reset` on a running server clears the
  (already clear) brake and leaves the process alone.
* **Crash evidence is kept.** Each crash writes a bounded report under
  `/conanexiles/conand/crash-reports/` (exit code and signal, startup phase,
  uptime, build, mod generation, A2S freshness, cgroup memory counters when
  readable, the last 40 game-log lines). Ten reports are retained; neither a
  reset nor disabling the brake deletes them.
* **Docker restart still works** as a fallback after a reset, for example when
  you changed environment variables that only a new container picks up. It is a
  fallback, not the recovery workflow.
* Deleting `/conanexiles/conand/crash-state.json` is never the recommended
  path: it also throws away the record of what happened.

## INI mapping

Each convenience variable writes exactly one key. Sources: Funcom's
[dedicated server documentation](https://conanexiles.com/dedicated-servers) for
ports and file locations, the community
[server settings reference](https://conanexiles.fandom.com/wiki/Server_Configuration)
for `ServerSettings.ini` keys, and the working upstream image for the
`[OnlineSubsystemSteam]` placement used by this Legacy build. Every mapping below is covered by unit tests, and the ones marked *live* were
re-confirmed against a real Legacy server during acceptance (G3).

| Variable | File | Section | Key | Type |
| --- | --- | --- | --- | --- |
| `SERVER_NAME` | `Engine.ini` | `OnlineSubsystemSteam` | `ServerName` | string (**live**: echoed by A2S) |
| `SERVER_PASSWORD` | `Engine.ini` | `OnlineSubsystemSteam` | `ServerPassword` | string |
| `SERVER_REGION` | `ServerSettings.ini` | `ServerSettings` | `serverRegion` | integer 0–5 |
| `ADMIN_PASSWORD` | `ServerSettings.ini` | `ServerSettings` | `AdminPassword` | string |
| `PVP_ENABLED` | `ServerSettings.ini` | `ServerSettings` | `PVPEnabled` | `True`/`False` |
| `DROP_ON_DEATH` | `ServerSettings.ini` | `ServerSettings` | `DropEquipmentOnDeath` | `True`/`False` |
| `XP_MULTIPLIER` | `ServerSettings.ini` | `ServerSettings` | `PlayerXPRateMultiplier` | `%.6f` |
| `HARVEST_MULTIPLIER` | `ServerSettings.ini` | `ServerSettings` | `HarvestAmountMultiplier` | `%.6f` |
| `CRAFTING_MULTIPLIER` | `ServerSettings.ini` | `ServerSettings` | `CraftingCostMultiplier` | `%.6f` |
| `MAX_PLAYERS` | `Engine.ini` + launch switch | `/Script/Engine.GameSession` | `MaxPlayers` / `-MaxPlayers=` | integer (**live**: the switch is authoritative) |
| `GAME_PORT` | `Engine.ini` | `URL` | `Port` | integer |
| `PINGER_PORT` | *(none)* | — | — | deployment-only; the game always binds `GAME_PORT+1` |
| `QUERY_PORT` | `Engine.ini` | `OnlineSubsystemSteam` | `ServerQueryPort` | integer (**live**: SourceServerQueries bound the port) |
| `RCON_ENABLED` | `Game.ini` | `RconPlugin` | `RconEnabled` | `1`/`0` |
| `RCON_PASSWORD` | `Game.ini` | `RconPlugin` | `RconPassword` | string |
| `RCON_PORT` | `Game.ini` | `RconPlugin` | `RconPort` | integer |

Deliberately **not** mapped, because the correct key or semantic could not be
verified: nudity level, purge pacing, decay rates, building damage windows,
`ServerCommunity`, avatar toggles, `MaxNudity`, and the rest of the ~200
`ServerSettings.ini` keys. Use the advanced override below for those.

`DROP_ON_DEATH` covers equipped equipment only. Conan has separate keys for the
shortcut bar and the backpack; set them explicitly if you want them changed.

`CRAFTING_MULTIPLIER` is a **cost** multiplier, matching the engine key. It is
not a speed multiplier; `ItemConvertionMultiplier` (note the engine's spelling)
is the crafting-time key and is not mapped.

## Advanced overrides (upstream compatible)

Any key in a known INI file can be set with:

```
CONANEXILES_<File>_<Section>_<Key>=<value>
```

Examples:

```dotenv
CONANEXILES_ServerSettings_ServerSettings_MaxNudity=2
CONANEXILES_ServerSettings_ServerSettings_ClanMaxSize=12
CONANEXILES_Engine_/Script/Engine.GameSession_MaxPlayers=30
CONANEXILES_Game_RconPlugin_RconMaxKarma=60
CONANEXILES_Engine_Core.Log_LogStreaming=Warning
```

Rules:

- `<File>` must be one of the INI names this image manages (`Engine`, `Game`,
  `ServerSettings`, `GameUserSettings`, `Scalability`, `Input`, `DeviceProfiles`,
  `Hardware`, `GameplayTags`, `GraniteCooked`, `GraniteCookedMod`,
  `CharacterLOD`, `Compat`, `EditorPerProjectUserSettings`, `Lightmass`).
  Anything else is ignored with a warning instead of creating an INI the game
  will never read.
- Sections cannot contain an underscore (the file/section separator), keys can.
- Values are written verbatim; newlines are rejected.
- These win over convenience variables.
- They cannot contradict `ADMIN_PASSWORD` or `RCON_PASSWORD`. Setting
  `…_AdminPassword` to a different value is a configuration error, not a silent
  override.
- They are **not** interpreted as shell code, ever.

## Mod sources

Exactly one source of truth may be set:

| `MOD_IDS` | `MOD_COLLECTION_ID` | Result |
| --- | --- | --- |
| unset | unset | preserve the existing `modlist.txt` (manual mode) |
| set, including empty | unset | exact v1.0 behaviour: managed list; empty means managed-empty |
| unset | set and non-empty | resolve the collection on every start |
| unset | present but empty | treated as unset, with a warning; nothing is removed |
| set, including empty | set and non-empty | configuration error |

`CONANEXILES_MODS` is still accepted as the legacy alias for `MOD_IDS` when
`MOD_IDS` itself is unset. When both are present, `MOD_IDS` wins and a warning
is logged.

A collection is resolved through the official Steam Web API
(`ISteamRemoteStorage/GetCollectionDetails` + `GetPublishedFileDetails`). No
Steam account or API key is required for public items. Order is the author's
`sortorder`, with API order as a stable tie-break; it is never sorted by id,
title or popularity. Nested collections are rejected rather than flattened.

An item that is private, removed, belongs to another app, or is a nested
collection is unusable. The whole activation then fails and the previous
modlist is preserved on disk; an unapplied requested set blocks launch. An empty
collection or lockfile is refused the same way. Only an explicit `MOD_IDS: ""`
clears the active list, without contacting Steam, while retaining verified
Workshop content for a later re-add.

Locally verified bytes are reused without a download: the hashes prove the files
are the ones that were verified, not that they are the newest upstream version.
With `AUTO_UPDATE` on, Steam's public metadata is checked at every start or
restart and only changed items are fetched. With the server stopped,
`conand mods apply --force` re-fetches and SteamCMD-validates every selected
item deliberately; `conand mods cache` reports the durable cache and its damaged
or superseded entries. See [mods.md](mods.md#polling).

`conand mods collection <id>` previews a collection without touching the live
world; `--json` is machine-readable and `--offline` uses the last validated
cache. See [mods.md](mods.md).

## Maintenance scheduling

`RESTART_SCHEDULE` uses the configured IANA `TZ`. `04:30` means 04:30 local
time, not 04:30 UTC and not "four hours from now".

* A nonexistent local time (spring forward) is skipped for that day.
* An ambiguous local time (fall back) runs at the first occurrence, once.
* A slot that passed while the container was not running is recorded as missed
  and is **not** replayed; a restart never triggers an immediate catch-up.
* Scheduled restarts reuse the installed build and mod generations. They only
  run SteamCMD when a game-update reason was merged into the same plan.

`MAINTENANCE_PLAYER_POLICY`:

| Value | Behaviour |
| --- | --- |
| `immediate` | restart at the due time even with players online (the v1.0 update behaviour) |
| `empty` | wait for an empty server up to `MAINTENANCE_MAX_DEFER_SECONDS`; then requeue once, and skip unless `MAINTENANCE_FORCE_AFTER_DEFER=true` |
| `defer` | postpone to the next scheduled slot when players are online; never force a restart |

An unknown or stale player count is treated as **unknown**, never as zero.

`conand status` and `conand maintenance status` expose the plan, its reasons,
the next slot and the last result. `conand maintenance request` asks the running
daemon for one immediate restart and `conand maintenance cancel` cancels a
countdown; both use a service-user-owned request file under
`/conanexiles/conand/`, never a network endpoint. See
[automation.md](automation.md).

## Discord notifications

Notifications are off unless `DISCORD_WEBHOOK_URL` or
`DISCORD_WEBHOOK_URL_FILE` is set. Only official Discord hosts are accepted
(`discord.com`, `discordapp.com`, `canary.discord.com`, `ptb.discord.com`),
HTTPS only, no redirects, no query string. The URL is a credential: it is never
logged and `conand status` shows only the destination host.

`DISCORD_EVENTS` filters categories: `ready`, `maintenance`, `countdown`,
`update`, `mods`, `backup`, `restore`, `crash`, `stopped`, or `all`. Events are
queued and bounded; a full queue drops events instead of blocking a restart, a
backup or a shutdown. `conand notify test --yes` sends exactly one manual test
message. See [notifications.md](notifications.md).

## Validation examples

```text
$ conand config
configuration error: invalid configuration:
  - MAX_PLAYERS must be between 1 and 200, got 0
  - QUERY_PORT must not be GAME_PORT+1: that UDP port is the server-list pinger
hint: see docs/configuration.md for the supported variables
```

The container exits with code 78 (`EX_CONFIG`) so an orchestrator can tell a
configuration problem from a crash.

## What is never logged

Values are logged only for keys the runtime considers non-secret. Anything whose
name contains `password`, `secret`, `token` or `key` is printed as `***`. RCON
passwords are not passed on a command line (they would show in `ps` and in
`docker inspect`); the CLI reads them from the environment.

`RCON_PASSWORD_FILE` can point to a small UTF-8 secret file readable by the service UID. Leave `RCON_PASSWORD` empty when using it.

The root Compose file uses `STOP_GRACE_SECONDS` (180 by default) for both
the container stop grace and the supervisor budget. Set the same value in any
custom stack if you change its stop grace. The runtime reserves time for
escalation and bounds its wait for the shutdown backup. Use scheduled backups
for recovery when a short stop budget expires.
