import { useState, useEffect, useMemo, useCallback, useRef } from "react";
import {
  Users,
  Wrench,
  CheckCircle2,
  RotateCcw,
  RefreshCw,
  Eye,
  Tag,
  ChevronLeft,
  ChevronRight,
  ChevronDown,
  ChevronUp,
  MessageSquare,
  Copy,
  Check,
  Code2,
  Zap,
  X,
} from "lucide-react";
import TextInput from "../../components/widgets/TextInput";
import Selectbox from "../../components/widgets/Selectbox";
import Alert from "../../components/widgets/Alert";
import { useAppState } from "../../state/AppState";
import { FAILURE_TAXONOMY } from "../../constants/failureTaxonomy";
import { copyTextToClipboard } from "../../utils/promptUtils";
import {
  fetchFeedbackIssues,
  fetchFeedbackIssueDetail,
  fetchFeedbackTelemetry,
  updateIssueStatus,
  initiateIssueRepair,
} from "../../services/api";

const TAXONOMY_BY_CODE = Object.fromEntries(
  FAILURE_TAXONOMY.map((item) => [item.code.toUpperCase(), item])
);

const STATUS_PLAIN_MEANING = {
  reported: "Waiting for triage review",
  under_review: "Being reviewed by the team",
  in_repair: "Automated or manual fix in progress",
  resolved: "Fixed and verified",
  closed: "Closed",
  reopened: "Reopened after additional feedback",
};

function formatStatusLabel(statusSlug) {
  return (statusSlug || "reported")
    .replace(/_/g, " ")
    .replace(/\b\w/g, (c) => c.toUpperCase());
}

