#!/usr/bin/env python3
"""Multi-host cluster base image sync monitor and warmup coordinator.

Inspects promoted base image associations (`inventorySha256`, `evidenceId`,
and collection timestamp) locally and across remote Tart/SSH hosts, reports
drift or stale replication past `--stale-hours`, lists only fully synced hosts
under `eligible_lease_hosts`, and warms up out-of-sync hosts via
`host/sync-images.zsh`.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import inventory as inventory_mod  # noqa: E402


def _parse_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    normalized = raw.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _discover_lines(repo_root: Path, requested_lines: list[str] | None = None) -> list[str]:
    if requested_lines:
        return [ln.strip() for ln in requested_lines if ln.strip()]
    images_dir = repo_root / "images"
    found: list[str] = []
    if images_dir.is_dir():
        for conf in sorted(images_dir.glob("*/line.conf")):
            found.append(conf.parent.name)
    return found


def load_local_line_expectation(
    repo_root: Path,
    line: str,
    store_root: Path | None = None,
) -> dict[str, Any]:
    """Read local portable inventory + base association metadata for `line`."""
    portable_path = repo_root / "images" / line / "applications.json"
    info: dict[str, Any] = {
        "line": line,
        "portable_exists": portable_path.is_file(),
        "inventory_sha256": None,
        "evidence_id": None,
        "raw_sha256": None,
        "collected_at": None,
        "base_vm": f"pilot-{line}-base",
    }
    line_conf = repo_root / "images" / line / "line.conf"
    if line_conf.is_file():
        for raw_line in line_conf.read_text(encoding="utf-8", errors="replace").splitlines():
            line_s = raw_line.strip()
            if line_s.startswith("BASE_VM="):
                val = line_s.split("=", 1)[1].strip().strip('"').strip("'")
                if val:
                    info["base_vm"] = val

    if portable_path.is_file():
        raw_bytes = portable_path.read_bytes()
        info["inventory_sha256"] = hashlib.sha256(raw_bytes).hexdigest()
        doc = json.loads(raw_bytes.decode("utf-8"))
        prov = doc.get("provenance") or {}
        inv = doc.get("inventory") or {}
        info["evidence_id"] = prov.get("evidenceId")
        info["raw_sha256"] = prov.get("rawSha256")
        info["collected_at"] = inv.get("collectedAt")

    if store_root is not None:
        assoc_path = inventory_mod.state_directory(store_root) / "base" / f"{line}.json"
        if assoc_path.is_file():
            assoc = json.loads(assoc_path.read_text(encoding="utf-8"))
            if assoc.get("inventorySha256"):
                info["inventory_sha256"] = assoc["inventorySha256"]
            info["local_association_exists"] = True
        else:
            info["local_association_exists"] = False
    return info


def default_ssh_probe(host: str, line: str, store_root: Path) -> dict[str, Any]:
    """Query a remote VM host over SSH for its adopted base association + portable metadata."""
    repo_rel = None
    try:
        repo_rel = REPO_ROOT.relative_to(Path.home())
    except ValueError:
        repo_rel = None

    remote_script = f"""python3 - <<'PY'
import hashlib, json, os
from pathlib import Path

