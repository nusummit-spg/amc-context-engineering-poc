import { isValidElement } from "react";

function cellContent(value) {
  if (isValidElement(value)) return value;
  return String(value ?? "");
}

export default function DataFrame({ columns, rows, showIndex = true, maxHeight = 320, wrapColumns = [] }) {
  const wrapSet = new Set(wrapColumns);
  return (
    <div className="stDataFrameWrap" style={{ maxHeight, maxWidth: "100%", overflowX: "auto" }}>
      <table className="stDataFrame">
        <thead>
          <tr>
            {showIndex && <th className="idx"></th>}
            {columns.map((c) => (
              <th key={c}>{c}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, i) => (
            <tr key={i}>
              {showIndex && <td className="idx">{i}</td>}
              {columns.map((c) => {
                const isWrap = wrapSet.has(c);
                const cellStyle = isWrap
                  ? {
                      whiteSpace: "normal",
                      wordWrap: "break-word",
                      overflowWrap: "anywhere",
                      maxWidth: "240px",
                      textAlign: "left",
                    }
                  : isValidElement(row[c])
                  ? { textAlign: "center" }
                  : undefined;
                return (
                  <td key={c} style={cellStyle}>
                    {cellContent(row[c])}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
