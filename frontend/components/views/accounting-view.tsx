"use client";

import { money, record, text } from "@/lib/data";
import { useResource } from "@/lib/use-resource";
import { KeyValue, Metric, PageHeader, Panel, ResourceBoundary, Status } from "@/components/ui";

export function AccountingView() {
  const resource = useResource("accounting/summary"); const data = record(resource.data); const snapshot = record(data.snapshot);
  return <div className="page"><PageHeader eyebrow="ACCOUNTING / AUTHORITATIVE" title="Accounting" description="Unknown accounting remains unavailable; SHADOW function is not a profitability claim." resource={resource}/><ResourceBoundary resource={resource}><div className="metric-grid"><Metric label="Cash" value={money(snapshot.cash_pusd)} /><Metric label="Equity" value={money(snapshot.equity_pusd)} /><Metric label="Intraday PnL" value={money(snapshot.intraday_pnl_pusd)} tone={typeof snapshot.intraday_pnl_pusd === "string" && snapshot.intraday_pnl_pusd.startsWith("-") ? "danger" : "default"}/><Metric label="Exposure" value={money(snapshot.total_exposure_pusd)} /></div><Panel title="Accounting evidence" meta="NO INFERENCE"><div className="accounting-state"><Status value={snapshot.pnl_known ? "AUTHORITATIVE" : "UNAVAILABLE"}/><p>{snapshot.pnl_known ? "PnL is backed by the latest complete accounting snapshot." : "No complete accounting boundary is available. Zero is not substituted."}</p></div><KeyValue entries={[["Snapshot ID", snapshot.snapshot_id], ["Evidence hash", snapshot.evidence_hash], ["Captured at", snapshot.captured_at], ["Available", data.available], ["Profitability claim", false]]}/></Panel></ResourceBoundary></div>;
}

