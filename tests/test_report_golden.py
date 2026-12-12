"""报告产出金样（golden）：重构前后必须逐字一致。

用途：`generate_onepager_report` / `generate_credit_report` 有大量重复骨架，
合并时最怕「看起来等价、实际改了措辞或字段」。这里把三个 fixture × 两种模板的
产出固化下来，重构后逐字对比。

快照在独立子进程 + 独立临时目录里采集，避免被同进程其他用例 seed 的 pilot 规则
挤占 Top 风险点（否则金样随执行顺序漂移）。

更新金样：`UPDATE_GOLDEN=1 pytest tests/test_report_golden.py`
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

GOLDEN = Path(__file__).parent / "golden" / "reports.json"
SNAPSHOT = Path(__file__).parent / "_report_snapshot.py"
FIXTURES = ["healthy", "risky", "defaulted"]


def _diff(got, want, path: str = "") -> list[str]:
    """列出不一致的叶子路径，避免 assert 打印整段字典。"""
    if isinstance(got, dict) and isinstance(want, dict):
        out = []
        for key in sorted(set(got) | set(want)):
            if key not in got:
                out.append(f"{path}.{key}=<缺失>")
            elif key not in want:
                out.append(f"{path}.{key}=<多出>")
            else:
                out.extend(_diff(got[key], want[key], f"{path}.{key}"))
        return out
    if isinstance(got, list) and isinstance(want, list):
        if len(got) != len(want):
            return [f"{path}: 长度 {len(got)} != {len(want)}"]
        out = []
        for idx, (a, b) in enumerate(zip(got, want, strict=True)):
            out.extend(_diff(a, b, f"{path}[{idx}]"))
        return out
    return [] if got == want else [f"{path}: {got!r} != {want!r}"]


def _snapshot(tmp_path: Path) -> dict:
    repo_root = Path(__file__).resolve().parents[1]
    # 规则目录复制一份：既不读仓库里可能被历史污染的文件，也不回写仓库
    rules_src = repo_root / "content" / "rules"
    rules_dst = tmp_path / "rules"
    shutil.copytree(rules_src, rules_dst, dirs_exist_ok=True)
    env = {
        **os.environ,
        "BIZATLAS_AUTH_DISABLED": "true",
        "BIZATLAS_DB_PATH": str(tmp_path / "bizatlas.sqlite"),
        "BIZATLAS_UPLOAD_DIR": str(tmp_path / "uploads"),
        "BIZATLAS_EXPORT_DIR": str(tmp_path / "exports"),
        "BIZATLAS_RULES_DIR": str(rules_dst),
        "PYTHONPATH": os.pathsep.join([str(repo_root / "packages"), str(repo_root)]),
    }
    proc = subprocess.run(
        [sys.executable, str(SNAPSHOT)],
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert proc.returncode == 0, f"快照子进程失败：{proc.stderr[-2000:]}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_report_outputs_match_golden(tmp_path):
    current = _snapshot(tmp_path)
    if os.environ.get("UPDATE_GOLDEN") == "1" or not GOLDEN.exists():
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(
            json.dumps(current, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
        )
        pytest.skip("golden 已更新")

    expected = json.loads(GOLDEN.read_text(encoding="utf-8"))
    for fixture in FIXTURES:
        for kind in ("onepager", "credit"):
            got, want = current[fixture][kind], expected[fixture][kind]
            diff = _diff(got, want)
            assert not diff, f"{fixture}/{kind} 产出与金样不一致：{diff}"
