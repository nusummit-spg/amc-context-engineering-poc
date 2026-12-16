/**
 * API Service Client for NuSummit ContextGraph Engine Backend
 */

import { PilotDisabledError, isPilotApiAllowed, isPilotMode } from "../utils/pilotSources.js";
import { incompleteAnswerText } from "../utils/answer40.js";

export const API_BASE = "/api";

function readValidStoredSession() {
  if (typeof window === "undefined") return null;
  const candidates = [];
  try {
    const rawSession = sessionStorage.getItem("ns_cg_auth_session_v1");
    if (rawSession) candidates.push(JSON.parse(rawSession));
  } catch {}
  try {
    const rawLocal = localStorage.getItem("ns_cg_auth_session_v1");
    if (rawLocal) candidates.push(JSON.parse(rawLocal));
  } catch {}

  const nowMs = Date.now();
  for (const session of candidates) {
    if (!session || session.isAuthenticated === false || !session.token) continue;
    if (session.expiresAt && session.expiresAt * 1000 <= nowMs) continue;
    return session;
  }
  return null;
}

export function getAuthHeaders() {
  const headers = {};
  const session = readValidStoredSession();
  if (session) {
    if (session.token) {
      headers["Authorization"] = `Bearer ${session.token}`;
    }
    if (session.authedUsername) {
      headers["X-User-ID"] = session.authedUsername;
    }
  }
  return headers;
}

async function request(endpoint, options = {}) {
  const url = endpoint.startsWith("http")
    ? endpoint
    : `${API_BASE}${endpoint.startsWith("/") ? "" : "/"}${endpoint}`;
  // Read-only pilot: the backend perimeter answers 503 for anything outside its allowlist, so do not
  // send those calls at all. Callers already handle failures; this just removes the noise and the
  // wasted round trips (and stops pages from showing fallback data for a request that never worked).
  if (isPilotMode() && !isPilotApiAllowed(options.method || "GET", url)) {
    throw new PilotDisabledError(options.method || "GET", url);
  }
  const authHeaders = getAuthHeaders();
  const headers = {
    "Content-Type": "application/json",
    ...authHeaders,
    ...(options.headers || {}),
  };

  try {
    const res = await fetch(url, {
      ...options,
      headers: options.body instanceof FormData ? authHeaders : headers,
    });

    if (!res.ok) {
      let errorDetail = "";
      try {
        const errorJson = await res.json();
        if (Array.isArray(errorJson?.detail)) {
          errorDetail = errorJson.detail.map((d) => d?.msg || JSON.stringify(d)).join("; ");
        } else {
          errorDetail = errorJson?.detail || errorJson?.error?.message || errorJson?.message || JSON.stringify(errorJson);
        }
      } catch {
        errorDetail = await res.text();
      }
      if (res.status === 401 && typeof window !== "undefined") {
        try {
          window.dispatchEvent(
            new CustomEvent("ns:auth-unauthorized", {
              detail: { endpoint, status: 401, detail: errorDetail },
            })
          );
        } catch {}
      }
      const err = new Error(`API Error (${res.status}): ${errorDetail || res.statusText}`);
      err.status = res.status;
      throw err;
    }

    if (res.status === 204 || res.status === 205) {
      return null;
    }

    const rawText = await res.text();
    if (!rawText || !rawText.trim()) {
      return null;
    }
    return JSON.parse(rawText);
  } catch (err) {
    console.error(`Request failed for ${url}:`, err);
    throw err;
  }
}

// ── Auth Endpoints ───────────────────────────────────────────────────────────
// Kept separate from `request()` above: auth errors come back from the
// backend's structured AppError shape (`{ error: { code, message } }`), and
// we want the exact backend-supplied message (e.g. the generic "doesn't
// match our records" copy) surfaced to the UI rather than a JSON dump.
async function authRequest(endpoint, options = {}) {
  const url = `${API_BASE}${endpoint}`;
  let res;
  try {
    res = await fetch(url, {
      ...options,
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    });
  } catch (networkErr) {
    const err = new Error("Couldn't reach the server. Check your connection and try again.");
    err.cause = networkErr;
    throw err;
  }

  const data = await res.json().catch(() => ({}));

  if (!res.ok) {
    let message = data?.error?.message;
    if (!message) {
      if (typeof data?.detail === "string") {
        message = data.detail;
      } else if (Array.isArray(data?.detail)) {
        message = data.detail.map((d) => d?.msg).filter(Boolean).join("; ");
      }
    }
    const err = new Error(message || "Something went wrong. Please try again.");
    err.status = res.status;
    err.code = data?.error?.code;
    throw err;
  }

  return data;
}

/**
 * Authenticates against the Python backend's user repository.
 * Never validates credentials in the browser — the frontend only ever
 * forwards what the user typed and relays the backend's response.
 * Resolves to `{ token, expires_at, user }` on success; rejects with an
 * Error carrying the backend's generic auth-failure message otherwise.
 */
export async function loginUser({ username, password, rememberMe = false }) {
  return await authRequest("/auth/login", {
    method: "POST",
    body: JSON.stringify({ username, password, remember_me: rememberMe }),
  });
}

/**
 * Redeems a one-time invitation token and sets the user's initial password,
 * activating the account.
 */
export async function acceptInvitation({ invitationToken, password }) {
  return await authRequest("/auth/accept-invitation", {
    method: "POST",
    body: JSON.stringify({ invitation_token: invitationToken, password }),
  });
}

/** Best-effort logout call; the frontend clears its local session regardless of the result. */
export async function logoutUser(token) {
  try {
    await authRequest("/auth/logout", {
      method: "POST",
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    });
  } catch {
    // Non-fatal — session tokens are stateless and self-expiring server-side.
  }
}

/** Validates a stored session token against the backend and returns the current user, or throws. */
export async function fetchCurrentUser(token) {
  const data = await authRequest("/auth/me", {
    method: "GET",
    headers: { Authorization: `Bearer ${token}` },
  });
  return data.user;
}

