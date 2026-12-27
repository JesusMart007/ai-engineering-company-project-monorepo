# Diseño del pipeline de desempeño de negocio — Nexova

> **Hito:** Diseño de un Pipeline de Desempeño de Negocio (Parte 1 de 3). Documento de diseño: **no incluye código de orquestación** ni modifica código existente.
> **Pipeline:** `weekly-office-program-performance` · **Destino:** `reporting.weekly_office_program_performance` · **Orquestador:** Prefect.
> **Fuentes de verdad usadas:** `nexova-pipeline-BRIEFING.md` (entregable, KPIs, agregación, tabla de destino), [`docs/telemetry/telemetry-plan.md`](../../docs/telemetry/telemetry-plan.md) y [`event-schemas.json`](../../docs/telemetry/event-schemas.json) (que citan el BRIEFING de telemetría y sus 5 métricas obligatorias), `services/api/telemetry_models.py`, `telemetry_service.py`, `telemetry_allowlists.json`, `services/telemetry/analysis.py` y `report.py`.

---

## 1. Estado Actual (Current State)

**Qué se captura hoy.** El plan de telemetría define 30 eventos (5 obligatorios del BRIEFING + 25 identificados). Todos comparten el *envelope* `eventId · timestamp · sessionId · userId · event_type · schemaVersion · requestId · source · properties` y entran por `POST /telemetry/events` (`services/api/routes/telemetry.py`), que valida cada evento por separado, aplica el allowlist de propiedades y hace un *bulk insert*.

**Dónde se guarda.** Tabla `telemetry_events` en Supabase Postgres (`TelemetryEventRow`, `services/api/telemetry_models.py`), append-only, 8 columnas:

| Columna | Origen en el envelope | Nota |
|---|---|---|
| `id` (bigint, autoincremental) | — | Orden de llegada a la base. Se usará como *watermark* (ver §12). |
| `event_id` (**unique**) | `eventId` | Clave de idempotencia de la ingesta. |
| `timestamp` (timestamptz) | `timestamp` | Instante del **hecho**, no de la recepción. |
| `event_type` | `event_type` | Indexado. |
| `service` | `source` | `frontend` / `backend`. |
| `user_id`, `session_id` | `userId`, `sessionId` | — |
| `tags` (JSONB, índice GIN) | `properties` filtradas por allowlist | Aquí viven `office`, `programme_id`, `quantity`, `currency`, `unit_cost`, `total_cost`… |

`requestId` y `schemaVersion` **no se almacenan** (docstring de `telemetry_models.py`). Tampoco existe una columna `received_at`. Ambos hechos condicionan §12.

**Qué responde ya el reporte técnico.** `GET /telemetry/report` (`services/telemetry/report.py` → `analysis.py`) devuelve, para ingeniería y con ventana por defecto de 7 días UTC: `events_per_day`, `error_rate_by_type` (sobre `api_request_failed`, `api_error_unhandled`, `frontend_error_captured`, `email_delivery_failed`), `api_latency_by_route` (sobre `api_latency_recorded`) y `auth_failure_rate` (`login_failed` / `login_succeeded`). Es decir: **volumen, tasa de errores, latencia y fallos de login**. El propio docstring de `analysis.py` deja las preguntas de negocio «para el hito de data pipelines».

**Prerrequisitos de datos que hoy no se cumplen** (hallazgos del repo, relevantes para este diseño):

| Hallazgo | Evidencia | Efecto en el pipeline |
|---|---|---|
| Los eventos de inventario se emiten desde el frontend con `programme_id: null` y **sin** `unit_cost` / `total_cost` | `uis/backoffice/src/lib/inventoryTelemetry.ts` (líneas 6-7, 112, 127) | Sin esto el KPI de costo sale en 0 y no hay agregación por programa. |
| `Asset` no tiene `programme_id`; `AssetEntry` no guarda costo; no hay `min_stock` en el backend | `services/api/inventory_models.py`; telemetry-plan §0.1 | El emisor debe poblar esos campos (cambio en el origen, **no** en el pipeline). |
| El allowlist de `inbound_order_created` **ya admite** `unit_cost` y `total_cost` | `telemetry_allowlists.json` | **No hace falta tocar el esquema de telemetría**: la «extensión aditiva» que pide el BRIEFING ya está declarada; falta que el emisor la rellene. |

El pipeline se diseña para el estado objetivo, y su validación (§4, fase `validate`) **rechaza y cuenta** los eventos sin `programme_id` en lugar de esconderlos en un cajón «sin programa».

## 2. Brecha de negocio

Laura (CEO) y Elena (Gerente de L&D) quieren abrir cada lunes un reporte que compare Valencia y Miami en **inversión y entrega de material de formación**. El reporte técnico no puede responderlo porque:

1. **Mide la salud del sistema, no el negocio.** Cuenta eventos, errores y milisegundos; ninguno de sus cuatro bloques toca `inbound_order_created`, `outbound_order_created`, `stock_threshold_triggered` ni `kit_cost_variance_detected`.
2. **Su grano es `día × tipo de evento`.** El negocio necesita `semana × oficina × programa`, con sumas de `total_cost` y conteos por dimensión extraída de `tags`.
3. **Es una consulta efímera** (caché en memoria de 60 s, ventana móvil de 7 días): no deja historia, no es auditable y dos lecturas en momentos distintos dan números distintos.
4. **Mezclaría monedas.** Un `sum` plano de importes sumaría EUR (Valencia) con USD (Miami); el BRIEFING lo prohíbe.
5. **No debe contaminarse con negocio**: `analysis.py` y `GET /telemetry/report` quedan fuera de alcance, así que la lógica nueva necesita su propio módulo, su propio esquema (`reporting`) y su propia orquestación.

