import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from docker_appdatur.service_updater import ServiceUpdater

SERVICES = b"socket-proxy-read-write\nappdatur\nsonarr\n"


class ComposePullUpTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(tmp.cleanup)
        repo = Path(tmp.name)
        (repo / ".git").mkdir()
        (repo / "server" / "docker-compose").mkdir(parents=True)
        for name in ("main.yaml", "bootstrap.yaml"):
            (repo / "server" / "docker-compose" / name).touch()
        self.repo = repo

    def run_update(self, proxy_state: str, self_state: str = "Running") -> list:
        calls = []
        dry_run = (
            f" DRY-RUN MODE -  Container socket-proxy-read-write  {proxy_state}\n"
            f" DRY-RUN MODE -  Container appdatur  {self_state}\n"
        ).encode()

        def fake_run(_self, cmd, cwd=None, check=True, capture_output=False):
            args = [str(c) for c in cmd]
            calls.append(" ".join(args[args.index("--file") + 2 :]) + f" [{args[3]}]")
            stdout = SERVICES if "config" in args else dry_run
            return subprocess.CompletedProcess(args, 0, stdout)

        updater = ServiceUpdater(
            "test",
            "server",
            "appdatur",
            "main.yaml",
            "",
            str(self.repo),
            False,
            False,
            False,
            "bootstrap.yaml",
        )
        env = {"DOCKER_HOST": "tcp://socket-proxy-read-write:2375"}
        with mock.patch.object(ServiceUpdater, "_run", fake_run), mock.patch.dict(
            os.environ, env
        ):
            updater.compose_pull_up()
        return calls

    def assert_handed_off(self, calls: list, handed_off: bool) -> None:
        self.assertEqual("up -d [docker-appdatur-test-bootstrap]" in calls, handed_off)
        self.assertEqual(
            "up -d --remove-orphans --build [docker-appdatur-test]" in calls,
            not handed_off,
        )

    def test_no_changes_updates_in_place(self) -> None:
        self.assert_handed_off(self.run_update("Running"), False)

    def test_proxy_recreate_hands_off_to_bootstrap(self) -> None:
        calls = self.run_update("Recreate")
        self.assert_handed_off(calls, True)
        self.assertIn("pull socket-proxy-read-write [docker-appdatur-test]", calls)

    def test_self_recreate_hands_off_to_bootstrap(self) -> None:
        self.assert_handed_off(self.run_update("Running", "Recreate"), True)


if __name__ == "__main__":
    unittest.main()