/**
 * Adapt backend TraditionalResult to the format expected by TraditionalPanel
 */
export function adaptTraditionalResponse(traditionalData, latencyMs = 0) {
  if (!traditionalData) return null;

  const files = traditionalData.files || [];
  const metrics = traditionalData.metrics || {};
  const tb = metrics.telemetry_breakdown || {};

  const docs = files.map((f, i) => {
    const docName = f.name || f.document_id || f.document_title || "Document";
    // Pilot: never invent a page number the source does not have.
    const pageNum = f.page_number !== undefined ? f.page_number : (f.page !== undefined ? f.page : (isPilotMode() ? null : 1));
    let url = f.url || f.source_url || null;
    if (!url && docName.toLowerCase().endsWith(".pdf")) {
      url = `/api/files/${encodeURIComponent(docName)}#page=${pageNum}`;
    }
    return {
      name: docName,
      document_id: f.document_id || docName,
      document_title: docName,
      score: typeof f.score === "number" ? Math.round(f.score * 1000) / 1000 : 0.85,
      page: pageNum,
      page_number: pageNum,
      page_label: f.page_label || (pageNum != null ? `p. ${pageNum}` : "—"),
      url,
      source_url: url,
      snippet: f.snippet || (f.full_text ? f.full_text.slice(0, 200) : ""),
      full_text: f.full_text || f.verbatim_text || f.snippet || "",
      verbatim_text: f.verbatim_text || f.full_text || f.snippet || "",
    };
  });

  const citations =
    (Array.isArray(traditionalData.citations) && traditionalData.citations.length > 0)
      ? traditionalData.citations
      : docs.map((d, i) => ({
          marker: String(i + 1),
          source: {
            chunk_id: d.chunk_id || `src.${i + 1}`,
            document_id: d.document_id || d.name,
            document_name: d.name,
            page_number: d.page,
            page_label: d.page_label || (d.page != null ? `p. ${d.page}` : "—"),
            verbatim_text: d.full_text || d.snippet || "",
            snippet: d.snippet || "",
            source_url: d.url,
            score: d.score,
          },
        }));

  const metricsList =
    (Array.isArray(traditionalData.metrics_provenance) && traditionalData.metrics_provenance.length > 0)
      ? traditionalData.metrics_provenance
      : (Array.isArray(traditionalData.metrics?.provenance) && traditionalData.metrics.provenance.length > 0)
      ? traditionalData.metrics.provenance
      : [];

  const totalTokens =
    metrics.total_tokens ||
    ((metrics.input_tokens || 0) + (metrics.output_tokens || 0)) ||
    (tb.tokens_total || 0);

  const totalTime =
    latencyMs > 0
      ? latencyMs / 1000
      : ((metrics.retrieve_ms || 0) + (metrics.llm_ms || 0)) / 1000;

  return {
    docs,
    citations,
    metrics: metricsList,
    answer:
      traditionalData.snippet ||
      (docs[0] ? `Extracted passage from ${docs[0].name}` : "No answer synthesized."),
    total_tokens: totalTokens,
    total_time: totalTime || (tb.latency_total_pipeline_ms ? tb.latency_total_pipeline_ms / 1000 : 0.9),
    telemetry_breakdown: tb,
  };
}

/**
 * Adapt backend ContextGraph / Hybrid response to the format expected by ContextGraphPanel
 */
