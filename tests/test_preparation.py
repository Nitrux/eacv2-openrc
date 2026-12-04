# SPDX-License-Identifier: BSD-3-Clause
# Copyright 2026 Nitrux Latinoamericana S.C. <hello@nxos.org>

import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

REPO = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('eacv2_nx', REPO / 'libexec/eacv2_nx.py')
app = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(app)


class CacheTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='eacv2-cache-')
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        self.payload = b'example setup bytes'
        self.release = {'sha256': hashlib.sha256(self.payload).hexdigest(), 'url': 'https://example.invalid/setup'}

    def source(self):
        source = self.home / 'setup'
        source.write_bytes(self.payload)
        return source

    def test_snapshot_hash_and_contents(self):
        output = io.BytesIO()
        app.copy_verified(self.source(), output, self.release['sha256'], os.getuid())
        self.assertEqual(output.getvalue(), self.payload)

    def test_rejects_modified_cache_and_wrong_owner(self):
        source = self.source()
        with self.assertRaisesRegex(RuntimeError, 'checksum mismatch'):
            app.copy_verified(source, None, '0' * 64, os.getuid())
        with self.assertRaisesRegex(RuntimeError, 'owned by the caller'):
            app.copy_verified(source, None, self.release['sha256'], os.getuid() + 1)

    def test_rejects_symlinks_and_special_files_without_blocking(self):
        source = self.source()
        link = self.home / 'link'
        link.symlink_to(source)
        with self.assertRaises(OSError):
            app.copy_verified(link, None, self.release['sha256'], os.getuid())
        pipe = self.home / 'pipe'
        os.mkfifo(pipe)
        with self.assertRaisesRegex(RuntimeError, 'regular file'):
            app.copy_verified(pipe, None, self.release['sha256'], os.getuid())

    def test_path_replacement_cannot_change_verified_snapshot(self):
        source = self.source()
        class ReplacingOutput(io.BytesIO):
            def write(inner, chunk):
                replacement = source.with_suffix('.replacement')
                replacement.write_bytes(b'replacement executable')
                os.replace(replacement, source)
                return super().write(chunk)
        output = ReplacingOutput()
        app.copy_verified(source, output, self.release['sha256'], os.getuid())
        self.assertEqual(output.getvalue(), self.payload)
        self.assertNotEqual(source.read_bytes(), output.getvalue())

    def test_download_once_then_reuse_verified_cache(self):
        opener = SimpleNamespace(open=lambda *a, **k: io.BytesIO(self.payload))
        with patch.object(app.urllib.request, 'build_opener', return_value=opener) as download:
            result = app.ensure_cached(self.home, self.release)
            self.assertEqual(result, app.cache_path(self.home))
            self.assertEqual(result.read_bytes(), self.payload)
            self.assertEqual(result.stat().st_mode & 0o777, 0o600)
            app.ensure_cached(self.home, self.release)
            self.assertEqual(download.call_count, 1)

    def test_failed_download_pin_does_not_publish_untrusted_binary(self):
        opener = SimpleNamespace(open=lambda *a, **k: io.BytesIO(b'wrong executable'))
        with patch.object(app.urllib.request, 'build_opener', return_value=opener):
            with self.assertRaisesRegex(RuntimeError, 'checksum mismatch'):
                app.ensure_cached(self.home, self.release)
        self.assertFalse(app.cache_path(self.home).exists())
        self.assertFalse(list(app.cache_path(self.home).parent.glob('.setup-*')))

    def test_https_redirects_cannot_downgrade(self):
        with self.assertRaisesRegex(RuntimeError, 'insecure'):
            app.HttpsOnlyRedirect().redirect_request(None, None, 302, '', {}, 'http://example.invalid/setup')


class LauncherTest(unittest.TestCase):
    def launch(self, authorization):
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(app.os, 'getuid', return_value=1000))
            stack.enter_context(patch.dict(app.os.environ, {}, clear=True))
            stack.enter_context(patch.object(app.Path, 'exists', return_value=False))
            stack.enter_context(patch.object(app.shutil, 'which', return_value='/usr/bin/flatpak'))
            stack.enter_context(patch.object(app.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir='/home/test')))
            stack.enter_context(patch.object(app, 'metadata', return_value={'sha256': 'pin'}))
            cache = stack.enter_context(patch.object(app, 'ensure_cached'))
            auth = stack.enter_context(patch.object(app.subprocess, 'run', return_value=SimpleNamespace(returncode=authorization)))
            execute = stack.enter_context(patch.object(app.os, 'execve'))
            result = app.launch(['--', 'flatpak', 'run', 'com.heroicgameslauncher.hgl'])
            return result, cache, auth, execute

    def test_one_authorization_then_unprivileged_launcher(self):
        _, cache, auth, execute = self.launch(0)
        cache.assert_called_once_with('/home/test', {'sha256': 'pin'})
        auth.assert_called_once_with(['/usr/bin/pkexec', app.HELPER], check=False)
        argv = execute.call_args.args
        self.assertEqual(argv[:2], ('/usr/bin/flatpak', ['/usr/bin/flatpak', 'run', 'com.heroicgameslauncher.hgl']))
        self.assertNotIn('EACV2_NX_PREPARING', argv[2])

    def test_cancelled_or_failed_preparation_never_launches(self):
        for status in (1, 126, 127):
            with self.subTest(status=status), contextlib.redirect_stderr(io.StringIO()):
                result, _, auth, execute = self.launch(status)
                self.assertEqual(result, status)
                auth.assert_called_once()
                execute.assert_not_called()

    def test_refuses_root_launcher(self):
        with patch.object(app.os, 'getuid', return_value=0), self.assertRaisesRegex(RuntimeError, 'desktop user'):
            app.launch(['launcher'])

    def test_helper_rejects_arguments_and_missing_caller(self):
        with self.assertRaisesRegex(RuntimeError, 'does not accept arguments'):
            app.prepare(['--uid=0'])
        with patch.object(app.os, 'getuid', return_value=0), patch.object(app.os, 'geteuid', return_value=0):
            for uid in ('', '0', 'invalid'):
                with patch.dict(app.os.environ, {'PKEXEC_UID': uid}), self.assertRaisesRegex(RuntimeError, 'caller'):
                    app.prepare([])


