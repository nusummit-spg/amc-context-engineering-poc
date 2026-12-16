export default function TextInput({
  value,
  onChange,
  placeholder,
  label,
  labelVisible = true,
  disabled,
  type = "text",
  autoComplete,
  name,
  rightElement = null,
}) {
  return (
    <div className="stTextInput">
      {labelVisible && label && <div className="stSelectbox-label">{label}</div>}
      <div style={{ position: "relative", display: "flex", alignItems: "center" }}>
        <input
          type={type}
          name={name}
          autoComplete={autoComplete}
          value={value ?? ""}
          placeholder={placeholder}
          disabled={disabled}
          onChange={(e) => onChange && onChange(e.target.value)}
          style={rightElement ? { paddingRight: "2.25rem" } : undefined}
        />
        {rightElement && (
          <div style={{ position: "absolute", right: "8px", display: "flex", alignItems: "center" }}>
            {rightElement}
          </div>
        )}
      </div>
    </div>
  );
}