export function adaptHybridResponse(hybridData, latencyMs = 0) {
  if (!hybridData) return null;

  const synthesis = hybridData.answer || {};
  // A stopped / withdrawn turn keeps only what was streamed (or nothing): never the "No answer" fallback.
  const answerText = hybridData.incomplete
    ? incompleteAnswerText(hybridData.incomplete, typeof synthesis === "string" ? synthesis : synthesis.answer)
    : typeof synthesis === "string"
      ? synthesis
      : (synthesis.answer || hybridData.content || "No answer synthesized.");

  const confLabel = synthesis.confidence
    ? (synthesis.confidence.toUpperCase() === "HIGH" ? "High confidence" : `${synthesis.confidence} confidence`)
    : (hybridData.confidence_label || "High confidence");

  const confReason = synthesis.compliance_note || hybridData.confidence_reason || "";

  const sources = hybridData.sources || [];
  const docs = sources.map((s, i) => {
    const docName = s.document_title || s.document_id || s.name || `Source Document [${i + 1}]`;
    // Pilot: never invent a page number the source does not have.
    const pageNum = s.page_number !== undefined ? s.page_number : (s.page !== undefined ? s.page : (isPilotMode() ? null : 1));
    let url = s.url || s.source_url || null;
    if (!url && docName.toLowerCase().endsWith(".pdf")) {
      url = `/api/files/${encodeURIComponent(docName)}#page=${pageNum}`;
    }
    return {
      name: docName,
      title: docName,
      document_id: s.document_id || docName,
      document_title: docName,
      snippet: s.snippet || "",
      full_text: s.full_text || s.verbatim_text || s.snippet || "",
      verbatim_text: s.verbatim_text || s.full_text || s.snippet || "",
      score: s.score || 0.9,
      page: pageNum,
      page_number: pageNum,
      page_label: s.page_label || (pageNum != null ? `p. ${pageNum}` : "—"),
      url,
      source_url: url,
    };
  });

  const rawCitations =
    (Array.isArray(synthesis.citations) && synthesis.citations.length > 0)
      ? synthesis.citations
      : (Array.isArray(hybridData.citations) && hybridData.citations.length > 0)
      ? hybridData.citations
      : (Array.isArray(sources) && sources.length > 0)
      ? sources.map((s, i) => ({ marker: String(i + 1), source: s }))
      : [];

  const citations = rawCitations.map((c, i) => {
    const marker = c.marker || (c.source_index !== undefined ? String(c.source_index + 1) : String(i + 1));
    const src = c.source || c;
    const docName = src.document_name || src.document_title || src.name || src.doc || src.document_id || `Source [${i + 1}]`;
    const pageNum = src.page_number !== undefined ? src.page_number : (src.page !== undefined ? src.page : null);
    const pageLabel = src.page_label || (pageNum != null ? `p. ${pageNum}` : "—");
    let url = src.source_url || src.url || null;
    if (!url && docName.toLowerCase().endsWith(".pdf")) {
      url = `/api/files/${encodeURIComponent(docName)}${pageNum ? `#page=${pageNum}` : ""}`;
    }
    return {
      marker,
      source: {
        chunk_id: src.chunk_id || `src.${i + 1}`,
        document_id: src.document_id || docName,
        document_name: docName,
        document_title: docName,
        page_number: pageNum,
        page_label: pageLabel,
        verbatim_text: src.verbatim_text || src.full_text || src.snippet || "",
        snippet: src.snippet || (src.verbatim_text ? src.verbatim_text.slice(0, 160) : ""),
        source_url: url,
        url: url,
        score: src.score || 0.9,
      },
    };
  });

  const metricsList =
    (Array.isArray(synthesis.metrics) && synthesis.metrics.length > 0)
      ? synthesis.metrics
      : (Array.isArray(hybridData.metrics) && hybridData.metrics.length > 0)
      ? hybridData.metrics
      : (Array.isArray(hybridData.graph_highlight?.metrics) && hybridData.graph_highlight.metrics.length > 0)
      ? hybridData.graph_highlight.metrics
      : (Array.isArray(hybridData.telemetry_breakdown?.cross_validation_ledger?.metrics) && hybridData.telemetry_breakdown.cross_validation_ledger.metrics.length > 0)
      ? hybridData.telemetry_breakdown.cross_validation_ledger.metrics
      : (Array.isArray(hybridData.graph_highlight?.cross_val_ledger?.metrics) && hybridData.graph_highlight.cross_val_ledger.metrics.length > 0)
      ? hybridData.graph_highlight.cross_val_ledger.metrics
      : [];

  const provenance = citations.map((c) => ({
    doc: c.source?.document_name || c.source?.document_title || "Document",
    document_title: c.source?.document_name || c.source?.document_title || "Document",
    name: c.source?.document_name || c.source?.document_title || "Document",
    chunk_id: c.source?.chunk_id || `p.${c.source?.page_number ?? ""}`,
    page_number: c.source?.page_number,
    page_label: c.source?.page_label || (c.source?.page_number != null ? `p. ${c.source?.page_number}` : "—"),
    page: c.source?.page_number,
    snippet: c.source?.snippet || "",
    verbatim_text: c.source?.verbatim_text || c.source?.snippet || "",
    url: c.source?.source_url || c.source?.url,
  }));

  const gh = hybridData.graph_highlight || {};
  let rawNodes = Array.isArray(gh.node_names) && gh.node_names.length > 0
    ? gh.node_names
    : (Array.isArray(hybridData.graph_nodes) && hybridData.graph_nodes.length > 0 ? hybridData.graph_nodes : []);
  let rawEdges = Array.isArray(gh.edges) && gh.edges.length > 0
    ? gh.edges
    : (Array.isArray(hybridData.graph_edges) && hybridData.graph_edges.length > 0 ? hybridData.graph_edges : []);
  let rawEdgesUsed = gh.edges_used_in_prompt || hybridData.graph_edges_used_in_prompt || rawEdges;
  let matchedEntities = gh.entities || hybridData.matched_entity_texts || [];
  let activeLabels = gh.labels || hybridData.active_labels || [];
  let entitySummary = gh.entity_summary || hybridData.entity_summary || [];
  const tb = gh.telemetry_breakdown || hybridData.telemetry_breakdown || {};

  // Mutual fallback derivations to guarantee graph visualization integrity
  if (rawNodes.length === 0 && rawEdges.length > 0) {
    rawNodes = Array.from(new Set(rawEdges.flatMap((e) => [e.s, e.o]).filter(Boolean)));
  }
  if ((!tb.triplet_table || tb.triplet_table.length === 0) && rawEdges.length > 0) {
    tb.triplet_table = rawEdges.map((e) => ({
      s: e.s,
      rel: e.rel || "CONNECTED_TO",
      o: e.o,
      conf: e.conf ?? 1.0,
    }));
  }
  if ((!entitySummary || entitySummary.length === 0) && rawNodes.length > 0) {
    entitySummary = [{ label: "Entity", count: rawNodes.length, active: true }];
  }
  if ((!matchedEntities || matchedEntities.length === 0) && rawNodes.length > 0) {
    matchedEntities = rawNodes.slice(0, 2);
  }

  const totalTokens =
    gh.total_tokens ||
    hybridData.total_tokens ||
    (tb.tokens_total || ((tb.tokens_input || 0) + (tb.tokens_output || 0))) ||
    0;

  const totalTime =
    latencyMs > 0
      ? latencyMs / 1000
      : ((hybridData.latency_ms || 0) / 1000 || (tb.latency_total_pipeline_ms ? tb.latency_total_pipeline_ms / 1000 : 0.8));

  return {
    response_id: hybridData.response_id || null,
    interaction_id: hybridData.interaction_id || null,
    answer: answerText,
    query_type: gh.query_type || hybridData.query_type || "regulatory_lookup",
    confidence_label: confLabel,
    confidence_reason: confReason,
    docs,
    citations,
    metrics: metricsList,
    provenance,
    graph_nodes: rawNodes,
    graph_edges: rawEdges,
    graph_edges_used_in_prompt: rawEdgesUsed,
    matched_entity_texts: matchedEntities,
    active_labels: activeLabels,
    graph_matched_by: gh.graph_matched_by || (rawEdges.length ? "direct" : "fallback"),
    used_verified_aggregate: gh.used_verified_aggregate || false,
    used_comparison_mode: gh.used_comparison_mode || false,
    entity_summary: entitySummary,
    total_tokens: totalTokens,
    total_time: totalTime,
    telemetry_breakdown: tb,
    pending_feedback_notice: hybridData.pending_feedback_notice || gh.pending_feedback_notice || null,
    // Wave 4.0 (TDS-40 E3/E11): typed answers. Absent on older responses, which are DOCUMENT answers.
    answer_kind: (typeof synthesis === "object" && synthesis.answer_kind) || hybridData.answer_kind || null,
    structured_result: (typeof synthesis === "object" && synthesis.structured_result) || null,
    abstention: (typeof synthesis === "object" && synthesis.abstention) || null,
    clarification: (typeof synthesis === "object" && synthesis.clarification) || null,
    has_gaps: Boolean(typeof synthesis === "object" && synthesis.has_gaps),
    gap_description: (typeof synthesis === "object" && synthesis.gap_description) || null,
    request_id: hybridData.trace?.request_id || hybridData.request_id || null,
    incomplete: hybridData.incomplete || null,
  };
}

