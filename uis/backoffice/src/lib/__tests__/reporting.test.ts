import { apiJson } from "@/lib/apiClient";
import {
  fetchWeeklyPerformance, formatKpi, kpiTable, KPIS, lastClosedWeek, programmeLabel, shiftWeek, weekLabel, type WeeklyPerformanceEntry,
} from "@/lib/reporting";

jest.mock("@/lib/apiClient", () => ({ apiJson: jest.fn() }));

const entry = (office: string, programme_id: string, cost: number, kits: number): WeeklyPerformanceEntry => ({
  office, programme_id, total_material_cost: cost, kits_delivered_count: kits,
  shortage_events_count: 0, cost_variance_events_count: 0, currency: office === "miami" ? "USD" : "EUR",
});

describe("weekly report", () => {
  it("names the KPIs exactly as the BRIEFING", () => {
    expect(KPIS.map((kpi) => kpi.name)).toEqual([
      "Costo de material por oficina/programa", "Kits entregados", "Frecuencia de escasez", "Frecuencia de variación de costo",
    ]);
  });

  it("asks for the latest week by default and for a given one on demand", async () => {
    await fetchWeeklyPerformance(null);
    await fetchWeeklyPerformance("2026-07-13");
    expect((apiJson as jest.Mock).mock.calls.map(([path]) => path)).toEqual([
      "/reporting/weekly-office-program-performance",
      "/reporting/weekly-office-program-performance?week_start=2026-07-13",
    ]);
  });

  it("puts the offices side by side and never adds them together", () => {
    const entries = [entry("valencia", "ventas-b2b", 1240.5, 18), entry("valencia", "liderazgo", 10, 1), entry("miami", "ventas-b2b", 1105, 14)];
    expect(kpiTable(entries, "total_material_cost")).toEqual({
      rows: [
        { programme: "liderazgo", values: [10, null] },
        { programme: "ventas-b2b", values: [1240.5, 1105] },
      ],
      totals: [1250.5, 1105],
    });
  });

  it("shows amounts with their currency and counts without it", () => {
    expect(formatKpi("total_material_cost", 1240.5, "EUR")).toBe("1.240,50 EUR");
    expect(formatKpi("kits_delivered_count", 18, "USD")).toBe("18");
  });

  it("covers Monday to Sunday, also across a year", () => {
    expect(weekLabel("2026-07-13")).toBe("13 de julio de 2026 al 19 de julio de 2026");
    expect(weekLabel("2026-12-28")).toBe("28 de diciembre de 2026 al 3 de enero de 2027");
    expect(shiftWeek("2026-12-28", 1)).toBe("2027-01-04");
    expect(shiftWeek("2026-07-13", -1)).toBe("2026-07-06");
  });

  it("knows the last week that has ended (UTC)", () => {
    expect(lastClosedWeek(new Date("2026-07-20T00:00:00Z"))).toBe("2026-07-13");
    expect(lastClosedWeek(new Date("2026-07-19T23:59:59Z"))).toBe("2026-07-06");
  });

  it("turns a programme id into readable text", () => {
    expect(programmeLabel("ventas-b2b")).toBe("Ventas b2b");
  });
});
