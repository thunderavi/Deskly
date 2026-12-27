import dagre from "@dagrejs/dagre";

const NODE_SIZES = {
  start: { width: 200, height: 74 },
  step: { width: 220, height: 92 },
  decision: { width: 175, height: 175 },
  approval: { width: 252, height: 96 },
  end: { width: 196, height: 78 },
};

/**
 * Compute clean top-to-bottom layout using Dagre.
 * Only called on explicit Auto-layout (never overwrites user drags on AI patches).
 */
export function applyDagreLayout(nodes, edges, direction = "TB") {
  const g = new dagre.graphlib.Graph();
  g.setDefaultEdgeLabel(() => ({}));
  g.setGraph({ rankdir: direction, ranksep: 86, nodesep: 68, edgesep: 30, marginx: 40, marginy: 40 });

  nodes.forEach((n) => {
    const sz = NODE_SIZES[n.type] || NODE_SIZES.step;
    g.setNode(n.id, { width: sz.width, height: sz.height });
  });
  edges.forEach((e) => {
    g.setEdge(e.source, e.target);
  });

  dagre.layout(g);

  return nodes.map((n) => {
    const pos = g.node(n.id);
    const sz = NODE_SIZES[n.type] || NODE_SIZES.step;
    if (!pos) return n;
    return {
      ...n,
      position: {
        x: Math.round(pos.x - sz.width / 2),
        y: Math.round(pos.y - sz.height / 2),
      },
    };
  });
}
