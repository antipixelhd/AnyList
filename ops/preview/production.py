#!/usr/bin/python3
"""Root-owned, fixed-target production transaction; never accepts Docker options."""
try:
    import fcntl
except ImportError:  # Windows syntax/test environments
    fcntl = None
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path('/opt/anylist')
STATE = Path('/var/lib/anylist-production')
IMAGE = 'ghcr.io/antipixelhd/anylist'
SLOTS = {'blue': 'app', 'green': 'green'}
CONTROL = ROOT / 'slots'


@contextmanager
def phase(name):
    started = time.monotonic()
    try:
        yield
    finally:
        print(f'ANYLIST_PHASE {name} seconds={time.monotonic() - started:.3f}', flush=True)


def active_slot():
    if not (ROOT / 'compose.slots.yaml').exists():
        if (CONTROL / 'active').exists():
            raise DeploymentError('Missing production slot configuration')
        return None
    slot = (CONTROL / 'active').read_text().strip()
    if slot not in SLOTS:
        raise DeploymentError('Invalid production slot state')
    return slot


def compose(slot):
    if not slot:
        return COMPOSE
    # Image pins must be merged after the inherited service definition.
    return COMPOSE[:-2] + ['-f', str(ROOT / 'compose.slots.yaml')] + COMPOSE[-2:]


def service(slot):
    return SLOTS[slot] if slot else 'app'


def container(slot):
    return 'anylist-' + service(slot) + '-1'


COMPOSE = ['docker', 'compose', '--project-directory', str(ROOT), '--env-file',
           str(ROOT / '.env.production'), '-f', str(ROOT / 'compose.yaml'),
           '-f', str(ROOT / 'compose.override.yaml')]


class DeploymentError(RuntimeError):
    """Safe deployment outcome suitable for a public notification topic."""


def notify(success, message):
    topic_url = os.environ.get('ANYLIST_NTFY_URL', '').strip()
    if not topic_url:
        return
    parsed = urllib.parse.urlsplit(topic_url)
    if parsed.scheme != 'https' or not parsed.netloc:
        print('WARNING: ANYLIST_NTFY_URL must be an HTTPS URL', file=sys.stderr, flush=True)
        return
    headers = {
        'Title': 'AnyList deployed' if success else 'AnyList deployment failed',
        'Tags': 'white_check_mark' if success else 'warning',
        'Priority': 'default' if success else 'high',
    }
    token = os.environ.get('ANYLIST_NTFY_TOKEN', '').strip()
    if token:
        headers['Authorization'] = 'Bearer ' + token
    request = urllib.request.Request(topic_url, data=message.encode(), method='POST', headers=headers)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                response.read()
            return
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt < 2:
                time.sleep(attempt + 1)
    print('WARNING: ntfy notification failed after three attempts', file=sys.stderr, flush=True)


