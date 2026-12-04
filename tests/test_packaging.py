# SPDX-License-Identifier: BSD-3-Clause
# Copyright 2026 Nitrux Latinoamericana S.C. <hello@nxos.org>

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]


class PackagingTest(unittest.TestCase):
    def test_manual_install_and_uninstall_stay_in_staging_root(self):
        with tempfile.TemporaryDirectory(prefix="eacv2-install-") as temporary:
            root = Path(temporary)
            subprocess.run(["make", "install", "DESTDIR=" + temporary], cwd=REPO, capture_output=True, check=True)
            paths = {"usr/libexec/eacv2-openrc-activate": 0o755, "etc/init.d/easyanticheat_eos": 0o755,
                     "etc/conf.d/easyanticheat_eos": 0o644,
                     "usr/bin/eacv2-nx": 0o755, "usr/libexec/eacv2-nx-prepare": 0o755,
                     "usr/libexec/eacv2-openrc/eacv2_nx.py": 0o644,
                     "usr/libexec/eacv2-openrc/compat/systemctl": 0o755,
                     "usr/share/eacv2-openrc/setup.json": 0o644,
                     "usr/share/polkit-1/actions/org.nitrux.eacv2.prepare.policy": 0o644}
            for name, mode in paths.items():
                self.assertEqual((root / name).stat().st_mode & 0o777, mode)
            subprocess.run(["make", "uninstall", "DESTDIR=" + temporary], cwd=REPO, capture_output=True, check=True)
            self.assertTrue(all(not (root / name).exists() for name in paths))

    def lifecycle(self, script, action, *arguments, running=False, restart_result=0):
        with tempfile.TemporaryDirectory(prefix="eacv2-lifecycle-") as temporary:
            root = Path(temporary)
            for name in ["rc-service", "rc-update"]:
                stub = root / name
                stub.write_text('''#!/bin/sh
printf '%s\\n' "$(basename "$0") $*" >> "$TRACE"
case "${2:-}" in
    status) [ "$SERVICE_RUNNING" = 1 ] ;;
    restart) exit "$RESTART_RESULT" ;;
esac
''')
                stub.chmod(0o755)
            trace = root / "trace"
            environment = os.environ.copy()
            environment.update(PATH=temporary + ":" + environment["PATH"], TRACE=str(trace),
                               SERVICE_RUNNING="1" if running else "0", RESTART_RESULT=str(restart_result))
            subprocess.run(["sh", str(REPO / "debian" / script), action, *arguments], env=environment,
                           capture_output=True, check=True)
            return trace.read_text() if trace.exists() else ""

    def test_removal_stops_service_and_purge_removes_runlevel_links(self):
        self.assertEqual(self.lifecycle("prerm", "remove"), "rc-service easyanticheat_eos stop\n")
        self.assertEqual(self.lifecycle("postrm", "purge"), "rc-update --all delete easyanticheat_eos\n")
        self.assertEqual(self.lifecycle("prerm", "upgrade"), "")

    def test_upgrade_restarts_a_running_service(self):
        self.assertEqual(self.lifecycle("postinst", "configure", "0.0.1", running=True),
                         "rc-service easyanticheat_eos status\nrc-service easyanticheat_eos restart\n")

    def test_upgrade_keeps_a_stopped_service_stopped(self):
        self.assertEqual(self.lifecycle("postinst", "configure", "0.0.1"),
                         "rc-service easyanticheat_eos status\n")

    def test_fresh_install_does_not_start_or_restart_service(self):
        self.assertEqual(self.lifecycle("postinst", "configure", running=True), "")

    def test_failed_upgrade_restart_is_reported(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.lifecycle("postinst", "configure", "0.0.1", running=True, restart_result=1)

    def test_service_uses_supervision_and_reports_listener_readiness(self):
        script = '''
. "$SERVICE"
printf '%s\\n' "$supervisor" "$notify" "$command_user" "$command_args"
'''
        environment = os.environ.copy()
        environment["SERVICE"] = str(REPO / "etc/init.d/easyanticheat_eos")
        result = subprocess.run(["sh", "-c", script], env=environment, capture_output=True, text=True, check=True)
        lines = result.stdout.splitlines()
        self.assertEqual(lines[:3], ["supervise-daemon", "fd:3", "root:root"])
        self.assertIn("--ready-fd 3", lines[3])
        self.assertIn("/usr/local/bin/easyanticheat_eos", lines[3])

    def test_architecture_flags_follow_host_architecture(self):
        with tempfile.TemporaryDirectory(prefix="eacv2-host-") as temporary:
            uname = Path(temporary) / "uname"
            environment = os.environ.copy()
            environment["PATH"] = temporary + ":" + environment["PATH"]
            environment["CXXFLAGS"] = "-O2"
            for architecture in ["x86_64", "aarch64"]:
                uname.write_text('#!/bin/sh\nprintf "%s\\n" ' + architecture + '\n')
                uname.chmod(0o755)
                result = subprocess.run(["make", "-Bn", "all"], cwd=REPO, env=environment,
                                        capture_output=True, text=True, check=True)
                self.assertEqual("-march=x86-64-v3" in result.stdout, architecture == "x86_64")


if __name__ == "__main__":
    unittest.main()
