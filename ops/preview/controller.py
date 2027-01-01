#!/usr/bin/python3
"""Installed, root-owned preview controller. Application code runs unprivileged.

No imports from slot checkouts. Fixed paths and validated configuration bound all
privileged operations to preview resources. See README.md for bootstrap/trust model.
"""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from urllib.request import urlopen

INSTALL = Path("/opt/anylist-preview")
ROOT = Path("/srv/anylist-preview")
ETC = Path("/etc/anylist-preview")
STATE = Path("/var/lib/anylist-preview")
REPOSITORY = "https://github.com/antipixelhd/AnyList.git"
OPERATIONS = {"status", "restart", "redeploy", "reset-db-from-beta", "recreate-preview", "provision", "sync-config",
              "public-beta-on", "public-beta-off", "public-beta-status"}
READ_SIDECAR_OPERATIONS = {"install-read-sidecar"}
DEPENDENCIES = {"backend": ["backend/pyproject.toml", "backend/uv.lock"],
                "frontend": ["frontend/package.json", "frontend/package-lock.json"]}
MIGRATION_DUMP = re.compile(r"beta-[0-9]{8}T[0-9]{6}Z-[a-z0-9_]{8}\.dump")


class Refused(RuntimeError):
    pass


def load_slots(path=INSTALL / "slots.json"):
    slots = json.loads(path.read_text())
    databases, ports = set(), set()
    for name, slot in slots.items():
        if name != "beta" and not re.fullmatch(r"development-[1-9][0-9]*", name):
            raise Refused("Invalid configured branch")
        if slot["persistent"] is not (name == "beta"):
            raise Refused("Only beta may be persistent; beta must be persistent")
        expected = "anylist_preview_" + name.replace("-", "_")
        if slot["database"] != expected or expected in databases:
            raise Refused("Invalid preview database mapping")
        databases.add(expected)
        for field in ("frontend_port", "backend_port"):
            port = slot[field]
            if type(port) is not int or not 1024 <= port <= 65535 or port in ports:
                raise Refused("Invalid or duplicate port")
            ports.add(port)
        read_port = slot.get("read_port", 8200 + (slot["frontend_port"] - 8000))
        if type(read_port) is not int or not 1024 <= read_port <= 65535 or read_port in ports:
            raise Refused("Invalid or duplicate read-sidecar port")
        ports.add(read_port)
    if "beta" not in slots:
        raise Refused("Missing beta")
    return slots


def validate(slots, branch, operation, sha=None, forced="false"):
    if branch not in slots:
        raise Refused("Unknown preview branch")
    if operation not in OPERATIONS | READ_SIDECAR_OPERATIONS | {"deploy"}:
        raise Refused("Unknown operation")
    if operation == "reset-db-from-beta" and slots[branch]["persistent"]:
        raise Refused("REFUSED: beta database reset is forbidden")
    if operation == "sync-config" and branch != "beta":
        raise Refused("Configuration additions must come from beta")
    if operation.startswith("public-beta-") and branch != "beta":
        raise Refused("Public access controls are only available for beta")
    if operation == "deploy" and not re.fullmatch(r"[0-9a-f]{40}", sha or ""):
        raise Refused("An exact 40-character commit SHA is required")
    if operation == "install-read-sidecar" and not re.fullmatch(r"[0-9a-f]{40}", sha or ""):
        raise Refused("An exact 40-character commit SHA is required")
    if forced not in {"true", "false"}:
        raise Refused("Invalid forced-push flag")


def reset_required(persistent, forced, non_fast_forward, compatible, recreate=False):
    return not persistent and (forced or non_fast_forward or not compatible or recreate)


def dependency_digest(checkout, component):
    digest = hashlib.sha256()
    for name in DEPENDENCIES[component]:
        digest.update(name.encode())
        digest.update((checkout / name).read_bytes())
    return digest.hexdigest()


def run(args, *, capture=False, check=True, **kwargs):
    result = subprocess.run([str(arg) for arg in args], check=check, text=True,
                            stdout=subprocess.PIPE if capture else None, **kwargs)
    return result.stdout.strip() if capture else result.returncode


