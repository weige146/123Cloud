"""搬运编排优化合成测试（全离线替身，不触网、不用真实账号/凭据）。

覆盖：
- 115 本地盘扁平枚举：深目录/1 万级文件清单/大页分页/count 漂移/重复页/
  排除后缀与排除目录剪枝/空目录 0 文件正常返回
- 115 账号级共享节拍 + 取直链风控冷却 park（不再原地等待占提交位）
- 全局离线名额 FIFO 公平调度（大队列不饿死小任务）
- 提交前目录快照短 TTL 缓存（list_files 请求数从每提交一次降到每目录 TTL 一次）
- 单文件 checkpoint 增量落库 + 重启恢复保留离线提交状态
- 重提后台化（不阻塞等待循环）与风控 park 退避
"""
from __future__ import annotations

import asyncio
import tempfile
import time
import types
import unittest
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from unittest import mock

from app import pan115_transfer
from app.pan115_transfer import (
    Pan115CooldownPending,
    Pan115TransferClient,
    pan115_account_pace,
)
from app.session_store import SessionStore
from app.transfer_pipeline import (
    OfflineDownloadManager,
    OfflineItem,
    TransferPipeline,
    _add_task_log,
    _file_key,
)
from app.transfer_service import TransferService


# ---------------------------------------------------------------------------
# 115 本地盘替身：按已有扁平枚举落盘
# ---------------------------------------------------------------------------
def _dir_item(cid: str, pid: str, name: str) -> dict:
    return {"cid": cid, "pid": pid, "n": name, "fc": 0}


def _file_item(fid: str, cid: str, name: str, size: int = 100) -> dict:
    return {"fid": fid, "cid": cid, "n": name, "s": size, "sha": "aa" * 10, "fc": 1, "pc": "pc-" + fid}


class FlatLocalClient(Pan115TransferClient):
    """覆盖网络方法：flat/vertical 都由测试数据驱动，不触网。"""

    def __init__(self, flat_pages, vertical_listing, root="root"):
        super().__init__("dummy-cookie-not-real")
        self._list_interval_ms = 0
        self.flat_items = flat_pages  # list[dict] 或 callable(offset, limit) -> (items, count)
        self.vertical = vertical_listing  # dict[cid] -> list[item]
        self._root = root
        self.flat_calls = 0
        self.vertical_calls = 0

    async def get_local_dir_id(self, path_115: str) -> str:  # noqa: D401
        return self._root

    async def list_local_dir_flat(self, dir_id: str, limit: int, offset: int) -> dict:
        self.flat_calls += 1
        if callable(self.flat_items):
            return self.flat_items(dir_id, limit, offset)
        items = self.flat_items
        page = items[offset:offset + limit]
        return {"data": page, "count": len(items), "offset": offset + len(page)}

    async def list_local_dir(self, dir_id: str, limit: int, offset: int) -> dict:
        self.vertical_calls += 1
        if callable(self.vertical):
            return self.vertical(str(dir_id), limit, offset)
        items = self.vertical.get(str(dir_id), [])
        page = items[offset:offset + limit]
        return {"data": page, "count": len(items), "offset": offset + len(page)}


