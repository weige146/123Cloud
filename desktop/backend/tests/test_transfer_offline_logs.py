"""离线等待阶段的日志：只保留成功/失败，不再有每轮一次的心跳提示。

后台"离线轮询间隔"默认 15 秒，等待阶段每轮打印一条"离线下载进行中…15 秒后再检查"
会把每个文件的成功/失败日志全部淹掉，这里把这条日志去掉，同时保留 60 秒一次的静默
存档（用来及时感知任务被删除/取消）。
"""

from __future__ import annotations

import asyncio
import time
import unittest
from unittest.mock import patch

from app import transfer_pipeline as tp
from app.transfer_pipeline import OfflineDownloadManager


class _StopLoop(Exception):
    pass


class _FakeDirCache:
    async def list_dir(self, pan123, dir_id, force=False):
        return {}

    def invalidate_dir(self, dir_id):
        return None

    def listing_all(self, dir_id):
        return []


class _FakeService:
    def __init__(self) -> None:
        self.saved = 0

    async def _save_transfer_task(self, task):
        self.saved += 1
        return True


class _FakePipeline:
    def __init__(self) -> None:
        self.task = {"id": "task-1", "files": [], "logs": []}
        self.config = {"offlinePollMs": 15000, "offlineMaxPolls": 240}
        self.pan123 = None
        self.dir_cache = _FakeDirCache()
        self.service = _FakeService()
        self.target_root_id = "0"

    async def recover_offline_file(self, file, target_dir_id, target_root_id, before_ids, **kwargs):
        return None

    def _pending_timeout_ms(self):
        return float(self.config.get("offlinePendingTimeoutMs") or 2 * 60 * 60 * 1000)

    def _release_claims_for(self, file):
        return None


class _QuietManager(OfflineDownloadManager):
    async def _find_suspicious_artifact(self, item, listing=None):
        return None


class OfflineWaitLoggingTest(unittest.IsolatedAsyncioTestCase):
    async def test_wait_all_does_not_log_progress_heartbeat(self):
        pipeline = _FakePipeline()
        manager = _QuietManager(pipeline, max_inflight=5)
        file = {"name": "movie.mkv", "size": 4 * 1024 * 1024 * 1024, "targetDirId": "123", "method": "offline"}
        item = tp.OfflineItem(file, "123", "0")
        item.submitted = True  # 已提交、未完成：模拟一直等 123 离线落盘
        manager.items.append(item)

        logs: list = []

        def record(task, level, message):
            logs.append(message)

        async def save_then_cancel(task):
            # 一轮静默存档后模拟任务被删除，跳出等待循环
            pipeline.service.saved += 1
            return False

        pipeline.service._save_transfer_task = save_then_cancel
        pipeline._created_file_ids = set()
        with patch.object(
            tp, "_offline_wait_deadline_ms", lambda total: 10**9
        ), patch.object(tp, "_add_task_log", record):
            with self.assertRaises(tp.TaskCancelled):
                await asyncio.wait_for(manager.wait_all(), timeout=5)

        self.assertEqual(logs, [], "等待阶段不应再打印任何日志，成功/失败之外的一律去掉")
        # 静默存档还在：任务被删除/取消时 wait_all 仍能及时抛出 TaskCancelled
        self.assertEqual(pipeline.service.saved, 1)


class _SlotCountingService(_FakeService):
    def __init__(self) -> None:
        super().__init__()
        self.released = 0

    async def release_offline_slot(self):
        self.released += 1


class OfflineFillNeverBlocksTest(unittest.IsolatedAsyncioTestCase):
    """名额满时 fill() 必须立即返回、绝不等待：等待循环停在补交上就没人在轮询
    落盘，在飞文件完成了也检测不到、名额永不释放，两个任务并发互抢会把彼此
    全部冻死（2026-09-22 实测：两任务并发搬运，落盘 40 分钟无人认领、
    23 个排队文件不前进，只能重启）。"""

    async def test_fill_returns_without_submitting_when_slot_pool_full(self):
        # 新行为（派发化+后移抢名额）：fill 只把排队文件派发到后台提交任务后
        # 立即返回，抢全局名额在后台任务里轮询等待，不阻塞等待循环。
        pipeline = _FakePipeline()
        manager = _QuietManager(pipeline, max_inflight=5)
        started = []

        async def fake_submit(item):
            started.append(item)
            await asyncio.sleep(3600)  # 模拟后台等名额/取直链，fill 不应被堵住

        manager.submit = fake_submit
        manager.queue(tp.OfflineItem({"name": "a.mkv", "size": 10, "targetDirId": "123", "method": "offline"}, "123", "0"))
        manager.queue(tp.OfflineItem({"name": "b.mkv", "size": 10, "targetDirId": "123", "method": "offline"}, "123", "0"))

        await asyncio.wait_for(manager.fill(), timeout=1)
        await asyncio.sleep(0)

        self.assertEqual(len(started), 2, "fill 应派发后台提交任务")
        self.assertFalse(manager.items[0].submitted, "后台未抢到名额前不能算已提交")
        self.assertFalse(manager.items[0].slot_held)
        await manager.cancel_submit_tasks()

