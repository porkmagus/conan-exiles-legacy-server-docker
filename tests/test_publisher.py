"""The unmodified HamCult profile publisher must accept the real mod folder.

Needs a checkout of https://github.com/porkmagus/hamcult-profile-publisher in
HAMCULT_PUBLISHER (CI uses the commit in .github/workflows/ci.yml).
"""
import hashlib
import json
import os
import sys
import unittest

from harness import ServerTest, docker

CHECKOUT = os.environ.get("HAMCULT_PUBLISHER")
A, B = 1823412793, 880454836


@unittest.skipUnless(CHECKOUT, "HAMCULT_PUBLISHER is not set")
class Publisher(ServerTest):
    def setUp(self):
        super().setUp()
        sys.path.insert(0, CHECKOUT)
        self.addCleanup(sys.path.remove, CHECKOUT)
        import observer
        import profile_core
        self.observer, self.core = observer, profile_core
        self.publish_mod(A, 100, {"ModControlPanel.pak": os.urandom(5000)})
        self.publish_mod(B, 200, {"Pippi.pak": os.urandom(7000)})

    def captured(self):
        """Their observer's view of `docker inspect`, then their capture."""
        seen = self.observer.sanitize(json.loads(docker("inspect", self.name).stdout)[0])
        mods, _ = self.core.capture(seen, str(self.mods), str(self.mods / "modlist.txt"))
        for mod in mods:
            file, = mod["files"]
            content = (self.mods / mod["id"] / mod["pak"]).read_bytes()
            self.assertEqual((file["size"], file["sha256"]), (len(content), hashlib.sha256(content).hexdigest()))
        return [(int(mod["id"]), mod["pak"]) for mod in mods]

    def test_capture_across_restart_update_reorder_and_removal(self):
        a, b = (A, "ModControlPanel.pak"), (B, "Pippi.pak")
        self.up(MODS=f"{A},{B}")
        self.assertEqual(self.captured(), [a, b])
        inspected = json.loads(docker("inspect", self.name).stdout)[0]
        self.assertEqual(self.core.root(inspected), self.mods.resolve(), "their original mount discovery")
        docker("restart", "-t", 60, self.name)
        self.ready(2)
        self.assertEqual(self.captured(), [a, b])
        self.publish_mod(B, 201, {"Pippi.pak": os.urandom(8000)})
        docker("restart", "-t", 60, self.name)
        self.ready(3)
        self.assertEqual(self.captured(), [a, b])
        for selection, expected in ((f"{B},{A}", [b, a]), (f"{A}", [a]), (f"{A},{B}", [a, b])):
            self.up(MODS=selection)
            self.assertEqual(self.captured(), expected)

    def test_known_limits_of_the_consumer(self):
        self.up(MODS="")
        with self.assertRaises(ValueError):
            self.captured()
        self.publish_mod(A, 101, {"One.pak": b"1", "Two.pak": b"2"})
        self.up(MODS=f"{A},{B}")
        with self.assertRaises(self.core.Pending):
            self.captured()
