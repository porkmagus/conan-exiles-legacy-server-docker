"""Configuration, shutdown, backups, file ownership and migration."""
import hashlib
import io
import json
import os
import sqlite3
import tarfile
import time

from harness import GAME, IMAGE, ServerTest, docker

A, B = 1823412793, 880454836


class Configuration(ServerTest):
    ENGINE = (
        "; my notes\r\n[Core.System]\r\nPaths=../../../Engine/Content\r\nPaths=%GAMEDIR%Content\r\n\r\n"
        "[OnlineSubsystemSteam]\r\nServerName=Old\r\nServerPassword=secret\r\nCustom=1\r\n\r\n"
        "[/Script/Engine.Player]\r\n+Servers=a\r\n+Servers=b\r\n-Servers=c\r\nMaxPlayers=3\r\n"
    )

    def test_only_requested_keys_change(self):
        self.config.mkdir(parents=True)
        (self.config / "Engine.ini").write_bytes(self.ENGINE.encode())
        (self.config / "Game.ini").write_bytes(b"[RconPlugin]\nRconEnabled=0\n[Mine]\n+Keep=1\n+Keep=1")
        settings = b"[ServerSettings]\nPVPEnabled=True\nAdminPassword=mine\nplayerxpratemultiplier = 2\nOdd Line\n"
        (self.config / "ServerSettings.ini").write_bytes(settings)
        self.up(MODS="", SERVER_NAME="A = [B] \\ $HOME %s", XP_MULTIPLIER="1.5")
        self.assertEqual((self.config / "Engine.ini").read_bytes().decode(), self.ENGINE
                         .replace("ServerName=Old", "ServerName=A = [B] \\ $HOME %s")
                         .replace("Custom=1\r\n", "Custom=1\r\nServerQueryPort=27015\r\n")
                         + "\r\n[URL]\r\nPort=7777\r\n\r\n[/Script/Engine.GameSession]\r\nMaxPlayers=20\r\n")
        self.assertEqual((self.config / "Game.ini").read_bytes(), b"[RconPlugin]\nRconEnabled=0\n[Mine]\n+Keep=1\n+Keep=1")
        self.assertEqual((self.config / "ServerSettings.ini").read_bytes(), settings.replace(b"= 2", b"=1.5").replace(b"r =1", b"r =1"))
        before = {path: path.stat().st_mtime_ns for path in self.config.iterdir()}
        # An edit made by hand survives, and nothing is rewritten without need.
        hand = (self.config / "ServerSettings.ini").read_text() + "ClanMaxSize=12\n"
        (self.config / "ServerSettings.ini").write_text(hand)
        self.up(MODS="", SERVER_NAME="A = [B] \\ $HOME %s", XP_MULTIPLIER="1.5")
        self.assertEqual((self.config / "ServerSettings.ini").read_text(), hand)
        self.assertEqual((self.config / "Engine.ini").stat().st_mtime_ns, before[self.config / "Engine.ini"])

    def test_passwords_unset_and_empty(self):
        self.up(MODS="", SERVER_PASSWORD="join me", ADMIN_PASSWORD="first one")
        self.up(MODS="", ADMIN_PASSWORD="")
        self.assertIn("ServerPassword=join me\n", (self.config / "Engine.ini").read_text())
        self.assertIn("AdminPassword=first one\n", (self.config / "ServerSettings.ini").read_text())
        self.up(MODS="", SERVER_PASSWORD="")
        self.assertIn("ServerPassword=\n", (self.config / "Engine.ini").read_text())

    def test_utf16_file_and_accented_name(self):
        self.config.mkdir(parents=True)
        (self.config / "ServerSettings.ini").write_bytes(b"\xff\xfe" + "[ServerSettings]\r\nServerMessageOfTheDay=H\u00e9\r\n".encode("utf-16-le"))
        self.up(MODS="", SERVER_NAME="Cimmérien", ADMIN_PASSWORD="pass word", MAX_PLAYERS="9")
        self.assertIn("Cimmérien", self.logs())
        text = (self.config / "ServerSettings.ini").read_bytes()
        self.assertEqual(text[2:].decode("utf-16-le"), "[ServerSettings]\r\nServerMessageOfTheDay=H\u00e9\r\nAdminPassword=pass word\r\n")

    def test_rcon(self):
        self.refused("needs a RCON_PASSWORD", MODS="", RCON_ENABLED="true")
        self.up(MODS="", RCON_ENABLED="true", RCON_PASSWORD="remote-pw")
        self.assertEqual((self.config / "Game.ini").read_text(), "[RconPlugin]\nRconEnabled=1\nRconPassword=remote-pw\nRconPort=25575\n")
        self.assertNotIn("remote-pw", self.logs())

    def test_bad_values_are_explained(self):
        for message, env in (
            ("MAX_PLAYERS must be a whole number from 1 to 200, got '999'", {"MAX_PLAYERS": "999"}),
            ("GAME_PORT must be", {"GAME_PORT": "$(id)"}),
            ("QUERY_PORT must differ", {"QUERY_PORT": "7778"}),
            ("PVP_ENABLED must be true or false", {"PVP_ENABLED": "maybe"}),
            ("XP_MULTIPLIER must be a number", {"XP_MULTIPLIER": "fast"}),
            ("must not contain a line break", {"SERVER_NAME": "a\n[x]"}),
        ):
            with self.subTest(env):
                self.refused(message, MODS="", **env)


