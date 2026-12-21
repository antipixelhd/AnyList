"""One-time root installation from a reviewed Linux checkout."""
import fcntl
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, '/opt/anylist-preview')
import production as deploy
import public_beta as gateway


def gateway_config(original):
    # Edit only a plain proxy inside the top-level production site.
    sites = list(re.finditer(r'(?ms)^anylist\.win[ \t]*\{[ \t]*\n(.*?)^\}', original))
    if len(sites) != 1:
        raise RuntimeError('Expected one anylist.win site')
    site = sites[0]
    pattern = r'(?m)^([ \t]*)reverse_proxy[ \t]+(?:anylist-app(?:-1)?|app):7330[ \t]*$'
    updated, count = re.subn(pattern, r'\1import /config/anylist-production.caddy', site[1])
    if count != 1:
        raise RuntimeError('Review the production proxy layout before enabling slots')
    return original[:site.start(1)] + updated + original[site.end(1):]


def install():
    root, state, control = deploy.ROOT, deploy.STATE, deploy.CONTROL
    overlay = root / 'compose.slots.yaml'
    pins = root / 'compose.override.yaml'
    backup = state / 'before-slots'
    if any(path.exists() for path in (overlay, control, backup, state / 'transaction.json')):
        raise RuntimeError('Existing slot installation, backup or unfinished deployment')
    live = json.loads(deploy.output(['docker', 'inspect', deploy.container('blue')]))[0]
    if (live['Config'].get('Labels') or {}).get('org.anylist.slot_protocol') != '1':
        raise RuntimeError('Deploy the slot-capable image in single mode first')
    image = live['Config']['Image']
    if not re.fullmatch(re.escape(deploy.IMAGE) + r'@sha256:[0-9a-f]{64}', image):
        raise RuntimeError('Expected a pinned production digest')
    original = gateway.CADDYFILE.read_text()
    updated = gateway_config(original)
    backup.mkdir(mode=0o700)
    deploy.atomic(backup / 'compose.override.yaml', pins.read_text())
    deploy.atomic(backup / 'Caddyfile', original)
    gateway_written = False
    recreated = False
    try:
        control.mkdir(mode=0o755)
        control.chmod(0o755)
        deploy.atomic(control / 'workers.lock', '', 0o644)
        deploy.atomic(control / 'active', 'blue', 0o644)
        deploy.atomic(overlay, Path(__file__).with_name('compose.slots.yaml').read_text())
        deploy.atomic(pins, json.dumps({'services': {name: {'image': image} for name in deploy.SLOTS.values()}}))
        deploy.validate_slots()
        deploy.route('blue')
        gateway.validate(updated)
        recreated = True
        deploy.start(image, 'blue')
        gateway.write_config(updated)
        gateway_written = True
        gateway.reload_gateway()
        deploy.verify_public('blue')
    except BaseException:
        if gateway_written:
            gateway.write_config(original)
            gateway.reload_gateway()
        deploy.atomic(pins, (backup / 'compose.override.yaml').read_text())
        overlay.unlink(missing_ok=True)
        for name in ('workers.lock', 'active'):
            (control / name).unlink(missing_ok=True)
        if control.exists():
            control.rmdir()
        if recreated:
            deploy.start(image)
        raise
    print('Blue is healthy, owns workers and serves public traffic')


if __name__ == '__main__':
    os.umask(0o077)
    with (deploy.STATE / 'deploy.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        install()
