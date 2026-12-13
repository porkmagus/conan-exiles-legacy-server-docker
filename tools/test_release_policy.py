"""Publication is authorized only for tested upstream main, and only for valid versions."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_policy as policy

DIGEST, REVISION = "sha256:" + "a" * 64, "b" * 40


def run(**changes):
    return {
        "id": 7, "path": ".github/workflows/ci.yml", "event": "push", "head_branch": "main", "head_sha": REVISION,
        "head_repository": {"full_name": policy.REPOSITORY}, "repository": {"full_name": policy.REPOSITORY},
        "status": "completed", "conclusion": "success", **changes,
    }


class Policy(unittest.TestCase):
    def step(self, name, stdin="", **env):
        """Returns GITHUB_OUTPUT and the release record of one workflow step."""
        with tempfile.TemporaryDirectory() as folder, contextlib.chdir(folder):
            settings = {"GITHUB_REPOSITORY": policy.REPOSITORY, "GITHUB_EVENT_NAME": "workflow_dispatch",
                        "GITHUB_REF": "refs/heads/main", "GITHUB_SHA": REVISION, "GITHUB_RUN_ID": "1",
                        "GITHUB_RUN_ATTEMPT": "1", "GITHUB_OUTPUT": "output", "VERSION": "2.0.0", **env}
            with mock.patch.dict(os.environ, settings), mock.patch("sys.argv", ["release_policy.py", name]), \
                    mock.patch("sys.stdin", io.StringIO(stdin)):
                policy.main()
            output = Path("output").read_text() if Path("output").exists() else ""
            records = [json.loads(path.read_text()) for path in Path("release").glob("*.json")]
            return output, records

    def test_only_a_manual_run_on_upstream_main(self):
        for env in ({"GITHUB_REF": "refs/heads/feature"}, {"GITHUB_REF": "refs/tags/v2.0.0"}, {"GITHUB_EVENT_NAME": "push"},
                    {"GITHUB_REPOSITORY": "someone/conan-exiles-legacy-server-docker"}):
            for name in ("stable-source", "candidate-source", "retag-source", "record-release"):
                with self.subTest(env, step=name), self.assertRaisesRegex(policy.PolicyError, "on main"):
                    self.step(name, **env)

    def test_versions(self):
        with mock.patch.object(policy, "source_ci", return_value="7"):
            self.assertEqual(self.step("stable-source")[0], "version=2.0.0\nci_run_id=7\n")
            self.assertEqual(self.step("candidate-source", VERSION="2.0.0-rc.1")[0], "version=2.0.0-rc.1\nci_run_id=7\n")
            for version in ("v2.0.0", "2.0", "02.0.0", "2.0.0-rc.1", "latest", "2.0.0\nx=y", ""):
                with self.subTest(version), self.assertRaises(policy.PolicyError):
                    self.step("stable-source", VERSION=version)
            for version in ("2.0.0", "2.0.0-rc.0", "2.0.0-beta.1"):
                with self.subTest(version), self.assertRaises(policy.PolicyError):
                    self.step("candidate-source", VERSION=version)

    def test_exact_commit_needs_successful_push_ci(self):
        def answer(*runs):
            return mock.patch.object(policy, "api", return_value=json.dumps({"workflow_runs": runs}).encode())

        with answer(run()):
            self.assertEqual(policy.source_ci(REVISION), "7")
        for bad in ([], [run(head_sha="c" * 40)], [run(event="pull_request")], [run(conclusion="failure")], [run(status="in_progress")],
                    [run(head_branch="x")], [run(path=".github/workflows/x.yml")], [run(head_repository={"full_name": "a/b"})]):
            with self.subTest(bad), answer(*bad), self.assertRaises(policy.PolicyError):
                policy.source_ci(REVISION)

    def test_release_record(self):
        _, (record,) = self.step("record-release", DIGEST=DIGEST, CI_RUN_ID="7", PUBLISH_LATEST="false")
        self.assertEqual((record["version"], record["digest"], record["latest"]), ("2.0.0", DIGEST, False))
        with self.assertRaises(policy.PolicyError):
            self.step("record-release", DIGEST="sha256:1", CI_RUN_ID="7", PUBLISH_LATEST="true")

    def test_retag(self):
        self.step("retag-source", SOURCE="2.0.0", DIGEST=DIGEST)
        for env in ({"SOURCE": "latest", "DIGEST": DIGEST}, {"SOURCE": "2.0.0", "DIGEST": "latest"}):
            with self.subTest(env), self.assertRaises(policy.PolicyError):
                self.step("retag-source", **env)

    def test_build_metadata(self):
        def metadata(revision=REVISION, packages=("wine",)):
            source = {"source": f"https://github.com/{policy.REPOSITORY}", "revision": revision}
            return json.dumps({"provenance": {"runDetails": {"metadata": {"buildkit_metadata": {"vcs": source}}}},
                               "sbom": {"spdxVersion": "SPDX-2.3", "packages": list(packages)}})

        self.step("verify-build-metadata", metadata(), REVISION=REVISION)
        for bad in (metadata("c" * 40), metadata(packages=())):
            with self.assertRaises(policy.PolicyError):
                self.step("verify-build-metadata", bad, REVISION=REVISION)


if __name__ == "__main__":
    unittest.main()
