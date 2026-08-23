"use client";

import {
  Activity,
  Bot,
  BookOpenCheck,
  ChartNoAxesCombined,
  CircleDollarSign,
  ClipboardList,
  Gauge,
  Menu,
  Orbit,
  ShieldCheck,
  WalletCards,
  X,
} from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import type { ReactNode } from "react";
import { useState } from "react";

const nav = [
  { href: "/", label: "Control Center", icon: Gauge },
  { href: "/agent", label: "Agent Decisions", icon: Bot },
  { href: "/markets", label: "Markets", icon: Orbit },
  { href: "/portfolio", label: "Portfolio", icon: WalletCards },
  { href: "/orders", label: "Orders & Positions", icon: ClipboardList },
  { href: "/risk", label: "Risk & Policy", icon: ShieldCheck },
  { href: "/accounting", label: "Accounting", icon: CircleDollarSign },
  { href: "/audit", label: "Audit & Settings", icon: BookOpenCheck },
];

export function AppShell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const [open, setOpen] = useState(false);

  return (
    <div className="app-frame">
      <header className="mobile-header">
        <button className="icon-button" onClick={() => setOpen((value) => !value)} aria-label="Menu">
          {open ? <X size={20} /> : <Menu size={20} />}
        </button>
        <Brand compact />
        <div className="shadow-chip"><span />SHADOW</div>
      </header>
      <aside className={`sidebar ${open ? "sidebar-open" : ""}`}>
        <Brand />
        <div className="environment-card">
          <div className="environment-icon"><Activity size={17} /></div>
          <div><span>Runtime envelope</span><strong>SHADOW ONLY</strong></div>
          <i />
        </div>
        <nav>
          <p className="nav-label">OPERATIONS</p>
          {nav.map((item) => {
            const Icon = item.icon;
            const active = item.href === "/" ? pathname === "/" : pathname.startsWith(item.href);
            return (
              <Link
                key={item.href}
                href={item.href}
                className={active ? "nav-item nav-active" : "nav-item"}
                onClick={() => setOpen(false)}
              >
                <Icon size={17} />
                <span>{item.label}</span>
              </Link>
            );
          })}
        </nav>
        <div className="sidebar-foot">
          <ChartNoAxesCombined size={17} />
          <div><span>Execution capability</span><strong>SIMULATED</strong></div>
        </div>
      </aside>
      {open && <button className="scrim" aria-label="Close menu" onClick={() => setOpen(false)} />}
      <main className="main-content">{children}</main>
    </div>
  );
}

function Brand({ compact = false }: { compact?: boolean }) {
  return (
    <div className={compact ? "brand brand-compact" : "brand"}>
      <div className="brand-mark"><Orbit size={21} /></div>
      <div><strong>Agent<span>Poly</span></strong>{!compact && <small>DETERMINISTIC CONTROL</small>}</div>
    </div>
  );
}

