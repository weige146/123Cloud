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
import inspect
import logging
import math
import random
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple, Union
from urllib.parse import parse_qs, urlencode, urlparse

from .netproxy import format_error
from .pan115_transfer import Pan115CooldownPending, Pan115TransferClient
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
# 收尾（改名/学哈希/删源登记）失败的重试上限：超限判文件失败，不无限重试拖死整批
TRANSFER_FINALIZE_MAX_ATTEMPTS = 5
# 超时但 123 说"还在下载"时顺延的硬上限（每个顺延是一个完整等待周期）；
# 到顶判失败但绝不重提，避免与仍在运行的旧任务重复下载
OFFLINE_WAIT_EXTEND_HARD_MAX = 10
# 状态问不到（可能还在跑）时重提前的退避（毫秒），按已重提次数递增
OFFLINE_RESUBMIT_BACKOFF_MS = [15_000, 30_000, 60_000]
# 取 115 直链不在管线层设总超时：单次真实请求已有 30 秒尝试超时
# （PAN115_DOWNLOAD_ATTEMPT_TIMEOUT_MS），重试次数与风控冷却轮次也都有
# 上限，总时长天然有界。曾在此包 600 秒总超时，风控冷却+多文件排队
# 等待被算进去，文件还没轮到真正取直链就集体超时失败（2026-12-22
# 实测）；排队/冷却等待不计入取直链超时是既定原则。
# 排队等全局名额的上限默认值（可被配置 offlinePendingTimeoutMs 覆盖）：
# 超限判失败（从未提交到 123，重跑安全），避免名额被占时无限挂起
OFFLINE_PENDING_TIMEOUT_MS = 2 * 60 * 60 * 1000
# 准备好直链后等全局名额超过此时长，提交前重新取一次直链（防直链 TTL 过期）
OFFLINE_SLOT_WAIT_RENEW_URL_MS = 5 * 60 * 1000
# 离线状态稀疏轮询间隔：在飞超过 1 分钟后每 60-120 秒问一次，
# 提前发现 failed 并重提，不必等完整等待超时
OFFLINE_STATUS_PROBE_MIN_MS = 60_000
OFFLINE_STATUS_PROBE_MAX_MS = 120_000
# 同一离线任务状态查询的缓存时长（疑似错误页/大小认领/稀疏轮询共用）
OFFLINE_STATUS_CACHE_MS = 45_000
# 轮询列目录自适应：同一目录两次强制列目录的最小间隔（+抖动），
# 完成检测最多延迟十几秒，换取列目录次数减半以上、防 123 限流
OFFLINE_LIST_MIN_INTERVAL_MS = 10_000
# 根目录（离线偶尔落错的兜底位置）列表缓存时长：根目录降频
OFFLINE_ROOT_LIST_CACHE_MS = 45_000
# 提交前目录快照缓存：目标目录（以及非兜底根目录）短 TTL，避免同一目录连续提交反复 list_files
OFFLINE_DIR_SNAPSHOT_CACHE_MS = 15_000
# 提交后宽限：刚提交的文件不可能瞬间落盘，宽限内不列目录查它
OFFLINE_SUBMIT_LIST_GRACE_MS = 10_000
# 无任何进展（无完成/失败/新提交）超过此时长打一条停滞告警，之后每 10 分钟一条
OFFLINE_STALL_WARN_MS = 10 * 60 * 1000
# taskId 未知观察上限：任务可能已在 123 侧创建但 ID 没落库时，只观察
# 落盘这么久（从提交意图时刻起算，重启不重置）就退避重提，不等满
# 整个离线等待窗口（配置可达 1 小时以上）；观察态也不占全局名额、
# 不挡新文件提交，否则一批未知文件能把名额占满、整队干等
OFFLINE_UNKNOWN_OBSERVE_MS = 10 * 60 * 1000
# 秒传负缓存时长：同一 sha1/etag 秒传未命中后，时长内同哈希文件不再重复试
RAPID_NEGATIVE_CACHE_MS = 10 * 60 * 1000
# 各类任务级缓存/登记表的上限，防超大任务内存无界增长
TRANSFER_CACHE_MAX_ENTRIES = 4096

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


def _rename_target_name(file: Dict[str, Any]) -> str:
    """改名回原名时用的目标名：原名含 123 禁用字符/超长时改用清洗后的名字，
    否则 rename 必然失败、收尾无限重试。正常名字原样返回。"""
    original = str(file.get("name") or "download")
    if not PAN123_FORBIDDEN_NAME_RE.search(original) and _char_length(original) <= PAN123_OFFLINE_SUBMIT_NAME_MAX:
        return original
    cleaned = _sanitize_pan123_file_name(original) or "download"
    stem, ext = _split_file_name(cleaned)
    max_stem = max(16, PAN123_OFFLINE_SUBMIT_NAME_MAX - _char_length(ext))
    return f"{_truncate_chars(stem or 'download', max_stem).rstrip('. ') or 'download'}{ext}"


def _candidate_etag(candidate: Dict[str, Any]) -> str:
    return str(candidate.get("etag") or candidate.get("md5") or "").strip().lower()


def _etag_matches(file: Dict[str, Any], candidate: Dict[str, Any]) -> bool:
    known = str(file.get("md5") or "").strip().lower()
    return bool(known) and known == _candidate_etag(candidate)


def _etag_conflicts(file: Dict[str, Any], candidate: Dict[str, Any]) -> bool:
    """双方 etag 都已知且不一致：同名同大小也不是同一内容，不能认领/跳过。"""
    known = str(file.get("md5") or "").strip().lower()
    actual = _candidate_etag(candidate)
    return bool(known and actual and known != actual)


def _candidate_id(candidate: Dict[str, Any]) -> int:
    try:
        return int(candidate.get("fileId") or candidate.get("id") or 0)
    except (TypeError, ValueError):
        return 0


def _normalized_stem(name: str) -> str:
    stem, _ext = _split_file_name(str(name or ""))
    # 去掉 123 撞名时常见的 " (1)" / " - 副本" / 本管线的 .pXXXX 消歧后缀
    stem = re.sub(r"\s*\(\d+\)\s*$", "", stem)
    stem = re.sub(r"\s*-\s*(副本|copy)\s*$", "", stem, flags=re.I)
    stem = re.sub(r"\.p[0-9a-zA-Z]{4,10}$", "", stem)
    return re.sub(r"\s+", " ", stem).strip().lower()


def _name_related(candidate_name: str, file: Dict[str, Any]) -> bool:
    """候选文件名与源文件是否"名字相关"（同扩展名且主干互为前后缀/相等）。

    大小-only 认领的放宽条件之一：123 离线偶尔改名落盘（截断/加后缀），
    名字相关+提交后新建+同大小，误认概率远低于纯大小撞车。
    """
    candidate = str(candidate_name or "")
    if not candidate:
        return False
    _c_stem, candidate_ext = _split_file_name(candidate)
    candidate_norm = _normalized_stem(candidate)
    if len(candidate_norm) < 4:
        return False
    for known in _offline_candidate_names(file) + [_rename_target_name(file)]:
        _k_stem, known_ext = _split_file_name(str(known))
        if candidate_ext.lower() != known_ext.lower():
            continue
        known_norm = _normalized_stem(str(known))
        if len(known_norm) < 4:
            continue
        if candidate_norm == known_norm:
            return True
        shorter, longer = sorted((candidate_norm, known_norm), key=len)
        if len(shorter) >= 8 and (longer.startswith(shorter) or longer.endswith(shorter)):
            return True
    return False


def _is_ambiguous_create_error(error: Exception) -> bool:
    """建离线任务时连接层错误：请求可能已在 123 侧生效，只是响应丢了。

    这类错误不能按"提交失败"处理（恢复时会重复建任务），要转入
    taskId 未知的观察等待，靠落盘认领收尾。
    """
    return bool(re.search(
        r"timeout|timed?\s*out|connect|connection|reset|eof|broken\s*pipe|"
        r"network|temporarily|超时|连接|网络",
        str(error), re.I,
    ))


def _parse_iso_epoch_ms(value: Any) -> Optional[float]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp() * 1000


def _is_rate_limit_error(error: Exception) -> bool:
    """只有并发/限流类错误才值得退避重试；永久错误（参数/权限/链接失效）立即失败。"""
    return bool(re.search(
        r"同时下载|最大限制|并发|限流|过于频繁|稍后再试|too\s*many|rate.?limit|\b429\b|maximum.*(?:task|download)|limit\s*exceeded",
        str(error), re.I,
    ))


async def _close_client_quietly(client: Any) -> None:
    if client is None:
        return
    try:
        close = getattr(client, "close", None) or getattr(client, "aclose", None)
        if close is not None:
            await close()
    except Exception:
        pass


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


def _legacy_file_key(file: Dict[str, Any]) -> str:
    return f"{'/'.join(file.get('path', []))}/{file.get('name')}:{file.get('size')}"


def _file_source_id(file: Dict[str, Any]) -> str:
    return str(file.get("id") or file.get("localFileId") or "").strip()


def _file_key(file: Dict[str, Any]) -> str:
    # 带源文件 ID：同目录同名同大小但 ID 不同的文件不能被去重合并掉
    source_id = _file_source_id(file)
    legacy = _legacy_file_key(file)
    return f"{source_id}|{legacy}" if source_id else legacy


def _is_done_file(file: Dict[str, Any]) -> bool:
    return file.get("status") in ("success", "skipped")


async def _try_acquire_offline_slot(service: Any, waiter: Any = None) -> bool:
    """调用 service.try_acquire_offline_slot；兼容只有无参签名的旧替身。

    真实 TransferService 支持 waiter 令牌（FIFO 公平队列），此处用签名探测
    决定是否传 waiter，不吞真实方法内部抛出的业务异常。
    """
    fn = service.try_acquire_offline_slot
    try:
        params = inspect.signature(fn).parameters
        accepts_waiter = "waiter" in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        accepts_waiter = True
    if accepts_waiter:
        return await fn(waiter=waiter)
    return await fn()


