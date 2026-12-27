import pytest

from app.flowchart_tools import (
    FlowchartValidationError,
    apply_ops_in_memory,
    evaluate_condition,
    graph_to_mermaid,
    run_flowchart_test,
    validate_condition_dict,
    validate_graph,
)


def _sick_leave_graph():
    return {
        "nodes": [
            {"id": "n1", "type": "start", "label": "Sick leave request", "note": "", "origin": "policy", "source_ref": "hr_leave_policy.md (2. Sick Leave)", "position": {"x": 400, "y": 40}},
            {"id": "n2", "type": "decision", "label": "More than 3 consecutive days?", "note": "", "origin": "policy", "source_ref": "hr_leave_policy.md (2. Sick Leave)", "position": {"x": 400, "y": 190}},
            {"id": "n3", "type": "step", "label": "Submit medical certificate", "note": "Required above 3 days", "origin": "policy", "source_ref": "hr_leave_policy.md (2. Sick Leave)", "position": {"x": 220, "y": 340}},
            {"id": "n4", "type": "end", "label": "Approved", "note": "", "origin": "user_defined", "source_ref": "", "position": {"x": 400, "y": 500}},
        ],
        "edges": [
            {"id": "e1", "from": "n1", "to": "n2", "label": "", "condition": None},
            {"id": "e2", "from": "n2", "to": "n3", "label": "> 3 days", "condition": {"field": "sick_days", "op": ">", "value": 3}},
            {"id": "e3", "from": "n2", "to": "n4", "label": "<= 3 days", "condition": {"op": "always"}},
            {"id": "e4", "from": "n3", "to": "n4", "label": "Submitted", "condition": None},
        ],
    }


def test_validate_graph_accepts_valid_sick_leave():
    g = validate_graph(_sick_leave_graph())
    assert len(g["nodes"]) == 4
    assert len(g["edges"]) == 4


def test_validate_graph_rejects_duplicate_ids():
    g = _sick_leave_graph()
    g["nodes"].append({"id": "n2", "type": "step", "label": "Dup", "position": {"x": 0, "y": 0}})
    with pytest.raises(FlowchartValidationError, match="Duplicate node id"):
        validate_graph(g)


def test_validate_graph_rejects_broken_link():
    g = _sick_leave_graph()
    g["edges"].append({"id": "e9", "from": "n1", "to": "missing_node", "label": ""})
    with pytest.raises(FlowchartValidationError, match="Broken link"):
        validate_graph(g)


def test_validate_graph_requires_one_start_and_one_end():
    no_start = _sick_leave_graph()
    no_start["nodes"][0]["type"] = "step"
    with pytest.raises(FlowchartValidationError, match="exactly 1 'start'"):
        validate_graph(no_start)

    two_starts = _sick_leave_graph()
    two_starts["nodes"].append({"id": "n_s2", "type": "start", "label": "Second start"})
    with pytest.raises(FlowchartValidationError, match="exactly 1 'start'"):
        validate_graph(two_starts)

    no_end = _sick_leave_graph()
    no_end["nodes"][3]["type"] = "step"
    with pytest.raises(FlowchartValidationError, match="at least 1 'end'"):
        validate_graph(no_end)


def test_validate_graph_rejects_self_loop():
    g = _sick_leave_graph()
    g["edges"].append({"id": "e_loop", "from": "n2", "to": "n2", "label": "bad"})
    with pytest.raises(FlowchartValidationError, match="Self-loop"):
        validate_graph(g)


def test_patch_batch_is_atomic_on_invalid_op():
    g = _sick_leave_graph()
    # First op is valid, second deletes the only start node -> entire batch rejected!
    with pytest.raises(FlowchartValidationError):
        apply_ops_in_memory(g, [], [
            {"tool": "add_node", "node": {"id": "n_mgr", "type": "approval", "label": "Manager approval"}},
            {"tool": "delete_node", "node_id": "n1"},
        ])
    assert len(g["nodes"]) == 4  # original untouched


