"""Isolate catalogue and list reads while one API owns account workflows."""
import asyncio
import logging
import multiprocessing
import os
import sys
import socket
import time
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass

import aiohttp
import httpx
from starlette.responses import JSONResponse
from yarl import URL

from core.api_roles import ApiRole, ReaderRoutes

log = logging.getLogger(__name__)
_HOP_HEADERS = {
    b"connection", b"keep-alive", b"proxy-authenticate", b"proxy-authorization",
    b"te", b"trailer", b"transfer-encoding", b"upgrade",
}


def proxy_headers(headers):
    blocked = set(_HOP_HEADERS)
    for name, value in headers:
        if name.lower() == b"connection":
            blocked.update(part.strip().lower() for part in value.split(b","))
    return [(name, value) for name, value in headers if name.lower() not in blocked]


class ReadOnlyApp:
    def __init__(self, app):
        self.app = app
        self.routes = ReaderRoutes(app.routes) if hasattr(app, 'routes') else None

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        routes = self.routes or scope['app'].state.reader_routes
        if not ((scope['path'], scope['method']) == ('/health', 'GET')
                or routes.allows(scope['path'], scope['method'])):
            return await JSONResponse({"detail": "Route belongs to the primary API"}, status_code=405)(
                scope, receive, send)
        return await self.app(scope, receive, send)


def serve_reader(listener, factory, parent_pid, reader_count: int = 1):
    if sys.platform == "linux":
        # A SIGKILL of the API bypasses pool.close(). Do not leave an orphan
        # reader behind when Supervisor restarts the primary.
        import ctypes
        import signal
        if ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
            raise RuntimeError("Could not bind reader lifetime to primary")
        if os.getppid() != parent_pid:
            return

    os.environ["ANYLIST_PROCESS_ROLE"] = "reader"
    os.environ["ANYLIST_READER_COUNT"] = str(max(1, int(reader_count)))

    import uvicorn
    from uvicorn.importer import import_from_string
    app = import_from_string(factory)(role=ApiRole.READER)
    config = uvicorn.Config(
        app, host="127.0.0.1", port=listener.getsockname()[1],
        loop="auto", http="auto",
        access_log=False, log_level="warning", timeout_graceful_shutdown=1,
        proxy_headers=True, forwarded_allow_ips='127.0.0.1',
    )
    uvicorn.Server(config).run(sockets=[listener])


@dataclass
class Reader:
    process: multiprocessing.Process
    origin: str
    inflight: int = 0