## 3. Propósito

> Producir cada lunes por la mañana el **Reporte Semanal de Desempeño por Oficina y Programa** para Laura (CEO) y Elena (Gerente de L&D), con los KPIs *Costo de material por oficina/programa*, *Kits entregados*, *Frecuencia de escasez* y *Frecuencia de variación de costo*, calculados a partir de las métricas obligatorias de telemetría `inbound_order_created`, `outbound_order_created`, `stock_threshold_triggered` y `kit_cost_variance_detected`.

Todo lo que sigue es detalle de implementación al servicio de esa frase.

## 4. Formato de extracción

**Tabla origen:** `telemetry_events` (solo lectura, rol de base de datos con `SELECT` únicamente). No se necesita ninguna tabla de dominio para calcular los KPIs; `assetexit` / `assetentry` se usan solo para una **reconciliación** opcional de la fase `validate` (§12, «Crecimiento vs. pérdida»).

| `event_type` | KPI que alimenta | Campos que se extraen de `tags` |
|---|---|---|
| `inbound_order_created` | Costo de material | `office`, `programme_id`, `currency`, `total_cost` (y `unit_cost`, `quantity` como respaldo) |
| `outbound_order_created` | Kits entregados | `office`, `programme_id`, `currency`, `quantity` (el conteo es de órdenes, como pide el BRIEFING; `quantity` se extrae por si la Parte 3 pide unidades) |
| `stock_threshold_triggered` | Frecuencia de escasez | `office`, `programme_id`, `currency`, `level` |
| `kit_cost_variance_detected` | Frecuencia de variación de costo | `office`, `programme_id`, `currency`, `direction`, `variance_pct` |

Más las columnas fijas `id`, `event_id`, `timestamp`, `event_type`.

**Consulta de extracción** (sin Pandas en la selección: el filtro de ventana y de tipos va en SQL, como en `analysis._load`):

```sql
select id, event_id, timestamp, event_type,
       tags->>'office'                 as office,
       tags->>'programme_id'           as programme_id,
       tags->>'currency'               as currency,
       (tags->>'quantity')::int        as quantity,
       (tags->>'unit_cost')::numeric   as unit_cost,
       (tags->>'total_cost')::numeric  as total_cost
from telemetry_events
where event_type in ('inbound_order_created','outbound_order_created',
                     'stock_threshold_triggered','kit_cost_variance_detected')
  and timestamp >= :window_start and timestamp < :window_end   -- [start, end) UTC
  and id <= :snapshot_max_id;                                  -- corte fijo de la corrida
```

**Forma del payload** (ejemplo ilustrativo del **estado objetivo**, envelope + `properties`; hoy los emisores aún no envían `programme_id` ni costos, ver §1):

```json
{
  "eventId": "0d6b6a3e-3c1f-4d8e-9a52-6f1e2b7c9d10",
  "timestamp": "2026-07-14T10:15:30.123Z",
  "sessionId": "3f2b8c1a-9d4e-4b7a-8c11-2d5e6f708192",
  "userId": "usr_01HZX4",
  "event_type": "inbound_order_created",
  "schemaVersion": "1.0.0",
  "requestId": "b1e2c3d4-5f60-4a71-8b92-0c1d2e3f4a5b",
  "source": "backend",
  "properties": {
    "order_id": 412, "product_id": 12, "product_sku": "KIT-VB2B-01",
    "product_category": "training_kit", "programme_id": "b2b-sales",
    "office": "valencia", "quantity": 50, "currency": "EUR",
    "supplier_normalized": "imprenta norte", "unit_cost": 24.81, "total_cost": 1240.50,
    "stock_after": 68
  }
}
```

Los otros tres tipos comparten `office`, `programme_id`, `product_id`, `currency` y añaden: `order_id`/`exit_type`/`stock_after` (`outbound_order_created`), `level`/`stock_before`/`stock_after`/`min_stock` (`stock_threshold_triggered`), `unit_cost`/`baseline_unit_cost`/`variance_pct`/`direction` (`kit_cost_variance_detected`).

**Cadencia y ventana.**

| Aspecto | Decisión |
|---|---|
| Cadencia | Semanal. Corrida programada **lunes 05:00 UTC** (06:00-07:00 en Valencia; medianoche en Miami): el reporte está fresco la mañana del lunes. |
| Ventana | La **semana ISO cerrada**: `window_start` = lunes 00:00 UTC, `window_end` = lunes siguiente 00:00 UTC, `[start, end)`. `week_start = window_start::date`. La semana se asigna por `timestamp` (hora del hecho), nunca por hora de llegada. |
| Releer hacia atrás | Cada corrida recalcula también las `lookback_weeks` anteriores (por defecto 2) para absorber eventos tardíos; es seguro porque la carga es un upsert determinista (§6, §8). |
| Corte | Al empezar, la corrida fija `snapshot_max_id = max(telemetry_events.id)`; todas las lecturas usan `id <= snapshot_max_id`, así un reintento ve exactamente el mismo universo. |
| Lectura | Solo lectura. El pipeline jamás escribe en `telemetry_events`. |

