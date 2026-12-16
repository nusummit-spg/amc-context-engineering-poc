import { useState, useEffect, useRef } from "react";
import {
  Plus,
  Trash2,
  Database,
  RefreshCw,
  KeyRound,
  Copy,
  Check,
  Pencil,
  Eye,
  EyeOff,
  X,
  ShieldAlert,
} from "lucide-react";
import Divider from "../../components/widgets/Divider";
import TextInput from "../../components/widgets/TextInput";
import Selectbox from "../../components/widgets/Selectbox";
import Button from "../../components/widgets/Button";
import Alert from "../../components/widgets/Alert";
import { AMCRole, formatRoleLabel } from "../../data/rbac";
import { useAppState } from "../../state/AppState";

const ROLE_OPTIONS = [
  "Administrator (admin)",
  ...Object.values(AMCRole),
];

const STATUS_OPTIONS = ["Active", "Inactive", "Suspended", "Pending"];

const STATUS_BADGE_STYLE = {
  active: { bg: "#dcfce7", color: "#15803d", border: "#bbf7d0" },
  pending: { bg: "#fef3c7", color: "#b45309", border: "#fde68a" },
  inactive: { bg: "#f1f5f9", color: "#475569", border: "#cbd5e1" },
  suspended: { bg: "#fee2e2", color: "#b91c1c", border: "#fecaca" },
};

const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

