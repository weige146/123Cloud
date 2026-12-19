from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from app.session_store import SessionStore
from app.pan115_transfer import PAN123_OFFLINE_USER_AGENT, Pan115TransferClient
from app.pan123 import Pan123Error
from app.transfer_pipeline import TransferPipeline
from app.transfer_service import TransferService


class TransferServiceTests(unittest.TestCase):
    def test_pan123_share_copy_scheduler_runs_only_one_copy_task(self):
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                store = SessionStore(Path(directory))
                store.write_config({"transfer": {"concurrency": 5}})
                for task_id, created_at in (("copy-1", "2026-07-30T01:00:00+00:00"), ("copy-2", "2026-07-30T01:00:01+00:00")):
                    store.save_transfer_task({
                        "id": task_id,
                        "kind": "pan123_share_copy",
                        "status": "queued",
                        "shareCode": task_id,
                        "createdAt": created_at,
                    })
                service = TransferService(store)
                service._run_task_safely_wrapper = AsyncMock()  # type: ignore[method-assign]
                service._notify_task_progress = AsyncMock()  # type: ignore[method-assign]

                await service._process_loop()
                await asyncio.sleep(0)

                self.assertEqual(store.get_transfer_task("copy-1")["status"], "running")
                self.assertEqual(store.get_transfer_task("copy-2")["status"], "queued")
                self.assertEqual(service._active_pan123_share_copy_task_id, "copy-1")
                service._run_task_safely_wrapper.assert_awaited_once()  # type: ignore[attr-defined]
                await service.close()

        asyncio.run(run())

    def test_pan123_share_copy_stages_share_via_md5_reuse(self):
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                service = TransferService(SessionStore(Path(directory)))
                open_client = AsyncMock()
                open_client.create_folder = AsyncMock(side_effect=["555"])
                open_client.md5_reuse = AsyncMock(side_effect=[999, 0])
                service._create_pan123_client = AsyncMock(return_value=open_client)  # type: ignore[method-assign]
                service._pan123_share_client.list_share_root_items = AsyncMock(  # type: ignore[method-assign]
                    return_value=[{"FileId": 11, "FileName": "剧集", "Type": 1, "Size": 0}]
                )
                service._pan123_share_client.list_share_items = AsyncMock(  # type: ignore[method-assign]
                    return_value=[
                        {"FileId": 12, "FileName": "a.mkv", "Type": 0, "Size": 100, "Etag": "a" * 32},
                        {"FileId": 13, "FileName": "b.mkv", "Type": 0, "Size": 200, "Etag": "b" * 32},
                    ]
                )
                service._save_transfer_task = AsyncMock(return_value=True)  # type: ignore[method-assign]
                service._notify_task = AsyncMock()  # type: ignore[method-assign]
                task = {
                    "id": "copy-1",
                    "kind": "pan123_share_copy",
                    "status": "running",
                    "shareUrl": "https://www.123pan.com/s/demo",
                    "receiveCode": "",
                    "targetDirId": "456",
                    "files": [],
                    "totalFiles": 0,
                    "doneFiles": 0,
                    "logs": [],
                }
                with patch("app.transfer_service._delay", new=AsyncMock()) as delay:
                    await service._run_pan123_share_copy(task, {})

                # 目录复刻：分享里的「剧集」文件夹被建到目标目录 456 下，文件秒传进 555
                open_client.create_folder.assert_awaited_once_with("456", "剧集")
                self.assertEqual(open_client.md5_reuse.await_args_list[0].args, ("555", "a.mkv", "a" * 32, 100))
                self.assertEqual(task["status"], "partial")
                self.assertEqual(task["files"][0]["status"], "success")
                self.assertEqual(task["files"][0]["method"], "123_folder")
                self.assertEqual(task["files"][1]["status"], "success")
                self.assertEqual(task["files"][1]["id"], "999")
                self.assertEqual(task["files"][2]["status"], "failed")
                self.assertIn("MD5", task["files"][2]["error"])
                self.assertGreaterEqual(delay.await_count, 1)
                await service.close()

        asyncio.run(run())

    def test_pan123_share_copy_finalizes_existing_files_without_relisting(self):
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                service = TransferService(SessionStore(Path(directory)))
                service._create_pan123_client = AsyncMock()  # type: ignore[method-assign]
                service._pan123_share_client.list_share_root_items = AsyncMock()  # type: ignore[method-assign]
                service._save_transfer_task = AsyncMock(return_value=True)  # type: ignore[method-assign]
                service._notify_task = AsyncMock()  # type: ignore[method-assign]
                task = {
                    "id": "copy-1",
                    "kind": "pan123_share_copy",
                    "status": "running",
                    "shareUrl": "https://www.123pan.com/s/demo",
                    "receiveCode": "",
                    "targetDirId": "123",
                    "files": [{"id": "1", "name": "a.mkv", "status": "success", "size": 1}],
                    "totalFiles": 1,
                    "doneFiles": 1,
                    "logs": [],
                }

                await service._run_pan123_share_copy(task, {})

                # 新行为：收尾前会核对一次分享列表确认无遗漏文件
                self.assertLessEqual(service._pan123_share_client.list_share_root_items.await_count, 1)  # type: ignore[attr-defined]
                self.assertEqual(task["status"], "success")
                await service.close()

        asyncio.run(run())

    def test_enqueue_pan123_share_copy_uses_existing_target_dir_without_transfer_enabled(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            store.write_config({"transfer": {"enabled": False, "targetDirId": "456"}})
            service = TransferService(store)
            service.kick = lambda: None  # type: ignore[method-assign]

            task = asyncio.run(service.enqueue_pan123_share_copy(
                "https://www.123pan.com/s/demo",
                "ABCD",
                {"shareKey": "demo", "shareName": "Demo", "userId": 789},
                "test",
            ))

            self.assertEqual(task["kind"], "pan123_share_copy")
            self.assertEqual(task["targetDirId"], "456")
            self.assertEqual(task["shareOwnerUserId"], 789)

    def test_enqueue_share_requires_receive_code_before_creating_task(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            store.write_config({"transfer": {"enabled": True}})
            service = TransferService(store)
            service.kick = lambda: None  # type: ignore[method-assign]

            with self.assertRaisesRegex(RuntimeError, "缺少提取码"):
                asyncio.run(service.enqueue_from_text("https://115.com/s/demo-share", "test"))

            self.assertEqual(store.list_transfer_tasks(10), [])

    def test_enqueue_local_path_uses_existing_task_queue_and_dedupes_path(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            store.write_config({
                "transfer": {
                    "enabled": True,
                    "pan115Cookie": "UID=1; CID=x; SEID=y",
                    "targetDirId": "0",
                    "pauseEnabled": False,
                }
            })
            service = TransferService(store)
            service.kick = lambda: None  # type: ignore[method-assign]

            task = asyncio.run(service.enqueue_local_path("/云下载/待搬运", "test"))

            self.assertEqual(task["status"], "queued")
            self.assertEqual(task["sourceText"], "/云下载/待搬运")
            self.assertEqual(task["shareCode"], "local:/云下载/待搬运")
            self.assertTrue(task["shareUrl"].startswith("115://local?"))
            self.assertEqual(task["files"], [])

            with self.assertRaisesRegex(RuntimeError, "已有未完成任务"):
                asyncio.run(service.enqueue_local_path("/云下载/待搬运", "test"))

    def test_enqueue_local_path_accepts_cid_reference(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            store.write_config({
                "transfer": {
                    "enabled": True,
                    "pan115Cookie": "UID=1; CID=x; SEID=y",
                    "targetDirId": "0",
                    "pauseEnabled": False,
                }
            })
            service = TransferService(store)
            service.kick = lambda: None  # type: ignore[method-assign]

            task = asyncio.run(service.enqueue_local_path("123456", "test"))

            self.assertEqual(task["sourceText"], "cid:123456")
            self.assertEqual(task["shareCode"], "local:cid:123456")
            self.assertEqual(task["shareUrl"], "115://local?cid=123456")
            self.assertEqual(task["title"], "115 本地盘 CID 123456")

    def test_local_source_account_comes_from_pan115_helper_config(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            store.write_config({
                "transfer": {
                    "enabled": True,
                    "pan115Cookie": "搬运池|UID=pool; CID=x; SEID=y",
                    "targetDirId": "0",
                }
            })
            store.write_submission_config({
                "pan115Helper": {
                    "pan115Cookie": "助手源账号|UID=helper; CID=a; SEID=b",
                }
            })
            service = TransferService(store)

            account = service._local_source_pan115_account()

            self.assertEqual(account["name"], "115 助手：助手源账号")
            self.assertEqual(account["cookie"], "UID=helper; CID=a; SEID=b")

    def test_local_source_account_requires_pan115_helper_cookie(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            store.write_config({
                "transfer": {
                    "enabled": True,
                    "pan115Cookie": "搬运池|UID=pool; CID=x; SEID=y",
                    "targetDirId": "0",
                }
            })
            service = TransferService(store)

            with self.assertRaisesRegex(RuntimeError, "115 助手 Cookie"):
                service._local_source_pan115_account()

    def test_pan115_local_dir_id_accepts_cid_without_path_lookup(self):
        async def run() -> None:
            client = Pan115TransferClient("UID=1; CID=x; SEID=y")
            try:
                self.assertEqual(await client.get_local_dir_id("cid:98765"), "98765")
                self.assertEqual(await client.get_local_dir_id("98765"), "98765")
            finally:
                await client.close()

        asyncio.run(run())

    def test_local_download_url_is_signed_for_pan123_offline_user_agent(self):
        async def run() -> None:
            client = Pan115TransferClient("UID=1; CID=x; SEID=y")
            client.get_user_id = AsyncMock(return_value="1")  # type: ignore[method-assign]
            client._client.post = AsyncMock(return_value=httpx.Response(  # type: ignore[method-assign]
                200,
                json={"state": True, "data": {"url": {"url": "https://cdn.invalid/file.mkv"}}},
            ))
            try:
                url = await client.get_local_download_url("pickcode")
            finally:
                await client.close()

            self.assertEqual(url, "https://cdn.invalid/file.mkv")
            headers = client._client.post.await_args.kwargs["headers"]  # type: ignore[attr-defined]
            self.assertEqual(headers["user-agent"], PAN123_OFFLINE_USER_AGENT)

        asyncio.run(run())

    def test_reset_running_transfer_tasks_restores_running_files_to_pending(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            store.save_transfer_task({
                "id": "task-1",
                "source": "test",
                "sourceText": "/云下载",
                "shareUrl": "115://local?path=%2F%E4%BA%91%E4%B8%8B%E8%BD%BD",
                "shareCode": "local:/云下载",
                "status": "running",
                "totalFiles": 2,
                "doneFiles": 1,
                "files": [
                    {"id": "1", "name": "done.mkv", "status": "success", "offlineTaskId": 11},
                    {"id": "2", "name": "running.mkv", "status": "running", "offlineTaskId": 12},
                ],
                "logs": [],
                "createdAt": "2026-07-24T00:00:00Z",
                "updatedAt": "2026-07-24T00:00:00Z",
            })

            self.assertEqual(store.reset_running_transfer_tasks(), 1)
            task = store.get_transfer_task("task-1")

            self.assertIsNotNone(task)
            assert task is not None
            self.assertEqual(task["status"], "queued")
            self.assertEqual(task["files"][0]["status"], "success")
            self.assertEqual(task["files"][1]["status"], "pending")
            self.assertEqual(task["files"][1]["offlineTaskId"], 12)
            self.assertEqual(task["files"][1]["error"], "服务重启后重试")

    def test_pan115_request_queue_serializes_concurrent_jobs_without_self_waiting(self):
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                store = SessionStore(Path(directory))
                store.write_config({"transfer": {"downloadMinIntervalMs": 0}})
                service = TransferService(store)
                completed = []

                async def job(index: int) -> int:
                    completed.append(index)
                    return index

                results = await asyncio.wait_for(
                    asyncio.gather(*[service._enqueue_pan115_download(lambda index=index: job(index)) for index in range(5)]),
                    timeout=1,
                )

                self.assertEqual(results, [0, 1, 2, 3, 4])
                self.assertEqual(completed, [0, 1, 2, 3, 4])

        asyncio.run(run())

    def test_local_download_url_submits_after_a_403_preflight(self):
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                store = SessionStore(Path(directory))
                store.write_config({"transfer": {"downloadMaxAttempts": 1, "downloadMinIntervalMs": 0}})
                service = TransferService(store)
                service._validate_pan115_download_url = AsyncMock(side_effect=RuntimeError("115 直链预检返回 HTTP 403"))  # type: ignore[method-assign]

                pan115 = AsyncMock()
                pan115.get_local_download_url.return_value = "https://example.invalid/download"
                task = {"shareCode": "local:cid:1", "logs": []}
                file = {"id": "1", "name": "episode.mkv", "sourceType": "115_local", "pickCode": "pickcode"}

                download_url = await service._get_pan115_download_url(task, file, pan115)

                self.assertEqual(download_url, "https://example.invalid/download")
                pan115.get_local_download_url.assert_awaited_once_with("pickcode")
                self.assertTrue(any("交由 123 离线验证" in item["message"] for item in task["logs"]))

        asyncio.run(run())

    # ------------------------------------------------------------------
    # 管线测试（解析→规划→秒传→离线→等待→收尾）
    # ------------------------------------------------------------------
    def _make_pipeline(self, files, pan123, saved_tasks=None, share_code="abc", concurrency=5):
        """构建带桩服务的 TransferPipeline。files 是"分享解析结果"。"""
        # 离线状态默认 done：大小-only 认领现在要求状态 done 才放行
        try:
            if not isinstance(pan123.get_offline_process.return_value, dict):
                pan123.get_offline_process.return_value = {"status": 2, "process": 100}
        except Exception:
            pass

        class PipelineServiceStub:
            def __init__(self):
                self.saved_tasks = saved_tasks if saved_tasks is not None else []

            async def _get_transfer_config(self):
                return {"targetDirId": "0", "offlinePollMs": 50, "offlineMaxPolls": 60, "concurrency": concurrency}

            def _max_offline_slots(self, config):
                return 3

            async def _create_pan123_client(self):
                return pan123

            def _filter_live_accounts(self, accounts, task=None):
                return accounts or [{"name": "Cookie 1", "cookie": "UID=1; CID=x; SEID=y"}]

            def _local_source_pan115_account(self):
                raise RuntimeError("115 助手未配置")

            def _local_source_account_or_none(self):
                return None

            def _fallback_account(self):
                return {"name": "默认 Cookie", "cookie": "UID=1; CID=x; SEID=y"}

            async def _save_transfer_task(self, task):
                self.saved_tasks.append([
                    {
                        "method": item.get("method"),
                        "offlineStatus": item.get("offlineStatus"),
                        "offlineTaskId": item.get("offlineTaskId"),
                        "sourceUrl": item.get("sourceUrl"),
                    }
                    for item in task.get("files", [])
                ])
                return True

            async def _remember_transfer_hash(self, file, pan123_file, share_to_cloud=False):
                return None

            async def _remember_known_transfer_hash(self, file, etag):
                return None

            async def _delete_115_source_after_success_if_needed(self, task, file, account):
                return None

            async def _get_pan115_download_url(self, task, file, client, account=None):
                return f"https://115.invalid/{file['id']}"

            def _get_offline_submit_semaphore(self):
                return asyncio.Semaphore(3)

            async def try_acquire_offline_slot(self):
                self.offline_slots_in_use = getattr(self, "offline_slots_in_use", 0) + 1
                self.offline_slots_peak = max(getattr(self, "offline_slots_peak", 0), self.offline_slots_in_use)
                return True

            async def release_offline_slot(self):
                self.offline_slots_in_use = getattr(self, "offline_slots_in_use", 1) - 1

            @asynccontextmanager
            async def offline_submit_pacing(self):
                yield

            async def _inspect_pan115_share(self, task, link, accounts, fallback_cookie, on_file=None):
                if on_file is None:
                    return {"accountIndex": 0, "inspection": {"title": "Demo", "files": files}}
                # 模拟"边遍历边回调"：每发现一个文件立刻交给管线
                for file in files:
                    await on_file(file)
                return {"accountIndex": 0, "inspection": {"title": "Demo", "files": []}}

        stub = PipelineServiceStub()
        task = {
            "id": "task-1",
            "source": "test",
            "sourceText": "https://115.com/s/abc",
            "shareUrl": "https://115.com/s/abc",
            "shareCode": share_code,
            "receiveCode": "pass",
            "title": "Demo",
            "status": "running",
            "totalFiles": 0,
            "doneFiles": 0,
            "files": [],
            "logs": [],
        }
        pipeline = TransferPipeline(stub, task, {"targetDirId": "0", "offlinePollMs": 50, "offlineMaxPolls": 60, "concurrency": concurrency})
        return pipeline, stub, task

    def test_pipeline_processes_one_file_at_a_time_and_blocks_at_capacity(self):
        """逐文件流水：秒传→离线一个文件走完再吃下一个，凑满并发就先堵住。

        这里把并发压到 2：任何新文件开跑前，离线流程里未落地的文件数都必须
        小于 2（否则说明没堵住，一口气又吃了第三个）。
        """
        async def run() -> None:
            files = [
                {
                    "id": str(index),
                    "name": f"episode-{index}.mkv",
                    "size": index * 1024,
                    "path": ["Season 1"],
                    "status": "pending",
                    "sourceType": "115_share",
                }
                for index in range(1, 5)
            ]
            pan123 = AsyncMock()
            pan123.clientKind = "openapi"
            pan123.ensure_path.return_value = "99"
            created: list[dict] = []
            task_ids = iter([201, 202, 203, 204])

            async def list_files(dir_id):
                if str(dir_id) == "99":
                    return [dict(item) for item in created]
                return []

            async def create_offline(_url, _dir_id, filename):
                created.append({"fileId": 300 + len(created), "filename": filename, "size": next(s for s in [1024, 2048, 3072, 4096] if s not in [c["size"] for c in created]), "type": 0})
                return next(task_ids)

            pan123.list_files.side_effect = list_files
            pan123.create_offline_download.side_effect = create_offline
            pan123.find_file_by_size.return_value = None

            pipeline, _stub, task = self._make_pipeline(files, pan123, concurrency=2)
            pipeline.offline.max_inflight = 2
            starts: list[int] = []
            original_reuse = pipeline._reuse_one

            async def spy_reuse(file):
                starts.append(pipeline.offline.unresolved_count())
                return await original_reuse(file)

            pipeline._reuse_one = spy_reuse
            with patch("app.transfer_pipeline.Pan115TransferClient", MagicMock()), \
                    patch("app.transfer_pipeline._delay", new=AsyncMock()):
                await pipeline.run()

            self.assertEqual(len(starts), 4)
            # 每次开始新文件时，离线流程里最多只有 1 个还没落地
            self.assertTrue(all(count < 2 for count in starts), starts)
            self.assertEqual(pan123.create_offline_download.await_count, 4)
            self.assertTrue(all(file["status"] == "success" for file in task["files"]))

        asyncio.run(run())

    def test_pipeline_streams_and_starts_first_file_before_discovery_ends(self):
        """边发现边搬：第一个文件一列出来就开搬，不等整棵目录树遍历完。"""
        async def run() -> None:
            files = [
                {"id": "1", "name": "episode-1.mkv", "size": 1024, "path": [], "status": "pending",
                 "sourceType": "115_share", "sha1": "a" * 40},
                {"id": "2", "name": "episode-2.mkv", "size": 2048, "path": [], "status": "pending",
                 "sourceType": "115_share", "sha1": "b" * 40},
            ]
            pan123 = AsyncMock()
            pan123.clientKind = "openapi"
            pan123.ensure_path.return_value = "99"
            pan123.list_files.return_value = []
            pan123.sha1_reuse.side_effect = [9001, 9002]
            pan123.find_file_by_size.return_value = None

            pipeline, stub, task = self._make_pipeline(files, pan123)
            reused: list[str] = []
            original_reuse = pipeline._reuse_one

            async def spy_reuse(file):
                reused.append(file["id"])
                return await original_reuse(file)

            pipeline._reuse_one = spy_reuse
            first_reused = asyncio.Event()

            async def inspect(_task, _link, _accounts, _cookie, on_file=None):
                await on_file(files[0])
                # 第一个文件已经丢进队列：此处必须能在遍历结束前看到它被搬运
                await asyncio.wait_for(first_reused.wait(), timeout=2)
                await on_file(files[1])
                return {"accountIndex": 0, "inspection": {"title": "Demo", "files": []}}

            stub._inspect_pan115_share = inspect

            async def watch() -> None:
                while not reused:
                    await asyncio.sleep(0.01)
                first_reused.set()

            watcher = asyncio.create_task(watch())
            with patch("app.transfer_pipeline.Pan115TransferClient", MagicMock()), \
                    patch("app.transfer_pipeline._delay", new=AsyncMock()):
                await asyncio.gather(pipeline.run(), watcher)

            self.assertEqual(reused, ["1", "2"])
            self.assertEqual(task["totalFiles"], 2)
            self.assertTrue(all(file["status"] == "success" for file in task["files"]))

        asyncio.run(run())

    def test_pipeline_stops_discovery_when_offline_capacity_is_full(self):
        """背压：离线流程凑满并发且都没落地时，目录遍历必须停下来等（不把整盘读完）。"""
        async def run() -> None:
            sizes = {f"episode-{index}.mkv": index * 1024 for index in range(1, 6)}
            files = [
                {"id": str(index), "name": f"episode-{index}.mkv", "size": sizes[f"episode-{index}.mkv"],
                 "path": [], "status": "pending", "sourceType": "115_share"}
                for index in range(1, 6)
            ]
            pan123 = AsyncMock()
            pan123.clientKind = "openapi"
            pan123.ensure_path.return_value = "99"
            created: list[dict] = []
            allow_landing = {"value": False}

            async def list_files(dir_id):
                return [dict(item) for item in created] if allow_landing["value"] else []

            async def create_offline(_url, _dir_id, filename):
                created.append({"fileId": 300 + len(created), "filename": filename, "size": sizes[filename], "type": 0})
                return 400 + len(created)

            pan123.list_files.side_effect = list_files
            pan123.create_offline_download.side_effect = create_offline
            pan123.find_file_by_size.return_value = None

            pipeline, stub, task = self._make_pipeline(files, pan123, concurrency=1)
            pipeline.offline.max_inflight = 1
            discovered = {"count": 0}

            async def inspect(_task, _link, _accounts, _cookie, on_file=None):
                for file in files:
                    await on_file(file)
                    discovered["count"] += 1
                return {"accountIndex": 0, "inspection": {"title": "Demo", "files": []}}

            stub._inspect_pan115_share = inspect

            async def controller() -> None:
                for _ in range(600):
                    if discovered["count"] >= 3:
                        break
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.1)
                # 并发为 1：1 个已提交在飞 + 1 个被堵住的 worker + 最多 2 个队列预取，
                # 遍历绝不能把 5 个文件一口气读完
                self.assertLess(discovered["count"], 5)
                self.assertGreaterEqual(discovered["count"], 3)
                self.assertEqual(pan123.create_offline_download.await_count, 1)
                allow_landing["value"] = True

            async def fast_delay(_ms):
                # 让出事件循环：离线完成检测和遍历/搬运才能交替推进
                await asyncio.sleep(0.01)

            with patch("app.transfer_pipeline.Pan115TransferClient", MagicMock()), \
                    patch("app.transfer_pipeline._delay", new=fast_delay):
                await asyncio.gather(pipeline.run(), controller())

            self.assertEqual(discovered["count"], 5)
            self.assertEqual(pan123.create_offline_download.await_count, 5)
            self.assertTrue(all(file["status"] == "success" for file in task["files"]))
            self.assertEqual(task["totalFiles"], 5)

        asyncio.run(run())

    def test_phase_stream_merges_pending_files_from_previous_run(self):
        """断点续跑：旧记录里的未完成文件先搬，新遍历到的同 key 文件不重复入队。"""
        async def run() -> None:
            old_file = {
                "id": "old", "name": "old.mkv", "size": 4096, "path": ["Season 1"],
                "status": "pending", "sourceType": "115_share", "sha1": "c" * 40,
            }
            new_files = [
                {"id": "new-1", "name": "new-1.mkv", "size": 1024, "path": [], "status": "pending",
                 "sourceType": "115_share", "sha1": "d" * 40},
                {"id": "new-2", "name": "new-2.mkv", "size": 2048, "path": [], "status": "pending",
                 "sourceType": "115_share", "sha1": "e" * 40},
            ]
            pan123 = AsyncMock()
            pan123.clientKind = "openapi"
            pan123.ensure_path.return_value = "99"
            pan123.list_files.return_value = []
            pan123.sha1_reuse.return_value = 9500
            pan123.find_file_by_size.return_value = None

            pipeline, stub, task = self._make_pipeline(new_files, pan123)
            task["files"] = [old_file]
            task["totalFiles"] = 1
            with patch("app.transfer_pipeline.Pan115TransferClient", MagicMock()), \
                    patch("app.transfer_pipeline._delay", new=AsyncMock()):
                await pipeline.run()

            self.assertEqual(task["totalFiles"], 3)
            self.assertEqual(len(task["files"]), 3)
            self.assertTrue(all(file["status"] == "success" for file in task["files"]))
            self.assertEqual({file["id"] for file in task["files"]}, {"old", "new-1", "new-2"})

        asyncio.run(run())

    def test_save_progress_throttles_full_task_rewrites_on_large_tasks(self):
        """大任务（>300 个文件）时按间隔落库，不再每搬一个文件就全量重写 JSON。"""
        async def run() -> None:
            files = [
                {"id": str(index), "name": f"episode-{index}.mkv", "size": 1024, "path": [],
                 "status": "pending", "sourceType": "115_share"}
                for index in range(400)
            ]
            pipeline, stub, task = self._make_pipeline(files, AsyncMock())
            task["files"] = files
            task["totalFiles"] = len(files)
            await pipeline._save_progress(force=True)
            for _ in range(50):
                ok = await pipeline._save_progress()
                self.assertTrue(ok)
            # 连续调用间隔远小于节流阈值：只有 force 那一次真正落库
            self.assertEqual(len(stub.saved_tasks), 1)
            self.assertEqual(task["doneFiles"], 0)

        asyncio.run(run())

    def test_pipeline_submits_one_offline_task_per_file(self):
        async def run() -> None:
            files = [
                {
                    "id": str(index),
                    "name": f"episode-{index}.mkv",
                    "size": index * 1024,
                    "path": ["Season 1"],
                    "status": "pending",
                    "sourceType": "115_share",
                }
                for index in range(1, 6)
            ]
            pan123 = AsyncMock()
            pan123.clientKind = "openapi"
            pan123.ensure_path.return_value = "99"
            state = {"created": set()}
            task_ids = iter([101, 102, 103, 104, 105])

            async def list_files(dir_id):
                if str(dir_id) == "99":
                    return [
                        {"fileId": int(item["id"]), "filename": item["name"], "size": item["size"], "type": 0}
                        for item in files if item["name"] in state["created"]
                    ]
                return []

            async def create_offline(_url, _dir_id, _filename):
                state["created"].add(_filename)
                return next(task_ids)

            pan123.list_files.side_effect = list_files
            pan123.create_offline_download.side_effect = create_offline
            pan123.find_file_by_size.return_value = None

            pipeline, _stub, task = self._make_pipeline(files, pan123)
            with patch("app.transfer_pipeline.Pan115TransferClient", MagicMock()), \
                    patch("app.transfer_pipeline._delay", new=AsyncMock()):
                await pipeline.run()

            self.assertEqual(pan123.create_offline_download.await_count, 5)
            submitted_names = {call.args[2] for call in pan123.create_offline_download.await_args_list}
            self.assertEqual(submitted_names, {file["name"] for file in files})
            self.assertEqual({file["offlineTaskId"] for file in task["files"]}, {101, 102, 103, 104, 105})
            self.assertTrue(all(file["status"] == "success" for file in task["files"]))
            self.assertEqual(task["status"], "success")

        asyncio.run(run())

    def test_pipeline_persists_offline_intent_before_creating_remote_task(self):
        async def run() -> None:
            files = [{"id": "1", "name": "episode.mkv", "size": 1024, "path": [], "status": "pending", "sourceType": "115_share"}]
            pan123 = AsyncMock()
            pan123.clientKind = "openapi"
            pan123.ensure_path.return_value = "9"
            state = {"downloaded": False}
            saved_tasks = []

            async def list_files(dir_id):
                if state["downloaded"]:
                    return [{"fileId": 99, "filename": "episode.mkv", "size": 1024, "type": 0}]
                return []

            async def create_offline(_url, _dir_id, _filename):
                # 创建远端任务时，"准备提交"的意图必须已经落库
                assert any(
                    item.get("method") == "offline"
                    and item.get("offlineStatus") == "submitting"
                    and item.get("sourceUrl")
                    and not item.get("offlineTaskId")
                    for snapshot in saved_tasks for item in snapshot
                )
                state["downloaded"] = True
                return 777

            pan123.list_files.side_effect = list_files
            pan123.create_offline_download.side_effect = create_offline
            pan123.find_file_by_size.return_value = None

            pipeline, _stub, task = self._make_pipeline(files, pan123, saved_tasks=saved_tasks)
            with patch("app.transfer_pipeline.Pan115TransferClient", MagicMock()), \
                    patch("app.transfer_pipeline._delay", new=AsyncMock()):
                await pipeline.run()

            self.assertTrue(any(
                item.get("offlineTaskId") == 777 for snapshot in saved_tasks for item in snapshot
            ))
            self.assertEqual(task["files"][0]["status"], "success")
            self.assertEqual(task["files"][0]["offlineTaskId"], 777)

        asyncio.run(run())

    def test_pipeline_restart_with_submission_intent_keeps_waiting_for_previous_task(self):
        """重启续跑：上次提交过离线任务的文件不再被判死。

        OpenAPI 查不到离线列表（恒为空）≠ 任务不存在：宁可按"任务仍在"继续等，
        也不立即重提制造重复任务；真死了有超时兜底有限重提。
        """
        async def run() -> None:
            files = [{
                "id": "1",
                "name": "episode.mkv",
                "size": 1024,
                "path": [],
                "status": "pending",
                "method": "offline",
                "offlineStatus": "submitting",
                "sourceUrl": "https://115.invalid/episode",
            }]
            pan123 = AsyncMock()
            pan123.clientKind = "openapi"
            pan123.ensure_path.return_value = "9"
            pan123.list_files.return_value = []
            pan123.find_file_by_size.return_value = None
            pan123.list_offline_tasks.return_value = []

            pipeline, _stub, task = self._make_pipeline(files, pan123)

            class _StopLoop(Exception):
                pass

            saves = {"n": 0}
            orig_save = _stub._save_transfer_task

            async def stop_after_first_save(task_):
                saves["n"] += 1
                if saves["n"] >= 3:
                    raise _StopLoop()
                return await orig_save(task_)

            _stub._save_transfer_task = stop_after_first_save
            with patch("app.transfer_pipeline.Pan115TransferClient", MagicMock()), \
                    patch("app.transfer_pipeline._delay", new=AsyncMock()), \
                    patch("app.transfer_pipeline._offline_wait_deadline_ms", return_value=10**9):
                with self.assertRaises(_StopLoop):
                    await pipeline.run()

            # 没有立即重提（防重复），文件也没有被判死，而是继续占用一个并发位等待
            pan123.create_offline_download.assert_not_awaited()
            self.assertEqual(task["files"][0]["status"], "pending")
            self.assertFalse(task["files"][0].get("error"))
            self.assertTrue(any("观察落盘认领" in log["message"] for log in task["logs"]))

        asyncio.run(run())

    def test_offline_wait_never_queries_status_api_and_completes_via_listing(self):
        """完成判定只看目录落盘，不做进度轮询；状态接口只在超时那一刻问一次。"""
        async def run() -> None:
            files = [{"id": "1", "name": "episode.mkv", "size": 1024, "path": [], "status": "pending", "sourceType": "115_share"}]
            pan123 = AsyncMock()
            pan123.clientKind = "openapi"
            pan123.ensure_path.return_value = "9"
            state = {"downloaded": False}

            async def list_files(dir_id):
                if state["downloaded"]:
                    return [{"fileId": 99, "filename": "episode.mkv", "size": 1024, "type": 0}]
                return []

            async def create_offline(_url, _dir_id, _filename):
                state["downloaded"] = True
                return 123

            pan123.list_files.side_effect = list_files
            pan123.create_offline_download.side_effect = create_offline
            pan123.find_file_by_size.return_value = None

            pipeline, _stub, task = self._make_pipeline(files, pan123)
            with patch("app.transfer_pipeline.Pan115TransferClient", MagicMock()), \
                    patch("app.transfer_pipeline._delay", new=AsyncMock()):
                await pipeline.run()

            pan123.get_offline_process.assert_not_awaited()
            pan123.list_offline_tasks.assert_not_awaited()
            self.assertEqual(task["files"][0]["status"], "success")
            self.assertEqual(task["files"][0]["offlineStatusText"], "成功")

        asyncio.run(run())

    def test_invalid_target_dir_config_fails_task_before_any_submission(self):
        """「123 目标目录 ID」填了非数字：任务直接判停并说明，不进管线制造难懂的报错。"""
        async def run() -> None:
            files = [{"id": "1", "name": "episode.mkv", "size": 1024, "path": [], "status": "pending", "sourceType": "115_share"}]
            pan123 = AsyncMock()
            pan123.clientKind = "openapi"
            pipeline, _stub, task = self._make_pipeline(files, pan123)
            pipeline.target_root_id = "来自: 离线下载"
            with patch("app.transfer_pipeline.Pan115TransferClient", MagicMock()), \
                    patch("app.transfer_pipeline._delay", new=AsyncMock()):
                await pipeline.run()

            pan123.create_offline_download.assert_not_awaited()
            self.assertEqual(task["status"], "failed")
            self.assertTrue(any("目标目录 ID 配置不合法" in log["message"] for log in task["logs"]))

        asyncio.run(run())

    def test_file_with_non_numeric_target_dir_skipped_without_submission(self):
        """单文件目录 ID 变成垃圾值：只跳过该文件并说明原因，不建离线任务也不烧退避重试。"""
        async def run() -> None:
            files = [{"id": "1", "name": "episode.mkv", "size": 1024, "path": [], "status": "pending", "sourceType": "115_share", "sha1": None}]
            pan123 = AsyncMock()
            pan123.clientKind = "openapi"
            pan123.ensure_path.return_value = "来自: 离线下载"  # 目录解析异常返回了非数字
            pan123.sha1_reuse.return_value = None
            pan123.md5_reuse.return_value = None
            pan123.list_files.return_value = []
            pan123.find_file_by_size.return_value = None

            pipeline, _stub, task = self._make_pipeline(files, pan123)
            with patch("app.transfer_pipeline.Pan115TransferClient", MagicMock()), \
                    patch("app.transfer_pipeline._delay", new=AsyncMock()):
                await pipeline.run()

            pan123.create_offline_download.assert_not_awaited()
            self.assertEqual(task["files"][0]["status"], "failed")
            self.assertIn("目标目录 ID 不合法", task["files"][0]["error"])
            self.assertEqual(task["status"], "failed")

        asyncio.run(run())

    def test_offline_timeout_resubmits_up_to_limit_then_fails(self):
        async def run() -> None:
            files = [{
                "id": "1", "name": "episode.mkv", "size": 1024, "path": [],
                "status": "pending", "sourceType": "115_share", "sha1": None,
            }]
            pan123 = AsyncMock()
            pan123.clientKind = "openapi"
            pan123.ensure_path.return_value = "9"
            pan123.list_files.return_value = []  # 永远等不到落盘
            pan123.find_file_by_size.return_value = None
            # 状态接口问不到（返回未知状态）：按原样走超时重提
            pan123.get_offline_process.return_value = {"process": 0.0, "status": 0, "raw": {}}

            pipeline, stub, task = self._make_pipeline(files, pan123)
            urls = iter([])

            async def fresh_url(task_, file_, client, account=None):
                return f"https://115.invalid/fresh-{next(urls, len(task['logs']))}"

            stub._get_pan115_download_url = fresh_url
            with patch("app.transfer_pipeline.Pan115TransferClient", MagicMock()), \
                    patch("app.transfer_pipeline._delay", new=AsyncMock()), \
                    patch("app.transfer_pipeline._offline_wait_deadline_ms", return_value=30):
                await pipeline.run()

            # 首次提交 1 次 + 超时重提交 3 次
            self.assertEqual(pan123.create_offline_download.await_count, 4)
            self.assertEqual(task["files"][0]["status"], "failed")
            self.assertIn("超时", task["files"][0]["error"])
            self.assertTrue(any("自动提交一次离线任务" in log["message"] for log in task["logs"]))
            # 重提用的直链是重新获取的，不是上次那个旧地址
            resubmit_urls = [call.args[0] for call in pan123.create_offline_download.await_args_list[1:]]
            self.assertTrue(resubmit_urls)
            self.assertTrue(all(url.startswith("https://115.invalid/fresh-") for url in resubmit_urls))

        asyncio.run(run())

    def test_offline_timeout_extends_wait_while_task_still_downloading(self):
        """超时但 123 说任务还在下载：顺延等待（有上限），不盲目重提制造重复任务。"""
        async def run() -> None:
            files = [{
                "id": "1", "name": "episode.mkv", "size": 1024, "path": [],
                "status": "pending", "sourceType": "115_share", "sha1": None,
            }]
            pan123 = AsyncMock()
            pan123.clientKind = "openapi"
            pan123.ensure_path.return_value = "9"
            pan123.list_files.return_value = []
            pan123.find_file_by_size.return_value = None
            pan123.get_offline_process.return_value = {"process": 55.0, "status": 1, "raw": {}}

            pipeline, _stub, task = self._make_pipeline(files, pan123)
            with patch("app.transfer_pipeline.Pan115TransferClient", MagicMock()), \
                    patch("app.transfer_pipeline._delay", new=AsyncMock()), \
                    patch("app.transfer_pipeline._offline_wait_deadline_ms", return_value=30):
                await pipeline.run()

            # 新行为：running 只顺延绝不重提，顺延到硬上限后判失败（只有首提 1 次）
            self.assertEqual(pan123.create_offline_download.await_count, 1)
            self.assertEqual(task["files"][0].get("offlineWaitExtends"), 10)
            self.assertEqual(task["files"][0]["status"], "failed")
            self.assertTrue(any("继续等待" in log["message"] for log in task["logs"]))

        asyncio.run(run())

    def test_offline_done_but_never_lands_fails_fast_with_guidance(self):
        """123 说离线已完成、目录里却一直等不到文件：立即判失败并告诉用户去哪里找，不重复下载。"""
        async def run() -> None:
            files = [{
                "id": "1", "name": "episode.mkv", "size": 1024, "path": [],
                "status": "pending", "sourceType": "115_share", "sha1": None,
            }]
            pan123 = AsyncMock()
            pan123.clientKind = "openapi"
            pan123.ensure_path.return_value = "9"
            pan123.list_files.return_value = []
            pan123.find_file_by_size.return_value = None
            pan123.get_offline_process.return_value = {"process": 100.0, "status": 2, "raw": {}}

            pipeline, _stub, task = self._make_pipeline(files, pan123)
            with patch("app.transfer_pipeline.Pan115TransferClient", MagicMock()), \
                    patch("app.transfer_pipeline._delay", new=AsyncMock()), \
                    patch("app.transfer_pipeline._offline_wait_deadline_ms", return_value=30):
                await pipeline.run()

            # 不再重提下载同一份内容：只有首次提交这 1 次
            self.assertEqual(pan123.create_offline_download.await_count, 1)
            self.assertEqual(task["files"][0]["status"], "failed")
            self.assertIn("移动到目标目录", task["files"][0]["error"])

        asyncio.run(run())

    def test_offline_claim_survives_finalize_error_and_retries_next_round(self):
        """落盘认领的收尾（学习表/改名等）失败只影响单个文件，下一轮重试后照常完成，不拖死整批。"""
        async def run() -> None:
            files = [{"id": "1", "name": "episode.mkv", "size": 1024, "path": [], "status": "pending", "sourceType": "115_share"}]
            pan123 = AsyncMock()
            pan123.clientKind = "openapi"
            pan123.ensure_path.return_value = "9"
            state = {"downloaded": False}

            async def list_files(dir_id):
                if state["downloaded"]:
                    return [{"fileId": 99, "filename": "episode.mkv", "size": 1024, "type": 0}]
                return []

            async def create_offline(_url, _dir_id, _filename):
                state["downloaded"] = True
                return 123

            pan123.list_files.side_effect = list_files
            pan123.create_offline_download.side_effect = create_offline
            pan123.find_file_by_size.return_value = None

            pipeline, stub, task = self._make_pipeline(files, pan123)
            hash_calls = {"n": 0}

            async def flaky_remember(file_, created_, share_to_cloud=False):
                hash_calls["n"] += 1
                if hash_calls["n"] == 1:
                    raise RuntimeError("学习表写库打了个嗝")

            stub._remember_transfer_hash = flaky_remember
            with patch("app.transfer_pipeline.Pan115TransferClient", MagicMock()), \
                    patch("app.transfer_pipeline._delay", new=AsyncMock()):
                await pipeline.run()

            # 新行为：改名成功后学哈希失败只告警、不判失败不重试整文件
            self.assertTrue(any("学习表" in log["message"] for log in task["logs"]))
            self.assertEqual(task["files"][0]["status"], "success")
            self.assertEqual(task["status"], "success")

        asyncio.run(run())

    def test_offline_inflight_never_exceeds_concurrency_cap(self):
        """同时提交到 123 的离线任务不得超过"并发"配置（完成一个补一个）。"""
        async def run() -> None:
            files = [
                {
                    "id": str(index),
                    "name": f"episode-{index}.mkv",
                    "size": index * 1024,
                    "path": ["Season 1"],
                    "status": "pending",
                    "sourceType": "115_share",
                }
                for index in range(1, 6)
            ]
            pan123 = AsyncMock()
            pan123.clientKind = "openapi"
            pan123.ensure_path.return_value = "99"
            state = {"created": set(), "next_id": 1}
            observed_inflight = []

            async def list_files(dir_id):
                if str(dir_id) == "99":
                    return [
                        {"fileId": int(item["id"]), "filename": item["name"], "size": item["size"], "type": 0}
                        for item in files if item["name"] in state["created"]
                    ]
                return []

            async def create_offline(_url, _dir_id, _filename):
                state["created"].add(_filename)
                # 每次提交时观察"已提交且未完成"的数量：不能超过并发上限
                observed_inflight.append(len(pipeline.offline.inflight_items()))
                task_id = state["next_id"]
                state["next_id"] += 1
                return task_id

            pan123.list_files.side_effect = list_files
            pan123.create_offline_download.side_effect = create_offline
            pan123.find_file_by_size.return_value = None

            pipeline, _stub, task = self._make_pipeline(files, pan123, concurrency=2)
            with patch("app.transfer_pipeline.Pan115TransferClient", MagicMock()), \
                    patch("app.transfer_pipeline._delay", new=AsyncMock()):
                await pipeline.run()

            self.assertTrue(observed_inflight)
            self.assertLessEqual(max(observed_inflight), 2)
            self.assertTrue(all(file["status"] == "success" for file in task["files"]))
            self.assertEqual(task["status"], "success")
            self.assertEqual({file["offlineTaskId"] for file in task["files"]}, {1, 2, 3, 4, 5})

        asyncio.run(run())

    def test_success_cleans_up_queued_and_user_messages_keeps_final(self):
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                store = SessionStore(Path(directory))
                service = TransferService(store)
                cleaned = []
                service.set_cleanup_notifier(lambda payload: cleaned.append(dict(payload)) or asyncio.sleep(0))
                service._save_transfer_task = AsyncMock(return_value=True)  # type: ignore[method-assign]

                # 入队通知返回引用 → 记录到任务上
                service.set_queued_notifier(AsyncMock(return_value=[
                    {"taskId": "task-1", "chatId": 123, "messageId": 100},
                ]))
                task = {"id": "task-1", "status": "queued", "chatId": 123, "messageId": 99, "logs": []}
                await service._notify_queued_tasks([task])
                self.assertEqual(task["transferNoticeChatId"], 123)
                self.assertEqual(task["transferNoticeMessageIds"], [100])

                # 成功终态：删除排队消息 100 和用户链接消息 99；最终结果消息 101 保留
                service.set_notifier(AsyncMock(return_value={"chatId": 123, "messageId": 101}))
                task["status"] = "success"
                task["kind"] = "pan115_share"
                await service._notify_task(task)

                self.assertEqual(len(cleaned), 1)
                self.assertEqual(sorted(cleaned[0]["messageIds"]), [99, 100])
                self.assertEqual(cleaned[0]["chatId"], 123)
                # 最终结果消息保留：其引用记录在任务上（任务记录随后会被清理）
                self.assertEqual(task["transferFinalMessageId"], 101)

        asyncio.run(run())

    def test_offline_wait_deadline_is_uniform(self):
        """等待上限对所有文件统一（轮询次数×轮询间隔），不再按文件大小放宽：
        大文件单独给几小时会占着全局名额拖死整个排队队列。"""
        from app.transfer_service import _offline_wait_deadline_ms

        configured = 60 * 60_000
        self.assertEqual(_offline_wait_deadline_ms(configured), configured)
        self.assertEqual(_offline_wait_deadline_ms(240 * 15_000), 60 * 60_000)
        self.assertEqual(_offline_wait_deadline_ms(0), 1000)

    def test_account_cooldown_snapshot_and_clear(self):
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                service = TransferService(SessionStore(Path(directory)))

                self.assertEqual(service.account_cooldown_snapshot(), [])
                self.assertEqual(service.clear_account_cooldowns(), [])

                account = {"name": "翁臣岩", "cookie": "UID=1; CID=2; SEID=3"}
                self.assertTrue(await service._mark_account_cooling(None, account, "[errno 990001] 需要登录"))
                # 冷却期内重复标记只算一次（通知去重）
                self.assertFalse(await service._mark_account_cooling(None, account, "再次失败"))

                snapshot = service.account_cooldown_snapshot()
                self.assertEqual(len(snapshot), 1)
                self.assertEqual(snapshot[0]["name"], "翁臣岩")
                self.assertGreaterEqual(snapshot[0]["remainingMinutes"], 1)
                self.assertTrue(service._is_account_cooling(account))

                self.assertEqual(service.clear_account_cooldowns(), ["翁臣岩"])
                self.assertFalse(service._is_account_cooling(account))
                self.assertEqual(service.account_cooldown_snapshot(), [])
                await service.close()

        asyncio.run(run())

    def test_account_cooldown_snapshot_prunes_expired_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            service = TransferService(SessionStore(Path(directory)))
            service._account_health[service._account_fingerprint("UID=1")] = {
                "name": "过期账号",
                "coolUntilMs": 0,
            }
            self.assertEqual(service.account_cooldown_snapshot(), [])
            self.assertEqual(service._account_health, {})

    # ------------------------------------------------------------------
    # 115→123 只用本地学习表：管线侧不查询、不回写任何远程共享库
    # ------------------------------------------------------------------
    def test_pipeline_has_no_remote_pool_client(self):
        """共享 SHA1 库已整体移除：搬运管线与调度层都不应再挂 sha1_cloud。"""
        import app.transfer_pipeline as pipeline_module
        import app.transfer_service as service_module

        self.assertFalse(hasattr(pipeline_module, "sha1_cloud"))
        self.assertFalse(hasattr(service_module, "sha1_cloud"))

    def _make_reuse_pipeline(self, pan123, cached_hash=None):
        """直接驱动 _reuse_one 用的最小管线：pan123 已就位，本地学习表按 cached_hash 应答。"""
        pipeline, stub, task = self._make_pipeline([], pan123)
        pipeline.pan123 = pan123
        stub._store = MagicMock()
        stub._store.get_transfer_hash.return_value = cached_hash
        stub.remember_calls = []
        stub.known_calls = []
        stub.deletion_calls = []

        async def remember(file, pan123_file):
            stub.remember_calls.append(pan123_file.get("fileId"))

        async def remember_known(file, etag, *args, **kwargs):
            stub.known_calls.append((etag, args, kwargs))

        async def delete_source(task, file, account):
            stub.deletion_calls.append(file.get("name"))
            return None

        stub._remember_transfer_hash = remember
        stub._remember_known_transfer_hash = remember_known
        stub._delete_115_source_after_success_if_needed = delete_source
        return pipeline, stub, task

    @staticmethod
    def _reuse_file():
        return {
            "id": "1", "name": "episode.mkv", "size": 1024, "path": [], "status": "pending",
            "sourceType": "115_share", "sha1": "b" * 40, "targetDirId": "99",
        }

    def test_local_table_miss_goes_offline_without_md5_probe(self):
        """本地学习表没有记录：不再去远程库查 etag，直接转离线下载。"""
        async def run() -> None:
            pan123 = AsyncMock()
            pan123.sha1_reuse.return_value = None
            pan123.md5_reuse.return_value = None
            pipeline, stub, _task = self._make_reuse_pipeline(pan123)
            file = self._reuse_file()
            result = await pipeline._reuse_one(file)
            self.assertEqual(result, "offline")
            pan123.md5_reuse.assert_not_awaited()
            self.assertNotIn("md5", file)
            self.assertNotIn("md5Source", file)
            self.assertEqual(stub.remember_calls, [])
            self.assertEqual(stub.known_calls, [])

        asyncio.run(run())

    def test_local_learning_hit_reuses_and_updates_local_table(self):
        """本地学习表命中：MD5 秒传成功，只更新本地学习表并正常触发删源。"""
        async def run() -> None:
            pan123 = AsyncMock()
            pan123.sha1_reuse.return_value = None
            pan123.md5_reuse.return_value = 556
            pipeline, stub, _task = self._make_reuse_pipeline(pan123, cached_hash={"etag": "c" * 32})
            file = self._reuse_file()
            result = await pipeline._reuse_one(file)
            self.assertEqual(result, "reused")
            self.assertEqual(file["method"], "md5_reuse")
            self.assertNotIn("md5Source", file)
            self.assertEqual(stub.known_calls, [("c" * 32, (), {})])
            self.assertEqual(stub.deletion_calls, ["episode.mkv"])

        asyncio.run(run())

    def test_sha1_reuse_only_learns_locally(self):
        """SHA1 秒传成功后按名字+大小回查 etag：结果只写本地学习表。"""
        async def run() -> None:
            pan123 = AsyncMock()
            pan123.sha1_reuse.return_value = 777
            pan123.list_files.return_value = [
                {"fileId": 777, "filename": "episode.mkv", "size": 1024, "type": 0, "etag": "d" * 32},
            ]
            pipeline, stub, _task = self._make_reuse_pipeline(pan123)
            file = self._reuse_file()
            result = await pipeline._reuse_one(file)
            self.assertEqual(result, "reused")
            self.assertEqual(file["method"], "sha1_reuse")
            self.assertEqual(stub.remember_calls, [777])

        asyncio.run(run())

    def test_offline_completion_learns_locally(self):
        """离线落盘认领成功后只写本地学习表（按名命中或按大小兜底都一样）。"""
        async def run() -> None:

            async def run_case(listed_name: str) -> None:
                files = [{"id": "1", "name": "episode.mkv", "size": 1024, "path": [], "status": "pending", "sourceType": "115_share"}]
                pan123 = AsyncMock()
                pan123.clientKind = "openapi"
                pan123.ensure_path.return_value = "9"
                state = {"downloaded": False}
                listed = {"fileId": 99, "filename": listed_name, "size": 1024, "type": 0, "etag": "e" * 32}

                async def list_files(dir_id):
                    return [listed] if state["downloaded"] else []

                async def create_offline(_url, _dir_id, _filename):
                    state["downloaded"] = True
                    return 123

                async def find_file_by_size(*args, **kwargs):
                    return listed if state["downloaded"] else None

                pan123.list_files.side_effect = list_files
                pan123.create_offline_download.side_effect = create_offline
                pan123.find_file_by_size.side_effect = find_file_by_size

                pipeline, stub, task = self._make_pipeline(files, pan123)
                calls = []

                async def remember(file, pan123_file):
                    calls.append(pan123_file.get("fileId"))

                stub._remember_transfer_hash = remember
                with patch("app.transfer_pipeline.Pan115TransferClient", MagicMock()), \
                        patch("app.transfer_pipeline._delay", new=AsyncMock()):
                    await pipeline.run()
                self.assertEqual(task["files"][0]["status"], "success")
                # 按名认领学哈希；改名大小-only 认领不学（防学错哈希）
                self.assertEqual(calls, [99] if listed_name == "episode.mkv" else [])

            await run_case("episode.mkv")
            await run_case("renamed-by-123.mkv")

        asyncio.run(run())


class OfflineGlobalGateTests(unittest.TestCase):
    """离线全局名额池与提交节拍：123 的离线数量限制按账号算，"并发"上限必须跨任务共享；
    提交间隔太短会撞"操作频繁，请慢一点"风控，全局节拍把提交拉开。"""

    def _make_service(self, concurrency):
        directory = tempfile.mkdtemp()
        store = SessionStore(Path(directory))
        store.write_config({"transfer": {"concurrency": concurrency}})
        return TransferService(store)

    def test_global_slot_pool_denied_until_release(self):
        """名额满时 try_acquire 立即返回 False（绝不阻塞等待循环），释放后能再抢到。"""
        async def run():
            service = self._make_service(concurrency=1)
            got = await service.try_acquire_offline_slot()
            self.assertTrue(got)
            self.assertEqual(service._offline_slots_used, 1)

            second = await service.try_acquire_offline_slot()
            self.assertFalse(second, "并发上限 1 时第二个名额应立即被拒（不等待）")
            self.assertEqual(service._offline_slots_used, 1)

            await service.release_offline_slot()
            got_again = await service.try_acquire_offline_slot()
            self.assertTrue(got_again, "释放后应能再抢到名额")
            self.assertEqual(service._offline_slots_used, 1)
            await service.release_offline_slot()
            self.assertEqual(service._offline_slots_used, 0)

        asyncio.run(run())

    def test_global_slot_pool_re_reads_config(self):
        """"并发"配置调大后无需重启：下次 try_acquire 按新上限放行。"""
        async def run():
            with tempfile.TemporaryDirectory() as directory:
                store = SessionStore(Path(directory))
                store.write_config({"transfer": {"concurrency": 1}})
                service = TransferService(store)

                self.assertTrue(await service.try_acquire_offline_slot())
                self.assertFalse(await service.try_acquire_offline_slot())

                store.write_config({"transfer": {"concurrency": 2}})
                self.assertTrue(await service.try_acquire_offline_slot(), "调大并发后应按新上限放行")
                self.assertEqual(service._offline_slots_used, 2)

        asyncio.run(run())

    def test_offline_submit_pacing_spaces_submissions(self):
        from app import transfer_service as transfer_service_module

        async def run():
            service = self._make_service(concurrency=1)
            with patch.object(transfer_service_module, "TRANSFER_OFFLINE_SUBMIT_SPACING_MS", 150):
                start = time.monotonic()
                async with service.offline_submit_pacing():
                    pass
                async with service.offline_submit_pacing():
                    pass
                elapsed = time.monotonic() - start
            self.assertGreaterEqual(elapsed, 0.13, "两次提交之间应至少隔一个节拍间隔")

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
