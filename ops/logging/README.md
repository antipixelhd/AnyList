# Time-based Docker log retention

Docker's file drivers rotate by size, not age. This optional Ubuntu host setup
routes only the application's and database's Docker output to a dedicated local
rsyslog input and rotates it daily. One active file and 29 daily archives retain
approximately 30 days, including at least a week under normal daily operation.
Empty files rotate too, so inactive logs do not remain indefinitely.

Install on a host with rsyslog and logrotate using `sudo sh ops/logging/install.sh`.
Validate the receiver using a disposable container before changing live services.
The receiver uses a private socket directory and writes files readable by root
and the system's log-reader group. Its ruleset bypasses default syslog files.
The separate timer/state file avoids competing with the host's default logrotate.

Merge the logging blocks in `compose.logging.yaml` into the private Compose
definitions for `app` and `database` (adapt service names for another deployment).
Keep them in the base Compose file when a deployment controller rewrites the image
override. Validate Compose, then recreate only the affected services using their
existing pinned images. Configure a short maintenance window for database recreation.
No Docker daemon restart or changes to unrelated containers are needed.

The dual-logging cache is disabled: leaving it enabled would retain another copy
outside the age-based policy. Consequently `docker logs` and Docker log viewers
are unavailable for these two containers. Read `/var/log/anylist/application.log`
and `/var/log/anylist/database.log` with appropriate host permissions instead.
Do not read or modify Docker's internal log files directly.

Before replacing existing containers, preserve the last 30 days using the supported
`docker logs --timestamps --since 720h` API. Partition records by UTC day into the
new current/numbered archive files, maintaining their original age. Do not copy all
historical output into today's file or retain an extra unrotated export. Validate
that a test message reaches only its intended file and simulate the rotation policy
on disposable files before applying it. Initial log migration is a private host
operation; do not commit logs or host-specific audit findings.

This controls the two selected containers. Audit gateway/provider logs separately;
do not promise that every infrastructure log has the same retention period.

## Grafana and OpenTelemetry

`compose.observability.yaml` is a **single, host-level**, private observability
stack (`name: anylist-observability`). It contains Grafana, an OpenTelemetry
Collector, Prometheus (metrics, OTLP receiver), Loki (logs), and Tempo (traces).
All stores retain 30 days (`720h` / `30d`, with Prometheus capped at `1GB`) and
every service has a bounded memory limit. Grafana and the OTLP receiver bind to
localhost by default. Never expose the collector or Grafana without
authentication.

### Safe across `beta` and `main` deploys

Neither `.github/workflows/preview-deploy.yml` nor `.github/workflows/docker.yml`
deploys `ops/logging/`. Pinning `name: anylist-observability` in
`compose.observability.yaml` and `uid: "anylist-operations"` in the provisioned
dashboard guarantees that running Compose from either a `beta` or `main`
checkout always updates the **same** single stack in place—it will never create
a second dashboard or duplicate containers. Both `beta` and `main` push OTLP
telemetry into that one collector tagged with `OTEL_DEPLOYMENT_ENVIRONMENT=beta`
or `main`, and the dashboard provides an **Environment** selector (`All` /
`main` / `beta`).

### Tailscale Serve access

To access Grafana privately over HTTPS on your Tailnet without opening any
public port:

```sh
tailscale serve --bg --https=8443 http://127.0.0.1:3000
```

Set `GRAFANA_ROOT_URL=https://<your-vps-hostname>.<your-tailnet>.ts.net:8443` in
the private observability environment so Grafana redirects and trace links work
cleanly.

### Backend environment & privacy-safe GeoIP (DSGVO / TDDDG)

The AnyList backend is completely disabled by default. To enable it, set these
values in the `beta` or `main` environment file and restart the backend:

```dotenv
ANYLIST_OTEL_ENABLED=true
OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318
OTEL_SERVICE_NAME=anylist-backend
OTEL_DEPLOYMENT_ENVIRONMENT=beta
# Optional: local offline GeoIP Country MMDB (MaxMind GeoLite2 or DB-IP Lite)
# ANYLIST_GEOIP_MMDB_PATH=/var/lib/anylist-geoip/GeoLite2-Country.mmdb
```

The endpoint may be a private collector address. The backend appends `/v1/logs`,
`/v1/traces`, and `/v1/metrics` when needed. It exports:

- **Logs & Traces**: scrubbed structured logs and short HTTP server spans with
  `service.name`, `deployment.environment`, safe request method/path/status,
  duration, `trace_id`, and `span_id`. Authorization headers, cookies, tokens,
  passwords, API keys, email addresses, and user identifiers are removed or
  redacted.
- **Metrics (DSGVO/TDDDG-safe, zero PII, zero cookies)**: aggregate request
  counts/latency by route group and status class, anonymous country counts
  (resolved locally in memory via `CF-IPCountry` or an offline `.mmdb` file,
  discarding the IP immediately), security/attack radar counts (`401`/`403`,
  `429`, `404` scanner probes, `5xx`), host/process CPU/RAM/disk/DB health
  checks, and pure aggregate user counts (`COUNT(*)`).

Queues are bounded and exports happen on background workers with short timeouts.
An unavailable collector never prevents API startup.

Start or update the single shared stack from `ops/logging/` with a private admin
password:

```sh
GRAFANA_ADMIN_PASSWORD='use-a-private-secret' \
  docker compose -f compose.observability.yaml up -d
docker compose -f compose.observability.yaml ps
curl -fsS http://127.0.0.1:4318/ || true
```

Use the same environment variables in the systemd slot file consumed by
`ops/preview/backend.service.in`. For the Docker `main` image, set them in the
private `.env` used by `docker-compose.yaml`, using a collector address that is
reachable from the backend container (`127.0.0.1` refers to the backend
container itself in Docker, so use a shared Docker network or a private host
address). Do not commit environment files, admin passwords, tokens, GeoIP files,
or exported logs.