def test_patch_preserves_manual_positions():
    g = _sick_leave_graph()
    g["nodes"][2]["position"] = {"x": 777.0, "y": 333.0}  # user dragged n3 here

    new_g, _, applied = apply_ops_in_memory(g, [], [
        {"tool": "add_node", "node": {"id": "n5", "type": "approval", "label": "Manager approval"}, "after_node_id": "n3"},
        {"tool": "update_node", "node_id": "n3", "label": "Upload medical cert"},
        {"tool": "connect_nodes", "edge_id": "e5", "from_id": "n3", "to_id": "n5", "label": ""},
        {"tool": "connect_nodes", "edge_id": "e6", "from_id": "n5", "to_id": "n4", "label": "Approved"},
    ])
    assert len(applied) == 4
    by_id = {n["id"]: n for n in new_g["nodes"]}
    assert by_id["n3"]["position"] == {"x": 777.0, "y": 333.0}
    assert by_id["n3"]["label"] == "Upload medical cert"
    assert by_id["n1"]["position"] == {"x": 400.0, "y": 40.0}


def test_delete_node_reconnects_middle_step():
    g = _sick_leave_graph()
    new_g, _, _ = apply_ops_in_memory(g, [], [{"tool": "delete_node", "node_id": "n3", "reconnect": True}])
    ids = {n["id"] for n in new_g["nodes"]}
    assert "n3" not in ids
    assert any(e["from"] == "n2" and e["to"] == "n4" for e in new_g["edges"])


def test_mermaid_generated_from_json_with_distinct_shapes():
    mmd = graph_to_mermaid(_sick_leave_graph())
    assert "flowchart TD" in mmd
    assert 'n1(["Sick leave request"])' in mmd
    assert 'n2{"More than 3 consecutive days?"}' in mmd
    assert 'n3["Submit medical certificate"]' in mmd
    assert 'n4((("Approved")))' in mmd
    assert 'n2 -->|"> 3 days"| n3' in mmd


def test_condition_evaluator_structured_no_eval():
    assert evaluate_condition({"field": "sick_days", "op": ">", "value": 3}, {"sick_days": 4}) is True
    assert evaluate_condition({"field": "sick_days", "op": ">", "value": 3}, {"sick_days": 3}) is False
    assert evaluate_condition(
        {"logic": "and", "rules": [{"field": "sick_days", "op": ">", "value": 3}, {"field": "leave_type", "op": "==", "value": "sick"}]},
        {"sick_days": 4, "leave_type": "sick"},
    ) is True
    with pytest.raises(FlowchartValidationError):
        validate_condition_dict("sick_days > 3")  # strings strictly forbidden
    with pytest.raises(FlowchartValidationError):
        validate_condition_dict({"field": "x", "op": "eval", "value": "1"})


def test_run_flowchart_test_sick_leave_branches():
    g = _sick_leave_graph()
    res_4 = run_flowchart_test(g, {
        "id": "t1", "name": "Sick leave = 4 days",
        "inputs": {"sick_days": 4},
        "expected_contains_node_id": "n3",
        "expected_end_node_id": "n4",
    })
    assert res_4["passed"] is True
    assert res_4["path_nodes"] == ["n1", "n2", "n3", "n4"]

    res_2 = run_flowchart_test(g, {
        "id": "t2", "name": "Sick leave = 2 days",
        "inputs": {"sick_days": 2},
        "expected_end_node_id": "n4",
    })
    assert res_2["passed"] is True
    assert res_2["path_nodes"] == ["n1", "n2", "n4"]

    res_fail = run_flowchart_test(g, {
        "id": "t3", "name": "Wrong expectation",
        "inputs": {"sick_days": 2},
        "expected_contains_node_id": "n3",
    })
    assert res_fail["passed"] is False


def test_run_flowchart_test_detects_cycle():
    g = _sick_leave_graph()
    g["edges"].append({"id": "e_back", "from": "n3", "to": "n2", "label": "Retry", "condition": {"op": "always"}})
    # Remove e4 so n3 loops back to n2
    g["edges"] = [e for e in g["edges"] if e["id"] != "e4"]
    res = run_flowchart_test(g, {"id": "tc", "name": "Cycle", "inputs": {"sick_days": 4}})
    assert res["passed"] is False
    assert "Cycle detected" in res["reason"]