export default function AdminUsersTab() {
  const {
    users,
    saveUserProfile,
    updateUserPassword,
    deleteUserProfile,
    activeUser,
    activeUsername,
    authedUsername,
    refreshUsers,
    isUsersSyncing,
    usersError,
  } = useAppState();

  const currentAdmin = (authedUsername || activeUsername || activeUser?.username || "").trim();
  const normalize = (s) => (s || "").trim().toLowerCase().replaceAll(".", "_");
  const isSelf = (uname) => {
    if (!currentAdmin || !uname) return false;
    return normalize(uname) === normalize(currentAdmin);
  };

  // Re-sync with backend (data.db auth_users) on tab mount
  useEffect(() => {
    if (typeof refreshUsers === "function") {
      refreshUsers();
    }
  }, [refreshUsers]);

  // Create / Edit Profile state
  const [editingUsername, setEditingUsername] = useState(null);
  const [username, setUsername] = useState("");
  const [fullName, setFullName] = useState("");
  const [email, setEmail] = useState("");
  const [role, setRole] = useState(AMCRole.COMPLIANCE_OFFICER);
  const [department, setDepartment] = useState("");
  const [statusVal, setStatusVal] = useState("Active");
  const [password, setPassword] = useState("");
  const [showCreatePassword, setShowCreatePassword] = useState(false);
  const [isSaving, setIsSaving] = useState(false);
  const [formMsg, setFormMsg] = useState(null);
  const [issuedInvite, setIssuedInvite] = useState(null);
  const [copiedInvite, setCopiedInvite] = useState(false);

  // Set / Reset Password state
  const [resetTargetUser, setResetTargetUser] = useState(users[0]?.username || "");
  const [resetPassword, setResetPassword] = useState("");
  const [confirmResetPassword, setConfirmResetPassword] = useState("");
  const [showResetPassword, setShowResetPassword] = useState(false);
  const [isResetting, setIsResetting] = useState(false);
  const [resetMsg, setResetMsg] = useState(null);

  const profileFormRef = useRef(null);
  const resetFormRef = useRef(null);

  useEffect(() => {
    if (users.length > 0 && !users.some((u) => u.username === resetTargetUser)) {
      setResetTargetUser(users[0]?.username || "");
    }
  }, [users, resetTargetUser]);

  // System-protected users that cannot be removed
  const protectedUsernames = [
    "sarah_compliance",
    "sarah.compliance",
    "compliance_officer",
    "admin",
    "amc_admin",
    "amc_auditor",
    "amc_researcher",
  ];
  const isProtectedUser = (uname) => {
    const norm = normalize(uname);
    return isSelf(uname) || protectedUsernames.some((p) => normalize(p) === norm);
  };

  // Filter out system-protected default users AND the currently logged in administrator's account
  const removableUsers = users.filter((u) => !isProtectedUser(u.username));

  const [delUser, setDelUser] = useState(removableUsers[0]?.username || "");
  const [confirmDeleteUser, setConfirmDeleteUser] = useState(null);
  const [isDeleting, setIsDeleting] = useState(false);
  const [delMsg, setDelMsg] = useState(null);

  useEffect(() => {
    if (removableUsers.length > 0 && !removableUsers.some((u) => u.username === delUser)) {
      setDelUser(removableUsers[0]?.username || "");
    } else if (removableUsers.length === 0 && delUser) {
      setDelUser("");
    }
  }, [removableUsers, delUser]);

  const mapRoleToBackend = (displayOrEnum) => {
    const raw = (displayOrEnum || "").toLowerCase().trim();
    if (["admin", "compliance_officer", "analyst", "viewer", "reviewer"].includes(raw)) return raw;
    if (raw.includes("administrator") || raw === "admin") return "admin";
    if (raw.includes("compliance")) return "compliance_officer";
    if (raw.includes("fund manager") || raw.includes("portfolio")) return "reviewer";
    if (raw.includes("esg")) return "analyst";
    if (raw.includes("sales")) return "reviewer";
    if (raw.includes("retail") || raw.includes("investor")) return "viewer";
    return "analyst";
  };

  const mapBackendRoleToOption = (backendRole) => {
    const raw = (backendRole || "").toLowerCase().trim();
    if (raw === "admin" || raw === "administrator") return "Administrator (admin)";
    if (raw === "compliance_officer" || raw.includes("compliance")) return AMCRole.COMPLIANCE_OFFICER;
    if (raw === "reviewer" || raw.includes("fund manager") || raw.includes("portfolio")) return AMCRole.FUND_MANAGER;
    if (raw === "analyst" || raw.includes("esg")) return AMCRole.ESG_ANALYST;
    if (raw === "viewer" || raw.includes("retail") || raw.includes("investor")) return AMCRole.RETAIL_INVESTOR;
    if (ROLE_OPTIONS.includes(backendRole)) return backendRole;
    return AMCRole.ESG_ANALYST;
  };

  const resetProfileForm = () => {
    setEditingUsername(null);
    setUsername("");
    setFullName("");
    setEmail("");
    setRole(AMCRole.COMPLIANCE_OFFICER);
    setDepartment("");
    setStatusVal("Active");
    setPassword("");
    setShowCreatePassword(false);
  };

  const handleStartEdit = (user) => {
    setFormMsg(null);
    setIssuedInvite(null);
    setEditingUsername(user.username);
    setUsername(user.username);
    setFullName(user.full_name || user.display_name || user.username);
    setEmail(user.email || "");
    setRole(mapBackendRoleToOption(user.role));
    setDepartment(user.department || "");
    setStatusVal(user.status || "Active");
    setPassword("");
    profileFormRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  };

  const handleSelectForPasswordReset = (uname) => {
    setResetMsg(null);
    setResetTargetUser(uname);
    setResetPassword("");
    setConfirmResetPassword("");
    resetFormRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  };

  const handleSave = async () => {
    if (isSaving) return;
    setFormMsg(null);
    setIssuedInvite(null);
    setCopiedInvite(false);

    const cleanUsername = (editingUsername || username).trim().toLowerCase();
    const cleanFullName = fullName.trim();

    if (!cleanUsername || !cleanFullName) {
      setFormMsg({ type: "error", text: "Please fill in both Username and Full Name." });
      return;
    }
    if (cleanUsername.length < 3 || /\s/.test(cleanUsername)) {
      setFormMsg({ type: "error", text: "Username must be at least 3 characters with no spaces." });
      return;
    }

    const existingUser = editingUsername
      ? users.find((u) => normalize(u.username) === normalize(editingUsername))
      : users.find((u) => normalize(u.username) === normalize(cleanUsername));

    const effectiveEmail = email.trim() || existingUser?.email || `${cleanUsername}@amc.com`;
    if (!EMAIL_RE.test(effectiveEmail)) {
      setFormMsg({ type: "error", text: "Please enter a valid email address (e.g. jane.doe@amc.com)." });
      return;
    }

    if (password) {
      if (!password.trim() || password.length < 12) {
        setFormMsg({
          type: "error",
          text: "Password must be at least 12 non-whitespace characters (or leave blank to keep/invite).",
        });
        return;
      }
    }

    const effectiveDept = department.trim() || existingUser?.department || "General";

    const userPayload = {
      username: existingUser ? existingUser.username : cleanUsername,
      display_name: cleanFullName,
      full_name: cleanFullName,
      role: mapRoleToBackend(role),
      department: effectiveDept,
      email: effectiveEmail,
      ...(existingUser ? { status: statusVal } : {}),
      ...(password ? { password } : {}),
      ...(existingUser ? { _updateExisting: true } : {}),
    };

    setIsSaving(true);
    try {
      const resp = await saveUserProfile(userPayload);
      if (resp?.invitation_token) {
        setIssuedInvite({
          username: resp.username || cleanUsername,
          token: resp.invitation_token,
          expiresAt: resp.expires_at,
        });
        setFormMsg({
          type: "success",
          text: `User '${cleanUsername}' created in Pending status. Share the one-time invitation token below so they can activate their account on the login screen (or set their password below).`,
        });
      } else if (existingUser) {
        setFormMsg({
          type: "success",
          text: password
            ? `User profile and password updated for '${existingUser.username}'.`
            : `User profile updated for '${existingUser.username}'.`,
        });
      } else {
        setFormMsg({
          type: "success",
          text: `User '${cleanUsername}' created and activated. They can sign in immediately with the password you set.`,
        });
      }
      resetProfileForm();
    } catch (err) {
      setFormMsg({ type: "error", text: err?.message || "Failed to save user profile." });
    } finally {
      setIsSaving(false);
    }
  };

  const handleCopyInvite = async () => {
    if (!issuedInvite?.token) return;
    try {
      await navigator.clipboard.writeText(issuedInvite.token);
      setCopiedInvite(true);
      setTimeout(() => setCopiedInvite(false), 2000);
    } catch {}
  };

  const handleResetPassword = async () => {
    if (isResetting || !resetTargetUser) return;
    setResetMsg(null);

    if (!resetPassword || !resetPassword.trim() || resetPassword.length < 12) {
      setResetMsg({ type: "error", text: "New password must be at least 12 non-whitespace characters." });
      return;
    }
    if (resetPassword !== confirmResetPassword) {
      setResetMsg({ type: "error", text: "Passwords do not match. Please re-enter the exact same password." });
      return;
    }

    setIsResetting(true);
    try {
      const resp = await updateUserPassword(resetTargetUser, resetPassword);
      setResetMsg({
        type: "success",
        text: resp?.message || `Password updated for '${resetTargetUser}'. They can sign in now.`,
      });
      setResetPassword("");
      setConfirmResetPassword("");
      setShowResetPassword(false);
    } catch (err) {
      setResetMsg({
        type: "error",
        text: err?.message || `Failed to update password for '${resetTargetUser}'.`,
      });
    } finally {
      setIsResetting(false);
    }
  };

  const handleDelete = async (targetName = delUser) => {
    if (isDeleting || !targetName) return;
    setDelMsg(null);
    if (isSelf(targetName)) {
      setDelMsg({ type: "error", text: "Administrators cannot delete their own account." });
      return;
    }
    setIsDeleting(true);
    try {
      await deleteUserProfile(targetName);
      if (editingUsername && normalize(editingUsername) === normalize(targetName)) {
        resetProfileForm();
      }
      setConfirmDeleteUser(null);
      setDelMsg({
        type: "success",
        text: `User profile '${targetName}' removed and synchronized with data.db auth users.`,
      });
    } catch (err) {
      setDelMsg({ type: "error", text: err?.message || `Failed to remove user '${targetName}'.` });
    } finally {
      setIsDeleting(false);
    }
  };

  const renderPasswordToggle = (shown, onToggle) => (
    <button
      type="button"
      onClick={onToggle}
      aria-label={shown ? "Hide password" : "Show password"}
      title={shown ? "Hide password" : "Show password"}
      style={{
        background: "transparent",
        border: "none",
        cursor: "pointer",
        padding: "2px",
        display: "inline-flex",
        alignItems: "center",
        color: "var(--color-ink-500, #64748b)",
      }}
    >
      {shown ? <EyeOff size={15} /> : <Eye size={15} />}
    </button>
  );

  return (
    <div>
      {/* Header + Sync button */}
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          marginBottom: 10,
          flexWrap: "wrap",
          gap: 8,
        }}
      >
        <div>
          <h3 className="stSubheader" style={{ margin: 0, display: "flex", alignItems: "center", gap: 8 }}>
            <Database size={18} style={{ color: "var(--color-navy-700, #1e3a8a)" }} />
            Active User Profiles
          </h3>
          <div style={{ fontSize: "0.82rem", color: "var(--text-muted, #64748b)", marginTop: 4 }}>
            Synchronized with <code style={{ fontSize: "0.78rem" }}>data.db</code> auth users ({users.length} profile
            {users.length === 1 ? "" : "s"})
          </div>
        </div>
        <button
          type="button"
          onClick={() => refreshUsers && refreshUsers()}
          disabled={isUsersSyncing}
          className="stButton"
          style={{
            display: "inline-flex",
            alignItems: "center",
            gap: 6,
            padding: "5px 12px",
            fontSize: "0.82rem",
            fontWeight: 500,
            cursor: isUsersSyncing ? "wait" : "pointer",
            borderRadius: 6,
            border: "1px solid var(--border-color, #cbd5e1)",
            backgroundColor: "transparent",
            color: "var(--text-color, #1e293b)",
          }}
          title="Re-sync active user profiles from data.db auth_users"
        >
          <RefreshCw size={13} style={{ animation: isUsersSyncing ? "st-spin 0.7s linear infinite" : "none" }} />
          {isUsersSyncing ? "Syncing..." : "Sync with Database"}
        </button>
      </div>

      {usersError && (
        <div style={{ marginBottom: 12 }}>
          <Alert type="error">
            Could not sync user directory: {usersError}
          </Alert>
        </div>
      )}

      {/* Interactive User Directory Table */}
      <div
        style={{
          border: "1px solid var(--color-border)",
          borderRadius: "var(--radius-md)",
          overflowX: "auto",
          background: "var(--color-surface)",
        }}
      >
        <table style={{ width: "100%", borderCollapse: "collapse", fontSize: "12.5px" }}>
          <thead>
            <tr style={{ background: "var(--color-navy-100)", borderBottom: "1px solid var(--color-border)" }}>
              <th style={{ padding: "9px 12px", textAlign: "left", fontWeight: 600 }}>Username</th>
              <th style={{ padding: "9px 12px", textAlign: "left", fontWeight: 600 }}>Full Name</th>
              <th style={{ padding: "9px 12px", textAlign: "left", fontWeight: 600 }}>Role</th>
              <th style={{ padding: "9px 12px", textAlign: "left", fontWeight: 600 }}>Department</th>
              <th style={{ padding: "9px 12px", textAlign: "left", fontWeight: 600 }}>Email</th>
              <th style={{ padding: "9px 12px", textAlign: "center", fontWeight: 600 }}>Status</th>
              <th style={{ padding: "9px 12px", textAlign: "center", fontWeight: 600, width: "210px" }}>Actions</th>
            </tr>
          </thead>
          <tbody>
            {users.length === 0 ? (
              <tr>
                <td colSpan={7} style={{ padding: "1.5rem", textAlign: "center", color: "var(--color-ink-500)" }}>
                  {isUsersSyncing ? "Loading user profiles..." : "No user profiles found."}
                </td>
              </tr>
            ) : (
              users.map((u) => {
                const stSlug = (u.status || "Active").toLowerCase();
                const stStyle = STATUS_BADGE_STYLE[stSlug] || STATUS_BADGE_STYLE.inactive;
                const selfAccount = isSelf(u.username);
                const protectedAccount = isProtectedUser(u.username);
                return (
                  <tr key={u.username} style={{ borderBottom: "1px solid var(--color-border)" }}>
                    <td style={{ padding: "8px 12px", fontWeight: 600 }}>
                      <code>{u.username}</code>
                      {selfAccount && (
                        <span
                          style={{
                            marginLeft: 6,
                            fontSize: "10px",
                            padding: "1px 6px",
                            borderRadius: "999px",
                            background: "#dbeafe",
                            color: "#1d4ed8",
                            fontWeight: 600,
                          }}
                        >
                          You
                        </span>
                      )}
                    </td>
                    <td style={{ padding: "8px 12px" }}>{u.full_name || u.display_name || u.username}</td>
                    <td style={{ padding: "8px 12px" }}>
                      <div>{formatRoleLabel(u.role)}</div>
                      {u.role !== formatRoleLabel(u.role) && (
                        <code style={{ fontSize: "10.5px", color: "var(--color-ink-500)" }}>{u.role}</code>
                      )}
                    </td>
                    <td style={{ padding: "8px 12px" }}>{u.department || "—"}</td>
                    <td style={{ padding: "8px 12px" }}>{u.email || "—"}</td>
                    <td style={{ padding: "8px 12px", textAlign: "center" }}>
                      <span
                        style={{
                          display: "inline-block",
                          padding: "2px 8px",
                          borderRadius: "999px",
                          fontSize: "11px",
                          fontWeight: 600,
                          background: stStyle.bg,
                          color: stStyle.color,
                          border: `1px solid ${stStyle.border}`,
                        }}
                      >
                        {u.status || "Active"}
                      </span>
                    </td>
                    <td style={{ padding: "8px 12px", textAlign: "center" }}>
                      <div style={{ display: "inline-flex", gap: 5, flexWrap: "wrap", justifyContent: "center" }}>
                        <button
                          type="button"
                          className="stButton kind-secondary"
                          style={{
                            padding: "3px 8px",
                            fontSize: "11px",
                            width: "auto",
                            display: "inline-flex",
                            alignItems: "center",
                            gap: 4,
                          }}
                          onClick={() => handleStartEdit(u)}
                          title={`Edit profile for ${u.username}`}
                        >
                          <Pencil size={11} />
                          <span>Edit</span>
                        </button>
                        <button
                          type="button"
                          className="stButton kind-secondary"
                          style={{
                            padding: "3px 8px",
                            fontSize: "11px",
                            width: "auto",
                            display: "inline-flex",
                            alignItems: "center",
                            gap: 4,
                            background: "#eff6ff",
                            color: "#1d4ed8",
                            borderColor: "#bfdbfe",
                          }}
                          onClick={() => handleSelectForPasswordReset(u.username)}
                          title={`Reset password for ${u.username}`}
                        >
                          <KeyRound size={11} />
                          <span>Password</span>
                        </button>
                        {!protectedAccount && (
                          confirmDeleteUser === u.username ? (
                            <>
                              <button
                                type="button"
                                className="stButton kind-secondary"
                                style={{
                                  padding: "3px 7px",
                                  fontSize: "11px",
                                  width: "auto",
                                  background: "#dc2626",
                                  color: "#fff",
                                  borderColor: "#dc2626",
                                }}
                                onClick={() => handleDelete(u.username)}
                                disabled={isDeleting}
                              >
                                Confirm
                              </button>
                              <button
                                type="button"
                                className="stButton kind-secondary"
                                style={{ padding: "3px 7px", fontSize: "11px", width: "auto" }}
                                onClick={() => setConfirmDeleteUser(null)}
                                disabled={isDeleting}
                              >
                                Cancel
                              </button>
                            </>
                          ) : (
                            <button
                              type="button"
                              className="stButton kind-secondary"
                              style={{
                                padding: "3px 8px",
                                fontSize: "11px",
                                width: "auto",
                                background: "#fef2f2",
                                color: "#b91c1c",
                                borderColor: "#fecaca",
                                display: "inline-flex",
                                alignItems: "center",
                                gap: 3,
                              }}
                              onClick={() => setConfirmDeleteUser(u.username)}
                              title={`Remove ${u.username}`}
                            >
                              <Trash2 size={11} />
                            </button>
                          )
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>

      <Divider />
      <div ref={profileFormRef} style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: 8 }}>
        <h3 className="stSubheader" style={{ margin: 0 }}>
          {editingUsername ? (
            <>
              <Pencil size={16} strokeWidth={1.75} style={{ marginRight: 6, verticalAlign: "-3px" }} />
              Edit User Profile: <code>{editingUsername}</code>
            </>
          ) : (
            <>
              <Plus size={17} strokeWidth={1.75} style={{ marginRight: 6, verticalAlign: "-3px" }} />
              Create / Update User Profile
            </>
          )}
        </h3>
        {editingUsername && (
          <button
            type="button"
            className="stButton kind-secondary"
            style={{ width: "auto", padding: "4px 10px", fontSize: "11.5px", display: "inline-flex", alignItems: "center", gap: 4 }}
            onClick={() => {
              resetProfileForm();
              setFormMsg(null);
            }}
          >
            <X size={12} />
            <span>Cancel Edit</span>
          </button>
        )}
      </div>

      <div className="stForm" style={{ marginTop: 10 }}>
        <div className="stFormRow">
          <div>
            <TextInput
              label="Username"
              value={username}
              onChange={setUsername}
              disabled={Boolean(editingUsername)}
              placeholder="e.g. j_doe_compliance"
              autoComplete="off"
            />
            <div style={{ height: 10 }} />
            <TextInput
              label="Full Name"
              value={fullName}
              onChange={setFullName}
              placeholder="e.g. Jane Doe"
              autoComplete="off"
            />
            <div style={{ height: 10 }} />
            <TextInput
              label="Email Address"
              value={email}
              onChange={setEmail}
              placeholder="jane.doe@amc.com"
              autoComplete="off"
            />
          </div>
          <div>
            <Selectbox
              label="Assign AMC Organizational Role"
              options={ROLE_OPTIONS}
              value={role}
              onChange={setRole}
            />
            <div style={{ height: 10 }} />
            <TextInput
              label="Department / Unit"
              value={department}
              onChange={setDepartment}
              placeholder="e.g. Legal & Compliance"
              autoComplete="off"
            />
            <div style={{ height: 10 }} />
            {editingUsername && (
              <>
                <Selectbox
                  label="Account Status"
                  options={STATUS_OPTIONS}
                  value={statusVal}
                  onChange={setStatusVal}
                />
                <div style={{ height: 10 }} />
              </>
            )}
            <TextInput
              label={editingUsername ? "New Password (optional — leave blank to keep current)" : "Initial Password (optional — min 12 chars)"}
              type={showCreatePassword ? "text" : "password"}
              value={password}
              onChange={setPassword}
              placeholder={editingUsername ? "Leave blank to keep existing password" : "Min 12 chars to activate immediately, or leave blank for invite"}
              autoComplete="new-password"
              name="admin_create_user_password"
              rightElement={renderPasswordToggle(showCreatePassword, () => setShowCreatePassword((s) => !s))}
            />
          </div>
        </div>
        <div style={{ marginTop: 12, display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
          <div style={{ minWidth: 200 }}>
            <Button kind="primary" fullWidth onClick={handleSave} disabled={isSaving}>
              {isSaving ? "Saving..." : editingUsername ? "Update User Profile" : "Save User Profile"}
            </Button>
          </div>
        </div>
        {formMsg && (
          <div style={{ marginTop: 10 }}>
            <Alert type={formMsg.type}>{formMsg.text}</Alert>
          </div>
        )}
        {issuedInvite && (
          <div
            style={{
              marginTop: 10,
              padding: "12px 14px",
              borderRadius: 6,
              border: "1px solid var(--border-color, #cbd5e1)",
              backgroundColor: "rgba(30, 58, 138, 0.04)",
              fontSize: "0.85rem",
            }}
          >
            <div style={{ fontWeight: 600, marginBottom: 6 }}>
              One-Time Invitation Token for <code>{issuedInvite.username}</code>
            </div>
            <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
              <code
                style={{
                  padding: "4px 8px",
                  borderRadius: 4,
                  backgroundColor: "rgba(15, 23, 42, 0.06)",
                  wordBreak: "break-all",
                  userSelect: "all",
                }}
              >
                {issuedInvite.token}
              </code>
              <button
                type="button"
                onClick={handleCopyInvite}
                className="stButton"
                style={{
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 5,
                  padding: "4px 10px",
                  fontSize: "0.8rem",
                  borderRadius: 4,
                  border: "1px solid var(--border-color, #cbd5e1)",
                  cursor: "pointer",
                  backgroundColor: "transparent",
                }}
              >
                {copiedInvite ? <Check size={13} /> : <Copy size={13} />}
                {copiedInvite ? "Copied" : "Copy Token"}
              </button>
            </div>
          </div>
        )}
      </div>

      <Divider />
      <div ref={resetFormRef}>
        <h3 className="stSubheader">
          <KeyRound size={16} strokeWidth={1.75} style={{ marginRight: 6, verticalAlign: "-3px" }} />
          Set / Reset User Password
        </h3>
        <div style={{ fontSize: "0.82rem", color: "var(--text-muted, #64748b)", marginBottom: 10 }}>
          Set a new password (minimum 12 characters) for any user. Pending accounts are automatically activated and login lockouts are cleared.
        </div>
        {users.length > 0 && (
          <div className="stForm">
            <div className="stFormRow">
              <div>
                <Selectbox
                  label="Select User"
                  options={users.map((u) => u.username)}
                  value={resetTargetUser}
                  onChange={setResetTargetUser}
                  getLabel={(uname) => {
                    const u = users.find((x) => x.username === uname);
                    if (!u) return uname;
                    return `${u.username} — ${u.full_name || u.username} (${u.status || "Active"})`;
                  }}
                />
              </div>
              <div>
                <TextInput
                  label="New Password (min 12 chars)"
                  type={showResetPassword ? "text" : "password"}
                  value={resetPassword}
                  onChange={setResetPassword}
                  placeholder="Enter at least 12 characters"
                  autoComplete="new-password"
                  name="admin_reset_new_password"
                  rightElement={renderPasswordToggle(showResetPassword, () => setShowResetPassword((s) => !s))}
                />
                <div style={{ height: 10 }} />
                <TextInput
                  label="Confirm New Password"
                  type={showResetPassword ? "text" : "password"}
                  value={confirmResetPassword}
                  onChange={setConfirmResetPassword}
                  placeholder="Re-enter the new password"
                  autoComplete="new-password"
                  name="admin_reset_confirm_password"
                />
              </div>
            </div>
            <div style={{ marginTop: 12, maxWidth: 220 }}>
              <Button kind="primary" fullWidth onClick={handleResetPassword} disabled={isResetting}>
                {isResetting ? "Updating..." : "Update Password"}
              </Button>
            </div>
            {resetMsg && (
              <div style={{ marginTop: 10 }}>
                <Alert type={resetMsg.type}>{resetMsg.text}</Alert>
              </div>
            )}
          </div>
        )}
      </div>

      <Divider />
      <h3 className="stSubheader">
        <Trash2 size={16} strokeWidth={1.75} style={{ marginRight: 6, verticalAlign: "-3px" }} />
        Remove User Profile
      </h3>
      {currentAdmin && (
        <div style={{ fontSize: "0.82rem", color: "var(--text-muted, #64748b)", marginBottom: 10 }}>
          Self-deletion protection: Your active account (<strong>{currentAdmin}</strong>) cannot be deleted.
        </div>
      )}
      {removableUsers.length > 0 ? (
        <>
          <Selectbox
            label="Select User to Remove"
            options={removableUsers.map((u) => u.username)}
            value={delUser}
            onChange={(val) => {
              setDelUser(val);
              setConfirmDeleteUser(null);
            }}
            getLabel={(uname) => {
              const u = users.find((x) => x.username === uname);
              return u ? `${u.username} — ${u.full_name || u.username}` : uname;
            }}
          />
          <div style={{ marginTop: 10, display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
            {confirmDeleteUser === delUser ? (
              <>
                <span style={{ fontSize: "12px", color: "#b91c1c", display: "inline-flex", alignItems: "center", gap: 4 }}>
                  <ShieldAlert size={14} /> Permanently delete <strong>{delUser}</strong>?
                </span>
                <Button kind="danger" onClick={() => handleDelete(delUser)} disabled={isDeleting}>
                  {isDeleting ? "Deleting..." : "Yes, Delete Profile"}
                </Button>
                <Button kind="secondary" onClick={() => setConfirmDeleteUser(null)} disabled={isDeleting}>
                  Cancel
                </Button>
              </>
            ) : (
              <div style={{ maxWidth: 220, width: "100%" }}>
                <Button
                  kind="danger"
                  fullWidth
                  onClick={() => setConfirmDeleteUser(delUser)}
                  disabled={!delUser || isSelf(delUser) || isDeleting}
                >
                  Delete Selected Profile
                </Button>
              </div>
            )}
          </div>
        </>
      ) : (
        <div
          style={{
            padding: "12px 14px",
            backgroundColor: "rgba(100, 116, 139, 0.08)",
            borderRadius: 6,
            fontSize: "0.88rem",
            color: "var(--text-muted, #64748b)",
          }}
        >
          No other user profiles are eligible for removal.
        </div>
      )}
      {delMsg && (
        <div style={{ marginTop: 10 }}>
          <Alert type={typeof delMsg === "object" ? delMsg.type : "success"}>
            {typeof delMsg === "object" ? delMsg.text : delMsg}
          </Alert>
        </div>
      )}
    </div>
  );
}
