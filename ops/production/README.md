# Production container deployment

`Publish AnyList container` builds and publishes main, then calls `anylist deploy
<commit-sha>` through the existing preview Tailscale workload identity secrets.
Only the current public main commit is accepted. Old queued runs skip deployment.
The deploy job calls `preview-remote.yml`, preserving the reusable workflow identity
allowed by the existing Tailscale federation policy.
The VPS publishes success and failure notifications to the private HTTPS URL in
`ANYLIST_NTFY_URL`, with an optional `ANYLIST_NTFY_TOKEN` bearer token. Leave the
URL unset to disable notifications. Failures state whether automatic rollback
restored the previous image or needs operator action. No production secrets or
private hostnames are included. Notification delivery retries three times; an ntfy
outage is logged without turning a healthy deployment into a failed deployment.
GitHub sends a failure notification if image publication fails or it cannot confirm
the VPS controller started. Once the controller's start marker reaches GitHub,
the VPS sends the final outcome notification instead.
The controller pulls only `ghcr.io/antipixelhd/anylist:sha-<commit-sha>`, verifies
its embedded version, and pins its digest in `/opt/anylist/compose.override.yaml`.

The root-owned controller is installed from `ops/preview/production.py` at
`/opt/anylist-preview/production.py`. Ordinary pushes cannot replace it. To update
the controller, an administrator installs reviewed files through Ubuntu SSH.
`bootstrap.sh` installs it and the boot recovery service on new hosts.

No new long-lived credential or Docker socket access is granted to CI. The existing
`anylist-preview-ci` account can call its existing preview commands plus this fixed
production command. It cannot choose another image repository, container, Compose
file, shell command, mount, or Docker option. The SSH/network policy continues to
allow only the CI account over TCP 22; no privileged account, forwarding or SFTP.
Trusted main code runs in the app container with its existing app permissions.

Deployments serialize both in Actions and with a VPS file lock. The root gateway
starts a systemd job, so runner cancellation/disconnection cannot interrupt it.
The existing database service and other VPS containers are never recreated.

## Phase 1 - install and verify the host controller

Run from the root of a reviewed Linux checkout on the VPS as an administrator.
Keep deployment jobs idle during installation. A Git push cannot replace these
root-owned files. Compare the installed checksum and inspect recent decisions
before swapping the controller under the same lock used by deployment jobs.

```sh
sudo sha256sum /opt/anylist-preview/production.py ops/preview/production.py
sudo journalctl -u 'anylist-production-job-*' -n 300 --no-pager -o cat |
  grep -E '^ANYLIST_(PATH|PHASE|REVISION|DEPLOYMENT_CONTROLLER)' || true
sudo install -d -m 700 /var/lib/anylist-production
sudo flock -n /var/lib/anylist-production/deploy.lock sh -ec '
  test ! -e /var/lib/anylist-production/transaction.json
  install -o root -g root -m 644 ops/preview/production.py /opt/anylist-preview/production.py.new
  mv /opt/anylist-preview/production.py.new /opt/anylist-preview/production.py
  install -o root -g root -m 644 ops/preview/production-recovery.service /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable anylist-production-recovery.service
'
sudo cmp ops/preview/production.py /opt/anylist-preview/production.py
sudo python3 -I - <<'PY'
import sys
sys.path.insert(0, '/opt/anylist-preview')
import production as p
image = p.output(['docker', 'inspect', '--format', '{{.Image}}', p.container(p.active_slot())])
info = p.json.loads(p.output(['docker', 'image', 'inspect', image]))[0]
print('Running image heads', p.candidate_heads(info, image))
print('Database heads', p.current_database_heads())
PY
```

