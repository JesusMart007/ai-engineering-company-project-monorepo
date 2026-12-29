# Dedicated scheduler: cron for containers (supercronic) in its own process, apart from the API.
FROM python:3.12-slim

ARG TARGETARCH=amd64
ARG SUPERCRONIC_VERSION=v0.2.52
ENV PYTHONUNBUFFERED=1 TZ=UTC

ADD https://github.com/aptible/supercronic/releases/download/${SUPERCRONIC_VERSION}/supercronic-linux-${TARGETARCH} /usr/local/bin/supercronic
RUN case "${TARGETARCH}" in \
      amd64) sum=e618162b8c48b42027460defcfebf68349011c99c65e263a9965623a035be48f ;; \
      arm64) sum=24b5a952bd025cb4d49f900b9c68e3d7c525e155296b08457cb9bc6514be2a1d ;; \
      *) echo "unsupported architecture: ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && echo "${sum}  /usr/local/bin/supercronic" | sha256sum -c - \
    && chmod 755 /usr/local/bin/supercronic

WORKDIR /app
COPY scheduler/requirements.txt services/scheduler/requirements.txt
RUN pip install --no-cache-dir -r services/scheduler/requirements.txt

COPY job_runner.py services/job_runner.py
COPY migrations services/migrations
COPY scheduler/crontab services/scheduler/crontab
COPY --from=scripts nightly_export.py scripts/nightly_export.py
COPY --from=data pipelines data/pipelines
COPY --from=data process data/process

CMD ["supercronic", "/app/services/scheduler/crontab"]
