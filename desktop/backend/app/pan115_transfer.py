import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import math
import os
import random
import re
import time
from contextlib import asynccontextmanager
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Set, Tuple, TypedDict

import httpx
from urllib.parse import parse_qs, quote, urlparse, urlencode

from .netproxy import format_error, pan_proxy_kwargs

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
_SHARE_RE = re.compile(
    r"https?://(?:www\.)?(?:115cdn\.com|115\.com)/s/[^\s<>\"']+", re.IGNORECASE
)
_CODE_RE = re.compile(
    r"(?:提取码|访问码|密码|password|receive[_\s-]?code|code|pwd)[=：:\s]*([A-Za-z0-9]{4,8})",
    re.IGNORECASE,
)
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    " (KHTML, like Gecko) Safari/537.36 Chrome/142.0.0.0 OpenList/425.6.30"
)
PAN123_OFFLINE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_SHARE_SNAP_URL = "https://webapi.115.com/share/snap"
_SHARE_DOWN_WEB_URL = "https://webapi.115.com/share/downurl"
_SHARE_DOWN_APP_URL = "https://proapi.115.com/app/share/downurl"
_SHARE_DOWN_CHROME_URL = "https://proapi.115.com/2.0/share/downurl"
_LOCAL_FILES_URL = "https://webapi.115.com/files"
_LOCAL_GETID_URL = "https://webapi.115.com/files/getid"
_LOCAL_DOWN_CHROME_URL = "https://proapi.115.com/app/chrome/downurl"
_LOCAL_DELETE_URL = "https://webapi.115.com/rb/delete"
_USER_INFO_URL = "https://my.115.com/?ct=ajax&ac=get_user_aq"
def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    """环境变量数值解析兜底：非法/inf/越界都不许在 import 期崩掉整个服务。"""
    try:
        value = float(str(os.environ.get(name, "")).strip())
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value):
        return default
    return max(lo, min(hi, int(value)))


# 分享目录展开的页间节流与瞬时错误重试参数；目录多的分享连发请求会触发 115 风控
PAN115_SHARE_LIST_INTERVAL_MS = _env_int("PAN115_SHARE_LIST_INTERVAL_MS", 300, 0, 10000)
PAN115_SHARE_LIST_MAX_ATTEMPTS = _env_int("PAN115_SHARE_LIST_MAX_ATTEMPTS", 3, 1, 5)
PAN115_SHARE_LIST_RETRY_BASE_MS = _env_int("PAN115_SHARE_LIST_RETRY_BASE_MS", 2000, 0, 30000)
# 分页/递归安全上限：服务端忽略 offset 或目录成环时不许无限循环
PAN115_MAX_LIST_PAGES = 5000
PAN115_MAX_DIR_DEPTH = 64
PAN115_DIR_CONCURRENCY = 3
# 本地盘扁平枚举（服务端递归一次列全子树，参考 p115 iter_files：cur=0 + 大页 + count 分页）
PAN115_LOCAL_FLAT_PAGE_SIZE = _env_int("PAN115_LOCAL_FLAT_PAGE_SIZE", 10000, 100, 10000)
# 扁平响应里文件夹条目上限保护：超大目录只做回退保护，不无限建 dir_map
PAN115_LOCAL_FLAT_MAX_DIRS = _env_int("PAN115_LOCAL_FLAT_MAX_DIRS", 200000, 1000, 1000000)
# 逐目录递归核实的单页大小（权威路径；115 单目录 1000 条一页足够且响应稳定）
PAN115_LOCAL_DIR_PAGE_SIZE = _env_int("PAN115_LOCAL_DIR_PAGE_SIZE", 1000, 100, 1000)
# 所有 115 列表类请求的进程级并发上限：多任务同时枚举时不叠加突发
PAN115_ENUM_GLOBAL_CONCURRENCY = _env_int("PAN115_ENUM_GLOBAL_CONCURRENCY", 2, 1, 4)


class Pan115CooldownPending(RuntimeError):
    """115 账号处于风控冷却期：不原地等待，交回上层把文件退回排队稍后再取链。

    账号级冷却闸/慢启动/连击清零仍由 TransferService._enqueue_pan115_download
    维护，这里只负责“冷却期间不占着提交位/不堵其他文件”。
    """

    def __init__(self, retry_after_ms: float, message: str = "115 账号取直链冷却中") -> None:
        super().__init__(message)
        self.retry_after_ms = max(0.0, float(retry_after_ms or 0.0))


# 进程级共享 115 请求节拍状态（按 cookie 指纹，跨 client 实例/跨模块共用）：
# 枚举列表、取直链、删源、清理都必须经过同一把节拍闸，避免同账号并发突发。
_THROTTLE_STATES: Dict[str, Dict[str, Any]] = {}
_MAX_TRACKED_ACCOUNTS = 256
_ENUM_GATE_STATE: Dict[str, Any] = {"loop_id": 0, "sem": None}


@asynccontextmanager
async def pan115_enum_gate():
    """全进程 115 列表类请求并发闸（每事件循环独立 Semaphore）。"""
    loop_id = id(asyncio.get_running_loop())
    if _ENUM_GATE_STATE.get("loop_id") != loop_id or _ENUM_GATE_STATE.get("sem") is None:
        _ENUM_GATE_STATE["loop_id"] = loop_id
        _ENUM_GATE_STATE["sem"] = asyncio.Semaphore(PAN115_ENUM_GLOBAL_CONCURRENCY)
    sem = _ENUM_GATE_STATE["sem"]
    async with sem:
        yield


async def pan115_account_pace(cookie: str, interval_ms: int) -> None:
    """账号级 115 请求节拍：同一 cookie 的任意 115 请求（枚举/取链/删源/清理）
    串行且相邻两次开始至少隔 interval_ms（持锁睡眠，先到先得）。

    节流状态按 cookie 指纹进程级共享并用 Lock 串行，多任务/多 client 实例
    不会各自算 elapsed 同时放行。
    """
    interval_ms = max(0, int(interval_ms or 0))
    if interval_ms <= 0:
        return
    state = pan115_throttle_state(cookie)
    async with state["lock"]:
        wait_ms = interval_ms - (time.monotonic() - state["last_at"]) * 1000
        if wait_ms > 0:
            await asyncio.sleep(wait_ms / 1000)
        state["last_at"] = time.monotonic()

_G_KEY_L = bytes([0x78, 0x06, 0xAD, 0x4C, 0x33, 0x86, 0x5D, 0x18, 0x4C, 0x01, 0x3F, 0x46])
_RSA_RAND_KEY = bytes(16)
_RSA_KEY = bytes([0x8D, 0xA5, 0xA5, 0x8D])
_G_KTS = bytes(
    [
        0xF0, 0xE5, 0x69, 0xAE, 0xBF, 0xDC, 0xBF, 0x8A, 0x1A, 0x45, 0xE8, 0xBE, 0x7D, 0xA6, 0x73, 0xB8,
        0xDE, 0x8F, 0xE7, 0xC4, 0x45, 0xDA, 0x86, 0xC4, 0x9B, 0x64, 0x8B, 0x14, 0x6A, 0xB4, 0xF1, 0xAA,
        0x38, 0x01, 0x35, 0x9E, 0x26, 0x69, 0x2C, 0x86, 0x00, 0x6B, 0x4F, 0xA5, 0x36, 0x34, 0x62, 0xA6,
        0x2A, 0x96, 0x68, 0x18, 0xF2, 0x4A, 0xFD, 0xBD, 0x6B, 0x97, 0x8F, 0x4D, 0x8F, 0x89, 0x13, 0xB7,
        0x6C, 0x8E, 0x93, 0xED, 0x0E, 0x0D, 0x48, 0x3E, 0xD7, 0x2F, 0x88, 0xD8, 0xFE, 0xFE, 0x7E, 0x86,
        0x50, 0x95, 0x4F, 0xD1, 0xEB, 0x83, 0x26, 0x34, 0xDB, 0x66, 0x7B, 0x9C, 0x7E, 0x9D, 0x7A, 0x81,
        0x32, 0xEA, 0xB6, 0x33, 0xDE, 0x3A, 0xA9, 0x59, 0x34, 0x66, 0x3B, 0xAA, 0xBA, 0x81, 0x60, 0x48,
        0xB9, 0xD5, 0x81, 0x9C, 0xF8, 0x6C, 0x84, 0x77, 0xFF, 0x54, 0x78, 0x26, 0x5F, 0xBE, 0xE8, 0x1E,
        0x36, 0x9F, 0x34, 0x80, 0x5C, 0x45, 0x2C, 0x9B, 0x76, 0xD5, 0x1B, 0x8F, 0xCC, 0xC3, 0xB8, 0xF5,
    ]
)
_RSA_N = int(
    "0x8686980c0f5a24c4b9d43020cd2c22703ff3f450756529058b1cf88f09b8602136477198a6e2683149659bd122c33592fdb5ad47944ad1ea4d36c6b172aad6338c3bb6ac6227502d010993ac967d1aef00f0c8e038de2e4d3bc2ec368af2e9f10a6f1eda4f7262f136420c07c331b871bf139f74f3010e3c4fe57df3afb71683",
    16,
)
_RSA_E = 0x10001


