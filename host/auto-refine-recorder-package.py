#!/usr/bin/env python3
"""AutoRefineMacRecorder package verification and installation check.

    auto-refine-recorder-package.py fetch --lock guest/auto-refine-mac-recorder.lock.json \
        (--platform darwin-arm64 | --uname "Darwin arm64") --output OUT [--archive FILE]
    auto-refine-recorder-package.py verify-installed --lock guest/auto-refine-mac-recorder.lock.json \
        [--app-dir DIR]
"""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import plistlib
import re
import stat
import struct
import sys
import tempfile
import urllib.parse
import urllib.request
import zipfile

MAX_ARCHIVE = 128 * 1024 * 1024
MAX_EXECUTABLE = 128 * 1024 * 1024
PLATFORMS = ('darwin-arm64',)
UNAMES = {('Darwin', 'arm64'): 'darwin-arm64'}
MACHO_MAGIC_64 = 0xFEEDFACF
MACHO_ARM64 = 0x0100000C
PIN_FIELDS = {'url', 'sha256', 'executableSha256'}
LOCK_FIELDS = {'schemaVersion', 'repository', 'version', 'bundleId', 'platforms'}
HEX64 = re.compile(r'[0-9a-f]{64}')
VERSION = re.compile(r'\d+\.\d+\.\d+(?:-[0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)?')
ASSET_HOSTS = ('github.com', 'release-assets.githubusercontent.com', 'objects.githubusercontent.com')
APP_BUNDLE = 'AutoRefineMacRecorder.app'
INFO_PLIST_REL = APP_BUNDLE + '/Contents/Info.plist'
EXECUTABLE_REL = APP_BUNDLE + '/Contents/MacOS/AutoRefineMacRecorder'


def release_url(repository, version, platform='darwin-arm64'):
    if platform != 'darwin-arm64':
        raise ValueError('unknown AutoRefineMacRecorder platform %s' % platform)
    return 'https://github.com/%s/releases/download/v%s/AutoRefineMacRecorder-macos-arm64.zip' % (repository, version)


def platform_of(uname):
    """The platform of `uname -sm` output, such as 'Darwin arm64'."""
    parts = tuple(uname.split())
    if parts not in UNAMES:
        raise ValueError('no AutoRefineMacRecorder platform for %r' % uname)
    return UNAMES[parts]


def read_lock(path):
    lock = json.loads(Path(path).read_text())
    if type(lock) is not dict or set(lock) != LOCK_FIELDS or type(lock['schemaVersion']) is not int or lock['schemaVersion'] != 1:
        raise ValueError('invalid AutoRefineMacRecorder lock fields')
    if not isinstance(lock['repository'], str) or not re.fullmatch(r'[A-Za-z0-9-]+/[A-Za-z0-9._-]+', lock['repository']):
        raise ValueError('invalid AutoRefineMacRecorder repository')
    if not isinstance(lock['version'], str) or not VERSION.fullmatch(lock['version']):
        raise ValueError('invalid AutoRefineMacRecorder version')
    if not isinstance(lock['bundleId'], str) or not re.fullmatch(r'[A-Za-z0-9._-]+', lock['bundleId']):
        raise ValueError('invalid AutoRefineMacRecorder bundleId')
    if type(lock['platforms']) is not dict or set(lock['platforms']) != set(PLATFORMS):
        raise ValueError('AutoRefineMacRecorder lock must name platforms: %s' % ', '.join(PLATFORMS))
    for platform, pin in lock['platforms'].items():
        if type(pin) is not dict or set(pin) != PIN_FIELDS:
            raise ValueError('AutoRefineMacRecorder %s pin must name url, sha256 and executableSha256' % platform)
        if pin['url'] != release_url(lock['repository'], lock['version'], platform):
            raise ValueError('AutoRefineMacRecorder %s URL is not the pinned release asset' % platform)
        if not isinstance(pin['sha256'], str) or not HEX64.fullmatch(pin['sha256']):
            raise ValueError('invalid AutoRefineMacRecorder %s SHA-256' % platform)
        if not isinstance(pin['executableSha256'], str) or not HEX64.fullmatch(pin['executableSha256']):
            raise ValueError('invalid AutoRefineMacRecorder %s executable SHA-256' % platform)
    return lock


def check_executable(header, platform='darwin-arm64'):
    if platform != 'darwin-arm64':
        raise ValueError('unknown AutoRefineMacRecorder platform %s' % platform)
    if len(header) < 8 or struct.unpack('<II', header[:8]) != (MACHO_MAGIC_64, MACHO_ARM64):
        raise ValueError('AutoRefineMacRecorder is not a Mach-O arm64 executable')


