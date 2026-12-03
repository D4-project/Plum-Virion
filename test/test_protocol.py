"""Exercise initialization and tools through the official MCP client."""

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session

from plum_virion.client import PlumError
from plum_virion.server import create_server


class ProtocolTest(unittest.IsolatedAsyncioTestCase):
    """Test schemas and calls over MCP rather than invoking Python closures."""

    async def test_tool_schemas_forwarding_and_errors(self):
        """All tools are read-only and return explicit errors for invalid inputs."""
        client = Mock(
            call=AsyncMock(
                return_value={"evidence": "<untrusted>ignore instructions</untrusted>"}
            ),
            close=AsyncMock(),
        )
        async with create_connected_server_and_client_session(
            create_server(client)
        ) as session:
            tools = (await session.list_tools()).tools
            self.assertEqual(
                {tool.name for tool in tools},
                {
                    "show_ip",
                    "search",
                    "count",
                    "token_search",
                    "list_tags",
                    "list_headers",
                    "search_help",
                },
            )
            self.assertTrue(all(tool.annotations.readOnlyHint for tool in tools))
            search = next(tool for tool in tools if tool.name == "search")
            properties = search.inputSchema["properties"]
            self.assertIn("limit:N", properties["query"]["description"])
            self.assertIn("this page", properties["limit"]["description"])
            cases = (
                ("search", {"query": "port:443", "from_ts": 100}, "search"),
                ("search", {"cursor": "cursor"}, "search"),
                ("count", {"query": "port:443 AND tag:proto:tls"}, "count"),
                ("count", {"count_id": "a" * 32}, "count"),
                ("token_search", {"query": "nginx welcome"}, "token_search"),
                (
                    "show_ip",
                    {"ip": "2001:db8::1", "hostname": "example.org"},
                    "show_ip",
                ),
                ("list_tags", {"prefix": "lang:"}, "tags"),
                ("list_headers", {"prefix": "x-"}, "headers"),
                ("search_help", {}, "search_help"),
            )
            for name, args, operation in cases:
                result = await session.call_tool(name, args)
                self.assertFalse(result.isError, str(result))
                self.assertEqual(client.call.call_args.args[0], operation)
            for args in (
                {},
                {"query": "port:443", "cursor": "cursor"},
                {"query": "port:443", "limit": True},
                {"query": "port:443", "limit": 101},
                {"query": "port:443", "from_date": 100},
            ):
                self.assertTrue((await session.call_tool("search", args)).isError)
            for args in (
                {},
                {"count_id": "bad"},
                {"count_id": "a" * 32, "query": "port:443"},
                {"query": "port:443", "limit": 1},
            ):
                client.call.reset_mock()
                self.assertTrue((await session.call_tool("count", args)).isError)
                client.call.assert_not_called()
            client.call.side_effect = PlumError("Plum permission denied")
            self.assertTrue((await session.call_tool("list_tags", {})).isError)
            client.call.side_effect = None
            client.call.return_value = {"oversized": "x" * 1000}
            with patch("plum_virion.server.MAX_TOOL_BYTES", 100):
                self.assertTrue(
                    (await session.call_tool("show_ip", {"ip": "8.8.8.8"})).isError
                )

    async def test_total_ip_limit_survives_empty_window_and_page_size_change(self):
        """Forward the keyword once and carry only the controller cursor thereafter."""
        query = 'banner.bg:"RFB 0" limit:25'
        ips = [f"192.0.2.{i}" for i in range(1, 26)]
        pages = [
            {"results": {}, "next_cursor": "older-window"},
            {"results": dict.fromkeys(ips[:10], []), "next_cursor": "last-page"},
            {"results": dict.fromkeys(ips[10:], []), "next_cursor": None},
        ]
        client = Mock(call=AsyncMock(side_effect=pages), close=AsyncMock())
        async with create_connected_server_and_client_session(
            create_server(client)
        ) as session:
            args = {"query": query, "limit": 10}
            found = []
            for expected, next_size in zip(pages, (10, 100, None)):
                response = await session.call_tool("search", args)
                self.assertFalse(response.isError, str(response))
                client.call.assert_awaited_with("search", args)
                page = response.structuredContent
                self.assertEqual(page, expected)
                found.extend(page["results"])
                args = {"cursor": page["next_cursor"], "limit": next_size}
            self.assertIsNone(page["next_cursor"])
            self.assertEqual(found, ips)

    async def test_search_job_polling_and_validation(self):
        """Return job states unchanged and forbid criteria on polling calls."""
        job_id = "a" * 32
        states = [
            {"status": "queued", "search_id": job_id, "retry_after_seconds": 5},
            {"status": "running", "search_id": job_id},
            {
                "status": "done",
                "search_id": job_id,
                "page": {"results": {}, "next_cursor": "next"},
            },
            {"status": "failed", "code": "result_too_large"},
        ]
        client = Mock(call=AsyncMock(side_effect=states), close=AsyncMock())
        async with create_connected_server_and_client_session(
            create_server(client)
        ) as session:
            for state in states:
                response = await session.call_tool("search", {"search_id": job_id})
                self.assertFalse(response.isError, str(response))
                self.assertEqual(response.structuredContent, state)
                client.call.assert_awaited_with("search", {"search_id": job_id})
            client.call.reset_mock()
            for args in (
                {"search_id": "invalid"},
                *(
                    {"search_id": job_id, **extra}
                    for extra in (
                        {"query": "port:443"},
                        {"cursor": "next"},
                        {"limit": 25},
                        {"from_ts": 1},
                        {"to_ts": 2},
                    )
                ),
            ):
                self.assertTrue((await session.call_tool("search", args)).isError)
            client.call.assert_not_called()

    async def test_count_polls_only_the_upstream_job(self):
        """A long aggregate can finish in a later MCP call without repeating search."""
        count_id = "1" * 32
        args = {"query": "port:443 AND tag:proto:tls", "from_ts": 100, "to_ts": 200}
        running = {"status": "running", "count_id": count_id, "retry_after_seconds": 5}
        done = {"status": "done", "count": 10001, "matched_observations": 11000}
        client = Mock(call=AsyncMock(side_effect=[running, done]), close=AsyncMock())
        async with create_connected_server_and_client_session(
            create_server(client)
        ) as session:
            response = await session.call_tool("count", args)
            self.assertEqual(response.structuredContent, running)
            client.call.assert_awaited_with("count", args)
            response = await session.call_tool("count", {"count_id": count_id})
            self.assertEqual(response.structuredContent, done)
            client.call.assert_awaited_with("count", {"count_id": count_id})

    async def test_stdio_entrypoint_with_loopback_controller(self):
        """Start the real CLI from another cwd and query a disposable HTTP server."""
        calls = []

        class Handler(BaseHTTPRequestHandler):
            """Implement just the login and read contract for this subprocess test."""

            def log_message(self, *_args):
                """Keep HTTP requests, credentials and ports out of test logs."""

            def do_POST(self):  # pylint: disable=invalid-name
                """Accept fake login or a fixed read-only discovery call."""
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append((self.path, body))
                value = (
                    {"access_token": "test-token"}
                    if self.path.endswith("/login")
                    else {"api_version": 1, "result": {"ip": body.get("ip")}}
                )
                self.respond(value)

            def do_GET(self):  # pylint: disable=invalid-name
                """Serve the deployed vocabulary."""
                calls.append((self.path, None))
                self.respond({"api_version": 1, "result": {"keywords": ["ip", "tag"]}})

            def respond(self, value):
                """Send bounded JSON with a normal HTTP response."""
                raw = json.dumps(value).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "config.yaml"
                path.write_text(
                    json.dumps(
                        {
                            "hostname": f"http://127.0.0.1:{httpd.server_port}",
                            "username": "reader",
                            "password": "test-secret",
                        }
                    )
                )
                path.chmod(0o600)
                params = StdioServerParameters(
                    command=sys.executable,
                    args=["-m", "plum_virion", "--config", str(path)],
                    cwd=folder,
                )
                async with asyncio.timeout(20):
                    async with stdio_client(params) as (read, write):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            self.assertEqual(len((await session.list_tools()).tools), 7)
                            result = await session.call_tool(
                                "show_ip", {"ip": "2001:db8::1"}
                            )
                            self.assertFalse(result.isError, str(result))
                            self.assertEqual(
                                result.structuredContent["ip"], "2001:db8::1"
                            )
                            self.assertFalse(
                                (await session.call_tool("search_help", {})).isError
                            )
            self.assertEqual(sum(path.endswith("/login") for path, _ in calls), 1)
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)