## 5. Flujo de datos

```mermaid
flowchart LR
    subgraph SRC["Origen (solo lectura)"]
        TE[("telemetry_events<br/>id · event_id · timestamp · event_type · tags")]
    end
    subgraph EXT["1. Extracción"]
        E1["extract_telemetry_events<br/>4 event_type · ventana [lunes, lunes) · id &lt;= snapshot_max_id"]
    end
    subgraph VAL["2. Validación"]
        V1["validate_telemetry_events<br/>office ∈ valencia/miami · programme_id no nulo<br/>currency coherente con office · importes numéricos"]
        R1["rechazados → conteo por motivo<br/>en pipeline_runs"]
    end
    subgraph TRF["3. Transformación (data/process/)"]
        T1["transform_weekly_performance<br/>dedupe event_id · week_start · groupby office, programme_id, week_start<br/>sum total_cost · count por event_type"]
    end
    subgraph LOAD["4. Carga"]
        L1["load_weekly_performance<br/>INSERT … ON CONFLICT (office, programme_id, week_start) DO UPDATE"]
    end
    subgraph DST["Destino (esquema reporting)"]
        D1[("reporting.weekly_office_program_performance")]
        D2[("reporting.pipeline_runs")]
    end
    subgraph APP["Exposición (services/reporting/)"]
        A1["GET /reporting/weekly-office-program-performance"]
        A2["GET /reporting/pipeline-runs/latest"]
        A3["POST /reporting/pipeline-runs"]
    end

    TE --> E1 --> V1 --> T1 --> L1 --> D1
    V1 --> R1 --> D2
    E1 -. checkpoint .-> D2
    L1 -. checkpoint .-> D2
    D1 --> A1
    D2 --> A2
    A3 -. dispara flow .-> E1
```

**Dónde va cada cosa** (regla del monorepo: ninguna lógica de ETL en `services/`):

| Ruta | Contenido |
|---|---|
| `data/process/weekly_office_program_performance.py` | Transformaciones **puras y reutilizables**: `normalize_events`, `dedupe_by_event_id`, `assign_week_start`, `aggregate_weekly`, constante `OFFICE_CURRENCY = {"valencia": "EUR", "miami": "USD"}`. Sin I/O: se prueban con DataFrames de ejemplo. |
| `data/pipelines/pipeline.py` | Punto de entrada (CLI) y flow principal, que coordina los subflows. |
| `data/pipelines/weekly_office_program_performance/` | `subflows.py` (un subflow por etapa), `tasks.py` (tasks de Prefect), `store.py` (lectura de `telemetry_events`, upsert, `pipeline_runs`), `serving.py` (funciones que importan los endpoints), `sql/` (DDL, extracción y upsert). |
| `data/process/` (artefactos) | Opcional: Parquet intermedio por corrida (`…/{run_id}/validated.parquet`) para auditoría y reanudación; ignorado por git. |
| `services/reporting/` | Solo `router.py` y `schemas.py` (FastAPI). **Importa de `data/pipelines/`; `data/pipelines/` no importa de `services/`.** Mismo patrón que `services/telemetry` en `main.py`. |

## 6. Actualizaciones de registros existentes

**Mecanismo: upsert por clave compuesta natural**, apoyado en el `unique (office, programme_id, week_start)` que fija el BRIEFING. Más una **tabla de control** (`reporting.pipeline_runs`, §9) y el campo `computed_at` como *timestamp* de última modificación.

Reglas clave:

1. **Recálculo completo de la semana, nunca incremental.** Cada fila se calcula a partir de *todos* los eventos de esa semana; el upsert **reemplaza** los contadores (`set total_material_cost = excluded.total_material_cost`), no los suma (`+=`). Por eso releer la misma semana cien veces da el mismo resultado.
2. **`computed_at = now()`** en cada actualización: dice cuándo se recalculó la fila por última vez.
3. **Los eventos son hechos inmutables** (nada en la API actualiza ni borra `telemetry_events`), de modo que una combinación `office × programme_id × week_start` ya publicada no desaparece al recalcular; solo puede cambiar de valor (llegada tardía).
4. **Moneda:** `currency` se deriva de `office` y forma parte de la fila; EUR y USD nunca se suman entre sí porque `office` está en la clave.

**DDL de destino** (exactamente el del BRIEFING; el esquema `reporting` es dedicado, nunca se escribe en `telemetry_events`):

```sql
create schema if not exists reporting;

create table reporting.weekly_office_program_performance (
  id uuid primary key default gen_random_uuid(),
  office text not null,
  programme_id text not null,
  week_start date not null,
  total_material_cost numeric not null default 0,
  kits_delivered_count integer not null default 0,
  shortage_events_count integer not null default 0,
  cost_variance_events_count integer not null default 0,
  currency text not null,
  computed_at timestamptz not null default now(),
  unique (office, programme_id, week_start)
);
```

**Upsert:**

```sql
insert into reporting.weekly_office_program_performance
  (office, programme_id, week_start, total_material_cost, kits_delivered_count,
   shortage_events_count, cost_variance_events_count, currency)
values (:office, :programme_id, :week_start, :total_material_cost, :kits_delivered_count,
        :shortage_events_count, :cost_variance_events_count, :currency)
on conflict (office, programme_id, week_start) do update set
  total_material_cost        = excluded.total_material_cost,
  kits_delivered_count       = excluded.kits_delivered_count,
  shortage_events_count      = excluded.shortage_events_count,
  cost_variance_events_count = excluded.cost_variance_events_count,
  currency                   = excluded.currency,
  computed_at                = now();
```