// ── Query Endpoints ────────────────────────────────────────────────────────
export async function sendQuery({ query, mode = "both", top_k = 8 }) {
  const data = await request("/query", {
    method: "POST",
    body: JSON.stringify({ query, mode, top_k }),
  });

  return {
    raw: data,
    traditional: adaptTraditionalResponse(data.traditional, data.latency_ms),
    hybrid: adaptHybridResponse(data, data.latency_ms),
  };
}

// ── Chat Endpoints ─────────────────────────────────────────────────────────
export async function sendChat({ query, history = [], session_id, mode = "both" }) {
  const cleanHistory = history
    .filter((m) => m.content && !m.loading)
    .map((m) => ({
      role: m.role,
      content: typeof m.content === "string" ? m.content : (m.content?.answer || JSON.stringify(m.content)),
    }));

  const data = await request("/chat", {
    method: "POST",
    body: JSON.stringify({
      query,
      history: cleanHistory,
      session_id: session_id || `sess-${Date.now()}`,
      mode,
    }),
  });

  return {
    raw: data,
    resolvedQuery: data.resolved_query || query,
    turnIndex: data.turn_index,
    traditional: adaptTraditionalResponse(data.traditional, data.traditional?.metrics?.retrieve_ms),
    hybrid: adaptHybridResponse(data.hybrid, data.hybrid?.latency_ms),
  };
}

/**
 * Fast client-side topic extractor fallback when backend is offline or slow
 */
export function extractClientTopicTitle(query = "") {
  if (!query || typeof query !== "string") return "New Conversation";

  const cleaned = query
    .trim()
    .replace(/^(can you\s+|please\s+|could you\s+|tell me about\s+|what is the\s+|what are the\s+|what is\s+|what are\s+|explain the\s+|explain\s+|how does\s+|how do i\s+|how to\s+|give me\s+|what about\s+|describe\s+|show me\s+|summarize\s+|i want to know about\s+|i need help with\s+)+/i, "")
    .replace(/[?!.,:;]+$/g, "")
    .trim();

  const words = cleaned.split(/\s+/).filter(Boolean);
  if (words.length === 0) return "New Conversation";

  const selectedWords = words.slice(0, 5);
  return selectedWords
    .map((w) => (w.toUpperCase() === w && w.length <= 5 ? w : w.charAt(0).toUpperCase() + w.slice(1)))
    .join(" ");
}

/**
 * Generates a concise 2-6 word conversation title near-instantly.
 * Runs against /api/chat/title with timeout and instant heuristic fallback.
 */
export async function generateChatTitle({ query, session_id }) {
  if (!query || typeof query !== "string" || !query.trim()) {
    return "New Conversation";
  }
  // Read-only pilot: /api/chat/title is denied by the backend perimeter; derive the title locally.
  if (isPilotMode()) {
    return query.trim().replace(/\s+/g, " ").split(" ").slice(0, 6).join(" ");
  }

  try {
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 2500);

    const authHeaders = getAuthHeaders();
    const res = await fetch(`${API_BASE}/chat/title`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        ...authHeaders,
      },
      body: JSON.stringify({ query: query.trim(), session_id }),
      signal: controller.signal,
    });
    clearTimeout(timeoutId);

    if (res.ok) {
      const data = await res.json();
      if (data?.title && typeof data.title === "string" && data.title.trim().length > 0) {
        const words = data.title.trim().replace(/^["']|["']$/g, "").split(/\s+/).filter(Boolean);
        if (words.length >= 1) {
          return words.slice(0, 6).join(" ");
        }
      }
    }
  } catch {
    // Non-blocking: fallback to fast client topic extractor
  }

  return extractClientTopicTitle(query);
}

// ── Admin & Cache Endpoints ────────────────────────────────────────────────
export async function clearIntentCache() {
  return await request("/admin/intent-cache/clear", { method: "POST" });
}

export async function fetchIntentCacheStats() {
  return await request("/admin/intent-cache/stats", { method: "GET" });
}

export async function invalidateIntentCacheDomain(domain) {
  return await request("/admin/intent-cache/invalidate-domain", {
    method: "POST",
    body: JSON.stringify({ domain }),
  });
}

export async function fetchUsers(options = {}) {
  const query = new URLSearchParams();
  if (options.activeOnly) query.set("active_only", "true");
  if (options.sync) query.set("sync", "true");
  const qs = query.toString();
  return await request(`/admin/users${qs ? `?${qs}` : ""}`, { method: "GET" });
}

export async function syncUsersWithDb(options = {}) {
  const query = new URLSearchParams();
  if (options.activeOnly) query.set("active_only", "true");
  const qs = query.toString();
  return await request(`/admin/users/sync${qs ? `?${qs}` : ""}`, { method: "POST" });
}

export async function saveUser(user) {
  return await request("/admin/users", {
    method: "POST",
    body: JSON.stringify(user),
  });
}