class FlatEnumerationTests(unittest.TestCase):
    def _run(self, coro):
        return asyncio.run(coro)

    def test_flat_single_level_fast_path(self):
        """单层目录（无子目录、有文件）：扁平结果完整，直接采信，不触发逐目录递归。"""
        items = [_file_item(f"f{i}", "root", f"r{i}.mp4") for i in range(5)]
        client = FlatLocalClient(items, {})
        got = []

        async def go():
            async def on_file(f):
                got.append((f["name"], tuple(f["path"])))

            try:
                res = await client.inspect_local_path("/单层", on_file=on_file)
            finally:
                await client.close()
            return res

        res = self._run(go())
        self.assertEqual(res["strategy"], "flat")
        self.assertEqual(client.flat_calls, 1)
        self.assertEqual(client.vertical_calls, 0)
        self.assertEqual(sorted(got), [(f"r{i}.mp4", ()) for i in range(5)])

    def test_deep_directory_recursive_paths(self):
        """12 层深目录：扁平只返回直属子目录时回退逐目录，全部层级文件都能发现且路径正确。"""
        root_items = [_dir_item("d1", "root", "L1")]
        vertical = {"root": root_items}
        for i in range(1, 13):
            items = [_file_item(f"f{i}", f"d{i}", f"deep{i}.mp4", size=200)]
            if i < 12:
                items.append(_dir_item(f"d{i + 1}", f"d{i}", f"L{i + 1}"))
            vertical[f"d{i}"] = items
        client = FlatLocalClient(root_items, vertical)
        got = []

        async def go():
            async def on_file(f):
                got.append(f)

            try:
                res = await client.inspect_local_path("/任意目录", on_file=on_file)
            finally:
                await client.close()
            return res, got

        res, got = self._run(go())
        self.assertEqual(res["strategy"], "recursive")
        self.assertEqual(client.flat_calls, 1)
        self.assertEqual(len(got), 12)
        by_name = {f["name"]: f for f in got}
        for i in range(1, 13):
            self.assertEqual(by_name[f"deep{i}.mp4"]["path"], [f"L{k}" for k in range(1, i + 1)])
        self.assertEqual(len(res["dir_map"]) - 1, 12)

    def test_flat_single_level_large_pages(self):
        """单层 1 万文件：大页分页流式产出，回调数量准确且耗时受控。"""
        count = 10000
        items = [_file_item(f"a{i}", "root", f"r{i}.bin") for i in range(count)]
        client = FlatLocalClient(items, {})
        seen = []
        t0 = time.monotonic()

        async def go():
            async def on_file(f):
                seen.append(f["id"])

            try:
                with mock.patch.object(pan115_transfer, "PAN115_LOCAL_FLAT_PAGE_SIZE", 4000):
                    result = await client.inspect_local_path("/big", on_file=on_file)
            finally:
                await client.close()
            return result

        result = self._run(go())
        elapsed = time.monotonic() - t0
        self.assertEqual(result["strategy"], "flat")
        self.assertEqual(len(seen), count)
        self.assertEqual(len(set(seen)), count)
        self.assertEqual(client.flat_calls, 3)  # 10000 条按 4000/页 = 3 页
        self.assertEqual(client.vertical_calls, 0)
        self.assertLess(elapsed, 5.0, f"1 万文件扁平枚举耗时过长：{elapsed:.2f}s")

    def test_flat_dirs_zero_files_falls_back_and_finds_nested_files(self):
        """线上故障回归：扁平返回「2 个目录、0 个文件」但子目录里有资源，必须回退逐目录发现并搬运。"""
        root_items = [
            _dir_item("d1", "root", "绝密押运.S01"),
            _dir_item("d2", "root", "天在上.S01"),
        ]
        vertical = {
            "root": root_items,
            "d1": [_file_item("f1", "d1", "E01.mkv", 100), _file_item("f2", "d1", "E02.mkv", 200)],
            "d2": [_file_item("f3", "d2", "E01.mkv", 300)],
        }
        client = FlatLocalClient(root_items, vertical)
        got = []

        async def go():
            async def on_file(f):
                got.append((f["name"], tuple(f["path"]), f["size"]))

            try:
                with self.assertLogs(pan115_transfer.logger, level="INFO") as cm:
                    res = await client.inspect_local_path("/转存", on_file=on_file)
            finally:
                await client.close()
            return res, "\n".join(cm.output)

        res, logs = self._run(go())
        self.assertEqual(res["strategy"], "recursive")
        self.assertEqual(client.flat_calls, 1)
        self.assertEqual(client.vertical_calls, 3)  # root + d1 + d2
        self.assertEqual(
            sorted(got),
            [
                ("E01.mkv", ("天在上.S01",), 300),
                ("E01.mkv", ("绝密押运.S01",), 100),
                ("E02.mkv", ("绝密押运.S01",), 200),
            ],
        )
        self.assertIn("115 本地盘扁平枚举完成：/转存，1 页，2 个目录，0 个文件", logs)
        self.assertIn("回退逐目录递归核实", logs)

    def test_flat_partial_root_files_and_dirs_uses_recursive_authoritative(self):
        """扁平同时返回根目录文件和子目录：不能只搬根文件漏掉子树，回退后不重不漏。"""
        root_items = [
            _dir_item("d1", "root", "Sub"),
            _file_item("f0", "root", "top.mp4", size=100),
        ]
        vertical = {
            "root": root_items,
            "d1": [_file_item("f1", "d1", "nested.mp4", size=200)],
        }
        client = FlatLocalClient(root_items, vertical)
        got = []

        async def go():
            async def on_file(f):
                got.append((f["name"], tuple(f["path"])))

            try:
                res = await client.inspect_local_path("/mixed", on_file=on_file)
            finally:
                await client.close()
            return res

        res = self._run(go())
        self.assertEqual(res["strategy"], "recursive")
        self.assertEqual(sorted(got), [("nested.mp4", ("Sub",)), ("top.mp4", ())])

    def test_flat_exception_falls_back_to_recursive_and_succeeds(self):
        """扁平接口异常时回退逐目录；逐目录核实到文件则正常产出。"""
        def broken_flat(dir_id, limit, offset):
            raise RuntimeError("115 本地盘列表(扁平) 接口异常")

        client = FlatLocalClient(
            broken_flat,
            {"root": [_file_item("f1", "root", "ok.mp4", size=100)]},
        )
        got = []

        async def go():
            async def on_file(f):
                got.append(f["name"])

            try:
                with self.assertLogs(pan115_transfer.logger, level="WARNING") as cm:
                    res = await client.inspect_local_path("/err", on_file=on_file)
            finally:
                await client.close()
            return res, "\n".join(cm.output)

        res, logs = self._run(go())
        self.assertEqual(res["strategy"], "recursive")
        self.assertEqual(got, ["ok.mp4"])
        self.assertEqual(client.vertical_calls, 1)
        self.assertIn("扁平枚举异常，回退逐目录递归核实", logs)

    def test_api_error_fails_when_recursive_also_errors(self):
        """线上故障回归：扁平与逐目录都接口异常时必须抛错（任务 failed），不能按空目录假成功。"""
        def broken_flat(dir_id, limit, offset):
            raise RuntimeError("115 本地盘列表(扁平) 接口异常")

        def broken_vertical(dir_id, limit, offset):
            raise RuntimeError("115 本地盘列表 接口异常")

        client = FlatLocalClient(broken_flat, broken_vertical)

        async def go():
            try:
                await client.inspect_local_path("/err", on_file=lambda f: asyncio.sleep(0))
            finally:
                await client.close()

        with self.assertRaisesRegex(RuntimeError, "逐目录递归核实失败.*接口异常"):
            self._run(go())
        self.assertEqual(client.flat_calls, 1)
        self.assertEqual(client.vertical_calls, 1)

    def test_exclude_suffix_and_excluded_dir_pruned_before_emit(self):
        vertical = {
            "root": [
                _dir_item("d1", "root", "Keep"),
                _dir_item("d2", "root", "Skip"),
                _file_item("f1", "root", "a.mp4"),
                _file_item("f2", "root", "b.tmp"),
            ],
            "d1": [_file_item("f3", "d1", "c.mkv")],
            "d2": [_file_item("f4", "d2", "d.mp4")],
        }
        # 扁平返回含目录 → 回退逐目录（root 的 flat 项与 vertical root 一致）
        client = FlatLocalClient(vertical["root"], vertical)
        got = []

        async def go():
            async def on_file(f):
                got.append(f)

            try:
                await client.inspect_local_path("/x", exclude_suffixes=["tmp"], exclude_cids=["d2"], on_file=on_file)
            finally:
                await client.close()

        self._run(go())
        self.assertEqual(sorted(f["name"] for f in got), ["a.mp4", "c.mkv"])
        # 被排除目录 d2 整棵子树剪枝：未发起列表请求
        self.assertEqual(client.vertical_calls, 2)

    def test_all_files_filtered_by_exclude_rules_returns_zero_files(self):
        """线上故障回归：逐目录核实后文件确被排除规则过滤光，0 文件按空任务 success。"""
        root_items = [
            _dir_item("d1", "root", "Sub"),
            _file_item("f1", "root", "a.tmp", 100),
        ]
        vertical = {
            "root": root_items,
            "d1": [_file_item("f2", "d1", "b.tmp", 200)],
        }
        client = FlatLocalClient(root_items, vertical)
        got = []

        async def go():
            async def on_file(f):
                got.append(f)

            try:
                res = await client.inspect_local_path("/skip", exclude_suffixes=["tmp"], on_file=on_file)
            finally:
                await client.close()
            return res

        res = self._run(go())
        self.assertEqual(res["strategy"], "recursive")
        self.assertEqual(got, [])
        self.assertEqual(client.vertical_calls, 2)

    def test_true_empty_dir_success(self):
        """线上故障回归：扁平返回空、逐目录核实根目录也确为空 → 0 文件正常返回。"""
        def flat_pager(dir_id, limit, offset):
            return {"data": [], "count": 0, "offset": 0}

        client = FlatLocalClient(flat_pager, {})
        got = []

        async def go():
            async def on_file(f):
                got.append(f)

            try:
                with unittest.TestCase().assertLogs(pan115_transfer.logger, level="INFO") as cm:
                    res = await client.inspect_local_path("/转存", on_file=on_file)
            finally:
                await client.close()
            return res, "\n".join(cm.output)

        res, logs = self._run(go())
        self.assertEqual(res["strategy"], "recursive")
        self.assertEqual(res["files"], [])
        self.assertEqual(got, [])
        self.assertEqual(client.flat_calls, 1)
        self.assertEqual(client.vertical_calls, 1)  # 核实根目录一次，确认真空
        self.assertIn("115 本地盘扁平枚举完成：/转存，1 页，0 个目录，0 个文件", logs)
        self.assertIn("115 本地盘逐目录递归核实完成：/转存，1 页，0 个目录，0 个文件", logs)

    def test_dirs_only_but_subdirs_truly_empty_zero_files(self):
        """扁平只有目录、逐目录核实子目录也为空：返回 0 文件，不是假成功。"""
        flat_items = [_dir_item("d1", "root", "Sub")]
        vertical = {"root": flat_items, "d1": []}
        client = FlatLocalClient(flat_items, vertical)
        got = []

        async def go():
            async def on_file(f):
                got.append(f)

            try:
                res = await client.inspect_local_path("/nested", on_file=on_file)
            finally:
                await client.close()
            return res

        res = self._run(go())
        self.assertEqual(res["strategy"], "recursive")
        self.assertEqual(res["files"], [])
        self.assertEqual(got, [])
        self.assertEqual(client.vertical_calls, 2)

    def test_flat_params_and_dir_filtering(self):
        """扁平参数：cur=0/type=0/show_dir=1/count_folders=1/大页；文件夹条目只建路径不产文件。"""
        from app.pan115_transfer import _local_item_is_dir, _local_list_params

        params = _local_list_params("root", 10000, 0, recursive=True)
        self.assertEqual(
            {k: params[k] for k in ("cur", "type", "show_dir", "count_folders", "limit", "offset")},
            {"cur": "0", "type": "0", "show_dir": "1", "count_folders": "1", "limit": "10000", "offset": "0"},
        )
        plain = _local_list_params("root", 1000, 0, recursive=False)
        self.assertNotIn("cur", plain)
        self.assertNotIn("type", plain)
        # 目录/文件识别：fc=0 或无 sha 且无 fid/size 判目录；有 fid/size 或 sha 判文件
        self.assertTrue(_local_item_is_dir(_dir_item("d1", "root", "D")))
        self.assertTrue(_local_item_is_dir({"cid": "d2", "pid": "root", "n": "D2", "sha": ""}))
        self.assertFalse(_local_item_is_dir(_file_item("f1", "root", "a.mp4")))
        self.assertFalse(_local_item_is_dir({"fid": "f2", "cid": "root", "n": "b.mp4", "sha": "bb"}))
        vertical = {
            "root": [_dir_item("d1", "root", "D"), {"cid": "d2", "pid": "root", "n": "NoSha"}],
            "d1": [_file_item("f1", "d1", "a.mp4")],
        }
        client = FlatLocalClient(vertical["root"], vertical)
        got = []

        async def go():
            async def on_file(f):
                got.append((f["name"], tuple(f["path"])))

            try:
                await client.inspect_local_path("/f", on_file=on_file)
            finally:
                await client.close()

        self._run(go())
        self.assertEqual(got, [("a.mp4", ("D",))])

    def test_flat_count_drift_is_tolerated_without_loop(self):
        def pager(dir_id, limit, offset):
            all_items = [_file_item(f"f{i}", "root", f"a{i}.mp4") for i in range(5)]
            page = all_items[offset:offset + limit]
            # 第一页 count 报 3（少报），之后恢复真实总数 5：只告警并继续，不应漏文件/死循环
            count = 3 if offset == 0 else len(all_items)
            return {"data": page, "count": count, "offset": offset + len(page)}

        client = FlatLocalClient(pager, {})
        got = []

        async def go():
            async def on_file(f):
                got.append(f["name"])

            try:
                with mock.patch.object(pan115_transfer, "PAN115_LOCAL_FLAT_PAGE_SIZE", 2):
                    res = await client.inspect_local_path("/drift", on_file=on_file)
            finally:
                await client.close()
            return res

        res = self._run(go())
        self.assertEqual(res["strategy"], "flat")
        self.assertEqual(sorted(got), [f"a{i}.mp4" for i in range(5)])
        self.assertEqual(client.flat_calls, 3)

    def test_duplicate_page_raises_no_infinite_loop(self):
        fixed = [_file_item("f1", "root", "a.mp4"), _file_item("f2", "root", "b.mp4")]

        def pager(dir_id, limit, offset):
            # 服务端永远返回同一页（offset 不推进）→ 触发重复页保护，直接报错失败
            return {"data": fixed, "count": 100, "offset": 0}

        client = FlatLocalClient(pager, pager)
        got = []

        async def go():
            async def on_file(f):
                got.append(f["name"])

            try:
                with mock.patch.object(pan115_transfer, "PAN115_LOCAL_FLAT_PAGE_SIZE", 2), \
                        mock.patch.object(pan115_transfer, "PAN115_LOCAL_DIR_PAGE_SIZE", 2):
                    await client.inspect_local_path("/dup", on_file=on_file)
            finally:
                await client.close()

        with self.assertRaisesRegex(RuntimeError, "分页重复"):
            self._run(go())
        self.assertEqual(client.flat_calls, 2)
        self.assertEqual(client.vertical_calls, 2)
        # 重复页报错前首页可能已流式产出（不推进进度），但任务会 failed，绝不按空目录 success
        self.assertTrue(set(got) <= {"a.mp4", "b.mp4"})

    def test_recursive_count_under_report_paginates_tail(self):
        """逐目录核实分页：count 少报但满页时继续翻页，不漏尾部文件。"""
        all_items = [_file_item(f"f{i}", "root", f"f{i}.mp4") for i in range(5)]

        def pager(dir_id, limit, offset):
            page = all_items[offset:offset + limit]
            return {"data": page, "count": 2, "offset": offset + len(page)}

        client = FlatLocalClient([], pager)  # 扁平空响应必须回退核实
        got = []

        async def go():
            async def on_file(f):
                got.append(f["name"])

            try:
                with mock.patch.object(pan115_transfer, "PAN115_LOCAL_DIR_PAGE_SIZE", 2):
                    res = await client.inspect_local_path("/under", on_file=on_file)
            finally:
                await client.close()
            return res

        res = self._run(go())
        self.assertEqual(res["strategy"], "recursive")
        self.assertEqual(sorted(got), [f"f{i}.mp4" for i in range(5)])

    def test_recursive_cycle_dirs_do_not_hang(self):
        """逐目录递归遇到目录成环（子目录指回已登记祖先/已访问目录）：不重复入队、不死循环。"""
        vertical = {
            "root": [_dir_item("d1", "root", "A"), _file_item("f0", "root", "top.mp4")],
            "d1": [_dir_item("d2", "d1", "B"), _file_item("f1", "d1", "a.mp4")],
            "d2": [_dir_item("d1", "d2", "Back"), _file_item("f2", "d2", "b.mp4")],
        }
        client = FlatLocalClient(vertical["root"], vertical)
        got = []

        async def go():
            async def on_file(f):
                got.append((f["name"], tuple(f["path"])))

            try:
                res = await client.inspect_local_path("/edge", on_file=on_file)
            finally:
                await client.close()
            return res

        res = self._run(go())
        self.assertEqual(res["strategy"], "recursive")
        self.assertEqual(sorted(got), [("a.mp4", ("A",)), ("b.mp4", ("A", "B")), ("top.mp4", ())])
        self.assertEqual(client.vertical_calls, 3)


