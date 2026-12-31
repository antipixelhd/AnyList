#!/usr/bin/python3
"""Detach deployment lifetime from the runner/SSH connection; stream journald."""
import subprocess
import sys
import uuid
import re
import json
import os
import tempfile

sys.path.insert(0, "/opt/anylist-preview")
from controller import load_slots, validate


def main():
    if sys.argv[1:]:
        raise ValueError("Gateway arguments must be provided through stdin")
    try:
        request = sys.stdin.buffer.readline(8192)
        args = json.loads(request.decode())
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ValueError("Invalid gateway request")
    if (not isinstance(args, list) or not args or
            not all(isinstance(arg, str) and len(arg) <= 4096 for arg in args)):
        raise ValueError("Invalid gateway request")
    production = len(args) == 2 and args[0] == "production-deploy" and re.fullmatch(r"[0-9a-f]{40}", args[1])
    if len(args) not in (2, 4):
        raise ValueError("Invalid argument count")
    operation, branch = args[:2]
    sha, forced = args[2:] if len(args) == 4 else (None, "false")
    if not production:
        validate(load_slots(), branch, operation, sha, "false" if operation == "install-read-sidecar" else forced)
    artifact = None
    if operation == "install-read-sidecar":
        if len(args) != 4 or not re.fullmatch(r"[0-9a-f]{40}", sha) or forced not in {"artifact"}:
            raise ValueError("Invalid read-sidecar installation request")
        payload = sys.stdin.buffer.read()
        if not payload:
            raise ValueError("Read-sidecar artifact is missing")
        fd, artifact = tempfile.mkstemp(prefix="read-sidecar-", suffix=".bin", dir="/var/lib/anylist-preview")
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
            os.chmod(artifact, 0o644)
        except BaseException:
            os.unlink(artifact)
            raise
    if operation not in {"deploy", "install-read-sidecar"} and len(args) != 2:
        raise ValueError("Unexpected arguments")
    controller_args = args
    if operation == "install-read-sidecar":
        controller_args = [operation, branch, sha, artifact]
    unit = ("anylist-production-job-" if production else "anylist-preview-job-") + uuid.uuid4().hex
    # No timeout/RuntimeMaxSec. Losing SSH or cancelling a runner cannot kill a migration.
    job = subprocess.Popen(["systemd-run", "--wait", "--unit", unit,
                            "--property=Type=exec", "/usr/bin/python3", "-I", "-u",
                            "/opt/anylist-preview/production.py" if production else
                            "/opt/anylist-preview/controller.py", *(args[1:] if production else controller_args)])
    logs = subprocess.Popen(["journalctl", "--follow", "--unit", unit, "--output=cat", "--since=now"])
    try:
        code = job.wait()
    finally:
        logs.terminate()
        logs.wait()
    # Replay full job output so short jobs/final lines are never lost in journal follow races.
    subprocess.run(["journalctl", "--unit", unit, "--output=cat", "--no-pager"], check=True)
    if artifact:
        os.unlink(artifact)
    return code


if __name__ == "__main__":
    sys.exit(main())
