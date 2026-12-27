import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Background,
  Controls,
  MarkerType,
  MiniMap,
  ReactFlow,
  ReactFlowProvider,
  addEdge,
  applyEdgeChanges,
  applyNodeChanges,
  useReactFlow,
} from "@xyflow/react";
import { studioApi } from "./api.js";
import VoiceExplainer from "./components/VoiceExplainer.jsx";
import { downloadJson, downloadMermaid, downloadPng, downloadSvg } from "./exportUtils.js";
import { NODE_TYPES } from "./nodes/CustomNodes.jsx";
import { applyDagreLayout } from "./utils/dagreLayout.js";

function graphToFlow(graph) {
  const nodes = (graph?.nodes || []).map((n) => ({
    id: n.id,
    type: n.type || "step",
    position: { x: Number(n.position?.x || 0), y: Number(n.position?.y || 0) },
    data: {
      label: n.label || "",
      note: n.note || "",
      origin: n.origin || "user_defined",
      source_ref: n.source_ref || "",
      source_file: n.source_file || "",
      section: n.section || "",
      supporting_quote: n.supporting_quote || "",
      quote_verified: n.quote_verified ?? null,
    },
  }));
  const edges = (graph?.edges || []).map((e) => ({
    id: e.id,
    source: e.from,
    target: e.to,
    label: e.label || "",
    type: "smoothstep",
    labelStyle: { fontSize: 11, fontWeight: 600, fill: "#475467" },
    labelBgStyle: { fill: "#ffffff", fillOpacity: 0.96 },
    labelBgPadding: [6, 3],
    labelBgBorderRadius: 6,
    markerEnd: { type: MarkerType.ArrowClosed, color: "#667085" },
    style: { stroke: "#667085", strokeWidth: 1.7 },
    data: { condition: e.condition || null },
  }));
  return { nodes, edges };
}

function flowToGraph(nodes, edges) {
  return {
    nodes: nodes.map((n) => ({
      id: n.id,
      type: n.type || "step",
      label: (n.data?.label || "Step").trim() || "Step",
      note: n.data?.note || "",
      origin: n.data?.origin || "user_defined",
      source_ref: n.data?.source_ref || "",
      source_file: n.data?.source_file || "",
      section: n.data?.section || "",
      supporting_quote: n.data?.supporting_quote || "",
      quote_verified: n.data?.quote_verified ?? null,
      position: {
        x: Math.round((n.position?.x || 0) * 10) / 10,
        y: Math.round((n.position?.y || 0) * 10) / 10,
      },
    })),
    edges: edges.map((e) => ({
      id: e.id,
      from: e.source,
      to: e.target,
      label: e.label || "",
      condition: e.data?.condition || null,
      is_default: Boolean(e.data?.is_default),
    })),
  };
}

function cloneSnap(nodes, edges) {
  return JSON.parse(JSON.stringify({ nodes, edges }));
}