# ---------------------------------------------------------------------------
# 账号级共享节拍 / 冷却抛错
# ---------------------------------------------------------------------------
class Pan115PacingTests(unittest.TestCase):
    def test_shared_pace_serializes_same_cookie_across_callers_and_loops(self):
        async def go():
            starts = []

            async def one(idx):
                await pan115_account_pace("cookie-pace-test", 60)
                starts.append((idx, time.monotonic()))

            # 两个不同“模块/任务”的调用者共用同一 cookie 节拍闸
            await asyncio.gather(one(1), one(2), one(3))
            starts.sort(key=lambda x: x[1])
            gaps = [starts[i + 1][1] - starts[i][1] for i in range(2)]
            return gaps

        gaps = asyncio.run(go())
        for gap in gaps:
            self.assertGreaterEqual(gap, 0.045, f"同 cookie 相邻请求未按节拍串行：{gaps}")

    def test_different_cookies_not_serialized(self):
        async def go():
            t0 = time.monotonic()
            await asyncio.gather(
                pan115_account_pace("cookie-A-pace", 120),
                pan115_account_pace("cookie-B-pace", 120),
            )
            return time.monotonic() - t0

        self.assertLess(asyncio.run(go()), 0.1)


def _bare_service(config: dict) -> TransferService:
    svc = TransferService.__new__(TransferService)
    svc._cached_transfer_config = dict(config)
    svc._deleted_task_ids = {}
    svc._pan115_account_buckets = {}
    svc._pan115_download_semaphore = None
    svc._account_health = {}
    svc._account_transient_until = {}
    svc._account_stats = {}
    svc._offline_slots_condition = None
    svc._offline_slots_used = 0
    svc._offline_slot_waiters = deque()
    svc._offline_submit_semaphore = None
    svc._offline_submit_pace_lock = None
    svc._offline_submit_next_ok_ms = 0.0
    svc._last_save_ms = {}
    svc._progress_trackers = {}
    svc._remember_config = lambda cfg: None
    svc._get_transfer_config = types.MethodType(
        lambda self: _async_return(self._cached_transfer_config), svc
    )
    svc._add_aggregated_task_log = types.MethodType(
        lambda self, task, level, key, message, **kw: _add_task_log(task, level, message) or 1, svc
    )
    return svc


