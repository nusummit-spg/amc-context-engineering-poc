import { useState, useRef, useEffect } from "react";
import {
  MessageSquare,
  ShieldCheck,
  AlertTriangle,
  LayoutGrid,
  Wrench,
  Globe2,
  PanelLeftClose,
  PanelLeftOpen,
  Plus,
  Trash2,
  Zap,
  LogOut,
  MoreHorizontal,
  MessageCircle,
  Scale,
  BarChart3,
  UserCog,
  Sun,
  Moon,
  Monitor,
  ChevronUp,
  ChevronDown,
  ClipboardCheck,
  AlertCircle,
} from "lucide-react";
import { useAppState } from "../state/AppState";
import { useToast } from "./widgets/Toast";
import { getRolePermissions, formatRoleLabel, isAdminRole } from "../data/rbac";
import { formatSidebarSessions } from "../utils/chatSessionUtils";
import { FEATURES } from "../config/features";
import { isPilotMode } from "../utils/pilotSources";

const WORKSPACE_TABS = [
  { label: "Chat", icon: MessageCircle, key: "chat" },
  { label: "Compare", icon: Scale, key: "compare", permKey: "can_access_compare_tab" },
  { label: "Analytics", icon: BarChart3, key: "analytics", permKey: "can_access_analytics_tab" },
  { label: "Admin & Governance", icon: UserCog, key: "admin", permKey: "can_view_admin_panel" },
];

const THEME_OPTIONS = [
  { id: "light", label: "Light", Icon: Sun, hint: "Always use the light theme" },
  { id: "dark", label: "Dark", Icon: Moon, hint: "Follow your operating system setting" },
  { id: "system", label: "System", Icon: Monitor, hint: "Follow your operating system setting" },
];

const PAGES = [
  { id: "01_Scorecard", label: "Compliance Scorecard", shortLabel: "Scorecard", Icon: ShieldCheck },
  { id: "02_Violations", label: "Violations Explorer", shortLabel: "Violations", Icon: AlertTriangle },
  { id: "03_Funds", label: "Fund Schemes Matrix", shortLabel: "Funds", Icon: LayoutGrid },
  { id: "04_Remediation", label: "Remediation & SLA", shortLabel: "Remediation", Icon: Wrench },
  { id: "05_Multi_Region", label: "Multi-Jurisdiction", shortLabel: "Multi-Region", Icon: Globe2 },
  { id: "06_Governance", label: "Governance Review Queue", shortLabel: "Governance", Icon: ClipboardCheck },
];