def _validate_zip_path(name):
    if not name or name.startswith('/') or '\\' in name or '\x00' in name:
        raise ValueError('unsafe archive entry path: %r' % name)
    raw_parts = name.rstrip('/').split('/')
    if any(part in ('', '.', '..') for part in raw_parts):
        raise ValueError('path traversal or empty component in archive entry: %r' % name)
    if raw_parts[0] != APP_BUNDLE:
        raise ValueError('archive entry outside %s: %r' % (APP_BUNDLE, name))
    return raw_parts


def _validate_symlink(parts, target):
    if not target or target.startswith('/') or '\x00' in target or '\\' in target:
        raise ValueError('unsafe symlink target %r for %s' % (target, '/'.join(parts)))
    resolved = list(parts[:-1])
    for segment in target.split('/'):
        if segment in ('', '.'):
            continue
        if segment == '..':
            if len(resolved) <= 1:
                raise ValueError('symlink escapes %s: %s -> %s' % (APP_BUNDLE, '/'.join(parts), target))
            resolved.pop()
        else:
            resolved.append(segment)
    if not resolved or resolved[0] != APP_BUNDLE:
        raise ValueError('symlink resolves outside %s: %s -> %s' % (APP_BUNDLE, '/'.join(parts), target))


def inspect_archive(data, platform='darwin-arm64', bundle_id=None):
    """Verify the zip structure, Info.plist bundleId, and Mach-O arm64 executable; return executable SHA-256."""
    if platform != 'darwin-arm64':
        raise ValueError('unknown AutoRefineMacRecorder platform %s' % platform)
    if len(data) > MAX_ARCHIVE:
        raise ValueError('AutoRefineMacRecorder archive exceeds %d bytes' % MAX_ARCHIVE)
    with zipfile.ZipFile(io.BytesIO(data), mode='r') as archive:
        entries = {}
        for info in archive.infolist():
            parts = _validate_zip_path(info.filename)
            normalized = '/'.join(parts)
            mode = (info.external_attr >> 16) & 0o170000
            if stat.S_ISLNK(mode):
                target = archive.read(info).decode('utf-8', errors='strict')
                _validate_symlink(parts, target)
            elif not info.is_dir():
                entries[normalized] = info
        if INFO_PLIST_REL not in entries:
            raise ValueError('archive missing %s' % INFO_PLIST_REL)
        if EXECUTABLE_REL not in entries:
            raise ValueError('archive missing %s' % EXECUTABLE_REL)
        plist_data = archive.read(entries[INFO_PLIST_REL])
        plist = plistlib.loads(plist_data)
        actual_bundle_id = plist.get('CFBundleIdentifier')
        if bundle_id is not None and actual_bundle_id != bundle_id:
            raise ValueError('AutoRefineMacRecorder Info.plist CFBundleIdentifier is %r, expected %r' % (actual_bundle_id, bundle_id))
        exe_info = entries[EXECUTABLE_REL]
        if exe_info.file_size > MAX_EXECUTABLE:
            raise ValueError('AutoRefineMacRecorder executable exceeds %d bytes' % MAX_EXECUTABLE)
        executable = archive.read(exe_info)
        if len(executable) != exe_info.file_size:
            raise ValueError('AutoRefineMacRecorder executable size mismatch')
        check_executable(executable[:8], platform)
        return hashlib.sha256(executable).hexdigest()


def download(url, opener=urllib.request.urlopen):
    request = urllib.request.Request(url, headers={'User-Agent': 'pilot-images-auto-refine-recorder'})
    with opener(request, timeout=120) as stream:
        final = urllib.parse.urlsplit(stream.geturl())
        if final.scheme != 'https' or final.hostname not in ASSET_HOSTS:
            raise ValueError('AutoRefineMacRecorder download redirected outside the release asset hosts')
        data = stream.read(MAX_ARCHIVE + 1)
        if len(data) > MAX_ARCHIVE:
            raise ValueError('AutoRefineMacRecorder download exceeds %d bytes' % MAX_ARCHIVE)
        return data


def fetch(lock_path, platform, output, local_archive=None, opener=urllib.request.urlopen):
    lock = read_lock(lock_path)
    if platform not in PLATFORMS:
        raise ValueError('unknown AutoRefineMacRecorder platform %s' % platform)
    pin = lock['platforms'][platform]
    if local_archive:
        with Path(local_archive).open('rb') as stream:
            data = stream.read(MAX_ARCHIVE + 1)
        if len(data) > MAX_ARCHIVE:
            raise ValueError('AutoRefineMacRecorder archive exceeds %d bytes' % MAX_ARCHIVE)
    else:
        data = download(pin['url'], opener)
    digest = hashlib.sha256(data).hexdigest()
    if digest != pin['sha256']:
        raise ValueError('AutoRefineMacRecorder %s archive hashes to %s, the lock pins %s' % (platform, digest, pin['sha256']))
    executable = inspect_archive(data, platform, bundle_id=lock['bundleId'])
    if executable != pin['executableSha256']:
        raise ValueError('AutoRefineMacRecorder %s executable hashes to %s, the lock pins %s' % (platform, executable, pin['executableSha256']))
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as temporary:
        temporary.write(data)
        temporary.flush()
        os.fsync(temporary.fileno())
        staged = Path(temporary.name)
    try:
        os.replace(staged, output)
    finally:
        staged.unlink(missing_ok=True)
    return {
        'version': lock['version'],
        'platform': platform,
        'bundleId': lock['bundleId'],
        'sha256': digest,
        'executableSha256': executable,
        'source': 'pinned',
    }


