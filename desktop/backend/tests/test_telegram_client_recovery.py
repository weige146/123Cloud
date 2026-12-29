"""Telegram 共享连接池假死（代理隧道泄漏连接槽位）自愈测试。"""

import asyncio
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app.submission as submission
from app.submission import _telegram_pool_is_stuck, telegram_post


class _FakeConn:
    def __init__(self, idle=False, closed=False):
        self._idle = idle
        self._closed = closed

    def is_idle(self):
        return self._idle

    def is_closed(self):
        return self._closed


class _FakeRequest:
    def __init__(self, queued):
        self._queued = queued

    def is_queued(self):
        return self._queued


class TelegramClientRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_pool_stuck_detector_recognizes_real_tunnel_leak(self):
        """本地假代理：CONNECT 成功但 TLS 握手不应答，复现 httpcore 槽位永久泄漏。"""

        async def fake_proxy(reader, writer):
            try:
                await reader.readuntil(b"\r\n\r\n")
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                await asyncio.sleep(5)
            except Exception:
                pass
            finally:
                writer.close()

        server = await asyncio.start_server(fake_proxy, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        transport = httpx.AsyncHTTPTransport(
            proxy=f"http://127.0.0.1:{port}",
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1, keepalive_expiry=30.0),
        )
        client = httpx.AsyncClient(transport=transport, timeout=0.8)
        try:
            with self.assertRaises(httpx.TimeoutException):
                await client.post("https://api.telegram.org/botx/getMe", json={})
            self.assertTrue(_telegram_pool_is_stuck(client))
            # 槽位漏满后同一 client 只会一直 PoolTimeout
            with self.assertRaises(httpx.PoolTimeout):
                await client.post("https://api.telegram.org/botx/getMe", json={})
            self.assertTrue(_telegram_pool_is_stuck(client))
        finally:
            await client.aclose()
            server.close()
            await server.wait_closed()

    async def test_pool_detector_ignores_normal_busy_pool(self):
        pool = types.SimpleNamespace(
            _max_connections=1,
            _connections=[_FakeConn(idle=False)],
            _requests=[_FakeRequest(queued=False)],
        )
        client = types.SimpleNamespace(_transport=types.SimpleNamespace(_pool=pool))
        self.assertFalse(_telegram_pool_is_stuck(client))

    async def test_telegram_post_recycles_shared_client_after_pool_timeout(self):
        class BrokenClient:
            def __init__(self):
                pool = types.SimpleNamespace(
                    _max_connections=1,
                    _connections=[_FakeConn(idle=False)],
                    _requests=[],
                )
                self._transport = types.SimpleNamespace(_pool=pool)
                self.is_closed = False
                self.aclose_calls = 0

            async def post(self, *args, **kwargs):
                raise httpx.PoolTimeout("pool timeout")

            async def aclose(self):
                self.aclose_calls += 1
                self.is_closed = True

        class HealthyClient:
            def __init__(self):
                self.is_closed = False
                self.requests = []

            async def post(self, *args, **kwargs):
                self.requests.append((args, kwargs))
                return types.SimpleNamespace(
                    status_code=200,
                    headers={"content-type": "application/json"},
                    json=lambda: {"ok": True, "result": {"message_id": 42}},
                )

            async def aclose(self):
                self.is_closed = True

        broken = BrokenClient()
        healthy = HealthyClient()
        with patch.object(submission, "_telegram_client", broken), \
                patch.object(submission, "_telegram_client_loop", asyncio.get_running_loop()), \
                patch.object(submission, "_telegram_client_managed", True), \
                patch.object(submission, "_new_telegram_client", return_value=healthy):
            result = await telegram_post("token", "sendMessage", {"chat_id": 1, "text": "hi"})

        self.assertEqual(result, {"message_id": 42})
        self.assertEqual(len(healthy.requests), 1)
        await asyncio.sleep(0)
        self.assertEqual(broken.aclose_calls, 1)


if __name__ == "__main__":
    unittest.main()
