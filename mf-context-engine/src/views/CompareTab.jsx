import { useState } from "react";
import { Plus, Trash2, Copy, Check } from "lucide-react";
import TextInput from "../components/widgets/TextInput";
import AutoGrowTextarea from "../components/widgets/AutoGrowTextarea";
import Button from "../components/widgets/Button";
import Expander from "../components/widgets/Expander";
import Divider from "../components/widgets/Divider";
import Alert from "../components/widgets/Alert";
import { useAppState } from "../state/AppState";
import { useToast } from "../components/widgets/Toast";
import TraditionalPanel from "./panels/TraditionalPanel";
import ContextGraphPanel from "./panels/ContextGraphPanel";
import ComparisonSummary from "./panels/ComparisonSummary";
import { getPromptText, copyTextToClipboard } from "../utils/promptUtils";
import { isAdminRole } from "../data/rbac";

/** Placeholder card with the shape of a result panel, shown while one is generating. */
function PendingPanel({ kind, label }) {
  return (
    <div className="cg-wrap cg-panel" aria-busy="true" aria-label={`${label} is generating`}>
      <div className="cg-panel-head">
        <div className="cg-panel-title">
          <span className={`cg-dot ${kind}`}></span>{label}
        </div>
        <span className="stSkeleton stSkeleton--pill" />
      </div>
      <div className="cg-thinking" role="status" aria-live="polite">
        <span className="cg-thinking-dots" aria-hidden="true"><span /><span /><span /></span>
        <span>Generating…</span>
      </div>
      <span className="stSkeleton stSkeleton--text" />
      <span className="stSkeleton stSkeleton--text is-medium" />
      <span className="stSkeleton stSkeleton--text is-short" />
      <span className="stSkeleton stSkeleton--block" />
      <span className="stSkeleton stSkeleton--text is-medium" />
    </div>
  );
}

function CompareQuery({ content }) {
  const [copied, setCopied] = useState(false);

  const queryText = getPromptText(content);

  const handleCopy = async () => {
    if (!queryText) return;
    const ok = await copyTextToClipboard(queryText);
    if (ok) {
      setCopied(true);
      setTimeout(() => setCopied(false), 1600);
    }
  };

  return (
    <div className="cg-cmp-query">
      <div className="cg-cmp-query-text">{queryText}</div>
      <button
        type="button"
        className={`cg-cmp-query-copy-btn ${copied ? "cg-cmp-query-copy-btn--copied" : ""}`}
        onClick={handleCopy}
        title={copied ? "Copied to clipboard" : "Copy prompt"}
        aria-label={copied ? "Copied to clipboard" : "Copy prompt"}
      >
        {copied ? <Check size={12} strokeWidth={2} /> : <Copy size={12} strokeWidth={1.75} />}
        <span>{copied ? "Copied" : "Copy"}</span>
      </button>
    </div>
  );
}

