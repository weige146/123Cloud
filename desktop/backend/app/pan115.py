from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import math
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

import httpx

from .netproxy import pan_proxy_kwargs
from .pan115_cipher import build_upload_request, decode_upload_response
from .pan115_transfer import (
    PAN115_MAX_DIR_DEPTH,
    PAN115_MAX_LIST_PAGES,
    classify_pan115_account_error,
    is_pan115_rate_limited_error,
    order_pan115_download_endpoints,
    pan115_throttle_state,
    record_pan115_download_endpoint,
)

logger = logging.getLogger(__name__)


APP_VERSION = "36.2.28"
USER_AGENT = f"Mozilla/5.0 115disk/{APP_VERSION} 115Browser/{APP_VERSION} 115wangpan_android/{APP_VERSION}"
SHARE_SNAP_URL = "https://webapi.115.com/share/snap"
SHARE_DOWN_WEB_URL = "https://webapi.115.com/share/downurl"
SHARE_DOWN_APP_URL = "https://proapi.115.com/app/share/downurl"
SHARE_DOWN_CHROME_URL = "https://proapi.115.com/2.0/share/downurl"
OFFLINE_SIGN_URL = "https://proapi.115.com/android/files/offlinesign"
OFFLINE_ADD_URL = "https://clouddownload.115.com/lixianssp/"
OPEN_OFFLINE_ADD_URL = "https://proapi.115.com/open/offline/add_task_urls"
RECYCLE_CLEAN_URL = "https://webapi.115.com/rb/clean"
USER_INFO_URL = "https://my.115.com/?ct=ajax&ac=get_user_aq"

LOCAL_FILES_URL = "https://webapi.115.com/files"
LOCAL_MKDIR_URL = "https://webapi.115.com/files/add"
UPLOAD_INIT_URL = "https://uplb.115.com/4.0/initupload.php"
UPLOAD_KEY_URL = "https://proapi.115.com/android/2.0/user/upload_key"
UPLOAD_INFO_URL = "https://proapi.115.com/app/uploadinfo"
FILE_UPDATE_URL = "https://proapi.115.com/open/ufile/update"
# initupload 的 UA 与 appversion 必须配套（token 签名含 appversion，服务端会校验）
UPLOAD_UA = USER_AGENT
UPLOAD_APP_VERSION = APP_VERSION
SHARE_RE = re.compile(r"https?://(?:www\.)?(?:115cdn\.com|115\.com)/s/[^\s<>\"']+", re.I)
CODE_RE = re.compile(r"(?:提取码|访问码|密码|password|receive[_\s-]?code|code|pwd)[=：:\s]*([A-Za-z0-9]{4,8})", re.I)
MAGNET_RE = re.compile(r"magnet:\?xt=urn:btih:[A-Za-z0-9]{32,40}[^\s<>\"']*", re.I)
ED2K_RE = re.compile(r"ed2k://\|file\|[^\r\n<>\"']+?\|\d+\|[A-Fa-f0-9]{32}\|/?", re.I)

G_KEY_L = bytes([0x78, 0x06, 0xAD, 0x4C, 0x33, 0x86, 0x5D, 0x18, 0x4C, 0x01, 0x3F, 0x46])
RSA_RAND_KEY = bytes(16)
RSA_KEY = bytes([0x8D, 0xA5, 0xA5, 0x8D])
G_KTS = bytes(
    [
        0xF0,
        0xE5,
        0x69,
        0xAE,
        0xBF,
        0xDC,
        0xBF,
        0x8A,
        0x1A,
        0x45,
        0xE8,
        0xBE,
        0x7D,
        0xA6,
        0x73,
        0xB8,
        0xDE,
        0x8F,
        0xE7,
        0xC4,
        0x45,
        0xDA,
        0x86,
        0xC4,
        0x9B,
        0x64,
        0x8B,
        0x14,
        0x6A,
        0xB4,
        0xF1,
        0xAA,
        0x38,
        0x01,
        0x35,
        0x9E,
        0x26,
        0x69,
        0x2C,
        0x86,
        0x00,
        0x6B,
        0x4F,
        0xA5,
        0x36,
        0x34,
        0x62,
        0xA6,
        0x2A,
        0x96,
        0x68,
        0x18,
        0xF2,
        0x4A,
        0xFD,
        0xBD,
        0x6B,
        0x97,
        0x8F,
        0x4D,
        0x8F,
        0x89,
        0x13,
        0xB7,
        0x6C,
        0x8E,
        0x93,
        0xED,
        0x0E,
        0x0D,
        0x48,
        0x3E,
        0xD7,
        0x2F,
        0x88,
        0xD8,
        0xFE,
        0xFE,
        0x7E,
        0x86,
        0x50,
        0x95,
        0x4F,
        0xD1,
        0xEB,
        0x83,
        0x26,
        0x34,
        0xDB,
        0x66,
        0x7B,
        0x9C,
        0x7E,
        0x9D,
        0x7A,
        0x81,
        0x32,
        0xEA,
        0xB6,
        0x33,
        0xDE,
        0x3A,
        0xA9,
        0x59,
        0x34,
        0x66,
        0x3B,
        0xAA,
        0xBA,
        0x81,
        0x60,
        0x48,
        0xB9,
        0xD5,
        0x81,
        0x9C,
        0xF8,
        0x6C,
        0x84,
        0x77,
        0xFF,
        0x54,
        0x78,
        0x26,
        0x5F,
        0xBE,
        0xE8,
        0x1E,
        0x36,
        0x9F,
        0x34,
        0x80,
        0x5C,
        0x45,
        0x2C,
        0x9B,
        0x76,
        0xD5,
        0x1B,
        0x8F,
        0xCC,
        0xC3,
        0xB8,
        0xF5,
    ]
)
RSA_N = int(
    "8686980c0f5a24c4b9d43020cd2c22703ff3f450756529058b1cf88f09b8602136477198a6e2683149659bd122c33592fdb5ad47944ad1ea4d36c6b172aad6338c3bb6ac6227502d010993ac967d1aef00f0c8e038de2e4d3bc2ec368af2e9f10a6f1eda4f7262f136420c07c331b871bf139f74f3010e3c4fe57df3afb71683",
    16,
)
RSA_E = 0x10001


class Pan115Error(RuntimeError):
    pass


# 节流状态与 pan115_transfer 共用同一份（同 cookie 跨模块共用 last_at+Lock），
# 此前两模块各一份 dict，同账号实际速率翻倍、更易触发 115 风控
_throttle_state = pan115_throttle_state


@dataclass
class Pan115ShareLink:
    url: str
    clean_url: str
    share_code: str
    receive_code: str = ""

    def to_dict(self) -> Dict[str, str]:
        return {
            "url": self.url,
            "cleanUrl": self.clean_url,
            "shareCode": self.share_code,
            **({"receiveCode": self.receive_code} if self.receive_code else {}),
        }


