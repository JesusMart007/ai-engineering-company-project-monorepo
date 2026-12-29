# Carpeta `scripts`

Esta carpeta contiene **scripts auxiliares** del monorepo: automatizaciones de desarrollo, utilidades de mantenimiento, tareas repetitivas (setup, lint, migraciones, generación de datos, etc.) y tooling interno.

- **Propósito principal**: agrupar herramientas de soporte que no pertenecen a una app/agente/pipeline específico, pero facilitan el trabajo del equipo.
- **Recomendación**: documenta cada script (qué hace, parámetros, requisitos, ejemplos de uso) y procura que sean reproducibles (y seguros) en distintos entornos.

## Scripts de incidencias

Se ejecutan con el entorno de la API (`services/api`), que instala la lógica compartida `nexova_shared` (`packages/shared`). Desde la raíz del repo:

### `analyze.py`: analizador del CSV del helpdesk

```bash
uv run --project services/api python scripts/analyze.py scripts/incidents-nexova.csv
```

Imprime el informe de [`CONTEXT-nexova.es.md`](../CONTEXT-nexova.es.md) (100 filas: 96 válidas y 4 inválidas) y ofrece exportarlo a `results.csv`.

### `seed_incidents.py`: carga histórica del gestor de incidencias

```bash
uv run --project services/api python scripts/seed_incidents.py            # usa scripts/incidents-nexova.csv
uv run --project services/api python scripts/seed_incidents.py otro.csv   # u otro CSV con el mismo esquema
```

1. Valida cada fila con las reglas del analizador (`nexova_shared.csv_validation`).
2. La transforma según [`CONTEXT-nexova-incident-manager.es.md`](../CONTEXT-nexova-incident-manager.es.md) (`nexova_shared.incidents`): `OPEN/CLOSED/DISCARDED` → `open/resolved/discarded`; `TECHNICAL`/`ACCESS` → `technical_failure`, `BILLING`/`HR_QUERY` → `process_error`, `COMPLAINT` → `client_complaint`; `title` = primeros 120 caracteres de `description`; `date` → `created_at` (medianoche UTC, igual a `updated_at`); `origin = customer`; `branch = central`.
3. Inserta en la base de la API (`INCIDENTS_DB_PATH`, por defecto `services/api/data/incidents.json`).

Es **idempotente**: el `ticket_id` se guarda como `source_id` (único) y las filas ya cargadas se saltan. Al terminar imprime insertadas, ya existentes e inválidas, con la fila y el motivo de cada inválida (nunca imprime emails). Con el CSV de prueba: 96 insertadas y 4 inválidas (filas 18, 44, 87 y 91); una segunda ejecución inserta 0 y salta 96.

### Errores y códigos de salida

| Situación | Salida |
| --- | --- |
| Ejecución correcta (aunque haya filas inválidas, que se reportan y no detienen el proceso) | `0` |
| CSV inexistente, vacío, no UTF-8, con cabeceras incorrectas o ilegible | mensaje en stderr y `1` |
| Base de datos corrupta, sin permisos o que no se puede escribir (`seed_incidents.py`) | mensaje en stderr y `1` |
| No se puede escribir `results.csv` (`analyze.py`) | mensaje en stderr y `1` |
| Ctrl+C | `130` |

Ningún mensaje de error incluye emails, contenido del CSV ni secretos. Si el seed se corta a mitad, las filas ya insertadas se saltan en la siguiente ejecución.

### Tests

```bash
uv run --project services/api pytest scripts/tests
```

## `nightly_export.py`: job nocturno de telemetría

```bash
uv run --project services/api python scripts/nightly_export.py                          # ayer (UTC)
TARGET_DATE=2026-07-14 uv run --project services/api python scripts/nightly_export.py   # otro día ya cerrado
```

1. Exporta `telemetry_events` de ese día (UTC) a `data/raw/telemetry_YYYY-MM-DD.csv`, solo si no existe. Es un backup: el pipeline lee la base de datos, no este archivo. No se versiona porque contiene ids de usuario y de sesión.
2. Lanza `data/pipelines/pipeline.py` como subproceso, con la última semana cerrada al terminar ese día (el pipeline es semanal).
3. Registra la ejecución en `job_runs` (`services/job_runner.py`, tabla en `services/migrations/001_job_runs.sql`, que el propio job aplica): `pending → processing → completed | failed`.

- **Lock:** la fila en `processing`. Otra instancia termina con código `0`, lo anota en el log y no deja fila.
- **Idempotencia:** si ese día ya está `completed`, no hace nada. Un día `failed` se puede relanzar.
- **Procesos muertos** (`kill -9`, corte de luz): la siguiente ejecución cierra como `failed` lo que lleve más de 3 h abierto.
- **`job_runs` y `reporting.pipeline_runs`** son capas distintas: la primera registra el job nocturno; la segunda, el interior del ETL.

| Salida | Significado |
| --- | --- |
| `0` | completado, ya hecho u otra instancia en curso |
| `1` | fallo (el motivo queda en el log y en `job_runs.error_message`) |
| `2` | `TARGET_DATE` no válida o de un día aún abierto |
| `143` / `130` | interrumpido por SIGTERM / Ctrl+C (queda `failed`) |

**Disparador:** el contenedor `scheduler` de `docker-compose.yml`, cada noche a las 02:00 UTC (`0 2 * * *`, en `services/scheduler/crontab`).

```bash
docker compose up -d --build scheduler
docker compose logs -f scheduler
docker compose run --rm -e TARGET_DATE=2026-07-14 scheduler python scripts/nightly_export.py   # a mano
```

Si el contenedor está parado a las 02:00, esa noche no se recupera sola: relánzala con `TARGET_DATE`.
