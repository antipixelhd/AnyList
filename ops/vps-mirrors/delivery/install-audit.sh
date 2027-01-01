#!/bin/bash
# Compare against the reviewed archive, never accept installed changes as the baseline.
set -euo pipefail
cd "$(dirname "$0")"
install -m 644 receipts.py /opt/anylist-delivery/receipts.py
install -m 644 anylist-receipt-audit.service /etc/systemd/system/
install -m 644 verify.py /opt/anylist-delivery/verify.py
install -m 644 anylist-delivery-audit.{service,timer} /etc/systemd/system/
python3 -IB - <<'PY'
import hashlib,json
from pathlib import Path
units=Path('/etc/systemd/system')
files={units/p.name:p for pattern in ('*.timer','*.service') for p in Path.cwd().glob(pattern)}
files.update({
    units/'anylist-mirror-tvdb-capture.service.d/delivery.conf':Path('tvdb-capture.conf'),
    units/'anylist-feed@tvdb.titles.service.d/delivery.conf':Path('tvdb-publisher.conf'),
    units/'anylist-igdb-impact.service.d/private.conf':Path('impact-private.conf'),
    Path('/opt/anylist-delivery/impact_subscriber.py'):Path('impact_subscriber.py'),
    Path('/opt/anylist-igdb-local-323/impact_publish.py'):Path('../installed/anylist-igdb-local-323/impact_publish.py'),
    Path('/opt/anylist-delivery/receipts.py'):Path('receipts.py'),
    units/'anylist-mirrors.slice':Path('../systemd/anylist-mirrors.slice'),
    units/'anylist-igdb-media.service.d/delivery.conf':Path('delivery.conf'),
    units/'anylist-preview-beta-backend.service.d/delivery.conf':Path('delivery.conf'),
    units/'anylist-igdb-inbox.service.d/release.conf':Path('receiver.conf'),
    units/'anylist-igdb-local.service.d/release.conf':Path('overlay.conf'),
    Path('/etc/anylist-delivery/beta.conf'):Path('beta.conf'),
    Path('/opt/anylist-preview/public_beta.py'):Path('../../preview/public_beta.py'),
    Path('/opt/anylist-delivery/verify.py'):Path('verify.py'),
    Path('/opt/anylist-mirror-tvmaze-v1/guard.py'):Path('../tvmaze/guard.py'),
    Path('/opt/anylist-mirror-tvmaze-v1/callers.sha256'):Path('../tvmaze/callers.sha256'),
})
expected={str(dest):hashlib.sha256(src.read_bytes()).hexdigest() for dest,src in files.items()}
Path('/opt/anylist-delivery/installed.json').write_text(json.dumps(expected,sort_keys=True))
PY
systemctl daemon-reload
systemctl enable --now anylist-delivery-audit.timer
systemctl start anylist-delivery-audit.service