def extract_115_links(text: str) -> List[Pan115ShareLink]:
    links: List[Pan115ShareLink] = []
    seen: Dict[str, Pan115ShareLink] = {}
    value = str(text or "")
    matches = list(SHARE_RE.finditer(value))
    for index, match in enumerate(matches):
        raw = trim_url(match.group(0))
        share_code = extract_share_code(raw)
        if not share_code:
            continue
        receive_code = query_password(raw) or regex_group(CODE_RE.search(raw), 1) or ""
        if not receive_code:
            # 提取码只在本链接之后、下一个链接之前的片段里找，避免多链接串话；
            # 单链接兼容全文找，多链接时首个链接还可看它之前的片段
            segment_end = matches[index + 1].start() if index + 1 < len(matches) else len(value)
            receive_code = regex_group(CODE_RE.search(value[match.end():segment_end]), 1)
            if not receive_code and len(matches) == 1:
                receive_code = regex_group(CODE_RE.search(value), 1)
            if not receive_code and index == 0 and len(matches) > 1:
                receive_code = regex_group(CODE_RE.search(value[:match.start()]), 1)
        existing = seen.get(share_code.lower())
        if existing is not None:
            # 同一分享重复出现时后一条可能才带提取码：补齐而不是丢弃
            if receive_code and not existing.receive_code:
                existing.receive_code = receive_code
                existing.clean_url = f"https://115cdn.com/s/{existing.share_code}?password={url_quote(receive_code)}"
            continue
        clean_url = f"https://115cdn.com/s/{share_code}"
        if receive_code:
            clean_url += f"?password={url_quote(receive_code)}"
        link = Pan115ShareLink(url=raw, clean_url=clean_url, share_code=share_code, receive_code=receive_code)
        seen[share_code.lower()] = link
        links.append(link)
    return links


def extract_pan115_offline_links(text: str) -> List[str]:
    value = str(text or "")
    raw_values = [
        *(match.group(0) for match in MAGNET_RE.finditer(value)),
        *(match.group(0) for match in ED2K_RE.finditer(value)),
    ]
    result: List[str] = []
    seen: set[str] = set()
    for raw in raw_values:
        normalized = normalize_offline_url(raw)
        if normalized and normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


