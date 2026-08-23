"use client";

import { list, money, shortHash } from "@/lib/data";
import { useResource } from "@/lib/use-resource";
import { DataTable, PageHeader, Panel, ResourceBoundary, Status } from "@/components/ui";

export function OrdersView() {
  const orders = useResource("orders"); const positions = useResource("positions");
  return <div className="page"><PageHeader eyebrow="EXECUTION / EVIDENCE" title="Orders & Positions" description="UNKNOWN freezes replacement; local state alone never proves an active platform quote." resource={orders}/><ResourceBoundary resource={orders}><div className="dashboard-grid"><Panel title="Managed orders" meta="SHADOW LEDGER" className="span-12"><DataTable rows={list(orders.data)} columns={[{key:"status",label:"Status",render:(row)=><Status value={row.status}/>},{key:"side",label:"Side"},{key:"condition_id",label:"Condition",render:(row)=><code>{shortHash(row.condition_id)}</code>},{key:"price",label:"Price"},{key:"quantity",label:"Quantity"},{key:"reserved_loss_pusd",label:"Reserved",render:(row)=>money(row.reserved_loss_pusd)},{key:"platform_order_id",label:"Platform proof",render:(row)=><code>{shortHash(row.platform_order_id)}</code>},{key:"reason",label:"Reason"}]} /></Panel><Panel title="Position evidence" meta="NO NAKED SELL" className="span-12"><DataTable rows={list(positions.data)} columns={[{key:"condition_id",label:"Condition",render:(row)=><code>{shortHash(row.condition_id)}</code>},{key:"token_id",label:"Token",render:(row)=><code>{shortHash(row.token_id)}</code>},{key:"quantity",label:"Quantity"},{key:"generation",label:"Generation"},{key:"observed_at",label:"Observed"}]} /></Panel></div></ResourceBoundary></div>;
}