## 7. Tablas y endpoints nuevos

**Tablas** (esquema `reporting`):

| Tabla | Para qué |
|---|---|
| `reporting.weekly_office_program_performance` | Resultado: una fila por `office × programme_id × semana ISO` (DDL en §6). |
| `reporting.pipeline_runs` | Log de ejecución y tabla de control: checkpoints, bloqueo de concurrencia y trazabilidad (§9). |

**Endpoints** (módulo nuevo `services/reporting/`, separado de `services/telemetry/`): `GET /reporting/weekly-office-program-performance`, `GET /reporting/pipeline-runs/latest` y `POST /reporting/pipeline-runs`. El detalle de request/response y la función de `data/pipelines/` que importa cada uno está en §11. Los nombres de ruta son los del BRIEFING.

## 8. Estrategia de idempotencia

Principio: **el estado final depende solo de los datos de origen y de la ventana, no de cuántas veces ni cómo se ejecutó el pipeline.** Tres garantías: (a) extracción determinista (ventana + `snapshot_max_id`), (b) transformación pura, (c) carga por upsert con reemplazo por la clave `(office, programme_id, week_start)`.

**Escenario explícito: fallo a mitad de la carga.** Un *backfill* de dos años (`weekly_office_program_performance_backfill`, `trigger_type = backfill`) debe producir **1.412** filas (2 oficinas × programas × ~104 semanas). La carga va en lotes de 200 filas, **un lote por transacción**.

| Paso | Qué ocurre |
|---|---|
| Corrida 1 (`run_id = A`) | Extrae y transforma las 1.412 filas. `load_weekly_performance` confirma 4 lotes completos (800 filas) y empieza el quinto; la conexión a Supabase se cae y ese lote se revierte entero: quedan **800** filas visibles. `status = failed`, `records_loaded = 800`, `last_completed_phase = transformed`, `error_message = "connection reset"`. La tabla de destino queda con 800 filas correctas y 612 ausentes. |
| Corrida 2 (`run_id = B`, mismo `window_start/end`) | Se lanza (reintento de Prefect o manual). `snapshot_max_id` nuevo, pero los eventos del rango anterior no cambiaron. Lee `last_completed_phase` de la corrida A: `transformed`, así que **salta extracción y transformación** si el Parquet intermedio existe; si no existe, reextrae (seguro: solo lectura) y recalcula. |
| Carga de B | Hace upsert de **las 1.412 filas**, no solo de las 612 que faltan (no necesita saber cuáles faltaban). Las 800 existentes entran por `ON CONFLICT … DO UPDATE` con los mismos valores: no se duplican ni se suman. Las 612 ausentes se insertan. |
| Resultado | `select count(*)` = 1.412; la suma de `total_material_cost` por `currency` es la de una corrida limpia; el único campo que difiere es `computed_at`. `pipeline_runs`: A `failed`, B `completed` con `records_loaded = 1412`. |
| Verificación | La fase final `verified` compara `count(*)` de la tabla con el número de filas que debía producir la corrida y con la suma de control por moneda; si no coinciden, la corrida termina `failed`, no `completed`. |

**Por qué es seguro sin coordinación adicional:** (1) la clave `unique` hace imposible la fila duplicada; (2) el upsert reemplaza, no acumula; (3) cada lote es atómico, así que nunca queda una fila a medio escribir; (4) la fuente es inmutable, así que releer da el mismo resultado.

## 9. Log de ejecución (tabla `reporting.pipeline_runs`)

Cada corrida escribe una fila al empezar y la actualiza en cada cambio de fase y al terminar.

| Campo | Tipo de dato | Justificación de auditoría |
|---|---|---|
| `run_id` | `uuid` (PK, `gen_random_uuid()`) | Identificador único de la corrida; es la clave de correlación con logs, Prefect y la tabla de destino. |
| `flow_name` | `text` | Permite reutilizar la tabla para futuros pipelines (`weekly-office-program-performance`, …). |
| `trigger_type` | `text` (`scheduled` / `manual` / `backfill`) | Distingue quién y por qué se ejecutó; separa corridas legítimas de relanzamientos. |
| `window_start` | `timestamptz` | Inicio (inclusive, UTC) de los datos procesados: reproducibilidad de la corrida. |
| `window_end` | `timestamptz` | Fin (exclusivo, UTC). Con el anterior permite detectar solapes y huecos de cobertura. |
| `started_at` | `timestamptz` | Inicio real; con `finished_at` da la duración y detecta corridas colgadas. |
| `finished_at` | `timestamptz` null | Cierre; `null` con `status = running` y `started_at` antiguo = corrida zombi. |
| `status` | `text` (`pending` / `running` / `completed` / `failed`) | Resultado auditable; el índice único parcial sobre `running` implementa el bloqueo (§12). |
| `records_extracted` | `integer` | Eventos leídos de `telemetry_events`; base para detectar pérdida o crecimiento anómalo de volumen. |
| `records_rejected` | `integer` | Eventos descartados en `validate` (los motivos van en `details`); un pico indica un emisor roto. |
| `records_loaded` | `integer` | Filas upserted en la tabla de destino; comparada con las esperadas prueba una carga completa. |
| `last_completed_phase` | `text` (`started` / `extracted` / `validated` / `transformed` / `loaded` / `verified`) | **Checkpoint:** de aquí se reanuda tras una caída. |
| `error_message` | `text` null | Causa del fallo, sin secretos ni propiedades de eventos. |
| `snapshot_max_id` | `bigint` | Corte `telemetry_events.id` usado: hace la extracción reproducible y es el *watermark* de eventos tardíos. |
| `min_source_id` / `max_source_id` | `bigint` | Rango de `telemetry_events.id` realmente leído; permite trazar qué eventos entraron en qué corrida (§12, trazabilidad). |
| `weeks_affected` | `date[]` | Semanas (`week_start`) recalculadas por la corrida. |
| `invalidates_run_id` | `uuid` null (FK a `pipeline_runs`) | Qué corrida previa deja obsoleta esta (eventos tardíos). |
| `prefect_flow_run_id` | `uuid` null | Enlace con la UI de Prefect. |
| `details` | `jsonb` | Rechazos por motivo, sumas de control por moneda, advertencias de reconciliación. |

