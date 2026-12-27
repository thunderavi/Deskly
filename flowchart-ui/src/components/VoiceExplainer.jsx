import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Background,
  MarkerType,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
} from "@xyflow/react";
import { studioApi } from "../api.js";
import { NODE_TYPES } from "../nodes/CustomNodes.jsx";

function prefersReducedMotion() {
  try {
    return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  } catch {
    return false;
  }
}

function buildOrderedWalk(graph) {
  const nodes = graph?.nodes || [];
  const edges = graph?.edges || [];
  const byId = {};
  nodes.forEach((n) => { byId[n.id] = n; });
  const adj = {};
  edges.forEach((e) => { (adj[e.from] ||= []).push(e); });
  const start = nodes.find((n) => n.type === "start") || nodes[0];
  if (!start) return [];
  const order = [];
  const seen = new Set();
  const q = [start.id];
  while (q.length) {
    const id = q.shift();
    if (seen.has(id) || !byId[id]) continue;
    seen.add(id);
    order.push(id);
    (adj[id] || []).forEach((e) => {
      if (!seen.has(e.to)) q.push(e.to);
    });
  }
  nodes.forEach((n) => { if (!seen.has(n.id)) order.push(n.id); });
  return order;
}

function VoiceGlobe({ state }) {
  return (
    <div className={`ve-globe-wrap ${state}`} aria-hidden="true">
      <svg className="ve-globe-svg" viewBox="0 0 120 120" fill="none">
        <circle cx="60" cy="60" r="46" stroke="currentColor" strokeWidth="1.8" opacity="0.9" />
        <ellipse cx="60" cy="60" rx="22" ry="46" stroke="currentColor" strokeWidth="1.4" opacity="0.65" />
        <ellipse cx="60" cy="60" rx="46" ry="18" stroke="currentColor" strokeWidth="1.4" opacity="0.65" />
        <line x1="14" y1="60" x2="106" y2="60" stroke="currentColor" strokeWidth="1.2" opacity="0.5" />
        <line x1="60" y1="14" x2="60" y2="106" stroke="currentColor" strokeWidth="1.2" opacity="0.5" />
      </svg>
    </div>
  );
}

function WordSyncedCaption({ text, timings, currentTime }) {
  const words = useMemo(() => String(text || "").split(/\s+/).filter(Boolean), [text]);
  const activeIdx = useMemo(() => {
    if (!words.length) return -1;
    if (!timings || !timings.length) return -1;
    for (let i = 0; i < timings.length; i++) {
      const t = timings[i];
      if (currentTime >= t.start && currentTime <= t.start + Math.max(0.08, t.duration)) {
        return Math.min(i, words.length - 1);
      }
      if (currentTime < t.start) {
        return Math.max(-1, i - 1);
      }
    }
    return words.length;
  }, [words, timings, currentTime]);

  return (
    <div className="ve-caption" aria-live="polite">
      {words.map((w, i) => {
        let cls = "ve-word pending";
        if (i < activeIdx || activeIdx >= words.length) cls = "ve-word spoken";
        else if (i === activeIdx) cls = "ve-word active";
        return (
          <span key={i} className={cls}>
            {w}{" "}
          </span>
        );
      })}
    </div>
  );
}