async def _async_return(value):
    return value


class Pan115CooldownEnqueueTests(unittest.TestCase):
    def test_enqueue_raises_immediately_when_cooling_and_wait_false(self):
        async def go():
            config = {"concurrency": 1, "downloadMinIntervalMs": 0, "downloadRiskCooldownMs": 60000}
            svc = _bare_service(config)
            account = {"cookie": "cookie-cooldown-test", "name": "A"}
            ran = {"n": 0}

            async def job():
                ran["n"] += 1
                return "ok"

            # 第一次触发风控 → 触发账号冷却并抛出原错误
            async def risky_job():
                ran["n"] += 1
                raise ValueError("访问过于频繁，请稍后再试")

            with self.assertRaises(Exception):
                await svc._enqueue_pan115_download(risky_job, account=account)
            self.assertGreater(svc._pan115_risk_cooldown_remaining_ms(account), 0)

            # 冷却期内：取直链路径（wait_cooldown=False）立即抛 Pan115CooldownPending，
            # 不进 job、不占并发闸
            t0 = time.monotonic()
            with self.assertRaises(Pan115CooldownPending) as ctx:
                await svc._enqueue_pan115_download(job, account=account, wait_cooldown=False)
            self.assertLess(time.monotonic() - t0, 0.2)
            self.assertEqual(ran["n"], 1)
            self.assertGreater(ctx.exception.retry_after_ms, 1000)

        asyncio.run(go())

    def test_get_download_url_parks_on_risk_instead_of_waiting(self):
        async def go():
            config = {
                "concurrency": 1,
                "offlineSlots": 1,
                "downloadMinIntervalMs": 0,
                "downloadMaxAttempts": 3,
                "downloadRetryBaseMs": 0,
                "downloadRiskCooldownMs": 60000,
                "downloadRiskMaxWaits": 1,
            }
            svc = _bare_service(config)
            account = {"cookie": "cookie-risk-park", "name": "A"}
            task = {"id": "t1", "kind": "pan115_share", "shareCode": "abc", "files": [], "logs": []}
            file = {"id": "1", "name": "a.mp4", "size": 10, "path": [], "status": "running"}
            task["files"].append(file)
            client = Pan115TransferClient("dummy")
            state = {"calls": 0}

            async def fake_enqueue(job, account=None, wait_cooldown=True):
                state["calls"] += 1
                if state["calls"] == 1:
                    raise ValueError("访问过于频繁，请稍后再试")
                # 风控已触发：冷却期内 wait_cooldown=False 立即抛冷却
                raise Pan115CooldownPending(45000, "冷却")

            svc._enqueue_pan115_download = fake_enqueue
            svc._download_url_candidates = types.MethodType(lambda self, primary, allow: [primary], svc)
            try:
                with self.assertRaises(Pan115CooldownPending) as ctx:
                    await svc._get_pan115_download_url(task, file, client, account)
            finally:
                await client.close()
            # 没有原地 sleep 好几轮：只尝试了 2 次（一次撞风控、一次立即冷却）
            self.assertEqual(state["calls"], 2)
            self.assertEqual(file.get("offlineRiskWaits"), 1)
            self.assertGreater(ctx.exception.retry_after_ms, 1000)

            # 预算耗尽（riskMaxWaits=1，file 已累计 1 次）：不再 park，直接抛错走换号/失败
            state["calls"] = 0  # 下一次调用首撞风控（file 已有 1 次预算记录）
            client2 = Pan115TransferClient("dummy")
            try:
                with self.assertRaises(Exception) as ctx2:
                    await svc._get_pan115_download_url(task, file, client2, account)
            finally:
                await client2.close()
            self.assertNotIsInstance(ctx2.exception, Pan115CooldownPending)

        asyncio.run(go())


