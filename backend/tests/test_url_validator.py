import unittest
import ssl
from unittest.mock import AsyncMock, patch

import httpx

from core.url_validator import SafeServiceTransport, service_async_client


class SafeServiceTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_service_client_propagates_tls_options_to_pinned_transport(self) -> None:
        verify = ssl.create_default_context()

        with patch("core.url_validator.httpx.AsyncClient.__init__", return_value=None) as init:
            service_async_client(verify=verify)

        transport = init.call_args.kwargs["transport"]
        self.assertIsInstance(transport, SafeServiceTransport)
        self.assertIs(transport._inner._pool._ssl_context, verify)
        await transport.aclose()

    async def test_pins_resolved_ip_while_preserving_host_and_sni(self) -> None:
        transport = SafeServiceTransport()
        response = httpx.Response(200, request=httpx.Request("GET", "https://203.0.113.10/"))
        transport._inner.handle_async_request = AsyncMock(return_value=response)
        request = httpx.Request("GET", "https://media.example.test/library")

        with patch(
            "core.url_validator.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("203.0.113.10", 443))],
        ):
            result = await transport.handle_async_request(request)

        self.assertIs(result, response)
        sent = transport._inner.handle_async_request.await_args.args[0]
        self.assertEqual(str(sent.url), "https://203.0.113.10/library")
        self.assertEqual(sent.headers["Host"], "media.example.test")
        self.assertEqual(sent.extensions["sni_hostname"], "media.example.test")
        await transport.aclose()

    async def test_rejects_blocked_resolution_before_connecting(self) -> None:
        transport = SafeServiceTransport()
        transport._inner.handle_async_request = AsyncMock()
        request = httpx.Request("GET", "http://metadata.example.test/latest")

        with patch(
            "core.url_validator.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("169.254.169.254", 80))],
        ):
            with self.assertRaises(httpx.ConnectError):
                await transport.handle_async_request(request)

        transport._inner.handle_async_request.assert_not_awaited()
        await transport.aclose()

    async def test_tries_next_allowed_address_after_connect_failure(self) -> None:
        transport = SafeServiceTransport()
        response = httpx.Response(200, request=httpx.Request("GET", "http://127.0.0.1/"))
        transport._inner.handle_async_request = AsyncMock(
            side_effect=[httpx.ConnectError("ipv6 unavailable"), response]
        )
        request = httpx.Request("GET", "http://media.example.test/library")

        with patch(
            "core.url_validator.socket.getaddrinfo",
            return_value=[
                (10, 1, 6, "", ("::1", 80, 0, 0)),
                (2, 1, 6, "", ("127.0.0.1", 80)),
            ],
        ):
            result = await transport.handle_async_request(request)

        self.assertIs(result, response)
        sent = transport._inner.handle_async_request.await_args.args[0]
        self.assertEqual(str(sent.url), "http://127.0.0.1/library")
        self.assertEqual(transport._inner.handle_async_request.await_count, 2)
        await transport.aclose()
