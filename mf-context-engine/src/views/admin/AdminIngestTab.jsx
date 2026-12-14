import { useEffect, useState } from "react";
import { PlayCircle, SearchCheck, RefreshCw, ListChecks, FileCheck2, Trash2, Database } from "lucide-react";
import Button from "../../components/widgets/Button";
import Alert from "../../components/widgets/Alert";
import Spinner from "../../components/widgets/Spinner";
import TextInput from "../../components/widgets/TextInput";
import Selectbox from "../../components/widgets/Selectbox";
import FileUploader from "../../components/widgets/FileUploader";
import CodeBlock from "../../components/widgets/CodeBlock";
import Progress from "../../components/widgets/Progress";
import Divider from "../../components/widgets/Divider";
import Expander from "../../components/widgets/Expander";
import { useAppState } from "../../state/AppState";
import { useToast } from "../../components/widgets/Toast";

const REPORT_MD = `# SEBI Regulation 16C Compliance Audit Report

**Generated**: ${new Date().toISOString()}

## Provenance Summary

All ingested documents are tracked with SHA-256 content hashes, source channel
(SEBI RSS / AMFI portal / AMFI member inbox / admin manual ingest), and the
authorizing officer at time of ingest, per SEBI Regulation 16C recordkeeping
requirements.

## Ingestion Channels Active

- SEBI RSS Circular Feed
- AMFI Member Portal
- Admin Manual Ingest (authorized officer upload)

## Chain of Custody

Every document accepted into the pipeline is logged in the provenance ledger
with its original source URL (or upload origin), ingest timestamp, and content
hash — enabling full reconstruction of "where did this fact come from" for
any answer synthesized by the system.
`;

