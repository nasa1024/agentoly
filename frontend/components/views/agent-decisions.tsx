"use client";

import { Bot, Play, ShieldCheck } from "lucide-react";
import { useState } from "react";

import { dateTime, list, shortHash, text } from "@/lib/data";
import { mutate, useResource } from "@/lib/use-resource";
import { DataTable, KeyValue, PageHeader, Panel, ResourceBoundary, Status } from "@/components/ui";

export function AgentDecisions() {
  const jobs = useResource("agent/jobs");
  const proposals = useResource("agent/proposals");
  const intents = useResource("agent/rotation-intents");
  const policy = useResource("agent/policy");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const policyData = policy.data && typeof policy.data === "object" ? policy.data as Record<string, unknown> : {};

  async function queue() {
    if (!window.confirm("Queue one bounded Agent job? This consumes the same 24-hour budget.")) return;
    setBusy(true); setMessage(null);
    try { await mutate("agent/run", { confirmation: "QUEUE AGENT JOB" }); setMessage("Agent job queued."); await jobs.refresh(); }
    catch (cause) { setMessage(cause instanceof Error ? cause.message : "Queue failed"); }
    finally { setBusy(false); }
  }

  return <div className="page"><PageHeader eyebrow="AGENT / DURABLE JOBS" title="Agent Decisions" description="Low-frequency portfolio selection, separated from authorization and execution." resource={proposals} />
    <div className="action-bar"><div><Bot size={18} /><span>At most 2 model calls per job · 12 jobs / rolling 24h · no fallback</span></div><button className="primary-button" onClick={() => void queue()} disabled={busy}><Play size={15} />{busy ? "Queueing…" : "Run bounded Agent"}</button></div>{message && <div className="notice">{message}</div>}
    <ResourceBoundary resource={proposals}><div className="dashboard-grid"><Panel title="Signed rotation policy" meta="AUTHORIZATION ENVELOPE" className="span-5"><div className="policy-seal"><ShieldCheck /><div><strong>{text(policyData.policy_id, "Unavailable")}</strong><Status value={policyData.active ? "ACTIVE" : "INACTIVE"} /></div></div><KeyValue entries={[["Policy hash", shortHash(policyData.policy_sha256)], ["Valid from", policyData.valid_from], ["Valid until", policyData.valid_until], ["Signature valid", policyData.signature_valid]]} /></Panel><Panel title="Recent proposals" meta="MODEL OUTPUT" className="span-7"><DataTable rows={list(proposals.data)} columns={[{key:"decision",label:"Decision",render:(row)=><Status value={row.decision}/>},{key:"target_condition_ids",label:"Targets",render:(row)=>String(list(row.target_condition_ids).length)},{key:"snapshot_sha256",label:"Snapshot",render:(row)=><code>{shortHash(row.snapshot_sha256)}</code>},{key:"validation_status",label:"Validation",render:(row)=><Status value={row.validation_status}/>},{key:"generated_at",label:"Generated",render:(row)=>dateTime(row.generated_at)}]} /></Panel><Panel title="Job ledger" meta="POSTGRES LEASED" className="span-6"><DataTable rows={list(jobs.data)} columns={[{key:"status",label:"Status",render:(row)=><Status value={row.status}/>},{key:"snapshot_sha256",label:"Snapshot",render:(row)=><code>{shortHash(row.snapshot_sha256)}</code>},{key:"attempt_count",label:"Calls"},{key:"hold_reason",label:"Hold reason"}]} /></Panel><Panel title="Rotation intents" meta="BACKEND COMPILED" className="span-6"><DataTable rows={list(intents.data)} columns={[{key:"status",label:"Status",render:(row)=><Status value={row.status}/>},{key:"additions",label:"Add",render:(row)=>String(list(row.additions).length)},{key:"removals",label:"Remove",render:(row)=>String(list(row.removals).length)},{key:"close_only",label:"Close only",render:(row)=>String(list(row.close_only).length)}]} /></Panel></div></ResourceBoundary>
  </div>;
}

