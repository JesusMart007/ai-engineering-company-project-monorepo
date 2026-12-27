import { apiJson } from "@/lib/apiClient";

export type WeeklyPerformanceEntry = {
  office: string;
  programme_id: string;
  total_material_cost: number;
  kits_delivered_count: number;
  shortage_events_count: number;
  cost_variance_events_count: number;
  currency: string;
};

export type WeeklyPerformance = { week_start: string | null; entries: WeeklyPerformanceEntry[] };

export type KpiField = "total_material_cost" | "kits_delivered_count" | "shortage_events_count" | "cost_variance_events_count";

/** The four KPIs, with the names and the meaning given in the BRIEFING ("KPIs a medir"). */
export const KPIS: { field: KpiField; name: string; description: string }[] = [
  {
    field: "total_material_cost",
    name: "Costo de material por oficina/programa",
    description: "Cuánto gastó cada oficina en material de formación o incorporación. Cada una en su moneda: los importes no se suman entre oficinas.",
  },
  {
    field: "kits_delivered_count",
    name: "Kits entregados",
    description: "Cuántas entregas de kits o certificados se hicieron a clientes, candidatos, consultores o agentes.",
  },
  {
    field: "shortage_events_count",
    name: "Frecuencia de escasez",
    description: "Cuántas veces el material de un programa cayó por debajo del mínimo. Si sube, conviene reimprimir o reordenar.",
  },
  {
    field: "cost_variance_events_count",
    name: "Frecuencia de variación de costo",
    description: "Cuántas veces el costo de un proveedor subió de forma anómala. Si se repite, conviene renegociar o buscar alternativa.",
  },
];

export const OFFICES = [
  { id: "valencia", name: "Valencia", currency: "EUR" },
  { id: "miami", name: "Miami", currency: "USD" },
];

/** KPIs of one week (its Monday, YYYY-MM-DD). Without it, the latest week computed. */
export function fetchWeeklyPerformance(weekStart: string | null): Promise<WeeklyPerformance> {
  const query = weekStart ? `?week_start=${encodeURIComponent(weekStart)}` : "";
  return apiJson<WeeklyPerformance>(`/reporting/weekly-office-program-performance${query}`, {
    fallback: "No se pudo cargar el reporte semanal",
  });
}

const DAY_MS = 24 * 60 * 60 * 1000;

/** Weeks are UTC dates: never read them in the browser's time zone, or Miami would see Sunday. */
const utcDate = (day: string) => new Date(`${day}T00:00:00Z`);
const toDay = (date: Date) => date.toISOString().slice(0, 10);

export function shiftWeek(weekStart: string, weeks: number): string {
  return toDay(new Date(utcDate(weekStart).getTime() + weeks * 7 * DAY_MS));
}

/** Monday of the last week that has already ended. */
export function lastClosedWeek(now: Date = new Date()): string {
  const daysSinceMonday = (now.getUTCDay() + 6) % 7;
  return toDay(new Date(now.getTime() - (daysSinceMonday + 7) * DAY_MS));
}

/** "13 de julio de 2026 al 19 de julio de 2026" */
export function weekLabel(weekStart: string): string {
  const format = new Intl.DateTimeFormat("es-ES", { day: "numeric", month: "long", year: "numeric", timeZone: "UTC" });
  const monday = utcDate(weekStart);
  return `${format.format(monday)} al ${format.format(new Date(monday.getTime() + 6 * DAY_MS))}`;
}

/** "ventas-b2b" -> "Ventas b2b": there is no programme catalogue to take a proper name from. */
export function programmeLabel(programmeId: string): string {
  const words = programmeId.replace(/[-_]+/g, " ").trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export function formatKpi(field: KpiField, value: number, currency: string): string {
  if (field !== "total_material_cost") return new Intl.NumberFormat("es-ES").format(value);
  const amount = new Intl.NumberFormat("es-ES", { minimumFractionDigits: 2, maximumFractionDigits: 2, useGrouping: "always" } as Intl.NumberFormatOptions);
  return `${amount.format(value)} ${currency}`;
}

export type KpiTable = { rows: { programme: string; values: (number | null)[] }[]; totals: number[] };

/** One row per programme and one column per office (same order as OFFICES). null = the office had no activity in it. */
export function kpiTable(entries: WeeklyPerformanceEntry[], field: KpiField): KpiTable {
  const programmes = [...new Set(entries.map((entry) => entry.programme_id))].sort();
  const value = (office: string, programme: string) =>
    entries.find((entry) => entry.office === office && entry.programme_id === programme)?.[field] ?? null;
  return {
    rows: programmes.map((programme) => ({ programme, values: OFFICES.map(({ id }) => value(id, programme)) })),
    // Per office only: adding offices together would mix EUR and USD.
    totals: OFFICES.map(({ id }) => entries.filter((entry) => entry.office === id).reduce((sum, entry) => sum + entry[field], 0)),
  };
}