@contextlib.contextmanager
def lock(name):
    import fcntl
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (STATE / (name + ".lock")).open("a") as stream:
        print(f"Waiting for {name} lock", flush=True)
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


class Preview:
    def __init__(self, branch, slots):
        self.branch, self.slots = branch, slots
        self.slot = slots[branch]
        self.user = "anylist-" + branch
        self.role = self.slot["database"]
        self.home = ROOT / branch
        self.checkout = self.home / "checkout"
        self.state = STATE / branch
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)

    def env(self):
        values = {}
        # Generated files use simple KEY=value, no shell evaluation/interpolation.
        environment = ETC / (self.branch + ".env")
        if environment.exists():
            for line in environment.read_text().splitlines():
                if line and not line.startswith("#"):
                    key, value = line.split("=", 1)
                    values[key] = value
        defaults = {
            "RUST_READ_SIDECAR": "0",
            "RUST_READ_HOST": "127.0.0.1",
            "RUST_READ_PORT": str(self.slot.get("read_port", 8201)),
            "RUST_READ_RAM_BUDGET_MB": "64",
            "UPSTREAM_FRONTEND_URL": f"http://127.0.0.1:{self.slot['frontend_port']}",
            "UPSTREAM_BACKEND_URL": f"http://127.0.0.1:{self.slot['backend_port']}",
        }
        home = getattr(self, "home", ROOT / self.branch)
        return {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(home),
                "UV_PROJECT_ENVIRONMENT": str(home / ".venv"),
                "UV_PYTHON": "3.13", "GIT_TERMINAL_PROMPT": "0", **defaults, **values}

    def app(self, args, *, directory="backend", capture=False, check=True, env=None, **kwargs):
        # root never executes branch-controlled packages/scripts or sources .env.
        return run(["/usr/sbin/runuser", "-u", self.user, "--", *args],
                   cwd=self.checkout / directory, env=env or self.env(),
                   capture=capture, check=check, **kwargs)

    def git(self, *args, capture=True, check=True):
        return self.app(["git", "-c", "core.hooksPath=/dev/null", *args],
                        directory=".", capture=capture, check=check,
                        env={"PATH": "/usr/bin:/bin", "HOME": str(self.home),
                             "GIT_TERMINAL_PROMPT": "0"})

    def fetch(self):
        self.git("fetch", "--no-tags", REPOSITORY,
                 f"+refs/heads/{self.branch}:refs/remotes/origin/{self.branch}")
        return self.git("rev-parse", f"refs/remotes/origin/{self.branch}")

    def services(self, action):
        units = [f"anylist-preview-{self.branch}-{part}.service" for part in ("backend", "frontend")]
        sidecar = Path("/etc/systemd/system") / f"anylist-preview-{self.branch}-read-sidecar.service"
        if sidecar.exists():
            units.append(sidecar.name)
        return run(["systemctl", action, *units])

    def sidecar_enabled(self):
        return self.env().get("RUST_READ_SIDECAR", "0") == "1"

    def build_read_sidecar(self, force=False):
        source = self.checkout / "read-sidecar"
        manifest = source / "Cargo.toml"
        if not manifest.exists():
            if self.sidecar_enabled():
                raise Refused("RUST_READ_SIDECAR=1 but read-sidecar/Cargo.toml is absent")
            return False
        binary = self.home / "bin/anylist-read-sidecar"
        stamp = self.state / "read-sidecar.sha"
        source_revision = self.git("rev-parse", "HEAD")
        if not force and binary.is_file() and stamp.exists():
            built_sha = stamp.read_text().strip()
            if built_sha == source_revision:
                return False
            if re.fullmatch(r"[0-9a-f]{40}", built_sha):
                try:
                    if not self.git("diff", "--name-only", built_sha, source_revision, "--", "read-sidecar"):
                        stamp.write_text(source_revision + "\n")
                        return False
                except Exception:
                    pass
        if not self.sidecar_enabled():
            return False
        self.app(["cargo", "build", "--release", "--manifest-path", str(manifest)], directory=".")
        built = self.checkout / "read-sidecar/target/release/anylist-read-sidecar"
        if not built.is_file():
            raise Refused("Rust read-sidecar build did not produce anylist-read-sidecar")
        self.app(["mkdir", "-p", str(binary.parent)], directory=".")
        self.app(["install", "-m", "0755", str(built), str(binary)], directory=".")
        stamp.write_text(source_revision + "\n")
        return True

    def install_read_sidecar(self, sha, artifact):
        artifact = Path(artifact)
        if not artifact.is_file() or artifact.stat().st_size < 64:
            raise Refused("Invalid read-sidecar artifact")
        with artifact.open("rb") as stream:
            header = stream.read(20)
        if (header[:4] != b"\x7fELF" or header[4] != 2 or header[5] != 1 or
                int.from_bytes(header[18:20], "little") != 183):
            raise Refused("Read-sidecar artifact is not a Linux aarch64 ELF binary")
        binary = self.home / "bin/anylist-read-sidecar"
        run(["install", "-d", "-o", self.user, "-g", self.user, "-m", "0750", binary.parent])
        run(["install", "-o", self.user, "-g", self.user, "-m", "0755", artifact, binary])
        (self.state / "read-sidecar.sha").write_text(sha + "\n")
        print(f"Installed read-sidecar artifact for {self.branch} {sha}", flush=True)
        return True

    def http_health(self, part):
        port, path = (self.slot["backend_port"], "/health") if part == "backend" else (self.slot["frontend_port"], "/login")
        try:
            with urlopen(f"http://127.0.0.1:{port}{path}", timeout=4) as response:
                return response.status == 200
        except Exception:
            return False

    def healthy(self, attempts=180, interval=0.5):
        for _ in range(attempts):
            if self.http_health("backend") and self.http_health("frontend"):
                return True
            if attempts > 1:
                time.sleep(interval)
        return False

    def restart(self):
        self.services("restart")
        if not self.healthy():
            raise Refused("Health check failed; inspect Preview Operations status / service logs")

    def dependencies(self, force=False):
        updated = set()
        for component in DEPENDENCIES:
            stamp = self.state / (component + ".dependencies")
            digest = dependency_digest(self.checkout, component)
            if component == "backend":
                probe = [self.home / ".venv/bin/python", "-c",
                         "import fastapi, uvicorn, alembic, asyncpg"]
            else:
                probe = ["node", "--input-type=module", "-e", "import('astro')"]
            broken = self.app(probe, directory=component, check=False) != 0
            if force or broken or not stamp.exists() or stamp.read_text() != digest:
                print(f"Synchronizing {component} dependencies", flush=True)
                command = (["uv", "sync", "--frozen", "--no-dev"] if component == "backend"
                           else ["npm", "ci"])
                self.app(command, directory=component)
                stamp.write_text(digest)
                updated.add(component)
        return updated

    def frontend_build_required(self, old, sha, old_exists, recreate, updated_deps):
        if self.branch != "beta":
            return False
        if recreate or not old_exists or "frontend" in (updated_deps or ()):
            return True
        if not (self.checkout / "frontend/dist/server/entry.mjs").is_file():
            return True
        return bool(self.git("diff", "--name-only", old, sha, "--", "frontend"))

    def build_frontend(self):
        if self.branch == "beta":
            self.app(["npm", "run", "build"], directory="frontend",
                     env={**self.env(), "NODE_ENV": "production"})

    def configure_services(self):
        is_beta = self.branch == "beta"
        # Keep the runtime's identity tied to the exact checkout that was
        # deployed.  The health dashboard reads this bounded value instead of
        # shelling out to git from the application process.
        app_version = self.git("rev-parse", "HEAD").strip()
        if not re.fullmatch(r"[0-9a-f]{40}", app_version):
            raise Refused("Could not identify deployed application revision")
        for part in ("frontend", "backend"):
            template = (INSTALL / (part + ".service.in")).read_text()
            substitutions = {
                "@BRANCH@": self.branch, "@USER@": self.user,
                "@FRONTEND_PORT@": str(self.slot["frontend_port"]),
                "@BACKEND_PORT@": str(self.slot["backend_port"]),
                "@NODE_ENV@": "production" if is_beta else "development",
                # Keep disposable development slots lower-priority with minimal DB
                # pools so they can never starve prod or beta under peak load.
                "@NICE@": "0" if is_beta else "10",
                "@CPU_WEIGHT@": "100" if is_beta else "25",
                "@IO_PRIORITY@": "4" if is_beta else "6",
                "@DB_POOL_SIZE@": "16" if is_beta else "4",
                "@DB_POOL_OVERFLOW@": "8" if is_beta else "2",
                "@API_READ_WORKERS@": "2" if is_beta else "0",
                "@RAM_BUDGET_MB@": "512" if is_beta else "0",
                "@APP_VERSION@": app_version,
                "@FRONTEND_COMMAND@": (
                    "/usr/bin/node scripts/serve.mjs" if is_beta else
                    "/usr/bin/node node_modules/astro/bin/astro.mjs dev --host 127.0.0.1 --port "
                    + str(self.slot["frontend_port"])
                ),
            }
            for key, value in substitutions.items():
                template = template.replace(key, value)
            (Path("/etc/systemd/system") / f"anylist-preview-{self.branch}-{part}.service").write_text(template)
        sidecar_template = (INSTALL / "read-sidecar.service.in").read_text()
        sidecar_substitutions = {
            "@BRANCH@": self.branch, "@USER@": self.user,
            "@FRONTEND_PORT@": str(self.slot["frontend_port"]),
            "@BACKEND_PORT@": str(self.slot["backend_port"]),
            "@READ_PORT@": self.env().get("RUST_READ_PORT", str(self.slot.get("read_port", 8201))),
            "@READ_RAM_BUDGET_MB@": self.env().get("RUST_READ_RAM_BUDGET_MB", "64"),
            "@NICE@": "0" if is_beta else "10",
            "@CPU_WEIGHT@": "100" if is_beta else "25",
        }
        for key, value in sidecar_substitutions.items():
            sidecar_template = sidecar_template.replace(key, value)
        sidecar_path = Path("/etc/systemd/system") / f"anylist-preview-{self.branch}-read-sidecar.service"
        sidecar_path.write_text(sidecar_template)
        run(["systemctl", "daemon-reload"])
        self.refresh_public_gateway()

    def refresh_public_gateway(self):
        caddyfile = Path("/opt/public-gateway/Caddyfile")
        if not caddyfile.exists():
            return
        import sys
        sys.path.insert(0, str(INSTALL))
        try:
            import public_beta
            public_beta.refresh_sidecar_route()
        finally:
            with contextlib.suppress(ValueError):
                sys.path.remove(str(INSTALL))

    def migration_state(self):
        # Root-owned helper, imported app modules run only with slot privileges.
        output = self.app([self.home / ".venv/bin/python", "-c",
                           "import sys; sys.path.insert(0, '.'); "
                           "exec(open('/opt/anylist-preview/migration_state.py').read())"],
                          capture=True)
        return json.loads(output.splitlines()[-1])

    def migrate(self):
        state = self.migration_state()
        print("Migration state: " + json.dumps(state), flush=True)
        if not state["compatible"]:
            raise Refused("Database revision absent from branch graph; resolve migrations in code")
        # heads handles valid parallel heads and diamonds; no automatic merge/downgrade.
        self.app([self.home / ".venv/bin/python", "-m", "alembic", "upgrade", "heads"])

    def snapshot(self, migration=False):
        folder = STATE / ("backups" if migration else "snapshots")
        folder.mkdir(mode=0o700, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix="beta-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-"),
                                    suffix=".dump", dir=folder)
        path = Path(name)
        try:
            with os.fdopen(fd, "wb") as stream:
                subprocess.run(["/usr/sbin/runuser", "-u", "postgres", "--", "pg_dump", "-Fc",
                                "--no-owner", "--no-acl", self.slots["beta"]["database"]],
                               stdout=stream, check=True)
            print(f"Beta snapshot: {path}", flush=True)
            return path
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    def reset_database(self):
        if self.slot["persistent"] or self.branch == "beta":
            raise Refused("REFUSED: beta database reset is forbidden")
        # Same lock as beta forward migrations. pg_dump is a consistent live snapshot.
        with lock("beta-database"):
            snapshot = self.snapshot()
        try:
            self.services("stop")
            run(["/usr/sbin/runuser", "-u", "postgres", "--", "dropdb", "--if-exists", "--force", self.role])
            run(["/usr/sbin/runuser", "-u", "postgres", "--", "createdb", "--owner", self.role, self.role])
            run(["/usr/sbin/runuser", "-u", "postgres", "--", "psql", "-v", "ON_ERROR_STOP=1"],
                input=f"REVOKE ALL ON DATABASE {self.role} FROM PUBLIC;\n")
            # Restore as postgres SET ROLE target: all restored objects belong to target.
            with snapshot.open("rb") as stream:
                run(["/usr/sbin/runuser", "-u", "postgres", "--", "pg_restore", "--exit-on-error",
                     "--no-owner", "--no-acl", "--role", self.role, "--dbname", self.role], stdin=stream)
            self.migrate()
        finally:
            snapshot.unlink(missing_ok=True)

    def deploy(self, sha=None, forced=False, recreate=False):
        remote = self.fetch()
        sha = sha or remote
        if remote != sha:
            print(f"SUPERSEDED: requested {sha}; remote {self.branch} is {remote}", flush=True)
            return "superseded"
        marker = self.state / "deployed.sha"
        old = marker.read_text().strip() if marker.exists() else None
        old_exists = bool(old and self.git("cat-file", "-e", old + "^{commit}",
                                          capture=False, check=False) == 0)
        non_ff = bool(old and self.git("merge-base", "--is-ancestor", old, sha,
                                      capture=False, check=False) != 0)
        changed_migrations = not old_exists or bool(self.git("diff", "--name-only", old, sha,
                                                         "--", "backend/migrations", "backend/alembic.ini"))
        self.services("stop")
        self.git("checkout", "-B", self.branch, sha)
        self.git("reset", "--hard", sha)
        # Remove deleted source left untracked without touching venv/node_modules/data.
        self.git("clean", "-fd")
        updated_deps = self.dependencies(force=recreate) or set()
        self.build_read_sidecar(force=recreate)
        if self.branch != "beta" or self.frontend_build_required(old, sha, old_exists, recreate, updated_deps):
            self.build_frontend()
        else:
            print("Skipping frontend build (frontend/ unchanged)", flush=True)
        if self.slot["persistent"]:
            with lock("beta-database"):
                state = self.migration_state()
                if not state["compatible"]:
                    raise Refused("Beta migration state incompatible; database preserved, no recovery attempted")
                if changed_migrations or state["pending"]:
                    self.snapshot(migration=True)
                self.migrate()
        else:
            state = self.migration_state()
            if reset_required(False, forced, non_ff, state["compatible"], recreate or old is None):
                print("Rebuilding disposable development DB from beta", flush=True)
                self.reset_database()
            else:
                self.migrate()
        self.configure_services()
        self.restart()
        marker.write_text(sha + "\n")
        if self.branch == "beta":
            # The branch lock covers deployment, including retries where the
            # migration already completed but the previous restart failed.
            for path in (STATE / "backups").glob("beta-*.dump"):
                if MIGRATION_DUMP.fullmatch(path.name) and not path.is_symlink() and path.is_file():
                    path.unlink()
        print(f"DEPLOYED {self.branch} {sha}; forced={forced}; non-fast-forward={non_ff}", flush=True)
        return "deployed"

    def status(self):
        failed = False
        def report(label, callback):
            nonlocal failed
            try:
                print(f"{label}: {callback()}", flush=True)
            except Exception as error:
                failed = True
                print(f"{label}: ERROR {error}", flush=True)
        report("branch", lambda: self.git("branch", "--show-current"))
        report("checkout SHA", lambda: self.git("rev-parse", "HEAD"))
        report("remote SHA", self.fetch)
        for part in ("frontend", "backend"):
            unit = f"anylist-preview-{self.branch}-{part}.service"
            report(part + " service", lambda unit=unit: run(["systemctl", "show", unit,
                   "--property=ActiveState,SubState,Result", "--no-pager"], capture=True))
            # Application journals may contain private query parameters or user
            # data. Public GitHub status output includes state, never raw logs.
        report("DB connectivity / Alembic", self.migration_state)
        report("preview URL", lambda: self.env()["SERVER_URL"])
        health = True
        for part in ("frontend", "backend"):
            good = self.http_health(part)
            print(f"{part} health: {good}", flush=True)
            health = health and good
        return not failed and health

    def sync_config(self):
        self.fetch()
        candidate = self.git("show", "refs/remotes/origin/beta:ops/preview/slots.json")
        temporary = STATE / "slots.candidate.json"
        try:
            temporary.write_text(candidate)
            new_slots = load_slots(temporary)
            for name, slot in self.slots.items():
                if new_slots.get(name) != slot:
                    raise Refused("Configuration sync may only add slots; existing mappings are immutable")
            temporary.replace(INSTALL / "slots.json")
            (INSTALL / "slots.json").chmod(0o644)
            print("Installed validated additive slot mapping from beta", flush=True)
        finally:
            temporary.unlink(missing_ok=True)

    def check_serve_listener(self):
        config = json.loads(run(["tailscale", "serve", "status", "--json"], capture=True))
        port = str(self.slot["frontend_port"])
        suffix = ":" + port
        listener = config.get("TCP", {}).get(port)
        handlers = [value for name, value in config.get("Web", {}).items() if name.endswith(suffix)]
        expected = {"Handlers": {"/": {"Proxy": "http://127.0.0.1:" + port}}}
        if (listener is not None and (listener != {"HTTPS": True} or not handlers)) or any(
                value != expected for value in handlers):
            raise Refused("Preview port already belongs to another Tailscale Serve listener")
        if any(enabled for name, enabled in config.get("AllowFunnel", {}).items() if name.endswith(suffix)):
            raise Refused("Preview port must not have Funnel enabled")

    def provision(self, recreate=False):
        self.check_serve_listener()
        host = (ETC / "hostname").read_text().strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.ts\.net", host):
            raise Refused("Configure a valid Tailscale machine FQDN first")
        if run(["id", "-u", self.user], check=False, capture=False) != 0:
            run(["useradd", "--system", "--user-group", "--create-home", "--home-dir", self.home,
                 "--shell", "/usr/sbin/nologin", self.user])
        environment = ETC / (self.branch + ".env")
        if not environment.exists():
            password = secrets.token_hex(32)
            # Never print credentials or put them in process arguments.
            sql = f"CREATE ROLE {self.role} LOGIN PASSWORD '{password}';"
            run(["/usr/sbin/runuser", "-u", "postgres", "--", "psql", "-v", "ON_ERROR_STOP=1"], input=sql)
            run(["/usr/sbin/runuser", "-u", "postgres", "--", "createdb", "--owner", self.role, self.role])
            run(["/usr/sbin/runuser", "-u", "postgres", "--", "psql", "-v", "ON_ERROR_STOP=1"],
                input=f"REVOKE ALL ON DATABASE {self.role} FROM PUBLIC;\n")
            values = {
                "SECRET_KEY": secrets.token_hex(32),
                "DATABASE_URL": f"postgresql+asyncpg://{self.role}:{password}@127.0.0.1:5432/{self.role}",
                "SERVER_URL": f"https://{host}:{self.slot['frontend_port']}",
                "PREVIEW_HOSTNAME": host, "PREVIEW_SLOT": self.branch,
                "NEW_ACCOUNTS_GAMES_ACCESS": "true" if self.branch == "beta" else "false",
                "BACKEND_PORT": str(self.slot["backend_port"]),
                "RUST_READ_SIDECAR": "0",
                "RUST_READ_HOST": "127.0.0.1",
                "RUST_READ_PORT": str(self.slot.get("read_port", 8201)),
                "RUST_READ_RAM_BUDGET_MB": "64",
                "UPSTREAM_FRONTEND_URL": f"http://127.0.0.1:{self.slot['frontend_port']}",
                "UPSTREAM_BACKEND_URL": f"http://127.0.0.1:{self.slot['backend_port']}",
                "OIDC_REDIRECT_URL": f"https://{host}:{self.slot['frontend_port']}/oidc-callback",
                "DATA_DIR": str(self.home / "data"),
            }
            environment.write_text("".join(f"{key}={value}\n" for key, value in values.items()))
            import grp
            os.chown(environment, 0, grp.getgrnam(self.user).gr_gid)
            environment.chmod(0o640)
        if recreate and self.checkout.exists():
            self.services("stop")
            # Rename only as the runtime user. Preserve data/env/DB and retain old
            # runtime files for diagnosis; no root traversal of branch-owned trees.
            retired = "retired-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            code = ("import os, pathlib; home=pathlib.Path(os.environ['HOME']); "
                    f"retired=home/'{retired}'; retired.mkdir(); "
                    "[(home/name).rename(retired/name) for name in ('checkout', '.venv') "
                    "if (home/name).exists()]")
            run(["/usr/sbin/runuser", "-u", self.user, "--", "python3", "-c", code], env=self.env())
        if not self.checkout.exists():
            run(["/usr/sbin/runuser", "-u", self.user, "--", "git", "clone", "--no-checkout", REPOSITORY,
                 self.checkout], env={"PATH": "/usr/bin:/bin", "HOME": str(self.home)})
        run(["/usr/sbin/runuser", "-u", self.user, "--", "mkdir", "-p", self.home / "data"])
        self.configure_services()
        self.deploy(recreate=recreate)
        run(["tailscale", "serve", "--bg", f"--https={self.slot['frontend_port']}",
             f"http://127.0.0.1:{self.slot['frontend_port']}"])
        self.services("enable")


