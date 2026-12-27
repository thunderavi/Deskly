"""Flowchart Studio backend core (Phase 1).

Single source of truth: structured JSON graph in Postgres.
Both the React Flow UI and read-only Mermaid code are derived from it.
Includes:
- 10 validated atomic tools:
  create_flowchart, get_flowchart, add_node, update_node, delete_node,
  connect_nodes, update_edge, delete_edge, add_test, run_test
- Atomic patch validation (unique IDs, no broken links, 1 start, >=1 end)
- Optimistic version concurrency (stale edits rejected with VersionConflictError)
- Manual position & edit preservation
- Safe pure-Python structured condition evaluator (NO eval, NO LLM)
- Guardrails (prompt injection, PII redaction, HR/IT topic scope) on every AI request
- Real Groq token usage logging (never guessed savings percentages)
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import secrets
from collections import deque
from pathlib import Path
from typing import Any, Literal

import psycopg
from langchain_core.messages import HumanMessage, SystemMessage
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, field_validator

from app.agent import _get_llm, _invoke_with_cooldown, get_rag
from app.guardrails import (
    check_injection_and_scope,
    detect_prompt_injection,
    redact_pii,
)

# ---------------------------------------------------------------------------
# Constants & Custom Exceptions
# ---------------------------------------------------------------------------

VALID_NODE_TYPES = ("start", "step", "decision", "approval", "end")
VALID_ORIGINS = ("policy", "user_defined")
VALID_OPS = ("always", "==", "!=", ">", ">=", "<", "<=", "in", "contains", "exists")
ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")


class FlowchartValidationError(ValueError):
    """Raised when a graph or patch violates structural or schema invariants."""


class VersionConflictError(RuntimeError):
    """Raised when expected_version does not match the current DB version."""

    def __init__(self, expected: int, actual: int):
        super().__init__(
            f"Version conflict: expected v{expected}, but chart is now at v{actual}. Reload and retry."
        )
        self.expected = expected
        self.actual = actual


class GuardrailBlockedError(RuntimeError):
    """Raised when a flowchart request is blocked by injection or topic-scope guardrails."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason
        self.message = message


# ---------------------------------------------------------------------------
# Pydantic Data Models
# ---------------------------------------------------------------------------

class FlowPosition(BaseModel):
    x: float = 0.0
    y: float = 0.0