# ---------------------------------------------------------------------------
# 类型定义
# ---------------------------------------------------------------------------
class TransferFile(TypedDict):
    id: str
    name: str
    size: int
    sha1: Optional[str]
    path: List[str]
    status: str
    parentDirId: Optional[str]


class Pan115ShareLink(TypedDict):
    url: str
    clean_url: str
    share_code: str
    receive_code: Optional[str]


# ---------------------------------------------------------------------------
# 公开函数
# ---------------------------------------------------------------------------
def extract_115_links(text: str) -> List[Pan115ShareLink]:
    links: List[Pan115ShareLink] = []
    seen: Dict[str, Pan115ShareLink] = {}
    value = str(text or "")
    matches = list(_SHARE_RE.finditer(value))

    for index, match in enumerate(matches):
        raw = _trim_link(match.group(0))
        share_code = _extract_share_code(raw)
        if not share_code:
            continue

        receive_code = None
        try:
            url = urlparse(raw)
            params = parse_qs(url.query)
            receive_code = (
                params.get("password", [None])[0]
                or params.get("pwd", [None])[0]
                or params.get("code", [None])[0]
            )
        except Exception:
            m = _CODE_RE.search(raw)
            receive_code = m.group(1) if m else None

        if receive_code is None:
            # 提取码只在本链接之后、下一个链接之前的片段里找，避免多链接串话；
            # 单链接时兼容旧行为（全文找）；多链接时首个链接还可看它之前的片段
            # （"提取码：xxxx 链接1 链接2" 这种写法，码不可能属于更早的链接）。
            segment_end = matches[index + 1].start() if index + 1 < len(matches) else len(value)
            m = _CODE_RE.search(value[match.end():segment_end])
            if m is None and len(matches) == 1:
                m = _CODE_RE.search(value)
            if m is None and index == 0 and len(matches) > 1:
                m = _CODE_RE.search(value[:match.start()])
            receive_code = m.group(1) if m else None

        existing = seen.get(share_code.lower())
        if existing is not None:
            # 同一分享重复出现时，后一条可能才带提取码：补齐而不是丢弃
            if receive_code and not existing.get("receive_code"):
                existing["receive_code"] = receive_code
                existing["clean_url"] = f"https://115cdn.com/s/{existing['share_code']}?password={quote(receive_code)}"
            continue
        clean_url = f"https://115cdn.com/s/{share_code}"
        if receive_code:
            clean_url += f"?password={quote(receive_code)}"
        link: Pan115ShareLink = {
            "url": raw,
            "clean_url": clean_url,
            "share_code": share_code,
            "receive_code": receive_code,
        }
        seen[share_code.lower()] = link
        links.append(link)

    return links


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------
class Pan115TransferClient:
    def __init__(self, cookie: str, list_interval_ms: int = PAN115_SHARE_LIST_INTERVAL_MS):
        self._cookie = cookie
        # 115 大分享单页响应大且慢，httpx 默认 5 秒读超时会直接掐断解析阶段；
        # 不跟随重定向：3xx 按错误抛，避免被重定向到内网地址（SSRF）且不复检
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(60.0, connect=10.0), follow_redirects=False,
            trust_env=False, **pan_proxy_kwargs(),
        )
        self._list_interval_ms = max(0, min(10000, _int_value(list_interval_ms, PAN115_SHARE_LIST_INTERVAL_MS)))
        self._last_list_at = 0.0
        self._cached_user_id = ""
        self._closed = False

    async def close(self) -> None:
        # quiet + 幂等：finally 里重复 close / 已断开都不许掩盖原始异常
        if self._closed:
            return
        self._closed = True
        try:
            await self._client.aclose()
        except Exception:
            pass

    async def __aenter__(self) -> "Pan115TransferClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    async def inspect_and_flatten(
        self, link: Pan115ShareLink,
        on_file: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    ) -> Dict[str, Any]:
        """遍历分享目录。传 on_file 时逐个文件回调（边发现边搬），不再全量收集。"""
        if not self._cookie.strip():
            raise ValueError("请先配置 115 Cookie")
        if not link.get("receive_code"):
            raise ValueError("115 分享缺少提取码；请在同一条消息里带上提取码")

        files: List[TransferFile] = []
        share_code = link["share_code"]
        receive_code = link["receive_code"]
        root = await self._list(share_code, receive_code, "", 1000, 0)

        root_data = root.get("data") if isinstance(root.get("data"), dict) else {}
        share_info = root_data.get("shareinfo") if isinstance(root_data.get("shareinfo"), dict) else {}
        title = share_info.get("share_title")
        actual_receive_code = share_info.get("receive_code") or receive_code

        visited_dirs: Set[str] = set()
        seen_file_ids: Set[str] = set()
        list_sem = asyncio.Semaphore(PAN115_DIR_CONCURRENCY)
        emit_lock = asyncio.Lock()

        # 根目录与子目录统一走翻页遍历，避免根条目超过 1000 时被静默截断；
        # 子目录保守并发（信号量只罩列表请求，不罩递归，避免父占满名额死锁），
        # on_file 仍串行回调，保持调用方背压/去重语义不变
        async def visit(dir_id: str, path: List[str], first_page: Optional[Dict[str, Any]] = None, depth: int = 0) -> None:
            if depth > PAN115_MAX_DIR_DEPTH:
                raise ValueError(f"115 分享目录深度超过 {PAN115_MAX_DIR_DEPTH} 层，疑似目录成环，已停止遍历")
            if dir_id in visited_dirs:
                return
            visited_dirs.add(dir_id)
            offset = 0
            page = first_page
            page_signatures: Set[Any] = set()
            for _page_no in range(PAN115_MAX_LIST_PAGES):
                if page is None:
                    async with list_sem:
                        page = await self._list(share_code, actual_receive_code, dir_id, 1000, offset)
                page_data = page.get("data") if isinstance(page.get("data"), dict) else {}
                page_list = page_data.get("list") if isinstance(page_data.get("list"), list) else []
                signature = tuple(
                    str(item.get("cid") or item.get("fid") or item.get("n") or "") if isinstance(item, dict) else ""
                    for item in page_list
                )
                if signature and signature in page_signatures:
                    raise ValueError("115 分享列表分页重复（服务端未推进 offset），已停止遍历以免无限循环")
                page_signatures.add(signature)
                child_dirs: List[Any] = []
                for item in page_list:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("n") or "").strip()
                    if not name:
                        continue
                    is_dir = _int_value(item.get("fc"), 1) == 0
                    if is_dir:
                        child_dir_id = str(item.get("cid") or item.get("fid") or "")
                        if child_dir_id and child_dir_id not in visited_dirs:
                            child_dirs.append((child_dir_id, [*path, name]))
                        continue
                    file_id = str(item.get("fid") or "")
                    if not file_id or file_id in seen_file_ids:
                        continue
                    seen_file_ids.add(file_id)
                    record: Dict[str, Any] = {
                        "id": file_id,
                        "name": name,
                        "size": _int_value(item.get("s"), 0),
                        "sha1": str(item.get("sha")).lower() if item.get("sha") else None,
                        "path": path,
                        "status": "pending",
                    }
                    async with emit_lock:
                        if on_file is not None:
                            await on_file(record)
                        else:
                            files.append(record)
                if child_dirs:
                    await _gather_children(
                        [visit(cid, cpath, None, depth + 1) for cid, cpath in child_dirs]
                    )
                offset += len(page_list)
                # 本页不满 limit 即最后一页；count 只在与 offset 恰好相等时才可信，
                # 缺失/偏小（只计文件不计目录等）时不能靠它截断满页
                if len(page_list) < 1000:
                    break
                total_count = _int_value(page_data.get("count"), 0)
                if total_count and offset == total_count:
                    break
                page = None
            else:
                raise ValueError(f"115 分享列表分页超过 {PAN115_MAX_LIST_PAGES} 页，已停止遍历")

        await visit("", [], root)
        return {"title": title, "receive_code": actual_receive_code, "files": files}

    async def inspect_local_path(
        self,
        path_115: str,
        exclude_suffixes: Optional[Iterable[str]] = None,
        exclude_cids: Optional[Iterable[str]] = None,
        on_file: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    ) -> Dict[str, Any]:
        """遍历 115 本地盘目录。传 on_file 时逐个文件回调（边发现边搬）。

        枚举分两步，正确性优先：
        1. 先试扁平枚举（cur=0 大页）。只有「返回了文件且完全没有子目录」才直接采信
           （这类目录扁平结果就是完整单层清单）；真机实测带子目录时 cur=0 只返回直属
           条目、不递归子树，若据此判 0 文件会把非空目录误判为空目录假成功。
        2. 其余情况（0 文件、存在子目录、扁平异常）一律回退「逐目录递归」作为权威
           路径：按 cid 逐目录列举并分页，直到每个子目录都核实过。枚举接口出错或
           分页重复直接抛错，任务 failed，不能按空目录 success。
        排除后缀/排除目录在枚举期剪枝，早于取直链/秒传/离线提交。
        目录存在、枚举成功且核实后 0 个可搬运文件时返回 0 文件（由上层按空目录正常完成）。
        """
        if not self._cookie.strip():
            raise ValueError("请先配置 115 Cookie")

        normalized_path = _normalize_115_local_path(path_115)
        root_cid = await self.get_local_dir_id(normalized_path)
        suffixes = _normalize_suffixes(exclude_suffixes or [])
        skipped_cids = {str(value).strip() for value in (exclude_cids or []) if str(value).strip()}
        files: List[TransferFile] = []
        dir_map: Dict[str, Dict[str, Any]] = {}
        seen_file_ids: Set[str] = set()
        emit_lock = asyncio.Lock()

        async def emit_file(file: TransferFile) -> None:
            async with emit_lock:
                if on_file is not None:
                    await on_file(file)
                else:
                    files.append(file)

        # 扁平结果先缓冲，只有确认完整才回放，避免回退时重复产出同一文件
        flat_buffer: List[TransferFile] = []
        flat_dir_map: Dict[str, Dict[str, Any]] = {}
        flat_seen: Set[str] = set()
        flat_pages = 0
        flat_files = 0
        flat_dirs = 0
        flat_error: Optional[Exception] = None

        async def buffer_flat_file(file: TransferFile) -> None:
            flat_buffer.append(file)

        try:
            flat_meta = await self._collect_local_flat(
                root_cid, suffixes, skipped_cids, buffer_flat_file, flat_dir_map, flat_seen
            )
            flat_pages = int(flat_meta.get("pages") or 0)
            flat_files = int(flat_meta.get("files") or 0)
            flat_dirs = max(0, len(flat_dir_map) - 1)
            logger.info(
                "115 本地盘扁平枚举完成：%s，%s 页，%s 个目录，%s 个文件",
                normalized_path, flat_pages, flat_dirs, flat_files,
            )
        except Exception as error:
            flat_error = error
            logger.warning(
                "115 本地盘扁平枚举异常，回退逐目录递归核实：%s（%s）",
                normalized_path, format_error(error),
            )

        if flat_error is None and flat_dirs == 0 and flat_files > 0:
            for file in flat_buffer:
                await emit_file(file)
            return {
                "title": _local_path_title(normalized_path),
                "local_path": normalized_path,
                "root_cid": root_cid,
                "files": files,
                "dir_map": flat_dir_map,
                "strategy": "flat",
                "pages": flat_pages,
            }

        if flat_error is None:
            logger.warning(
                "115 本地盘扁平枚举未覆盖子目录，回退逐目录递归核实：%s（%s 个目录，%s 个文件）",
                normalized_path, flat_dirs, flat_files,
            )

        try:
            rec_meta = await self._collect_local_recursive(
                root_cid, suffixes, skipped_cids, emit_file, dir_map, seen_file_ids
            )
        except Exception as error:
            # 逐目录核实是权威路径：它也失败时必须让任务 failed，不能落入 0 文件 success
            if flat_error is not None:
                raise RuntimeError(
                    f"逐目录递归核实失败：{format_error(error)}（扁平枚举亦失败：{format_error(flat_error)}）"
                ) from error
            raise
        rec_pages = int(rec_meta.get("pages") or 0)
        rec_files = int(rec_meta.get("files") or 0)
        rec_dirs = int(rec_meta.get("dirs") or 0)
        logger.info(
            "115 本地盘逐目录递归核实完成：%s，%s 页，%s 个目录，%s 个文件",
            normalized_path, rec_pages, rec_dirs, rec_files,
        )
        return {
            "title": _local_path_title(normalized_path),
            "local_path": normalized_path,
            "root_cid": root_cid,
            "files": files,
            "dir_map": dir_map,
            "strategy": "recursive",
            "pages": rec_pages,
        }

    async def _collect_local_recursive(
        self,
        root_cid: str,
        suffixes: Set[str],
        skipped_cids: Set[str],
        emit_file: Callable[[TransferFile], Awaitable[None]],
        dir_map: Dict[str, Dict[str, Any]],
        seen_file_ids: Set[str],
    ) -> Dict[str, Any]:
        """逐目录递归列举（权威路径）：按 cid 逐目录列举+分页，逐个核实全部子目录。

        返回 {"pages": n, "files": m, "dirs": d}；分页重复/超上限/接口错误直接抛错，
        由上层把任务标为失败（绝不按空目录成功）。
        """
        from collections import deque

        root = str(root_cid)
        page_size = PAN115_LOCAL_DIR_PAGE_SIZE
        dir_map[root] = {"cid": root, "parentCid": "", "name": "", "path": []}
        queue: deque = deque([(root, [])])
        pages = 0
        emitted = 0
        dirs = 0

        while queue:
            cid, rel_path = queue.popleft()
            offset = 0
            total_count: Optional[int] = None
            page_signatures: Set[Any] = set()
            while True:
                if pages >= PAN115_MAX_LIST_PAGES:
                    raise ValueError(f"115 本地盘逐目录列表分页超过上限 {PAN115_MAX_LIST_PAGES} 页，已停止遍历")
                page = await self.list_local_dir(cid, page_size, offset)
                pages += 1
                items = _local_list_items(page)
                if not items:
                    break
                signature = tuple(_local_item_signature(item) for item in items) + (len(items),)
                if signature in page_signatures:
                    raise ValueError("115 本地盘逐目录列表分页重复（服务端未推进 offset），已停止遍历")
                page_signatures.add(signature)
                new_count = _local_list_count(page, -1)
                if new_count >= 0:
                    if total_count is None:
                        total_count = new_count
                    elif new_count != total_count:
                        logger.warning(
                            "115 本地盘逐目录列表 count 漂移：%s -> %s（cid=%s，offset=%s）",
                            total_count, new_count, cid, offset,
                        )
                        total_count = max(total_count, new_count)
                for item in items:
                    name = _local_item_name(item)
                    if not name:
                        continue
                    if _local_item_is_dir(item):
                        child_cid = _local_item_dir_id(item)
                        if not child_cid or child_cid == root or child_cid == cid:
                            continue
                        if child_cid in skipped_cids or child_cid in dir_map:
                            continue  # 排除目录整棵子树剪枝；已登记防成环/重复
                        if len(dir_map) >= PAN115_LOCAL_FLAT_MAX_DIRS:
                            raise ValueError(f"115 本地盘目录数超过 {PAN115_LOCAL_FLAT_MAX_DIRS} 上限，已停止")
                        child_path = [*rel_path, name]
                        dir_map[child_cid] = {
                            "cid": child_cid,
                            "parentCid": cid,
                            "name": name,
                            "path": child_path,
                        }
                        dirs += 1
                        queue.append((child_cid, child_path))
                        continue
                    # 排除规则在枚举期剪枝：早于秒传/取直链/离线提交
                    if suffixes and _file_suffix(name) in suffixes:
                        continue
                    file_id = _local_item_file_id(item)
                    if not file_id or file_id in seen_file_ids:
                        continue
                    seen_file_ids.add(file_id)
                    file: TransferFile = {
                        "id": file_id,
                        "name": name,
                        "size": _int_value(
                            item.get("s")
                            or item.get("fs")
                            or item.get("file_size")
                            or item.get("size")
                            or 0
                        ),
                        "sha1": _local_item_sha1(item) or None,
                        "path": list(rel_path),
                        "status": "pending",
                        "parentDirId": cid,
                    }
                    pick_code = _local_item_pickcode(item)
                    if pick_code:
                        file["pickCode"] = pick_code  # type: ignore[typeddict-unknown-key]
                    file["sourceType"] = "115_local"  # type: ignore[typeddict-unknown-key]
                    file["localFileId"] = file_id  # type: ignore[typeddict-unknown-key]
                    emitted += 1
                    await emit_file(file)
                offset += len(items)
                if len(items) < page_size and (total_count is None or offset >= total_count):
                    break

        return {"pages": pages, "files": emitted, "dirs": dirs}

    async def _collect_local_flat(
        self,
        root_cid: str,
        suffixes: Set[str],
        skipped_cids: Set[str],
        emit_file: Callable[[TransferFile], Awaitable[None]],
        dir_map: Dict[str, Dict[str, Any]],
        seen_file_ids: Set[str],
    ) -> Dict[str, Any]:
        """扁平枚举（cur=0 服务端递归）实现，流式产出全部文件与目录映射。

        返回 {"pages": n, "files": m}；分页重复/超过安全上限/接口错误直接抛错，
        由上层决定是否回退逐目录递归核实（真机 cur=0 仅返回直属条目，不能单独作为
        全子树完整性的依据）。
        """
        from collections import deque

        root = str(root_cid)
        page_size = PAN115_LOCAL_FLAT_PAGE_SIZE

        dir_nodes: Dict[str, Tuple[str, str]] = {root: ("", "")}
        folder_children: Dict[str, List[str]] = {}
        paths: Dict[str, List[str]] = {root: []}
        resolved_dirs: Set[str] = {root}
        unexpanded_dirs: deque = deque([root])
        expand_queued: Set[str] = {root}
        # 每个父目录已展开到 folder_children 的第几个子目录：子目录条目晚到（父目录
        # 已在更早的页展开过）时只增量展开新增部分，不整表重扫
        expanded_upto: Dict[str, int] = {}
        # 被排除目录的子孙目录 cid（整棵子树剪枝，文件静默跳过不刷未解析告警）
        excluded_descendants: Set[str] = set()
        pending_by_dir: Dict[str, List[TransferFile]] = {}
        emitted = 0

        def schedule_expand(cid: str) -> None:
            if cid in resolved_dirs and cid not in expand_queued:
                expand_queued.add(cid)
                unexpanded_dirs.append(cid)

        def drain() -> None:
            # 1) 展开所有已确定路径、但尚未展开子目录的目录（子目录条目可能晚于文件
            #    甚至晚于父目录条目所在页到达：晚到的子目录会让父目录重新入队）
            while unexpanded_dirs:
                cid = unexpanded_dirs.popleft()
                expand_queued.discard(cid)
                children = folder_children.get(cid, [])
                start = expanded_upto.get(cid, 0)
                for child in children[start:]:
                    if child in skipped_cids or child in resolved_dirs:
                        continue
                    name = (dir_nodes.get(child) or ("", ""))[0]
                    paths[child] = [*paths[cid], name]
                    resolved_dirs.add(child)
                    dir_map.setdefault(
                        child,
                        {
                            "cid": child,
                            "parentCid": (dir_nodes.get(child) or ("", ""))[1],
                            "name": name,
                            "path": list(paths[child]),
                        },
                    )
                    schedule_expand(child)
                expanded_upto[cid] = len(children)
            # 2) 父目录路径已确定的文件全部就绪（按页增量产出，不攒全量）
            for cid in list(pending_by_dir.keys()):
                if cid not in resolved_dirs:
                    continue
                for file in pending_by_dir.pop(cid) or []:
                    file["path"] = list(paths[cid])
                    pending_by_dir_ready.append(file)

        pending_by_dir_ready: List[TransferFile] = []

        def register_dir(cid: str, name: str, pid: str) -> None:
            if not cid or cid == root or cid in skipped_cids:
                return
            if pid in skipped_cids or pid in excluded_descendants:
                excluded_descendants.add(cid)
                return  # 被排除目录的子树整体剪枝
            if cid in dir_nodes:
                return
            if len(dir_nodes) >= PAN115_LOCAL_FLAT_MAX_DIRS:
                raise ValueError(f"115 本地盘扁平枚举文件夹数超过 {PAN115_LOCAL_FLAT_MAX_DIRS} 上限，已停止")
            dir_nodes[cid] = (name, pid)
            if pid:
                folder_children.setdefault(pid, []).append(cid)
                schedule_expand(pid)  # 父目录可能早已展开过，晚到的子目录要重新入队

        dir_map[root] = {"cid": root, "parentCid": "", "name": "", "path": []}
        offset = 0
        total_count: Optional[int] = None
        pages = 0
        page_signatures: Set[Any] = set()
        max_pages = min(PAN115_MAX_LIST_PAGES, max(1, (PAN115_LOCAL_FLAT_MAX_DIRS // max(1, page_size)) + 200))
        while pages < max_pages:
            page = await self.list_local_dir_flat(root, page_size, offset)
            pages += 1
            items = _local_list_items(page)
            if not items:
                break
            signature = tuple(_local_item_signature(item) for item in items) + (len(items),)
            if signature in page_signatures:
                raise ValueError("115 本地盘扁平列表分页重复（服务端未推进 offset），已停止遍历以免无限循环")
            page_signatures.add(signature)
            new_count = _local_list_count(page, -1)
            if new_count >= 0:
                if total_count is None:
                    total_count = new_count
                elif new_count != total_count:
                    # count 漂移：只放大不缩小地更新并告警（参考 p115）。
                    # 若并发删除导致 count 调小，直接把截止线拉到 offset 之前会提前停、
                    # 漏掉后面的真实条目；保持旧上限继续翻页，由短页/空页兜底终止。
                    logger.warning(
                        "115 本地盘扁平枚举 count 漂移：%s -> %s（offset=%s）", total_count, new_count, offset
                    )
                    total_count = max(total_count, new_count)
            for item in items:
                name = _local_item_name(item)
                if not name:
                    continue
                if _local_item_is_dir(item):
                    child_cid = _local_item_dir_id(item)
                    if not child_cid or child_cid == root:
                        continue
                    pid = str(item.get("pid") or item.get("parent_id") or "").strip()
                    register_dir(child_cid, name, pid)
                    continue
                parent = str(item.get("cid") or item.get("parent_id") or item.get("pid") or "").strip()
                if parent in skipped_cids or parent in excluded_descendants:
                    continue
                # 排除规则在枚举期剪枝：早于秒传/取直链/离线提交
                if suffixes and _file_suffix(name) in suffixes:
                    continue
                file_id = _local_item_file_id(item)
                if not file_id or file_id in seen_file_ids:
                    continue
                seen_file_ids.add(file_id)
                file: TransferFile = {
                    "id": file_id,
                    "name": name,
                    "size": _int_value(
                        item.get("s")
                        or item.get("fs")
                        or item.get("file_size")
                        or item.get("size")
                        or 0
                    ),
                    "sha1": _local_item_sha1(item) or None,
                    "path": [],
                    "status": "pending",
                    "parentDirId": parent or root,
                }
                pick_code = _local_item_pickcode(item)
                if pick_code:
                    file["pickCode"] = pick_code  # type: ignore[typeddict-unknown-key]
                file["sourceType"] = "115_local"  # type: ignore[typeddict-unknown-key]
                file["localFileId"] = file_id  # type: ignore[typeddict-unknown-key]
                pending_by_dir.setdefault(parent or root, []).append(file)
            drain()
            for ready in pending_by_dir_ready:
                emitted += 1
                await emit_file(ready)
            pending_by_dir_ready.clear()
            offset += len(items)
            # 终止判定：只有“短页 + 已到 count（或无 count）”才算结束。
            # 满页即使 offset 已等于 count 也再翻一页：count 少报/漂移时不会漏掉尾部条目，
            # 下一页为空会在循环开头 break；count 准确时短页已直接命中，不多发请求。
            if len(items) < page_size and (total_count is None or offset >= total_count):
                break
        else:
            raise ValueError(f"115 本地盘扁平列表分页超过上限 {max_pages} 页，已停止遍历")

        drain()
        for ready in pending_by_dir_ready:
            emitted += 1
            await emit_file(ready)
        pending_by_dir_ready.clear()

        unresolved = [cid for cid in pending_by_dir if cid not in paths]
        if unresolved:
            # 孤儿文件（父目录条目缺失/成环）：只告警，不阻塞已解析文件
            logger.warning("115 本地盘扁平枚举有 %s 个目录的父子关系未解析，相关文件未入队", len(unresolved))

        return {"pages": pages, "files": emitted}

    async def get_local_dir_id(self, path_115: str) -> str:
        normalized_path = _normalize_115_local_path(path_115)
        if normalized_path.startswith("cid:"):
            cid = normalized_path[4:].strip()
            if not cid:
                raise ValueError("115 本地盘目录不存在：cid:")
            return cid
        if normalized_path in {"", "/"}:
            return "0"
        data = await self._request_json(_LOCAL_GETID_URL, "115 本地盘目录解析", params={"path": normalized_path.strip("/")})
        file_id = data.get("id")
        payload = data.get("data") if isinstance(data.get("data"), dict) else {}
        file_id = file_id or payload.get("file_id") or payload.get("id") or payload.get("cid")
        if not str(file_id or "").strip():
            raise ValueError(f"115 本地盘目录不存在：{normalized_path}")
        return str(file_id)

    async def list_local_dir(self, dir_id: str, limit: int, offset: int) -> Dict[str, Any]:
        # 本地盘列表走共享节拍（_request_json 内）+ 全局枚举并发闸
        async with pan115_enum_gate():
            return await self._request_json(
                _LOCAL_FILES_URL,
                "115 本地盘列表",
                params=_local_list_params(dir_id, limit, offset),
            )

    async def list_local_dir_flat(self, dir_id: str, limit: int, offset: int) -> Dict[str, Any]:
        """本地盘扁平递归列举（服务端 cur=0 递归子树，一次分页拿整个子树）。

        参数与 p115.iter_files 对齐：cur=0（不限当前目录）、type=0(全部，
        含文件夹，用于还原相对路径)、show_dir=1、count_folders=1、大页。
        """
        async with pan115_enum_gate():
            return await self._request_json(
                _LOCAL_FILES_URL,
                "115 本地盘列表(扁平)",
                params=_local_list_params(dir_id, limit, offset, recursive=True),
            )

    async def get_local_download_url(self, pick_code: str) -> str:
        pick_code = str(pick_code or "").strip()
        if not pick_code:
            raise ValueError("115 本地盘文件缺少 pickcode，无法取直链")
        payload = {
            "pickcode": pick_code,
            "user_id": await self.get_user_id(),
        }
        response = await self._client.post(
            _LOCAL_DOWN_CHROME_URL,
            data={"data": pan115_rsa_encrypt(json.dumps(payload, ensure_ascii=False))},
            headers={
                "accept": "application/json",
                "content-type": "application/x-www-form-urlencoded",
                "cookie": self._cookie,
                "user-agent": PAN123_OFFLINE_USER_AGENT,
            },
        )
        raw = await _read_json_response(response, "115 本地盘取直链")
        _assert_pan115_ok(response, raw, "115 本地盘取直链")
        data = raw.get("data")
        if isinstance(data, str):
            try:
                data = json.loads(pan115_rsa_decrypt(data))
            except Exception as error:
                logger.warning("115 本地盘取直链 RSA 解密失败", extra={"error": str(error)})
                raise ValueError("115 本地盘取直链响应解密失败（协议错误）") from error
        download_url = _extract_download_url(data)
        if not download_url:
            raise ValueError("115 本地盘未返回文件直链")
        if _is_private_download_url(download_url):
            raise ValueError("115 返回了局域网直链，已跳过")
        return download_url

    async def delete_local_files(self, file_ids: Iterable[str]) -> None:
        ids = [str(value).strip() for value in file_ids if str(value).strip()]
        if not ids:
            return
        form: Dict[str, str] = {"ignore_warn": "1"}
        for index, file_id in enumerate(ids):
            form[f"fid[{index}]"] = file_id
        data = await self._request_json(
            _LOCAL_DELETE_URL,
            "115 本地盘删除源文件",
            method="POST",
            data=form,
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
        if data.get("state") is False:
            raise ValueError(data.get("error") or data.get("message") or "115 本地盘删除源文件失败")

    async def get_user_id(self) -> str:
        if self._cached_user_id:
            return self._cached_user_id
        match = re.search(r"(?:^|;\s*)UID=([^;]+)", self._cookie, re.IGNORECASE)
        if match:
            self._cached_user_id = match.group(1)
            return self._cached_user_id
        data = await self._request_json(_USER_INFO_URL, "115 用户信息")
        payload = data.get("data") if isinstance(data.get("data"), dict) else {}
        user_id = data.get("uid") or data.get("user_id") or payload.get("uid") or payload.get("user_id") or payload.get("id")
        if not str(user_id or "").strip():
            raise ValueError("115 Cookie 中缺少 UID，且用户信息接口未返回用户 ID")
        self._cached_user_id = str(user_id)
        return self._cached_user_id

    async def get_download_url(
        self, share_code: str, receive_code: str, file_id: str
    ) -> str:
        payload = {
            "share_code": share_code,
            "receive_code": receive_code,
            "file_id": file_id,
            "dl": "1",
        }

        errors: List[str] = []
        fetcher_map = {
            "app": lambda: self._fetch_app_download_url(payload, share_code, receive_code),
            "chrome": lambda: self._fetch_chrome_download_url(payload, share_code, receive_code),
            "web": lambda: self._fetch_web_download_url(payload, share_code, receive_code),
        }
        # 成功端点记忆/健康评分：上次成功的端点优先，少试错、少触发风控
        fetchers = [(label, fetcher_map[label]) for label in order_pan115_download_endpoints(self._cookie, list(fetcher_map))]

        for label, fetcher in fetchers:
            try:
                download_url = await fetcher()
                if not download_url:
                    record_pan115_download_endpoint(self._cookie, label, False)
                    errors.append(f"{label}：未返回直链")
                    continue
                if _is_private_download_url(download_url):
                    record_pan115_download_endpoint(self._cookie, label, False)
                    errors.append(f"{label}：115 返回了局域网直链，已跳过")
                    continue
                record_pan115_download_endpoint(self._cookie, label, True)
                return download_url
            except Exception as error:
                # 账号失效/分享失效/限流/风控网页换端点也一样，立即短路，
                # 别三端点全试再拼一串重复错误（风控期三端点全试等于把
                # 风控命中放大三倍，2026-12-22 实测）；这类错误与
                # 端点健康无关，不记失败分
                if classify_pan115_account_error(error) in ("expired", "share_gone", "file_gone") or is_pan115_risk_control_error(error):
                    raise
                record_pan115_download_endpoint(self._cookie, label, False)
                errors.append(f"{label}：{error or type(error).__name__}")

        raise ValueError("；".join(dict.fromkeys(errors)) or "115 未返回文件直链")

    # -----------------------------------------------------------------------
    # 私有方法
    # -----------------------------------------------------------------------
    async def _fetch_app_download_url(
        self, payload: Dict[str, str], share_code: str, receive_code: str
    ) -> str:
        response = await self._client.post(
            _SHARE_DOWN_APP_URL,
            data={"data": pan115_rsa_encrypt(json.dumps(payload))},
            headers={
                "accept": "application/json",
                "content-type": "application/x-www-form-urlencoded",
                "cookie": self._cookie,
                "referer": f"https://115.com/s/{share_code}?password={receive_code}&",
                "user-agent": _USER_AGENT,
            },
        )
        raw = await _read_json_response(response, "115 app downurl")
        if not response.is_success or raw.get("state") is False or not _errno_ok(raw.get("errno")):
            raise ValueError(_pan115_error_message(raw, response.status_code, "115 app downurl"))

        data = raw.get("data")
        if isinstance(data, str):
            try:
                data = json.loads(pan115_rsa_decrypt(data))
            except Exception as error:
                logger.warning("115 app downurl RSA 解密失败", extra={"error": str(error)})
                raise ValueError("115 app downurl 响应解密失败（协议错误）") from error
        return _extract_download_url(data)

    async def _fetch_chrome_download_url(
        self, payload: Dict[str, str], share_code: str, receive_code: str
    ) -> str:
        url = f"{_SHARE_DOWN_CHROME_URL}?{urlencode(payload)}"
        data = await self._fetch_json(url, share_code, receive_code)
        return _extract_download_url(data.get("data"))

    async def _fetch_web_download_url(
        self, payload: Dict[str, str], share_code: str, receive_code: str
    ) -> str:
        url = f"{_SHARE_DOWN_WEB_URL}?{urlencode(payload)}"
        data = await self._fetch_json(url, share_code, receive_code)
        return _extract_download_url(data.get("data"))

    async def _list(
        self, share_code: str, receive_code: str, dir_id: str, limit: int, offset: int
    ) -> Dict[str, Any]:
        params = {
            "share_code": share_code,
            "receive_code": receive_code,
            "cid": dir_id,
            "limit": str(limit),
            "asc": "0",
            "offset": str(offset),
            "format": "json",
        }
        url = f"{_SHARE_SNAP_URL}?{urlencode(params)}"
        # 页间节流（在 _fetch_json 内按账号统一节拍）+ 瞬时错误（超时/风控网页/频繁）
        # 指数退避重试；重试同样经过节拍，避免失败后连发
        last_error: Exception = ValueError("115 分享列表未请求")
        for attempt in range(1, PAN115_SHARE_LIST_MAX_ATTEMPTS + 1):
            try:
                async with pan115_enum_gate():
                    data = await self._fetch_json(url, share_code, receive_code)
                if not data.get("data"):
                    raise ValueError(data.get("error") or data.get("message") or "115 分享列表为空或无权限访问")
                return data
            except Exception as error:
                last_error = error
                if attempt >= PAN115_SHARE_LIST_MAX_ATTEMPTS or not _is_transient_share_list_error(error):
                    raise
                backoff_ms = PAN115_SHARE_LIST_RETRY_BASE_MS * attempt
                await asyncio.sleep((backoff_ms + random.uniform(0, backoff_ms * 0.3)) / 1000)
        raise last_error

    async def _throttle_share_list(self) -> None:
        # 统一到账号级共享节拍：本 client 的枚举、取直链、删源/清理，
        # 以及 transfer_service 的取直链入口共用同一把闸（同 cookie 互不并发突发）
        if self._list_interval_ms <= 0:
            return
        await pan115_account_pace(self._cookie, self._list_interval_ms)
        self._last_list_at = time.monotonic()

    async def _fetch_json(self, url: str, share_code: str, receive_code: str) -> Dict[str, Any]:
        await self._throttle_share_list()
        response = await self._client.get(
            url,
            headers={
                "accept": "application/json",
                "cookie": self._cookie,
                "referer": f"https://115.com/s/{share_code}?password={receive_code}&",
                "user-agent": _USER_AGENT,
            },
        )
        data = await _read_json_response(response, _pan115_api_label(url))
        if not response.is_success or data.get("state") is False or not _errno_ok(data.get("errno")):
            raise ValueError(_pan115_error_message(data, response.status_code, _pan115_api_label(url)))
        return data

    async def _request_json(
        self,
        url: str,
        label: str,
        method: str = "GET",
        params: Optional[Dict[str, str]] = None,
        data: Optional[Dict[str, str]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        # 本地盘列目录/目录解析此前一次连接超时就整任务失败（分享列表有重试、
        # 本地盘没有，2026-12-18/19/21 三次空错误失败）。GET 幂等请求按
        # transient 分类指数退避重试，与分享列表同一套参数；非 GET 不重试，
        # 避免删除等写操作重复执行。
        attempts = PAN115_SHARE_LIST_MAX_ATTEMPTS if method.upper() == "GET" else 1
        last_error: Optional[Exception] = None
        for attempt in range(1, attempts + 1):
            try:
                # 每次实际请求前都过账号节拍（含重试），重试不会绕过节流
                await self._throttle_share_list()
                response = await self._client.request(
                    method,
                    url,
                    params=params,
                    data=data,
                    headers={
                        "accept": "application/json, text/plain, */*",
                        "cookie": self._cookie,
                        "user-agent": _USER_AGENT,
                        **(headers or {}),
                    },
                )
                payload = await _read_json_response(response, label)
                _assert_pan115_ok(response, payload, label)
                return payload
            except Exception as error:
                last_error = error
                if attempt >= attempts or classify_pan115_account_error(error) != "transient":
                    raise
                delay_ms = PAN115_SHARE_LIST_RETRY_BASE_MS * (2 ** (attempt - 1))
                logger.warning(
                    "%s 暂时失败，%s 秒后重试（第 %s/%s 次）：%s",
                    label, delay_ms / 1000, attempt, attempts, format_error(error),
                )
                await asyncio.sleep(delay_ms / 1000)
        assert last_error is not None
        raise last_error


# ---------------------------------------------------------------------------
# 辅助函数
# ---------------------------------------------------------------------------
class Pan115WebpageError(ValueError):
    """115 返回 HTML 风控/验证页：结构化标记为 transient，先重试/换端点，
    不直接判 Cookie 失效。classify 优先认此标记，不依赖文案。"""

    pan115_error_kind = "transient"


async def _gather_children(coros: List[Awaitable[None]]) -> None:
    """并发跑子目录遍历：任一失败立即取消其余，避免出错后仍在后台回调 on_file。"""
    tasks = [asyncio.ensure_future(coro) for coro in coros]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _read_json_response(response: httpx.Response, label: str) -> Dict[str, Any]:
    text = response.text
    trimmed = text.strip()
    if not trimmed:
        raise ValueError(f"{label} 返回空响应（HTTP {response.status_code}）")
    try:
        payload = json.loads(trimmed)
    except json.JSONDecodeError:
        if re.match(r"<!doctype|<html", trimmed, re.IGNORECASE):
            # 文案不写「Cookie 失效」：自家文案会命中 expired 正则，把临时
            # 风控误判成账号失效（P1）；结构化标记 + 风控网页关键词双保险
            raise Pan115WebpageError(
                f"{label} 返回了网页页面（风控网页，HTTP {response.status_code}），可能是接口临时风控或需要验证，请稍后重试"
            )
        raise ValueError(f"{label} 返回的不是 JSON（HTTP {response.status_code}）")
    if not isinstance(payload, dict):
        raise ValueError(
            f"{label} 返回非对象 JSON（HTTP {response.status_code}，类型 {type(payload).__name__}）"
        )
    return payload


def _errno_ok(value: Any) -> bool:
    """errno 成功判定：115 有时把 errno 发成字符串 "0"，与整数 0 等价。"""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() in ("", "0")
    try:
        return int(value) == 0
    except (TypeError, ValueError, OverflowError):
        return False


def _pan115_error_message(payload: Dict[str, Any], status_code: int, label: str) -> str:
    """错误信息尽量带 errno 与 HTTP 码，便于分类与排查。"""
    message = str(payload.get("error") or payload.get("message") or payload.get("msg") or "").strip()
    if not message:
        message = f"{label} 请求失败"
    errno = payload.get("errno")
    if errno is not None and not _errno_ok(errno):
        message = f"[errno {errno}] {message}"
    return f"{message}（HTTP {status_code}）"


def _assert_pan115_ok(response: httpx.Response, payload: Dict[str, Any], label: str) -> None:
    if response.is_success and payload.get("state") is not False and _errno_ok(payload.get("errno")):
        return
    raise ValueError(_pan115_error_message(payload, response.status_code, label))


# 进程级节流状态：cookie 指纹 -> {"lock", "last_at", "loop_id"}（定义在模块顶部，
# 与 pan115_account_pace 共用）。Lock 绑定事件循环，循环变化时重建。


def _cookie_fingerprint(cookie: str) -> str:
    return hashlib.sha1(str(cookie or "").strip().encode("utf-8")).hexdigest()[:16]


def _prune_tracked(mapping: Dict[str, Any]) -> None:
    """进程级按账号字典上限：超限淘汰最旧条目，防 cookie 轮换导致无界增长。"""
    while len(mapping) > _MAX_TRACKED_ACCOUNTS:
        mapping.pop(next(iter(mapping)), None)


def pan115_throttle_state(cookie: str) -> Dict[str, Any]:
    """共享节流状态（pan115.py 与本模块共用同一份）：同 cookie 跨模块
    请求共用 last_at+Lock，速率不再翻倍。"""
    fingerprint = _cookie_fingerprint(cookie)
    loop_id = id(asyncio.get_running_loop())
    state = _THROTTLE_STATES.get(fingerprint)
    if state is None or state["loop_id"] != loop_id:
        state = {"lock": asyncio.Lock(), "last_at": 0.0, "loop_id": loop_id}
        _THROTTLE_STATES[fingerprint] = state
        _prune_tracked(_THROTTLE_STATES)
    return state


_throttle_state = pan115_throttle_state

# 账号健康/成功端点记忆：cookie 指纹 -> {label: {ok, fail, last_ok, updated}}
_ENDPOINT_HEALTH: Dict[str, Dict[str, Dict[str, float]]] = {}


def record_pan115_download_endpoint(cookie: str, label: str, ok: bool) -> None:
    fingerprint = _cookie_fingerprint(cookie)
    entry = _ENDPOINT_HEALTH.setdefault(fingerprint, {})
    stat = entry.setdefault(label, {"ok": 0.0, "fail": 0.0, "last_ok": 0.0, "updated": 0.0})
    now = time.monotonic()
    if ok:
        stat["ok"] += 1
        stat["last_ok"] = now
    else:
        stat["fail"] += 1
    stat["updated"] = now
    # 衰减防历史包袱永久压制某端点
    if stat["ok"] + stat["fail"] > 100:
        stat["ok"] *= 0.5
        stat["fail"] *= 0.5
    _prune_tracked(_ENDPOINT_HEALTH)


def order_pan115_download_endpoints(cookie: str, labels: List[str]) -> List[str]:
    entry = _ENDPOINT_HEALTH.get(_cookie_fingerprint(cookie)) or {}
    if not entry:
        return list(labels)
    default_rank = {label: index for index, label in enumerate(labels)}

    def score(label: str) -> Any:
        stat = entry.get(label) or {}
        return (-(stat.get("ok", 0.0) - stat.get("fail", 0.0)), -stat.get("last_ok", 0.0), default_rank[label])

    return sorted(labels, key=score)


def pan115_account_health_score(cookie: str) -> float:
    """账号健康分（-1..1，无记录为 0）：供上层排序/冷却参考，本模块不据此拦截。"""
    entry = _ENDPOINT_HEALTH.get(_cookie_fingerprint(cookie)) or {}
    ok = sum(stat.get("ok", 0.0) for stat in entry.values())
    fail = sum(stat.get("fail", 0.0) for stat in entry.values())
    if ok + fail <= 0:
        return 0.0
    return (ok - fail) / (ok + fail)


# 115 账号（Cookie）失效的典型特征：未登录错误码 990001、"需要登录"类文案
_PAN115_EXPIRED_ERROR_RE = re.compile(
    r"\[errno\s*990001?\]|需要登录|请重新登录|未登录|登录已失效|登录失效|登录状态失效|账号未登录|请登录"
    r"|\bHTTP\s*401\b|cookie\s*(?:已)?失效",
    re.IGNORECASE,
)
# 瞬时错误：限流/风控网页/超时/404（直链过期常见），可重试；网页页面也可能是
# 临时风控，先重试再换号。英文词与数字码都加词边界，避免 "rate" 命中
# "separate"、"429" 命中 errno/文件 ID 中的子串等误判。
_PAN115_TRANSIENT_ERROR_RE = re.compile(
    r"操作频繁|请稍后|频繁|too\s+many|\brate[-\s]?limit\w*|\b429\b|\b404\b|错误页|返回了网页页面"
    # web 端点偶发 50029「版本过低」只说明该端点不可用，app/chrome 端点
    # 或换号重试仍可成功，按 transient 处理而非直接判文件失败
    r"|\[errno\s*50029\]|版本过低"
    r"|局域网直链|直链预检[^。；]*\b(?:403|404|429)\b|\bHTTP\s*(?:403|404|429|5\d\d)\b"
    r"|\btimed?\s*out\b|\btimeout\b|\b\w*timeout\w*\b|连接(?:超时|失败|被重置|重置)|网络(?:异常|超时|错误)",
    re.IGNORECASE,
)
# 限流子集：换端点/换接口只会加重限流，应立即短路而不是三端点全试
_PAN115_RATE_LIMIT_ERROR_RE = re.compile(
    r"操作频繁|请稍后|频繁|too\s+many|\brate[-\s]?limit\w*|\b429\b",
    re.IGNORECASE,
)
# 分享本身已失效（取消/不存在/过期）：换号、冷却账号都无意义，与账号健康无关；
# 例如 [errno 4100010] 分享已取消，可能混在多接口拼接的复合报错里
_PAN115_SHARE_GONE_ERROR_RE = re.compile(
    r"\[errno\s*4100010\]|分享已取消|分享已被取消|分享不存在|分享已过期|分享已失效",
    re.IGNORECASE,
)
# 源文件本身已不在 115 上（errno 50015 文件不存在或已删除）：终态错误，
# 重试/换号/冷却账号都无意义，直接报「源文件已删除」（2026-12-19 悠悠式实测）
_PAN115_FILE_GONE_ERROR_RE = re.compile(
    r"\[errno\s*50015\]|文件不存在或已删除|源文件已删除",
    re.IGNORECASE,
)


def is_pan115_rate_limited_error(error: Exception) -> bool:
    return bool(_PAN115_RATE_LIMIT_ERROR_RE.search(str(error)))


def is_pan115_risk_control_error(error: Exception) -> bool:
    """115 风控/限流拦截（风控网页、操作频繁、429）：账号级信号，
    应整批暂停取直链冷却，而不是逐文件重试耗尽失败次数。
    与普通 transient（超时、直链过期 404）区分：后者不触发冷却。"""
    message = str(error)
    if "风控网页" in message or "返回了网页页面" in message:
        return True
    return bool(_PAN115_RATE_LIMIT_ERROR_RE.search(message))


def _is_transient_share_list_error(error: Exception) -> bool:
    return classify_pan115_account_error(error) == "transient"


def classify_pan115_account_error(error: Exception) -> str:
    """分类 115 账号错误：expired（Cookie 失效）/ transient（限流风控）/ share_gone（分享失效）/ file_gone（源文件已删除）/ other。"""
    message = str(error)
    if _PAN115_FILE_GONE_ERROR_RE.search(message):
        return "file_gone"
    if _PAN115_SHARE_GONE_ERROR_RE.search(message):
        # 分享取消/不存在时复合报错里可能同时出现"返回了网页页面"，须先判分享失效，避免误冷却账号
        return "share_gone"
    # 结构化标记优先于文案正则：自家风控网页错误绝不能被文案里的词误判 expired
    kind = getattr(error, "pan115_error_kind", "")
    if kind in ("transient", "expired", "share_gone", "file_gone"):
        return str(kind)
    # 风控网页（HTML 页）先于 expired：旧文案含「Cookie 失效」曾把临时风控
    # 误判账号失效、transient 重试永远轮不到（P1）；复合报错被 str() 拼接后
    # 结构化标记丢失，靠关键词兜底
    if "风控网页" in message or "返回了网页页面" in message:
        return "transient"
    if _PAN115_EXPIRED_ERROR_RE.search(message):
        return "expired"
    # 网络层异常按类型判 transient，不依赖文案（httpx 超时/连接错误文案不稳定）
    if isinstance(error, (httpx.TransportError, asyncio.TimeoutError, TimeoutError, ConnectionError)):
        return "transient"
    if _PAN115_TRANSIENT_ERROR_RE.search(message):
        return "transient"
    return "other"


def _pan115_api_label(url_str: str) -> str:
    parsed = urlparse(url_str)
    if "/share/snap" in parsed.path:
        return "115 分享列表"
    if "/share/downurl" in parsed.path:
        return "115 取直链"
    return "115 API"


def _trim_link(value: str) -> str:
    return re.sub(r"[)，。；;,\])]+$", "", value)


def _extract_share_code(value: str) -> Optional[str]:
    try:
        url = urlparse(value)
        parts = [p for p in url.path.split("/") if p]
        if not parts or parts[0] != "s":
            return None
        return parts[1] if len(parts) > 1 else None
    except Exception:
        m = re.search(r"/s/([A-Za-z0-9]+)", value, re.IGNORECASE)
        return m.group(1) if m else None


def _extract_download_url(data: Any) -> str:
    return _find_http_url(data, 0)


def _normalize_115_local_path(path: str) -> str:
    value = str(path or "").strip()
    if not value or value == "0":
        return "/"
    explicit_cid = re.match(r"^(?:cid|id):\s*(\d+)$", value, re.IGNORECASE)
    if explicit_cid:
        return f"cid:{explicit_cid.group(1)}"
    if value.isdigit():
        return f"cid:{value}"
    return "/" + value.strip("/")


def _local_path_title(path: str) -> str:
    normalized = _normalize_115_local_path(path)
    if normalized.startswith("cid:"):
        return f"115 本地盘 CID {normalized[4:]}"
    if normalized == "/":
        return "115 本地盘"
    return normalized.rstrip("/").rsplit("/", 1)[-1] or "115 本地盘"


def _local_list_params(dir_id: str, limit: int, offset: int, recursive: bool = False) -> Dict[str, str]:
    params = {
        "aid": "1",
        "cid": str(dir_id or "0"),
        "limit": str(limit),
        "offset": str(offset),
        "show_dir": "1",
        "count_folders": "1",
        "record_open_time": "1",
        "format": "json",
    }
    if recursive:
        # cur=0：列出当前目录及其全部子孙（服务端扁平递归）；type=0 全部（含文件夹，
        # 用于还原相对路径），p115 文档：指定 type/suffix 任一即默认 cur=0，这里显式传
        params["cur"] = "0"
        params["type"] = "0"
    return params


def _local_list_items(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    data = payload.get("data")
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("list", "data", "items", "files"):
            value = data.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    for key in ("list", "items", "files"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _local_list_count(payload: Dict[str, Any], fallback: int) -> int:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    for value in (payload.get("count"), payload.get("file_count"), data.get("count"), data.get("file_count"), data.get("total")):
        number = _int_value(value, -1)
        if number >= 0:
            return number
    return fallback


def _local_item_name(item: Dict[str, Any]) -> str:
    return str(item.get("n") or item.get("fn") or item.get("file_name") or item.get("name") or "").strip()


def _local_item_is_dir(item: Dict[str, Any]) -> bool:
    if item.get("fc") is not None:
        return _int_value(item.get("fc"), 1) == 0
    if item.get("sha") is not None:
        return not str(item.get("sha") or "").strip()
    if item.get("sha1") is not None:
        return not str(item.get("sha1") or "").strip()
    if item.get("file_sha1") is not None:
        return not str(item.get("file_sha1") or "").strip()
    return not any(item.get(key) for key in ("fid", "file_id", "s", "fs", "file_size", "size"))


def _local_item_dir_id(item: Dict[str, Any]) -> str:
    return str(item.get("cid") or item.get("category_id") or item.get("fid") or item.get("file_id") or item.get("id") or "").strip()


def _local_item_file_id(item: Dict[str, Any]) -> str:
    return str(item.get("fid") or item.get("file_id") or item.get("id") or "").strip()


def _local_item_signature(item: Dict[str, Any]) -> str:
    """分页重复检测用的条目指纹。

    注意：115 文件条目的 cid 是“父目录 id”，fid 才是文件自身 id（文件夹相反）。
    旧写法优先取 cid 会让同一目录下的一整页文件全得到同一个指纹，导致第二页
    被误判为“重复页”。这里按类型取自身 id，并带名字兜底。
    """
    name = _local_item_name(item)
    if _local_item_is_dir(item):
        return f"d:{_local_item_dir_id(item) or name}:{name}"
    return f"f:{_local_item_file_id(item) or name}:{name}"


def _local_item_sha1(item: Dict[str, Any]) -> str:
    return str(item.get("sha") or item.get("sha1") or item.get("file_sha1") or "").strip().lower()


def _local_item_pickcode(item: Dict[str, Any]) -> str:
    return str(item.get("pc") or item.get("pick_code") or item.get("pickcode") or "").strip()


def _normalize_suffixes(values: Iterable[str]) -> Set[str]:
    suffixes: Set[str] = set()
    for value in values:
        for part in re.split(r"[\s,;，；]+", str(value or "")):
            cleaned = part.strip().lower().lstrip(".")
            if cleaned:
                suffixes.add(cleaned)
    return suffixes


def _file_suffix(name: str) -> str:
    value = str(name or "").rsplit(".", 1)
    return value[1].lower() if len(value) == 2 else ""


def _int_value(value: Any, fallback: int = 0) -> int:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return fallback
    # inf/nan/超大数：int(inf) 抛 OverflowError 曾直接崩调用方
    if not math.isfinite(number) or abs(number) > 9.3e18:
        return fallback
    return int(number)


# 直链只接受明确字段，避免把响应里任意 URL（分享页/头像/跳转链接）误当直链；
# download_url 类字段优先于通用 url（url 常是分享页/预览页）
_DOWNLOAD_URL_KEYS = ("download_url", "downloadUrl", "downurl", "down_url", "file_url", "fileUrl", "url")


def _find_http_url(value: Any, depth: int = 0, _allow_str: bool = True) -> str:
    # 全树收集候选按字段优先级选最优，而不是先到先得：顶层 url 不能压过
    # 嵌套的 download_url
    best: List[Any] = [len(_DOWNLOAD_URL_KEYS) + 1, ""]
    stack: List[Any] = [(value, depth, _allow_str)]
    visited = 0
    while stack and visited < 500:
        current, current_depth, allow_str = stack.pop()
        visited += 1
        if current is None or current_depth > 6:
            continue
        if isinstance(current, str):
            trimmed = current.strip()
            if allow_str and re.match(r"^https?://", trimmed, re.IGNORECASE):
                rank = len(_DOWNLOAD_URL_KEYS)  # 裸字符串直链优先级低于明确字段
                if rank < best[0]:
                    best = [rank, trimmed]
            continue
        if isinstance(current, list):
            for item in reversed(current):
                stack.append((item, current_depth + 1, True))
            continue
        if isinstance(current, dict):
            for rank, key in enumerate(_DOWNLOAD_URL_KEYS):
                candidate = current.get(key)
                if isinstance(candidate, str) and re.match(r"^https?://", candidate.strip(), re.IGNORECASE):
                    if rank < best[0]:
                        best = [rank, candidate.strip()]
                    break
            for nested in reversed(list(current.values())):
                if isinstance(nested, (dict, list)):
                    stack.append((nested, current_depth + 1, False))
    return str(best[1])


def _is_private_download_url(value: str) -> bool:
    try:
        url = urlparse(value)
        if url.scheme not in ("http", "https"):
            return True
        host = (url.hostname or "").strip().lower().rstrip(".")
        if url.username or url.password:
            return True  # 直链不应带凭据，防 user@host 混淆
        if (
            not host
            or host == "localhost"
            or host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa", ".intranet", ".corp", ".home"))
            or "%" in host
            or "_" in host
        ):
            return True
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            # 数字/十六进制形式的 IP 字面量（2130706433、0x7f000001、0177.0.0.1）
            # 不是合法域名，115 CDN 不会这样下发，一律按私网拒绝
            if re.fullmatch(r"[0-9.]+", host) or re.fullmatch(r"0x[0-9a-f]+", host):
                return True
            # 无点单标签主机名只可能在内网解析
            return "." not in host
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            ip = mapped
        return bool(
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
            or not ip.is_global  # CGNAT 100.64/10 等非全局地址
        )
    except Exception:
        return True


# ---------------------------------------------------------------------------
# RSA 加密/解密（纯 Python int/bytes 实现，无外部依赖）
# ---------------------------------------------------------------------------
def pan115_rsa_encrypt(value: str) -> str:
    tmp = _xor_bytes(value.encode("utf-8"), _RSA_KEY)[::-1]
    xored = _RSA_RAND_KEY + _xor_bytes(tmp, _G_KEY_L)
    return base64.b64encode(_rsa_transform_blocks(xored, 117, 128, True)).decode("ascii")


def pan115_rsa_decrypt(value: str) -> str:
    data = _rsa_transform_blocks(base64.b64decode(value), 128, 0, False)
    body = data[16:]
    key = _rsa_gen_key(data[:16], 12)
    tmp = _xor_bytes(body, key)[::-1]
    return _xor_bytes(tmp, _RSA_KEY).decode("utf-8")


def _rsa_transform_blocks(input_data: bytes, in_size: int, out_size: int, encrypt: bool) -> bytes:
    chunks: List[bytes] = []
    for offset in range(0, len(input_data), in_size):
        block = input_data[offset : offset + in_size]
        if encrypt:
            number = _pad_pkcs1(block)
        else:
            number = _buffer_to_big_int(block)
        transformed = pow(number, _RSA_E, _RSA_N)
        if encrypt:
            chunks.append(_big_int_to_buffer(transformed, out_size))
        else:
            plain = _big_int_to_buffer(transformed)
            zero_index = plain.find(b"\x00")
            if zero_index >= 0:
                chunks.append(plain[zero_index + 1 :])
            else:
                chunks.append(plain)
    return b"".join(chunks)


def _pad_pkcs1(block: bytes) -> int:
    if len(block) > 117:
        raise ValueError("115 RSA block too large")
    padded = b"\x00" + bytes([2]) * (126 - len(block)) + b"\x00" + block
    return _buffer_to_big_int(padded)


def _rsa_gen_key(rand_key: bytes, length: int = 4) -> bytes:
    key = bytearray(length)
    row = length * (length - 1)
    index = 0
    for i in range(length):
        x = (rand_key[i] + _G_KTS[index]) & 0xFF
        key[i] = _G_KTS[row] ^ x
        row -= length
        index += length
    return bytes(key)


def _xor_bytes(source: bytes, key: bytes) -> bytes:
    out = bytearray(source)
    remainder = len(source) & 3
    if remainder:
        _xor_chunk(source, key, out, 0, remainder)
    start = remainder
    while start < len(source):
        length = min(len(key), len(source) - start)
        _xor_chunk(source, key, out, start, length)
        start += len(key)
    return bytes(out)


def _xor_chunk(source: bytes, key: bytes, out: bytearray, start: int, length: int) -> None:
    value = _buffer_to_big_int(source[start : start + length]) ^ _buffer_to_big_int(key[:length])
    out[start : start + length] = _big_int_to_buffer(value, length)


def _buffer_to_big_int(buffer: bytes) -> int:
    if not buffer:
        return 0
    return int(buffer.hex() or "0", 16)


def _big_int_to_buffer(value: int, size: int = 0) -> bytes:
    hex_str = f"{value:x}"
    if len(hex_str) % 2:
        hex_str = "0" + hex_str
    buf = bytes.fromhex(hex_str) if hex_str != "0" else b"\x00"
    if size and len(buf) < size:
        buf = b"\x00" * (size - len(buf)) + buf
    if size:
        buf = buf[-size:]
    return buf