def _merge_files(existing: List[Dict[str, Any]], incoming: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_key: Dict[str, Dict[str, Any]] = {}
    for file in existing:
        key = _file_key(file)
        previous = by_key.get(key)
        if previous is None or (_is_done_file(file) and not _is_done_file(previous)):
            # 旧记录里同键重复时保留已完成的那条，不被未完成记录顶掉
            by_key[key] = file
    by_legacy: Dict[str, Dict[str, Any]] = {}
    for file in existing:
        by_legacy.setdefault(_legacy_file_key(file), file)
    for file in incoming:
        key = _file_key(file)
        previous = by_key.get(key)
        if previous is None:
            # 旧记录可能没存源 ID：仅当任一侧无 ID（或 ID 相同）时才按旧键合并，
            # ID 不同说明是同名同大小的两个文件，必须分开保留
            legacy_previous = by_legacy.get(_legacy_file_key(file))
            if legacy_previous is not None:
                old_id, new_id = _file_source_id(legacy_previous), _file_source_id(file)
                if not old_id or not new_id or old_id == new_id:
                    previous = legacy_previous
                    key = _file_key(legacy_previous)
        if previous:
            # 新遍历的字段只在非空时覆盖旧记录：incoming 缺 sha1/md5/源 ID
            # 时绝不能把旧记录已学到的哈希冲掉（否则秒传/认领全部失效）
            merged = {
                **file,
                **previous,
                "path": file.get("path") if file.get("path") is not None else previous.get("path"),
                "name": file.get("name") or previous.get("name"),
                "size": file.get("size") if file.get("size") is not None else previous.get("size"),
                "sha1": file.get("sha1") or previous.get("sha1"),
                "md5": file.get("md5") or previous.get("md5"),
                "id": file.get("id") or previous.get("id"),
                "localFileId": file.get("localFileId") or previous.get("localFileId"),
                "pickCode": file.get("pickCode") or previous.get("pickCode"),
            }
            by_key[key] = merged
            by_key[_file_key(file)] = merged
            by_legacy[_legacy_file_key(file)] = merged
        else:
            by_key[key] = file
            by_legacy.setdefault(_legacy_file_key(file), file)
    result: List[Dict[str, Any]] = []
    seen_ids: Set[int] = set()
    for file in by_key.values():
        if id(file) not in seen_ids:
            seen_ids.add(id(file))
            result.append(file)
    return result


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
        # 同名多文件（不同 ID/大小）不能在 dict 里折叠成一个：保留完整列表，
        # find_same_file/基线判定在完整列表里按大小/etag 挑
        self._listings_all: Dict[str, List[Dict[str, Any]]] = {}
        self._listing_ms: Dict[str, float] = {}
        # 代际计数：invalidate 后，在途的旧列目录结果不得回填缓存
        self._dir_gen: Dict[str, int] = {}
        self._path_gen: Dict[str, int] = {}
        self._locks: Dict[str, asyncio.Lock] = {}
        self._registry_lock = asyncio.Lock()

    async def _lock_for(self, dir_id: str) -> asyncio.Lock:
        async with self._registry_lock:
            lock = self._locks.get(dir_id)
            if lock is None:
                if len(self._locks) >= TRANSFER_CACHE_MAX_ENTRIES:
                    # 只清没被占用的锁，防超大任务锁表无界增长
                    for key in [k for k, v in self._locks.items() if not v.locked()][:512]:
                        self._locks.pop(key, None)
                lock = self._locks.setdefault(dir_id, asyncio.Lock())
            return lock

    async def resolve_dir(self, pan123: "Pan123OpenAPIClient", root_dir_id: str, path: List[str]) -> str:
        key = f"{root_dir_id}:{'/'.join(path)}"
        cached = self._path_ids.get(key)
        if cached:
            return cached
        # 同一路径并发解析要串行，避免多个 worker 同时 ensure_path 建出重复目录
        async with await self._lock_for(f"path:{key}"):
            cached = self._path_ids.get(key)
            if cached:
                return cached
            gen = self._path_gen.get(key, 0)
            dir_id = str(await pan123.ensure_path(root_dir_id, path))
            if self._path_gen.get(key, 0) == gen:
                self._path_ids[key] = dir_id
            return dir_id

    def set_path_id(self, root_dir_id: str, path: List[str], dir_id: str) -> None:
        """目录失效重建后同步路径缓存，避免后续 resolve_dir 拿到旧目录 ID。"""
        key = f"{root_dir_id}:{'/'.join(path)}"
        self._path_gen[key] = self._path_gen.get(key, 0) + 1
        self._path_ids[key] = str(dir_id)

    def invalidate_path(self, root_dir_id: str, path: List[str]) -> None:
        key = f"{root_dir_id}:{'/'.join(path)}"
        self._path_gen[key] = self._path_gen.get(key, 0) + 1
        self._path_ids.pop(key, None)

    async def list_dir(
        self, pan123: "Pan123OpenAPIClient", dir_id: str, force: bool = False,
        max_age_ms: float = 0,
    ) -> Dict[str, Dict[str, Any]]:
        """列目录（按名索引）。force 时若缓存年龄 <= max_age_ms 仍复用，
        避免多个 worker/轮次在同一瞬间重复强制列同一目录。"""
        dir_key = str(dir_id)
        if not force or max_age_ms > 0:
            cached = self._listings.get(dir_key)
            if cached is not None and (
                not force or time.monotonic() * 1000 - self._listing_ms.get(dir_key, 0) <= max_age_ms
            ):
                return cached
        async with await self._lock_for(dir_key):
            cached = self._listings.get(dir_key)
            if cached is not None and (
                not force
                or (max_age_ms > 0 and time.monotonic() * 1000 - self._listing_ms.get(dir_key, 0) <= max_age_ms)
            ):
                return cached
            gen = self._dir_gen.get(dir_key, 0)
            files = await pan123.list_files(dir_id)
            listing: Dict[str, Dict[str, Any]] = {}
            for file in files:
                name = str(file.get("filename") or file.get("name") or "")
                if name and name not in listing:
                    listing[name] = file
            if self._dir_gen.get(dir_key, 0) == gen:
                if len(self._listings) >= TRANSFER_CACHE_MAX_ENTRIES and dir_key not in self._listings:
                    oldest = min(self._listing_ms, key=lambda k: self._listing_ms[k], default=None)
                    if oldest is not None:
                        self.invalidate_dir(oldest)
                self._listings[dir_key] = listing
                self._listings_all[dir_key] = list(files)
                self._listing_ms[dir_key] = time.monotonic() * 1000
            return listing

    def listing_all(self, dir_id: str) -> Optional[List[Dict[str, Any]]]:
        """已缓存目录的完整文件列表（含同名多文件）；未缓存返回 None。"""
        files = self._listings_all.get(str(dir_id))
        return list(files) if files is not None else None

    def listing_age_ms(self, dir_id: str) -> Optional[float]:
        listed_ms = self._listing_ms.get(str(dir_id))
        return None if listed_ms is None else time.monotonic() * 1000 - listed_ms

    def invalidate_dir(self, dir_id: Optional[str]) -> None:
        if dir_id:
            dir_key = str(dir_id)
            self._dir_gen[dir_key] = self._dir_gen.get(dir_key, 0) + 1
            self._listings.pop(dir_key, None)
            self._listings_all.pop(dir_key, None)
            self._listing_ms.pop(dir_key, None)

    async def find_same_file(
        self, pan123: "Pan123OpenAPIClient", dir_id: str, name: str, size: int, force: bool = False,
        expected_etag: str = "",
    ) -> Optional[Dict[str, Any]]:
        listing = await self.list_dir(pan123, dir_id, force=force)
        # 在完整列表里找：同名多文件时逐个比大小/etag，不被 dict 折叠误判
        #（列目录期间被 invalidate 时完整列表未回填，退回按名索引）
        candidates = self._listings_all.get(str(dir_id)) or list(listing.values())
        for file in candidates:
            if str(file.get("filename") or file.get("name") or "") != str(name):
                continue
            if int(file.get("type") or 0) == 1 or int(file.get("size") or 0) != int(size or 0):
                continue
            actual = _candidate_etag(file)
            if expected_etag and actual and actual != str(expected_etag).lower():
                continue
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
        before_ids: Optional[Dict[str, Optional[Set[int]]]] = None,
        account: Optional[Dict[str, str]] = None,
    ) -> None:
        self.file = file
        self.target_dir_id = target_dir_id
        self.target_root_id = target_root_id
        self.before_ids = before_ids or {}
        self.account = account
        self.started_ms = time.monotonic() * 1000
        # 入队时刻（排队截止判定）与真正提交时刻（提交后列目录宽限）
        self.queued_ms = self.started_ms
        self.submitted_ms = 0.0
        self.done = False
        self.failed = False
        # submitted=False 表示还在排队等空位，未真正提交到 123
        self.submitted = False
        # 正在后台准备/提交（fill 派发化后由独立任务执行，不阻塞等待循环）
        self.submitting = False
        # taskId 未知观察态：离线任务可能已在 123 侧创建但 ID 没落库，
        # 靠落盘认领收尾，绝不立即重复提交
        self.task_id_unknown = False
        # 是否占着一个「同时在 123 排队」的全局名额（提交前占位，终态归还）
        self.slot_held = False
        # 断点恢复的已提交任务没抢到全局名额时为 True：等待循环里补抢，
        # 补抢成功前不提交新文件，避免全局并发被恢复任务顶破
        self.needs_slot = False
        # 收尾失败重试计数（改名/认领等）：只计连续失败，超限判失败
        self.finalize_attempts = 0
        self.finalize_stage = ""
        self.finalize_last_ms = 0.0
        # 离线状态稀疏轮询的下次时刻（60-120 秒随机间隔，错峰防齐射）
        self.next_status_probe_ms = 0.0
        self.last_status_probe: Optional[str] = None
        self.pending_warned_ms = 0.0
        # 疑似错误页候选的稳定性记录：fileId -> (size, 连续同大小次数)
        self.suspicious_seen: Dict[int, Tuple[int, int]] = {}
        self.suspicious_status_checked_ms = 0.0
        self.suspicious_status: Optional[str] = None
        # 状态问不到时重提的退避截止时刻（monotonic ms）
        self.resubmit_not_before_ms = 0.0
        # 重提在后台任务里跑，防同一文件重复派发重提
        self.resubmitting = False
        self.resubmit_task: Optional["asyncio.Task[Any]"] = None
        # 115 取直链风控冷却 park：不占提交位/不占名额，到期回 pending 重新派发
        self.parked = False
        self.parked_until_ms = 0.0
        # 全局离线名额 FIFO 排队令牌（拿到名额或离队后清空）
        self.slot_waiter: Optional[object] = None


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
        # 115 风控冷却期间 park 的文件：不占本地并发位/全局名额，到期回 pending
        self._parked: List[OfflineItem] = []
        self._resubmit_tasks: Set["asyncio.Task[Any]"] = set()
        # 终态序号：等待循环据此判断本轮是否需 force 全量落库
        self._terminal_seq = 0
        self._warned_suspicious_artifacts: Set[str] = set()
        # 逐文件流水：管线还在往里塞文件（True）时，等待循环不能提前收工
        self.feed_active = False
        self.supervisor_error: Optional[BaseException] = None
        self.supervisor_done = False
        # 新文件入队时叫醒等待循环（避免"暂无在飞文件"时空转）
        self._wakeup = asyncio.Event()
        # 有文件到终态时叫醒被"堵住"的流水线（腾出一个位置）
        self._capacity_event = asyncio.Event()
        # fill() 可能被多个 worker 和等待循环同时调用：取排队项要串行
        self._fill_lock = asyncio.Lock()
        self._submitting = 0
        self._pending_warned_at = 0
        # fill 派发化：提交在后台任务里跑（取直链/等名额/退避都不阻塞
        # 等待循环轮询落盘，也不阻塞 worker）；这里登记以便退出时取消
        self._submit_tasks: Set["asyncio.Task[Any]"] = set()
        self._fill_error: Optional[BaseException] = None
        # 停滞告警：最近一次有进展（提交/完成/失败）的时刻
        self._last_progress_ms = time.monotonic() * 1000
        self._stall_warned_ms = 0.0
        # 根目录列表缓存（降频）：(时刻, 文件列表)
        self._root_list_cache: Optional[Tuple[float, List[Dict[str, Any]]]] = None
        # 同目录列目录自适应节流：dir_id -> 下次允许强制列目录的时刻
        self._dir_next_list_ms: Dict[str, float] = {}

    def _note_progress(self) -> None:
        self._last_progress_ms = time.monotonic() * 1000

    def queue(self, item: OfflineItem) -> None:
        """排入待提交队列（不立即提交）。"""
        self.items.append(item)
        self.pending.append(item)
        self._wakeup.set()
        threshold = max(20, self.max_inflight * 10)
        if len(self.pending) > threshold and len(self.pending) >= self._pending_warned_at + threshold:
            self._pending_warned_at = len(self.pending)
            _add_task_log(
                self.pipeline.task, "warn",
                f"离线排队积压：已有 {len(self.pending)} 个文件等待提交"
                f"（并发上限 {self.max_inflight}），请确认 123 离线通道/全局名额是否被其他任务占用",
            )

    def inflight_items(self) -> List[OfflineItem]:
        return [
            item for item in self.items
            if item.submitted and not item.done and not item.failed and not item.parked
        ]

    def _promote_parked_sync(self) -> None:
        """把冷却到期的 park 文件放回待提交队列尾部（FIFO 公平）。"""
        if not self._parked:
            return
        now_ms = time.monotonic() * 1000
        still: List[OfflineItem] = []
        promoted = False
        for item in self._parked:
            if item.done or item.failed:
                item.parked = False
                continue
            if item.parked and item.parked_until_ms <= now_ms and not item.submitting:
                item.parked = False
                item.parked_until_ms = 0.0
                item.queued_ms = now_ms  # 排队截止重新计时，冷却时长不算 pending 超时
                self.pending.append(item)
                promoted = True
            else:
                still.append(item)
        self._parked = still
        if promoted:
            self._wakeup.set()

    async def _park_item(self, item: OfflineItem, delay_ms: float, reason: str) -> None:
        """115 取直链风控冷却：文件退回排队而不是判失败/占位空等。"""
        now_ms = time.monotonic() * 1000
        delay_ms = max(500.0, min(float(delay_ms or 0), 900_000.0))
        item.parked = True
        item.parked_until_ms = now_ms + delay_ms
        item.queued_ms = now_ms
        item.resubmit_not_before_ms = 0.0
        # 归还全局名额（若已占），提交位由 _submit_guarded finally 释放
        await self._release_slot(item)
        self._parked.append(item)
        file = item.file
        if not file.get("offlineTaskId") and not item.submitted:
            # 还没交给 123：恢复为可安全重走的状态，重启后也不会误判"可能已创建"
            file["offlineSubmitPhase"] = "preparing"
            file.pop("offlineSubmitIntentAt", None)
            file["offlineStatus"] = "queued"
            file["offlineStatusText"] = "等待 115 冷却"
        try:
            logger_task = self.pipeline.task
            if hasattr(self.pipeline.service, "_add_aggregated_task_log"):
                self.pipeline.service._add_aggregated_task_log(
                    logger_task, "warn", "download-risk-park",
                    f"115 取直链冷却中，约 {round(delay_ms / 1000)} 秒后再提交（先继续其他文件）："
                    f"{_display_path(file)}（{reason}）",
                )
            else:
                _add_unique_task_log(
                    logger_task, "warn",
                    f"115 取直链冷却中，约 {round(delay_ms / 1000)} 秒后再提交：{_display_path(file)}",
                )
        except Exception:
            pass
        try:
            await self.pipeline._checkpoint_file(file)
        except Exception:
            pass

    def unresolved_count(self) -> int:
        return len([item for item in self.items if not item.done and not item.failed])

    async def fill(self) -> None:
        """把排队文件派发到后台提交任务，补满本地并发上限后立即返回。

        派发化（第二轮审计）：旧实现 fill 内联 await submit，取直链慢/
        撞限流退避 5-60 秒时等待循环整轮停摆——在飞文件落盘了也检测
        不到、名额永不释放。现在 fill 只抢本地名额并派发，提交任务
        自己准备直链、再抢全局名额（后移抢名额：准备就绪才占全局位，
        直链等待过久会重新取），等待循环与 worker 都不再被提交堵住。
        """
        self._promote_parked_sync()
        while True:
            async with self._fill_lock:
                if not self.pending:
                    return
                if any(i.needs_slot and not i.task_id_unknown and not i.slot_held and not i.done and not i.failed for i in self.items):
                    # 有断点恢复任务还没占到全局名额：先不提交新文件
                    return
                # 已提交（taskId 已知）+ 正在提交都算在飞，别超本地并发；
                # taskId 未知观察态不占位，否则一批未知文件堵死补交
                known_inflight = [i for i in self.inflight_items() if not i.task_id_unknown]
                if len(known_inflight) + self._submitting >= self.max_inflight:
                    return
                item = self.pending.pop(0)
                item.submitting = True
                self._submitting += 1
            task = asyncio.create_task(self._submit_guarded(item))
            self._submit_tasks.add(task)
            task.add_done_callback(self._submit_tasks.discard)

    def schedule_fill(self) -> None:
        """非阻塞触发一轮 fill（worker/等待循环调用，不 await 提交）。"""
        async def _run() -> None:
            try:
                await self.fill()
            except (TaskCancelled, asyncio.CancelledError) as error:
                self._fill_error = error
            except Exception as error:  # fill 本身只派发，异常不应拖死等待循环
                _add_unique_task_log(
                    self.pipeline.task, "warn", f"补交离线任务暂时失败，下一轮重试（{format_error(error)}）",
                )
        task = asyncio.create_task(_run())
        self._submit_tasks.add(task)
        task.add_done_callback(self._submit_tasks.discard)

    async def _submit_guarded(self, item: OfflineItem) -> None:
        try:
            await self.submit(item)
        except (TaskCancelled, asyncio.CancelledError) as error:
            # 任务被删/取消：记录给等待循环统一抛出，不在后台任务里吞掉
            self._fill_error = error
            self._wakeup.set()
        except Exception as error:
            # submit 内部已把单文件失败落到 item；走到这里是意外异常，
            # 隔离该文件，避免它永远占着未决计数把等待循环挂死
            if not item.done and not item.failed:
                await self._mark_failed(item, f"离线提交异常：{error}")
        finally:
            item.submitting = False
            self._submitting = max(0, self._submitting - 1)
            self._capacity_event.set()
            self._wakeup.set()

    async def cancel_submit_tasks(self) -> None:
        """任务退出/取消时收掉后台提交/重提任务，防止取消后还在建离线任务。"""
        tasks = [t for t in self._submit_tasks if not t.done()]
        tasks += [t for t in self._resubmit_tasks if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _drop_slot_waiter(self, item: OfflineItem) -> None:
        """离开全局名额 FIFO 队列（拿到名额/终态/取消/放弃时）。"""
        waiter = item.slot_waiter
        if waiter is None:
            return
        item.slot_waiter = None
        try:
            leave = getattr(self.pipeline.service, "leave_offline_slot_queue", None)
            if leave is not None:
                await leave(waiter)
        except Exception:
            pass

    async def _release_slot(self, item: OfflineItem) -> None:
        """归还全局离线名额（文件到终态或任务退出时；重复调用安全）。

        释放成功后才清标记：释放抛错时保留标记，release_all_slots 还能重试，
        避免名额实际没还回去却被当成已还、后续任务永久少一个并发位。
        """
        await self._drop_slot_waiter(item)
        if not item.slot_held:
            return
        try:
            await self.pipeline.service.release_offline_slot()
        except Exception as error:
            _add_unique_task_log(
                self.pipeline.task, "warn",
                f"归还离线名额失败，任务结束时重试：{_display_path(item.file)}（{format_error(error)}）",
            )
            return
        item.slot_held = False
        item.needs_slot = False

    async def release_all_slots(self) -> None:
        """任务退出（含取消/异常）时归还所有全局离线名额，防止泄漏。"""
        await self.cancel_submit_tasks()
        for item in self.items:
            await self._release_slot(item)
        leaked = [item for item in self.items if item.slot_held]
        if leaked:
            _add_task_log(
                self.pipeline.task, "warn",
                f"仍有 {len(leaked)} 个离线名额未能归还，可能影响后续任务并发，请重启服务后重试",
            )

    async def try_acquire_resumed_slots(self) -> None:
        """给没抢到全局名额的断点恢复任务补抢（非阻塞，抢不到下轮再试）。

        走全局名额 FIFO 队列：多个任务同时补抢时按到达顺序拿，不会互相插队。
        """
        for item in self.items:
            if item.done or item.failed or item.slot_held or not item.needs_slot:
                continue
            try:
                if item.slot_waiter is None:
                    item.slot_waiter = object()
                if await _try_acquire_offline_slot(self.pipeline.service, item.slot_waiter):
                    item.slot_waiter = None
                    item.slot_held = True
                    item.needs_slot = False
            except Exception:
                return

    # ------------------------------------------------------------------
    # 阶段 4：提交
    # ------------------------------------------------------------------
    async def _fetch_source_url(self, item: OfflineItem) -> str:
        """取 115 直链：不在此设总超时。

        单次真实请求超时、重试次数、风控冷却轮次在
        _get_pan115_download_url 内各自有界；冷却与排队等待不计入
        取直链超时，否则风控期多文件排队会集体被误杀。
        """
        service = self.pipeline.service
        pan115 = Pan115TransferClient(item.account["cookie"] if item.account else "")
        try:
            return await service._get_pan115_download_url(
                self.pipeline.task, item.file, pan115, item.account
            )
        finally:
            await _close_client_quietly(pan115)

    async def _acquire_slot_or_fail(self, item: OfflineItem) -> bool:
        """后移抢名额：直链/提交名都准备好之后才抢全局名额。

        抢不到时在本后台任务里轮询等待（不阻塞等待循环），排队超过
        pending 截止判失败（从未提交，重跑安全）；等待过久返回后由
        调用方重新取直链，防直链 TTL 过期。
        """
        deadline_ms = self.pipeline._pending_timeout_ms()
        if item.slot_waiter is None:
            item.slot_waiter = object()
        try:
            while True:
                if item.done or item.failed:
                    return False
                if self.pipeline.task["id"] in getattr(self.pipeline.service, "_deleted_task_ids", set()):
                    raise TaskCancelled()
                try:
                    if await _try_acquire_offline_slot(self.pipeline.service, item.slot_waiter):
                        item.slot_waiter = None
                        item.slot_held = True
                        item.needs_slot = False
                        return True
                except (TaskCancelled, asyncio.CancelledError):
                    raise
                except Exception as error:
                    _add_unique_task_log(
                        self.pipeline.task, "warn", f"抢离线名额暂时失败，稍后重试（{format_error(error)}）",
                    )
                waited_ms = time.monotonic() * 1000 - item.queued_ms
                if waited_ms >= deadline_ms:
                    await self._drop_slot_waiter(item)
                    await self._mark_failed(
                        item,
                        f"排队等待离线名额超过 {int(deadline_ms // 60000)} 分钟仍未提交"
                        f"（全局名额可能被其他任务占满），未建离线任务，请稍后重新运行",
                    )
                    return False
                if waited_ms >= OFFLINE_STALL_WARN_MS and (
                    time.monotonic() * 1000 - item.pending_warned_ms >= OFFLINE_STALL_WARN_MS
                ):
                    item.pending_warned_ms = time.monotonic() * 1000
                    _add_task_log(
                        self.pipeline.task, "warn",
                        f"离线排队停滞：已等名额 {int(waited_ms // 60000)} 分钟：{_display_path(item.file)}",
                    )
                await _delay(2_000 + int(random.random() * 3_000))
        finally:
            if not item.slot_held:
                await self._drop_slot_waiter(item)

    async def submit(self, item: OfflineItem) -> None:
        service = self.pipeline.service
        task = self.pipeline.task
        file = item.file
        display = _display_path(file)
        target_dir_id = str(file.get("targetDirId") or "")
        if not target_dir_id.isdigit():
            # 单文件目录 ID 坏了只跳过这个文件：没拿到 115 直链、没建离线任务、不烧退避重试
            reason = f"123 目标目录 ID 不合法（{target_dir_id or '空'}），请到设置页检查「123 目标目录 ID」"
            await self._mark_failed(item, reason)
            return

        file["status"] = "running"
        file["startedAt"] = _utc_now_iso()
        file["error"] = None
        # 阶段标记：preparing=还没建离线任务（中断后可安全重走流程）；
        # creating=即将/正在建（中断后 taskId 可能已在 123 侧存在，
        # 恢复时必须先观察认领，不能直接重复提交）
        file["offlineSubmitPhase"] = "preparing"
        create_attempted = False
        try:
            download_url = await self._fetch_source_url(item)
            file["sourceUrl"] = download_url
            offline_submit_name = self.pipeline._unique_submit_name(file, _build_offline_submit_name(file))
            file["offlineSubmitName"] = None if offline_submit_name == file["name"] else offline_submit_name
            self.pipeline._remember_file_name(file)
            file["offlineStatus"] = "submitting"
            file["offlineStatusText"] = "提交中"
            file["offlineProgress"] = 0
            file["method"] = "offline"
            file["offlineSubmitPhase"] = "creating"
            file["offlineSubmitIntentAt"] = _utc_now_iso()
            file.pop("offlineTaskIdUnknown", None)
            # 先把"即将创建（含提交名/目标目录/意图时刻）"强制落库：
            # 进程在创建窗口挂掉时，恢复侧凭 phase=creating 知道任务
            # 可能已存在，转观察认领而不是盲目重复提交。
            # 增量单文件 checkpoint（O(1)），不再整任务全量重写 JSON
            if not await self.pipeline._checkpoint_file(file):
                raise TaskCancelled()
            # 后移抢名额：准备就绪才占全局位；等名额期间直链可能过期，
            # 等太久就重新取一次再提交
            slot_wait_started_ms = time.monotonic() * 1000
            if not await self._acquire_slot_or_fail(item):
                return
            if time.monotonic() * 1000 - slot_wait_started_ms >= OFFLINE_SLOT_WAIT_RENEW_URL_MS:
                try:
                    download_url = await self._fetch_source_url(item)
                    file["sourceUrl"] = download_url
                except (TaskCancelled, asyncio.CancelledError):
                    raise
                except Exception as error:
                    _add_task_log(
                        task, "warn",
                        f"等名额后重新获取直链失败，改用原直链提交：{display}（{format_error(error)}）",
                    )
            # 快照紧贴提交前拍：之后新出现的文件才算"提交后落盘"（大小-only
            # 认领/疑似错误页判定都以此差集为准），拍早了会把无关新文件算进来
            item.before_ids = await self.pipeline.snapshot_candidate_file_ids(
                self.pipeline.target_root_id, str(file.get("targetDirId") or target_dir_id),
            )
            create_attempted = True
            offline_task_id = await self._create_with_backoff(file, download_url, item=item)
            # 目录失效重建可能换了 targetDirId：同步回 item，等待阶段别再查旧目录
            item.target_dir_id = str(file.get("targetDirId") or item.target_dir_id)
            file["offlineTaskId"] = offline_task_id
            file["offlineStatus"] = "running"
            file["offlineStatusText"] = "离线中"
            file["offlineProgress"] = 0
            file["offlineResubmits"] = 0
            file["offlineSubmitPhase"] = "created"
            file["finishedAt"] = None
            # 先标记已提交再落库：落库失败/任务被删也不能把已建任务
            # 当成没提交（名额/等待状态以内存为准，taskId 已在 file 里）
            item.submitted = True
            item.submitted_ms = time.monotonic() * 1000
            item.started_ms = item.submitted_ms
            item.next_status_probe_ms = item.submitted_ms + random.uniform(
                OFFLINE_STATUS_PROBE_MIN_MS, OFFLINE_STATUS_PROBE_MAX_MS,
            )
            self._note_progress()
            # offlineTaskId 必须强制落库：丢了它重启后会重复提交同一文件
            if not await self.pipeline._checkpoint_file(file):
                raise TaskCancelled()
            if file.get("offlineSubmitName"):
                _add_task_log(task, "info", f"已提交 123 离线下载（用临时短名）：{display} #{offline_task_id}")
            else:
                _add_task_log(task, "info", f"已提交 123 离线下载：{display} #{offline_task_id}")
        except (TaskCancelled, asyncio.CancelledError):
            raise
        except Pan115CooldownPending as cooldown:
            # 115 风控冷却：不算文件失败、不占提交位/名额，park 后先推进其他文件
            await self._park_item(item, cooldown.retry_after_ms, str(cooldown) or "115 取直链冷却中")
            return
        except Exception as error:
            if create_attempted and not file.get("offlineTaskId") and _is_ambiguous_create_error(error):
                # 连接层错误：离线任务可能已在 123 侧建好、只是响应丢了。
                # 转 taskId 未知观察态靠落盘认领，绝不判失败后被重跑重复提交
                file["offlineTaskIdUnknown"] = True
                file["offlineStatus"] = "running"
                file["offlineStatusText"] = "离线中（任务号未知，观察落盘）"
                item.task_id_unknown = True
                item.submitted = True
                item.submitted_ms = time.monotonic() * 1000
                item.started_ms = item.submitted_ms
                self._note_progress()
                # 观察态不占全局名额：归还，重提时再抢
                await self._release_slot(item)
                _add_task_log(
                    task, "warn",
                    f"提交离线时连接异常，任务可能已在 123 侧创建（任务号未知）：{display}（{format_error(error)}）。"
                    f"将观察落盘认领，不重复提交",
                )
                try:
                    await self.pipeline._checkpoint_file(file)
                except Exception:
                    pass
                return
            await self._mark_failed(item, str(error))

    async def _create_with_backoff(
        self, file: Dict[str, Any], download_url: str, item: Optional[OfflineItem] = None,
    ) -> int:
        pan123 = self.pipeline.pan123
        submit_name = file.get("offlineSubmitName") or file["name"]
        last_error: Optional[Exception] = None
        refreshed_dir = False
        attempt = 0
        while True:
            target_dir_id = str(file.get("targetDirId") or "")
            try:
                async with self.pipeline.service._get_offline_submit_semaphore():
                    async with self.pipeline.service.offline_submit_pacing():
                        return await pan123.create_offline_download(download_url, target_dir_id, submit_name)
            except TaskCancelled:
                raise
            except Exception as error:
                if _is_missing_target_dir_error(error) and not refreshed_dir:
                    # 目标目录失效：重建目录后立即重试一次（不计入退避，只刷一次）
                    refreshed_dir = True
                    await self.pipeline.refresh_target_dir(file)
                    if item is not None:
                        item.target_dir_id = str(file.get("targetDirId") or item.target_dir_id)
                        # 新目录提交前快照：大小-only 认领只认此后新建文件
                        item.before_ids = await self.pipeline.snapshot_candidate_file_ids(
                            self.pipeline.target_root_id, item.target_dir_id,
                        )
                    continue
                last_error = error
                if not _is_rate_limit_error(error):
                    # 永久错误（链接失效/参数/权限等）退避重试也不会好，立即失败
                    break
                if attempt >= len(OFFLINE_SUBMIT_BACKOFF_MS):
                    break
                wait_ms = OFFLINE_SUBMIT_BACKOFF_MS[attempt]
                attempt += 1
                _add_task_log(
                    self.pipeline.task, "warn",
                    f"123 离线通道繁忙，{wait_ms // 1000} 秒后重试提交"
                    f"（第 {attempt}/{len(OFFLINE_SUBMIT_BACKOFF_MS)} 次）：{_display_path(file)}（{format_error(error)}）",
                )
                await _delay(wait_ms)
        raise last_error or RuntimeError("123 离线任务提交失败")

    # ------------------------------------------------------------------
    # 阶段 5：统一等待
    # ------------------------------------------------------------------
    async def _note_finalize_failure(self, item: OfflineItem, stage: str, error: Exception) -> None:
        """收尾/认领失败计数：只计连续失败（同阶段且间隔不久），超限判失败。

        旧实现终身累计：偶发失败几次、中间成功推进过，之后再失败一次
        就可能被判死。现在换阶段或失败间隔超过 2 分钟（期间有正常轮询/
        推进）就重新计数；认领预留保留在本文件手里，失败后仍能认回。
        """
        now_ms = time.monotonic() * 1000
        if item.finalize_stage != stage or now_ms - item.finalize_last_ms > 120_000:
            item.finalize_attempts = 1
        else:
            item.finalize_attempts += 1
        item.finalize_stage = stage
        item.finalize_last_ms = now_ms
        if item.finalize_attempts >= TRANSFER_FINALIZE_MAX_ATTEMPTS:
            await self._mark_failed(
                item,
                f"下载已落盘但{stage}连续失败 {item.finalize_attempts} 次，已停止重试：{error}。"
                f"文件可能已在 123 目标目录中，请核对后重新运行任务认领",
            )
        else:
            _add_task_log(
                self.pipeline.task, "error",
                f"{stage}失败，下一轮重试（第 {item.finalize_attempts}/{TRANSFER_FINALIZE_MAX_ATTEMPTS} 次）："
                f"{_display_path(item.file)}（{format_error(error)}）",
            )

    async def _check_pending_deadlines(self) -> bool:
        """排队（尚未派发提交）文件的截止判定：超限判失败，防无限挂起。

        从未提交到 123，判失败后重跑是安全的。返回是否有文件被判失败。
        """
        now_ms = time.monotonic() * 1000
        deadline_ms = self.pipeline._pending_timeout_ms()
        progressed = False
        for item in list(self.pending):
            if item.done or item.failed:
                continue
            waited_ms = now_ms - item.queued_ms
            if waited_ms >= deadline_ms:
                self.pending.remove(item)
                await self._mark_failed(
                    item,
                    f"排队等待提交超过 {int(deadline_ms // 60000)} 分钟仍未提交"
                    f"（离线并发/全局名额长期被占），未建离线任务，请稍后重新运行",
                )
                progressed = True
            elif waited_ms >= OFFLINE_STALL_WARN_MS and now_ms - item.pending_warned_ms >= OFFLINE_STALL_WARN_MS:
                item.pending_warned_ms = now_ms
                _add_task_log(
                    self.pipeline.task, "warn",
                    f"离线排队停滞：已排队 {int(waited_ms // 60000)} 分钟等待提交：{_display_path(item.file)}",
                )
        return progressed

    def _maybe_stall_warn(self) -> None:
        now_ms = time.monotonic() * 1000
        if self.unresolved_count() == 0:
            return
        if now_ms - self._last_progress_ms < OFFLINE_STALL_WARN_MS:
            return
        if now_ms - self._stall_warned_ms < OFFLINE_STALL_WARN_MS:
            return
        self._stall_warned_ms = now_ms
        _add_task_log(
            self.pipeline.task, "warn",
            f"离线搬运停滞告警：已 {int((now_ms - self._last_progress_ms) // 60000)} 分钟无完成/失败/新提交"
            f"（在飞 {len(self.inflight_items())} 个，排队 {len(self.pending)} 个，"
            f"正在提交 {self._submitting} 个），请确认 123 离线通道与全局名额是否正常",
        )

    def _schedule_resubmit(self, item: OfflineItem) -> None:
        """重提改为后台任务：等待循环不被取直链/退避/建任务阻塞，
        同任务其他在飞文件的落盘检测不被单文件队头阻塞。"""
        if item.resubmitting or item.done or item.failed or item.parked:
            return
        item.resubmitting = True

        async def _run() -> None:
            try:
                await self._resubmit_item(item)
            except (TaskCancelled, asyncio.CancelledError) as error:
                self._fill_error = error
                self._wakeup.set()
            except Pan115CooldownPending as cooldown:
                # 重提取直链撞账号冷却：退回排队，冷却后等下一轮再重提
                delay_ms = max(500.0, min(float(cooldown.retry_after_ms or 0), 900_000.0))
                item.resubmit_not_before_ms = time.monotonic() * 1000 + delay_ms
                await self._release_slot(item)
                file = item.file
                if not file.get("offlineTaskId") and not item.submitted:
                    file["offlineSubmitPhase"] = "preparing"
                    file.pop("offlineSubmitIntentAt", None)
                self.pipeline.service._add_aggregated_task_log(
                    self.pipeline.task, "warn", "download-risk-park",
                    f"重提 115 直链冷却中，约 {round(delay_ms / 1000)} 秒后再重新提交（先继续其他文件）："
                    f"{_display_path(item.file)}（{cooldown}）",
                )
                try:
                    await self.pipeline._checkpoint_file(file)
                except Exception:
                    pass
            except Exception as error:
                if not item.done and not item.failed:
                    await self._mark_failed(item, f"超时后重新提交失败：{error}")
            finally:
                item.resubmitting = False
                self._capacity_event.set()
                self._wakeup.set()

        task = asyncio.create_task(_run())
        item.resubmit_task = task
        self._resubmit_tasks.add(task)
        task.add_done_callback(self._resubmit_tasks.discard)

    async def _resubmit_item(self, item: OfflineItem) -> None:
        """超时/离线失败后的重新提交（后台任务执行；调用方已确认可重提）。

        顺序：先重取直链（可能撞 115 风控冷却 → 抛 Pan115CooldownPending 由
        上层 park 退避），成功后才写重提计数/创建意图并 checkpoint，最后
        建离线任务。创建前再次确认文件未被并发认领成终态，防重复提交。
        """
        task = self.pipeline.task
        file = item.file
        if item.done or item.failed:
            await self._release_slot(item)
            return
        resubmits = int(file.get("offlineResubmits") or 0)
        create_attempted = False
        try:
            if not item.slot_held:
                # 观察态没占名额：重提前先抢（非阻塞，走 FIFO 令牌）。绝不轮询
                # 等名额，抢不到延期 30 秒，等待循环继续照看其他文件
                try:
                    if item.slot_waiter is None:
                        item.slot_waiter = object()
                    acquired = await _try_acquire_offline_slot(
                        self.pipeline.service, item.slot_waiter
                    )
                    if acquired:
                        item.slot_waiter = None
                except Exception:
                    acquired = False
                if not acquired:
                    await self._drop_slot_waiter(item)
                    item.resubmit_not_before_ms = time.monotonic() * 1000 + 30_000
                    _add_unique_task_log(
                        task, "warn",
                        f"离线名额已满，重新提交延期等待名额：{_display_path(file)}",
                    )
                    return
                item.slot_held = True
                item.needs_slot = False
            # 重新取直链放在最前：失败/冷却 park 时文件状态未被改动
            download_url = await self._renew_source_url(item)
            if item.done or item.failed:
                # 重提准备期间已被落盘认领/判失败：不建新离线任务
                await self._release_slot(item)
                return
            file["offlineResubmits"] = resubmits + 1
            item.resubmit_not_before_ms = 0.0
            file["offlineSubmitPhase"] = "creating"
            file["offlineSubmitIntentAt"] = _utc_now_iso()
            if not await self.pipeline._checkpoint_file(file):
                raise TaskCancelled()
            item.before_ids = await self.pipeline.snapshot_candidate_file_ids(
                self.pipeline.target_root_id, item.target_dir_id,
            )
            if item.done or item.failed:
                await self._release_slot(item)
                return
            create_attempted = True
            new_task_id = await self._create_with_backoff(file, download_url, item=item)
            item.target_dir_id = str(file.get("targetDirId") or item.target_dir_id)
        except (TaskCancelled, asyncio.CancelledError):
            raise
        except Pan115CooldownPending:
            raise
        except Exception as submit_error:
            if create_attempted and _is_ambiguous_create_error(submit_error):
                # 新任务可能已建好但响应丢失：转 taskId 未知观察，
                # 等满一个等待窗口靠落盘认领，不再叠加重复提交
                file["offlineTaskId"] = None
                file["offlineTaskIdUnknown"] = True
                file["offlineStatus"] = "running"
                file["offlineStatusText"] = "离线中（任务号未知，观察落盘）"
                item.task_id_unknown = True
                item.started_ms = time.monotonic() * 1000
                item.submitted_ms = item.started_ms
                await self._release_slot(item)
                _add_task_log(
                    task, "warn",
                    f"重新提交时连接异常，新任务可能已在 123 侧创建（任务号未知）："
                    f"{_display_path(file)}（{submit_error}）。将观察落盘认领",
                )
                await self.pipeline._checkpoint_file(file)
                return
            await self._mark_failed(item, f"超时后重新提交失败：{submit_error}")
            return
        file["offlineTaskId"] = new_task_id
        file.pop("offlineTaskIdUnknown", None)
        item.task_id_unknown = False
        file["offlineStatus"] = "running"
        file["offlineStatusText"] = "离线中"
        file["offlineProgress"] = 0
        file["offlineSubmitPhase"] = "created"
        file["startedAt"] = _utc_now_iso()
        item.started_ms = time.monotonic() * 1000
        item.submitted_ms = item.started_ms
        item.next_status_probe_ms = item.started_ms + random.uniform(
            OFFLINE_STATUS_PROBE_MIN_MS, OFFLINE_STATUS_PROBE_MAX_MS,
        )
        item.finalize_attempts = 0
        item.finalize_stage = ""
        self._note_progress()
        if not await self.pipeline._checkpoint_file(file):
            raise TaskCancelled()

    async def wait_all(self) -> None:
        if not self.items and not self.feed_active:
            return
        service = self.pipeline.service
        task = self.pipeline.task
        pan123 = self.pipeline.pan123
        transfer_config = self.pipeline.config
        poll_ms = max(50, int(transfer_config.get("offlinePollMs") or 5000))  # 配置层已 clamp 到 >=3000，这里下限只为测试可调小
        max_polls = max(1, int(transfer_config.get("offlineMaxPolls") or 240))
        deadline_ms = _offline_wait_deadline_ms(max_polls * poll_ms)
        # 心跳：不写日志，只用来定期回写任务、及时感知"任务被删除/取消"
        last_check_ms: Optional[float] = None
        completed_normally = False
        self.schedule_fill()
        try:
            while True:
                if self._fill_error is not None:
                    raise self._fill_error
                # 115 冷却到期的 park 文件回到待提交队列；记录本轮起始终态序号
                self._promote_parked_sync()
                seq_before = self._terminal_seq
                unresolved = self.unresolved_count()
                if unresolved == 0:
                    if not self.feed_active:
                        completed_normally = True
                        break
                    # 还有文件在陆续送来：先等新文件入队，别把等待循环提前收掉
                    self._wakeup.clear()
                    try:
                        await asyncio.wait_for(self._wakeup.wait(), timeout=min(poll_ms, 1000) / 1000)
                    except asyncio.TimeoutError:
                        pass
                    continue
                # 断点恢复任务补抢全局名额（抢到前 fill 不会提交新文件）
                await self.try_acquire_resumed_slots()
                progressed = await self._check_pending_deadlines()
                self._maybe_stall_warn()
                inflight = self.inflight_items()
                # 本轮同目录只列一次：多个在飞文件共用同一份目录列表，
                # 疑似错误页/认领也复用，避免每文件每轮重复列目录触发限流
                round_listings: Dict[str, Dict[str, Dict[str, Any]]] = {}
                round_recover_lists: Dict[str, List[Dict[str, Any]]] = {}
                # 本轮同目录按名字/按大小的索引（每个目录只建一次，替代每文件全量扫）
                round_recover_by_name: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
                round_size_index: Dict[str, Dict[int, List[Dict[str, Any]]]] = {}

                def _recover_by_name(dir_key: str) -> Dict[str, List[Dict[str, Any]]]:
                    mapping = round_recover_by_name.get(dir_key)
                    if mapping is None:
                        mapping = {}
                        for cand in round_recover_lists.get(dir_key, []) or []:
                            cand_name = str(cand.get("filename") or cand.get("name") or "")
                            mapping.setdefault(cand_name, []).append(cand)
                        round_recover_by_name[dir_key] = mapping
                    return mapping

                for item in inflight:
                    if item.done or item.failed:
                        continue
                    file = item.file
                    # 目录失效重建后 file.targetDirId 是最新值，同步回 item
                    file_dir_id = str(file.get("targetDirId") or "")
                    if file_dir_id.isdigit() and file_dir_id != item.target_dir_id:
                        item.target_dir_id = file_dir_id
                    if item.resubmitting:
                        # 重提在后台任务里跑（取直链/建任务不占等待循环），本轮跳过该文件
                        continue
                    now_ms = time.monotonic() * 1000
                    # taskId 未知只观察短窗口就重提，不等满整个等待窗口
                    item_deadline_ms = (
                        min(deadline_ms, OFFLINE_UNKNOWN_OBSERVE_MS)
                        if item.task_id_unknown else deadline_ms
                    )
                    past_deadline = (
                        now_ms - item.started_ms >= item_deadline_ms
                        and now_ms >= item.resubmit_not_before_ms
                    )
                    # 离线状态稀疏轮询（60-120 秒一次）：提前发现 failed
                    # 并走重提分支，不必等满等待超时；done 则强制本轮查落盘
                    probe_status: Optional[str] = None
                    if (
                        not past_deadline
                        and file.get("offlineTaskId")
                        and not item.task_id_unknown
                        and item.next_status_probe_ms
                        and now_ms >= item.next_status_probe_ms
                    ):
                        probe_status = await self._offline_status_once(pan123, file)
                        item.last_status_probe = probe_status
                        item.next_status_probe_ms = time.monotonic() * 1000 + random.uniform(
                            OFFLINE_STATUS_PROBE_MIN_MS, OFFLINE_STATUS_PROBE_MAX_MS,
                        )
                        if probe_status == "failed":
                            _add_task_log(
                                task, "warn",
                                f"123 离线任务已失败，提前重新提交（不等等待超时）：{_display_path(file)}",
                            )
                            # 把计时拨到截止点，复用下方统一的重提判定
                            item.started_ms = time.monotonic() * 1000 - deadline_ms - 1
                            past_deadline = True
                    # 列目录自适应：提交后宽限内/同目录刚列过时跳过本轮落盘
                    # 检查（截止判定与状态 failed 时不跳过，防误重提）
                    skip_listing = False
                    if not past_deadline and probe_status != "done":
                        if item.submitted_ms and now_ms - item.submitted_ms < OFFLINE_SUBMIT_LIST_GRACE_MS:
                            skip_listing = True
                        elif (
                            item.target_dir_id not in round_listings
                            and now_ms < self._dir_next_list_ms.get(item.target_dir_id, 0)
                        ):
                            skip_listing = True
                    created: Optional[Dict[str, Any]] = None
                    listing: Optional[Dict[str, Dict[str, Any]]] = None
                    list_failed = False
                    if not skip_listing:
                        candidate_names = set(_offline_candidate_names(file))
                        snapshot = item.before_ids.get(item.target_dir_id)
                        has_snapshot = item.target_dir_id in item.before_ids and snapshot is not None
                        try:
                            listing = round_listings.get(item.target_dir_id)
                            if listing is None:
                                listing = await self.pipeline.dir_cache.list_dir(
                                    pan123, item.target_dir_id, force=True,
                                )
                                round_listings[item.target_dir_id] = listing
                                round_recover_lists[item.target_dir_id] = (
                                    self.pipeline.dir_cache.listing_all(item.target_dir_id)
                                    or list(listing.values())
                                )
                                round_recover_by_name.pop(item.target_dir_id, None)
                                self._dir_next_list_ms[item.target_dir_id] = (
                                    time.monotonic() * 1000
                                    + max(poll_ms, OFFLINE_LIST_MIN_INTERVAL_MS)
                                    + random.uniform(0, 5_000)
                                )
                            # 在完整列表里按名字+大小认领（按名字索引 O(1) 命中，不再整目录扫描）；
                            # 有提交前快照时只认提交后新建的，预存同名文件不抢；
                            # 已被其他文件预留/认领的绝不重复认领
                            claim_done = False
                            by_name = _recover_by_name(item.target_dir_id)
                            for name_key in candidate_names:
                                for candidate in by_name.get(name_key, []):
                                    candidate_id = _candidate_id(candidate)
                                    if not candidate_id or candidate_id in self.pipeline._created_file_ids:
                                        continue
                                    if int(candidate.get("type") or 0) == 1:
                                        continue
                                    if int(candidate.get("size") or 0) != int(file.get("size", 0)):
                                        continue
                                    if _etag_conflicts(file, candidate):
                                        continue
                                    reserved_by_self = self.pipeline._claim_reserved_by(file, candidate_id)
                                    if has_snapshot and candidate_id in (snapshot or set()) and not reserved_by_self:
                                        continue  # 提交前就有的同名文件，不是这次落盘的
                                    if not self.pipeline._try_reserve_claim(file, candidate_id):
                                        continue  # 已被同任务其他文件预留
                                    created = {**candidate, "_claimVerified": True}
                                    claim_done = True
                                    break
                                if claim_done:
                                    break
                        except (TaskCancelled, asyncio.CancelledError):
                            raise
                        except Exception as error:
                            list_failed = True
                            _add_unique_task_log(task, "warn", f"123 目标目录暂时查不动，本轮跳过（{format_error(error)}）")
                    if not created and not skip_listing and listing is not None:
                        try:
                            suspicious = await self._find_suspicious_artifact(item, listing)
                            if suspicious:
                                await self._mark_failed(item, f"123 离线落盘了疑似错误页文件，已移入回收站：{suspicious}")
                                round_listings.pop(item.target_dir_id, None)
                                round_recover_lists.pop(item.target_dir_id, None)
                                self._dir_next_list_ms.pop(item.target_dir_id, None)
                                progressed = True
                                continue
                            # 根目录降频：45 秒内复用上次根目录列表
                            root_id = str(item.target_root_id or "0")
                            root_seeded = False
                            if root_id != item.target_dir_id and self._root_list_cache is not None:
                                cached_ms, cached_files = self._root_list_cache
                                if time.monotonic() * 1000 - cached_ms <= OFFLINE_ROOT_LIST_CACHE_MS:
                                    round_recover_lists[root_id] = cached_files
                                    root_seeded = True
                            list_errors: List[Exception] = []
                            created = await self.pipeline.recover_offline_file(
                                file, item.target_dir_id, item.target_root_id, item.before_ids,
                                prefetched_lists=round_recover_lists,
                                list_errors=list_errors,
                                prefetched_index=round_size_index,
                            )
                            if round_recover_by_name:
                                round_recover_by_name.pop(item.target_dir_id, None)
                                round_recover_by_name.pop(str(item.target_root_id or "0"), None)
                                round_size_index.pop(item.target_dir_id, None)
                                round_size_index.pop(str(item.target_root_id or "0"), None)
                            if not root_seeded and root_id in round_recover_lists:
                                self._root_list_cache = (
                                    time.monotonic() * 1000, round_recover_lists[root_id],
                                )
                            if list_errors and not created:
                                # 列目录失败 != 文件不存在：本轮不做超时/重提判定，
                                # 避免目录查不动时把还在跑的任务重复提交
                                list_failed = True
                                _add_unique_task_log(
                                    task, "warn",
                                    f"123 目录暂时查不动，本轮不判定超时/重提：{_display_path(file)}（{list_errors[0]}）",
                                )
                        except (TaskCancelled, asyncio.CancelledError):
                            raise
                        except Exception as error:
                            # 单文件认领（移动/改名）失败只隔离这一个，有界重试
                            await self._note_finalize_failure(item, "认领落盘文件", error)
                            round_listings.pop(item.target_dir_id, None)
                            round_recover_lists.pop(item.target_dir_id, None)
                            self._dir_next_list_ms.pop(item.target_dir_id, None)
                            progressed = True
                            continue
                    if created:
                        # 单文件收尾失败只重试这一个，不拖死整批等待；
                        # 预留保留在本文件手里，下一轮仍能认回同一文件
                        try:
                            await self._mark_done(item, created)
                        except (TaskCancelled, asyncio.CancelledError):
                            raise
                        except Exception as error:
                            await self._note_finalize_failure(item, "下载完成收尾", error)
                        round_listings.pop(item.target_dir_id, None)
                        round_recover_lists.pop(item.target_dir_id, None)
                        self._dir_next_list_ms.pop(item.target_dir_id, None)
                        progressed = True
                        continue
                    if list_failed:
                        continue
                    if time.monotonic() * 1000 - item.started_ms < item_deadline_ms:
                        continue
                    if time.monotonic() * 1000 < item.resubmit_not_before_ms:
                        # 重提退避中：只做上面的落盘检测，不轮询离线状态
                        continue
                    # 超时先问一次 123 离线任务本身的状态：还在下载就顺延
                    # 等待，别把慢任务盲目重提造成重复下载。taskId 未知时
                    # 问不到状态，走下方退避后重提（已等满一个窗口）。
                    offline_status = (
                        None if item.task_id_unknown
                        else await self._offline_status_once(pan123, file)
                    )
                    if offline_status == "running":
                        extends = int(file.get("offlineWaitExtends") or 0)
                        if extends < OFFLINE_WAIT_EXTEND_HARD_MAX:
                            # running 只顺延、绝不重提（旧任务还在跑，重提必重复下载；
                            # OpenAPI 也没有取消离线任务的接口）
                            file["offlineWaitExtends"] = extends + 1
                            item.started_ms = time.monotonic() * 1000
                            item.resubmit_not_before_ms = 0.0
                            level = "info" if extends < OFFLINE_WAIT_EXTEND_MAX else "warn"
                            _add_task_log(
                                task, level,
                                f"离线任务还在下载，继续等待（已顺延 {extends + 1} 次）：{_display_path(file)}",
                            )
                            progressed = True
                            continue
                        await self._mark_failed(
                            item,
                            f"123 离线任务长时间显示下载中（已顺延等待 {extends} 次）仍未落盘，"
                            f"为避免重复下载未自动重新提交，请到 123 离线列表确认后手动重试",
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
                    # 任务失败可直接重提；状态问不到（可能还在跑）先退避再重提，
                    # 退避期间每轮仍做落盘检测，文件落地就直接认领、不再重提
                    resubmits = int(file.get("offlineResubmits") or 0)
                    if resubmits >= TRANSFER_OFFLINE_RESUBMIT_MAX:
                        await self._mark_failed(
                            item,
                            f"等待 123 离线完成超时（已自动重新提交 {resubmits} 次）",
                        )
                        progressed = True
                        continue
                    now_ms = time.monotonic() * 1000
                    if offline_status is None and item.resubmit_not_before_ms <= 0:
                        backoff_ms = OFFLINE_RESUBMIT_BACKOFF_MS[min(resubmits, len(OFFLINE_RESUBMIT_BACKOFF_MS) - 1)]
                        item.resubmit_not_before_ms = now_ms + backoff_ms
                        _add_task_log(
                            task, "warn",
                            f"等了很久还没落盘且离线状态问不到，{backoff_ms // 1000} 秒后再确认并重新提交"
                            f"（避免旧任务还在跑时重复下载）：{_display_path(file)}",
                        )
                        progressed = True
                        continue
                    # 退避刚结束时上面的 offline_status 就是重提前的再确认：
                    # running/done 已在前面分支处理，这里只剩 failed/问不到才重提
                    _add_task_log(
                        task, "warn",
                        f"等了很久还没落盘，重新获取直链后再自动提交一次离线任务"
                        f"（第 {resubmits + 1}/{TRANSFER_OFFLINE_RESUBMIT_MAX} 次）：{_display_path(file)}",
                    )
                    self._schedule_resubmit(item)

                # 有空位就派发补交（完成一个补一个），不阻塞等待循环
                self._promote_parked_sync()
                if self.pending:
                    self.schedule_fill()

                # 等待过程不写"进行中"心跳日志。终态变更走单文件 checkpoint
                # 已即时落库，这里只做节流全量保存（大文件数任务不再每轮重写 JSON）
                now_ms = time.monotonic() * 1000
                if progressed or last_check_ms is None or now_ms - last_check_ms >= 60_000:
                    last_check_ms = now_ms
                    save_progress = getattr(self.pipeline, "_save_progress", None)
                    if callable(save_progress):
                        saved = await save_progress(force=self._terminal_seq != seq_before)
                    else:
                        # 兼容只有 service._save_transfer_task(task) 的轻量替身/外部调用方
                        saved = await self.pipeline.service._save_transfer_task(self.pipeline.task)
                    if not saved:
                        raise TaskCancelled()
                # 轮询间隔带抖动错峰；有 park 冷却文件时不超过最近到期时刻
                wait_ms = poll_ms + random.uniform(0, 1_000)
                if self._parked:
                    next_due = min(
                        (it.parked_until_ms for it in self._parked if not it.done and not it.failed),
                        default=0.0,
                    )
                    if next_due:
                        wait_ms = min(wait_ms, max(50.0, next_due - time.monotonic() * 1000))
                self._wakeup.clear()
                try:
                    await asyncio.wait_for(
                        self._wakeup.wait(),
                        timeout=wait_ms / 1000,
                    )
                except asyncio.TimeoutError:
                    pass
        finally:
            if not completed_normally:
                # 取消/异常退出：收掉后台提交任务，防取消后还在建离线任务
                await self.cancel_submit_tasks()

    async def _offline_status_once(
        self, pan123: Pan123OpenAPIClient, file: Dict[str, Any], force: bool = False,
    ) -> Optional[str]:
        """问一次离线任务状态："running"/"done"/"failed"/None=问不到。

        用途：超时判定、60-120 秒稀疏轮询提前发现失败、疑似错误页与
        大小-only 认领的门控。结果按 taskId 缓存（疑似/认领/稀疏轮询
        共用同一份，避免同一轮多次打进度接口）；状态未知（None）只
        短缓存，绝不把"问不到"当成已结束。完成依据仍以落盘为准。
        """
        task_id = file.get("offlineTaskId")
        if not task_id:
            return None
        try:
            task_id_int = int(task_id)
        except (TypeError, ValueError):
            return None
        cache = self.pipeline._offline_status_cache
        now_ms = time.monotonic() * 1000
        if not force:
            cached = cache.get(task_id_int)
            if cached is not None:
                cached_ms, cached_status = cached
                ttl_ms = OFFLINE_STATUS_CACHE_MS if cached_status is not None else 15_000
                if now_ms - cached_ms <= ttl_ms:
                    return cached_status
        try:
            info = await pan123.get_offline_process(task_id_int)
            status = int(info.get("status") or 0)
            process = info.get("process")
            if process is not None and status == 1:
                try:
                    file["offlineProgress"] = max(0, min(99, int(float(process))))
                except (TypeError, ValueError):
                    pass
        except (TaskCancelled, asyncio.CancelledError):
            raise
        except Exception:
            status = 0
        result = {1: "running", 2: "done", -1: "failed"}.get(status)
        if len(cache) >= TRANSFER_CACHE_MAX_ENTRIES:
            cache.clear()
        cache[task_id_int] = (time.monotonic() * 1000, result)
        return result

    async def _renew_source_url(self, item: OfflineItem) -> str:
        """超时重提前重新取一次 115 直链：旧直链可能已过期，直接复用大概率白下。"""
        task = self.pipeline.task
        file = item.file
        try:
            fresh = await self._fetch_source_url(item)
            if fresh:
                file["sourceUrl"] = fresh
                return fresh
        except (TaskCancelled, asyncio.CancelledError):
            raise
        except Pan115CooldownPending:
            # 账号冷却：不能回落旧直链硬提交（大概率失效且继续撞风控），交回上层 park
            raise
        except Exception as error:
            _add_task_log(
                task, "warn",
                f"重新获取 115 直链失败，改用上次地址重试：{_display_path(file)}（{format_error(error)}）",
            )
        stale = str(file.get("sourceUrl") or "")
        if not stale:
            raise RuntimeError("没有可用的 115 直链")
        return stale

    async def _mark_done(self, item: OfflineItem, created: Dict[str, Any]) -> None:
        """落盘认领收尾：改名可重试；一旦改名成功立刻判成功，学哈希/
        删源登记改为 best-effort，失败只告警，绝不把已落盘文件判失败
        或触发重复搬运。"""
        service = self.pipeline.service
        task = self.pipeline.task
        file = item.file
        self.pipeline.dir_cache.invalidate_dir(item.target_dir_id)
        created = await self._rename_if_needed(item, created)
        # 大小-only 认领（名字/etag 都没对上）不算内容验证：不学哈希、不删 115 源，
        # 防止认错文件后把错误映射写进学习表、又把源文件删掉无法补救
        verified = bool(created.get("_claimVerified", True))
        file["status"] = "success"
        file["method"] = file.get("method") or "offline"
        file["pan123FileId"] = created.get("fileId") or _candidate_id(created) or None
        file["claimVerified"] = verified
        self.pipeline._remember_created_file(file.get("pan123FileId"))
        file["offlineStatus"] = "success"
        file["offlineStatusText"] = "成功"
        file["offlineProgress"] = 100
        file["offlineSubmitPhase"] = "done"
        file.pop("offlineTaskIdUnknown", None)
        file["finishedAt"] = _utc_now_iso()
        item.done = True
        item.finalize_attempts = 0
        item.finalize_stage = ""
        self._terminal_seq += 1
        try:
            # 终态单文件增量落库：不必等下一轮全量保存/心跳，重启也不丢成功状态
            await self.pipeline._checkpoint_file(file)
        except Exception:
            pass
        self._note_progress()
        _add_task_log(
            task, "info",
            f"下载完成并核对{'名字与大小' if verified else '大小'}一致："
            f"{_display_path(file)}（{_format_bytes(file.get('size', 0))}）",
        )
        self._capacity_event.set()
        self._wakeup.set()
        await self._release_slot(item)
        # 以下收尾 best-effort：失败不回滚成功状态（删源失败由收尾阶段
        # 的孤儿扫描重试，学哈希失败下次同文件秒传判定不受影响）
        if verified:
            try:
                await service._remember_transfer_hash(file, created)
            except (TaskCancelled, asyncio.CancelledError):
                raise
            except Exception as error:
                _add_task_log(task, "warn", f"记录哈希学习表失败（不影响搬运结果）：{_display_path(file)}（{format_error(error)}）")
            try:
                await self.pipeline._queue_source_deletion(
                    file, item.account or service._fallback_account(),
                )
            except (TaskCancelled, asyncio.CancelledError):
                raise
            except Exception as error:
                _add_task_log(task, "warn", f"登记删除 115 源文件失败，收尾时重试：{_display_path(file)}（{format_error(error)}）")
        else:
            _add_task_log(
                task, "warn",
                f"仅凭大小认领落盘文件（名字/etag 未核对）：{_display_path(file)}，"
                f"为安全起见不记录哈希、不删除 115 源文件，请自行核对 123 中该文件内容",
            )

    async def _mark_failed(self, item: OfflineItem, reason: str) -> None:
        file = item.file
        if item.done:
            return
        file["status"] = "failed"
        if file.get("method") == "offline":
            file["offlineStatus"] = "failed"
            file["offlineStatusText"] = "失败"
        file["error"] = reason
        file["finishedAt"] = _utc_now_iso()
        _add_task_log(self.pipeline.task, "error", f"下载失败：{_display_path(file)}（{reason}）")
        item.failed = True
        self._terminal_seq += 1
        # 终态释放认领预留，防同任务其他文件被永久挡住
        self.pipeline._release_claims_for(file)
        try:
            await self.pipeline._checkpoint_file(file)
        except Exception:
            pass
        self._note_progress()
        self._capacity_event.set()
        self._wakeup.set()
        await self._release_slot(item)

    async def _rename_if_needed(self, item: OfflineItem, found: Dict[str, Any]) -> Dict[str, Any]:
        file = item.file
        filename = str(found.get("filename") or found.get("name") or "")
        target_name = _rename_target_name(file)
        if filename == target_name:
            return {**found, "filename": target_name}
        renamed = await self.pipeline._safe_rename(found, target_name, item.target_dir_id)
        if renamed:
            _add_task_log(
                self.pipeline.task, "info",
                f"离线文件已改名：{filename} -> {target_name}"
                + ("" if target_name == file["name"] else f"（原名含 123 不允许的字符，已清洗：{_display_path(file)}）"),
            )
            return {**found, "filename": target_name}
        # 目标名被同目录其他文件占用（同名不同 ID）：保留现名判成功，
        # 内容已落盘，强行改名只会撞名失败或覆盖他人文件
        _add_task_log(
            self.pipeline.task, "warn",
            f"目标目录已有同名文件，保留离线落盘名 {filename}（未改回 {target_name}）：{_display_path(file)}",
        )
        return {**found, "filename": filename}

    async def _find_suspicious_artifact(
        self, item: OfflineItem, listing: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Optional[str]:
        """识别"离线下到的是错误页"这类坏文件并移入回收站。

        误删防护：① 没有提交前快照时禁用判定；② 状态未知（None）或
        还在下载（running）时绝不删——问不到状态不等于任务已结束，
        大小稳定多轮也不删（可能是占位/慢落盘）；③ 只有离线状态
        明确 done/failed 才删。移回收站失败不判文件失败，下一轮重试。
        """
        task = self.pipeline.task
        file = item.file
        expected_size = int(file.get("size") or 0)
        if not math.isfinite(expected_size) or expected_size <= 1024 * 1024:
            return None
        existing_ids = item.before_ids.get(item.target_dir_id)
        if existing_ids is None:
            return None  # 快照失败/无快照：禁用判定，宁可等超时也不误删
        candidate_names = set(_offline_candidate_names(file)) | {_rename_target_name(file)}
        if listing is not None:
            # 只取名字相关的候选（按名字索引过滤），不全目录扫描
            files = [
                cand for name_key, cand in listing.items()
                if str(cand.get("filename") or cand.get("name") or name_key) in candidate_names
            ]
        else:
            try:
                files = await self.pipeline.pan123.list_files(item.target_dir_id)
            except (TaskCancelled, asyncio.CancelledError):
                raise
            except Exception:
                return None
        seen_ids: Set[int] = set()
        for candidate in files:
            if int(candidate.get("type") or 0) == 1:
                continue
            candidate_id = _candidate_id(candidate)
            if not candidate_id or candidate_id in existing_ids:
                continue
            if candidate_id in self.pipeline._created_file_ids:
                continue
            if self.pipeline._claim_reserved_by_other(file, candidate_id):
                continue
            if (candidate.get("filename") or candidate.get("name")) not in candidate_names:
                continue
            size = int(candidate.get("size") or 0)
            if size <= 0 or size >= expected_size or size > 1024 * 1024:
                continue
            seen_ids.add(candidate_id)
            previous = item.suspicious_seen.get(candidate_id)
            stable_count = previous[1] + 1 if previous and previous[0] == size else 1
            item.suspicious_seen[candidate_id] = (size, stable_count)
            # 状态查询走共享缓存限频；未知/running 一律只观察不删除
            status = await self._offline_status_once(self.pipeline.pan123, file)
            item.suspicious_status = status
            if status not in ("done", "failed"):
                _add_unique_task_log(
                    task, "warn",
                    f"发现疑似错误页文件，先观察不删除（离线状态：{status or '未知'}，"
                    f"大小已稳定 {stable_count} 轮）：{_display_path(file)} -> "
                    f"{candidate.get('filename') or candidate.get('name')}（{_format_bytes(size)}）",
                )
                continue
            key = f"{item.target_dir_id}:{candidate_id}:{candidate.get('filename')}:{size}"
            if key not in self._warned_suspicious_artifacts:
                if len(self._warned_suspicious_artifacts) >= TRANSFER_CACHE_MAX_ENTRIES:
                    self._warned_suspicious_artifacts.clear()
                self._warned_suspicious_artifacts.add(key)
                _add_task_log(
                    task, "warn",
                    f"发现疑似错误页文件：{_display_path(file)} -> "
                    f"{candidate.get('filename') or candidate.get('name')}"
                    f"（{_format_bytes(size)}），移入回收站",
                )
            try:
                await self.pipeline.pan123.trash_files([candidate_id])
            except (TaskCancelled, asyncio.CancelledError):
                raise
            except Exception as error:
                # 没删掉就不能判"已移入回收站"：保留观察，下一轮重试
                _add_unique_task_log(
                    task, "warn",
                    f"疑似错误页文件移入回收站失败，下一轮重试：{_display_path(file)}（{format_error(error)}）",
                )
                continue
            self.pipeline.dir_cache.invalidate_dir(item.target_dir_id)
            return f"{candidate.get('filename') or candidate.get('name')}（{_format_bytes(size)}）"
        # 清理已消失候选的稳定性记录，防 dict 无界增长
        for stale_id in [cid for cid in item.suspicious_seen if cid not in seen_ids]:
            item.suspicious_seen.pop(stale_id, None)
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
        self._dir_baseline_files: Dict[str, List[Dict[str, Any]]] = {}
        # 本次任务自己刚落进 123 的文件 ID：判重时不能把它们当成"早就存在"
        self._created_file_ids: Set[int] = set()
        # 认领预留：fileId -> 认领文件键。认领（移动/改名）开始前先预留，
        # 同大小并发文件不能互抢同一落盘文件；收尾失败预留保留，同一
        # 文件下一轮仍能认回，终态（成功转 created/失败）才释放
        self._claim_reservations: Dict[int, str] = {}
        # 离线状态缓存：taskId -> (时刻, 状态)，各判定共用
        self._offline_status_cache: Dict[int, Tuple[float, Optional[str]]] = {}
        # 恢复时离线列表只查一次（无列表接口时恒空，多文件不重复打）
        self._offline_list_cache: Optional[List[Dict[str, Any]]] = None
        self._offline_list_error: Optional[Exception] = None
        # 秒传同哈希单飞锁 + 负缓存（未命中短时间内不重复试）
        self._rapid_locks: Dict[str, asyncio.Lock] = {}
        self._rapid_negative: Dict[str, float] = {}
        # 提交名登记：(目标目录, 提交名) -> 文件键，同名不同 ID 消歧
        self._submit_name_registry: Dict[Tuple[str, str], str] = {}
        # 本任务已登记的删源任务（收尾孤儿扫描时区分"在途"与"已丢"）
        self._deletion_tasks: Set["asyncio.Task[Any]"] = set()
        # 根目录快照共享缓存：(时刻, 已知 ID 集)，短 TTL 内复用
        self._root_snapshot_cache: Optional[Tuple[str, float, Set[int]]] = None
        # ---- 编排优化（大文件量/深目录）：索引化 + 短 TTL 缓存 ----
        # 基线目录列表按名字索引：_prepare_file/_unique_submit_name 不再线性扫全目录
        self._dir_baseline_by_name: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
        # 共享已知集（基线 ∪ 已创建 ∪ 认领预留）：增量维护，快照直接并集，
        # 不再每次提交 O(N) 重建
        self._known_file_ids: Set[int] = set()
        # 提交前快照按目录短 TTL 缓存：dir_id -> (时刻 ms, 目录内文件 ID 集)
        self._dir_snapshot_cache: Dict[str, Tuple[float, Set[int]]] = {}
        # 提交名冲突检查索引：(targetDir, name) -> {fileKey}；懒构建 + 增量登记
        self._file_name_index: Optional[Dict[Tuple[str, str], Set[str]]] = None
        self._file_by_key: Dict[str, Dict[str, Any]] = {}

    async def _checkpoint_file(self, file: Dict[str, Any]) -> bool:
        """单文件关键状态增量落库（O(1)），替代关键节点整任务全量 JSON 写。"""
        if self.task["id"] in getattr(self.service, "_deleted_task_ids", set()):
            return False
        saver = getattr(self.service, "_save_file_checkpoints", None)
        if saver is None:
            return await self._save_progress(force=True)
        return await saver(self.task, [file])

    def _remember_file_name(self, file: Dict[str, Any]) -> None:
        """登记文件名到提交名冲突索引（懒构建后增量更新）。"""
        if self._file_name_index is not None:
            key = _file_key(file)
            self._file_by_key.setdefault(key, file)
            dir_id = str(file.get("targetDirId") or "")
            if dir_id:
                for nm in (file.get("name"), file.get("offlineSubmitName")):
                    if nm:
                        self._file_name_index.setdefault((dir_id, str(nm)), set()).add(key)

    def _ensure_name_index(self) -> None:
        if self._file_name_index is not None:
            return
        index: Dict[Tuple[str, str], Set[str]] = {}
        for other in self.task.get("files") or []:
            if not isinstance(other, dict):
                continue
            key = _file_key(other)
            self._file_by_key.setdefault(key, other)
            dir_id = str(other.get("targetDirId") or "")
            if not dir_id:
                continue
            for nm in (other.get("name"), other.get("offlineSubmitName")):
                if nm:
                    index.setdefault((dir_id, str(nm)), set()).add(key)
        self._file_name_index = index

    # ------------------------------------------------------------------
    # 认领预留 / 提交名消歧 / 删源登记（管线与离线管理器共用）
    # ------------------------------------------------------------------
    def _try_reserve_claim(self, file: Dict[str, Any], candidate_id: int) -> bool:
        if not candidate_id:
            return False
        owner = self._claim_reservations.get(candidate_id)
        if owner is not None and owner != _file_key(file):
            return False
        self._claim_reservations[candidate_id] = _file_key(file)
        self._known_file_ids.add(int(candidate_id))
        return True

    def _claim_reserved_by(self, file: Dict[str, Any], candidate_id: int) -> bool:
        return self._claim_reservations.get(candidate_id) == _file_key(file)

    def _claim_reserved_by_other(self, file: Dict[str, Any], candidate_id: int) -> bool:
        owner = self._claim_reservations.get(candidate_id)
        return owner is not None and owner != _file_key(file)

    def _release_claims_for(self, file: Dict[str, Any]) -> None:
        key = _file_key(file)
        for candidate_id in [cid for cid, owner in self._claim_reservations.items() if owner == key]:
            if candidate_id not in self._created_file_ids:
                self._claim_reservations.pop(candidate_id, None)

    def _pending_timeout_ms(self) -> float:
        configured = self.config.get("offlinePendingTimeoutMs")
        try:
            value = float(configured) if configured else 0
        except (TypeError, ValueError):
            value = 0
        return value if value >= 60_000 else float(OFFLINE_PENDING_TIMEOUT_MS)

    def _unique_submit_name(self, file: Dict[str, Any], base_name: str) -> str:
        """同目标目录同提交名但不同源 ID 时加确定性消歧后缀。

        否则两个同名文件离线落盘后 123 会改名/覆盖，认领时名字+大小
        也分不清谁是谁。消歧名落盘后收尾再改回原名（被占用则保留）。
        与目标目录预存同名文件（大小/etag 不同、将重新搬运）撞名时
        同样消歧，避免落盘撞名被 123 改成 "name (1)" 后认不回。
        """
        target_dir_id = str(file.get("targetDirId") or "")
        key = _file_key(file)
        registry_key = (target_dir_id, base_name)
        owner = self._submit_name_registry.get(registry_key)
        collides = owner is not None and owner != key
        if not collides:
            # O(1) 索引查同目录同名/同提交名的在途文件（不再遍历全任务文件表）
            self._ensure_name_index()
            for other_key in list(self._file_name_index.get(registry_key) or ()):
                if other_key == key:
                    continue
                other = self._file_by_key.get(other_key)
                if other is None or other is file:
                    continue
                if str(other.get("targetDirId") or "") != target_dir_id:
                    continue
                # 先到者保留原名并登记，后到者才消歧；但对方已用该名
                # 提交过离线（断点恢复、登记表为空）时也要避开
                if _is_done_file(other):
                    continue
                if other.get("offlineSubmitName") == base_name or (
                    other.get("name") == base_name and other.get("offlineTaskId")
                ):
                    collides = True
                    break
        if not collides:
            for existing in self._dir_baseline_by_name.get(target_dir_id, {}).get(base_name, []):
                if int(existing.get("type") or 0) == 1:
                    continue
                if _candidate_id(existing) in self._created_file_ids:
                    continue
                if int(existing.get("size") or 0) != int(file.get("size") or 0) or _etag_conflicts(file, existing):
                    collides = True
                break
        if not collides:
            self._submit_name_registry[registry_key] = key
            self._remember_file_name(file)
            return base_name
        stem, ext = _split_file_name(base_name)
        suffix = f".p{_stable_short_hash(key)}"
        max_stem = max(16, PAN123_OFFLINE_SUBMIT_NAME_MAX - _char_length(ext) - _char_length(suffix))
        unique_name = f"{_truncate_chars(stem or 'download', max_stem).rstrip('. ') or 'download'}{suffix}{ext}"
        self._submit_name_registry[(target_dir_id, unique_name)] = key
        self._remember_file_name(file)
        _add_unique_task_log(
            self.task, "info",
            f"同目录已有同名文件，离线提交名消歧：{base_name} -> {unique_name}（{_display_path(file)}）",
        )
        return unique_name

    async def _safe_rename(
        self, found: Dict[str, Any], target_name: str, target_dir_id: str,
    ) -> bool:
        """改名回原名；目标名被同目录其他文件占用时不改（返回 False）。

        同名不同 ID 场景强行改名会撞名失败甚至覆盖他人文件，保留
        落盘名判成功更安全。占用检查列目录失败时仍尝试改名（旧行为）。
        """
        found_id = _candidate_id(found)
        try:
            listing = await self.dir_cache.list_dir(self.pan123, target_dir_id, force=True, max_age_ms=2_000)
            occupant = listing.get(target_name)
            if occupant is not None and _candidate_id(occupant) not in (0, found_id):
                return False
        except (TaskCancelled, asyncio.CancelledError):
            raise
        except Exception:
            pass
        await self.pan123.rename_file(found["fileId"], target_name)
        self.dir_cache.invalidate_dir(target_dir_id)
        return True

    async def _queue_source_deletion(
        self, file: Dict[str, Any], account: Dict[str, str],
    ) -> None:
        """登记删除 115 源文件并跟踪任务对象，收尾时能发现丢失的删源。"""
        deletion_task = await self.service._delete_115_source_after_success_if_needed(
            self.task, file, account,
        )
        if deletion_task:
            self.task.setdefault("_pendingPan115Deletions", []).append(deletion_task)
            self._deletion_tasks.add(deletion_task)
            deletion_task.add_done_callback(self._deletion_tasks.discard)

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
        except BaseException:
            # 异常/取消退出也要把已登记的删源任务收完，否则源文件删除
            # 变成无主后台任务（进程重启即丢、pending 标记还卡住重试）
            pending_deletions = [
                t for t in task.get("_pendingPan115Deletions", []) if not t.done()
            ]
            if pending_deletions:
                await asyncio.gather(*pending_deletions, return_exceptions=True)
            raise
        finally:
            # 任务结束（含取消/异常）归还所有全局离线名额，防止泄漏卡死后续任务
            await self.offline.release_all_slots()
        if not task.get("files"):
            # 空目录/全部被排除规则过滤属于正常结果，不是错误：目录已成功枚举、0 个可搬运文件
            task["status"] = "success"
            task["finishedAt"] = _utc_now_iso()
            task["totalFiles"] = 0
            task["doneFiles"] = 0
            _add_task_log(task, "info", "没有可搬运的文件（空目录或已被排除规则过滤），任务正常结束")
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
        counters = {"reused": 0, "resumed": 0, "offline": 0, "skipped": 0, "failed": 0}
        files_by_legacy: Dict[str, Dict[str, Any]] = {}
        account_index = 0
        pending_old: List[Dict[str, Any]] = []
        # 旧 pending 与本次遍历对账：遍历中再次见到的旧文件记在这里，
        # 遍历结束仍未见到的打告警（源已变化/删除时不静默假装正常）
        seen_old_ids: Set[int] = set()
        duplicate_old = 0
        for file in task.get("files") or []:
            key = _file_key(file)
            if key in files_by_key and files_by_key[key] is not file and not _is_done_file(file):
                # 旧记录里同键重复条目：只搬第一条，重复条目标记跳过，
                # 避免同一文件被提交两次离线
                file["status"] = "skipped"
                file["method"] = "duplicate"
                file["finishedAt"] = _utc_now_iso()
                duplicate_old += 1
                continue
            files_by_key.setdefault(key, file)
            files_by_legacy.setdefault(_legacy_file_key(file), file)
            if not _is_done_file(file):
                pending_old.append(file)
        if duplicate_old:
            _add_task_log(task, "warn", f"旧记录中有 {duplicate_old} 条重复文件条目，已跳过不重复搬运")

        async def accept(file: Dict[str, Any]) -> None:
            """遍历回调：去重后入队。队列满时这里 await，遍历随之后退（背压）。"""
            if self.offline.supervisor_error is not None:
                raise self.offline.supervisor_error
            if self.task["id"] in getattr(service, "_deleted_task_ids", set()):
                raise TaskCancelled()
            key = _file_key(file)
            async with queue_lock:
                existing = files_by_key.get(key)
                if existing is None:
                    # 旧记录无源 ID 时按旧键认同一文件；ID 不同是同名同大小的
                    # 两个文件，不能去重合并
                    legacy_existing = files_by_legacy.get(_legacy_file_key(file))
                    if legacy_existing is not None:
                        old_id, new_id = _file_source_id(legacy_existing), _file_source_id(file)
                        if not old_id or not new_id or old_id == new_id:
                            existing = legacy_existing
                if existing is not None:
                    # 断点续跑时旧记录优先，只补齐之前缺的哈希/源标识，
                    # 绝不覆盖旧记录已学到的 sha1/md5
                    seen_old_ids.add(id(existing))
                    for field in ("sha1", "md5", "id", "localFileId", "pickCode"):
                        if file.get(field) and not existing.get(field):
                            existing[field] = file[field]
                    return
                files_by_key[key] = file
                files_by_legacy.setdefault(_legacy_file_key(file), file)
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
                        # 立刻派发提交（后台任务），worker 不被取直链/退避堵住
                        self.offline.schedule_fill()
                    counters[result] = counters.get(result, 0) + 1
                    if not await self._save_progress():
                        raise TaskCancelled()
                except (TaskCancelled, asyncio.CancelledError):
                    raise
                except Exception as error:
                    if self.offline.supervisor_error is error:
                        raise
                    # 单文件异常隔离：只判这个文件失败，不拖死整批 worker/遍历
                    if any(
                        item.file is file and not item.done and not item.failed
                        for item in self.offline.items
                    ):
                        # 已进离线流程的文件由等待循环收尾，这里不重复判失败
                        _add_task_log(
                            task, "warn",
                            f"文件处理出现异常，已转入离线等待继续处理：{_display_path(file)}（{format_error(error)}）",
                        )
                        continue
                    if not _is_done_file(file) and file.get("status") != "failed":
                        file["status"] = "failed"
                        file["error"] = str(error)
                        file["finishedAt"] = _utc_now_iso()
                        counters["failed"] += 1
                        _add_task_log(task, "error", f"文件处理失败，已跳过继续搬运其余文件：{_display_path(file)}（{format_error(error)}）")
                    try:
                        if not await self._save_progress():
                            raise TaskCancelled()
                    except TaskCancelled:
                        raise
                    except Exception:
                        pass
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
                # 对账：旧 pending 中本次遍历没再见到的文件（可能源已删除/
                # 改名）。已提交离线的继续等待认领；未提交的仍尝试搬运
                # （取直链失败会明确判失败），但先告警让用户能核对
                unseen_old = [
                    f for f in pending_old
                    if id(f) not in seen_old_ids and not _is_done_file(f) and f.get("status") != "failed"
                ]
                if unseen_old:
                    _add_task_log(
                        task, "warn",
                        f"有 {len(unseen_old)} 个旧待搬文件本次遍历未再发现（源可能已删除/改名），"
                        f"将继续按旧记录尝试："
                        + "、".join(str(f.get("name") or "?") for f in unseen_old[:5])
                        + ("…" if len(unseen_old) > 5 else ""),
                    )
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

        if any(counters.values()):
            _add_task_log(
                task, "warn" if counters["failed"] else "info",
                f"逐文件处理完成：秒传/认领成功 {counters['reused']} 个，断点恢复 {counters['resumed']} 个，"
                f"已存在跳过 {counters['skipped']} 个，转入离线 {counters['offline']} 个，失败 {counters['failed']} 个",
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

        # 遍历层（账号轮换重试）可能吞掉 on_file 回调抛出的取消信号：
        # 返回后复查，任务已被删/等待循环已出错就立刻停，不继续搬
        if self.offline.supervisor_error is not None:
            raise self.offline.supervisor_error
        if task["id"] in getattr(service, "_deleted_task_ids", set()):
            raise TaskCancelled()
        total = len(task.get("files") or [])
        total_size = sum(int(f.get("size") or 0) for f in task.get("files") or [])
        if total:
            _add_task_log(
                task, "info",
                f"目录遍历完成：共发现 {total} 个文件，合计 {_format_bytes(total_size)}（遍历过程中已边发现边搬）",
            )
        else:
            _add_task_log(task, "info", "目录遍历完成：没有可搬运的文件（空目录或已被排除规则过滤），正常结束")
        if not await self._save_progress(force=True):
            raise TaskCancelled()

    async def _skip_existing(self, file: Dict[str, Any], existing: Dict[str, Any]) -> None:
        file["status"] = "skipped"
        file["method"] = "exists"
        file["pan123FileId"] = existing.get("fileId")
        file["claimVerified"] = True
        file["finishedAt"] = _utc_now_iso()
        _add_task_log(self.task, "info", f"123 里已有同名同大小文件，跳过：{_display_path(file)}")
        try:
            await self.service._remember_transfer_hash(file, existing)
        except (TaskCancelled, asyncio.CancelledError):
            raise
        except Exception as error:
            _add_task_log(self.task, "warn", f"记录哈希学习表失败（不影响跳过判定）：{_display_path(file)}（{format_error(error)}）")
        try:
            await self._queue_source_deletion(file, self.deletion_account())
        except (TaskCancelled, asyncio.CancelledError):
            raise
        except Exception as error:
            _add_task_log(self.task, "warn", f"登记删除 115 源文件失败，收尾时重试：{_display_path(file)}（{format_error(error)}）")

    def _remember_created_file(self, file_id: Any) -> None:
        try:
            value = int(file_id or 0)
        except (TypeError, ValueError):
            return
        if value:
            self._created_file_ids.add(value)
            self._known_file_ids.add(value)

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
        self._remember_file_name(file)
        baseline = self._dir_baseline.get(target_dir_id)
        if baseline is None:
            # 只在该目录第一次出现时列一次，作为整个任务的"已有文件"基线；
            # 完整列表（含同名多文件）一并保存，判定不被 dict 折叠误导；
            # 同时建按名字索引（同名判定 O(1)，不再线性扫整个目录）
            baseline = await self.dir_cache.list_dir(self.pan123, target_dir_id)
            self._dir_baseline[target_dir_id] = baseline
            baseline_files = self.dir_cache.listing_all(target_dir_id) or list(baseline.values())
            self._dir_baseline_files[target_dir_id] = baseline_files
            by_name: Dict[str, List[Dict[str, Any]]] = {}
            for candidate in baseline_files:
                name_key = str(candidate.get("filename") or candidate.get("name") or "")
                by_name.setdefault(name_key, []).append(candidate)
                cid = _candidate_id(candidate)
                if cid:
                    self._known_file_ids.add(cid)
            self._dir_baseline_by_name[target_dir_id] = by_name
        same_name = [
            candidate for candidate in self._dir_baseline_by_name.get(target_dir_id, {}).get(
                str(file.get("name") or ""), []
            )
            if int(candidate.get("type") or 0) != 1
            # 本次任务自己刚落的文件不能当成"已存在"跳过
            and _candidate_id(candidate) not in self._created_file_ids
            and not self._claim_reserved_by_other(file, _candidate_id(candidate))
        ]
        for existing in same_name:
            if int(existing.get("size") or 0) == int(file.get("size") or 0) and not _etag_conflicts(file, existing):
                await self._skip_existing(file, existing)
                return False
        if any(
            int(e.get("size") or 0) == int(file.get("size") or 0) and _etag_conflicts(file, e)
            for e in same_name
        ):
            _add_unique_task_log(
                task, "warn",
                f"同名同大小文件 etag 不一致（内容不同），不跳过、将重新搬运：{_display_path(file)}",
            )
        elif same_name:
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
        self.task["doneFiles"] = len([f for f in self.task.get("files") or [] if _is_done_file(f)])
        save = self.service._save_transfer_task
        # 真实 TransferService._save_transfer_task 支持 force；测试/外部替身可能只有 (task)。
        # 用签名探测决定是否传 force，避免把替身直接打崩，也不吞真实实现内部异常。
        try:
            params = inspect.signature(save).parameters
            accepts_force = "force" in params or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            accepts_force = True
        if accepts_force:
            saved = await save(self.task, force=force)
        else:
            saved = await save(self.task)
        if saved:
            # 保存失败不更新节流时间戳，下一次调用仍会真正落库
            self._last_save_ms = now_ms
        return saved

    async def _rapid_success(
        self, file: Dict[str, Any], reused_file_id: Any, method: str,
        reuse_name: str, learn: Any = None,
    ) -> None:
        """秒传拿到 fileId 立即判成功；学哈希/改名/删源登记单独 best-effort。

        收尾异常绝不能把已秒传成功的文件打回离线重复搬（第二轮 P1-7）。
        """
        task = self.task
        display = _display_path(file)
        target_dir_id = str(file.get("targetDirId") or "")
        self.dir_cache.invalidate_dir(target_dir_id)
        file["status"] = "success"
        file["method"] = method
        file["pan123FileId"] = reused_file_id
        file["claimVerified"] = True
        file["finishedAt"] = _utc_now_iso()
        self._remember_created_file(reused_file_id)
        _add_task_log(task, "info", f"{'SHA1' if method == 'sha1_reuse' else 'MD5'} 秒传成功：{display}")
        try:
            target_name = _rename_target_name(file)
            if reuse_name != target_name:
                await self._safe_rename(
                    {"fileId": reused_file_id, "filename": reuse_name}, target_name, target_dir_id,
                )
            if learn is not None:
                await learn()
        except (TaskCancelled, asyncio.CancelledError):
            raise
        except Exception as error:
            _add_task_log(task, "warn", f"秒传收尾（改名/学哈希）失败，不影响成功结果：{display}（{format_error(error)}）")
        try:
            await self._queue_source_deletion(file, self.deletion_account())
        except (TaskCancelled, asyncio.CancelledError):
            raise
        except Exception as error:
            _add_task_log(task, "warn", f"登记删除 115 源文件失败，收尾时重试：{display}（{format_error(error)}）")

    async def _try_rapid(self, file: Dict[str, Any], kind: str, hash_value: str) -> bool:
        """一次秒传尝试（同哈希单飞 + 负缓存）。返回是否已秒传成功。"""
        task = self.task
        display = _display_path(file)
        target_dir_id = str(file.get("targetDirId") or "")
        cache_key = f"{kind}:{str(hash_value).lower()}:{int(file.get('size') or 0)}"
        now_ms = time.monotonic() * 1000
        negative_until = self._rapid_negative.get(cache_key, 0)
        if negative_until > now_ms:
            return False
        lock = self._rapid_locks.get(cache_key)
        if lock is None:
            if len(self._rapid_locks) >= TRANSFER_CACHE_MAX_ENTRIES:
                for key in [k for k, v in self._rapid_locks.items() if not v.locked()][:512]:
                    self._rapid_locks.pop(key, None)
            lock = self._rapid_locks.setdefault(cache_key, asyncio.Lock())
        async with lock:
            # 单飞：同哈希并发文件串行试秒传，后到者复用负缓存结论
            if self._rapid_negative.get(cache_key, 0) > time.monotonic() * 1000:
                return False
            for attempt in range(2):
                reuse_name = self._unique_submit_name(file, _rename_target_name(file))
                try:
                    if kind == "sha1":
                        reused_file_id = await self.pan123.sha1_reuse(
                            target_dir_id, reuse_name, hash_value, file.get("size", 0),
                        )
                    else:
                        reused_file_id = await self.pan123.md5_reuse(
                            target_dir_id, reuse_name, hash_value, file.get("size", 0),
                        )
                except (TaskCancelled, asyncio.CancelledError):
                    raise
                except Exception as error:
                    if attempt == 0 and _is_missing_target_dir_error(error):
                        await self.refresh_target_dir(file)
                        target_dir_id = str(file.get("targetDirId") or target_dir_id)
                        continue
                    # 连接层错误时秒传可能已在 123 侧建好文件：回查目标
                    # 目录，确认是新建的同名同大小文件就认领，不转离线重复搬
                    if _is_ambiguous_create_error(error):
                        try:
                            self.dir_cache.invalidate_dir(target_dir_id)
                            landed = await self.dir_cache.find_same_file(
                                self.pan123, target_dir_id, reuse_name, file.get("size", 0),
                                expected_etag=str(file.get("md5") or ""),
                            )
                        except (TaskCancelled, asyncio.CancelledError):
                            raise
                        except Exception:
                            landed = None
                        if landed and _candidate_id(landed) not in self._known_file_ids:
                            await self._rapid_success(
                                file, landed.get("fileId"), f"{kind}_reuse", reuse_name,
                            )
                            return True
                    _add_task_log(
                        task, "warn",
                        f"{kind.upper()} 秒传出错，转离线下载：{display}（{format_error(error)}）",
                    )
                    return False
                if reused_file_id:
                    async def learn() -> None:
                        if kind == "sha1":
                            created_file = await self.dir_cache.find_same_file(
                                self.pan123, target_dir_id, reuse_name, file.get("size", 0),
                                expected_etag=str(file.get("md5") or ""),
                            )
                            # 必须是秒传刚创建的那个文件（ID 对上）才学哈希，
                            # 同名同大小的旧文件 etag 可能属于别的内容
                            if created_file and _candidate_id(created_file) == int(reused_file_id or 0):
                                await self.service._remember_transfer_hash(file, created_file)
                        else:
                            await self.service._remember_known_transfer_hash(file, hash_value)
                    await self._rapid_success(
                        file, reused_file_id, f"{kind}_reuse", reuse_name, learn=learn,
                    )
                    return True
                # 未命中：负缓存，同哈希文件短时间内不再重复试
                if len(self._rapid_negative) >= TRANSFER_CACHE_MAX_ENTRIES:
                    self._rapid_negative.clear()
                self._rapid_negative[cache_key] = time.monotonic() * 1000 + RAPID_NEGATIVE_CACHE_MS
                return False
            return False

    async def _reuse_one(self, file: Dict[str, Any]) -> str:
        """返回 'reused'（秒传/认领成功）| 'resumed'（恢复等待离线）|
        'offline'（需提交离线）| 'failed'（恢复判定失败，不再提交）。"""
        task = self.task
        service = self.service
        display = _display_path(file)
        target_dir_id = str(file.get("targetDirId") or "")

        # 断点恢复：上次运行已经提交过离线任务
        had_offline_attempt = bool(file.get("offlineTaskId") or file.get("sourceUrl") or file.get("method") == "offline")
        if had_offline_attempt:
            # 无提交前快照时 recover 只认名字/etag 对上的文件（大小-only 不认领）
            recovered = await self.recover_offline_file(file, target_dir_id, self.target_root_id)
            if recovered:
                verified = bool(recovered.get("_claimVerified", True))
                file["status"] = "success"
                file["method"] = "offline"
                file["pan123FileId"] = recovered.get("fileId") or _candidate_id(recovered) or None
                file["claimVerified"] = verified
                self._remember_created_file(file.get("pan123FileId"))
                file["offlineSubmitPhase"] = "done"
                file.pop("offlineTaskIdUnknown", None)
                file["finishedAt"] = _utc_now_iso()
                _add_task_log(task, "info", f"发现上次已离线完成，直接认领：{display}")
                if verified:
                    try:
                        await service._remember_transfer_hash(file, recovered)
                        await self._queue_source_deletion(file, self.deletion_account())
                    except (TaskCancelled, asyncio.CancelledError):
                        raise
                    except Exception as error:
                        _add_task_log(task, "warn", f"认领收尾（学哈希/删源登记）失败，不影响成功结果：{display}（{format_error(error)}）")
                return "reused"

            phase = str(file.get("offlineSubmitPhase") or "")
            # taskId 未落库但任务可能已创建：phase=creating/created、
            # 明确标记未知、或旧记录只有 submitting/running 状态。
            # 123 OpenAPI 无离线列表接口可核对，保守转观察等待：
            # 等满一个等待窗口靠落盘认领，之后才退避重提，绝不立即重复提交
            task_id_unknown = not file.get("offlineTaskId") and (
                bool(file.get("offlineTaskIdUnknown"))
                or phase in ("creating", "created")
                or (not phase and file.get("offlineStatus") in ("submitting", "running"))
            )
            if not file.get("offlineTaskId") and not task_id_unknown:
                # 上次只走到"准备提交"就中断、123 侧根本没有离线任务：
                # 走正常秒传/离线提交流程，不要判死、也不要假装在等旧任务
                _add_task_log(task, "info", f"上次未真正提交离线任务，重新走正常搬运流程：{display}")
                file["offlineStatus"] = None
                file["offlineStatusText"] = None
                file["method"] = None
                file["offlineSubmitPhase"] = None
            else:
                if file.get("offlineTaskId"):
                    existing_offline_task = await self._find_offline_task_global(
                        self.pan123, file.get("offlineTaskId"), _offline_candidate_names(file),
                        file=file, target_dir_id=target_dir_id,
                    )
                    if not existing_offline_task:
                        file["status"] = "failed"
                        file["error"] = (
                            f"原 123 离线任务 #{file.get('offlineTaskId')} 未找到，"
                            f"已停止自动重复添加；请确认离线列表后手动重试"
                        )
                        file["finishedAt"] = _utc_now_iso()
                        _add_task_log(task, "error", file["error"])
                        return "failed"
                    file["offlineTaskId"] = existing_offline_task["id"]
                    _add_task_log(task, "info", f"继续等待上次未完成的 123 离线任务 #{existing_offline_task['id']}：{display}")
                else:
                    # 先查一次离线列表（本管线只查一次并缓存）：能按名
                    # 找到就收养其 taskId；无列表接口时转未知观察
                    found_task = await self._find_offline_task_global(
                        self.pan123, None, _offline_candidate_names(file),
                        file=file, target_dir_id=target_dir_id,
                    )
                    if found_task and found_task.get("id"):
                        file["offlineTaskId"] = found_task["id"]
                        file.pop("offlineTaskIdUnknown", None)
                        task_id_unknown = False
                        _add_task_log(task, "info", f"在离线列表中找到上次任务 #{found_task['id']}，继续等待：{display}")
                    else:
                        file["offlineTaskIdUnknown"] = True
                        _add_task_log(
                            task, "warn",
                            f"上次提交离线时任务号未落库，123 无离线列表接口可核对：{display}。"
                            f"将先观察落盘认领（等满一个等待窗口后才考虑重新提交），不立即重复提交",
                        )
                resumed_item = OfflineItem(file, target_dir_id, self.target_root_id, None, self.deletion_account())
                resumed_item.submitted = True  # 已在 123 排队，占用一个离线并发位
                resumed_item.task_id_unknown = task_id_unknown
                # 等待时钟不重置：按上次提交意图/开始时刻起算，重启多次
                # 也不会把超时窗口一再推迟
                intent_epoch_ms = _parse_iso_epoch_ms(
                    file.get("offlineSubmitIntentAt") or file.get("startedAt"),
                )
                if intent_epoch_ms:
                    elapsed_ms = max(0.0, time.time() * 1000 - intent_epoch_ms)
                    resumed_item.started_ms = time.monotonic() * 1000 - elapsed_ms
                    resumed_item.submitted_ms = resumed_item.started_ms
                resumed_item.next_status_probe_ms = time.monotonic() * 1000 + random.uniform(
                    OFFLINE_STATUS_PROBE_MIN_MS, OFFLINE_STATUS_PROBE_MAX_MS,
                )
                # 占全局名额：抢不到先标记 needs_slot，等待循环补抢且补抢前
                # 不提交新文件，避免恢复任务把全局并发顶破。
                # taskId 未知观察态例外：123 侧未必真有任务，不占名额、
                # 不挡新提交，观察期满重提时再抢
                try:
                    if task_id_unknown:
                        pass
                    else:
                        resumed_item.slot_waiter = object()
                        if await _try_acquire_offline_slot(service, resumed_item.slot_waiter):
                            resumed_item.slot_waiter = None
                            resumed_item.slot_held = True
                        else:
                            resumed_item.needs_slot = True
                            _add_task_log(task, "warn", f"离线名额已满，恢复任务排队等名额：{display}")
                except (TaskCancelled, asyncio.CancelledError):
                    raise
                except Exception:
                    resumed_item.needs_slot = True
                self.offline.items.append(resumed_item)
                self.offline._wakeup.set()
                try:
                    if not await self._checkpoint_file(file):
                        raise TaskCancelled()
                except TaskCancelled:
                    raise
                except Exception as error:
                    _add_task_log(task, "warn", f"恢复状态落库失败，继续等待离线任务：{display}（{format_error(error)}）")
                return "resumed"

        # SHA1 秒传（同哈希单飞+负缓存，收尾异常不打回离线）
        if file.get("sha1") and await self._try_rapid(file, "sha1", str(file["sha1"])):
            return "reused"

        # MD5 秒传（etag 只来自本地学习表；不查询、不回写任何远程库）
        rapid_etag = file.get("md5")
        if not rapid_etag and file.get("sha1"):
            cached_hash = service._store.get_transfer_hash(file["sha1"], file.get("size", 0))
            if cached_hash:
                rapid_etag = cached_hash.get("etag")
                file["md5"] = cached_hash.get("etag")
        if rapid_etag and await self._try_rapid(file, "md5", str(rapid_etag)):
            return "reused"

        return "offline"

    # ------------------------------------------------------------------
    # 阶段 6：收尾
    # ------------------------------------------------------------------
    async def phase_finalize(self) -> None:
        task = self.task
        pending_deletions = task.get("_pendingPan115Deletions", [])
        if pending_deletions:
            results = await asyncio.gather(*pending_deletions, return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                    _add_task_log(task, "warn", f"删除 115 源文件任务异常（源文件已保留）：{result}")
        # 删源孤儿扫描：已成功/跳过且内容已验证、但删源登记丢失或上次
        # 进程中断留下 pan115DeletePending 卡标记的文件，重新登记删除；
        # 大小-only 认领（claimVerified=False）绝不删源
        orphans = [
            f for f in task.get("files") or []
            if f.get("status") in ("success", "skipped")
            and f.get("claimVerified") is not False
            and _is_local_115_file(f)
            and not f.get("pan115Deleted")
            and (f.get("pan115DeletePending") or f.get("pan115DeleteError"))
        ]
        if orphans:
            _add_task_log(task, "warn", f"发现 {len(orphans)} 个源文件删除未完成，重新登记删除")
            for file in orphans:
                # 清掉可能卡死的 pending 标记（无在途任务时服务层会拒绝重复登记）
                file["pan115DeletePending"] = False
                try:
                    await self._queue_source_deletion(file, self.deletion_account())
                except (TaskCancelled, asyncio.CancelledError):
                    raise
                except Exception as error:
                    _add_task_log(task, "warn", f"重新登记删除 115 源文件失败：{_display_path(file)}（{format_error(error)}）")
            retry_deletions = [
                t for t in task.get("_pendingPan115Deletions", []) if not t.done()
            ]
            if retry_deletions:
                await asyncio.gather(*retry_deletions, return_exceptions=True)
        if _is_local_115_task(task):
            account = self.service._local_source_account_or_none()
            if account:
                await self.service._cleanup_empty_local_folders(task, account)

        files = task.get("files") or []
        total = len(files)
        # 收尾时仍未到终态的文件一律计入失败，绝不误报 success
        unfinished = [f for f in files if f.get("status") not in ("success", "skipped", "failed")]
        for file in unfinished:
            file["status"] = "failed"
            file["error"] = file.get("error") or "任务收尾时该文件仍未完成（可能被中断或离线未落盘），请重新运行任务"
            file["finishedAt"] = _utc_now_iso()
            if file.get("method") == "offline":
                file["offlineStatus"] = "failed"
                file["offlineStatusText"] = "失败"
        if unfinished:
            _add_task_log(
                task, "warn",
                f"有 {len(unfinished)} 个文件收尾时仍未完成，已计入失败："
                + "、".join(str(f.get("name") or "?") for f in unfinished[:5])
                + ("…" if len(unfinished) > 5 else ""),
            )
        success = len([f for f in files if f.get("status") == "success"])
        skipped = len([f for f in files if f.get("status") == "skipped"])
        failed = len([f for f in files if f.get("status") == "failed"])
        task["totalFiles"] = total
        task["doneFiles"] = success + skipped
        elapsed_text = _format_elapsed(time.monotonic() * 1000 - self.started_ms)
        if total == 0:
            task["status"] = "success"
            _add_task_log(task, "info", f"搬运结束（耗时 {elapsed_text}）：没有可搬运的文件（空目录或已被排除规则过滤），正常结束")
        elif failed:
            task["status"] = "failed" if failed == total else "partial"
            failed_names = [f.get("name") or "?" for f in files if f.get("status") == "failed"]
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
        """目标目录失效时重建，并同步所有引用旧目录 ID 的地方：
        目录路径缓存、基线快照、同路径未终态文件、离线 item。"""
        previous_dir_id = str(file.get("targetDirId") or "")
        target_path = file.get("targetPath") or _build_pan123_path(file.get("path", []))
        file["targetPath"] = target_path
        self.dir_cache.invalidate_dir(previous_dir_id)
        self.dir_cache.invalidate_path(self.target_root_id, target_path)
        new_dir_id = str(await self.pan123.ensure_path(self.target_root_id, target_path))
        self.dir_cache.invalidate_dir(new_dir_id)
        self.dir_cache.set_path_id(self.target_root_id, target_path, new_dir_id)
        self._dir_baseline.pop(previous_dir_id, None)
        self._dir_baseline.pop(new_dir_id, None)
        self._dir_baseline_files.pop(previous_dir_id, None)
        self._dir_baseline_files.pop(new_dir_id, None)
        self._dir_baseline_by_name.pop(previous_dir_id, None)
        self._dir_baseline_by_name.pop(new_dir_id, None)
        self._dir_snapshot_cache.pop(previous_dir_id, None)
        self._dir_snapshot_cache.pop(new_dir_id, None)
        file["targetDirId"] = new_dir_id
        for other in self.task.get("files") or []:
            if other is file or _is_done_file(other) or other.get("status") == "failed":
                continue
            if str(other.get("targetDirId") or "") == previous_dir_id and (
                (other.get("targetPath") or _build_pan123_path(other.get("path", []))) == target_path
            ):
                other["targetDirId"] = new_dir_id
                other["targetPath"] = target_path
        for item in self.offline.items:
            if item.done or item.failed:
                continue
            if item.file is file or (
                item.target_dir_id == previous_dir_id
                and (item.file.get("targetPath") or _build_pan123_path(item.file.get("path", []))) == target_path
            ):
                item.target_dir_id = new_dir_id
                item.file["targetDirId"] = new_dir_id
        _add_task_log(
            self.task, "warn",
            f"目标目录失效，已重新创建：{previous_dir_id or '未知'} -> {new_dir_id}",
        )

    async def snapshot_candidate_file_ids(
        self, target_root_id: str, target_dir_id: str,
    ) -> Dict[str, Optional[Set[int]]]:
        """提交前快照：目录 ID -> 已有文件 ID 集。列目录失败的目录记 None，
        表示快照不可用——大小-only 认领与疑似错误页判定对该目录自动禁用，
        不能把"没拍到"当成"提交前是空的"。

        共享已知集：基线/已创建/已预留的 ID 一律并入快照（即使列目录
        分页漏了也不能把它们当新建）；根目录快照 30 秒内共享复用，
        目标目录用 2 秒内刚列过的缓存列表，避免每文件重复列目录。
        """
        result: Dict[str, Optional[Set[int]]] = {}
        root_id = str(target_root_id or "0")
        now_ms = time.monotonic() * 1000
        # 共享已知集增量维护（基线/已创建/已预留），不再每次提交 O(N) 重建
        known: Set[int] = self._known_file_ids
        known.discard(0)
        for dir_id in _unique_dir_ids([target_dir_id, root_id]):
            ttl_ms = OFFLINE_ROOT_LIST_CACHE_MS if dir_id == root_id and dir_id != str(target_dir_id) else OFFLINE_DIR_SNAPSHOT_CACHE_MS
            cached = self._dir_snapshot_cache.get(dir_id)
            if cached is not None and now_ms - cached[0] <= ttl_ms:
                result[dir_id] = set(cached[1]) | known
                continue
            cached_files = None
            age_ms = self.dir_cache.listing_age_ms(dir_id)
            if age_ms is not None and age_ms <= 2_000:
                cached_files = self.dir_cache.listing_all(dir_id)
            if cached_files is not None:
                files = cached_files
            else:
                try:
                    files = await self.pan123.list_files(dir_id)
                except (TaskCancelled, asyncio.CancelledError):
                    raise
                except Exception as error:
                    result[dir_id] = None
                    _add_unique_task_log(
                        self.task, "warn",
                        f"提交前目录快照失败，本次不凭大小认领/不判定疑似错误页（目录 {dir_id}：{error}）",
                    )
                    continue
            ids = {
                _candidate_id(item) for item in files if int(item.get("type") or 0) != 1
            }
            ids.discard(0)
            # 短 TTL 缓存目录自身文件 ID 集（15s）：大批量提交时同一目录不再
            # 每提交一个文件就重新分页 list_files(100/页) 一次
            self._dir_snapshot_cache[dir_id] = (now_ms, set(ids))
            if len(self._dir_snapshot_cache) > 64:
                self._dir_snapshot_cache.pop(next(iter(self._dir_snapshot_cache)), None)
            result[dir_id] = ids | known
        return result

    async def _find_offline_task_global(
        self, pan123: Pan123OpenAPIClient, task_id: Optional[int], filenames: List[str],
        file: Optional[Dict[str, Any]] = None, target_dir_id: str = "",
    ) -> Optional[Dict[str, Any]]:
        """断点恢复时在 123 离线列表里找已有任务（整个管线只查一次列表）。

        按 ID 命中直接认；按名字命中必须再校验大小/目标目录（列表里有这些
        字段时），避免同名不同文件/不同目录的离线任务被误认成自己的。
        无列表接口（恒空）/列表查不到时：有 taskId 按"任务仍在"继续等；
        无 taskId 返回 None，由调用方转 taskId 未知观察，绝不假装找到。
        """
        if self._offline_list_cache is None and self._offline_list_error is None:
            try:
                self._offline_list_cache = await pan123.list_offline_tasks()
            except (TaskCancelled, asyncio.CancelledError):
                raise
            except Exception as error:
                self._offline_list_error = error
                _add_unique_task_log(self.task, "warn", f"123 离线列表暂时查不到，先按任务仍在处理（{format_error(error)}）")
        tasks = self._offline_list_cache or []
        if not tasks:
            if task_id:
                return {"id": task_id, "name": filenames[0] if filenames else ""}
            return None
        for item in tasks:
            if task_id and item.get("id") == task_id:
                return item
        for item in tasks:
            if item.get("name") not in filenames and item.get("filename") not in filenames:
                continue
            if file is not None:
                item_size = item.get("size")
                if item_size is not None and int(item_size or 0) != int(file.get("size") or 0):
                    continue
                item_dir = str(
                    item.get("dirId") or item.get("dir_id") or item.get("targetDirId")
                    or item.get("parentFileId") or ""
                )
                if item_dir and target_dir_id and item_dir != str(target_dir_id):
                    continue
            return item
        return None

    async def recover_offline_file(
        self,
        file: Dict[str, Any],
        target_dir_id: str,
        target_root_id: str,
        exclude_by_dir: Optional[Dict[str, Optional[Set[int]]]] = None,
        prefetched_lists: Optional[Dict[str, List[Dict[str, Any]]]] = None,
        list_errors: Optional[List[Exception]] = None,
        prefetched_index: Optional[Dict[str, Dict[int, List[Dict[str, Any]]]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """在目标目录/根目录里认领已落盘文件（断点恢复与等待阶段共用）。

        认领分级（大小必须一致、etag 已知且冲突的一律不认、已被同任务
        其他文件预留/认领的一律不抢；认领前先预留防同大小并发互抢）：
        - etag 一致：目标目录内名字对上或提交后新建才认；根目录只有
          提交后新建才认并移动，根目录预存文件绝不挪走
        - 名字一致：有快照时必须提交后新建（预存同名不抢）；无快照时
          仅目标目录可认（断点恢复），根目录不认
        - 仅大小一致：提交后新建+候选唯一，且（名字相关 或 离线状态
          明确 done 或 本文件此前已预留）才认，标记 _claimVerified=False；
          离线未完成/状态未知时每轮都不凭大小抢，同大小并发在飞时
          无法区分归属也不认
        列目录失败与"文件不存在"严格区分：失败记入 list_errors，
        调用方据此本轮不做超时/重提判定。
        """
        exclude_by_dir = exclude_by_dir or {}
        candidate_names = set(_offline_candidate_names(file)) | {_rename_target_name(file)}
        expected_size = int(file.get("size") or 0)
        locations = [
            {"dirId": dir_id, "shouldMove": dir_id != target_dir_id}
            for dir_id in _unique_dir_ids([target_dir_id, target_root_id or "0"])
        ]
        for location in locations:
            dir_id = location["dirId"]
            if prefetched_lists is not None and dir_id in prefetched_lists:
                files = prefetched_lists[dir_id]
            else:
                try:
                    files = await self.pan123.list_files(dir_id)
                except (TaskCancelled, asyncio.CancelledError):
                    raise
                except Exception as error:
                    if list_errors is not None:
                        list_errors.append(error)
                    continue
                if prefetched_lists is not None:
                    prefetched_lists[dir_id] = files
            snapshot = exclude_by_dir.get(dir_id)  # None=无快照/快照失败
            has_snapshot = dir_id in exclude_by_dir and snapshot is not None
            verified: List[Dict[str, Any]] = []
            size_only: List[Dict[str, Any]] = []
            # 按大小索引（本轮每目录只建一次）：大目录不再每个在飞文件全量扫描
            size_candidates: Any = files
            if prefetched_index is not None:
                size_map = prefetched_index.get(dir_id)
                if size_map is None:
                    size_map = {}
                    for cand in files:
                        size_map.setdefault(int(cand.get("size") or 0), []).append(cand)
                    prefetched_index[dir_id] = size_map
                size_candidates = size_map.get(expected_size, [])
            for candidate in size_candidates:
                if int(candidate.get("type") or 0) == 1:
                    continue
                if int(candidate.get("size") or 0) != expected_size:
                    continue
                if _etag_conflicts(file, candidate):
                    continue
                candidate_id = _candidate_id(candidate)
                if not candidate_id or candidate_id in self._created_file_ids:
                    continue
                if self._claim_reserved_by_other(file, candidate_id):
                    continue
                reserved_by_self = self._claim_reserved_by(file, candidate_id)
                is_new = has_snapshot and candidate_id not in (snapshot or set())
                name = str(candidate.get("filename") or candidate.get("name") or "")
                if _etag_matches(file, candidate):
                    if reserved_by_self or is_new or (
                        not location["shouldMove"] and name in candidate_names and not has_snapshot
                    ):
                        verified.append(candidate)
                    # 其余情况（根目录预存/目标目录预存异名）不挪不改名
                    continue
                if name in candidate_names:
                    if reserved_by_self or is_new or (not location["shouldMove"] and not has_snapshot):
                        verified.append(candidate)
                    continue  # 有快照的预存同名文件：不是这次落盘的，不抢
                if is_new or reserved_by_self:
                    size_only.append(candidate)
            found: Optional[Dict[str, Any]] = None
            claim_verified = True
            for candidate in verified:
                if self._try_reserve_claim(file, _candidate_id(candidate)):
                    found = candidate
                    break
            if found is None and len(size_only) > 1:
                _add_unique_task_log(
                    self.task, "warn",
                    f"目录里有 {len(size_only)} 个提交后新建的同大小文件，无法确定哪个是"
                    f"离线落盘的，不凭大小认领：{_display_path(file)}",
                )
                continue
            if found is None and len(size_only) == 1:
                candidate = size_only[0]
                candidate_id = _candidate_id(candidate)
                candidate_name = str(candidate.get("filename") or candidate.get("name") or "")
                allowed = self._claim_reserved_by(file, candidate_id) or _name_related(candidate_name, file)
                if not allowed:
                    # 同大小并发在飞：落盘文件归属无法区分，不凭大小抢
                    ambiguous_peer = any(
                        item.file is not file
                        and not item.done and not item.failed and item.submitted
                        and int(item.file.get("size") or 0) == expected_size
                        for item in self.offline.items
                    )
                    if ambiguous_peer:
                        _add_unique_task_log(
                            self.task, "warn",
                            f"有同大小文件同时在离线中，落盘归属无法区分，暂不凭大小认领：{_display_path(file)}",
                        )
                    else:
                        # 大小-only 必须离线状态明确 done（未完成/未知都不抢）
                        status = await self.offline._offline_status_once(self.pan123, file)
                        allowed = status == "done"
                if allowed and self._try_reserve_claim(file, candidate_id):
                    found = candidate
                    claim_verified = False
            if not found:
                continue
            # 已预留：移动/改名失败时预留保留，下一轮同一文件仍能认回，
            # 其他同大小文件抢不走
            target_name = _rename_target_name(file)
            current_name = str(found.get("filename") or found.get("name") or "")
            if location["shouldMove"]:
                await self.pan123.move_files([found["fileId"]], target_dir_id)
                self.dir_cache.invalidate_dir(dir_id)
                self.dir_cache.invalidate_dir(target_dir_id)
                if prefetched_lists is not None:
                    prefetched_lists.pop(dir_id, None)
                    prefetched_lists.pop(target_dir_id, None)
                if prefetched_index is not None:
                    prefetched_index.pop(dir_id, None)
                    prefetched_index.pop(target_dir_id, None)
            final_name = current_name
            if current_name != target_name:
                if await self._safe_rename(found, target_name, target_dir_id):
                    final_name = target_name
                else:
                    _add_task_log(
                        self.task, "warn",
                        f"目标目录已有同名文件，保留落盘名 {current_name}（未改回 {target_name}）：{_display_path(file)}",
                    )
            if claim_verified:
                action = "发现已离线完成文件并移动改名" if location["shouldMove"] else "发现已离线完成文件并认领"
            else:
                action = "发现提交后新建的同大小文件并认领（未核对名字/etag）"
            _add_task_log(
                self.task, "info",
                f"{action}：{current_name} -> {_display_path(file)}",
            )
            return {**found, "filename": final_name, "_claimVerified": claim_verified}
        return None

def _is_final_pipeline_status(task: Dict[str, Any]) -> bool:
    return task.get("status") in ("success", "partial", "failed")