class FlowNode(BaseModel):
    id: str
    type: Literal["start", "step", "decision", "approval", "end"]
    label: str = Field(..., min_length=1, max_length=100)
    note: str = Field(default="", max_length=400)
    origin: Literal["policy", "user_defined"] = "user_defined"
    source_ref: str = Field(default="", max_length=160)
    source_file: str = Field(default="", max_length=120)
    section: str = Field(default="", max_length=160)
    supporting_quote: str = Field(default="", max_length=500)
    quote_verified: bool | None = None
    position: FlowPosition = Field(default_factory=FlowPosition)

    @field_validator("id")
    @classmethod
    def check_id(cls, v: str) -> str:
        s = v.strip()
        if not ID_RE.match(s):
            raise ValueError(f"Invalid node id '{v}'. Use letters, digits, '_' or '-' (1-32 chars).")
        return s

    @field_validator("label")
    @classmethod
    def check_label(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("Node label cannot be empty.")
        return s


class ConditionLeaf(BaseModel):
    field: str = Field(default="", max_length=64)
    op: Literal["always", "==", "!=", ">", ">=", "<", "<=", "in", "contains", "exists"] = "always"
    value: Any = None


class FlowCondition(BaseModel):
    """Structured condition (leaf OR logical group of leaves). Never uses eval."""
    field: str | None = None
    op: Literal["always", "==", "!=", ">", ">=", "<", "<=", "in", "contains", "exists"] | None = None
    value: Any = None
    logic: Literal["and", "or"] | None = None
    rules: list[ConditionLeaf] | None = None


class FlowEdge(BaseModel):
    id: str
    source: str = Field(..., alias="from")
    target: str = Field(..., alias="to")
    label: str = Field(default="", max_length=60)
    condition: dict[str, Any] | None = None
    is_default: bool = False

    model_config = {"populate_by_name": True}

    @field_validator("id", "source", "target")
    @classmethod
    def check_edge_ids(cls, v: str) -> str:
        s = v.strip()
        if not ID_RE.match(s):
            raise ValueError(f"Invalid edge id/ref '{v}'.")
        return s


class FlowTestCase(BaseModel):
    id: str
    name: str = Field(..., min_length=1, max_length=100)
    description: str = Field(default="", max_length=240)
    inputs: dict[str, Any] = Field(default_factory=dict)
    expected_end_node_id: str = Field(default="", max_length=32)
    expected_contains_node_id: str = Field(default="", max_length=32)
    expected_text: str = Field(default="", max_length=240)

    @field_validator("id")
    @classmethod
    def check_test_id(cls, v: str) -> str:
        s = v.strip()
        if not ID_RE.match(s):
            raise ValueError(f"Invalid test id '{v}'.")
        return s


# ---------------------------------------------------------------------------
# Normalization & Strict Validation
# ---------------------------------------------------------------------------

def _normalize_node_dict(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize legacy x/y or detail keys into strict canonical schema."""
    d = dict(raw)
    if "note" not in d and "detail" in d:
        d["note"] = d.pop("detail") or ""
    if "position" not in d or not isinstance(d.get("position"), dict):
        d["position"] = {"x": float(d.pop("x", 0) or 0), "y": float(d.pop("y", 0) or 0)}
    else:
        d["position"] = {
            "x": float(d["position"].get("x", 0) or 0),
            "y": float(d["position"].get("y", 0) or 0),
        }
    if d.get("origin") not in VALID_ORIGINS:
        d["origin"] = "policy" if d.get("source_ref") else "user_defined"
    d["type"] = str(d.get("type") or "step").lower().strip()
    d["id"] = str(d.get("id") or "").strip()
    d["label"] = str(d.get("label") or "").strip()
    d["note"] = str(d.get("note") or "").strip()
    d["source_ref"] = str(d.get("source_ref") or "").strip()
    d["source_file"] = str(d.get("source_file") or "").strip()
    d["section"] = str(d.get("section") or "").strip()
    d["supporting_quote"] = str(d.get("supporting_quote") or "").strip()
    if not d["source_ref"] and d["source_file"]:
        d["source_ref"] = f"{d['source_file']} ({d['section']})" if d["section"] else d["source_file"]
    if d.get("quote_verified") is not None:
        d["quote_verified"] = bool(d["quote_verified"])
    return FlowNode.model_validate(d).model_dump()


def validate_condition_dict(cond: Any) -> dict[str, Any] | None:
    if cond is None or cond == {}:
        return None
    if not isinstance(cond, dict):
        raise FlowchartValidationError("Edge condition must be a structured JSON object (never a code string).")
    if "rules" in cond:
        logic = str(cond.get("logic") or "and").lower()
        if logic not in ("and", "or"):
            raise FlowchartValidationError(f"Invalid condition logic '{logic}'. Use 'and' or 'or'.")
        rules_raw = cond.get("rules")
        if not isinstance(rules_raw, list) or not rules_raw:
            raise FlowchartValidationError("Grouped condition requires a non-empty 'rules' list.")
        clean_rules = []
        for r in rules_raw:
            if not isinstance(r, dict):
                raise FlowchartValidationError("Each condition rule must be an object.")
            op = str(r.get("op") or "").strip()
            if op not in VALID_OPS:
                raise FlowchartValidationError(f"Unsupported condition operator '{op}'. Allowed: {', '.join(VALID_OPS)}.")
            field = str(r.get("field") or "").strip()
            if op != "always" and not field:
                raise FlowchartValidationError(f"Condition operator '{op}' requires a non-empty 'field'.")
            clean_rules.append({"field": field, "op": op, "value": r.get("value")})
        return {"logic": logic, "rules": clean_rules}

    op = str(cond.get("op") or "always").strip()
    if op not in VALID_OPS:
        raise FlowchartValidationError(f"Unsupported condition operator '{op}'. Allowed: {', '.join(VALID_OPS)}.")
    field = str(cond.get("field") or "").strip()
    if op != "always" and not field:
        raise FlowchartValidationError(f"Condition operator '{op}' requires a non-empty 'field'.")
    return {"field": field, "op": op, "value": cond.get("value")}


def _normalize_edge_dict(raw: dict[str, Any]) -> dict[str, Any]:
    d = dict(raw)
    src = str(d.get("from") or d.get("source") or "").strip()
    dst = str(d.get("to") or d.get("target") or "").strip()
    eid = str(d.get("id") or "").strip()
    cond = validate_condition_dict(d.get("condition"))
    edge = FlowEdge.model_validate({
        "id": eid,
        "from": src,
        "to": dst,
        "label": str(d.get("label") or "").strip(),
        "condition": cond,
        "is_default": bool(d.get("is_default", False)),
    })
    return {
        "id": edge.id,
        "from": edge.source,
        "to": edge.target,
        "label": edge.label,
        "condition": cond,
        "is_default": edge.is_default,
    }


def validate_graph(graph: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Strictly validate a flowchart graph. Raises FlowchartValidationError on ANY violation."""
    if not isinstance(graph, dict):
        raise FlowchartValidationError("Graph must be a JSON object with 'nodes' and 'edges'.")
    raw_nodes = graph.get("nodes")
    raw_edges = graph.get("edges")
    if not isinstance(raw_nodes, list) or not isinstance(raw_edges, list):
        raise FlowchartValidationError("Graph requires list fields 'nodes' and 'edges'.")

    nodes: list[dict[str, Any]] = []
    node_ids: set[str] = set()
    for rn in raw_nodes:
        try:
            n = _normalize_node_dict(rn)
        except Exception as exc:
            raise FlowchartValidationError(f"Invalid node: {exc}") from exc
        if n["id"] in node_ids:
            raise FlowchartValidationError(f"Duplicate node id '{n['id']}'.")
        node_ids.add(n["id"])
        nodes.append(n)

    start_nodes = [n for n in nodes if n["type"] == "start"]
    end_nodes = [n for n in nodes if n["type"] == "end"]
    if len(start_nodes) != 1:
        raise FlowchartValidationError(
            f"Flowchart must have exactly 1 'start' node (found {len(start_nodes)})."
        )
    if len(end_nodes) < 1:
        raise FlowchartValidationError("Flowchart must have at least 1 'end' node (found 0).")

    edges: list[dict[str, Any]] = []
    edge_ids: set[str] = set()
    for re_item in raw_edges:
        try:
            e = _normalize_edge_dict(re_item)
        except FlowchartValidationError:
            raise
        except Exception as exc:
            raise FlowchartValidationError(f"Invalid edge: {exc}") from exc
        if e["id"] in edge_ids:
            raise FlowchartValidationError(f"Duplicate edge id '{e['id']}'.")
        if e["from"] not in node_ids:
            raise FlowchartValidationError(f"Broken link on edge '{e['id']}': source node '{e['from']}' does not exist.")
        if e["to"] not in node_ids:
            raise FlowchartValidationError(f"Broken link on edge '{e['id']}': target node '{e['to']}' does not exist.")
        if e["from"] == e["to"]:
            raise FlowchartValidationError(f"Self-loop not allowed on edge '{e['id']}' ('{e['from']}').")
        edge_ids.add(e["id"])
        edges.append(e)

    # Rule: every node must be reachable from the single 'start' node
    adj: dict[str, list[str]] = {nid: [] for nid in node_ids}
    for e in edges:
        adj[e["from"]].append(e["to"])
    visited: set[str] = set()
    q: deque[str] = deque([start_nodes[0]["id"]])
    visited.add(start_nodes[0]["id"])
    while q:
        u = q.popleft()
        for v in adj.get(u, []):
            if v not in visited:
                visited.add(v)
                q.append(v)
    unreachable = sorted(node_ids - visited)
    if unreachable:
        raise FlowchartValidationError(
            f"Unreachable node(s) from start: {', '.join(unreachable)}."
        )

    # Rule: every 'decision' node must have at least 2 outgoing labelled paths
    out_by_node: dict[str, list[dict[str, Any]]] = {nid: [] for nid in node_ids}
    for e in edges:
        out_by_node[e["from"]].append(e)
    for n in nodes:
        if n["type"] == "decision":
            outs = out_by_node.get(n["id"]) or []
            labelled = [e for e in outs if str(e.get("label") or "").strip()]
            if len(outs) < 2 or len(labelled) < 2:
                raise FlowchartValidationError(
                    f"Decision node '{n['id']}' ({n['label']}) must have at least 2 outgoing labelled paths (found {len(labelled)} labelled of {len(outs)})."
                )

    return {"nodes": nodes, "edges": edges}


def normalize_tests(tests: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, raw in enumerate(tests or []):
        if not isinstance(raw, dict):
            continue
        tid = str(raw.get("id") or f"t{i+1}").strip()
        if tid in seen:
            tid = f"{tid}_{i+1}"
        seen.add(tid)
        tc = FlowTestCase.model_validate({
            "id": tid,
            "name": str(raw.get("name") or f"Test {i+1}").strip(),
            "description": str(raw.get("description") or "").strip(),
            "inputs": raw.get("inputs") if isinstance(raw.get("inputs"), dict) else {},
            "expected_end_node_id": str(raw.get("expected_end_node_id") or "").strip(),
            "expected_contains_node_id": str(raw.get("expected_contains_node_id") or "").strip(),
            "expected_text": str(raw.get("expected_text") or "").strip(),
        })
        out.append(tc.model_dump())
    return out


# ---------------------------------------------------------------------------
# Deterministic Layout & Mermaid Code Generator
# ---------------------------------------------------------------------------

def auto_layout_graph(graph: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Compute clean layered positions (top-to-bottom). Used on create or explicit auto-layout only."""
    g = copy.deepcopy(graph)
    nodes = g["nodes"]
    edges = g["edges"]
    if not nodes:
        return g

    node_map = {n["id"]: n for n in nodes}
    adj: dict[str, list[str]] = {n["id"]: [] for n in nodes}
    for e in edges:
        adj[e["from"]].append(e["to"])

    starts = [n["id"] for n in nodes if n["type"] == "start"] or [nodes[0]["id"]]
    level: dict[str, int] = {}
    q = deque()
    for s in starts:
        level[s] = 0
        q.append(s)
    while q:
        u = q.popleft()
        for v in adj.get(u, []):
            if v not in level:
                level[v] = level[u] + 1
                q.append(v)
    max_lv = max(level.values(), default=0)
    for n in nodes:
        if n["id"] not in level:
            max_lv += 1
            level[n["id"]] = max_lv

    layers: dict[int, list[str]] = {}
    for nid, lv in level.items():
        layers.setdefault(lv, []).append(nid)

    y_gap = 190
    x_gap = 320
    for lv in sorted(layers.keys()):
        ids = layers[lv]
        total_w = (len(ids) - 1) * x_gap
        start_x = 420 - (total_w / 2.0)
        for idx, nid in enumerate(ids):
            node_map[nid]["position"] = {
                "x": round(start_x + idx * x_gap, 1),
                "y": round(40 + lv * y_gap, 1),
            }
    return g


def graph_to_mermaid(graph: dict[str, Any]) -> str:
    """Deterministically generate read-only Mermaid syntax from the canonical JSON graph."""
    lines = ["flowchart TD"]
    for n in graph.get("nodes") or []:
        nid = re.sub(r"[^a-zA-Z0-9_]", "_", n["id"])
        lbl = str(n.get("label") or "").replace('"', "'")
        ntype = n.get("type", "step")
        if ntype == "start":
            lines.append(f'    {nid}(["{lbl}"])')
        elif ntype == "end":
            lines.append(f'    {nid}((("{lbl}")))')
        elif ntype == "decision":
            lines.append(f'    {nid}{{"{lbl}"}}')
        elif ntype == "approval":
            lines.append(f'    {nid}{{{{"{lbl}"}}}}')
        else:
            lines.append(f'    {nid}["{lbl}"]')
    for e in graph.get("edges") or []:
        s = re.sub(r"[^a-zA-Z0-9_]", "_", e["from"])
        d = re.sub(r"[^a-zA-Z0-9_]", "_", e["to"])
        lbl = str(e.get("label") or "").replace('"', "'").replace("|", "/")
        if lbl:
            lines.append(f'    {s} -->|"{lbl}"| {d}')
        else:
            lines.append(f"    {s} --> {d}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Safe Pure-Python Condition Evaluator & Test Runner (NO eval, NO LLM)
# ---------------------------------------------------------------------------

def _to_number_pair(a: Any, b: Any) -> tuple[float, float] | None:
    try:
        if isinstance(a, bool) or isinstance(b, bool):
            return None
        return float(a), float(b)
    except (TypeError, ValueError):
        return None


def _eval_leaf(rule: dict[str, Any], inputs: dict[str, Any]) -> bool:
    op = rule.get("op", "always")
    if op == "always":
        return True
    field = rule.get("field", "")
    if op == "exists":
        return field in inputs and inputs[field] is not None and inputs[field] != ""
    if field not in inputs:
        return False
    actual = inputs[field]
    expected = rule.get("value")

    if op == "==":
        nums = _to_number_pair(actual, expected)
        if nums:
            return nums[0] == nums[1]
        return str(actual).strip().lower() == str(expected).strip().lower()
    if op == "!=":
        nums = _to_number_pair(actual, expected)
        if nums:
            return nums[0] != nums[1]
        return str(actual).strip().lower() != str(expected).strip().lower()
    if op in (">", ">=", "<", "<="):
        nums = _to_number_pair(actual, expected)
        if not nums:
            return False
        a, b = nums
        if op == ">":
            return a > b
        if op == ">=":
            return a >= b
        if op == "<":
            return a < b
        return a <= b
    if op == "in":
        if not isinstance(expected, (list, tuple, set)):
            return False
        act_low = str(actual).strip().lower()
        return any(str(x).strip().lower() == act_low for x in expected)
    if op == "contains":
        return str(expected).strip().lower() in str(actual).strip().lower()
    return False


def evaluate_condition(condition: dict[str, Any] | None, inputs: dict[str, Any]) -> bool:
    """Evaluate a structured edge condition strictly via Python operators (NO eval)."""
    if not condition:
        return True
    if "rules" in condition:
        logic = condition.get("logic", "and")
        results = [_eval_leaf(r, inputs) for r in condition["rules"]]
        return all(results) if logic == "and" else any(results)
    return _eval_leaf(condition, inputs)


def run_flowchart_test(graph: dict[str, Any], test: dict[str, Any], max_steps: int = 40) -> dict[str, Any]:
    """Deterministically traverse graph from 'start' using structured edge conditions."""
    nodes_by_id = {n["id"]: n for n in graph.get("nodes") or []}
    edges_from: dict[str, list[dict[str, Any]]] = {nid: [] for nid in nodes_by_id}
    for e in graph.get("edges") or []:
        edges_from.setdefault(e["from"], []).append(e)

    starts = [n for n in nodes_by_id.values() if n["type"] == "start"]
    if not starts:
        return {
            "test_id": test.get("id", ""),
            "name": test.get("name", ""),
            "passed": False,
            "path_nodes": [],
            "path_edges": [],
            "end_node_id": "",
            "end_node_label": "",
            "reason": "Graph has no start node.",
        }

    inputs = test.get("inputs") or {}
    cur = starts[0]
    path_nodes = [cur["id"]]
    path_edges: list[str] = []
    visited: set[str] = {cur["id"]}
    steps = 0

    while cur["type"] != "end" and steps < max_steps:
        steps += 1
        outgoing = edges_from.get(cur["id"]) or []
        if not outgoing:
            break

        # Evaluate specific conditional edges before fallback (is_default, 'always', or no condition)
        specific = [
            e for e in outgoing
            if not e.get("is_default") and e.get("condition") and e["condition"].get("op") != "always"
        ]
        fallback = [
            e for e in outgoing
            if e.get("is_default") or not e.get("condition") or e["condition"].get("op") == "always"
        ]

        chosen = None
        for e in specific:
            if evaluate_condition(e["condition"], inputs):
                chosen = e
                break
        if chosen is None and fallback:
            chosen = fallback[0]
        if chosen is None:
            return {
                "test_id": test.get("id", ""),
                "name": test.get("name", ""),
                "passed": False,
                "path_nodes": path_nodes,
                "path_edges": path_edges,
                "end_node_id": cur["id"],
                "end_node_label": cur["label"],
                "reason": f"No outgoing edge condition matched at '{cur['label']}' for inputs {inputs}.",
            }
        nxt_id = chosen["to"]
        path_edges.append(chosen["id"])
        if nxt_id in visited:
            return {
                "test_id": test.get("id", ""),
                "name": test.get("name", ""),
                "passed": False,
                "path_nodes": path_nodes + [nxt_id],
                "path_edges": path_edges,
                "end_node_id": nxt_id,
                "end_node_label": nodes_by_id.get(nxt_id, {}).get("label", nxt_id),
                "reason": f"Cycle detected at node '{nxt_id}'.",
            }
        visited.add(nxt_id)
        path_nodes.append(nxt_id)
        cur = nodes_by_id[nxt_id]

    reached_end = cur["type"] == "end"
    exp_end = (test.get("expected_end_node_id") or "").strip()
    exp_contains = (test.get("expected_contains_node_id") or "").strip()
    exp_text = (test.get("expected_text") or "").strip().lower()

    checks: list[tuple[bool, str]] = [(reached_end, f"Reached end node '{cur['label']}'" if reached_end else f"Stopped at non-end node '{cur['label']}'")]
    if exp_end:
        ok = cur["id"] == exp_end
        checks.append((ok, f"End node {cur['id']} {'matches' if ok else '!='} expected {exp_end}"))
    if exp_contains:
        ok = exp_contains in path_nodes
        checks.append((ok, f"Path {'includes' if ok else 'missing'} required node {exp_contains}"))
    if exp_text and not exp_end and not exp_contains:
        traversed_text = " ".join(
            f"{nodes_by_id[nid]['label']} {nodes_by_id[nid].get('note', '')}" for nid in path_nodes if nid in nodes_by_id
        ).lower()
        ok = exp_text in traversed_text
        checks.append((ok, f"Traversed path {'matches' if ok else 'does not contain'} '{test.get('expected_text')}'"))

    passed = all(c[0] for c in checks)
    return {
        "test_id": test.get("id", ""),
        "name": test.get("name", ""),
        "inputs": inputs,
        "passed": passed,
        "path_nodes": path_nodes,
        "path_edges": path_edges,
        "end_node_id": cur["id"],
        "end_node_label": cur["label"],
        "reason": "; ".join(c[1] for c in checks),
    }


# ---------------------------------------------------------------------------
# Database Layer
# ---------------------------------------------------------------------------

def _get_conn():
    db_url = os.getenv(
        "DATABASE_URL",
        "postgresql://helpdesk:helpdesk_secret@localhost:5432/helpdesk_db",
    )
    return psycopg.connect(db_url, row_factory=dict_row, connect_timeout=5)


def ensure_flowchart_tables() -> None:
    """Create/upgrade flowchart tables idempotently (safe with existing pg_data volume)."""
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS flowcharts (
                flowchart_id VARCHAR(32) PRIMARY KEY,
                owner_id VARCHAR(16) NOT NULL DEFAULT '',
                conversation_id VARCHAR(64) NOT NULL DEFAULT '',
                title VARCHAR(160) NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                category VARCHAR(32) NOT NULL DEFAULT 'Process',
                status VARCHAR(16) NOT NULL DEFAULT 'draft',
                version INT NOT NULL DEFAULT 1,
                graph_json JSONB NOT NULL DEFAULT '{"nodes":[],"edges":[]}'::jsonb,
                tests_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                plan_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                mermaid_code TEXT NOT NULL DEFAULT '',
                source_policy VARCHAR(160) NOT NULL DEFAULT '',
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS flowchart_versions (
                id BIGSERIAL PRIMARY KEY,
                flowchart_id VARCHAR(32) NOT NULL REFERENCES flowcharts(flowchart_id) ON DELETE CASCADE,
                version INT NOT NULL,
                actor VARCHAR(16) NOT NULL DEFAULT 'user',
                summary VARCHAR(240) NOT NULL DEFAULT '',
                ops_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                token_usage_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                graph_json JSONB NOT NULL DEFAULT '{"nodes":[],"edges":[]}'::jsonb,
                tests_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )
        # Idempotent column upgrades if table existed from earlier prototype
        for ddl in (
            "ALTER TABLE flowcharts ADD COLUMN IF NOT EXISTS conversation_id VARCHAR(64) NOT NULL DEFAULT ''",
            "ALTER TABLE flowcharts ADD COLUMN IF NOT EXISTS plan_json JSONB NOT NULL DEFAULT '{}'::jsonb",
            "ALTER TABLE flowcharts ADD COLUMN IF NOT EXISTS source_policy VARCHAR(160) NOT NULL DEFAULT ''",
            "ALTER TABLE flowcharts ADD COLUMN IF NOT EXISTS published_version INT NOT NULL DEFAULT 0",
            "ALTER TABLE flowcharts ADD COLUMN IF NOT EXISTS published_snapshot_json JSONB NOT NULL DEFAULT '{}'::jsonb",
            "ALTER TABLE flowcharts ADD COLUMN IF NOT EXISTS source_hashes_json JSONB NOT NULL DEFAULT '{}'::jsonb",
            "ALTER TABLE flowcharts ADD COLUMN IF NOT EXISTS narration_json JSONB NOT NULL DEFAULT '{}'::jsonb",
            "ALTER TABLE flowchart_versions ADD COLUMN IF NOT EXISTS ops_json JSONB NOT NULL DEFAULT '[]'::jsonb",
            "ALTER TABLE flowchart_versions ADD COLUMN IF NOT EXISTS token_usage_json JSONB NOT NULL DEFAULT '{}'::jsonb",
            "CREATE INDEX IF NOT EXISTS idx_flowchart_versions_fid ON flowchart_versions(flowchart_id, version DESC)",
            "CREATE INDEX IF NOT EXISTS idx_flowcharts_conv_id ON flowcharts(conversation_id, updated_at DESC)",
        ):
            cur.execute(ddl)
        conn.commit()


def _canon_graph_soft(raw: dict[str, Any] | None) -> dict[str, list[dict[str, Any]]]:
    """Normalize existing stored graphs (e.g. legacy x/y or detail keys) without failing reads."""
    g = raw or {"nodes": [], "edges": []}
    nodes = []
    for n in g.get("nodes") or []:
        if not isinstance(n, dict):
            continue
        pos = n.get("position")
        if not isinstance(pos, dict):
            pos = {"x": float(n.get("x", 0) or 0), "y": float(n.get("y", 0) or 0)}
        ntype = str(n.get("type") or "step").lower()
        if ntype == "action":
            ntype = "step"
        if ntype not in VALID_NODE_TYPES:
            ntype = "step"
        nodes.append({
            "id": str(n.get("id") or ""),
            "type": ntype,
            "label": str(n.get("label") or ""),
            "note": str(n.get("note") if "note" in n else (n.get("detail") or "")),
            "origin": n.get("origin") if n.get("origin") in VALID_ORIGINS else ("policy" if n.get("source_ref") or n.get("source_file") else "user_defined"),
            "source_ref": str(n.get("source_ref") or ""),
            "source_file": str(n.get("source_file") or ""),
            "section": str(n.get("section") or ""),
            "supporting_quote": str(n.get("supporting_quote") or ""),
            "quote_verified": bool(n["quote_verified"]) if n.get("quote_verified") is not None else None,
            "position": {"x": float(pos.get("x", 0) or 0), "y": float(pos.get("y", 0) or 0)},
        })
    edges = []
    for e in g.get("edges") or []:
        if not isinstance(e, dict):
            continue
        edges.append({
            "id": str(e.get("id") or ""),
            "from": str(e.get("from") or e.get("source") or ""),
            "to": str(e.get("to") or e.get("target") or ""),
            "label": str(e.get("label") or ""),
            "condition": e.get("condition"),
            "is_default": bool(e.get("is_default", False)),
        })
    return {"nodes": nodes, "edges": edges}


def _row_to_dict(r: dict[str, Any], use_published_snapshot: bool = False) -> dict[str, Any]:
    snap = r.get("published_snapshot_json") or {}
    pub_ver = int(r.get("published_version") or 0)
    cur_ver = int(r["version"])
    if use_published_snapshot and pub_ver > 0 and isinstance(snap, dict) and snap.get("graph"):
        g = _canon_graph_soft(snap.get("graph"))
        return {
            "flowchart_id": r["flowchart_id"],
            "owner_id": r["owner_id"],
            "conversation_id": r.get("conversation_id") or "",
            "title": snap.get("title") or r["title"],
            "description": snap.get("description") or r["description"],
            "category": snap.get("category") or r["category"],
            "status": "published",
            "version": pub_ver,
            "published_version": pub_ver,
            "has_unpublished_changes": False,
            "published_snapshot": {},
            "source_hashes": r.get("source_hashes_json") or {},
            "narration": snap.get("narration") or r.get("narration_json") or {},
            "graph": g,
            "tests": snap.get("tests") or [],
            "plan": snap.get("plan") or {},
            "mermaid_code": snap.get("mermaid_code") or graph_to_mermaid(g),
            "source_policy": snap.get("source_policy") or r.get("source_policy") or "",
            "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
            "updated_at": r["updated_at"].isoformat() if r.get("updated_at") else None,
        }
    g = _canon_graph_soft(r.get("graph_json"))
    return {
        "flowchart_id": r["flowchart_id"],
        "owner_id": r["owner_id"],
        "conversation_id": r.get("conversation_id") or "",
        "title": r["title"],
        "description": r["description"],
        "category": r["category"],
        "status": r["status"],
        "version": cur_ver,
        "published_version": pub_ver,
        "has_unpublished_changes": bool(pub_ver > 0 and cur_ver > pub_ver),
        "published_snapshot": snap,
        "source_hashes": r.get("source_hashes_json") or {},
        "narration": r.get("narration_json") or {},
        "graph": g,
        "tests": r.get("tests_json") or [],
        "plan": r.get("plan_json") or {},
        "mermaid_code": graph_to_mermaid(g),
        "source_policy": r.get("source_policy") or "",
        "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
        "updated_at": r["updated_at"].isoformat() if r.get("updated_at") else None,
    }


def list_flowcharts(is_admin: bool = False) -> list[dict[str, Any]]:
    with _get_conn() as conn, conn.cursor() as cur:
        if is_admin:
            cur.execute("SELECT * FROM flowcharts ORDER BY updated_at DESC")
            rows = cur.fetchall()
            return [_row_to_dict(r, use_published_snapshot=False) for r in rows]
        else:
            cur.execute(
                "SELECT * FROM flowcharts WHERE status = 'published' OR published_version > 0 ORDER BY updated_at DESC"
            )
            rows = cur.fetchall()
            return [_row_to_dict(r, use_published_snapshot=True) for r in rows]


def list_versions(flowchart_id: str) -> list[dict[str, Any]]:
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT version, actor, summary, ops_json, token_usage_json, created_at
            FROM flowchart_versions
            WHERE flowchart_id = %s
            ORDER BY version DESC
            LIMIT 30
            """,
            (flowchart_id,),
        )
        rows = cur.fetchall()
    return [
        {
            "version": int(r["version"]),
            "actor": r["actor"],
            "summary": r["summary"],
            "ops": r.get("ops_json") or [],
            "token_usage": r.get("token_usage_json") or {},
            "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Pure In-Memory Patch Applicator (used by all mutating tools + atomic batch)
# ---------------------------------------------------------------------------

def _new_id(prefix: str, existing: set[str]) -> str:
    i = len(existing) + 1
    while f"{prefix}{i}" in existing:
        i += 1
    return f"{prefix}{i}"


def apply_ops_in_memory(
    graph: dict[str, Any],
    tests: list[dict[str, Any]],
    ops: list[dict[str, Any]],
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]], list[str]]:
    """Apply validated tool ops to a deep copy of (graph, tests).

    Guarantees:
    - Never alters positions of untouched nodes
    - Validates final graph atomically (raises FlowchartValidationError on ANY failure)
    """
    g = copy.deepcopy(graph)
    t_list = copy.deepcopy(tests)
    applied: list[str] = []

    if not isinstance(ops, list) or not ops:
        raise FlowchartValidationError("Patch must contain a non-empty list of operations.")

    for idx, op in enumerate(ops):
        if not isinstance(op, dict):
            raise FlowchartValidationError(f"Op #{idx+1} must be an object.")
        tool = str(op.get("tool") or op.get("op") or "").strip().lower()
        nodes = g["nodes"]
        edges = g["edges"]
        node_map = {n["id"]: n for n in nodes}
        edge_map = {e["id"]: e for e in edges}

        if tool == "add_node":
            raw_node = op.get("node") if isinstance(op.get("node"), dict) else op
            nid = str(raw_node.get("id") or _new_id("n", set(node_map))).strip()
            if nid in node_map:
                raise FlowchartValidationError(f"add_node failed: node id '{nid}' already exists.")
            # Preserve clean non-overlapping position relative to anchor if not explicitly provided
            pos = raw_node.get("position")
            if not isinstance(pos, dict):
                anchor_id = str(op.get("after_node_id") or op.get("after") or "").strip()
                anchor = node_map.get(anchor_id)
                if anchor:
                    ax, ay = anchor["position"]["x"], anchor["position"]["y"]
                    pos = {"x": round(ax + 240, 1), "y": round(ay + 90, 1)}
                else:
                    max_y = max((n["position"]["y"] for n in nodes), default=0)
                    pos = {"x": 420.0, "y": round(max_y + 150, 1)}
            node = _normalize_node_dict({
                "id": nid,
                "type": raw_node.get("type", "step"),
                "label": raw_node.get("label", ""),
                "note": raw_node.get("note", ""),
                "origin": raw_node.get("origin", "user_defined"),
                "source_ref": raw_node.get("source_ref", ""),
                "position": pos,
            })
            nodes.append(node)
            applied.append(f"add_node({nid}: '{node['label']}')")

        elif tool == "update_node":
            nid = str(op.get("node_id") or op.get("id") or "").strip()
            if nid not in node_map:
                raise FlowchartValidationError(f"update_node failed: node '{nid}' not found.")
            target = node_map[nid]
            # ONLY overwrite fields explicitly provided — never wipe manual position/label/note!
            for field in ("label", "note", "type", "origin", "source_ref"):
                if field in op and op[field] is not None:
                    target[field] = str(op[field]).strip()
            if "position" in op and isinstance(op["position"], dict):
                target["position"] = {
                    "x": float(op["position"]["x"]),
                    "y": float(op["position"]["y"]),
                }
            # Re-validate updated node
            idx_n = nodes.index(target)
            nodes[idx_n] = _normalize_node_dict(target)
            applied.append(f"update_node({nid})")

        elif tool == "delete_node":
            nid = str(op.get("node_id") or op.get("id") or "").strip()
            if nid not in node_map:
                raise FlowchartValidationError(f"delete_node failed: node '{nid}' not found.")
            inc = [e for e in edges if e["to"] == nid]
            out = [e for e in edges if e["from"] == nid]
            g["nodes"] = [n for n in nodes if n["id"] != nid]
            g["edges"] = [e for e in edges if e["from"] != nid and e["to"] != nid]
            # Optional reconnect when removing a middle node (single in, single out)
            if op.get("reconnect", False) and len(inc) == 1 and len(out) == 1:
                src, dst = inc[0]["from"], out[0]["to"]
                if src != dst:
                    eid = _new_id("e", {e["id"] for e in g["edges"]})
                    g["edges"].append({
                        "id": eid,
                        "from": src,
                        "to": dst,
                        "label": inc[0].get("label") or out[0].get("label") or "",
                        "condition": inc[0].get("condition"),
                    })
            applied.append(f"delete_node({nid})")

        elif tool == "connect_nodes":
            src = str(op.get("from_id") or op.get("from") or "").strip()
            dst = str(op.get("to_id") or op.get("to") or "").strip()
            eid = str(op.get("edge_id") or op.get("id") or _new_id("e", set(edge_map))).strip()
            if eid in edge_map:
                raise FlowchartValidationError(f"connect_nodes failed: edge id '{eid}' already exists.")
            edge = _normalize_edge_dict({
                "id": eid,
                "from": src,
                "to": dst,
                "label": op.get("label", ""),
                "condition": op.get("condition"),
            })
            edges.append(edge)
            applied.append(f"connect_nodes({eid}: {src}->{dst})")

        elif tool == "update_edge":
            eid = str(op.get("edge_id") or op.get("id") or "").strip()
            if eid not in edge_map:
                raise FlowchartValidationError(f"update_edge failed: edge '{eid}' not found.")
            target = edge_map[eid]
            if "label" in op and op["label"] is not None:
                target["label"] = str(op["label"]).strip()
            if "condition" in op:
                target["condition"] = validate_condition_dict(op["condition"])
            if "from_id" in op or "from" in op:
                target["from"] = str(op.get("from_id") or op.get("from") or "").strip()
            if "to_id" in op or "to" in op:
                target["to"] = str(op.get("to_id") or op.get("to") or "").strip()
            idx_e = edges.index(target)
            edges[idx_e] = _normalize_edge_dict(target)
            applied.append(f"update_edge({eid})")

        elif tool == "delete_edge":
            eid = str(op.get("edge_id") or op.get("id") or "").strip()
            if eid not in edge_map:
                raise FlowchartValidationError(f"delete_edge failed: edge '{eid}' not found.")
            g["edges"] = [e for e in edges if e["id"] != eid]
            applied.append(f"delete_edge({eid})")

        elif tool == "add_test":
            raw_t = op.get("test") if isinstance(op.get("test"), dict) else op
            tid = str(raw_t.get("id") or _new_id("t", {t["id"] for t in t_list})).strip()
            if any(t["id"] == tid for t in t_list):
                raise FlowchartValidationError(f"add_test failed: test id '{tid}' already exists.")
            tc = FlowTestCase.model_validate({
                "id": tid,
                "name": str(raw_t.get("name") or f"Test {len(t_list)+1}").strip(),
                "description": str(raw_t.get("description") or "").strip(),
                "inputs": raw_t.get("inputs") if isinstance(raw_t.get("inputs"), dict) else {},
                "expected_end_node_id": str(raw_t.get("expected_end_node_id") or "").strip(),
                "expected_contains_node_id": str(raw_t.get("expected_contains_node_id") or "").strip(),
                "expected_text": str(raw_t.get("expected_text") or "").strip(),
            }).model_dump()
            t_list.append(tc)
            applied.append(f"add_test({tid}: '{tc['name']}')")

        else:
            raise FlowchartValidationError(
                f"Unknown patch tool '{tool}'. Allowed: add_node, update_node, delete_node, "
                "connect_nodes, update_edge, delete_edge, add_test."
            )

    # Atomic whole-graph validation — rejects the ENTIRE patch batch if anything is invalid!
    validated_graph = validate_graph(g)
    return validated_graph, t_list, applied


# ---------------------------------------------------------------------------
# The 10 Validated Agent Tools (Postgres-backed)
# ---------------------------------------------------------------------------

def create_flowchart(
    owner_id: str,
    title: str,
    graph: dict[str, Any],
    description: str = "",
    category: str = "Process",
    tests: list[dict[str, Any]] | None = None,
    plan: dict[str, Any] | None = None,
    source_policy: str = "",
    source_hashes: dict[str, str] | None = None,
    conversation_id: str = "",
    actor: str = "ai",
    token_usage: dict[str, Any] | None = None,
    auto_layout: bool = True,
) -> dict[str, Any]:
    """Tool #1: Validate and persist a new flowchart (starts at v1, status='draft')."""
    validated = validate_graph(graph)
    if auto_layout:
        # Only lay out when positions aren't already explicitly distinct
        coords = {(n["position"]["x"], n["position"]["y"]) for n in validated["nodes"]}
        if len(coords) <= 1:
            validated = auto_layout_graph(validated)
    clean_tests = normalize_tests(tests)
    mmd = graph_to_mermaid(validated)
    fid = "FLW-" + secrets.token_hex(3).upper()
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO flowcharts (
                flowchart_id, owner_id, conversation_id, title, description, category,
                status, version, published_version, published_snapshot_json, source_hashes_json,
                graph_json, tests_json, plan_json, mermaid_code, source_policy
            )
            VALUES (%s, %s, %s, %s, %s, %s, 'draft', 1, 0, '{}'::jsonb, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                fid, owner_id, conversation_id[:64], title.strip()[:160],
                description.strip()[:500], category.strip()[:32] or "Process",
                Jsonb(source_hashes or {}),
                Jsonb(validated), Jsonb(clean_tests), Jsonb(plan or {}), mmd, source_policy[:160],
            ),
        )
        row = cur.fetchone()
        cur.execute(
            """
            INSERT INTO flowchart_versions (
                flowchart_id, version, actor, summary, ops_json, token_usage_json, graph_json, tests_json
            )
            VALUES (%s, 1, %s, %s, %s, %s, %s, %s)
            """,
            (
                fid, actor, f"Created '{title.strip()[:80]}'",
                Jsonb([{"tool": "create_flowchart"}]), Jsonb(token_usage or {}),
                Jsonb(validated), Jsonb(clean_tests),
            ),
        )
        conn.commit()
    return _row_to_dict(row)


def get_flowchart(flowchart_id: str, is_admin: bool = False) -> dict[str, Any] | None:
    """Tool #2: Fetch a flowchart by ID (Employees always see the frozen published snapshot)."""
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM flowcharts WHERE flowchart_id = %s", (flowchart_id,))
        r = cur.fetchone()
    if not r:
        return None
    if not is_admin:
        if r["status"] != "published" and int(r.get("published_version") or 0) == 0:
            return None
        return _row_to_dict(r, use_published_snapshot=True)
    return _row_to_dict(r, use_published_snapshot=False)


def apply_patch_batch(
    flowchart_id: str,
    expected_version: int,
    ops: list[dict[str, Any]],
    actor: str = "ai",
    summary: str = "",
    token_usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Atomically apply one or more validated patch tool ops with optimistic version locking."""
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM flowcharts WHERE flowchart_id = %s FOR UPDATE", (flowchart_id,))
        existing = cur.fetchone()
        if not existing:
            raise LookupError(f"Flowchart '{flowchart_id}' not found.")
        cur_ver = int(existing["version"])
        if int(expected_version) != cur_ver:
            raise VersionConflictError(expected=int(expected_version), actual=cur_ver)

        cur_graph = _canon_graph_soft(existing.get("graph_json"))
        cur_tests = existing.get("tests_json") or []
        new_graph, new_tests, applied = apply_ops_in_memory(cur_graph, cur_tests, ops)
        new_mmd = graph_to_mermaid(new_graph)
        new_ver = cur_ver + 1
        final_summary = summary.strip()[:240] or "; ".join(applied)[:240]

        cur.execute(
            """
            UPDATE flowcharts
            SET graph_json = %s, tests_json = %s, mermaid_code = %s, version = %s, updated_at = NOW()
            WHERE flowchart_id = %s
            RETURNING *
            """,
            (Jsonb(new_graph), Jsonb(new_tests), new_mmd, new_ver, flowchart_id),
        )
        updated = cur.fetchone()
        cur.execute(
            """
            INSERT INTO flowchart_versions (
                flowchart_id, version, actor, summary, ops_json, token_usage_json, graph_json, tests_json
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                flowchart_id, new_ver, actor, final_summary,
                Jsonb(ops), Jsonb(token_usage or {}), Jsonb(new_graph), Jsonb(new_tests),
            ),
        )
        conn.commit()
    result = _row_to_dict(updated)
    result["applied_ops"] = applied
    result["token_usage"] = token_usage or {}
    return result


# Explicit named tool functions (#3 - #10)
def add_node(flowchart_id: str, expected_version: int, node: dict[str, Any], after_node_id: str = "", actor: str = "user") -> dict[str, Any]:
    """Tool #3"""
    return apply_patch_batch(flowchart_id, expected_version, [{"tool": "add_node", "node": node, "after_node_id": after_node_id}], actor=actor)


def update_node(flowchart_id: str, expected_version: int, node_id: str, actor: str = "user", **fields: Any) -> dict[str, Any]:
    """Tool #4"""
    return apply_patch_batch(flowchart_id, expected_version, [{"tool": "update_node", "node_id": node_id, **fields}], actor=actor)


def delete_node(flowchart_id: str, expected_version: int, node_id: str, reconnect: bool = False, actor: str = "user") -> dict[str, Any]:
    """Tool #5"""
    return apply_patch_batch(flowchart_id, expected_version, [{"tool": "delete_node", "node_id": node_id, "reconnect": reconnect}], actor=actor)


def connect_nodes(flowchart_id: str, expected_version: int, from_id: str, to_id: str, label: str = "", condition: dict[str, Any] | None = None, edge_id: str = "", actor: str = "user") -> dict[str, Any]:
    """Tool #6"""
    op: dict[str, Any] = {"tool": "connect_nodes", "from_id": from_id, "to_id": to_id, "label": label, "condition": condition}
    if edge_id:
        op["edge_id"] = edge_id
    return apply_patch_batch(flowchart_id, expected_version, [op], actor=actor)


def update_edge(flowchart_id: str, expected_version: int, edge_id: str, actor: str = "user", **fields: Any) -> dict[str, Any]:
    """Tool #7"""
    return apply_patch_batch(flowchart_id, expected_version, [{"tool": "update_edge", "edge_id": edge_id, **fields}], actor=actor)


def delete_edge(flowchart_id: str, expected_version: int, edge_id: str, actor: str = "user") -> dict[str, Any]:
    """Tool #8"""
    return apply_patch_batch(flowchart_id, expected_version, [{"tool": "delete_edge", "edge_id": edge_id}], actor=actor)


def add_test(flowchart_id: str, expected_version: int, test: dict[str, Any], actor: str = "user") -> dict[str, Any]:
    """Tool #9"""
    return apply_patch_batch(flowchart_id, expected_version, [{"tool": "add_test", "test": test}], actor=actor)


def run_test(flowchart_id: str, test_id: str | None = None, is_admin: bool = True) -> dict[str, Any]:
    """Tool #10: Deterministically execute one or all structured tests (NO eval, NO LLM)."""
    fc = get_flowchart(flowchart_id, is_admin=is_admin)
    if not fc:
        raise LookupError(f"Flowchart '{flowchart_id}' not found.")
    tests = fc.get("tests") or []
    if test_id:
        tests = [t for t in tests if t.get("id") == test_id]
        if not tests:
            raise LookupError(f"Test '{test_id}' not found.")
    results = [run_flowchart_test(fc["graph"], t) for t in tests]
    return {
        "flowchart_id": flowchart_id,
        "version": fc["version"],
        "total": len(results),
        "passed_count": sum(1 for r in results if r["passed"]),
        "results": results,
    }


def save_full_flowchart(
    flowchart_id: str,
    expected_version: int,
    graph: dict[str, Any] | None = None,
    tests: list[dict[str, Any]] | None = None,
    title: str | None = None,
    description: str | None = None,
    category: str | None = None,
    summary: str = "Saved edits",
    actor: str = "user",
) -> dict[str, Any]:
    """Full canvas save (e.g. batch drags / undo / redo) with strict validation & version locking."""
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM flowcharts WHERE flowchart_id = %s FOR UPDATE", (flowchart_id,))
        existing = cur.fetchone()
        if not existing:
            raise LookupError(f"Flowchart '{flowchart_id}' not found.")
        cur_ver = int(existing["version"])
        if int(expected_version) != cur_ver:
            raise VersionConflictError(expected=int(expected_version), actual=cur_ver)
        new_g = validate_graph(graph) if graph is not None else _canon_graph_soft(existing.get("graph_json"))
        new_t = normalize_tests(tests) if tests is not None else (existing.get("tests_json") or [])
        new_title = title.strip()[:160] if title is not None else existing["title"]
        new_desc = description.strip()[:500] if description is not None else existing["description"]
        new_cat = category.strip()[:32] if category is not None else existing["category"]
        new_mmd = graph_to_mermaid(new_g)
        new_ver = cur_ver + 1
        cur.execute(
            """
            UPDATE flowcharts
            SET title=%s, description=%s, category=%s, graph_json=%s, tests_json=%s, mermaid_code=%s, version=%s, updated_at=NOW()
            WHERE flowchart_id=%s
            RETURNING *
            """,
            (new_title, new_desc, new_cat, Jsonb(new_g), Jsonb(new_t), new_mmd, new_ver, flowchart_id),
        )
        updated = cur.fetchone()
        cur.execute(
            """
            INSERT INTO flowchart_versions (flowchart_id, version, actor, summary, ops_json, token_usage_json, graph_json, tests_json)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (flowchart_id, new_ver, actor, summary[:240], Jsonb([{"tool": "save_canvas"}]), Jsonb({}), Jsonb(new_g), Jsonb(new_t)),
        )
        conn.commit()
    return _row_to_dict(updated)


def set_flowchart_status(flowchart_id: str, status: Literal["draft", "published", "needs_review"]) -> dict[str, Any]:
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM flowcharts WHERE flowchart_id = %s FOR UPDATE", (flowchart_id,))
        existing = cur.fetchone()
        if not existing:
            raise LookupError(f"Flowchart '{flowchart_id}' not found.")
        if status == "published":
            g = _canon_graph_soft(existing.get("graph_json"))
            snap = {
                "version": int(existing["version"]),
                "title": existing["title"],
                "description": existing["description"],
                "category": existing["category"],
                "graph": g,
                "tests": existing.get("tests_json") or [],
                "mermaid_code": graph_to_mermaid(g),
                "narration": existing.get("narration_json") or {},
                "plan": existing.get("plan_json") or {},
                "source_policy": existing.get("source_policy") or "",
            }
            cur.execute(
                """
                UPDATE flowcharts
                SET status = 'published', published_version = %s, published_snapshot_json = %s, updated_at = NOW()
                WHERE flowchart_id = %s
                RETURNING *
                """,
                (int(existing["version"]), Jsonb(snap), flowchart_id),
            )
        elif status == "draft":
            # Explicit unpublish clears frozen employee snapshot
            cur.execute(
                """
                UPDATE flowcharts
                SET status = 'draft', published_version = 0, published_snapshot_json = '{}'::jsonb, updated_at = NOW()
                WHERE flowchart_id = %s
                RETURNING *
                """,
                (flowchart_id,),
            )
        else:
            # needs_review preserves frozen snapshot while flagging admin review
            cur.execute(
                "UPDATE flowcharts SET status = 'needs_review', updated_at = NOW() WHERE flowchart_id = %s RETURNING *",
                (flowchart_id,),
            )
        row = cur.fetchone()
        conn.commit()
    return _row_to_dict(row)


def restore_version(flowchart_id: str, target_version: int, expected_version: int) -> dict[str, Any]:
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT graph_json, tests_json FROM flowchart_versions WHERE flowchart_id=%s AND version=%s",
            (flowchart_id, target_version),
        )
        vrow = cur.fetchone()
        if not vrow:
            raise LookupError(f"Version v{target_version} not found.")
    return save_full_flowchart(
        flowchart_id=flowchart_id,
        expected_version=expected_version,
        graph=vrow["graph_json"],
        tests=vrow["tests_json"],
        summary=f"Restored v{target_version}",
        actor="user",
    )


def delete_flowchart(flowchart_id: str) -> bool:
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM flowcharts WHERE flowchart_id = %s", (flowchart_id,))
        deleted = cur.rowcount > 0
        conn.commit()
    return deleted


# ---------------------------------------------------------------------------
# Guardrails, Token Extraction & AI Planning / Generation / Patching
# ---------------------------------------------------------------------------

def _enforce_guardrails(text: str) -> tuple[str, list[str]]:
    """Run existing injection, PII redaction, and HR/IT topic guardrails on flowchart input."""
    is_inj_re, inj_rule = detect_prompt_injection(text)
    if is_inj_re:
        raise GuardrailBlockedError("prompt_injection", f"Request blocked: {inj_rule or 'prompt injection'} detected.")
    clean, redactions = redact_pii(text)
    is_inj, in_scope = check_injection_and_scope(
        text,
        clean,
        _get_llm(0.0, fast=True, max_tokens=200),
    )
    if is_inj:
        raise GuardrailBlockedError("prompt_injection", "Request blocked: unsafe instruction detected.")
    if not in_scope:
        raise GuardrailBlockedError("out_of_scope", "Flowchart Studio can only build HR and IT workplace workflows.")
    return clean, redactions


def _extract_token_usage(resp: Any, operation: str, model_hint: str = "") -> dict[str, Any]:
    """Read REAL token usage from Groq/LangChain response metadata (no guessed estimates)."""
    usage = {}
    rm = getattr(resp, "response_metadata", None) or {}
    if isinstance(rm, dict):
        usage = rm.get("token_usage") or rm.get("usage") or {}
    um = getattr(resp, "usage_metadata", None) or {}
    prompt_toks = int(usage.get("prompt_tokens") or um.get("input_tokens") or 0)
    comp_toks = int(usage.get("completion_tokens") or um.get("output_tokens") or 0)
    total_toks = int(usage.get("total_tokens") or um.get("total_tokens") or (prompt_toks + comp_toks))
    model_name = str(rm.get("model_name") or model_hint or "")
    return {
        "operation": operation,
        "model": model_name,
        "prompt_tokens": prompt_toks,
        "completion_tokens": comp_toks,
        "total_tokens": total_toks,
    }


def _parse_json_object(raw_text: str) -> dict[str, Any]:
    raw = (raw_text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
    raw = re.sub(r"\s*```$", "", raw)
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    m = re.search(r"\{[\s\S]*\}", raw)
    if m:
        obj = json.loads(m.group(0))
        if isinstance(obj, dict):
            return obj
    raise FlowchartValidationError("AI did not return a valid JSON object.")


def ai_plan_flowchart(description: str, clarifications: str = "") -> dict[str, Any]:
    """Phase 1 step 1: Guardrails + RAG policy lookup + short outline + 1-3 clarifying questions.

    Never creates the chart yet; waits for user confirmation.
    """
    combined_input = f"{description}\n{clarifications}".strip()
    clean_desc, redactions = _enforce_guardrails(combined_input)

    # Search company policies with existing hybrid RAG
    rag_chunks = get_rag().search(description, top_k=4)
    policy_context = "\n\n".join(
        f"[{c['source']} | {c['section']}]\n{c['content']}" for c in rag_chunks
    )
    sources = [
        {
            "source": c["source"],
            "doc_title": c.get("doc_title") or c["source"],
            "section": c.get("section") or "",
            "similarity": round(float(c.get("similarity", 0)) * 100, 1),
        }
        for c in rag_chunks
    ]

    sys_prompt = (
        "You are Deskly Flowchart Architect for HR and IT workflows. "
        "Do NOT invent company rules — use ONLY the Policy Context below for policy rules, and mark any "
        "custom rule from the user as origin='user_defined'. "
        "Produce a short proposed outline and ask 1 to 3 concise clarifying questions so the flowchart is accurate "
        "(e.g., approver roles, day thresholds, exceptions). "
        "Return STRICT JSON ONLY:\n"
        '{"suggested_title": string, "category": "HR"|"IT"|"Process", '
        '"outline": [{"label": string, "origin": "policy"|"user_defined", "source_ref": string}], '
        '"questions": [string], "policy_notes": string}'
    )
    user_msg = (
        f"Process request: {clean_desc}\n\n"
        f"Policy Context:\n{policy_context or '(No matching policy documents found)'}"
    )
    resp = _invoke_with_cooldown(
        lambda fast=True: _get_llm(0.1, fast=True, max_tokens=560),
        [SystemMessage(content=sys_prompt), HumanMessage(content=user_msg)],
        is_fast=True,
    )
    data = _parse_json_object(resp.content)
    usage = _extract_token_usage(resp, "plan")
    questions = [str(q).strip()[:200] for q in (data.get("questions") or [])[:3] if str(q).strip()]
    if not questions:
        questions = ["Who should approve this request, and are there any exceptions?"]

    outline_out = []
    for item in (data.get("outline") or [])[:8]:
        if isinstance(item, dict):
            outline_out.append({
                "label": str(item.get("label") or "").strip()[:120],
                "origin": "policy" if item.get("origin") == "policy" else "user_defined",
                "source_ref": str(item.get("source_ref") or "").strip()[:140],
            })
        else:
            outline_out.append({"label": str(item).strip()[:120], "origin": "user_defined", "source_ref": ""})

    return {
        "suggested_title": str(data.get("suggested_title") or "Workflow Flowchart")[:120],
        "category": str(data.get("category") or "Process")[:24],
        "outline": outline_out,
        "questions": questions,
        "policy_notes": str(data.get("policy_notes") or "")[:360],
        "sources": sources,
        "pii_redacted": redactions,
        "token_usage": usage,
    }


def ai_generate_flowchart(
    description: str,
    title: str = "",
    category: str = "Process",
    clarifications: str = "",
    sources: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any], str]:
    """Phase 1 step 2: Generate validated JSON graph + structured tests after user confirms.

    Returns (validated_graph, tests, token_usage, source_policy_summary).
    Includes 1 automatic repair retry if the LLM produces invalid graph structure.
    """
    combined = f"{description}\n{clarifications}".strip()
    clean_text, _ = _enforce_guardrails(combined)

    rag_chunks = get_rag().search(description, top_k=4)
    policy_context = "\n\n".join(
        f"[{c['source']} | {c['section']}]\n{c['content']}" for c in rag_chunks
    )
    src_summary = ", ".join(dict.fromkeys(c["source"] for c in rag_chunks))

    sys_prompt = (
        "You are Deskly Flowchart Architect. Build a strict, accurate HR/IT flowchart JSON.\n"
        "RULES:\n"
        "- Node types MUST be one of: start, step, decision, approval, end.\n"
        "- EXACTLY 1 'start' node and AT LEAST 1 'end' node.\n"
        "- Unique IDs matching ^[a-zA-Z0-9_-]{1,32}$. No self-loops. No broken edge refs.\n"
        "- Ground policy rules ONLY in Policy Context (origin='policy', source_ref='file.md (section)').\n"
        "- Any user-supplied rule NOT in Policy Context MUST have origin='user_defined', source_ref=''.\n"
        "- NEVER invent policy rules.\n"
        "- Every decision outgoing edge SHOULD include a structured condition dict:\n"
        '  {"field": "sick_days", "op": ">", "value": 3} or {"op": "always"}\n'
        "  Allowed ops: always, ==, !=, >, >=, <, <=, in, contains, exists.\n"
        "- Include 2 realistic structured test cases with typed inputs.\n"
        "Return STRICT JSON ONLY:\n"
        '{"nodes":[{"id":"n1","type":"start","label":"...","note":"...","origin":"policy|user_defined","source_ref":"..."}],'
        '"edges":[{"id":"e1","from":"n1","to":"n2","label":"...","condition":{"field":"...","op":">","value":3}}],'
        '"tests":[{"id":"t1","name":"...","inputs":{"sick_days":4},"expected_end_node_id":"nX","expected_text":"..."}]}'
    )
    user_msg = (
        f"Title: {title or 'Workflow'}\n"
        f"Request: {clean_text}\n\n"
        f"Policy Context:\n{policy_context or '(None — mark rules as user_defined)'}"
    )

    last_err = ""
    total_usage = {"operation": "create", "model": "", "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    for attempt in range(2):
        msgs = [SystemMessage(content=sys_prompt), HumanMessage(content=user_msg)]
        if attempt == 1 and last_err:
            msgs.append(HumanMessage(content=f"Your previous JSON failed validation with: {last_err}. Return corrected STRICT JSON only."))
        resp = _invoke_with_cooldown(
            lambda fast=False: _get_llm(0.1, fast=False, max_tokens=1400),
            msgs,
            is_fast=False,
        )
        u = _extract_token_usage(resp, "create")
        total_usage["model"] = u["model"]
        total_usage["prompt_tokens"] += u["prompt_tokens"]
        total_usage["completion_tokens"] += u["completion_tokens"]
        total_usage["total_tokens"] += u["total_tokens"]
        try:
            data = _parse_json_object(resp.content)
            raw_g = {"nodes": data.get("nodes") or [], "edges": data.get("edges") or []}
            # Redact any PII in labels/notes before validation
            for n in raw_g["nodes"]:
                if isinstance(n, dict):
                    n["label"], _ = redact_pii(str(n.get("label") or ""))
                    n["note"], _ = redact_pii(str(n.get("note") or ""))
            validated = validate_graph(raw_g)
            validated = auto_layout_graph(validated)
            tests = normalize_tests(data.get("tests") or [])
            return validated, tests, total_usage, src_summary
        except Exception as exc:
            last_err = str(exc)

    raise FlowchartValidationError(f"Could not generate a valid flowchart after retry: {last_err}")


def ai_patch_flowchart(flowchart: dict[str, Any], instruction: str) -> tuple[list[dict[str, Any]], str, dict[str, Any]]:
    """Generate minimal validated patch tool ops (NEVER regenerates the whole chart)."""
    clean_instr, _ = _enforce_guardrails(instruction)
    g = flowchart["graph"]
    compact_nodes = [
        {"id": n["id"], "type": n["type"], "label": n["label"], "origin": n.get("origin", "user_defined")}
        for n in g["nodes"]
    ]
    compact_edges = [
        {"id": e["id"], "from": e["from"], "to": e["to"], "label": e.get("label", ""), "condition": e.get("condition")}
        for e in g["edges"]
    ]
    compact_tests = [{"id": t["id"], "name": t["name"]} for t in (flowchart.get("tests") or [])]

    sys_prompt = (
        "You edit an existing HR/IT flowchart using ONLY minimal patch tool operations. "
        "NEVER regenerate the entire chart and NEVER output positions for untouched nodes.\n"
        "Allowed tools:\n"
        '- {"tool":"add_node","node":{"id":"n_new","type":"start|step|decision|approval|end","label":"...","note":"...","origin":"user_defined","source_ref":""},"after_node_id":"n1"}\n'
        '- {"tool":"update_node","node_id":"n1","label":"...","note":"...","type":"..."}\n'
        '- {"tool":"delete_node","node_id":"n1","reconnect":true}\n'
        '- {"tool":"connect_nodes","edge_id":"e_new","from_id":"n1","to_id":"n2","label":"...","condition":{"field":"sick_days","op":">","value":3}}\n'
        '- {"tool":"update_edge","edge_id":"e1","label":"...","condition":{"field":"...","op":">","value":3}}\n'
        '- {"tool":"delete_edge","edge_id":"e1"}\n'
        '- {"tool":"add_test","test":{"id":"t_new","name":"...","inputs":{"sick_days":4},"expected_end_node_id":"nX","expected_text":"..."}}\n'
        "IMPORTANT: Keep exactly 1 start node, >=1 end node, unique IDs, no broken links, no self-loops. "
        'Return STRICT JSON ONLY: {"summary":"short summary","ops":[...]}'
    )
    user_msg = (
        f"Nodes: {json.dumps(compact_nodes)}\n"
        f"Edges: {json.dumps(compact_edges)}\n"
        f"Tests: {json.dumps(compact_tests)}\n"
        f"Requested change: {clean_instr}"
    )

    resp = _invoke_with_cooldown(
        lambda fast=True: _get_llm(0.0, fast=True, max_tokens=650),
        [SystemMessage(content=sys_prompt), HumanMessage(content=user_msg)],
        is_fast=True,
    )
    data = _parse_json_object(resp.content)
    usage = _extract_token_usage(resp, "patch")
    ops = data.get("ops") or []
    if not isinstance(ops, list) or not ops:
        raise FlowchartValidationError("AI returned no patch operations.")

    # Redact PII in any user-facing strings within patch ops
    for op in ops:
        if isinstance(op, dict):
            if isinstance(op.get("node"), dict):
                op["node"]["label"], _ = redact_pii(str(op["node"].get("label") or ""))
                op["node"]["note"], _ = redact_pii(str(op["node"].get("note") or ""))
            if "label" in op and op["label"] is not None:
                op["label"], _ = redact_pii(str(op["label"]))
            if "note" in op and op["note"] is not None:
                op["note"], _ = redact_pii(str(op["note"]))

    return ops, str(data.get("summary") or "Applied AI patch")[:240], usage


# ---------------------------------------------------------------------------
# Phase 1 (v2): Full Policy Retrieval, Exact Quote Verifier & Re-index Hash Check
# ---------------------------------------------------------------------------

def _policy_docs_dir() -> Path:
    return Path(os.getenv("POLICY_DOCS_DIR", "./data/policies"))


def _compute_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize_for_quote_match(text: str) -> str:
    """Normalize markdown emphasis, bullets, quotes, and whitespace for exact sentence checks."""
    s = str(text or "")
    s = s.replace("\u2018", "'").replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"')
    s = s.replace("\u2013", "-").replace("\u2014", "-").replace("\xa0", " ")
    s = re.sub(r"\*\*|__|`|~~", "", s)
    s = re.sub(r"^\s*[-*#]+\s*", "", s, flags=re.MULTILINE)
    s = re.sub(r"\s+", " ", s)
    return s.strip().lower().rstrip(".;,")


def list_policy_file_hashes() -> dict[str, str]:
    docs_dir = _policy_docs_dir()
    if not docs_dir.exists():
        return {}
    out: dict[str, str] = {}
    for md in sorted(docs_dir.glob("*.md")):
        out[md.name] = _compute_sha256(md.read_text(encoding="utf-8"))
    return out


def verify_quote_in_policy(source_file: str, quote: str) -> bool:
    """Check in pure Python whether supporting_quote actually exists inside the policy .md file."""
    fname = Path(str(source_file or "")).name
    if not fname or not quote or len(str(quote).strip()) < 8:
        return False
    fpath = _policy_docs_dir() / fname
    if not fpath.is_file():
        return False
    raw_doc = fpath.read_text(encoding="utf-8")
    norm_doc = _normalize_for_quote_match(raw_doc)
    norm_quote = _normalize_for_quote_match(quote)
    return bool(norm_quote and norm_quote in norm_doc)


def retrieve_full_policy_context(query_or_file: str) -> dict[str, Any]:
    """Retrieve the ENTIRE matching policy file(s) so AI never builds from truncated fragments."""
    docs_dir = _policy_docs_dir()
    if not docs_dir.exists():
        return {"files": [], "hashes": {}, "context": ""}

    # 1. Direct filename match if provided
    q = (query_or_file or "").strip()
    selected: list[Path] = []
    direct = docs_dir / Path(q).name
    if direct.is_file() and direct.suffix.lower() == ".md":
        selected = [direct]
    else:
        # 2. Match via hybrid RAG to identify the best policy file(s), then load the FULL file text
        hits = get_rag().search(q, top_k=4)
        seen_names: list[str] = []
        for h in hits:
            name = h.get("source") or ""
            if name and name not in seen_names and (docs_dir / name).is_file():
                seen_names.append(name)
        if seen_names:
            selected = [docs_dir / seen_names[0]]
        else:
            selected = sorted(docs_dir.glob("*.md"))[:1]

    files_info = []
    hashes: dict[str, str] = {}
    parts: list[str] = []
    for fpath in selected:
        raw = fpath.read_text(encoding="utf-8")
        # Indirect prompt-injection + PII check on policy document text
        is_inj, rule = detect_prompt_injection(raw)
        if is_inj:
            raise GuardrailBlockedError("prompt_injection", f"Policy document '{fpath.name}' flagged by safety check ({rule}).")
        clean_raw, _ = redact_pii(raw)
        digest = _compute_sha256(raw)
        hashes[fpath.name] = digest
        files_info.append({"file": fpath.name, "sha256": digest, "chars": len(raw)})
        parts.append(f"=== FILE: {fpath.name} ===\n{clean_raw}")

    return {"files": files_info, "hashes": hashes, "context": "\n\n".join(parts)}


def verify_graph_quotes(graph: dict[str, Any]) -> tuple[dict[str, Any], int, int]:
    """Verify every policy node's supporting_quote against the real document on disk."""
    g = copy.deepcopy(graph)
    verified_count = 0
    flagged_count = 0
    for n in g.get("nodes") or []:
        if n.get("origin") == "policy":
            sf = n.get("source_file") or ""
            sq = n.get("supporting_quote") or ""
            ok = verify_quote_in_policy(sf, sq)
            n["quote_verified"] = ok
            if ok:
                verified_count += 1
            else:
                flagged_count += 1
        else:
            n["quote_verified"] = None
    return g, verified_count, flagged_count


def ai_create_flowchart_from_policy(topic_or_file: str, title: str = "", category: str = "IT") -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any], str, dict[str, str], dict[str, int]]:
    """Build a strictly policy-grounded flowchart from the FULL matching policy document.

    Rules:
    - Never invent approvals, deadlines, or steps not in the policy text.
    - If a detail is missing from policy, mark it "Not stated in policy".
    - Every policy node stores source_file, section, and exact verbatim supporting_quote.
    - Every quote is verified in Python against the real file.
    """
    clean_topic, _ = _enforce_guardrails(topic_or_file)
    ctx_info = retrieve_full_policy_context(clean_topic)
    if not ctx_info["context"]:
        raise FlowchartValidationError("No matching policy document found.")

    primary_file = ctx_info["files"][0]["file"]
    sys_prompt = (
        "You build a strict, faithful HR/IT flowchart strictly from the FULL Policy Document below.\n"
        "CRITICAL GROUNDING RULES:\n"
        "1. NEVER invent approvals, deadlines, roles, or steps that are NOT written in the document.\n"
        "2. If a workflow detail is missing from the policy (e.g., who approves or what happens next), write 'Not stated in policy' in the note and mark that node origin='user_defined'.\n"
        "3. For EVERY node with origin='policy', copy the EXACT verbatim sentence from the document into `supporting_quote` (do NOT paraphrase — our Python validator checks substring match!).\n"
        "4. Include `source_file` (exact filename, e.g. 'it_security_policy.md') and `section` (e.g. '3. Device & Software Management').\n"
        "5. Graph invariants:\n"
        "   - Node types: start, step, decision, approval, end.\n"
        "   - EXACTLY 1 'start' node and AT LEAST 1 'end' node.\n"
        "   - Every node MUST be reachable from 'start'.\n"
        "   - Every 'decision' node MUST have AT LEAST 2 outgoing edges with non-empty `label` (include `is_default: true` on the fallback edge).\n"
        "   - Unique IDs matching ^[a-zA-Z0-9_-]{1,32}$. No self-loops.\n"
        "6. Also generate 2 realistic structured test cases with `inputs` and `expected_end_node_id`.\n"
        "Return STRICT JSON ONLY:\n"
        '{"title":"...","description":"...","category":"HR|IT|Process",'
        '"nodes":[{"id":"n1","type":"start","label":"...","note":"...","origin":"policy|user_defined","source_file":"' + primary_file + '","section":"...","supporting_quote":"EXACT sentence from document"}],'
        '"edges":[{"id":"e1","from":"n1","to":"n2","label":"...","condition":{"field":"...","op":"==","value":"..."},"is_default":false}],'
        '"tests":[{"id":"t1","name":"...","inputs":{},"expected_end_node_id":"nX","expected_text":"..."}]}'
    )
    user_msg = (
        f"Requested flowchart topic: {clean_topic}\n"
        f"Preferred title: {title or ''}\n\n"
        f"{ctx_info['context']}"
    )

    last_err = ""
    total_usage = {"operation": "create_from_policy", "model": "", "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    for attempt in range(2):
        msgs = [SystemMessage(content=sys_prompt), HumanMessage(content=user_msg)]
        if attempt == 1 and last_err:
            msgs.append(HumanMessage(content=f"Your previous JSON failed strict validation: {last_err}. Fix ONLY what failed and return STRICT JSON."))
        resp = _invoke_with_cooldown(
            lambda fast=False: _get_llm(0.0, fast=False, max_tokens=1600),
            msgs,
            is_fast=False,
        )
        u = _extract_token_usage(resp, "create_from_policy")
        total_usage["model"] = u["model"]
        total_usage["prompt_tokens"] += u["prompt_tokens"]
        total_usage["completion_tokens"] += u["completion_tokens"]
        total_usage["total_tokens"] += u["total_tokens"]
        try:
            data = _parse_json_object(resp.content)
            raw_g = {"nodes": data.get("nodes") or [], "edges": data.get("edges") or []}
            for n in raw_g["nodes"]:
                if isinstance(n, dict):
                    n["label"], _ = redact_pii(str(n.get("label") or ""))
                    n["note"], _ = redact_pii(str(n.get("note") or ""))
                    if n.get("origin") == "policy" and not n.get("source_file"):
                        n["source_file"] = primary_file
            validated = validate_graph(raw_g)
            validated, v_ok, v_flag = verify_graph_quotes(validated)
            validated = auto_layout_graph(validated)
            tests = normalize_tests(data.get("tests") or [])
            quote_stats = {"verified": v_ok, "flagged": v_flag}
            return validated, tests, total_usage, primary_file, ctx_info["hashes"], quote_stats
        except Exception as exc:
            last_err = str(exc)

    raise FlowchartValidationError(f"Could not generate valid policy flowchart after retry: {last_err}")


def mark_charts_needs_review_on_reindex() -> list[str]:
    """Compare current SHA-256 policy hashes against stored source_hashes_json.

    Any flowchart linked to a changed policy file is marked status='needs_review'
    (preserving its frozen published_snapshot_json until an admin reviews & republishes).
    """
    current_hashes = list_policy_file_hashes()
    flagged: list[str] = []
    if not current_hashes:
        return flagged
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT flowchart_id, source_hashes_json, status FROM flowcharts")
        rows = cur.fetchall()
        for r in rows:
            stored = r.get("source_hashes_json") or {}
            if not isinstance(stored, dict) or not stored:
                continue
            changed = any(
                (fname in current_hashes and current_hashes[fname] != old_hash)
                for fname, old_hash in stored.items()
            )
            if changed and r.get("status") != "needs_review":
                cur.execute(
                    "UPDATE flowcharts SET status = 'needs_review', updated_at = NOW() WHERE flowchart_id = %s",
                    (r["flowchart_id"],),
                )
                flagged.append(r["flowchart_id"])
        conn.commit()
    return flagged


# ---------------------------------------------------------------------------
# Phase 3 (v2): Read-Only Voice Explanation (Batched Narration + Q&A + Match)
# ---------------------------------------------------------------------------

def find_matching_flowchart(query: str, is_admin: bool = False) -> dict[str, Any] | None:
    """Find the best matching flowchart for a chat/voice request (published only for employees)."""
    q_low = (query or "").lower().strip()
    q_words = set(re.findall(r"[a-z0-9]{3,}", q_low)) - {
        "the", "and", "for", "with", "show", "open", "explain", "tell", "about",
        "flowchart", "flow", "chart", "diagram", "process", "policy", "detail",
        "details", "through", "using", "visualize", "this", "that", "how", "what",
        "give", "more", "want", "see", "can", "you", "please",
    }
    candidates = list_flowcharts(is_admin=is_admin)
    if not candidates:
        return None
    best = None
    best_score = 0
    for fc in candidates:
        hay = f"{fc.get('title', '')} {fc.get('description', '')} {fc.get('source_policy', '')} {fc.get('category', '')}".lower()
        score = sum(2 if w in (fc.get("title") or "").lower() else (1 if w in hay else 0) for w in q_words)
        # Domain keyword boosts
        if any(k in q_low for k in ("laptop", "lost", "stolen", "device")) and ("laptop" in hay or "security" in hay):
            score += 4
        if any(k in q_low for k in ("sick", "leave", "annual", "vacation")) and ("leave" in hay or "sick" in hay):
            score += 4
        if any(k in q_low for k in ("remote", "hybrid", "stipend", "wfh")) and ("remote" in hay or "hybrid" in hay):
            score += 4
        if score > best_score:
            best_score = score
            best = fc
    return best if best_score >= 2 else None


def save_flowchart_narration(flowchart_id: str, narration: dict[str, Any]) -> None:
    """Cache generated per-node narration scripts on the chart row (never alters graph/version)."""
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE flowcharts SET narration_json = %s WHERE flowchart_id = %s",
            (Jsonb(narration), flowchart_id),
        )
        conn.commit()


def ai_generate_narration(flowchart: dict[str, Any], force: bool = False) -> dict[str, Any]:
    """Generate 1-2 simple spoken sentences per node in ONE batched Groq call.

    - Strictly grounded in each node's label, note, and supporting_quote.
    - Never invents rules.
    - Runs PII redaction & injection check on output before caching/speaking.
    - Cached in narration_json for instant Employee playback.
    """
    nodes = flowchart.get("graph", {}).get("nodes") or []
    cached = flowchart.get("narration") or {}
    if not force and isinstance(cached, dict) and cached.get("nodes"):
        cached_ids = set(cached["nodes"].keys())
        cur_ids = {n["id"] for n in nodes}
        if cur_ids.issubset(cached_ids):
            return cached

    compact = []
    for n in nodes:
        compact.append({
            "id": n["id"],
            "type": n["type"],
            "label": n["label"],
            "note": n.get("note", ""),
            "supporting_quote": n.get("supporting_quote", ""),
            "origin": n.get("origin", "user_defined"),
        })

    sys_prompt = (
        "You write warm, clear voice narration for a company HR/IT flowchart.\n"
        "RULES:\n"
        "- Use ONLY each node's label, note, and supporting_quote. NEVER invent rules, deadlines, or approvals.\n"
        "- Write 1 short overview sentence explaining what the whole flowchart covers.\n"
        "- For each node, write 1 to 2 simple spoken sentences (plain text, NO markdown, NO quotes/symbols).\n"
        "- For a 'decision' node, end with a clear direct question matching the choice (e.g., 'Is your sick leave more than 3 days?').\n"
        "Return STRICT JSON ONLY:\n"
        '{"overview": "...", "nodes": {"<node_id>": "1-2 spoken sentences"}}'
    )
    user_msg = f"Title: {flowchart.get('title', 'Workflow')}\nNodes: {json.dumps(compact)}"
    resp = _invoke_with_cooldown(
        lambda fast=True: _get_llm(0.1, fast=True, max_tokens=1100),
        [SystemMessage(content=sys_prompt), HumanMessage(content=user_msg)],
        is_fast=True,
    )
    data = _parse_json_object(resp.content)
    usage = _extract_token_usage(resp, "narration")

    overview_clean, _ = redact_pii(str(data.get("overview") or f"Let's walk through {flowchart.get('title', 'this process')}.").strip())
    is_inj_ov, _ = detect_prompt_injection(overview_clean)
    if is_inj_ov:
        overview_clean = f"Let's walk through {flowchart.get('title', 'this process')}."

    raw_map = data.get("nodes") or {}
    clean_map: dict[str, str] = {}
    for n in nodes:
        nid = n["id"]
        txt = str(raw_map.get(nid) or n["label"]).strip()
        txt, _ = redact_pii(txt)
        is_inj, _ = detect_prompt_injection(txt)
        if is_inj or not txt:
            txt = f"{n['label']}. {n.get('note') or ''}".strip()
        clean_map[nid] = txt

    result = {
        "overview": overview_clean,
        "nodes": clean_map,
        "token_usage": usage,
    }
    try:
        save_flowchart_narration(flowchart["flowchart_id"], result)
    except Exception:
        pass
    return result


def ai_answer_narration_qa(flowchart: dict[str, Any], current_node_id: str, question: str) -> dict[str, Any]:
    """Answer a user's voice/text interruption briefly using ONLY the chart + cited policy."""
    clean_q, redactions = _enforce_guardrails(question)
    nodes = flowchart.get("graph", {}).get("nodes") or []
    cur_node = next((n for n in nodes if n["id"] == current_node_id), None)
    compact = [
        {"id": n["id"], "label": n["label"], "note": n.get("note", ""), "quote": n.get("supporting_quote", "")}
        for n in nodes
    ]
    sys_prompt = (
        "You are Deskly explaining a flowchart aloud. The user interrupted with a quick question. "
        "Answer in 1 to 2 short, warm spoken sentences using ONLY the flowchart nodes and quotes below. "
        "Do NOT invent rules. Plain text only, no markdown."
    )
    user_msg = (
        f"Flowchart: {flowchart.get('title')}\n"
        f"Current step: {cur_node['label'] if cur_node else 'Overview'}\n"
        f"All nodes: {json.dumps(compact)}\n"
        f"User question: {clean_q}"
    )
    resp = _invoke_with_cooldown(
        lambda fast=True: _get_llm(0.1, fast=True, max_tokens=220),
        [SystemMessage(content=sys_prompt), HumanMessage(content=user_msg)],
        is_fast=True,
    )
    ans, out_red = redact_pii(resp.content.strip())
    return {
        "answer": ans,
        "continue_node_id": current_node_id,
        "pii_redacted": list(dict.fromkeys(redactions + out_red)),
        "token_usage": _extract_token_usage(resp, "narration_qa"),
    }
