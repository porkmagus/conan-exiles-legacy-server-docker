"""The startup contract: every start checks everything and transfers only changes."""
import os
import shutil
import time

from harness import GAME, IMAGE, ServerTest, docker

A, B, C = 1823412793, 880454836, 1159180273  # deliberately not in numeric order
CHECKS = ["metadata app", f"metadata mods {A} {B}"]


class Startup(ServerTest):
    def setUp(self):
        super().setUp()
        self.publish_mod(A, 100)
        self.publish_mod(B, 200, {"Pippi.pak": b"pippi one"})
        self.publish_mod(C, 300)

    def test_first_start_launches_the_verified_legacy_server_once(self):
        self.up(MODS="", ADMIN_PASSWORD="s3cret pass$word", MAX_PLAYERS="13", GAME_PORT="7800", QUERY_PORT="27016")
        self.assertEqual(self.requests(), ["metadata app", "content app 100"])
        self.assertEqual((self.game / ".legacy-build").read_text().strip(), "100")
        launch, = self.launches()
        self.assertEqual(launch["argv"], [
            f"{GAME}/ConanSandbox/Binaries/Win64/ConanSandboxServer-Win64-Shipping.exe",
            "-nosteamclient", "-game", "-server", "-log", "-Port=7800", "-QueryPort=27016", "-MaxPlayers=13"])
        self.assertEqual((launch["cwd"], launch["uid"]), (GAME, os.getuid()))
        self.assertEqual(launch["env"], {"WINEPREFIX": "/wine", "WINEARCH": "win64", "DISPLAY": ":99",
                                         "WINEDLLOVERRIDES": "mscoree,mshtml=", "HOME": "/home/steam"})
        self.assertIn("players=2/13", self.logs())
        self.assertNotIn("s3cret", self.logs())
        self.assertEqual(self.exec("conan", "health").returncode, 0)

    def test_every_kind_of_restart_checks_everything_and_transfers_nothing(self):
        env = {"MODS": f"{A},{B}"}
        self.up(**env)
        self.assertEqual(self.requests(), ["metadata app", "content app 100", CHECKS[1], f"content mod {A}", f"content mod {B}"])
        self.assertEqual(self.modlist(), f"*{A}\\Mod{A}.pak\n*{B}\\Pippi.pak\n")
        paks = {path: path.stat() for path in self.mods.rglob("*.pak")}
        listed = (self.mods / "modlist.txt").stat()

        docker("restart", "-t", 60, self.name)
        self.ready(2)
        self.assertEqual(self.requests(), CHECKS, "docker restart")
        docker("stop", "-t", 60, self.name)
        docker("start", self.name)
        self.ready(3)
        self.assertEqual(self.requests(), CHECKS, "stop and start")
        docker("kill", self.name)
        docker("start", self.name)
        self.ready(4)
        self.assertEqual(self.requests(), CHECKS, "start after a hard kill")
        self.up(**env)
        self.assertEqual(self.requests(), CHECKS, "new container")

        self.assertIn("Server: build 100 is current", self.logs())
        self.assertIn("Mods: 2 selected, 2 checked, 2 already current, 0 downloaded, 0 failed", self.logs())
        for path, before in paks.items():
            self.assertEqual((path.stat().st_ino, path.stat().st_mtime_ns), (before.st_ino, before.st_mtime_ns))
        self.assertEqual((self.mods / "modlist.txt").stat().st_mtime_ns, listed.st_mtime_ns)

    def test_compose_restart(self):
        override = self.root / "override.yml"
        volumes = [f"{self.fixture}:/fixture", *(f"{v}" for v in self.options({}) if ":ro" in str(v))]
        override.write_text(
            f"services:\n  conan:\n    image: {IMAGE}\n    container_name: {self.name}\n    pull_policy: never\n"
            f"    ports: !reset []\n    environment:\n      MODS: '{A},{B}'\n      PUID: '{os.getuid()}'\n"
            f"      PGID: '{os.getgid()}'\n    volumes:\n" + "".join(f"      - {v}\n" for v in volumes))
        canonical = os.path.join(os.path.dirname(__file__), "..", "docker-compose.yml")
        compose = ["compose", "-p", self.name, "--project-directory", self.root, "-f", canonical, "-f", override]
        self.addCleanup(docker, *compose, "down", "-v", "-t", "5", check=False)
        docker(*compose, "up", "-d")
        self.ready()
        self.assertEqual(len(self.requests()), 5)
        docker(*compose, "restart")
        self.ready(2)
        self.assertEqual(self.requests(), CHECKS)
        docker(*compose, "up", "-d", "--force-recreate")
        self.ready()
        self.assertEqual(self.requests(), CHECKS)

    def test_new_server_build_updates_only_the_server(self):
        self.up(MODS=f"{A},{B}", BACKUP_ENABLED="true")
        self.requests()
        self.scene("latest_build", 101)
        docker("restart", "-t", 60, self.name)
        self.ready(2)
        self.assertEqual(self.requests(), ["metadata app", "content app 101", CHECKS[1]])
        self.assertEqual((self.game / ".legacy-build").read_text().strip(), "101")
        self.assertTrue(list(self.backups.glob("*-update.tar.gz")), "no backup before the update")

    def test_changed_mods_are_the_only_download(self):
        self.up(MODS=f"{A},{B},{C}")
        self.requests()
        self.publish_mod(B, 201, {"Pippi.pak": b"pippi two!"})
        docker("restart", "-t", 60, self.name)
        self.ready(2)
        everything = ["metadata app", f"metadata mods {A} {B} {C}"]
        self.assertEqual(self.requests(), [*everything, f"content mod {B}"])
        self.assertEqual(self.stamp(B), "201")
        self.assertEqual((self.mods / str(B) / "Pippi.pak").read_bytes(), b"pippi two!")
        self.assertFalse((self.game / ".staging").exists())
        # Several at once, one of them with a renamed PAK.
        self.publish_mod(A, 101, {"Renamed.pak": b"new"})
        self.publish_mod(C, 301)
        docker("restart", "-t", 60, self.name)
        self.ready(3)
        self.assertEqual(self.requests(), [*everything, f"content mod {A}", f"content mod {C}"])
        self.assertEqual(self.modlist(), f"*{A}\\Renamed.pak\n*{B}\\Pippi.pak\n*{C}\\Mod{C}.pak\n")
        self.assertEqual([path.name for path in (self.mods / str(A)).glob("*.pak")], ["Renamed.pak"])

    def test_selection_changes_never_download_a_kept_mod_again(self):
        items = [str(2000000000 + n * 7919) for n in range(48, 0, -1)]
        for item in items:
            self.publish_mod(item, 500)
        self.up(MODS=",".join(items))
        self.assertEqual(sum(line.startswith("content mod") for line in self.requests()), 48)
        for selection in (items[:5], items[::-1], "", items[10:30], [*items[24:], *items[:24]]):
            self.up(MODS=",".join(selection))
            expected = ["metadata app"] + (["metadata mods " + " ".join(selection)] if selection else [])
            self.assertEqual(self.requests(), expected)
            self.assertEqual(self.modlist(), "".join(f"*{item}\\Mod{item}.pak\n" for item in selection))
        self.up(MODS=",".join([*items, str(A)]))
        self.assertEqual(self.requests()[2:], [f"content mod {A}"])

    def test_lost_container_state_does_not_matter(self):
        """A fresh server folder with a kept Mods folder installs only the server."""
        self.up(MODS=f"{A},{B}")
        self.stop()
        self.requests()
        shutil.rmtree(self.game / "steamapps")
        self.up(MODS=f"{A},{B}")
        self.assertEqual(self.requests(), ["metadata app", "content app 100", CHECKS[1]])

    def test_auto_update_false_skips_only_the_server_check(self):
        self.up(MODS=f"{A}")
        self.requests()
        self.scene("latest_build", 101)
        self.up(MODS=f"{A}", AUTO_UPDATE="false")
        self.assertEqual(self.requests(), [f"metadata mods {A}"])
        self.assertIn("without an update check", self.logs())

    def test_steam_outage_reuses_verified_files_and_says_so(self):
        self.up(MODS=f"{A},{B}")
        self.requests()
        self.scene("steam", "down")
        self.scene("api_down", "")
        self.up(MODS=f"{A},{B}")
        self.assertEqual(self.requests(), ["offline"] * 3 + [CHECKS[1]])
        logs = self.logs()
        self.assertIn("update check did NOT complete. Starting the verified build 100", logs)
        self.assertIn(f"NOT confirmed current, using the intact local copy: {A} {B}", logs)
        self.assertNotIn("is current", logs)
        self.assertNotRegex(logs, "[1-9] already current")
        docker("rm", "-f", self.name)
        self.refused(f"no usable details for {C}.*not changed", MODS=f"{A},{C}")
        self.assertEqual(self.modlist(), f"*{A}\\Mod{A}.pak\n*{B}\\Pippi.pak\n")

    def test_truncated_steam_metadata_is_not_an_answer(self):
        self.up(MODS="")
        self.scene("app_info", "truncated")
        self.up(MODS="")
        self.assertIn("did NOT complete", self.logs())

    def test_nothing_installed_and_no_steam(self):
        self.scene("steam", "down")
        self.refused("no verified installation to start", MODS="")

    def test_unfinished_server_update_is_never_launched(self):
        self.up(MODS="")
        self.stop()
        self.scene("latest_build", 101)
        self.scene("app_update", "fail")
        launches = len(self.launches())
        self.create(MODS="")
        self.wait_log("could not be installed", timeout=60)
        self.assertEqual(len(self.launches()), launches)
        # Steam gone as well: still refused, although an executable exists.
        self.scene("steam", "down")
        self.refused("no verified installation", MODS="")
        self.scene("steam")
        self.scene("app_update")
        self.up(MODS="")
        self.assertIn("build 101 is installed and verified", self.logs())

    def test_enhanced_install_is_not_accepted_as_legacy(self):
        self.up(MODS="")
        self.stop()
        manifest = self.game / "steamapps/appmanifest_443030.acf"
        manifest.write_text(manifest.read_text().replace("conan-exiles-legacy", "public"))
        self.scene("steam", "down")
        self.refused("no verified installation", MODS="")


