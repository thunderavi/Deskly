async function apiJson(path, options = {}) {
  const res = await fetch(path, {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  let data = {};
  try {
    data = await res.json();
  } catch {
    data = {};
  }
  if (!res.ok) {
    const err = new Error(
      (data.detail && typeof data.detail === "object" ? data.detail.message : data.detail) ||
        `Request failed (${res.status})`
    );
    err.status = res.status;
    err.detail = data.detail;
    throw err;
  }
  return data;
}

export const studioApi = {
  permissions: () => apiJson("/api/flowcharts/permissions"),
  list: () => apiJson("/api/flowcharts"),
  get: (id) => apiJson(`/api/flowcharts/${encodeURIComponent(id)}`),
  versions: (id) => apiJson(`/api/flowcharts/${encodeURIComponent(id)}/versions`),
  tokens: (id) => apiJson(`/api/flowcharts/${encodeURIComponent(id)}/tokens`),
  plan: (description, clarifications = "") =>
    apiJson("/api/flowcharts/plan", {
      method: "POST",
      body: JSON.stringify({ description, clarifications }),
    }),
  confirm: (payload) =>
    apiJson("/api/flowcharts/confirm", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  create: (payload) =>
    apiJson("/api/flowcharts", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  save: (id, payload) =>
    apiJson(`/api/flowcharts/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  patch: (id, payload) =>
    apiJson(`/api/flowcharts/${encodeURIComponent(id)}/patch`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  publish: (id, status) =>
    apiJson(`/api/flowcharts/${encodeURIComponent(id)}/publish`, {
      method: "POST",
      body: JSON.stringify({ status }),
    }),
  remove: (id) =>
    apiJson(`/api/flowcharts/${encodeURIComponent(id)}`, {
      method: "DELETE",
    }),
  addTest: (id, expected_version, test) =>
    apiJson(`/api/flowcharts/${encodeURIComponent(id)}/tests`, {
      method: "POST",
      body: JSON.stringify({ expected_version, test }),
    }),
  runTests: (id, test_id = null) =>
    apiJson(`/api/flowcharts/${encodeURIComponent(id)}/tests/run`, {
      method: "POST",
      body: JSON.stringify({ test_id }),
    }),
  fromPolicy: (topic_or_file, title = "", category = "IT") =>
    apiJson("/api/flowcharts/from-policy", {
      method: "POST",
      body: JSON.stringify({ topic_or_file, title, category }),
    }),
  restore: (id, target_version, expected_version) =>
    apiJson(`/api/flowcharts/${encodeURIComponent(id)}/restore/${target_version}`, {
      method: "POST",
      body: JSON.stringify({ expected_version }),
    }),
  narration: (id, force = false) =>
    apiJson(`/api/flowcharts/${encodeURIComponent(id)}/narration`, {
      method: "POST",
      body: JSON.stringify({ force }),
    }),
  narrationAudio: (id, text, voice = "en-US-AriaNeural") =>
    apiJson(`/api/flowcharts/${encodeURIComponent(id)}/narration/audio`, {
      method: "POST",
      body: JSON.stringify({ text, voice }),
    }),
  narrationQA: (id, current_node_id, question) =>
    apiJson(`/api/flowcharts/${encodeURIComponent(id)}/narration/qa`, {
      method: "POST",
      body: JSON.stringify({ current_node_id, question }),
    }),
};