class Pan115Client:
    def __init__(self, cookie: str, request_interval_ms: int = 2500, timeout_seconds: float = 30.0):
        self.cookie = str(cookie or "")
        # 配置数值兜底：字符串/inf/非法值不许在构造期崩
        self.request_interval_ms = max(0, min(60000, int_number(request_interval_ms, 2500)))
        try:
            timeout_value = float(timeout_seconds)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            timeout_value = 30.0
        self.timeout = timeout_value if math.isfinite(timeout_value) and timeout_value > 0 else 30.0
        self.timeout = max(1.0, min(300.0, self.timeout))
        self._last_request_at = 0.0
        self._cached_user_id = ""
        self._upload_credentials: Dict[str, str] = {}
        self._http: Optional[httpx.AsyncClient] = None
        self._http_loop_id = 0

    def _get_http_client(self) -> httpx.AsyncClient:
        """实例内连接池复用（此前每请求新建 AsyncClient，TLS 握手全重来）。

        重定向逐跳复检 Location 是否私网，防接口被重定向到内网地址。
        """
        loop_id = id(asyncio.get_running_loop())
        if self._http is None or self._http.is_closed or self._http_loop_id != loop_id:
            self._http = httpx.AsyncClient(
                timeout=self.timeout,
                follow_redirects=True,
                event_hooks={"response": [self._check_redirect]},
                trust_env=False, **pan_proxy_kwargs(),
            )
            self._http_loop_id = loop_id
        return self._http

    async def _check_redirect(self, response: httpx.Response) -> None:
        if not response.is_redirect:
            return
        location = response.headers.get("location") or ""
        if not location:
            return
        absolute = str(response.request.url.join(location))
        if is_private_download_url(absolute):
            raise Pan115Error("115 接口重定向到局域网/私网地址，已拒绝跟随")

    async def close(self) -> None:
        # quiet + 幂等
        client, self._http = self._http, None
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                pass

    aclose = close

    async def __aenter__(self) -> "Pan115Client":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    async def inspect_and_flatten(self, link: Pan115ShareLink) -> Dict[str, Any]:
        if not self.cookie.strip():
            raise Pan115Error("请先配置 115 Cookie")
        if not link.receive_code:
            raise Pan115Error("115 分享缺少提取码；请在同一条消息里带上提取码")

        files: List[Dict[str, Any]] = []
        root = await self.list_share(link.share_code, link.receive_code, "", 1000, 0)
        data = as_record(root.get("data"))
        share_info = as_record(data.get("shareinfo"))
        title = str(share_info.get("share_title") or "").strip()
        receive_code = str(share_info.get("receive_code") or link.receive_code or "").strip()

        visited_dirs: set[str] = set()
        seen_file_ids: set[str] = set()

        async def visit(dir_id: str, path: List[str], first_page: Optional[Dict[str, Any]] = None, depth: int = 0) -> None:
            if depth > PAN115_MAX_DIR_DEPTH:
                raise Pan115Error(f"115 分享目录深度超过 {PAN115_MAX_DIR_DEPTH} 层，疑似目录成环，已停止遍历")
            if dir_id in visited_dirs:
                return
            visited_dirs.add(dir_id)
            offset = 0
            page = first_page
            page_signatures: set = set()
            for _page_no in range(PAN115_MAX_LIST_PAGES):
                if page is None:
                    page = await self.list_share(link.share_code, receive_code, dir_id, 1000, offset)
                page_data = as_record(page.get("data"))
                items = page_data.get("list") if isinstance(page_data.get("list"), list) else []
                signature = tuple(
                    str(as_record(item).get("cid") or as_record(item).get("fid") or as_record(item).get("n") or "")
                    for item in items
                )
                if signature and signature in page_signatures:
                    raise Pan115Error("115 分享列表分页重复（服务端未推进 offset），已停止遍历以免无限循环")
                page_signatures.add(signature)
                for item_value in items:
                    item = as_record(item_value)
                    name = str(item.get("n") or item.get("name") or "").strip()
                    if not name:
                        continue
                    is_dir = int_number(item.get("fc"), 1) == 0
                    if is_dir:
                        child_dir_id = str(item.get("cid") or item.get("fid") or "").strip()
                        if child_dir_id and child_dir_id not in visited_dirs:
                            await visit(child_dir_id, [*path, name], None, depth + 1)
                        continue
                    file_id = str(item.get("fid") or "").strip()
                    if file_id and file_id not in seen_file_ids:
                        seen_file_ids.add(file_id)
                        files.append(
                            {
                                "id": file_id,
                                "name": name,
                                "size": int_number(item.get("s"), 0),
                                **({"sha1": str(item.get("sha") or "").lower()} if item.get("sha") else {}),
                                "path": path,
                                "status": "pending",
                            }
                        )
                offset += len(items)
                # 本页不满 limit 即最后一页；count 只在与 offset 恰好相等时才可信，
                # 缺失/偏小（只计文件不计目录等）时不能靠它截断满页
                if len(items) < 1000:
                    break
                count = int_number(page_data.get("count"), 0)
                if count and offset == count:
                    break
                page = None
            else:
                raise Pan115Error(f"115 分享列表分页超过 {PAN115_MAX_LIST_PAGES} 页，已停止遍历")

        # 根目录也走翻页遍历，避免根条目超过 1000 时被静默截断
        await visit("", [], root)
        return {"title": title, "receiveCode": receive_code, "files": files}

    async def get_download_url(self, share_code: str, receive_code: str, file_id: str) -> str:
        payload = {
            "share_code": str(share_code),
            "receive_code": str(receive_code),
            "file_id": str(file_id),
            "dl": "1",
        }
        errors: List[str] = []
        fetcher_map = {
            "app": self._fetch_app_download_url,
            "chrome": self._fetch_chrome_download_url,
            "web": self._fetch_web_download_url,
        }
        fetchers = [(label, fetcher_map[label]) for label in order_pan115_download_endpoints(self.cookie, list(fetcher_map))]
        for label, fetcher in fetchers:
            try:
                download_url = await fetcher(payload, share_code, receive_code)
                if not download_url:
                    record_pan115_download_endpoint(self.cookie, label, False)
                    errors.append(f"{label}：未返回直链")
                    continue
                if is_private_download_url(download_url):
                    record_pan115_download_endpoint(self.cookie, label, False)
                    errors.append(f"{label}：115 返回了局域网直链，已跳过")
                    continue
                record_pan115_download_endpoint(self.cookie, label, True)
                return download_url
            except Exception as error:
                # 账号失效/分享失效/限流换端点也一样，立即短路，别三端点全试；
                # 这类错误与端点健康无关，不记失败分
                if classify_pan115_account_error(error) in ("expired", "share_gone", "file_gone") or is_pan115_rate_limited_error(error):
                    raise
                record_pan115_download_endpoint(self.cookie, label, False)
                errors.append(f"{label}：{error or type(error).__name__}")
        raise Pan115Error("；".join(dict.fromkeys(errors)) or "115 未返回文件直链")

    async def add_offline_urls(self, urls: List[str], target_dir_id: str) -> str:
        try:
            return await self.add_offline_urls_open(urls, target_dir_id)
        except Exception as open_error:
            # 账号失效/限流换 legacy 接口也一样，直接抛，别加重限流
            if classify_pan115_account_error(open_error) == "expired" or is_pan115_rate_limited_error(open_error):
                raise
            # 只有明确未受理（业务 errno / 4xx 拒绝）才回退 legacy；超时/网络
            # 错误时 open 接口可能已经受理，盲目回退会重复提交（本地无离线
            # 任务列表接口可查，只能停下来让用户确认，避免重复任务）
            if not _offline_explicitly_rejected(open_error):
                raise Pan115Error(
                    f"115 open 离线提交结果未知（{open_error}），可能已被受理，"
                    "已停止自动回退以免重复提交；请到 115 离线列表确认后再重试"
                ) from open_error
            if len(urls) == 1:
                return await self.add_offline_urls_legacy(urls, target_dir_id, open_error)
            try:
                return await self.add_offline_urls_legacy(urls, target_dir_id, open_error)
            except Exception as batch_error:
                if classify_pan115_account_error(batch_error) == "expired" or is_pan115_rate_limited_error(batch_error):
                    raise
                if not _offline_explicitly_rejected(batch_error):
                    raise Pan115Error(
                        f"115 批量离线提交结果未知（{batch_error}），部分任务可能已被受理，"
                        "已停止逐个重提以免重复提交；请到 115 离线列表确认后再重试"
                    ) from batch_error
                # 批量明确未受理才逐个提；逐个提时已成功的绝不重提，失败汇总抛出。
                # 限流/账号失效后立即停，剩余标记未提交，不再逐个撞限流
                messages: List[str] = []
                success_urls: List[str] = []
                failures: List[str] = []
                failed_urls: List[str] = []
                unsubmitted_urls: List[str] = []
                for index, url in enumerate(urls):
                    try:
                        messages.append(await self.add_offline_urls_legacy([url], target_dir_id, open_error))
                        success_urls.append(url)
                    except Exception as error:
                        failures.append(f"{url}：{error}")
                        failed_urls.append(url)
                        if classify_pan115_account_error(error) == "expired" or is_pan115_rate_limited_error(error):
                            unsubmitted_urls = list(urls[index + 1:])
                            break
                if failures or unsubmitted_urls:
                    parts = [
                        f"115 离线逐个提交：成功 {len(success_urls)} 个（请勿重复提交）",
                        f"失败 {len(failed_urls)} 个：{'；'.join(failures)}",
                    ]
                    if unsubmitted_urls:
                        parts.append(f"未提交 {len(unsubmitted_urls)} 个（限流/账号失效已停止提交）")
                    partial_error = Pan115Error("，".join(parts))
                    # 结构化部分成功信息：上层据此逐条标记，不再把整批报全失败
                    partial_error.pan115_success_urls = success_urls  # type: ignore[attr-defined]
                    partial_error.pan115_failed_urls = failed_urls  # type: ignore[attr-defined]
                    partial_error.pan115_unsubmitted_urls = unsubmitted_urls  # type: ignore[attr-defined]
                    raise partial_error
                return messages[-1] if messages else str(open_error)

    async def add_offline_urls_open(self, urls: List[str], target_dir_id: str) -> str:
        payload = await self.post_form(
            OPEN_OFFLINE_ADD_URL,
            "115 open 离线任务",
            {
                "urls": "\n".join(urls),
                "wp_path_id": str(target_dir_id or "0"),
            },
            allow_existing=True,
        )
        return pan115_message(payload) or f"已批量提交 {len(urls)} 个离线任务"

    async def add_offline_urls_legacy(self, urls: List[str], target_dir_id: str, cause: Optional[BaseException] = None) -> str:
        sign = await self.get_offline_sign()
        payload = build_pan115_offline_payload(urls, target_dir_id, sign)
        response = await self.request_encrypted(OFFLINE_ADD_URL, payload, "115 离线任务", allow_existing=True)
        message = pan115_message(response) or f"已提交 {len(urls)} 个离线任务"
        if cause:
            return f"{message}（open 接口回退）"
        return message

    async def clean_recycle_bin(self, password: str = "") -> str:
        payload = await self.post_form(RECYCLE_CLEAN_URL, "115 清空回收站", {"password": password} if password else {})
        return pan115_message(payload) or "回收站已清空"

    async def user_info(self) -> Dict[str, Any]:
        return await self.request_json(USER_INFO_URL, "115 用户信息")

    async def get_offline_sign(self) -> Dict[str, str]:
        payload = await self.request_json(OFFLINE_SIGN_URL, "115 离线签名")
        data = as_record(payload.get("data"))
        sign = str(payload.get("sign") or data.get("sign") or "").strip()
        sign_time = str(payload.get("time") or data.get("time") or "").strip()
        if not sign or not sign_time:
            raise Pan115Error("115 离线签名响应缺少 sign/time")
        return {"sign": sign, "time": sign_time}

    # ------------------------------------------------------------------
    # 本地盘操作（123 → 115 搬运使用）
    # ------------------------------------------------------------------
    async def list_local_dir(self, dir_id: str, limit: int, offset: int) -> Dict[str, Any]:
        return await self.request_json(
            LOCAL_FILES_URL,
            "115 本地盘列表",
            params={
                "aid": "1",
                "cid": str(dir_id or "0"),
                "limit": str(limit),
                "offset": str(offset),
                "show_dir": "1",
                "count_folders": "1",
                "record_open_time": "1",
                "format": "json",
            },
        )

    async def list_local_entries(self, dir_id: str) -> List[Dict[str, Any]]:
        """翻页列出目录下全部条目，规范化为 {fid,name,size,isDir,sha,pickCode}。"""
        entries: List[Dict[str, Any]] = []
        seen_entry_ids: set = set()
        offset = 0
        page_signatures: set = set()
        for _page_no in range(PAN115_MAX_LIST_PAGES):
            payload = await self.list_local_dir(dir_id, 1000, offset)
            items = local_list_items(payload)
            if not items:
                break
            signature = tuple(
                str(item.get("cid") or item.get("fid") or item.get("file_id") or item.get("n") or "")
                for item in items
            )
            if signature in page_signatures:
                raise Pan115Error("115 本地盘列表分页重复（服务端未推进 offset），已停止遍历以免无限循环")
            page_signatures.add(signature)
            for item in items:
                name = str(item.get("n") or item.get("fn") or item.get("file_name") or item.get("name") or "").strip()
                if not name:
                    continue
                is_dir = local_item_is_dir(item)
                # 115 files 列表：目录条目的 ID 在 cid（没有 fid），文件条目在 fid
                if is_dir:
                    fid = str(item.get("cid") or item.get("category_id") or item.get("fid") or item.get("file_id") or item.get("id") or "").strip()
                else:
                    fid = str(item.get("fid") or item.get("file_id") or item.get("id") or "").strip()
                if not fid or (fid, is_dir) in seen_entry_ids:
                    continue
                seen_entry_ids.add((fid, is_dir))
                entries.append({
                    "fid": fid,
                    "name": name,
                    "size": 0 if is_dir else int_number(item.get("s") or item.get("fs") or item.get("file_size") or item.get("size"), 0),
                    "isDir": is_dir,
                    "sha": str(item.get("sha") or item.get("sha1") or item.get("file_sha1") or "").strip().lower(),
                    "pickCode": str(item.get("pc") or item.get("pick_code") or item.get("pickcode") or "").strip(),
                })
            offset += len(items)
            if len(items) < 1000:
                break
            count = local_list_count(payload, 0)
            if count and offset == count:
                break
        else:
            raise Pan115Error(f"115 本地盘列表分页超过 {PAN115_MAX_LIST_PAGES} 页，已停止遍历")
        return entries

    async def ensure_local_dir(self, parent_cid: str, name: str) -> str:
        """在 parent_cid 下找同名目录，找不到就创建，返回目录 cid。"""
        for entry in await self.list_local_entries(parent_cid):
            if entry.get("isDir") and entry.get("name") == name:
                return str(entry.get("fid") or "")
        return await self.mkdir_local_dir(parent_cid, name)

    async def mkdir_local_dir(self, parent_cid: str, name: str) -> str:
        """直接创建目录（不做同名检查，重复创建由调用方先用列表判断）。

        注意 webapi files/add 的目录名字段是 cname（不是 file_name）。
        响应里目录 ID 的位置随端点/版本漂移（顶层 cid、data.file_id、
        data.category_id……），解析不到时回查父目录列表按名字定位，仍找不到
        才报错并附带响应片段，便于继续排查。
        """
        try:
            payload = await self.post_form(
                LOCAL_MKDIR_URL,
                "115 新建目录",
                {"pid": str(parent_cid or "0"), "cname": name},
            )
        except Pan115Error as error:
            # errno 20004：同名目录已存在——回查父目录按名字定位（并发/重复创建时自愈）
            if "20004" in str(error) or "已存在" in str(error):
                for entry in await self.list_local_entries(parent_cid):
                    if entry.get("isDir") and entry.get("name") == name:
                        return str(entry.get("fid") or "")
            raise
        raw_data = payload.get("data")
        data = as_record(raw_data)
        if isinstance(raw_data, list) and raw_data:
            data = as_record(raw_data[0])
        cid = str(
            payload.get("cid")
            or data.get("file_id") or data.get("fileID") or data.get("fid")
            or data.get("category_id") or data.get("cid") or data.get("id")
            or (raw_data if isinstance(raw_data, int) else None)
            or payload.get("file_id") or payload.get("id")
            or ""
        ).strip()
        if cid and cid != "0":
            return cid
        # 响应里没有可识别的 ID：回查父目录，按名字找刚建的目录
        try:
            for entry in await self.list_local_entries(parent_cid):
                if entry.get("isDir") and entry.get("name") == name:
                    return str(entry.get("fid") or "")
        except Exception:
            pass
        try:
            snippet = json.dumps(payload, ensure_ascii=False)[:200]
        except Exception:
            snippet = str(payload)[:200]
        raise Pan115Error(f"115 新建目录未返回目录 ID：{name}（响应片段：{snippet}）")

    async def rename_local_file(self, file_id: str, new_name: str) -> None:
        await self.post_form(
            FILE_UPDATE_URL,
            "115 重命名文件",
            {"file_id": str(file_id), "file_name": new_name},
        )

    async def upload_init_fast(
        self,
        file_name: str,
        sha1: str,
        size: int,
        target_pid: str,
        fetch_range_bytes=None,
    ) -> Dict[str, Any]:
        """115 秒传：uplb 4.0/initupload.php（Cookie + userid/userkey 认证）。

        注意不要用 proapi 的 /open/upload/init——它要求 Bearer access_token，
        纯 Cookie 会报"access_token 格式错误"。initupload 的请求体与响应都是
        AES 加密 + LZ4 压缩（签名协议见 pan115_cipher），响应 status==2 即秒传
        成功；status==7 时服务器下发 sign_check（HTTP Range 形式的字节范围）做
        二次验证，取到片段算 SHA1 作为 sign_val 重发；其余状态视为 115 服务器
        上没有该文件。偶发 HTTP 401 重试即可（p115client 注明的已知怪癖）。
        """
        if not re.fullmatch(r"[0-9a-fA-F]{40}", str(sha1 or "")):
            raise Pan115Error("115 秒传需要 40 位 SHA1")
        creds = await self._get_upload_credentials()
        safe_size = max(0, int_number(size, 0))
        base_payload = {
            "fileid": str(sha1).upper(),
            "filename": str(file_name or "file"),
            "filesize": str(safe_size),
            "target": f"U_1_{str(target_pid or '0')}",
            "topupload": "true",
            "userid": creds["userid"],
            "userkey": creds["userkey"],
            "sign_key": "",
            "sign_val": "",
            "appversion": UPLOAD_APP_VERSION,
        }
        payload = dict(base_payload)
        challenged = False
        unauthorized = 0  # 连续 401 计数：任一非 401 响应即重置，偶发 401 不累计误判
        for _attempt in range(8):
            request = build_upload_request(payload)
            status_code, payload_json = await self._post_upload_init(request)
            if status_code == 401:
                unauthorized += 1
                if unauthorized >= 4:
                    break
                continue
            unauthorized = 0
            if status_code >= 300 or payload_json is None:
                raise Pan115Error(f"115 秒传接口 HTTP {status_code}")
            if not isinstance(payload_json, dict):
                raise Pan115Error(f"115 秒传接口返回非对象 JSON（类型 {type(payload_json).__name__}）")
            if payload_json.get("state") is False:
                raise Pan115Error(pan115_message(payload_json) or "115 秒传接口返回失败")
            data = as_record(payload_json.get("data"))
            status = int_number(data.get("status"), int_number(payload_json.get("status"), 0))
            if status == 2:
                # pickcode 不是 fileId，绝不能冒充：只认 file_id/fileid，
                # pickcode 单独透传，缺 fileId 时回查目录确认落盘
                file_id = str(
                    data.get("file_id") or data.get("fileid") or payload_json.get("file_id") or ""
                ).strip()
                pick_code = str(data.get("pickcode") or data.get("pick_code") or "").strip()
                reported_size = int_number(
                    data.get("file_size") or data.get("filesize") or data.get("size"), -1
                )
                if reported_size >= 0 and reported_size != safe_size:
                    raise Pan115Error(
                        f"115 秒传返回大小不符：期望 {safe_size}，实际 {reported_size}，拒绝按成功处理"
                    )
                if not file_id:
                    file_id = await self._find_uploaded_file_id(target_pid, file_name, sha1, safe_size)
                    if not file_id:
                        raise Pan115Error("115 秒传返回 status==2 但未返回 fileId，目标目录也未找到该文件（协议错误）")
                result: Dict[str, Any] = {"reuse": True, "fileId": file_id}
                if pick_code:
                    result["pickCode"] = pick_code
                return result
            if status != 7 or challenged:
                return {"reuse": False, "fileId": "", "status": status}
            sign_key = str(data.get("sign_key") or payload_json.get("sign_key") or "").strip()
            sign_check = str(data.get("sign_check") or payload_json.get("sign_check") or "").strip()
            if not sign_key or not sign_check:
                return {"reuse": False, "fileId": "", "status": status}
            if fetch_range_bytes is None:
                raise Pan115Error("115 要求秒传二次验证，但缺少文件内容读取通道")
            content = await fetch_range_bytes(sign_check)
            if content is None:
                return {"reuse": False, "fileId": "", "status": status}
            sign_val = content if isinstance(content, str) else hashlib.sha1(content).hexdigest().upper()
            payload = {**base_payload, "sign_key": sign_key, "sign_val": sign_val.upper()}
            challenged = True
        if unauthorized:
            # 401 重试耗尽是凭据失效，不是"服务器上没有该文件"：清缓存并抛
            # auth 错误，避免上层误判为秒传未命中
            self._upload_credentials = {}
            self._cached_user_id = ""
            raise Pan115Error(
                f"115 秒传接口持续返回 HTTP 401（{unauthorized} 次），Cookie/上传凭据可能已失效，请更新 115 Cookie"
            )
        return {"reuse": False, "fileId": ""}

    async def _find_uploaded_file_id(self, target_pid: str, file_name: str, sha1: str, size: int) -> str:
        try:
            entries = await self.list_local_entries(str(target_pid or "0"))
        except Exception as error:
            logger.warning("115 秒传落盘回查失败", extra={"error": str(error)})
            return ""
        wanted_sha = str(sha1 or "").strip().lower()
        for entry in entries:
            if entry.get("isDir"):
                continue
            if wanted_sha and str(entry.get("sha") or "").lower() == wanted_sha:
                return str(entry.get("fid") or "")
            if entry.get("name") == file_name and int_number(entry.get("size"), -1) == max(0, int_number(size, 0)):
                return str(entry.get("fid") or "")
        return ""

    async def _post_upload_init(self, request: Dict[str, Any]) -> tuple:
        """POST initupload 并解密响应；返回 (http_status, 解密 JSON 或 None)。"""
        await self._throttle()
        client = self._get_http_client()
        response = await client.post(
            UPLOAD_INIT_URL,
            params=request["params"],
            content=request["data"],
            headers={
                "accept": "*/*",
                "content-type": "application/x-www-form-urlencoded",
                "cookie": self.cookie,
                "user-agent": UPLOAD_UA,
            },
        )
        if response.status_code != 200:
            return response.status_code, None
        content = response.content
        text = content.decode("utf-8", "replace").strip()
        # 依次尝试：明文 JSON / AES+LZ4 / 仅 AES / 仅 LZ4 / 项目内 RSA 方案
        if text.startswith("{"):
            try:
                return response.status_code, json.loads(text)
            except Exception:
                pass
        try:
            return response.status_code, decode_upload_response(content)
        except Exception:
            pass
        try:
            from .pan115_cipher import aes_cbc_decrypt as _dec, lz4_decompress as _lz4, AES_KEY as _K, AES_IV as _IV
            aligned = content[:len(content) & -16]
            plain = _dec(aligned, _K, _IV)
            try:
                return response.status_code, json.loads(_lz4(plain))
            except Exception:
                pass
            return response.status_code, json.loads(plain)
        except Exception:
            pass
        try:
            from .pan115_cipher import lz4_decompress as _lz4_only
            return response.status_code, json.loads(_lz4_only(content))
        except Exception:
            pass
        try:
            from urllib.parse import unquote
            return response.status_code, json.loads(pan115_rsa_decrypt(unquote(text)))
        except Exception:
            pass
        raise Pan115Error(
            f"115 秒传响应无法解析（{len(content)} 字节，hex：{content.hex()[:480]}，片段：{text[:120]!r}）"
        )

    async def _get_upload_credentials(self) -> Dict[str, str]:
        """获取秒传必需的 userid + userkey（Cookie 认证，进程内缓存）。

        优先 android/2.0/user/upload_key（p115client 的标准取法），
        失败再试 app/uploadinfo；都不给 userkey 时报错并附带响应片段。
        """
        if self._upload_credentials:
            return self._upload_credentials
        errors: List[str] = []
        for url, label in (
            (UPLOAD_KEY_URL, "115 上传凭据"),
            (UPLOAD_INFO_URL, "115 上传信息"),
        ):
            try:
                payload = await self.request_json(url, label)
            except Pan115Error as error:
                errors.append(f"{label}：{error or type(error).__name__}")
                continue
            data = as_record(payload.get("data"))
            if isinstance(payload.get("data"), list) and payload["data"]:
                data = as_record(payload["data"][0])
            userkey = str(data.get("userkey") or data.get("userKey") or payload.get("userkey") or "").strip()
            if not userkey:
                errors.append(f"{label}：响应缺少 userkey（键：{sorted(set(data) | set(payload))[:12]}）")
                continue
            user_id = str(data.get("user_id") or data.get("userId") or "").strip()
            if not user_id:
                user_id = await self.get_user_id()
            # Cookie 的 UID 形如 9999966_R2_1787280212，上传接口只要下划线前的数字段
            user_id = user_id.split("_", 1)[0].strip()
            self._upload_credentials = {"userid": user_id, "userkey": userkey}
            return self._upload_credentials
        raise Pan115Error("；".join(errors) or "115 上传凭据获取失败")

    async def get_user_id(self) -> str:
        if self._cached_user_id:
            return self._cached_user_id
        match = re.search(r"(?:^|;\s*)UID=([^;]+)", self.cookie, re.I)
        if match:
            self._cached_user_id = match.group(1)
            return self._cached_user_id
        info = await self.user_info()
        user_id = self.user_id_from_payload(info)
        if not user_id:
            raise Pan115Error("115 Cookie 中缺少 UID，且用户信息接口未返回用户 ID")
        self._cached_user_id = user_id
        return user_id

    def user_id_from_payload(self, payload: Any) -> str:
        root = as_record(payload)
        data = as_record(root.get("data"))
        value = root.get("uid") or root.get("user_id") or data.get("uid") or data.get("user_id") or data.get("id")
        return "" if value is None else str(value)

    async def list_all_share_root(self, share_code: str, receive_code: str) -> List[Dict[str, Any]]:
        result: List[Dict[str, Any]] = []
        offset = 0
        page_signatures: set = set()
        for _page_no in range(PAN115_MAX_LIST_PAGES):
            page = await self.list_share(share_code, receive_code, "", 1000, offset)
            data = as_record(page.get("data"))
            items = data.get("list") if isinstance(data.get("list"), list) else []
            signature = tuple(
                str(as_record(item).get("cid") or as_record(item).get("fid") or as_record(item).get("n") or "")
                for item in items
            )
            if signature and signature in page_signatures:
                raise Pan115Error("115 分享列表分页重复（服务端未推进 offset），已停止遍历以免无限循环")
            page_signatures.add(signature)
            result.extend(as_record(item) for item in items)
            offset += len(items)
            if len(items) < 1000:
                break
            count = int_number(data.get("count"), 0)
            if count and offset == count:
                break
        else:
            raise Pan115Error(f"115 分享列表分页超过 {PAN115_MAX_LIST_PAGES} 页，已停止遍历")
        return result

    async def list_share(self, share_code: str, receive_code: str, dir_id: str, limit: int, offset: int) -> Dict[str, Any]:
        response = await self.request_json(
            SHARE_SNAP_URL,
            "115 分享列表",
            params={
                "share_code": str(share_code),
                "receive_code": str(receive_code),
                "cid": str(dir_id),
                "limit": str(limit),
                "asc": "0",
                "offset": str(offset),
                "format": "json",
            },
            headers={"referer": f"https://115.com/s/{share_code}?password={receive_code}&"},
        )
        if not response.get("data"):
            raise Pan115Error(pan115_message(response) or "115 分享列表为空或无权限访问")
        return response

    async def post_form(
        self, url: str, label: str, form: Dict[str, str], referer: str = "", allow_existing: bool = False
    ) -> Dict[str, Any]:
        headers = {"content-type": "application/x-www-form-urlencoded"}
        if referer:
            headers["referer"] = referer
        return await self.request_json(
            url, label, method="POST", headers=headers, data=form, allow_existing=allow_existing
        )

    async def request_encrypted(
        self, url: str, payload: Dict[str, str], label: str, allow_existing: bool = False
    ) -> Dict[str, Any]:
        body = {"data": pan115_rsa_encrypt(json.dumps(payload, ensure_ascii=False))}
        response = await self.request_json(
            url, label, method="POST",
            headers={"content-type": "application/x-www-form-urlencoded"}, data=body,
            allow_existing=allow_existing,
        )
        if isinstance(response.get("data"), str):
            response = {**response, "data": parse_maybe_encrypted_payload(str(response.get("data")), label)}
        return response

    async def request_json(
        self,
        url: str,
        label: str,
        method: str = "GET",
        params: Optional[Dict[str, str]] = None,
        headers: Optional[Dict[str, str]] = None,
        data: Optional[Dict[str, str]] = None,
        allow_existing: bool = False,
    ) -> Dict[str, Any]:
        await self._throttle()
        client = self._get_http_client()
        response = await client.request(
            method,
            url,
            params=params,
            data=data,
            headers={
                "accept": "application/json, text/plain, */*",
                "cookie": self.cookie,
                "user-agent": USER_AGENT,
                **(headers or {}),
            },
        )
        payload = read_pan115_payload(response, label)
        assert_pan115_ok(response, payload, label, allow_existing=allow_existing)
        return payload

    async def _fetch_app_download_url(self, payload: Dict[str, str], share_code: str, receive_code: str) -> str:
        response = await self.request_json(
            SHARE_DOWN_APP_URL,
            "115 app downurl",
            method="POST",
            headers={"content-type": "application/x-www-form-urlencoded", "referer": f"https://115.com/s/{share_code}?password={receive_code}&"},
            data={"data": pan115_rsa_encrypt(json.dumps(payload, ensure_ascii=False))},
        )
        data = response.get("data")
        if isinstance(data, str):
            try:
                data = json.loads(pan115_rsa_decrypt(data))
            except Exception as error:
                logger.warning("115 app downurl RSA 解密失败", extra={"error": str(error)})
                raise Pan115Error("115 app downurl 响应解密失败（协议错误）") from error
        return find_http_url(data)

    async def _fetch_chrome_download_url(self, payload: Dict[str, str], share_code: str, receive_code: str) -> str:
        response = await self.request_json(SHARE_DOWN_CHROME_URL, "115 取直链", params=payload, headers={"referer": f"https://115.com/s/{share_code}?password={receive_code}&"})
        return find_http_url(response.get("data"))

    async def _fetch_web_download_url(self, payload: Dict[str, str], share_code: str, receive_code: str) -> str:
        response = await self.request_json(SHARE_DOWN_WEB_URL, "115 取直链", params=payload, headers={"referer": f"https://115.com/s/{share_code}?password={receive_code}&"})
        return find_http_url(response.get("data"))

    async def _throttle(self) -> None:
        if self.request_interval_ms <= 0:
            return
        # 节流状态按 cookie 进程级共享并用 Lock 串行：多 client 实例/多任务
        # 并发时各自算 elapsed 会同时放行，等于没节流
        state = _throttle_state(self.cookie)
        async with state["lock"]:
            wait_ms = self.request_interval_ms - (time.monotonic() - state["last_at"]) * 1000
            if wait_ms > 0:
                await asyncio.sleep(wait_ms / 1000)
            state["last_at"] = time.monotonic()
            self._last_request_at = state["last_at"]


