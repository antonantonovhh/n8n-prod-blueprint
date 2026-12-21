#!/usr/bin/env python3
"""
n8n_backup.py — Production backup & integrity verifier for Self-Hosted n8n (Queue Mode).

Creates a consistent backup bundle containing:
  1. PostgreSQL custom-format dump (`n8n_db.dump`)
  2. Exported workflows (`workflows.json`)
  3. Encrypted credentials (`credentials.enc.json`, never decrypted on disk)
  4. SHA-256 `manifest.json` (with non-reversible encryption key fingerprint)

Supports retention pruning (`--keep-last`), offline bundle verification (`--verify-dir`),
atomic Prometheus textfile metrics (`--metrics-out`), and Telegram HTML reports.
Zero external Python dependencies (stdlib only).
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import shutil
import subprocess
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence


@dataclass
class BackupResult:
    run_id: str
    backup_dir: str
    success: bool
    duration_seconds: float
    total_bytes: int
    timestamp: int
    files: Dict[str, Dict[str, object]] = field(default_factory=dict)
    pruned_runs: List[str] = field(default_factory=list)
    encryption_key_fingerprint: str = ""
    error: str = ""


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def fingerprint_secret(secret: str) -> str:
    """Return a short non-reversible SHA-256 prefix so operators can verify key consistency."""
    if not secret:
        return "missing"
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:12]


def prune_old_backups(backup_root: Path, keep_last: int) -> List[str]:
    """Keep the newest `keep_last` timestamped backup directories (prefix `n8n_`)."""
    if keep_last < 1 or not backup_root.is_dir():
        return []
    candidates = sorted(
        [p for p in backup_root.iterdir() if p.is_dir() and p.name.startswith("n8n_")],
        key=lambda p: p.name,
        reverse=True,
    )
    removed: List[str] = []
    for old_dir in candidates[keep_last:]:
        shutil.rmtree(old_dir)
        removed.append(old_dir.name)
    return removed


def render_prometheus_metrics(res: BackupResult) -> str:
    lines = [
        "# HELP n8n_backup_success 1 if n8n backup completed and verified cleanly, 0 otherwise.",
        "# TYPE n8n_backup_success gauge",
        f"n8n_backup_success {1 if res.success else 0}",
        "# HELP n8n_backup_duration_seconds Total duration of n8n backup run in seconds.",
        "# TYPE n8n_backup_duration_seconds gauge",
        f"n8n_backup_duration_seconds {res.duration_seconds:.2f}",
        "# HELP n8n_backup_size_bytes Total size of backup artifacts in bytes.",
        "# TYPE n8n_backup_size_bytes gauge",
        f"n8n_backup_size_bytes {res.total_bytes}",
        "# HELP n8n_backup_last_run_timestamp Unix timestamp of last n8n backup attempt.",
        "# TYPE n8n_backup_last_run_timestamp gauge",
        f"n8n_backup_last_run_timestamp {res.timestamp}",
        "",
    ]
    return "\n".join(lines)


def write_metrics_atomic(res: BackupResult, metrics_path: Path) -> None:
    metrics_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = metrics_path.with_suffix(metrics_path.suffix + ".tmp")
    tmp.write_text(render_prometheus_metrics(res), encoding="utf-8")
    os.replace(str(tmp), str(metrics_path))


def format_telegram_report(res: BackupResult) -> str:
    icon = "🟢" if res.success else "🔴"
    status = "OK" if res.success else "FAILED"
    size_mb = res.total_bytes / (1024 * 1024)
    lines = [
        f"{icon} <b>n8n Backup Report: {status}</b>",
        f"• Run ID: <code>{html.escape(res.run_id)}</code>",
        f"• Size: <b>{size_mb:.2f} MB</b> | Duration: <b>{res.duration_seconds:.2f} s</b>",
        f"• Key Fingerprint: <code>{html.escape(res.encryption_key_fingerprint or 'n/a')}</code>",
    ]
    if res.pruned_runs:
        lines.append(f"• Pruned old runs: {len(res.pruned_runs)}")
    if res.error:
        lines.append(f"• Error: <code>{html.escape(res.error[:240])}</code>")
    return "\n".join(lines)


def send_telegram_report(res: BackupResult, bot_token: str, chat_id: str) -> None:
    if not bot_token or not chat_id:
        return
    payload = json.dumps(
        {
            "chat_id": chat_id,
            "text": format_telegram_report(res),
            "parse_mode": "HTML",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{bot_token}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        resp.read()


def verify_backup_dir(target_dir: Path) -> tuple[bool, List[str]]:
    """Verify manifest presence, non-zero file sizes, SHA-256 hashes, and JSON exports."""
    errors: List[str] = []
    manifest_path = target_dir / "manifest.json"
    if not manifest_path.is_file():
        return False, [f"Missing manifest.json in {target_dir}"]

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return False, [f"Invalid manifest.json: {exc}"]

    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        return False, ["manifest.json contains no file entries"]

    for rel_name, meta in files.items():
        artifact = target_dir / rel_name
        if not artifact.is_file():
            errors.append(f"Missing artifact: {rel_name}")
            continue
        actual_size = artifact.stat().st_size
        if actual_size <= 0:
            errors.append(f"Empty artifact: {rel_name}")
            continue
        if actual_size != meta.get("size_bytes"):
            errors.append(f"Size mismatch for {rel_name}: expected {meta.get('size_bytes')}, got {actual_size}")
        actual_sha = compute_sha256(artifact)
        if actual_sha != meta.get("sha256"):
            errors.append(f"SHA-256 mismatch for {rel_name}")
        if rel_name.endswith(".json"):
            try:
                json.loads(artifact.read_text(encoding="utf-8"))
            except Exception as exc:
                errors.append(f"Invalid JSON in {rel_name}: {exc}")

    return len(errors) == 0, errors


def run_backup(
    backup_root: Path,
    pg_container: str = "n8n-postgres",
    n8n_container: str = "n8n-main",
    pg_user: str = "n8n_app",
    pg_db: str = "n8n",
    container_backups_mount: str = "/backups",
    keep_last: int = 14,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> BackupResult:
    """Execute full n8n backup (Postgres + workflows + encrypted credentials) and write SHA-256 manifest."""
    start = time.monotonic()
    now_ts = int(time.time())
    run_id = datetime.now(timezone.utc).strftime("n8n_%Y%m%dT%H%M%SZ")
    run_dir = Path(backup_root).resolve() / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    container_run_dir = f"{container_backups_mount.rstrip('/')}/{run_id}"

    try:
        # 1. Verify N8N_ENCRYPTION_KEY is present inside n8n container (fingerprint only, never write key!)
        key_proc = runner(
            ["docker", "exec", n8n_container, "printenv", "N8N_ENCRYPTION_KEY"],
            check=True,
            capture_output=True,
            text=True,
        )
        key_fp = fingerprint_secret((key_proc.stdout or "").strip())
        if key_fp == "missing":
            raise RuntimeError("N8N_ENCRYPTION_KEY is empty inside n8n container")

        # 2. Consistent PostgreSQL custom-format dump
        pg_dump_path = run_dir / "n8n_db.dump"
        pg_proc = runner(
            ["docker", "exec", pg_container, "pg_dump", "-Fc", "-U", pg_user, pg_db],
            check=True,
            capture_output=True,
        )
        dump_bytes = pg_proc.stdout if isinstance(pg_proc.stdout, bytes) else (pg_proc.stdout or "").encode("utf-8")
        if not dump_bytes:
            raise RuntimeError("pg_dump returned empty output")
        pg_dump_path.write_bytes(dump_bytes)

        # 3. Export all workflows (JSON) and encrypted credentials (never --decrypted)
        runner(
            [
                "docker", "exec", n8n_container,
                "n8n", "export:workflow", "--all", "--pretty",
                f"--output={container_run_dir}/workflows.json",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        runner(
            [
                "docker", "exec", n8n_container,
                "n8n", "export:credentials", "--all",
                f"--output={container_run_dir}/credentials.enc.json",
            ],
            check=True,
            capture_output=True,
            text=True,
        )

        # 4. Build SHA-256 manifest
        artifacts = ["n8n_db.dump", "workflows.json", "credentials.enc.json"]
        file_meta: Dict[str, Dict[str, object]] = {}
        total_bytes = 0
        for name in artifacts:
            p = run_dir / name
            if not p.is_file() or p.stat().st_size == 0:
                raise RuntimeError(f"Expected backup artifact missing or empty: {p}")
            sz = p.stat().st_size
            total_bytes += sz
            file_meta[name] = {
                "size_bytes": sz,
                "sha256": compute_sha256(p),
            }

        manifest = {
            "run_id": run_id,
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "encryption_key_sha256_prefix": key_fp,
            "note": "N8N_ENCRYPTION_KEY is intentionally NOT stored here. Keep it in your offline password vault.",
            "files": file_meta,
        }
        (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

        # 5. Self-verify manifest hashes before pruning older runs
        ok, verify_errors = verify_backup_dir(run_dir)
        if not ok:
            raise RuntimeError(f"Post-backup verification failed: {'; '.join(verify_errors)}")

        pruned = prune_old_backups(Path(backup_root).resolve(), keep_last=keep_last)

        return BackupResult(
            run_id=run_id,
            backup_dir=str(run_dir),
            success=True,
            duration_seconds=round(time.monotonic() - start, 2),
            total_bytes=total_bytes,
            timestamp=now_ts,
            files=file_meta,
            pruned_runs=pruned,
            encryption_key_fingerprint=key_fp,
        )
    except Exception as exc:
        err_msg = str(exc)
        if isinstance(exc, subprocess.CalledProcessError):
            stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            err_msg = f"Command failed ({exc.returncode}): {stderr.strip() or exc}"
        return BackupResult(
            run_id=run_id,
            backup_dir=str(run_dir),
            success=False,
            duration_seconds=round(time.monotonic() - start, 2),
            total_bytes=0,
            timestamp=now_ts,
            error=err_msg,
        )


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Production backup & SHA-256 verifier for Self-Hosted n8n.")
    parser.add_argument("--backup-root", default="./backups", help="Host directory mounted into n8n as /backups")
    parser.add_argument("--pg-container", default="n8n-postgres")
    parser.add_argument("--n8n-container", default="n8n-main")
    parser.add_argument("--pg-user", default=os.getenv("POSTGRES_USER", "n8n_app"))
    parser.add_argument("--pg-db", default=os.getenv("POSTGRES_DB", "n8n"))
    parser.add_argument("--keep-last", type=int, default=14, help="Number of recent backup bundles to keep")
    parser.add_argument("--verify-dir", default="", help="Verify integrity of an existing backup bundle directory and exit")
    parser.add_argument("--metrics-out", default="", help="Optional Prometheus textfile path (.prom)")
    parser.add_argument("--notify-telegram", action="store_true", help="Send HTML report via TELEGRAM_BOT_TOKEN & TELEGRAM_CHAT_ID")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    if args.verify_dir:
        ok, errors = verify_backup_dir(Path(args.verify_dir))
        print(json.dumps({"verified": ok, "dir": args.verify_dir, "errors": errors}, ensure_ascii=False, indent=2))
        return 0 if ok else 1

    res = run_backup(
        backup_root=Path(args.backup_root),
        pg_container=args.pg_container,
        n8n_container=args.n8n_container,
        pg_user=args.pg_user,
        pg_db=args.pg_db,
        keep_last=args.keep_last,
    )
    if args.metrics_out:
        write_metrics_atomic(res, Path(args.metrics_out))

    if args.notify_telegram:
        send_telegram_report(
            res,
            bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        )

    print(json.dumps(res.__dict__, ensure_ascii=False, indent=2))
    return 0 if res.success else 1


if __name__ == "__main__":
    raise SystemExit(main())
