from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from bizatlas.data.db import get_connection
from bizatlas.ingest.fixtures import fixtures_root, load_fixture_company
from bizatlas.tenancy.context import try_current_org_id


def load_fixture_graph(fixture_id: str) -> dict[str, Any] | None:
    path = fixtures_root() / fixture_id / "graph.json"
    if not path.exists():
        return None
    import json

    return json.loads(path.read_text(encoding="utf-8"))


def load_stored_graph(company_id: str, org_id: str | None = None) -> dict[str, Any] | None:
    """读取管道已写入的关联表；没有关系时返回 None，保留原有空图谱契约。"""
    org = org_id or try_current_org_id()
    if not org:
        return None
    conn = get_connection()
    try:
        company = conn.execute(
            "SELECT name FROM companies WHERE id=? AND org_id=?", (company_id, org)
        ).fetchone()
        if not company:
            return None
        rows = conn.execute(
            "SELECT src,rel,dst,props_json FROM entities_relations "
            "WHERE company_id=? AND org_id=? ORDER BY id",
            (company_id, org),
        ).fetchall()
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()
    if not rows:
        return None

    root_name = company["name"]
    nodes: dict[str, dict[str, Any]] = {}

    def node(name: str, *, root: bool = False) -> str:
        is_root = root or name in {company_id, root_name}
        node_id = (
            company_id if is_root else "n-" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]
        )
        nodes.setdefault(
            node_id,
            {
                "id": node_id,
                "name": root_name if is_root else name,
                "category": "主体" if is_root else "关联",
                "risk": "self" if is_root else "normal",
            },
        )
        return node_id

    node(root_name, root=True)
    edges = []
    for row in rows:
        src, dst = str(row["src"] or company_id), str(row["dst"] or "未知关联方")
        props = json.loads(row["props_json"] or "{}")
        edges.append({"source": node(src), "target": node(dst), "rel": row["rel"], "props": props})
    return {
        "nodes": list(nodes.values()),
        "edges": edges,
        "note": "来自数据管道已入库的关联记录",
    }


def build_guarantee_graph(company_id: str, fixture_id: str | None = None) -> dict[str, Any]:
    """Return nodes/edges for前端 ECharts graph. Prefer fixture graph.json."""
    if fixture_id:
        g = load_fixture_graph(fixture_id)
        if g:
            return g
        # synthesize from company name + guarantee layers metric
        data = load_fixture_company(fixture_id)
        name = data.get("name") or fixture_id
        layers = 1
        for m in data.get("metrics") or []:
            if m.get("name") == "担保链层级":
                layers = int(m.get("value") or 1)
        return _synthesize(name, layers, dishonest=bool((data.get("events") or {}).get("失信被执行")))

    stored = load_stored_graph(company_id)
    if stored:
        return stored
    return {
        "nodes": [{"id": company_id, "name": company_id, "category": "主体"}],
        "edges": [],
        "note": "无图谱数据；上传工商关系或使用含 graph.json 的 fixtures",
    }


def _synthesize(root_name: str, layers: int, *, dishonest: bool) -> dict[str, Any]:
    nodes = [{"id": "n0", "name": root_name, "category": "主体", "risk": "self"}]
    edges = []
    prev = "n0"
    for i in range(1, max(1, layers) + 1):
        nid = f"n{i}"
        label = f"关联担保方{i}"
        risk = "high" if i == layers and dishonest else ("warn" if i >= 3 else "normal")
        nodes.append({"id": nid, "name": label, "category": "担保", "risk": risk})
        edges.append({"source": prev, "target": nid, "rel": "担保"})
        prev = nid
    if dishonest:
        nodes[-1]["name"] = nodes[-1]["name"] + "（被执行）"
    return {
        "nodes": nodes,
        "edges": edges,
        "note": "由担保链层级合成的演示图谱（非工商实扫）",
    }
