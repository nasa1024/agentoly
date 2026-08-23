"use client";

import { list, money, shortHash, text } from "@/lib/data";
import { useResource } from "@/lib/use-resource";
import { DataTable, PageHeader, Panel, ResourceBoundary, Status } from "@/components/ui";

export function MarketsView() {
  const resource = useResource("markets");
  const rows = list(resource.data);
  return <div className="page"><PageHeader eyebrow="DISCOVERY / PUBLIC DATA" title="Markets" description="Frozen Top-20 candidates produced by deterministic public-market scoring." resource={resource}/><ResourceBoundary resource={resource}><Panel title="Candidate snapshot" meta={`${rows.length} MARKETS`}><DataTable rows={rows} empty="No complete, eligible public-market evidence is available." columns={[{key:"condition_id",label:"Condition",render:(row)=><code title={text(row.condition_id)}>{shortHash(row.condition_id)}</code>},{key:"question",label:"Market"},{key:"midpoint",label:"Midpoint"},{key:"expected_daily_pusd",label:"Expected / day",render:(row)=>money(row.expected_daily_pusd)},{key:"minimum_capital_pusd",label:"Minimum",render:(row)=>money(row.minimum_capital_pusd)},{key:"competition",label:"Competition"},{key:"accepting_orders",label:"State",render:(row)=><Status value={row.accepting_orders && !row.closed ? "OPEN" : "CLOSED"}/>}]} /></Panel></ResourceBoundary></div>;
}

