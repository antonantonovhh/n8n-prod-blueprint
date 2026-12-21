"""Automated tests for Self-Hosted n8n Production Blueprint, workflows, schemas, and backup tool."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import List

from scripts.n8n_backup import (
    BackupResult,
    fingerprint_secret,
    format_telegram_report,
    run_backup,
    verify_backup_dir,
    write_metrics_atomic,
)

ROOT_DIR = Path(__file__).resolve().parent.parent
WF_INTAKE = ROOT_DIR / "workflows" / "01_intake_llm_json_dedupe.json"
WF_ERROR = ROOT_DIR / "workflows" / "02_global_error_handler_telegram.json"
SCHEMA_FILE = ROOT_DIR / "schemas" / "order_intake.schema.json"


class TestN8nWorkflows(unittest.TestCase):
    def _assert_workflow_graph_valid(self, path: Path) -> dict:
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertIn("nodes", data)
        self.assertIn("connections", data)
        self.assertGreater(len(data["nodes"]), 2)

        names = [n["name"] for n in data["nodes"]]
        ids = [n["id"] for n in data["nodes"]]
        self.assertEqual(len(names), len(set(names)), f"Duplicate node names in {path.name}")
        self.assertEqual(len(ids), len(set(ids)), f"Duplicate node IDs in {path.name}")
        name_set = set(names)

        for src_name, conn_types in data["connections"].items():
            self.assertIn(src_name, name_set, f"Connection source missing in {path.name}: {src_name}")
            for branches in conn_types.values():
                for branch in branches:
                    for edge in branch:
                        self.assertIn(
                            edge["node"],
                            name_set,
                            f"Connection target missing in {path.name}: {edge['node']}",
                        )
        return data

    def test_both_workflows_have_valid_graphs_and_error_wiring(self) -> None:
        wf1 = self._assert_workflow_graph_valid(WF_INTAKE)
        wf2 = self._assert_workflow_graph_valid(WF_ERROR)

        # Workflow 01 must point its errorWorkflow to Workflow 02
        self.assertEqual(wf1["settings"]["errorWorkflow"], wf2["id"])

        wf1_types = {n["type"] for n in wf1["nodes"]}
        for required_type in (
            "n8n-nodes-base.webhook",
            "n8n-nodes-base.extractFromFile",
            "n8n-nodes-base.crypto",
            "n8n-nodes-base.redis",
            "n8n-nodes-base.httpRequest",
            "n8n-nodes-base.code",
            "n8n-nodes-base.telegram",
            "n8n-nodes-base.respondToWebhook",
        ):
            self.assertIn(required_type, wf1_types)

        wf2_types = {n["type"] for n in wf2["nodes"]}
        self.assertIn("n8n-nodes-base.errorTrigger", wf2_types)
        self.assertIn("n8n-nodes-base.redis", wf2_types)
        self.assertIn("n8n-nodes-base.telegram", wf2_types)

    def test_order_intake_schema_synced_with_llm_node(self) -> None:
        schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
        self.assertFalse(schema["additionalProperties"])
        self.assertIn("order_items", schema["required"])
        self.assertIn("inn", schema["required"])

        wf1 = json.loads(WF_INTAKE.read_text(encoding="utf-8"))
        llm_nodes = [n for n in wf1["nodes"] if "LLM:" in n["name"]]
        self.assertEqual(len(llm_nodes), 1)
        json_body = llm_nodes[0]["parameters"]["jsonBody"]
        self.assertIn("json_schema", json_body)
        self.assertIn("strict: true", json_body)
        for field_name in schema["required"]:
            self.assertIn(field_name, json_body, f"Required schema field missing in LLM node: {field_name}")


class TestN8nBackupScript(unittest.TestCase):
    def test_full_backup_verify_metrics_and_retention(self) -> None:
        secret_key = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        commands: List[List[str]] = []

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "backups"
            root.mkdir()
            # Pre-seed 2 older backup directories to test keep_last=2 retention
            for old in ("n8n_20260101T000000Z", "n8n_20260102T000000Z"):
                (root / old).mkdir()
                (root / old / "manifest.json").write_text("{}", encoding="utf-8")

            def fake_runner(cmd, **kwargs):
                commands.append(list(cmd))
                if "printenv" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout=secret_key + "\n", stderr="")
                if "pg_dump" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout=b"PGDMP_VALID_BINARY_PAYLOAD", stderr=b"")
                if "export:workflow" in cmd:
                    out_arg = [c for c in cmd if c.startswith("--output=")][0].split("=", 1)[1]
                    rel = out_arg.split("/backups/", 1)[1]
                    target = root / rel
                    target.write_text(json.dumps([{"id": "1", "name": "Demo"}]), encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0, stdout="exported", stderr="")
                if "export:credentials" in cmd:
                    # Must never export decrypted credentials
                    self.assertNotIn("--decrypted", cmd)
                    out_arg = [c for c in cmd if c.startswith("--output=")][0].split("=", 1)[1]
                    rel = out_arg.split("/backups/", 1)[1]
                    target = root / rel
                    target.write_text(json.dumps([{"id": "c1", "data": "U2FsdGVkX1..."}]), encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0, stdout="exported", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            res = run_backup(backup_root=root, keep_last=2, runner=fake_runner)
            self.assertTrue(res.success, res.error)
            self.assertEqual(res.encryption_key_fingerprint, fingerprint_secret(secret_key))
            self.assertEqual(res.pruned_runs, ["n8n_20260101T000000Z"])

            # Verify raw encryption key NEVER appears in manifest.json
            run_dir = Path(res.backup_dir)
            manifest_raw = (run_dir / "manifest.json").read_text(encoding="utf-8")
            self.assertNotIn(secret_key, manifest_raw)
            self.assertIn(fingerprint_secret(secret_key), manifest_raw)

            # Verify tamper detection on SHA-256 mismatch
            ok, errs = verify_backup_dir(run_dir)
            self.assertTrue(ok, errs)

            (run_dir / "workflows.json").write_text('[{"tampered": true}]', encoding="utf-8")
            ok_after, errs_after = verify_backup_dir(run_dir)
            self.assertFalse(ok_after)
            self.assertTrue(any("SHA-256 mismatch" in e or "Size mismatch" in e for e in errs_after))

            # Verify atomic Prometheus textfile write
            prom_path = Path(tmp) / "metrics" / "n8n_backup.prom"
            write_metrics_atomic(res, prom_path)
            prom_txt = prom_path.read_text(encoding="utf-8")
            self.assertIn("n8n_backup_success 1", prom_txt)
            self.assertFalse(prom_path.with_suffix(".prom.tmp").exists())

    def test_missing_encryption_key_fails_and_telegram_escapes_html(self) -> None:
        def no_key_runner(cmd, **kwargs):
            if "printenv" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            res = run_backup(backup_root=Path(tmp), runner=no_key_runner)
            self.assertFalse(res.success)
            self.assertIn("N8N_ENCRYPTION_KEY", res.error)

        fake_err = BackupResult(
            run_id="n8n_<test>",
            backup_dir="/backups/test",
            success=False,
            duration_seconds=0.42,
            total_bytes=0,
            timestamp=1700000000,
            error='pg_dump failed: <fatal> & "timeout"',
        )
        html_msg = format_telegram_report(fake_err)
        self.assertIn("n8n_&lt;test&gt;", html_msg)
        self.assertIn("&lt;fatal&gt; &amp; &quot;timeout&quot;", html_msg)


class TestProductionStackConfigs(unittest.TestCase):
    def test_docker_compose_queue_mode_and_isolation(self) -> None:
        compose = (ROOT_DIR / "docker-compose.yml").read_text(encoding="utf-8")
        for token in (
            "EXECUTIONS_MODE: queue",
            "OFFLOAD_MANUAL_EXECUTIONS_TO_WORKERS",
            "QUEUE_HEALTH_CHECK_ACTIVE",
            "N8N_ENCRYPTION_KEY",
            "N8N_PROXY_HOPS",
            "EXECUTIONS_DATA_PRUNE",
            "N8N_METRICS",
            "n8n-main:",
            "n8n-worker:",
            "postgres:",
            "redis:",
            "caddy:",
        ):
            self.assertIn(token, compose)
        # Postgres and Redis must never be exposed on host ports
        self.assertNotIn("5432:5432", compose)
        self.assertNotIn("6379:6379", compose)

    def test_caddyfile_blocks_metrics_and_enables_sse(self) -> None:
        caddy = (ROOT_DIR / "caddy" / "Caddyfile").read_text(encoding="utf-8")
        self.assertIn("@metrics path /metrics*", caddy)
        self.assertIn("respond @metrics 403", caddy)
        self.assertIn("flush_interval -1", caddy)

    def test_systemd_units_present(self) -> None:
        svc = (ROOT_DIR / "systemd" / "n8n-backup.service").read_text(encoding="utf-8")
        tmr = (ROOT_DIR / "systemd" / "n8n-backup.timer").read_text(encoding="utf-8")
        self.assertIn("n8n_backup.py", svc)
        self.assertIn("OnCalendar=", tmr)


if __name__ == "__main__":
    unittest.main()
