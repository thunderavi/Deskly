import React from "react";
import { Handle, Position } from "@xyflow/react";

function OriginBadge({ origin, sourceRef, sourceFile, supportingQuote, quoteVerified, hideVerify }) {
  const isPolicy = origin === "policy";
  const tip = isPolicy
    ? `${sourceFile || sourceRef || "Company policy"}${supportingQuote ? `\n"${supportingQuote}"` : ""}${quoteVerified === false ? "\n[Warning: Quote not verified verbatim]" : ""}`
    : "User-defined rule";
  return (
    <span className="origin-row" title={tip}>
      <span className={`origin-badge ${isPolicy ? "policy" : "user"}`}>
        {isPolicy ? "Policy" : "User defined"}
      </span>
      {!hideVerify && isPolicy && quoteVerified === true && (
        <span className="verify-badge ok" title="Exact supporting sentence verified in policy file">&#10003; Verified</span>
      )}
      {!hideVerify && isPolicy && quoteVerified === false && (
        <span className="verify-badge warn" title="Supporting quote did not match document verbatim">! Check quote</span>
      )}
    </span>
  );
}

function DoneTick({ voiceState }) {
  if (voiceState !== "voice-done") return null;
  return <span className="ve-tick" aria-label="Completed">&#10003;</span>;
}

export function StartNode({ data, selected }) {
  const hl = data.testState ? `test-${data.testState}` : (data.voiceState || "");
  return (
    <div className={`fc-node fc-start ${selected ? "selected" : ""} ${hl}`}>
      <DoneTick voiceState={data.voiceState} />
      <div className="fc-node-label">{data.label}</div>
      {data.note && <div className="fc-node-note">{data.note}</div>}
      <OriginBadge origin={data.origin} sourceRef={data.source_ref} sourceFile={data.source_file} supportingQuote={data.supporting_quote} quoteVerified={data.quote_verified} hideVerify={data.readOnly} />
      {!data.readOnly && <Handle type="source" position={Position.Bottom} className="fc-handle" />}
    </div>
  );
}

export function StepNode({ data, selected }) {
  const hl = data.testState ? `test-${data.testState}` : (data.voiceState || "");
  return (
    <div className={`fc-node fc-step ${selected ? "selected" : ""} ${hl}`}>
      <DoneTick voiceState={data.voiceState} />
      {!data.readOnly && <Handle type="target" position={Position.Top} className="fc-handle" />}
      <div className="fc-node-kind">Step</div>
      <div className="fc-node-label">{data.label}</div>
      {data.note && <div className="fc-node-note">{data.note}</div>}
      <OriginBadge origin={data.origin} sourceRef={data.source_ref} sourceFile={data.source_file} supportingQuote={data.supporting_quote} quoteVerified={data.quote_verified} hideVerify={data.readOnly} />
      {!data.readOnly && <Handle type="source" position={Position.Bottom} className="fc-handle" />}
    </div>
  );
}

export function DecisionNode({ data, selected }) {
  const hl = data.testState ? `test-${data.testState}` : (data.voiceState || "");
  return (
    <div className={`fc-node fc-decision-wrap ${selected ? "selected" : ""} ${hl}`}>
      <DoneTick voiceState={data.voiceState} />
      {!data.readOnly && <Handle type="target" position={Position.Top} className="fc-handle" />}
      <div className="fc-decision-diamond" aria-hidden="true" />
      <div className="fc-decision-content">
        <div className="fc-node-kind decision">Decision</div>
        <div className="fc-node-label">{data.label}</div>
        <OriginBadge origin={data.origin} sourceRef={data.source_ref} sourceFile={data.source_file} supportingQuote={data.supporting_quote} quoteVerified={data.quote_verified} hideVerify={data.readOnly} />
      </div>
      {!data.readOnly && <Handle type="source" position={Position.Bottom} id="bottom" className="fc-handle" />}
      {!data.readOnly && <Handle type="source" position={Position.Right} id="right" className="fc-handle" />}
      {!data.readOnly && <Handle type="source" position={Position.Left} id="left" className="fc-handle" />}
    </div>
  );
}

export function ApprovalNode({ data, selected }) {
  const hl = data.testState ? `test-${data.testState}` : (data.voiceState || "");
  return (
    <div className={`fc-node fc-approval ${selected ? "selected" : ""} ${hl}`}>
      <DoneTick voiceState={data.voiceState} />
      {!data.readOnly && <Handle type="target" position={Position.Top} className="fc-handle" />}
      <div className="fc-approval-inner">
        <div className="fc-node-kind approval">Approval</div>
        <div className="fc-node-label">{data.label}</div>
        {data.note && <div className="fc-node-note">{data.note}</div>}
        <OriginBadge origin={data.origin} sourceRef={data.source_ref} sourceFile={data.source_file} supportingQuote={data.supporting_quote} quoteVerified={data.quote_verified} hideVerify={data.readOnly} />
      </div>
      {!data.readOnly && <Handle type="source" position={Position.Bottom} className="fc-handle" />}
    </div>
  );
}

export function EndNode({ data, selected }) {
  const hl = data.testState ? `test-${data.testState}` : (data.voiceState || "");
  return (
    <div className={`fc-node fc-end ${selected ? "selected" : ""} ${hl}`}>
      <DoneTick voiceState={data.voiceState} />
      {!data.readOnly && <Handle type="target" position={Position.Top} className="fc-handle" />}
      <div className="fc-end-inner">
        <div className="fc-node-label">{data.label}</div>
        {data.note && <div className="fc-node-note">{data.note}</div>}
        <OriginBadge origin={data.origin} sourceRef={data.source_ref} sourceFile={data.source_file} supportingQuote={data.supporting_quote} quoteVerified={data.quote_verified} hideVerify={data.readOnly} />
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