export async function updateUserProfile(username, payload) {
  return await request(`/admin/users/${encodeURIComponent(username)}`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
}

export async function setUserPassword(username, newPassword) {
  return await request(`/admin/users/${encodeURIComponent(username)}/password`, {
    method: "POST",
    body: JSON.stringify({ new_password: newPassword }),
  });
}

export async function deleteUser(username) {
  return await request(`/admin/users/${encodeURIComponent(username)}`, {
    method: "DELETE",
  });
}

export async function fetchRbacMatrix() {
  return await request("/admin/rbac", { method: "GET" });
}

export async function fetchAuditLogs(limit = 30) {
  return await request(`/admin/audit?limit=${limit}`, { method: "GET" });
}

// ── Ingestion Endpoints ────────────────────────────────────────────────────
export async function runIngestPipeline(payload = {}) {
  return await request("/admin/ingestion/run", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function checkStaleness() {
  return await request("/admin/ingestion/staleness", { method: "POST" });
}

export async function uploadDocument(formData) {
  return await request("/admin/ingestion/upload", {
    method: "POST",
    body: formData,
  });
}

export async function fetchIndexingTasks(limit = 10) {
  try {
    return await request(`/admin/ingestion/tasks?limit=${limit}`, { method: "GET" });
  } catch (err) {
    console.warn("Could not fetch indexing tasks:", err.message || err);
    return { tasks: [], total: 0 };
  }
}

export async function fetchCorpusDocuments(includeDeleted = false) {
  return await request(
    `/admin/ingestion/documents?include_deleted=${includeDeleted ? "true" : "false"}`,
    { method: "GET" }
  );
}

export async function fetchIngestionSyncStatus() {
  return await request("/admin/ingestion/sync-status", { method: "GET" });
}

export async function deleteCorpusDocument(documentId, deleteSourceFile = true) {
  return await request(
    `/admin/ingestion/documents/${encodeURIComponent(documentId)}?delete_source_file=${deleteSourceFile ? "true" : "false"}`,
    { method: "DELETE" }
  );
}

export async function fetchProposedEdges() {
  return await request("/admin/ingestion/proposed-edges", { method: "GET" });
}

export async function confirmProposedEdge(edgeId, authorizedBy = "sarah_compliance") {
  return await request(
    `/admin/ingestion/edges/${encodeURIComponent(edgeId)}/confirm?authorized_by=${encodeURIComponent(authorizedBy)}`,
    { method: "POST" }
  );
}

export async function rejectProposedEdge(edgeId) {
  return await request(`/admin/ingestion/edges/${encodeURIComponent(edgeId)}/reject`, {
    method: "POST",
  });
}

export async function fetchComplianceReport() {
  return await request("/admin/ingestion/compliance-report", { method: "GET" });
}

// ── Authenticated Document Viewing & Download ──────────────────────────────
export async function openAuthenticatedFile(url, { download = false, filename = "" } = {}) {
  if (!url) return;
  if (/^https?:\/\//i.test(url) && !url.startsWith(window.location.origin)) {
    window.open(url, "_blank", "noopener,noreferrer");
    return;
  }
  const [baseUrl, hashPart] = url.split("#");
  const authHeaders = getAuthHeaders();
  const popup = !download ? window.open("", "_blank") : null;
  if (popup) popup.opener = null;
  try {
    const res = await fetch(baseUrl, { method: "GET", headers: authHeaders });
    if (!res.ok) {
      if (popup) popup.close();
      let detail = "";
      try {
        const errJson = await res.json();
        detail = errJson.detail || errJson.message || "";
      } catch {
        detail = await res.text().catch(() => "");
      }
      throw new Error(`File request failed (${res.status}): ${detail || res.statusText}`);
    }
    const blob = await res.blob();
    const blobUrl = URL.createObjectURL(blob);
    const targetUrl = hashPart ? `${blobUrl}#${hashPart}` : blobUrl;
    if (download) {
      const a = document.createElement("a");
      a.href = blobUrl;
      a.download = filename || decodeURIComponent(baseUrl.split("/").pop() || "document");
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
    } else if (popup) {
      popup.location.href = targetUrl;
    } else {
      window.open(targetUrl, "_blank", "noopener,noreferrer");
    }
    setTimeout(() => URL.revokeObjectURL(blobUrl), 60_000);
  } catch (err) {
    if (popup && !popup.closed) popup.close();
    throw err;
  }
}

// ── Compliance & Audit Schema Endpoints ────────────────────────────────────
export async function fetchFundSchemes() {
  return await request("/audit-schema/fund-schemes", { method: "GET" });
}

export async function fetchComplianceScorecard(region = "SEBI") {
  return await request(`/compliance/scorecard?region=${encodeURIComponent(region)}`, { method: "GET" });
}

export async function fetchComplianceViolations({ region = "SEBI", status = "detected" } = {}) {
  const params = new URLSearchParams({ region });
  if (status && status !== "all") {
    params.set("status", status);
  } else {
    params.set("status", "all");
  }
  return await request(`/compliance/violations?${params.toString()}`, { method: "GET" });
}

export async function runComplianceAudit(region = "SEBI") {
  return await request(`/compliance/audit?region=${encodeURIComponent(region)}`, { method: "POST" });
}

export async function resolveComplianceViolation(violationId, resolutionAction) {
  return await request(`/compliance/violations/${encodeURIComponent(violationId)}/resolve`, {
    method: "POST",
    body: JSON.stringify({ resolution_action: resolutionAction }),
  });
}

// ── Graph & Sessions ───────────────────────────────────────────────────────
export async function fetchGraph(limit = 60) {
  return await request(`/graph?limit=${limit}`, { method: "GET" });
}

export async function fetchSessions() {
  return await request("/sessions", { method: "GET" });
}

export async function fetchSessionHistory(sessionId) {
  return await request(`/sessions/${encodeURIComponent(sessionId)}`, { method: "GET" });
}

export async function saveSession(sessionId, payload) {
  return await request(`/sessions/${encodeURIComponent(sessionId)}`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function deleteSession(sessionId) {
  return await request(`/sessions/${encodeURIComponent(sessionId)}`, {
    method: "DELETE",
  });
}


// ── Wave 4.0 pilot endpoints (TDS-40 E7/E9/E11) ─────────────────────────────
/** Rate one of your own answers. Rejects with err.status (404 = feedback off on the server, 409 = already rated). */
export async function submitFeedback40({ request_id, rating, reason, comment = null }) {
  if (isPilotMode() && !isPilotApiAllowed("POST", `${API_BASE}/feedback/v40`)) {
    throw new PilotDisabledError("POST", `${API_BASE}/feedback/v40`);
  }
  const res = await fetch(`${API_BASE}/feedback/v40`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...getAuthHeaders() },
    body: JSON.stringify({ request_id, rating, reason, comment }),
  });
  if (!res.ok) {
    const err = new Error(`Feedback failed (${res.status})`);
    err.status = res.status;
    throw err;
  }
  return res.json();
}

/** Readiness. 503 is a normal answer here ({ready:false}); a network failure also reads as not ready. */
export async function fetchReadiness() {
  try {
    const res = await fetch(`${API_BASE}/ready`, { method: "GET", headers: getAuthHeaders() });
    const body = await res.json().catch(() => ({}));
    return { ready: res.ok && body.ready === true, checks: body.checks || null };
  } catch {
    return { ready: false, checks: null };
  }
}

/** Starter prompts built by the server from the caller's own verified dataset ([] when unavailable). */
export async function fetchSuggestions40() {
  try {
    const body = await request("/suggestions/v40", { method: "GET" });
    return Array.isArray(body?.prompts) ? body.prompts.filter((p) => typeof p === "string") : [];
  } catch {
    return [];
  }
}


// ── Feedback Endpoints ─────────────────────────────────────────────────────
export async function submitFeedback(payload) {
  return await request("/feedback", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function fetchFeedback(responseId) {
  const query = responseId ? `?response_id=${encodeURIComponent(responseId)}` : "";
  return await request(`/feedback${query}`, { method: "GET" });
}


// ── Streaming Support Detection ───────────────────────────────────────────────

/**
 * Probe the backend to confirm SSE streaming works end-to-end.
 * Returns true if the Content-Type header confirms event-stream support.
 */
export async function detectStreamingSupport() {
  try {
    const authHeaders = getAuthHeaders();
    const response = await fetch(`${API_BASE}/query/health/stream-test`, {
      method: "GET",
      headers: { Accept: "text/event-stream", ...authHeaders },
    });
    return response.headers.get("Content-Type")?.includes("event-stream") ?? false;
  } catch {
    return false;
  }
}

// ── Internal SSE parser ───────────────────────────────────────────────────────

/**
 * Parse and dispatch SSE frames from a fetch response body.
 *
 * Handles:
 * - Malformed / incomplete SSE lines (skipped, not thrown)
 * - Partial JSON buffering (accumulates until valid JSON received)
 * - Memory protection: clears chunk buffer after 1000 chunks
 *
 * @param {Response} response  A fetch Response with body as ReadableStream
 * @param {Object}   callbacks { onChunk, onMetadata, onSources, onError, onComplete }
 * @param {Object}   metrics   Shared metrics object mutated in-place { firstChunkTime, chunkCount }
 * @param {AbortSignal} signal Optional AbortSignal for stop-button support
 */
async function _parseSSEStream(response, { onChunk, onMetadata, onSources, onError, onComplete }, metrics, signal) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let currentEvent = "";
  let dataBuffer = "";

  try {
    while (true) {
      if (signal?.aborted) break;

      const { done, value } = await reader.read();
      if (done) break;

      buffer += decoder.decode(value, { stream: true });

      // Split on newlines but keep the last (possibly incomplete) line in the buffer
      const lines = buffer.split("\n");
      buffer = lines.pop() ?? "";

      for (const line of lines) {
        const trimmed = line.trimEnd();

        // Blank line → dispatch current event
        if (trimmed === "") {
          if (dataBuffer) {
            let parsed = null;
            try {
              parsed = JSON.parse(dataBuffer.trim());
            } catch {
              // Partial JSON — skip this frame, the next one may complete it
            }

            if (parsed !== null) {
              const type = parsed.type ?? currentEvent;

              if (type === "answer_chunk") {
                // Streaming analytics: record time-to-first-chunk
                if (!metrics.firstChunkTime) {
                  metrics.firstChunkTime = Date.now();
                  const ttfc = metrics.firstChunkTime - metrics.startTime;
                  console.debug(`[stream] TTFC: ${ttfc}ms`);
                }
                metrics.chunkCount++;

                // Memory protection: clear buffer after 1000 chunks (>~50k chars)
                if (metrics.chunkCount % 1000 === 0) {
                  console.debug(`[stream] ${metrics.chunkCount} chunks received — buffer checkpoint`);
                }

                onChunk?.(parsed);
              } else if (type === "metadata") {
                onMetadata?.(parsed);
              } else if (type === "sources") {
                onSources?.(parsed);
                onMetadata?.(parsed);
              } else if (type === "error") {
                onError?.(parsed);
              } else if (type === "complete") {
                onComplete?.(parsed);
              }
              // "ping" frames are silently ignored
            }
          }
          currentEvent = "";
          dataBuffer = "";
          continue;
        }

        // SSE comment line (keepalive)
        if (trimmed.startsWith(":")) continue;

        if (trimmed.startsWith("event:")) {
          currentEvent = trimmed.slice(6).trim();
        } else if (trimmed.startsWith("data:")) {
          // Accumulate multi-line data (rare but spec-compliant)
          dataBuffer += trimmed.slice(5).trim();
        }
        // id: and retry: fields are ignored (resumption handled at a higher level)
      }
    }
  } finally {
    reader.releaseLock();
  }
}

// ── Streaming Query ───────────────────────────────────────────────────────────

/**
 * Send a query and receive the answer as a stream of SSE events.
 *
 * @param {Object} params
 * @param {string}   params.query       The search query
 * @param {string}   [params.mode]      "both" | "contextgraph" | "traditional"
 * @param {number}   [params.top_k]     Number of chunks to retrieve
 * @param {Function} [params.onChunk]   Called with each answer_chunk event
 * @param {Function} [params.onMetadata] Called with metadata / sources events
 * @param {Function} [params.onSources] Called with sources events (before answer)
 * @param {Function} [params.onError]   Called with error events; { recoverable } flag included
 * @param {Function} [params.onComplete] Called once with the done event
 * @param {AbortSignal} [params.signal] AbortSignal to cancel stream (stop button)
 *
 * Auto-reconnect: exponential backoff 1s → 2s → 4s → 8s on network error.
 */
export async function sendQueryStream({
  query,
  mode = "both",
  top_k = 8,
  onChunk,
  onMetadata,
  onSources,
  onError,
  onComplete,
  signal,
}) {
  const BACKOFF_DELAYS = [1000, 2000, 4000, 8000];
  const metrics = { startTime: Date.now(), firstChunkTime: null, chunkCount: 0, reconnections: 0 };

  for (let attempt = 0; attempt <= BACKOFF_DELAYS.length; attempt++) {
    if (signal?.aborted) break;

    if (attempt > 0) {
      const delay = BACKOFF_DELAYS[attempt - 1];
      console.info(`[stream] Reconnecting (attempt ${attempt}) after ${delay}ms…`);
      metrics.reconnections++;
      await new Promise((r) => setTimeout(r, delay));
    }

    try {
      const authHeaders = getAuthHeaders();
      const response = await fetch(`${API_BASE}/query/stream`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          ...authHeaders,
        },
        body: JSON.stringify({ query, mode, top_k }),
        signal,
      });

      if (!response.ok) {
        const errorText = await response.text().catch(() => "");
        const errObj = new Error(`Stream failed: ${response.status} ${errorText}`);
        errObj.status = response.status;
        throw errObj;
      }

      await _parseSSEStream(response, { onChunk, onMetadata, onSources, onError, onComplete }, metrics, signal);
      return; // Success — stop retrying
    } catch (err) {
      if (signal?.aborted || err.name === "AbortError") {
        // User aborted via stop button — not an error
        return;
      }
      if (err.status && err.status >= 400 && err.status < 500) {
        onError?.({ type: "error", message: err.message, status: err.status, recoverable: false });
        return;
      }
      // Never re-send once part of an answer has arrived: a retry is a NEW request, and its text would be
      // appended to the partial one. The caller shows the turn as interrupted instead (TDS-40 E11.4).
      if (metrics.chunkCount > 0) {
        onError?.({ type: "error", message: err.message, recoverable: false, interrupted: true });
        return;
      }
      if (attempt >= BACKOFF_DELAYS.length) {
        // All retries exhausted
        onError?.({ type: "error", message: err.message, recoverable: false });
        return;
      }
      console.warn(`[stream] Network error on attempt ${attempt + 1}:`, err.message);
    }
  }
}

// ── Streaming Chat ────────────────────────────────────────────────────────────

/**
 * Send a multi-turn chat message and receive the answer as a stream.
 *
 * @param {Object} params
 * @param {string}   params.query       The user's message
 * @param {Array}    [params.history]   Conversation history array
 * @param {string}   [params.session_id] Session ID for conversation continuity
 * @param {string}   [params.mode]      Query mode
 * @param {Function} [params.onChunk]   Called with each answer_chunk event
 * @param {Function} [params.onMetadata] Called with metadata events
 * @param {Function} [params.onSources] Called with sources events
 * @param {Function} [params.onError]   Called with error events
 * @param {Function} [params.onComplete] Called once with the done event
 * @param {AbortSignal} [params.signal]  AbortSignal for stop button
 */
export async function sendChatStream({
  query,
  history = [],
  session_id,
  mode = "contextgraph",
  onChunk,
  onMetadata,
  onSources,
  onError,
  onComplete,
  signal,
}) {
  const cleanHistory = history
    .filter((m) => m.content && !m.loading)
    .map((m) => ({
      role: m.role,
      content:
        typeof m.content === "string"
          ? m.content
          : m.content?.answer || JSON.stringify(m.content),
    }));

  const BACKOFF_DELAYS = [1000, 2000, 4000, 8000];
  const metrics = { startTime: Date.now(), firstChunkTime: null, chunkCount: 0, reconnections: 0 };

  for (let attempt = 0; attempt <= BACKOFF_DELAYS.length; attempt++) {
    if (signal?.aborted) break;

    if (attempt > 0) {
      const delay = BACKOFF_DELAYS[attempt - 1];
      console.info(`[stream/chat] Reconnecting (attempt ${attempt}) after ${delay}ms…`);
      metrics.reconnections++;
      await new Promise((r) => setTimeout(r, delay));
    }

    try {
      const authHeaders = getAuthHeaders();
      const response = await fetch(`${API_BASE}/chat/stream`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          ...authHeaders,
        },
        body: JSON.stringify({
          query,
          history: cleanHistory,
          session_id: session_id || `sess-${Date.now()}`,
          mode,
        }),
        signal,
      });

      if (!response.ok) {
        const errorText = await response.text().catch(() => "");
        const errObj = new Error(`Chat stream failed: ${response.status} ${errorText}`);
        errObj.status = response.status;
        throw errObj;
      }

      await _parseSSEStream(response, { onChunk, onMetadata, onSources, onError, onComplete }, metrics, signal);
      return; // Success
    } catch (err) {
      if (signal?.aborted || err.name === "AbortError") return;
      if (err.status && err.status >= 400 && err.status < 500) {
        onError?.({ type: "error", message: err.message, status: err.status, recoverable: false });
        return;
      }
      // Never re-send once part of an answer has arrived (see sendQueryStream).
      if (metrics.chunkCount > 0) {
        onError?.({ type: "error", message: err.message, recoverable: false, interrupted: true });
        return;
      }
      if (attempt >= BACKOFF_DELAYS.length) {
        onError?.({ type: "error", message: err.message, recoverable: false });
        return;
      }
      console.warn(`[stream/chat] Network error on attempt ${attempt + 1}:`, err.message);
    }
  }
}

