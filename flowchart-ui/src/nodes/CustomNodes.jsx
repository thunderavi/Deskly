import React from "react";
import { Handle, Position } from "@xyflow/react";

function OriginBadge({ origin, sourceRef }) {
  const isPolicy = origin === "policy";
  return (
    <span
      className={`origin-badge ${isPolicy ? "policy" : "user"}`}
      title={isPolicy ? sourceRef || "Grounded in company policy" : "User-defined rule"}
    >
      {isPolicy ? "Policy" : "User defined"}
    </span>
  );
}

export function StartNode({ data, selected }) {
  const hl = data.testState ? `test-${data.testState}` : "";
  return (
    <div className={`fc-node fc-start ${selected ? "selected" : ""} ${hl}`}>
      <div className="fc-node-label">{data.label}</div>
      {data.note && <div className="fc-node-note">{data.note}</div>}
      <OriginBadge origin={data.origin} sourceRef={data.source_ref} />
      <Handle type="source" position={Position.Bottom} className="fc-handle" />
    </div>
  );
}

export function StepNode({ data, selected }) {
  const hl = data.testState ? `test-${data.testState}` : "";
  return (
    <div className={`fc-node fc-step ${selected ? "selected" : ""} ${hl}`}>
      <Handle type="target" position={Position.Top} className="fc-handle" />
      <div className="fc-node-kind">Step</div>
      <div className="fc-node-label">{data.label}</div>
      {data.note && <div className="fc-node-note">{data.note}</div>}
      <OriginBadge origin={data.origin} sourceRef={data.source_ref} />
      <Handle type="source" position={Position.Bottom} className="fc-handle" />
    </div>
  );
}

export function DecisionNode({ data, selected }) {
  const hl = data.testState ? `test-${data.testState}` : "";
  return (
    <div className={`fc-node fc-decision-wrap ${selected ? "selected" : ""} ${hl}`}>
      <Handle type="target" position={Position.Top} className="fc-handle" />
      <div className="fc-decision-diamond" aria-hidden="true" />
      <div className="fc-decision-content">
        <div className="fc-node-kind decision">Decision</div>
        <div className="fc-node-label">{data.label}</div>
        <OriginBadge origin={data.origin} sourceRef={data.source_ref} />
      </div>
      <Handle type="source" position={Position.Bottom} id="bottom" className="fc-handle" />
      <Handle type="source" position={Position.Right} id="right" className="fc-handle" />
      <Handle type="source" position={Position.Left} id="left" className="fc-handle" />
    </div>
  );
}

export function ApprovalNode({ data, selected }) {
  const hl = data.testState ? `test-${data.testState}` : "";
  return (
    <div className={`fc-node fc-approval ${selected ? "selected" : ""} ${hl}`}>
      <Handle type="target" position={Position.Top} className="fc-handle" />
      <div className="fc-approval-inner">
        <div className="fc-node-kind approval">Approval</div>
        <div className="fc-node-label">{data.label}</div>
        {data.note && <div className="fc-node-note">{data.note}</div>}
        <OriginBadge origin={data.origin} sourceRef={data.source_ref} />
      </div>
      <Handle type="source" position={Position.Bottom} className="fc-handle" />
    </div>
  );
}

export function EndNode({ data, selected }) {
  const hl = data.testState ? `test-${data.testState}` : "";
  return (
    <div className={`fc-node fc-end ${selected ? "selected" : ""} ${hl}`}>
      <Handle type="target" position={Position.Top} className="fc-handle" />
      <div className="fc-end-inner">
        <div className="fc-node-label">{data.label}</div>
        {data.note && <div className="fc-node-note">{data.note}</div>}
        <OriginBadge origin={data.origin} sourceRef={data.source_ref} />
      </div>
    </div>
  );
}

export const NODE_TYPES = {
  start: StartNode,
  step: StepNode,
  decision: DecisionNode,
  approval: ApprovalNode,
  end: EndNode,
};
