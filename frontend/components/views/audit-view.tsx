"use client";

import { dateTime, list, shortHash, text } from "@/lib/data";
import { useResource } from "@/lib/use-resource";
import { DataTable, KeyValue, PageHeader, Panel, ResourceBoundary, Status } from "@/components/ui";

export function AuditView() {
  const audit = useResource("audit"); const settings = useResource("settings/public"); const config = settings.data && typeof settings.data === "object" ? settings.data as Record<string, unknown> : {};
  return <div className="page"><PageHeader eyebrow="GOVERNANCE / IMMUTABLE LOG" title="Audit & Settings" description="Operator mutations, compiler decisions and public non-secret runtime configuration." resource={audit}/><ResourceBoundary resource={audit}><div className="dashboard-grid"><Panel title="Public configuration" meta="SECRETS EXCLUDED" className="span-4"><KeyValue entries={[["Mode", config.mode], ["Environment", config.environment], ["Build", shortHash(config.build_sha)], ["Agent enabled", config.agent_enabled], ["Agent interval", `${text(config.agent_interval_minutes)} minutes`], ["24h job cap", config.agent_max_jobs_24h], ["Proposal TTL", `${text(config.proposal_ttl_seconds)} seconds`], ["Live capability", config.live_capability]]}/></Panel><Panel title="Audit log" meta="LATEST FIRST" className="span-8"><DataTable rows={list(audit.data)} columns={[{key:"result",label:"Result",render:(row)=><Status value={row.result}/>},{key:"action",label:"Action"},{key:"actor",label:"Actor"},{key:"entity_id",label:"Entity",render:(row)=><code>{shortHash(row.entity_id)}</code>},{key:"created_at",label:"Time",render:(row)=>dateTime(row.created_at)}]}/></Panel></div></ResourceBoundary></div>;
}