Índices: `unique (flow_name, window_start, window_end) where status in ('pending','running')` (un solo `run` activo por ventana) e índice por `(flow_name, started_at desc)` para «última corrida».

## 10. Mapeo a Prefect

**Flow principal:** `weekly_office_program_performance_flow(window_start, window_end, trigger_type, lookback_weeks=2)`; `flow_name` = `weekly-office-program-performance`. Abre la fila de `pipeline_runs`, adquiere el bloqueo, ejecuta las tasks en orden y cierra el log.

**Tasks:**

| Task | Entradas | Salidas | Reintentos |
|---|---|---|---|
| `extract_telemetry_events` | `window_start`, `window_end`, `snapshot_max_id`, bloque de conexión de **lectura** | DataFrame crudo (`id`, `event_id`, `timestamp`, `event_type`, `office`, `programme_id`, `currency`, `quantity`, `unit_cost`, `total_cost`) + `records_extracted` | 3, esperas 30 s / 2 min / 8 min con *jitter* (fallos transitorios de red/BD) |
| `validate_telemetry_events` | DataFrame crudo | `(validos, rechazados)` + conteo por motivo (`null_programme_id`, `unknown_office`, `currency_mismatch`, `non_numeric_cost`) | 0 (determinista: un fallo es un defecto, no ruido) |
| `transform_weekly_performance` | DataFrame válido | DataFrame con una fila por `office × programme_id × week_start` y las 5 métricas; llama a `data/process/weekly_office_program_performance.py` | 0 (pura) |
| `load_weekly_performance` | DataFrame transformado, `run_id`, bloque de conexión de **escritura** | `records_loaded`; upsert en lotes de 200 filas, una transacción por lote | 3, mismas esperas que la extracción (seguro por idempotencia) |
| `verify_weekly_performance` | filas esperadas, sumas de control por moneda | `ok` / error | 1 |
| `record_run_phase` | `run_id`, fase, contadores | actualiza `pipeline_runs` (checkpoint) | 3 |

**States de Prefect y qué hace el pipeline:**

| State | Comportamiento |
|---|---|
| `Pending` | Corrida creada (cron o `POST /reporting/pipeline-runs`); se inserta la fila en `pipeline_runs` con `status = pending`. Si ya hay un `run` activo para la ventana, el índice único la rechaza (§12). |
| `Running` | Hook `on_running`: `status = running`, `started_at`, se fija `snapshot_max_id`. Cada task completada avanza `last_completed_phase`. |
| `Retrying` | Una task falló con error transitorio y Prefect la reintenta (extract/load). Se registra el intento en `details`; la fase del checkpoint no avanza. |
| `Completed` | Hook `on_completion`: `status = completed`, `finished_at`, contadores finales y `weeks_affected`. Solo si `verify` pasó. |
| `Failed` | Hook `on_failure`: `status = failed`, `finished_at`, `error_message`; conserva `last_completed_phase` para reanudar; se libera el bloqueo. Dispara alerta (§12). |

**Programación (cadencia semanal del BRIEFING):**

| Deployment | Cron (UTC) | Qué hace |
|---|---|---|
| `weekly-office-program-performance` | `0 5 * * 1` | Semana ISO recién cerrada + `lookback_weeks = 2`. `trigger_type = scheduled`. |
| `weekly-office-program-performance-reconcile` (opcional) | `0 5 * * 2` | Misma ventana con `lookback_weeks = 2`: recoge eventos tardíos del lunes. |

**Flow de backfill (opcional):** `weekly_office_program_performance_backfill(start_week, end_week)` recorre las semanas y llama al flow principal como *subflow* por semana (`trigger_type = backfill`), con concurrencia limitada a 1. Cada semana es independiente: un fallo no invalida las demás, y relanzar el rango es seguro.

**Blocks (nada de secretos en el código):**

| Block | Tipo | Contenido |
|---|---|---|
| `supabase-telemetry-reader` | `Secret` | URL de conexión de **solo lectura** (rol con `SELECT` en `telemetry_events`). |
| `supabase-reporting-writer` | `Secret` | URL de conexión con permisos solo sobre el esquema `reporting`. |
| `weekly-performance-config` | `JSON` | `lookback_weeks`, tamaño de lote (200), reintentos, tiempo máximo de bloqueo (60 min), umbrales de alerta de silencio y de volumen, lista de oficinas válidas. |