function StudioInner() {
  const { fitView } = useReactFlow();

  const [authError, setAuthError] = useState(false);
  const [perms, setPerms] = useState(null);
  const [loading, setLoading] = useState(true);
  const [flowcharts, setFlowcharts] = useState([]);
  const [active, setActive] = useState(null);
  const [title, setTitle] = useState("");
  const [nodes, setNodes] = useState([]);
  const [edges, setEdges] = useState([]);
  const [dirty, setDirty] = useState(false);

  const [selectedNodeId, setSelectedNodeId] = useState(null);
  const [selectedEdgeId, setSelectedEdgeId] = useState(null);
  const [viewMode, setViewMode] = useState("visual"); // visual | mermaid
  const [wireframe, setWireframe] = useState(false);
  const [exportOpen, setExportOpen] = useState(false);
  const [voiceOpen, setVoiceOpen] = useState(false);
  const [verOpen, setVerOpen] = useState(false);
  const [versionsList, setVersionsList] = useState([]);
  const [aiTab, setAiTab] = useState("plan"); // plan | edit

  // Undo / redo history stack
  const [past, setPast] = useState([]);
  const [future, setFuture] = useState([]);

  // Alerts
  const [saving, setSaving] = useState(false);
  const [banner, setBanner] = useState(null); // {kind, text, conflict?}

  // AI Plan -> Confirm state
  const [planInput, setPlanInput] = useState("");
  const [planBusy, setPlanBusy] = useState(false);
  const [planDraft, setPlanDraft] = useState(null);
  const [clarifyInput, setClarifyInput] = useState("");
  const [confirmBusy, setConfirmBusy] = useState(false);

  // AI Patch state
  const [editInput, setEditInput] = useState("");
  const [editBusy, setEditBusy] = useState(false);
  const [aiLog, setAiLog] = useState([]);

  // Phase 3: Test Runner state (highlights never mutate saved JSON graph)
  const [testResults, setTestResults] = useState({}); // test_id -> result
  const [activeTestId, setActiveTestId] = useState(null);
  const [testsBusy, setTestsBusy] = useState(false);
  const [newTestName, setNewTestName] = useState("");
  const [newTestInputs, setNewTestInputs] = useState("sick_days=4");
  const [newTestExpEnd, setNewTestExpEnd] = useState("");
  const [newTestExpText, setNewTestExpText] = useState("");
  const [addTestBusy, setAddTestBusy] = useState(false);

  const canEdit = Boolean(perms?.can_edit);
  const dragChangedRef = useRef(false);

  const applyActiveFlow = useCallback((fc, doFit = true) => {
    setActive(fc);
    setTitle(fc.title || "Flowchart");
    const rf = graphToFlow(fc.graph);
    setNodes(rf.nodes);
    setEdges(rf.edges);
    setPast([]);
    setFuture([]);
    setDirty(false);
    setSelectedNodeId(null);
    setSelectedEdgeId(null);
    setBanner(null);
    setTestResults({});
    setActiveTestId(null);
    if (doFit) {
      setTimeout(() => fitView({ padding: 0.22, duration: 250 }), 60);
    }
  }, [fitView]);

  const loadAll = useCallback(async (selectId = null) => {
    setLoading(true);
    try {
      const p = await studioApi.permissions();
      setPerms(p);
      setAuthError(false);
      const listRes = await studioApi.list();
      const items = listRes.flowcharts || [];
      setFlowcharts(items);
      if (selectId) {
        const found = items.find((x) => x.flowchart_id === selectId);
        if (found) applyActiveFlow(found, true);
      } else if (items.length > 0 && !active) {
        applyActiveFlow(items[0], true);
      }
      if (!p.can_edit) setAiTab("edit");
    } catch (err) {
      if (err.status === 401) {
        setAuthError(true);
      } else {
        setBanner({ kind: "err", text: err.message });
      }
    } finally {
      setLoading(false);
    }
  }, [active, applyActiveFlow]);

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const reqId = params.get("id");
    const reqMode = params.get("mode");
    const p = params.get("prompt");
    loadAll(reqId || null).then(() => {
      if (reqMode === "voice") setVoiceOpen(true);
    });
    if (p) {
      setPlanInput(p);
      setAiTab("plan");
    }
    const closeMenu = () => setExportOpen(false);
    window.addEventListener("click", closeMenu);
    return () => window.removeEventListener("click", closeMenu);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const pushHistory = useCallback(() => {
    setPast((p) => [...p.slice(-24), cloneSnap(nodes, edges)]);
    setFuture([]);
  }, [nodes, edges]);

  const handleUndo = useCallback(() => {
    if (!canEdit || past.length === 0) return;
    const prev = past[past.length - 1];
    setFuture((f) => [cloneSnap(nodes, edges), ...f]);
    setPast((p) => p.slice(0, -1));
    setNodes(prev.nodes);
    setEdges(prev.edges);
    setDirty(true);
  }, [canEdit, past, nodes, edges]);

  const handleRedo = useCallback(() => {
    if (!canEdit || future.length === 0) return;
    const nxt = future[0];
    setPast((p) => [...p, cloneSnap(nodes, edges)]);
    setFuture((f) => f.slice(1));
    setNodes(nxt.nodes);
    setEdges(nxt.edges);
    setDirty(true);
  }, [canEdit, future, nodes, edges]);

  useEffect(() => {
    const onKey = (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "z" && e.target.tagName !== "INPUT" && e.target.tagName !== "TEXTAREA") {
        e.preventDefault();
        if (e.shiftKey) handleRedo();
        else handleUndo();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [handleUndo, handleRedo]);

  const onNodesChange = useCallback(
    (changes) => {
      if (!canEdit) return;
      if (changes.some((c) => c.type === "position" && c.dragging)) {
        dragChangedRef.current = true;
      }
      setNodes((nds) => applyNodeChanges(changes, nds));
    },
    [canEdit]
  );

  const onNodeDragStart = useCallback(() => {
    if (!canEdit) return;
    pushHistory();
  }, [canEdit, pushHistory]);

  const onNodeDragStop = useCallback(() => {
    if (!canEdit) return;
    if (dragChangedRef.current) {
      dragChangedRef.current = false;
      setDirty(true);
    }
  }, [canEdit]);

  const onEdgesChange = useCallback(
    (changes) => {
      if (!canEdit) return;
      if (changes.some((c) => c.type === "remove")) {
        pushHistory();
        setDirty(true);
      }
      setEdges((eds) => applyEdgeChanges(changes, eds));
    },
    [canEdit, pushHistory]
  );

  const onConnect = useCallback(
    (params) => {
      if (!canEdit) return;
      if (params.source === params.target) return;
      pushHistory();
      const newEdge = {
        ...params,
        id: `e_${Date.now().toString(36)}`,
        type: "smoothstep",
        label: "",
        markerEnd: { type: MarkerType.ArrowClosed, color: "#667085" },
        style: { stroke: "#667085", strokeWidth: 1.7 },
        data: { condition: null },
      };
      setEdges((eds) => addEdge(newEdge, eds));
      setDirty(true);
    },
    [canEdit, pushHistory]
  );

  const saveCanvas = useCallback(async (summary = "Saved canvas edits") => {
    if (!active || !canEdit) return null;
    setSaving(true);
    setBanner(null);
    try {
      const res = await studioApi.save(active.flowchart_id, {
        expected_version: active.version,
        title,
        graph: flowToGraph(nodes, edges),
        summary,
      });
      const updated = res.flowchart;
      setActive(updated);
      setFlowcharts((list) => list.map((x) => (x.flowchart_id === updated.flowchart_id ? updated : x)));
      setDirty(false);
      setBanner({ kind: "info", text: `Saved version v${updated.version}.` });
      return updated;
    } catch (err) {
      if (err.status === 409) {
        setBanner({ kind: "warn", text: err.message, conflict: true });
      } else {
        setBanner({ kind: "err", text: err.message });
      }
      return null;
    } finally {
      setSaving(false);
    }
  }, [active, canEdit, title, nodes, edges]);

  const reloadActive = useCallback(async () => {
    if (!active) return;
    try {
      const res = await studioApi.get(active.flowchart_id);
      applyActiveFlow(res.flowchart, false);
      setBanner({ kind: "info", text: `Reloaded v${res.flowchart.version}.` });
    } catch (err) {
      setBanner({ kind: "err", text: err.message });
    }
  }, [active, applyActiveFlow]);

  const addBlock = (type) => {
    if (!canEdit) return;
    if (!active) {
      setBanner({ kind: "warn", text: "Create or select a flowchart first." });
      return;
    }
    pushHistory();
    const id = `n_${Date.now().toString(36).slice(-5)}`;
    const maxY = nodes.reduce((m, n) => Math.max(m, n.position?.y || 0), 0);
    const labelMap = {
      start: "Start",
      step: "New step",
      decision: "Check condition?",
      approval: "Manager approval",
      end: "Done",
    };
    const newNode = {
      id,
      type,
      position: { x: 320, y: maxY + 150 },
      data: { label: labelMap[type] || "Step", note: "", origin: "user_defined", source_ref: "" },
    };
    setNodes((nds) => [...nds, newNode]);
    setSelectedNodeId(id);
    setSelectedEdgeId(null);
    setDirty(true);
  };

  const selectedNode = useMemo(() => nodes.find((n) => n.id === selectedNodeId) || null, [nodes, selectedNodeId]);
  const selectedEdge = useMemo(() => edges.find((e) => e.id === selectedEdgeId) || null, [edges, selectedEdgeId]);

  const updateSelectedNode = (field, val) => {
    if (!selectedNodeId || !canEdit) return;
    setNodes((nds) =>
      nds.map((n) => (n.id === selectedNodeId ? { ...n, data: { ...n.data, [field]: val } } : n))
    );
    setDirty(true);
  };

  const deleteSelectedNode = () => {
    if (!selectedNodeId || !canEdit) return;
    pushHistory();
    setNodes((nds) => nds.filter((n) => n.id !== selectedNodeId));
    setEdges((eds) => eds.filter((e) => e.source !== selectedNodeId && e.target !== selectedNodeId));
    setSelectedNodeId(null);
    setDirty(true);
  };

  const updateSelectedEdgeLabel = (val) => {
    if (!selectedEdgeId || !canEdit) return;
    setEdges((eds) => eds.map((e) => (e.id === selectedEdgeId ? { ...e, label: val } : e)));
    setDirty(true);
  };

  const updateSelectedEdgeCondition = (patch) => {
    if (!selectedEdgeId || !canEdit) return;
    setEdges((eds) =>
      eds.map((e) => {
        if (e.id !== selectedEdgeId) return e;
        const cur = e.data?.condition || { field: "", op: "always", value: "" };
        const next = { ...cur, ...patch };
        if (next.op === "always") {
          return { ...e, data: { ...e.data, condition: { op: "always" } } };
        }
        return { ...e, data: { ...e.data, condition: next } };
      })
    );
    setDirty(true);
  };

  const parseInputsText = (txt) => {
    const obj = {};
    String(txt || "")
      .split(/[\n,;]+/)
      .map((s) => s.trim())
      .filter(Boolean)
      .forEach((pair) => {
        const idx = pair.indexOf("=");
        if (idx <= 0) return;
        const k = pair.slice(0, idx).trim();
        const raw = pair.slice(idx + 1).trim();
        if (raw === "true") obj[k] = true;
        else if (raw === "false") obj[k] = false;
        else if (/^-?\d+(\.\d+)?$/.test(raw)) obj[k] = Number(raw);
        else obj[k] = raw.replace(/^["']|["']$/g, "");
      });
    return obj;
  };

  const handleAddTest = async (ev) => {
    ev.preventDefault();
    if (!active || !canEdit || !newTestName.trim()) return;
    setAddTestBusy(true);
    try {
      let target = active;
      if (dirty) {
        const saved = await saveCanvas("Saved before adding test");
        if (!saved) { setAddTestBusy(false); return; }
        target = saved;
      }
      const res = await studioApi.addTest(target.flowchart_id, target.version, {
        name: newTestName.trim(),
        inputs: parseInputsText(newTestInputs),
        expected_end_node_id: newTestExpEnd,
        expected_text: newTestExpText.trim(),
      });
      setActive(res.flowchart);
      setFlowcharts((l) => l.map((x) => (x.flowchart_id === res.flowchart.flowchart_id ? res.flowchart : x)));
      setNewTestName("");
      setNewTestExpText("");
      setBanner({ kind: "info", text: `Added test case (v${res.flowchart.version}).` });
    } catch (err) {
      if (err.status === 409) setBanner({ kind: "warn", text: err.message, conflict: true });
      else setBanner({ kind: "err", text: err.message });
    } finally {
      setAddTestBusy(false);
    }
  };

  const handleRunTests = async (testId = null) => {
    if (!active) return;
    setTestsBusy(true);
    try {
      if (dirty && canEdit) {
        const saved = await saveCanvas("Saved before running tests");
        if (!saved) { setTestsBusy(false); return; }
      }
      const res = await studioApi.runTests(active.flowchart_id, testId);
      const map = { ...testResults };
      (res.results || []).forEach((r) => { map[r.test_id] = r; });
      setTestResults(map);
      if (testId) setActiveTestId(testId);
      else if (res.results && res.results.length > 0) setActiveTestId(res.results[0].test_id);
      setBanner({
        kind: res.passed_count === res.total ? "info" : "warn",
        text: `Tests: ${res.passed_count}/${res.total} passed (evaluated deterministically in Python — no eval, no LLM).`,
      });
    } catch (err) {
      setBanner({ kind: "err", text: err.message });
    } finally {
      setTestsBusy(false);
    }
  };

  const displayNodes = useMemo(() => {
    const res = activeTestId ? testResults[activeTestId] : null;
    if (!res) return nodes;
    const hit = new Set(res.path_nodes || []);
    return nodes.map((n) => ({
      ...n,
      data: { ...n.data, testState: hit.has(n.id) ? (res.passed ? "pass" : "fail") : "dim" },
    }));
  }, [nodes, activeTestId, testResults]);

  const displayEdges = useMemo(() => {
    const res = activeTestId ? testResults[activeTestId] : null;
    if (!res) return edges;
    const hit = new Set(res.path_edges || []);
    const color = res.passed ? "#12945A" : "#D13B3B";
    return edges.map((e) =>
      hit.has(e.id)
        ? {
            ...e,
            animated: true,
            style: { stroke: color, strokeWidth: 2.8 },
            markerEnd: { type: MarkerType.ArrowClosed, color },
          }
        : { ...e, style: { stroke: "#cbd5e1", strokeWidth: 1.2, opacity: 0.45 } }
    );
  }, [edges, activeTestId, testResults]);

  const deleteSelectedEdge = () => {
    if (!selectedEdgeId || !canEdit) return;
    pushHistory();
    setEdges((eds) => eds.filter((e) => e.id !== selectedEdgeId));
    setSelectedEdgeId(null);
    setDirty(true);
  };

  const togglePublish = async () => {
    if (!active || !canEdit) return;
    const next = active.status === "published" ? "draft" : "published";
    try {
      const res = await studioApi.publish(active.flowchart_id, next);
      setActive((a) => ({ ...a, status: res.flowchart.status }));
      setFlowcharts((list) =>
        list.map((x) => (x.flowchart_id === active.flowchart_id ? { ...x, status: res.flowchart.status } : x))
      );
      setBanner({ kind: "info", text: `Flowchart marked as ${next}.` });
    } catch (err) {
      setBanner({ kind: "err", text: err.message });
    }
  };

  const createFromPolicyPrompt = async () => {
    if (!canEdit) return;
    const topic = prompt("Create flowchart strictly from policy (e.g. 'lost laptop' or 'it_security_policy.md'):", "lost laptop");
    if (!topic || !topic.trim()) return;
    setBanner({ kind: "info", text: `Reading full policy file & verifying supporting quotes for "${topic.trim()}"...` });
    try {
      const cat = /leave|sick|annual|holiday|parental/i.test(topic) ? "HR" : "IT";
      const res = await studioApi.fromPolicy(topic.trim(), "", cat);
      const fc = res.flowchart;
      setFlowcharts((l) => [fc, ...l]);
      applyActiveFlow(fc, true);
      const q = res.quote_verification || { verified: 0, flagged: 0 };
      setBanner({
        kind: q.flagged > 0 ? "warn" : "info",
        text: `Created "${fc.title}" from ${fc.source_policy}. Quotes: ${q.verified} verified, ${q.flagged} flagged.`,
      });
    } catch (err) {
      setBanner({ kind: "err", text: err.message });
    }
  };

  const createBlank = async () => {
    if (!canEdit) return;
    try {
      const res = await studioApi.create({
        title: "New Process Flow",
        category: "Process",
        graph: {
          nodes: [
            { id: "n1", type: "start", label: "Request started", note: "", origin: "user_defined", position: { x: 320, y: 40 } },
            { id: "n2", type: "step", label: "Review request", note: "", origin: "user_defined", position: { x: 320, y: 190 } },
            { id: "n3", type: "end", label: "Completed", note: "", origin: "user_defined", position: { x: 320, y: 340 } },
          ],
          edges: [
            { id: "e1", from: "n1", to: "n2", label: "" },
            { id: "e2", from: "n2", to: "n3", label: "" },
          ],
        },
      });
      setFlowcharts((l) => [res.flowchart, ...l]);
      applyActiveFlow(res.flowchart, true);
      setAiTab("edit");
    } catch (err) {
      setBanner({ kind: "err", text: err.message });
    }
  };

  // Phase 1: AI Plan (does NOT create chart yet)
  const handleRunPlan = async () => {
    const desc = planInput.trim();
    if (!desc || !canEdit) return;
    setPlanBusy(true);
    setPlanDraft(null);
    setBanner(null);
    try {
      const res = await studioApi.plan(desc);
      setPlanDraft({ description: desc, ...res.plan });
      setClarifyInput("");
    } catch (err) {
      setBanner({ kind: "err", text: err.message });
    } finally {
      setPlanBusy(false);
    }
  };

  const handleConfirmCreate = async () => {
    if (!planDraft || !canEdit) return;
    setConfirmBusy(true);
    setBanner(null);
    try {
      const res = await studioApi.confirm({
        description: planDraft.description,
        title: planDraft.suggested_title,
        category: planDraft.category || "Process",
        clarifications: clarifyInput.trim(),
        plan: planDraft,
      });
      const fc = res.flowchart;
      setFlowcharts((l) => [fc, ...l]);
      applyActiveFlow(fc, true);
      setPlanDraft(null);
      setPlanInput("");
      setClarifyInput("");
      setAiTab("edit");
      setAiLog([
        {
          role: "ai",
          text: `Created "${fc.title}" (v${fc.version}) with ${fc.graph.nodes.length} blocks.`,
          usage: res.token_usage,
        },
      ]);
    } catch (err) {
      setBanner({ kind: "err", text: err.message });
    } finally {
      setConfirmBusy(false);
    }
  };

  // Phase 2: AI Patch Edit (preserves dragged positions & saves dirty canvas first!)
  const handleRunPatch = async () => {
    const instr = editInput.trim();
    if (!instr || !active || !canEdit) return;
    setEditBusy(true);
    setAiLog((l) => [...l, { role: "user", text: instr }]);
    setEditInput("");
    try {
      let target = active;
      if (dirty) {
        const saved = await saveCanvas("Saved manual changes before AI patch");
        if (!saved) {
          setEditBusy(false);
          return;
        }
        target = saved;
      }
      const res = await studioApi.patch(target.flowchart_id, {
        expected_version: target.version,
        instruction: instr,
      });
      const updated = res.flowchart;
      setActive(updated);
      setFlowcharts((l) => l.map((x) => (x.flowchart_id === updated.flowchart_id ? updated : x)));
      const rf = graphToFlow(updated.graph);
      setNodes(rf.nodes);
      setEdges(rf.edges);
      setDirty(false);
      setAiLog((l) => [
        ...l,
        {
          role: "ai",
          text: `Applied ${(res.applied_ops || []).length} patch op(s) → v${updated.version}: ${(res.applied_ops || []).join(", ")}`,
          usage: res.token_usage,
        },
      ]);
    } catch (err) {
      if (err.status === 409) {
        setBanner({ kind: "warn", text: err.message, conflict: true });
      }
      setAiLog((l) => [...l, { role: "error", text: err.message }]);
    } finally {
      setEditBusy(false);
    }
  };

  const copyMermaid = () => {
    if (!active?.mermaid_code) return;
    navigator.clipboard?.writeText(active.mermaid_code);
    setBanner({ kind: "info", text: "Mermaid code copied (read-only view generated from Postgres JSON)." });
  };

  if (authError) {
    return (
      <div className="signin-card">
        <h1>Sign in to Deskly</h1>
        <p>Please sign in via Demo Login on the main Deskly page to access Flowchart Studio.</p>
        <a href="/" className="btn primary" style={{ textDecoration: "none", display: "inline-flex" }}>
          Open Deskly Sign In
        </a>
      </div>
    );
  }

  const handleAutoLayout = () => {
    if (!canEdit || !active) return;
    pushHistory();
    const laid = applyDagreLayout(nodes, edges, "TB");
    setNodes(laid);
    setDirty(true);
    setTimeout(() => fitView({ padding: 0.22, duration: 300 }), 60);
    setBanner({ kind: "info", text: "Applied Dagre automatic layout. Click Save to keep positions." });
  };

  const openVersions = async () => {
    if (!active) return;
    try {
      const res = await studioApi.versions(active.flowchart_id);
      setVersionsList(res.versions || []);
      setVerOpen(true);
    } catch (err) {
      setBanner({ kind: "err", text: err.message });
    }
  };

  const handleRestoreVersion = async (ver) => {
    if (!active || !canEdit) return;
    try {
      const res = await studioApi.restore(active.flowchart_id, ver, active.version);
      applyActiveFlow(res.flowchart, true);
      setVerOpen(false);
      setBanner({ kind: "info", text: `Restored v${ver} as new draft v${res.flowchart.version}.` });
    } catch (err) {
      setBanner({ kind: "err", text: err.message });
    }
  };

  if (voiceOpen && active) {
    return <VoiceExplainer flowchart={active} onExit={() => setVoiceOpen(false)} />;
  }

  return (
    <div className={`studio-shell ${wireframe ? "wireframe" : ""}`}>
      <header className="studio-topbar">
        <div className="topbar-group">
          <a href="/" className="brand-link">&larr; Deskly</a>
          {active ? (
            <>
              <input
                className="title-input"
                value={title}
                disabled={!canEdit}
                onChange={(e) => { setTitle(e.target.value); setDirty(true); }}
              />
              <span className="version-pill">v{active.version}{dirty ? " *" : ""}</span>
              <span className={`status-badge ${active.status}`}>{active.status}</span>
            </>
          ) : (
            <strong style={{ fontSize: 15 }}>Flowchart Studio</strong>
          )}
        </div>

        <div className="topbar-group">
          <div className="seg" role="group" aria-label="View mode">
            <button className={viewMode === "visual" ? "active" : ""} onClick={() => setViewMode("visual")}>Visual</button>
            <button className={viewMode === "mermaid" ? "active" : ""} onClick={() => setViewMode("mermaid")}>Mermaid</button>
          </div>
          <div className="seg" role="group" aria-label="Style mode">
            <button className={!wireframe ? "active" : ""} onClick={() => setWireframe(false)}>Styled</button>
            <button className={wireframe ? "active" : ""} onClick={() => setWireframe(true)}>Wireframe</button>
          </div>
          {canEdit && (
            <>
              <button className="btn sm" onClick={handleUndo} disabled={past.length === 0} title="Undo (Ctrl+Z)">Undo</button>
              <button className="btn sm" onClick={handleRedo} disabled={future.length === 0} title="Redo (Ctrl+Shift+Z)">Redo</button>
            </>
          )}
          <button className="btn sm" onClick={() => fitView({ padding: 0.22, duration: 250 })} disabled={!active}>Fit</button>
          {active && (
            <button className="btn sm primary" onClick={() => setVoiceOpen(true)} title="Read-only voice walkthrough">
              Explain with voice
            </button>
          )}
          {canEdit && active && (
            <>
              <button className="btn sm" onClick={handleAutoLayout} title="Dagre automatic layout">Auto-layout</button>
              <button className="btn sm" onClick={openVersions} title="Version history">History</button>
            </>
          )}
          {active && (
            <div className="export-wrap" onClick={(e) => e.stopPropagation()}>
              <button className="btn sm" onClick={() => setExportOpen((o) => !o)}>Export &#9662;</button>
              {exportOpen && (
                <div className="export-menu">
                  <button onClick={() => { downloadPng({ ...active, graph: flowToGraph(nodes, edges) }, false); setExportOpen(false); }}>PNG (Styled)</button>
                  <button onClick={() => { downloadPng({ ...active, graph: flowToGraph(nodes, edges) }, true); setExportOpen(false); }}>PNG (Wireframe)</button>
                  <button onClick={() => { downloadSvg({ ...active, graph: flowToGraph(nodes, edges) }, wireframe); setExportOpen(false); }}>SVG Vector</button>
                  <button onClick={() => { setExportOpen(false); setTimeout(() => window.print(), 80); }}>Print / PDF</button>
                  <button onClick={() => { downloadMermaid(active); setExportOpen(false); }}>Mermaid (.md)</button>
                  <button onClick={() => { downloadJson({ ...active, graph: flowToGraph(nodes, edges) }); setExportOpen(false); }}>JSON Backup</button>
                </div>
              )}
            </div>
          )}
          {canEdit && active && (
            <>
              <button className="btn" onClick={togglePublish}>
                {active.status === "published" ? "Unpublish" : "Publish"}
              </button>
              <button className="btn primary" onClick={() => saveCanvas()} disabled={saving || !dirty}>
                {saving ? "Saving..." : "Save"}
              </button>
            </>
          )}
        </div>
      </header>

      <div className="studio-body">
        {/* LEFT RAIL */}
        <aside className="left-rail">
          <div>
            <div className="rail-section-title">
              <span>Flowcharts</span>
              {canEdit && (
                <span style={{ display: "inline-flex", gap: 4 }}>
                  <button className="btn sm" onClick={createFromPolicyPrompt} title="Create strictly from full policy doc">Policy</button>
                  <button className="btn sm" onClick={createBlank}>+ Blank</button>
                </span>
              )}
            </div>
            {loading ? (
              <div style={{ fontSize: 12, color: "var(--text-2)" }}>Loading...</div>
            ) : flowcharts.length === 0 ? (
              <div style={{ fontSize: 12, color: "var(--text-2)", lineHeight: 1.5 }}>
                {canEdit ? "No charts yet. Use AI Plan on the right or click + Blank." : "No published flowcharts yet."}
              </div>
            ) : (
              <div className="flow-list">
                {flowcharts.map((f) => (
                  <button
                    key={f.flowchart_id}
                    className={`flow-item ${active?.flowchart_id === f.flowchart_id ? "active" : ""}`}
                    onClick={() => applyActiveFlow(f, true)}
                  >
                    <div className="flow-item-title">{f.title}</div>
                    <div className="flow-item-meta">
                      <span>{f.category} · v{f.version}</span>
                      <span>{f.status}</span>
                    </div>
                  </button>
                ))}
              </div>
            )}
          </div>

          {canEdit && (
            <div>
              <div className="rail-section-title"><span>Add Block</span></div>
              <div className="add-grid">
                <button className="add-node-btn" onClick={() => addBlock("start")}>+ Start</button>
                <button className="add-node-btn" onClick={() => addBlock("step")}>+ Step</button>
                <button className="add-node-btn" onClick={() => addBlock("decision")}>+ Decision</button>
                <button className="add-node-btn" onClick={() => addBlock("approval")}>+ Approval</button>
                <button className="add-node-btn" onClick={() => addBlock("end")}>+ End</button>
              </div>
            </div>
          )}

          {active && (active.plan?.sources?.length > 0 || active.source_policy) && (
            <div>
              <div className="rail-section-title"><span>Policy Sources</span></div>
              <div>
                {(active.plan?.sources || []).length > 0
                  ? active.plan.sources.map((s, i) => (
                      <span key={i} className="source-chip">{s.source} · {s.section}</span>
                    ))
                  : <span className="source-chip">{active.source_policy}</span>}
              </div>
            </div>
          )}

          <div style={{ marginTop: "auto", fontSize: 11, color: "var(--text-2)", lineHeight: 1.45 }}>
            <div><strong>Signed in:</strong> {perms ? `${perms.full_name} (${perms.employee_id})` : "..."}</div>
            <div><strong>Access:</strong> {canEdit ? "Admin (edit & publish)" : "Employee (view published)"}</div>
            <div style={{ marginTop: 4 }}>Demo login RBAC is for evaluation only.</div>
          </div>
        </aside>

        {/* CENTER CANVAS / MERMAID */}
        <main className="center-pane">
          {banner && (
            <div className={`banner ${banner.kind}`}>
              <span>{banner.text}</span>
              <div style={{ display: "flex", gap: 6 }}>
                {banner.conflict && <button className="btn sm" onClick={reloadActive}>Reload latest</button>}
                <button className="btn sm" onClick={() => setBanner(null)}>Dismiss</button>
              </div>
            </div>
          )}

          {!canEdit && (
            <div className="banner info">
              <span>Read-only Employee view — only published flowcharts are shown. Click "Explain with voice" to hear a guided walkthrough.</span>
            </div>
          )}

          {canEdit && active?.has_unpublished_changes && (
            <div className="banner warn">
              <span>Draft v{active.version} has unpublished edits — Employees still see frozen published v{active.published_version}.</span>
              <button className="btn sm primary" onClick={togglePublish}>Republish</button>
            </div>
          )}

          {canEdit && active?.status === "needs_review" && (
            <div className="banner err">
              <span>Source policy changed after re-indexing — review quotes and republish when verified.</span>
              <button className="btn sm primary" onClick={togglePublish}>Approve &amp; Publish</button>
            </div>
          )}

          {!active ? (
            <div className="empty-state">
              <h2>Welcome to Flowchart Studio</h2>
              <p>
                {canEdit
                  ? "Describe an HR or IT process in the AI panel on the right. Deskly will search policies, ask 1 to 3 clarifying questions, and build the chart only after you confirm."
                  : "Published company workflows will appear on the left."}
              </p>
              {canEdit && <button className="btn primary" onClick={createBlank}>Create Blank Flowchart</button>}
            </div>
          ) : viewMode === "mermaid" ? (
            <div className="mermaid-wrap">
              <div className="mermaid-head">
                <div>
                  <strong style={{ fontSize: 15 }}>Mermaid Code (read-only)</strong>
                  <div style={{ fontSize: 12, color: "var(--text-2)" }}>
                    Generated deterministically from the canonical Postgres JSON graph.
                    {dirty && " Click Save to refresh from latest canvas edits."}
                  </div>
                </div>
                <button className="btn sm" onClick={copyMermaid}>Copy code</button>
              </div>
              <pre className="mermaid-pre">{active.mermaid_code || "flowchart TD"}</pre>
            </div>
          ) : (
            <div className="canvas-wrap">
              <ReactFlow
                nodes={displayNodes}
                edges={displayEdges}
                nodeTypes={NODE_TYPES}
                onNodesChange={onNodesChange}
                onEdgesChange={onEdgesChange}
                onConnect={onConnect}
                onNodeDragStart={onNodeDragStart}
                onNodeDragStop={onNodeDragStop}
                onNodeClick={(_, n) => { setSelectedNodeId(n.id); setSelectedEdgeId(null); }}
                onEdgeClick={(_, e) => { setSelectedEdgeId(e.id); setSelectedNodeId(null); }}
                onPaneClick={() => { setSelectedNodeId(null); setSelectedEdgeId(null); }}
                nodesDraggable={canEdit}
                nodesConnectable={canEdit}
                fitView
              >
                <Background color={wireframe ? "#e2e8f0" : "#dbe2ee"} variant={wireframe ? "lines" : "dots"} gap={wireframe ? 24 : 20} size={1} />
                <Controls />
                <MiniMap nodeStrokeWidth={2} zoomable pannable style={{ width: 120, height: 80 }} />
              </ReactFlow>
            </div>
          )}

          {/* Inspector Bar */}
          {canEdit && active && selectedNode && viewMode === "visual" && (
            <div className="inspector-bar">
              <strong style={{ fontSize: 12 }}>Block ({selectedNode.id}):</strong>
              <input
                value={selectedNode.data?.label || ""}
                placeholder="Label"
                style={{ width: 190 }}
                onChange={(e) => updateSelectedNode("label", e.target.value)}
              />
              <input
                value={selectedNode.data?.note || ""}
                placeholder="Note"
                style={{ width: 200 }}
                onChange={(e) => updateSelectedNode("note", e.target.value)}
              />
              <select
                value={selectedNode.data?.origin || "user_defined"}
                onChange={(e) => updateSelectedNode("origin", e.target.value)}
              >
                <option value="user_defined">User defined</option>
                <option value="policy">Policy</option>
              </select>
              <button className="btn sm danger" onClick={deleteSelectedNode}>Delete</button>
              {selectedNode.data?.origin === "policy" && (selectedNode.data?.supporting_quote || selectedNode.data?.source_file) && (
                <div className="quote-box">
                  <strong>{selectedNode.data.source_file || selectedNode.data.source_ref}</strong>
                  {selectedNode.data.section ? ` · ${selectedNode.data.section}` : ""}{" "}
                  {selectedNode.data.quote_verified === true && <span className="verify-badge ok">&#10003; Verified</span>}
                  {selectedNode.data.quote_verified === false && <span className="verify-badge warn">! Unverified quote</span>}
                  {selectedNode.data.supporting_quote && <div style={{ marginTop: 3 }}>"{selectedNode.data.supporting_quote}"</div>}
                </div>
              )}
            </div>
          )}

          {canEdit && active && selectedEdge && viewMode === "visual" && (
            <div className="inspector-bar">
              <strong style={{ fontSize: 12 }}>Edge ({selectedEdge.id}):</strong>
              <input
                value={selectedEdge.label || ""}
                placeholder="Label (e.g. > 3 days)"
                style={{ width: 145 }}
                onChange={(e) => updateSelectedEdgeLabel(e.target.value)}
              />
              <span style={{ fontSize: 12, color: "var(--text-2)" }}>Rule:</span>
              <input
                value={selectedEdge.data?.condition?.field || ""}
                placeholder="field (e.g. sick_days)"
                style={{ width: 130 }}
                disabled={(selectedEdge.data?.condition?.op || "always") === "always"}
                onChange={(e) => updateSelectedEdgeCondition({ field: e.target.value })}
              />
              <select
                value={selectedEdge.data?.condition?.op || "always"}
                onChange={(e) => updateSelectedEdgeCondition({ op: e.target.value })}
              >
                <option value="always">always (else)</option>
                <option value="==">==</option>
                <option value="!=">!=</option>
                <option value=">">&gt;</option>
                <option value=">=">&gt;=</option>
                <option value="<">&lt;</option>
                <option value="<=">&lt;=</option>
                <option value="contains">contains</option>
                <option value="exists">exists</option>
              </select>
              <input
                value={selectedEdge.data?.condition?.value ?? ""}
                placeholder="value (e.g. 3)"
                style={{ width: 90 }}
                disabled={["always", "exists"].includes(selectedEdge.data?.condition?.op || "always")}
                onChange={(e) => {
                  const v = e.target.value;
                  updateSelectedEdgeCondition({ value: /^-?\d+(\.\d+)?$/.test(v) ? Number(v) : v });
                }}
              />
              <button className="btn sm danger" onClick={deleteSelectedEdge}>Delete</button>
            </div>
          )}
        </main>

        {/* RIGHT AI / TESTS PANEL */}
        <aside className="right-panel">
          <div className="ai-head">
            <strong style={{ fontSize: 14 }}>{aiTab === "tests" ? "Test Runner" : "AI Architect"}</strong>
            <div className="seg">
              {canEdit && (
                <>
                  <button className={aiTab === "plan" ? "active" : ""} onClick={() => setAiTab("plan")}>Plan</button>
                  <button className={aiTab === "edit" ? "active" : ""} onClick={() => setAiTab("edit")}>Edit</button>
                </>
              )}
              <button className={aiTab === "tests" ? "active" : ""} onClick={() => setAiTab("tests")}>Tests</button>
            </div>
          </div>

          {aiTab === "tests" ? (
            <div className="ai-scroll">
              <div className="ai-card">
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 6 }}>
                  <h4 style={{ margin: 0 }}>Structured Scenarios</h4>
                  <button className="btn sm primary" disabled={!active || testsBusy || !(active?.tests || []).length} onClick={() => handleRunTests(null)}>
                    {testsBusy ? "Running..." : "Run All"}
                  </button>
                </div>
                <p style={{ margin: "4px 0 0", color: "var(--text-2)", fontSize: 12 }}>
                  Evaluated deterministically in Python using edge rules — no LLM, no <code>eval</code>.
                </p>
                {activeTestId && (
                  <button className="btn sm" style={{ marginTop: 8 }} onClick={() => setActiveTestId(null)}>
                    Clear highlight
                  </button>
                )}
              </div>

              {(active?.tests || []).length === 0 ? (
                <div style={{ fontSize: 12, color: "var(--text-2)", padding: "4px 2px" }}>
                  No tests attached yet. Add one below (e.g. <code>sick_days=4</code>).
                </div>
              ) : (
                (active?.tests || []).map((t) => {
                  const r = testResults[t.id];
                  const isAct = activeTestId === t.id;
                  const cls = isAct && r ? (r.passed ? "active-pass" : "active-fail") : "";
                  return (
                    <div key={t.id} className={`test-card ${cls}`}>
                      <div className="test-card-head">
                        <strong style={{ fontSize: 13 }}>{t.name}</strong>
                        {r && <span className={`test-pill ${r.passed ? "pass" : "fail"}`}>{r.passed ? "Pass" : "Fail"}</span>}
                      </div>
                      <div className="test-inputs">{JSON.stringify(t.inputs || {})}</div>
                      {t.expected_end_node_id && <div style={{ fontSize: 11, color: "var(--text-2)" }}>Expected end: <code>{t.expected_end_node_id}</code></div>}
                      {t.expected_text && <div style={{ fontSize: 11, color: "var(--text-2)" }}>Expected: {t.expected_text}</div>}
                      {r && <div className="test-reason">{r.reason}</div>}
                      <div style={{ display: "flex", gap: 6 }}>
                        <button className="btn sm" disabled={testsBusy} onClick={() => handleRunTests(t.id)}>Run</button>
                        {r && <button className="btn sm" onClick={() => setActiveTestId(isAct ? null : t.id)}>{isAct ? "Hide path" : "Highlight"}</button>}
                      </div>
                    </div>
                  );
                })
              )}

              {canEdit && active && (
                <form className="ai-card form-mini" onSubmit={handleAddTest}>
                  <h4>+ Add test case</h4>
                  <input placeholder="Name (e.g. Sick leave = 4 days)" value={newTestName} onChange={(e) => setNewTestName(e.target.value)} required />
                  <input placeholder="Inputs (e.g. sick_days=4, leave_type=sick)" value={newTestInputs} onChange={(e) => setNewTestInputs(e.target.value)} />
                  <select value={newTestExpEnd} onChange={(e) => setNewTestExpEnd(e.target.value)}>
                    <option value="">Any end node</option>
                    {nodes.filter((n) => n.type === "end").map((n) => (
                      <option key={n.id} value={n.id}>End: {n.data?.label} ({n.id})</option>
                    ))}
                  </select>
                  <input placeholder="Expected text on path (optional)" value={newTestExpText} onChange={(e) => setNewTestExpText(e.target.value)} />
                  <button className="btn primary" type="submit" disabled={addTestBusy} style={{ justifyContent: "center" }}>
                    {addTestBusy ? "Adding..." : "Save Test Case"}
                  </button>
                </form>
              )}
            </div>
          ) : !canEdit ? (
            <div className="ai-scroll">
              <div className="ai-card">
                <h4>Read-only access</h4>
                <p style={{ margin: 0, color: "var(--text-2)" }}>
                  Switch to demo admin (<strong>E102</strong>) to edit charts, or switch to the <strong>Tests</strong> tab to run policy scenarios.
                </p>
              </div>
            </div>
          ) : aiTab === "plan" ? (
            <>
              <div className="ai-scroll">
                <div className="ai-card">
                  <h4>1. Describe your HR/IT process</h4>
                  <p style={{ margin: 0, color: "var(--text-2)" }}>
                    The AI searches company policies, proposes an outline, and asks 1–3 questions. Nothing is created until you confirm.
                  </p>
                </div>

                {planBusy && <div className="ai-msg ai">Searching policies and drafting outline...</div>}

                {planDraft && (
                  <div className="ai-card">
                    <h4>{planDraft.suggested_title}</h4>
                    <div style={{ fontSize: 12, color: "var(--text-2)", marginBottom: 6 }}>
                      Category: {planDraft.category}
                    </div>
                    <strong>Proposed outline:</strong>
                    <ul>
                      {(planDraft.outline || []).map((o, idx) => (
                        <li key={idx}>
                          {o.label}{" "}
                          <span className={`origin-badge ${o.origin === "policy" ? "policy" : "user"}`}>
                            {o.origin === "policy" ? "Policy" : "User defined"}
                          </span>
                        </li>
                      ))}
                    </ul>
                    <div style={{ marginTop: 8 }}>
                      <strong>Clarifying questions:</strong>
                      <ul>
                        {(planDraft.questions || []).map((q, idx) => (
                          <li key={idx}>{q}</li>
                        ))}
                      </ul>
                    </div>
                    {(planDraft.sources || []).length > 0 && (
                      <div style={{ marginTop: 8 }}>
                        <strong style={{ fontSize: 12 }}>Policy sources:</strong>
                        <div>
                          {planDraft.sources.map((s, i) => (
                            <span key={i} className="source-chip">{s.source} · {s.section}</span>
                          ))}
                        </div>
                      </div>
                    )}
                    {planDraft.token_usage && (
                      <div className="token-meta">
                        Plan tokens: {planDraft.token_usage.total_tokens} (in {planDraft.token_usage.prompt_tokens} / out {planDraft.token_usage.completion_tokens})
                      </div>
                    )}
                    <textarea
                      style={{ width: "100%", marginTop: 10, border: "1px solid var(--border)", borderRadius: 8, padding: 8, fontFamily: "inherit", fontSize: 12 }}
                      rows={3}
                      placeholder="Answer the questions above (e.g. Manager approves above 3 days)..."
                      value={clarifyInput}
                      onChange={(e) => setClarifyInput(e.target.value)}
                    />
                    <button
                      className="btn primary"
                      style={{ width: "100%", justifyContent: "center", marginTop: 8 }}
                      disabled={confirmBusy}
                      onClick={handleConfirmCreate}
                    >
                      {confirmBusy ? "Building flowchart..." : "Confirm & Build Flowchart"}
                    </button>
                  </div>
                )}
              </div>
              <div className="ai-compose">
                <textarea
                  placeholder="e.g. Make a sick leave approval flow."
                  value={planInput}
                  onChange={(e) => setPlanInput(e.target.value)}
                />
                <button className="btn primary" style={{ justifyContent: "center" }} disabled={planBusy || !planInput.trim()} onClick={handleRunPlan}>
                  {planBusy ? "Planning..." : "Draft Plan & Questions"}
                </button>
              </div>
            </>
          ) : (
            <>
              <div className="ai-scroll">
                <div className="ai-card">
                  <h4>Patch edits (preserves your drags)</h4>
                  <p style={{ margin: 0, color: "var(--text-2)" }}>
                    Request small changes like <em>"add manager approval above 3 days"</em>. Only minimal patch ops are sent; untouched block positions never move.
                  </p>
                </div>
                {aiLog.map((m, idx) => (
                  <div key={idx} className={`ai-msg ${m.role}`}>
                    <div>{m.text}</div>
                    {m.usage && m.usage.total_tokens > 0 && (
                      <div className="token-meta">
                        {m.usage.model} · {m.usage.total_tokens} tokens (in {m.usage.prompt_tokens} / out {m.usage.completion_tokens})
                      </div>
                    )}
                  </div>
                ))}
                {editBusy && <div className="ai-msg ai">Applying validated patch ops...</div>}
              </div>
              <div className="ai-compose">
                <textarea
                  placeholder={active ? "e.g. add manager approval above 3 days" : "Select a flowchart first"}
                  disabled={!active}
                  value={editInput}
                  onChange={(e) => setEditInput(e.target.value)}
                />
                <button className="btn primary" style={{ justifyContent: "center" }} disabled={!active || editBusy || !editInput.trim()} onClick={handleRunPatch}>
                  {editBusy ? "Patching..." : "Apply AI Patch"}
                </button>
              </div>
            </>
          )}
        </aside>
      </div>
      {verOpen && (
        <div className="modal-backdrop" onClick={() => setVerOpen(false)}>
          <div className="modal-card" onClick={(e) => e.stopPropagation()}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 12 }}>
              <strong style={{ fontSize: 16 }}>Version History ({active?.title})</strong>
              <button className="btn sm" onClick={() => setVerOpen(false)}>&times;</button>
            </div>
            <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
              {versionsList.map((v) => (
                <div key={v.version} style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, padding: 10, border: "1px solid var(--border)", borderRadius: 10 }}>
                  <div>
                    <div style={{ fontSize: 13, fontWeight: 600 }}>v{v.version} · {v.actor}</div>
                    <div style={{ fontSize: 12, color: "var(--text-2)" }}>{v.summary}</div>
                    {v.token_usage?.total_tokens > 0 && (
                      <div className="token-meta">{v.token_usage.model} · {v.token_usage.total_tokens} tokens</div>
                    )}
                  </div>
                  {canEdit && v.version !== active?.version && (
                    <button className="btn sm" onClick={() => handleRestoreVersion(v.version)}>Restore</button>
                  )}
                </div>
              ))}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

export default function App() {
  return (
    <ReactFlowProvider>
      <StudioInner />
    </ReactFlowProvider>
  );
}