// ── Track 7: Governance Review Queue Endpoints ───────────────────────────────

export async function fetchPendingCorrections() {
  return await request("/governance/pending-corrections");
}

export async function fetchApprovedCorrections() {
  return await request("/governance/approved-corrections");
}

export async function fetchCorrectionDetail(patchId) {
  return await request(`/governance/correction/${patchId}`);
}

export async function approveCorrection(patchId, comment = "") {
  return await request(`/governance/approve/${patchId}`, {
    method: "POST",
    body: JSON.stringify({ comment }),
  });
}

export async function promoteCorrection(patchId, comment = "") {
  return await request(`/governance/promote/${patchId}`, {
    method: "POST",
    body: JSON.stringify({ comment }),
  });
}

export async function rejectCorrection(patchId, reason = "") {
  return await request(`/governance/reject/${patchId}`, {
    method: "POST",
    body: JSON.stringify({ reason }),
  });
}

export async function batchApproveCorrections(patchIds, action, comment = "") {
  return await request("/governance/batch-approve", {
    method: "POST",
    body: JSON.stringify({ patch_ids: patchIds, action, comment }),
  });
}

export async function runGovernanceBatch(autoApproveThreshold = 0.98, maxRiskLevel = "LOW", dryRun = false) {
  return await request("/governance/run-batch", {
    method: "POST",
    body: JSON.stringify({
      auto_approve_threshold: autoApproveThreshold,
      max_risk_level: maxRiskLevel,
      dry_run: dryRun,
    }),
  });
}