## 11. Integración con la aplicación (solo diseño)

Módulo `services/reporting/` (`router.py`, `schemas.py`) con `prefix="/reporting"`. Auth con `Depends(get_current_user)`, como `GET /telemetry/report` (expone datos operativos solo al personal). Las rutas importan **de** `data/pipelines/weekly_office_program_performance/`.

| # | Método y ruta | Request | Response de ejemplo | Importa de `data/pipelines/…` |
|---|---|---|---|---|
| 1 | `GET /reporting/weekly-office-program-performance` | `?week_start=2026-07-13` (opcional; por defecto, la semana calculada más reciente) | `200` ↓ | `serving.get_weekly_office_program_performance(week_start: date \| None)` |
| 2 | `GET /reporting/pipeline-runs/latest` | `?flow_name=weekly-office-program-performance` (opcional, es el valor por defecto) | `200` ↓ | `serving.get_latest_pipeline_run(flow_name: str)` |
| 3 | `POST /reporting/pipeline-runs` | `{"trigger_type": "manual", "week_start": "2026-07-13"}` (`week_start` opcional) | `202` ↓ · `409` si ya hay una corrida activa para esa ventana | `flow.weekly_office_program_performance_flow` vía `serving.trigger_pipeline_run(window_start, window_end, trigger_type)` (crea el deployment run en Prefect y devuelve `run_id`) |

Equivalencia con los nombres de ejemplo: estado → ruta 2; disparo manual → ruta 3; consulta de KPIs para el dashboard de la Parte 3 → ruta 1.

**1. `GET /reporting/weekly-office-program-performance`** — EUR y USD aparecen en filas distintas, nunca sumadas:

```json
{
  "week_start": "2026-07-13",
  "entries": [
    { "office": "valencia", "programme_id": "b2b-sales", "total_material_cost": 1240.50,
      "kits_delivered_count": 18, "shortage_events_count": 1, "cost_variance_events_count": 0, "currency": "EUR" },
    { "office": "miami", "programme_id": "b2b-sales", "total_material_cost": 1105.00,
      "kits_delivered_count": 14, "shortage_events_count": 0, "cost_variance_events_count": 2, "currency": "USD" }
  ]
}
```

**2. `GET /reporting/pipeline-runs/latest`:**

```json
{
  "run_id": "5b1f0c1e-8a3d-4f6b-9c21-7d4e2a9b3c10",
  "flow_name": "weekly-office-program-performance",
  "trigger_type": "scheduled",
  "status": "completed",
  "window_start": "2026-07-13T00:00:00Z",
  "window_end": "2026-07-20T00:00:00Z",
  "started_at": "2026-07-20T05:00:02Z",
  "finished_at": "2026-07-20T05:00:41Z",
  "records_extracted": 3120,
  "records_rejected": 4,
  "records_loaded": 24,
  "last_completed_phase": "verified",
  "error_message": null,
  "invalidates_run_id": null
}
```

**3. `POST /reporting/pipeline-runs`:**

```json
// 202 Accepted
{ "run_id": "9e2a7d40-1b3c-4c58-a0f1-33b6d1e4c7aa", "status": "pending", "window_start": "2026-07-13T00:00:00Z", "window_end": "2026-07-20T00:00:00Z" }
// 409 Conflict
{ "detail": "A run is already active for this window", "active_run_id": "5b1f0c1e-8a3d-4f6b-9c21-7d4e2a9b3c10" }
```

## 12. Casos límite