class Shutdown(ServerTest):
    def rows(self):
        with sqlite3.connect(self.game / "ConanSandbox/Saved/game.db") as world:
            self.assertEqual(world.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            return [row[0] for row in world.execute("SELECT what FROM events")]

    def test_normal_stop_saves_backs_up_and_leaves_nothing(self):
        self.up(MODS="", BACKUP_ENABLED="true")
        self.assertEqual(self.stop(), 0)
        self.assertIn("the world was saved and the server exited cleanly", self.logs())
        self.assertEqual(self.rows(), ["launched", "saved"])
        self.assertEqual(len(list(self.backups.glob("conan-legacy-*-shutdown.tar.gz"))), 1)
        docker("start", self.name)
        self.ready(2)
        self.assertEqual(self.rows()[-2:], ["saved", "launched"])

    def test_stop_without_docker_init(self):
        options = [option for option in self.options({"MODS": ""}) if option != "--init"]
        docker("run", "-d", "--name", self.name, *options, IMAGE)
        self.ready()
        self.assertEqual(self.stop(), 0)
        self.assertEqual(self.rows(), ["launched", "saved"])

    def test_ctrl_c(self):
        self.up(MODS="")
        docker("kill", "-s", "INT", self.name)
        docker("wait", self.name)
        self.assertEqual((self.state()["ExitCode"], self.rows()), (0, ["launched", "saved"]))

    def test_stop_during_download(self):
        self.publish_mod(A, 1)
        self.scene("slow_items", 100)
        self.create(MODS=str(A))
        self.wait_log("not installed")
        time.sleep(1)
        begin = time.monotonic()
        self.assertEqual(self.stop(), 0)
        self.assertLess(time.monotonic() - begin, 15)
        self.assertIn("Stopped before the game was launched", self.logs())
        self.assertEqual(self.launches(), [])

    def test_stuck_server_is_killed_in_time(self):
        self.scene("game", "stuck")
        self.up(MODS="", BACKUP_ENABLED="true")
        begin = time.monotonic()
        self.assertEqual(self.stop(), 1)
        self.assertLess(time.monotonic() - begin, 175)
        self.assertIn("could NOT be confirmed", self.logs())
        self.assertNotIn("the world was saved", self.logs())
        self.assertTrue(list(self.backups.glob("*-shutdown.tar.gz")))

    def test_crash_ends_the_container_and_docker_restarts_it(self):
        self.scene("game", "crash")
        self.create(MODS="")
        self.assertEqual(docker("wait", self.name).stdout.strip(), "3")
        self.assertIn("ended by itself (exit status 3)", self.logs())
        self.create(["--restart", "unless-stopped"], MODS="")
        self.wait_log("ended by itself", 2)
        self.scene("game")
        self.ready()
        self.assertGreaterEqual(json.loads(docker("inspect", self.name).stdout)[0]["RestartCount"], 1)
        processes = docker("top", self.name, "-eo", "pid,args").stdout
        self.assertEqual((processes.count("Xvfb"), processes.count("ConanSandboxServer")), (1, 1), processes)

    def test_second_container_on_the_same_folder(self):
        self.up(MODS="")
        other = docker("run", "-d", *self.options({"MODS": ""}), IMAGE).stdout.strip()
        self.addCleanup(docker, "rm", "-f", "-v", other, check=False)
        time.sleep(4)
        self.assertIn("Another container is already running", docker("logs", other).stderr)
        self.assertEqual(len(self.launches()), 1)


class Backups(ServerTest):
    def rows(self):
        with sqlite3.connect(self.game / "ConanSandbox/Saved/game.db") as world:
            return [row[0] for row in world.execute("SELECT what FROM events")]

    def archive(self, reason):
        return sorted(self.backups.glob(f"conan-legacy-*-{reason}.tar.gz"))[-1]

    def forge(self, name, add, checksum=True):
        path = self.backups / name
        with tarfile.open(path, "w:gz") as tar:
            add(tar)
        if checksum:
            path.with_name(name + ".sha256").write_text(hashlib.sha256(path.read_bytes()).hexdigest() + f"  {name}\n")
        return name

    @staticmethod
    def member(tar, name, data=b"x", kind=tarfile.REGTYPE, link=""):
        info = tarfile.TarInfo(name)
        info.type, info.linkname, info.size = kind, link, len(data) if kind == tarfile.REGTYPE else 0
        tar.addfile(info, io.BytesIO(data))

    def test_live_backup_and_restore(self):
        self.publish_mod(A, 1)
        self.up(MODS=str(A), ADMIN_PASSWORD="adm in")
        # The row is still only in the write-ahead log of the running game.
        self.assertGreater((self.game / "ConanSandbox/Saved/game.db-wal").stat().st_size, 0)
        self.exec("conan", "backup")
        archive = self.archive("manual")
        self.assertEqual(archive.stat().st_uid, os.getuid(), "backup made through docker exec belongs to root")
        with tarfile.open(archive) as tar:
            self.assertLessEqual({"Saved/game.db", "Mods/modlist.txt", "Saved/Config/WindowsServer/ServerSettings.ini"}, set(tar.getnames()))
        result = self.exec("conan", "restore", archive.name, check=False)
        self.assertIn("The server is running", result.stderr)
        self.stop()
        with sqlite3.connect(self.game / "ConanSandbox/Saved/game.db") as world:
            world.execute("INSERT INTO events VALUES ('mistake')")
        (self.config / "ServerSettings.ini").write_text("[ServerSettings]\nBroken=1\n")
        docker("rm", "-f", "-v", self.name)
        self.assertIn(archive.name, self.command("backups").stdout)
        self.command("verify", archive.name)
        self.command("restore", archive.name)
        self.assertEqual(self.rows(), ["launched"])
        self.assertIn("AdminPassword=adm in", (self.config / "ServerSettings.ini").read_text())
        self.archive("pre-restore")
        self.assertFalse((self.game / ".restore-incomplete").exists())
        self.up(MODS=str(A))

    def test_retention_spares_manual_and_older_images_archives(self):
        old = self.backups / "conanexiles-20250101T000000Z-scheduled.tar.gz"
        old.write_bytes(b"old")
        self.up(MODS="", BACKUP_ENABLED="true", BACKUP_RETENTION="2")
        self.exec("conan", "backup")
        for restart in range(3):
            docker("restart", "-t", 60, self.name)
            self.ready(restart + 2)
        self.assertEqual(len(list(self.backups.glob("*-shutdown.tar.gz"))), 2)
        self.assertEqual(len(list(self.backups.glob("*-shutdown.tar.gz.sha256"))), 2)
        self.assertEqual(len(list(self.backups.glob("*-manual.tar.gz"))), 1)
        self.assertTrue(old.exists())
        self.assertEqual([path.name for path in self.backups.iterdir() if path.name.startswith(".")], [".lock"])

    def test_bad_archives_are_refused(self):
        self.up(MODS="")
        self.exec("conan", "backup")
        self.stop()
        good = self.archive("manual")
        before = self.rows()
        (self.backups / "cut.tar.gz").write_bytes(good.read_bytes()[:-50])
        (self.backups / "cut.tar.gz.sha256").write_text((self.backups / (good.name + ".sha256")).read_text())

        def database(tar, name="Saved/game.db"):
            self.member(tar, name, b"not a database")

        for message, name in (
            ("does not match", "cut.tar.gz"),
            ("no usable .sha256", self.forge("nosum.tar.gz", database, checksum=False)),
            ("unexpected files", self.forge("up.tar.gz", lambda tar: (database(tar), self.member(tar, "Saved/../../evil.db")))),
            ("unexpected files", self.forge("abs.tar.gz", lambda tar: (database(tar), self.member(tar, "/etc/evil")))),
            ("links or special", self.forge("link.tar.gz", lambda tar: (
                database(tar), self.member(tar, "Saved/x.db", kind=tarfile.SYMTYPE, link="/etc/passwd")))),
            ("no world database", self.forge("empty.tar.gz", lambda tar: self.member(tar, "Mods/modlist.txt"))),
            ("integrity check", self.forge("garbage.tar.gz", database)),
            ("No such backup", "missing.tar.gz"),
        ):
            with self.subTest(name):
                result = self.command("restore", name, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
        self.assertEqual(self.rows(), before)

    def test_previous_images_archive_restores(self):
        world = self.root / "game.db"
        with sqlite3.connect(world) as database:
            database.execute("CREATE TABLE events (what TEXT)")
            database.execute("INSERT INTO events VALUES ('from the old image')")

        def add(tar):
            self.member(tar, "Saved", kind=tarfile.DIRTYPE)
            self.member(tar, "Saved/game.db", world.read_bytes())
            self.member(tar, "Saved/Config/WindowsServer/Engine.ini", b"[URL]\nPort=7777\n")
            self.member(tar, "Mods/modlist.txt", b"Z:/conanexiles/conand/mods/gens/abc/1/x.pak\n")
            self.member(tar, "conand/mods/gens/abc/manifest.json", b"{}")
            self.member(tar, "manifest.json", b"{}")

        self.command("restore", self.forge("conanexiles-20250101T000000Z-scheduled.tar.gz", add))
        self.assertEqual(self.rows(), ["from the old image"])
        self.assertFalse((self.mods / "modlist.txt").exists())

    def test_interrupted_restore_blocks_the_start(self):
        (self.game / ".restore-incomplete").touch()
        self.refused("restore was interrupted", MODS="")


class Ownership(ServerTest):
    """Uses a second uid for the files; the tests themselves may not be uid 1000."""

    def as_root(self, script):
        return docker("run", "--rm", "--entrypoint", "bash", "-v", f"{self.root}:/t", IMAGE, "-c", script).stdout

    def test_new_folders_created_by_docker_are_adopted(self):
        self.as_root("chown 0:0 /t/server-files /t/wine /t/backups; chmod 755 /t/server-files /t/wine /t/backups")
        self.publish_mod(A, 1)
        self.up(MODS=str(A), PUID="4321", PGID="4322", BACKUP_ENABLED="true")
        self.stop()
        owners = self.as_root("find /t/server-files /t/wine /t/backups -printf '%U:%G\\n' | sort -u")
        self.assertEqual(owners, "4321:4322\n")
        open_files = self.as_root("find /t/server-files/ConanSandbox/Saved /t/backups -mindepth 1 -perm /007")
        self.assertEqual(open_files, "", "accessible for every user")
        group = self.as_root("find /t/server-files /t/backups -type f ! -name 'game.db*' ! -perm -060; find /t/server-files -type d ! -perm -070 -mindepth 1")
        self.assertEqual(group, "", "not accessible for PGID")

    def test_administrators_choices_survive_a_restart(self):
        self.up(MODS="", PUID="4321", PGID="4322")
        self.stop()
        note = "/t/server-files/ConanSandbox/Saved/Config/WindowsServer"
        self.as_root(f"chgrp 5555 {note} {note}/*; chmod 2775 {note}; chmod 664 {note}/ServerSettings.ini {note}/Engine.ini; chmod 755 /t/server-files")
        self.up(MODS="", PUID="4321", PGID="4322", MAX_PLAYERS="9")
        self.assertNotIn("Giving", self.logs())
        self.assertEqual(self.as_root(f"stat -c '%U:%g %a' {note}").split()[1], "2775")
        self.assertEqual(self.as_root(f"stat -c %a {note}/Engine.ini").strip(), "664")

    def test_changed_puid_and_links(self):
        self.up(MODS="", PUID="4321", PGID="4322")
        self.stop()
        self.as_root("rm /t/fixture/*.log; echo keep >/t/outside; chown 7:7 /t/outside; ln -s /t/outside /t/server-files/link; "
                     "ln /t/outside /t/server-files/hard; chmod 700 /t/server-files")
        self.up(MODS="", PUID="5432", PGID="5432")
        self.assertIn("Giving /home/steam/server-files to 5432:5432", self.logs())
        self.assertEqual(self.as_root("stat -c %u:%g /t/outside").strip(), "7:7")
        self.assertEqual(self.as_root("stat -c %u /t/server-files/ConanSandbox/Saved/game.db").strip(), "5432")

    def test_fix_permissions_opens_old_private_files_for_the_group(self):
        self.as_root("cd /t/backups; echo x >old.tar.gz; chmod 600 old.tar.gz; chown 1234:1234 old.tar.gz; mkdir /t/server-files/p; "
                     "chmod 700 /t/server-files/p; chown 1234:1234 /t/server-files/p; chown 4321 /t/server-files /t/wine /t/backups; "
                     "cd /t/server-files; echo x >pak; ln pak p/pak; chown 1234:1234 pak; chmod 600 pak")
        self.command("fix-permissions", PUID="4321", PGID="65532")
        self.assertEqual(self.as_root("stat -c '%u:%g %a' /t/backups/old.tar.gz /t/server-files/p /t/server-files/pak"),
                         "4321:65532 660\n4321:65532 770\n4321:65532 660\n")

    def test_unprivileged_container(self):
        self.as_root("chown 1000:1000 /t/server-files /t/wine /t/backups")
        self.up(["--user", "1000:1000"], MODS="")
        self.assertEqual(self.as_root("stat -c %u /t/fixture/launches.log").strip(), "1000")
        self.assertEqual(self.stop(), 0)
        self.create(["--user", "4321:4321"], MODS="")
        self.wait_log("ERROR: Without root, this image runs only as user 1000:1000")

    def test_root_is_refused(self):
        result = self.command("backups", check=False, PUID="0")
        self.assertIn("PUID must be a whole number from 1", result.stderr)


class Migration(ServerTest):
    def old_cache(self, item, name, data, stamp, state="conand"):
        digest = hashlib.sha256(data).hexdigest()
        files = [{"path": name, "sha256": digest, "size": len(data)}]
        mods = self.game / state / "mods"
        store = mods / "cache/content/440900" / str(item)
        (store / "0bj" / str(item)).mkdir(parents=True)
        (store / "0bj" / str(item) / name).write_bytes(data)
        (store / "current.json").write_text(json.dumps({"schema": 1, "app": 440900, "id": item, "object": "0bj", "files": files}))
        index = mods / "cache/index.json"
        known = json.loads(index.read_text()) if index.exists() else {"items": []}
        known["items"].append({"id": item, "files": files, "time_updated": stamp})
        index.write_text(json.dumps(known))
        return store / "0bj" / str(item) / name

    def test_old_mods_are_reused_without_a_download(self):
        for item, name, stamp in ((A, f"Mod{A}.pak", 100), (B, "Pippi.pak", 200)):
            self.publish_mod(item, stamp, {name: b"same bytes " + name.encode()})
        kept = self.old_cache(A, f"Mod{A}.pak", b"same bytes " + f"Mod{A}.pak".encode(), 100)
        self.old_cache(B, "Pippi.pak", b"same bytes Pippi.pak", 200)
        self.mods.mkdir(parents=True)
        lines = f"Z:{GAME}/x\nZ:/conanexiles/conand/mods/gens/ab12/{A}/Mod{A}.pak\nZ:/conanexiles/conand/mods/gens/ab12/{B}/Pippi.pak\n"
        (self.mods / "modlist.txt").write_text(lines)
        self.refused(f'Set MODS: "{A},{B}" in Compose')
        self.assertEqual(self.modlist(), lines)
        self.requests()
        self.up(MODS=f"{A},{B}")
        self.assertEqual(self.requests(), ["metadata app", f"metadata mods {A} {B}"])
        self.assertEqual(self.modlist(), f"*{A}\\Mod{A}.pak\n*{B}\\Pippi.pak\n")
        self.assertTrue(kept.exists(), "the old cache must stay")
        self.assertEqual(kept.stat().st_ino, (self.mods / str(A) / f"Mod{A}.pak").stat().st_ino, "copied instead of linked")

    def test_damaged_and_outdated_old_mods_are_downloaded(self):
        self.publish_mod(A, 101)
        self.publish_mod(B, 200)
        self.old_cache(A, f"Mod{A}.pak", b"older", 100, state=".conand")
        self.old_cache(B, f"Mod{B}.pak", b"x", 200, state=".conand").write_bytes(b"y")
        self.up(MODS=f"{A},{B}")
        self.assertEqual(self.requests()[-2:], [f"content mod {A}", f"content mod {B}"])

    def test_old_mount_is_explained(self):
        old = self.root / "old-mount"
        old.mkdir()
        (old / "file").touch()
        self.create(["-v", f"{old}:/conanexiles"], MODS="")
        self.wait_log("ERROR: The game folder moved inside the container")
        self.assertEqual(self.requests(), [])

    def test_retired_settings(self):
        for message, env in (
            ("local backups only", {"BACKUP_REMOTE_ENABLED": "true"}),
            ("local backups only", {"BACKUP_ENCRYPTION_ENABLED": "1"}),
            ("MOD_COLLECTION_ID is no longer supported", {"MOD_COLLECTION_ID": "123456"}),
            ("MOD_LOCK_FILE is no longer supported", {"MOD_LOCK_FILE": "/x"}),
            ("CONANEXILES_MODS is no longer supported", {"CONANEXILES_MODS": "123456"}),
            ("ConanSandbox/server1/Saved", {"CONANEXILES_INSTANCENAME": "server1"}),
        ):
            with self.subTest(env):
                self.refused(message, **env)
        self.up(MODS="", RESTART_SCHEDULE="04:00", CONANEXILES_ServerSettings_ServerSettings_MaxNudity="2", DISCORD_EVENTS="all",
                BACKUP_REMOTE_ENABLED="false", STOP_GRACE_SECONDS="180")
        line, = [line for line in self.logs().splitlines() if "no longer do anything" in line]
        for name in ("RESTART_SCHEDULE", "CONANEXILES_ServerSettings_ServerSettings_MaxNudity", "DISCORD_EVENTS", "STOP_GRACE_SECONDS"):
            self.assertIn(name, line)

    def test_unfinished_old_restore(self):
        (self.game / "conand").mkdir()
        (self.game / "conand/world-apply.json").write_text("{}")
        self.refused("unfinished world restore", MODS="")