class FailedModDownloads(ServerTest):
    def setUp(self):
        super().setUp()
        self.publish_mod(A, 100)
        self.publish_mod(B, 200)
        self.up(MODS=f"{A},{B}")
        self.stop()
        self.requests()
        self.before = self.snapshot()

    def snapshot(self):
        return {str(path.relative_to(self.mods)): path.read_bytes() for path in self.mods.rglob("*") if path.is_file()}

    def test_partial_failure_changes_nothing_and_resumes(self):
        self.publish_mod(A, 101)
        self.publish_mod(B, 201)
        self.publish_mod(C, 300)
        self.scene("fail_items", C)
        self.refused(f"download FAILED for {C}", MODS=f"{A},{B},{C}")
        self.assertEqual(self.snapshot(), self.before)
        content = [line for line in self.requests() if line.startswith("content")]
        self.assertEqual(content, [f"content mod {A}", f"content mod {B}"] + [f"content mod {C}"] * 3)
        self.scene("fail_items")
        self.up(MODS=f"{A},{B},{C}")
        self.assertEqual(self.requests()[2:], [f"content mod {C}"], "finished downloads were fetched again")
        self.assertEqual((self.stamp(A), self.stamp(B), self.stamp(C)), ("101", "201", "300"))

    def test_short_download_is_rejected(self):
        self.publish_mod(A, 101)
        self.scene("truncate_items", A)
        self.refused(f"download FAILED for {A}", MODS=f"{A},{B}")
        self.assertEqual(self.snapshot(), self.before)

    def test_damaged_or_missing_files_are_replaced(self):
        (self.mods / str(A) / f"Mod{A}.pak").write_bytes(b"short")
        self.up(MODS=f"{A},{B}")
        self.assertEqual(self.requests()[2:], [f"content mod {A}"])
        (self.mods / str(B) / f"Mod{B}.pak").unlink()  # .updated alone proves nothing
        self.up(MODS=f"{A},{B}")
        self.assertEqual(self.requests()[2:], [f"content mod {B}"])
        (self.mods / str(A) / ".updated").unlink()  # the documented way to force a download
        self.up(MODS=f"{A},{B}")
        self.assertEqual(self.requests()[2:], [f"content mod {A}"])
        self.assertEqual(self.snapshot(), self.before)

    def test_item_removed_from_the_workshop(self):
        del self.details[str(A)]
        self.write_details()
        self.up(MODS=f"{A},{B}")
        self.assertRegex(self.logs(), f"{A} is not available on the Workshop")
        self.assertIn(f"NOT confirmed current, using the intact local copy: {A}", self.logs())

    def test_item_of_another_game(self):
        self.publish_mod(C, 1, consumer_app_id=4000)
        self.refused(f"no usable details for {C}", MODS=f"{A},{C}")

    def test_interrupted_commit_is_finished(self):
        staging = self.game / ".staging"
        ready = staging / "ready" / str(B)
        ready.mkdir(parents=True)
        (ready / "New.pak").write_bytes(b"new bytes")
        (ready / ".sizes").write_text("9 New.pak\n")
        (ready / ".updated").write_text("201\n")
        (staging / "modlist.txt").write_text(f"*{A}\\Mod{A}.pak\n*{B}\\New.pak\n")
        (staging / "commit").touch()
        # Killed between the two renames: the active folder is already gone.
        (staging / "old").mkdir()
        (self.mods / str(B)).rename(staging / "old" / str(B))
        self.publish_mod(B, 201, {"New.pak": b"new bytes"})
        self.scene("api_down", "")
        self.up(MODS=f"{A},{B}")
        self.assertIn("finishing a change that was interrupted", self.logs())
        self.assertEqual(self.modlist(), f"*{A}\\Mod{A}.pak\n*{B}\\New.pak\n")
        self.assertEqual((self.mods / str(B) / "New.pak").read_bytes(), b"new bytes")
        self.assertFalse(staging.exists())

    def test_interrupted_staging_is_discarded(self):
        ready = self.game / ".staging/ready" / str(B)
        ready.mkdir(parents=True)
        (ready / "Half.pak").write_bytes(b"half")
        self.up(MODS=f"{A},{B}")
        self.assertEqual(self.snapshot(), self.before)
        self.assertEqual(self.requests(), CHECKS)

    def test_kill_during_download_keeps_the_previous_mods(self):
        self.publish_mod(A, 101)
        self.scene("slow_items", 30)
        self.create(MODS=f"{A},{B}")
        self.wait_log("updated on the Workshop")
        time.sleep(1)
        docker("kill", self.name)
        self.assertEqual(self.snapshot(), self.before)