function VoiceExplainerInner({ flowchart, onExit }) {
  const { fitView, fitBounds } = useReactFlow();
  const reduced = useMemo(() => prefersReducedMotion(), []);

  const nodes = useMemo(() => flowchart?.graph?.nodes || [], [flowchart]);
  const edges = useMemo(() => flowchart?.graph?.edges || [], [flowchart]);
  const nodeMap = useMemo(() => {
    const m = {};
    nodes.forEach((n) => { m[n.id] = n; });
    return m;
  }, [nodes]);
  const outEdgesByNode = useMemo(() => {
    const m = {};
    edges.forEach((e) => { (m[e.from] ||= []).push(e); });
    return m;
  }, [edges]);
  const bfsOrder = useMemo(() => buildOrderedWalk(flowchart?.graph), [flowchart]);

  // Narration script keyed by node.id
  const [narration, setNarration] = useState(null);
  const [loadingScript, setLoadingScript] = useState(true);
  const [statusLabel, setStatusLabel] = useState("Preparing...");
  const [errorMsg, setErrorMsg] = useState("");

  // Playback step: "__overview__" | node.id | "__done__"
  const [history, setHistory] = useState([]);
  const [currentKey, setCurrentKey] = useState("__overview__");
  const [visitedIds, setVisitedIds] = useState([]);
  const [visitedEdgeIds, setVisitedEdgeIds] = useState([]);
  const [activeEdgeId, setActiveEdgeId] = useState(null);
  const [paused, setPaused] = useState(false);
  const [speed, setSpeed] = useState(1);
  const [decisionWait, setDecisionWait] = useState(null); // {nodeId, options: edge[]}
  const [followCamera, setFollowCamera] = useState(true);

  // Interrupt Q&A
  const [qaOpen, setQaOpen] = useState(false);
  const [qaInput, setQaInput] = useState("");
  const [qaAnswer, setQaAnswer] = useState("");
  const [qaBusy, setQaBusy] = useState(false);
  const [qaSourceNode, setQaSourceNode] = useState(null);

  // Audio & word-sync state
  const audioRef = useRef(new Audio());
  const audioCacheRef = useRef({});
  const [curText, setCurText] = useState("");
  const [curTimings, setCurTimings] = useState([]);
  const [curTime, setCurTime] = useState(0);
  const [globeState, setGlobeState] = useState("idle");
  const rafRef = useRef(null);
  const explainBothQueueRef = useRef([]);
  const progPanRef = useRef(false);
  const playTokenRef = useRef(0);

  // Load batched narration script once
  useEffect(() => {
    let alive = true;
    (async () => {
      setLoadingScript(true);
      setErrorMsg("");
      try {
        const res = await studioApi.narration(flowchart.flowchart_id, false);
        if (!alive) return;
        setNarration(res.narration);
        setLoadingScript(false);
      } catch (err) {
        if (!alive) return;
        setErrorMsg(err.message || "Could not prepare voice narration.");
        setLoadingScript(false);
      }
    })();
    return () => {
      alive = false;
      playTokenRef.current++;
      audioRef.current.pause();
      if (rafRef.current) cancelAnimationFrame(rafRef.current);
    };
  }, [flowchart.flowchart_id]);

  const fetchAudio = useCallback(async (key, text) => {
    if (!text) return null;
    if (audioCacheRef.current[key]) return audioCacheRef.current[key];
    try {
      const res = await studioApi.narrationAudio(flowchart.flowchart_id, text);
      audioCacheRef.current[key] = res;
      return res;
    } catch {
      return null;
    }
  }, [flowchart.flowchart_id]);

  const focusCamera = useCallback((targetKey) => {
    if (!followCamera) return;
    const dur = reduced ? 0 : 800;
    progPanRef.current = true;
    setTimeout(() => { progPanRef.current = false; }, dur + 120);

    if (targetKey === "__overview__" || targetKey === "__done__") {
      fitView({ padding: 0.22, duration: dur });
      return;
    }
    const n = nodeMap[targetKey];
    if (!n) return;
    const outs = outEdgesByNode[targetKey] || [];
    if (n.type === "decision" && outs.length >= 2) {
      // Zoom out to show decision node + BOTH/ALL outgoing target paths
      const boxNodes = [n, ...outs.map((e) => nodeMap[e.to]).filter(Boolean)];
      const xs = boxNodes.map((b) => b.position.x);
      const ys = boxNodes.map((b) => b.position.y);
      fitBounds(
        {
          x: Math.min(...xs) - 80,
          y: Math.min(...ys) - 60,
          width: Math.max(...xs) - Math.min(...xs) + 340,
          height: Math.max(...ys) - Math.min(...ys) + 220,
        },
        { duration: dur, padding: 0.16 }
      );
      return;
    }
    // Frame active node + partially include next node
    const nxt = outs[0] ? nodeMap[outs[0].to] : null;
    const group = nxt ? [n, nxt] : [n];
    const xs = group.map((b) => b.position.x);
    const ys = group.map((b) => b.position.y);
    fitBounds(
      {
        x: Math.min(...xs) - 90,
        y: Math.min(...ys) - 70,
        width: Math.max(...xs) - Math.min(...xs) + 340,
        height: Math.max(...ys) - Math.min(...ys) + 210,
      },
      { duration: dur, padding: 0.2 }
    );
  }, [followCamera, reduced, fitView, fitBounds, nodeMap, outEdgesByNode]);

  const stopAudio = useCallback(() => {
    playTokenRef.current++;
    audioRef.current.pause();
    audioRef.current.onended = null;
    if (rafRef.current) cancelAnimationFrame(rafRef.current);
    setGlobeState("idle");
  }, []);

  const getNextKeyAfter = useCallback((key) => {
    if (key === "__overview__") return bfsOrder[0] || "__done__";
    if (key === "__done__") return "__done__";
    if (explainBothQueueRef.current.length > 0) {
      return explainBothQueueRef.current.shift();
    }
    const outs = outEdgesByNode[key] || [];
    if (outs.length === 1) return outs[0].to;
    if (outs.length === 0) return "__done__";
    return null; // Decision waits for user choice
  }, [bfsOrder, outEdgesByNode]);

  const playNode = useCallback(async (key, pushHist = true) => {
    if (!narration) return;
    stopAudio();
    const myToken = ++playTokenRef.current;
    setDecisionWait(null);
    setQaAnswer("");
    setPaused(false);

    if (pushHist && currentKey && currentKey !== key) {
      setHistory((h) => [...h, currentKey]);
    }
    setCurrentKey(key);
    focusCamera(key);

    if (key !== "__overview__" && key !== "__done__") {
      setVisitedIds((v) => (v.includes(key) ? v : [...v, key]));
    }

    let text = "";
    if (key === "__overview__") {
      text = narration.overview || `Let's walk through ${flowchart.title}.`;
      setStatusLabel("Overview");
      setActiveEdgeId(null);
    } else if (key === "__done__") {
      text = "That completes the flowchart walkthrough. Click any step to hear it again, or click Exit to return.";
      setStatusLabel("Completed");
      setActiveEdgeId(null);
    } else {
      const n = nodeMap[key];
      text = (narration.nodes && narration.nodes[key]) || n?.label || "Step";
      setStatusLabel("Speaking");
      if (n) setQaSourceNode(n);
    }

    setCurText(text);
    setCurTimings([]);
    setCurTime(0);

    // Pre-fetch NEXT node audio in parallel while current node synthesizes/plays!
    const peekNext = getNextKeyAfter(key);
    if (peekNext && peekNext !== "__done__" && narration.nodes?.[peekNext]) {
      fetchAudio(peekNext, narration.nodes[peekNext]);
    }

    const audioData = await fetchAudio(key, text);
    if (playTokenRef.current !== myToken) return;

    if (!audioData || !audioData.audio_base64) {
      setGlobeState("idle");
      setStatusLabel("Caption mode (audio unavailable)");
      return;
    }

    const audio = audioRef.current;
    audio.src = `data:audio/mp3;base64,${audioData.audio_base64}`;
    audio.playbackRate = speed;
    setCurTimings(audioData.word_timings || []);
    setGlobeState("speaking");

    const tick = () => {
      if (playTokenRef.current !== myToken) return;
      setCurTime(audio.currentTime || 0);
      if (!audio.paused && !audio.ended) {
        rafRef.current = requestAnimationFrame(tick);
      }
    };

    audio.onended = () => {
      if (playTokenRef.current !== myToken) return;
      setCurTime(9999);
      setGlobeState("idle");
      if (key === "__done__") return;
      const n = nodeMap[key];
      const outs = outEdgesByNode[key] || [];
      if (n?.type === "decision" && outs.length >= 2 && explainBothQueueRef.current.length === 0) {
        setDecisionWait({ nodeId: key, options: outs });
        setStatusLabel("Waiting for your choice");
        return;
      }
      const nextKey = getNextKeyAfter(key);
      if (nextKey) {
        if (key !== "__overview__" && nextKey !== "__done__") {
          const edge = outs.find((e) => e.to === nextKey);
          if (edge) {
            setActiveEdgeId(edge.id);
            setVisitedEdgeIds((ve) => (ve.includes(edge.id) ? ve : [...ve, edge.id]));
          }
        }
        playNode(nextKey, true);
      }
    };

    try {
      await audio.play();
      rafRef.current = requestAnimationFrame(tick);
    } catch {
      setGlobeState("idle");
      setStatusLabel("Click Resume to play audio");
      setPaused(true);
    }
  }, [narration, stopAudio, currentKey, focusCamera, flowchart.title, nodeMap, getNextKeyAfter, fetchAudio, speed, outEdgesByNode]);

  // Start overview automatically once narration script loads
  useEffect(() => {
    if (narration && !loadingScript && currentKey === "__overview__" && curText === "") {
      playNode("__overview__", false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [narration, loadingScript]);

  useEffect(() => {
    audioRef.current.playbackRate = speed;
  }, [speed]);

  const handleChooseBranch = (edge) => {
    setActiveEdgeId(edge.id);
    setVisitedEdgeIds((ve) => (ve.includes(edge.id) ? ve : [...ve, edge.id]));
    setDecisionWait(null);
    playNode(edge.to, true);
  };

  const handleExplainBoth = (options) => {
    if (!options.length) return;
    explainBothQueueRef.current = options.slice(1).map((e) => e.to);
    handleChooseBranch(options[0]);
  };

  const handlePauseResume = () => {
    const audio = audioRef.current;
    if (paused) {
      setPaused(false);
      setStatusLabel("Speaking");
      setGlobeState("speaking");
      audio.play().catch(() => {});
    } else {
      setPaused(true);
      setStatusLabel("Paused");
      setGlobeState("idle");
      audio.pause();
    }
  };

  const handleBack = () => {
    if (!history.length) return;
    const prev = history[history.length - 1];
    setHistory((h) => h.slice(0, -1));
    playNode(prev, false);
  };

  const handleNext = () => {
    if (decisionWait && decisionWait.options.length > 0) {
      handleChooseBranch(decisionWait.options[0]);
      return;
    }
    const nxt = getNextKeyAfter(currentKey);
    if (nxt) {
      const outs = outEdgesByNode[currentKey] || [];
      const edge = outs.find((e) => e.to === nxt);
      if (edge) {
        setActiveEdgeId(edge.id);
        setVisitedEdgeIds((ve) => (ve.includes(edge.id) ? ve : [...ve, edge.id]));
      }
      playNode(nxt, true);
    }
  };

  const handleRestart = () => {
    setHistory([]);
    setVisitedIds([]);
    setVisitedEdgeIds([]);
    setActiveEdgeId(null);
    explainBothQueueRef.current = [];
    setFollowCamera(true);
    playNode("__overview__", false);
  };

  const handleAskInterrupt = async (ev) => {
    ev.preventDefault();
    const q = qaInput.trim();
    if (!q) return;
    stopAudio();
    setQaBusy(true);
    setStatusLabel("Answering question...");
    try {
      const res = await studioApi.narrationQA(flowchart.flowchart_id, currentKey === "__overview__" ? "" : currentKey, q);
      setQaAnswer(res.answer);
      setQaInput("");
      const ad = await fetchAudio(`qa_${Date.now()}`, res.answer);
      if (ad?.audio_base64) {
        audioRef.current.src = `data:audio/mp3;base64,${ad.audio_base64}`;
        audioRef.current.playbackRate = speed;
        setGlobeState("speaking");
        audioRef.current.onended = () => setGlobeState("idle");
        audioRef.current.play().catch(() => {});
      }
    } catch (err) {
      setQaAnswer(err.message || "Could not answer right now.");
    } finally {
      setQaBusy(false);
    }
  };

  // Visual read-only nodes (tick on finished, blue glow on active, faded on others)
  const displayNodes = useMemo(() => {
    const isDone = currentKey === "__done__";
    return nodes.map((n) => {
      const isAct = n.id === currentKey;
      const isFin = visitedIds.includes(n.id) && !isAct;
      const hl = isAct ? "voice-active" : isFin || (isDone && visitedIds.includes(n.id)) ? "voice-done" : currentKey === "__overview__" ? "" : "voice-dim";
      return {
        id: n.id,
        type: n.type || "step",
        position: { x: Number(n.position?.x || 0), y: Number(n.position?.y || 0) },
        draggable: false,
        connectable: false,
        selectable: false,
        data: {
          label: n.label,
          note: n.note,
          origin: n.origin,
          source_ref: n.source_ref,
          source_file: n.source_file,
          supporting_quote: n.supporting_quote,
          quote_verified: n.quote_verified,
          readOnly: true,
          voiceState: hl,
        },
      };
    });
  }, [nodes, currentKey, visitedIds]);

  const displayEdges = useMemo(() => {
    return edges.map((e) => {
      const isAct = e.id === activeEdgeId;
      const isLit = visitedEdgeIds.includes(e.id);
      const col = isAct || isLit ? "#2F6BFF" : "#CBD5E1";
      return {
        id: e.id,
        source: e.from,
        target: e.to,
        label: e.label || "",
        type: "smoothstep",
        animated: Boolean(isAct && !reduced),
        style: { stroke: col, strokeWidth: isAct ? 3 : isLit ? 2.4 : 1.4, opacity: isLit || isAct || currentKey === "__overview__" ? 1 : 0.4 },
        labelStyle: { fontSize: 11, fontWeight: 600, fill: isLit || isAct ? "#2F6BFF" : "#667085" },
        labelBgStyle: { fill: "#ffffff", fillOpacity: 0.96 },
        labelBgPadding: [6, 3],
        labelBgBorderRadius: 6,
        markerEnd: { type: MarkerType.ArrowClosed, color: col },
      };
    });
  }, [edges, activeEdgeId, visitedEdgeIds, currentKey, reduced]);

  return (
    <div className="ve-shell" role="region" aria-label="Read-only voice flowchart explanation">
      {/* LEFT 70%: Strictly Read-Only React Flow Canvas */}
      <div className="ve-chart-pane">
        <div className="ve-floating-top">
          <span className="ve-title-badge">{flowchart.title} · Read-only explanation</span>
          {!followCamera && (
            <button className="btn sm primary" onClick={() => { setFollowCamera(true); focusCamera(currentKey); }}>
              Follow again
            </button>
          )}
        </div>
        <ReactFlow
          nodes={displayNodes}
          edges={displayEdges}
          nodeTypes={NODE_TYPES}
          nodesDraggable={false}
          nodesConnectable={false}
          elementsSelectable={false}
          nodesFocusable={false}
          deleteKeyCode={null}
          onNodeClick={(_, n) => { setQaSourceNode(nodeMap[n.id]); playNode(n.id, true); }}
          onMoveStart={(ev) => { if (ev && !progPanRef.current) setFollowCamera(false); }}
          fitView
        >
          <Background color="#dbe2ee" gap={22} size={1} />
        </ReactFlow>
      </div>

      {/* RIGHT 30%: Globe, Caption, Decision Buttons, Interrupt & Controls */}
      <aside className="ve-side-pane">
        <div className="ve-side-top">
          <span style={{ fontSize: 12, fontWeight: 600, color: "var(--text-2)" }}>Voice Walkthrough</span>
          <button className="btn sm" onClick={() => { stopAudio(); onExit(); }}>Exit</button>
        </div>

        <VoiceGlobe state={globeState} />
        <div className="ve-status">{loadingScript ? "Preparing narration..." : statusLabel}</div>

        {errorMsg && <div className="banner err" style={{ borderRadius: 10 }}>{errorMsg}</div>}

        <WordSyncedCaption text={curText} timings={curTimings} currentTime={curTime} />

        {/* Decision Choice Prompt */}
        {decisionWait && (
          <div className="ve-decision-box">
            <div style={{ fontSize: 12, fontWeight: 600, marginBottom: 6 }}>Choose a path:</div>
            <div className="ve-decision-btns">
              {decisionWait.options.map((e) => (
                <button key={e.id} className="btn sm primary" onClick={() => handleChooseBranch(e)}>
                  {e.label || `Go to ${nodeMap[e.to]?.label || e.to}`}
                </button>
              ))}
              <button className="btn sm" onClick={() => handleExplainBoth(decisionWait.options)}>
                Explain both
              </button>
            </div>
          </div>
        )}

        {/* Active Node Source & Quote */}
        {qaSourceNode && (qaSourceNode.supporting_quote || qaSourceNode.source_file) && (
          <div className="quote-box" style={{ fontSize: 11.5 }}>
            <strong>{qaSourceNode.source_file || qaSourceNode.source_ref}</strong>
            {qaSourceNode.section ? ` · ${qaSourceNode.section}` : ""}
            {qaSourceNode.supporting_quote && <div style={{ marginTop: 3 }}>"{qaSourceNode.supporting_quote}"</div>}
          </div>
        )}

        {/* Controls */}
        <div className="ve-controls">
          <button className="btn sm" onClick={handleBack} disabled={!history.length}>Back</button>
          <button className="btn sm primary" onClick={handlePauseResume} disabled={loadingScript}>{paused ? "Resume" : "Pause"}</button>
          <button className="btn sm" onClick={handleNext} disabled={currentKey === "__done__"}>Next</button>
          <button className="btn sm" onClick={handleRestart}>Restart</button>
          <select className="ve-speed" value={speed} onChange={(e) => setSpeed(Number(e.target.value))} aria-label="Playback speed">
            <option value={1}>1x</option>
            <option value={1.25}>1.25x</option>
            <option value={1.5}>1.5x</option>
          </select>
        </div>

        {/* Interrupt / Ask Question */}
        <div className="ve-interrupt">
          <button className="btn sm" style={{ width: "100%", justifyContent: "center" }} onClick={() => { stopAudio(); setPaused(true); setQaOpen((o) => !o); }}>
            {qaOpen ? "Hide question box" : "Interrupt & ask a question"}
          </button>
          {qaOpen && (
            <form onSubmit={handleAskInterrupt} className="form-mini" style={{ marginTop: 8 }}>
              <input placeholder="Ask about this step..." value={qaInput} onChange={(e) => setQaInput(e.target.value)} />
              <button className="btn sm primary" type="submit" disabled={qaBusy} style={{ justifyContent: "center" }}>
                {qaBusy ? "Answering..." : "Ask"}
              </button>
            </form>
          )}
          {qaAnswer && (
            <div className="ai-card" style={{ marginTop: 8, fontSize: 12 }}>
              <div>{qaAnswer}</div>
              <button className="btn sm" style={{ marginTop: 6 }} onClick={() => playNode(currentKey, false)}>
                Continue from this node
              </button>
            </div>
          )}
        </div>
      </aside>
    </div>
  );
}

export default function VoiceExplainer({ flowchart, onExit }) {
  return (
    <ReactFlowProvider>
      <VoiceExplainerInner flowchart={flowchart} onExit={onExit} />
    </ReactFlowProvider>
  );
}