def main(args=None):
    args = sys.argv[1:] if args is None else args
    if len(args) not in (2, 3, 4):
        raise Refused("Usage: controller operation branch [exact-sha [forced|artifact]]")
    operation, branch = args[:2]
    sha = args[2] if len(args) >= 3 else None
    forced = args[3] if len(args) == 4 else "false"
    slots = load_slots()
    validate(slots, branch, operation, sha, "false" if operation == "install-read-sidecar" else forced)
    if operation == "install-read-sidecar" and len(args) != 4:
        raise Refused("Read-sidecar installation requires an artifact path")
    if operation not in {"deploy", "install-read-sidecar"} and len(args) != 2:
        raise Refused("Unexpected arguments")
    if os.geteuid() != 0:
        raise Refused("Use installed restricted CI entrypoint")
    os.umask(0o077)
    with lock(branch):
        preview = Preview(branch, slots)
        if operation == "install-read-sidecar":
            preview.install_read_sidecar(sha, args[3])
        elif operation.startswith("public-beta-"):
            sys.path.insert(0, str(INSTALL))
            import public_beta
            if operation == "public-beta-status":
                print("Public beta.anylist " + public_beta.configured_mode())
            else:
                public_beta.set_public(operation == "public-beta-on")
        elif operation == "status":
            if not preview.status():
                raise Refused("Status detected errors")
        elif operation == "restart":
            preview.restart()
        elif operation == "reset-db-from-beta":
            preview.reset_database()
            preview.restart()
        elif operation == "provision":
            preview.provision()
        elif operation == "sync-config":
            preview.sync_config()
        elif operation == "recreate-preview":
            preview.provision(recreate=True)
        else:
            preview.deploy(sha, forced == "true")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"FAILED SAFELY: {error}. No beta restore/drop/downgrade attempted.", file=sys.stderr)
        sys.exit(1)
