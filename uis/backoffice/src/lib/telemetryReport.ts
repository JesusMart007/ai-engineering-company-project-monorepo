import { apiJson } from "@/lib/apiClient";

export type TelemetryReport = {
  period: { from: string; to: string };
  metrics: {
    events_per_day: { date: string; event_count: number }[];
    error_rate_by_type: { event_type: string; error_count: number; error_rate: number }[];
    api_latency_by_route: { route_template: string; request_count: number; avg_duration_ms: number; max_duration_ms: number }[];
    auth_failure_rate: { date: string; failed: number; attempts: number; failure_rate: number }[];
  };
};

/** Technical report of the stored telemetry (GET /telemetry/report). Without dates: the last 7 days, UTC. */
export function fetchTelemetryReport(): Promise<TelemetryReport> {
  return apiJson<TelemetryReport>("/telemetry/report", { fallback: "No se pudo cargar el reporte técnico" });
}
