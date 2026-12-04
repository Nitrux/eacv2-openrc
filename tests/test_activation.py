# SPDX-License-Identifier: BSD-3-Clause
# Copyright 2026 Nitrux Latinoamericana S.C. <hello@nxos.org>

import fcntl
import json
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import tempfile
import time
import unittest
import uuid

REPO = Path(__file__).resolve().parents[1]
BINARY = REPO / "build/eacv2-openrc-activate"


class ActivationTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.name = "eacv2-test-" + uuid.uuid4().hex
        self.process = None
        self.log = None
        self.clients = []
        self.fixture = self.root / "daemon"
        self.fixture.write_text((REPO / "tests/fixture_daemon.py").read_text())
        self.fixture.chmod(0o755)

    def tearDown(self):
        for client in self.clients:
            client.close()
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        if self.log:
            self.log.close()
        self.temporary.cleanup()

    def start(self, mode="echo", extra=(), pass_fds=(), environment=None, preexec_fn=None):
        env = os.environ.copy()
        env.update(FIXTURE_DIR=str(self.root), FIXTURE_MODE=mode)
        if environment:
            env.update(environment)
        self.log = (self.root / "helper.log").open("w")
        self.process = subprocess.Popen([str(BINARY), "--executable", str(self.fixture), "--socket-name", self.name,
                                         "--startup-timeout", "0.2", "--stop-timeout", "0.2", *extra],
                                        env=env, pass_fds=pass_fds, preexec_fn=preexec_fn, stderr=self.log, stdout=subprocess.DEVNULL)
        self.wait_for(lambda: "Listening on" in self.logs())

    def logs(self):
        return (self.root / "helper.log").read_text()

    def reports(self):
        try:
            return [json.loads(line) for line in (self.root / "starts").read_text().splitlines()]
        except FileNotFoundError:
            return []

    def wait_for(self, condition, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return
            if self.process and self.process.poll() is not None:
                self.fail("helper exited: " + self.logs())
            time.sleep(0.01)
        self.fail("timed out: " + self.logs())

    def connect(self):
        client = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        client.settimeout(3)
        client.connect("\0" + self.name)
        self.clients.append(client)
        return client

    def echo(self, client, content=b"packet\0payload"):
        client.send(content)
        self.assertEqual(client.recv(1024), content)

    def test_on_demand_descriptor_and_environment(self):
        self.start()
        time.sleep(0.05)
        self.assertEqual(self.reports(), [])
        self.echo(self.connect())
        self.wait_for(lambda: "EAC exited" in self.logs())
        report = self.reports()[0]
        self.assertEqual(report["listen_pid"], str(report["pid"]))
        self.assertEqual(report["listen_fds"], "1")
        self.assertEqual(report["mode"], "1")
        self.assertTrue(report["nonblocking"])
        self.assertEqual(report["type"], socket.SOCK_SEQPACKET)
        self.assertEqual(report["listening"], 1)
        self.assertTrue(report["notify_socket"].startswith("@"))
        self.assertIn("EAC main process is ready", self.logs())

    def test_reactivation_uses_a_new_main_process(self):
        self.start()
        self.echo(self.connect(), b"first")
        self.wait_for(lambda: "EAC exited" in self.logs())
        self.echo(self.connect(), b"second")
        self.wait_for(lambda: len(self.reports()) == 2)
        self.assertNotEqual(self.reports()[0]["pid"], self.reports()[1]["pid"])

    def test_unrelated_inherited_descriptors_are_closed(self):
        with (self.root / "private").open("w") as original:
            descriptor = fcntl.fcntl(original.fileno(), fcntl.F_DUPFD, 64)
            try:
                self.start(pass_fds=(descriptor,), environment={"FIXTURE_EXTRA_FD": str(descriptor)})
                self.echo(self.connect())
                self.assertFalse(self.reports()[0]["extra_open"])
            finally:
                os.close(descriptor)

    def test_openrc_readiness_pipe(self):
        read_fd, write_fd = os.pipe()
        try:
            self.start(extra=("--ready-fd", str(write_fd)), pass_fds=(write_fd,))
            self.assertTrue(select.select([read_fd], [], [], 2)[0])
            self.assertEqual(os.read(read_fd, 1), b"\n")
            self.assertEqual(self.reports(), [])
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_readiness_timeout_terminates_the_daemon(self):
        self.start(mode="timeout", extra=("--start-limit-burst", "1", "--start-limit-interval", "2"))
        self.connect()
        self.wait_for(lambda: "EAC readiness timeout" in self.logs())
        self.wait_for(lambda: "EAC exited" in self.logs())
        self.assertNotIn("EAC main process is ready", self.logs())

    def test_only_main_process_can_notify_readiness(self):
        self.start(mode="impostor", extra=("--start-limit-burst", "1", "--start-limit-interval", "2"))
        self.connect()
        self.wait_for(lambda: "EAC readiness timeout" in self.logs())
        self.assertNotIn("EAC main process is ready", self.logs())

    def test_failed_activations_are_rate_limited(self):
        self.start(mode="fail", extra=("--start-limit-burst", "2", "--start-limit-interval", "0.8"))
        self.connect()
        self.wait_for(lambda: len(self.reports()) == 2)
        time.sleep(0.15)
        self.assertEqual(len(self.reports()), 2)
        self.wait_for(lambda: len(self.reports()) >= 3)
        self.assertGreaterEqual(self.reports()[2]["time"] - self.reports()[0]["time"], 0.7)

    def test_stop_waits_for_and_reaps_main_process(self):
        self.start(mode="hold")
        self.echo(self.connect())
        pid = self.reports()[0]["pid"]
        self.process.terminate()
        self.assertEqual(self.process.wait(timeout=3), 0)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_stop_kills_a_daemon_which_ignores_term(self):
        self.start(mode="ignore-term")
        self.echo(self.connect())
        self.process.terminate()
        self.assertEqual(self.process.wait(timeout=3), 0)
        self.assertIn("EAC stop timeout", self.logs())
        with self.assertRaises(ProcessLookupError):
            os.kill(self.reports()[0]["pid"], 0)

    def test_existing_abstract_socket_is_not_replaced(self):
        self.start()
        result = subprocess.run([str(BINARY), "--executable", str(self.fixture), "--socket-name", self.name],
                                capture_output=True, text=True, timeout=2)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("bind activation socket", result.stderr)
        self.echo(self.connect())

    def test_inherited_ignored_child_signal_is_reset(self):
        self.start(preexec_fn=lambda: signal.signal(signal.SIGCHLD, signal.SIG_IGN))
        self.echo(self.connect())
        self.wait_for(lambda: "EAC exited" in self.logs())
        self.echo(self.connect())

    def test_parent_death_stops_the_daemon(self):
        self.start(mode="ignore-term")
        self.echo(self.connect())
        pid = self.reports()[0]["pid"]
        self.process.kill()
        self.process.wait(timeout=3)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                state = Path(f"/proc/{pid}/stat").read_text().split(")", 1)[1].split()[0]
                if state == "Z":
                    return
            except FileNotFoundError:
                return
            time.sleep(0.01)
        self.fail("EAC main process survived its activation helper")

    def test_invalid_arguments_and_missing_executable(self):
        for arguments in [("--executable", str(self.root / "missing")), ("--startup-timeout", "nan"),
                          ("--start-limit-burst", "0"), ("--socket-name", "x" * 108)]:
            result = subprocess.run([str(BINARY), *arguments], capture_output=True, timeout=2)
            self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
