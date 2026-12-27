"use client";

import { useCallback, useState } from "react";
import { LoadError } from "@/components/LoadError";
import {
  fetchWeeklyPerformance, formatKpi, kpiTable, KPIS, lastClosedWeek, OFFICES, programmeLabel, shiftWeek, weekLabel,
  type KpiField, type WeeklyPerformance, type WeeklyPerformanceEntry,
} from "@/lib/reporting";
import { useLoader } from "@/lib/useLoader";

const EMPTY: WeeklyPerformance | null = null;

function KpiSection({ field, name, description, entries }: { field: KpiField; name: string; description: string; entries: WeeklyPerformanceEntry[] }) {
  const { rows, totals } = kpiTable(entries, field);
  return (
    <section className="card" aria-labelledby={field}>
      <h2 id={field}>{name}</h2>
      <p className="muted">{description}</p>
      <table>
        <thead>
          <tr>
            <th scope="col">Programa</th>
            {OFFICES.map((office) => <th key={office.id} scope="col" className="num">{office.name}</th>)}
          </tr>
        </thead>
        <tbody>
          {rows.map(({ programme, values }) => (
            <tr key={programme}>
              <th scope="row" style={{ fontWeight: "normal" }}>{programmeLabel(programme)}</th>
              {values.map((value, index) => (
                <td key={OFFICES[index].id} className="num">
                  {value === null ? <span className="muted">Sin actividad</span> : formatKpi(field, value, OFFICES[index].currency)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
        <tfoot>
          <tr>
            <th scope="row">Total de la oficina</th>
            {totals.map((total, index) => (
              <td key={OFFICES[index].id} className="num"><strong>{formatKpi(field, total, OFFICES[index].currency)}</strong></td>
            ))}
          </tr>
        </tfoot>
      </table>
    </section>
  );
}

export default function ReportingPage() {
  // null = the latest week with data, which only the API knows.
  const [week, setWeek] = useState<string | null>(null);
  const load = useCallback(() => fetchWeeklyPerformance(week), [week]);
  const { data: report, loading, error, reload } = useLoader(load, EMPTY);
  const shownWeek = week ?? report?.week_start ?? null;

  return (
    <main className="wide">
      <h1>Reporte Semanal de Desempeño por Oficina y Programa</h1>
      <p className="muted">Inversión y entrega de material de formación en Valencia y Miami, por semanas completas de lunes a domingo.</p>

      {shownWeek && (
        <div className="page-header">
          <p className="big" style={{ fontSize: "1.3rem" }}>Semana del {weekLabel(shownWeek)}</p>
          <div style={{ display: "flex", flexWrap: "wrap", gap: ".5rem" }}>
            <button type="button" className="secondary" disabled={loading} onClick={() => setWeek(shiftWeek(shownWeek, -1))}>Semana anterior</button>
            <button type="button" className="secondary" disabled={loading || shownWeek >= lastClosedWeek()} onClick={() => setWeek(shiftWeek(shownWeek, 1))}>
              Semana siguiente
            </button>
          </div>
        </div>
      )}

      {loading && <p role="status">Cargando…</p>}
      {error && <LoadError message={error} onRetry={reload} busy={loading} />}

      {!loading && report && report.entries.length === 0 && (
        <p className="card" role="status">
          {shownWeek
            ? "No hay datos de material para esta semana."
            : "Todavía no hay datos. El reporte aparecerá cuando se procese la primera semana con movimientos de material."}
        </p>
      )}

      {!loading && report && report.entries.length > 0 && KPIS.map((kpi) => <KpiSection key={kpi.field} {...kpi} entries={report.entries} />)}
    </main>
  );
}
