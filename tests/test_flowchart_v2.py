import pytest

from app.flowchart_tools import (
    FlowchartValidationError,
    run_flowchart_test,
    validate_graph,
    verify_quote_in_policy,
)


def _base_valid_graph():
    return {
        "nodes": [
            {"id": "n1", "type": "start", "label": "Start", "origin": "user_defined", "position": {"x": 0, "y": 0}},
            {"id": "n2", "type": "decision", "label": "Days > 3?", "origin": "policy", "source_file": "hr_leave_policy.md", "position": {"x": 0, "y": 150}},
            {"id": "n3", "type": "approval", "label": "Manager approval", "origin": "user_defined", "position": {"x": -180, "y": 320}},
            {"id": "n4", "type": "end", "label": "Approved", "origin": "user_defined", "position": {"x": 0, "y": 480}},
        ],
        "edges": [
            {"id": "e1", "from": "n1", "to": "n2", "label": ""},
            {"id": "e2", "from": "n2", "to": "n3", "label": "Yes (>3)", "condition": {"field": "sick_days", "op": ">", "value": 3}},
            {"id": "e3", "from": "n2", "to": "n4", "label": "No (<=3)", "is_default": True},
            {"id": "e4", "from": "n3", "to": "n4", "label": "Approved"},
        ],
    }


def test_unreachable_node_rejected():
    g = _base_valid_graph()
    g["nodes"].append({"id": "n_orphan", "type": "step", "label": "Floating", "position": {"x": 400, "y": 200}})
    with pytest.raises(FlowchartValidationError, match="Unreachable"):
        validate_graph(g)


def test_decision_requires_two_labelled_paths():
    g = _base_valid_graph()
    # Blank out label on e3 -> decision only has 1 labelled path
    g["edges"][2]["label"] = ""
    with pytest.raises(FlowchartValidationError, match="at least 2 outgoing labelled paths"):
        validate_graph(g)

    # Remove e3 completely -> decision only has 1 path
    g2 = _base_valid_graph()
    g2["edges"] = [e for e in g2["edges"] if e["id"] != "e3"]
    with pytest.raises(FlowchartValidationError, match="at least 2 outgoing labelled paths"):
        validate_graph(g2)


def test_is_default_edge_used_as_fallback():
    g = _base_valid_graph()
    res = run_flowchart_test(g, {"id": "t_def", "name": "2 days default", "inputs": {"sick_days": 2}, "expected_end_node_id": "n4"})
    assert res["passed"] is True
    assert res["path_nodes"] == ["n1", "n2", "n4"]

    res_hi = run_flowchart_test(g, {"id": "t_hi", "name": "5 days", "inputs": {"sick_days": 5}, "expected_contains_node_id": "n3"})
    assert res_hi["passed"] is True
    assert res_hi["path_nodes"] == ["n1", "n2", "n3", "n4"]


def test_verify_quote_in_policy_exact_and_invented():
    # Real sentence from data/policies/it_security_policy.md (with markdown bold removed)
    assert verify_quote_in_policy(
        "it_security_policy.md",
        "Lost or stolen devices must be reported to IT Helpdesk within 2 hours so remote wipe can be triggered.",
    ) is True

    # Invented / hallucinated sentence must return False!
    assert verify_quote_in_policy(
        "it_security_policy.md",
        "Lost laptops require VP signature within 15 minutes and a $200 fee.",
    ) is False

    # Missing file returns False
    assert verify_quote_in_policy("nonexistent.md", "Anything at all here.") is False
