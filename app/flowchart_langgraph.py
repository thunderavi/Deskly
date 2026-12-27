"""LangGraph / LangChain @tool wrappers for all 10 validated Flowchart Studio tools."""

from __future__ import annotations

from typing import Any

from langchain_core.tools import tool

from app import flowchart_tools as ft


@tool
def tool_create_flowchart(owner_id: str, title: str, graph: dict[str, Any], description: str = "", category: str = "Process") -> dict[str, Any]:
    """Create a strictly validated draft flowchart from canonical JSON graph."""
    return ft.create_flowchart(owner_id=owner_id, title=title, graph=graph, description=description, category=category)


@tool
def tool_get_flowchart(flowchart_id: str, is_admin: bool = False) -> dict[str, Any] | None:
    """Retrieve a flowchart (returns frozen published snapshot for non-admins)."""
    return ft.get_flowchart(flowchart_id=flowchart_id, is_admin=is_admin)


@tool
def tool_add_node(flowchart_id: str, expected_version: int, node: dict[str, Any], after_node_id: str = "") -> dict[str, Any]:
    """Add a single node atomically with optimistic version checking."""
    return ft.add_node(flowchart_id=flowchart_id, expected_version=expected_version, node=node, after_node_id=after_node_id, actor="ai")


@tool
def tool_update_node(flowchart_id: str, expected_version: int, node_id: str, fields: dict[str, Any]) -> dict[str, Any]:
    """Update specific fields of a node without overwriting untouched positions."""
    return ft.update_node(flowchart_id=flowchart_id, expected_version=expected_version, node_id=node_id, actor="ai", **fields)


@tool
def tool_delete_node(flowchart_id: str, expected_version: int, node_id: str, reconnect: bool = True) -> dict[str, Any]:
    """Delete a node atomically and optionally reconnect a single incoming/outgoing link."""
    return ft.delete_node(flowchart_id=flowchart_id, expected_version=expected_version, node_id=node_id, reconnect=reconnect, actor="ai")


@tool
def tool_connect_nodes(flowchart_id: str, expected_version: int, from_id: str, to_id: str, label: str = "", condition: dict[str, Any] | None = None) -> dict[str, Any]:
    """Connect two existing nodes with an optional label and structured condition dict."""
    return ft.connect_nodes(flowchart_id=flowchart_id, expected_version=expected_version, from_id=from_id, to_id=to_id, label=label, condition=condition, actor="ai")


@tool
def tool_update_edge(flowchart_id: str, expected_version: int, edge_id: str, fields: dict[str, Any]) -> dict[str, Any]:
    """Update edge label, endpoints, or structured condition atomically."""
    return ft.update_edge(flowchart_id=flowchart_id, expected_version=expected_version, edge_id=edge_id, actor="ai", **fields)


@tool
def tool_delete_edge(flowchart_id: str, expected_version: int, edge_id: str) -> dict[str, Any]:
    """Delete an edge atomically (rejected if any node becomes unreachable or decision loses 2 labelled paths)."""
    return ft.delete_edge(flowchart_id=flowchart_id, expected_version=expected_version, edge_id=edge_id, actor="ai")


@tool
def tool_add_test(flowchart_id: str, expected_version: int, test: dict[str, Any]) -> dict[str, Any]:
    """Attach a structured test case (typed inputs + expected outcome) to a flowchart."""
    return ft.add_test(flowchart_id=flowchart_id, expected_version=expected_version, test=test, actor="ai")


@tool
def tool_run_test(flowchart_id: str, test_id: str | None = None, is_admin: bool = True) -> dict[str, Any]:
    """Deterministically execute structured tests in Python (no eval, no LLM)."""
    return ft.run_test(flowchart_id=flowchart_id, test_id=test_id, is_admin=is_admin)


FLOWCHART_LANGGRAPH_TOOLS = [
    tool_create_flowchart,
    tool_get_flowchart,
    tool_add_node,
    tool_update_node,
    tool_delete_node,
    tool_connect_nodes,
    tool_update_edge,
    tool_delete_edge,
    tool_add_test,
    tool_run_test,
]