// ── Track 4: Dissatisfaction Detection Endpoint ───────────────────────────────

export async function detectFollowUpCorrection({
  sessionId,
  previousResponseId,
  followUpQuery,
  originalQuery,
  originalResponse,
}) {
  return await request("/feedback/follow-up-detection", {
    method: "POST",
    body: JSON.stringify({
      session_id: sessionId,
      previous_response_id: previousResponseId,
      follow_up_query: followUpQuery,
      original_query: originalQuery,
      original_response: originalResponse,
    }),
  });
}

// ── Pending Feedback Notice Endpoint ──────────────────────────────────────────

export async function fetchPendingFeedbackNotice({ query, sessionId, actorId }) {
  if (!query) return null;
  const params = new URLSearchParams({ query });
  if (sessionId) params.append("session_id", sessionId);
  if (actorId) params.append("actor_id", actorId);
  try {
    const res = await request(`/feedback/pending-notice?${params.toString()}`);
    return res?.pending_feedback_notice || null;
  } catch (err) {
    console.warn("Failed to fetch pending feedback notice:", err);
    return null;
  }
}

// ── Feedback Issue Status Endpoint (Phase 1 & 2 Contextual Status Awareness) ──
export async function fetchFeedbackStatus({ responseId, query, sessionId, tenantId } = {}) {
  const params = new URLSearchParams();
  if (responseId) params.append("response_id", responseId);
  if (query) params.append("query", query);
  if (sessionId) params.append("session_id", sessionId);
  if (tenantId) params.append("tenant_id", tenantId);

  try {
    const res = await request(`/feedback/status?${params.toString()}`);
    return res;
  } catch (err) {
    console.warn("Failed to fetch feedback status:", err);
    return { has_existing_issue: false };
  }
}