root = Path({str(store_root)!r}).expanduser()
canonical = str(root.resolve())
state_dir = Path(os.environ.get('PILOT_IMAGES_STATE_DIR') or str(Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state') / 'pilot-images')).expanduser()
assoc_path = state_dir / 'stores' / hashlib.sha256(canonical.encode('utf-8')).hexdigest() / 'base' / ({line!r} + '.json')
out = {{'host': {host!r}, 'line': {line!r}, 'reachable': True, 'present': False}}
if assoc_path.is_file():
    data = json.loads(assoc_path.read_text(encoding='utf-8'))
    out['present'] = True
    out['inventory_sha256'] = data.get('inventorySha256')
    out['base_vm'] = (data.get('base') or {{}}).get('base_vm')
repo_rel = {str(repo_rel) if repo_rel is not None else ''!r}
if repo_rel:
    port = Path.home() / repo_rel / 'images' / {line!r} / 'applications.json'
    if port.is_file():
        pdoc = json.loads(port.read_text(encoding='utf-8'))
        out['evidence_id'] = (pdoc.get('provenance') or {{}}).get('evidenceId')
        out['collected_at'] = (pdoc.get('inventory') or {{}}).get('collectedAt')
print(json.dumps(out))
PY"""
    cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        host,
        "export PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin; " + remote_script,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        return {
            "host": host,
            "line": line,
            "reachable": False,
            "present": False,
            "error": (proc.stderr or proc.stdout or f"ssh exited {proc.returncode}").strip(),
        }
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _evaluate_catalog_report(
    catalog: dict[str, Any],
    lines: list[str] | None,
    stale_hours: float,
    now_utc: str | None,
) -> dict[str, Any]:
    ref_now = _parse_utc(now_utc) if now_utc else datetime.now(timezone.utc)
    if ref_now is None:
        ref_now = datetime.now(timezone.utc)

    raw_lines = catalog.get("lines") if isinstance(catalog.get("lines"), dict) else {}
    target_lines = lines or list(raw_lines.keys())
    line_reports: list[dict[str, Any]] = []
    alerts: list[str] = []

    for ln in target_lines:
        spec = raw_lines.get(ln) or {}
        expected = dict(spec.get("expected") or {})
        exp_sha = expected.get("inventory_sha256")
        exp_ev = expected.get("evidence_id")
        exp_gen = expected.get("generation")

        host_entries = list(spec.get("hosts") or [])
        if exp_gen is None:
            gens = [
                int(h["generation"])
                for h in host_entries
                if h.get("reachable", True) is not False
                and h.get("present", True) is not False
                and h.get("generation") is not None
                and not isinstance(h.get("generation"), bool)
            ]
            exp_gen = max(gens) if gens else None

        evaluated: list[dict[str, Any]] = []
        synced_hosts: list[str] = []
        lagging_hosts: list[str] = []
        missing_hosts: list[str] = []
        unreachable_hosts: list[str] = []
        line_alerts: list[str] = []

        for h in host_entries:
            host_name = str(h.get("host") or h.get("instance") or "").strip()
            if not host_name:
                continue
            reachable = h.get("reachable", True) is not False
            present = h.get("present", True) is not False
            h_sha = h.get("inventory_sha256") or h.get("inventorySha256")
            h_ev = h.get("evidence_id") or h.get("evidenceId")
            h_gen_raw = h.get("generation")
            h_gen = int(h_gen_raw) if h_gen_raw is not None and not isinstance(h_gen_raw, bool) else None

            explicit_lag = h.get("lag_hours") if h.get("lag_hours") is not None else h.get("lag_age_hours")
            lag_age_hours: float | None = None
            if explicit_lag is not None:
                lag_age_hours = max(0.0, round(float(explicit_lag), 2))
            else:
                h_ts = _parse_utc(h.get("collected_at") or h.get("updated_at"))
                if h_ts is not None:
                    lag_age_hours = max(0.0, round((ref_now - h_ts).total_seconds() / 3600.0, 2))

            if not reachable:
                status = "unreachable"
                unreachable_hosts.append(host_name)
            elif not present:
                status = "missing"
                missing_hosts.append(host_name)
            else:
                sha_mismatch = exp_sha is not None and h_sha != exp_sha
                ev_mismatch = exp_ev is not None and h_ev is not None and h_ev != exp_ev
                gen_lag = exp_gen is not None and (h_gen is None or h_gen < int(exp_gen))
                explicit_lag_flag = h.get("synced") is False or str(h.get("sync_status") or "").lower() in ("lagging", "stale")
                if sha_mismatch or ev_mismatch or gen_lag or explicit_lag_flag:
                    status = "lagging"
                    lagging_hosts.append(host_name)
                else:
                    status = "synced"
                    synced_hosts.append(host_name)

            stale = bool(status != "synced" and lag_age_hours is not None and lag_age_hours >= float(stale_hours))
            evaluated.append(
                {
                    "host": host_name,
                    "reachable": reachable,
                    "present": present,
                    "inventory_sha256": h_sha,
                    "evidence_id": h_ev,
                    "generation": h_gen,
                    "sync_status": status,
                    "lag_age_hours": lag_age_hours,
                    "stale": stale,
                }
            )

        drift_parts: list[str] = []
        if lagging_hosts:
            drift_parts.append(f"lagging={','.join(lagging_hosts)}")
        if missing_hosts:
            drift_parts.append(f"missing={','.join(missing_hosts)}")
        if unreachable_hosts:
            drift_parts.append(f"unreachable={','.join(unreachable_hosts)}")
        if drift_parts:
            msg = f"[DRIFT] {ln} has out-of-sync hosts ({'; '.join(drift_parts)}). Run cluster-sync warmup before scheduling."
            line_alerts.append(msg)
            alerts.append(msg)

        for ev in evaluated:
            if ev["stale"]:
                s_msg = f"[STALE] {ln} host {ev['host']} has lagged for {ev['lag_age_hours']}h (>= {float(stale_hours)}h)."
                line_alerts.append(s_msg)
                alerts.append(s_msg)

        line_reports.append(
            {
                "line": ln,
                "expected": expected,
                "fully_synced": bool(evaluated) and len(synced_hosts) == len(evaluated),
                "synced_hosts": synced_hosts,
                "lagging_hosts": lagging_hosts,
                "missing_hosts": missing_hosts,
                "unreachable_hosts": unreachable_hosts,
                "alerts": line_alerts,
                "hosts": evaluated,
            }
        )

    if line_reports:
        host_sets = [set(rep["synced_hosts"]) for rep in line_reports]
        eligible = [
            h
            for h in line_reports[0]["synced_hosts"]
            if all(h in s for s in host_sets)
        ]
    else:
        eligible = []

    return {
        "stale_hours": float(stale_hours),
        "fully_synced": bool(line_reports) and all(rep["fully_synced"] for rep in line_reports),
        "eligible_lease_hosts": eligible,
        "alerts": alerts,
        "lines": line_reports,
    }


def collect_cluster_status(
    *,
    repo_root: Path = REPO_ROOT,
    hosts: list[str] | None = None,
    lines: list[str] | None = None,
    store_root: Path | None = None,
    stale_hours: float = 24.0,
    catalog_json: str | None = None,
    now_utc: str | None = None,
    probe_fn: Callable[[str, str, Path], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Collect multi-host image sync parity from local state + SSH probes (or a fixture `--catalog-json`)."""
    if catalog_json is not None:
        raw = json.loads(Path(catalog_json).read_text(encoding="utf-8"))
        return _evaluate_catalog_report(raw, lines, stale_hours=stale_hours, now_utc=now_utc)

    resolved_root = store_root or (Path(os.environ["TART_HOME"]) / "vms" if os.environ.get("VM_ENVIRONMENT_FILE") else Path.home() / ".tart" / "vms")
    target_lines = _discover_lines(repo_root, lines)
    target_hosts = [h.strip() for h in (hosts or []) if h.strip()]
    probe = probe_fn or default_ssh_probe

    synthetic: dict[str, Any] = {"lines": {}}
    for ln in target_lines:
        expected = load_local_line_expectation(repo_root, ln, store_root=resolved_root)
        probed_hosts = [probe(h, ln, resolved_root) for h in target_hosts]
        synthetic["lines"][ln] = {"expected": expected, "hosts": probed_hosts}
    return _evaluate_catalog_report(synthetic, target_lines, stale_hours=stale_hours, now_utc=now_utc)


def warmup_cluster(
    *,
    repo_root: Path = REPO_ROOT,
    hosts: list[str],
    lines: list[str] | None = None,
    store_root: Path | None = None,
    stale_hours: float = 24.0,
    force: bool = False,
    dry_run: bool = False,
    now_utc: str | None = None,
    probe_fn: Callable[[str, str, Path], dict[str, Any]] | None = None,
    run_sync_fn: Callable[[list[str], Path], subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Warm up out-of-sync hosts by invoking `host/sync-images.zsh <host> <lines...>`."""
    target_lines = _discover_lines(repo_root, lines)
    before = collect_cluster_status(
        repo_root=repo_root,
        hosts=hosts,
        lines=target_lines,
        store_root=store_root,
        stale_hours=stale_hours,
        now_utc=now_utc,
        probe_fn=probe_fn,
    )

    lines_needed_by_host: dict[str, list[str]] = {h: [] for h in hosts}
    for rep in before["lines"]:
        ln = rep["line"]
        if force:
            for h in hosts:
                lines_needed_by_host.setdefault(h, []).append(ln)
            continue
        for host_rec in rep["hosts"]:
            if host_rec["sync_status"] in ("lagging", "missing"):
                lines_needed_by_host.setdefault(host_rec["host"], []).append(ln)

    sync_script = repo_root / "host" / "sync-images.zsh"
    runner = run_sync_fn or (
        lambda cmd, cwd: subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, check=False)
    )

    actions: list[dict[str, Any]] = []
    any_failure = False
    for host_name in hosts:
        needed = lines_needed_by_host.get(host_name) or []
        if not needed:
            actions.append({"host": host_name, "lines": [], "status": "skipped_already_synced"})
            continue
        cmd = ["zsh", str(sync_script), host_name, *needed]
        if dry_run:
            actions.append({"host": host_name, "lines": needed, "command": cmd, "status": "dry_run"})
            continue
        proc = runner(cmd, repo_root)
        ok = proc.returncode == 0
        if not ok:
            any_failure = True
        actions.append(
            {
                "host": host_name,
                "lines": needed,
                "command": cmd,
                "returncode": proc.returncode,
                "status": "synced" if ok else "failed",
                "stderr": (proc.stderr or "").strip(),
            }
        )

    after = (
        before
        if dry_run
        else collect_cluster_status(
            repo_root=repo_root,
            hosts=hosts,
            lines=target_lines,
            store_root=store_root,
            stale_hours=stale_hours,
            now_utc=now_utc,
            probe_fn=probe_fn,
        )
    )
    ok = (not any_failure) and (dry_run or after["fully_synced"])
    return {
        "dry_run": dry_run,
        "force": force,
        "ok": ok,
        "actions": actions,
        "before": before,
        "after": after,
    }


def format_status_table(report: dict[str, Any]) -> str:
    """Format cluster status report as an ASCII table plus eligible lease hosts and alerts."""
    rows: list[tuple[str, str, str, str, str]] = [
        ("LINE", "HOST", "INVENTORY_SHA256", "SYNC_STATUS", "STALE")
    ]
    for rep in report.get("lines") or []:
        ln = str(rep.get("line") or "")
        for h in rep.get("hosts") or []:
            sha_short = str(h.get("inventory_sha256") or "-")[:12]
            stale_s = f"yes ({h.get('lag_age_hours')}h)" if h.get("stale") else "no"
            rows.append((ln, str(h.get("host") or ""), sha_short, str(h.get("sync_status") or ""), stale_s))
    widths = [max(len(r[c]) for r in rows) for c in range(5)]
    out = ["  ".join(r[c].ljust(widths[c]) for c in range(5)).rstrip() for r in rows]
    eligible = report.get("eligible_lease_hosts") or []
    out.append("")
    out.append("ELIGIBLE_LEASE_HOSTS: " + (", ".join(eligible) if eligible else "none"))
    out.append("ALERTS:")
    alerts = report.get("alerts") or []
    if alerts:
        for alert in alerts:
            out.append(f"- {alert}")
    else:
        out.append("- none")
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Monitor multi-host image sync parity and warm up lagging VM hosts."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_stat = sub.add_parser("status", help="Inspect multi-host base image replication parity.")
    p_stat.add_argument("--hosts", default="", help="Comma-separated remote SSH hosts.")
    p_stat.add_argument("--lines", default="", help="Comma-separated image lines (default: all discovered).")
    p_stat.add_argument("--store-root", default=None, help="Optional override Tart VMs directory.")
    p_stat.add_argument("--stale-hours", type=float, default=24.0, help="Staleness alert threshold in hours.")
    p_stat.add_argument("--catalog-json", default=None, help="Optional offline JSON catalog instead of live SSH.")
    p_stat.add_argument("--now", default=None, help="Optional ISO-8601 UTC timestamp for deterministic staleness.")
    p_stat.add_argument("--json", action="store_true", help="Emit JSON report.")
    p_stat.add_argument("--strict", action="store_true", help="Exit 1 when any host is out of sync.")

    p_warm = sub.add_parser("warmup", help="Warm up lagging/missing VM hosts using host/sync-images.zsh.")
    p_warm.add_argument("--hosts", required=True, help="Comma-separated remote SSH hosts to warm up.")
    p_warm.add_argument("lines", nargs="*", help="Optional image lines to warm up (default: all discovered).")
    p_warm.add_argument("--store-root", default=None, help="Optional override Tart VMs directory.")
    p_warm.add_argument("--stale-hours", type=float, default=24.0)
    p_warm.add_argument("--force", action="store_true", help="Sync all specified lines even if hashes match.")
    p_warm.add_argument("--dry-run", action="store_true", help="Print warmup plan without executing sync-images.zsh.")
    p_warm.add_argument("--now", default=None)
    p_warm.add_argument("--json", action="store_true", help="Emit JSON output.")

    args = parser.parse_args()
    if args.cmd == "status":
        hosts = [h.strip() for h in args.hosts.split(",") if h.strip()]
        lines = [ln.strip() for ln in args.lines.split(",") if ln.strip()] or None
        report = collect_cluster_status(
            hosts=hosts,
            lines=lines,
            store_root=Path(args.store_root) if args.store_root else None,
            stale_hours=args.stale_hours,
            catalog_json=args.catalog_json,
            now_utc=args.now,
        )
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(format_status_table(report))
        if args.strict and not report["fully_synced"]:
            return 1
        return 0

    if args.cmd == "warmup":
        hosts = [h.strip() for h in args.hosts.split(",") if h.strip()]
        if not hosts:
            parser.error("warmup requires at least one host via --hosts.")
        result = warmup_cluster(
            hosts=hosts,
            lines=args.lines or None,
            store_root=Path(args.store_root) if args.store_root else None,
            stale_hours=args.stale_hours,
            force=args.force,
            dry_run=args.dry_run,
            now_utc=args.now,
        )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(format_status_table(result["after"]))
        return 0 if result["ok"] else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
