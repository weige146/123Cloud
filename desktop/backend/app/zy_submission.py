"""臻影（zy4k.com）会员投稿：站点客户端、会话、缓存、123 分享草稿构建与批量任务。

移植自 APP 的 `openapi/Zy4kProtocol.ets`、`repository/ZySubmissionRepository.ets`、
`viewmodel/ZySubmitViewModel.ets` 与 `viewmodel/ZyBatchSubmitViewModel.ets`，只保留投稿链路
（APP 里「臻影搜索转存」不在本次移植范围）。

与 APP 的差异只在数据来源：
- 登录态：APP 用 WebView 读投稿页 `ZY_THEME` 与 Cookie；123Cloud 后端用配置里的 Cookie
  直连投稿页 HTML 解析同一份 `ZY_THEME`（ajaxUrl / nonce / loggedIn），流程与刷新口径不变。
- 草稿：APP 从 123 云盘文件与本地媒体探测取事实；123Cloud 从 123 分享链接读取目录结构
  （文件夹 / 体积 / 文件夹名与文件名的 TMDB ID / 同目录外挂字幕），备注与勾选项走同一套
  `zy_text.zy_submission_tags`，没有本机媒体探测时 facts / extras 为空，不臆造字幕轨道。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, quote, urlparse

import httpx

from .session_store import SessionStore, utc_now_iso
from . import recognition_core
from .submission import (
    FASTLINK_RE,
    PWD_RE,
    TMDB_ID_RE,
    WEB_SHARE_LINK_RE,
    clean_title,
    extract_share_password,
    extract_submission_links,
    extract_title_year,
    fetch_share_items,
    get_share_key,
    infer_submission_media_type,
    normalize_submission_link,
    normalize_web_share_url,
    recognize_submission_metadata,
    trim_link,
)
from .zy_protocol import (
    ZY4K_BROWSER_USER_AGENT,
    ZY4K_DEFAULT_POINTS,
    ZY4K_SITE,
    ZY4K_SUBMIT_PAGE,
    ZY_BATCH_CONCURRENCY,
    ZY_BATCH_SUBMIT_GAP_MS,
    ZY_EXTRA_NOTE_MAX_LENGTH,
    ZY_FOLDER_ONLY_MESSAGE,
    ZY_GUESS_CACHE_TTL_MS,
    ZY_GUESS_FILES_TIMEOUT_MS,
    ZY_GUESS_TIMEOUT_MS,
    ZY_PROBE_CACHE_TTL_MS,
    ZY_SEARCH_CACHE_TTL_MS,
    build_submit_fields,
    clamp_points,
    encode_zy_form,
    extract_zy_theme_nonce,
    extract_zy_theme_session,
    film_pool_miss_message,
    guess_from_reply,
    is_zy_batch_abort_message,
    merge_draft_guess,
    merge_zy_guess,
    parse_film_search_items,
    parse_submit_result,
    parse_zy_probe,
    pick_auto_film,
    rejected_from_draft,
    sanitize_zy_draft,
    sanitize_zy_film,
    zy_number_of,
    zy_text_of,
    batch_progress_text,
    summarize_batch,
    typed_candidates,
)
from .zy_text import SUBTITLE_EXTENSIONS, zy_size_text, zy_submission_tags

logger = logging.getLogger(__name__)

ZY_SUBMIT_CONFIG_KEY = "zySubmitConfig"
ZY_SUBMIT_SESSION_KEY = "zySubmitSession"
ZY_BATCH_MAX_ITEMS = 100
ZY_SHARE_MAX_FOLDERS = 200
ZY_SHARE_FETCH_CONCURRENCY = 3
ZY_NO_TMDB_ID_MESSAGE = "文件夹名里没有 TMDB ID，不能投稿"
ZY_BATCH_MANUAL_CHOICE_MESSAGE = "站点匹配到 {count} 部影片，请改成单条投稿选择"
ZY_BATCH_LOGIN_EXPIRED = "臻影登录已过期，请重新登录后再试"
ZY_BATCH_NEED_LOGIN = "尚未登录臻影：请先在上方配置并验证臻影 Cookie，再回来批量投稿"
ZY_SESSION_EXPIRED_NOTICE = "登录或页面校验已过期，请重新登录后继续"
ZY_BATCH_CANCEL_NOTICE = "已取消：未开始的项目不再发送，已提交的保留不撤回"

_VIDEO_EXT_RE = re.compile(
    r"\.(?:mkv|mk3d|mp4|m4v|avi|mov|qt|rmvb|rm|wmv|asf|flv|f4v|webm|mpeg|mpg|mpe|m2v|ts|m2ts|mts|m2t|tp|trp|rec|3gp|3g2|ogv|vob|divx|mxf|wtv)$",
    re.I,
)
_SEASON_FOLDER_LONG_RE = re.compile(r"^season[\s._-]*(\d{1,3})$", re.I)
_SEASON_FOLDER_SHORT_RE = re.compile(r"^s(\d{1,3})$", re.I)
_SEASON_FOLDER_CN_RE = re.compile(r"^第\s*(\d{1,3})\s*季$")
_SEASON_MARKERS = (
    re.compile(r"(?:^|[^A-Za-z0-9])s(\d{1,3})(?:[\s._-]?e\d{1,5})?(?![A-Za-z0-9])", re.I),
    re.compile(r"season[\s._-]*(\d{1,3})", re.I),
    re.compile(r"第\s*(\d{1,3})\s*季"),
)
_LINE_URL_RE = re.compile(r"https?://|123FLCPV2\$", re.I)


class ZyApiError(Exception):
    """站点业务失败的领域错误：保留 HTTP 状态与 `data.code`。"""

    def __init__(self, message: str, code: int = 0, reply_code: str = "") -> None:
        super().__init__(message)
        self.message = str(message or "")
        self.code = int(code or 0)
        self.reply_code = str(reply_code or "")

    @property
    def email_required(self) -> bool:
        return self.reply_code == "email_required"

    @property
    def needs_nonce_refresh(self) -> bool:
        return self.code == 403 and not self.email_required

    @property
    def session_expired(self) -> bool:
        return self.code in (401, 403) and not self.email_required


class ZyLoginRequired(Exception):
    """未登录 / Cookie 缺失 / 页面没读到登录态：调用方转成「需要登录」阶段。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class ZyDraftBlocked(Exception):
    """这次分享不能投稿（只支持文件夹等），不可重试。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class ZyDraftError(Exception):
    """读取分享失败（网络 / 提取码 / 123 接口异常），可重试。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class ZyRequestError(Exception):
    """接口参数/前置条件错误，带建议的 HTTP 状态码与可选错误码（login_required / session_expired）。"""

    def __init__(self, message: str, status: int = 400, code: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


class ZyBatchBusy(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


# ===== 传输层 =====


class ZyHttpResponse:
    def __init__(self, status: int, body: str) -> None:
        self.status = status
        self.body = body


class HttpxZyTransport:
    """httpx 传输层：默认 trust_env（本机代理环境变量对站点域名生效）。"""

    async def post(self, url: str, headers: Dict[str, str], body: str, timeout_ms: int) -> ZyHttpResponse:
        timeout = max(1.0, float(timeout_ms) / 1000.0)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.post(url, content=body.encode("utf-8"), headers=headers)
            return ZyHttpResponse(response.status_code, response.text)

    async def get(self, url: str, headers: Dict[str, str], timeout_ms: int) -> ZyHttpResponse:
        timeout = max(1.0, float(timeout_ms) / 1000.0)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.get(url, headers=headers)
            return ZyHttpResponse(response.status_code, response.text)


# ===== 协议客户端（逐条对齐 APP Zy4kProtocol） =====


class Zy4kProtocol:
    def __init__(
        self,
        session: Dict[str, Any],
        transport: Any,
        on_session_refreshed: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.session = session
        self.transport = transport
        self.on_session_refreshed = on_session_refreshed or (lambda _session: None)

    def current_session(self) -> Dict[str, Any]:
        return self.session

    async def search_by_tmdb(self, tmdb_id: str) -> List[Dict[str, Any]]:
        data = await self.call("film_search", [("q", f"tmdbid={tmdb_id}")])
        return parse_film_search_items(data.get("items"))

    async def probe_submit(self, url: str) -> Dict[str, Any]:
        data = await self.call("member_submit_probe", [("url", url)])
        return parse_zy_probe(data, ZY4K_SITE)

    async def probe_matched(self, url: str) -> int:
        data = await self.call("pan_probe", [("url", url)])
        return int(zy_number_of(data.get("matched")))

    async def guess(self, params: Dict[str, str]) -> Dict[str, Any]:
        data = await self.call("pan_guess", self._guess_fields(params))
        return guess_from_reply(data)

    async def guess_files(self, params: Dict[str, str]) -> Dict[str, Any]:
        data = await self.call("pan_guess_files", self._guess_fields(params))
        return guess_from_reply(data)

    async def submit(self, draft: Dict[str, Any], film: Dict[str, Any], edit_post_id: int = 0) -> Dict[str, Any]:
        fields = build_submit_fields(draft, film, edit_post_id)
        data = await self.call("member_submit", fields)
        return parse_submit_result(data)

    @staticmethod
    def _guess_fields(params: Dict[str, str]) -> List[Tuple[str, str]]:
        return [
            ("title", str(params.get("title") or "")),
            ("url", str(params.get("url") or "")),
            ("code", str(params.get("code") or "")),
            ("size", str(params.get("size") or "")),
            ("note", str(params.get("note") or "")),
        ]

    async def call(self, action: str, fields: Sequence[Tuple[str, str]], allow_refresh: bool = True) -> Dict[str, Any]:
        try:
            return await self.call_once(action, fields)
        except ZyApiError as error:
            if allow_refresh and error.needs_nonce_refresh:
                refreshed = await self.refresh_nonce()
                if refreshed:
                    return await self.call(action, fields, False)
            raise

    async def refresh_nonce(self) -> bool:
        try:
            headers = {
                "Cookie": str(self.session.get("cookie") or ""),
                "Referer": ZY4K_SUBMIT_PAGE,
                "User-Agent": ZY4K_BROWSER_USER_AGENT,
            }
            separator = "&" if "?" in ZY4K_SUBMIT_PAGE else "?"
            url = f"{ZY4K_SUBMIT_PAGE}{separator}_zy={int(time.time() * 1000)}"
            response = await self.transport.get(url, headers, 20000)
            if response.status != 200:
                return False
            nonce = extract_zy_theme_nonce(response.body)
            if not nonce or nonce == str(self.session.get("nonce") or ""):
                return False
            self.session["nonce"] = nonce
            self.on_session_refreshed(self.session)
            return True
        except Exception:
            return False

    async def call_once(self, action: str, fields: Sequence[Tuple[str, str]]) -> Dict[str, Any]:
        body = encode_zy_form(action, str(self.session.get("nonce") or ""), fields)
        headers = {
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Cookie": str(self.session.get("cookie") or ""),
            "Referer": ZY4K_SUBMIT_PAGE,
            "User-Agent": ZY4K_BROWSER_USER_AGENT,
        }
        try:
            response = await self.transport.post(
                str(self.session.get("ajaxUrl") or ""), headers, body, 20000
            )
        except Exception:
            raise ZyApiError("连不上站点，请检查网络后重试")
        try:
            reply = json.loads(response.body)
        except Exception:
            if response.status == 401:
                raise ZyApiError("请先登录后再操作", 401)
            if response.status == 403:
                raise ZyApiError("请求已过期，请刷新页面后重试", 403)
            raise ZyApiError("站点返回异常，请稍后再试", response.status)
        if not isinstance(reply, dict):
            raise ZyApiError("站点返回异常，请稍后再试", response.status)
        raw_data = reply.get("data")
        if isinstance(raw_data, str):
            data: Dict[str, Any] = {"message": raw_data}
        elif isinstance(raw_data, dict):
            data = raw_data
        else:
            data = {}
        message_raw = data.get("message")
        message = "" if message_raw is None else str(message_raw)
        if reply.get("success") is not True:
            raise ZyApiError(
                message if message else "站点返回异常，请稍后再试",
                response.status,
                zy_text_of(data.get("code")),
            )
        return data


async def fetch_submit_page_session(cookie: str, transport: Any = None) -> Dict[str, Any]:
    """读投稿页 `ZY_THEME`（等价 APP 的 WebView 会话脚本）：返回 ajaxUrl / nonce / loggedIn。"""
    transport = transport or HttpxZyTransport()
    headers = {
        "Cookie": cookie,
        "Referer": ZY4K_SUBMIT_PAGE,
        "User-Agent": ZY4K_BROWSER_USER_AGENT,
    }
    separator = "&" if "?" in ZY4K_SUBMIT_PAGE else "?"
    url = f"{ZY4K_SUBMIT_PAGE}{separator}_zy={int(time.time() * 1000)}"
    try:
        response = await transport.get(url, headers, 20000)
    except Exception:
        return {
            "ok": False, "loggedIn": False, "ajaxUrl": "", "nonce": "",
            "message": "连不上站点，请检查网络后重试",
        }
    if response.status != 200:
        return {
            "ok": False, "loggedIn": False, "ajaxUrl": "", "nonce": "",
            "message": f"投稿页面加载失败（HTTP {response.status}），请稍后重试",
        }
    theme = extract_zy_theme_session(response.body)
    if not theme["loggedIn"]:
        if not theme["ajaxUrl"] and not theme["nonce"]:
            message = "没读到登录信息：请确认已在浏览器登录 zy4k.com 并复制完整 Cookie（站点安全验证可能拦截了请求）"
        else:
            message = "未登录：请先在浏览器登录 zy4k.com 后复制 Cookie"
        return {"ok": True, "loggedIn": False, "ajaxUrl": theme["ajaxUrl"], "nonce": theme["nonce"], "message": message}
    return {"ok": True, "loggedIn": True, "ajaxUrl": theme["ajaxUrl"], "nonce": theme["nonce"], "message": ""}


# ===== 123 分享链接与草稿构建 =====


def cookie_fingerprint(cookie: str) -> str:
    return hashlib.sha256(str(cookie or "").encode("utf-8")).hexdigest()[:16]


def default_zy_config() -> Dict[str, Any]:
    return {
        "points": ZY4K_DEFAULT_POINTS,
        "extraNote": "",
        "finished": False,
        "semiAuto": True,
        "cookie": "",
        "updatedAt": "",
    }


def sanitize_zy_config(raw: Any, existing: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    output = default_zy_config()
    if isinstance(existing, dict):
        output.update({key: existing[key] for key in output if key in existing})
    source = raw if isinstance(raw, dict) else {}
    if "points" in source:
        output["points"] = clamp_points(source.get("points"))
    if "extraNote" in source:
        output["extraNote"] = str(source.get("extraNote") or "")[:ZY_EXTRA_NOTE_MAX_LENGTH]
    if "finished" in source:
        output["finished"] = bool(source.get("finished"))
    if "semiAuto" in source:
        output["semiAuto"] = bool(source.get("semiAuto"))
    if "cookie" in source:
        output["cookie"] = str(source.get("cookie") or "").strip()
    output["points"] = clamp_points(output.get("points"))
    output["extraNote"] = str(output.get("extraNote") or "")[:ZY_EXTRA_NOTE_MAX_LENGTH]
    output["finished"] = bool(output.get("finished"))
    output["semiAuto"] = True if output.get("semiAuto") is None else bool(output.get("semiAuto"))
    output["cookie"] = str(output.get("cookie") or "").strip()
    return output


def share_url_with_password(clean_url: str, password: str) -> str:
    url = str(clean_url or "").strip()
    pwd = str(password or "").strip()
    if not url or not pwd:
        return url
    try:
        parsed = urlparse(url)
        query = parse_qs(parsed.query, keep_blank_values=True)
        if query.get("pwd") or query.get("password") or query.get("code"):
            return url
        separator = "&" if parsed.query else "?"
        return f"{url}{separator}pwd={quote(pwd)}"
    except Exception:
        return url


def _password_near(source: str, start: int, end: int) -> str:
    raw_link = source[start:end]
    pwd = extract_share_password(raw_link)
    if pwd:
        return pwd
    tail = source[end:end + 80]
    cut = _LINE_URL_RE.search(tail)
    if cut:
        tail = tail[:cut.start()]
    pwd = extract_share_password(tail)
    if pwd:
        return pwd
    head = source[max(0, start - 80):start]
    lines = head.splitlines()
    head_line = lines[-1] if lines else head
    return extract_share_password(head_line) or ""


def _hint_before_link(source: str, start: int) -> str:
    head = source[max(0, start - 120):start]
    lines = [line.strip() for line in head.splitlines() if line.strip()]
    if not lines:
        return ""
    line = lines[-1]
    line = re.sub(r"^[🎬🎥📺\s:：\-]+", "", line)
    line = re.sub(r"(?:名称|片名|标题|资源)\s*[:：]\s*", "", line)
    line = PWD_RE.sub(" ", WEB_SHARE_LINK_RE.sub(" ", line))
    title = clean_title(line)
    if title and not _LINE_URL_RE.search(title):
        return title
    return ""


def parse_zy_share_links(text: str) -> List[Dict[str, Any]]:
    """从一段文本里提取 123 网盘分享链接（按出现顺序去重，每个链接就近取提取码）。"""
    source = str(text or "")
    links: List[Dict[str, Any]] = []
    seen = set()
    for match in WEB_SHARE_LINK_RE.finditer(source):
        raw = trim_link(match.group(0))
        clean_url = normalize_web_share_url(raw)
        key = clean_url.lower()
        if key in seen:
            continue
        seen.add(key)
        password = _password_near(source, match.start(), match.end())
        # 只带本链接的就近上下文（标题行 / 链接 / 链接后到下一个链接前），
        # 不能让 normalize_submission_link 的全局文本兜底把相邻链接的提取码串过来。
        context = _local_context(source, match.start(), match.end())
        links.append(
            normalize_submission_link(
                {
                    "url": raw,
                    "cleanUrl": clean_url,
                    "password": password,
                    "provider": "123pan",
                    "title": _hint_before_link(source, match.start()),
                    "sourceText": context,
                },
                context,
            )
        )
    return links


def _local_context(source: str, start: int, end: int) -> str:
    line_start = source.rfind("\n", 0, start) + 1
    head = source[line_start:start]
    tail = source[end:end + 80]
    cut = WEB_SHARE_LINK_RE.search(tail)
    if cut:
        tail = tail[:cut.start()]
    current = f"{head}{source[start:end]}{tail}".strip()
    prev_lines = [line for line in source[max(0, line_start - 120):line_start].splitlines() if line.strip()]
    hint_line = prev_lines[-1].strip() if prev_lines else ""
    return "\n".join(part for part in (hint_line, current) if part)


def _strip_name_markers(name: str) -> str:
    value = re.sub(r"\{[^{}]*\}", " ", str(name or ""))
    value = TMDB_ID_RE.sub(" ", value)
    value = re.sub(r"[\[\]【】]", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _recognize_name(name: str, config: Dict[str, Any], as_file: bool = False) -> Dict[str, Any]:
    cleaned = _strip_name_markers(name) or str(name or "")
    if as_file:
        inspection = {"title": "", "rawText": cleaned, "fileNames": [cleaned], "size": ""}
    else:
        inspection = {"title": cleaned, "rawText": cleaned, "fileNames": [], "size": ""}
    return recognize_submission_metadata(cleaned, inspection, config)


def is_video_name(name: str) -> bool:
    return bool(_VIDEO_EXT_RE.search(str(name or "")))


def is_subtitle_name(name: str) -> bool:
    match = re.search(r"\.([A-Za-z0-9]+)$", str(name or ""))
    return bool(match and match.group(1).lower() in SUBTITLE_EXTENSIONS | {"lrc"})


def season_of_folder(folder: str) -> int:
    trimmed = str(folder or "").strip()
    for pattern in (_SEASON_FOLDER_LONG_RE, _SEASON_FOLDER_SHORT_RE, _SEASON_FOLDER_CN_RE):
        match = pattern.match(trimmed)
        if match:
            return int(match.group(1))
    return -1


def season_from_name(name: str) -> int:
    text = str(name or "")
    for pattern in _SEASON_MARKERS:
        match = pattern.search(text)
        if match:
            return int(match.group(1))
    return -1


def seasons_of(names: Sequence[str], fallback: int = 0) -> List[int]:
    """季号：目录名（Season 2 / S02）与文件名（S02E03），都没有就用被探测那一集的。"""
    seasons: List[int] = []
    for name in names:
        folder_season = season_of_folder(name)
        season = folder_season if folder_season >= 0 else season_from_name(name)
        if season >= 0 and season not in seasons:
            seasons.append(season)
    if not seasons and fallback > 0:
        seasons.append(fallback)
    return seasons


def tmdb_id_of(names: Sequence[str]) -> str:
    for name in names:
        match = TMDB_ID_RE.search(str(name or ""))
        if match:
            return match.group("id")
    return ""


def _share_entry(item: Dict[str, Any]) -> Dict[str, Any]:
    name = str(
        item.get("FileName") or item.get("filename") or item.get("name") or ""
    ).strip()
    try:
        item_type = int(item.get("Type") or item.get("type") or 0)
    except (TypeError, ValueError):
        item_type = 0
    try:
        size = int(item.get("Size") or item.get("BaseSize") or item.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    try:
        file_id = int(item.get("FileId") or item.get("fileId") or item.get("id") or 0)
    except (TypeError, ValueError):
        file_id = 0
    return {"name": name, "isFolder": item_type == 1, "size": max(0, size), "id": file_id}


async def inspect_zy_share(link: Dict[str, Any]) -> Dict[str, Any]:
    """读取 123 分享：要求根目录恰好是一个文件夹，返回该文件夹与目录列举函数。"""
    clean_url = str(link.get("cleanUrl") or "")
    share_key = get_share_key(clean_url)
    if not share_key:
        raise ZyDraftError("123 分享链接格式无效")
    try:
        root_raw = await fetch_share_items(link, share_key, 0)
    except Exception as error:
        raise ZyDraftError(f"读取 123 分享失败（{error}）") from error
    root_entries = [entry for entry in (_share_entry(item) for item in root_raw) if entry["name"]]
    if not root_entries:
        raise ZyDraftError("分享里没有内容")
    if len(root_entries) != 1 or not root_entries[0]["isFolder"]:
        raise ZyDraftBlocked(ZY_FOLDER_ONLY_MESSAGE)
    folder = root_entries[0]
    listings: Dict[int, List[Dict[str, Any]]] = {}
    locks: Dict[int, asyncio.Lock] = {}

    async def listing(folder_id: int) -> List[Dict[str, Any]]:
        if folder_id in listings:
            return listings[folder_id]
        lock = locks.setdefault(folder_id, asyncio.Lock())
        async with lock:
            if folder_id in listings:
                return listings[folder_id]
            raw_items = await fetch_share_items(link, share_key, folder_id)
            items = [entry for entry in (_share_entry(item) for item in raw_items) if entry["name"]]
            listings[folder_id] = items
            return items

    return {"folder": folder, "listing": listing}


async def _share_total_size(listing: Callable[[int], Any], root_id: int) -> Tuple[int, bool, str]:
    """递归统计文件夹内全部文件体积（有界并发 + 文件夹上限）；返回 (字节数, 是否截断, 错误文案)。"""
    visited: set[int] = set()
    total = 0
    truncated = False
    semaphore = asyncio.Semaphore(ZY_SHARE_FETCH_CONCURRENCY)
    lock = asyncio.Lock()

    async def visit(folder_id: int) -> None:
        nonlocal total, truncated
        if folder_id in visited:
            return
        visited.add(folder_id)
        if len(visited) > ZY_SHARE_MAX_FOLDERS:
            truncated = True
            return
        async with semaphore:
            entries = await listing(folder_id)
        child_folders: List[int] = []
        local_total = 0
        for entry in entries:
            if entry["isFolder"]:
                child_folders.append(int(entry["id"]))
            else:
                local_total += int(entry["size"])
        async with lock:
            total += local_total
        if child_folders:
            await asyncio.gather(*(visit(child) for child in child_folders), return_exceptions=True)

    try:
        await visit(root_id)
    except Exception as error:
        return 0, truncated, str(error) or "读取失败"
    return total, truncated, ""


async def _find_video_target(
    listing: Callable[[int], Any], folder_id: int, depth: int = 2
) -> Optional[Dict[str, Any]]:
    entries = await listing(folder_id)
    videos = [entry for entry in entries if not entry["isFolder"] and is_video_name(entry["name"])]
    if videos:
        picked = max(videos, key=lambda item: int(item["size"]))
        return {"video": picked, "siblings": entries}
    if depth <= 0:
        return None
    for entry in entries:
        if entry["isFolder"]:
            found = await _find_video_target(listing, int(entry["id"]), depth - 1)
            if found is not None:
                return found
    return None


def _blocked_draft(share_url: str, password: str, keyword: str, kind: str) -> Dict[str, Any]:
    return {
        "shareUrl": share_url,
        "code": password,
        "size": "",
        "keyword": keyword,
        "tmdbId": "",
        "kind": kind if kind in ("tv", "movie") else "movie",
        "points": 0,
        "status": "连载中",
        "resolution": [],
        "channel": [],
        "subLang": [],
        "subType": [],
        "note": "",
    }


async def build_zy_draft(
    link: Dict[str, Any],
    share_url: str,
    config: Dict[str, Any],
    submission_config: Dict[str, Any],
) -> Dict[str, Any]:
    """按 123 分享构建投稿草稿：文件夹限制、TMDB ID、季号、技术标签与备注。"""
    password = str(link.get("password") or "")
    inspected = await inspect_zy_share(link)
    folder = inspected["folder"]
    listing = inspected["listing"]
    folder_name = folder["name"]
    warnings: List[str] = []

    try:
        direct_entries: Optional[List[Dict[str, Any]]] = await listing(int(folder["id"]))
    except Exception:
        direct_entries = None

    folder_names: List[str] = [folder_name]
    if direct_entries is not None:
        folder_names.extend(entry["name"] for entry in direct_entries if entry["isFolder"])

    folder_meta = _recognize_name(folder_name, submission_config)
    keyword = str(folder_meta.get("title") or "").strip() or folder_name
    folder_kind = "tv" if folder_meta.get("mediaType") == "tv" else "movie"

    tmdb_id = tmdb_id_of(folder_names)
    if not tmdb_id:
        return {
            "draft": _blocked_draft(share_url, password, keyword, folder_kind),
            "warning": "",
            "folderName": folder_name,
            "totalBytes": 0,
            "videoName": "",
        }

    size_task = asyncio.ensure_future(_share_total_size(listing, int(folder["id"])))
    target_task = asyncio.ensure_future(_find_video_target(listing, int(folder["id"]), 2))
    try:
        size_bytes, truncated, size_error = await size_task
    except Exception as error:
        size_bytes, truncated, size_error = 0, False, str(error)
    if size_error:
        warnings.append(f"没读到文件夹体积（{size_error}）")
    if truncated:
        warnings.append("文件夹较大，体积统计可能不完整")

    try:
        target = await target_task
    except Exception as error:
        target = None
        warnings.append(f"没读到媒体信息（{error}）")

    sidecars: List[str] = []
    tech_name = folder_name
    if target is None:
        warnings.append("没找到可探测的视频文件，标签与备注留空")
    else:
        tech_name = target["video"]["name"]
        sidecars = [entry["name"] for entry in target["siblings"] if is_subtitle_name(entry["name"])]

    # 组级识别：同目录视频整组跑裸编号序列 / 集名形态 / 组规格众数（与 APP 整理识别同口径）。
    sibling_videos = (
        [entry["name"] for entry in target["siblings"] if not entry["isFolder"] and is_video_name(entry["name"])]
        if target is not None
        else []
    )
    group = recognition_core.analyze_group(sibling_videos or [tech_name], folder_name) if sibling_videos else {}
    group_title = str(group.get("groupTitle") or "").strip()
    if group_title and (group.get("bareSequences") or group.get("episodeForms")):
        keyword = clean_title(recognition_core.resolve_title_year(group_title)[0] or group_title) or keyword

    tech_meta = _recognize_name(tech_name, submission_config, as_file=True)
    sibling_metas = [_recognize_name(name, submission_config, as_file=True) for name in sibling_videos] if sibling_videos else []
    group_fields = {
        key: recognition_core.tech_mode_value([str(meta.get(key) or "") for meta in sibling_metas], "")
        for key in ("quality", "source", "effect", "audioCodec", "videoCodec", "bitDepth", "fps", "webSource")
    } if sibling_metas else {}

    def tech_value(key: str) -> str:
        value = str(tech_meta.get(key) or "").strip()
        if value:
            return value
        group_value = str(group_fields.get(key) or "").strip()
        if group_value:
            return group_value
        return str(folder_meta.get(key) or "").strip()

    tech_season = season_from_name(tech_name)
    seasons = seasons_of([*folder_names, tech_name], tech_season if tech_season > 0 else 0)
    group_tv = bool(group.get("hasTvEvidence") or group.get("groupTv"))
    if group_tv and not seasons:
        seasons = recognition_core.season_episode_seasons(str(group.get("seasonEpisode") or ""))
    kind = "tv" if (tech_meta.get("mediaType") == "tv" or group_tv) else folder_kind

    tags = zy_submission_tags({
        "fileName": tech_name,
        "videoFormat": tech_value("quality"),
        "resourceType": tech_value("source") or tech_value("resourceType"),
        "effect": tech_value("effect"),
        "seasons": seasons,
        "audioCodec": tech_value("audioCodec"),
        "videoCodec": tech_value("videoCodec"),
        "videoBit": tech_value("bitDepth"),
        "fps": tech_value("fps"),
        "webSource": tech_value("webSource"),
        "facts": None,
        "extras": None,
        "sidecarSubtitles": sidecars,
    })

    points = clamp_points(config.get("points"))
    finished = bool(config.get("finished"))
    extra_note = str(config.get("extraNote") or "")
    draft: Dict[str, Any] = {
        "shareUrl": share_url,
        "code": password,
        "size": zy_size_text(size_bytes),
        "keyword": keyword,
        "tmdbId": tmdb_id,
        "kind": kind,
        "points": points,
        "status": "已完结" if finished else "连载中",
        "resolution": tags["resolution"],
        "channel": tags["channel"],
        "subLang": tags["subLang"],
        "subType": tags["subType"],
        "note": f"{tags['note']}{extra_note}",
    }
    return {
        "draft": draft,
        "warning": "；".join(warnings),
        "folderName": folder_name,
        "totalBytes": size_bytes,
        "videoName": "" if target is None else tech_name,
    }


# ===== 服务：配置/会话/缓存/投稿/批量 =====


def _ttl_valid(entry: Optional[Tuple[str, float, Any]], owner: str) -> bool:
    return bool(entry) and entry[0] == owner and entry[1] > time.monotonic()


class ZyService:
    def __init__(self, store: SessionStore, transport: Any = None) -> None:
        self.store = store
        self.transport = transport or HttpxZyTransport()
        self._guesses: Dict[str, Tuple[str, float, Any]] = {}
        self._probes: Dict[str, Tuple[str, float, Any]] = {}
        self._duplicates: Dict[str, Tuple[str, float, Any]] = {}
        self._searches: Dict[str, Tuple[str, float, Any]] = {}
        self._inflight: Dict[str, asyncio.Task] = {}
        self._batch_jobs: Dict[str, Dict[str, Any]] = {}
        self._batch_order: List[str] = []
        self._batch_tasks: Dict[str, asyncio.Task] = {}
        self._latest_batch_id = ""
        self._submit_lock = asyncio.Lock()
        self._last_submit_at = 0.0

    # ---- 配置与会话 ----

    def read_config(self) -> Dict[str, Any]:
        raw = self.store.read_value(ZY_SUBMIT_CONFIG_KEY)
        return sanitize_zy_config(raw)

    def write_config(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        existing = self.read_config()
        previous_cookie = existing.get("cookie", "")
        merged = sanitize_zy_config(patch if isinstance(patch, dict) else {}, existing)
        merged["updatedAt"] = utc_now_iso()
        self.store.write_value(ZY_SUBMIT_CONFIG_KEY, merged)
        if merged.get("cookie") != previous_cookie:
            self.clear_session()
        return merged

    def _stored_session(self, config: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        config = config or self.read_config()
        cookie = str(config.get("cookie") or "")
        raw = self.store.read_value(ZY_SUBMIT_SESSION_KEY)
        if not isinstance(raw, dict) or not cookie:
            return None
        if raw.get("cookieHash") != cookie_fingerprint(cookie):
            return None
        return raw

    def clear_session(self) -> None:
        self.store.delete_value(ZY_SUBMIT_SESSION_KEY)
        self.clear_caches()

    def clear_caches(self) -> None:
        self._guesses.clear()
        self._probes.clear()
        self._duplicates.clear()
        self._searches.clear()
        self._inflight.clear()

    def session_info(self, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        config = config or self.read_config()
        stored = self._stored_session(config)
        return {
            "loggedIn": bool(stored and stored.get("loggedIn")),
            "checkedAt": str(stored.get("checkedAt") or "") if stored else "",
            "hasCookie": bool(config.get("cookie")),
        }

    def config_payload(self) -> Dict[str, Any]:
        config = self.read_config()
        return {"config": config, "session": self.session_info(config)}

    async def refresh_session(self) -> Dict[str, Any]:
        config = self.read_config()
        cookie = str(config.get("cookie") or "")
        if not cookie:
            raise ZyRequestError("请先填写臻影登录 Cookie", 400)
        fresh = await fetch_submit_page_session(cookie, self.transport)
        checked_at = utc_now_iso()
        if fresh["loggedIn"]:
            session = {
                "ajaxUrl": fresh["ajaxUrl"],
                "nonce": fresh["nonce"],
                "cookie": cookie,
                "loggedIn": True,
                "cookieHash": cookie_fingerprint(cookie),
                "checkedAt": checked_at,
            }
            self.store.write_value(ZY_SUBMIT_SESSION_KEY, session)
            self.clear_caches()
            return {"loggedIn": True, "message": "", "checkedAt": checked_at}
        self.clear_session()
        return {"loggedIn": False, "message": fresh.get("message") or "未登录：请先在浏览器登录 zy4k.com 后复制 Cookie", "checkedAt": checked_at}

    async def ensure_session(self, force_refresh: bool = False) -> Dict[str, Any]:
        config = self.read_config()
        cookie = str(config.get("cookie") or "")
        if not cookie:
            raise ZyLoginRequired("请先在上方填写臻影登录 Cookie 并验证登录")
        stored = self._stored_session(config)
        if stored and stored.get("loggedIn") and not force_refresh:
            return stored
        fresh = await fetch_submit_page_session(cookie, self.transport)
        if not fresh["loggedIn"]:
            self.clear_session()
            raise ZyLoginRequired(
                fresh.get("message") or "未登录：请先在浏览器登录 zy4k.com 后复制 Cookie"
            )
        session = {
            "ajaxUrl": fresh["ajaxUrl"],
            "nonce": fresh["nonce"],
            "cookie": cookie,
            "loggedIn": True,
            "cookieHash": cookie_fingerprint(cookie),
            "checkedAt": utc_now_iso(),
        }
        self.store.write_value(ZY_SUBMIT_SESSION_KEY, session)
        return session

    def _protocol(self, session: Dict[str, Any]) -> Zy4kProtocol:
        def on_refreshed(fresh: Dict[str, Any]) -> None:
            session["nonce"] = fresh.get("nonce", session.get("nonce", ""))
            stored = self._stored_session()
            if stored is not None:
                stored["nonce"] = session["nonce"]
                stored["ajaxUrl"] = session.get("ajaxUrl", stored.get("ajaxUrl", ""))
                self.store.write_value(ZY_SUBMIT_SESSION_KEY, stored)

        return Zy4kProtocol(session, self.transport, on_refreshed)

    # ---- 缓存与站点调用（逐条对齐 ZySubmissionRepository） ----

    @staticmethod
    def _account_key(session: Dict[str, Any], key: str) -> str:
        return f"{session.get('cookie', '')}|{key}"

    async def _run_inflight(self, key: str, factory: Callable[[], Any]) -> Any:
        task = self._inflight.get(key)
        if task is None or task.done():
            task = asyncio.ensure_future(factory())
            self._inflight[key] = task

            def _cleanup(done: asyncio.Task, _key: str = key) -> None:
                if self._inflight.get(_key) is done:
                    self._inflight.pop(_key, None)
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    def cached_guess(self, session: Dict[str, Any], url: str) -> Optional[Dict[str, Any]]:
        entry = self._guesses.get(str(url or "").strip())
        return entry[2] if _ttl_valid(entry, str(session.get("cookie") or "")) else None

    async def search_by_tmdb(self, session: Dict[str, Any], tmdb_id: str) -> List[Dict[str, Any]]:
        owner = str(session.get("cookie") or "")
        key = f"tmdbid={tmdb_id}"
        entry = self._searches.get(key)
        if _ttl_valid(entry, owner):
            return entry[2]

        async def factory() -> List[Dict[str, Any]]:
            result = await self._protocol(session).search_by_tmdb(tmdb_id)
            if result:
                self._searches[key] = (owner, time.monotonic() + ZY_SEARCH_CACHE_TTL_MS / 1000.0, result)
            return result

        return await self._run_inflight(self._account_key(session, key), factory)

    async def probe_existing(self, session: Dict[str, Any], url: str) -> Dict[str, Any]:
        trimmed = str(url or "").strip()
        empty = {"postId": 0, "link": ""}
        if not trimmed:
            return empty
        owner = str(session.get("cookie") or "")
        entry = self._probes.get(trimmed)
        if _ttl_valid(entry, owner):
            return entry[2]

        async def factory() -> Dict[str, Any]:
            try:
                result = await self._protocol(session).probe_submit(trimmed)
                self._probes[trimmed] = (owner, time.monotonic() + ZY_PROBE_CACHE_TTL_MS / 1000.0, result)
                return result
            except Exception:
                return {"postId": 0, "link": ""}

        return await self._run_inflight(self._account_key(session, f"probe|{trimmed}"), factory)

    async def probe_duplicate(self, session: Dict[str, Any], url: str) -> int:
        trimmed = str(url or "").strip()
        if not trimmed:
            return 0
        owner = str(session.get("cookie") or "")
        entry = self._duplicates.get(trimmed)
        if _ttl_valid(entry, owner):
            return int(entry[2])

        async def factory() -> int:
            try:
                matched = await self._protocol(session).probe_matched(trimmed)
                self._duplicates[trimmed] = (owner, time.monotonic() + ZY_PROBE_CACHE_TTL_MS / 1000.0, matched)
                return matched
            except Exception:
                return 0

        return await self._run_inflight(self._account_key(session, f"dup|{trimmed}"), factory)

    @staticmethod
    async def _race_timeout(coro: Any, timeout_ms: int) -> Any:
        try:
            return await asyncio.wait_for(coro, timeout_ms / 1000.0)
        except Exception:
            return None

    async def guess(self, session: Dict[str, Any], params: Dict[str, str]) -> Optional[Dict[str, Any]]:
        url = str(params.get("url") or "").strip()
        if not url:
            return None
        owner = str(session.get("cookie") or "")
        entry = self._guesses.get(url)
        if _ttl_valid(entry, owner):
            cached = entry[2]
            if cached.get("hasData") or cached.get("unmapped") or not str(params.get("size") or "").strip():
                return cached

        async def factory() -> Optional[Dict[str, Any]]:
            protocol = self._protocol(session)
            quick = await self._race_timeout(protocol.guess(params), ZY_GUESS_TIMEOUT_MS)
            if quick is None:
                return None
            output = quick
            if quick.get("unmapped"):
                slow = await self._race_timeout(protocol.guess_files(params), ZY_GUESS_FILES_TIMEOUT_MS)
                if slow is not None:
                    output = slow
            self._guesses[url] = (owner, time.monotonic() + ZY_GUESS_CACHE_TTL_MS / 1000.0, output)
            return output

        return await self._run_inflight(self._account_key(session, f"guess|{url}"), factory)

    async def submit_with_session(
        self, session: Dict[str, Any], draft: Dict[str, Any], film: Dict[str, Any], edit_post_id: int = 0
    ) -> Dict[str, Any]:
        result = await self._protocol(session).submit(draft, film, edit_post_id)
        if int(result.get("id") or 0) > 0:
            link = result.get("link") or f"{ZY4K_SITE}/?p={result['id']}"
            self._probes[draft["shareUrl"].strip()] = (
                str(session.get("cookie") or ""),
                time.monotonic() + ZY_PROBE_CACHE_TTL_MS / 1000.0,
                {"postId": int(result["id"]), "link": link},
            )
        self._searches.clear()
        return result

    # ---- 单条投稿 ----

    async def prepare(self, url_text: str, code: str = "") -> Dict[str, Any]:
        text = str(url_text or "").strip()
        links = parse_zy_share_links(text)
        if not links:
            if FASTLINK_RE.search(text):
                raise ZyRequestError("仅支持 123 网盘分享链接，请先在 123 里创建分享后粘贴分享链接", 400)
            raise ZyRequestError("没找到 123 网盘分享链接", 400)
        link = links[0]
        override_code = str(code or "").strip()
        if override_code:
            link["password"] = override_code
        share_url = share_url_with_password(str(link.get("cleanUrl") or ""), str(link.get("password") or ""))
        config = self.read_config()
        submission_config = self.store.read_submission_config()

        try:
            built = await build_zy_draft(link, share_url, config, submission_config)
        except ZyDraftBlocked as error:
            return {
                "stage": "blocked", "blocked": True, "message": error.message,
                "draft": None, "warning": "", "name": "", "semiAuto": bool(config.get("semiAuto")),
            }
        except ZyDraftError as error:
            raise ZyRequestError(error.message, 400)
        except Exception as error:
            raise ZyRequestError(str(error) or "准备投稿失败", 400)

        draft = built["draft"]
        warning = built["warning"]
        base: Dict[str, Any] = {
            "draft": draft,
            "warning": warning,
            "name": built["folderName"],
            "probeUrl": draft["shareUrl"].strip(),
            "semiAuto": bool(config.get("semiAuto")),
            "existingPostId": 0,
            "existingLink": "",
            "candidates": [],
            "picked": None,
            "guessApplied": False,
            "needEmail": False,
            "authNotice": "",
        }
        if not draft["tmdbId"]:
            return {
                **base, "stage": "blocked", "blocked": True, "message": ZY_NO_TMDB_ID_MESSAGE,
            }
        try:
            session = await self.ensure_session()
        except ZyLoginRequired as error:
            return {**base, "stage": "needLogin", "needLogin": True, "message": "", "loginMessage": error.message}

        return await self._prepare_with_site(session, draft, warning, base)

    @staticmethod
    def _apply_guess_to_draft(
        draft: Dict[str, Any], guess: Optional[Dict[str, Any]]
    ) -> Tuple[Dict[str, Any], List[str]]:
        if not guess:
            return draft, []
        local = {
            "size": draft.get("size", ""),
            "resolution": list(draft.get("resolution") or []),
            "channel": list(draft.get("channel") or []),
            "subLang": list(draft.get("subLang") or []),
            "subType": list(draft.get("subType") or []),
            "status": draft.get("status", ""),
        }
        merged = merge_zy_guess(local, guess)
        output = dict(draft)
        output["size"] = merged["size"]
        output["resolution"] = merged["resolution"]
        output["channel"] = merged["channel"][:1]
        output["subLang"] = merged["subLang"]
        output["subType"] = merged["subType"]
        output["status"] = merged["status"]
        return output, merged["conflicts"]

    async def _prepare_with_site(
        self, session: Dict[str, Any], draft: Dict[str, Any], warning: str, base: Dict[str, Any]
    ) -> Dict[str, Any]:
        semi_auto = bool(base.get("semiAuto"))
        params = {
            "title": draft["keyword"],
            "url": draft["shareUrl"],
            "code": draft["code"],
            "size": draft["size"],
            "note": draft["note"],
        }
        search_task = asyncio.ensure_future(self.search_by_tmdb(session, draft["tmdbId"]))
        probe_task = asyncio.ensure_future(self.probe_existing(session, draft["shareUrl"]))
        guess_task = asyncio.ensure_future(self.guess(session, params))
        dup_task = (
            asyncio.ensure_future(self.probe_duplicate(session, draft["shareUrl"])) if semi_auto else None
        )

        def _swallow(task: Optional[asyncio.Future]) -> None:
            if task is not None and task.done() and not task.cancelled():
                task.exception()

        try:
            try:
                found = await search_task
                existing = await probe_task
            except ZyApiError as error:
                if error.session_expired:
                    self.clear_session()
                    return {
                        **base, "stage": "needLogin", "needLogin": True, "message": "",
                        "authNotice": ZY_SESSION_EXPIRED_NOTICE, "loginMessage": "",
                    }
                return {
                    **base, "stage": "failed", "message": error.message,
                    "needEmail": error.email_required,
                }
            guess = await guess_task
            if guess is not None:
                draft, conflicts = self._apply_guess_to_draft(draft, guess)
                if conflicts:
                    notice = f"站点识别与本地不一致（已按本地填写，可在表单修改）：{'；'.join(conflicts)}"
                    warning = f"{warning}；{notice}" if warning else notice
                base["guessApplied"] = True
            if dup_task is not None:
                matched = await self._race_timeout(asyncio.shield(dup_task), 3000)
                if matched and int(matched) > 0 and int(existing.get("postId") or 0) <= 0:
                    notice = f"这条分享链接站内已有 {int(matched)} 条投稿，若为他人所投提交会被判重复"
                    warning = f"{warning}；{notice}" if warning else notice
            base["draft"] = draft
            base["warning"] = warning
            base["existingPostId"] = int(existing.get("postId") or 0)
            base["existingLink"] = str(existing.get("link") or "")
            pool = typed_candidates(found, draft["kind"])
            if not pool:
                return {
                    **base, "stage": "failed",
                    "message": film_pool_miss_message(draft["tmdbId"], draft["kind"], found),
                }
            base["candidates"] = pool
            auto = pick_auto_film(pool)
            if auto is None:
                return {**base, "stage": "choosing"}
            base["picked"] = auto
            return {**base, "stage": "ready"}
        finally:
            for task in (search_task, probe_task, guess_task, dup_task):
                _swallow(task)

    async def submit(self, draft_raw: Dict[str, Any], film_raw: Dict[str, Any], edit_post_id: int = 0) -> Dict[str, Any]:

        draft = sanitize_zy_draft(draft_raw if isinstance(draft_raw, dict) else {})
        film = sanitize_zy_film(film_raw if isinstance(film_raw, dict) else {})
        if not draft["shareUrl"]:
            raise ZyRequestError("缺少分享链接", 400)
        if not film["tmdbId"] and not film["doubanId"]:
            raise ZyRequestError("缺少影片 ID", 400)
        if edit_post_id and edit_post_id > 0:
            draft["rejected"] = rejected_from_draft(draft)
        try:
            session = await self.ensure_session()
        except ZyLoginRequired as error:
            raise ZyRequestError(error.message, 401)
        try:
            return await self.submit_with_session(session, draft, film, edit_post_id)
        except ZyApiError as error:
            if error.session_expired:
                self.clear_session()
                raise ZyRequestError(ZY_SESSION_EXPIRED_NOTICE, 401, "session_expired") from error
            raise

    async def submit_from_bot(self, text: str) -> Dict[str, Any]:
        """Telegram 机器人 /zy4k 直接投稿：逐条准备，唯一候选直接提交（已有投稿自动更新）。

        多候选、缺 TMDB 标记、未登录/登录过期、需绑定邮箱等场景逐条回报原因，
        多候选与无法自动处理的条目引导到后台「臻影投稿」页面手动处理。
        """
        raw = str(text or "").strip()
        parsed = parse_zy_share_links(raw)
        if not parsed:
            if FASTLINK_RE.search(raw):
                raise ZyRequestError("仅支持 123 网盘分享链接，请先在 123 里创建分享后粘贴分享链接", 400)
            raise ZyRequestError("没找到 123 网盘分享链接", 400)
        if len(parsed) > ZY_BATCH_MAX_ITEMS:
            raise ZyRequestError(f"一次最多投稿 {ZY_BATCH_MAX_ITEMS} 条链接", 400)

        def film_label(film: Dict[str, Any]) -> str:
            title = str(film.get("title") or "").strip() or f"TMDB {film.get('tmdbId') or ''}".strip()
            year = str(film.get("year") or "").strip()
            kind = "剧集" if film.get("kind") == "tv" else ("电影" if film.get("kind") == "movie" else "")
            pieces = [title]
            if year:
                pieces.append(f"（{year}）")
            if kind:
                pieces.append(kind)
            return "".join(pieces)

        results: List[Dict[str, Any]] = []
        stopped = ""
        for index, link in enumerate(parsed):
            hint = str(link.get("title") or "").strip() or f"链接 {index + 1}"
            item: Dict[str, Any] = {
                "name": hint, "status": "failed", "message": "", "link": "",
                "warning": "", "filmTitle": "", "candidates": [],
            }
            results.append(item)
            if stopped:
                item["status"] = "skipped"
                item["message"] = stopped
                continue
            share_url = str(link.get("cleanUrl") or link.get("url") or "").strip()
            password = str(link.get("password") or "").strip()
            try:
                prep = await self.prepare(share_url, password)
            except ZyRequestError as error:
                item["message"] = error.message
                continue
            except Exception as error:
                item["message"] = str(error) or "准备投稿失败"
                continue
            if prep.get("name"):
                item["name"] = str(prep.get("name"))
            item["warning"] = str(prep.get("warning") or "")
            stage = str(prep.get("stage") or "")
            if stage == "blocked":
                item["status"] = "blocked"
                item["message"] = str(prep.get("message") or "这条链接不能投稿")
                continue
            if stage == "needLogin":
                item["status"] = "needLogin"
                item["message"] = (
                    str(prep.get("authNotice") or "")
                    or str(prep.get("loginMessage") or "")
                    or "尚未登录臻影，请先到后台「臻影投稿」页面配置并验证登录 Cookie"
                )
                stopped = item["message"]
                continue
            if stage == "failed":
                item["status"] = "failed"
                item["message"] = str(prep.get("message") or "准备投稿失败")
                if prep.get("needEmail"):
                    stopped = "需先到臻影会员中心绑定真实邮箱后才能继续投稿"
                continue
            if stage == "choosing":
                pool = prep.get("candidates") if isinstance(prep.get("candidates"), list) else []
                item["status"] = "manual"
                item["message"] = f"匹配到 {len(pool)} 部影片，无法自动确定，请到后台「臻影投稿」页面手动选择后投稿"
                item["candidates"] = [film_label(film) for film in pool[:8] if isinstance(film, dict)]
                continue
            if stage != "ready" or not isinstance(prep.get("draft"), dict) or not isinstance(prep.get("picked"), dict):
                item["message"] = str(prep.get("message") or "准备投稿失败")
                continue
            film = prep["picked"]
            item["filmTitle"] = film_label(film)
            edit_post_id = int(prep.get("existingPostId") or 0)
            try:
                result = await self.submit(prep["draft"], film, edit_post_id)
            except ZyRequestError as error:
                if error.status == 401:
                    item["status"] = "needLogin"
                    item["message"] = error.message
                    stopped = error.message
                else:
                    item["message"] = error.message
                continue
            except ZyApiError as error:
                item["message"] = error.message
                if error.session_expired:
                    self.clear_session()
                    item["status"] = "needLogin"
                    stopped = error.message
                elif error.email_required:
                    stopped = "需先到臻影会员中心绑定真实邮箱后才能继续投稿"
                continue
            except Exception as error:
                item["message"] = str(error) or "投稿失败"
                continue
            updated = edit_post_id > 0 or bool(result.get("updated"))
            item["status"] = "updated" if updated else "done"
            item["message"] = str(result.get("message") or ("已更新原投稿" if updated else "投稿成功"))
            item["link"] = str(result.get("link") or "") or (
                str(prep.get("existingLink") or "") if updated else ""
            )
        return {"total": len(results), "results": results, "stopped": stopped}

    # ---- 批量投稿 ----

    def get_current_batch(self) -> Optional[Dict[str, Any]]:
        if not self._latest_batch_id:
            return None
        job = self._batch_jobs.get(self._latest_batch_id)
        return self._batch_snapshot(job) if job else None

    def get_batch(self, job_id: str) -> Optional[Dict[str, Any]]:
        job = self._batch_jobs.get(str(job_id or ""))
        return self._batch_snapshot(job) if job else None

    async def start_batch(self, text: str = "", links: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        running = [job for job in self._batch_jobs.values() if job.get("running")]
        if running:
            raise ZyBatchBusy("已有批量投稿任务在执行，请等待完成或先取消")
        parsed: List[Dict[str, Any]] = []
        if links:
            combined = []
            for item in links:
                if not isinstance(item, dict):
                    continue
                url = str(item.get("url") or "").strip()
                code = str(item.get("code") or "").strip()
                if not url:
                    continue
                combined.append(f"{url} 提取码：{code}" if code else url)
            parsed = parse_zy_share_links("\n".join(combined))
        if not parsed:
            parsed = parse_zy_share_links(text)
        if not parsed:
            if FASTLINK_RE.search(str(text or "")):
                raise ZyRequestError("仅支持 123 网盘分享链接，请先在 123 里创建分享后粘贴分享链接", 400)
            raise ZyRequestError("没有找到 123 网盘分享链接", 400)
        if len(parsed) > ZY_BATCH_MAX_ITEMS:
            raise ZyRequestError(f"一次最多批量投稿 {ZY_BATCH_MAX_ITEMS} 条链接", 400)
        try:
            session = await self.ensure_session()
        except ZyLoginRequired as error:
            if "请先" in error.message and "Cookie" in error.message:
                raise ZyRequestError(ZY_BATCH_NEED_LOGIN, 401) from error
            raise ZyRequestError(error.message, 401) from error

        job_id = uuid.uuid4().hex[:12]
        inputs: List[Dict[str, Any]] = []
        entries: List[Dict[str, Any]] = []
        for index, link in enumerate(parsed):
            share_url = share_url_with_password(str(link.get("cleanUrl") or ""), str(link.get("password") or ""))
            hint = str(link.get("title") or "").strip() or f"分享链接 {index + 1}"
            entries.append({
                "key": str(index),
                "name": hint,
                "url": share_url,
                "status": "waiting",
                "stage": "等待中",
                "message": "",
                "link": "",
            })
            inputs.append({"link": link, "shareUrl": share_url})
        job: Dict[str, Any] = {
            "id": job_id,
            "running": True,
            "cancelRequested": False,
            "stopped": False,
            "notice": "",
            "error": "",
            "entries": entries,
            "progressText": batch_progress_text(entries, True),
            "createdAt": utc_now_iso(),
        }
        self._batch_jobs[job_id] = job
        self._batch_order.append(job_id)
        self._latest_batch_id = job_id
        # 只保留最近 5 个已结束任务快照
        while len(self._batch_order) > 5:
            oldest = self._batch_order[0]
            old_job = self._batch_jobs.get(oldest)
            if old_job and old_job.get("running"):
                break
            self._batch_order.pop(0)
            self._batch_jobs.pop(oldest, None)
            self._batch_tasks.pop(oldest, None)
        task = asyncio.ensure_future(self._run_batch(job, inputs, session))
        self._batch_tasks[job_id] = task
        return self._batch_snapshot(job)

    def _batch_snapshot(self, job: Dict[str, Any]) -> Dict[str, Any]:
        entries = [dict(entry) for entry in job.get("entries") or []]
        return {
            "id": job.get("id", ""),
            "running": bool(job.get("running")),
            "finished": not bool(job.get("running")),
            "cancelRequested": bool(job.get("cancelRequested")),
            "notice": str(job.get("notice") or ""),
            "error": str(job.get("error") or ""),
            "progressText": str(job.get("progressText") or ""),
            "entries": entries,
            "summary": summarize_batch(entries),
            "createdAt": job.get("createdAt", ""),
        }

    def cancel_batch(self, job_id: str) -> Dict[str, Any]:
        job = self._batch_jobs.get(str(job_id or ""))
        if not job:
            raise ZyRequestError("批量任务不存在或已过期", 404)
        if not job.get("running"):
            return self._batch_snapshot(job)
        job["cancelRequested"] = True
        job["stopped"] = True
        entries = job["entries"]
        for index, entry in enumerate(list(entries)):
            if entry.get("status") == "waiting":
                self._patch_entry(job, index, "cancelled", "已取消", "未开始（已取消）")
        job["notice"] = ZY_BATCH_CANCEL_NOTICE
        self._update_progress(job)
        return self._batch_snapshot(job)

    async def wait_batch(self, job_id: str) -> None:
        task = self._batch_tasks.get(job_id)
        if task:
            await asyncio.gather(task, return_exceptions=True)

    def _update_progress(self, job: Dict[str, Any]) -> None:
        job["progressText"] = batch_progress_text(job.get("entries") or [], bool(job.get("running")))

    def _patch_entry(
        self,
        job: Dict[str, Any],
        index: int,
        status: str,
        stage: str,
        message: str = "",
        link: str = "",
    ) -> None:
        entries = job.get("entries") or []
        if index < 0 or index >= len(entries):
            return
        old = entries[index]
        entries[index] = {
            "key": old.get("key", ""),
            "name": old.get("name", ""),
            "url": old.get("url", ""),
            "status": status,
            "stage": stage,
            "message": message if message else old.get("message", ""),
            "link": link if link else old.get("link", ""),
        }
        self._update_progress(job)

    def _mark_cancelled_if_waiting(self, job: Dict[str, Any], index: int, message: str = "未提交（已取消）") -> None:
        entries = job.get("entries") or []
        if index < 0 or index >= len(entries):
            return
        if entries[index].get("status") in ("waiting", "running"):
            self._patch_entry(job, index, "cancelled", "已取消", message)

    def _abort_remaining(self, job: Dict[str, Any], notice: str) -> None:
        if not job.get("notice"):
            job["notice"] = notice
        job["stopped"] = True
        for index, entry in enumerate(list(job.get("entries") or [])):
            if entry.get("status") == "waiting":
                self._patch_entry(job, index, "skipped", "已跳过", str(job.get("notice") or notice))
        self._update_progress(job)

    def _batch_stopped(self, job: Dict[str, Any]) -> bool:
        return bool(job.get("stopped") or job.get("cancelRequested"))

    async def _run_batch(self, job: Dict[str, Any], inputs: List[Dict[str, Any]], session: Dict[str, Any]) -> None:
        try:
            semaphore = asyncio.Semaphore(ZY_BATCH_CONCURRENCY)
            job_session = dict(session)

            async def worker(index: int, item: Dict[str, Any]) -> None:
                async with semaphore:
                    if self._batch_stopped(job):
                        entries = job.get("entries") or []
                        if index < len(entries) and entries[index].get("status") == "waiting":
                            self._mark_cancelled_if_waiting(job, index, "未开始（已取消）")
                        return
                    await self._run_batch_item(job, index, item, job_session)

            tasks = [asyncio.ensure_future(worker(i, item)) for i, item in enumerate(inputs)]
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            job["running"] = False
            if job.get("cancelRequested") and not job.get("notice"):
                job["notice"] = ZY_BATCH_CANCEL_NOTICE
            self._update_progress(job)

    async def _run_batch_item(
        self, job: Dict[str, Any], index: int, item: Dict[str, Any], session: Dict[str, Any]
    ) -> None:
        if self._batch_stopped(job):
            self._mark_cancelled_if_waiting(job, index)
            return
        if not session or not session.get("loggedIn"):
            self._patch_entry(job, index, "failed", "未登录", "登录已过期，请重新登录臻影后再试")
            self._abort_remaining(job, ZY_BATCH_LOGIN_EXPIRED)
            return
        self._patch_entry(job, index, "running", "识别与查重")
        link = item["link"]
        share_url = item["shareUrl"]
        config = self.read_config()
        submission_config = self.store.read_submission_config()
        try:
            built = await build_zy_draft(link, share_url, config, submission_config)
        except ZyDraftBlocked as error:
            self._patch_entry(job, index, "failed", "不支持", error.message)
            return
        except Exception as error:
            self._finish_fail(job, index, error)
            return
        if not self._batch_stopped(job) and built.get("folderName") and index < len(job["entries"]):
            entries = job["entries"]
            old = entries[index]
            entries[index] = {**old, "name": built["folderName"]}
        if self._batch_stopped(job):
            self._mark_cancelled_if_waiting(job, index)
            return
        draft = built["draft"]
        if not draft["tmdbId"]:
            self._patch_entry(job, index, "failed", "不能投稿", ZY_NO_TMDB_ID_MESSAGE)
            return
        guess_task = asyncio.ensure_future(self.guess(session, {
            "title": draft["keyword"],
            "url": draft["shareUrl"],
            "code": draft["code"],
            "size": draft["size"],
            "note": draft["note"],
        }))
        if self._batch_stopped(job):
            guess_task.cancel()
            self._mark_cancelled_if_waiting(job, index)
            return
        self._patch_entry(job, index, "running", "匹配影片与查重")
        try:
            search_task = asyncio.ensure_future(self.search_by_tmdb(session, draft["tmdbId"]))
            probe_task = asyncio.ensure_future(self.probe_existing(session, draft["shareUrl"]))
            found = await search_task
            existing = await probe_task
        except Exception as error:
            guess_task.cancel()
            self._finish_fail(job, index, error)
            return
        pool = typed_candidates(found, draft["kind"])
        if not pool:
            guess_task.cancel()
            self._patch_entry(
                job, index, "failed", "未匹配影片",
                film_pool_miss_message(draft["tmdbId"], draft["kind"], found),
            )
            return
        film = pick_auto_film(pool)
        if film is None:
            guess_task.cancel()
            self._patch_entry(
                job, index, "failed", "需手动选择",
                ZY_BATCH_MANUAL_CHOICE_MESSAGE.format(count=len(pool)),
            )
            return
        guess = self.cached_guess(session, draft["shareUrl"])
        if guess is None and guess_task.done() and not guess_task.cancelled():
            try:
                guess = guess_task.result()
            except Exception:
                guess = None
        if guess is not None:
            merged = merge_draft_guess(draft, guess)
            draft = merged["draft"]
        edit_post_id = int(existing.get("postId") or 0)
        if edit_post_id > 0:
            draft["rejected"] = rejected_from_draft(draft)
        if not guess_task.done():
            guess_task.cancel()
        if self._batch_stopped(job):
            self._mark_cancelled_if_waiting(job, index)
            return
        self._patch_entry(job, index, "running", "更新原投稿" if edit_post_id > 0 else "提交投稿")
        result: Optional[Dict[str, Any]] = None
        submit_error: Optional[Exception] = None
        try:
            result = await self._with_submit_lock(job, lambda: self.submit_with_session(session, draft, film, edit_post_id))
        except Exception as error:
            submit_error = error
        if result is None and submit_error is None:
            self._mark_cancelled_if_waiting(job, index)
            return
        if submit_error is not None:
            self._finish_fail(job, index, submit_error)
            return
        updated = edit_post_id > 0 or bool(result.get("updated"))
        message = result.get("message") or ("已更新原投稿" if updated else "投稿成功")
        result_link = str(result.get("link") or "")
        if not result_link and updated:
            result_link = str(existing.get("link") or "")
        self._patch_entry(
            job, index,
            "updated" if updated else "done",
            "已更新原投稿" if updated else "已投稿",
            message,
            result_link,
        )

    async def _with_submit_lock(self, job: Dict[str, Any], task: Callable[[], Any]) -> Optional[Dict[str, Any]]:
        async with self._submit_lock:
            if self._batch_stopped(job):
                return None
            if self._last_submit_at > 0:
                wait_seconds = self._last_submit_at + ZY_BATCH_SUBMIT_GAP_MS / 1000.0 - time.monotonic()
                if wait_seconds > 0:
                    await asyncio.sleep(wait_seconds)
            if self._batch_stopped(job):
                return None
            self._last_submit_at = time.monotonic()
            return await task()

    def _finish_fail(self, job: Dict[str, Any], index: int, error: Exception) -> None:
        message = error.message if isinstance(error, ZyApiError) else (str(error) or "请求失败")
        if isinstance(error, ZyApiError) and error.session_expired:
            self._patch_entry(job, index, "failed", "登录已过期", message)
            self.clear_session()
            self._abort_remaining(job, ZY_BATCH_LOGIN_EXPIRED)
            return
        self._patch_entry(job, index, "failed", "失败", message)
        if isinstance(error, ZyApiError) and error.email_required:
            self._abort_remaining(job, f"需先绑定真实邮箱：{message}")
            return
        if is_zy_batch_abort_message(message):
            self._abort_remaining(job, f"站点限制：{message}")