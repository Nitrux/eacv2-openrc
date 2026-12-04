# SPDX-License-Identifier: BSD-3-Clause
# Copyright 2026 Nitrux Latinoamericana S.C. <hello@nxos.org>
"""Prepare Epic's host service before starting an unprivileged launcher."""

import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.request

METADATA = Path('/usr/share/eacv2-openrc/setup.json')
HELPER = '/usr/libexec/eacv2-nx-prepare'
COMPAT = '/usr/libexec/eacv2-openrc/compat'
RUNTIME = Path('/run/eacv2-nx')
INSTALLED = Path('/usr/local/bin/easyanticheat_eos')
SYSTEM_PATH = '/usr/sbin:/usr/bin:/sbin:/bin'
MAX_SETUP_SIZE = 64 * 1024 * 1024
SETUP_NAME = 'easyanticheat_eos_setup'


def trusted_path(path, executable=False):
    """Only package/root-owned files and directories can affect privileged execution."""
    resolved = Path(path).resolve(strict=True)
    for entry in (resolved, *resolved.parents):
        info = entry.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError(f'Untrusted system path: {entry}')
    if not resolved.is_file() or (executable and not os.access(resolved, os.X_OK)):
        raise RuntimeError(f'Invalid system file: {path}')
    return resolved


def metadata():
    path = trusted_path(METADATA)
    value = json.loads(path.read_text())
    if value.get('architecture') != platform.machine() or platform.machine() != 'x86_64':
        raise RuntimeError('The published EAC setup currently supports x86_64 only.')
    if value.get('url') != ('https://modules-cdn.eac-prod.on.epicgames.com/'
                            'service/linux_x64/easyanticheat_eos_setup'):
        raise RuntimeError('Unexpected EAC download source in package metadata.')
    digest = value.get('sha256', '')
    if len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
        raise RuntimeError('Invalid EAC checksum in package metadata.')
    return value


def cache_path(home):
    return Path(home) / '.local/share/eacv2-nx' / SETUP_NAME


def copy_verified(source, output, digest, owner):
    """Hash the bytes copied from one open FD, never re-open a user-controlled path."""
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != owner:
            raise RuntimeError('The cached EAC installer must be a regular file owned by the caller.')
        if info.st_size <= 0 or info.st_size > MAX_SETUP_SIZE:
            raise RuntimeError('Invalid EAC installer size.')
        checksum = hashlib.sha256()
        total = 0
        while chunk := stream.read(1024 * 1024):
            total += len(chunk)
            if total > MAX_SETUP_SIZE:
                raise RuntimeError('EAC installer exceeds the size limit.')
            checksum.update(chunk)
            if output is not None:
                output.write(chunk)
        if checksum.hexdigest() != digest:
            raise RuntimeError('EAC installer checksum mismatch. The package pin must match Epic’s download.')


class HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith('https://'):
            raise RuntimeError('Refusing an insecure EAC download redirect.')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def ensure_cached(home, release):
    target = cache_path(home)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Serialize downloads from simultaneous launcher invocations.
    fd = os.open(target.parent / 'download.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            copy_verified(target, None, release['sha256'], os.getuid())
            return target
        except (OSError, RuntimeError):
            pass
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix='.setup-', delete=False) as output:
                temporary = Path(output.name)
                # Do not accept a user-configured proxy as the source of a privileged executable.
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), HttpsOnlyRedirect())
                with opener.open(release['url'], timeout=60) as response:
                    total = 0
                    while chunk := response.read(1024 * 1024):
                        total += len(chunk)
                        if total > MAX_SETUP_SIZE:
                            raise RuntimeError('EAC download exceeds the size limit.')
                        output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
            copy_verified(temporary, None, release['sha256'], os.getuid())
            temporary.chmod(0o600)
            os.replace(temporary, target)
            return target
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def launch(arguments):
    if arguments and arguments[0] == '--':
        arguments = arguments[1:]
    if not arguments or arguments == ['--help']:
        print('Usage: eacv2-nx -- LAUNCHER [ARGUMENT ...]')
        return 0 if arguments == ['--help'] else 2
    if os.getuid() == 0:
        raise RuntimeError('Run eacv2-nx as your desktop user, not root.')
    if os.environ.get('FLATPAK_ID') or Path('/.flatpak-info').exists():
        raise RuntimeError('Run eacv2-nx on the host, before launching the Flatpak application.')
    launcher = shutil.which(arguments[0])
    if launcher is None:
        raise RuntimeError(f'Launcher not found: {arguments[0]}')
    release = metadata()
    ensure_cached(pwd.getpwuid(os.getuid()).pw_dir, release)
    # Exactly one privileged operation; the launcher never inherits its credentials.
    result = subprocess.run(['/usr/bin/pkexec', HELPER], check=False)
    if result.returncode != 0:
        print('EAC preparation failed or authorization was cancelled; launcher was not started.', file=sys.stderr)
        return result.returncode if result.returncode > 0 else 1
    environment = os.environ.copy()
    environment['PATH'] = COMPAT + ':' + environment.get('PATH', SYSTEM_PATH)
    libraries = environment.get('LD_LIBRARY_PATH', '')
    environment['LD_LIBRARY_PATH'] = str(RUNTIME / 'lib') + (':' + libraries if libraries else '')
    os.execve(launcher, [launcher, *arguments[1:]], environment)