| Categoría | Caso | Respuesta del diseño |
|---|---|---|
| **Idempotencia** | **Duplicados en origen:** doble confirmación en 300 ms con el mismo `eventId` | La ingesta ya lo resuelve: `event_id` es `unique` en `telemetry_events` y `store_batch` cuenta el duplicado (`received - stored - rejected`) sin insertarlo. Defensa en profundidad: `transform_weekly_performance` hace `drop_duplicates('event_id')` antes de agregar, de modo que un duplicado colado (p. ej. por una restauración) no infla `kits_delivered_count`. |
| **Idempotencia** | **Reintento tras fallo** | Upsert por la clave `(office, programme_id, week_start)` con reemplazo de valores: ver §8 (800 de 1.412 filas). La segunda corrida da el resultado de una corrida limpia. |
| **Idempotencia** | **Corridas concurrentes:** cron 02:00 y disparo manual 02:05 | **Lock por ventana:** el índice único parcial `(flow_name, window_start, window_end) where status in ('pending','running')` hace que la segunda inserción en `pipeline_runs` falle; `POST /reporting/pipeline-runs` responde **409** con el `active_run_id` (no se encola, para no apilar corridas idénticas). Cada corrida tiene `run_id` único. Un bloqueo con `started_at` mayor al máximo (60 min, en el block de configuración) se marca `failed` por el siguiente intento, para que una corrida zombi no bloquee eternamente. Como el upsert es idempotente, aun si el bloqueo fallara el resultado sería correcto. |
| **Idempotencia** | **Reintento de `POST /telemetry/events`** | La ruta real es `/telemetry/events` y no usa cabecera `Idempotency-Key`: **la clave de idempotencia es el `eventId` del cuerpo** (único en `telemetry_events`). Reintentar un lote devuelve `200` con `{received, stored, rejected}` donde los ya existentes no suman a `stored`; un 5xx o timeout del cliente = reintentar el mismo lote con los mismos `eventId`. No se cambia el endpoint (fuera de alcance). |
| **Idempotencia** | **Buffer en el frontend:** 45 eventos tras 20 min sin WiFi | El cliente acumula con sus `eventId` ya fijados y los envía al recuperar la conexión (lotes de hasta 100, `MAX_EVENTS_PER_BATCH`); el servidor deduplica por `event_id`. Llegan **con retraso** pero con `timestamp` original: se tratan como eventos tardíos (siguiente fila). |
| **Observabilidad** | **Eventos tardíos:** llega a las 23:50 un evento con `timestamp` de mediodía | `telemetry_events` no guarda `received_at`, pero `id` crece por orden de inserción: es el *watermark*. Al empezar, la corrida busca `id > (max_source_id de la última corrida completada)` con `timestamp < window_end` previo; esas filas llevan a las semanas afectadas, que se **recalculan completas** (upsert por reemplazo) y se listan en `weeks_affected`. La corrida nueva registra `invalidates_run_id` = la corrida cuyo resultado quedó obsoleto, y los reportes ya leídos se distinguen por `computed_at`. La corrida `reconcile` del martes limita el desfase máximo a ~24 h. |
| **Observabilidad** | **Silencio vs. ausencia real** | Tres diagnósticos distintos con datos que ya existen: (a) **¿el pipeline corrió?** `now() - max(finished_at) > 8 días` en `pipeline_runs` con `status = completed` → alerta «pipeline no corrió». (b) **¿la captura está viva?** *Heartbeat* = eventos `api_latency_recorded` / `page_viewed` recientes en `telemetry_events`; si no hay ninguno en las últimas 24 h → «captura caída», no «cero actividad». (c) **¿actividad cero real?** captura viva + pipeline OK + cero eventos de negocio para una oficina → se reporta explícitamente en `details` como `zero_activity`, no como falta de dato. |
| **Observabilidad** | **Trazabilidad `requestId` ↔ `run_id`** | **Limitación real:** `requestId` no se almacena (`telemetry_models.py`). Hasta que se persista (decisión para la Parte 2: guardarlo en `tags` o una columna, cambio **aditivo** en la ingesta, no en este hito), la correlación evento ↔ corrida se hace con `event_id` y el rango `min_source_id`/`max_source_id` de `pipeline_runs`: dado un evento, su `id` dice qué corrida lo procesó; dado un `run_id`, los rangos exponen **huecos** (rangos de `id` no cubiertos), **ráfagas** (`records_extracted` anómalo) y **batches retrasados** (eventos con `timestamp` de hace días en `id` recientes). |
| **Observabilidad** | **Crecimiento vs. pérdida de datos:** lunes 12.000 eventos vs. domingo 800 | La fase `validate` calcula `eventos / sesiones activas` y `eventos / usuarios` (`count(distinct session_id)`, `count(distinct user_id)`) en la ventana y la compara con la media de las 4 semanas anteriores. Si eventos ×15 con sesiones ×15 → crecimiento legítimo (campaña de matrículas). Si eventos ×15 con sesiones planas → ráfaga/duplicación; si sesiones suben y eventos bajan → pérdida de captura. Además, **reconciliación** a nivel de oficina contra la fuente de verdad: `count(assetexit)` vs. `count(outbound_order_created)` y `count(assetentry)` vs. `count(inbound_order_created)` por semana y `office`; una diferencia >5 % marca la corrida con advertencia en `details` (no la bloquea). |
| **Recuperabilidad** | **Caída de BD a mitad del pipeline** | `last_completed_phase` en `pipeline_runs` (`started → extracted → validated → transformed → loaded → verified`) se actualiza al terminar cada fase. La corrida siguiente de la misma ventana lee el checkpoint y reanuda desde la fase siguiente (con el Parquet intermedio si existe; si no, reextrae, que es seguro). Los reintentos de Prefect cubren caídas cortas; una caída larga deja la corrida en `failed` con la fase intacta, y el lock se libera. |
| **Transversal** | **Datos de calidad dudosa en origen** (`programme_id` nulo, `office` desconocido, `currency` incoherente) | `validate_telemetry_events` rechaza y **cuenta por motivo** (`records_rejected`, `details`); nunca cae en un cajón «sin programa» ni se mezcla moneda. Hoy, con los emisores actuales (§1), esto produciría un reporte vacío visible en `/reporting/pipeline-runs/latest`, que es lo correcto hasta que el origen emita `programme_id` y costo. |

## 13. Fuera de alcance de la v1

**Parte 2 (implementación, subflows y tests):** código de los flows y tasks de Prefect; tests con DataFrames de ejemplo para `data/process/`; subflows (extracción por día, validación) y su paralelismo; migración SQL real de `reporting`; roles de base de datos y creación de los blocks; alertas efectivas; persistencia de `requestId` y decisión de `received_at`.

**Parte 3 (dashboard):** consumo de `GET /reporting/weekly-office-program-performance` y `GET /reporting/pipeline-runs/latest` en una vista del backoffice para Laura y Elena.

**Cambios en el origen** (prerrequisitos de datos, no del pipeline): `Asset.programme_id`, `AssetEntry.unit_cost`, `Asset.min_stock`, y que los emisores rellenen `programme_id`, `unit_cost` y `total_cost` (§1).

**Explícitamente excluido de la v1:** conversión de monedas (necesita una fuente de tipo de cambio; v2), eventos fuera de los cuatro listados, cualquier modificación de `services/telemetry/analysis.py` o `GET /telemetry/report`, y cualquier escritura en `telemetry_events`.

