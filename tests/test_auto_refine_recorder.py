"""AutoRefineMacRecorder in macOS images: lockfiles, package tool, phase 59, build-base,
acceptance checks, and update-software integration.

Fixture-only: nothing here reaches the network, a VM, real /Applications, or /tmp/payload.
"""
import ast
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import re
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import zipfile

REPO = Path(__file__).resolve().parents[1]
MACOS = ('macos26', 'macos27')
LOCK = 'guest/auto-refine-mac-recorder.lock.json'
PHASE = 'guest/59-auto-refine-mac-recorder-install.zsh'
PACKAGE_SCRIPT = 'host/auto-refine-recorder-package.py'
REPOSITORY = 'WeZZard/auto-refine'
BUNDLE_ID = 'com.wezzard-design.auto-refine.mac.recorder'
ARCHIVE_ASSET = 'AutoRefineMacRecorder-macos-arm64.zip'
SEMVER_RE = re.compile(r'^\d+\.\d+\.\d+(?:-[0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)?$')
SHA256_RE = re.compile(r'^[0-9a-f]{64}$')


def load(name, path):
    """Load a Python module from a repository-relative path."""
    spec = importlib.util.spec_from_file_location(name, REPO / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sha(data):
    """Return the lowercase SHA-256 hex digest of bytes."""
    return hashlib.sha256(data).hexdigest()


def arm64_macho(body=bytes(64)):
    """Build minimal Mach-O arm64 executable bytes."""
    return struct.pack('<II', 0xFEEDFACF, 0x0100000C) + body


def info_plist_bytes(bundle_id=BUNDLE_ID, include_bundle_id=True, fmt=plistlib.FMT_XML):
    """Build Info.plist bytes for AutoRefineMacRecorder.app."""
    payload = {'CFBundleName': 'AutoRefineMacRecorder', 'CFBundleVersion': '1'}
    if include_bundle_id:
        payload['CFBundleIdentifier'] = bundle_id
    return plistlib.dumps(payload, fmt=fmt)


def build_zip(entries):
    """Build an in-memory .zip from (name, data, mode, kind) tuples."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data, mode, kind in entries:
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            if kind == 'dir':
                info.external_attr = ((stat.S_IFDIR | mode) << 16) | 0x10
                zf.writestr(info, b'')
            elif kind == 'symlink':
                info.external_attr = (stat.S_IFLNK | mode) << 16
                raw = data.encode('utf-8') if isinstance(data, str) else data
                zf.writestr(info, raw)
            else:
                info.external_attr = (stat.S_IFREG | mode) << 16
                zf.writestr(info, data)
    return buf.getvalue()


def app_zip(bundle_id=BUNDLE_ID, exe_bytes=None, plist_data=None, extra_entries=None,
            include_dirs=True, include_plist=True, include_exe=True):
    """Build a valid AutoRefineMacRecorder.app zip archive and return (zip_bytes, exe_bytes)."""
    exe = arm64_macho() if exe_bytes is None else exe_bytes
    plist = info_plist_bytes(bundle_id) if plist_data is None else plist_data
    entries = []
    if include_dirs:
        entries.extend([
            ('AutoRefineMacRecorder.app/', b'', 0o755, 'dir'),
            ('AutoRefineMacRecorder.app/Contents/', b'', 0o755, 'dir'),
            ('AutoRefineMacRecorder.app/Contents/MacOS/', b'', 0o755, 'dir'),
        ])
    if include_plist:
        entries.append(('AutoRefineMacRecorder.app/Contents/Info.plist', plist, 0o644, 'file'))
    if include_exe:
        entries.append(('AutoRefineMacRecorder.app/Contents/MacOS/AutoRefineMacRecorder', exe, 0o755, 'file'))
    if extra_entries:
        entries.extend(extra_entries)
    return build_zip(entries), exe


def release_url(version, repository=REPOSITORY):
    """Return the expected GitHub release asset URL for a version."""
    return f'https://github.com/{repository}/releases/download/v{version}/{ARCHIVE_ASSET}'


def pinned_lock(version='0.2.0', archive_sha='a' * 64, exe_sha='b' * 64,
                repository=REPOSITORY, bundle_id=BUNDLE_ID, url=None):
    """Build a lock dict matching the auto-refine-mac-recorder schema."""
    return {
        'schemaVersion': 1,
        'repository': repository,
        'version': version,
        'bundleId': bundle_id,
        'platforms': {
            'darwin-arm64': {
                'url': release_url(version, repository) if url is None else url,
                'sha256': archive_sha,
                'executableSha256': exe_sha,
            },
        },
    }


def package_record(version='0.2.0', archive_sha='a' * 64, exe_sha='b' * 64,
                   bundle_id=BUNDLE_ID, platform='darwin-arm64', source='pinned'):
    """Build a package metadata dict matching auto-refine-recorder-package.py fetch output."""
    return {
        'version': version,
        'platform': platform,
        'bundleId': bundle_id,
        'sha256': archive_sha,
        'executableSha256': exe_sha,
        'source': source,
    }


class LockTests(unittest.TestCase):
    def setUp(self):
        self.package = load('auto_refine_recorder_package', PACKAGE_SCRIPT)

    def write_lock(self, directory, lock_obj):
        path = Path(directory) / 'lock.json'
        path.write_text(json.dumps(lock_obj))
        return path

    def read_synthetic(self, lock_obj):
        with tempfile.TemporaryDirectory() as directory:
            return self.package.read_lock(self.write_lock(directory, lock_obj))

    def test_every_macos_line_carries_the_same_lock(self):
        reference = (REPO / 'images/macos26' / LOCK).read_bytes()
        for line in MACOS:
            with self.subTest(line=line):
                self.assertEqual((REPO / 'images' / line / LOCK).read_bytes(), reference)

    def test_committed_lock_matches_schema_and_reads(self):
        lock_path = REPO / 'images/macos26' / LOCK
        raw = json.loads(lock_path.read_text())
        self.assertEqual(set(raw.keys()), {'schemaVersion', 'repository', 'version', 'bundleId', 'platforms'})
        self.assertIs(type(raw['schemaVersion']), int)
        self.assertEqual(raw['schemaVersion'], 1)
        self.assertEqual(raw['repository'], REPOSITORY)
        self.assertIsInstance(raw['version'], str)
        self.assertRegex(raw['version'], SEMVER_RE)
        self.assertEqual(raw['bundleId'], BUNDLE_ID)
        self.assertEqual(list(raw['platforms'].keys()), ['darwin-arm64'])

        pin = raw['platforms']['darwin-arm64']
        self.assertEqual(set(pin.keys()), {'url', 'sha256', 'executableSha256'})
        self.assertEqual(pin['url'], release_url(raw['version']))
        self.assertRegex(pin['sha256'], SHA256_RE)
        self.assertRegex(pin['executableSha256'], SHA256_RE)

        parsed = self.package.read_lock(lock_path)
        self.assertEqual(parsed, raw)

    def test_semver_and_prerelease_versions_validate(self):
        for valid in ('0.2.0', '0.2.0-1', '0.2.0-rc.3', '1.2.3-alpha.1.beta'):
            with self.subTest(valid=valid):
                self.assertEqual(self.read_synthetic(pinned_lock(valid))['version'], valid)

        for invalid in ('0.2', 'v0.2.0', '0.2.0-', '0.2.0-rc..3', 'latest', '', None, 123):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.read_synthetic(pinned_lock(invalid, url=release_url('0.2.0')))

    def test_malformed_locks_are_refused(self):
        wrong_schema = pinned_lock()
        wrong_schema['schemaVersion'] = 2

        string_schema = pinned_lock()
        string_schema['schemaVersion'] = '1'

        null_schema = pinned_lock()
        null_schema['schemaVersion'] = None

        foreign_url = pinned_lock(url='https://example.test/AutoRefineMacRecorder-macos-arm64.zip')
        http_url = pinned_lock(url=release_url('0.2.0').replace('https://', 'http://'))
        wrong_tag_url = pinned_lock(url=f'https://github.com/{REPOSITORY}/releases/download/0.2.0/{ARCHIVE_ASSET}')
        wrong_asset_url = pinned_lock(url=f'https://github.com/{REPOSITORY}/releases/download/v0.2.0/Other.zip')
        mismatched_version_url = pinned_lock('0.2.0', url=release_url('0.2.1'))

        upper_sha = pinned_lock(archive_sha='A' * 64)
        short_sha = pinned_lock(archive_sha='abc')
        nonhex_exe = pinned_lock(exe_sha='g' * 64)
        null_exe = pinned_lock(exe_sha=None)

        extra_platform = pinned_lock()
        extra_platform['platforms']['linux-arm64'] = dict(extra_platform['platforms']['darwin-arm64'])

        missing_platform = pinned_lock()
        del missing_platform['platforms']['darwin-arm64']

        missing_exe_field = pinned_lock()
        del missing_exe_field['platforms']['darwin-arm64']['executableSha256']

        extra_pin_field = pinned_lock()
        extra_pin_field['platforms']['darwin-arm64']['extra'] = 'x'

        extra_top = dict(pinned_lock(), note='x')

        empty_bundle = pinned_lock(bundle_id='')
        missing_bundle = pinned_lock()
        del missing_bundle['bundleId']

        empty_repo = pinned_lock(repository='')
        missing_repo = pinned_lock()
        del missing_repo['repository']

        cases = {
            'wrong schemaVersion': wrong_schema,
            'string schemaVersion': string_schema,
            'null schemaVersion': null_schema,
            'foreign URL': foreign_url,
            'http URL': http_url,
            'wrong tag URL': wrong_tag_url,
            'wrong asset URL': wrong_asset_url,
            'mismatched version URL': mismatched_version_url,
            'uppercase sha256': upper_sha,
            'short sha256': short_sha,
            'non-hex executableSha256': nonhex_exe,
            'null executableSha256': null_exe,
            'extra platform': extra_platform,
            'missing platform': missing_platform,
            'missing executableSha256': missing_exe_field,
            'extra pin field': extra_pin_field,
            'extra top-level field': extra_top,
            'empty bundleId': empty_bundle,
            'missing bundleId': missing_bundle,
            'empty repository': empty_repo,
            'missing repository': missing_repo,
            'list root': [],
        }
        for name, bad in cases.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.read_synthetic(bad)

        with tempfile.TemporaryDirectory() as directory:
            broken = Path(directory) / 'broken.json'
            broken.write_text('{not json')
            with self.assertRaises(ValueError):
                self.package.read_lock(broken)

    def test_platform_of_maps_darwin_arm64_only(self):
        self.assertEqual(self.package.platform_of('Darwin arm64'), 'darwin-arm64')
        self.assertEqual(self.package.platform_of('Darwin arm64\n'), 'darwin-arm64')
        for unsupported in ('Darwin x86_64', 'Linux aarch64', 'Linux x86_64', '', 'Darwin'):
            with self.subTest(uname=unsupported), self.assertRaises(ValueError):
                self.package.platform_of(unsupported)


class PackageScriptTests(unittest.TestCase):
    def setUp(self):
        self.package = load('auto_refine_recorder_package', PACKAGE_SCRIPT)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data) if isinstance(data, bytes) else path.write_text(data)
        return path

    def make_installed(self, app_dir, lock_obj, exe_bytes=None, bundle_id=BUNDLE_ID,
                       include_app=True, include_plist=True, include_exe=True,
                       include_package=True, pkg_overrides=None, raw_package_text=None):
        exe = arm64_macho() if exe_bytes is None else exe_bytes
        app_dir = Path(app_dir)
        app_dir.mkdir(parents=True, exist_ok=True)
        if include_app:
            contents = app_dir / 'AutoRefineMacRecorder.app/Contents'
            (contents / 'MacOS').mkdir(parents=True, exist_ok=True)
            if include_plist:
                (contents / 'Info.plist').write_bytes(info_plist_bytes(bundle_id))
            if include_exe:
                exe_path = contents / 'MacOS/AutoRefineMacRecorder'
                exe_path.write_bytes(exe)
                exe_path.chmod(0o755)
        if include_package:
            pkg_path = app_dir / 'package.json'
            if raw_package_text is not None:
                pkg_path.write_text(raw_package_text)
            else:
                pin = lock_obj['platforms']['darwin-arm64']
                pkg = package_record(
                    version=lock_obj['version'],
                    archive_sha=pin['sha256'],
                    exe_sha=pin['executableSha256'],
                    bundle_id=lock_obj['bundleId'],
                )
                if pkg_overrides:
                    pkg.update(pkg_overrides)
                pkg_path.write_text(json.dumps(pkg) + '\n')
        return app_dir

    def test_package_script_is_executable_and_stdlib_only(self):
        script = REPO / PACKAGE_SCRIPT
        mode = stat.S_IMODE(script.stat().st_mode)
        self.assertIn(mode, (0o755, 0o775), f'unexpected mode {oct(mode)}')

        if hasattr(sys, 'stdlib_module_names'):
            tree = ast.parse(script.read_text(), filename=str(script))
            stdlib = sys.stdlib_module_names | set(sys.builtin_module_names)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertIn(alias.name.split('.')[0], stdlib)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertIn(node.module.split('.')[0], stdlib)

        proc = subprocess.run([sys.executable, '-I', str(script), '--help'], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_inspect_archive_accepts_valid_bundles_and_internal_symlinks(self):
        raw_zip, exe = app_zip()
        self.assertEqual(self.package.inspect_archive(raw_zip, 'darwin-arm64', bundle_id=BUNDLE_ID), sha(exe))
        self.assertEqual(self.package.inspect_archive(raw_zip), sha(exe))

        no_dir_zip, exe2 = app_zip(include_dirs=False)
        self.assertEqual(self.package.inspect_archive(no_dir_zip, 'darwin-arm64', bundle_id=BUNDLE_ID), sha(exe2))

        binary_plist_zip, exe3 = app_zip(plist_data=info_plist_bytes(fmt=plistlib.FMT_BINARY))
        self.assertEqual(self.package.inspect_archive(binary_plist_zip, 'darwin-arm64', bundle_id=BUNDLE_ID), sha(exe3))

        rel_link_zip, exe4 = app_zip(extra_entries=[
            ('AutoRefineMacRecorder.app/Contents/Resources/', b'', 0o755, 'dir'),
            ('AutoRefineMacRecorder.app/Contents/Resources/InfoLink', '../Info.plist', 0o777, 'symlink'),
        ])
        self.assertEqual(self.package.inspect_archive(rel_link_zip, 'darwin-arm64', bundle_id=BUNDLE_ID), sha(exe4))

    def test_inspect_archive_rejects_unsafe_paths_symlinks_metadata_and_binaries(self):
        with self.assertRaises((ValueError, zipfile.BadZipFile)):
            self.package.inspect_archive(b'not a zip archive', 'darwin-arm64', bundle_id=BUNDLE_ID)

        valid_zip, _ = app_zip()
        with self.assertRaises(ValueError):
            self.package.inspect_archive(valid_zip, 'linux-arm64', bundle_id=BUNDLE_ID)

        bad_archives = {
            'leading slash': build_zip([
                ('/AutoRefineMacRecorder.app/Contents/Info.plist', info_plist_bytes(), 0o644, 'file'),
                ('/AutoRefineMacRecorder.app/Contents/MacOS/AutoRefineMacRecorder', arm64_macho(), 0o755, 'file'),
            ]),
            'dotdot traversal': app_zip(extra_entries=[
                ('AutoRefineMacRecorder.app/Contents/../evil', b'x', 0o644, 'file'),
            ])[0],
            'backslash entry': app_zip(extra_entries=[
                ('AutoRefineMacRecorder.app\\Contents\\evil', b'x', 0o644, 'file'),
            ])[0],
            'outside top-level sibling': app_zip(extra_entries=[
                ('README.txt', b'hi', 0o644, 'file'),
            ])[0],
            'outside other app': app_zip(extra_entries=[
                ('Other.app/Contents/Info.plist', info_plist_bytes(), 0o644, 'file'),
            ])[0],
            'escaping relative symlink': app_zip(extra_entries=[
                ('AutoRefineMacRecorder.app/Contents/Resources/escape', '../../../outside', 0o777, 'symlink'),
            ])[0],
            'top-level escaping symlink': app_zip(extra_entries=[
                ('AutoRefineMacRecorder.app/escape', '../outside', 0o777, 'symlink'),
            ])[0],
            'absolute symlink': app_zip(extra_entries=[
                ('AutoRefineMacRecorder.app/Contents/Resources/abs', '/etc/passwd', 0o777, 'symlink'),
            ])[0],
            'missing Info.plist': app_zip(include_plist=False)[0],
            'malformed Info.plist': app_zip(plist_data=b'not a plist')[0],
            'Info.plist missing bundle id': app_zip(plist_data=info_plist_bytes(include_bundle_id=False))[0],
            'Info.plist wrong bundle id': app_zip(bundle_id='com.example.wrong')[0],
            'missing executable': app_zip(include_exe=False)[0],
            'x86_64 Mach-O': app_zip(exe_bytes=struct.pack('<II', 0xFEEDFACF, 0x01000007) + bytes(64))[0],
            'fat Mach-O': app_zip(exe_bytes=struct.pack('>II', 0xCAFEBABE, 2) + bytes(64))[0],
            'ELF executable': app_zip(exe_bytes=b'\x7fELF\x02\x01' + bytes(12) + struct.pack('<H', 183) + bytes(64))[0],
            'shell script': app_zip(exe_bytes=b'#!/bin/sh\necho hi\n')[0],
            'truncated header': app_zip(exe_bytes=b'\xcf\xfa\xed\xfe')[0],
        }
        for name, data in bad_archives.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.package.inspect_archive(data, 'darwin-arm64', bundle_id=BUNDLE_ID)

    def test_fetch_verifies_pin_and_writes_atomically_from_archive(self):
        for version in ('0.2.0', '0.2.0-rc.3'):
            with self.subTest(version=version):
                data, exe = app_zip()
                lock = self.write(f'lock-{version}.json', json.dumps(
                    pinned_lock(version=version, archive_sha=sha(data), exe_sha=sha(exe))
                ))
                archive_path = self.write(f'local-{version}.zip', data)
                out = self.root / f'out-{version}.zip'
                meta = self.package.fetch(lock, 'darwin-arm64', out, local_archive=archive_path)
                self.assertEqual(meta, package_record(version=version, archive_sha=sha(data), exe_sha=sha(exe)))
                self.assertEqual(out.read_bytes(), data)

    def test_fetch_leaves_no_output_on_hash_or_metadata_mismatch(self):
        data, exe = app_zip()
        archive_path = self.write('archive.zip', data)

        wrong_archive_lock = self.write('wrong-archive.json', json.dumps(
            pinned_lock(archive_sha='0' * 64, exe_sha=sha(exe))
        ))
        wrong_exe_lock = self.write('wrong-exe.json', json.dumps(
            pinned_lock(archive_sha=sha(data), exe_sha='0' * 64)
        ))

        bad_bundle_data, bad_bundle_exe = app_zip(bundle_id='com.example.wrong')
        bad_bundle_archive = self.write('bad-bundle.zip', bad_bundle_data)
        bad_bundle_lock = self.write('bad-bundle.json', json.dumps(
            pinned_lock(archive_sha=sha(bad_bundle_data), exe_sha=sha(bad_bundle_exe))
        ))

        escaping_data, escaping_exe = app_zip(extra_entries=[
            ('AutoRefineMacRecorder.app/escape', '../outside', 0o777, 'symlink'),
        ])
        escaping_archive = self.write('escaping.zip', escaping_data)
        escaping_lock = self.write('escaping.json', json.dumps(
            pinned_lock(archive_sha=sha(escaping_data), exe_sha=sha(escaping_exe))
        ))

        cases = (
            ('archive sha mismatch', wrong_archive_lock, archive_path),
            ('executable sha mismatch', wrong_exe_lock, archive_path),
            ('bundleId mismatch', bad_bundle_lock, bad_bundle_archive),
            ('escaping symlink', escaping_lock, escaping_archive),
        )
        for idx, (name, lock_file, local_zip) in enumerate(cases):
            with self.subTest(name=name):
                out_dir = self.root / f'fail-{idx}'
                out_dir.mkdir()
                out = out_dir / 'out.zip'
                with self.assertRaises(ValueError):
                    self.package.fetch(lock_file, 'darwin-arm64', out, local_archive=local_zip)
                self.assertEqual(list(out_dir.iterdir()), [])

    def test_fetch_validates_redirect_hosts_and_https(self):
        data, exe = app_zip()
        expected_url = release_url('0.2.0')
        lock = self.write('lock.json', json.dumps(pinned_lock(archive_sha=sha(data), exe_sha=sha(exe))))
        seen_urls = []

        class Response(io.BytesIO):
            def __init__(self, final_url):
                super().__init__(data)
                self._url = final_url

            def geturl(self):
                return self._url

        def make_opener(final_url):
            def opener(request, timeout=30):
                seen_urls.append(request.full_url)
                return Response(final_url)
            return opener

        allowed = (
            'https://github.com/WeZZard/auto-refine/releases/download/v0.2.0/AutoRefineMacRecorder-macos-arm64.zip',
            'https://release-assets.githubusercontent.com/github-production-release-asset/123',
            'https://objects.githubusercontent.com/github-production-release-asset/456',
        )
        for idx, final in enumerate(allowed):
            with self.subTest(allowed=final):
                out = self.root / f'allowed-{idx}.zip'
                meta = self.package.fetch(lock, 'darwin-arm64', out, opener=make_opener(final))
                self.assertEqual(meta['source'], 'pinned')
                self.assertEqual(out.read_bytes(), data)
        self.assertEqual(seen_urls, [expected_url] * len(allowed))

        disallowed = (
            'https://example.test/x',
            'https://github.com.evil.test/x',
            'http://github.com/WeZZard/auto-refine/x',
            'http://release-assets.githubusercontent.com/x',
        )
        for idx, final in enumerate(disallowed):
            with self.subTest(disallowed=final):
                out_dir = self.root / f'disallowed-{idx}'
                out_dir.mkdir()
                out = out_dir / 'out.zip'
                with self.assertRaises(ValueError):
                    self.package.fetch(lock, 'darwin-arm64', out, opener=make_opener(final))
                self.assertEqual(list(out_dir.iterdir()), [])

    def test_cli_fetch_supports_platform_and_uname(self):
        data, exe = app_zip()
        lock = self.write('lock.json', json.dumps(pinned_lock(archive_sha=sha(data), exe_sha=sha(exe))))
        archive_path = self.write('local.zip', data)

        for flag, value, tag in (('--platform', 'darwin-arm64', 'plat'), ('--uname', 'Darwin arm64', 'uname')):
            with self.subTest(flag=flag):
                out = self.root / f'cli-{tag}.zip'
                proc = subprocess.run(
                    [sys.executable, str(REPO / PACKAGE_SCRIPT), 'fetch',
                     '--lock', str(lock), flag, value, '--output', str(out), '--archive', str(archive_path)],
                    capture_output=True, text=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                lines = proc.stdout.strip().splitlines()
                self.assertEqual(len(lines), 1)
                self.assertEqual(json.loads(lines[0]), package_record(archive_sha=sha(data), exe_sha=sha(exe)))
                self.assertEqual(out.read_bytes(), data)

        bad_out = self.root / 'bad-uname.zip'
        bad_proc = subprocess.run(
            [sys.executable, str(REPO / PACKAGE_SCRIPT), 'fetch',
             '--lock', str(lock), '--uname', 'Darwin x86_64', '--output', str(bad_out), '--archive', str(archive_path)],
            capture_output=True, text=True,
        )
        self.assertNotEqual(bad_proc.returncode, 0)
        self.assertFalse(bad_out.exists())

    def test_verify_installed_checks_app_bundle_macho_and_package_json(self):
        exe = arm64_macho(b'recorder-v1')
        lock_obj = pinned_lock(archive_sha='c' * 64, exe_sha=sha(exe))
        lock_path = self.write('lock.json', json.dumps(lock_obj))

        valid_dir = self.make_installed(self.root / 'valid-install', lock_obj, exe_bytes=exe)
        ok, lines = self.package.verify_installed(lock_path, valid_dir)
        self.assertIs(ok, True)
        self.assertIsInstance(lines, list)
        self.assertTrue(any(line.startswith('PASS') for line in lines), lines)
        self.assertFalse(any(line.startswith('FAIL') for line in lines), lines)

        cli_ok = subprocess.run(
            [sys.executable, str(REPO / PACKAGE_SCRIPT), 'verify-installed',
             '--lock', str(lock_path), '--app-dir', str(valid_dir)],
            capture_output=True, text=True,
        )
        self.assertEqual(cli_ok.returncode, 0, cli_ok.stdout + cli_ok.stderr)
        self.assertIn('PASS', cli_ok.stdout)

        # Default --app-dir uses $HOME/Library/Application Support/AutoRefine
        fake_home = self.root / 'fake-home'
        default_dir = fake_home / 'Library/Application Support/AutoRefine'
        self.make_installed(default_dir, lock_obj, exe_bytes=exe)
        cli_default_ok = subprocess.run(
            [sys.executable, str(REPO / PACKAGE_SCRIPT), 'verify-installed', '--lock', str(lock_path)],
            env={**os.environ, 'HOME': str(fake_home)}, capture_output=True, text=True,
        )
        self.assertEqual(cli_default_ok.returncode, 0, cli_default_ok.stdout + cli_default_ok.stderr)

        empty_home = self.root / 'empty-home'
        empty_home.mkdir()
        cli_default_missing = subprocess.run(
            [sys.executable, str(REPO / PACKAGE_SCRIPT), 'verify-installed', '--lock', str(lock_path)],
            env={**os.environ, 'HOME': str(empty_home)}, capture_output=True, text=True,
        )
        self.assertEqual(cli_default_missing.returncode, 1)
        self.assertIn('FAIL', cli_default_missing.stdout)

        bad_cases = {
            'missing dir': ('none', {}),
            'missing app': ('setup', dict(include_app=False)),
            'missing package.json': ('setup', dict(include_package=False)),
            'malformed package.json': ('setup', dict(raw_package_text='{bad')),
            'missing Info.plist': ('setup', dict(include_plist=False)),
            'wrong CFBundleIdentifier': ('setup', dict(bundle_id='com.example.wrong')),
            'missing executable': ('setup', dict(include_exe=False)),
            'non-arm64 executable': ('setup', dict(exe_bytes=struct.pack('<II', 0xFEEDFACF, 0x01000007) + bytes(64))),
            'executable sha mismatch': ('setup', dict(exe_bytes=arm64_macho(b'tampered'))),
            'package.json executableSha256 mismatch': ('setup', dict(pkg_overrides={'executableSha256': 'f' * 64})),
            'package.json missing executableSha256': ('setup', dict(pkg_overrides={'executableSha256': None})),
        }
        for idx, (name, (kind, kwargs)) in enumerate(bad_cases.items()):
            with self.subTest(name=name):
                target = self.root / f'bad-install-{idx}'
                if kind == 'setup':
                    self.make_installed(target, lock_obj, exe_bytes=kwargs.pop('exe_bytes', exe), **kwargs)
                ok_bad, bad_lines = self.package.verify_installed(lock_path, target)
                self.assertIs(ok_bad, False, f'{name}: {bad_lines}')
                self.assertTrue(any(line.startswith('FAIL') for line in bad_lines), bad_lines)

                cli_bad = subprocess.run(
                    [sys.executable, str(REPO / PACKAGE_SCRIPT), 'verify-installed',
                     '--lock', str(lock_path), '--app-dir', str(target)],
                    capture_output=True, text=True,
                )
                self.assertEqual(cli_bad.returncode, 1)
                self.assertIn('FAIL', cli_bad.stdout)


class MacPhase59Tests(unittest.TestCase):
    def setUp(self):
        self.package = load('auto_refine_recorder_package', PACKAGE_SCRIPT)

    def test_phase_59_is_identical_executable_and_sources_lib_across_macos_lines(self):
        reference = (REPO / 'images/macos26' / PHASE).read_bytes()
        for line in MACOS:
            with self.subTest(line=line):
                path = REPO / 'images' / line / PHASE
                self.assertEqual(path.read_bytes(), reference)
                mode = stat.S_IMODE(path.stat().st_mode)
                self.assertIn(mode, (0o755, 0o775), f'unexpected mode {oct(mode)}')
        text = reference.decode('utf-8')
        self.assertIn('source "${0:A:h}/lib.zsh"', text)
        for token in (
            '/usr/bin/ditto -x -k',
            'com.apple.quarantine',
            'codesign --verify --deep --strict',
            BUNDLE_ID,
            'anchor apple generic',
            'spctl -a -vvv -t exec',
            '/Applications/AutoRefineMacRecorder.app',
            'Library/Application Support/AutoRefine',
            '/tmp/payload/auto-refine-mac-recorder',
        ):
            self.assertIn(token, text)

    def _run_sandboxed_phase(self, archive_sha_override=None, pkg_sha_override=None,
                             pkg_exe_sha_override=None, fail_codesign=False, fail_spctl=False,
                             preexisting_app=False):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        payload, bin_dir, home, apps, tmpdir = (
            root / 'payload', root / 'bin', root / 'home', root / 'Applications', root / 'tmp'
        )
        for folder in (payload, bin_dir, home, apps, tmpdir):
            folder.mkdir(parents=True)

        script = root / '59-auto-refine-mac-recorder-install.zsh'
        source = (REPO / 'images/macos26' / PHASE).read_text()
        source = source.replace('/tmp/payload', str(payload)).replace('/Applications/', str(apps) + '/')
        script.write_text(source)
        script.chmod(0o755)
        (root / 'lib.zsh').write_text(
            'setopt ERR_EXIT PIPE_FAIL\n'
            'glog() { print -r -- "$*"; }\n'
            'log() { print -r -- "$*"; }\n'
            'die() { print -ru2 -- "$*"; exit 1; }\n'
        )

        exe = arm64_macho(b'sandbox-recorder')
        zip_bytes, exe = app_zip(exe_bytes=exe)
        zip_sha = sha(zip_bytes)
        exe_sha = sha(exe)

        (payload / 'auto-refine-mac-recorder.zip').write_bytes(zip_bytes)
        (payload / 'auto-refine-mac-recorder.sha256').write_text((archive_sha_override or zip_sha) + '\n')
        pkg_obj = package_record(
            version='0.2.0',
            archive_sha=pkg_sha_override or zip_sha,
            exe_sha=pkg_exe_sha_override or exe_sha,
        )
        (payload / 'auto-refine-mac-recorder-package.json').write_text(json.dumps(pkg_obj) + '\n')
        (payload / 'unrelated.txt').write_text('keep\n')

        legacy_app = apps / 'AutoRefineMacRecorder.app'
        (legacy_app / 'Contents/MacOS').mkdir(parents=True)
        (legacy_app / 'Contents/MacOS/AutoRefineMacRecorder').write_bytes(b'legacy')

        if preexisting_app:
            existing = home / 'Library/Application Support/AutoRefine/AutoRefineMacRecorder.app/Contents/MacOS'
            existing.mkdir(parents=True)
            (existing / 'AutoRefineMacRecorder').write_bytes(b'old-installed')

        log_path = root / 'calls.log'
        (bin_dir / 'codesign').write_text(
            '#!/bin/sh\n'
            'printf "codesign %s\\n" "$*" >> "$FIXTURE_LOG"\n'
            f'exit {1 if fail_codesign else 0}\n'
        )
        (bin_dir / 'spctl').write_text(
            '#!/bin/sh\n'
            'printf "spctl %s\\n" "$*" >> "$FIXTURE_LOG"\n'
            f'exit {1 if fail_spctl else 0}\n'
        )
        (bin_dir / 'xattr').write_text(
            '#!/bin/sh\n'
            'printf "xattr %s\\n" "$*" >> "$FIXTURE_LOG"\n'
            'exit 0\n'
        )
        (bin_dir / 'sudo').write_text(
            '#!/bin/sh\n'
            'while [ "${1:-}" = "-n" ]; do shift; done\n'
            'exec "$@"\n'
        )
        for stub in ('codesign', 'spctl', 'xattr', 'sudo'):
            (bin_dir / stub).chmod(0o755)

        lock_path = root / 'lock.json'
        lock_path.write_text(json.dumps(pinned_lock(version='0.2.0', archive_sha=zip_sha, exe_sha=exe_sha)))

        env = {
            **os.environ,
            'PATH': str(bin_dir) + os.pathsep + os.environ['PATH'],
            'HOME': str(home),
            'TMPDIR': str(tmpdir),
            'FIXTURE_LOG': str(log_path),
        }
        proc = subprocess.run(['/bin/zsh', str(script)], env=env, capture_output=True, text=True)
        return proc, root, payload, home, apps, tmpdir, log_path, lock_path, exe, pkg_obj

    @unittest.skipUnless(Path('/bin/zsh').exists() and Path('/usr/bin/ditto').exists(), 'needs macOS zsh and ditto')
    def test_sandboxed_phase_59_happy_path_upgrades_removes_legacy_and_cleans_up(self):
        for preexisting in (False, True):
            with self.subTest(preexisting_app=preexisting):
                proc, _, payload, home, apps, tmpdir, log_path, lock_path, exe, pkg_obj = (
                    self._run_sandboxed_phase(preexisting_app=preexisting)
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

                app_dir = home / 'Library/Application Support/AutoRefine'
                installed_app = app_dir / 'AutoRefineMacRecorder.app'
                self.assertEqual((installed_app / 'Contents/MacOS/AutoRefineMacRecorder').read_bytes(), exe)
                installed_plist = plistlib.loads((installed_app / 'Contents/Info.plist').read_bytes())
                self.assertEqual(installed_plist['CFBundleIdentifier'], BUNDLE_ID)

                installed_pkg = app_dir / 'package.json'
                self.assertEqual(stat.S_IMODE(installed_pkg.stat().st_mode), 0o644)
                self.assertEqual(json.loads(installed_pkg.read_text()), pkg_obj)

                ok, lines = self.package.verify_installed(lock_path, app_dir)
                self.assertIs(ok, True, lines)

                self.assertFalse((apps / 'AutoRefineMacRecorder.app').exists())
                self.assertEqual(list(payload.glob('auto-refine-mac-recorder*')), [])
                self.assertTrue((payload / 'unrelated.txt').exists())
                self.assertEqual(list(tmpdir.iterdir()), [])

                calls = log_path.read_text()
                self.assertIn('codesign --verify --deep --strict', calls)
                self.assertIn(f'identifier "{BUNDLE_ID}" and anchor apple generic', calls)
                self.assertIn('spctl -a -vvv -t exec', calls)

    @unittest.skipUnless(Path('/bin/zsh').exists() and Path('/usr/bin/ditto').exists(), 'needs macOS zsh and ditto')
    def test_sandboxed_phase_59_refuses_hash_and_signature_failures_and_cleans_temp_dir(self):
        cases = {
            'archive sha256 mismatch': dict(archive_sha_override='0' * 64),
            'package.json sha256 mismatch': dict(pkg_sha_override='0' * 64),
            'package.json executableSha256 mismatch': dict(pkg_exe_sha_override='0' * 64),
            'codesign failure': dict(fail_codesign=True),
            'spctl failure': dict(fail_spctl=True),
        }
        for name, kwargs in cases.items():
            with self.subTest(name=name):
                proc, _, _, home, _, tmpdir, _, _, _, _ = self._run_sandboxed_phase(**kwargs)
                self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                app_dir = home / 'Library/Application Support/AutoRefine'
                self.assertFalse((app_dir / 'AutoRefineMacRecorder.app').exists())
                self.assertFalse((app_dir / 'package.json').exists())
                self.assertEqual(list(tmpdir.iterdir()), [])


class BuildBaseAndAcceptanceTests(unittest.TestCase):
    def test_build_base_stages_recorder_package_and_reboots_after_phase_59(self):
        build = (REPO / 'host/build-base.zsh').read_text()
        self.assertIn('auto-refine-recorder-package.py', build)
        self.assertIn('fetch', build)
        self.assertIn('AUTO_REFINE_RECORDER_ARCHIVE', build)
        self.assertIn('--uname "$GUEST_UNAME"', build)
        self.assertIn('/tmp/payload/auto-refine-mac-recorder.zip', build)
        self.assertIn('/tmp/payload/auto-refine-mac-recorder.sha256', build)
        self.assertIn('/tmp/payload/auto-refine-mac-recorder-package.json', build)

        if_blocks = re.findall(r'^if\b.*?(?=\bthen\b)', build, re.M | re.S)
        reboot_blocks = [block for block in if_blocks if re.search(r'"\$ONLY_PHASE"\s*==\s*65\b', block)]
        self.assertTrue(reboot_blocks, 'expected reboot condition containing "$ONLY_PHASE" == 65')
        condition = reboot_blocks[-1]
        for phase in ('45', '59', '60', '61', '62', '65'):
            self.assertRegex(condition, rf'"\$ONLY_PHASE"\s*==\s*{phase}\b')

    def test_acceptance_checks_installed_recorder_inside_vm_guard(self):
        for line in MACOS:
            with self.subTest(line=line):
                source = (REPO / 'images' / line / 'checks/acceptance.zsh').read_text()
                self.assertIn('AutoRefineMacRecorder.app', source)
                app_idx = source.index('AutoRefineMacRecorder.app')
                guard_idx = source.rfind('kern.hv_vmm_present', 0, app_idx)
                self.assertNotEqual(guard_idx, -1, 'AutoRefineMacRecorder check must follow kern.hv_vmm_present guard')

                guard_line = source[guard_idx:source.find('\n', guard_idx)]
                self.assertRegex(guard_line, r'(?:==|-eq)\s*1\b')

                tail = source[guard_idx:]
                for needle in (
                    'auto-refine-mac-recorder.lock.json',
                    '${0:A:h}/../guest',
                    '/tmp/payload/guest',
                    '/tmp/payload/images/',
                    'Library/Application Support/AutoRefine',
                    'AutoRefineMacRecorder.app',
                    'com.apple.quarantine',
                    'codesign --verify --deep --strict',
                    'anchor apple generic',
                    '/usr/bin/python3 -I',
                    'package.json',
                    'CFBundleIdentifier',
                    'executableSha256',
                    'version',
                    'open -n -g -W',
                    '--args',
                    '--check-permission',
                    '--smoke-frame',
                    '--timeout-sec 2.50',
                    'rm -f',
                ):
                    self.assertIn(needle, tail)
                self.assertTrue(BUNDLE_ID in tail or 'bundleId' in tail)


class UpdateSoftwareRecorderTests(unittest.TestCase):
    def setUp(self):
        self.u = load('update_software', 'host/update-software.py')
        self.package = load('auto_refine_recorder_package', PACKAGE_SCRIPT)
        self.have = self.package.read_lock(REPO / 'images/macos26' / LOCK)['version']

    def release(self, version, include_asset=True, draft=False, prerelease=False,
                published='2026-11-01T00:00:00Z'):
        assets = []
        if include_asset:
            assets.append({'name': ARCHIVE_ASSET, 'browser_download_url': release_url(version)})
        return {
            'tag_name': 'v' + version,
            'draft': draft,
            'prerelease': prerelease,
            'published_at': published,
            'assets': assets,
        }

    def test_lock_name_constant(self):
        self.assertEqual(self.u.RECORDER_LOCK_NAME, LOCK)

    def test_current_and_newer_release_without_modifying_disk(self):
        before = {line: (REPO / 'images' / line / LOCK).read_bytes() for line in MACOS}
        seen = []

        def current_feed(repository):
            seen.append(repository)
            return [self.release(self.have)]

        rows_current = self.u.update_auto_refine_recorder(False, releases_of=current_feed)
        self.assertGreaterEqual(len(rows_current), 1)
        for row in rows_current:
            self.assertEqual(row[2:], (self.have, self.have, 'current'))
        self.assertEqual(set(seen), {REPOSITORY})

        rows_update = self.u.update_auto_refine_recorder(
            False, releases_of=lambda repository: [self.release('99.0.0'), self.release(self.have)]
        )
        self.assertGreaterEqual(len(rows_update), 1)
        for row in rows_update:
            self.assertEqual(row[2:], (self.have, '99.0.0', 'update'))

        for line in MACOS:
            self.assertEqual((REPO / 'images' / line / LOCK).read_bytes(), before[line])

    def test_no_matching_asset_reports_no_feed(self):
        rows = self.u.update_auto_refine_recorder(
            False, releases_of=lambda repository: [self.release('99.0.0', include_asset=False)]
        )
        self.assertGreaterEqual(len(rows), 1)
        for row in rows:
            self.assertEqual(row[2], self.have)
            self.assertEqual(row[3], '')
            self.assertTrue(row[4].startswith('no feed'), row)

        empty_rows = self.u.update_auto_refine_recorder(False, releases_of=lambda repository: [])
        self.assertGreaterEqual(len(empty_rows), 1)
        for row in empty_rows:
            self.assertEqual(row[2], self.have)
            self.assertEqual(row[3], '')
            self.assertTrue(row[4].startswith('no feed'), row)

    def test_drafts_and_prereleases_ignored_unless_named(self):
        releases = [
            self.release('99.1.0', draft=True, published='2026-11-04T00:00:00Z'),
            self.release('99.0.0-rc.2', prerelease=True, published='2026-11-03T00:00:00Z'),
            self.release(self.have, published='2026-11-01T00:00:00Z'),
        ]
        rows = self.u.update_auto_refine_recorder(False, releases_of=lambda repository: releases)
        for row in rows:
            self.assertEqual(row[2:], (self.have, self.have, 'current'))

        named_pre = self.u.update_auto_refine_recorder(
            False, releases_of=lambda repository: releases, version='99.0.0-rc.2'
        )
        for row in named_pre:
            self.assertEqual(row[2:], (self.have, '99.0.0-rc.2', 'update'))

        named_draft = self.u.update_auto_refine_recorder(
            False, releases_of=lambda repository: releases, version='99.1.0'
        )
        for row in named_draft:
            self.assertTrue(row[4].startswith('error:'), row)

    def test_error_handling_for_missing_named_release_and_feed_failure(self):
        missing = self.u.update_auto_refine_recorder(
            False, releases_of=lambda repository: [self.release(self.have)], version='99.9.9'
        )
        self.assertGreaterEqual(len(missing), 1)
        for row in missing:
            self.assertTrue(row[4].startswith('error:'), row)

        def failing_feed(_repository):
            raise urllib.error.URLError('offline')

        try:
            failed = self.u.update_auto_refine_recorder(False, releases_of=failing_feed)
        except urllib.error.URLError:
            pass
        else:
            self.assertGreaterEqual(len(failed), 1)
            for row in failed:
                self.assertTrue(row[4].startswith('error:'), row)


if __name__ == '__main__':
    unittest.main()
