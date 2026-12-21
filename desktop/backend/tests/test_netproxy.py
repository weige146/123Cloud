from __future__ import annotations

import asyncio
import os
import unittest
from unittest.mock import patch

import httpx

from app.netproxy import format_error, pan_proxy_kwargs, pan_proxy_url
from app.pan115_transfer import Pan115TransferClient


class FormatErrorTests(unittest.TestCase):
    def test_empty_network_error_gets_chinese_label(self):
        # httpx ConnectTimeout 的 str() 为空，曾让日志只剩「任务失败：账号：」
        self.assertEqual(format_error(httpx.ConnectTimeout("")), "连接超时（ConnectTimeout）")
        self.assertEqual(format_error(httpx.ReadTimeout("")), "读取超时（ReadTimeout）")
        self.assertEqual(format_error(TimeoutError()), "请求超时（TimeoutError）")

    def test_message_is_kept_as_is(self):
        self.assertEqual(format_error(ValueError("[errno 4100010] 分享已取消")), "[errno 4100010] 分享已取消")

    def test_unknown_empty_error_falls_back_to_type_name(self):
        self.assertEqual(format_error(RuntimeError()), "RuntimeError")


class PanProxyTests(unittest.TestCase):
    def test_unset_env_means_direct(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(pan_proxy_url())
            self.assertEqual(pan_proxy_kwargs(), {})

    def test_env_sets_proxy(self):
        with patch.dict(os.environ, {"CLOUD123_PAN_PROXY": " http://127.0.0.1:7890 "}):
            self.assertEqual(pan_proxy_url(), "http://127.0.0.1:7890")
            self.assertEqual(pan_proxy_kwargs(), {"proxy": "http://127.0.0.1:7890"})


class LocalRequestRetryTests(unittest.TestCase):
    def _client_with_transport(self, handler) -> Pan115TransferClient:
        client = Pan115TransferClient("cookie")
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)
        return client

    def test_get_retries_transient_connect_timeout(self):
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] < 3:
                raise httpx.ConnectTimeout("", request=request)
            return httpx.Response(200, json={"state": True, "id": "123"})

        async def run():
            client = self._client_with_transport(handler)
            try:
                with patch("app.pan115_transfer.PAN115_SHARE_LIST_RETRY_BASE_MS", 1):
                    return await client.get_local_dir_id("/电影")
            finally:
                await client.close()

        self.assertEqual(asyncio.run(run()), "123")
        self.assertEqual(calls["n"], 3)

    def test_get_gives_up_after_attempts(self):
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            raise httpx.ConnectTimeout("", request=request)

        async def run():
            client = self._client_with_transport(handler)
            try:
                with patch("app.pan115_transfer.PAN115_SHARE_LIST_RETRY_BASE_MS", 1):
                    await client.get_local_dir_id("/电影")
            finally:
                await client.close()

        with self.assertRaises(httpx.ConnectTimeout):
            asyncio.run(run())
        self.assertEqual(calls["n"], 3)

    def test_non_get_is_not_retried(self):
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            raise httpx.ConnectTimeout("", request=request)

        async def run():
            client = self._client_with_transport(handler)
            try:
                await client._request_json("https://webapi.115.com/rb/delete", "删除", method="POST")
            finally:
                await client.close()

        with self.assertRaises(httpx.ConnectTimeout):
            asyncio.run(run())
        self.assertEqual(calls["n"], 1)

    def test_expired_cookie_is_not_retried(self):
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(200, json={"state": False, "errno": 990001, "error": "需要登录"})

        async def run():
            client = self._client_with_transport(handler)
            try:
                await client.get_local_dir_id("/电影")
            finally:
                await client.close()

        with self.assertRaises(ValueError):
            asyncio.run(run())
        self.assertEqual(calls["n"], 1)


if __name__ == "__main__":
    unittest.main()