## 14. Implementación (Parte 2)

**Frecuencia prevista:** semanal, lunes 05:00 UTC (cron `0 5 * * 1`), sobre la semana ISO recién cerrada y las 2 anteriores.

**Ejecución** (desde la raíz del repo; necesita `DATABASE_URL` en el entorno o en `services/api/.env`):

```bash
uv sync --project services/api
uv run --project services/api python data/pipelines/pipeline.py                           # última semana cerrada
uv run --project services/api python data/pipelines/pipeline.py --week-start 2026-07-13   # una semana concreta
```

Con el entorno de `services/api` activado basta `python data/pipelines/pipeline.py`. Termina con código 0 si la corrida se completa y 1 si falla. La primera ejecución crea el esquema `reporting`.

**Resiliencia, tal como quedó en el código:**

| Mecanismo | Dónde |
|---|---|
| Reintentos 3 × (30 s, 2 min, 8 min) con *jitter* | Tasks que consultan o cargan datos en Postgres (`DB_RETRIES`). `verify` usa 1 reintento y las actualizaciones de `pipeline_runs`, 3 cortos (2, 10 y 30 s). |
| Caché de 1 hora | Las cuatro tasks que calculan los KPIs. Clave: nombre de la task + versión de las reglas + SHA-256 de los eventos validados. Un evento nuevo cambia la clave, así que nunca se sirve un resultado obsoleto. |
| Paso opcional | Subflow `export-weekly-office-program-performance` (JSON en `data/eval/`) con `return_state=True`: si falla, queda en `details.warnings` y la corrida termina `completed`. |
| Fallo crítico explícito | Subflow `load-weekly-office-program-performance` con `return_state=True`: la corrida se cierra como `failed`, con las filas confirmadas en `records_loaded`. |
| Idempotencia | Upsert por `(office, programme_id, week_start)`, en lotes de 200, una transacción por lote. |

**Diferencias con el diseño de la Parte 1:**

| Diseño | Implementación | Motivo |
|---|---|---|
| Credenciales en *blocks* de Prefect (§10) | Variables `TELEMETRY_READER_DATABASE_URL` y `REPORTING_WRITER_DATABASE_URL`; si faltan, `DATABASE_URL` | El script corre sin un servidor de Prefect persistente. Los valores del block de configuración son constantes en el código. |
| Conversión a número en SQL (§4) | Los importes se leen como texto y se convierten en `validate` | Un solo importe mal formado abortaría la consulta entera en vez de rechazarse y contarse. |
| `POST /reporting/pipeline-runs` crea un *deployment run* (§11) | Ejecuta el flow en segundo plano dentro de la API | Mismo motivo: no hay servidor de Prefect. |
| Hooks `on_running` / `on_completion` / `on_failure` (§10) | El propio flow actualiza `pipeline_runs` | Mismo efecto, en un único lugar. |
| Reanudar desde Parquet (§12) | La siguiente corrida reextrae y reutiliza la transformación en caché | Es la alternativa segura que §8 ya contempla. |
| Verificación por conteo y suma de control (§8) | Compara todos los KPIs de cada fila | Detecta también diferencias que se compensan entre sí. |

**Pendiente:** programar el cron en un entorno persistente, flow de *backfill*, reconciliación contra `assetentry`/`assetexit`, alertas y detección de silencio, roles de base de datos separados y persistencia de `requestId`.

## 15. Subflows, tests y dashboard (Parte 3)

El flow principal `weekly-office-program-performance` lleva el registro de la corrida (`pipeline_runs`) y llama a los subflows en este orden:

| Subflow | Recibe | Devuelve |
|---|---|---|
| `extract-office-program-events` | semanas, `snapshot_max_id` (opcional) | eventos crudos de los cuatro `event_type` |
| `transform-office-program-kpis` | eventos crudos | filas por oficina, programa y semana; rechazados por motivo; oficinas sin actividad |
| `load-weekly-office-program-performance` | filas, `run_id` (opcional) | filas cargadas, ya verificadas contra la tabla |
| `export-weekly-office-program-performance` (opcional, `return_state=True`) | filas, `run_id`, detalles | ruta del JSON en `data/eval/` |

Cada subflow recibe todo por parámetro y se puede ejecutar por separado. En la transformación hay una task por KPI:

| KPI del BRIEFING | Task |
|---|---|
| Costo de material por oficina/programa | `calculate_total_material_cost` |
| Kits entregados | `calculate_kits_delivered_count` |
| Frecuencia de escasez | `calculate_shortage_events_count` |
| Frecuencia de variación de costo | `calculate_cost_variance_events_count` |

`transform_weekly_performance` une los cuatro en una fila por oficina, programa y semana. Validar y transformar comparten subflow, así que el checkpoint pasa de `extracted` a `transformed` sin registrar `validated`.

**Tests unitarios** (en memoria, sin base de datos ni servidor de Prefect), desde la raíz:

```bash
uv run --project services/api python -m pytest tests/pipelines/test_pipeline.py
```

**Dashboard:** página `/reporting` del backoffice («Reporte semanal» en el menú), alimentada por `GET /reporting/weekly-office-program-performance`.

**Mejoras adicionales:** ninguna nueva en esta parte. El bloqueo de corridas simultáneas (§12) ya se implementó en la Parte 2.