# ---------------------------------------------------------------------------
# 全局离线名额 FIFO 公平性
# ---------------------------------------------------------------------------
class OfflineSlotFifoServiceTests(unittest.TestCase):
    def test_fifo_waiters_no_queue_jump(self):
        async def go():
            svc = _bare_service({"concurrency": 1, "offlineSlots": 1})
            wa, wb, wc = object(), object(), object()
            self.assertTrue(await svc.try_acquire_offline_slot(waiter=wa))
            self.assertFalse(await svc.try_acquire_offline_slot(waiter=wb))
            self.assertFalse(await svc.try_acquire_offline_slot(waiter=wc))
            await svc.release_offline_slot()
            # 队列顺序 [wb, wc]：无令牌调用不能插队
            self.assertFalse(await svc.try_acquire_offline_slot())
            # 后到的 c 先试也不行（不是队首）
            self.assertFalse(await svc.try_acquire_offline_slot(waiter=wc))
            # 队首 b 拿到名额
            self.assertTrue(await svc.try_acquire_offline_slot(waiter=wb))
            self.assertFalse(await svc.try_acquire_offline_slot(waiter=wc))
            # b 离队（终态/取消）后 c 成为队首；名额释放后 c 拿到
            await svc.release_offline_slot()
            self.assertTrue(await svc.try_acquire_offline_slot(waiter=wc))
            self.assertEqual(svc._offline_slots_used, 1)
            await svc.release_offline_slot()
            await svc.leave_offline_slot_queue(wb)
            self.assertEqual(list(svc._offline_slot_waiters), [])

        asyncio.run(go())

    def test_large_task_does_not_starve_small_task(self):
        """任务 A 排了 50 个文件，任务 B 后到 1 个文件：全局 1 个名额轮转时 B 不会被无限插队。"""
        async def go():
            svc = _bare_service({"concurrency": 1, "offlineSlots": 1})
            token_a = [object() for _ in range(50)]
            token_b = object()
            # A 的第 1 个文件先拿到名额；其余 49 个排队
            self.assertTrue(await svc.try_acquire_offline_slot(waiter=token_a[0]))
            for tk in token_a[1:]:
                self.assertFalse(await svc.try_acquire_offline_slot(waiter=tk))
            # B 后到排队（排在 A 的 49 个之后）
            self.assertFalse(await svc.try_acquire_offline_slot(waiter=token_b))
            # 名额逐个释放后按 FIFO 依次拿到；每次拿到的都是队首
            granted = []
            for _ in range(60):
                await svc.release_offline_slot()
                queue = list(svc._offline_slot_waiters)
                if not queue:
                    break
                head = queue[0]
                self.assertTrue(await svc.try_acquire_offline_slot(waiter=head))
                granted.append("B" if head is token_b else "A")
            # 队列按序推进：B 在其前面 49 个之后拿到一次（不会被无限插队/饿死）
            self.assertEqual(granted.count("B"), 1)
            self.assertEqual(granted.index("B"), len(token_a) - 1)

        asyncio.run(go())


# ---------------------------------------------------------------------------
# 管线替身（离线管理器测试）
# ---------------------------------------------------------------------------
class FakePan123:
    def __init__(self, listing=None):
        self.listing = listing or {}
        self.list_calls = []
        self.created = 0

    async def list_files(self, dir_id, *args, **kwargs):
        self.list_calls.append(str(dir_id))
        return list(self.listing.get(str(dir_id), []))

    async def create_offline_download(self, url, dir_id, name):
        self.created += 1
        return 9000 + self.created

    async def get_offline_process(self, task_id):
        return {"status": 1}

    async def rename_file(self, file_id, name):
        return True

    async def move_files(self, ids, dir_id):
        return True

    async def trash_files(self, ids):
        return True

    async def ensure_path(self, root, path):
        return f"dir:{'/'.join(path)}"


class FakeService:
    def __init__(self, slots=2, config=None):
        self.slots = slots
        self.config = config or {"concurrency": 1, "offlineSlots": slots}
        self._deleted_task_ids = {}
        self._offline_slots_used = 0
        self._offline_slots_condition = None
        self._offline_slot_waiters = deque()
        self.saves = 0
        self.checkpoint_calls = []
        self.slot_events = []
        self._offline_submit_semaphore = asyncio.Semaphore(2)

    async def _get_transfer_config(self):
        return self.config

    def _max_offline_slots(self, config):
        return int(config.get("offlineSlots") or self.slots)

    async def try_acquire_offline_slot(self, waiter=None):
        limit = self._max_offline_slots(self.config)
        if waiter is not None:
            if waiter not in self._offline_slot_waiters:
                self._offline_slot_waiters.append(waiter)
            is_head = bool(self._offline_slot_waiters) and self._offline_slot_waiters[0] is waiter
        else:
            is_head = not self._offline_slot_waiters
        if is_head and self._offline_slots_used < limit:
            self._offline_slots_used += 1
            if waiter is not None:
                try:
                    self._offline_slot_waiters.remove(waiter)
                except ValueError:
                    pass
            self.slot_events.append("acquire")
            return True
        return False

    async def leave_offline_slot_queue(self, waiter):
        if waiter is None:
            return
        try:
            self._offline_slot_waiters.remove(waiter)
        except ValueError:
            pass

    async def release_offline_slot(self):
        if self._offline_slots_used > 0:
            self._offline_slots_used -= 1
        self.slot_events.append("release")

    async def _save_transfer_task(self, task, force=True):
        self.saves += 1
        return True

    async def _save_file_checkpoints(self, task, files):
        for f in files:
            self.checkpoint_calls.append(dict(f))
        return True

    async def _remember_transfer_hash(self, file, created):
        return None

    def _fallback_account(self):
        return {"cookie": "cookie-fake", "name": "A"}

    def _local_source_account_or_none(self):
        return None

    def _add_aggregated_task_log(self, task, level, key, message, *, every=20):
        return 1

    def _get_offline_submit_semaphore(self):
        return self._offline_submit_semaphore

    @asynccontextmanager
    async def offline_submit_pacing(self):
        yield


def _make_task(n=0, kind="pan115_local"):
    files = [
        {
            "id": f"f{i}",
            "name": f"v{i}.mp4",
            "size": 1000 + i,
            "path": [],
            "status": "pending",
            "targetDirId": "100",
        }
        for i in range(n)
    ]
    return {
        "id": "task-orch-test",
        "kind": kind,
        "source": "115_local",
        "title": "合成测试",
        "status": "running",
        "files": files,
        "logs": [],
        "totalFiles": n,
        "doneFiles": 0,
    }


def _make_pipeline(task=None, slots=2, pan123=None, service=None):
    task = task or _make_task(0)
    service = service or FakeService(slots=slots)
    pipeline = TransferPipeline(service, task, {"concurrency": 1, "offlineSlots": slots, "targetDirId": "0"})
    pipeline.pan123 = pan123 or FakePan123()
    return pipeline


