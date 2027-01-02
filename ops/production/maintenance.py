#!/usr/bin/env python3
"""Toggle AnyList production maintenance mode and push live JSON progress updates."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import subprocess
import sys

HERE = Path(__file__).resolve().parent
HTML_SOURCE = HERE / "maintenance" / "index.html"
SLOTS_ACTIVE = Path("/opt/anylist/slots/active")
GATEWAY_CONTAINER = "public-gateway"
MAINTENANCE_DIR = "/config/maintenance"
STATUS_PATH = f"{MAINTENANCE_DIR}/status.json"
HTML_PATH = f"{MAINTENANCE_DIR}/index.html"
ROUTE_PATH = "/config/anylist-production.caddy"
DEFAULT_TITLE = "AnyList is under maintenance"
DEFAULT_MESSAGE = "We are performing scheduled maintenance and will be back shortly."
RELATIVE_RE = re.compile(r"^\+(\d+)([smhd])$", re.IGNORECASE)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_eta(value: str, *, now: datetime | None = None) -> str:
    raw = value.strip()
    match = RELATIVE_RE.fullmatch(raw)
    if match:
        amount = int(match.group(1))
        unit = match.group(2).lower()
        delta = {
            "s": timedelta(seconds=amount),
            "m": timedelta(minutes=amount),
            "h": timedelta(hours=amount),
            "d": timedelta(days=amount),
        }[unit]
        return iso_utc((now or utc_now()) + delta)
    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return iso_utc(parsed)


def normal_route(slot: str) -> str:
    upstream = "anylist-green-1:7330" if slot.strip() == "green" else "anylist-app-1:7330"
    return (
        f"reverse_proxy /_astro/* {upstream} {{\n"
        "    @missing status 404\n"
        "    handle_response @missing {\n"
        "        file_server {\n"
        "            root /config/anylist-public\n"
        "        }\n"
        "    }\n"
        "}\n"
        f"reverse_proxy {upstream}\n"
    )


def maintenance_route(retry_after: int = 300) -> str:
    seconds = max(10, int(retry_after))
    return (
        "@maintenance_assets path /__maintenance /__maintenance/*\n"
        "handle @maintenance_assets {\n"
        "    uri strip_prefix /__maintenance\n"
        "    header Cache-Control \"no-store, no-cache, must-revalidate\"\n"
        "    header Cloudflare-CDN-Cache-Control \"no-store\"\n"
        "    file_server {\n"
        f"        root {MAINTENANCE_DIR}\n"
        "    }\n"
        "}\n"
        "@maintenance_api path /api/*\n"
        "handle @maintenance_api {\n"
        "    header Content-Type \"application/json; charset=utf-8\"\n"
        f"    header Retry-After \"{seconds}\"\n"
        "    header Cache-Control \"no-store\"\n"
        "    header Cloudflare-CDN-Cache-Control \"no-store\"\n"
        "    respond `{\"maintenance\":true,\"message\":\"AnyList is currently undergoing maintenance.\"}` 503\n"
        "}\n"
        "handle {\n"
        f"    header Retry-After \"{seconds}\"\n"
        "    header Cache-Control \"no-store, no-cache, must-revalidate\"\n"
        "    header Cloudflare-CDN-Cache-Control \"no-store\"\n"
        "    rewrite * /index.html\n"
        "    file_server {\n"
        f"        root {MAINTENANCE_DIR}\n"
        "        status 503\n"
        "    }\n"
        "}\n"
    )


def build_status(
    previous: dict | None,
    *,
    active: bool,
    title: str | None = None,
    message: str | None = None,
    eta: str | None = None,
    clear_eta: bool = False,
    percent: float | None = None,
    current: int | None = None,
    total: int | None = None,
    unit: str | None = None,
    label: str | None = None,
    clear_progress: bool = False,
    steps: list[dict] | None = None,
    raw_json: dict | None = None,
    now: datetime | None = None,
) -> dict:
    current_time = now or utc_now()
    state = dict(previous or {})
    if raw_json:
        state.update(raw_json)
    state["active"] = active
    state.setdefault("title", DEFAULT_TITLE)
    state.setdefault("message", DEFAULT_MESSAGE)
    if active and not state.get("started_at"):
        state["started_at"] = iso_utc(current_time)
    state["updated_at"] = iso_utc(current_time)

    if title is not None:
        state["title"] = title
    if message is not None:
        state["message"] = message
    if clear_eta:
        state.pop("eta", None)
    elif eta is not None:
        state["eta"] = parse_eta(eta, now=current_time)

    if clear_progress:
        state.pop("progress", None)
    elif any(v is not None for v in (percent, current, total, unit, label)):
        prog = dict(state.get("progress") or {})
        if label is not None:
            prog["label"] = label
        if current is not None or total is not None:
            if current is not None:
                prog["current"] = max(0, int(current))
            if total is not None:
                prog["total"] = max(1, int(total))
            if unit is not None:
                prog["unit"] = unit
            prog.pop("percent", None)
        elif percent is not None:
            prog["percent"] = max(0.0, min(100.0, float(percent)))
            prog.pop("current", None)
            prog.pop("total", None)
            prog.pop("unit", None)
        elif unit is not None:
            prog["unit"] = unit
        state["progress"] = prog

    if steps is not None:
        state["steps"] = steps
    return state


def docker_exec(cmd: str, *, stdin: str | None = None) -> str:
    proc = subprocess.run(
        ["docker", "exec", "-i", GATEWAY_CONTAINER, "sh", "-ec", cmd],
        input=stdin,
        text=True,
        capture_output=True,
        check=True,
    )
    return proc.stdout


def read_live_status() -> dict | None:
    try:
        out = docker_exec(f"[ -f {STATUS_PATH} ] && cat {STATUS_PATH} || true")
    except subprocess.CalledProcessError:
        return None
    text = out.strip()
    return json.loads(text) if text else None


def write_live_status(payload: dict) -> None:
    encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    docker_exec(
        f"mkdir -p {MAINTENANCE_DIR} && cat > {STATUS_PATH}.tmp && mv {STATUS_PATH}.tmp {STATUS_PATH}",
        stdin=encoded,
    )


def sync_html() -> None:
    html_text = HTML_SOURCE.read_text(encoding="utf-8")
    docker_exec(
        f"mkdir -p {MAINTENANCE_DIR} && cat > {HTML_PATH}.tmp && mv {HTML_PATH}.tmp {HTML_PATH}",
        stdin=html_text,
    )


def apply_route(route_text: str) -> None:
    docker_exec(
        f"cat > {ROUTE_PATH}.tmp && mv {ROUTE_PATH}.tmp {ROUTE_PATH} && "
        "caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile",
        stdin=route_text,
    )
    subprocess.run(["docker", "kill", "--signal=USR1", GATEWAY_CONTAINER], check=True, stdout=subprocess.DEVNULL)


def add_payload_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--title", help="Headline shown on the maintenance page")
    parser.add_argument("--message", help="Short explanation shown under the headline")
    parser.add_argument("--eta", help="ISO-8601 timestamp or relative offset like +30m or +2h")
    parser.add_argument("--clear-eta", action="store_true", help="Remove ETA")
    parser.add_argument("--percent", type=float, help="Determinate progress percentage (0-100)")
    parser.add_argument("--current", type=int, help="Completed item count")
    parser.add_argument("--total", type=int, help="Total goal item count")
    parser.add_argument("--unit", help="Unit label for counts (e.g. movies, games)")
    parser.add_argument("--label", help="Progress bar label")
    parser.add_argument("--clear-progress", action="store_true", help="Revert to indeterminate bar")
    parser.add_argument("--json", dest="raw_json", help="Inline JSON object merged into status.json")
    parser.add_argument("--json-file", help="Path to JSON file merged into status.json")


def parse_raw_json(args: argparse.Namespace) -> dict | None:
    if args.raw_json and args.json_file:
        raise SystemExit("Use either --json or --json-file, not both")
    if args.raw_json:
        return json.loads(args.raw_json)
    if args.json_file:
        return json.loads(Path(args.json_file).read_text(encoding="utf-8"))
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Control AnyList production maintenance mode")
    sub = parser.add_subparsers(dest="command", required=True)

    p_enable = sub.add_parser("enable", help="Enable maintenance mode on anylist.win")
    add_payload_args(p_enable)
    p_enable.add_argument("--retry-after", type=int, default=300, help="HTTP Retry-After seconds")

    p_update = sub.add_parser("update", help="Update live maintenance status.json without reloading Caddy")
    add_payload_args(p_update)

    sub.add_parser("disable", help="Disable maintenance mode and restore active production slot")
    sub.add_parser("status", help="Show current maintenance status")

    args = parser.parse_args(argv)
    if args.command == "status":
        route = docker_exec(f"cat {ROUTE_PATH}")
        active = "/__maintenance" in route
        print(json.dumps({"route_maintenance": active, "status": read_live_status()}, indent=2))
        return 0

    if args.command == "enable":
        sync_html()
        payload = build_status(
            None,
            active=True,
            title=args.title,
            message=args.message,
            eta=args.eta,
            clear_eta=args.clear_eta,
            percent=args.percent,
            current=args.current,
            total=args.total,
            unit=args.unit,
            label=args.label,
            clear_progress=args.clear_progress,
            raw_json=parse_raw_json(args),
        )
        write_live_status(payload)
        apply_route(maintenance_route(args.retry_after))
        print(json.dumps(payload, indent=2))
        return 0

    if args.command == "update":
        prev = read_live_status()
        payload = build_status(
            prev,
            active=True,
            title=args.title,
            message=args.message,
            eta=args.eta,
            clear_eta=args.clear_eta,
            percent=args.percent,
            current=args.current,
            total=args.total,
            unit=args.unit,
            label=args.label,
            clear_progress=args.clear_progress,
            raw_json=parse_raw_json(args),
        )
        write_live_status(payload)
        print(json.dumps(payload, indent=2))
        return 0

    if args.command == "disable":
        slot = SLOTS_ACTIVE.read_text(encoding="utf-8").strip() if SLOTS_ACTIVE.exists() else "blue"
        prev = read_live_status()
        if prev:
            write_live_status(build_status(prev, active=False))
        apply_route(normal_route(slot))
        print(f"Maintenance disabled; restored production slot: {slot}")
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