def root_directory(path, mode):
    if path.is_symlink():
        raise RuntimeError(f'Refusing runtime directory symlink: {path}')
    path.mkdir(mode=mode, exist_ok=True)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise RuntimeError(f'Untrusted runtime directory: {path}')
    path.chmod(mode)


def prepare_library(runtime):
    candidates = (Path('/usr/lib/x86_64-linux-gnu/libelogind.so.0'),
                  Path('/usr/lib/libelogind.so.0'))
    library = next((trusted_path(path) for path in candidates if path.exists()), None)
    if library is None:
        raise RuntimeError('Install libelogind0: EAC needs its socket activation functions.')
    # Check the ABI version that the pinned Epic binary imports, not just symbol names.
    handle = ctypes.CDLL(str(library))
    loader = ctypes.CDLL('libdl.so.2')
    loader.dlvsym.argtypes = (ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p)
    loader.dlvsym.restype = ctypes.c_void_p
    for symbol in (b'sd_listen_fds', b'sd_is_socket_unix', b'sd_notify'):
        if not loader.dlvsym(handle._handle, symbol, b'LIBSYSTEMD_209'):
            raise RuntimeError('The installed elogind library lacks the EAC socket activation ABI.')
    directory = runtime / 'lib'
    root_directory(directory, 0o755)
    alias = directory / 'libsystemd.so.0'
    if alias.exists() and not alias.is_symlink():
        raise RuntimeError('Unexpected file in the private EAC library directory.')
    with tempfile.TemporaryDirectory(prefix='library-', dir=runtime) as temporary:
        replacement = Path(temporary) / alias.name
        replacement.symlink_to(library)
        os.replace(replacement, alias)


def command(name):
    found = shutil.which(name, path=SYSTEM_PATH)
    if found is None:
        raise RuntimeError(f'Required host command is missing: {name}')
    return str(trusted_path(found, executable=True))


def setup_environment(runtime, preparing=False):
    environment = {
        'PATH': COMPAT + ':' + SYSTEM_PATH,
        'LD_LIBRARY_PATH': str(runtime / 'lib'),
        'HOME': str(runtime / 'home'),
        'XDG_CACHE_HOME': str(runtime / 'home/cache'),
        'USER': 'root', 'LOGNAME': 'root', 'LANG': 'C.UTF-8',
    }
    if preparing:
        environment['EACV2_NX_PREPARING'] = '1'
    return environment


def service_process_running():
    executable = str(INSTALLED.resolve())
    for process in Path('/proc').iterdir():
        if not process.name.isdecimal():
            continue
        try:
            target = os.readlink(process / 'exe')
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        if target.removesuffix(' (deleted)') == executable:
            return True
    return False


