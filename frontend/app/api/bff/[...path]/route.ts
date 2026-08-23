import { readFile } from "node:fs/promises";

import type { NextRequest } from "next/server";
import { NextResponse } from "next/server";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

const MUTATION_ALLOWLIST = [
  /^agent\/run$/,
  /^risk\/kill-switch$/,
  /^strategies\/[0-9a-f-]{36}\/lifecycle$/i,
];
const MAX_MUTATION_BYTES = 16 * 1024;
const HOP_BY_HOP = new Set([
  "connection",
  "keep-alive",
  "proxy-authenticate",
  "proxy-authorization",
  "te",
  "trailer",
  "transfer-encoding",
  "upgrade",
]);

type Context = { params: Promise<{ path: string[] }> };

function upstreamBase(): URL {
  const raw = process.env.AGENT_POLY_API_BASE_URL ?? "http://api:8820";
  const url = new URL(raw);
  const allowedHost = url.hostname === "api" || url.hostname === "127.0.0.1" || url.hostname === "localhost";
  if (url.protocol !== "http:" || !allowedHost || url.username || url.password || url.search || url.hash) {
    throw new Error("BFF upstream must be a fixed internal or loopback HTTP origin");
  }
  return url;
}

function sameOrigin(request: NextRequest): boolean {
  const origin = request.headers.get("origin");
  const host = request.headers.get("host");
  if (!origin || !host) return false;
  try {
    return new URL(origin).host === host;
  } catch {
    return false;
  }
}

async function controlToken(): Promise<string> {
  const path = process.env.AGENT_POLY_CONTROL_TOKEN_FILE;
  if (!path) throw new Error("control token file is not configured");
  const value = (await readFile(path, "utf8")).trim();
  if (!value) throw new Error("control token file is empty");
  return value;
}

async function forward(request: NextRequest, context: Context, mutation: boolean): Promise<Response> {
  const { path: segments } = await context.params;
  if (!segments.length || segments.some((segment) => !/^[A-Za-z0-9._-]+$/.test(segment))) {
    return NextResponse.json({ error: "BFF_PATH_INVALID" }, { status: 400 });
  }
  const path = segments.join("/");
  if (mutation && !MUTATION_ALLOWLIST.some((pattern) => pattern.test(path))) {
    return NextResponse.json({ error: "BFF_MUTATION_NOT_ALLOWED" }, { status: 405 });
  }
  if (mutation && !sameOrigin(request)) {
    return NextResponse.json({ error: "BFF_ORIGIN_DENIED" }, { status: 403 });
  }
  const idempotencyKey = request.headers.get("idempotency-key");
  if (mutation && !idempotencyKey) {
    return NextResponse.json({ error: "IDEMPOTENCY_KEY_REQUIRED" }, { status: 400 });
  }

  const base = upstreamBase();
  const upstream = new URL(`/api/v2/${path}`, base);
  if (!mutation) upstream.search = request.nextUrl.search;
  const headers = new Headers({ Accept: "application/json", "X-Agent-Poly-Actor": "operator-bff" });
  const requestId = request.headers.get("x-request-id") ?? crypto.randomUUID();
  headers.set("X-Request-Id", requestId);
  let body: string | undefined;
  if (mutation) {
    const declared = Number(request.headers.get("content-length") ?? "0");
    if (declared > MAX_MUTATION_BYTES) {
      return NextResponse.json({ error: "BFF_BODY_TOO_LARGE" }, { status: 413 });
    }
    body = await request.text();
    if (new TextEncoder().encode(body).byteLength > MAX_MUTATION_BYTES) {
      return NextResponse.json({ error: "BFF_BODY_TOO_LARGE" }, { status: 413 });
    }
    headers.set("Content-Type", "application/json");
    headers.set("Idempotency-Key", idempotencyKey!);
    headers.set("X-Agent-Poly-Control-Token", await controlToken());
    headers.set("Origin", request.headers.get("origin")!);
  }

  try {
    const response = await fetch(upstream, {
      method: mutation ? "POST" : request.method,
      headers,
      body,
      cache: "no-store",
      redirect: "manual",
      signal: AbortSignal.timeout(8_000),
    });
    const responseBody = await response.arrayBuffer();
    const safeHeaders = new Headers({
      "Cache-Control": "no-store",
      "Content-Type": response.headers.get("content-type")?.startsWith("application/json")
        ? "application/json"
        : "application/octet-stream",
      "X-Request-Id": requestId,
    });
    for (const name of HOP_BY_HOP) safeHeaders.delete(name);
    return new Response(responseBody, { status: response.status, headers: safeHeaders });
  } catch (cause) {
    const detail = cause instanceof Error && cause.name === "TimeoutError" ? "UPSTREAM_TIMEOUT" : "UPSTREAM_UNAVAILABLE";
    return NextResponse.json({ error: detail, request_id: requestId }, { status: 503 });
  }
}

export async function GET(request: NextRequest, context: Context) {
  return forward(request, context, false);
}

export async function HEAD(request: NextRequest, context: Context) {
  return forward(request, context, false);
}

export async function POST(request: NextRequest, context: Context) {
  try {
    return await forward(request, context, true);
  } catch {
    return NextResponse.json({ error: "BFF_CONTROL_UNAVAILABLE" }, { status: 503 });
  }
}