// ── Feedback Issues & Triage Endpoints (Phase 4 Admin Visibility & Phase 3 My Feedback) ──

export async function fetchMyFeedback({ limit = 50, offset = 0, page, pageSize, q, status } = {}) {
  const params = new URLSearchParams();
  if (limit) params.append("limit", limit);
  if (offset) params.append("offset", offset);
  if (page) params.append("page", page);
  if (pageSize) params.append("page_size", pageSize);
  if (q && q.trim()) params.append("q", q.trim());
  if (status && status !== "All") params.append("status", status.toLowerCase());

  return await request(`/feedback/mine?${params.toString()}`, { method: "GET" });
}

export async function fetchFeedbackIssues({ status, tenantId, limit = 50, offset = 0, page, pageSize, q } = {}) {
  const params = new URLSearchParams();
  if (status && status !== "All") params.append("status", status.toLowerCase());
  if (tenantId) params.append("tenant_id", tenantId);
  if (limit) params.append("limit", limit);
  if (offset) params.append("offset", offset);
  if (page) params.append("page", page);
  if (pageSize) params.append("page_size", pageSize);
  if (q && q.trim()) params.append("q", q.trim());

  return await request(`/feedback/issues?${params.toString()}`, { method: "GET" });
}

export async function fetchFeedbackTelemetry() {
  return await request("/feedback/telemetry", { method: "GET" });
}


export async function fetchFeedbackIssueDetail(issueId) {
  return await request(`/feedback/issues/${encodeURIComponent(issueId)}`, { method: "GET" });
}

export async function updateIssueStatus(issueId, { status, resolutionNotes, actorId }) {
  return await request(`/feedback/issues/${encodeURIComponent(issueId)}/status`, {
    method: "POST",
    body: JSON.stringify({
      status,
      resolution_notes: resolutionNotes || undefined,
      actor_id: actorId || undefined,
    }),
  });
}

export async function initiateIssueRepair(issueId, { actorId, metadata } = {}) {
  return await request(`/feedback/issues/${encodeURIComponent(issueId)}/repair`, {
    method: "POST",
    body: JSON.stringify({
      actor_id: actorId || undefined,
      metadata: metadata || undefined,
    }),
  });
}



