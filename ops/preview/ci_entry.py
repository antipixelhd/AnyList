#!/usr/bin/python3 -I
"""Restricted login shell for the Tailscale SSH deployment account.

Tailscale invokes the user's shell with -c and the raw remote command. Never
evaluate that string in a real shell, or trust SSH_ORIGINAL_COMMAND/environment.
"""
import os
import re
import shlex
import json
import subprocess
import sys

sys.path.insert(0, "/opt/anylist-preview")
from controller import load_slots, validate


def parse_command(shell_args, slots):
    if shell_args[:1] == ["-l"]:
        shell_args = shell_args[1:]
    if len(shell_args) != 2 or shell_args[0] != "-c":
        raise ValueError("Interactive login is disabled; use a preview command")
    command = shell_args[1]
    if len(command) > 4096:
        raise ValueError("Command too long")
    args = shlex.split(command)
    if len(args) == 3 and args[:2] == ["anylist", "deploy"] and re.fullmatch(r"[0-9a-f]{40}", args[2]):
        return ["production-deploy", args[2]]
    if len(args) not in (3, 4, 5) or args[0] != "preview":
        raise ValueError("Only preview operation branch [sha forced] is permitted")
    operation, branch = args[1:3]
    if len(args) == 4 and operation != "install-read-sidecar":
        raise ValueError("Unexpected arguments")
    sha, forced = args[3:] if len(args) == 5 else (args[3], "artifact") if len(args) == 4 else (None, "false")
    validate(slots, branch, operation, sha, "false" if operation == "install-read-sidecar" else forced)
    if operation not in {"deploy", "install-read-sidecar"} and len(args) != 3:
        raise ValueError("Unexpected arguments")
    return [operation, branch, sha, "artifact"] if operation == "install-read-sidecar" else args[1:]


def main(shell_args=None):
    if sys.stdin.isatty() or sys.stdout.isatty():
        raise ValueError("PTY sessions are disabled for preview CI")
    args = parse_command(sys.argv[1:] if shell_args is None else shell_args, load_slots())
    operation = args[0]
    if operation != "install-read-sidecar":
        return subprocess.run(
            ["/usr/bin/sudo", "-n", "/usr/bin/python3", "-I",
             "/opt/anylist-preview/gateway.py"],
            input=json.dumps(args), text=True, check=False,
        ).returncode
    request = json.dumps(args).encode() + b"\n" + sys.stdin.buffer.read()
    return subprocess.run(
        ["/usr/bin/sudo", "-n", "/usr/bin/python3", "-I",
         "/opt/anylist-preview/gateway.py"],
        input=request, check=False,
    ).returncode


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(f"Preview command refused: {error}", file=sys.stderr)
        sys.exit(1)
