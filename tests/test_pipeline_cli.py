from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run_script(name: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / name), *args],
        cwd=ROOT, text=True, capture_output=True, timeout=120, check=False,
    )


def test_independent_sync_cli_and_target_verification(tmp_path):
    db = str(tmp_path / "cli.sqlite")
    synced = run_script(
        "sync_pipeline.py", "--db", db, "--org", "org-cli-test", "sync",
        "--source", "demo_beta", "--record-type", "financial", "--mode", "full",
        "--idempotency-key", "pytest-cli", "--verify",
    )
    assert synced.returncode == 0, synced.stderr + synced.stdout
    result = json.loads(synced.stdout)
    assert result["summary"]["read_count"] == 6
    assert result["summary"]["success_count"] == 6
    assert result["verification"][0]["verified"] is True
    run_id = result["runs"][0]["id"]

    replay = run_script(
        "sync_pipeline.py", "--db", db, "--org", "org-cli-test", "sync",
        "--source", "demo_beta", "--record-type", "financial", "--mode", "full",
        "--idempotency-key", "pytest-cli",
    )
    assert replay.returncode == 0
    assert json.loads(replay.stdout)["runs"][0]["idempotent_replay"] is True

    verified = run_script(
        "sync_pipeline.py", "--db", db, "--org", "org-cli-test", "verify", run_id,
    )
    assert verified.returncode == 0
    assert json.loads(verified.stdout)["verified_targets"]["financial_metrics"] == 6

    shown = run_script(
        "sync_pipeline.py", "--db", db, "--org", "org-cli-test", "show", run_id,
    )
    assert shown.returncode == 0
    assert len(json.loads(shown.stdout)["batches"]) == 3


def test_offline_verification_script_is_repeatable(tmp_path):
    db = str(tmp_path / "verification.sqlite")
    for _ in range(2):
        completed = run_script("verify_pipeline.py", "--db", db, "--org", "org-cli-verification")
        assert completed.returncode == 0, completed.stderr + completed.stdout
        result = json.loads(completed.stdout)
        assert result["ok"] is True
        assert all(result["checks"].values())
        assert result["full_sync"]["read_count"] == 21
        assert result["quarantine_open"] == 4
        assert result["risk"]["grade"]
        assert result["report_id"]
