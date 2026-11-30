import React from "react";
import { FileText, ExternalLink, Download } from "lucide-react";
import Tooltip from "./Tooltip";
import { PILOT_SOURCE_DISABLED_TEXT, isPilotMode, pilotSafeSourceUrl } from "../../utils/pilotSources";
import { openAuthenticatedFile } from "../../services/api";
import "./CitationMark.css";

export default function CitationMark({ citation, marker }) {
  if (!citation) {
    return (
      <span className="mf-cite-mark mf-cite-mark--fallback">
        [{marker}]
      </span>
    );
  }

  const src = citation.source || citation;
  const docTitle = src.document_name || src.document_title || src.name || src.doc || "Source Document";
  const pageNum = src.page_number !== undefined ? src.page_number : src.page;
  const pageLabel = src.page_label || (pageNum != null ? `p. ${pageNum}` : "—");
  const snippet = src.snippet || src.verbatim_text || src.full_text || "";
  
  let sourceUrl = src.source_url || src.url;
  const isCsv = docTitle.toLowerCase().endsWith(".csv") || (sourceUrl && sourceUrl.toLowerCase().includes(".csv"));
  if (!sourceUrl) {
    if (docTitle.toLowerCase().endsWith(".pdf")) {
      sourceUrl = `/api/files/${encodeURIComponent(docTitle)}${pageNum ? `#page=${pageNum}` : ""}`;
    } else if (isCsv) {
      sourceUrl = `/api/files/${encodeURIComponent(docTitle)}?download=true`;
    }
  }
  // Read-only pilot: no dead links to the denied raw document routes.
  const pilot = isPilotMode();
  sourceUrl = pilotSafeSourceUrl(sourceUrl, pilot);

  const tooltipContent = (
    <div>
      <div className="mf-tooltip-title">
        <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
          <FileText size={14} strokeWidth={1.75} style={{ flexShrink: 0 }} />
          {docTitle}
        </span>
        <span className="mf-tooltip-badge">{isCsv ? "CSV Data" : pageLabel}</span>
      </div>
      {snippet && (
        <div className="mf-tooltip-snippet">
          "{snippet.length > 360 ? snippet.slice(0, 360) + "…" : snippet}"
        </div>
      )}
      <div className="mf-tooltip-footer">
        <span>Citation [{marker}]</span>
        {sourceUrl ? (
          isCsv ? (
            <a
              href={sourceUrl}
              download={docTitle}
              className="mf-tooltip-link"
              onClick={(e) => {
                e.stopPropagation();
                if (sourceUrl.startsWith("/api/")) {
                  e.preventDefault();
                  openAuthenticatedFile(sourceUrl, { download: true, filename: docTitle }).catch(console.error);
                }
              }}
              title={`Download ${docTitle} to your local system`}
            >
              Download CSV <Download size={11} strokeWidth={1.75} style={{ verticalAlign: "-1px", marginLeft: 3 }} />
            </a>
          ) : (
            <a
              href={sourceUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="mf-tooltip-link"
              onClick={(e) => {
                e.stopPropagation();
                if (sourceUrl.startsWith("/api/")) {
                  e.preventDefault();
                  openAuthenticatedFile(sourceUrl, { download: false, filename: docTitle }).catch(console.error);
                }
              }}
              title={`Open ${docTitle}${pageNum ? ` at page ${pageNum}` : ""} in a new tab`}
            >
              Open Document <ExternalLink size={11} strokeWidth={1.75} style={{ verticalAlign: "-1px", marginLeft: 3 }} />
            </a>
          )
        ) : (
          <span title={pilot ? PILOT_SOURCE_DISABLED_TEXT : undefined}>
            {pilot ? "(Source view disabled in pilot)" : "(Document unlinked)"}
          </span>
        )}
      </div>
    </div>
  );

  return (
    <Tooltip content={tooltipContent} placement="top" maxWidth={440} minWidth={340}>
      <span className="mf-cite-mark" aria-label={`Citation ${marker}: ${docTitle} ${isCsv ? "CSV" : pageLabel}`}>
        [{marker}]
      </span>
    </Tooltip>
  );
}