def prepare_installation(setup, uid, runtime, run=subprocess.run):
    environment = setup_environment(runtime, preparing=True)
    service = command('rc-service')
    def setup_command(*arguments):
        return run([str(setup), *arguments, f'--uid={uid}'], env=environment, cwd=runtime, check=False).returncode
    status = setup_command('verify-installation', 'standalone')
    if status != 0:
        # Replace an idle listener automatically, but do not interrupt an active game.
        if status in (9, 19) and run([service, 'easyanticheat_eos', 'status'], env=environment,
               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False).returncode == 0:
            if service_process_running():
                raise RuntimeError('EAC is serving a game but needs an update. Close games and retry.')
            run([service, 'easyanticheat_eos', 'stop'], env=environment, check=True)
        if status == 22:
            status = setup_command('authorizeuser')
        elif status in (9, 19):
            status = setup_command('install', 'standalone', '--immutable=0')
        else:
            raise RuntimeError(f'EAC verification failed with unexpected status {status}.')
        if status != 0:
            raise RuntimeError(f'EAC installation or authorization failed with status {status}.')
    trusted_path(INSTALLED, executable=True)
    run([service, 'easyanticheat_eos', 'start'], env=environment, check=True)
    status = setup_command('verify-installation', 'standalone')
    if status != 0:
        raise RuntimeError(f'EAC installation verification failed with status {status}.')


def prepare(arguments):
    if arguments:
        raise RuntimeError('The preparation helper does not accept arguments.')
    if os.getuid() != 0 or os.geteuid() != 0:
        raise RuntimeError('The preparation helper requires PolicyKit authorization.')
    caller = os.environ.get('PKEXEC_UID', '')
    if not caller.isdecimal() or int(caller) == 0:
        raise RuntimeError('Missing unprivileged PolicyKit caller.')
    user = pwd.getpwuid(int(caller))
    release = metadata()
    os.umask(0o077)
    root_directory(RUNTIME, 0o755)
    fd = os.open(RUNTIME / 'prepare.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        root_directory(RUNTIME / 'home', 0o700)
        prepare_library(RUNTIME)
        with tempfile.TemporaryDirectory(prefix='setup-', dir=RUNTIME) as temporary:
            snapshot = Path(temporary) / SETUP_NAME
            with snapshot.open('xb') as output:
                copy_verified(cache_path(user.pw_dir), output, release['sha256'], user.pw_uid)
            snapshot.chmod(0o700)
            prepare_installation(snapshot, user.pw_uid, RUNTIME)
    return 0


def installer_control(arguments):
    """Narrow compatibility interface; installation defers activation to the helper."""
    if arguments == ['--version']:
        print('systemd 249 (EAC installer compatibility for OpenRC)')
        return 0
    quiet = False
    values = []
    for value in arguments:
        if value in ('--quiet', '-q'):
            quiet = True
        elif value in ('--now', '--no-reload', '--no-block'):
            continue
        elif value.startswith('-'):
            raise RuntimeError(f'Unsupported EAC installer option: {value}')
        else:
            values.append(value)
    if values == ['daemon-reload']:
        return 0
    if len(values) < 2:
        raise RuntimeError('Unsupported EAC installer command.')
    verb, *units = values
    if any(unit not in ('easyanticheat_eos', 'easyanticheat_eos.service',
                        'easyanticheat_eos.socket', 'easyanticheat_eos.*') for unit in units):
        raise RuntimeError('Only the EAC service can be managed by this adapter.')
    if verb not in ('start', 'stop', 'enable', 'disable', 'is-enabled', 'is-active'):
        raise RuntimeError(f'Unsupported EAC installer operation: {verb}')
    if os.environ.get('EACV2_NX_PREPARING') == '1':
        if verb in ('is-enabled', 'is-active') and not quiet:
            print('enabled' if verb == 'is-enabled' else 'active')
        return 0
    # Outside the preparation transaction, do not expose privileged operations.
    if verb not in ('is-enabled', 'is-active'):
        raise RuntimeError('Run service changes through eacv2-nx preparation.')
    result = subprocess.run([command('rc-service'), 'easyanticheat_eos', 'status'],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    if not quiet:
        print(('enabled' if verb == 'is-enabled' else 'active') if result.returncode == 0 else 'inactive')
    return 0 if result.returncode == 0 else 1


def main(function):
    try:
        return function(sys.argv[1:])
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f'eacv2-nx: {error}', file=sys.stderr)
        return 1