export default function Sidebar() {
  const {
    activeUser,
    chatSessions,
    chatSessionId,
    animatingSessionId,
    loadChatSession,
    deleteChatSession,
    startNewChatSession,
    indexingTasks,
    clearCache,
    isCacheClearing,
    activePage,
    setActivePage,
    activeTab,
    setActiveTab,
    isSidebarOpen,
    toggleSidebar,
    logout,
    theme,
    setTheme,
  } = useAppState();
  const pushToast = useToast();

  const role = activeUser?.role || "Compliance & Regulatory Officer";
  const perms = getRolePermissions(role);
  const canAdmin = isAdminRole(role);
  const canCompare = perms.can_access_compare_tab ?? true;
  const canAnalytics = perms.can_access_analytics_tab ?? true;

  // Read-only verified pilot: every page below Chat calls a route the backend perimeter denies, and some
  // of them fall back to sample data that would be shown as if it were real. Show Chat only.
  const pilot = isPilotMode();

  const workspaceTabs = WORKSPACE_TABS.filter((t) => {
    if (pilot) return t.key === "chat";
    if (!t.permKey) return true;
    if (t.key === "admin") return canAdmin;
    return perms[t.permKey] ?? true;
  });

  const isFeedbackTriageActive = activePage === "feedback_triage" || activePage === "admin_feedback_issues";

  const [isAccountMenuOpen, setIsAccountMenuOpen] = useState(false);
  const [isWorkspaceOpen, setIsWorkspaceOpen] = useState(true);
  const [isComplianceOpen, setIsComplianceOpen] = useState(true);
  const accountRef = useRef(null);

  // Close account popover on click outside
  useEffect(() => {
    function handleClickOutside(e) {
      if (accountRef.current && !accountRef.current.contains(e.target)) {
        setIsAccountMenuOpen(false);
      }
    }
    if (isAccountMenuOpen) {
      document.addEventListener("mousedown", handleClickOutside);
    }
    return () => {
      document.removeEventListener("mousedown", handleClickOutside);
    };
  }, [isAccountMenuOpen]);

  const handleClearCache = async () => {
    const ok = await clearCache();
    if (ok) {
      pushToast("Intent Cache cleared for your admin account! Next query will execute fresh LLM synthesis.");
    } else {
      pushToast("Failed to clear Intent Cache. Admin privileges are required.");
    }
    setIsAccountMenuOpen(false);
  };

  const handleLogout = () => {
    setIsAccountMenuOpen(false);
    logout();
    if (typeof window !== "undefined" && window.innerWidth <= 1024) {
      toggleSidebar();
    }
  };

  const activeIndexing = indexingTasks.filter((t) => t.status === "PROCESSING").slice(0, 3);

  const sessions = formatSidebarSessions(chatSessions, 50);

  const handleWorkspaceSelect = (idx) => {
    setActiveTab(idx);
    if (activePage !== "app") {
      setActivePage("app");
    }
    if (typeof window !== "undefined" && window.innerWidth <= 1024) {
      toggleSidebar();
    }
  };

  const handleMyFeedbackSelect = () => {
    setActivePage("my_feedback");
    if (typeof window !== "undefined" && window.innerWidth <= 1024) {
      toggleSidebar();
    }
  };

  const handleFeedbackTriageSelect = () => {
    setActivePage("feedback_triage");
    if (typeof window !== "undefined" && window.innerWidth <= 1024) {
      toggleSidebar();
    }
  };

  // Backwards-compatible alias for existing tests / references
  const handleFeedbackIssuesSelect = handleFeedbackTriageSelect;

  const handlePageSelect = (pageId) => {
    setActivePage(pageId);
    if (typeof window !== "undefined" && window.innerWidth <= 1024) {
      toggleSidebar();
    }
  };

  const handleSessionSelect = (sessionId) => {
    loadChatSession(sessionId);
    if (activePage !== "app") {
      setActivePage("app");
    }
    if (activeTab !== 0) {
      setActiveTab(0);
    }
    if (typeof window !== "undefined" && window.innerWidth <= 1024) {
      toggleSidebar();
    }
  };

  const handleNewSession = () => {
    startNewChatSession();
    if (activePage !== "app") {
      setActivePage("app");
    }
    if (activeTab !== 0) {
      setActiveTab(0);
    }
    if (typeof window !== "undefined" && window.innerWidth <= 1024) {
      toggleSidebar();
    }
  };

  const initials = (activeUser?.full_name || activeUser?.username || "U")
    .split(" ")
    .map((p) => p[0])
    .filter(Boolean)
    .slice(0, 2)
    .join("")
    .toUpperCase();

  return (
    <aside className={`stSidebar ${isSidebarOpen ? "" : "stSidebar--collapsed"}`} aria-label="Sidebar navigation">
      {/* ── 1. Top Header Row with Brand & Collapse Toggle ── */}
      <div className="cg-sidebar-header">
        <div className="cg-sidebar-brand" title="AMC Context Engine">
          <span className="cg-sidebar-logo">AMC</span>
          <span className="cg-sidebar-brand-text">Context Engine</span>
        </div>
        <button
          type="button"
          className="cg-sidebar-toggle-btn"
          onClick={toggleSidebar}
          title={isSidebarOpen ? "Collapse sidebar" : "Expand sidebar"}
          aria-label={isSidebarOpen ? "Collapse sidebar" : "Expand sidebar"}
        >
          {isSidebarOpen ? <PanelLeftClose size={18} strokeWidth={1.75} /> : <PanelLeftOpen size={18} strokeWidth={1.75} />}
        </button>
      </div>

      {/* ── 2. Prominent New Chat Button ── */}
      <div className="cg-new-chat-wrapper">
        <button
          type="button"
          className="cg-new-chat-btn"
          onClick={handleNewSession}
          title="Start a new chat conversation"
        >
          <span className="cg-new-chat-icon">
            <Plus size={16} strokeWidth={2.25} />
          </span>
          <span className="cg-new-chat-text">New chat</span>
        </button>
      </div>

      {/* ── 3–4. Scrollable middle: navigation + chat history ── */}
      <div className="cg-sidebar-middle">
      {/* ── 3a. Workspace Section (Chat / Compare / Analytics / Admin) ── */}
      <div className="cg-nav-section">
        <button
          type="button"
          className="cg-nav-section-header"
          onClick={() => setIsWorkspaceOpen((prev) => !prev)}
          aria-expanded={isWorkspaceOpen}
          title={isWorkspaceOpen ? "Collapse Workspace" : "Expand Workspace"}
        >
          <span className="cg-section-label">Workspace</span>
          <span className="cg-nav-section-toggle">
            {isWorkspaceOpen ? (
              <ChevronUp size={14} strokeWidth={1.75} />
            ) : (
              <ChevronDown size={14} strokeWidth={1.75} />
            )}
          </span>
        </button>
        {(isWorkspaceOpen || !isSidebarOpen) && (
          <nav className="cg-nav-list" aria-label="Workspace Navigation">
            {workspaceTabs.map((t, idx) => {
              const isActive = (!activePage || activePage === "app") && activeTab === idx;
              const Icon = t.icon;
              return (
                <button
                  key={t.key}
                  type="button"
                  className={`cg-nav-item ${isActive ? "active" : ""}`}
                  onClick={() => handleWorkspaceSelect(idx)}
                  title={t.label}
                >
                  <span className="cg-nav-icon"><Icon size={18} strokeWidth={1.75} /></span>
                  <span className="cg-nav-label">{t.label}</span>
                </button>
              );
            })}

            {/* Phase 3: "My Feedback" Personal View (Visible to all authenticated users) */}
            {FEATURES.MY_FEEDBACK_PAGE_ENABLED && !pilot && (
              <button
                type="button"
                className={`cg-nav-item ${activePage === "my_feedback" ? "active" : ""}`}
                onClick={handleMyFeedbackSelect}
                title="My Reported Feedback"
              >
                <span className="cg-nav-icon"><MessageSquare size={18} strokeWidth={1.75} /></span>
                <span className="cg-nav-label">My Feedback</span>
              </button>
            )}

            {/* "Feedback & Triage" Top-Level Navigation Item (Admin Only) */}
            {canAdmin && !pilot && (
              <button
                type="button"
                className={`cg-nav-item ${isFeedbackTriageActive ? "active" : ""}`}
                onClick={handleFeedbackTriageSelect}
                title="Feedback & Triage Queue"
              >
                <span className="cg-nav-icon"><AlertCircle size={18} strokeWidth={1.75} /></span>
                <span className="cg-nav-label">Feedback &amp; Triage</span>
              </button>
            )}
          </nav>
        )}
      </div>

      {/* ── 3b. Compliance Pages Section (hidden in the read-only pilot) ── */}
      {!pilot && (
      <div className="cg-nav-section">
        <button
          type="button"
          className="cg-nav-section-header"
          onClick={() => setIsComplianceOpen((prev) => !prev)}
          aria-expanded={isComplianceOpen}
          title={isComplianceOpen ? "Collapse Compliance Modules" : "Expand Compliance Modules"}
        >
          <span className="cg-section-label">Compliance Modules</span>
          <span className="cg-nav-section-toggle">
            {isComplianceOpen ? (
              <ChevronUp size={14} strokeWidth={1.75} />
            ) : (
              <ChevronDown size={14} strokeWidth={1.75} />
            )}
          </span>
        </button>
        {(isComplianceOpen || !isSidebarOpen) && (
          <nav className="cg-nav-list" aria-label="Compliance Modules Navigation">
            {PAGES.filter((p) => canAdmin || p.id !== "06_Governance").map((p) => {
              const isActive = activePage === p.id;
              const Icon = p.Icon;
              return (
                <button
                  key={p.id}
                  type="button"
                  className={`cg-nav-item ${isActive ? "active" : ""}`}
                  onClick={() => handlePageSelect(p.id)}
                  title={p.label}
                >
                  <span className="cg-nav-icon"><Icon size={18} strokeWidth={1.75} /></span>
                  <span className="cg-nav-label">{p.label}</span>
                </button>
              );
            })}
          </nav>
        )}
      </div>
      )}

      {/* ── 4. Chat History / Sessions Section ── */}
      <div className="cg-sessions-section">
        <div className="cg-sessions-header">
          <span className="cg-section-label">Recent Chats</span>
          {sessions.length > 0 && <span className="cg-session-count">{sessions.length}</span>}
        </div>
        <div className="cg-sessions-scroll">
          {sessions.length === 0 ? (
            <div className="cg-empty-sessions">No conversations yet</div>
          ) : (
            sessions.map((s) => {
              const isCurrent = s.session_id === chatSessionId && (!activePage || activePage === "app") && activeTab === 0;
              return (
                <div
                  key={s.session_id}
                  className={`cg-session-item ${isCurrent ? "active" : ""}`}
                  onClick={() => handleSessionSelect(s.session_id)}
                  title={s.title}
                >
                  <span className={`cg-session-icon ${isCurrent ? "cg-session-icon--current" : ""}`}>
                    {isCurrent ? <span className="cg-status-dot cg-status-dot--success" /> : <MessageSquare size={14} strokeWidth={1.75} />}
                  </span>
                  {animatingSessionId === s.session_id ? (
                    <span className="cg-session-title cg-session-title--animating">
                      {s.words.map((word, idx) => (
                        <span
                          key={idx}
                          className="cg-session-title-word"
                          style={{ animationDelay: `${idx * 65}ms` }}
                        >
                          {word}{idx < s.words.length - 1 ? "\u00A0" : ""}
                        </span>
                      ))}
                    </span>
                  ) : (
                    <span className="cg-session-title">{s.title}</span>
                  )}
                  <button
                    type="button"
                    className="cg-session-delete"
                    onClick={(e) => {
                      e.stopPropagation();
                      deleteChatSession(s.session_id);
                      pushToast("Session deleted");
                    }}
                    title="Delete chat session"
                    aria-label="Delete chat session"
                  >
                    <Trash2 size={13} strokeWidth={1.75} />
                  </button>
                </div>
              );
            })
          )}
        </div>
      </div>
      </div>

      {/* ── 5. Background Indexing Tasks Indicator (Compact) ── */}
      {activeIndexing.length > 0 && (
        <div className="cg-indexing-box" title={`Indexing ${activeIndexing[0].filename} (${activeIndexing[0].stage})`}>
          <div className="cg-indexing-head">
            <span className="cg-indexing-pulse" />
            <span className="cg-indexing-title">Indexing {activeIndexing.length} file(s)</span>
          </div>
          <div className="cg-indexing-name">{activeIndexing[0].filename}</div>
          <div className="cg-indexing-stage">{activeIndexing[0].stage}</div>
        </div>
      )}

      {/* ── 6. Bottom User Account Profile & Popover Menu ── */}
      <div className="cg-account-section" ref={accountRef}>
        {isAccountMenuOpen && (
          <div className="cg-account-popover" role="dialog" aria-label="Account Settings">
            <div className="cg-popover-header">
              <div className="cg-popover-avatar">{initials}</div>
              <div className="cg-popover-user">
                <div className="cg-popover-name">{activeUser?.full_name || "AMC Officer"}</div>
                <div className="cg-popover-email">{activeUser?.email || `${activeUser?.username || "user"}@amc.com`}</div>
              </div>
            </div>

            <div className="cg-popover-divider" />

            <div className="cg-popover-role-card">
              <div className="cg-popover-role-row">
                <span className="cg-popover-role-label">Role:</span>
                <span className="cg-popover-role-val">{formatRoleLabel(activeUser?.role || "Compliance Officer")}</span>
              </div>
              <div className="cg-popover-role-row">
                <span className="cg-popover-role-label">Dept:</span>
                <span className="cg-popover-role-val">{activeUser?.department || "General"}</span>
              </div>
            </div>

            <div className="cg-popover-divider" />

            <div className="cg-appearance">
              <div className="cg-appearance-label">Appearance</div>
              <div className="cg-appearance-options" role="radiogroup" aria-label="Appearance">
                {THEME_OPTIONS.map((opt) => {
                  const Icon = opt.Icon;
                  const isActive = theme === opt.id;
                  return (
                    <button
                      key={opt.id}
                      type="button"
                      role="radio"
                      aria-checked={isActive}
                      className={`cg-appearance-option ${isActive ? "active" : ""}`}
                      onClick={() => setTheme(opt.id)}
                      title={opt.hint}
                    >
                      <Icon size={15} strokeWidth={1.75} />
                      <span>{opt.label}</span>
                    </button>
                  );
                })}
              </div>
            </div>

            <div className="cg-popover-divider" />

            {canAdmin && !pilot && (
            <button
              type="button"
              className="cg-popover-item"
              onClick={handleClearCache}
              disabled={isCacheClearing}
              title="Flush cached intent and semantic responses for your admin account only"
            >
              <span className="cg-popover-item-icon"><Zap size={16} strokeWidth={1.75} /></span>
              <span>{isCacheClearing ? "Flushing Cache..." : "Clear Intent Cache"}</span>
            </button>
            )}

            <button
              type="button"
              className="cg-popover-item cg-popover-item--danger"
              onClick={handleLogout}
              title="Sign out of AMC Context Engine"
            >
              <span className="cg-popover-item-icon"><LogOut size={16} strokeWidth={1.75} /></span>
              <span>Sign out</span>
            </button>
          </div>
        )}

        <button
          type="button"
          className={`cg-account-btn ${isAccountMenuOpen ? "active" : ""}`}
          onClick={() => setIsAccountMenuOpen((prev) => !prev)}
          title={`${activeUser?.full_name || "User"} (${activeUser?.role || "Role"})`}
          aria-expanded={isAccountMenuOpen}
        >
          <div className="cg-account-avatar">{initials}</div>
          <div className="cg-account-info">
            <div className="cg-account-name">{activeUser?.full_name || "AMC User"}</div>
            <div className="cg-account-role">
              {activeUser?.role ? formatRoleLabel(activeUser.role).split("/")[0].trim() : "Compliance"}
            </div>
          </div>
          <div className="cg-account-more">
            <MoreHorizontal size={16} strokeWidth={1.75} />
          </div>
        </button>
      </div>
    </aside>
  );
}
