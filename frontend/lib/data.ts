export type JsonRecord = Record<string, unknown>;

export function record(value: unknown): JsonRecord {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as JsonRecord)
    : {};
}

export function list(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

export function text(value: unknown, fallback = "—"): string {
  if (value === null || value === undefined || value === "") return fallback;
  if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") {
    return String(value);
  }
  return fallback;
}

export function shortHash(value: unknown): string {
  const input = text(value, "unavailable");
  return input.length > 18 ? `${input.slice(0, 10)}…${input.slice(-6)}` : input;
}

export function dateTime(value: unknown): string {
  if (typeof value !== "string") return "Unavailable";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? "Unavailable" : parsed.toLocaleString();
}

export function money(value: unknown): string {
  if (typeof value !== "string") return "Unavailable";
  return `${value} pUSD`;
}