class InstallationTest(unittest.TestCase):
    def run_installation(self, responses, running=False, busy=False):
        calls = []
        results = iter(responses)
        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            if argv[0] == 'rc-service':
                return SimpleNamespace(returncode=0 if (argv[-1] != 'status' or running) else 3)
            return SimpleNamespace(returncode=next(results))
        with patch.object(app, 'command', return_value='rc-service'), patch.object(app, 'trusted_path'), patch.object(app, 'service_process_running', return_value=busy):
            app.prepare_installation('/root-owned/setup', 1000, Path('/run/example'), run=run)
        return calls

    def test_missing_installation_is_installed_then_started_and_verified(self):
        calls = self.run_installation([9, 0, 0])
        self.assertEqual([call[0] for call in calls], [
            ['/root-owned/setup', 'verify-installation', 'standalone', '--uid=1000'],
            ['rc-service', 'easyanticheat_eos', 'status'],
            ['/root-owned/setup', 'install', 'standalone', '--immutable=0', '--uid=1000'],
            ['rc-service', 'easyanticheat_eos', 'start'],
            ['/root-owned/setup', 'verify-installation', 'standalone', '--uid=1000'],
        ])
        self.assertNotIn('PYTHONPATH', calls[0][1]['env'])
        self.assertEqual(calls[0][1]['env']['EACV2_NX_PREPARING'], '1')

    def test_ready_installation_is_reused(self):
        calls = self.run_installation([0, 0], running=True)
        self.assertEqual([call[0][-1] for call in calls], ['--uid=1000', 'start', '--uid=1000'])

    def test_additional_user_is_authorized_without_stopping_running_service(self):
        calls = self.run_installation([22, 0, 0], running=True)
        self.assertEqual(calls[1][0], ['/root-owned/setup', 'authorizeuser', '--uid=1000'])
        self.assertNotIn('stop', [argument for call in calls for argument in call[0]])

    def test_outdated_installation_is_updated(self):
        calls = self.run_installation([19, 0, 0])
        self.assertEqual(calls[2][0][1], 'install')

    def test_unknown_verification_errors_are_not_ignored(self):
        with self.assertRaisesRegex(RuntimeError, 'unexpected status 1'):
            self.run_installation([1])

    def test_installation_and_final_verification_failures_are_reported(self):
        with self.assertRaisesRegex(RuntimeError, 'installation or authorization failed'):
            self.run_installation([9, 1])
        with self.assertRaisesRegex(RuntimeError, 'installation verification failed'):
            self.run_installation([9, 0, 9])

    def test_idle_listener_is_restarted_for_an_update(self):
        calls = self.run_installation([19, 0, 0], running=True)
        self.assertEqual(calls[2][0], ['rc-service', 'easyanticheat_eos', 'stop'])
        self.assertEqual(calls[3][0][1], 'install')

    def test_active_game_is_not_interrupted_by_an_update(self):
        with self.assertRaisesRegex(RuntimeError, 'serving a game'):
            self.run_installation([19], running=True, busy=True)


class CompatibilityTest(unittest.TestCase):
    def test_installer_operations_defer_activation(self):
        for arguments in (['daemon-reload'], ['enable', 'easyanticheat_eos.socket'],
                          ['--quiet', 'stop', 'easyanticheat_eos.service'], ['stop', 'easyanticheat_eos.*']):
            with self.subTest(arguments=arguments), patch.dict(app.os.environ, {'EACV2_NX_PREPARING': '1'}):
                self.assertEqual(app.installer_control(arguments), 0)

    def test_other_services_and_unknown_operations_are_refused(self):
        for arguments in (['start', 'other.service'], ['restart', 'easyanticheat_eos'],
                          ['--unsupported', 'enable', 'easyanticheat_eos.socket']):
            with self.subTest(arguments=arguments), self.assertRaises(RuntimeError):
                app.installer_control(arguments)

    def test_changes_outside_preparation_are_refused(self):
        with patch.dict(app.os.environ, {}, clear=True), self.assertRaisesRegex(RuntimeError, 'preparation'):
            app.installer_control(['start', 'easyanticheat_eos.socket'])

    def test_policy_only_authorizes_the_fixed_helper_for_active_users(self):
        action = ET.parse(REPO / 'data/org.nitrux.eacv2.prepare.policy').getroot().find('action')
        self.assertEqual(action.find("annotate[@key='org.freedesktop.policykit.exec.path']").text, app.HELPER)
        self.assertEqual(action.find('defaults/allow_active').text, 'auth_admin')
        self.assertEqual(action.find('defaults/allow_inactive').text, 'no')
        self.assertEqual(action.find('defaults/allow_any').text, 'no')

    def test_published_metadata_pin_has_the_expected_source(self):
        release = json.loads((REPO / 'data/setup.json').read_text())
        self.assertEqual(release['architecture'], 'x86_64')
        self.assertTrue(release['url'].startswith('https://modules-cdn.eac-prod.on.epicgames.com/'))
        self.assertEqual(len(release['sha256']), 64)


if __name__ == '__main__':
    unittest.main()