def summarize_helper_results(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    success = len([item for item in results if item.get("ok")])
    return {
        "ok": bool(results) and success == len(results),
        "total": len(results),
        "success": success,
        "failed": len(results) - success,
        "results": results,
    }


async def submit_115_offline_from_text(config: Dict[str, Any], text: str) -> Dict[str, Any]:
    ensure_helper_enabled(config)
    urls = extract_pan115_offline_links(text)
    if not urls:
        raise Pan115Error("没有找到 magnet 或 ed2k 链接")
    client = create_helper_client(config)
    target_dir_id = str(config.get("offlineTargetDirId") or "0")
    results: List[Dict[str, Any]] = []
    try:
        chunks = offline_submit_chunks(urls)
        for chunk_index, batch in enumerate(chunks):
            try:
                message = await client.add_offline_urls(batch, target_dir_id)
                results.extend({"ok": True, "type": "offline", "label": url, "link": url, "message": message} for url in batch)
            except Exception as error:
                # 部分成功逐条标记，不再整批报全失败（否则用户重提会重复）
                success_urls = set(getattr(error, "pan115_success_urls", []) or [])
                unsubmitted_urls = set(getattr(error, "pan115_unsubmitted_urls", []) or [])
                for url in batch:
                    if url in success_urls:
                        results.append({"ok": True, "type": "offline", "label": url, "link": url,
                                        "message": "已提交（批量部分成功，请勿重复提交）"})
                    elif url in unsubmitted_urls:
                        results.append({"ok": False, "type": "offline", "label": url, "link": url,
                                        "message": "未提交：限流/账号失效已停止提交"})
                    else:
                        results.append({"ok": False, "type": "offline", "label": url, "link": url, "message": str(error)})
                # 限流/账号失效后不再提交后续批次，逐个撞只会加重限流
                if (
                    classify_pan115_account_error(error) == "expired"
                    or is_pan115_rate_limited_error(error)
                    or unsubmitted_urls
                ):
                    for rest_batch in chunks[chunk_index + 1:]:
                        results.extend(
                            {"ok": False, "type": "offline", "label": url, "link": url,
                             "message": "未提交：前一批次限流/账号失效，已停止提交"}
                            for url in rest_batch
                        )
                    break
    finally:
        await client.close()
    return summarize_helper_results(results)


async def empty_115_recycle(config: Dict[str, Any]) -> Dict[str, Any]:
    ensure_helper_enabled(config)
    client = create_helper_client(config)
    try:
        message = await client.clean_recycle_bin(str(config.get("trashPassword") or ""))
    finally:
        await client.close()
    return summarize_helper_results([{"ok": True, "type": "recycle", "label": "115 回收站", "message": message}])


async def helper_status(config: Dict[str, Any]) -> Dict[str, Any]:
    account = select_115_account(config)
    client = Pan115Client(account["cookie"], int_number(config.get("requestIntervalMs"), 2500))
    try:
        info = await client.user_info()
    finally:
        await client.close()
    return {"ok": True, "accountName": account["name"], "userId": client.user_id_from_payload(info), "raw": info}


def ensure_helper_enabled(config: Dict[str, Any]) -> None:
    if not config.get("enabled"):
        raise Pan115Error("115 助手未启用")
    select_115_account(config)


def create_helper_client(config: Dict[str, Any]) -> Pan115Client:
    account = select_115_account(config)
    return Pan115Client(account["cookie"], int_number(config.get("requestIntervalMs"), 2500))


def select_115_account(config: Dict[str, Any]) -> Dict[str, str]:
    line = first_115_cookie_line(config)
    split_index = line.find("|")
    name = line[:split_index].strip() if split_index > 0 else "默认账号"
    cookie = line[split_index + 1 :].strip() if split_index > 0 else line.strip()
    if not cookie:
        raise Pan115Error("请先配置 115 Cookie")
    return {"name": name or "默认账号", "cookie": cookie}


def first_115_cookie_line(config: Dict[str, Any]) -> str:
    direct = str(config.get("pan115Cookie") or "").strip()
    if direct:
        return next((line.strip() for line in re.split(r"\n\s*\n|[\r\n]+", direct) if line.strip()), "")
    legacy_pool = config.get("pan115Cookies") if isinstance(config.get("pan115Cookies"), list) else []
    return next((str(value or "").strip() for value in legacy_pool if str(value or "").strip()), "")


def transfer_cookie_pool(config: Dict[str, Any]) -> List[Dict[str, str]]:
    raw_values = [*(config.get("pan115Cookies") if isinstance(config.get("pan115Cookies"), list) else []), config.get("pan115Cookie") or ""]
    lines = [line.strip() for value in raw_values for line in re.split(r"\n\s*\n|[\r\n]+", str(value or "")) if line.strip()]
    result: List[Dict[str, str]] = []
    seen: set[str] = set()
    for line in lines:
        split_index = line.find("|")
        name = line[:split_index].strip() if split_index > 0 else f"账号 {len(result) + 1}"
        cookie = line[split_index + 1 :].strip() if split_index > 0 else line
        if cookie and cookie not in seen:
            seen.add(cookie)
            result.append({"name": name or f"账号 {len(result) + 1}", "cookie": cookie})
    return result


def build_pan115_offline_payload(urls: List[str], target_dir_id: str, sign: Dict[str, str]) -> Dict[str, str]:
    single = len(urls) == 1
    payload = {
        "ac": "add_task_url" if single else "add_task_urls",
        "wp_path_id": str(target_dir_id or "0"),
        "savepath": "",
        "sign": str(sign.get("sign") or ""),
        "time": str(sign.get("time") or ""),
        "app_ver": APP_VERSION,
    }
    if single:
        payload["url"] = urls[0] if urls else ""
    else:
        for index, url in enumerate(urls):
            payload[f"url[{index}]"] = url
    return payload


def offline_submit_chunks(urls: List[str]) -> List[List[str]]:
    result: List[List[str]] = []
    batch: List[str] = []
    for url in urls:
        batch.append(url)
        if len(batch) >= 50:
            result.append(batch)
            batch = []
    if batch:
        result.append(batch)
    return result


def read_pan115_payload(response: httpx.Response, label: str) -> Dict[str, Any]:
    text = response.text.strip()
    if not text:
        raise Pan115Error(f"{label} 返回空响应（HTTP {response.status_code}）")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        try:
            payload = json.loads(pan115_rsa_decrypt(text))
        except Exception:
            if re.search(r"^<!doctype|^<html", text, re.I):
                # 文案不写「Cookie 失效」防误判 expired（P1）；结构化标记 transient
                webpage_error = Pan115Error(
                    f"{label} 返回了网页页面（风控网页，HTTP {response.status_code}），可能是接口临时风控或需要验证，请稍后重试"
                )
                webpage_error.pan115_error_kind = "transient"  # type: ignore[attr-defined]
                raise webpage_error
            raise Pan115Error(f"{label} 返回的不是 JSON（HTTP {response.status_code}）：{response_snippet(text)}")
    if not isinstance(payload, dict):
        raise Pan115Error(
            f"{label} 返回非对象 JSON（HTTP {response.status_code}，类型 {type(payload).__name__}）"
        )
    return payload


def parse_maybe_encrypted_payload(value: str, label: str) -> Any:
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        try:
            return json.loads(pan115_rsa_decrypt(value))
        except Exception as error:
            raise Pan115Error(f"{label} 加密响应解析失败") from error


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


# "已存在算成功"只认 errno 白名单（20004 同名已存在），且仅限调用方明确声明
# 幂等场景（离线提交）时按文案兜底；其他接口的"重复/已存在"一律按失败抛，
# 避免把鉴权失败、参数错误等误报成功
_EXISTING_OK_ERRNOS = {20004}
_EXISTING_OK_MESSAGE_RE = re.compile(r"无需重复|已经接收|任务已存在|已存在相同", re.I)


def assert_pan115_ok(
    response: httpx.Response, payload: Dict[str, Any], label: str, allow_existing: bool = False
) -> None:
    if 200 <= response.status_code < 300 and payload.get("state") is not False and _errno_ok(payload.get("errno")):
        return
    message = pan115_message(payload) or f"{label} 请求失败"
    errno = payload.get("errno")
    if 200 <= response.status_code < 300 and allow_existing:
        errno_value = int_number(errno, -1)
        if errno_value in _EXISTING_OK_ERRNOS or _EXISTING_OK_MESSAGE_RE.search(message):
            return
    if errno is not None and not _errno_ok(errno):
        message = f"[errno {errno}] {message}"
    raise Pan115Error(f"{message}（HTTP {response.status_code}）")


def _offline_explicitly_rejected(error: BaseException) -> bool:
    """离线提交是否明确未受理：业务 errno 拒绝或 4xx（429 限流除外）。

    超时/网络/5xx/风控网页都属于结果未知，服务端可能已受理，不能回退重提。
    """
    if isinstance(error, (httpx.TransportError, asyncio.TimeoutError, TimeoutError, ConnectionError)):
        return False
    message = str(error)
    if is_pan115_rate_limited_error(error):  # type: ignore[arg-type]
        return False
    if re.search(r"\[errno\s*\d+\]", message):
        return True
    http_match = re.search(r"HTTP\s*(\d{3})", message)
    if http_match:
        return 400 <= int(http_match.group(1)) < 500
    return False


def pan115_message(payload: Dict[str, Any]) -> str:
    data = as_record(payload.get("data"))
    return str(payload.get("error") or payload.get("message") or payload.get("msg") or data.get("error") or data.get("message") or data.get("msg") or "").strip()


def pan115_rsa_encrypt(value: str) -> str:
    tmp = xor_bytes(value.encode("utf-8"), RSA_KEY)[::-1]
    xored = RSA_RAND_KEY + xor_bytes(tmp, G_KEY_L)
    return base64.b64encode(rsa_transform_blocks(xored, 117, 128, encrypt=True)).decode("ascii")


def pan115_rsa_decrypt(value: str) -> str:
    data = rsa_transform_blocks(base64.b64decode(value), 128, 0, encrypt=False)
    body = data[16:]
    key = rsa_gen_key(data[:16], 12)
    tmp = xor_bytes(body, key)[::-1]
    return xor_bytes(tmp, RSA_KEY).decode("utf-8")


def rsa_transform_blocks(input_value: bytes, in_size: int, out_size: int, encrypt: bool) -> bytes:
    chunks: List[bytes] = []
    for offset in range(0, len(input_value), in_size):
        block = input_value[offset : offset + in_size]
        number = pad_pkcs1(block) if encrypt else buffer_to_int(block)
        transformed = pow(number, RSA_E, RSA_N)
        if encrypt:
            chunks.append(int_to_buffer(transformed, out_size))
        else:
            plain = int_to_buffer(transformed)
            zero_index = plain.find(b"\x00")
            chunks.append(plain[zero_index + 1 :] if zero_index >= 0 else plain)
    return b"".join(chunks)


def pad_pkcs1(block: bytes) -> int:
    if len(block) > 117:
        raise Pan115Error("115 RSA block too large")
    return buffer_to_int(bytes([0]) + bytes([2]) * (126 - len(block)) + bytes([0]) + block)


def rsa_gen_key(rand_key: bytes, length: int = 4) -> bytes:
    key = bytearray(length)
    row = length * (length - 1)
    index = 0
    for i in range(length):
        x = (rand_key[i] + G_KTS[index]) & 0xFF
        key[i] = G_KTS[row] ^ x
        row -= length
        index += length
    return bytes(key)


def xor_bytes(source: bytes, key: bytes) -> bytes:
    out = bytearray(len(source))
    remainder = len(source) & 3
    if remainder:
        out[:remainder] = xor_chunk(source, key, 0, remainder)
    for start in range(remainder, len(source), len(key)):
        length = min(len(key), len(source) - start)
        out[start : start + length] = xor_chunk(source, key, start, length)
    return bytes(out)


def xor_chunk(source: bytes, key: bytes, start: int, length: int) -> bytes:
    value = buffer_to_int(source[start : start + length]) ^ buffer_to_int(key[:length])
    return int_to_buffer(value, length)


def buffer_to_int(value: bytes) -> int:
    return int.from_bytes(value, "big") if value else 0


def int_to_buffer(value: int, size: int = 0) -> bytes:
    if value == 0:
        raw = b"\x00"
    else:
        raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    if size and len(raw) < size:
        raw = bytes(size - len(raw)) + raw
    return raw[-size:] if size else raw


def trim_url(value: str) -> str:
    return re.sub(r"[)，。；;,\])]+$", "", str(value or ""))


def extract_share_code(value: str) -> str:
    try:
        from urllib.parse import urlparse

        parsed = urlparse(value)
        parts = [part for part in parsed.path.split("/") if part]
        return parts[1] if len(parts) >= 2 and parts[0] == "s" else ""
    except Exception:
        match = re.search(r"/s/([A-Za-z0-9]+)", value, re.I)
        return match.group(1) if match else ""


def query_password(value: str) -> str:
    try:
        from urllib.parse import parse_qs, urlparse

        query = parse_qs(urlparse(value).query)
        return (query.get("password") or query.get("pwd") or query.get("code") or [""])[0]
    except Exception:
        return ""


def normalize_offline_url(value: str) -> str:
    trimmed = trim_url(str(value or "").strip())
    return normalize_ed2k_url(trimmed) if trimmed.lower().startswith("ed2k://") else trimmed


def normalize_ed2k_url(value: str) -> str:
    from urllib.parse import unquote

    trimmed = trim_url(value)
    parts = trimmed.split("|")
    if len(parts) < 5 or parts[0].lower() != "ed2k://" or parts[1].lower() != "file":
        return trimmed
    size = parts[3]
    hash_value = parts[4]
    if not re.match(r"^\d+$", size) or not re.match(r"^[a-f0-9]{32}$", hash_value, re.I):
        return trimmed
    return f"ed2k://|file|{unquote(parts[2] or '')}|{size}|{hash_value.upper()}|/"


# 直链只接受明确字段，避免把响应里任意 URL（分享页/头像/跳转链接）误当直链；
# download_url 类字段优先于通用 url（url 常是分享页/预览页）
_DOWNLOAD_URL_KEYS = ("download_url", "downloadUrl", "downurl", "down_url", "file_url", "fileUrl", "url")


def find_http_url(value: Any, depth: int = 0, _allow_str: bool = True) -> str:
    # 全树收集候选按字段优先级选最优：顶层 url 不能压过嵌套 download_url
    best_rank = len(_DOWNLOAD_URL_KEYS) + 1
    best_url = ""
    stack: List[Any] = [(value, depth, _allow_str)]
    visited = 0
    while stack and visited < 500:
        current, current_depth, allow_str = stack.pop()
        visited += 1
        if current is None or current_depth > 6:
            continue
        if isinstance(current, str):
            text = current.strip()
            if allow_str and re.match(r"^https?://", text, re.I) and len(_DOWNLOAD_URL_KEYS) < best_rank:
                best_rank = len(_DOWNLOAD_URL_KEYS)
                best_url = text
            continue
        if isinstance(current, list):
            for item in reversed(current):
                stack.append((item, current_depth + 1, True))
            continue
        if isinstance(current, dict):
            for rank, key in enumerate(_DOWNLOAD_URL_KEYS):
                candidate = current.get(key)
                if isinstance(candidate, str) and re.match(r"^https?://", candidate.strip(), re.I):
                    if rank < best_rank:
                        best_rank = rank
                        best_url = candidate.strip()
                    break
            for nested in reversed(list(current.values())):
                if isinstance(nested, (dict, list)):
                    stack.append((nested, current_depth + 1, False))
    return best_url


def is_private_download_url(value: str) -> bool:
    try:
        from urllib.parse import urlparse

        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"}:
            return True
        if parsed.username or parsed.password:
            return True  # 直链不应带凭据，防 user@host 混淆
        host = (parsed.hostname or "").strip().lower().rstrip(".")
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
            # 数字/十六进制 IP 字面量（2130706433、0x7f000001）不是合法域名，
            # 115 CDN 不会这样下发，一律按私网拒绝
            if re.fullmatch(r"[0-9.]+", host) or re.fullmatch(r"0x[0-9a-f]+", host):
                return True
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


def local_list_items(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """解析 115 本地盘列表（webapi.115.com/files）响应里的条目列表。"""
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


def local_list_count(payload: Dict[str, Any], fallback: int) -> int:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    for value in (payload.get("count"), payload.get("file_count"), data.get("count"), data.get("file_count"), data.get("total")):
        number = int_number(value, -1)
        if number >= 0:
            return number
    return fallback


def local_item_is_dir(item: Dict[str, Any]) -> bool:
    """115 列表条目里 fc==0 表示目录；无 fc 时按是否有 sha/大小兜底判断。"""
    if item.get("fc") is not None:
        return int_number(item.get("fc"), 1) == 0
    for key in ("sha", "sha1", "file_sha1"):
        if item.get(key) is not None:
            return not str(item.get(key) or "").strip()
    return not any(item.get(key) for key in ("fid", "file_id", "s", "fs", "file_size", "size"))


def as_record(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def int_number(value: Any, fallback: int = 0) -> int:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return fallback
    # inf/nan/超大数：int(inf) 抛 OverflowError 曾直接崩调用方
    if not math.isfinite(number) or abs(number) > 9.3e18:
        return fallback
    return int(number)


def regex_group(match: Optional[re.Match[str]], index: int) -> str:
    return match.group(index) if match else ""


def response_snippet(value: str) -> str:
    return re.sub(r"\s+", " ", value)[:160]


def url_quote(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")


def new_task_id() -> str:
    return uuid.uuid4().hex
