import json
import os
from pathlib import Path
import pwd
import subprocess
import sys

sys.path.insert(0, "/opt/anylist-mirror-common")
from production_container import resolve_production_container

operator = pwd.getpwnam("ubuntu")
lab = Path(__file__).resolve().parent
runtime = lab.parent / "3.1.2-pg-replay-v1"
container = resolve_production_container()
names = ("TVDB_API_KEY",)
contents = subprocess.check_output(["docker", "inspect", "--format", "{{json .Config.Env}}", container])
configuration = dict(entry.split("=", 1) for entry in json.loads(contents))
if not all(configuration.get(name) for name in names):
    raise SystemExit("TVDB client configuration missing")
env = {name: configuration[name] for name in names}
env.update(HOME=operator.pw_dir, PATH="/usr/bin:/bin", PYTHONPATH=str(runtime / "repo/backend"),
           DATABASE_URL="postgresql+asyncpg://offline:offline@127.0.0.1:1/offline",
           SECRET_KEY="ephemeral-for-provider-read-only", PYTHONUNBUFFERED="1")
command = [str(runtime / "venv/bin/python")]
if "--check" in sys.argv:
    command.extend(["-c", 'import httpx; print("TVDB runtime ready")'])
else:
    command.append(str(lab / "capture.py"))
    command.extend(sys.argv[1:])
os.chdir(lab)
raise SystemExit(subprocess.run(command, env=env, timeout=3670, check=False, user=operator.pw_uid,
                                group=operator.pw_gid, extra_groups=[]).returncode)
