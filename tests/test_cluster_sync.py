"""Fixture-only tests for host/cluster-sync.py: status auditing and warmup orchestration."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
CLUSTER_SYNC_PATH = REPO / 'host/cluster-sync.py'
INVENTORY_PATH = REPO / 'host/inventory.py'
CJK_RE = re.compile(r'[\u4e00-\u9fff\u3400-\u4dbf\u3000-\u303f\uff00-\uffef]')


def load(name, path):
    """Load a Python module from an arbitrary path."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cs = load('pilot_cluster_sync', CLUSTER_SYNC_PATH)
inv = load('pilot_inventory_host', INVENTORY_PATH)


def _run_cs_cli(argv, env_overrides=None):
    """Invoke cluster-sync.main() in-process with captured stdout/stderr."""
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    rc = 0
    env_ctx = patch.dict(os.environ, env_overrides, clear=False) if env_overrides else contextlib.nullcontext()
    with env_ctx, patch.object(sys, 'argv', [str(CLUSTER_SYNC_PATH), *argv]):
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            try:
                ret = cs.main()
                rc = int(ret) if ret is not None else 0
            except SystemExit as exc:
                code = exc.code
                rc = int(code) if isinstance(code, int) else (0 if code is None else 1)
    return rc, out_buf.getvalue(), err_buf.getvalue()


class ClusterSyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / 'repo'
        self.vms = self.root / 'vms'
        self.state_dir = self.root / 'state'
        (self.repo / 'host').mkdir(parents=True)
        (self.repo / 'host/sync-images.zsh').write_text('#!/bin/zsh\nexit 0\n', encoding='utf-8')
        self.expectations = {}

        for line, ev_id in (('macos26', 'ev-26-002'), ('macos27', 'ev-27-002')):
            line_dir = self.repo / 'images' / line
            line_dir.mkdir(parents=True)
            base_vm = f'pilot-{line}-base'
            (line_dir / 'line.conf').write_text(
                f'LINE_KIND="macos"\nBASE_VM="{base_vm}"\n',
                encoding='utf-8',
            )
            vm_dir = self.vms / base_vm
            vm_dir.mkdir(parents=True)
            for fname in ('config.json', 'disk.img', 'nvram.bin'):
                (vm_dir / fname).write_bytes(f'{line}-{fname}'.encode('utf-8'))

            raw = self.root / f'{line}-raw.json'
            raw.write_text(
                json.dumps(
                    {
                        'schemaVersion': 1,
                        'os': 'macos',
                        'architecture': 'arm64',
                        'collectedAt': '2026-12-03T12:00:00Z',
                        'sources': [{'id': 'bundles', 'status': 'available', 'roots': ['/Applications']}],
                        'applications': [
                            {'id': 'bundle:com.apple.dt.Xcode', 'name': 'Xcode', 'aliases': [], 'version': '27.2'}
                        ],
                    }
                ),
                encoding='utf-8',
            )
            portable = line_dir / 'applications.json'
            output = inv.state_directory(self.vms, {'PILOT_IMAGES_STATE_DIR': str(self.state_dir)}) / 'base' / f'{line}.json'
            bound = inv.bind(
                raw,
                output,
                self.vms,
                base_vm,
                line,
                'macos',
                portable=portable,
                mode='work',
                evidence_id=ev_id,
                collector=raw,
                aliases=raw,
            )
            self.expectations[line] = {
                'line': line,
                'portable_exists': True,
                'inventory_sha256': bound['inventorySha256'],
                'evidence_id': ev_id,
                'base_vm': base_vm,
                'collected_at': '2026-12-03T12:00:00Z',
                'local_association_exists': True,
            }

    def test_collect_cluster_status_with_mocked_probe_and_mismatch_modes(self):
        exp27 = self.expectations['macos27']
        exp26 = self.expectations['macos26']

        def fake_probe(host, line, store_root):
            self.assertEqual(store_root, self.vms)
            if line == 'macos26':
                return {
                    'host': host,
                    'reachable': True,
                    'present': True,
                    'inventory_sha256': exp26['inventory_sha256'],
                    'evidence_id': exp26['evidence_id'],
                    'generation': 2,
                    'updated_at': '2026-12-03T12:00:00Z',
                }
            if host == 'mini-synced':
                return {
                    'host': host,
                    'reachable': True,
                    'present': True,
                    'inventory_sha256': exp27['inventory_sha256'],
                    'evidence_id': exp27['evidence_id'],
                    'generation': 2,
                    'updated_at': '2026-12-03T12:00:00Z',
                }
            if host == 'mini-sha-lag':
                return {
                    'host': host,
                    'reachable': True,
                    'present': True,
                    'inventory_sha256': '0' * 64,
                    'evidence_id': exp27['evidence_id'],
                    'generation': 2,
                    'updated_at': '2026-12-02T06:00:00Z',  # 30.0h ago -> stale
                }
            if host == 'mini-ev-lag':
                return {
                    'host': host,
                    'reachable': True,
                    'present': True,
                    'inventory_sha256': exp27['inventory_sha256'],
                    'evidence_id': 'ev-27-001',
                    'generation': 2,
                    'updated_at': '2026-12-03T08:00:00Z',  # 4.0h ago -> not stale
                }
            if host == 'mini-gen-lag':
                return {
                    'host': host,
                    'reachable': True,
                    'present': True,
                    'inventory_sha256': exp27['inventory_sha256'],
                    'evidence_id': exp27['evidence_id'],
                    'generation': 1,
                    'updated_at': '2026-12-03T10:00:00Z',
                }
            if host == 'mini-missing':
                return {'host': host, 'reachable': True, 'present': False}
            if host == 'mini-down':
                return {'host': host, 'reachable': False, 'error': 'ssh timed out'}
            raise AssertionError(f'Unexpected host {host!r}')

        hosts = ['mini-synced', 'mini-sha-lag', 'mini-ev-lag', 'mini-gen-lag', 'mini-missing', 'mini-down']
        with patch.dict(os.environ, {'PILOT_IMAGES_STATE_DIR': str(self.state_dir)}):
            loaded_exp = cs.load_local_line_expectation(self.repo, 'macos27', store_root=self.vms)
            self.assertEqual(loaded_exp['inventory_sha256'], exp27['inventory_sha256'])
            self.assertEqual(loaded_exp['evidence_id'], exp27['evidence_id'])
            self.assertEqual(loaded_exp['base_vm'], exp27['base_vm'])

            report = cs.collect_cluster_status(
                repo_root=self.repo,
                hosts=hosts,
                lines=['macos27'],
                store_root=self.vms,
                stale_hours=24.0,
                now_utc='2026-12-03T12:00:00Z',
                probe_fn=fake_probe,
            )

            # Multi-line status: host lagging on macos27 is excluded from top-level eligible_lease_hosts
            # even though it is synced on macos26
            multi_report = cs.collect_cluster_status(
                repo_root=self.repo,
                hosts=['mini-synced', 'mini-sha-lag'],
                lines=['macos26', 'macos27'],
                store_root=self.vms,
                stale_hours=30.0,
                now_utc='2026-12-03T12:00:00Z',
                probe_fn=fake_probe,
            )
            self.assertEqual(multi_report['eligible_lease_hosts'], ['mini-synced'])
            m_lines = {entry['line']: entry for entry in multi_report['lines']}
            self.assertEqual(sorted(m_lines['macos26']['synced_hosts']), ['mini-sha-lag', 'mini-synced'])
            self.assertEqual(m_lines['macos27']['lagging_hosts'], ['mini-sha-lag'])
            # Boundary: lag_age_hours (30.0) == stale_hours (30.0) -> stale=True
            m_sha = {h['host']: h for h in m_lines['macos27']['hosts']}['mini-sha-lag']
            self.assertIs(m_sha['stale'], True)

        self.assertIs(report['fully_synced'], False)
        self.assertEqual(report['eligible_lease_hosts'], ['mini-synced'])
        line_rep = report['lines'][0]
        self.assertEqual(line_rep['line'], 'macos27')
        self.assertEqual(line_rep['synced_hosts'], ['mini-synced'])
        self.assertEqual(line_rep['lagging_hosts'], ['mini-sha-lag', 'mini-ev-lag', 'mini-gen-lag'])
        self.assertEqual(line_rep['missing_hosts'], ['mini-missing'])
        self.assertEqual(line_rep['unreachable_hosts'], ['mini-down'])
        by_host = {h['host']: h for h in line_rep['hosts']}
        self.assertEqual(by_host['mini-synced']['sync_status'], 'synced')
        self.assertIs(by_host['mini-synced']['stale'], False)
        self.assertEqual(by_host['mini-sha-lag']['sync_status'], 'lagging')
        self.assertIs(by_host['mini-sha-lag']['stale'], True)
        self.assertAlmostEqual(float(by_host['mini-sha-lag']['lag_age_hours']), 30.0, delta=0.1)
        self.assertEqual(by_host['mini-ev-lag']['sync_status'], 'lagging')
        self.assertIs(by_host['mini-ev-lag']['stale'], False)
        self.assertEqual(by_host['mini-gen-lag']['sync_status'], 'lagging')
        self.assertEqual(by_host['mini-missing']['sync_status'], 'missing')
        self.assertEqual(by_host['mini-down']['sync_status'], 'unreachable')

        alerts_text = '\n'.join(report.get('alerts', []))
        self.assertIn('[DRIFT]', alerts_text)
        self.assertIn('[STALE]', alerts_text)
        self.assertIn('mini-sha-lag', alerts_text)
        self.assertIn('30.0h', alerts_text)
        self.assertNotIn('mini-ev-lag', [ln for ln in report.get('alerts', []) if '[STALE]' in ln])

        table = cs.format_status_table(report)
        for col in ('LINE', 'HOST', 'INVENTORY_SHA256', 'SYNC_STATUS', 'STALE', 'ELIGIBLE_LEASE_HOSTS', 'ALERTS'):
            self.assertIn(col, table, msg=f'Missing column {col!r} in:\n{table}')
        for tok in ('macos27', 'mini-synced', 'mini-sha-lag', 'synced', 'lagging', 'missing', 'unreachable'):
            self.assertIn(tok, table)

    def test_status_cli_catalog_json_strict_and_table_and_json(self):
        exp27 = self.expectations['macos27']
        drift_catalog = {
            'lines': {
                'macos27': {
                    'expected': {
                        'line': 'macos27',
                        'inventory_sha256': exp27['inventory_sha256'],
                        'evidence_id': exp27['evidence_id'],
                        'generation': 2,
                    },
                    'hosts': [
                        {
                            'host': 'mini-m5',
                            'reachable': True,
                            'present': True,
                            'inventory_sha256': exp27['inventory_sha256'],
                            'evidence_id': exp27['evidence_id'],
                            'generation': 2,
                            'updated_at': '2026-12-03T12:00:00Z',
                        },
                        {
                            'host': 'mini-m4',
                            'reachable': True,
                            'present': True,
                            'inventory_sha256': 'f' * 64,
                            'evidence_id': 'ev-27-001',
                            'generation': 1,
                            'updated_at': '2026-12-02T04:00:00Z',  # 32h ago -> stale
                        },
                        {
                            'host': 'mini-missing',
                            'reachable': True,
                            'present': False,
                        },
                        {
                            'host': 'mini-down',
                            'reachable': False,
                            'error': 'ECONNREFUSED',
                        },
                    ],
                }
            }
        }
        synced_catalog = {
            'lines': {
                'macos27': {
                    'expected': {
                        'line': 'macos27',
                        'inventory_sha256': exp27['inventory_sha256'],
                        'evidence_id': exp27['evidence_id'],
                        'generation': 2,
                    },
                    'hosts': [
                        {
                            'host': 'mini-m5',
                            'reachable': True,
                            'present': True,
                            'inventory_sha256': exp27['inventory_sha256'],
                            'evidence_id': exp27['evidence_id'],
                            'generation': 2,
                            'updated_at': '2026-12-03T12:00:00Z',
                        },
                        {
                            'host': 'mini-m4',
                            'reachable': True,
                            'present': True,
                            'inventory_sha256': exp27['inventory_sha256'],
                            'evidence_id': exp27['evidence_id'],
                            'generation': 2,
                            'updated_at': '2026-12-03T12:00:00Z',
                        },
                    ],
                }
            }
        }

        drift_path = self.root / 'drift.json'
        synced_path = self.root / 'synced.json'
        drift_path.write_text(json.dumps(drift_catalog), encoding='utf-8')
        synced_path.write_text(json.dumps(synced_catalog), encoding='utf-8')

        # 1. --catalog-json --json --strict -> exits 1 on drift
        res_drift_json = subprocess.run(
            [
                sys.executable,
                str(CLUSTER_SYNC_PATH),
                'status',
                '--catalog-json',
                str(drift_path),
                '--stale-hours',
                '24',
                '--now',
                '2026-12-03T12:00:00Z',
                '--json',
                '--strict',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_drift_json.returncode, 1, msg=res_drift_json.stderr + res_drift_json.stdout)
        rep = json.loads(res_drift_json.stdout)
        self.assertIs(rep['fully_synced'], False)
        self.assertEqual(rep['eligible_lease_hosts'], ['mini-m5'])
        line_rep = rep['lines'][0]
        self.assertEqual(line_rep['lagging_hosts'], ['mini-m4'])
        self.assertEqual(line_rep['missing_hosts'], ['mini-missing'])
        self.assertEqual(line_rep['unreachable_hosts'], ['mini-down'])
        self.assertTrue(any('mini-m4' in a and '32.0h' in a for a in rep.get('alerts', [])))

        # 2. --catalog-json table format (without --json)
        res_drift_table = subprocess.run(
            [
                sys.executable,
                str(CLUSTER_SYNC_PATH),
                'status',
                '--catalog-json',
                str(drift_path),
                '--stale-hours',
                '24',
                '--now',
                '2026-12-03T12:00:00Z',
                '--strict',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_drift_table.returncode, 1, msg=res_drift_table.stderr)
        for col in ('LINE', 'HOST', 'INVENTORY_SHA256', 'SYNC_STATUS', 'STALE', 'ELIGIBLE_LEASE_HOSTS', 'ALERTS'):
            self.assertIn(col, res_drift_table.stdout)
        self.assertIn('mini-m5', res_drift_table.stdout)
        self.assertIn('mini-m4', res_drift_table.stdout)
        self.assertIn('32.0h', res_drift_table.stdout)

        # 3. --catalog-json --strict -> exits 0 when all hosts synced
        res_ok = subprocess.run(
            [
                sys.executable,
                str(CLUSTER_SYNC_PATH),
                'status',
                '--catalog-json',
                str(synced_path),
                '--json',
                '--strict',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_ok.returncode, 0, msg=res_ok.stderr + res_ok.stdout)
        ok_rep = json.loads(res_ok.stdout)
        self.assertIs(ok_rep['fully_synced'], True)
        self.assertEqual(sorted(ok_rep['eligible_lease_hosts']), ['mini-m4', 'mini-m5'])
        self.assertEqual(ok_rep.get('alerts', []), [])

        # 4. --lines filter narrows multi-line catalog to the requested line
        exp26 = self.expectations['macos26']
        multi_cat = {
            'lines': {
                'macos26': {
                    'expected': {
                        'line': 'macos26',
                        'inventory_sha256': exp26['inventory_sha256'],
                        'evidence_id': exp26['evidence_id'],
                        'generation': 1,
                    },
                    'hosts': [
                        {
                            'host': 'mini-m5',
                            'reachable': True,
                            'present': True,
                            'inventory_sha256': exp26['inventory_sha256'],
                            'evidence_id': exp26['evidence_id'],
                            'generation': 1,
                        }
                    ],
                },
                'macos27': drift_catalog['lines']['macos27'],
            }
        }
        multi_path = self.root / 'multi.json'
        multi_path.write_text(json.dumps(multi_cat), encoding='utf-8')
        res_filtered = subprocess.run(
            [
                sys.executable,
                str(CLUSTER_SYNC_PATH),
                'status',
                '--catalog-json',
                str(multi_path),
                '--lines',
                'macos26',
                '--json',
                '--strict',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_filtered.returncode, 0, msg=res_filtered.stderr + res_filtered.stdout)
        filt_rep = json.loads(res_filtered.stdout)
        self.assertEqual([ln['line'] for ln in filt_rep['lines']], ['macos26'])
        self.assertIs(filt_rep['fully_synced'], True)

    def test_warmup_cluster_skips_synced_syncs_only_out_of_sync_and_respects_force(self):
        exp26 = self.expectations['macos26']
        exp27 = self.expectations['macos27']

        synced_state = {
            ('host-a', 'macos26'): True,
            ('host-a', 'macos27'): True,
            ('host-b', 'macos26'): True,
            ('host-b', 'macos27'): False,  # lagging initially
            ('host-c', 'macos26'): False,  # missing initially
            ('host-c', 'macos27'): True,
        }

        def probe(host, line, store_root):
            exp = exp26 if line == 'macos26' else exp27
            if synced_state[(host, line)]:
                return {
                    'host': host,
                    'reachable': True,
                    'present': True,
                    'inventory_sha256': exp['inventory_sha256'],
                    'evidence_id': exp['evidence_id'],
                    'generation': 1,
                    'updated_at': '2026-12-03T12:00:00Z',
                }
            if host == 'host-c' and line == 'macos26':
                return {'host': host, 'reachable': True, 'present': False}
            return {
                'host': host,
                'reachable': True,
                'present': True,
                'inventory_sha256': 'a' * 64,
                'evidence_id': 'old-ev',
                'generation': 1,
                'updated_at': '2026-12-02T00:00:00Z',
            }

        sync_calls = []

        def fake_sync(cmd, cwd):
            sync_calls.append((list(cmd), cwd))
            host = cmd[2]
            for ln in cmd[3:]:
                synced_state[(host, ln)] = True
            return subprocess.CompletedProcess(cmd, 0, stdout='ok', stderr='')

        with patch.dict(os.environ, {'PILOT_IMAGES_STATE_DIR': str(self.state_dir)}):
            # 1. dry_run=True plans only out-of-sync lines per host without calling run_sync_fn
            dry = cs.warmup_cluster(
                repo_root=self.repo,
                hosts=['host-a', 'host-b', 'host-c'],
                lines=['macos26', 'macos27'],
                store_root=self.vms,
                dry_run=True,
                probe_fn=probe,
                run_sync_fn=fake_sync,
            )
            self.assertEqual(len(sync_calls), 0, msg='dry_run=True must not execute sync-images.zsh')
            self.assertIs(dry.get('dry_run'), True)
            dry_actions = {a['host']: a for a in dry['actions']}
            self.assertEqual(dry_actions['host-a']['lines'], [])
            self.assertEqual(dry_actions['host-b']['lines'], ['macos27'])
            self.assertEqual(dry_actions['host-c']['lines'], ['macos26'])

            # 2. Normal warmup skips host-a, passes only macos27 to host-b and only macos26 to host-c
            res = cs.warmup_cluster(
                repo_root=self.repo,
                hosts=['host-a', 'host-b', 'host-c'],
                lines=['macos26', 'macos27'],
                store_root=self.vms,
                force=False,
                dry_run=False,
                probe_fn=probe,
                run_sync_fn=fake_sync,
            )
            self.assertEqual(len(sync_calls), 2)
            cmds_by_host = {cmd[2]: cmd for cmd, _ in sync_calls}
            self.assertNotIn('host-a', cmds_by_host)
            self.assertEqual(cmds_by_host['host-b'][0], 'zsh')
            self.assertTrue(cmds_by_host['host-b'][1].endswith('host/sync-images.zsh'))
            self.assertEqual(cmds_by_host['host-b'][3:], ['macos27'])
            self.assertEqual(cmds_by_host['host-c'][3:], ['macos26'])
            self.assertIs(res['ok'], True)
            self.assertIs(res['after']['fully_synced'], True)

            # 3. With force=True, even already-synced host-a gets all lines synced
            sync_calls.clear()
            res_force = cs.warmup_cluster(
                repo_root=self.repo,
                hosts=['host-a', 'host-b'],
                lines=['macos26', 'macos27'],
                store_root=self.vms,
                force=True,
                dry_run=False,
                probe_fn=probe,
                run_sync_fn=fake_sync,
            )
            self.assertEqual(len(sync_calls), 2)
            cmds_force = {cmd[2]: cmd[3:] for cmd, _ in sync_calls}
            self.assertEqual(cmds_force['host-a'], ['macos26', 'macos27'])
            self.assertEqual(cmds_force['host-b'], ['macos26', 'macos27'])
            self.assertIs(res_force['ok'], True)
            self.assertIs(res_force['after']['fully_synced'], True)

    def test_warmup_cli_returns_zero_when_synced_and_one_on_failure_or_remaining_lag(self):
        exp27 = self.expectations['macos27']

        # Case A1: CLI subprocess warmup --dry-run with unreachable worker (ssh exit 255)
        fake_bin = self.root / 'bin'
        fake_bin.mkdir()
        fake_ssh = fake_bin / 'ssh'
        fake_ssh.write_text('#!/bin/sh\nexit 255\n', encoding='utf-8')
        fake_ssh.chmod(0o755)
        dry_cli = subprocess.run(
            [
                sys.executable,
                str(CLUSTER_SYNC_PATH),
                'warmup',
                '--hosts',
                'worker-1',
                '--store-root',
                str(self.vms),
                '--dry-run',
                '--json',
                'macos27',
            ],
            env={**os.environ, 'PATH': f'{fake_bin}{os.pathsep}{os.environ.get("PATH", "")}'},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(dry_cli.returncode, 0, msg=dry_cli.stderr + dry_cli.stdout)
        dry_payload = json.loads(dry_cli.stdout)
        self.assertIs(dry_payload.get('dry_run'), True)
        self.assertEqual(dry_payload['actions'][0]['host'], 'worker-1')
        self.assertEqual(dry_payload['before']['lines'][0]['unreachable_hosts'], ['worker-1'])

        def fake_expectation(repo_root, line, store_root=None):
            return dict(self.expectations[line])

        # Case A2: CLI warmup --dry-run with missing worker plans macos27 without invoking sync
        sync_calls = []

        def track_sync(cmd, **kwargs):
            sync_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')

        with patch.dict(os.environ, {'PILOT_IMAGES_STATE_DIR': str(self.state_dir)}), patch.object(
            cs, 'load_local_line_expectation', side_effect=fake_expectation
        ), patch.object(
            cs,
            'default_ssh_probe',
            side_effect=lambda h, l, s: {'host': h, 'reachable': True, 'present': False},
        ), patch.object(
            cs.subprocess, 'run', side_effect=track_sync
        ):
            rc_dry, out_dry, err_dry = _run_cs_cli(
                ['warmup', '--hosts', 'worker-1', '--store-root', str(self.vms), '--dry-run', '--json', 'macos27']
            )
        self.assertEqual(rc_dry, 0, msg=err_dry + out_dry)
        dry_plan = json.loads(out_dry)
        self.assertIs(dry_plan.get('dry_run'), True)
        self.assertEqual(dry_plan['actions'][0]['lines'], ['macos27'])
        self.assertEqual(sync_calls, [])

        # Case B: In-process CLI warmup returns 0 when post-warmup confirms fully_synced
        fixed = {'done': False}

        def probe_fix(host, line, store_root):
            if fixed['done']:
                return {
                    'host': host,
                    'reachable': True,
                    'present': True,
                    'inventory_sha256': exp27['inventory_sha256'],
                    'evidence_id': exp27['evidence_id'],
                    'generation': 1,
                }
            return {
                'host': host,
                'reachable': True,
                'present': True,
                'inventory_sha256': 'bad' + '0' * 61,
                'evidence_id': 'old',
                'generation': 1,
            }

        def ok_sync(cmd, **kwargs):
            fixed['done'] = True
            return subprocess.CompletedProcess(cmd, 0, stdout='synced', stderr='')

        with patch.dict(os.environ, {'PILOT_IMAGES_STATE_DIR': str(self.state_dir)}), patch.object(
            cs, 'load_local_line_expectation', side_effect=fake_expectation
        ), patch.object(cs, 'default_ssh_probe', side_effect=probe_fix), patch.object(
            cs.subprocess, 'run', side_effect=ok_sync
        ):
            rc_ok, out_ok, err_ok = _run_cs_cli(
                ['warmup', '--hosts', 'worker-1', '--store-root', str(self.vms), '--json', 'macos27']
            )
        self.assertEqual(rc_ok, 0, msg=err_ok + out_ok)
        ok_data = json.loads(out_ok)
        self.assertIs(ok_data['ok'], True)
        self.assertIs(ok_data['after']['fully_synced'], True)

        # Case C: CLI warmup returns 1 if sync command fails (rc != 0)
        def fail_sync(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='sync failed')

        fixed['done'] = False
        with patch.dict(os.environ, {'PILOT_IMAGES_STATE_DIR': str(self.state_dir)}), patch.object(
            cs, 'load_local_line_expectation', side_effect=fake_expectation
        ), patch.object(cs, 'default_ssh_probe', side_effect=probe_fix), patch.object(
            cs.subprocess, 'run', side_effect=fail_sync
        ):
            rc_fail, out_fail, err_fail = _run_cs_cli(
                ['warmup', '--hosts', 'worker-1', '--store-root', str(self.vms), '--json', 'macos27']
            )
        self.assertEqual(rc_fail, 1, msg=err_fail + out_fail)
        self.assertIs(json.loads(out_fail)['ok'], False)

        # Case D: CLI warmup returns 1 if sync exits 0 but host remains lagging afterwards
        def noop_sync(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout='ok', stderr='')

        fixed['done'] = False
        with patch.dict(os.environ, {'PILOT_IMAGES_STATE_DIR': str(self.state_dir)}), patch.object(
            cs, 'load_local_line_expectation', side_effect=fake_expectation
        ), patch.object(cs, 'default_ssh_probe', side_effect=probe_fix), patch.object(
            cs.subprocess, 'run', side_effect=noop_sync
        ):
            rc_lag, out_lag, err_lag = _run_cs_cli(
                ['warmup', '--hosts', 'worker-1', '--store-root', str(self.vms), '--json', 'macos27']
            )
        self.assertEqual(rc_lag, 1, msg=err_lag + out_lag)
        lag_data = json.loads(out_lag)
        self.assertIs(lag_data['ok'], False)
        self.assertIs(lag_data['after']['fully_synced'], False)

    def test_test_file_contains_no_cjk_characters(self):
        txt = Path(__file__).read_text(encoding='utf-8')
        match = CJK_RE.search(txt)
        self.assertIsNone(match, msg=f'Disallowed non-ASCII CJK character found: {match}')


if __name__ == '__main__':
    unittest.main()