# ---------------------------------------------------------------------------
# 风控冷却 park：不判失败、不占提交位/名额，到期回队列继续
# ---------------------------------------------------------------------------
class CooldownParkTests(unittest.TestCase):
    def test_submit_park_releases_capacity_and_resumes(self):
        async def go():
            task = _make_task(2)
            pipeline = _make_pipeline(task, slots=2)
            mgr = pipeline.offline
            mgr.max_inflight = 1
            calls = {"n": 0}

            async def fake_fetch(item):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise Pan115CooldownPending(150, "115 取直链冷却中")
                return f"http://offline.example/{item.file['id']}.mp4"

            mgr._fetch_source_url = fake_fetch
            item1 = OfflineItem(task["files"][0], "100", "0")
            mgr.queue(item1)
            await mgr.fill()
            await asyncio.sleep(0.05)
            # 冷却：不判失败、无 taskId、提交位释放、无占名额
            self.assertTrue(item1.parked)
            self.assertFalse(item1.failed)
            self.assertFalse(item1.done)
            self.assertIsNone(item1.file.get("offlineTaskId"))
            self.assertEqual(item1.file.get("offlineSubmitPhase"), "preparing")
            self.assertNotIn("offlineSubmitIntentAt", item1.file)
            self.assertEqual(mgr._submitting, 0)
            self.assertFalse(item1.slot_held)
            self.assertEqual(len(mgr._parked), 1)
            self.assertEqual(mgr.unresolved_count(), 1)
            self.assertTrue(any("offlineRisk" not in c for c in pipeline.service.checkpoint_calls))

            # 冷却期内其他文件不被堵：可以正常提交
            item2 = OfflineItem(task["files"][1], "100", "0")
            mgr.queue(item2)
            await mgr.fill()
            await asyncio.sleep(0.05)
            self.assertTrue(item2.submitted)
            self.assertTrue(str(item2.file.get("offlineTaskId")).isdigit())

            # 冷却到期：promote 回 pending → fill 重新派发 → 提交成功、名额仍受控
            item1.parked_until_ms = time.monotonic() * 1000 - 1
            mgr._promote_parked_sync()
            self.assertIn(item1, mgr.pending)
            self.assertEqual(mgr._parked, [])
            mgr.max_inflight = 2
            await mgr.fill()
            await asyncio.sleep(0.05)
            self.assertTrue(item1.submitted)
            self.assertTrue(str(item1.file.get("offlineTaskId")).isdigit())
            self.assertFalse(item1.parked)
            await mgr.cancel_submit_tasks()
            await mgr.release_all_slots()

        asyncio.run(go())

    def test_parked_items_not_killed_by_pending_deadline(self):
        async def go():
            task = _make_task(1)
            pipeline = _make_pipeline(task, slots=1)
            mgr = pipeline.offline
            mgr.max_inflight = 1

            async def fake_fetch(item):
                raise Pan115CooldownPending(60_000, "冷却")

            mgr._fetch_source_url = fake_fetch
            item = OfflineItem(task["files"][0], "100", "0")
            mgr.queue(item)
            await mgr.fill()
            await asyncio.sleep(0.05)
            self.assertTrue(item.parked)
            # 模拟冷却时间已经很长：park 不在 pending 里，_check_pending_deadlines 不会误杀
            item.parked_until_ms = time.monotonic() * 1000 + 60_000
            item.parked_until_ms = time.monotonic() * 1000 - 1
            # 未到期前（把截止拨回未来）不 promote、不判失败
            item.parked_until_ms = time.monotonic() * 1000 + 60_000
            mgr._promote_parked_sync()
            progressed = await mgr._check_pending_deadlines()
            self.assertFalse(progressed)
            self.assertFalse(item.failed)
            await mgr.cancel_submit_tasks()
            await mgr.release_all_slots()

        asyncio.run(go())

    def test_resubmit_is_scheduled_in_background_and_parks_on_cooldown(self):
        async def go():
            task = _make_task(1)
            pipeline = _make_pipeline(task, slots=1)
            mgr = pipeline.offline
            item = OfflineItem(task["files"][0], "100", "0")
            item.submitted = True
            item.slot_held = True
            task["files"][0]["offlineTaskId"] = 123
            mgr.items.append(item)

            async def cooldown_resubmit(it):
                await asyncio.sleep(0.01)
                raise Pan115CooldownPending(500, "冷却")

            mgr._resubmit_item = cooldown_resubmit
            t0 = time.monotonic()
            mgr._schedule_resubmit(item)
            # 非阻塞：立即返回，重提在后台 task 里跑
            self.assertLess(time.monotonic() - t0, 0.05)
            self.assertTrue(item.resubmitting)
            # 重复调度被忽略
            mgr._schedule_resubmit(item)
            await asyncio.sleep(0.08)
            self.assertFalse(item.resubmitting)
            self.assertFalse(item.failed)
            self.assertFalse(item.slot_held)
            self.assertGreater(item.resubmit_not_before_ms, time.monotonic() * 1000)
            await mgr.cancel_submit_tasks()
            await mgr.release_all_slots()

        asyncio.run(go())


# ---------------------------------------------------------------------------
# 提交前快照缓存 / 提交名索引
# ---------------------------------------------------------------------------
class SnapshotCacheTests(unittest.TestCase):
    def test_snapshot_list_files_cached_per_dir_ttl(self):
        async def go():
            listing = {
                "100": [{"fileId": 1, "filename": "a.mp4", "size": 10, "type": 0}],
                "0": [],
            }
            pan123 = FakePan123(listing)
            pipeline = _make_pipeline(_make_task(0), pan123=pan123)
            # 全量套件 conftest 会把根目录列表缓存调成 0（加速等待测试），这里固定 TTL 验证缓存行为
            with mock.patch("app.transfer_pipeline.OFFLINE_ROOT_LIST_CACHE_MS", 45000), \
                    mock.patch("app.transfer_pipeline.OFFLINE_DIR_SNAPSHOT_CACHE_MS", 15000):
                snap = await pipeline.snapshot_candidate_file_ids("0", "100")
                self.assertIn(1, snap["100"])
                calls_after_first = len(pan123.list_calls)
                self.assertEqual(calls_after_first, 2)  # 目录 + 根
                # 同一目录连续 20 次提交前快照：不会再触发 list_files（旧实现=20 次目录列表）
                for _ in range(20):
                    snap = await pipeline.snapshot_candidate_file_ids("0", "100")
                    self.assertIn(1, snap["100"])
                self.assertEqual(len(pan123.list_calls), calls_after_first)
                # 共享已知集增量生效（刚创建/预留的 ID 自动并入）
                pipeline._remember_created_file(555)
                snap = await pipeline.snapshot_candidate_file_ids("0", "100")
                self.assertIn(555, snap["100"])
            print(f"[metric] snapshot list_files: 旧=每提交1次目录(21次) 新={len(pan123.list_calls)}次")

        asyncio.run(go())

    def test_unique_submit_name_uses_index_and_disambiguates(self):
        async def go():
            task = _make_task(3)
            pipeline = _make_pipeline(task)
            f0, f1, f2 = task["files"]
            for f in task["files"]:
                f["name"] = "same.mp4"
                f["size"] = 100
                f["id"] = f["id"]  # 不同源 ID
            # 首个文件保留原名并登记
            self.assertEqual(pipeline._unique_submit_name(f0, "same.mp4"), "same.mp4")
            # 同目录同名不同源 ID：走索引发现冲突 → 消歧名稳定且互不相同
            unique_f1 = pipeline._unique_submit_name(f1, "same.mp4")
            unique_f2 = pipeline._unique_submit_name(f2, "same.mp4")
            self.assertNotEqual(unique_f1, "same.mp4")
            self.assertNotEqual(unique_f2, "same.mp4")
            self.assertNotEqual(unique_f1, unique_f2)
            self.assertRegex(unique_f1, r"\.p[0-9a-f]+\.mp4$")
            # 相同文件重复调用结果稳定（幂等）
            self.assertEqual(pipeline._unique_submit_name(f1, "same.mp4"), unique_f1)
            print(f"[metric] unique_submit_name 索引模式，消歧名={unique_f1}")

        asyncio.run(go())