class Selection(ServerTest):
    def setUp(self):
        super().setUp()
        self.publish_mod(A, 100)
        self.publish_mod(B, 200)

    def test_unset_keeps_a_manual_list(self):
        self.mods.mkdir(parents=True)
        (self.mods / "modlist.txt").write_text("*MyOwn.pak\r\n")
        self.up()
        self.assertEqual((self.mods / "modlist.txt").read_bytes(), b"*MyOwn.pak\r\n")
        self.assertEqual(self.requests(), ["metadata app", "content app 100"])
        self.up(MODS="")
        self.assertEqual(self.modlist(), "")

    def test_old_name_and_spaces(self):
        self.up(MOD_IDS=f" {A}, {B} ")
        self.assertIn("MOD_IDS is the old name", self.logs())
        self.assertEqual(self.modlist(), f"*{A}\\Mod{A}.pak\n*{B}\\Mod{B}.pak\n")
        self.up(MOD_IDS=f"{A},{B}", MODS=f"{A},{B}")

    def test_bad_selections_are_refused(self):
        for message, env in (
            ("both set and differ", {"MODS": "", "MOD_IDS": str(A)}),
            ("both set and differ", {"MODS": str(A), "MOD_IDS": f"{A},{B}"}),
            (f"lists {A} twice", {"MODS": f"{A},{B},{A}"}),
            ("not a Workshop id", {"MODS": f"{A},,{B}"}),
            ("not a Workshop id", {"MODS": f"{A},../evil"}),
            ("not a Workshop id", {"MODS": "0880454836"}),
            ("ends with a comma", {"MODS": f"{A},"}),
        ):
            with self.subTest(env):
                self.refused(message, **env)
        self.assertEqual(self.requests(), [])

    def test_nested_and_multiple_paks(self):
        self.publish_mod(A, 1, {"deep/er/One.pak": b"1", "readme.txt": b"hi"})
        self.publish_mod(B, 1, {"b.pak": b"2", "A.PAK": b"33"})
        self.publish_mod(C, 1, {"x/Same.pak": b"4", "y/Same.pak": b"55"})
        self.up(MODS=f"{A},{B},{C}")
        self.assertEqual(self.modlist(), f"*{A}\\One.pak\n*{B}\\A.PAK\n*{B}\\b.pak\n*{C}\\x\\Same.pak\n*{C}\\y\\Same.pak\n")
        self.assertRegex(self.logs(), f"{B} has 2 PAKs.*HamCult")
        self.requests()
        self.up(MODS=f"{A},{B},{C}")
        self.assertEqual(len(self.requests()), 2)

    def test_linked_mod_folder_is_replaced_not_followed(self):
        outside = self.game / "elsewhere"
        outside.mkdir()
        (outside / f"Mod{A}.pak").write_bytes(b"mine")
        self.mods.mkdir(parents=True)
        (self.mods / str(A)).symlink_to("../../elsewhere")
        self.up(MODS=str(A))
        self.assertFalse((self.mods / str(A)).is_symlink())
        self.assertEqual((outside / f"Mod{A}.pak").read_bytes(), b"mine")
