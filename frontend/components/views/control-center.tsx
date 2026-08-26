"use client";

import { Activity, Bot, ShieldAlert, TimerReset } from "lucide-react";

import { list, money, record, shortHash, text } from "@/lib/data";
import { useResource } from "@/lib/use-resource";
import { KeyValue, Metric, PageHeader, Panel, ResourceBoundary, Status } from "@/components/ui";

export function ControlCenter() {
  const resource = useResource("overview", 5_000);
  const root = record(resource.data);
  const runtime = record(root.runtime);
  const kill = record(root.kill_switch);
  const proposal = record(root.latest_proposal);
  const intent = record(root.latest_rotation_intent);
  const accounting = record(root.accounting);
  const snapshot = record(accounting.snapshot);

  return <div className="page"><PageHeader eyebrow="OPERATIONS / LIVE STATE" title="Control Center" description="One evidence-backed view of runtime, risk and bounded Agent activity." resource={resource} /><ResourceBoundary resource={resource}>
    <div className="metric-grid">
      <Metric label="Runtime mode" value={text(runtime.mode, "Unavailable")} tone="good" hint="No LIVE adapter installed" />
      <Metric label="Account state" value={text(runtime.account_state, "Unavailable")} tone={runtime.account_state === "HEALTHY" ? "good" : "danger"} hint="Authoritative reconciliation gate" />
      <Metric label="Active strategies" value={text(root.active_strategy_count, "0")} hint="Agent cap: 3 markets" />
      <Metric label="Equity" value={money(snapshot.equity_pusd)} hint={snapshot.captured_at ? "Latest accounting snapshot" : "No authoritative snapshot"} />
    </div>
    <div className="dashboard-grid">
      <Panel title="Runtime heartbeat" meta="SOLE WRITER" className="span-7"><div className="status-hero"><div className="hero-icon"><Activity /></div><div><span>Writer fence</span><strong>{text(runtime.writer_fence, "Unavailable")}</strong></div><Status value={runtime.last_error ? "ERROR" : runtime.mode} /></div><KeyValue entries={[["Heartbeat at", runtime.heartbeat_at], ["Position generation", runtime.positions_generation], ["Open-order generation", runtime.open_orders_generation], ["Cash generation", runtime.cash_generation], ["Last error", runtime.last_error]]} /></Panel>
      <Panel title="Risk envelope" meta="FAIL CLOSED" className="span-5"><div className={`risk-callout ${kill.engaged ? "risk-danger" : "risk-safe"}`}><ShieldAlert /><div><span>Kill Switch</span><strong>{kill.engaged ? "ENGAGED" : "CLEAR"}</strong><small>Revision {text(kill.revision, "0")}</small></div></div><KeyValue entries={[["Reason", kill.reason], ["Actor", kill.actor], ["Changed at", kill.updated_at]]} /></Panel>
      <Panel title="Latest Agent decision" meta="UNTRUSTED PROPOSAL" className="span-7"><div className="decision-line"><div className="hero-icon purple"><Bot /></div><div><span>Mode</span><strong>{text(proposal.mode, "No proposal")}</strong><small>{text(proposal.portfolio_rationale, "Agent has not produced a proposal.")}</small></div><Status value={proposal.validation_status} /></div><div className="chip-row">{list(proposal.target_condition_ids).map((value) => <span className="data-chip" key={text(value)}>{shortHash(value)}</span>)}</div><KeyValue entries={[["Relative weights", list(proposal.relative_weights).join(" / ")], ["Snapshot", shortHash(proposal.snapshot_sha256)], ["Model contract", shortHash(proposal.model_contract_sha256)], ["Expires at", proposal.expires_at]]} /></Panel>
      <Panel title="Rotation intent" meta="DETERMINISTIC" className="span-5"><div className="decision-line"><div className="hero-icon amber"><TimerReset /></div><div><span>Compiler result</span><strong>{text(intent.status, "No intent")}</strong><small>Selection alone never authorizes execution.</small></div><Status value={intent.status} /></div><KeyValue entries={[["Additions", list(intent.additions).length], ["Removals", list(intent.removals).length], ["Close only", list(intent.close_only).length], ["Created at", intent.created_at]]} /></Panel>
    </div>
  </ResourceBoundary></div>;
}