# ---------------------------------------------------------------------------
# checkpoint 增量落库 / 重启恢复
# ---------------------------------------------------------------------------
class CheckpointPersistenceTests(unittest.TestCase):
    def test_checkpoint_overlay_reset_and_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp))
            task = _make_task(3)
            for f in task["files"]:
                f["status"] = "running"
                f["targetPath"] = "/"
            task["status"] = "running"
            store.save_transfer_task(task)
            # 关键节点：文件写 offlineTaskId / phase（单文件 checkpoint）
            f = dict(task["files"][0])
            f["offlineTaskId"] = 777
            f["offlineSubmitPhase"] = "created"
            f["offlineStatus"] = "running"
            f["status"] = "running"  # 提交后等待落盘中的状态（重启时会被 reset 成 pending）
            store.save_transfer_file_checkpoints(task["id"], [(_file_key(f), f)])

            t0 = time.monotonic()
            loaded = store.get_transfer_task(task["id"])
            self.assertEqual(loaded["files"][0].get("offlineTaskId"), 777)
            self.assertEqual(loaded["files"][0].get("offlineSubmitPhase"), "created")
            self.assertEqual(loaded["doneFiles"], 0)
            # 重启恢复：running→pending，但 checkpoint 的 taskId/phase 保留（不重复提交）
            changed = store.reset_running_transfer_tasks()
            self.assertGreaterEqual(changed, 1)
            loaded = store.get_transfer_task(task["id"])
            self.assertEqual(loaded["status"], "queued")
            self.assertEqual(loaded["files"][0].get("offlineTaskId"), 777)
            self.assertEqual(loaded["files"][0].get("offlineSubmitPhase"), "created")
            self.assertEqual(loaded["files"][0].get("status"), "pending")
            # 全量保存写 blob 后清空 checkpoint（blob 是权威）
            store.save_transfer_task(loaded)
            with store._connect() as conn:
                rows = conn.execute(
                    "SELECT COUNT(*) AS c FROM transfer_file_checkpoints WHERE task_id = ?", (task["id"],)
                ).fetchone()
            self.assertEqual(rows["c"], 0)
            # 删除任务同时清 checkpoint
            store.save_transfer_file_checkpoints(task["id"], [("k", f)])
            self.assertTrue(store.delete_transfer_task(task["id"]))
            with store._connect() as conn:
                rows = conn.execute(
                    "SELECT COUNT(*) AS c FROM transfer_file_checkpoints WHERE task_id = ?", (task["id"],)
                ).fetchone()
            self.assertEqual(rows["c"], 0)
            print(f"[metric] checkpoint overlay read={round((time.monotonic() - t0) * 1000, 2)}ms")

    def test_db_write_count_and_cost_benchmark(self):
        """基准：1000 文件任务，提交关键节点全量写 vs 单文件 checkpoint 写。"""
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp))
            task = _make_task(1000)
            store.save_transfer_task(task)
            t0 = time.monotonic()
            for _ in range(20):
                store.save_transfer_task(task)
            full_ms = (time.monotonic() - t0) * 1000 / 20
            f = dict(task["files"][0])
            f["offlineTaskId"] = 42
            key = _file_key(f)
            t0 = time.monotonic()
            for i in range(20):
                f["offlineProgress"] = i
                store.save_transfer_file_checkpoints(task["id"], [(key, f)])
            cp_ms = (time.monotonic() - t0) * 1000 / 20
            print(
                f"[metric] DB 保存 1000 文件任务: 全量={full_ms:.2f}ms/次 checkpoint={cp_ms:.2f}ms/次 "
                f"加速={full_ms / max(cp_ms, 0.001):.1f}x"
            )
            self.assertLess(cp_ms, full_ms)


