"""115→123 搬运管线（参照 tdr-123help 的主线重组）。

一次任务的执行被拆成六个阶段，每个阶段都会在任务日志里用大白话
说明"做了什么、进行到哪"，保证不懂技术的人也能看懂：

  1 解析   把 115 分享/本地目录展开成文件清单
  2 规划   每个目标 123 目录只列一次，先挑出已经存在、无需搬运的文件
  3 秒传   SHA1/MD5 秒传 + 断点恢复，能秒传的文件不用下载
  4 离线   秒传不了的取 115 直链，批量提交 123 离线下载
  5 等待   一个循环统一照看所有离线任务，以"列目录+大小比对"为完成依据
  6 收尾   汇总结果；按配置删除 115 源文件、清理空目录

与 tdr-123help 的差异（有意为之）：
- 撞 123 离线并发限制用有界指数退避（5/15/30/60 秒），不做 100 秒死等
- 秒传命中的 etag 记在本地 transfer_hash 表，不上报任何第三方服务器
- 保留本项目已有的多账号池、冷却换号、暂停窗口、断点恢复能力

本模块不 import TransferService，只通过构造传入的 service 对象回调
（保存任务、取配置、账号轮换等），避免循环依赖。
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple, Union
from urllib.parse import parse_qs, urlencode, urlparse

from .pan115_transfer import Pan115TransferClient
from .pan123 import Pan123OpenAPIClient

logger = logging.getLogger(__name__)

# 参照 tdr-123help：离线任务失败后自动重新提交的最大次数
TRANSFER_OFFLINE_RESUBMIT_MAX = 3
# 撞 123 "同时下载任务超出最大限制" 时的重试间隔（毫秒），有界指数退避
OFFLINE_SUBMIT_BACKOFF_MS = [5_000, 15_000, 30_000, 60_000]
# 等待超时但 123 说"任务还在下载"时，按剩余进度顺延等待的最大次数
#（每个文件终身计一次总数，重提后不重置，防止慢任务把队列无限拖住）
OFFLINE_WAIT_EXTEND_MAX = 2
# 逐文件流水凑满并发后被"堵住"时，隔多久检查一次有没有文件落地腾出位置
PIPELINE_CAPACITY_POLL_MS = 1_000

PAN123_OFFLINE_SUBMIT_NAME_MAX = int(__import__("os").environ.get("PAN123_OFFLINE_SUBMIT_NAME_MAX", "180"))
PAN123_OFFLINE_DISPLAY_PATH_MAX = int(__import__("os").environ.get("PAN123_OFFLINE_DISPLAY_PATH_MAX", "240"))
PAN123_PATH_PART_MAX = int(__import__("os").environ.get("PAN123_PATH_PART_MAX", "180"))
PAN123_FORBIDDEN_NAME_RE = re.compile(r'["\\/:*?|><]')


class TaskCancelled(Exception):
    """任务在运行期间被用户删除，静默退出即可。"""


# ---------------------------------------------------------------------------
# 任务日志：写入任务记录（后台任务详情页可见）并同步到全局日志
# ---------------------------------------------------------------------------
def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _add_task_log(task: Dict[str, Any], level: str, message: str) -> None:
    task.setdefault("logs", []).append({"time": _utc_now_iso(), "level": level, "message": message})
    task["logs"] = task["logs"][-200:]
    level_map = {"warn": "warning"}
    log_level = level_map.get(level, level)
    if log_level not in ("debug", "info", "warning", "error", "critical"):
        log_level = "info"
    getattr(logger, log_level)(
        message,
        extra={"scope": "transfer", "task_id": task.get("id"), "share_code": task.get("shareCode")},
    )


def _add_unique_task_log(task: Dict[str, Any], level: str, message: str) -> None:
    if any(log.get("message") == message for log in task.get("logs", [])):
        return
    _add_task_log(task, level, message)


# ---------------------------------------------------------------------------
# 文件名 / 路径工具
# ---------------------------------------------------------------------------
def _display_path(file: Dict[str, Any]) -> str:
    return "/".join([*file.get("path", []), file.get("name", "")])


def _format_bytes(bytes_val: Union[int, float]) -> str:
    value = max(0, float(bytes_val) or 0)
    if value < 1024:
        return f"{round(value)} B"
    if value < 1024 * 1024:
        return f"{(value / 1024):.1f} KB" if value < 10 * 1024 else f"{(value / 1024):.0f} KB"
    if value < 1024 * 1024 * 1024:
        return f"{(value / (1024 * 1024)):.1f} MB" if value < 10 * 1024 * 1024 else f"{(value / (1024 * 1024)):.0f} MB"
    return f"{(value / (1024 * 1024 * 1024)):.1f} GB"


def _format_elapsed(elapsed_ms: float) -> str:
    seconds = int(elapsed_ms / 1000)
    if seconds < 60:
        return f"{seconds} 秒"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} 分 {seconds} 秒"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes} 分"


def _build_pan123_path(path: List[str]) -> List[str]:
    return [part for part in (_build_pan123_path_part(part) for part in path) if part]


def _build_pan123_path_part(part: str) -> str:
    original = str(part or "").strip()
    if not original:
        return ""
    cleaned = _sanitize_pan123_file_name(original) or "目录"
    needs_safe_name = cleaned != original or _char_length(cleaned) > PAN123_PATH_PART_MAX
    if not needs_safe_name:
        return original
    suffix = f".p{_stable_short_hash(original)}"
    max_stem_length = max(1, PAN123_PATH_PART_MAX - _char_length(suffix))
    stem = _truncate_chars(cleaned, max_stem_length).rstrip(". ") or "目录"
    return f"{stem}{suffix}"


def _offline_candidate_names(file: Dict[str, Any]) -> List[str]:
    return list(dict.fromkeys([
        name for name in [file.get("name"), file.get("offlineSubmitName")]
        if name and str(name).strip()
    ]))


def _build_offline_submit_name(file: Dict[str, Any]) -> str:
    original = str(file.get("name") or "download").strip() or "download"
    display = _display_path(file)
    cleaned = _sanitize_pan123_file_name(original) or "download"
    needs_short_name = (
        cleaned != original
        or _char_length(cleaned) > PAN123_OFFLINE_SUBMIT_NAME_MAX
        or _char_length(display) > PAN123_OFFLINE_DISPLAY_PATH_MAX
    )
    if not needs_short_name:
        return original
    stem, ext = _split_file_name(cleaned)
    suffix = f".p{re.sub(r'[^A-Za-z0-9]', '', str(file.get('id') or int(datetime.now(timezone.utc).timestamp() * 1000)))[-10:]}"
    max_stem_length = max(16, PAN123_OFFLINE_SUBMIT_NAME_MAX - _char_length(ext) - _char_length(suffix))
    short_stem = _truncate_chars(stem or "download", max_stem_length).rstrip(". ") or "download"
    return f"{short_stem}{suffix}{ext}"


def _sanitize_pan123_file_name(name: str) -> str:
    return re.sub(r"\s+", " ", PAN123_FORBIDDEN_NAME_RE.sub(" ", str(name or ""))).strip(". ").strip()


def _split_file_name(name: str) -> Tuple[str, str]:
    index = name.rfind(".")
    if index <= 0 or index == len(name) - 1 or len(name) - index > 16:
        return name, ""
    return name[:index], name[index:]


def _truncate_chars(value: str, max_length: int) -> str:
    chars = list(value)
    return value if len(chars) <= max_length else "".join(chars[:max(1, max_length)])


def _char_length(value: str) -> int:
    return len(list(value))


def _stable_short_hash(value: str) -> str:
    hash_val = 2166136261
    for char in value:
        hash_val ^= ord(char)
        hash_val = (hash_val * 16777619) & 0xFFFFFFFF
    return format(hash_val, "x")[:8]


def _unique_dir_ids(values: List[str]) -> List[str]:
    return list(dict.fromkeys([str(value or "0") for value in values if value]))


def _file_key(file: Dict[str, Any]) -> str:
    return f"{'/'.join(file.get('path', []))}/{file.get('name')}:{file.get('size')}"


def _is_done_file(file: Dict[str, Any]) -> bool:
    return file.get("status") in ("success", "skipped")


def _merge_files(existing: List[Dict[str, Any]], incoming: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_key = {_file_key(file): file for file in existing}
    for file in incoming:
        key = _file_key(file)
        previous = by_key.get(key)
        if previous:
            by_key[key] = {
                **file,
                **previous,
                "path": file.get("path"),
                "name": file.get("name"),
                "size": file.get("size"),
                "sha1": file.get("sha1"),
            }
        else:
            by_key[key] = file
    return list(by_key.values())


def _is_missing_target_dir_error(error: Exception) -> bool:
    message = str(error)
    return bool(re.search(
        r"父级文件ID不存在|指定目录ID文件不存在|parent\s*(?:file\s*)?id.*(?:not\s*found|不存在)|directory\s*id.*(?:not\s*found|不存在)",
        message, re.I,
    ))


def _offline_wait_deadline_ms(configured_ms: int) -> int:
    """离线等待上限 = 轮询次数 × 轮询间隔，所有文件统一时长。

    不再按文件大小放宽：大文件单独给几小时会拖死整个排队队列（全局名额
    被在飞任务占着，一个慢件卡住全队不前进）。慢任务由超时后的"问一次
    123 状态"顺延机制兜底（OFFLINE_WAIT_EXTEND_MAX），卡住能及时暴露。
    """
    return max(1000, int(configured_ms or 0))


async def _delay(ms: int) -> None:
    await asyncio.sleep(ms / 1000)


# ---------------------------------------------------------------------------
# 115 本地盘任务标识（enqueue 与管线共用）
# ---------------------------------------------------------------------------
def _normalize_local_115_ref(path: str) -> str:
    value = str(path or "").strip()
    if not value or value == "0":
        return "/"
    explicit_cid = re.match(r"^(?:cid|id):\s*(\d+)$", value, re.IGNORECASE)
    if explicit_cid:
        return f"cid:{explicit_cid.group(1)}"
    if value.isdigit():
        return f"cid:{value}"
    return "/" + value.strip("/")


def _is_local_115_cid_ref(value: str) -> bool:
    return bool(re.match(r"^cid:\d+$", str(value or "").strip(), re.IGNORECASE))


def _local_115_cid_from_ref(value: str) -> str:
    match = re.match(r"^cid:(\d+)$", str(value or "").strip(), re.IGNORECASE)
    return match.group(1) if match else ""


def _local_115_task_title(path: str) -> str:
    normalized = _normalize_local_115_ref(path)
    if _is_local_115_cid_ref(normalized):
        return f"115 本地盘 CID {_local_115_cid_from_ref(normalized)}"
    if normalized == "/":
        return "115 本地盘"
    return normalized.rstrip("/").rsplit("/", 1)[-1] or "115 本地盘"


def _local_115_task_code(path: str) -> str:
    return f"local:{_normalize_local_115_ref(path).lower()}"


def _local_115_task_url(path: str) -> str:
    normalized = _normalize_local_115_ref(path)
    if _is_local_115_cid_ref(normalized):
        return f"115://local?{urlencode({'cid': _local_115_cid_from_ref(normalized)})}"
    return f"115://local?{urlencode({'path': normalized})}"


def _is_local_115_task(task: Dict[str, Any]) -> bool:
    share_code = str(task.get("shareCode") or "").lower()
    share_url = str(task.get("shareUrl") or "").lower()
    return share_code.startswith("local:") or share_url.startswith("115://local")


def _local_115_path_from_task(task: Dict[str, Any]) -> str:
    share_url = str(task.get("shareUrl") or "").strip()
    if share_url.lower().startswith("115://local"):
        try:
            parsed = urlparse(share_url)
            cid_value = (parse_qs(parsed.query).get("cid") or [""])[0]
            if cid_value:
                return _normalize_local_115_ref(f"cid:{cid_value}")
            path_value = (parse_qs(parsed.query).get("path") or [""])[0]
            if path_value:
                return _normalize_local_115_ref(path_value)
        except Exception:
            pass
    source_text = str(task.get("sourceText") or "").strip()
    if source_text:
        return _normalize_local_115_ref(source_text)
    share_code = str(task.get("shareCode") or "")
    if share_code.lower().startswith("local:"):
        return _normalize_local_115_ref(share_code[6:])
    return "/"


def _is_local_115_file(file: Dict[str, Any]) -> bool:
    return str(file.get("sourceType") or "").lower() == "115_local" or bool(file.get("pickCode") or file.get("pick_code"))


def _transfer_cookie_pool(config: Dict[str, Any]) -> List[Dict[str, str]]:
    values = [
        *(config.get("pan115Cookies", []) if isinstance(config.get("pan115Cookies"), list) else []),
        config.get("pan115Cookie", ""),
    ]
    lines = list(dict.fromkeys([
        line.strip()
        for value in values
        for line in re.split(r"\n\s*\n|[\r\n]+", str(value or ""))
        if line.strip()
    ]))
    result: List[Dict[str, str]] = []
    for index, line in enumerate(lines):
        split_index = line.find("|")
        if split_index > 0:
            name = line[:split_index].strip()
            cookie = line[split_index + 1:].strip()
            if name and cookie:
                result.append({"name": name, "cookie": cookie})
                continue
        result.append({"name": f"Cookie {index + 1}", "cookie": line})
    return result


# ---------------------------------------------------------------------------
# 123 目录缓存
# ---------------------------------------------------------------------------
class TransferDirCache:
    """任务级 123 目录缓存。

    规划阶段把每个目标目录真正只列一次；秒传/跳过判定读缓存，等待阶段
    强制刷新。大分享能把 O(N²) 次列目录降为常数次，避免触发 123 限流。
    """

    def __init__(self) -> None:
        self._path_ids: Dict[str, str] = {}
        self._listings: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._locks: Dict[str, asyncio.Lock] = {}
        self._registry_lock = asyncio.Lock()

    async def _lock_for(self, dir_id: str) -> asyncio.Lock:
        async with self._registry_lock:
            lock = self._locks.get(dir_id)
            if lock is None:
                lock = self._locks.setdefault(dir_id, asyncio.Lock())
            return lock

    async def resolve_dir(self, pan123: "Pan123OpenAPIClient", root_dir_id: str, path: List[str]) -> str:
        key = f"{root_dir_id}:{'/'.join(path)}"
        cached = self._path_ids.get(key)
        if cached:
            return cached
        dir_id = str(await pan123.ensure_path(root_dir_id, path))
        self._path_ids[key] = dir_id
        return dir_id

    async def list_dir(
        self, pan123: "Pan123OpenAPIClient", dir_id: str, force: bool = False
    ) -> Dict[str, Dict[str, Any]]:
        if not force:
            cached = self._listings.get(str(dir_id))
            if cached is not None:
                return cached
        async with await self._lock_for(str(dir_id)):
            if not force:
                cached = self._listings.get(str(dir_id))
                if cached is not None:
                    return cached
            files = await pan123.list_files(dir_id)
            listing = {
                str(file.get("filename") or file.get("name") or ""): file
                for file in files
                if file.get("filename") or file.get("name")
            }
            self._listings[str(dir_id)] = listing
            return listing

    def invalidate_dir(self, dir_id: Optional[str]) -> None:
        if dir_id:
            self._listings.pop(str(dir_id), None)

    async def find_same_file(
        self, pan123: "Pan123OpenAPIClient", dir_id: str, name: str, size: int, force: bool = False
    ) -> Optional[Dict[str, Any]]:
        listing = await self.list_dir(pan123, dir_id, force=force)
        file = listing.get(str(name))
        if file and int(file.get("type") or 0) != 1 and int(file.get("size") or 0) == int(size or 0):
            return file
        return None


# ---------------------------------------------------------------------------
# 离线下载条目（等待阶段的照看对象）
# ---------------------------------------------------------------------------
class OfflineItem:
    def __init__(
        self,
        file: Dict[str, Any],
        target_dir_id: str,
        target_root_id: str,
        before_ids: Optional[Dict[str, Set[int]]] = None,
        account: Optional[Dict[str, str]] = None,
    ) -> None:
        self.file = file
        self.target_dir_id = target_dir_id
        self.target_root_id = target_root_id
        self.before_ids = before_ids or {}
        self.account = account
        self.started_ms = time.monotonic() * 1000
        self.done = False
        self.failed = False
        # submitted=False 表示还在排队等空位，未真正提交到 123
        self.submitted = False
        # 是否占着一个「同时在 123 排队」的全局名额（提交前占位，终态归还）
        self.slot_held = False


# ---------------------------------------------------------------------------
# 批量离线管理器：滚动提交（阶段 4）+ 统一等待（阶段 5）
# ---------------------------------------------------------------------------
class OfflineDownloadManager:
    """参照 tdr-123help 的 DownloadManager：

    - 同时在 123 排队的离线任务最多 max_inflight 个（即后台"并发"配置，
      1-5 个）：先提交一批，完成一个自动补交排队中的下一个
    - 提交动作本身另有全局信号量限速；万一撞"同时下载的任务超出最大
      限制"按 5/15/30/60 秒退避重试（不做无限死等）
    - 等待：一个循环照看所有离线任务，不轮询 123 的离线进度接口
      （OpenAPI 侧该接口不稳定），完成与否以"列目标目录+大小比对"为准
    - 失败：等待超时自动重新提交（最多 3 次）；疑似错误页文件移入回收站
    """

    def __init__(self, pipeline: "TransferPipeline", max_inflight: int = 5) -> None:
        self.pipeline = pipeline
        self.max_inflight = max(1, max_inflight)
        self.items: List[OfflineItem] = []
        self.pending: List[OfflineItem] = []
        self._warned_suspicious_artifacts: Set[str] = set()
        # 逐文件流水：管线还在往里塞文件（True）时，等待循环不能提前收工
        self.feed_active = False
        self.supervisor_error: Optional[BaseException] = None
        self.supervisor_done = False
        # 新文件入队时叫醒等待循环（避免"暂无在飞文件"时空转）
        self._wakeup = asyncio.Event()
        # 有文件到终态时叫醒被"堵住"的流水线（腾出一个位置）
        self._capacity_event = asyncio.Event()
        # fill() 可能被多个 worker 和等待循环同时调用：取排队项/抢名额要串行
        self._fill_lock = asyncio.Lock()
        self._submitting = 0

    def queue(self, item: OfflineItem) -> None:
        """排入待提交队列（不立即提交）。"""
        self.items.append(item)
        self.pending.append(item)
        self._wakeup.set()

    def inflight_items(self) -> List[OfflineItem]:
        return [item for item in self.items if item.submitted and not item.done and not item.failed]

    def unresolved_count(self) -> int:
        return len([item for item in self.items if not item.done and not item.failed])

    async def fill(self) -> None:
        """用排队中的文件把进行中的离线任务补到并发上限。

        先抢到全局名额才取下一个文件，名额满立即返回，绝不等待：
        等待循环一旦停在补交上就没人在轮询落盘，在飞文件完成了也检测
        不到、名额永不释放，两个任务并发互抢名额会把彼此全部冻死。
        每轮轮询都会重试 fill，名额释放或调大"并发"后自然继续补交。
        """
        while True:
            async with self._fill_lock:
                if not self.pending:
                    return
                # 已提交 + 正在提交 + 断点占位都算在飞，别超并发
                if len(self.inflight_items()) + self._submitting >= self.max_inflight:
                    return
                if not await self.pipeline.service.try_acquire_offline_slot():
                    return
                item = self.pending.pop(0)
                item.slot_held = True
                self._submitting += 1
            try:
                await self.submit(item)
            finally:
                self._submitting -= 1

    async def _release_slot(self, item: OfflineItem) -> None:
        """归还全局离线名额（文件到终态或任务退出时；重复调用安全）。"""
        if not item.slot_held:
            return
        item.slot_held = False
        try:
            await self.pipeline.service.release_offline_slot()
        except Exception:
            pass

    async def release_all_slots(self) -> None:
        """任务退出（含取消/异常）时归还所有全局离线名额，防止泄漏。"""
        for item in self.items:
            await self._release_slot(item)

    # ------------------------------------------------------------------
    # 阶段 4：提交
    # ------------------------------------------------------------------
    async def submit(self, item: OfflineItem) -> None:
        service = self.pipeline.service
        task = self.pipeline.task
        file = item.file
        display = _display_path(file)
        target_dir_id = str(file.get("targetDirId") or "")
        if not target_dir_id.isdigit():
            # 单文件目录 ID 坏了只跳过这个文件：没拿到 115 直链、没建离线任务、不烧退避重试
            reason = f"123 目标目录 ID 不合法（{target_dir_id or '空'}），请到设置页检查「123 目标目录 ID」"
            file["status"] = "failed"
            file["error"] = reason
            file["finishedAt"] = _utc_now_iso()
            item.failed = True
            self._capacity_event.set()
            await self._release_slot(item)
            _add_task_log(task, "error", f"离线提交失败：{display}（{reason}）")
            return

        file["status"] = "running"
        file["startedAt"] = _utc_now_iso()
        file["error"] = None
        try:
            before_ids = await self.pipeline.snapshot_candidate_file_ids(self.pipeline.target_root_id, target_dir_id)
            item.before_ids = before_ids
            pan115 = Pan115TransferClient(item.account["cookie"] if item.account else "")
            download_url = await service._get_pan115_download_url(task, file, pan115, item.account)
            file["sourceUrl"] = download_url
            offline_submit_name = _build_offline_submit_name(file)
            file["offlineSubmitName"] = None if offline_submit_name == file["name"] else offline_submit_name
            file["offlineStatus"] = "submitting"
            file["offlineStatusText"] = "提交中"
            file["offlineProgress"] = 0
            file["method"] = "offline"
            # 先把"准备提交"落库：进程中途挂掉重启后不会重复建离线任务
            if not await self.pipeline._save_progress():
                raise TaskCancelled()

            # 全局「同时在 123 排队」名额已由 fill() 抢到后挂在 item.slot_held 上
            #（提交失败在下方 except 里归还）；这里直接建 123 离线任务。
            offline_task_id = await self._create_with_backoff(file, download_url)
            file["offlineTaskId"] = offline_task_id
            file["offlineStatus"] = "running"
            file["offlineStatusText"] = "离线中"
            file["offlineProgress"] = 0
            file["offlineResubmits"] = 0
            file["finishedAt"] = None
            if file.get("offlineSubmitName"):
                _add_task_log(task, "info", f"已提交 123 离线下载（用临时短名）：{display} #{offline_task_id}")
            else:
                _add_task_log(task, "info", f"已提交 123 离线下载：{display} #{offline_task_id}")
            if not await self.pipeline._save_progress():
                raise TaskCancelled()
            item.submitted = True
            # 等待计时从"真正提交"起算：排队等了几小时才轮到的文件，
            # 不能一进在飞就按入队时刻算超时
            item.started_ms = time.monotonic() * 1000
        except TaskCancelled:
            raise
        except Exception as error:
            file["status"] = "failed"
            if file.get("method") == "offline":
                file["offlineStatus"] = "failed"
                file["offlineStatusText"] = "失败"
            file["error"] = str(error)
            file["finishedAt"] = _utc_now_iso()
            item.failed = True
            self._capacity_event.set()
            await self._release_slot(item)
            _add_task_log(task, "error", f"离线提交失败：{display}（{error}）")

    async def _create_with_backoff(self, file: Dict[str, Any], download_url: str) -> int:
        pan123 = self.pipeline.pan123
        submit_name = file.get("offlineSubmitName") or file["name"]
        last_error: Optional[Exception] = None
        for attempt in range(len(OFFLINE_SUBMIT_BACKOFF_MS) + 1):
            target_dir_id = str(file.get("targetDirId") or "")
            try:
                async with self.pipeline.service._get_offline_submit_semaphore():
                    async with self.pipeline.service.offline_submit_pacing():
                        return await pan123.create_offline_download(download_url, target_dir_id, submit_name)
            except TaskCancelled:
                raise
            except Exception as error:
                if _is_missing_target_dir_error(error):
                    # 目标目录失效：重建目录后立即重试一次（不计入退避）
                    await self.pipeline.refresh_target_dir(file)
                    refreshed_dir = str(file.get("targetDirId") or "")
                    async with self.pipeline.service._get_offline_submit_semaphore():
                        async with self.pipeline.service.offline_submit_pacing():
                            return await pan123.create_offline_download(download_url, refreshed_dir, submit_name)
                last_error = error
                if attempt >= len(OFFLINE_SUBMIT_BACKOFF_MS):
                    break
                wait_ms = OFFLINE_SUBMIT_BACKOFF_MS[attempt]
                _add_task_log(
                    self.pipeline.task, "warn",
                    f"123 离线通道繁忙，{wait_ms // 1000} 秒后重试提交"
                    f"（第 {attempt + 1}/{len(OFFLINE_SUBMIT_BACKOFF_MS)} 次）：{_display_path(file)}（{error}）",
                )
                await _delay(wait_ms)
        raise last_error or RuntimeError("123 离线任务提交失败")

    # ------------------------------------------------------------------
    # 阶段 5：统一等待
    # ------------------------------------------------------------------
    async def wait_all(self) -> None:
        if not self.items and not self.feed_active:
            return
        service = self.pipeline.service
        task = self.pipeline.task
        pan123 = self.pipeline.pan123
        transfer_config = self.pipeline.config
        poll_ms = max(2000, int(transfer_config.get("offlinePollMs") or 5000))
        max_polls = max(1, int(transfer_config.get("offlineMaxPolls") or 240))
        # 心跳：不写日志，只用来定期回写任务、及时感知"任务被删除/取消"
        last_check_ms: Optional[float] = None

        await self.fill()
        while True:
            unresolved = self.unresolved_count()
            if unresolved == 0:
                if not self.feed_active:
                    break
                # 还有文件在陆续送来：先等新文件入队，别把等待循环提前收掉
                self._wakeup.clear()
                try:
                    await asyncio.wait_for(self._wakeup.wait(), timeout=min(poll_ms, 1000) / 1000)
                except asyncio.TimeoutError:
                    pass
                continue
            inflight = self.inflight_items()
            progressed = False
            for item in inflight:
                file = item.file
                candidate_names = _offline_candidate_names(file)
                # 完成判定（照 tdr-123help）：列目标目录，候选名 + 大小一致才算落盘。
                # 不轮询 123 离线进度接口——完成、失败都由落盘检测和超时兜底。
                created: Optional[Dict[str, Any]] = None
                try:
                    listing = await self.pipeline.dir_cache.list_dir(pan123, item.target_dir_id, force=True)
                    for candidate_name in candidate_names:
                        candidate = listing.get(candidate_name)
                        if (
                            candidate
                            and int(candidate.get("type") or 0) != 1
                            and int(candidate.get("size") or 0) == int(file.get("size", 0))
                        ):
                            created = candidate
                            break
                except Exception as error:
                    _add_unique_task_log(task, "warn", f"123 目标目录暂时查不动，本轮跳过（{error}）")
                if not created:
                    suspicious = await self._find_suspicious_artifact(item)
                    if suspicious:
                        await self._mark_failed(item, f"123 离线落盘了疑似错误页文件，已移入回收站：{suspicious}")
                        progressed = True
                        continue
                    created = await self.pipeline.recover_offline_file(
                        file, item.target_dir_id, item.target_root_id, item.before_ids
                    )
                if created:
                    # 单文件收尾（改名/学习表/删源）失败只重试认领这一个，不拖死整批等待
                    try:
                        await self._mark_done(item, created)
                    except TaskCancelled:
                        raise
                    except Exception as error:
                        _add_task_log(
                            task, "error",
                            f"下载完成但收尾失败，下一轮重试认领：{_display_path(file)}（{error}）",
                        )
                    progressed = True
                    continue

                deadline_ms = _offline_wait_deadline_ms(max_polls * poll_ms)
                if time.monotonic() * 1000 - item.started_ms < deadline_ms:
                    continue
                # 超时先问一次 123 离线任务本身的状态（只在超时这一刻问，不做轮询）：
                # 还在下载就顺延等待，别把慢任务盲目重提造成重复下载
                offline_status = await self._offline_status_once(pan123, file)
                if offline_status == "running" and int(file.get("offlineWaitExtends") or 0) < OFFLINE_WAIT_EXTEND_MAX:
                    file["offlineWaitExtends"] = int(file.get("offlineWaitExtends") or 0) + 1
                    item.started_ms = time.monotonic() * 1000
                    _add_task_log(
                        task, "info",
                        f"离线任务还在下载，继续等待（已顺延 {file['offlineWaitExtends']}/{OFFLINE_WAIT_EXTEND_MAX} 次）：{_display_path(file)}",
                    )
                    progressed = True
                    continue
                if offline_status == "done":
                    await self._mark_failed(
                        item,
                        "123 离线任务显示下载完成，但目标目录里一直没有出现对应文件（可能落在了别的目录）。"
                        "请到 123 网页版找到该文件移动到目标目录，重新运行任务即可自动认领",
                    )
                    progressed = True
                    continue
                # 任务失败或状态问不到：重新提交（直链重新取，旧直链大概率已过期）
                resubmits = int(file.get("offlineResubmits") or 0)
                if resubmits < TRANSFER_OFFLINE_RESUBMIT_MAX:
                    file["offlineResubmits"] = resubmits + 1
                    _add_task_log(
                        task, "warn",
                        f"等了很久还没落盘，重新获取直链后再自动提交一次离线任务"
                        f"（第 {resubmits + 1}/{TRANSFER_OFFLINE_RESUBMIT_MAX} 次）：{_display_path(file)}",
                    )
                    try:
                        download_url = await self._renew_source_url(item)
                        async with service._get_offline_submit_semaphore():
                            async with service.offline_submit_pacing():
                                new_task_id = await pan123.create_offline_download(
                                    download_url, item.target_dir_id,
                                    file.get("offlineSubmitName") or file["name"],
                                )
                    except TaskCancelled:
                        raise
                    except Exception as submit_error:
                        await self._mark_failed(item, f"超时后重新提交失败：{submit_error}")
                        progressed = True
                        continue
                    file["offlineTaskId"] = new_task_id
                    file["offlineStatus"] = "running"
                    file["offlineStatusText"] = "离线中"
                    file["offlineProgress"] = 0
                    item.started_ms = time.monotonic() * 1000
                    await service._save_transfer_task(task)
                    progressed = True
                else:
                    await self._mark_failed(
                        item,
                        f"等待 123 离线完成超时（已自动重新提交 {resubmits} 次）",
                    )
                    progressed = True

            # 有空位就补交排队中的文件（完成一个补一个）
            if self.pending:
                await self.fill()

            # 等待过程不写"进行中"心跳日志：默认 15 秒一轮的检查提示会把
            # 每个文件的成功/失败信息淹掉。这里只在落盘状态变化时存档，
            # 另外每 60 秒静默检查一次，保证"删除/取消任务"能及时生效。
            now_ms = time.monotonic() * 1000
            if progressed or last_check_ms is None or now_ms - last_check_ms >= 60_000:
                last_check_ms = now_ms
                if not await service._save_transfer_task(task):
                    raise TaskCancelled()
            await _delay(poll_ms)

    async def _offline_status_once(self, pan123: Pan123OpenAPIClient, file: Dict[str, Any]) -> Optional[str]:
        """超时那一刻问一次离线任务状态："running"=还在下载 / "done"=已完成 / "failed"=失败 / None=问不到。

        OpenAPI 的进度接口不稳定（可能报错、可能报不准），所以不做轮询、不作为
        完成依据，只在"等了很久还没落盘"时用它区分"慢"和"卡死"。
        """
        task_id = file.get("offlineTaskId")
        if not task_id:
            return None
        try:
            info = await pan123.get_offline_process(int(task_id))
            status = int(info.get("status") or 0)
        except Exception:
            return None
        if status == 1:
            return "running"
        if status == 2:
            return "done"
        if status == -1:
            return "failed"
        return None

    async def _renew_source_url(self, item: OfflineItem) -> str:
        """超时重提前重新取一次 115 直链：旧直链可能已过期，直接复用大概率白下。"""
        service = self.pipeline.service
        task = self.pipeline.task
        file = item.file
        try:
            pan115 = Pan115TransferClient(item.account["cookie"] if item.account else "")
            fresh = await service._get_pan115_download_url(task, file, pan115, item.account)
            if fresh:
                file["sourceUrl"] = fresh
                return fresh
        except TaskCancelled:
            raise
        except Exception as error:
            _add_task_log(
                task, "warn",
                f"重新获取 115 直链失败，改用上次地址重试：{_display_path(file)}（{error}）",
            )
        stale = str(file.get("sourceUrl") or "")
        if not stale:
            raise RuntimeError("没有可用的 115 直链")
        return stale

    async def _mark_done(self, item: OfflineItem, created: Dict[str, Any]) -> None:
        service = self.pipeline.service
        task = self.pipeline.task
        file = item.file
        self.pipeline.dir_cache.invalidate_dir(item.target_dir_id)
        created = await self._rename_if_needed(item, created)
        await service._remember_transfer_hash(file, created)
        file["status"] = "success"
        file["method"] = file.get("method") or "offline"
        file["pan123FileId"] = created.get("fileId")
        self.pipeline._remember_created_file(file.get("pan123FileId"))
        file["offlineStatus"] = "success"
        file["offlineStatusText"] = "成功"
        file["offlineProgress"] = 100
        file["finishedAt"] = _utc_now_iso()
        _add_task_log(
            task, "info",
            f"下载完成并核对大小一致：{_display_path(file)}（{_format_bytes(file.get('size', 0))}）",
        )
        deletion_task = await service._delete_115_source_after_success_if_needed(
            task, file, item.account or service._fallback_account()
        )
        if deletion_task:
            task.setdefault("_pendingPan115Deletions", []).append(deletion_task)
        item.done = True
        self._capacity_event.set()
        await self._release_slot(item)

    async def _mark_failed(self, item: OfflineItem, reason: str) -> None:
        file = item.file
        file["status"] = "failed"
        if file.get("method") == "offline":
            file["offlineStatus"] = "failed"
            file["offlineStatusText"] = "失败"
        file["error"] = reason
        file["finishedAt"] = _utc_now_iso()
        _add_task_log(self.pipeline.task, "error", f"下载失败：{_display_path(file)}（{reason}）")
        item.failed = True
        self._capacity_event.set()
        await self._release_slot(item)

    async def _rename_if_needed(self, item: OfflineItem, found: Dict[str, Any]) -> Dict[str, Any]:
        file = item.file
        filename = str(found.get("filename") or found.get("name") or "")
        if filename == file["name"]:
            return {**found, "filename": file["name"]}
        await self.pipeline.pan123.rename_file(found["fileId"], file["name"])
        _add_task_log(self.pipeline.task, "info", f"离线文件已改名回原名：{filename} -> {_display_path(file)}")
        return {**found, "filename": file["name"]}

    async def _find_suspicious_artifact(self, item: OfflineItem) -> Optional[str]:
        """识别"离线下到的是错误页"这类坏文件并移入回收站。"""
        task = self.pipeline.task
        file = item.file
        expected_size = int(file.get("size") or 0)
        if not math.isfinite(expected_size) or expected_size <= 1024 * 1024:
            return None
        candidate_names = _offline_candidate_names(file)
        existing_ids = item.before_ids.get(item.target_dir_id, set())
        try:
            files = await self.pipeline.pan123.list_files(item.target_dir_id)
        except Exception:
            return None
        for candidate in files:
            if candidate.get("type") == 1:
                continue
            if int(candidate.get("fileId") or candidate.get("id") or 0) in existing_ids:
                continue
            if candidate.get("filename") not in candidate_names:
                continue
            size = int(candidate.get("size") or 0)
            if size <= 0 or size >= expected_size or size > 1024 * 1024:
                continue
            key = f"{item.target_dir_id}:{candidate.get('fileId')}:{candidate.get('filename')}:{size}"
            if key in self._warned_suspicious_artifacts:
                continue
            self._warned_suspicious_artifacts.add(key)
            _add_task_log(
                task, "warn",
                f"发现疑似错误页文件：{_display_path(file)} -> {candidate.get('filename')}"
                f"（{_format_bytes(size)}），移入回收站",
            )
            try:
                await self.pipeline.pan123.trash_files([int(candidate.get("fileId") or candidate.get("id") or 0)])
            except Exception as error:
                logger.warning("疑似错误页文件移入回收站失败", extra={"error": str(error)})
            return f"{candidate.get('filename')}（{_format_bytes(size)}）"
        return None


# ---------------------------------------------------------------------------
# 六阶段管线
# ---------------------------------------------------------------------------
class TransferPipeline:
    def __init__(self, service: Any, task: Dict[str, Any], transfer_config: Dict[str, Any]) -> None:
        self.service = service
        self.task = task
        self.config = transfer_config
        self.dir_cache = TransferDirCache()
        self.pan123: Pan123OpenAPIClient = None  # type: ignore[assignment]
        self.target_root_id = str(transfer_config.get("targetDirId") or "0").strip() or "0"
        # 同时在 123 排队的离线任务上限 = 后台"并发"配置（1-5）
        self.offline = OfflineDownloadManager(self, service._max_offline_slots(transfer_config))
        self.started_ms = time.monotonic() * 1000
        self._last_save_ms = 0.0
        self._feed_done = False
        # 每个目标目录"开工前"的已有文件快照：边发现边搬时不能用实时列表判重，
        # 否则会把本次刚离线创建/落地的文件当成"已经存在"而误跳过。
        self._dir_baseline: Dict[str, Dict[str, Dict[str, Any]]] = {}
        # 本次任务自己刚落进 123 的文件 ID：判重时不能把它们当成"早就存在"
        self._created_file_ids: Set[int] = set()

    # ------------------------------------------------------------------
    async def run(self) -> None:
        task = self.task
        self.pan123 = await self.service._create_pan123_client()
        if _is_local_115_task(task):
            _add_task_log(task, "info", "开始搬运 115 本地盘目录")
        else:
            _add_task_log(task, "info", "开始搬运 115 分享")
        if not self.target_root_id.isdigit():
            # 设置页的"123 目标目录 ID"填了非数字（比如粘贴了文件夹名）：
            # 直接判停并说明，不进管线折腾出一堆难懂的报错
            _add_task_log(
                task, "error",
                f"123 目标目录 ID 配置不合法（当前值：{self.target_root_id}），应为纯数字 ID。"
                f"请到设置页「123 目标目录 ID」改成数字后重新运行",
            )
            task["status"] = "failed"
            task["finishedAt"] = _utc_now_iso()
            return

        try:
            await self.phase_stream()
        finally:
            # 任务结束（含取消/异常）归还所有全局离线名额，防止泄漏卡死后续任务
            await self.offline.release_all_slots()
        if not task.get("files"):
            return
        await self.phase_finalize()

    # ------------------------------------------------------------------
    # 阶段 1：边遍历边搬（发现一个文件就入队，秒传→离线立刻开跑）
    # ------------------------------------------------------------------
    async def phase_stream(self) -> None:
        """流式发现 + 逐文件搬运。

        分享/本地盘的目录遍历不再"等整棵树列完再开始"：每发现一个文件就丢进
        有界队列，N 个 worker 边取边搬（N = 后台「并发」1-5）。队列满或离线流程
        凑满 N 个时遍历自动停下等位置，超大数据量也不会一次性把文件全读进内存。
        秒传命中就地完成；没命中立刻取直链提交 123 离线。
        """
        task = self.task
        service = self.service
        max_inflight = self.offline.max_inflight
        accounts = service._filter_live_accounts(_transfer_cookie_pool(self.config))
        # 本地盘文件只存在于助手账号里，取直链不换号；分享任务轮询账号池
        fixed_account: Optional[Dict[str, str]] = None
        if _is_local_115_task(task):
            fixed_account = service._local_source_account_or_none()

        _add_task_log(
            task, "info",
            f"开始逐文件搬运：边列目录边搬，秒传命中即完成，未命中立刻提交离线，最多同时 {max_inflight} 个",
        )

        # 有界队列：遍历快于搬运时在这里被堵住（最多预取 2 倍并发）
        queue: "asyncio.Queue[Dict[str, Any]]" = asyncio.Queue(maxsize=max(2, max_inflight * 2))
        files_by_key: Dict[str, Dict[str, Any]] = {}
        queue_lock = asyncio.Lock()
        counters = {"reused": 0, "resumed": 0, "offline": 0, "skipped": 0}
        account_index = 0
        pending_old: List[Dict[str, Any]] = []

        for file in task.get("files") or []:
            files_by_key.setdefault(_file_key(file), file)
            if not _is_done_file(file):
                pending_old.append(file)

        async def accept(file: Dict[str, Any]) -> None:
            """遍历回调：去重后入队。队列满时这里 await，遍历随之后退（背压）。"""
            if self.offline.supervisor_error is not None:
                raise self.offline.supervisor_error
            if self.task["id"] in getattr(service, "_deleted_task_ids", set()):
                raise TaskCancelled()
            key = _file_key(file)
            async with queue_lock:
                existing = files_by_key.get(key)
                if existing is not None:
                    # 断点续跑时旧记录优先，只补齐之前缺的 sha1
                    if file.get("sha1") and not existing.get("sha1"):
                        existing["sha1"] = file["sha1"]
                    return
                files_by_key[key] = file
                task["files"].append(file)
                task["totalFiles"] = len(task["files"])
            await queue.put(file)

        async def wait_for_capacity() -> None:
            # 前面的文件还占着离线流程（排队/在飞）没落地：先堵住，不再吃下一个。
            # 落地/失败会 set 事件立刻叫醒；万一错过信号最多等一个轮询间隔。
            while self.offline.unresolved_count() >= max_inflight:
                if self.offline.supervisor_error is not None:
                    raise self.offline.supervisor_error
                if self.offline.supervisor_done:
                    return
                self.offline._capacity_event.clear()
                try:
                    await asyncio.wait_for(
                        self.offline._capacity_event.wait(),
                        timeout=PIPELINE_CAPACITY_POLL_MS / 1000,
                    )
                except asyncio.TimeoutError:
                    pass

        async def worker() -> None:
            nonlocal account_index
            while True:
                file = await queue.get()
                if file is None:
                    # 遍历结束后投递的收工标记
                    return
                try:
                    await wait_for_capacity()
                    if _is_done_file(file):
                        continue
                    if not await self._prepare_file(file):
                        counters["skipped"] += 1
                        if not await self._save_progress():
                            raise TaskCancelled()
                        continue
                    result = await self._reuse_one(file)
                    if result == "offline":
                        if fixed_account is not None:
                            account = fixed_account
                        elif accounts:
                            account = accounts[account_index % len(accounts)]
                            account_index += 1
                        else:
                            account = service._fallback_account()
                        self.offline.queue(OfflineItem(
                            file, str(file.get("targetDirId") or ""), self.target_root_id, None, account,
                        ))
                        # 立刻提交，不再攒到最后统一 submit；节奏由全局名额/节拍兜住
                        await self.offline.fill()
                    counters[result] = counters.get(result, 0) + 1
                    if not await self._save_progress():
                        raise TaskCancelled()
                finally:
                    queue.task_done()

        async def supervise() -> None:
            try:
                await self.offline.wait_all()
            except asyncio.CancelledError:
                # 主循环主动取消（别处先出错）：不覆盖真正的错误
                raise
            except BaseException as error:
                self.offline.supervisor_error = error
                pending = feed_holder.get("task")
                if pending is not None:
                    pending.cancel()
                raise
            finally:
                self.offline.supervisor_done = True

        async def discover_and_close() -> None:
            try:
                for file in pending_old:
                    await queue.put(file)
                await self._discover(accept)
            finally:
                self._feed_done = True
                # 遍历结束（正常或被取消）后给每个 worker 投一个收工标记；
                # 队列满时等 worker 腾位置，取消时这里会立刻抛出 CancelledError
                for _ in range(max_inflight):
                    while True:
                        try:
                            queue.put_nowait(None)
                            break
                        except asyncio.QueueFull:
                            await asyncio.sleep(0.05)

        self._feed_done = False
        self.offline.feed_active = True
        self.offline.supervisor_done = False
        self.offline.supervisor_error = None
        feed_holder: Dict[str, "asyncio.Task[Any]"] = {}
        feed = asyncio.create_task(discover_and_close())
        feed_holder["task"] = feed
        supervisor = asyncio.create_task(supervise())
        workers = [asyncio.create_task(worker()) for _ in range(max_inflight)]
        first_error: Optional[BaseException] = None
        try:
            pending_tasks: Set["asyncio.Task[Any]"] = {feed, *workers}
            while pending_tasks:
                # 每 1 秒回看一眼：等待循环（supervisor）出错时也要能立刻收掉
                # 已卡在队列/背压上的 worker，避免"没人再投收工标记"的死等
                done, pending_tasks = await asyncio.wait(
                    pending_tasks,
                    timeout=1.0,
                    return_when=asyncio.FIRST_EXCEPTION if first_error is None else asyncio.ALL_COMPLETED,
                )
                for finished in done:
                    if finished.cancelled():
                        continue
                    error = finished.exception()
                    if error is not None and first_error is None:
                        first_error = error
                        for rest in pending_tasks:
                            rest.cancel()
                if first_error is None and self.offline.supervisor_error is not None:
                    first_error = self.offline.supervisor_error
                    for rest in pending_tasks:
                        rest.cancel()
        finally:
            self.offline.feed_active = False
            self._feed_done = True
            # 叫醒等待循环：文件流结束后它不必再按 1 秒轮询确认
            self.offline._wakeup.set()

        if first_error is not None:
            for worker_task in workers:
                worker_task.cancel()
            supervisor.cancel()
            await asyncio.gather(feed, *workers, supervisor, return_exceptions=True)
            raise self.offline.supervisor_error or first_error

        # 等剩下在飞的离线文件全部落地（完成/失败）再收尾
        await supervisor

        if counters["reused"] or counters["resumed"] or counters["offline"] or counters["skipped"]:
            _add_task_log(
                task, "info",
                f"逐文件处理完成：秒传成功 {counters['reused']} 个，断点恢复 {counters['resumed']} 个，"
                f"已存在跳过 {counters['skipped']} 个，转入离线 {counters['offline']} 个",
            )

    async def _discover(self, on_file: Any) -> None:
        """遍历 115 分享 / 本地盘目录；每个文件通过 on_file 回调立刻进入搬运队列。"""
        task = self.task
        service = self.service
        is_local_task = _is_local_115_task(task)

        if is_local_task:
            local_path = _local_115_path_from_task(task)
            source_account = service._local_source_pan115_account()
            inspected = await service._inspect_pan115_local_path(
                task, local_path, source_account, self.config, on_file=on_file,
            )
            inspection = inspected["inspection"]
            task["title"] = inspection.get("title") or task.get("title")
            task["receiveCode"] = ""
            task["shareUrl"] = _local_115_task_url(str(inspection.get("local_path") or local_path))
            task["shareCode"] = _local_115_task_code(str(inspection.get("local_path") or local_path))
            task["rootCid"] = inspection.get("root_cid")
            task["localDirMap"] = inspection.get("dir_map", {})
            _add_task_log(task, "info", "开始搬运 115 本地盘目录")
        else:
            link = {
                "url": task["shareUrl"],
                "clean_url": task["shareUrl"],
                "share_code": task["shareCode"],
                "receive_code": task.get("receiveCode"),
            }
            accounts = service._filter_live_accounts(_transfer_cookie_pool(self.config), task)
            inspected = await service._inspect_pan115_share(
                task, link, accounts, self.config.get("pan115Cookie", ""), on_file=on_file,
            )
            inspection = inspected["inspection"]
            task["title"] = inspection.get("title") or task.get("title")
            task["receiveCode"] = inspection.get("receive_code") or task.get("receiveCode")

        total = len(task.get("files") or [])
        total_size = sum(int(f.get("size") or 0) for f in task.get("files") or [])
        if total:
            _add_task_log(
                task, "info",
                f"目录遍历完成：共发现 {total} 个文件，合计 {_format_bytes(total_size)}（遍历过程中已边发现边搬）",
            )
        else:
            _add_task_log(task, "warn", "目录遍历完成：没有发现可搬运的文件")
        if not await self._save_progress(force=True):
            raise TaskCancelled()

    async def _skip_existing(self, file: Dict[str, Any], existing: Dict[str, Any]) -> None:
        await self.service._remember_transfer_hash(file, existing)
        file["status"] = "skipped"
        file["method"] = "exists"
        file["pan123FileId"] = existing.get("fileId")
        file["finishedAt"] = _utc_now_iso()
        _add_task_log(self.task, "info", f"123 里已有同名同大小文件，跳过：{_display_path(file)}")
        deletion_task = await self.service._delete_115_source_after_success_if_needed(
            self.task, file, self.deletion_account()
        )
        if deletion_task:
            self.task.setdefault("_pendingPan115Deletions", []).append(deletion_task)

    def _remember_created_file(self, file_id: Any) -> None:
        try:
            value = int(file_id or 0)
        except (TypeError, ValueError):
            return
        if value:
            self._created_file_ids.add(value)

    def deletion_account(self) -> Dict[str, str]:
        """删 115 源文件只发生在本地盘任务上，固定用助手账号。"""
        if _is_local_115_task(self.task):
            account = self.service._local_source_account_or_none()
            if account:
                return account
        return self.service._fallback_account()

    async def _prepare_file(self, file: Dict[str, Any]) -> bool:
        """解析目标目录并做"同名同大小已存在"跳过判断；返回是否继续搬运。"""
        task = self.task
        target_path = _build_pan123_path(file.get("path", []))
        file["targetPath"] = target_path
        target_dir_id = await self.dir_cache.resolve_dir(self.pan123, self.target_root_id, target_path)
        file["targetDirId"] = target_dir_id
        baseline = self._dir_baseline.get(target_dir_id)
        if baseline is None:
            # 只在该目录第一次出现时列一次，作为整个任务的"已有文件"基线
            baseline = await self.dir_cache.list_dir(self.pan123, target_dir_id)
            self._dir_baseline[target_dir_id] = baseline
        existing = baseline.get(str(file.get("name") or ""))
        if existing:
            try:
                existing_id = int(existing.get("fileId") or 0)
            except (TypeError, ValueError):
                existing_id = 0
            if existing_id and existing_id in self._created_file_ids:
                # 同名同大小但就是本次任务自己刚落的文件：不能当成"已存在"跳过
                existing = None
        if existing and int(existing.get("type") or 0) != 1 and int(existing.get("size") or 0) == int(file.get("size") or 0):
            await self._skip_existing(file, existing)
            return False
        if existing and int(existing.get("type") or 0) != 1:
            _add_unique_task_log(
                task, "info",
                f"同名文件大小不同，将重新搬运：{_display_path(file)}",
            )
        return True

    # ------------------------------------------------------------------
    # 任务落库节流：文件越多间隔越长，避免大数据量下每搬一个文件就全量重写 JSON
    # ------------------------------------------------------------------
    def _save_interval_ms(self) -> int:
        count = len(self.task.get("files") or [])
        if count <= 300:
            return 0
        return min(10_000, max(1_000, count))

    async def _save_progress(self, force: bool = False) -> bool:
        if self.task["id"] in getattr(self.service, "_deleted_task_ids", set()):
            # 节流期间也要及时感知"任务被删除/取消"，别让大任务白跑
            return False
        now_ms = time.monotonic() * 1000
        if not force and now_ms - self._last_save_ms < self._save_interval_ms():
            return True
        self._last_save_ms = now_ms
        self.task["doneFiles"] = len([f for f in self.task.get("files") or [] if _is_done_file(f)])
        return await self.service._save_transfer_task(self.task)

    async def _reuse_one(self, file: Dict[str, Any]) -> str:
        """返回 'reused'（秒传/认领成功）| 'resumed'（恢复等待离线）| 'offline'（需提交离线）。"""
        task = self.task
        service = self.service
        display = _display_path(file)
        target_dir_id = str(file.get("targetDirId") or "")

        # 断点恢复：上次运行已经提交过离线任务
        had_offline_attempt = bool(file.get("offlineTaskId") or file.get("sourceUrl") or file.get("method") == "offline")
        if had_offline_attempt:
            recovered = await self.recover_offline_file(file, target_dir_id, self.target_root_id)
            if recovered:
                # 断点认领只按"同大小"匹配，不算内容验证：只写本地学习表
                await service._remember_transfer_hash(file, recovered)
                file["status"] = "success"
                file["method"] = "offline"
                file["pan123FileId"] = recovered.get("fileId")
                self._remember_created_file(file.get("pan123FileId"))
                file["finishedAt"] = _utc_now_iso()
                _add_task_log(task, "info", f"发现上次已离线完成，直接认领：{display}")
                deletion_task = await service._delete_115_source_after_success_if_needed(task, file, self.deletion_account())
                if deletion_task:
                    task.setdefault("_pendingPan115Deletions", []).append(deletion_task)
                return "reused"

            existing_offline_task = await self._find_offline_task_global(
                self.pan123, file.get("offlineTaskId"), _offline_candidate_names(file)
            )
            if not existing_offline_task:
                task_id_text = f" #{file.get('offlineTaskId')}" if file.get("offlineTaskId") else ""
                file["status"] = "failed"
                file["error"] = f"原 123 离线任务{task_id_text} 未找到，已停止自动重复添加；请确认离线列表后手动重试"
                file["finishedAt"] = _utc_now_iso()
                _add_task_log(task, "error", file["error"])
                return "reused"

            file["offlineTaskId"] = existing_offline_task["id"]
            _add_task_log(task, "info", f"继续等待上次未完成的 123 离线任务 #{existing_offline_task['id']}：{display}")
            resumed_item = OfflineItem(file, target_dir_id, self.target_root_id, None, self.deletion_account())
            resumed_item.submitted = True  # 断点恢复视为已提交，占用一个离线并发位
            self.offline.items.append(resumed_item)
            return "resumed"

        # SHA1 秒传
        if file.get("sha1"):
            for attempt in range(2):
                try:
                    reused_file_id = await self.pan123.sha1_reuse(target_dir_id, file["name"], file["sha1"], file.get("size", 0))
                    if reused_file_id:
                        self.dir_cache.invalidate_dir(target_dir_id)
                        created_file = await self.dir_cache.find_same_file(self.pan123, target_dir_id, file["name"], file.get("size", 0))
                        if created_file:
                            # 回查 123 侧 etag 记入学习表，供 123→115 反向搬运秒传使用。
                            # SHA1 秒传成功说明 123 已验证内容一致；但回查是按名字+大小找的，
                            await service._remember_transfer_hash(file, created_file)
                        file["status"] = "success"
                        file["method"] = "sha1_reuse"
                        file["pan123FileId"] = reused_file_id
                        self._remember_created_file(reused_file_id)
                        file["finishedAt"] = _utc_now_iso()
                        _add_task_log(task, "info", f"SHA1 秒传成功：{display}")
                        deletion_task = await service._delete_115_source_after_success_if_needed(task, file, self.deletion_account())
                        if deletion_task:
                            task.setdefault("_pendingPan115Deletions", []).append(deletion_task)
                        return "reused"
                    break
                except Exception as error:
                    if attempt == 0 and _is_missing_target_dir_error(error):
                        await self.refresh_target_dir(file)
                        continue
                    _add_task_log(task, "warn", f"SHA1 秒传出错，转离线下载：{display}（{error}）")
                    break

        # MD5 秒传（etag 只来自本地学习表；不查询、不回写任何远程库）
        rapid_etag = file.get("md5")
        if not rapid_etag and file.get("sha1"):
            cached_hash = service._store.get_transfer_hash(file["sha1"], file.get("size", 0))
            if cached_hash:
                rapid_etag = cached_hash.get("etag")
                file["md5"] = cached_hash.get("etag")
        if rapid_etag:
            for attempt in range(2):
                try:
                    reused_file_id = await self.pan123.md5_reuse(target_dir_id, file["name"], rapid_etag, file.get("size", 0))
                    if reused_file_id:
                        self.dir_cache.invalidate_dir(target_dir_id)
                        await service._remember_known_transfer_hash(file, rapid_etag)
                        file["status"] = "success"
                        file["method"] = "md5_reuse"
                        file["pan123FileId"] = reused_file_id
                        self._remember_created_file(reused_file_id)
                        file["finishedAt"] = _utc_now_iso()
                        _add_task_log(task, "info", f"MD5 秒传成功：{display}")
                        deletion_task = await service._delete_115_source_after_success_if_needed(task, file, self.deletion_account())
                        if deletion_task:
                            task.setdefault("_pendingPan115Deletions", []).append(deletion_task)
                        return "reused"
                    break
                except Exception as error:
                    if attempt == 0 and _is_missing_target_dir_error(error):
                        await self.refresh_target_dir(file)
                        continue
                    _add_task_log(task, "warn", f"MD5 秒传出错，转离线下载：{display}（{error}）")
                    break

        return "offline"

    # ------------------------------------------------------------------
    # 阶段 6：收尾
    # ------------------------------------------------------------------
    async def phase_finalize(self) -> None:
        task = self.task
        pending_deletions = task.get("_pendingPan115Deletions", [])
        if pending_deletions:
            await asyncio.gather(*pending_deletions, return_exceptions=True)
        if _is_local_115_task(task):
            account = self.service._local_source_account_or_none()
            if account:
                await self.service._cleanup_empty_local_folders(task, account)

        total = len(task.get("files", []))
        success = len([f for f in task["files"] if f.get("status") == "success"])
        skipped = len([f for f in task["files"] if f.get("status") == "skipped"])
        failed = len([f for f in task["files"] if f.get("status") == "failed"])
        elapsed_text = _format_elapsed(time.monotonic() * 1000 - self.started_ms)
        if failed:
            task["status"] = "failed" if failed == total else "partial"
            failed_names = [f.get("name") or "?" for f in task["files"] if f.get("status") == "failed"]
            preview = "、".join(str(name) for name in failed_names[:5]) + ("…" if len(failed_names) > 5 else "")
            _add_task_log(
                task, "warn",
                f"搬运完成（耗时 {elapsed_text}）：成功 {success}，跳过 {skipped}，失败 {failed}。失败文件：{preview}",
            )
        else:
            task["status"] = "success"
            _add_task_log(
                task, "info",
                f"搬运全部完成（耗时 {elapsed_text}）：成功 {success}，跳过 {skipped}，失败 0",
            )
        task["finishedAt"] = _utc_now_iso()

    # ------------------------------------------------------------------
    # 共用小工具
    # ------------------------------------------------------------------
    async def refresh_target_dir(self, file: Dict[str, Any]) -> None:
        previous_dir_id = str(file.get("targetDirId") or "")
        self.dir_cache.invalidate_dir(previous_dir_id)
        target_path = file.get("targetPath") or _build_pan123_path(file.get("path", []))
        new_dir_id = await self.pan123.ensure_path(self.target_root_id, target_path)
        self.dir_cache.invalidate_dir(new_dir_id)
        file["targetDirId"] = new_dir_id
        _add_task_log(
            self.task, "warn",
            f"目标目录失效，已重新创建：{previous_dir_id or '未知'} -> {new_dir_id}",
        )

    async def snapshot_candidate_file_ids(self, target_root_id: str, target_dir_id: str) -> Dict[str, Set[int]]:
        result: Dict[str, Set[int]] = {}
        for dir_id in _unique_dir_ids([target_dir_id, target_root_id or "0"]):
            try:
                files = await self.pan123.list_files(dir_id)
            except Exception:
                files = []
            result[dir_id] = {int(item.get("fileId") or item.get("id") or 0) for item in files if item.get("type") != 1}
        return result

    async def _find_offline_task_global(
        self, pan123: Pan123OpenAPIClient, task_id: Optional[int], filenames: List[str]
    ) -> Optional[Dict[str, Any]]:
        """断点恢复时在 123 离线列表里找已有任务（只查一次列表，不做进度轮询）。"""
        try:
            tasks = await pan123.list_offline_tasks()
        except Exception as error:
            # 列表暂时查不到时宁可按"任务还在"继续等（有超时兜底），不误判任务丢失
            _add_unique_task_log(self.task, "warn", f"123 离线列表暂时查不到，先按任务仍在处理（{error}）")
            return {"id": task_id or 0, "name": filenames[0] if filenames else ""}
        if not tasks:
            # OpenAPI 客户端没有离线列表接口（恒为空列表）：查不到不等于任务没了。
            # 宁可按"任务仍在"继续等（超时兜底会有限重提），不在这里把文件判死
            return {"id": task_id or 0, "name": filenames[0] if filenames else ""}
        for item in tasks:
            if item.get("id") == task_id:
                return item
        for item in tasks:
            if item.get("name") in filenames:
                return item
        return None

    async def recover_offline_file(
        self,
        file: Dict[str, Any],
        target_dir_id: str,
        target_root_id: str,
        exclude_by_dir: Optional[Dict[str, Set[int]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """断点恢复：在目标目录/根目录里找同大小文件，找到就挪回来改名。"""
        exclude_by_dir = exclude_by_dir or {}
        locations = [
            {"dirId": dir_id, "shouldMove": dir_id != target_dir_id}
            for dir_id in _unique_dir_ids([target_dir_id, target_root_id or "0"])
        ]
        for location in locations:
            try:
                found = await self.pan123.find_file_by_size(
                    location["dirId"], file.get("size", 0),
                    exclude_name=file["name"] if location["dirId"] == target_dir_id else None,
                    exclude_file_ids=exclude_by_dir.get(location["dirId"]),
                )
            except Exception:
                continue
            if not found:
                continue
            if location["shouldMove"]:
                await self.pan123.move_files([found["fileId"]], target_dir_id)
            if found.get("filename") != file["name"]:
                await self.pan123.rename_file(found["fileId"], file["name"])
            action = "发现已离线同大小文件并移动改名" if location["shouldMove"] else "发现已离线同大小文件并重命名"
            _add_task_log(self.task, "info", f"{action}：{found.get('filename')} -> {_display_path(file)}")
            return {**found, "filename": file["name"]}
        return None


def _is_final_pipeline_status(task: Dict[str, Any]) -> bool:
    return task.get("status") in ("success", "partial", "failed")
