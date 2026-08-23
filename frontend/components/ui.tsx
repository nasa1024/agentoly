import { AlertTriangle, CheckCircle2, Clock3, RefreshCw, WifiOff } from "lucide-react";
import type { ReactNode } from "react";

import { dateTime, text } from "@/lib/data";
import type { ResourceState } from "@/lib/use-resource";

export function PageHeader({
  eyebrow,
  title,
  description,
  resource,
}: {
  eyebrow: string;
  title: string;
  description: string;
  resource?: ResourceState;
}) {
  return (
    <div className="page-header">
      <div><span className="eyebrow">{eyebrow}</span><h1>{title}</h1><p>{description}</p></div>
      {resource && (
        <button className="refresh-button" onClick={() => void resource.refresh()} disabled={resource.loading}>
          <RefreshCw size={15} className={resource.loading ? "spin" : ""} />
          {resource.refreshedAt ? `Updated ${resource.refreshedAt.toLocaleTimeString()}` : "Refresh"}
        </button>
      )}
    </div>
  );
}

export function Panel({ title, meta, children, className = "" }: { title: string; meta?: string; children: ReactNode; className?: string }) {
  return <section className={`panel ${className}`}><header><h2>{title}</h2>{meta && <span>{meta}</span>}</header><div className="panel-body">{children}</div></section>;
}

export function Metric({ label, value, tone = "default", hint }: { label: string; value: string; tone?: "default" | "good" | "warn" | "danger"; hint?: string }) {
  return <div className={`metric metric-${tone}`}><span>{label}</span><strong>{value}</strong>{hint && <small>{hint}</small>}</div>;
}

export function Status({ value }: { value: unknown }) {
  const label = text(value, "UNKNOWN").toUpperCase();
  const good = ["OK", "HEALTHY", "RUNNING", "LIVE", "APPLIED", "ACCEPTED", "COMPLETED", "SHADOW"].includes(label);
  const danger = ["UNKNOWN", "ERROR", "DENIED", "REJECTED", "ENGAGED"].includes(label);
  return <span className={`status ${good ? "status-good" : danger ? "status-danger" : "status-neutral"}`}>{good ? <CheckCircle2 size={12} /> : danger ? <AlertTriangle size={12} /> : <Clock3 size={12} />}{label}</span>;
}

export function ResourceBoundary({ resource, children }: { resource: ResourceState; children: ReactNode }) {
  if (resource.loading && resource.data === null) return <div className="empty-state"><RefreshCw className="spin" /><strong>Loading current evidence</strong><span>No cached value is presented as current.</span></div>;
  if (resource.error && resource.data === null) return <div className="empty-state empty-error"><WifiOff /><strong>Data unavailable</strong><span>{resource.error}</span></div>;
  return <>{resource.error && <div className="stale-banner"><AlertTriangle size={15} />Refresh failed; showing last successful snapshot.</div>}{children}</>;
}

export function DataTable({ columns, rows, empty = "No records" }: { columns: { key: string; label: string; render?: (row: Record<string, unknown>) => ReactNode }[]; rows: unknown[]; empty?: string }) {
  if (!rows.length) return <div className="table-empty">{empty}</div>;
  return <div className="table-wrap"><table><thead><tr>{columns.map((column) => <th key={column.key}>{column.label}</th>)}</tr></thead><tbody>{rows.map((value, index) => { const row = value && typeof value === "object" ? value as Record<string, unknown> : {}; return <tr key={text(row.id ?? row.job_id ?? row.condition_id ?? index)}>{columns.map((column) => <td key={column.key}>{column.render ? column.render(row) : text(row[column.key])}</td>)}</tr>; })}</tbody></table></div>;
}

export function KeyValue({ entries }: { entries: [string, unknown][] }) {
  return <dl className="key-value">{entries.map(([key, value]) => <div key={key}><dt>{key}</dt><dd>{key.toLowerCase().endsWith(" at") ? dateTime(value) : text(value)}</dd></div>)}</dl>;
}