Compare both nonempty lists. If either is unknown, inspect the image head file
and the database service's PostgreSQL settings locally. Avoid printing the
expanded Compose configuration or container environment. After merging to main,
check the next release for `ANYLIST_PATH fast reason=match` and no backup phase.
An unapproved mismatch or failed lookup stops writes with a five-second stop bound, then
takes a durable uncompressed `pg_dump -Fc -Z 0` before starting the new image.
The controller holds the catalogue writer's lock during deployment and recovery.
A failed offline migration
restores the complete database and previous image. Writes during a failed
candidate's verification window can be lost. The data volume is outside the dump.

The Actions summary reports controller seconds and a separate runner-side
estimate from uncached public login GETs every 500 ms with a two-second timeout.
Sampling can miss short interruptions and includes network failures.
`offline_window` measures planned single-service replacement through readiness
or rollback, including the five-second stability check. Zero on a slot switch
means no planned stop. Use the independent samples to assess the 0-1s target.

## Phase 2 - verify the image

Publish the updated image via main while still in single-service mode. Check
that Docker probes the backend (including PostgreSQL) and frontend at one-second
intervals during startup for up to 180 seconds. For a newly created container,
the controller watches for the exact foreground `.venv/bin/python -m alembic upgrade head`
command from `entrypoint.sh`. Long upgrades have their own two-hour limit.
Docker can mark HTTP unhealthy during this phase. A restart or exit fails the
deployment. Once Alembic finishes, the normal 180-second readiness deadline
and five-second stability check apply. Keep the command and detector in sync.
Supervisor signals both services
in one group. Inspect startup timings and the slot protocol before proceeding.

```sh
sudo docker inspect -f '{{.State.Health.Status}} {{index .Config.Labels "org.anylist.slot_protocol"}}' anylist-app-1
sudo docker logs --tail 300 anylist-app-1 2>&1 | grep ANYLIST_STARTUP
```

Expect `healthy 1`. The current app must be pinned by digest.

## Phase 3 - enable blue and green once

Schedule one app restart. Keep deployments and public beta toggles idle.
Require Linux local storage for the lock, Docker Compose with `!reset` support,
and capacity for two HTTP processes and their database connections. The
`anylist` project must define `app` and `database` in the base Compose file,
with environment, restart policy, networks and persistent mounts on `app`.
Only image pins belong in the override. Caddy must share the app network,
use its persistent writable `/config` volume, and support SIGUSR1 file reloads.
The installer accepts one plain `reverse_proxy anylist-app:7330`,
`anylist-app-1:7330` or `app:7330` inside a standalone `anylist.win {` site.
Review custom proxy blocks separately before installation.

```sh
sudo docker compose version
sudo docker inspect -f '{{range $name, $_ := .NetworkSettings.Networks}}{{$name}} {{end}}' public-gateway anylist-app-1
sudo docker exec public-gateway caddy version
sudo cmp ops/preview/production.py /opt/anylist-preview/production.py
sudo cmp ops/preview/public_beta.py /opt/anylist-preview/public_beta.py
sudo python3 -I ops/production/enable-slots.py
sudo cat /opt/anylist/slots/active
curl -fsS -D - -o /dev/null "https://anylist.win/login?verify=$(date +%s)" |
  grep -Ei '^HTTP/|^x-anylist-(slot|version):'
```

Expect blue and the deployed SHA. The installer saves the original override and
Caddyfile under `/var/lib/anylist-production/before-slots`, installs
`compose.slots.yaml`, validates the merged services and recreates only blue.
It preserves the Caddyfile bind mount and beta block, replacing the production
proxy with `import /config/anylist-production.caddy`. It attempts to restore
the original configuration on failure. Inspect any retained backup before retrying.

Blue is `anylist-app-1` and green is `anylist-green-1`. Always load the base,
slots and image override in that order. Never run an unqualified Compose up.
The controller starts the inactive service on matching heads, or on an
explicitly marked online migration path, waits for stable HTTP and database
health, reloads Caddy, then atomically changes `slots/active`. Both slots mount
the directory read-only. Never replace `workers.lock` while either is running.
Linux releases the exclusive lock when the owner exits. Only the selected
process supervises readers and schedulers.