def run(args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def output(args):
    return run(args, stdout=subprocess.PIPE, text=True).stdout.strip()


def atomic(path, value, mode=0o600):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(value)
    os.chmod(temporary, mode)
    with temporary.open('rb') as handle:
        os.fsync(handle.fileno())
    temporary.replace(path)
    directory = os.open(str(path.parent), os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def select(image, slot=None):
    path = ROOT / 'compose.override.yaml'
    services = {'app': {'image': image}}
    if slot:
        # Provisioning converts the controller-owned override to JSON (valid YAML).
        services = json.loads(path.read_text())['services']
        services[service(slot)] = {'image': image}
    atomic(path, json.dumps({'services': services}))


def migrating(container):
    # Match the entrypoint's foreground command only. Never log process arguments.
    processes = output(['docker', 'top', container, '-eo', 'pid,args'])
    return any(line.split()[1:] == ['.venv/bin/python', '-m', 'alembic', 'upgrade', 'head']
               for line in processes.splitlines())


def healthy(container, timeout=180, *, new_container=False, migration_timeout=7200):
    started = time.monotonic()
    deadline = started + timeout
    migration_started = None
    migrated = False
    stable_since = None
    while (now := time.monotonic()) < deadline or migration_started is not None:
        info = json.loads(output(['docker', 'inspect', container]))[0]
        status = info['State']
        if status['Status'] in ('exited', 'dead', 'restarting') or (new_container and info.get('RestartCount')):
            raise RuntimeError('AnyList container failed its health check')
        ready = status.get('Health', {}).get('Status') == 'healthy'
        # Docker's HTTP probe goes unhealthy during large transactional DDL.
        # Only a running Alembic upgrade can extend the normal startup budget.
        if new_container and not migrated and (migration_started is not None or
                                               (not ready and now - started >= 30)):
            if migrating(container):
                if migration_started is None:
                    migration_started = now
                    print('ANYLIST_REVISION waiting_for_migration', flush=True)
                if now - migration_started >= migration_timeout:
                    raise RuntimeError('AnyList database migration timed out')
                stable_since = None
                time.sleep(5)
                continue
            if migration_started is not None:
                print(f'ANYLIST_PHASE migration_wait seconds={now - migration_started:.3f}', flush=True)
                migrated = True
                migration_started = None
                # The next scheduled Docker probe can be up to 15 seconds away.
                deadline = now + timeout
        if not migrated and status.get('Health', {}).get('Status') == 'unhealthy':
            raise RuntimeError('AnyList container failed its health check')
        if ready:
            ready = subprocess.run(['docker', 'exec', container, 'curl', '-fsS', '--max-time',
                                    '5', '-o', '/dev/null', 'http://127.0.0.1:7330/'],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
        if ready:
            stable_since = stable_since or time.monotonic()
            if time.monotonic() - stable_since >= 5:
                return
        else:
            stable_since = None
        time.sleep(1)
    raise RuntimeError('AnyList health check timed out')


def _heads(value):
    if not isinstance(value, str):
        return None
    parts = [part.strip() for line in value.strip().splitlines() for part in line.split(',')]
    if not parts or not all(re.fullmatch(r'[A-Za-z0-9_]+', part) for part in parts):
        return None
    return sorted(set(parts))


def candidate_heads(info, image):
    labels = info.get("Config", {}).get("Labels") or info.get("Labels") or {}
    heads = _heads(labels.get("org.anylist.alembic_heads"))
    if heads or labels.get("org.anylist.alembic_heads"):
        return heads
    # Older images have no OCI label. Reading the image file is offline and
    # leaves the live container untouched. Any failure deliberately means
    # unknown, which selects the backup-safe deployment path.
    try:
        return _heads(output(["docker", "run", "--rm", "--entrypoint", "cat", image,
                              "/app/backend/.alembic-heads"]))
    except Exception as error:
        print('ANYLIST_REVISION candidate_file_failed=' + type(error).__name__, flush=True)
        return None


def online_migration_safe(image, current, target):
    """Require every new migration to opt into the online contract.

    The checker runs from the candidate image so the VPS never trusts a
    migration list supplied by CI. An unmarked, malformed, or unavailable
    checker deliberately falls back to the existing backup/offline path.
    """
    if not current or not target or current == target:
        return False
    try:
        run([
            'docker', 'run', '--rm', '--pull', 'never',
            '--entrypoint', '/app/backend/.venv/bin/python', image,
            '/app/backend/check_migrations.py', '--check-online',
            ','.join(current), ','.join(target),
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as error:
        print('ANYLIST_REVISION online_check_failed=' + type(error).__name__, flush=True)
        return False
    return True


def current_database_heads():
    try:
        value = output(['docker', 'exec', database(), 'sh', '-ec',
                        'exec psql -U "${POSTGRES_USER:-postgres}" -d "$POSTGRES_DB" -At -c '
                        '"SELECT version_num FROM alembic_version"'])
    except Exception as error:
        print('ANYLIST_REVISION database_query_failed=' + type(error).__name__, flush=True)
        return None
    return _heads(value)


def database():
    # Database values stay inside the existing container, never enter CI output.
    return output(compose(active_slot()) + ['ps', '-q', 'database'])


def wait_owner(slot, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        probe = subprocess.run(['docker', 'exec', container(slot), 'sh', '-ec',
                                'curl -fs --max-time 3 -o /dev/null '
                                '"http://127.0.0.1:${BACKEND_PORT:-7331}/health?workers=true"'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if probe.returncode == 0:
            return
        time.sleep(.5)
    raise RuntimeError('Worker handover timed out')


def validate_slots():
    # Keep expanded secrets in memory. Reject overrides that would start a
    # second primary without the shared lease or with different persistent data.
    services = json.loads(output(compose('blue') + ['config', '--format', 'json']))['services']
    for slot, name in SLOTS.items():
        spec = services[name]
        mounts = {v['target']: v for v in spec.get('volumes', [])}
        control = mounts.get('/run/anylist', {})
        if (spec.get('environment', {}).get('ANYLIST_SLOT') != slot
                or control.get('source') != str(CONTROL) or not control.get('read_only')
                or spec.get('container_name', container(slot)) != container(slot)
                or (slot == 'green' and spec.get('ports'))):
            raise DeploymentError('Invalid production slot configuration')
    for key in ('volumes', 'networks'):
        if services['app'].get(key) != services['green'].get(key):
            raise DeploymentError('Production slot storage or network mismatch')


def check_slot(slot):
    # Refuse overlap with an old or misconfigured image that ignores standby.
    identity = output(['docker', 'exec', container(slot), 'sh', '-ec',
                       'test -r /run/anylist/workers.lock && '
                       'printenv ANYLIST_SLOT'])
    if identity != slot:
        raise RuntimeError('Incorrect slot identity')


def start(image, slot=None, standby=False):
    with phase('recreate'):
        select(image, slot)
        run(compose(slot) + ['up', '-d', '--no-deps', '--pull', 'never', '--force-recreate', service(slot)])
    with phase('readiness'):
        healthy(container(slot), new_container=True)
        if slot:
            check_slot(slot)
            if not standby:
                wait_owner(slot)


def public_bundle(source):
    """Rebuild the archive from regular, fingerprinted public scripts/styles only."""
    bundle = io.BytesIO()
    limit = 32 * 1024 * 1024
    with tarfile.open(fileobj=source, mode='r|') as files, tarfile.open(fileobj=bundle, mode='w') as dest:
        for item in files:
            if not item.isfile() or not re.fullmatch(
                    r'_astro/[a-zA-Z0-9._-]+\.[a-zA-Z0-9_-]{8}\.(?:js|css)', item.name):
                continue
            limit -= item.size
            if item.size < 0 or limit < 0:
                raise DeploymentError('Public build assets exceed the retention budget')
            # Never extract an application-supplied tar header into the gateway.
            clean = tarfile.TarInfo(item.name)
            clean.size = item.size
            dest.addfile(clean, files.extractfile(item))
        if not dest.members:
            raise DeploymentError('No fingerprinted public build assets found')
    return bundle.getvalue()


def publish_bundle(bundle):
    # Stage on the same filesystem so readers never see a partially written file.
    run(['docker', 'exec', '-i', 'public-gateway', 'sh', '-ec',
         'mkdir -p /config/anylist-public/_astro; cd /config/anylist-public; '
         'tmp=$(mktemp -d /config/anylist-stage.XXXXXX); '
         'trap \'rm -rf "$tmp"\' EXIT; '
         'tar -xmo -C "$tmp" -f -; mv -f "$tmp"/_astro/* _astro/; '
         'find _astro -type f -mtime +7 -delete'], input=bundle)


def retain_assets(slot):
    with subprocess.Popen(['docker', 'cp', container(slot) + ':/app/frontend/dist/client/_astro', '-'],
                          stdout=subprocess.PIPE) as copy:
        bundle = public_bundle(copy.stdout)
        # Consume any remaining end-of-archive padding before waiting for docker.
        while copy.stdout.read(65536):
            pass
        if copy.wait():
            raise DeploymentError('Could not retain previous public build assets')
    publish_bundle(bundle)


def gateway_route(slot):
    # Keep the active app's compression, ETags and cache policy on every hit.
    upstream = container(slot) + ':7330'
    return f"""reverse_proxy /_astro/* {upstream} {{
    @missing status 404
    handle_response @missing {{
        file_server {{
            root /config/anylist-public
        }}
    }}
}}
reverse_proxy {upstream}
"""


def route(slot):
    # Imported separately from the file-mounted Caddyfile and beta gate.
    upstream = gateway_route(slot)
    run(['docker', 'exec', '-i', 'public-gateway', 'sh', '-ec',
         'cat > /config/anylist-production.tmp && '
         'mv /config/anylist-production.tmp /config/anylist-production.caddy && '
         'caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile'],
        input=upstream, text=True, stdout=subprocess.DEVNULL)
    run(['docker', 'kill', '--signal=USR1', 'public-gateway'], stdout=subprocess.DEVNULL)


def verify_public(slot, sha=None):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        request = urllib.request.Request('https://anylist.win/login?deploy=' + str(time.time_ns()),
                                         headers={'Cache-Control': 'no-cache', 'User-Agent': 'AnyList-Deploy-Check/1.0'})
        try:
            with urllib.request.urlopen(request, timeout=4) as response:
                if (response.status == 200 and response.headers.get('X-AnyList-Slot') == slot
                        and (not sha or response.headers.get('X-AnyList-Version') == sha)):
                    return
        except OSError:
            pass
        time.sleep(.5)
    raise RuntimeError('Public slot verification failed')


def retire(slot):
    # Caddy reloads gracefully, so let already accepted requests finish before
    # removing the old container. A bounded stop is safer than ``rm -s -f``
    # which can terminate a long response immediately after cutover.
    run(compose(slot) + ['stop', '-t', '30', service(slot)])
    run(compose(slot) + ['rm', '-f', service(slot)])


def promote(transaction, digest):
    old, new = transaction['slot'], transaction['standby']
    atomic(CONTROL / 'handover', '1', 0o644)
    if transaction.get('online_migration'):
        atomic(CONTROL / 'online-migration', new, 0o644)
    start(digest, new, standby=True)
    # A rollback can also strand a tab that already loaded candidate HTML.
    retain_assets(new)
    transaction['switching'] = True
    atomic(STATE / 'transaction.json', json.dumps(transaction))
    with phase('cutover'):
        route(new)
        atomic(CONTROL / 'active', new, 0o644)
    with phase('worker_transfer'):
        wait_owner(new)
    with phase('public_verification'):
        verify_public(new, transaction['sha'])
    with phase('drain'):
        time.sleep(10)
        wait_owner(new)
        verify_public(new, transaction['sha'])
        retire(old)
    (CONTROL / 'handover').unlink(missing_ok=True)
    (CONTROL / 'online-migration').unlink(missing_ok=True)


def rollback_slot(transaction):
    old, new = transaction['slot'], transaction['standby']
    if transaction.get('switching'):
        # The old service may already have been removed before a host crash.
        run(compose(old) + ['up', '-d', '--no-deps', '--no-recreate', '--pull', 'never', service(old)])
        healthy(container(old))
        route(old)
        atomic(CONTROL / 'active', old, 0o644)
    # Closing the candidate releases its lease even if its event loop is wedged.
    retire(new)
    if transaction.get('switching'):
        wait_owner(old)
        verify_public(old)
    (CONTROL / 'handover').unlink(missing_ok=True)
    (CONTROL / 'online-migration').unlink(missing_ok=True)
    cleanup()


def cleanup():
    (STATE / 'transaction.json').unlink(missing_ok=True)
    (STATE / 'database.dump').unlink(missing_ok=True)
    (CONTROL / 'handover').unlink(missing_ok=True)
    (CONTROL / 'online-migration').unlink(missing_ok=True)
    subprocess.run(['docker', 'image', 'rm', 'anylist-rollback:previous'],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def discard(image):
    info = json.loads(output(['docker', 'image', 'inspect', image]))[0]
    tags = [tag for tag in info.get('RepoTags', []) if tag.startswith(IMAGE + ':')]
    if tags:
        subprocess.run(['docker', 'image', 'rm', *tags], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(['docker', 'image', 'rm', image], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def recover(transaction):
    if transaction.get('standby'):
        return rollback_slot(transaction)
    slot = transaction.get('slot')
    print('Restoring previous AnyList image and database', flush=True)
    run(compose(slot) + ['stop', service(slot)])
    if transaction['restore_database']:
        with (STATE / 'database.dump').open('rb') as backup:
            run(['docker', 'exec', '-i', database(), 'sh', '-ec',
                 'case "$POSTGRES_DB" in postgres|template0|template1|"") exit 1;; esac; '
                 'dropdb --force --if-exists -U "${POSTGRES_USER:-postgres}" "$POSTGRES_DB"; '
                 'createdb -U "${POSTGRES_USER:-postgres}" -O "${POSTGRES_USER:-postgres}" "$POSTGRES_DB"; '
                 'exec pg_restore --exit-on-error --no-owner '
                 '-U "${POSTGRES_USER:-postgres}" -d "$POSTGRES_DB"'], stdin=backup)
    if slot:
        start(transaction['previous'], slot)
        verify_public(slot)
    else:
        start(transaction['previous'])
    cleanup()
    print('Rollback healthy', flush=True)


def deploy(sha):
    with phase('total'):
        return _deploy(sha)


def _deploy(sha):
    if not re.fullmatch(r'[0-9a-f]{40}', sha):
        raise ValueError('Expected a main commit SHA')
    pending = STATE / 'transaction.json'
    if pending.exists():
        recover(json.loads(pending.read_text()))
    head = output(['git', 'ls-remote', 'https://github.com/antipixelhd/AnyList.git', 'refs/heads/main']).split()[0]
    if head != sha:
        print('Superseded main commit; skipping deployment', flush=True)
        return False
    candidate = IMAGE + ':sha-' + sha
    slot = active_slot()
    if slot:
        validate_slots()
        check_slot(slot)
        inactive = 'green' if slot == 'blue' else 'blue'
        if output(compose(slot) + ['ps', '--status', 'running', '-q', service(inactive)]):
            raise DeploymentError('Unexpected running inactive slot. Inspect production before deploying.')
    with phase('image_prep'):
        run(['docker', 'pull', candidate])
        info = json.loads(output(['docker', 'image', 'inspect', candidate]))[0]
        if 'APP_VERSION=' + sha not in info['Config'].get('Env', []):
            raise RuntimeError('Published image does not match the requested commit')
        digest = next(item for item in info['RepoDigests'] if item.startswith(IMAGE + '@sha256:'))
        current = json.loads(output(['docker', 'inspect', container(slot)]))[0]
        if slot:
            for image in (current, info):
                if (image['Config'].get('Labels') or {}).get('org.anylist.slot_protocol') != '1':
                    raise DeploymentError('Production slot support is required on both images')
        old = current['Image']
    if old == info['Id']:
        healthy(container(slot))
        if slot:
            wait_owner(slot)
            verify_public(slot, sha)
        select(digest, slot)
        print('Requested image is already healthy', flush=True)
        return True
    if slot:
        with phase('retain_assets'):
            retain_assets(slot)
    run(['docker', 'image', 'tag', old, 'anylist-rollback:previous'])
    transaction = {'previous': old, 'restore_database': False, 'sha': sha, 'slot': slot}
    with phase('revision_check'):
        wanted = candidate_heads(info, digest)
        live = current_database_heads()
    if not wanted or not live:
        reason = 'unknown_' + '_'.join(key for key, heads in [('candidate', wanted), ('database', live)] if not heads)
    else:
        reason = 'match' if wanted == live else 'mismatch'
    fast = reason == 'match'
    online_migration = bool(slot and not fast and online_migration_safe(digest, live, wanted))
    path = ('blue_green' if slot else 'fast') if fast else ('blue_green_online' if online_migration else 'backup')
    print(f'ANYLIST_PATH {path} reason={reason} candidate={wanted} live={live}', flush=True)
    if slot and (fast or online_migration):
        transaction['standby'] = inactive
        transaction['online_migration'] = online_migration
    atomic(pending, json.dumps(transaction))
    offline = None
    try:
        if transaction.get('standby'):
            promote(transaction, digest)
        else:
            offline = time.monotonic()
            if not fast and not online_migration:
                with phase('stop'):
                    run(compose(slot) + ['stop', '-t', '5', service(slot)])
                with phase('backup'):
                    with (STATE / 'database.dump').open('wb') as backup:
                        os.chmod(backup.name, 0o600)
                        run(['docker', 'exec', database(), 'sh', '-ec',
                             'exec pg_dump -Fc -Z 0 -U "${POSTGRES_USER:-postgres}" -d "$POSTGRES_DB"'], stdout=backup)
                        backup.flush()
                        os.fsync(backup.fileno())
                    transaction['restore_database'] = True
                    atomic(pending, json.dumps(transaction))
            if slot:
                start(digest, slot)
                verify_public(slot, sha)
            else:
                start(digest)
    except Exception as failure:
        try:
            recover(transaction)
        except Exception as rollback_failure:
            raise DeploymentError('Deployment ' + sha[:12] +
                                  ' failed and rollback failed. Operator action is required.') from rollback_failure
        raise DeploymentError('Deployment ' + sha[:12] +
                              ' failed. Previous image and database are restored and healthy.') from failure
    finally:
        elapsed = time.monotonic() - offline if offline is not None else 0
        print(f'ANYLIST_PHASE offline_window seconds={elapsed:.3f}', flush=True)
    cleanup()
    # Never prune shared VPS images or force removal of an image used elsewhere.
    discard(old)
    print('AnyList deployed and healthy; previous image discarded if unused', flush=True)
    return True


def main():
    os.umask(0o077)
    STATE.mkdir(mode=0o700, exist_ok=True)
    with (STATE / 'deploy.lock').open('w') as lock, (STATE / 'catalogue-sync.lock').open('a') as sync:
        if fcntl is None:
            raise RuntimeError('This controller requires Linux file locking')
        fcntl.flock(lock, fcntl.LOCK_EX)
        # The independent catalogue writer must not race a snapshot or pg_restore.
        fcntl.flock(sync, fcntl.LOCK_EX)
        print('ANYLIST_DEPLOYMENT_CONTROLLER_STARTED', flush=True)
        if not (ROOT / 'compose.override.yaml').exists():
            raise DeploymentError('Missing immutable production image pins')
        if sys.argv[1:] == ['--recover']:
            pending = STATE / 'transaction.json'
            if pending.exists():
                recover(json.loads(pending.read_text()))
                notify(False, 'Interrupted deployment rolled back. Previous image and database are healthy.')
        elif len(sys.argv) == 2:
            if deploy(sys.argv[1]):
                notify(True, 'Production AnyList ' + sys.argv[1][:12] + ' deployed and healthy.')
        else:
            raise ValueError('Expected one commit SHA')


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        notify(False, str(error) if isinstance(error, DeploymentError) else
               'Production AnyList deployment failed. Check VPS deployment logs for details.')
        raise