def default_app_dir():
    return Path.home() / 'Library/Application Support/AutoRefine'


def verify_installed(lock_path, app_dir=None):
    """Verify installed AutoRefineMacRecorder.app and package.json against the lock."""
    lock = read_lock(lock_path)
    pin = lock['platforms']['darwin-arm64']
    root = Path(app_dir) if app_dir is not None else default_app_dir()
    app = root / APP_BUNDLE
    pkg_path = root / 'package.json'

    if not app.is_dir() or app.is_symlink():
        return False, ['FAIL  missing app bundle at %s' % app]
    plist_path = app / 'Contents/Info.plist'
    if not plist_path.is_file() or plist_path.is_symlink():
        return False, ['FAIL  missing Info.plist at %s' % plist_path]
    plist = plistlib.loads(plist_path.read_bytes())
    bundle_id = plist.get('CFBundleIdentifier')
    if bundle_id != lock['bundleId']:
        return False, ['FAIL  CFBundleIdentifier is %r, lock pins %r' % (bundle_id, lock['bundleId'])]

    exe_path = app / 'Contents/MacOS/AutoRefineMacRecorder'
    if not exe_path.is_file() or exe_path.is_symlink():
        return False, ['FAIL  missing executable at %s' % exe_path]
    exe_bytes = exe_path.read_bytes()
    try:
        check_executable(exe_bytes[:8], 'darwin-arm64')
    except ValueError as error:
        return False, ['FAIL  %s' % error]
    exe_sha = hashlib.sha256(exe_bytes).hexdigest()
    if exe_sha != pin['executableSha256']:
        return False, ['FAIL  executable SHA-256 is %s, lock pins %s' % (exe_sha, pin['executableSha256'])]

    if not pkg_path.is_file() or pkg_path.is_symlink():
        return False, ['FAIL  missing package.json at %s' % pkg_path]
    try:
        pkg = json.loads(pkg_path.read_text())
    except (OSError, ValueError) as error:
        return False, ['FAIL  invalid package.json at %s: %s' % (pkg_path, error)]

    expected_pkg = {
        'version': lock['version'],
        'platform': 'darwin-arm64',
        'bundleId': lock['bundleId'],
        'sha256': pin['sha256'],
        'executableSha256': pin['executableSha256'],
        'source': 'pinned',
    }
    if type(pkg) is not dict or pkg != expected_pkg:
        return False, ['FAIL  package.json does not match lock (%s)' % pkg_path]

    return True, ['PASS  AutoRefineMacRecorder %s (%s) matches lock and package.json' % (lock['version'], exe_sha[:12])]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='action', required=True)

    p_fetch = sub.add_parser('fetch', help='Fetch and verify AutoRefineMacRecorder archive against lock')
    p_fetch.add_argument('--lock', type=Path, required=True)
    which = p_fetch.add_mutually_exclusive_group(required=True)
    which.add_argument('--platform', choices=PLATFORMS)
    which.add_argument('--uname', help="Guest's `uname -sm` output")
    p_fetch.add_argument('--output', type=Path, required=True)
    p_fetch.add_argument('--archive', type=Path)

    p_verify = sub.add_parser('verify-installed', help='Verify installed AutoRefineMacRecorder.app against lock')
    p_verify.add_argument('--lock', type=Path, required=True)
    p_verify.add_argument('--app-dir', type=Path, default=None)

    args = parser.parse_args(argv)
    try:
        if args.action == 'fetch':
            platform = args.platform or platform_of(args.uname)
            print(json.dumps(fetch(args.lock, platform, args.output, args.archive)))
        else:
            ok, lines = verify_installed(args.lock, args.app_dir)
            for line in lines:
                print(line)
            return 0 if ok else 1
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile, plistlib.InvalidFileException) as error:
        if args.action == 'verify-installed':
            print('FAIL  %s' % error)
            return 1
        sys.exit('auto-refine-recorder: %s' % error)
    return 0


if __name__ == '__main__':
    sys.exit(main())