class ReadWorkerPool:
    def __init__(self, count, factory="application:create_app"):
        self.count = count
        self.factory = factory
        self.readers = []
        self.cursor = 0
        self.context = multiprocessing.get_context("spawn")
        self.client = None
        self.proxied_requests = 0
        self.local_requests = 0
        self.primary_inflight = 0
        self.fallback_requests = 0
        self.timeouts = 0
        self.restarts = 0

    async def start_reader(self):
        if self.client is None:
            raise RuntimeError("Read worker client is not started")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(2048)
            origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
            process = self.context.Process(
                target=serve_reader,
                args=(listener, self.factory, os.getpid(), self.count),
            )
            process.start()
            reader = Reader(process, origin)
            try:
                async with asyncio.timeout(30):
                    while process.is_alive():
                        try:
                            response = await self.client.get(origin + "/health", timeout=1)
                            status = response.status
                            response.release()
                            if status == 200:
                                log.info("Started API reader %s", process.pid)
                                return reader
                        except (aiohttp.ClientError, asyncio.TimeoutError):
                            pass
                        await asyncio.sleep(.1)
                    raise RuntimeError("API reader exited during startup")
            except BaseException:
                await self.stop_reader(reader)
                raise

    async def start(self):
        self.client = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=200, keepalive_timeout=60),
            timeout=aiohttp.ClientTimeout(total=60, connect=1),
            auto_decompress=False,
            trust_env=False,
        )
        try:
            for _ in range(self.count):
                self.readers.append(await self.start_reader())
        except BaseException:
            await self.close()
            raise

    async def maintain(self):
        while True:
            await asyncio.sleep(1)
            for index, reader in enumerate(self.readers):
                if reader.process.is_alive():
                    continue
                await self.stop_reader(reader)
                try:
                    self.readers[index] = await self.start_reader()
                    self.restarts += 1
                except Exception:
                    log.exception("API reader restart failed; primary API continues serving")

    @staticmethod
    async def stop_reader(reader, deadline=None, signalled=False):
        process = reader.process
        if process.is_alive() and not signalled:
            process.terminate()
        # A caller may provide one shared deadline for the whole pool. This
        # prevents N workers from multiplying the shutdown wait.
        remaining = max(0.0, (deadline - time.monotonic()) if deadline is not None else 2.0)
        await asyncio.to_thread(process.join, remaining)
        if process.is_alive():
            process.kill()
            await asyncio.to_thread(process.join, 0.5)


    async def close(self):
        deadline = time.monotonic() + 2.0
        # Signal every child before waiting on any one of them.
        for reader in self.readers:
            if reader.process.is_alive():
                reader.process.terminate()
        await asyncio.gather(*(self.stop_reader(reader, deadline, True) for reader in self.readers))
        if self.client is not None:
            await self.client.close()
            self.client = None

    def choose(self):
        available = [reader for reader in self.readers if reader.process.is_alive()]
        if not available:
            return None
        # Least-inflight selection with round-robin tie-breaking avoids queuing
        # fast requests behind a reader currently servicing a slow cold load.
        start = self.cursor % len(available)
        ordered = available[start:] + available[:start]
        reader = min(ordered, key=lambda item: item.inflight)
        self.cursor += 1
        return reader

    def choose_or_local(self):
        """Return a Reader to proxy to, or None to serve directly on primary with zero hop.

        Slightly prefers readers (+1 bias on primary) so low-concurrency reads stay
        off primary, while high-concurrency spikes automatically spill across all
        (1 + N) cores without wasting primary CPU solely on loopback HTTP proxying.
        """
        reader = self.choose()
        if reader is None:
            return None
        if self.primary_inflight + 1 < reader.inflight:
            return None
        return reader

    def stats(self) -> dict:
        return {
            "configured_workers": self.count,
            "active_workers": sum(1 for r in self.readers if r.process.is_alive()),
            "primary_inflight": self.primary_inflight,
            "inflight_per_worker": [r.inflight for r in self.readers if r.process.is_alive()],
            "proxied_requests": self.proxied_requests,
            "local_requests": self.local_requests,
            "fallback_requests": self.fallback_requests,
            "timeouts": self.timeouts,
            "restarts": self.restarts,
        }


@asynccontextmanager
async def read_workers(app, count):
    if not count:
        yield
        return
    pool = ReadWorkerPool(count, getattr(app.state, "read_worker_factory", "application:create_app"))
    await pool.start()
    app.state.read_workers = pool
    watcher = asyncio.create_task(pool.maintain())
    try:
        yield
    finally:
        app.state.read_workers = None
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        await pool.close()


class ReadWorkerMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        application = scope['app']
        pool = getattr(application.state, 'read_workers', None)
        # Global/default limits stay on one owner, preserving aggregate buckets.
        limiter = application.state.limiter
        if not pool or (limiter.enabled and limiter.has_global_limits):
            return await self.app(scope, receive, send)
        if not application.state.reader_routes.allows(scope['path'], scope['method']):
            return await self.app(scope, receive, send)
        if any(name.lower() == b"transfer-encoding" or name.lower() == b"content-length" and value != b"0"
               for name, value in scope["headers"]):
            return await self.app(scope, receive, send)
        reader = pool.choose_or_local()
        if reader is None:
            pool.primary_inflight += 1
            pool.local_requests += 1
            try:
                return await self.app(scope, receive, send)
            finally:
                pool.primary_inflight = max(0, pool.primary_inflight - 1)
        raw_path = scope.get("raw_path", scope["path"].encode())
        if scope.get("query_string"):
            raw_path += b"?" + scope["query_string"]
        headers = [(name, value) for name, value in proxy_headers(scope['headers'])
                   if name.lower() not in (b'forwarded', b'x-forwarded-for', b'x-forwarded-proto')]
        if scope.get('client'):
            headers.append((b'x-forwarded-for', scope['client'][0].encode('ascii')))
        headers.append((b'x-forwarded-proto', scope.get('scheme', 'http').encode('ascii')))
        # Keep a small httpx compatibility path for test doubles and callers
        # that inject an httpx client. Production pools use aiohttp below.
        if isinstance(pool.client, httpx.AsyncClient) or (
            hasattr(pool.client, "send") and not hasattr(pool.client, "request")
        ):
            url = httpx.URL(reader.origin).copy_with(raw_path=raw_path)
            request = httpx.Request("GET", url, headers=headers)
        else:
            request = (
                URL(f"{reader.origin}{raw_path.decode('latin-1')}", encoded=True),
                [(name.decode('latin-1'), value.decode('latin-1')) for name, value in headers],
            )
        # These provider-backed reads can run in another process. Hold primary
        # background TMDB acquisition until the proxied read has finished.
        from core.tmdb import foreground_read
        path = scope['path']
        screen_read = path.startswith(('/tracking/browse', '/tracking/title/', '/tracking/quick-search',
            '/tracking/contributors/', '/tracking/catalog/'))
        reader.inflight += 1
        pool.proxied_requests += 1
        try:
            with foreground_read() if screen_read else nullcontext():
                await self.proxy(pool, request, scope, receive, send)
        finally:
            reader.inflight = max(0, reader.inflight - 1)

    async def window_upstream(self, client, request, receive):
        async def watch_disconnect():
            while (await receive())['type'] != 'http.disconnect':
                pass

        if isinstance(request, httpx.Request):
            pending = asyncio.create_task(client.send(request, stream=True))
        else:
            url, headers = request
            pending = asyncio.create_task(client.request("GET", url, headers=headers))
        disconnect = asyncio.create_task(watch_disconnect())
        upstream = None
        try:
            await asyncio.wait((pending, disconnect), return_when=asyncio.FIRST_COMPLETED)
            if not disconnect.done():
                upstream = pending.result()
            return upstream
        finally:
            for task in (pending, disconnect):
                if not task.done():
                    task.cancel()
            discarded, _ = await asyncio.gather(pending, disconnect, return_exceptions=True)
            if upstream is None:
                if isinstance(discarded, httpx.Response):
                    await discarded.aclose()
                elif isinstance(discarded, aiohttp.ClientResponse):
                    discarded.close()

    async def proxy(self, pool, request, scope, receive, send):
        try:
            is_httpx = isinstance(request, httpx.Request)
            has_window_target = (
                'window_target' in request.url.params
                if is_httpx else 'window_target' in scope.get('query_string', b'').decode('ascii', 'ignore')
            )
            if scope['path'] == '/tracking/browse' and has_window_target:
                upstream = await self.window_upstream(pool.client, request, receive)
                if upstream is None:
                    return
            else:
                if is_httpx:
                    upstream = await pool.client.send(request, stream=True)
                else:
                    upstream = await pool.client.request("GET", request[0], headers=request[1])
        except (httpx.TimeoutException, asyncio.TimeoutError, aiohttp.ServerTimeoutError):
            pool.timeouts += 1
            return await JSONResponse({"detail": "API read timed out"}, status_code=504)(scope, receive, send)
        except (httpx.NetworkError, httpx.RemoteProtocolError, aiohttp.ClientError, ConnectionError):
            pool.fallback_requests += 1
            return await self.app(scope, receive, send)
        completed = False
        try:
            if is_httpx:
                status_code = upstream.status_code
                raw_headers = proxy_headers(upstream.headers.raw)
                await send({
                    "type": "http.response.start",
                    "status": status_code,
                    "headers": raw_headers,
                })
                async for chunk in upstream.aiter_raw():
                    await send({
                        "type": "http.response.body",
                        "body": chunk,
                        "more_body": True,
                    })
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                completed = True
            else:
                status_code = upstream.status
                raw_headers = [(name.lower(), value) for name, value in proxy_headers(upstream.raw_headers)]
                await send({
                    "type": "http.response.start",
                    "status": status_code,
                    "headers": raw_headers,
                })
                if upstream.content_length is not None:
                    body = await upstream.read()
                    await send({"type": "http.response.body", "body": body, "more_body": False})
                else:
                    async for chunk in upstream.content.iter_any():
                        await send({
                            "type": "http.response.body",
                            "body": chunk,
                            "more_body": True,
                        })
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                completed = True
        finally:
            if is_httpx:
                await upstream.aclose()
            elif completed:
                upstream.release()
            else:
                upstream.close()