Schema changes may participate in blue-green only when every migration between
the live and candidate heads declares `online_migration = True` in its Alembic
module. This is a compatibility contract. The old application remains live
while the standby applies those migrations, so the migration must be additive
or otherwise safe for both application versions. Avoid long blocking locks.
Online rollback switches the application back and leaves committed DDL in place.
Unmarked, unknown, branched,
or failed migration checks use the existing dump-and-stop path. Do not mark a
destructive or incompatible migration online.
Cold recovery runs only on a selected boot outside handover, preserving sync
and playback state during warm promotion. The controller checks ownership and
the public slot and SHA twice around a ten-second drain before removing the old
service. Verify the next matching release switches to green, then back to blue.

Before replacing the live container, the controller retains its fingerprinted
`/_astro/` JS and CSS in the gateway's persistent `/config/anylist-public`
directory. It also retains the standby's bundle before switching, so rollback
preserves lazy imports. Caddy asks the active app first and serves a retained
file only on an asset 404. Each publish prunes files older than seven full days
and accepts up to 32 MiB of scripts and styles per bundle. This does not cache
HTML, API responses, or viewer data. Check both a previous release's chunk
URL and the current login page after changing the gateway.

```sh
sudo python3 -I - <<'PY'
import sys
sys.path.insert(0, '/opt/anylist-preview')
import production as p
slot = p.active_slot()
p.validate_slots()
p.wait_owner(slot)
p.verify_public(slot)
print('Verified', slot)
PY
sudo journalctl -u 'anylist-production-job-*' -n 300 --no-pager -o cat |
  grep -E '^ANYLIST_(PATH|PHASE|REVISION)'
```

Failures before switching remove only the candidate. After switching, recovery
reactivates the prior route and worker owner before retiring the candidate.
Retirement first asks Docker to stop the old slot gracefully with a bounded
30-second timeout, then removes it, so accepted long-running responses have a
chance to finish after the Caddy handoff.
Unmarked or incompatible schema changes still replace only the active service
offline. Failed rollback retains the root-only journal and any snapshot. Boot recovery and the next
deployment retry it automatically. For a manual retry run
`sudo python3 -I /opt/anylist-preview/production.py --recover`.
Never delete recovery state or restore an old snapshot over a healthy release.
After startup verification, ongoing monitoring remains a host responsibility.

## Catalogue sync on the VPS

**Historical patches only.** The installed copier was observed failing on
divergent beta and production identities. Sequence repair alone cannot
establish identity equivalence. Do not apply the historical patches or
advance a rejected checkpoint as a recovery measure. Follow the
[production gate](../vps-mirrors/delivery/README.md#production-gate) before
making any changes to that writer.

### Archived deployment procedure

The separately installed `anylist-production-catalogue-sync.service` copies explicit
IDs from beta. An interrupted run can commit rows before the final sequence reset.
`catalogue-sync.patch` streams COPY in 64 KiB blocks and repairs each affected
sequence in the same transaction as its merge. Publishing the app image does
not install this patch.

With the service idle, check and apply the reviewed patch on the VPS from a
Linux checkout of this repository:

```sh
sudo git -C /opt/anylist-production-mirror apply --check - < ops/production/catalogue-sync.patch
sudo git -C /opt/anylist-production-mirror apply - < ops/production/catalogue-sync.patch
```

Verify the next scheduled run with
`systemctl show anylist-production-catalogue-sync.service -p Result -p ExecMainStatus`.
Expect `Result=success` and `ExecMainStatus=0`. The patch preserves the existing
shared-ID mapping policy. It does not resolve conflicting assignments of the
same ID in the two databases.

If the identity stream reports `Identity namespace/kind mismatch`, apply
`catalogue-sync-identity-preflight.patch` after the main sync patch. It keeps
production's immutable entity kind, logs the staged identity count, and
advances the cursor so an ID collision cannot block unrelated
catalogue rows. The skipped rows remain in beta for operator review.