function formatDateTimeFriendly(value) {
  if (!value) return "Recent";
  const dt = new Date(value);
  if (Number.isNaN(dt.getTime())) return String(value);
  return dt.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

const STATUS_OPTIONS = [
  "All",
  "Reported",
  "Under_Review",
  "In_Repair",
  "Resolved",
  "Closed",
  "Reopened",
];

export default function AdminFeedbackIssuesTab() {
  const { activeUser } = useAppState();
  const currentActorId = activeUser?.username || "admin";

  const [issues, setIssues] = useState([]);
  const [totalCount, setTotalCount] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [successMsg, setSuccessMsg] = useState(null);

  // Filters & Server Search
  const [selectedStatus, setSelectedStatus] = useState("All");
  const [searchQuery, setSearchQuery] = useState("");

  // Pagination (Phase 5)
  const [currentPage, setCurrentPage] = useState(1);
  const pageSize = 10;
  const [cacheTelemetry, setCacheTelemetry] = useState(null);

  // Inspect Modal
  const [inspectingIssue, setInspectingIssue] = useState(null);
  const [inspectLoading, setInspectLoading] = useState(false);
  const [inspectError, setInspectError] = useState(null);
  const [showSubmissions, setShowSubmissions] = useState(false);
  const [showTechDetails, setShowTechDetails] = useState(false);
  const [expandedCommentIds, setExpandedCommentIds] = useState({});
  const [copiedId, setCopiedId] = useState(null);
  const inspectRequestRef = useRef(0);
  const copyTimerRef = useRef(null);
  const submissionsRef = useRef(null);

  // Resolution Modal
  const [resolvingIssue, setResolvingIssue] = useState(null);
  const [resolutionNotes, setResolutionNotes] = useState("");
  const [actionInProgress, setActionInProgress] = useState(false);

  const closeInspectModal = useCallback(() => {
    inspectRequestRef.current += 1;
    if (copyTimerRef.current) {
      clearTimeout(copyTimerRef.current);
      copyTimerRef.current = null;
    }
    setInspectingIssue(null);
    setInspectLoading(false);
    setInspectError(null);
    setShowSubmissions(false);
    setShowTechDetails(false);
    setExpandedCommentIds({});
    setCopiedId(null);
  }, []);

  const openInspectModal = useCallback(async (issue) => {
    if (!issue?.issue_id) return;
    const reqId = ++inspectRequestRef.current;
    setInspectingIssue(issue);
    setInspectLoading(true);
    setInspectError(null);
    setShowSubmissions(false);
    setShowTechDetails(false);
    setExpandedCommentIds({});
    setCopiedId(null);
    try {
      const fresh = await fetchFeedbackIssueDetail(issue.issue_id);
      if (inspectRequestRef.current === reqId && fresh) {
        setInspectingIssue(fresh);
      }
    } catch (err) {
      if (inspectRequestRef.current === reqId) {
        setInspectError(err?.message || "Could not refresh latest submissions; showing cached summary.");
      }
    } finally {
      if (inspectRequestRef.current === reqId) {
        setInspectLoading(false);
      }
    }
  }, []);

  const handleCopyText = useCallback(async (key, text) => {
    if (!text) return;
    const ok = await copyTextToClipboard(String(text));
    if (!ok) return;
    setCopiedId(key);
    if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
    copyTimerRef.current = setTimeout(() => {
      copyTimerRef.current = null;
      setCopiedId((prev) => (prev === key ? null : prev));
    }, 1800);
  }, []);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
    };
  }, []);

  useEffect(() => {
    if (!inspectingIssue && !resolvingIssue) return undefined;
    const onKeyDown = (e) => {
      if (e.key === "Escape") {
        if (resolvingIssue) {
          setResolvingIssue(null);
        } else if (inspectingIssue) {
          closeInspectModal();
        }
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [inspectingIssue, resolvingIssue, closeInspectModal]);

  const loadIssues = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const resp = await fetchFeedbackIssues({
        status: selectedStatus !== "All" ? selectedStatus.toLowerCase() : undefined,
        q: searchQuery.trim() || undefined,
        page: currentPage,
        pageSize: pageSize,
      });
      setIssues(resp?.items || []);
      setTotalCount(resp?.total || 0);

      try {
        const telem = await fetchFeedbackTelemetry();
        if (telem?.cache) setCacheTelemetry(telem.cache);
      } catch {
        // Non-blocking telemetry
      }
    } catch (err) {
      console.error("Failed to load feedback issues:", err);
      setError(err.message || "Failed to retrieve feedback issues.");
    } finally {
      setLoading(false);
    }
  }, [selectedStatus, searchQuery, currentPage, pageSize]);

  useEffect(() => {
    loadIssues();
  }, [loadIssues]);

  const totalPages = Math.max(1, Math.ceil(totalCount / pageSize));

  // Derived Summary Metrics
  const metrics = useMemo(() => {
    const total = totalCount || issues.length;
    let openCount = 0;
    let inRepairCount = 0;
    let resolvedCount = 0;
    let totalContributors = 0;

    issues.forEach((iss) => {
      totalContributors += iss.contributor_count || 1;
      if (iss.status === "in_repair") {
        inRepairCount += 1;
      } else if (iss.status === "resolved" || iss.status === "closed") {
        resolvedCount += 1;
      } else {
        openCount += 1;
      }
    });

    return { total, openCount, inRepairCount, resolvedCount, totalContributors };
  }, [issues, totalCount]);


  // Actions
  const handleInitiateRepair = async (issueId) => {
    setActionInProgress(true);
    setError(null);
    setSuccessMsg(null);
    try {
      const res = await initiateIssueRepair(issueId, { actorId: currentActorId });
      setSuccessMsg(
        `Repair task '${res.repair_task_id}' ${res.reused ? "reused" : "created"} for issue '${issueId}'.`
      );
      await loadIssues();
    } catch (err) {
      setError(err.message || "Failed to initiate repair task.");
    } finally {
      setActionInProgress(false);
    }
  };

  const handleUpdateStatus = async (issueId, newStatus, notes = null) => {
    setActionInProgress(true);
    setError(null);
    setSuccessMsg(null);
    try {
      await updateIssueStatus(issueId, {
        status: newStatus,
        resolutionNotes: notes,
        actorId: currentActorId,
      });
      setSuccessMsg(`Issue '${issueId}' transitioned to '${newStatus}'.`);
      setResolvingIssue(null);
      setResolutionNotes("");
      await loadIssues();
    } catch (err) {
      setError(err.message || `Failed to transition issue to '${newStatus}'.`);
    } finally {
      setActionInProgress(false);
    }
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "1.2rem" }}>
      {/* Title & Description */}
      <div>
        <h2 className="stHeader2" style={{ marginBottom: "0.25rem" }}>
          Feedback &amp; Triage
        </h2>
        <div className="stCaption">
          Monitor aggregated feedback issues, inspect contributor impact, initiate Repair Engine tasks, and manage the issue lifecycle.
        </div>
      </div>

      {/* Summary KPI Cards */}
      <div
        style={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fit, minmax(180px, 1fr))",
          gap: "0.75rem",
        }}
      >
        <div className="stMetric">
          <div className="stMetric-value">{metrics.total}</div>
          <div className="stMetric-label">Total Reported Issues</div>
        </div>
        <div className="stMetric">
          <div className="stMetric-value" style={{ color: "#d97706" }}>
            {metrics.openCount}
          </div>
          <div className="stMetric-label">Pending Review</div>
        </div>
        <div className="stMetric">
          <div className="stMetric-value" style={{ color: "#2563eb" }}>
            {metrics.inRepairCount}
          </div>
          <div className="stMetric-label">In Repair (Linked)</div>
        </div>
        <div className="stMetric">
          <div className="stMetric-value" style={{ color: "#7c3aed" }}>
            <span style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>
              <Users size={20} />
              {metrics.totalContributors}
            </span>
          </div>
          <div className="stMetric-label">Contributors Impacted</div>
        </div>
        <div className="stMetric">
          <div className="stMetric-value" style={{ color: "#16a34a" }}>
            {metrics.resolvedCount}
          </div>
          <div className="stMetric-label">Resolved / Closed</div>
        </div>
      </div>

      {/* Messages */}
      {error && <Alert type="error">{error}</Alert>}
      {successMsg && <Alert type="success">{successMsg}</Alert>}

      {/* Filters Bar */}
      <div
        style={{
          display: "flex",
          gap: "1rem",
          alignItems: "center",
          flexWrap: "wrap",
          padding: "0.75rem 1rem",
          background: "var(--color-surface)",
          border: "1px solid var(--color-border)",
          borderRadius: "var(--radius-md)",
        }}
      >
        <div style={{ flex: 1, minWidth: "240px" }}>
          <TextInput
            placeholder="Search query text, entities, issue ID..."
            value={searchQuery}
            onChange={(val) => {
              setSearchQuery(val);
              setCurrentPage(1);
            }}
          />
        </div>
        <div style={{ width: "180px" }}>
          <Selectbox
            options={STATUS_OPTIONS}
            value={selectedStatus}
            onChange={(val) => {
              setSelectedStatus(val);
              setCurrentPage(1);
            }}
          />
        </div>
        <button
          type="button"
          className="stButton kind-secondary"
          style={{ width: "auto", display: "inline-flex", alignItems: "center", gap: 6, padding: "0.5rem 0.9rem" }}
          onClick={loadIssues}
          disabled={loading}
          title="Refresh issue list"
        >
          <RefreshCw size={14} className={loading ? "spin" : ""} />
          <span>Refresh</span>
        </button>
        {cacheTelemetry && (
          <div
            style={{
              display: "inline-flex",
              alignItems: "center",
              gap: 5,
              fontSize: "11px",
              padding: "4px 8px",
              borderRadius: "12px",
              background: "#f0fdf4",
              border: "1px solid #bbf7d0",
              color: "#166534",
            }}
            title={`Hit Rate: ${cacheTelemetry.hit_rate_pct}% (${cacheTelemetry.hits} hits / ${cacheTelemetry.total_requests} reqs), Drift: ${cacheTelemetry.last_drift_size || 0}`}
          >
            <Zap size={11} style={{ color: "#16a34a" }} />
            <span>Cache: {cacheTelemetry.hit_rate_pct}%</span>
          </div>
        )}
      </div>


      {/* Issues Table */}
      <div
        style={{
          border: "1px solid var(--color-border)",
          borderRadius: "var(--radius-md)",
          overflow: "hidden",
          background: "var(--color-surface)",
        }}
      >
        <table style={{ width: "100%", borderCollapse: "collapse", fontSize: "12.5px" }}>
          <thead>
            <tr style={{ background: "var(--color-navy-100)", borderBottom: "1px solid var(--color-border)" }}>
              <th style={{ padding: "10px 12px", textAlign: "left", fontWeight: 600 }}>Query &amp; Entities</th>
              <th style={{ padding: "10px 12px", textAlign: "center", fontWeight: 600, width: "130px" }}>
                Contributors
              </th>
              <th style={{ padding: "10px 12px", textAlign: "center", fontWeight: 600, width: "120px" }}>
                Status
              </th>
              <th style={{ padding: "10px 12px", textAlign: "left", fontWeight: 600, width: "160px" }}>
                Repair Linkage
              </th>
              <th style={{ padding: "10px 12px", textAlign: "center", fontWeight: 600, width: "210px" }}>
                Triage Actions
              </th>
            </tr>
          </thead>
          <tbody>
            {loading && issues.length === 0 ? (
              <tr>
                <td colSpan={5} style={{ padding: "2rem", textAlign: "center", color: "var(--color-ink-500)" }}>
                  Loading feedback issues...
                </td>
              </tr>
            ) : issues.length === 0 ? (
              <tr>
                <td colSpan={5} style={{ padding: "2.5rem", textAlign: "center", color: "var(--color-ink-500)" }}>
                  No feedback issues found matching current criteria.
                </td>
              </tr>
            ) : (
              issues.map((issue) => {

                const statusSlug = (issue.status || "reported").toLowerCase();
                const isResolved = statusSlug === "resolved" || statusSlug === "closed";
                const isAutoRepaired =
                  Boolean(issue.repair_task_id?.startsWith("task-auto-")) ||
                  Boolean(issue.resolution_notes?.toLowerCase().includes("auto-repair")) ||
                  Boolean(issue.resolution_notes?.toLowerCase().includes("hands-free"));
                return (
                  <tr
                    key={issue.issue_id}
                    style={{
                      borderBottom: "1px solid var(--color-border)",
                      transition: "background 0.15s ease",
                    }}
                  >
                    {/* Column 1: Query & Details */}
                    <td style={{ padding: "10px 12px", verticalAlign: "top" }}>
                      <div style={{ fontWeight: 600, color: "var(--color-navy-900)", marginBottom: 4 }}>
                        {issue.canonical_query_text}
                      </div>
                      <div style={{ display: "flex", gap: "8px", alignItems: "center", flexWrap: "wrap", fontSize: "11px", color: "var(--color-ink-500)" }}>
                        <code>{issue.issue_id}</code>
                        <span>·</span>
                        <span>{new Date(issue.created_at).toLocaleDateString()}</span>
                        {issue.primary_entities && issue.primary_entities.length > 0 && (
                          <>
                            <span>·</span>
                            <span style={{ display: "inline-flex", alignItems: "center", gap: 3, color: "#1d4ed8" }}>
                              <Tag size={10} />
                              {issue.primary_entities.join(", ")}
                            </span>
                          </>
                        )}
                        {Array.isArray(issue.category_breakdown) && issue.category_breakdown.length > 0 && (
                          <div style={{ width: "100%", display: "flex", flexWrap: "wrap", gap: 4, marginTop: 3 }}>
                            {issue.category_breakdown.slice(0, 3).map((cat) => {
                              const info = TAXONOMY_BY_CODE[cat.code?.toUpperCase()];
                              return (
                                <span
                                  key={cat.code}
                                  title={info?.tooltip || cat.label}
                                  style={{
                                    display: "inline-flex",
                                    alignItems: "center",
                                    gap: 4,
                                    padding: "1px 6px",
                                    borderRadius: "4px",
                                    background: "#eff6ff",
                                    border: "1px solid #bfdbfe",
                                    color: "#1e40af",
                                    fontSize: "10.5px",
                                    fontWeight: 500,
                                  }}
                                >
                                  <span>{cat.label || info?.label || cat.code}</span>
                                  {cat.count > 1 && <strong style={{ opacity: 0.85 }}>×{cat.count}</strong>}
                                </span>
                              );
                            })}
                          </div>
                        )}
                        {issue.resolution_notes && (
                          <div style={{ width: "100%", fontStyle: "italic", color: "#15803d", marginTop: 2 }}>
                            Resolution: {issue.resolution_notes}
                          </div>
                        )}
                      </div>
                    </td>

                    {/* Column 2: Contributor Count & Linked Feedbacks (Phase 4 Visibility) */}
                    <td style={{ padding: "10px 12px", textAlign: "center", verticalAlign: "middle" }}>
                      <div
                        style={{
                          display: "inline-flex",
                          alignItems: "center",
                          gap: 4,
                          padding: "3px 8px",
                          borderRadius: "12px",
                          background: issue.contributor_count > 1 ? "#ede9fe" : "#f1f5f9",
                          color: issue.contributor_count > 1 ? "#6d28d9" : "#475569",
                          fontWeight: 700,
                          fontSize: "12px",
                        }}
                        title={`${issue.contributor_count} unique users have submitted feedback on this issue`}
                      >
                        <Users size={13} />
                        <span>{issue.contributor_count}</span>
                      </div>
                      <div style={{ fontSize: "10.5px", color: "var(--color-ink-500)", marginTop: 3 }}>
                        {issue.linked_feedback_count || 1} feedback{issue.linked_feedback_count === 1 ? "" : "s"}
                      </div>
                    </td>

                    {/* Column 3: Status Badge */}
                    <td style={{ padding: "10px 12px", textAlign: "center", verticalAlign: "middle" }}>
                      <span className={`cg-issue-awareness-status-pill cg-issue-status--${statusSlug}`}>
                        {statusSlug.replace("_", " ")}
                      </span>
                    </td>

                    {/* Column 4: Repair Linkage */}
                    <td style={{ padding: "10px 12px", verticalAlign: "middle" }}>
                      {issue.repair_task_id ? (
                        <div style={{ display: "flex", flexDirection: "column", gap: 2 }}>
                          <span
                            style={{
                              display: "inline-flex",
                              alignItems: "center",
                              gap: 4,
                              fontSize: "11px",
                              fontWeight: 600,
                              color: isResolved ? "#15803d" : "#1e40af",
                              background: isResolved ? "#dcfce7" : "#dbeafe",
                              padding: "2px 8px",
                              borderRadius: "4px",
                              width: "fit-content",
                            }}
                            title={`Repair Task: ${issue.repair_task_id}`}
                          >
                            {isResolved ? (
                              isAutoRepaired ? (
                                <Zap size={11} style={{ color: "#16a34a" }} />
                              ) : (
                                <CheckCircle2 size={11} />
                              )
                            ) : (
                              <Wrench size={11} />
                            )}
                            <span>
                              {isAutoRepaired
                                ? "Auto-Repaired"
                                : isResolved
                                ? "Repaired"
                                : "In Repair"}
                            </span>
                          </span>
                          <span style={{ fontSize: "10px", color: isResolved ? "#166534" : "#64748b" }}>
                            {isAutoRepaired
                              ? "Hands-free automated fix"
                              : isResolved
                              ? "Fix applied"
                              : "Task active"}
                          </span>
                        </div>
                      ) : (
                        <span style={{ fontSize: "11px", color: "var(--color-ink-500)" }}>None</span>
                      )}
                    </td>

                    {/* Column 5: Triage Actions */}
                    <td style={{ padding: "10px 12px", textAlign: "center", verticalAlign: "middle" }}>
                      <div style={{ display: "flex", gap: "6px", justifyContent: "center", flexWrap: "wrap" }}>
                        {isResolved ? (
                          <>
                            <button
                              type="button"
                              className="stButton kind-secondary"
                              style={{
                                padding: "4px 8px",
                                fontSize: "11px",
                                width: "auto",
                                background: "#fef2f2",
                                color: "#b91c1c",
                                borderColor: "#fecaca",
                              }}
                              onClick={() => handleUpdateStatus(issue.issue_id, "reopened")}
                              disabled={actionInProgress}
                              title="Reopen issue and clear repair task"
                            >
                              <RotateCcw size={11} style={{ marginRight: 3, verticalAlign: "middle" }} />
                              Reopen
                            </button>

                            <button
                              type="button"
                              className="stButton kind-secondary"
                              style={{
                                padding: "4px 8px",
                                fontSize: "11px",
                                width: "auto",
                                display: "inline-flex",
                                alignItems: "center",
                                gap: 4,
                              }}
                              onClick={() => openInspectModal(issue)}
                              title="View feedback text, selected categories, and technical details"
                            >
                              <Eye size={12} />
                              <span>View</span>
                            </button>
                          </>
                        ) : (
                          <>
                            {issue.status !== "in_repair" && (
                              <button
                                type="button"
                                className="stButton kind-secondary"
                                style={{
                                  padding: "4px 8px",
                                  fontSize: "11px",
                                  width: "auto",
                                  background: "#eff6ff",
                                  color: "#1d4ed8",
                                  borderColor: "#bfdbfe",
                                }}
                                onClick={() => handleInitiateRepair(issue.issue_id)}
                                disabled={actionInProgress}
                                title="Initiate or link Repair Engine task"
                              >
                                <Wrench size={11} style={{ marginRight: 3, verticalAlign: "middle" }} />
                                Repair
                              </button>
                            )}

                            {issue.status === "reported" && (
                              <button
                                type="button"
                                className="stButton kind-secondary"
                                style={{ padding: "4px 8px", fontSize: "11px", width: "auto" }}
                                onClick={() => handleUpdateStatus(issue.issue_id, "under_review")}
                                disabled={actionInProgress}
                                title="Acknowledge issue"
                              >
                                Review
                              </button>
                            )}

                            <button
                              type="button"
                              className="stButton kind-secondary"
                              style={{
                                padding: "4px 8px",
                                fontSize: "11px",
                                width: "auto",
                                background: "#f0fdf4",
                                color: "#15803d",
                                borderColor: "#bbf7d0",
                              }}
                              onClick={() => setResolvingIssue(issue)}
                              disabled={actionInProgress}
                              title="Resolve issue"
                            >
                              <CheckCircle2 size={11} style={{ marginRight: 3, verticalAlign: "middle" }} />
                              Resolve
                            </button>

                            <button
                              type="button"
                              className="stButton kind-secondary"
                              style={{
                                padding: "4px 8px",
                                fontSize: "11px",
                                width: "auto",
                                display: "inline-flex",
                                alignItems: "center",
                                gap: 4,
                              }}
                              onClick={() => openInspectModal(issue)}
                              title="View feedback text, selected categories, and technical details"
                            >
                              <Eye size={12} />
                              <span>View</span>
                            </button>
                          </>
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })
            )}
          </tbody>
        </table>

        {/* Pagination Controls (Phase 5 Server-Side Pagination) */}
        {totalCount > 0 && (
          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
              padding: "0.75rem 1rem",
              borderTop: "1px solid var(--color-border)",
              background: "var(--color-surface)",
              fontSize: "12px",
              color: "var(--color-ink-600)",
            }}
          >
            <div>
              Showing {Math.min((currentPage - 1) * pageSize + 1, totalCount)} to{" "}
              {Math.min(currentPage * pageSize, totalCount)} of {totalCount} issues
            </div>
            <div style={{ display: "flex", alignItems: "center", gap: "0.5rem" }}>
              <button
                type="button"
                className="stButton kind-secondary"
                style={{ padding: "4px 8px", display: "inline-flex", alignItems: "center", gap: 4 }}
                disabled={currentPage <= 1}
                onClick={() => setCurrentPage((p) => Math.max(1, p - 1))}
              >
                <ChevronLeft size={14} />
                <span>Prev</span>
              </button>
              <span>
                Page <strong>{currentPage}</strong> of <strong>{totalPages}</strong>
              </span>
              <button
                type="button"
                className="stButton kind-secondary"
                style={{ padding: "4px 8px", display: "inline-flex", alignItems: "center", gap: 4 }}
                disabled={currentPage >= totalPages}
                onClick={() => setCurrentPage((p) => Math.min(totalPages, p + 1))}
              >
                <span>Next</span>
                <ChevronRight size={14} />
              </button>
            </div>
          </div>
        )}
      </div>


      {/* Inspect Issue Modal — Scannable Overview for Quick Decisions + Collapsible Details */}
      {inspectingIssue && (() => {
        const isAutoRep =
          inspectingIssue.repair_task_id?.startsWith("task-auto-") ||
          inspectingIssue.resolution_notes?.toLowerCase().includes("auto-repair") ||
          inspectingIssue.resolution_notes?.toLowerCase().includes("hands-free");
        const isRes =
          inspectingIssue.status === "resolved" || inspectingIssue.status === "closed";
        const statusSlug = (inspectingIssue.status || "reported").toLowerCase();
        const statusMeaning = STATUS_PLAIN_MEANING[statusSlug] || "In triage";
        const categoryBreakdown = Array.isArray(inspectingIssue.category_breakdown)
          ? inspectingIssue.category_breakdown
          : [];
        const feedbackEntries = Array.isArray(inspectingIssue.feedback_entries)
          ? inspectingIssue.feedback_entries
          : [];
        const reportCount =
          inspectingIssue.linked_feedback_count ||
          inspectingIssue.linked_feedback_ids?.length ||
          feedbackEntries.length ||
          0;
        const contributorCount = inspectingIssue.contributor_count || 1;
        const writtenEntries = feedbackEntries
          .filter(
            (entry) => entry?.feedback_text && String(entry.feedback_text).trim().length > 0
          )
          .slice()
          .sort((a, b) => {
            const ta = new Date(a.updated_at || a.created_at || 0).getTime() || 0;
            const tb = new Date(b.updated_at || b.created_at || 0).getTime() || 0;
            return tb - ta;
          });
        const latestWrittenEntry = writtenEntries[0] || null;
        const latestWrittenEntryKey = latestWrittenEntry
          ? latestWrittenEntry.feedback_id || feedbackEntries.indexOf(latestWrittenEntry)
          : null;
        const latestWrittenText = latestWrittenEntry
          ? String(latestWrittenEntry.feedback_text).trim()
          : "";
        const latestCommentPreview =
          latestWrittenText.length > 200
            ? `${latestWrittenText.slice(0, 200)}…`
            : latestWrittenText;

        // ── Shared styles (one place, so the modal stays consistent and compact) ──
        const labelStyle = {
          fontSize: "12px",
          fontWeight: 600,
          color: "var(--color-ink-500)",
          marginBottom: 6,
        };
        const codeStyle = {
          background: "#f1f5f9",
          color: "#334155",
          padding: "2px 6px",
          borderRadius: 4,
          fontSize: "11.5px",
          wordBreak: "break-all",
        };
        const boxStyle = {
          border: "1px solid var(--color-border)",
          borderRadius: "var(--radius-md)",
          background: "var(--color-surface)",
          overflow: "hidden",
        };
        const disclosureStyle = {
          width: "100%",
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          padding: "11px 14px",
          background: "transparent",
          border: "none",
          cursor: "pointer",
          fontSize: "12.5px",
          fontWeight: 600,
          color: "var(--color-navy-900)",
        };
        const actionStyle = {
          padding: "7px 14px",
          fontSize: "12.5px",
          width: "auto",
          fontWeight: 600,
          display: "inline-flex",
          alignItems: "center",
          gap: 6,
        };
        const textBlockStyle = {
          overflowWrap: "anywhere",
          wordBreak: "break-word",
          lineHeight: 1.55,
        };

        const repairBadge = isAutoRep
          ? { icon: <Zap size={11} />, label: "Auto-repaired", bg: "#dcfce7", fg: "#15803d" }
          : isRes
            ? { icon: <CheckCircle2 size={11} />, label: "Fixed", bg: "#dcfce7", fg: "#15803d" }
            : inspectingIssue.repair_task_id
              ? { icon: <Wrench size={11} />, label: "Repair active", bg: "#dbeafe", fg: "#1e40af" }
              : null;

        const copyButton = (key, text, title) => (
          <button
            type="button"
            onClick={() => handleCopyText(key, text)}
            title={title}
            aria-label={title}
            style={{
              background: "none",
              border: "none",
              cursor: "pointer",
              padding: 2,
              color: "#475569",
              display: "inline-flex",
            }}
          >
            {copiedId === key ? <Check size={12} color="#16a34a" /> : <Copy size={12} />}
          </button>
        );

        const detailField = (label, content) => (
          <div>
            <div style={{ fontSize: "11.5px", color: "var(--color-ink-500)", marginBottom: 3 }}>
              {label}
            </div>
            {content}
          </div>
        );

        return (
          <div
            style={{
              position: "fixed",
              inset: 0,
              background: "rgba(15, 23, 42, 0.5)",
              backdropFilter: "blur(3px)",
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              zIndex: 9999,
              padding: "1rem",
            }}
            onClick={closeInspectModal}
            role="dialog"
            aria-modal="true"
            aria-labelledby="inspect-feedback-modal-title"
          >
            <style>{`
              @keyframes cg-inspect-in {
                from { opacity: 0; transform: translateY(8px) scale(0.985); }
                to { opacity: 1; transform: none; }
              }
              .cg-inspect-modal { animation: cg-inspect-in 0.16s ease-out; }
              .cg-inspect-modal button:focus-visible { outline: 2px solid #2563eb; outline-offset: 2px; }
              .cg-inspect-meta-grid { display: grid; grid-template-columns: 1fr 1fr; }
              .cg-inspect-meta-cell + .cg-inspect-meta-cell { border-left: 1px solid var(--color-border); }
              @media (max-width: 480px) {
                .cg-inspect-meta-grid { grid-template-columns: 1fr; }
                .cg-inspect-meta-cell + .cg-inspect-meta-cell { border-left: none; border-top: 1px solid var(--color-border); }
              }
              @media (prefers-reduced-motion: reduce) { .cg-inspect-modal { animation: none; } }
            `}</style>

            <div
              className="cg-inspect-modal"
              style={{
                background: "var(--color-surface)",
                border: "1px solid var(--color-border)",
                borderRadius: "var(--radius-lg)",
                maxWidth: "680px",
                width: "100%",
                maxHeight: "88vh",
                display: "flex",
                flexDirection: "column",
                overflow: "hidden",
                boxShadow: "0 24px 48px -12px rgba(15, 23, 42, 0.28)",
              }}
              onClick={(e) => e.stopPropagation()}
            >
              {/* Header */}
              <div
                style={{
                  flexShrink: 0,
                  display: "flex",
                  justifyContent: "space-between",
                  alignItems: "flex-start",
                  gap: "0.75rem",
                  padding: "1.1rem 1.4rem 0.9rem",
                  borderBottom: "1px solid var(--color-border)",
                }}
              >
                <div style={{ minWidth: 0 }}>
                  <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                    <h3
                      id="inspect-feedback-modal-title"
                      style={{ margin: 0, fontSize: "16.5px", fontWeight: 700, color: "var(--color-navy-900)" }}
                    >
                      Issue overview
                    </h3>
                    <span className={`cg-issue-awareness-status-pill cg-issue-status--${statusSlug}`}>
                      {formatStatusLabel(statusSlug)}
                    </span>
                    {repairBadge && (
                      <span
                        style={{
                          display: "inline-flex",
                          alignItems: "center",
                          gap: 4,
                          fontSize: "11px",
                          fontWeight: 600,
                          color: repairBadge.fg,
                          background: repairBadge.bg,
                          padding: "2px 8px",
                          borderRadius: "999px",
                        }}
                      >
                        {repairBadge.icon} {repairBadge.label}
                      </span>
                    )}
                  </div>
                  <div style={{ fontSize: "12px", color: "var(--color-ink-500)", marginTop: 4 }}>
                    Last updated {formatDateTimeFriendly(inspectingIssue.updated_at || inspectingIssue.created_at)}
                  </div>
                </div>
                <button
                  type="button"
                  className="stButton kind-secondary"
                  style={{ width: "auto", padding: "4px 8px", display: "inline-flex", alignItems: "center" }}
                  onClick={closeInspectModal}
                  aria-label="Close modal"
                >
                  <X size={14} />
                </button>
              </div>

              {/* Scrollable body */}
              <div
                style={{
                  flex: "1 1 auto",
                  minHeight: 0,
                  overflowY: "auto",
                  overscrollBehavior: "contain",
                  padding: "1.1rem 1.4rem",
                  fontSize: "13px",
                }}
              >
                <div style={{ display: "flex", flexDirection: "column", gap: "1.1rem" }}>
                {inspectError && <Alert type="warning">{inspectError}</Alert>}

                {/* Question asked — the thing an admin needs to see first */}
                <div
                  style={{
                    padding: "12px 16px",
                    background: "var(--color-navy-100, #f1f5f9)",
                    borderLeft: "3px solid #2563eb",
                    borderRadius: "var(--radius-md)",
                  }}
                >
                  <div style={labelStyle}>Question asked</div>
                  <div
                    style={{
                      ...textBlockStyle,
                      fontSize: "15px",
                      fontWeight: 600,
                      color: "var(--color-navy-900)",
                    }}
                  >
                    {inspectingIssue.canonical_query_text}
                  </div>
                </div>

                {/* Status + impact */}
                <div style={boxStyle} className="cg-inspect-meta-grid">
                  <div className="cg-inspect-meta-cell" style={{ padding: "11px 14px" }}>
                    <div style={{ ...labelStyle, marginBottom: 3 }}>Status</div>
                    <div style={{ fontWeight: 700, color: "var(--color-navy-900)" }}>
                      {formatStatusLabel(statusSlug)}
                    </div>
                    <div style={{ fontSize: "11.5px", color: "var(--color-ink-600)", marginTop: 2 }}>
                      {statusMeaning}
                    </div>
                  </div>
                  <div className="cg-inspect-meta-cell" style={{ padding: "11px 14px" }}>
                    <div style={{ ...labelStyle, marginBottom: 3 }}>Impact</div>
                    <div
                      style={{
                        fontWeight: 700,
                        color: "var(--color-navy-900)",
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 5,
                      }}
                    >
                      <Users size={13} />
                      <span>
                        {contributorCount} {contributorCount === 1 ? "person" : "people"}
                      </span>
                    </div>
                    <div style={{ fontSize: "11.5px", color: "var(--color-ink-600)", marginTop: 2 }}>
                      {reportCount} {reportCount === 1 ? "report" : "reports"} submitted
                    </div>
                  </div>
                </div>

                {/* Reported problems */}
                <div>
                  <div style={labelStyle}>
                    Reported problem{categoryBreakdown.length > 1 ? "s" : ""}
                  </div>
                  {categoryBreakdown.length > 0 ? (
                    <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
                      {categoryBreakdown.map((cat) => {
                        const code = (cat.code || "").toUpperCase();
                        const info = TAXONOMY_BY_CODE[code];
                        const label = cat.label || info?.label || code;
                        return (
                          <span
                            key={code}
                            title={`${code}: ${info?.tooltip || label}`}
                            style={{
                              display: "inline-flex",
                              alignItems: "center",
                              gap: 6,
                              padding: "4px 10px",
                              borderRadius: "999px",
                              background: "#eff6ff",
                              border: "1px solid #bfdbfe",
                              color: "#1e3a8a",
                              fontSize: "12px",
                              fontWeight: 600,
                            }}
                          >
                            <span>{label}</span>
                            {cat.count > 1 && (
                              <span
                                style={{
                                  fontSize: "10.5px",
                                  fontWeight: 700,
                                  background: "#dbeafe",
                                  color: "#1d4ed8",
                                  padding: "1px 6px",
                                  borderRadius: "999px",
                                }}
                              >
                                ×{cat.count}
                              </span>
                            )}
                          </span>
                        );
                      })}
                    </div>
                  ) : (
                    <div style={{ fontSize: "12px", color: "var(--color-ink-500)", fontStyle: "italic" }}>
                      General report (no specific category picked)
                    </div>
                  )}
                </div>

                {/* Latest comment */}
                <div>
                  <div
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      alignItems: "center",
                      gap: 8,
                      marginBottom: 6,
                    }}
                  >
                    <div style={{ ...labelStyle, marginBottom: 0 }}>Latest comment</div>
                    {writtenEntries.length > 0 && (
                      <button
                        type="button"
                        onClick={() => {
                          setShowSubmissions(true);
                          if (latestWrittenEntryKey !== null) {
                            setExpandedCommentIds((prev) => ({
                              ...prev,
                              [latestWrittenEntryKey]: true,
                            }));
                          }
                          requestAnimationFrame(() => {
                            submissionsRef.current?.scrollIntoView({
                              behavior: "smooth",
                              block: "nearest",
                            });
                          });
                        }}
                        style={{
                          background: "none",
                          border: "none",
                          color: "#2563eb",
                          cursor: "pointer",
                          fontSize: "11.5px",
                          fontWeight: 600,
                          padding: 0,
                        }}
                      >
                        {writtenEntries.length > 1
                          ? `View all ${writtenEntries.length} comments`
                          : latestWrittenText.length > 200
                            ? "Read full note"
                            : "View submission details"}
                      </button>
                    )}
                  </div>
                  {latestWrittenEntry ? (
                    <div
                      style={{
                        ...boxStyle,
                        padding: "10px 14px",
                        fontSize: "12.5px",
                        color: "var(--color-navy-900)",
                        ...textBlockStyle,
                      }}
                    >
                      <div>“{latestCommentPreview}”</div>
                      <div style={{ fontSize: "11.5px", color: "var(--color-ink-500)", marginTop: 5 }}>
                        {latestWrittenEntry.actor_id || "User"} ·{" "}
                        {formatDateTimeFriendly(latestWrittenEntry.updated_at || latestWrittenEntry.created_at)}
                      </div>
                    </div>
                  ) : (
                    <div
                      style={{
                        fontSize: "12px",
                        color: "var(--color-ink-500)",
                        fontStyle: "italic",
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 6,
                      }}
                    >
                      {inspectLoading ? (
                        <>
                          <RefreshCw size={11} className="spin" />
                          <span>Checking for user comments…</span>
                        </>
                      ) : (
                        <span>No written comment — user submitted a category selection only.</span>
                      )}
                    </div>
                  )}
                </div>

                {/* Resolution / auto-repair summary */}
                {inspectingIssue.resolution_notes && (
                  <div
                    style={{
                      padding: "11px 14px",
                      background: "#f0fdf4",
                      border: "1px solid #bbf7d0",
                      borderRadius: "var(--radius-md)",
                    }}
                  >
                    <div
                      style={{
                        display: "flex",
                        alignItems: "center",
                        gap: 6,
                        fontWeight: 700,
                        fontSize: "12.5px",
                        color: "#166534",
                        marginBottom: 3,
                      }}
                    >
                      {isAutoRep ? <Zap size={14} style={{ color: "#16a34a" }} /> : <CheckCircle2 size={14} />}
                      <span>{isAutoRep ? "What auto-repair did" : "What was fixed"}</span>
                    </div>
                    <div style={{ ...textBlockStyle, fontSize: "12.5px", color: "#15803d" }}>
                      {inspectingIssue.resolution_notes}
                    </div>
                  </div>
                )}

                {/* User submissions (collapsible) */}
                <div ref={submissionsRef} style={boxStyle}>
                  <button
                    type="button"
                    onClick={() => setShowSubmissions((prev) => !prev)}
                    aria-expanded={showSubmissions}
                    style={disclosureStyle}
                  >
                    <span style={{ display: "inline-flex", alignItems: "center", gap: 7 }}>
                      <MessageSquare size={14} />
                      <span>User submissions ({feedbackEntries.length})</span>
                    </span>
                    <span style={{ display: "inline-flex", alignItems: "center", gap: 8 }}>
                      {inspectLoading && (
                        <span
                          style={{
                            fontSize: "11px",
                            fontWeight: 500,
                            color: "var(--color-ink-500)",
                            display: "inline-flex",
                            alignItems: "center",
                            gap: 4,
                          }}
                        >
                          <RefreshCw size={11} className="spin" /> Refreshing…
                        </span>
                      )}
                      {showSubmissions ? <ChevronUp size={15} /> : <ChevronDown size={15} />}
                    </span>
                  </button>

                  {showSubmissions && (
                    <div style={{ borderTop: "1px solid var(--color-border)" }}>
                      {feedbackEntries.length === 0 ? (
                        <div
                          style={{
                            padding: "12px 14px",
                            fontSize: "12px",
                            color: "var(--color-ink-500)",
                            fontStyle: "italic",
                          }}
                        >
                          {inspectLoading
                            ? "Loading user feedback submissions…"
                            : inspectError
                              ? "Could not load individual submissions — try closing and reopening."
                              : "No individual feedback text records are linked to this issue yet."}
                        </div>
                      ) : (
                        feedbackEntries.map((entry, idx) => {
                          const entryCats =
                            entry.selected_category_details && entry.selected_category_details.length > 0
                              ? entry.selected_category_details
                              : (entry.selected_categories || []).map((c) => ({
                                  code: String(c).toUpperCase(),
                                  label: TAXONOMY_BY_CODE[String(c).toUpperCase()]?.label || c,
                                }));
                          const fbText = entry.feedback_text ? String(entry.feedback_text).trim() : "";
                          const isLongText = fbText.length > 320;
                          const isExpanded = Boolean(expandedCommentIds[entry.feedback_id || idx]);
                          const shownText =
                            isLongText && !isExpanded ? `${fbText.slice(0, 320)}…` : fbText;

                          return (
                            <div
                              key={entry.feedback_id || idx}
                              style={{
                                padding: "12px 14px",
                                borderTop: idx === 0 ? "none" : "1px solid var(--color-border)",
                                display: "flex",
                                flexDirection: "column",
                                gap: "0.45rem",
                              }}
                            >
                              <div
                                style={{
                                  display: "flex",
                                  justifyContent: "space-between",
                                  alignItems: "center",
                                  flexWrap: "wrap",
                                  gap: "0.4rem",
                                  fontSize: "12px",
                                }}
                              >
                                <div style={{ display: "inline-flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                                  <strong style={{ color: "var(--color-navy-900)" }}>
                                    {entry.actor_id || "User"}
                                  </strong>
                                  {entry.actor_role && (
                                    <span
                                      style={{
                                        fontSize: "10.5px",
                                        padding: "1px 7px",
                                        borderRadius: "999px",
                                        background: "#e2e8f0",
                                        color: "#334155",
                                      }}
                                    >
                                      {entry.actor_role}
                                    </span>
                                  )}
                                </div>
                                <span style={{ fontSize: "11.5px", color: "var(--color-ink-500)" }}>
                                  {formatDateTimeFriendly(entry.updated_at || entry.created_at)}
                                </span>
                              </div>

                              {entryCats.length > 0 ? (
                                <div style={{ display: "flex", flexWrap: "wrap", gap: 4 }}>
                                  {entryCats.map((c) => (
                                    <span
                                      key={c.code}
                                      title={TAXONOMY_BY_CODE[c.code]?.tooltip || c.label}
                                      style={{
                                        display: "inline-flex",
                                        alignItems: "center",
                                        gap: 4,
                                        padding: "2px 8px",
                                        borderRadius: "999px",
                                        background: "#eff6ff",
                                        color: "#1e3a8a",
                                        fontSize: "11px",
                                        fontWeight: 500,
                                      }}
                                    >
                                      <span>{c.label}</span>
                                      <span style={{ color: "#64748b", fontSize: "10px" }}>({c.code})</span>
                                    </span>
                                  ))}
                                </div>
                              ) : (
                                <div style={{ fontSize: "11.5px", color: "var(--color-ink-500)", fontStyle: "italic" }}>
                                  No category selected
                                </div>
                              )}

                              {fbText ? (
                                <div
                                  style={{
                                    ...textBlockStyle,
                                    color: "var(--color-navy-900)",
                                    fontSize: "12.5px",
                                    whiteSpace: "pre-wrap",
                                  }}
                                >
                                  {shownText}
                                  {isLongText && (
                                    <button
                                      type="button"
                                      onClick={() =>
                                        setExpandedCommentIds((prev) => ({
                                          ...prev,
                                          [entry.feedback_id || idx]: !isExpanded,
                                        }))
                                      }
                                      style={{
                                        marginLeft: 8,
                                        background: "none",
                                        border: "none",
                                        color: "#2563eb",
                                        cursor: "pointer",
                                        fontSize: "11.5px",
                                        fontWeight: 600,
                                        padding: 0,
                                      }}
                                    >
                                      {isExpanded ? "Show less" : "Show full text"}
                                    </button>
                                  )}
                                </div>
                              ) : (
                                <div style={{ fontSize: "11.5px", color: "var(--color-ink-500)", fontStyle: "italic" }}>
                                  No additional written comment provided.
                                </div>
                              )}
                            </div>
                          );
                        })
                      )}
                    </div>
                  )}
                </div>

                {/* Technical details (collapsible) */}
                <div style={boxStyle}>
                  <button
                    type="button"
                    onClick={() => setShowTechDetails((prev) => !prev)}
                    aria-expanded={showTechDetails}
                    style={disclosureStyle}
                  >
                    <span style={{ display: "inline-flex", alignItems: "center", gap: 7 }}>
                      <Code2 size={14} />
                      <span>Technical details</span>
                    </span>
                    {showTechDetails ? <ChevronUp size={15} /> : <ChevronDown size={15} />}
                  </button>

                  {showTechDetails && (
                    <div
                      style={{
                        borderTop: "1px solid var(--color-border)",
                        padding: "12px 14px",
                        display: "flex",
                        flexDirection: "column",
                        gap: "0.9rem",
                        fontSize: "12px",
                      }}
                    >
                      <div
                        style={{
                          display: "grid",
                          gridTemplateColumns: "repeat(auto-fit, minmax(190px, 1fr))",
                          gap: "0.75rem",
                        }}
                      >
                        {detailField(
                          "Issue ID",
                          <div style={{ display: "inline-flex", alignItems: "center", gap: 5 }}>
                            <code style={codeStyle}>{inspectingIssue.issue_id}</code>
                            {copyButton("issue_id", inspectingIssue.issue_id, "Copy issue ID")}
                          </div>
                        )}
                        {detailField(
                          "Repair task ID",
                          inspectingIssue.repair_task_id ? (
                            <div style={{ display: "inline-flex", alignItems: "center", gap: 5 }}>
                              <code style={codeStyle}>{inspectingIssue.repair_task_id}</code>
                              {copyButton("repair_task_id", inspectingIssue.repair_task_id, "Copy repair task ID")}
                            </div>
                          ) : (
                            <span style={{ color: "var(--color-ink-500)" }}>Not linked</span>
                          )
                        )}
                        {detailField(
                          "Query hash",
                          <code style={codeStyle}>{inspectingIssue.query_hash || "—"}</code>
                        )}
                        {detailField(
                          "Tenant scope",
                          <span>{inspectingIssue.tenant_id || "Global / Default"}</span>
                        )}
                        {detailField(
                          "Created / updated",
                          <div style={{ fontSize: "11.5px" }}>
                            <div>{formatDateTimeFriendly(inspectingIssue.created_at)}</div>
                            <div style={{ color: "var(--color-ink-500)" }}>
                              Updated: {formatDateTimeFriendly(inspectingIssue.updated_at)}
                            </div>
                          </div>
                        )}
                      </div>

                      {categoryBreakdown.length > 0 && (
                        <div>
                          <div style={labelStyle}>Failure taxonomy codes</div>
                          <div style={{ display: "flex", flexWrap: "wrap", gap: 5 }}>
                            {categoryBreakdown.map((cat) => {
                              const code = (cat.code || "").toUpperCase();
                              const label = cat.label || TAXONOMY_BY_CODE[code]?.label || code;
                              return (
                                <code key={code} style={codeStyle}>
                                  {code}: {label} (×{cat.count || 1})
                                </code>
                              );
                            })}
                          </div>
                        </div>
                      )}

                      {inspectingIssue.primary_entities && inspectingIssue.primary_entities.length > 0 && (
                        <div>
                          <div style={labelStyle}>Extracted entities</div>
                          <div style={{ display: "flex", flexWrap: "wrap", gap: 5 }}>
                            {inspectingIssue.primary_entities.map((ent, idx) => (
                              <span
                                key={idx}
                                style={{
                                  display: "inline-flex",
                                  alignItems: "center",
                                  gap: 4,
                                  padding: "2px 8px",
                                  borderRadius: "999px",
                                  background: "#eff6ff",
                                  color: "#1d4ed8",
                                  fontSize: "11px",
                                }}
                              >
                                <Tag size={10} />
                                {ent}
                              </span>
                            ))}
                          </div>
                        </div>
                      )}

                      {inspectingIssue.taxonomy_paths && inspectingIssue.taxonomy_paths.length > 0 && (
                        <div>
                          <div style={labelStyle}>Knowledge taxonomy paths</div>
                          <div style={{ display: "flex", flexWrap: "wrap", gap: 5 }}>
                            {inspectingIssue.taxonomy_paths.map((p, idx) => (
                              <code key={idx} style={codeStyle}>
                                {p}
                              </code>
                            ))}
                          </div>
                        </div>
                      )}

                      {feedbackEntries.length > 0 && (
                        <div>
                          <div style={labelStyle}>Linked feedback trace ({feedbackEntries.length})</div>
                          <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                            {feedbackEntries.map((entry, idx) => (
                              <div
                                key={entry.feedback_id || idx}
                                style={{
                                  background: "#f8fafc",
                                  borderRadius: "var(--radius-md)",
                                  padding: "6px 10px",
                                  fontSize: "11.5px",
                                  display: "flex",
                                  flexWrap: "wrap",
                                  gap: "8px",
                                  alignItems: "center",
                                }}
                              >
                                <code>{entry.feedback_id}</code>
                                {entry.response_id && <span>resp: <code>{entry.response_id}</code></span>}
                                {entry.session_id && <span>sess: <code>{entry.session_id}</code></span>}
                                {entry.turn_number != null && <span>turn #{entry.turn_number}</span>}
                                {entry.match_type && <span>match: <strong>{entry.match_type}</strong></span>}
                              </div>
                            ))}
                          </div>
                        </div>
                      )}
                    </div>
                  )}
                </div>
                </div>
              </div>

              {/* Actions — pinned so they're always reachable */}
              <div
                style={{
                  flexShrink: 0,
                  display: "flex",
                  justifyContent: "space-between",
                  alignItems: "center",
                  flexWrap: "wrap",
                  gap: "0.5rem",
                  padding: "0.85rem 1.4rem",
                  borderTop: "1px solid var(--color-border)",
                  background: "var(--color-surface)",
                }}
              >
                <div style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap" }}>
                  {!isRes && inspectingIssue.status !== "in_repair" && (
                    <button
                      type="button"
                      className="stButton kind-primary"
                      title="Create a repair task to fix this answer or knowledge gap"
                      style={actionStyle}
                      onClick={() => {
                        const id = inspectingIssue.issue_id;
                        closeInspectModal();
                        handleInitiateRepair(id);
                      }}
                      disabled={actionInProgress}
                    >
                      <Wrench size={13} />
                      <span>Start repair</span>
                    </button>
                  )}
                  {!isRes && inspectingIssue.status === "reported" && (
                    <button
                      type="button"
                      className="stButton kind-secondary"
                      title="Mark that your team is actively reviewing this issue"
                      style={actionStyle}
                      onClick={() => {
                        const id = inspectingIssue.issue_id;
                        closeInspectModal();
                        handleUpdateStatus(id, "under_review");
                      }}
                      disabled={actionInProgress}
                    >
                      Mark under review
                    </button>
                  )}
                  {!isRes && (
                    <button
                      type="button"
                      className="stButton kind-secondary"
                      title="Mark this issue as fixed and record resolution notes"
                      style={{ ...actionStyle, color: "#15803d", borderColor: "#bbf7d0" }}
                      onClick={() => {
                        const target = inspectingIssue;
                        closeInspectModal();
                        setResolvingIssue(target);
                      }}
                      disabled={actionInProgress}
                    >
                      <CheckCircle2 size={13} />
                      <span>Mark resolved</span>
                    </button>
                  )}
                  {isRes && (
                    <button
                      type="button"
                      className="stButton kind-secondary"
                      title="Reopen this issue if users report it again"
                      style={{ ...actionStyle, color: "#b91c1c", borderColor: "#fecaca" }}
                      onClick={() => {
                        const id = inspectingIssue.issue_id;
                        closeInspectModal();
                        handleUpdateStatus(id, "reopened");
                      }}
                      disabled={actionInProgress}
                    >
                      <RotateCcw size={13} />
                      <span>Reopen issue</span>
                    </button>
                  )}
                </div>

                <button
                  type="button"
                  className="stButton kind-secondary"
                  style={actionStyle}
                  onClick={closeInspectModal}
                >
                  Close
                </button>
              </div>
            </div>
          </div>
        );
      })()}

      {/* Resolve Issue Modal */}
      {resolvingIssue && (
        <div
          style={{
            position: "fixed",
            inset: 0,
            background: "rgba(15, 23, 42, 0.45)",
            backdropFilter: "blur(2px)",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            zIndex: 9999,
            padding: "1rem",
          }}
          onClick={() => setResolvingIssue(null)}
        >
          <div
            style={{
              background: "var(--color-surface)",
              border: "1px solid var(--color-border)",
              borderRadius: "var(--radius-lg)",
              padding: "1.5rem",
              maxWidth: "500px",
              width: "100%",
            }}
            onClick={(e) => e.stopPropagation()}
          >
            <h4 style={{ margin: "0 0 0.5rem 0", fontSize: "15px", fontWeight: 700 }}>
              Resolve Feedback Issue
            </h4>
            <div className="stCaption" style={{ marginBottom: "1rem" }}>
              Resolving <code>{resolvingIssue.issue_id}</code> will preserve its repair task for historical audit and remove it from active pending matching.
            </div>

            <div style={{ marginBottom: "1rem" }}>
              <label style={{ fontSize: "12px", fontWeight: 600, display: "block", marginBottom: 4 }}>
                Resolution Notes / Fix Details
              </label>
              <textarea
                style={{
                  width: "100%",
                  minHeight: "80px",
                  padding: "8px",
                  borderRadius: "var(--radius-md)",
                  border: "1px solid var(--color-border)",
                  fontSize: "12px",
                  fontFamily: "inherit",
                }}
                placeholder="e.g., Knowledge graph factsheet updated to reflect new circular..."
                value={resolutionNotes}
                onChange={(e) => setResolutionNotes(e.target.value)}
              />
            </div>

            <div style={{ display: "flex", justifyContent: "flex-end", gap: "0.5rem" }}>
              <button
                type="button"
                className="stButton kind-secondary"
                style={{ width: "auto" }}
                onClick={() => setResolvingIssue(null)}
                disabled={actionInProgress}
              >
                Cancel
              </button>
              <button
                type="button"
                className="stButton kind-primary"
                style={{ width: "auto", background: "#16a34a", borderColor: "#16a34a" }}
                onClick={() => handleUpdateStatus(resolvingIssue.issue_id, "resolved", resolutionNotes)}
                disabled={actionInProgress}
              >
                Confirm Resolution
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}