# ---------------------------------------------------------------------------
# 空目录/排除后 0 文件：正常成功，不是失败；真实错误仍失败
# ---------------------------------------------------------------------------
class EmptyTaskSemanticsTests(unittest.TestCase):
    def _make_local_task(self):
        task = _make_task(0, kind="pan115_local")
        task["shareCode"] = "local:/转存"
        task["shareUrl"] = "115://local?path=%2F%E8%BD%AC%E5%AD%98"
        task["sourceText"] = "/转存"
        return task

    def _make_share_task(self):
        task = _make_task(0, kind="pan115_share")
        task["shareCode"] = "share-empty"
        task["shareUrl"] = "https://115.com/s/share-empty"
        task["source"] = "115_share"
        return task

    def _run(self, coro):
        return asyncio.run(coro)

    def test_empty_local_dir_completes_success(self):
        """目录存在且枚举成功但 0 文件：应 success、0/0，日志 INFO，不报错。"""
        class Service(FakeService):
            async def _create_pan123_client(self):
                return FakePan123()

            def _filter_live_accounts(self, accounts, task=None):
                return accounts or []

            def _local_source_pan115_account(self):
                return {"name": "T", "cookie": "dummy"}

            async def _inspect_pan115_local_path(self, task, path, account, config, on_file=None):
                return {
                    "inspection": {
                        "title": "转存", "local_path": "/转存", "root_cid": "root",
                        "dir_map": {"root": "/转存"}, "strategy": "flat",
                    },
                    "account": account,
                }

        task = self._make_local_task()
        service = Service()
        pipeline = _make_pipeline(task, service=service)

        self._run(pipeline.run())

        self.assertEqual(task["status"], "success")
        self.assertEqual(task["totalFiles"], 0)
        self.assertEqual(task["doneFiles"], 0)
        self.assertTrue(task.get("finishedAt"))
        self.assertEqual(task["files"], [])
        error_logs = [entry for entry in task["logs"] if entry.get("level") == "error"]
        self.assertEqual(error_logs, [])
        info_text = "\n".join(str(entry.get("message") or entry.get("text") or "") for entry in task["logs"])
        self.assertIn("没有可搬运的文件", info_text)
        self.assertIn("正常结束", info_text)
        self.assertGreater(service.saves, 0)

    def test_empty_share_link_completes_success(self):
        """分享链接成功枚举但 0 文件：与本地盘同一语义，正常 success。"""
        class Service(FakeService):
            async def _create_pan123_client(self):
                return FakePan123()

            def _filter_live_accounts(self, accounts, task=None):
                return accounts or []

            async def _inspect_pan115_share(self, task, link, accounts, fallback_cookie, on_file=None):
                return {
                    "inspection": {
                        "title": "空分享", "receive_code": "",
                        "strategy": "share", "files": [],
                    },
                    "account": {"name": "A", "cookie": "dummy"},
                }

        task = self._make_share_task()
        service = Service()
        pipeline = _make_pipeline(task, service=service)

        self._run(pipeline.run())

        self.assertEqual(task["status"], "success")
        self.assertEqual(task["totalFiles"], 0)
        self.assertEqual(task["doneFiles"], 0)
        error_logs = [entry for entry in task["logs"] if entry.get("level") == "error"]
        self.assertEqual(error_logs, [])

    def test_all_files_filtered_by_exclude_rules_completes_success(self):
        """排除规则作用在取直链之前：全部被排除/剪枝后 0 文件，仍正常 success。"""
        flat_items = [
            _dir_item("d1", "root", "SkipDir"),
            _file_item("f1", "root", "a.tmp"),
            _file_item("f2", "d1", "b.tmp"),
        ]

        class Service(FakeService):
            async def _create_pan123_client(self):
                return FakePan123()

            def _filter_live_accounts(self, accounts, task=None):
                return accounts or []

            def _local_source_pan115_account(self):
                return {"name": "T", "cookie": "dummy"}

            async def _inspect_pan115_local_path(self, task, path, account, config, on_file=None):
                client = FlatLocalClient(flat_items, {"root": flat_items, "d1": flat_items[3:]})
                try:
                    result = await client.inspect_local_path(
                        path, exclude_suffixes=["tmp"], exclude_cids=[], on_file=on_file,
                    )
                finally:
                    await client.close()
                return {"inspection": result, "account": account}

        task = self._make_local_task()
        service = Service()
        pipeline = _make_pipeline(task, service=service)

        self._run(pipeline.run())

        self.assertEqual(task["status"], "success")
        self.assertEqual(task["totalFiles"], 0)
        self.assertEqual(task["doneFiles"], 0)
        self.assertEqual(task["files"], [])
        self.assertEqual([e for e in task["logs"] if e.get("level") == "error"], [])

    def test_flat_nonempty_streams_into_pipeline_with_paths(self):
        """本地盘含子目录：扁平只返回直属条目，回退逐目录核实后流式进入管线，路径正确不重不漏。"""
        flat_items = [
            _dir_item("d1", "root", "Sub"),
            _file_item("f0", "root", "top.mp4", size=100),
        ]
        vertical = {
            "root": flat_items,
            "d1": [_file_item("f1", "d1", "nested.mp4", size=200)],
        }

        class Service(FakeService):
            strategy = ""
            flat_calls = -1
            vertical_calls = -1

            async def _create_pan123_client(self):
                return FakePan123()

            def _filter_live_accounts(self, accounts, task=None):
                return accounts or []

            def _local_source_pan115_account(self):
                return {"name": "T", "cookie": "dummy"}

            def _local_source_account_or_none(self):
                return None

            async def _inspect_pan115_local_path(self, task, path, account, config, on_file=None):
                client = FlatLocalClient(flat_items, vertical)
                try:
                    result = await client.inspect_local_path(path, on_file=on_file)
                finally:
                    await client.close()
                self.strategy = result["strategy"]
                self.flat_calls = client.flat_calls
                self.vertical_calls = client.vertical_calls
                return {"inspection": result, "account": account}

        task = self._make_local_task()
        service = Service()
        pipeline = _make_pipeline(task, service=service)

        async def fake_prepare(file):
            # 隔离后续搬运网络请求，只验证枚举流式进入管线且相对路径未错位
            file["status"] = "skipped"
            file["finishedAt"] = "2026-12-23T00:00:00+00:00"
            return False

        pipeline._prepare_file = fake_prepare
        self._run(pipeline.run())

        self.assertEqual(service.strategy, "recursive")
        self.assertEqual(service.flat_calls, 1)
        self.assertEqual(service.vertical_calls, 2)
        self.assertEqual(task["status"], "success")
        self.assertEqual(task["totalFiles"], 2)
        by_name = {f["name"]: f for f in task["files"]}
        self.assertEqual(by_name["top.mp4"]["path"], [])
        self.assertEqual(by_name["nested.mp4"]["path"], ["Sub"])
        self.assertEqual(by_name["top.mp4"]["status"], "skipped")
        self.assertEqual(by_name["nested.mp4"]["status"], "skipped")

    def test_local_api_error_marks_task_failed_not_success(self):
        """线上故障回归：本地盘列表接口异常且核实也失败时，任务必须 failed，不能按空目录 success。"""
        def broken_flat(dir_id, limit, offset):
            raise RuntimeError("115 本地盘列表(扁平) 接口异常")

        def broken_vertical(dir_id, limit, offset):
            raise RuntimeError("115 本地盘列表 接口异常")

        class Service(FakeService):
            async def _create_pan123_client(self):
                return FakePan123()

            def _filter_live_accounts(self, accounts, task=None):
                return accounts or []

            def _local_source_pan115_account(self):
                return {"name": "T", "cookie": "dummy"}

            async def _inspect_pan115_local_path(self, task, path, account, config, on_file=None):
                client = FlatLocalClient(broken_flat, broken_vertical)
                try:
                    result = await client.inspect_local_path(path, on_file=on_file)
                finally:
                    await client.close()
                return {"inspection": result, "account": account}

        task = self._make_local_task()
        pipeline = _make_pipeline(task, service=Service())
        with self.assertRaises(RuntimeError) as ctx:
            self._run(pipeline.run())
        self.assertIn("接口异常", str(ctx.exception))
        self.assertNotEqual(task["status"], "success")
        self.assertEqual(task.get("totalFiles", 0), 0)

    def test_missing_local_dir_still_fails(self):
        """目录不存在属于真实错误：异常必须以 failed 收尾，不能按空目录 success。"""
        class Service(FakeService):
            async def _create_pan123_client(self):
                return FakePan123()

            def _filter_live_accounts(self, accounts, task=None):
                return accounts or []

            def _local_source_pan115_account(self):
                return {"name": "T", "cookie": "dummy"}

            async def _inspect_pan115_local_path(self, task, path, account, config, on_file=None):
                raise RuntimeError("115 本地盘目录不存在：/不存在")

        task = self._make_local_task()
        pipeline = _make_pipeline(task, service=Service())
        with self.assertRaises(RuntimeError) as ctx:
            self._run(pipeline.run())
        self.assertIn("目录不存在", str(ctx.exception))
        self.assertNotEqual(task["status"], "success")

    def test_api_error_marks_task_failed_via_service_wrapper(self):
        """115 接口异常/风控无法恢复等真实错误经 service 包装后仍为 failed。"""
        task = self._make_local_task()
        service = object.__new__(TransferService)
        service._active_task_ids = {task["id"]}
        service._pipelines = {task["id"]: object()}
        service._active_pan123_share_copy_task_id = None
        service.kick = lambda: None

        async def failing_run_task(t):
            raise RuntimeError("115 接口异常：风控拦截")

        async def save_task(t, force=True):
            return True

        async def notify(t):
            return None

        async def discard(t):
            return None

        service._run_task = failing_run_task
        service._save_transfer_task = save_task
        service._notify_task = notify
        service._discard_finished_task_record = discard

        self._run(service._run_task_safely_wrapper(task))

        self.assertEqual(task["status"], "failed")
        self.assertIn("风控拦截", task.get("error", ""))
        self.assertTrue(task.get("finishedAt"))
        self.assertNotIn(task["id"], service._active_task_ids)
        self.assertNotIn(task["id"], service._pipelines)
        messages = "\n".join(str(entry.get("message") or entry.get("text") or "") for entry in task["logs"])
        self.assertIn("任务失败", messages)


if __name__ == "__main__":
    unittest.main()