class OfflineSlotBookkeepingTest(unittest.IsolatedAsyncioTestCase):
    """全局离线名额的簿记：到终态（完成/失败）或任务退出时要归还，没占名额不能多还。"""

    async def test_mark_failed_releases_held_slot(self):
        pipeline = _FakePipeline()
        service = _SlotCountingService()
        pipeline.service = service
        manager = _QuietManager(pipeline)
        item = tp.OfflineItem({"name": "a.mkv", "size": 10, "method": "offline"}, "123", "0")
        item.slot_held = True
        manager.items.append(item)

        await manager._mark_failed(item, "测试失败")

        self.assertTrue(item.failed)
        self.assertFalse(item.slot_held)
        self.assertEqual(service.released, 1)

    async def test_mark_failed_without_slot_does_not_release(self):
        pipeline = _FakePipeline()
        service = _SlotCountingService()
        pipeline.service = service
        manager = _QuietManager(pipeline)
        item = tp.OfflineItem({"name": "a.mkv", "size": 10, "method": "offline"}, "123", "0")
        manager.items.append(item)

        await manager._mark_failed(item, "测试失败")

        self.assertEqual(service.released, 0, "没占名额不应多还")

    async def test_release_all_slots_only_releases_held(self):
        pipeline = _FakePipeline()
        service = _SlotCountingService()
        pipeline.service = service
        manager = _QuietManager(pipeline)
        held = tp.OfflineItem({"name": "held.mkv", "size": 10}, "123", "0")
        held.slot_held = True
        pending = tp.OfflineItem({"name": "pending.mkv", "size": 10}, "123", "0")
        manager.items.extend([held, pending])

        await manager.release_all_slots()

        self.assertEqual(service.released, 1)
        self.assertFalse(held.slot_held)
        self.assertFalse(pending.slot_held)


class UnknownTaskIdObserveTest(unittest.IsolatedAsyncioTestCase):
    """taskId 未知观察态防卡死（2026-12-22 实测）：崩溃恢复时 24 个未知
    文件占满 5 个全局名额、挡住补交，123 离线列表实际为空却整队等满
    1 小时等待窗口。观察态不占位、不挡 fill，观察 10 分钟就重提。"""

    async def test_unknown_items_do_not_block_fill(self):
        pipeline = _FakePipeline()
        manager = _QuietManager(pipeline, max_inflight=1)
        unknown = tp.OfflineItem({"name": "u.mkv", "size": 10, "targetDirId": "123"}, "123", "0")
        unknown.submitted = True
        unknown.task_id_unknown = True
        unknown.needs_slot = True
        manager.items.append(unknown)
        started = []

        async def fake_submit(item):
            started.append(item)

        manager.submit = fake_submit
        manager.queue(tp.OfflineItem({"name": "b.mkv", "size": 10, "targetDirId": "123"}, "123", "0"))
        await asyncio.wait_for(manager.fill(), timeout=1)
        await asyncio.sleep(0)
        self.assertEqual(len(started), 1, "未知观察态不应挡住新文件补交")
        await manager.cancel_submit_tasks()

    async def test_unknown_item_resubmits_after_observe_window_not_full_deadline(self):
        pipeline = _FakePipeline()
        pipeline.config = {"offlinePollMs": 50, "offlineMaxPolls": 240}  # 全窗口远大于观察期
        manager = _QuietManager(pipeline, max_inflight=5)
        file = {"name": "u.mkv", "size": 10, "targetDirId": "123", "method": "offline",
                "offlineTaskIdUnknown": True}
        item = tp.OfflineItem(file, "123", "0")
        item.submitted = True
        item.task_id_unknown = True
        # 提交意图在 11 分钟前：观察期（10 分钟）已满，全窗口还没满
        item.started_ms = time.monotonic() * 1000 - (tp.OFFLINE_UNKNOWN_OBSERVE_MS + 60_000)
        item.submitted_ms = item.started_ms
        manager.items.append(item)
        resubmitted = []

        async def fake_resubmit(it):
            resubmitted.append(it)
            it.done = True

        manager._resubmit_item = fake_resubmit
        await asyncio.wait_for(manager.wait_all(), timeout=5)
        self.assertEqual(resubmitted, [item], "观察期满应退避后重提，不等满全窗口")


    async def test_resubmit_without_slot_defers_instead_of_blocking_wait_loop(self):
        # 重提由等待循环内联调用：在里面轮询等名额会冻结落盘认领，
        # 在飞文件完成也释放不了名额（2026-12-22 死锁实测）
        pipeline = _FakePipeline()

        class _NoSlotService(_FakeService):
            async def try_acquire_offline_slot(self):
                return False

        pipeline.service = _NoSlotService()
        manager = _QuietManager(pipeline, max_inflight=5)
        file = {"name": "u.mkv", "size": 10, "targetDirId": "123", "method": "offline"}
        item = tp.OfflineItem(file, "123", "0")
        item.submitted = True
        item.task_id_unknown = True
        manager.items.append(item)
        await asyncio.wait_for(manager._resubmit_item(item), timeout=1)
        self.assertFalse(item.slot_held)
        self.assertGreater(item.resubmit_not_before_ms, time.monotonic() * 1000)
        self.assertNotIn("offlineResubmits", file, "延期不应消耗重提次数")


if __name__ == "__main__":
    unittest.main()
