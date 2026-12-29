"use client";

import { LoadError } from "@/components/LoadError";
import { useLoader } from "@/lib/useLoader";
import { fetchTelemetryReport, type TelemetryReport } from "@/lib/telemetryReport";

const EMPTY: TelemetryReport | null = null;

/** One bar per row: width relative to the largest value, with the exact number beside it. */
function Bar({ value, max, label }: { value: number; max: number; label: string }) {
  const width = max > 0 ? Math.max((value / max) * 100, 1) : 0;
  return (
    <div style={{ display: "flex", alignItems: "center", gap: ".5rem" }}>
      <div style={{ background: "#2f5fd0", height: "1rem", width: `${width}%`, minWidth: 2, borderRadius: 3 }} role="img" aria-label={label} />
      <span>{label}</span>
    </div>
  );
}

const pct = (rate: number) => `${(rate * 100).toFixed(1)} %`;

export default function TelemetryPage() {
  const { data: report, loading, error, reload } = useLoader(fetchTelemetryReport, EMPTY);

  return (
    <main className="wide">
      <div className="page-header">
        <div>
          <h1>Telemetría técnica</h1>
          <p className="muted">Salud operativa del sistema: volumen, errores, latencia y fallos de login (UTC).</p>
        </div>
        <button type="button" className="secondary" onClick={reload} disabled={loading}>Actualizar</button>
      </div>

      {loading && !report && <p role="status">Cargando…</p>}
      {error && <LoadError message={error} onRetry={reload} busy={loading} />}

      {report && (
        <>
          <p>
            Periodo: <strong>{report.period.from}</strong> → <strong>{report.period.to}</strong>
          </p>

          <section className="card" aria-labelledby="m-events">
            <h2 id="m-events">Eventos por día</h2>
            {report.metrics.events_per_day.length === 0 ? <p className="muted">Sin datos en el periodo.</p> : (
              report.metrics.events_per_day.map((row) => (
                <div key={row.date} style={{ display: "grid", gridTemplateColumns: "8rem 1fr", gap: ".5rem" }}>
                  <span>{row.date}</span>
                  <Bar value={row.event_count} max={Math.max(...report.metrics.events_per_day.map((r) => r.event_count))} label={String(row.event_count)} />
                </div>
              ))
            )}
          </section>

          <section className="card" aria-labelledby="m-errors">
            <h2 id="m-errors">Tasa de error por tipo</h2>
            <p className="muted">Eventos de error sobre el total de eventos del periodo.</p>
            {report.metrics.error_rate_by_type.length === 0 ? <p className="muted">Sin errores en el periodo.</p> : (
              <table>
                <thead><tr><th>Tipo de evento</th><th>Errores</th><th>Tasa</th></tr></thead>
                <tbody>
                  {report.metrics.error_rate_by_type.map((row) => (
                    <tr key={row.event_type}><td>{row.event_type}</td><td>{row.error_count}</td><td>{pct(row.error_rate)}</td></tr>
                  ))}
                </tbody>
              </table>
            )}
          </section>

          <section className="card" aria-labelledby="m-latency">
            <h2 id="m-latency">Latencia de la API por ruta</h2>
            {report.metrics.api_latency_by_route.length === 0 ? <p className="muted">Sin mediciones en el periodo.</p> : (
              <table>
                <thead><tr><th>Ruta</th><th>Peticiones</th><th>Media (ms)</th><th>Máx. (ms)</th></tr></thead>
                <tbody>
                  {report.metrics.api_latency_by_route.map((row) => (
                    <tr key={row.route_template}>
                      <td>{row.route_template}</td><td>{row.request_count}</td><td>{row.avg_duration_ms}</td><td>{row.max_duration_ms}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </section>

          <section className="card" aria-labelledby="m-auth">
            <h2 id="m-auth">Tasa de fallos de login por día</h2>
            {report.metrics.auth_failure_rate.length === 0 ? <p className="muted">Sin intentos de login en el periodo.</p> : (
              <table>
                <thead><tr><th>Día</th><th>Fallidos</th><th>Intentos</th><th>Tasa de fallo</th></tr></thead>
                <tbody>
                  {report.metrics.auth_failure_rate.map((row) => (
                    <tr key={row.date}><td>{row.date}</td><td>{row.failed}</td><td>{row.attempts}</td><td>{pct(row.failure_rate)}</td></tr>
                  ))}
                </tbody>
              </table>
            )}
          </section>
        </>
      )}
    </main>
  );
}
