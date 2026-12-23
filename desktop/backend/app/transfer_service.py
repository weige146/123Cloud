"""115 to 123 cloud transfer service（任务调度门面）。

任务编排保留在这里：入队、去重、并发调度、暂停窗口、账号池健康、
115 直链获取与轮换、通知钩子。单次搬运的六个执行阶段（解析→规划→
秒传→离线→等待→收尾）在 transfer_pipeline.TransferPipeline 里。
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import random
import re
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Coroutine, Dict, List, Optional, Set, Tuple
from uuid import uuid4

import httpx

from .netproxy import format_error, pan_proxy_kwargs
from .pan115 import (
    USER_AGENT as PAN115_USER_AGENT,
    local_list_count,
    local_list_items,
    select_115_account,
)
from .pan115_transfer import (
    classify_pan115_account_error,
    is_pan115_risk_control_error,
    extract_115_links,
    pan115_account_pace,
    PAN123_OFFLINE_USER_AGENT,
    Pan115CooldownPending,
    Pan115TransferClient,
)
from .pan123 import (
    PAN123_OAUTH_BROKER_URL,
    Pan123Client,
    Pan123OauthBroker,
    Pan123OpenAPIClient,
    SyncPan123OauthStore,
    parse_pan123_share_url,
)
from .session_store import SessionStore
# 管线与工具函数统一定义在 transfer_pipeline，这里引用并向上层保持兼容导出
from .transfer_pipeline import (  # noqa: F401
    TaskCancelled,
    TransferDirCache,
    TransferPipeline,
    _add_task_log,
    _add_unique_task_log,
    _build_offline_submit_name,
    _build_pan123_path,
    _delay,
    _display_path,
    _file_key,
    _format_bytes,
    _is_done_file,
    _is_local_115_cid_ref,
    _is_local_115_file,
    _is_local_115_task,
    _is_missing_target_dir_error,
    _local_115_cid_from_ref,
    _local_115_path_from_task,
    _local_115_task_code,
    _local_115_task_title,
    _local_115_task_url,
    _merge_files,
    _normalize_local_115_ref,
    _offline_candidate_names,
    _offline_wait_deadline_ms,
    _transfer_cookie_pool,
    _utc_now_iso,
)
from .transfer_pipeline_123to115 import TransferPipeline123to115

logger = logging.getLogger(__name__)


def _safe_int(
    value: Any,
    fallback: int = 0,
    *,
    min_value: Optional[int] = None,
    max_value: Optional[int] = None,
) -> int:
    """把配置/外部数值安全转 int：inf/nan/非数字/布尔一律回退，绝不抛错。

    旧代码多处 int(float(cfg)) 在 cfg=inf 时抛 OverflowError、cfg='abc'
    时抛 ValueError，配置写坏就能让调度/取直链整体崩掉。
    """
    if value is None or isinstance(value, bool):
        result = fallback
    else:
        try:
            number = float(str(value).strip()) if isinstance(value, str) else float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError, OverflowError):
            result = fallback
        else:
            result = int(number) if math.isfinite(number) else fallback
    if min_value is not None:
        result = max(min_value, result)
    if max_value is not None:
        result = min(max_value, result)
    return result


def _safe_float(
    value: Any,
    fallback: float = 0.0,
    *,
    min_value: Optional[float] = None,
    max_value: Optional[float] = None,
) -> float:
    if value is None or isinstance(value, bool):
        result = fallback
    else:
        try:
            number = float(str(value).strip()) if isinstance(value, str) else float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError, OverflowError):
            result = fallback
        else:
            result = number if math.isfinite(number) else fallback
    if min_value is not None:
        result = max(min_value, result)
    if max_value is not None:
        result = min(max_value, result)
    return result


def _env_int(name: str, fallback: int, *, min_value: int, max_value: int) -> int:
    return _safe_int(os.environ.get(name), fallback, min_value=min_value, max_value=max_value)


def _config_bool(value: Any, fallback: bool) -> bool:
    if value is None:
        return fallback
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off", ""):
            return False
        return fallback
    return bool(value)


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _normalize_non_negative_ms(value: Optional[str], fallback: int) -> int:
    return _safe_int(value, fallback, min_value=0)


# ---------------------------------------------------------------------------
# Module-level constants mapped from environment variables
# ---------------------------------------------------------------------------
DEFAULT_POLL_MS = _env_int("TRANSFER_OFFLINE_POLL_MS", 5000, min_value=100, max_value=300_000)
DEFAULT_MAX_POLLS = _env_int("TRANSFER_OFFLINE_MAX_POLLS", 240, min_value=1, max_value=10_000)
TRANSFER_PAUSE_TIME_ZONE = os.environ.get("TRANSFER_PAUSE_TIME_ZONE", "Asia/Shanghai")
TRANSFER_PAUSE_START_HOUR = _env_int("TRANSFER_PAUSE_START_HOUR", 18, min_value=-10_000, max_value=10_000) % 24
TRANSFER_PAUSE_END_HOUR = _env_int("TRANSFER_PAUSE_END_HOUR", 1, min_value=-10_000, max_value=10_000) % 24
PAN115_DOWNLOAD_MIN_INTERVAL_MS = _env_int(
    "TRANSFER_115_DOWNLOAD_MIN_INTERVAL_MS", 2500, min_value=0, max_value=60_000
)
PAN115_DOWNLOAD_MAX_ATTEMPTS = _env_int(
    "TRANSFER_115_DOWNLOAD_MAX_ATTEMPTS", 5, min_value=1, max_value=20
)
PAN115_DOWNLOAD_RETRY_BASE_MS = _env_int(
    "TRANSFER_115_DOWNLOAD_RETRY_BASE_MS", 8000, min_value=0, max_value=300_000
)
# 单次取直链尝试的超时：源文件失效时 115 直链接口会长时间挂起，
# 30 秒快速失败后按 transient 退避重试（真限流响应快，不受影响）
PAN115_DOWNLOAD_ATTEMPT_TIMEOUT_MS = _env_int(
    "TRANSFER_115_DOWNLOAD_ATTEMPT_TIMEOUT_MS", 30_000, min_value=5_000, max_value=120_000
)
# 取直链全局并发（不同账号可并行；同账号仍由令牌桶串行+间隔，见 _enqueue_pan115_download）
PAN115_DOWNLOAD_CONCURRENCY = _env_int(
    "TRANSFER_115_DOWNLOAD_CONCURRENCY", 2, min_value=1, max_value=3
)
# 取直链撞 115 风控（风控网页 404/操作频繁）时的账号级冷却：整批暂停
# 该账号取直链，冷却后单路探活、连续风控指数延长。2026-12-22 实测
# 风控期逐文件 8-60 秒重试只会把 5 次机会耗尽并延长风控，故默认
# 首次冷却 2 分钟、翻倍至上限 15 分钟；单文件最多等 8 轮冷却，
# 风控不计入文件失败次数，超限才按 transient 失败/换号。
PAN115_DOWNLOAD_RISK_COOLDOWN_MS = _env_int(
    "TRANSFER_115_DOWNLOAD_RISK_COOLDOWN_MS", 120_000, min_value=0, max_value=3_600_000
)
PAN115_DOWNLOAD_RISK_COOLDOWN_MAX_MS = _env_int(
    "TRANSFER_115_DOWNLOAD_RISK_COOLDOWN_MAX_MS", 900_000, min_value=0, max_value=7_200_000
)
PAN115_DOWNLOAD_RISK_MAX_WAITS = _env_int(
    "TRANSFER_115_DOWNLOAD_RISK_MAX_WAITS", 8, min_value=0, max_value=100
)
# 直链预检并发与抽检率（默认全检，保持旧行为；抽检率 <1 时按文件确定性抽样）
PAN115_PROBE_CONCURRENCY = _env_int("TRANSFER_115_PROBE_CONCURRENCY", 3, min_value=1, max_value=8)
# 预检 UA 与 115 客户端 UA 同步（单常量来源 pan115.USER_AGENT，当前 36.2.28）
PAN115_DOWNLOAD_USER_AGENT = PAN115_USER_AGENT
FILE_CONCURRENCY_MAX = _env_int("TRANSFER_FILE_CONCURRENCY_MAX", 5, min_value=1, max_value=50)
# 分享秒传逐文件间隔与单任务文件数上限（防限流、防误搬超大分享）
PAN123_SHARE_STAGE_INTERVAL_MS = _env_int(
    "PAN123_SHARE_STAGE_INTERVAL_MS", 300, min_value=0, max_value=60_000
)
MAX_SHARE_COPY_FILES = 20000
# 失效 115 账号的全局冷却时长；期间其他任务不再选用该账号
PAN115_ACCOUNT_COOLDOWN_MS = _normalize_non_negative_ms(
    os.environ.get("TRANSFER_115_ACCOUNT_COOLDOWN_MS"), 30 * 60_000
)
# 全局 123 离线提交并发闸门，避免多任务同时提交撞"同时下载超出最大限制"
TRANSFER_OFFLINE_SUBMIT_CONCURRENCY = _env_int(
    "TRANSFER_OFFLINE_SUBMIT_CONCURRENCY", 3, min_value=1, max_value=10
)
# 全局 123 离线提交最小间隔：提交太快会撞"操作频繁，请慢一点"风控，
# 跨任务串行排队，两次提交之间至少隔这么久
TRANSFER_OFFLINE_SUBMIT_SPACING_MS = _env_int(
    "TRANSFER_OFFLINE_SUBMIT_SPACING_MS", 2000, min_value=0, max_value=60_000
)
# 落库节流下限：force=False 的高频保存两次真正写库至少隔这么久
TRANSFER_SAVE_THROTTLE_MIN_MS = 1000


# ---------------------------------------------------------------------------
# Type aliases
# ---------------------------------------------------------------------------
TransferNotifier = Callable[[Dict[str, Any]], Coroutine[Any, Any, Any]]
TransferQueuedNotifier = Callable[[List[Dict[str, Any]]], Coroutine[Any, Any, Any]]
TransferCookieNotifier = Callable[[Dict[str, Any]], Coroutine[Any, Any, Any]]
TransferCleanupNotifier = Callable[[Dict[str, Any]], Coroutine[Any, Any, None]]


async def _close_quietly(client: Any, label: str = "client") -> None:
    """关闭 client 且绝不抛错：close 失败不能掩盖正在传播的原始异常，
    也不能挡住 finally 里后续的清理。取消（CancelledError）照常传播。"""
    if client is None:
        return
    close = getattr(client, "close", None) or getattr(client, "aclose", None)
    if close is None:
        return
    try:
        await close()
    except asyncio.CancelledError:
        raise
    except Exception as error:
        logger.warning(f"关闭 {label} 失败（已忽略）", extra={"error": str(error)})


# ---------------------------------------------------------------------------
# TransferService
# ---------------------------------------------------------------------------
class TransferService:
    def __init__(self, store: SessionStore, read_pan_session: Optional[Callable[[], Coroutine[Any, Any, Optional[Dict[str, Any]]]]] = None):
        self._store = store
        self._read_pan_session = read_pan_session
        self._running = False
        # kick 时调度循环正忙则记一笔，循环退出后补跑，避免新任务无人调度
        self._kick_pending = False
        # 暂停窗口结束唤醒定时器（窗口内排队的任务靠它在窗口结束后被调度）
        self._pause_wake_task: Optional[asyncio.Task[None]] = None
        self._pause_wake_at_ms = 0.0
        self._enqueue_lock: Optional[asyncio.Lock] = None
        self._active_task_ids: Set[str] = set()
        # 有序集合（dict 键序）+ 上限，防止已删/已完成任务 ID 无限增长
        self._deleted_task_ids: Dict[str, None] = {}
        self._notifier: Optional[TransferNotifier] = None
        self._queued_notifier: Optional[TransferQueuedNotifier] = None
        self._cookie_notifier: Optional[TransferCookieNotifier] = None
        self._cleanup_notifier: Optional[TransferCleanupNotifier] = None
        # 115 取直链令牌桶：账号指纹 -> {"lock", "lastStartMs", "lastUsedMs"}。
        # 同账号串行且两次开始至少隔 downloadMinIntervalMs；不同账号在全局
        # 并发闸内并行。旧实现是单链 future 串行，取消后一个会连带取消前一个。
        self._pan115_account_buckets: Dict[str, Dict[str, Any]] = {}
        self._pan115_download_semaphore: Optional[asyncio.Semaphore] = None
        self._pan115_probe_semaphore: Optional[asyncio.Semaphore] = None
        self._probe_http_client: Optional[httpx.AsyncClient] = None
        # 123 目录创建等幂等操作的 singleflight：key -> 在飞 Task
        self._singleflight_tasks: Dict[str, asyncio.Task[Any]] = {}
        # 落库节流（force=False 时）与进度 ETA 跟踪，均有上限防只增不减
        self._last_save_ms: Dict[str, float] = {}
        self._progress_trackers: Dict[str, Dict[str, float]] = {}
        self._cached_transfer_config: Optional[Dict[str, Any]] = None
        # 相同授权配置复用同一 Pan123OpenAPIClient 实例，共享内存 token
        self._pan123_open_client: Optional[Pan123OpenAPIClient] = None
        self._pan123_open_client_key: str = ""
        self._pan123_open_client_lock: Optional[asyncio.Lock] = None
        # 123 分享公开接口（列分享详情/目录，无需登录态）
        self._pan123_share_client = Pan123Client()
        self._active_pan123_share_copy_task_id: Optional[str] = None
        # 任务级管线（解析/规划/秒传/离线各阶段的缓存挂在管线上）
        self._pipelines: Dict[str, TransferPipeline] = {}
        # 115 账号健康状态：cookie 指纹 -> {"name", "coolUntilMs"}；失效账号冷却期内跳过
        self._account_health: Dict[str, Dict[str, Any]] = {}
        # 近期 transient（限流/风控）失败的账号降权截止时间：cookie 指纹 -> monotonic ms
        self._account_transient_until: Dict[str, float] = {}
        # 账号健康评分与成功端点记忆：cookie 指纹 -> 统计（有上限，见 _prune_account_state）
        self._account_stats: Dict[str, Dict[str, Any]] = {}
        # Python 3.9 下在无事件循环时创建 Semaphore 会踩 get_event_loop 的坑，推迟到协程里创建
        self._offline_submit_semaphore: Optional[asyncio.Semaphore] = None
        # 123 离线提交全局节拍：两次提交之间至少隔 TRANSFER_OFFLINE_SUBMIT_SPACING_MS
        self._offline_submit_pace_lock: Optional[asyncio.Lock] = None
        self._offline_submit_next_ok_ms = 0.0
        # 「同时在 123 排队的离线任务」全局名额池：跨搬运任务共享（上限=后台"并发"配置）
        self._offline_slots_condition: Optional[asyncio.Condition] = None
        self._offline_slots_used = 0
        # 离线名额 FIFO 排队令牌：避免单任务大量文件连续抢占饿死其他任务
        self._offline_slot_waiters: "deque[Any]" = deque()

    def _get_offline_submit_semaphore(self) -> asyncio.Semaphore:
        if self._offline_submit_semaphore is None:
            # 首次使用时读配置（offlineSubmitConcurrency，默认兼容 env/3）；
            # Semaphore 上限创建后不可变，改配置需重启进程才生效
            limit = _transfer_runtime_settings(self._cached_transfer_config)[
                "offlineSubmitConcurrency"
            ]
            self._offline_submit_semaphore = asyncio.Semaphore(limit)
        return self._offline_submit_semaphore

    def _get_pan115_download_semaphore(self) -> asyncio.Semaphore:
        if self._pan115_download_semaphore is None:
            limit = _transfer_runtime_settings(self._cached_transfer_config)[
                "downloadConcurrency"
            ]
            self._pan115_download_semaphore = asyncio.Semaphore(limit)
        return self._pan115_download_semaphore

    def _get_pan115_probe_semaphore(self) -> asyncio.Semaphore:
        if self._pan115_probe_semaphore is None:
            limit = _transfer_runtime_settings(self._cached_transfer_config)[
                "probeConcurrency"
            ]
            self._pan115_probe_semaphore = asyncio.Semaphore(limit)
        return self._pan115_probe_semaphore

    async def _singleflight(
        self, key: str, factory: Callable[[], Coroutine[Any, Any, Any]]
    ) -> Any:
        """相同 key 的并发调用只真正执行一次，其余等待同一结果。

        用于 123 目录创建等幂等操作：多任务同时建同名目录只发一次请求。
        等待者被取消不连带取消共享执行（shield）；执行失败所有等待者
        收到同一异常，条目随即清除，后续调用可重试。
        """
        task = self._singleflight_tasks.get(key)
        if task is None or task.done():
            task = asyncio.ensure_future(factory())
            self._singleflight_tasks[key] = task

            def _cleanup(done: asyncio.Task[Any], _key: str = key) -> None:
                if self._singleflight_tasks.get(_key) is done:
                    self._singleflight_tasks.pop(_key, None)

            task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    def _get_offline_slots_condition(self) -> asyncio.Condition:
        if self._offline_slots_condition is None:
            self._offline_slots_condition = asyncio.Condition()
        return self._offline_slots_condition

    @asynccontextmanager
    async def offline_submit_pacing(self):
        """123 离线提交全局节拍：两次提交开始之间至少隔配置的 spacing。

        并发闸只限制同时在飞的请求数，不管间隔；间隔太短会撞 123 的
        "操作频繁，请慢一点"风控。锁只用来预约开始时刻（reserve-only）：
        预约完立刻放锁、在锁外等到时刻再执行请求本身。旧实现锁持有整个
        请求，提交并发被实际串行化、慢请求堵住所有任务的节拍。
        等待中被取消会浪费一个预约时刻（下一个仍按预约间隔），只会更慢、
        不会更密，安全。
        """
        if self._offline_submit_pace_lock is None:
            self._offline_submit_pace_lock = asyncio.Lock()
        spacing_ms = _transfer_runtime_settings(self._cached_transfer_config)[
            "offlineSubmitSpacingMs"
        ]
        async with self._offline_submit_pace_lock:
            now_ms = time.monotonic() * 1000
            start_ms = max(now_ms, self._offline_submit_next_ok_ms)
            self._offline_submit_next_ok_ms = start_ms + spacing_ms
        wait_ms = start_ms - time.monotonic() * 1000
        if wait_ms > 0:
            await asyncio.sleep(wait_ms / 1000)
        yield

    async def try_acquire_offline_slot(self, waiter: Optional[Any] = None) -> bool:
        """尝试占一个「同时在 123 排队的离线任务」全局名额，抢不到立即返回 False。

        上限 = 后台"并发"配置（_max_offline_slots），跨搬运任务共享：123 的
        离线数量限制按账号算，两个任务各提交 5 个就超了用户配置的并发上限。
        绝不阻塞等待：等待循环一旦停在等名额上就没人在轮询落盘，在飞文件
        完成了也检测不到、名额永不释放，两个任务并发互抢会把彼此全部冻死。
        名额被抢走的任务每轮轮询重试 fill，释放或调大"并发"后自然继续补交。

        公平性：传 waiter 令牌时按到达顺序 FIFO 排队，只有队首能拿名额；
        不传 waiter 的旧调用只在无人排队时才能拿，保证不会插队。
        """
        limit = self._max_offline_slots(await self._get_transfer_config())
        async with self._get_offline_slots_condition():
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
                return True
            return False

    async def leave_offline_slot_queue(self, waiter: Optional[Any]) -> None:
        """文件终态/取消/放弃等待名额时离队，让后面的等待者成为队首。"""
        if waiter is None:
            return
        async with self._get_offline_slots_condition():
            try:
                self._offline_slot_waiters.remove(waiter)
            except ValueError:
                pass
            self._get_offline_slots_condition().notify_all()

    async def release_offline_slot(self) -> None:
        async with self._get_offline_slots_condition():
            if self._offline_slots_used > 0:
                self._offline_slots_used -= 1
                self._get_offline_slots_condition().notify_all()

    def set_notifier(self, notifier: Optional[TransferNotifier]) -> None:
        """搬运终态（成功/失败/部分失败）通知。"""
        self._notifier = notifier

    def set_queued_notifier(self, notifier: Optional[TransferQueuedNotifier]) -> None:
        """任务入队通知。"""
        self._queued_notifier = notifier

    def set_cookie_notifier(self, notifier: Optional[TransferCookieNotifier]) -> None:
        """115 Cookie 失效告警。"""
        self._cookie_notifier = notifier

    def set_cleanup_notifier(self, notifier: Optional[TransferCleanupNotifier]) -> None:
        """搬运结束后清理 Telegram 里的排队/进度消息。"""
        self._cleanup_notifier = notifier

    async def init(self) -> None:
        config = self._store.read_config()
        self._remember_config(config.get("transfer"))
        self._store.reset_running_transfer_tasks()
        self.kick()

    async def close(self) -> None:
        if self._pause_wake_task is not None and not self._pause_wake_task.done():
            self._pause_wake_task.cancel()
        self._pause_wake_task = None
        if self._pan123_open_client_lock is None:
            self._pan123_open_client_lock = asyncio.Lock()
        async with self._pan123_open_client_lock:
            client = self._pan123_open_client
            self._pan123_open_client = None
            self._pan123_open_client_key = ""
            # 任一 close 抛错不能挡住其余 client 的关闭
            await _close_quietly(client, "123 OpenAPI client")
        await _close_quietly(self._pan123_share_client, "123 分享 client")
        probe_client = self._probe_http_client
        self._probe_http_client = None
        await _close_quietly(probe_client, "直链预检 client")

    async def requeue_task(self, task_id: str) -> Dict[str, Any]:
        task = self._store.get_transfer_task(task_id)
        if not task:
            raise RuntimeError("任务不存在")
        if task.get("status") == "running":
            raise RuntimeError("任务正在运行中，请稍后再重试")
        if task.get("status") == "success":
            raise RuntimeError("任务已完成，无需重试")

        task["status"] = "queued"
        task["error"] = None
        task["finishedAt"] = None
        task["startedAt"] = None
        files = task.get("files") if isinstance(task.get("files"), list) else []
        new_files = []
        for file in files:
            if not isinstance(file, dict):
                continue
            if _is_done_file(file):
                new_files.append(file)
                continue
            # 保留离线信息（offlineTaskId/sourceUrl/method/offlineSubmitName 等）：
            # 管线据此走断点恢复（认领已落盘/继续等待原离线任务），清掉会重复
            # 提交离线任务；只重置顺延/重提额度，让手动重试有完整等待预算。
            # 123 分享转存同理保留已建目录 id，管线据此只重试未成功文件
            # （旧实现 files 非空就跳过整个 stage，requeue 永远原地失败）。
            new_files.append({
                **file,
                "status": "pending",
                "error": None,
                "startedAt": None,
                "finishedAt": None,
                "offlineWaitExtends": 0,
                "offlineResubmits": 0,
                "retryOnly": False,
            })
        task["files"] = new_files
        task["doneFiles"] = len([f for f in new_files if _is_done_file(f)])
        _add_task_log(task, "info", "已手动重新排队")
        self._store.save_transfer_task(task)
        self.kick()
        return task

    @staticmethod
    def _find_task_file(
        task: Dict[str, Any],
        file_key: Optional[str] = None,
        file_id: Optional[str] = None,
        path: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        files = [f for f in (task.get("files") or []) if isinstance(f, dict)]
        if file_key:
            for file in files:
                if _file_key(file) == file_key:
                    return file
        if file_id:
            matches = [
                f for f in files
                if str(f.get("id") or "") == str(file_id)
                or str(f.get("localFileId") or "") == str(file_id)
            ]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1 and not path:
                return None  # 同 id 多条且没给路径，拒绝猜
            files = matches or files
        if path:
            for file in files:
                if _display_path(file) == path:
                    return file
        return None

    async def retry_transfer_file(
        self,
        task_id: str,
        file_key: Optional[str] = None,
        *,
        file_id: Optional[str] = None,
        path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """只重试任务里的单个失败文件（接口层；UI 接线在 main，不在本文件）。

        任务运行中拒绝：管线持有内存副本，改库会被覆盖。123 分享转存
        通过 retryOnly 标记做到真单文件重试；115 管线没有单文件入口，
        这里重置目标文件并整任务 requeue，其余失败文件可能被管线一并
        重试（已成功文件走断点恢复不会重复搬）。
        """
        task = self._store.get_transfer_task(task_id)
        if not task:
            raise RuntimeError("任务不存在")
        if task.get("status") == "running" or task_id in self._active_task_ids:
            raise RuntimeError("任务正在运行中，请等它结束后再重试单个文件")
        file = self._find_task_file(task, file_key, file_id=file_id, path=path)
        if file is None:
            raise RuntimeError("文件不存在或标识不唯一，请用 file_key 指定")
        if _is_done_file(file):
            raise RuntimeError("该文件已完成，无需重试")
        file["status"] = "pending"
        file["error"] = None
        file["finishedAt"] = None
        file["offlineWaitExtends"] = 0
        file["offlineResubmits"] = 0
        file["retryOnly"] = True
        task["status"] = "queued"
        task["error"] = None
        task["finishedAt"] = None
        task["startedAt"] = None
        task["doneFiles"] = len(
            [f for f in task.get("files") or [] if isinstance(f, dict) and _is_done_file(f)]
        )
        _add_task_log(task, "info", f"已手动重试单个文件：{_display_path(file)}")
        self._refresh_task_progress(task)
        self._store.save_transfer_task(task)
        self.kick()
        return task

    async def skip_transfer_file(
        self,
        task_id: str,
        file_key: Optional[str] = None,
        *,
        file_id: Optional[str] = None,
        path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """把单个文件标记跳过（不搬了）。运行中拒绝，理由同 retry。"""
        task = self._store.get_transfer_task(task_id)
        if not task:
            raise RuntimeError("任务不存在")
        if task.get("status") == "running" or task_id in self._active_task_ids:
            raise RuntimeError("任务正在运行中，请等它结束后再跳过单个文件")
        file = self._find_task_file(task, file_key, file_id=file_id, path=path)
        if file is None:
            raise RuntimeError("文件不存在或标识不唯一，请用 file_key 指定")
        if file.get("status") == "success":
            raise RuntimeError("该文件已搬运成功，不能跳过")
        file["status"] = "skipped"
        file["error"] = None
        file["retryOnly"] = False
        file["finishedAt"] = _utc_now_iso()
        files = [f for f in task.get("files") or [] if isinstance(f, dict)]
        task["doneFiles"] = len([f for f in files if _is_done_file(f)])
        # 全部文件到终态时同步任务终态，别让任务永远挂在 failed/queued
        if files and all(f.get("status") in ("success", "skipped", "failed") for f in files):
            failed = len([f for f in files if f.get("status") == "failed"])
            task["status"] = "partial" if failed else "success"
            task["finishedAt"] = _utc_now_iso()
            task["error"] = None
        _add_task_log(task, "info", f"已手动跳过文件：{_display_path(file)}")
        self._refresh_task_progress(task)
        self._store.save_transfer_task(task)
        if task.get("status") == "queued":
            self.kick()
        return task

    def _remember_deleted_task_id(self, task_id: str) -> None:
        self._deleted_task_ids.pop(task_id, None)
        self._deleted_task_ids[task_id] = None
        while len(self._deleted_task_ids) > 1000:
            self._deleted_task_ids.pop(next(iter(self._deleted_task_ids)), None)

    async def delete_task(self, task_id: str) -> None:
        task = self._store.get_transfer_task(task_id)
        if not task:
            raise RuntimeError("任务不存在")
        self._remember_deleted_task_id(task_id)
        await self._notify_deleted_task(task)
        self._store.delete_transfer_task(task_id)
        logger.info(
            f"搬运任务已删除：{task.get('title') or task.get('shareCode') or task_id}",
            extra={"task_id": task_id, "share_code": task.get("shareCode")},
        )

    async def enqueue_from_text(
        self,
        text: str,
        source: str,
        chat_id: Optional[int] = None,
        user_id: Optional[int] = None,
        message_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        config = self._store.read_config()
        self._remember_config(config.get("transfer"))
        if not config.get("transfer", {}).get("enabled"):
            raise RuntimeError("115 搬运未启用，请先在后台开启")

        links = _unique_115_links(extract_115_links(text))
        if not links:
            return []
        if any(not str(link.get("receive_code") or "").strip() for link in links):
            raise RuntimeError("115 分享缺少提取码；请在同一条消息里带上提取码")
        pause_notice = self._current_pause_notice_for_config(config.get("transfer"))
        if pause_notice:
            raise RuntimeError(pause_notice)

        tasks: List[Dict[str, Any]] = []
        duplicates: List[Dict[str, Any]] = []
        for link in links:
            now = _utc_now_iso()
            task = {
                "id": str(uuid4()),
                "source": source,
                "sourceText": text,
                "chatId": chat_id,
                "userId": user_id,
                "messageId": message_id,
                "shareUrl": link["clean_url"],
                "shareCode": link["share_code"],
                "receiveCode": link.get("receive_code"),
                "status": "queued",
                "totalFiles": 0,
                "doneFiles": 0,
                "files": [],
                "logs": [{"time": now, "level": "info", "message": "任务已入队"}],
                "createdAt": now,
                "updatedAt": now,
            }
            duplicate = await self._save_new_task_if_not_duplicate(task)
            if duplicate:
                duplicates.append(duplicate)
                continue
            tasks.append(task)

        if not tasks and duplicates:
            duplicate = duplicates[0]
            raise RuntimeError(
                f"该 115 分享链接已有未完成任务（{_transfer_status_label(duplicate.get('status'))}），请勿重复提交"
            )

        await self._notify_queued_and_kick(tasks)
        return tasks

    async def enqueue_pan123_share_copy(
        self,
        share_url: str,
        share_password: str,
        share_info: Dict[str, Any],
        source: str,
        chat_id: Optional[int] = None,
        user_id: Optional[int] = None,
        message_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        config = self._store.read_config()
        transfer_config = config.get("transfer", {}) if isinstance(config.get("transfer"), dict) else {}
        target_dir_id = str(transfer_config.get("targetDirId") or "0").strip() or "0"
        now = _utc_now_iso()
        task = {
            "id": str(uuid4()),
            "kind": "pan123_share_copy",
            "source": source,
            "sourceText": share_url,
            "chatId": chat_id,
            "userId": user_id,
            "messageId": message_id,
            "shareUrl": share_url,
            "shareCode": str(share_info.get("shareKey") or ""),
            "receiveCode": str(share_password or ""),
            "title": str(share_info.get("shareName") or "123 分享转存"),
            "shareOwnerUserId": _safe_int(share_info.get("userId"), 0, min_value=0),
            "targetDirId": target_dir_id,
            "status": "queued",
            "totalFiles": 0,
            "doneFiles": 0,
            "files": [],
            "logs": [{"time": now, "level": "info", "message": "123 分享转存任务已入队"}],
            "createdAt": now,
            "updatedAt": now,
        }
        duplicate = await self._save_new_task_if_not_duplicate(task)
        if duplicate:
            raise RuntimeError(
                f"该 123 分享已有未完成转存任务（{_transfer_status_label(duplicate.get('status'))}），请勿重复提交"
            )
        await self._notify_queued_and_kick([task])
        return task

    async def enqueue_local_path(
        self,
        path_115: str,
        source: str,
        chat_id: Optional[int] = None,
        user_id: Optional[int] = None,
        message_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        config = self._store.read_config()
        transfer_config = config.get("transfer", {}) if isinstance(config.get("transfer"), dict) else {}
        self._remember_config(transfer_config)
        if not transfer_config.get("enabled"):
            raise RuntimeError("115 搬运未启用，请先在后台开启")

        if not str(path_115 or "").strip():
            raise RuntimeError("请输入 115 本地盘目录路径或 CID")
        normalized_path = _normalize_local_115_ref(path_115)
        pause_notice = self._current_pause_notice_for_config(transfer_config)
        if pause_notice:
            raise RuntimeError(pause_notice)

        now = _utc_now_iso()
        task = {
            "id": str(uuid4()),
            "source": source,
            "sourceText": normalized_path,
            "chatId": chat_id,
            "userId": user_id,
            "messageId": message_id,
            "shareUrl": _local_115_task_url(normalized_path),
            "shareCode": _local_115_task_code(normalized_path),
            "receiveCode": "",
            "title": _local_115_task_title(normalized_path),
            "status": "queued",
            "totalFiles": 0,
            "doneFiles": 0,
            "files": [],
            "logs": [{"time": now, "level": "info", "message": "115 本地盘任务已入队"}],
            "createdAt": now,
            "updatedAt": now,
        }
        duplicate = await self._save_new_task_if_not_duplicate(task)
        if duplicate:
            raise RuntimeError(
                f"该 115 本地盘目录已有未完成任务（{_transfer_status_label(duplicate.get('status'))}），请勿重复提交"
            )
        await self._notify_queued_and_kick([task])
        return task

    async def enqueue_pan123to115(
        self,
        source_dir_id: str,
        source: str,
        chat_id: Optional[int] = None,
        user_id: Optional[int] = None,
        message_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """创建 123 → 115 搬运任务。

        123 侧使用已授权账号的 OpenAPI 接口（设置页授权登录后自动刷新 token）；
        115 侧固定用"115 助手"的账号 Cookie。
        不受晚高峰暂停窗口限制（该窗口只针对 123 离线通道）。
        """
        config = self._store.read_config()
        transfer_config = config.get("transfer", {}) if isinstance(config.get("transfer"), dict) else {}
        self._remember_config(transfer_config)
        if not transfer_config.get("enabled"):
            raise RuntimeError("115 搬运未启用，请先在后台开启")

        normalized_dir = str(source_dir_id or "").strip() or "0"
        if not re.fullmatch(r"\d+", normalized_dir):
            raise RuntimeError("123 源目录 ID 必须是数字（根目录填 0）")
        session = self._store.read_session()
        if not session or not session.get("refreshToken"):
            raise RuntimeError("123 云盘尚未授权登录，请先到设置页完成 123 账号授权")
        submission = self._store.read_submission_config()
        helper = submission.get("pan115Helper") if isinstance(submission.get("pan115Helper"), dict) else {}
        try:
            select_115_account(helper)
        except Exception as error:
            raise RuntimeError(
                "123→115 搬运需要 115 助手账号作为目标账号，请先在后台“115 助手”配置 Cookie"
            ) from error

        now = _utc_now_iso()
        task = {
            "id": str(uuid4()),
            "kind": "pan123to115",
            "source": source,
            "sourceText": normalized_dir,
            "chatId": chat_id,
            "userId": user_id,
            "messageId": message_id,
            "shareUrl": f"123://dir?id={normalized_dir}",
            "shareCode": f"123dir:{normalized_dir}",
            "receiveCode": "",
            "title": f"123 目录 {normalized_dir}",
            "sourceDirId": normalized_dir,
            "targetDirId": str(transfer_config.get("pan115TargetCid") or "0").strip() or "0",
            "status": "queued",
            "totalFiles": 0,
            "doneFiles": 0,
            "files": [],
            "logs": [{"time": now, "level": "info", "message": "123→115 搬运任务已入队"}],
            "createdAt": now,
            "updatedAt": now,
        }
        duplicate = await self._save_new_task_if_not_duplicate(task)
        if duplicate:
            raise RuntimeError(
                f"该 123 目录已有未完成搬运任务（{_transfer_status_label(duplicate.get('status'))}），请勿重复提交"
            )
        await self._notify_queued_and_kick([task])
        return task

    async def enqueue_pan123_share_to_115(
        self,
        share_url: str,
        share_password: str,
        source: str,
        chat_id: Optional[int] = None,
        user_id: Optional[int] = None,
        message_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """创建 123 分享链接 → 115 搬运任务。

        执行时把分享内容用 OpenAPI 秒传（MD5）中转到本机网盘的临时目录，
        再走 123→115 的 OpenAPI 秒传管线；115 侧固定用"115 助手"账号 Cookie。
        """
        config = self._store.read_config()
        transfer_config = config.get("transfer", {}) if isinstance(config.get("transfer"), dict) else {}
        self._remember_config(transfer_config)
        if not transfer_config.get("enabled"):
            raise RuntimeError("115 搬运未启用，请先在后台开启")

        session = self._store.read_session()
        if not session or not session.get("refreshToken"):
            raise RuntimeError("123 云盘尚未授权登录，请先到设置页完成 123 账号授权")

        parsed = parse_pan123_share_url(share_url)
        clean_url = f"{parsed['origin']}/s/{parsed['shareKey']}"
        password = str(share_password or parsed.get("password") or "").strip()
        if password:
            from urllib.parse import quote

            clean_url += f"?password={quote(password)}"
        submission = self._store.read_submission_config()
        helper = submission.get("pan115Helper") if isinstance(submission.get("pan115Helper"), dict) else {}
        try:
            select_115_account(helper)
        except Exception as error:
            raise RuntimeError(
                "123→115 搬运需要 115 助手账号作为目标账号，请先在后台“115 助手”配置 Cookie"
            ) from error

        title = parsed["shareKey"]
        try:
            share_info = await self._singleflight(
                f"pan123-share-info:{parsed['shareKey']}",
                lambda: self._pan123_share_client.get_share_info(share_url),
            )
            if isinstance(share_info, dict) and share_info.get("shareName"):
                title = str(share_info["shareName"])
        except Exception:
            pass

        now = _utc_now_iso()
        task = {
            "id": str(uuid4()),
            "kind": "pan123to115",
            "source": source,
            "sourceText": share_url,
            "chatId": chat_id,
            "userId": user_id,
            "messageId": message_id,
            "shareUrl": clean_url,
            "shareCode": parsed["shareKey"],
            "receiveCode": password,
            "title": f"123 分享 {title}",
            "targetDirId": str(transfer_config.get("pan115TargetCid") or "0").strip() or "0",
            "status": "queued",
            "totalFiles": 0,
            "doneFiles": 0,
            "files": [],
            "logs": [{"time": now, "level": "info", "message": "123 分享→115 搬运任务已入队"}],
            "createdAt": now,
            "updatedAt": now,
        }
        duplicate = await self._save_new_task_if_not_duplicate(task)
        if duplicate:
            raise RuntimeError(
                f"该 123 分享已有未完成搬运任务（{_transfer_status_label(duplicate.get('status'))}），请勿重复提交"
            )
        await self._notify_queued_and_kick([task])
        return task

    async def _save_new_task_if_not_duplicate(
        self, task: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """查重+落库原子化：并发入队同一链接时只有一个能建任务。

        旧实现查重与 save 之间有 await 间隙，两个并发请求能同时通过查重。
        返回已存在的活跃任务（重复），或 None（已保存新任务）。
        """
        if self._enqueue_lock is None:
            self._enqueue_lock = asyncio.Lock()
        async with self._enqueue_lock:
            duplicate = await self._find_active_duplicate(task)
            if duplicate:
                return duplicate
            self._refresh_task_progress(task)
            self._store.save_transfer_task(task)
            return None

    async def _notify_queued_and_kick(self, tasks: List[Dict[str, Any]]) -> None:
        """入队通知无论成功失败都必须调度：通知抛错曾让已落库任务无人跑。"""
        try:
            await self._notify_queued_tasks(tasks)
        finally:
            self.kick()

    async def _find_active_duplicate(self, task: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """查找相同 shareCode 的活跃（未完成的）任务，防止重复提交。"""
        existing_tasks = self._store.list_transfer_tasks(100)
        for existing in existing_tasks:
            if (
                str(existing.get("kind") or "pan115_share") == str(task.get("kind") or "pan115_share")
                and
                str(existing.get("shareCode") or "").lower()
                == str(task.get("shareCode") or "").lower()
                and not _is_final_transfer_status(existing.get("status"))
            ):
                return existing
        return None

    def kick(self) -> None:
        if self._running:
            # 调度循环可能已经查过队列正要退出；记一笔，退出后补跑一轮，
            # 否则这次入队/完成事件会被吞掉，任务停摆到下一次 kick
            self._kick_pending = True
            return
        self._running = True
        asyncio.create_task(self._process_loop_wrapper())

    async def _process_loop_wrapper(self) -> None:
        try:
            await self._process_loop()
        except Exception:
            # 调度循环异常不能静默吞掉（否则任务停摆无从排查）
            logger.exception("115 搬运调度循环异常")
        finally:
            self._running = False
            if self._kick_pending:
                self._kick_pending = False
                self.kick()

    def _schedule_pause_wake(self, config: Optional[Dict[str, Any]]) -> None:
        """暂停窗口内有排队任务时，预约窗口结束时刻自动 kick。

        旧实现窗口内直接 return，窗口结束后没有任何人再 kick，排队任务
        一直躺到下一次入队/手动操作才被调度。
        """
        settings = _transfer_runtime_settings(config)
        if not settings.get("pauseEnabled"):
            return
        now = datetime.now(timezone.utc)
        if not _is_within_transfer_pause(now, settings):
            return
        # 暂停按整点判定：逐小时找第一个不在窗口内的整点边界
        delay_seconds: Optional[float] = None
        for hours_ahead in range(1, 26):
            boundary = (now + timedelta(hours=hours_ahead)).replace(
                minute=0, second=0, microsecond=0
            )
            if boundary <= now:
                continue
            if not _is_within_transfer_pause(boundary, settings):
                delay_seconds = (boundary - now).total_seconds() + 2
                break
        if delay_seconds is None:
            return
        wake_at_ms = time.monotonic() * 1000 + delay_seconds * 1000
        existing = self._pause_wake_task
        if existing is not None and not existing.done():
            if self._pause_wake_at_ms <= wake_at_ms + 1000:
                return  # 已有不晚于本次的唤醒在排队
            existing.cancel()  # 配置改了、窗口提前结束：换更早的唤醒
        self._pause_wake_at_ms = wake_at_ms

        async def _wake() -> None:
            try:
                await asyncio.sleep(delay_seconds)
            except asyncio.CancelledError:
                return
            self._pause_wake_task = None
            self._pause_wake_at_ms = 0.0
            logger.info("115 搬运暂停窗口结束，恢复调度排队任务")
            self.kick()

        self._pause_wake_task = asyncio.create_task(_wake())

    def current_pause_notice(self) -> Optional[str]:
        return self._current_pause_notice_for_config(self._cached_transfer_config)

    def _current_pause_notice_for_config(self, config: Optional[Dict[str, Any]]) -> Optional[str]:
        settings = _transfer_runtime_settings(config)
        if not settings.get("pauseEnabled") or not _is_within_transfer_pause(datetime.now(timezone.utc), settings):
            return None
        return (
            f"当前 {_format_transfer_pause_window(settings)} 是 123 离线任务不稳定时段，"
            f"已暂停 115 搬运，请 {_format_hour(settings.get('pauseEndHour'))} 后再提交或继续处理。"
        )

    def _remember_config(self, config: Optional[Dict[str, Any]]) -> None:
        self._cached_transfer_config = config if isinstance(config, dict) else {}

    def _local_source_pan115_account(self) -> Dict[str, str]:
        submission = self._store.read_submission_config()
        helper = submission.get("pan115Helper") if isinstance(submission.get("pan115Helper"), dict) else {}
        try:
            account = select_115_account(helper)
        except Exception as error:
            raise RuntimeError("115 本地盘搬运需要使用 115 助手 Cookie，请先在后台“115 助手”配置 Cookie") from error
        return {
            "name": f"115 助手：{account.get('name') or '默认账号'}",
            "cookie": str(account.get("cookie") or ""),
        }

    def _local_source_account_or_none(self) -> Optional[Dict[str, str]]:
        try:
            return self._local_source_pan115_account()
        except Exception:
            return None

    def _fallback_account(self) -> Dict[str, str]:
        return {
            "name": "默认 Cookie",
            "cookie": str((self._cached_transfer_config or {}).get("pan115Cookie") or ""),
        }

    # -----------------------------------------------------------------------
    # 115 账号池健康（失效跳过 + 全局冷却）
    # -----------------------------------------------------------------------
    @staticmethod
    def _account_fingerprint(cookie: str) -> str:
        return hashlib.sha1(str(cookie or "").strip().encode("utf-8")).hexdigest()[:16]

    def _prune_account_state(self) -> None:
        """清掉过期的冷却/降权条目并给统计表封顶，避免健康 dict 只增不减
        （cookie 轮换后旧指纹永远留在内存里）。"""
        now_ms = time.monotonic() * 1000
        for fingerprint, health in list(self._account_health.items()):
            if _safe_float(health.get("coolUntilMs"), 0) <= now_ms:
                self._account_health.pop(fingerprint, None)
        for fingerprint, until in list(self._account_transient_until.items()):
            if _safe_float(until, 0) <= now_ms:
                self._account_transient_until.pop(fingerprint, None)
        # 统计表上限 128：按最近见到时间淘汰最旧的（当前账号池远小于此）
        if len(self._account_stats) > 128:
            ordered = sorted(
                self._account_stats.items(),
                key=lambda item: _safe_float(item[1].get("lastSeenMs"), 0),
            )
            for fingerprint, _stats in ordered[: len(self._account_stats) - 128]:
                self._account_stats.pop(fingerprint, None)

    def _record_account_result(
        self,
        account: Dict[str, str],
        *,
        ok: bool,
        classification: str = "",
        endpoint: str = "",
    ) -> None:
        """账号健康评分（-5..5）+ 成功端点记忆（最小版）。

        成功 +1、transient -1、expired -3；候选排序在冷却/降权之后按
        分数高低排。endpoint 记操作类型（inspect/download/delete 等）
        的成功/失败次数与最近成功时间，供排查与后续端点优选。
        """
        if not account or not account.get("cookie"):
            return
        fingerprint = self._account_fingerprint(account.get("cookie", ""))
        now_ms = time.monotonic() * 1000
        stats = self._account_stats.setdefault(fingerprint, {
            "name": account.get("name") or "未命名账号",
            "score": 0.0,
            "success": 0,
            "failure": 0,
            "lastOkMs": 0.0,
            "lastFailMs": 0.0,
            "lastSeenMs": now_ms,
            "endpoints": {},
        })
        stats["name"] = account.get("name") or stats.get("name") or "未命名账号"
        stats["lastSeenMs"] = now_ms
        if ok:
            stats["success"] = _safe_int(stats.get("success"), 0) + 1
            stats["lastOkMs"] = now_ms
            stats["score"] = min(5.0, _safe_float(stats.get("score"), 0) + 1.0)
        else:
            stats["failure"] = _safe_int(stats.get("failure"), 0) + 1
            stats["lastFailMs"] = now_ms
            penalty = 3.0 if classification == "expired" else 1.0
            stats["score"] = max(-5.0, _safe_float(stats.get("score"), 0) - penalty)
        if endpoint:
            endpoints = stats.setdefault("endpoints", {})
            entry = endpoints.setdefault(endpoint, {"ok": 0, "fail": 0, "lastOkMs": 0.0})
            if ok:
                entry["ok"] = _safe_int(entry.get("ok"), 0) + 1
                entry["lastOkMs"] = now_ms
            else:
                entry["fail"] = _safe_int(entry.get("fail"), 0) + 1
        self._prune_account_state()

    def _account_score(self, account: Dict[str, str]) -> float:
        stats = self._account_stats.get(
            self._account_fingerprint(account.get("cookie", "")), {}
        )
        return _safe_float(stats.get("score"), 0)

    def account_health_snapshot(self) -> List[Dict[str, Any]]:
        """账号健康评分快照（新接口，供后台展示接线；不含 cookie）。"""
        self._prune_account_state()
        now_ms = time.monotonic() * 1000
        items = []
        for fingerprint, stats in self._account_stats.items():
            health = self._account_health.get(fingerprint, {})
            items.append({
                "name": stats.get("name") or "未命名账号",
                "score": _safe_float(stats.get("score"), 0),
                "success": _safe_int(stats.get("success"), 0),
                "failure": _safe_int(stats.get("failure"), 0),
                "cooling": _safe_float(health.get("coolUntilMs"), 0) > now_ms,
                "endpoints": {
                    name: dict(entry)
                    for name, entry in (stats.get("endpoints") or {}).items()
                },
            })
        items.sort(key=lambda item: (-item["score"], item["name"]))
        return items

    def _is_account_cooling(self, account: Dict[str, str]) -> bool:
        health = self._account_health.get(self._account_fingerprint(account.get("cookie", "")))
        if not health:
            return False
        return time.monotonic() * 1000 < _safe_float(health.get("coolUntilMs"), 0)

    def _filter_live_accounts(self, accounts: List[Dict[str, str]], task: Optional[Dict[str, Any]] = None) -> List[Dict[str, str]]:
        self._prune_account_state()
        live = [account for account in accounts if not self._is_account_cooling(account)]
        cooling = [account for account in accounts if self._is_account_cooling(account)]
        if cooling and task is not None:
            _add_unique_task_log(
                task, "info",
                "跳过冷却中的 115 账号：" + "、".join(account.get("name") or "?" for account in cooling)
            )
        if not live and cooling:
            # 全部冷却时回退使用全部账号，总比不跑强；冷却剩余最短的排前面
            if task is not None:
                _add_unique_task_log(task, "warn", "所有 115 账号均在冷却中，仍尝试使用现有账号")
            return sorted(
                accounts,
                key=lambda a: _safe_float(
                    self._account_health.get(
                        self._account_fingerprint(a.get("cookie", "")), {}
                    ).get("coolUntilMs"),
                    0,
                ),
            )
        return live if live else list(accounts)

    async def _mark_account_cooling(self, task: Optional[Dict[str, Any]], account: Dict[str, str], reason: str) -> bool:
        """标记账号进入冷却；返回是否为本次周期首次标记（用于通知去重）。"""
        fingerprint = self._account_fingerprint(account.get("cookie", ""))
        now_ms = time.monotonic() * 1000
        health = self._account_health.get(fingerprint)
        if health and now_ms < _safe_float(health.get("coolUntilMs"), 0):
            return False
        self._account_health[fingerprint] = {
            "name": account.get("name") or "未命名账号",
            "coolUntilMs": now_ms + PAN115_ACCOUNT_COOLDOWN_MS,
        }
        if task is not None:
            minutes = round(PAN115_ACCOUNT_COOLDOWN_MS / 60000)
            _add_unique_task_log(
                task, "warn",
                f"115 账号失效，冷却 {minutes} 分钟：{account.get('name') or '?'}（{reason}）"
            )
        if self._cookie_notifier:
            try:
                await self._cookie_notifier({
                    "account": account.get("name") or "未命名账号",
                    "reason": reason,
                    "cooldownMinutes": round(PAN115_ACCOUNT_COOLDOWN_MS / 60000),
                })
            except Exception as error:
                logger.warning("115 Cookie 失效通知失败", extra={"error": str(error)})
        return True

    def account_cooldown_snapshot(self) -> List[Dict[str, Any]]:
        """冷却中的账号列表（含剩余分钟数）；顺带清掉已过期的条目。"""
        self._prune_account_state()
        now_ms = time.monotonic() * 1000
        items: List[Dict[str, Any]] = []
        for fingerprint, health in list(self._account_health.items()):
            remaining_ms = _safe_float(health.get("coolUntilMs"), 0) - now_ms
            if remaining_ms <= 0:
                self._account_health.pop(fingerprint, None)
                continue
            items.append({
                "name": health.get("name") or "未命名账号",
                "remainingMinutes": max(1, round(remaining_ms / 60000)),
                "score": _safe_float(
                    self._account_stats.get(fingerprint, {}).get("score"), 0
                ),
            })
        items.sort(key=lambda item: item["name"])
        return items

    def clear_account_cooldowns(self) -> List[str]:
        """手动解除所有账号的冷却停用（含 transient 降权），返回被解除的账号名。"""
        self._prune_account_state()
        if (
            not self._account_health
            and not self._account_transient_until
            and not any(
                _safe_float(b.get("riskUntilMs"), 0) > time.monotonic() * 1000
                for b in self._pan115_account_buckets.values()
            )
        ):
            return []
        names = {
            health.get("name") or "未命名账号"
            for health in self._account_health.values()
        }
        for fingerprint in self._account_transient_until:
            stats = self._account_stats.get(fingerprint, {})
            if stats.get("name"):
                names.add(str(stats["name"]))
        self._account_health.clear()
        self._account_transient_until.clear()
        for bucket in self._pan115_account_buckets.values():
            bucket["riskUntilMs"] = 0.0
            bucket["riskStreak"] = 0
        return sorted(names)

    def _is_account_transient_demoted(self, account: Dict[str, str]) -> bool:
        until = self._account_transient_until.get(self._account_fingerprint(account.get("cookie", "")), 0)
        return time.monotonic() * 1000 < _safe_float(until, 0)

    def _mark_account_transient(self, account: Dict[str, str]) -> None:
        # transient 失败后 5 分钟内降权：候选排序时排到健康账号后面
        self._account_transient_until[self._account_fingerprint(account.get("cookie", ""))] = (
            time.monotonic() * 1000 + 5 * 60_000
        )

    def _mark_account_healthy(self, account: Dict[str, str]) -> None:
        fingerprint = self._account_fingerprint(account.get("cookie", ""))
        self._account_transient_until.pop(fingerprint, None)
        self._account_health.pop(fingerprint, None)

    def _download_url_candidates(self, primary: Optional[Dict[str, str]], allow_rotation: bool) -> List[Dict[str, str]]:
        """取直链候选账号：健康账号优先，冷却/近期 transient 的账号降权靠后。

        本地盘文件只存在于指定账号（allow_rotation=False）时不换号，照常返回
        主账号；分享任务主账号在冷却时不再优先，先用池内健康账号。
        """
        candidates: List[Dict[str, str]] = []
        if primary and primary.get("cookie"):
            candidates.append(primary)
        if not allow_rotation:
            return candidates or ([primary] if primary else [])
        try:
            pool = self._filter_live_accounts(_transfer_cookie_pool(self._cached_transfer_config or {}))
        except Exception:
            pool = []
        for account in pool:
            if account.get("cookie") and all(account["cookie"] != c.get("cookie") for c in candidates):
                candidates.append(account)
        # 稳定排序：同等健康度保持原顺序（主账号仍优先），冷却最末、
        # transient 次之，其后按健康评分高低
        candidates.sort(
            key=lambda a: (
                self._is_account_cooling(a),
                self._is_account_transient_demoted(a),
                -self._account_score(a),
            )
        )
        return candidates or ([primary] if primary else [])

    async def create_status_pan123_client(self) -> Pan123OpenAPIClient:
        return await self._create_pan123_client()

    # -----------------------------------------------------------------------
    # Internal process loop
    # -----------------------------------------------------------------------
    async def _process_loop(self) -> None:
        transfer_config = await self._get_transfer_config()
        # 并发参数解耦：同时运行的任务数（maxActiveTasks）与 123 离线名额
        # （offlineSlots）分开配，默认都回退到旧 concurrency，行为不变
        max_active_tasks = self._max_active_tasks(transfer_config)
        attempted_ids: Set[str] = set()
        while len(self._active_task_ids) < max_active_tasks:
            paused = bool(self._current_pause_notice_for_config(transfer_config))
            pan123_copy_busy = bool(self._active_pan123_share_copy_task_id)
            if paused:
                # 暂停窗口针对的是 123 离线通道；123 分享转存/123→115
                # 不用 123 离线，继续调度（转存忙时也不能挡住 123→115）
                task = None
                if not pan123_copy_busy:
                    task = self._store.next_queued_transfer_task("pan123_share_copy")
                if not task:
                    task = self._store.next_queued_transfer_task("pan123to115")
            else:
                task = self._store.next_queued_transfer_task(
                    exclude_kind="pan123_share_copy" if pan123_copy_busy else ""
                )
            if not task:
                if paused and self._store.next_queued_transfer_task():
                    # 窗口内有被暂停的排队任务：预约窗口结束自动唤醒，
                    # 否则它们要等下一次入队/手动操作才会被调度
                    self._schedule_pause_wake(transfer_config)
                return
            if task["id"] in self._active_task_ids or task["id"] in attempted_ids:
                # 已在跑/刚保存失败又被选回来：停下防死循环，下次 kick 再试
                return
            attempted_ids.add(task["id"])
            self._active_task_ids.add(task["id"])
            if str(task.get("kind") or "") == "pan123_share_copy":
                self._active_pan123_share_copy_task_id = task["id"]
            task["status"] = "running"
            task["error"] = None
            task["startedAt"] = task.get("startedAt") or _utc_now_iso()
            if not await self._save_transfer_task(task):
                self._active_task_ids.discard(task["id"])
                if self._active_pan123_share_copy_task_id == task["id"]:
                    self._active_pan123_share_copy_task_id = None
                continue
            asyncio.create_task(self._run_task_safely_wrapper(task))

    async def _run_task_safely_wrapper(self, task: Dict[str, Any]) -> None:
        try:
            await self._run_task(task)
        except Exception as error:
            task["status"] = "failed"
            task["error"] = str(error)
            task["finishedAt"] = _utc_now_iso()
            _add_task_log(task, "error", f"任务失败：{error}")
            try:
                if not await self._save_transfer_task(task):
                    return
                await self._notify_task(task)
                await self._discard_finished_task_record(task)
            except Exception:
                logger.exception(
                    "115 搬运任务失败后的收尾异常", extra={"task_id": task["id"]}
                )
            logger.error("115 搬运任务失败", extra={"task_id": task["id"], "error": task["error"]})
        finally:
            self._active_task_ids.discard(task["id"])
            self._pipelines.pop(task["id"], None)
            if self._active_pan123_share_copy_task_id == task["id"]:
                self._active_pan123_share_copy_task_id = None
            self.kick()

    async def _run_task(self, task: Dict[str, Any]) -> None:
        config = self._store.read_config()
        transfer_config = config.get("transfer") if isinstance(config.get("transfer"), dict) else {}
        self._remember_config(transfer_config)
        task["status"] = "running"
        task["startedAt"] = task.get("startedAt") or _utc_now_iso()
        if str(task.get("kind") or "") == "pan123_share_copy":
            await self._run_pan123_share_copy(task, transfer_config)
            return

        if str(task.get("kind") or "") == "pan123to115":
            pipeline = TransferPipeline123to115(self, task, transfer_config)
        else:
            pipeline = TransferPipeline(self, task, transfer_config)
        self._pipelines[task["id"]] = pipeline
        try:
            await pipeline.run()
        except TaskCancelled:
            # 任务已被用户删除，静默退出
            return

        failed = len([
            f for f in (task.get("files") or [])
            if isinstance(f, dict) and f.get("status") == "failed"
        ])
        total = _safe_int(task.get("totalFiles"), 0, min_value=0)
        logger.log(
            logging.WARNING if failed else logging.INFO,
            f"{task.get('title') or task.get('shareCode') or '115 任务'} 搬运结束："
            f"{'部分失败' if 0 < failed < total else '失败' if failed else '全部成功'}"
            f"（共 {total} 个文件，失败 {failed} 个）",
            extra={"task_id": task["id"], "status": task.get("status"), "total": total, "failed": failed},
        )
        if not await self._save_transfer_task(task):
            return
        await self._notify_task(task)
        await self._discard_finished_task_record(task)

    async def _run_pan123_share_copy(self, task: Dict[str, Any], transfer_config: Dict[str, Any]) -> None:
        """123 分享转存到自己网盘（OpenAPI 秒传通道）。

        OpenAPI 没有"转存他人分享"接口，这里用分享目录自带的文件 MD5（Etag）
        走 /upload/v2/file/create 秒传：内容本就在 123 服务器上，正常全部命中，
        服务端秒建文件、不占带宽。目录结构按分享原样重建。

        重跑/requeue 时重新列分享并与已有 files 按路径+名字对账：已成功
        的跳过（目录复用已建 id）、失败/未完成的真正重试。旧实现 files
        非空就跳过整个 stage，requeue 后只是重新数一遍失败数。
        """
        client = await self._create_pan123_client()
        _add_task_log(task, "info", f"开始转存 123 分享：{task.get('title') or task.get('shareUrl')}（OpenAPI 秒传通道）")
        if not await self._save_transfer_task(task):
            return

        share_url = str(task.get("shareUrl") or "")
        share_password = str(task.get("receiveCode") or "")
        target_dir_id = str(task.get("targetDirId") or "0").strip() or "0"
        if not isinstance(task.get("files"), list):
            task["files"] = []
        root_items = await self._pan123_share_client.list_share_root_items(share_url, share_password)
        if not root_items and not task["files"]:
            raise RuntimeError("123 分享根目录中没有可转存的文件")
        # 已有条目索引：(路径元组, 名字) -> 条目队列（同名文件可多条）
        existing_index: Dict[Tuple[Tuple[str, ...], str], List[Dict[str, Any]]] = {}
        for entry in task["files"]:
            if isinstance(entry, dict):
                key = (tuple(str(p) for p in (entry.get("path") or [])), str(entry.get("name") or ""))
                existing_index.setdefault(key, []).append(entry)
        await self._stage_share_items(
            task, client, share_url, share_password, root_items or [],
            target_dir_id, [], existing_index=existing_index,
        )

        files = [f for f in task.get("files", []) if isinstance(f, dict)]
        success = len([f for f in files if f.get("status") == "success"])
        failed = len([f for f in files if f.get("status") == "failed"])
        total = len(files)
        task["totalFiles"] = total
        task["doneFiles"] = len([f for f in files if _is_done_file(f)])
        task["status"] = "failed" if failed and failed == total else ("partial" if failed else "success")
        task["finishedAt"] = _utc_now_iso()
        if failed:
            failed_names = [f.get("name") or "?" for f in files if f.get("status") == "failed"]
            preview = "、".join(str(name) for name in failed_names[:5]) + ("…" if len(failed_names) > 5 else "")
            _add_task_log(
                task, "warn",
                f"转存结束：成功 {success}，失败 {failed}。无法秒传的文件：{preview}"
                f"（123 服务器上没有相同 MD5 内容，OpenAPI 秒传无法建立）",
            )
        else:
            _add_task_log(task, "info", f"转存全部完成：成功 {success} 个")
        if not await self._save_transfer_task(task):
            return
        await self._notify_task(task)

    async def _stage_share_items(
        self,
        task: Dict[str, Any],
        client: Pan123OpenAPIClient,
        share_url: str,
        share_password: str,
        items: List[Dict[str, Any]],
        target_dir_id: str,
        path: List[str],
        existing_index: Optional[Dict[Tuple[Tuple[str, ...], str], List[Dict[str, Any]]]] = None,
    ) -> None:
        """递归把分享内容按原目录结构秒传到目标目录（文件夹重建，文件 md5 秒传）。

        existing_index 非空时与已有条目对账：成功条目跳过、失败条目原地
        重试；带 retryOnly 标记时只重试被标记的文件，其余失败保持原状。
        """
        stage_interval_ms = _transfer_runtime_settings(self._cached_transfer_config)[
            "shareStageIntervalMs"
        ]
        # retryOnly 集合在进入时算一次：单文件重试不顺带重试其他失败文件
        retry_only_keys = {
            (tuple(str(p) for p in (f.get("path") or [])), str(f.get("name") or ""))
            for f in (task.get("files") or [])
            if isinstance(f, dict) and f.get("retryOnly")
        }
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("FileName") or item.get("filename") or item.get("name") or "").strip()
            if not name:
                continue
            key = (tuple(path), name)
            entry: Optional[Dict[str, Any]] = None
            if existing_index is not None:
                queue = existing_index.get(key) or []
                if queue:
                    entry = queue.pop(0)
            if entry is None:
                if len(task.get("files") or []) >= MAX_SHARE_COPY_FILES:
                    _add_unique_task_log(
                        task, "warn",
                        f"123 分享文件数超过上限 {MAX_SHARE_COPY_FILES}，剩余文件未转存",
                    )
                    return
                entry = {
                    "id": "",
                    "name": name,
                    "size": _safe_int(
                        item.get("Size") or item.get("BaseSize") or item.get("size"),
                        0, min_value=0,
                    ),
                    "path": list(path),
                    "status": "pending",
                }
                task.setdefault("files", []).append(entry)
            else:
                entry["size"] = _safe_int(
                    item.get("Size") or item.get("BaseSize") or item.get("size") or entry.get("size"),
                    0, min_value=0,
                )
                entry["path"] = list(path)
            task["totalFiles"] = len(task.get("files") or [])
            is_dir = _safe_int(item.get("Type") or item.get("type"), 0) == 1
            if is_dir:
                # 已建目录 id 可复用（哪怕上次因列子目录失败标了 failed）；
                # 创建本身失败时 id 为空，会走下面的创建
                dir_id = (
                    str(entry.get("id") or "")
                    if entry.get("method") == "123_folder" and entry.get("id")
                    else ""
                )
                if not dir_id:
                    try:
                        # 目录 singleflight：并发建同父同名目录只发一次请求
                        dir_id = str(await self._singleflight(
                            f"pan123-create-folder:{target_dir_id}:{name}",
                            lambda: client.create_folder(target_dir_id, name),
                        ))
                    except Exception as error:
                        entry["status"] = "failed"
                        entry["method"] = "123_api_reuse"
                        entry["error"] = f"创建目录失败：{error}"
                        entry["finishedAt"] = _utc_now_iso()
                        _add_task_log(task, "warn", f"创建目录失败：{'/'.join([*path, name])}（{format_error(error)}）")
                        continue
                    entry["id"] = dir_id
                    entry["status"] = "success"
                    entry["method"] = "123_folder"
                    entry["error"] = None
                    entry["finishedAt"] = _utc_now_iso()
                try:
                    child_items = await self._pan123_share_client.list_share_items(
                        share_url, share_password,
                        str(item.get("FileId") or item.get("fileId") or ""),
                    )
                except Exception as error:
                    # 单个子目录列取失败只标记该目录，兄弟目录继续；
                    # 重试时复用已建目录 id 重新列取
                    entry["status"] = "failed"
                    entry["error"] = f"列取分享子目录失败：{error}"
                    entry["finishedAt"] = _utc_now_iso()
                    _add_task_log(task, "warn", f"列取分享子目录失败：{'/'.join([*path, name])}（{format_error(error)}）")
                    continue
                await self._stage_share_items(
                    task, client, share_url, share_password, child_items or [],
                    dir_id, [*path, name], existing_index=existing_index,
                )
                continue
            if entry.get("status") in ("success", "skipped"):
                continue
            if retry_only_keys and key not in retry_only_keys and entry.get("status") == "failed":
                continue  # 单文件重试模式：其他失败文件保持原状
            entry["retryOnly"] = False
            etag = str(item.get("Etag") or item.get("etag") or "").strip()
            try:
                reused_id = await client.md5_reuse(
                    target_dir_id, name, etag, _safe_int(entry.get("size"), 0, min_value=0)
                )
            except Exception as error:
                entry["status"] = "failed"
                entry["method"] = "123_api_reuse"
                entry["error"] = str(error)
                entry["finishedAt"] = _utc_now_iso()
                self._add_aggregated_task_log(
                    task, "warn", "share-md5-fail",
                    f"秒传失败：{'/'.join([*path, name])}（{format_error(error)}）",
                )
            else:
                if reused_id:
                    entry["id"] = str(reused_id)
                    entry["status"] = "success"
                    entry["method"] = "123_api_reuse"
                    entry["error"] = None
                    entry["finishedAt"] = _utc_now_iso()
                else:
                    entry["status"] = "failed"
                    entry["method"] = "123_api_reuse"
                    entry["error"] = "123 服务器上没有相同内容（MD5），无法秒传"
                    entry["finishedAt"] = _utc_now_iso()
                    self._add_aggregated_task_log(
                        task, "warn", "share-md5-miss",
                        f"秒传失败：{'/'.join([*path, name])}（MD5 未命中）",
                    )
            task["doneFiles"] = len(
                [f for f in task["files"] if isinstance(f, dict) and _is_done_file(f)]
            )
            # 高频保存走节流（下限 1 秒）；任务终态在 _run 里 force 落库
            if not await self._save_transfer_task(task, force=False):
                raise TaskCancelled()
            if stage_interval_ms > 0:
                await _delay(stage_interval_ms)

    async def _inspect_pan115_share(
        self,
        task: Dict[str, Any],
        link: Dict[str, Any],
        accounts: List[Dict[str, str]],
        fallback_cookie: str,
        on_file: Any = None,
    ) -> Dict[str, Any]:
        candidates = accounts if accounts else [{"name": "默认 Cookie", "cookie": fallback_cookie}]
        errors: List[str] = []

        for index, raw_account in enumerate(candidates):
            account = {
                "name": str(raw_account.get("name") or "未命名账号"),
                "cookie": str(raw_account.get("cookie") or ""),
            }
            if index > 0:
                _add_task_log(task, "warn", f"改用 115 账号解析分享：{account['name']}")
            client = Pan115TransferClient(account["cookie"])
            try:
                inspection = await client.inspect_and_flatten(link, on_file=on_file)
                self._record_account_result(account, ok=True, endpoint="share_inspect")
                if index > 0:
                    _add_task_log(task, "info", f"115 分享解析成功：{account['name']}")
                return {"accountIndex": index, "inspection": inspection}
            except Exception as error:
                message = format_error(error)
                errors.append(f"{account['name']}：{message}")
                classification = classify_pan115_account_error(error)
                if classification != "share_gone":
                    # 分享失效不是账号问题，不扣账号分
                    self._record_account_result(
                        account, ok=False,
                        classification=classification, endpoint="share_inspect",
                    )
                if classification == "share_gone":
                    # 分享取消/不存在对任何账号都一样，继续换号只会白跑并误伤账号池
                    raise RuntimeError(f"分享已取消或不存在，停止解析：{message}") from error
                if classification == "expired":
                    await self._mark_account_cooling(task, account, message)
                elif classification == "transient":
                    self._mark_account_transient(account)
                if len(candidates) > 1:
                    _add_task_log(task, "warn", f"115 分享解析失败：{account['name']}（{message}）")
            finally:
                await _close_quietly(client, "115 分享解析 client")

        raise RuntimeError("；".join(errors) or "115 分享解析失败")

    async def _inspect_pan115_local_path(
        self,
        task: Dict[str, Any],
        path_115: str,
        source_account: Dict[str, str],
        transfer_config: Dict[str, Any],
        on_file: Any = None,
    ) -> Dict[str, Any]:
        account = {
            "name": str(source_account.get("name") or "115 助手"),
            "cookie": str(source_account.get("cookie") or ""),
        }
        _add_task_log(task, "info", f"115 本地盘使用账号：{account['name']}")
        client = Pan115TransferClient(account["cookie"])
        try:
            inspection = await client.inspect_local_path(
                path_115,
                _transfer_exclude_suffixes(transfer_config),
                _transfer_exclude_cids(transfer_config),
                on_file=on_file,
            )
            self._record_account_result(account, ok=True, endpoint="local_inspect")
            return {"accountIndex": 0, "account": account, "inspection": inspection}
        except Exception as error:
            classification = classify_pan115_account_error(error)
            self._record_account_result(
                account, ok=False, classification=classification,
                endpoint="local_inspect",
            )
            if classification == "expired":
                await self._mark_account_cooling(task, account, format_error(error))
            raise RuntimeError(f"{account['name']}：{format_error(error)}") from error
        finally:
            await _close_quietly(client, "115 本地盘解析 client")

    async def _create_pan123_client(self) -> Pan123OpenAPIClient:
        """构建/复用 123 OpenAPI 客户端（token 来自设置页的 OAuth 授权，自动刷新）。"""
        config = self._store.read_config()
        transfer_config = config.get("transfer") if isinstance(config.get("transfer"), dict) else {}
        broker_base = str(transfer_config.get("pan123OauthApi") or "").strip() or PAN123_OAUTH_BROKER_URL
        if self._pan123_open_client is not None and self._pan123_open_client_key == broker_base:
            return self._pan123_open_client
        if self._pan123_open_client_lock is None:
            self._pan123_open_client_lock = asyncio.Lock()
        async with self._pan123_open_client_lock:
            if self._pan123_open_client is not None and self._pan123_open_client_key == broker_base:
                return self._pan123_open_client
            previous_client = self._pan123_open_client
            self._pan123_open_client = None
            self._pan123_open_client_key = ""
            await _close_quietly(previous_client, "旧 123 OpenAPI client")
            oauth_store = SyncPan123OauthStore(
                self._store.read_session,
                self._store.merge_session,
                self._store.clear_session,
            )
            client = Pan123OpenAPIClient(
                broker=Pan123OauthBroker(base_url=broker_base),
                oauth_store=oauth_store,
            )
            try:
                await client.load_authorization()
            except BaseException:
                await _close_quietly(client, "123 OpenAPI client")
                raise
            if not client.authorized:
                # 未授权就抛错前先关掉新建 client，否则每次调用泄漏一个连接池
                await _close_quietly(client, "123 OpenAPI client")
                raise RuntimeError("123 云盘尚未授权登录，请先到设置页完成 123 账号授权")
            self._pan123_open_client = client
            self._pan123_open_client_key = broker_base
            return self._pan123_open_client

    async def _get_transfer_config(self) -> Dict[str, Any]:
        config = self._store.read_config().get("transfer")
        config = config if isinstance(config, dict) else {}
        self._remember_config(config)
        return config

    def _max_offline_slots(self, config: Dict[str, Any]) -> int:
        """123 离线名额上限（offlineSlots 优先，默认回退旧 concurrency）。"""
        return _transfer_runtime_settings(config)["offlineSlots"]

    def _max_active_tasks(self, config: Dict[str, Any]) -> int:
        """同时运行的搬运任务数（maxActiveTasks 优先，默认回退旧 concurrency）。"""
        return _transfer_runtime_settings(config)["maxActiveTasks"]

    def _max_file_concurrency(self, config: Dict[str, Any]) -> int:
        """单任务文件并发（fileConcurrency 优先，默认回退旧 concurrency）。

        管线目前仍经 _max_offline_slots 取并发；此接口供管线侧解耦接线。
        """
        return _transfer_runtime_settings(config)["fileConcurrency"]

    async def _get_pan115_download_url(
        self,
        task: Dict[str, Any],
        file: Dict[str, Any],
        pan115: Pan115TransferClient,
        pan115_account: Optional[Dict[str, str]] = None,
    ) -> str:
        """取 115 直链：重试退避与预检都在限速队列之外。

        旧实现整个 _job（含多次重试的退避睡眠和预检 HEAD/GET）占着全局
        串行队列，一个文件限流退避几十秒就堵住所有任务取直链。现在只有
        真正的取直链请求进按账号令牌桶，退避时释放队列，预检走独立并发闸。
        """
        settings = _transfer_runtime_settings(await self._get_transfer_config())
        max_attempts = settings["downloadMaxAttempts"]
        retry_base_ms = settings["downloadRetryBaseMs"]
        risk_max_waits = settings["downloadRiskMaxWaits"]

        async def _fetch_once(
            client: Pan115TransferClient, account: Optional[Dict[str, str]]
        ) -> str:
            async def _fetch() -> str:
                if _is_local_115_file(file):
                    return await client.get_local_download_url(
                        str(file.get("pickCode") or file.get("pick_code") or "")
                    )
                return await client.get_download_url(
                    str(task.get("shareCode") or ""),
                    task.get("receiveCode") or "",
                    str(file.get("id") or ""),
                )

            # 单次超时只算真正取直链的时间，不含令牌桶排队等待：
            # 同账号串行时排队可达数十秒，算进去会把排队中的文件误杀
            async def _timed_fetch() -> str:
                return await asyncio.wait_for(
                    _fetch(), timeout=PAN115_DOWNLOAD_ATTEMPT_TIMEOUT_MS / 1000
                )

            # wait_cooldown=False：账号处于风控冷却期时立即抛 Pan115CooldownPending，
            # 不在提交位/信号量里空等，上层把文件 park 后先推进其他文件
            return await self._enqueue_pan115_download(
                _timed_fetch, account=account, wait_cooldown=False
            )

        async def _attempt(
            client: Pan115TransferClient, account: Optional[Dict[str, str]]
        ) -> str:
            last_error = ""
            attempt = 0
            # 风控等待预算跨 park 持久在文件上：重启/重新派发不会重置成 0 无限等
            risk_waits = _safe_int(file.get("offlineRiskWaits"), 0, min_value=0)
            while attempt < max_attempts:
                attempt += 1
                try:
                    download_url = await _fetch_once(client, account)
                    if not download_url:
                        raise RuntimeError("115 未返回文件直链")
                    try:
                        await self._validate_pan115_download_url(task, file, download_url)
                    except Exception as validation_error:
                        if not _is_local_115_file(file) or not re.search(
                            r"预检.*(?:HTTP\s*)?403", str(validation_error), re.I
                        ):
                            raise
                        _add_task_log(
                            task, "warn",
                            f"115 直链本机预检返回 403，交由 123 离线验证：{_display_path(file)}",
                        )
                    return download_url
                except asyncio.CancelledError:
                    raise
                except Pan115CooldownPending:
                    # 账号级冷却：不原地等（旧行为会把提交位占住数小时），
                    # 立即交回上层 park，冷却结束后再派发
                    raise
                except Exception as error:
                    last_error = str(error) or type(error).__name__
                    # 风控/限流是账号级信号：不计入文件失败次数，整批暂停
                    # 该账号取直链冷却（闸门在 _enqueue_pan115_download），
                    # 冷却后自动续跑；等满 risk_max_waits 轮才放弃换号/失败。
                    # 预算按候选账号数放大（每号一份），持久在 file["offlineRiskWaits"]
                    budget = max(1, int(risk_max_waits)) * max(1, len(candidates or [None]))
                    if is_pan115_risk_control_error(error):
                        if risk_waits >= budget:
                            # 冷却轮次耗尽：直接放弃同账号（外层换号/失败），
                            # 不再走普通重试继续撞风控
                            break
                        risk_waits += 1
                        file["offlineRiskWaits"] = risk_waits  # type: ignore[typeddict-unknown-key]
                        attempt -= 1
                        cooldown_s = round(
                            self._pan115_risk_cooldown_remaining_ms(account) / 1000
                        )
                        self._add_aggregated_task_log(
                            task, "warn", "download-risk-cooldown",
                            f"115 取直链触发风控，暂停该账号取直链冷却约 {cooldown_s} 秒后自动续跑"
                            f"（不计失败次数，第 {risk_waits}/{budget} 轮）："
                            f"{_display_path(file)}（{last_error}）",
                        )
                        # 下一轮 _enqueue(wait_cooldown=False) 会因冷却立即抛
                        # Pan115CooldownPending 把文件交回上层 park，而非堵在这里
                        continue
                    # 重试口径与账号分类统一：只有 transient（网络超时/
                    # 直链预检 403/404 等）同账号重试；expired/share_gone/永久
                    # 错误立即失败，交给外层换号或终止
                    if classify_pan115_account_error(error) != "transient" or attempt >= max_attempts:
                        break
                    # 退避在队列外睡眠（释放令牌桶与并发闸），带上限与抖动
                    wait_ms = min(retry_base_ms * attempt, max(retry_base_ms, 60_000))
                    wait_ms = int(wait_ms * (1 + random.uniform(0, 0.2)))
                    self._add_aggregated_task_log(
                        task, "warn", "download-retry",
                        f"115 取直链受限，{round(wait_ms / 1000)} 秒后重试："
                        f"{_display_path(file)}（第 {attempt}/{max_attempts} 次，{last_error}）",
                    )
                    await _delay(wait_ms)
            raise RuntimeError(last_error or "115 未返回文件直链")

        # 本地盘文件只存在于指定账号的网盘里，不换号；分享任务可换池内其他活账号
        allow_rotation = not _is_local_115_file(file) and not _is_local_115_task(task)
        candidates = self._download_url_candidates(pan115_account, allow_rotation)
        if not candidates:
            return await _attempt(pan115, pan115_account)
        last_error = ""
        cooldown_candidates = 0
        cooldown_min_remaining_ms = 0.0
        endpoint = "local_download_url" if _is_local_115_file(file) else "download_url"
        for index, candidate in enumerate(candidates):
            # 候选排序可能把主账号降权靠后，只有 cookie 与传入 client
            # 一致时才能复用它，其余候选新建 client 并在 finally 关闭
            own_client = not (
                pan115_account and candidate.get("cookie") == pan115_account.get("cookie")
            )
            client = (
                Pan115TransferClient(str(candidate.get("cookie") or ""))
                if own_client else pan115
            )
            try:
                download_url = await _attempt(client, candidate)
                file.pop("offlineRiskWaits", None)
                self._mark_account_healthy(candidate)
                self._record_account_result(candidate, ok=True, endpoint=endpoint)
                return download_url
            except asyncio.CancelledError:
                raise
            except Pan115CooldownPending as cooldown:
                # 该账号冷却中：不算失败、不换号直接跳过，试下一个健康账号；
                # 全部候选都在冷却则抛给上层 park，冷却结束后自动续跑
                cooldown_candidates += 1
                remaining = float(cooldown.retry_after_ms or 0)
                if remaining > 0 and (cooldown_min_remaining_ms <= 0 or remaining < cooldown_min_remaining_ms):
                    cooldown_min_remaining_ms = remaining
                last_error = str(cooldown) or "115 账号取直链冷却中"
                self._add_aggregated_task_log(
                    task, "warn", "download-risk-park",
                    f"115 账号取直链冷却中（约 {round(remaining / 1000)} 秒），先跳过该账号继续其他文件："
                    f"{_display_path(file)}",
                )
                continue
            except Exception as error:
                last_error = str(error)
                classification = classify_pan115_account_error(error)
                if classification == "file_gone":
                    # 源文件已不在 115 上：终态，换号/重试都无意义，不扣账号分
                    raise RuntimeError(
                        f"源文件已删除（115 返回文件不存在或已删除）：{_display_path(file)}，"
                        "请确认 115 源文件后重新运行"
                    ) from error
                if classification != "share_gone":
                    self._record_account_result(
                        candidate, ok=False,
                        classification=classification, endpoint=endpoint,
                    )
                if classification == "expired":
                    await self._mark_account_cooling(task, candidate, last_error)
                elif classification == "transient":
                    self._mark_account_transient(candidate)
                if classification not in ("expired", "transient"):
                    # 未知错误或分享已失效，换号意义不大，直接失败便于排查
                    raise
                if index + 1 < len(candidates):
                    _add_task_log(
                        task, "warn",
                        f"改用其他 115 账号取直链：{candidates[index + 1].get('name') or '?'}"
                        f"（{_display_path(file)}）",
                    )
            finally:
                if own_client:
                    await _close_quietly(client, "115 取直链 client")
        if cooldown_candidates and cooldown_candidates >= len(candidates):
            raise Pan115CooldownPending(
                cooldown_min_remaining_ms or 1000.0,
                f"115 账号取直链冷却中（约 {round((cooldown_min_remaining_ms or 1000.0) / 1000)} 秒）",
            )
        raise RuntimeError(last_error or "115 未返回文件直链")

    def _pan115_bucket(self, account: Optional[Dict[str, str]]) -> Dict[str, Any]:
        bucket_key = (
            self._account_fingerprint(str(account.get("cookie") or ""))
            if account and account.get("cookie")
            else "__global__"
        )
        bucket = self._pan115_account_buckets.get(bucket_key)
        if bucket is None:
            bucket = {
                "lock": asyncio.Lock(),
                "lastStartMs": 0.0,
                "lastUsedMs": time.monotonic() * 1000,
                "riskUntilMs": 0.0,
                "riskStreak": 0,
            }
            self._pan115_account_buckets[bucket_key] = bucket
        return bucket

    def _pan115_risk_cooldown_remaining_ms(
        self, account: Optional[Dict[str, str]]
    ) -> float:
        bucket = self._pan115_bucket(account)
        return max(0.0, _safe_float(bucket.get("riskUntilMs"), 0) - time.monotonic() * 1000)

    def _trigger_pan115_risk_cooldown(
        self, account: Optional[Dict[str, str]], settings: Dict[str, Any]
    ) -> float:
        """风控命中：账号级冷却指数延长（2 分钟起、翻倍、上限 15 分钟，
        均可配），带抖动避免多任务同刻齐射探活。返回冷却毫秒。"""
        bucket = self._pan115_bucket(account)
        streak = int(bucket.get("riskStreak") or 0) + 1
        bucket["riskStreak"] = streak
        base_ms = settings["downloadRiskCooldownMs"]
        max_ms = max(base_ms, settings["downloadRiskCooldownMaxMs"])
        cooldown_ms = min(base_ms * (2 ** min(streak - 1, 10)), max_ms)
        cooldown_ms = int(cooldown_ms * (1 + random.uniform(0, 0.2)))
        bucket["riskUntilMs"] = time.monotonic() * 1000 + cooldown_ms
        return float(cooldown_ms)

    async def _enqueue_pan115_download(
        self,
        job: Callable[[], Coroutine[Any, Any, Any]],
        account: Optional[Dict[str, str]] = None,
        wait_cooldown: bool = True,
    ) -> Any:
        """115 请求按账号令牌桶 + 全局并发闸 + 风控冷却闸。

        同账号串行且两次开始至少隔 downloadMinIntervalMs；不同账号在
        全局并发（downloadConcurrency，默认 2、上限 3）内并行。无账号
        信息的调用归入全局桶，仍串行限速。
        风控冷却期内该账号所有取直链整批暂停（不占全局并发闸，其他
        账号不受影响）；冷却后单路探活，成功清零连击，恢复初期按
        连击数放大请求间隔渐进恢复，连续风控则冷却翻倍。
        wait_cooldown=True（默认，删源/清理空目录等旧调用）：冷却期内原地
        等待；wait_cooldown=False（取直链）：冷却期内立即抛
        Pan115CooldownPending，由调用方 park 文件、先推进其他文件，避免
        单个文件在冷却期占着提交位/并发闸。
        节拍同时接入 pan115_account_pace：与枚举/分享列目录共用同账号
        进程级节拍闸（见 pan115_transfer），列目录与取直链不叠加突发。
        取消隔离：等待者/执行者被取消只影响自己，锁与信号量正常释放；
        旧链式 future 实现取消后一个会连带取消前一个正在跑的任务。
        """
        settings = _transfer_runtime_settings(await self._get_transfer_config())
        min_interval_ms = settings["downloadMinIntervalMs"]
        bucket = self._pan115_bucket(account)
        bucket["lastUsedMs"] = time.monotonic() * 1000
        self._prune_download_buckets()
        cookie = str(account.get("cookie") or "") if account else ""
        # 先占账号锁再占全局闸：同账号排队者不占全局名额，
        # 不同账号仍可并行；锁序固定（账号->全局）无死锁。
        # 风控冷却等待在占全局闸之前，暂停期间不堵其他账号。
        async with bucket["lock"]:
            while True:
                remaining_ms = _safe_float(bucket.get("riskUntilMs"), 0) - time.monotonic() * 1000
                if remaining_ms <= 0:
                    break
                if not wait_cooldown:
                    raise Pan115CooldownPending(remaining_ms)
                await _delay(int(min(remaining_ms, 5000)))
            async with self._get_pan115_download_semaphore():
                streak = int(bucket.get("riskStreak") or 0)
                # 冷却后慢启动：连击未清零前请求间隔按 (1+连击) 倍放大，
                # 上限 15 秒；一次成功即清零恢复正常速度
                effective_interval_ms = min(
                    min_interval_ms * (1 + streak), max(min_interval_ms, 15_000)
                ) if streak else min_interval_ms
                # 账号级共享节拍（与枚举/删源共用 last_at+lock，进程级）
                await pan115_account_pace(cookie, effective_interval_ms)
                bucket["lastStartMs"] = time.monotonic() * 1000
                bucket["lastUsedMs"] = bucket["lastStartMs"]
                try:
                    result = await job()
                except Exception as error:
                    if is_pan115_risk_control_error(error):
                        self._trigger_pan115_risk_cooldown(account, settings)
                    raise
                bucket["riskStreak"] = 0
                bucket["riskUntilMs"] = 0.0
                return result

    def _prune_download_buckets(self) -> None:
        if len(self._pan115_account_buckets) <= 64:
            return
        cutoff_ms = time.monotonic() * 1000 - 3600_000
        for key, bucket in list(self._pan115_account_buckets.items()):
            lock = bucket.get("lock")
            waiters = getattr(lock, "_waiters", None) if lock is not None else None
            if (
                key != "__global__"
                and lock is not None
                and not lock.locked()
                and not waiters
                and _safe_float(bucket.get("lastUsedMs"), 0) < cutoff_ms
            ):
                self._pan115_account_buckets.pop(key, None)

    async def _delete_115_source_after_success_if_needed(
        self,
        task: Dict[str, Any],
        file: Dict[str, Any],
        pan115_account: Dict[str, str],
    ) -> Optional[asyncio.Task[None]]:
        if not _is_local_115_file(file):
            return None
        transfer_config = await self._get_transfer_config()
        if not _config_bool(transfer_config.get("delete115AfterSuccess"), False):
            return None
        if file.get("pan115Deleted"):
            return None
        file_id = str(file.get("localFileId") or file.get("id") or "").strip()
        if not file_id:
            return None

        if file.get("pan115DeletePending"):
            return None
        file["pan115DeletePending"] = True
        parent_dir_id = str(file.get("parentDirId") or "").strip()

        async def _delete_later() -> None:
            async def _job() -> None:
                client = Pan115TransferClient(str(pan115_account.get("cookie") or ""))
                try:
                    await client.delete_local_files([file_id])
                finally:
                    await _close_quietly(client, "115 删除源文件 client")

            try:
                await self._enqueue_pan115_download(_job, account=pan115_account)
                file["pan115Deleted"] = True
                file["pan115DeleteError"] = None
                self._record_account_result(
                    pan115_account, ok=True, endpoint="delete_source"
                )
                self._add_aggregated_task_log(
                    task, "info", "delete-115-source",
                    f"已删除 115 源文件：{_display_path(file)}",
                )
                if parent_dir_id:
                    task.setdefault("foldersToCleanup", set()).add(parent_dir_id)
            except asyncio.CancelledError:
                file["pan115DeletePending"] = False
                raise
            except Exception as error:
                file["pan115DeleteError"] = str(error)
                self._record_account_result(
                    pan115_account, ok=False,
                    classification=classify_pan115_account_error(error),
                    endpoint="delete_source",
                )
                _add_task_log(task, "warn", f"115 源文件删除失败，已保留：{_display_path(file)}（{format_error(error)}）")
            finally:
                file["pan115DeletePending"] = False
                # 批量删除时高频保存走节流；任务终态保存会 force 落库
                await self._save_transfer_task(task, force=False)

        return asyncio.create_task(_delete_later())

    async def _cleanup_empty_local_folders(
        self,
        task: Dict[str, Any],
        pan115_account: Dict[str, str],
    ) -> None:
        transfer_config = await self._get_transfer_config()
        if not _config_bool(transfer_config.get("delete115AfterSuccess"), False):
            return
        folders_to_cleanup = task.get("foldersToCleanup")
        if not folders_to_cleanup:
            return
        dir_map = task.get("localDirMap") if isinstance(task.get("localDirMap"), dict) else {}
        root_cid = str(task.get("rootCid") or "").strip()
        if not root_cid:
            return

        def _depth(cid: str) -> int:
            info = dir_map.get(cid) if isinstance(dir_map.get(cid), dict) else {}
            path = info.get("path") if isinstance(info.get("path"), list) else []
            return len(path)

        # 按路径深度降序排序，从最深层的文件夹开始处理
        cids_to_check = sorted(
            {str(cid).strip() for cid in folders_to_cleanup if str(cid).strip()},
            key=_depth,
            reverse=True,
        )
        if not cids_to_check:
            return

        client = Pan115TransferClient(str(pan115_account.get("cookie") or ""))
        deleted_cids: Set[str] = set()
        try:
            await self._cleanup_empty_local_folders_with_client(
                task, client, cids_to_check, dir_map, root_cid, deleted_cids,
                account=pan115_account,
            )
        finally:
            await _close_quietly(client, "115 空文件夹清理 client")

    async def _cleanup_empty_local_folders_with_client(
        self,
        task: Dict[str, Any],
        client: Pan115TransferClient,
        cids_to_check: List[str],
        dir_map: Dict[str, Any],
        root_cid: str,
        deleted_cids: Set[str],
        account: Optional[Dict[str, str]] = None,
    ) -> None:
        """逐层向上清理空文件夹。判空 fail-closed：响应形状解析不出
        （或条目数未知）一律不删，宁可留空文件夹也不能误删非空目录。
        旧实现只认 data 为 list 的形状，data 为 dict（如 {"list":[...]}）
        时判空直接删，会把非空文件夹整目录删掉。
        """
        # 待查队列：初始集合 + 删除后逐层加入的父目录；checked 防重复查
        pending: List[str] = list(cids_to_check)
        checked: Set[str] = set()
        while pending:
            cid = pending.pop(0)
            if cid == root_cid or cid in deleted_cids or cid in checked:
                continue
            checked.add(cid)
            try:
                page = await self._enqueue_pan115_download(
                    lambda cid=cid: client.list_local_dir(cid, 1000, 0),
                    account=account,
                )
                is_empty = _local_dir_is_empty(page)
                if is_empty is None:
                    logger.warning(
                        "115 本地盘目录列表形状无法解析，跳过空文件夹清理（不删）",
                        extra={"cid": cid},
                    )
                    continue
                if not is_empty:
                    continue
                await self._enqueue_pan115_download(
                    lambda cid=cid: client.delete_local_files([cid]),
                    account=account,
                )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning(
                    "115 本地盘空文件夹清理失败",
                    extra={"cid": cid, "error": str(error)},
                )
                continue
            deleted_cids.add(cid)
            dir_info = dir_map.get(cid) if isinstance(dir_map.get(cid), dict) else {}
            path_parts = dir_info.get("path") if isinstance(dir_info.get("path"), list) else []
            folder_name = "/".join(
                [str(part) for part in path_parts] + [str(dir_info.get("name") or "")]
            ).strip("/")
            self._add_aggregated_task_log(
                task, "info", "cleanup-empty-folder",
                f"已删除 115 空文件夹：{folder_name or cid}",
            )
            if account:
                self._record_account_result(account, ok=True, endpoint="cleanup_folder")
            # 父文件夹可能因此变空，加入队列继续逐层向上（旧实现只查一层）
            parent_cid = str(dir_info.get("parentCid") or "").strip()
            if (
                parent_cid
                and parent_cid != root_cid
                and parent_cid not in deleted_cids
                and parent_cid not in checked
            ):
                pending.append(parent_cid)

    # -----------------------------------------------------------------------
    # Notification helpers
    # -----------------------------------------------------------------------
    async def _notify_task(self, task: Dict[str, Any]) -> None:
        """搬运终态通知 + Telegram 相关消息清理。

        成功：先删掉排队/进度消息和用户的链接消息，再发一条最终结果（保留）；
        失败/部分失败：删掉排队/进度消息和用户链接消息，保留最终的失败说明。
        清理列表必须在发最终通知之前算好，否则新发的失败通知会被自己删掉。
        """
        is_success_115 = task["status"] == "success" and str(task.get("kind") or "") != "pan123_share_copy"
        if is_success_115:
            await self._cleanup_successful_task_messages(task)
        if not self._notifier:
            return
        cleanup_failure_messages = bool(task.get("chatId")) and task["status"] in ("failed", "partial")
        # 发通知前先快照待清理的旧消息 ID（排队/进度/旧终态），新通知不在其中
        message_ids = _transfer_cleanup_message_ids(task)
        if cleanup_failure_messages:
            message_ids = list({*message_ids, task.get("messageId")})
            message_ids = [int(m) for m in message_ids if _is_finite_number(m)]
        try:
            ref = await self._notifier(task)
            ref_message_id = ref.get("messageId") if isinstance(ref, dict) else None
            if ref:
                self._remember_notice(task, ref)
                task["transferFinalMessageId"] = ref_message_id
            # 双保险：新通知 ID 绝不进清理列表
            if ref_message_id is not None:
                message_ids = [m for m in message_ids if m != ref_message_id]
            cleanup_chat_id = task.get("transferNoticeChatId") or task.get("chatId")
            if cleanup_chat_id and message_ids and self._cleanup_notifier:
                await self._cleanup_notifier({"chatId": cleanup_chat_id, "messageIds": message_ids})
                task["transferNoticeMessageIds"] = [ref_message_id] if ref_message_id else []
                await self._save_transfer_task(task)
        except Exception as error:
            logger.warning("搬运结果通知失败", extra={"task_id": task["id"], "error": str(error)})

    async def _cleanup_successful_task_messages(self, task: Dict[str, Any]) -> None:
        cleanup_chat_id = task.get("transferNoticeChatId") or task.get("chatId")
        message_ids = [
            *_transfer_cleanup_message_ids(task),
            *([task.get("messageId")] if task.get("messageId") else []),
        ]
        message_ids = [int(m) for m in message_ids if _is_finite_number(m)]
        if not cleanup_chat_id or not message_ids or not self._cleanup_notifier:
            return
        try:
            await self._cleanup_notifier({"chatId": cleanup_chat_id, "messageIds": message_ids})
            task["transferNoticeMessageIds"] = []
            task["transferFinalMessageId"] = None
            await self._save_transfer_task(task)
        except Exception as error:
            logger.warning("搬运成功消息清理失败", extra={"task_id": task["id"], "error": str(error)})

    async def _notify_queued_tasks(self, tasks: List[Dict[str, Any]]) -> None:
        if not self._queued_notifier or not tasks:
            return
        try:
            refs = await self._queued_notifier(tasks)
            if not refs or not isinstance(refs, list):
                return
            for ref in refs:
                if not isinstance(ref, dict):
                    continue
                task = next((item for item in tasks if item["id"] == ref.get("taskId")), None)
                if not task:
                    continue
                self._remember_notice(task, ref)
                await self._save_transfer_task(task)
        except Exception as error:
            logger.warning("搬运入队通知失败", extra={"error": str(error)})

    async def _notify_deleted_task(self, task: Dict[str, Any]) -> None:
        """后台手动删除任务时，顺手清掉 Telegram 里的排队/进度消息。"""
        if not self._cleanup_notifier:
            return
        try:
            message_ids = _transfer_cleanup_message_ids(task)
            cleanup_chat_id = task.get("transferNoticeChatId") or task.get("chatId")
            if cleanup_chat_id and message_ids:
                await self._cleanup_notifier({"chatId": cleanup_chat_id, "messageIds": message_ids})
        except Exception as error:
            logger.warning("搬运删除通知失败", extra={"task_id": task["id"], "error": str(error)})

    def _remember_notice(self, task: Dict[str, Any], ref: Dict[str, Any]) -> None:
        chat_id = ref.get("chatId")
        message_id = ref.get("messageId")
        # inf 的 isnan 为 False，旧检查放行后 int(inf) 抛 OverflowError
        if not _is_finite_number(chat_id) or not _is_finite_number(message_id):
            return
        task["transferNoticeChatId"] = int(chat_id)
        existing = {
            int(m) for m in (task.get("transferNoticeMessageIds") or [])
            if _is_finite_number(m)
        }
        existing.add(int(message_id))
        task["transferNoticeMessageIds"] = sorted(existing)

    async def _remember_transfer_hash(
        self, file: Dict[str, Any], pan123_file: Dict[str, Any],
    ) -> None:
        """记录 115 sha1 ↔ 123 etag 学习映射（只写本地学习表，不碰任何远程库）。"""
        if not file.get("sha1") or not pan123_file.get("etag"):
            return
        saved = self._store.save_transfer_hash(
            file["sha1"], _safe_int(file.get("size"), 0, min_value=0),
            pan123_file["etag"], str(file.get("name") or ""),
        )
        if saved:
            file["md5"] = str(pan123_file["etag"]).lower()

    async def _remember_known_transfer_hash(self, file: Dict[str, Any], etag: str) -> None:
        if not file.get("sha1"):
            return
        saved = self._store.save_transfer_hash(
            file["sha1"], _safe_int(file.get("size"), 0, min_value=0),
            etag, str(file.get("name") or ""),
        )
        if saved:
            file["md5"] = str(etag).lower()

    def _add_aggregated_task_log(
        self,
        task: Dict[str, Any],
        level: str,
        key: str,
        message: str,
        *,
        every: int = 20,
    ) -> int:
        """高频同类日志聚合：首条与每 every 条才真正写，附累计次数。

        逐文件日志（预检通过/删除源文件/秒传失败等）大任务会把 200 条
        日志上限刷满、挤掉关键信息。返回该类累计次数。
        """
        counts = task.setdefault("_logAggregateCounts", {})
        if not isinstance(counts, dict):
            counts = {}
            task["_logAggregateCounts"] = counts
        count = _safe_int(counts.get(key), 0, min_value=0) + 1
        counts[key] = count
        if count == 1 or (every > 0 and count % every == 0):
            suffix = f"（同类累计 {count} 次）" if count > 1 else ""
            _add_task_log(task, level, f"{message}{suffix}")
        return count

    def _refresh_task_progress(self, task: Dict[str, Any]) -> Dict[str, Any]:
        """进度三段式 + 字节加权百分比/ETA（字段层，task["progress"]）。

        stage: prepare（未解析出文件）/ transfer（搬运中）/
        finalize（文件全到终态、任务未收尾）/ done（任务终态）。
        percent 按字节加权（无大小信息时按文件数）；ETA 用完成字节
        速率的 EMA 估算，无速率样本时为 None。每次落库前刷新，
        前端/通知可直接读字段（接线在 main，不在本文件）。
        """
        files = [f for f in (task.get("files") or []) if isinstance(f, dict)]
        total_files = len(files) or _safe_int(task.get("totalFiles"), 0, min_value=0)
        done_files = len([f for f in files if _is_done_file(f)])
        failed_files = len([f for f in files if f.get("status") == "failed"])
        total_bytes = sum(_safe_int(f.get("size"), 0, min_value=0) for f in files)
        done_bytes = sum(
            _safe_int(f.get("size"), 0, min_value=0)
            for f in files if _is_done_file(f)
        )
        status = str(task.get("status") or "")
        if status in ("success", "partial", "failed"):
            stage = "done"
        elif not files:
            stage = "prepare"
        elif all(f.get("status") in ("success", "skipped", "failed") for f in files):
            stage = "finalize"
        else:
            stage = "transfer"
        if total_bytes > 0:
            percent = round(done_bytes * 100.0 / total_bytes, 1)
        elif total_files > 0:
            percent = round(done_files * 100.0 / total_files, 1)
        else:
            percent = 0.0
        # ETA：跟踪完成字节增速（EMA 平滑），任务终态清掉跟踪器防增长
        task_id = str(task.get("id") or "")
        eta_seconds: Optional[float] = None
        rate = 0.0
        if task_id:
            now_ms = time.monotonic() * 1000
            tracker = self._progress_trackers.get(task_id)
            if tracker is None:
                tracker = {"lastDoneBytes": float(done_bytes), "lastMs": now_ms, "rate": 0.0}
                self._progress_trackers[task_id] = tracker
                if len(self._progress_trackers) > 256:
                    oldest = min(
                        self._progress_trackers,
                        key=lambda key: self._progress_trackers[key].get("lastMs", 0),
                    )
                    self._progress_trackers.pop(oldest, None)
            else:
                delta_bytes = done_bytes - tracker.get("lastDoneBytes", 0)
                delta_seconds = (now_ms - tracker.get("lastMs", now_ms)) / 1000
                if delta_bytes < 0:
                    # requeue 重置了文件状态，旧速率样本作废
                    tracker["rate"] = 0.0
                    tracker["lastDoneBytes"] = float(done_bytes)
                    tracker["lastMs"] = now_ms
                if delta_bytes > 0 and delta_seconds > 0:
                    instant_rate = delta_bytes / delta_seconds
                    previous_rate = _safe_float(tracker.get("rate"), 0)
                    tracker["rate"] = (
                        instant_rate if previous_rate <= 0
                        else previous_rate * 0.6 + instant_rate * 0.4
                    )
                    tracker["lastDoneBytes"] = float(done_bytes)
                    tracker["lastMs"] = now_ms
                rate = _safe_float(tracker.get("rate"), 0)
            if stage == "done":
                eta_seconds = 0.0
                self._progress_trackers.pop(task_id, None)
            elif rate > 0 and total_bytes > done_bytes:
                eta_seconds = round((total_bytes - done_bytes) / rate, 1)
        progress = {
            "stage": stage,
            "status": status,
            "totalFiles": total_files,
            "doneFiles": done_files,
            "failedFiles": failed_files,
            "totalBytes": total_bytes,
            "doneBytes": done_bytes,
            "percent": percent,
            "bytesPerSecond": round(rate, 1) if rate > 0 else None,
            "etaSeconds": eta_seconds,
            "updatedAt": _utc_now_iso(),
        }
        task["progress"] = progress
        return progress

    async def _save_transfer_task(
        self, task: Dict[str, Any], *, force: bool = True
    ) -> bool:
        """落库。force=True（默认，兼容旧调用）立即写；
        force=False 的高频保存按节流下限 1 秒合并（saveThrottleMs 可调大，
        不能调小到 1 秒以下），被合并时返回 True 表示"无需调用方重试"，
        终态/关键保存必须用 force。删除感知不受节流影响。
        """
        if task["id"] in self._deleted_task_ids:
            return False
        self._refresh_task_progress(task)
        now_ms = time.monotonic() * 1000
        if not force:
            throttle_ms = _transfer_runtime_settings(self._cached_transfer_config)[
                "saveThrottleMs"
            ]
            last_ms = self._last_save_ms.get(str(task["id"]), 0.0)
            if last_ms and now_ms - last_ms < throttle_ms:
                return True
        self._store.save_transfer_task(task)
        self._last_save_ms[str(task["id"])] = now_ms
        if len(self._last_save_ms) > 256:
            oldest = min(self._last_save_ms, key=lambda key: self._last_save_ms[key])
            self._last_save_ms.pop(oldest, None)
        if str(task.get("status") or "") in ("success", "partial", "failed"):
            self._last_save_ms.pop(str(task["id"]), None)
        return True

    async def _save_file_checkpoints(
        self, task: Dict[str, Any], files: List[Dict[str, Any]]
    ) -> bool:
        """关键节点（提交意图/离线 taskId/重提）增量落库：只 UPSERT 涉及的单个
        文件，避免 1 万文件任务每次提交都全量 json.dumps + 重写 blob。"""
        if task["id"] in self._deleted_task_ids:
            return False
        saver = getattr(self._store, "save_transfer_file_checkpoints", None)
        if saver is None:
            return await self._save_transfer_task(task, force=True)
        keyed = [(_file_key(f), f) for f in files if isinstance(f, dict)]
        if not keyed:
            return True
        try:
            saver(str(task["id"]), keyed)
        except Exception as error:
            logger.warning("单文件 checkpoint 落库失败，退回全量保存：%s", format_error(error))
            return await self._save_transfer_task(task, force=True)
        return True

    async def _discard_finished_task_record(self, task: Dict[str, Any]) -> None:
        # 只清理成功任务记录；失败/部分失败必须保留，否则后台 requeue 找不到
        # 任务、断点恢复信息也全丢
        if task["status"] != "success":
            return
        if str(task.get("kind") or "") == "pan123_share_copy":
            return
        self._remember_deleted_task_id(task["id"])
        try:
            self._store.delete_transfer_task(task["id"])
            logger.info(
                "已完成的任务记录已清理（结果保留在日志里）",
                extra={"task_id": task["id"], "share_code": task.get("shareCode"), "status": task["status"]},
            )
        except Exception as error:
            logger.warning("任务记录清理失败", extra={"task_id": task["id"], "error": str(error)})

    def _get_probe_http_client(self) -> httpx.AsyncClient:
        client = self._probe_http_client
        if client is None or client.is_closed:
            client = httpx.AsyncClient(
                timeout=15.0,
                follow_redirects=True,
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
                trust_env=False, **pan_proxy_kwargs(),
            )
            self._probe_http_client = client
        return client

    def _should_probe_file(self, file: Dict[str, Any], sample_rate: float) -> bool:
        """预检抽检判定：默认 sample_rate=1 全检（旧行为）；
        <1 时按文件标识确定性抽样，同一文件重试判定一致。"""
        if sample_rate >= 1:
            return True
        if sample_rate <= 0:
            return False
        seed = f"{file.get('id') or ''}|{_display_path(file)}|{file.get('size') or ''}"
        bucket = int(hashlib.sha1(seed.encode("utf-8")).hexdigest()[:8], 16) % 10000
        return bucket < int(sample_rate * 10000)

    async def _validate_pan115_download_url(self, task: Dict[str, Any], file: Dict[str, Any], download_url: str) -> None:
        """直链预检（HEAD，必要时 GET Range 复核）。

        在取直链令牌桶之外执行，走独立并发闸（probeConcurrency），
        不再堵住其他文件取直链；probeSampleRate<1 时抽检。
        """
        expected_size = _safe_int(file.get("size"), 0, min_value=0)
        if expected_size <= 0 or not download_url:
            return
        settings = _transfer_runtime_settings(self._cached_transfer_config)
        if not self._should_probe_file(file, settings["probeSampleRate"]):
            self._add_aggregated_task_log(
                task, "info", "probe-sampled-out",
                f"115 直链预检抽检跳过：{_display_path(file)}",
                every=50,
            )
            return
        async with self._get_pan115_probe_semaphore():
            await self._validate_pan115_download_url_inner(task, file, download_url, expected_size)

    async def _validate_pan115_download_url_inner(
        self, task: Dict[str, Any], file: Dict[str, Any],
        download_url: str, expected_size: int,
    ) -> None:
        download_user_agent = PAN123_OFFLINE_USER_AGENT if _is_local_115_file(file) else PAN115_DOWNLOAD_USER_AGENT
        file_name = str(file.get("name") or "")
        client = self._get_probe_http_client()

        try:
            response = await client.head(
                download_url,
                headers={"accept": "*/*", "user-agent": download_user_agent},
            )
            head_reason = _inspect_download_probe(response, expected_size, "HEAD", file_name)
            if head_reason == "ok":
                self._add_aggregated_task_log(
                    task, "info", "probe-ok",
                    f"115 直链预检通过：{_display_path(file)}", every=50,
                )
                return
            if head_reason != "defer":
                raise RuntimeError(head_reason)
            # HEAD 非成功/大小不符/错误页嫌疑都转 GET Range 复核，不直接放行也不直接判死
        except RuntimeError:
            raise
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # HEAD 网络层失败也转 GET 复核，由 GET 结果决定
            self._add_aggregated_task_log(
                task, "warn", "probe-head-error",
                f"115 直链 HEAD 预检异常，转 GET 复核：{_display_path(file)}（{format_error(error)}）",
            )

        # GET 必须流式：服务端若忽略 Range 想整包下发，只看响应头就关连接，
        # 绝不把整个文件读进内存
        async with client.stream(
            "GET",
            download_url,
            headers={"accept": "*/*", "range": "bytes=0-0", "user-agent": download_user_agent},
        ) as response:
            probe_reason = _inspect_download_probe(response, expected_size, "GET", file_name)
        if probe_reason != "ok":
            raise RuntimeError(probe_reason)
        self._add_aggregated_task_log(
            task, "info", "probe-ok",
            f"115 直链预检通过：{_display_path(file)}", every=50,
        )


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------
def _utc_now_iso_service() -> str:
    return _utc_now_iso()


def _local_dir_is_empty(page: Any) -> Optional[bool]:
    """115 本地盘目录是否为空：True 空 / False 非空 / None 解析不出。

    复用 pan115 的公开解析器（local_list_items/local_list_count，与
    inspect_local_path 同一口径，认 data=list 与 data={"list":[...]}
    等形状）。解析不出返回 None，调用方必须 fail-closed 不删：
    旧实现只认 data 为 list，dict 形状一律判空，会误删非空文件夹。
    """
    if not isinstance(page, dict):
        return None
    if page.get("state") is False:
        return None
    items = local_list_items(page)
    if items:
        return False
    count = local_list_count(page, -1)
    if count > 0:
        return False
    # 找原始列表形状确认"确实是空列表"，而不是解析器没认出来的形状
    data = page.get("data")
    raw_list: Optional[List[Any]] = None
    if isinstance(data, list):
        raw_list = data
    elif isinstance(data, dict):
        for key in ("list", "data", "items", "files"):
            if key in data:
                if not isinstance(data[key], list):
                    return None
                raw_list = data[key]
                break
    if raw_list is None:
        for key in ("list", "items", "files"):
            if key in page:
                if not isinstance(page[key], list):
                    return None
                raw_list = page[key]
                break
    if raw_list is not None:
        # 原始列表非空但条目都不是 dict（解析器过滤掉了）也算非空
        return len(raw_list) == 0
    if count == 0:
        # 无列表形状但服务端明确报总数 0
        return True
    return None


def _unique_115_links(links: List[Any]) -> List[Any]:
    """按 share_code 去重，但保留提取码：同一分享先出现无码版、后出现
    带码版时合并为带码版（旧实现按 code+提取码去重，两条都保留，
    入队时因无码版直接报"缺少提取码"）。"""
    by_code: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for link in links:
        if not isinstance(link, dict):
            continue
        code = str(link.get("share_code") or "").strip().lower()
        if not code:
            continue
        existing = by_code.get(code)
        if existing is None:
            by_code[code] = link
            order.append(code)
            continue
        existing_code = str(existing.get("receive_code") or "").strip()
        new_code = str(link.get("receive_code") or "").strip()
        if new_code and not existing_code:
            by_code[code] = link
    return [by_code[code] for code in order]


def _transfer_exclude_suffixes(config: Dict[str, Any]) -> List[str]:
    values = [
        config.get("excludeSuffix"),
        config.get("excludeSuffixes"),
        config.get("exclude_suffix"),
    ]
    result: List[str] = []
    for value in values:
        if isinstance(value, list):
            result.extend(str(item or "") for item in value)
        else:
            result.append(str(value or ""))
    return result


def _transfer_exclude_cids(config: Dict[str, Any]) -> List[str]:
    values = [
        config.get("excludeCid"),
        config.get("excludeCids"),
        config.get("exclude_cid"),
    ]
    result: List[str] = []
    for value in values:
        if isinstance(value, list):
            result.extend(str(item or "") for item in value)
        else:
            result.append(str(value or ""))
    return [
        part.strip()
        for value in result
        for part in re.split(r"[\s,;，；]+", value)
        if part.strip()
    ]


def _transfer_cleanup_message_ids(task: Dict[str, Any]) -> List[int]:
    raw_ids = task.get("transferNoticeMessageIds")
    ids = list(dict.fromkeys([
        *(raw_ids if isinstance(raw_ids, list) else []),
        task.get("transferFinalMessageId"),
    ]))
    # _is_finite_number 同时挡 nan 与 inf（int(inf) 会抛 OverflowError）
    return [int(id_) for id_ in ids if _is_finite_number(id_)]


def _transfer_status_label(status: Optional[str]) -> str:
    if status == "queued":
        return "排队中"
    if status == "running":
        return "进行中"
    return str(status or "")


def _is_final_transfer_status(status: Optional[str]) -> bool:
    return status in ("success", "partial", "failed")


def _is_transient_115_download_error(message: str) -> bool:
    # 与账号错误分类统一口径，避免两套正则判断不一致
    return classify_pan115_account_error(RuntimeError(str(message or ""))) == "transient"


def _transfer_runtime_settings(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """运行时配置统一安全解析：坏值（inf/nan/非数字）回退默认并钳制范围，
    绝不抛错。并发参数解耦：maxActiveTasks/offlineSlots/fileConcurrency
    可分别配，缺省都回退旧 concurrency（默认兼容、行为不变）。"""
    cfg = config if isinstance(config, dict) else {}

    def _int(key: str, fallback: int, min_value: int, max_value: int) -> int:
        return _safe_int(cfg.get(key), fallback, min_value=min_value, max_value=max_value)

    concurrency = _int("concurrency", 1, 1, FILE_CONCURRENCY_MAX)
    return {
        "pauseEnabled": _config_bool(cfg.get("pauseEnabled"), True),
        "pauseTimeZone": str(cfg.get("pauseTimeZone") or TRANSFER_PAUSE_TIME_ZONE),
        "pauseStartHour": _int("pauseStartHour", TRANSFER_PAUSE_START_HOUR, -10_000, 10_000) % 24,
        "pauseEndHour": _int("pauseEndHour", TRANSFER_PAUSE_END_HOUR, -10_000, 10_000) % 24,
        "concurrency": concurrency,
        "maxActiveTasks": _int("maxActiveTasks", concurrency, 1, FILE_CONCURRENCY_MAX),
        "offlineSlots": _int("offlineSlots", concurrency, 1, FILE_CONCURRENCY_MAX),
        "fileConcurrency": _int("fileConcurrency", concurrency, 1, FILE_CONCURRENCY_MAX),
        "downloadMinIntervalMs": _int(
            "downloadMinIntervalMs", PAN115_DOWNLOAD_MIN_INTERVAL_MS, 0, 60_000
        ),
        "downloadMaxAttempts": _int(
            "downloadMaxAttempts", PAN115_DOWNLOAD_MAX_ATTEMPTS, 1, 20
        ),
        "downloadRetryBaseMs": _int(
            "downloadRetryBaseMs", PAN115_DOWNLOAD_RETRY_BASE_MS, 0, 300_000
        ),
        "downloadConcurrency": _int(
            "downloadConcurrency", PAN115_DOWNLOAD_CONCURRENCY, 1, 3
        ),
        "downloadRiskCooldownMs": _int(
            "downloadRiskCooldownMs", PAN115_DOWNLOAD_RISK_COOLDOWN_MS, 0, 3_600_000
        ),
        "downloadRiskCooldownMaxMs": _int(
            "downloadRiskCooldownMaxMs", PAN115_DOWNLOAD_RISK_COOLDOWN_MAX_MS, 0, 7_200_000
        ),
        "downloadRiskMaxWaits": _int(
            "downloadRiskMaxWaits", PAN115_DOWNLOAD_RISK_MAX_WAITS, 0, 100
        ),
        "probeConcurrency": _int("probeConcurrency", PAN115_PROBE_CONCURRENCY, 1, 8),
        "probeSampleRate": _safe_float(
            cfg.get("probeSampleRate"), 1.0, min_value=0.0, max_value=1.0
        ),
        "offlineSubmitConcurrency": _int(
            "offlineSubmitConcurrency", TRANSFER_OFFLINE_SUBMIT_CONCURRENCY, 1, 10
        ),
        "offlineSubmitSpacingMs": _int(
            "offlineSubmitSpacingMs", TRANSFER_OFFLINE_SUBMIT_SPACING_MS, 0, 60_000
        ),
        "shareStageIntervalMs": _int(
            "shareStageIntervalMs", PAN123_SHARE_STAGE_INTERVAL_MS, 0, 60_000
        ),
        "saveThrottleMs": max(
            TRANSFER_SAVE_THROTTLE_MIN_MS,
            _int("saveThrottleMs", TRANSFER_SAVE_THROTTLE_MIN_MS, 0, 60_000),
        ),
        "offlinePollMs": _int("offlinePollMs", DEFAULT_POLL_MS, 100, 300_000),
        "offlineMaxPolls": _int("offlineMaxPolls", DEFAULT_MAX_POLLS, 1, 10_000),
    }

def _is_within_transfer_pause(now: datetime, settings: Optional[Dict[str, Any]] = None) -> bool:
    settings = settings or _transfer_runtime_settings()
    start = _normalize_hour(settings.get("pauseStartHour", 18))
    end = _normalize_hour(settings.get("pauseEndHour", 1))
    if start == end:
        return False
    hour = _hour_in_time_zone(now, settings.get("pauseTimeZone", "Asia/Shanghai"))
    return (start < end and start <= hour < end) or (start > end and (hour >= start or hour < end))


def _hour_in_time_zone(now: datetime, time_zone: str) -> int:
    # 优先标准库 zoneinfo（pytz 不一定是依赖，缺失时曾静默回退 UTC 小时，导致暂停窗口按错时区生效）
    try:
        from zoneinfo import ZoneInfo

        return now.astimezone(ZoneInfo(time_zone)).hour
    except Exception:
        pass
    try:
        import pytz

        return now.astimezone(pytz.timezone(time_zone)).hour
    except Exception:
        return now.hour


def _normalize_hour(value: Any) -> int:
    # inf 时 int(float) 抛 OverflowError，旧代码只捕 Type/Value 会崩
    return _safe_int(value, 0) % 24


def _format_transfer_pause_window(settings: Optional[Dict[str, Any]] = None) -> str:
    settings = settings or _transfer_runtime_settings()
    return f"{_format_hour(settings.get('pauseStartHour'))}-{_format_hour(settings.get('pauseEndHour'))}"


def _format_hour(value: Any) -> str:
    return f"{_normalize_hour(value):02d}:00"


def _inspect_download_probe(
    response: httpx.Response, expected_size: int, phase: str, file_name: str = ""
) -> str:
    """返回 "ok" / "defer"（HEAD 阶段转 GET 复核）/ 错误说明。"""
    content_type = str(response.headers.get("content-type", "")).lower()
    content_length = _safe_int(
        str(response.headers.get("content-length", "0") or "0").strip(),
        0, min_value=0,
    )
    content_range = str(response.headers.get("content-range", ""))
    total_from_range = _parse_content_range_total(content_range)
    suffix = str(file_name or "").rsplit(".", 1)[-1].lower() if "." in str(file_name or "") else ""

    if phase == "HEAD" and not response.is_success:
        return "defer"
    if not response.is_success and response.status_code != 206:
        return f"115 直链预检返回 HTTP {response.status_code}"
    # 错误页检查不分大小：小文件同样要查 content-type（文件本身是 html/json/
    # xml 时按扩展名放行对应类型）
    error_page_type = ""
    if "html" in content_type and suffix not in ("html", "htm"):
        error_page_type = content_type
    elif "json" in content_type and suffix != "json":
        error_page_type = content_type
    elif "xml" in content_type and suffix not in ("xml", "nfo"):
        error_page_type = content_type
    if error_page_type:
        if phase == "HEAD":
            return "defer"
        return f"115 直链预检返回错误页（{error_page_type}）"
    if total_from_range and total_from_range > 0 and total_from_range != expected_size:
        if phase == "HEAD":
            return "defer"
        return f"115 直链预检大小不符：期望 {_format_bytes(expected_size)}，实际约 {_format_bytes(total_from_range)}"
    if phase == "HEAD" and content_length <= 0 and not total_from_range:
        # HEAD 没给大小信息，无法确认，转 GET 复核
        return "defer"
    if content_length > 0 and not content_range and content_length != expected_size:
        # HEAD 大小不符转 GET 复核（HEAD 头可能不准）；GET 仍不符才判失败。
        # Range 请求被忽略时 GET 返回整包，content-length 应等于期望大小。
        if phase == "HEAD":
            return "defer"
        if content_length < 1024 and expected_size > 1024 * 1024:
            return f"115 直链预检内容过小：{_format_bytes(content_length)}"
        return f"115 直链预检大小不符：期望 {_format_bytes(expected_size)}，实际约 {_format_bytes(content_length)}"
    return "ok"


def _parse_content_range_total(value: str) -> int:
    match = re.search(r"/(\d+)$", str(value or "").strip())
    if not match:
        return 0
    # 超长数字串 int() 有位数上限会抛 ValueError
    return _safe_int(match.group(1), 0, min_value=0)