export default function CompareTab({ role }) {
  const {
    compareSessionId, compareQuery, setCompareQuery,
    isCompareLoading, getCompareHistory,
    startNewCompareSession, loadCompareSession, sendCompareMessage,
    clearCache, isCacheClearing,
    lastHybrid, lastTraditional,
  } = useAppState();
  const pushToast = useToast();

  const [resumeId, setResumeId] = useState("");
  const [resumeError, setResumeError] = useState("");

  const history = getCompareHistory(compareSessionId);

  const isAdmin = isAdminRole(role);

  const handleClearCache = async () => {
    const ok = await clearCache();
    if (ok) {
      pushToast("Intent Cache cleared for your admin account! Next query will execute fresh LLM synthesis.");
    } else {
      pushToast("Failed to clear Intent Cache. Admin privileges are required.");
    }
  };

  const handleRun = async () => {
    if (!compareQuery.trim() || isCompareLoading) return;
    await sendCompareMessage();
  };

  const handleResumeLoad = () => {
    if (!resumeId.trim()) return;
    const ok = loadCompareSession(resumeId.trim());
    if (!ok) {
      setResumeError("No saved session found with that ID.");
    } else {
      setResumeError("");
      pushToast("Loaded saved comparison session!");
    }
  };

  const turns = [];
  for (let i = 0; i < history.length; i += 2) {
    turns.push([history[i], history[i + 1]]);
  }

  return (
    <div>
      <div className="stCompareBar">
        <div className="stCompareBar-input">
          <div className="stTextInput">
            <AutoGrowTextarea
              value={compareQuery}
              onChange={setCompareQuery}
              onSubmit={handleRun}
              maxRows={6}
              placeholder="Type your query and run it against both search modes (Traditional vs ContextGraph)…"
            />
          </div>
        </div>
        <div className="stCompareBar-actions">
          <Button kind="primary" disabled={isCompareLoading || !compareQuery.trim()} onClick={handleRun}>
            {isCompareLoading ? "Running…" : "Run query"}
          </Button>
          <Button
            kind="secondary"
            onClick={() => {
              startNewCompareSession();
              pushToast("Started new comparison session");
            }}
          >
            <Plus size={15} strokeWidth={2} style={{ marginRight: 6, verticalAlign: "-2px" }} />
            New Session
          </Button>
          {isAdmin && (
          <Button
            kind="secondary"
            disabled={isCacheClearing}
            title="Flush cached intent and semantic responses for your admin account only"
            onClick={handleClearCache}
          >
            <Trash2 size={15} strokeWidth={1.75} style={{ marginRight: 6, verticalAlign: "-2px" }} />
            {isCacheClearing ? "Flushing…" : "Clear Cache"}
          </Button>
          )}
        </div>
      </div>

      <Expander title={<>Comparison Session: <code>{compareSessionId}</code>  ·  resume a previous session</>}>
        <TextInput
          value={resumeId}
          onChange={setResumeId}
          labelVisible={false}
          placeholder="Paste a comparison session ID and press Enter…"
        />
        {resumeId && (
          <div style={{ marginTop: 8 }}>
            <Button kind="secondary" onClick={handleResumeLoad}>Load session</Button>
          </div>
        )}
        {resumeError && <div style={{ marginTop: 8 }}><Alert type="error">{resumeError}</Alert></div>}
      </Expander>

      {turns.length === 0 && (lastTraditional || lastHybrid) && (
        <>
          <ComparisonSummary traditional={lastTraditional} hybrid={lastHybrid} />
          <div className="stRow stRow--compare">
            <div className="stCol" style={{ flex: 1 }}>
              {lastTraditional && <TraditionalPanel r={lastTraditional} />}
            </div>
            <div className="stCol" style={{ flex: 1 }}>
              {lastHybrid && (
                <ContextGraphPanel
                  r={lastHybrid}
                  entitySummary={lastHybrid.entity_summary}
                  showFeedback={false}
                />
              )}
            </div>
          </div>
        </>
      )}

      {turns.map(([userMsg, asstMsg], i) => (
        <div key={i} className="cg-cmp-turn">
          <CompareQuery content={userMsg.content} />
          {!asstMsg ? (
            <Divider />
          ) : asstMsg.loading ? (
            <>
              <div className="stRow stRow--compare">
                <div className="stCol" style={{ flex: 1 }}>
                  <PendingPanel kind="trad" label="Traditional Document Search" />
                </div>
                <div className="stCol" style={{ flex: 1 }}>
                  <PendingPanel kind="ctx" label="ContextGraph" />
                </div>
              </div>
              <Divider />
            </>
          ) : (
            <>
              {asstMsg.error_trad && <Alert type="error">Traditional RAG failed: {asstMsg.error_trad}</Alert>}
              {asstMsg.error_hybrid && <Alert type="error">ContextGraph failed: {asstMsg.error_hybrid}</Alert>}
              <ComparisonSummary traditional={asstMsg.traditional} hybrid={asstMsg.hybrid} />
              <div className="stRow stRow--compare">
                <div className="stCol" style={{ flex: 1 }}>
                  {asstMsg.traditional ? (
                    <TraditionalPanel r={asstMsg.traditional} />
                  ) : (
                    <Alert type="warning">No traditional search result.</Alert>
                  )}
                </div>
                <div className="stCol" style={{ flex: 1 }}>
                  {asstMsg.hybrid ? (
                    <ContextGraphPanel
                      r={asstMsg.hybrid}
                      entitySummary={asstMsg.hybrid?.entity_summary}
                      showFeedback={false}
                    />
                  ) : (
                    <Alert type="warning">No ContextGraph result.</Alert>
                  )}
                </div>
              </div>
              <Divider />
            </>
          )}
        </div>
      ))}
    </div>
  );
}