function downloadText(filename, text, mime) {
  const blob = new Blob([text], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}

import {
  runIngestPipeline,
  checkStaleness,
  uploadDocument,
  fetchIndexingTasks,
  fetchCorpusDocuments,
  fetchIngestionSyncStatus,
  deleteCorpusDocument,
  confirmProposedEdge,
  rejectProposedEdge,
} from "../../services/api";

function renderBoldText(text) {
  const cleaned = String(text || "").replace(/✅ ?/g, "").replace(/⚠ ?/g, "");
  return cleaned.split(/(\*\*.*?\*\*)/g).map((part, i) =>
    part.startsWith("**") && part.endsWith("**") ? <b key={i}>{part.slice(2, -2)}</b> : part
  );
}

export default function AdminIngestTab() {
  const { indexingTasks, setIndexingTasks, addIndexingTask, proposedEdges, setProposedEdges, activeUser } = useAppState();
  const pushToast = useToast();

  const [pipelineRunning, setPipelineRunning] = useState(false);
  const [pipelineReport, setPipelineReport] = useState(null);
  const [pipelineError, setPipelineError] = useState(null);

  const [stalenessRunning, setStalenessRunning] = useState(false);
  const [stalenessReport, setStalenessReport] = useState(null);
  const [stalenessError, setStalenessError] = useState(null);

  const [sourceUrl, setSourceUrl] = useState("");
  const [uploadedFile, setUploadedFile] = useState(null);
  const [docType, setDocType] = useState("circular");
  const [department, setDepartment] = useState("IMD");
  const [entityType, setEntityType] = useState("AMC");
  const [authorizedBy, setAuthorizedBy] = useState(activeUser?.username || "amc_admin");
  const [ingestMsg, setIngestMsg] = useState(null);

  const [corpusDocs, setCorpusDocs] = useState([]);
  const [syncStatus, setSyncStatus] = useState(null);
  const [corpusLoading, setCorpusLoading] = useState(false);

  const handleRefreshCorpusAndSync = async () => {
    setCorpusLoading(true);
    try {
      const [docsRes, syncRes] = await Promise.all([
        fetchCorpusDocuments(false).catch(() => null),
        fetchIngestionSyncStatus().catch(() => null),
      ]);
      if (docsRes && Array.isArray(docsRes.documents)) {
        setCorpusDocs(docsRes.documents);
      }
      if (syncRes && typeof syncRes === "object") {
        setSyncStatus(syncRes);
      }
    } finally {
      setCorpusLoading(false);
    }
  };

  useEffect(() => {
    handleRefreshCorpusAndSync();
    handleRefreshTasks();
  }, []);

  const runPipeline = async () => {
    setPipelineRunning(true);
    setPipelineReport(null);
    setPipelineError(null);
    try {
      const rep = await runIngestPipeline({
        taxonomy_scope: docType,
        force_reindex: false,
      });
      setPipelineReport(rep);
    } catch (err) {
      setPipelineError(err?.message || "Failed to trigger backend ingestion pipeline.");
    } finally {
      setPipelineRunning(false);
    }
  };

  const runStaleness = async () => {
    setStalenessRunning(true);
    setStalenessReport(null);
    setStalenessError(null);
    try {
      const rep = await checkStaleness();
      setStalenessReport(
        rep.summary ||
          (rep.stale_count === 0
            ? "**Staleness check complete** — sampled documents verified against provenance ledger. No drift detected."
            : `**Staleness check complete** — **${rep.stale_count}** document(s) show a hash mismatch against the live source. Re-ingestion recommended.`)
      );
    } catch (err) {
      setStalenessError(err?.message || "Failed to run staleness check.");
    } finally {
      setStalenessRunning(false);
    }
  };

  const handleRefreshTasks = async () => {
    try {
      const resp = await fetchIndexingTasks(10);
      if (resp && Array.isArray(resp.tasks)) {
        setIndexingTasks(resp.tasks);
        pushToast("Indexing tasks refreshed!");
      }
    } catch (err) {
      console.warn("Could not refresh indexing tasks:", err);
    }
  };

  const handleIngestSubmit = async () => {
    if (!uploadedFile && !sourceUrl.trim()) {
      setIngestMsg({ type: "error", text: "Please provide a Source URL or upload a file." });
      return;
    }
    const name = uploadedFile ? uploadedFile.name : (sourceUrl.trim().split("/").pop() || "downloaded_circular.pdf");
    try {
      let resp;
      const trimmedUrl = sourceUrl.trim();
      if (uploadedFile || /^https?:\/\//i.test(trimmedUrl)) {
        const fd = new FormData();
        if (uploadedFile) fd.append("file", uploadedFile);
        fd.append("doc_type", docType);
        fd.append("department", department);
        fd.append("entity_type", entityType);
        fd.append("authorized_by", authorizedBy);
        if (trimmedUrl) fd.append("source_url", trimmedUrl);
        resp = await uploadDocument(fd);
      } else {
        resp = await runIngestPipeline({
          source_path: trimmedUrl,
          taxonomy_scope: docType,
        });
      }
      addIndexingTask(name);
      setIngestMsg({
        type: "success",
        text: resp?.message || `Document '${name}' accepted by backend (${resp?.status || "queued"}).`,
      });
      pushToast(`Document accepted! Indexing '${name}'...`);
      setSourceUrl("");
      setUploadedFile(null);
      setTimeout(() => {
        handleRefreshTasks();
        handleRefreshCorpusAndSync();
      }, 600);
    } catch (err) {
      setIngestMsg({ type: "error", text: err?.message || `Failed to ingest '${name}'.` });
    }
  };

  const confirmEdge = async (id) => {
    try {
      await confirmProposedEdge(id, authorizedBy);
      setProposedEdges((prev) => prev.filter((p) => p.edge_id !== id));
      pushToast("Edge confirmed!");
    } catch (err) {
      pushToast(`Edge confirm failed: ${err?.message || "Unavailable"}`, "error");
    }
  };

  const rejectEdge = async (id) => {
    try {
      await rejectProposedEdge(id);
      setProposedEdges((prev) => prev.filter((p) => p.edge_id !== id));
      pushToast("Edge rejected.");
    } catch (err) {
      pushToast(`Edge reject failed: ${err?.message || "Unavailable"}`, "error");
    }
  };

  const STATUS_META = {
    COMPLETED: { label: "Completed", dot: "cg-status-dot--success" },
    PROCESSING: { label: "Indexing", dot: "cg-status-dot--warning" },
    FAILED: { label: "Failed", dot: "cg-status-dot--danger" },
    QUEUED: { label: "Queued", dot: "cg-status-dot--muted" },
  };
  const statusMeta = (status) => STATUS_META[status] || STATUS_META.QUEUED;

  return (
    <div>
      <h3 className="stSubheader">Data Acquisition &amp; Governance Controls</h3>

      <div className="stRow stRow--responsive">
        <div className="stCol" style={{ flex: 1 }}>
          <Button kind="primary" fullWidth onClick={runPipeline} disabled={pipelineRunning}>
            <PlayCircle size={16} strokeWidth={1.75} style={{ marginRight: 6, verticalAlign: "-3px" }} />
            Run Production Ingestion Pipeline
          </Button>
          {pipelineRunning && <div style={{ marginTop: 8 }}><Spinner text="Running RSS poll, AMFI fetch, gateway validation, and graph enrichment..." /></div>}
          {pipelineError && <div style={{ marginTop: 8 }}><Alert type="error">{pipelineError}</Alert></div>}
          {pipelineReport && (
            <div style={{ marginTop: 8 }}>
              <Alert type="success">
                {pipelineReport.message || "Pipeline triggered successfully."}
                {pipelineReport.elapsed_seconds !== undefined ? ` Finished in ${pipelineReport.elapsed_seconds}s.` : ""}
                {pipelineReport.sebi_rss?.downloaded_count !== undefined
                  ? ` Downloaded: ${pipelineReport.sebi_rss.downloaded_count} new circulars.`
                  : ""}
              </Alert>
              <CodeBlock>{JSON.stringify(pipelineReport, null, 2)}</CodeBlock>
            </div>
          )}
        </div>
        <div className="stCol" style={{ flex: 1 }}>
          <Button kind="secondary" fullWidth onClick={runStaleness} disabled={stalenessRunning}>
            <SearchCheck size={16} strokeWidth={1.75} style={{ marginRight: 6, verticalAlign: "-3px" }} />
            Staleness Drift Detection
          </Button>
          {stalenessRunning && <div style={{ marginTop: 8 }}><Spinner text="Checking SHA-256 hashes and HTTP HEAD headers..." /></div>}
          {stalenessError && <div style={{ marginTop: 8 }}><Alert type="error">{stalenessError}</Alert></div>}
          {stalenessReport && (
            <blockquote className="stMarkdownBlockquote" style={{ marginTop: 8 }}>
              <span>{renderBoldText(stalenessReport)}</span>
            </blockquote>
          )}
        </div>
      </div>

      <Divider />
      <h3 className="stSubheader">Authorized Document Ingest (SEBI Reg 16C)</h3>
      <div className="stForm">
        <div className="stFormRow">
          <div>
            <TextInput label="Source URL (optional)" value={sourceUrl} onChange={setSourceUrl} placeholder="https://sebi.gov.in/legal/circulars/..." />
            <div style={{ height: 10 }} />
            <FileUploader label="Upload PDF Document" types={["pdf", "docx", "txt"]} onChange={setUploadedFile} />
            <div style={{ height: 10 }} />
            <Selectbox label="Document Type" options={["circular", "master_circular", "faq", "nav_data"]} value={docType} onChange={setDocType} />
          </div>
          <div>
            <Selectbox label="Department" options={["IMD", "MRD", "MIRSD", "HO", "CFD", "GENERAL"]} value={department} onChange={setDepartment} />
            <div style={{ height: 10 }} />
            <Selectbox label="Entity Type" options={["AMC", "Broker", "RA", "All"]} value={entityType} onChange={setEntityType} />
            <div style={{ height: 10 }} />
            <TextInput label="Authorizing Officer" value={authorizedBy} onChange={setAuthorizedBy} />
          </div>
        </div>
        <div style={{ marginTop: 12, maxWidth: 260 }}>
          <Button kind="primary" fullWidth onClick={handleIngestSubmit}>Ingest &amp; Index Document</Button>
        </div>
        {ingestMsg && (
          <div style={{ marginTop: 10 }}>
            <Alert type={ingestMsg.type}>{ingestMsg.text}</Alert>
          </div>
        )}
      </div>

      <Divider />
      <h3 className="stSubheader">
        <ListChecks size={17} strokeWidth={1.75} style={{ marginRight: 6, verticalAlign: "-3px" }} />
        Live Ingestion &amp; Background Indexing Tasks
      </h3>
      <div className="stRow stRow--responsive" style={{ alignItems: "center" }}>
        <div className="stCol" style={{ flex: 4 }}>
          <div className="stCaption">Real-time progress, completion stats, and acknowledgement status for background indexing jobs:</div>
        </div>
        <div className="stCol" style={{ flex: 1 }}>
          <Button kind="secondary" fullWidth onClick={handleRefreshTasks}>
            <RefreshCw size={15} strokeWidth={1.75} style={{ marginRight: 6, verticalAlign: "-2px" }} />
            Refresh Status
          </Button>
        </div>
      </div>

      {indexingTasks.length === 0 ? (
        <Alert type="info">No background indexing tasks recorded yet.</Alert>
      ) : (
        indexingTasks.slice(0, 10).map((t) => {
          const meta = statusMeta(t.status);
          return (
            <div key={t.task_id}>
              <div className="stRow stRow--responsive">
                <div className="stCol" style={{ flex: 1.5 }}>
                  <h4 style={{ margin: 0, fontSize: "1.05rem", display: "flex", alignItems: "center", gap: 8 }}>
                    <span className={`cg-status-dot ${meta.dot}`} />
                    {meta.label}
                  </h4>
                </div>
                <div className="stCol" style={{ flex: 5 }}>
                  <div><b><code>{t.filename}</code></b> &nbsp;•&nbsp; SHA-256: <code>{(t.sha256_hash || "").slice(0, 12)}</code></div>
                  <div className="stCaption">Stage: <i>{t.stage}</i></div>
                </div>
                <div className="stCol" style={{ flex: 2.5 }}>
                  <div className="stCaption">
                    Started: {(t.started_at || "").slice(0, 19).replace("T", " ")}
                    {t.completed_at && (
                      <>
                        <br />Completed: {t.completed_at.slice(0, 19).replace("T", " ")}
                      </>
                    )}
                  </div>
                </div>
              </div>
              {t.status === "PROCESSING" && <Progress value={t.progress} text={t.stage} />}
              {t.status === "COMPLETED" && (
                <Alert type="success">
                  <b>Indexing finished.</b> Added <b>{t.entities_count}</b> entities &amp; <b>{t.relations_count}</b> relations to Neo4j graph, and <b>{t.chunks_count}</b> chunks to FAISS vector index.
                </Alert>
              )}
              {t.status === "FAILED" && <Alert type="error">Indexing failed: {t.error_message || "Unknown failure"}</Alert>}
              <Divider />
            </div>
          );
        })
      )}

      <Divider />
      <div className="stRow" style={{ alignItems: "center", justifyContent: "space-between", marginBottom: 8 }}>
        <h3 className="stSubheader" style={{ margin: 0 }}>
          <Database size={17} strokeWidth={1.75} style={{ marginRight: 6, verticalAlign: "-3px" }} />
          Canonical Corpus Registry &amp; Sync Parity ({corpusDocs.length})
        </h3>
        <Button kind="secondary" onClick={handleRefreshCorpusAndSync} disabled={corpusLoading}>
          <RefreshCw size={15} strokeWidth={1.75} style={{ marginRight: 6, verticalAlign: "-3px" }} />
          Refresh Sync &amp; Corpus
        </Button>
      </div>
      {syncStatus && (
        <Alert type={syncStatus.in_sync ? "success" : "warning"}>
          <b>{syncStatus.in_sync ? "In Sync" : "Drift Detected"}</b> —{" "}
          Source Files: <b>{syncStatus.source_docs_count}</b> | SQL Registry:{" "}
          <b>{syncStatus.registered_documents_count}</b> | FAISS Vectors:{" "}
          <b>{syncStatus.vector_index_ntotal}</b> / Payloads:{" "}
          <b>{syncStatus.vector_payload_count}</b> | Neo4j:{" "}
          <b>{syncStatus.graph_connected ? "Connected" : "Offline (Fallback Active)"}</b>
        </Alert>
      )}
      {corpusDocs.length > 0 && (
        <div style={{ maxHeight: 280, overflowY: "auto", marginTop: 8, marginBottom: 16 }}>
          {corpusDocs.slice(0, 50).map((doc) => (
            <div
              key={doc.document_id}
              className="stRow"
              style={{
                alignItems: "center",
                padding: "6px 8px",
                borderBottom: "1px solid var(--border-subtle, #2a2f3a)",
                fontSize: "0.85rem",
              }}
            >
              <div className="stCol" style={{ flex: 3 }}>
                <b>{doc.filename}</b>
                <div className="stCaption">
                  {doc.canonical_path} • {doc.chunk_count} chunks •{" "}
                  {doc.vector_synced ? "FAISS ✓" : "FAISS ✗"} •{" "}
                  {doc.graph_synced ? "Graph ✓" : "Graph deferred"} •{" "}
                  <span>{doc.status}</span>
                </div>
              </div>
              <div className="stCol" style={{ flex: 0, minWidth: 96 }}>
                <Button
                  kind="danger"
                  onClick={async () => {
                    try {
                      await deleteCorpusDocument(doc.document_id, true);
                      pushToast(`Deleted '${doc.filename}' cleanly.`);
                      await handleRefreshCorpusAndSync();
                    } catch (err) {
                      pushToast(err?.message || `Failed to delete '${doc.filename}'.`, "error");
                    }
                  }}
                >
                  <Trash2 size={14} strokeWidth={1.75} style={{ marginRight: 4, verticalAlign: "-2px" }} />
                  Delete
                </Button>
              </div>
            </div>
          ))}
        </div>
      )}

      <h3 className="stSubheader">Proposed Regulatory Supersession Edges (Review Queue)</h3>
      {proposedEdges.length === 0 ? (
        <Alert type="info">No pending proposed supersession edges requiring review.</Alert>
      ) : (
        <>
          <div className="stCaption">Review {proposedEdges.length} auto-detected regulatory supersession relationships:</div>
          {proposedEdges.map((p) => (
            <div className="stRow" key={p.edge_id} style={{ alignItems: "center" }}>
              <div className="stCol" style={{ flex: 3 }}>
                <b>{p.source}</b> <code>-[{p.rel}]-&gt;</code> <b>{p.target}</b>
              </div>
              <div className="stCol" style={{ flex: 1 }}>
                <Button kind="primary" fullWidth onClick={() => confirmEdge(p.edge_id)}>Confirm</Button>
              </div>
              <div className="stCol" style={{ flex: 1 }}>
                <Button kind="danger" fullWidth onClick={() => rejectEdge(p.edge_id)}>Reject</Button>
              </div>
            </div>
          ))}
        </>
      )}

      <Divider />
      <h3 className="stSubheader">
        <FileCheck2 size={17} strokeWidth={1.75} style={{ marginRight: 6, verticalAlign: "-3px" }} />
        Regulation 16C Legal Audit Report Export
      </h3>
      <Button kind="secondary" onClick={() => downloadText("SEBI_Reg16C_Compliance_Audit_Report.md", REPORT_MD, "text/markdown")}>
        Download Regulation 16C Audit Report (.md)
      </Button>
      <Expander title="Preview Compliance Report">
        <pre style={{ whiteSpace: "pre-wrap", fontSize: "0.85rem" }}>{REPORT_MD}</pre>
      </Expander>
    </div>
  );
}
