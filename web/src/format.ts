export function humanizeAge(minutes: number): string {
  if (!Number.isFinite(minutes) || minutes < 1) return "just now";
  if (minutes < 60) return `${Math.floor(minutes)} min ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} h ago`;
  const days = Math.floor(hours / 24);
  return days === 1 ? "1 day ago" : `${days} days ago`;
}

export function savedAge(iso?: string | null): string | null {
  if (!iso) return null;
  const time = Date.parse(iso);
  if (Number.isNaN(time)) return null;
  const minutes = Math.max(0, (Date.now() - time) / 60000);
  return `saved ${humanizeAge(minutes)}`;
}

export function formatTemperature(value?: number): string {
  if (typeof value !== "number" || Number.isNaN(value)) return "";
  return String(Number(value.toFixed(3)));
}

export function newTurnID(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}
