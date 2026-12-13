# Release notes template

Copy this into the GitHub release. Fill every field; delete nothing that is
unverified, mark it instead.

```markdown
## vX.Y.Z — YYYY-MM-DD

**Image**

```
ghcr.io/porkmagus/conan-exiles-legacy-server-docker:X.Y.Z
ghcr.io/porkmagus/conan-exiles-legacy-server-docker@sha256:<digest>
```

Record whether `latest` points at the same digest. The stable image's OCI version label is `X.Y.Z`. Optional candidate builds have distinct labels and may have different digests.

**Highlights**

- …

**Verified**

| Gate | Result |
| --- | --- |
| CI (static, unit, image, integration, compose) | green — run <link> |
| G1 fresh Legacy download | pass, build `<steam build id>` |
| G2 Legacy client connect / play / reconnect | pass / not run (reason) |
| G3 live configuration mapping | pass |
| G4 public server-browser listing | pass / not run (reason) |
| G5 Workshop stack + modded client | pass / partial (what is missing) |
| G6 update and restart | pass |
| G7 crash / crash-loop brake | pass |
| G8 save survives restart | pass |
| G9 backup / restore | pass |

**Upgrade**

```bash
docker compose pull
docker compose up -d
```

Your world, INIs, modlist and backups are untouched by an image upgrade. Nothing
in this release changes the volume layout.

**Known limitations**

- Legacy (UE4) only; Enhanced clients cannot join.
- Public server-browser listing depends on your own port forwarding.
- …

**Licence and credit**

MIT. Original image and configuration mechanism by Paul Steinlechner
(alinmear/docker-conanexiles). Unofficial community project, not affiliated with
Funcom.
```
