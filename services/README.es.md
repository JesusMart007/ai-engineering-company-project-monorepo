# Carpeta `services`

Esta carpeta contiene **todos los servicios backend** (APIs y workers en segundo plano) relacionados con la compañía para el proyecto transversal de AI Engineering.

Cada subcarpeta dentro de `services/` debe corresponder a **un servicio concreto** (por ejemplo `admin-api`, `data-processor-worker`) e incluir su propia documentación técnica y funcional.

- **Propósito principal**: centralizar toda la lógica backend, APIs y consumidores de colas que dan soporte a los casos de uso de la compañía.
- **Recomendación**: documenta en este archivo (o en sub-READMEs) los servicios que vayas añadiendo, su objetivo, tecnología usada y cómo ejecutarlos.

## Job nocturno

- `job_runner.py`: estado de los jobs programados (tabla `job_runs`, en `migrations/001_job_runs.sql`).
- `scheduler/`: contenedor con el cron que lanza `scripts/nightly_export.py`, separado de la API. Detalles en [`scripts/README.es.md`](../scripts/README.es.md).
