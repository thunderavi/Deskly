function escXml(s) {
  return String(s || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function slug(title) {
  return (
    String(title || "flowchart")
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-|-$/g, "") || "flowchart"
  );
}

function triggerDownload(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function wrapText(text, maxChars = 24) {
  const words = String(text || "").split(/\s+/).filter(Boolean);
  const lines = [];
  let cur = "";
  for (const w of words) {
    if ((cur + " " + w).trim().length > maxChars && cur) {
      lines.push(cur);
      cur = w;
    } else {
      cur = (cur + " " + w).trim();
    }
    if (lines.length >= 2) break;
  }
  if (cur && lines.length < 3) lines.push(cur);
  return lines;
}

/**
 * Pure SVG generator from canonical JSON graph.
 * Renders all 5 distinct shapes (pill, rect, diamond, hexagon, double-border pill)
 * in either Styled (Deskly blue) or B&W Wireframe blueprint mode.
 */
export function buildSvgFromGraph(flowchart, wireframe = false) {
  const nodes = flowchart?.graph?.nodes || [];
  const edges = flowchart?.graph?.edges || [];
  const pad = 70;
  const W = 216;
  const H = 74;

  const xs = nodes.map((n) => Number(n.position?.x || 0));
  const ys = nodes.map((n) => Number(n.position?.y || 0));
  const minX = (xs.length ? Math.min(...xs) : 0) - pad;
  const minY = (ys.length ? Math.min(...ys) : 0) - pad;
  const maxX = (xs.length ? Math.max(...xs) : 400) + W + pad;
  const maxY = (ys.length ? Math.max(...ys) : 300) + H + 80 + pad;
  const vbW = Math.max(640, maxX - minX);
  const vbH = Math.max(420, maxY - minY);

  const byId = {};
  nodes.forEach((n) => {
    byId[n.id] = n;
  });

  const palette = wireframe
    ? {
        bg: "#FFFFFF",
        grid: "#ECEFF4",
        edge: "#1C2333",
        start: { fill: "#FFFFFF", stroke: "#1C2333" },
        step: { fill: "#FFFFFF", stroke: "#1C2333" },
        decision: { fill: "#FFFFFF", stroke: "#1C2333" },
        approval: { fill: "#FFFFFF", stroke: "#1C2333" },
        end: { fill: "#FFFFFF", stroke: "#1C2333" },
        text: "#1C2333",
        muted: "#475467",
      }
    : {
        bg: "#FFFFFF",
        grid: "#EEF2F7",
        edge: "#667085",
        start: { fill: "#EAF0FF", stroke: "#2F6BFF" },
        step: { fill: "#FFFFFF", stroke: "#CBD5E1" },
        decision: { fill: "#FFF7E8", stroke: "#B76E00" },
        approval: { fill: "#F4F0FF", stroke: "#6941C6" },
        end: { fill: "#EAF8F1", stroke: "#12945A" },
        text: "#1C2333",
        muted: "#667085",
      };

  const parts = [];
  parts.push(
    `<svg xmlns="http://www.w3.org/2000/svg" width="${vbW}" height="${vbH}" viewBox="${minX} ${minY} ${vbW} ${vbH}" font-family="Figtree, -apple-system, BlinkMacSystemFont, sans-serif">`
  );
  parts.push(`<defs>
    <marker id="arr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
      <path d="M 0 1 L 10 5 L 0 9 z" fill="${palette.edge}"/>
    </marker>
    <pattern id="gpat" width="24" height="24" patternUnits="userSpaceOnUse">
      <path d="M 24 0 L 0 0 0 24" fill="none" stroke="${palette.grid}" stroke-width="1"/>
    </pattern>
  </defs>`);
  parts.push(`<rect x="${minX}" y="${minY}" width="${vbW}" height="${vbH}" fill="${palette.bg}"/>`);
  parts.push(`<rect x="${minX}" y="${minY}" width="${vbW}" height="${vbH}" fill="url(#gpat)"/>`);

  // Title header
  parts.push(
    `<text x="${minX + 24}" y="${minY + 34}" font-size="18" font-weight="600" fill="${palette.text}">${escXml(
      flowchart?.title || "Flowchart"
    )}${wireframe ? " (Wireframe)" : ""}</text>`
  );

  // Edges
  for (const e of edges) {
    const a = byId[e.from];
    const b = byId[e.to];
    if (!a || !b) continue;
    const x1 = Number(a.position?.x || 0) + W / 2;
    const y1 = Number(a.position?.y || 0) + H;
    const x2 = Number(b.position?.x || 0) + W / 2;
    const y2 = Number(b.position?.y || 0);
    const midY = (y1 + y2) / 2;
    const d =
      y2 >= y1 - 10
        ? `M ${x1} ${y1} C ${x1} ${midY}, ${x2} ${midY}, ${x2} ${y2}`
        : `M ${x1 + W / 2} ${y1 - H / 2} C ${Math.max(x1, x2) + W} ${y1 - H / 2}, ${Math.max(x1, x2) + W} ${y2 + H / 2}, ${x2 + W / 2} ${y2 + H / 2}`;
    parts.push(`<path d="${d}" fill="none" stroke="${palette.edge}" stroke-width="1.8" marker-end="url(#arr)"/>`);
    if (e.label) {
      const lx = (x1 + x2) / 2;
      const ly = midY - 4;
      const tw = Math.max(36, e.label.length * 6.5 + 12);
      parts.push(`<rect x="${lx - tw / 2}" y="${ly - 11}" width="${tw}" height="19" rx="9" fill="#FFFFFF" stroke="${wireframe ? "#1C2333" : "#E4E8F0"}" stroke-width="1"/>`);
      parts.push(`<text x="${lx}" y="${ly + 2}" text-anchor="middle" font-size="11" font-weight="600" fill="${palette.text}">${escXml(e.label)}</text>`);
    }
  }

  // Nodes (5 distinct shapes)
  for (const n of nodes) {
    const x = Number(n.position?.x || 0);
    const y = Number(n.position?.y || 0);
    const cx = x + W / 2;
    const cy = y + H / 2;
    const t = n.type || "step";
    const style = palette[t] || palette.step;

    if (t === "start") {
      parts.push(`<rect x="${x}" y="${y + 6}" width="${W}" height="${H - 12}" rx="31" fill="${style.fill}" stroke="${style.stroke}" stroke-width="2"/>`);
    } else if (t === "end") {
      parts.push(`<rect x="${x}" y="${y + 6}" width="${W}" height="${H - 12}" rx="31" fill="#FFFFFF" stroke="${style.stroke}" stroke-width="2"/>`);
      parts.push(`<rect x="${x + 5}" y="${y + 11}" width="${W - 10}" height="${H - 22}" rx="26" fill="${style.fill}" stroke="${style.stroke}" stroke-width="1.5"/>`);
    } else if (t === "decision") {
      const dw = 156;
      const dh = 98;
      parts.push(
        `<polygon points="${cx},${cy - dh / 2} ${cx + dw / 2},${cy} ${cx},${cy + dh / 2} ${cx - dw / 2},${cy}" fill="${style.fill}" stroke="${style.stroke}" stroke-width="2"/>`
      );
    } else if (t === "approval") {
      const inset = 18;
      parts.push(
        `<polygon points="${x + inset},${y} ${x + W - inset},${y} ${x + W},${cy} ${x + W - inset},${y + H} ${x + inset},${y + H} ${x},${cy}" fill="${style.fill}" stroke="${style.stroke}" stroke-width="2"/>`
      );
    } else {
      parts.push(`<rect x="${x}" y="${y}" width="${W}" height="${H}" rx="12" fill="${style.fill}" stroke="${style.stroke}" stroke-width="1.6"/>`);
    }

    const lines = wrapText(n.label || "", t === "decision" ? 18 : 24);
    const baseTextY = cy - (lines.length - 1) * 7 + (n.note ? -4 : 4);
    lines.forEach((ln, i) => {
      parts.push(`<text x="${cx}" y="${baseTextY + i * 15}" text-anchor="middle" font-size="12.5" font-weight="600" fill="${palette.text}">${escXml(ln)}</text>`);
    });
    const tag = n.origin === "policy" ? "Policy" : "User defined";
    parts.push(`<text x="${cx}" y="${y + H - (t === "decision" ? -2 : 12)}" text-anchor="middle" font-size="9.5" fill="${palette.muted}">${tag}</text>`);
  }

  parts.push(`</svg>`);
  return { svg: parts.join("\n"), width: vbW, height: vbH };
}

export function downloadSvg(flowchart, wireframe = false) {
  const { svg } = buildSvgFromGraph(flowchart, wireframe);
  const name = `${slug(flowchart?.title)}${wireframe ? "-wireframe" : ""}.svg`;
  triggerDownload(new Blob([svg], { type: "image/svg+xml;charset=utf-8" }), name);
}

export function downloadPng(flowchart, wireframe = false) {
  const { svg, width, height } = buildSvgFromGraph(flowchart, wireframe);
  const name = `${slug(flowchart?.title)}${wireframe ? "-wireframe" : ""}.png`;
  const url = URL.createObjectURL(new Blob([svg], { type: "image/svg+xml;charset=utf-8" }));
  const img = new Image();
  img.onload = () => {
    const scale = 2;
    const canvas = document.createElement("canvas");
    canvas.width = width * scale;
    canvas.height = height * scale;
    const ctx = canvas.getContext("2d");
    ctx.scale(scale, scale);
    ctx.fillStyle = "#FFFFFF";
    ctx.fillRect(0, 0, width, height);
    ctx.drawImage(img, 0, 0, width, height);
    URL.revokeObjectURL(url);
    canvas.toBlob((blob) => {
      if (blob) triggerDownload(blob, name);
    });
  };
  img.src = url;
}

export function downloadMermaid(flowchart) {
  const md = `# ${flowchart?.title || "Flowchart"}\n\n\`\`\`mermaid\n${flowchart?.mermaid_code || "flowchart TD"}\n\`\`\`\n`;
  triggerDownload(new Blob([md], { type: "text/markdown;charset=utf-8" }), `${slug(flowchart?.title)}.md`);
}

export function downloadJson(flowchart) {
  triggerDownload(
    new Blob([JSON.stringify(flowchart, null, 2)], { type: "application/json;charset=utf-8" }),
    `${slug(flowchart?.title)}.json`
  );
}
