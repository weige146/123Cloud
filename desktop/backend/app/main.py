from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote as url_quote, urlparse
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from starlette.staticfiles import StaticFiles as _StarletteStaticFiles

# 统一日志：控制台 + 落盘轮转 + 内存环形缓冲（GET /api/logs 读取）
# 必须在导入业务模块前初始化，保证第三方库降噪与应用日志格式一致
from .logsetup import recent_logs, setup_logging

ROOT_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = Path(os.environ.get("DATA_DIR") or ROOT_DIR / "data")
setup_logging(DATA_DIR)

from . import library_playback, library_transfer, library_fastlink_import, movie_library, movie_library_db
from .pan115 import CODE_RE as PAN123_CODE_RE, empty_115_recycle, extract_pan115_offline_links, helper_status, submit_115_offline_from_text
from .pan115_cookie import (
    PAN115_QR_DEVICES,
    confirm_pan115_qr_login,
    create_pan115_qr_session,
    get_pan115_qr_session,
    get_pan115_qr_status,
    pan115_qr_sessions,
    pan115_status_text,
)
from .pan123 import (
    Pan123Client,
    Pan123Error,
    Pan123OauthBroker,
    decode_oplist_callback_fragment,
    pan123_open_token_expires_at,
    parse_pan123_share_url,
)
from .pan115_transfer import extract_115_links
from .pan123_dir import browse_pan123_dir
from .session_store import SessionStore, positive_user_ids, utc_now_iso
from .zy_submission import (
    ZyApiError,
    ZyBatchBusy,
    ZyDraftBlocked,
    ZyDraftError,
    ZyLoginRequired,
    ZyRequestError,
    ZyService,
)
from .submission import (
    build_submission_display_preview,
    clear_submission_drafts,
    close_telegram_client,
    delete_submission_draft,
    delete_telegram_messages,
    extract_submission_links,
    FASTLINK_RE,
    find_pending_submission_draft,
    handle_pending_submission_input,
    handle_submission_callback,
    list_submission_drafts,
    normalize_web_share_url,
    normalize_submission_link,
    inspect_submission_link,
    parse_fastlink,
    route_submission_draft,
    send_telegram_text,
    start_telegram_client,
    strip_fastlink_seed_ext,
    submit_existing_draft,
    submit_submission_links,
    telegram_admin_allowed,
    telegram_message_id,
    telegram_message_text,
    telegram_user_allowed,
)
from .submission_routing import routing_schema
from .telegram_history import TelegramHistoryCleaner, reset_telegram_client_state
from .telegram_session import (
    TelegramLoginError,
    cancel_login,
    start_login,
    verify_code,
)
from .transfer_service import PAN115_ACCOUNT_COOLDOWN_MS, TransferService


# --- Admin SPA static files ------------------------------------------------

# Content types we pin ourselves instead of trusting mimetypes.
#
# On Windows, Python's mimetypes seeds itself from HKEY_CLASSES_ROOT, so a
# machine where some editor reassociated .js with a text/plain "Content Type"
# makes StaticFiles answer /admin/assets/*.js as text/plain. Chromium then
# refuses <script type="module"> and the window stays blank/black — it only
# reproduces on affected machines, never in development.
_SPA_FORCED_CONTENT_TYPES = {
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".cjs": "text/javascript",
    ".css": "text/css",
    ".json": "application/json",
    ".map": "application/json",
    ".svg": "image/svg+xml",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
}


class _StrictStaticFiles(_StarletteStaticFiles):
    """StaticFiles pinning the content types the SPA shell cannot load without.

    Starlette's FileResponse infers content-type from mimetypes, which has two
    ways to end up wrong for our assets:

      * On Windows, mimetypes seeds itself from HKEY_CLASSES_ROOT, so a machine
        where some editor reassociated .js with a text/plain "Content Type"
        serves the SPA entry chunk as text/plain.
      * FileResponse falls back to text/plain whenever guess_type() returns
        None, which happens inside a PyInstaller bundle because the mimetypes
        data files are not shipped.

    Either way Chromium rejects <script type="module"> and the window stays
    blank. It never reproduces in development, only on affected machines.

    Extensions outside _SPA_FORCED_CONTENT_TYPES keep Starlette's guess.
    """

    # Signature is forwarded loosely so a Starlette upgrade that reshuffles
    # file_response()'s parameters cannot silently break the SPA.
    def file_response(self, full_path, *args, **kwargs):
        response = super().file_response(full_path, *args, **kwargs)
        ext = os.path.splitext(str(full_path))[1].lower()
        forced = _SPA_FORCED_CONTENT_TYPES.get(ext)
        if forced:
            # Preserve any "; charset=..." suffix Starlette already computed.
            current = response.headers.get("content-type", "")
            suffix = current[current.index(";"):] if ";" in current else ""
            response.media_type = forced
            response.headers["content-type"] = forced + suffix
        return response


def _resolve_admin_web_dir() -> Path:
    """Locate the admin SPA build.

    Order: explicit env override → PyInstaller-bundled copy (desktop app) →
    repo checkout (dev / server mode).
    """
    env_dir = os.environ.get("CLOUD123_ADMIN_DIR")
    if env_dir:
        return Path(env_dir)
    if getattr(sys, "frozen", False):
        bundled = Path(getattr(sys, "_MEIPASS", "")) / "adminweb"
        if bundled.exists():
            return bundled
    return ROOT_DIR / "web" / "dist"


ADMIN_WEB_DIR = _resolve_admin_web_dir()

store = SessionStore(DATA_DIR)
movie_library_db.init(store.db_file)
pan123 = Pan123Client()
transfer_service = TransferService(store)
zy_service = ZyService(store)
logger = logging.getLogger(__name__)


def _apply_env_submission_config() -> None:
    """Seed submission credentials from the environment (Docker deployment).

    Lets a container be configured entirely from its ``.env`` file instead of
    the settings UI. Values already stored in the database are only replaced
    when the matching environment variable is set, so removing a variable
    from ``.env`` never wipes configuration saved through the UI.
    """
    updates: Dict[str, Any] = {}
    bot_token = (os.environ.get("CLOUD123_BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if bot_token:
        updates["botToken"] = bot_token
    tmdb_token = (os.environ.get("CLOUD123_TMDB_TOKEN") or os.environ.get("TMDB_TOKEN") or "").strip()
    if tmdb_token:
        updates["tmdbToken"] = tmdb_token
    admin_ids_raw = (
        os.environ.get("CLOUD123_TELEGRAM_ADMIN_IDS")
        or os.environ.get("TELEGRAM_ADMIN_IDS")
        or ""
    ).strip()
    if admin_ids_raw:
        admin_ids = positive_user_ids(re.split(r"[\s,;]+", admin_ids_raw))
        if admin_ids:
            updates["telegramAdminUserIds"] = admin_ids
            updates["channelOwnerUserIds"] = admin_ids
            updates["allowedUserIds"] = admin_ids
    if not updates:
        return
    current = store.read_submission_config()
    if all(current.get(key) == value for key, value in updates.items()):
        return
    store.write_submission_config(updates)
    logger.info("已从环境变量载入投稿配置：%s", ", ".join(sorted(updates)))


_apply_env_submission_config()
pan115_recycle_cleanup_task: Optional[asyncio.Task[None]] = None
telegram_callback_polling_task: Optional[asyncio.Task[None]] = None
library_enrich_task: Optional[asyncio.Task[None]] = None
# 影库分类充实（后台懒回填）：每批条数 / 相邻请求间隔 / 无活时空闲 / 单作品失败重试阈值
LIBRARY_ENRICH_BATCH = 40
LIBRARY_ENRICH_REQ_GAP = 0.25
LIBRARY_ENRICH_IDLE_SEC = 30
LIBRARY_ENRICH_ACTIVE_SEC = 2
LIBRARY_ENRICH_MAX_ATTEMPTS = 3
LIBRARY_ENRICH_CONCURRENCY = 5
LIBRARY_ENRICH_UNTAGGED_BATCH = 10

# 导入完成后踢一下整理循环，立刻开始处理新入库的作品（不用等空闲轮询）
library_enrich_kick = asyncio.Event()

# TV 目录特征：Season 01 / S01E02 之类，用于决定先查 tv 还是 movie（TMDB 的 movie/tv id 会撞号）
_TV_DIR_PATTERN = re.compile(r"season[ ._-]*\d|s\d{1,2}[-.e]\d{1,2}", re.I)


def _enrich_cache_key(lang: str, tmdb_id: int) -> str:
    # v3：v2 时期（只有标题门、没有结构加权）的中间构建会把「剧场版电影」当正确结果
    # 写进缓存，换 key 让那批缓存全部失效；逻辑再变时继续递增
    return f"libraryEnrich:v3:{lang or 'zh-CN'}:{int(tmdb_id)}"


def _prefer_tmdb_type(row: Dict[str, Any]) -> str:
    """先查哪个类型：剧集特征（视频数≥2 或目录带 Season/S01E02）先查 tv，否则先查 movie。
    命中且标题对得上（评分≥2）就不再查另一类型，省一半请求；对不上仍会双查择优。"""
    try:
        if int(row.get("video_count") or 0) >= 2:
            return "tv"
    except Exception:
        pass
    if _TV_DIR_PATTERN.search(str(row.get("dir") or "")):
        return "tv"
    return "movie"
PAN123_COPY_PASSWORD_PENDING_PREFIX = "telegram_pan123_copy_password:"
PAN123_COPY_PASSWORD_TTL_SECONDS = 600
TELEGRAM_BOT_COMMANDS = [
    {"command": "start", "description": "启动 115 本地盘搬运"},
    {"command": "123dir", "description": "123 网盘目录搬运到 115"},
    {"command": "123share", "description": "123 分享链接搬运到 115"},
    {"command": "zy4k", "description": "臻影投稿：/zy4k 分享链接"},
    {"command": "recycle", "description": "删除回收站"},
]


@contextlib.asynccontextmanager
async def app_lifespan(_app: FastAPI):
    await start_background_tasks()
    try:
        yield
    finally:
        await stop_background_tasks()


app = FastAPI(title="123 Cloud Gateway", version="1.0.0", lifespan=app_lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


async def start_background_tasks() -> None:
    global pan115_recycle_cleanup_task, telegram_callback_polling_task, library_enrich_task
    await start_telegram_client()
    transfer_service.set_queued_notifier(send_telegram_transfer_queued_messages)
    transfer_service.set_notifier(send_telegram_transfer_status_message)
    transfer_service.set_cookie_notifier(send_telegram_account_expired_message)
    transfer_service.set_cleanup_notifier(cleanup_telegram_transfer_messages)
    if pan115_recycle_cleanup_task and not pan115_recycle_cleanup_task.done():
        pass
    else:
        pan115_recycle_cleanup_task = asyncio.create_task(pan115_recycle_cleanup_loop())
    if telegram_callback_polling_task and not telegram_callback_polling_task.done():
        pass
    else:
        telegram_callback_polling_task = asyncio.create_task(telegram_callback_polling_loop())
    if library_enrich_task and not library_enrich_task.done():
        pass
    else:
        library_enrich_task = asyncio.create_task(library_enrich_loop())
    await transfer_service.init()
    # 影库：数据库优先，无后台扫描线程；分类信息靠 library_enrich_loop 懒回填


async def stop_background_tasks() -> None:
    for task in (pan115_recycle_cleanup_task, telegram_callback_polling_task, library_enrich_task):
        if not task or task.done():
            continue
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    await transfer_service.close()
    await pan123.close()
    await close_telegram_client()


async def telegram_callback_polling_loop() -> None:
    """最小化 Telegram 轮询：只服务草稿预览按钮。

    - 处理预览消息上的按钮回调（发布到频道 / 修改大小 / 修改备注 /
      更改识别 / 指定频道），以及按钮触发的"下一条消息"输入
    - 不接收任何投稿文本：投稿统一走油猴脚本 / 后台接口提交
    """
    active_token = ""
    offset: Optional[int] = None
    async with httpx.AsyncClient(timeout=35.0) as client:
        while True:
            try:
                config = store.read_submission_config()
                bot_token = str(config.get("botToken") or "").strip()
                if not bot_token:
                    active_token = ""
                    offset = None
                    await asyncio.sleep(5)
                    continue
                if bot_token != active_token:
                    active_token = bot_token
                    offset = None
                    with contextlib.suppress(Exception):
                        await client.post(
                            f"https://api.telegram.org/bot{bot_token}/deleteWebhook",
                            json={"drop_pending_updates": False},
                            timeout=20.0,
                        )
                        await client.post(
                            f"https://api.telegram.org/bot{bot_token}/setMyCommands",
                            json={"commands": TELEGRAM_BOT_COMMANDS},
                            timeout=20.0,
                        )
                response = await client.get(
                    f"https://api.telegram.org/bot{bot_token}/getUpdates",
                    params={
                        "timeout": 25,
                        "offset": offset,
                        "allowed_updates": '["message","callback_query"]',
                    },
                )
                data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
                if response.status_code >= 400 or not data.get("ok", True):
                    await asyncio.sleep(5)
                    continue
                for update in data.get("result") or []:
                    update_id = update.get("update_id")
                    if isinstance(update_id, int):
                        offset = update_id + 1
                    if isinstance(update, dict):
                        try:
                            await handle_telegram_button_update(update, bot_token, config)
                        except Exception as error:
                            logger.warning(
                                "Telegram 更新处理失败：update_id=%s %s %s",
                                update.get("update_id"), type(error).__name__, str(error)[:200],
                            )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning("Telegram 轮询异常：%s %s", type(error).__name__, str(error)[:200])
                await asyncio.sleep(5)


async def handle_transfer_telegram_update(update: Dict[str, Any], bot_token: str, config: Dict[str, Any]) -> bool:
    message = update.get("message") if isinstance(update.get("message"), dict) else None
    if not message:
        return False
    chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
    if str(chat.get("type") or "") != "private":
        return False
    chat_id = safe_int(chat.get("id"))
    user = message.get("from") if isinstance(message.get("from"), dict) else {}
    user_id = safe_int(user.get("id"))
    if not telegram_admin_allowed(config, user_id):
        return False
    text = telegram_message_text(message).strip()
    source_message_id = safe_int(message.get("message_id"))

    # 秒传 JSON / .123fastlink 文件：下载后提取秒传链接生成投稿草稿。
    document = message.get("document") if isinstance(message.get("document"), dict) else None
    if document:
        return await handle_admin_fastlink_document(
            bot_token,
            chat_id,
            user_id,
            source_message_id,
            document,
            user,
            text,
        )

    if not text:
        return False

    if await handle_pending_pan123_copy_password(bot_token, chat_id, user_id, source_message_id, text):
        return True

    if text.startswith("/"):
        command_text, _, payload = text.partition(" ")
        command = command_text.split("@", 1)[0].lower()
        if command == "/help":
            sent = await send_telegram_text(bot_token, chat_id, telegram_pan115_help_text())
            await delete_telegram_messages(bot_token, chat_id, [source_message_id, telegram_message_id(sent)])
            return True
        if command == "/recycle":
            helper = config.get("pan115Helper") if isinstance(config.get("pan115Helper"), dict) else {}
            try:
                result = await empty_115_recycle(helper)
                sent = await send_telegram_text(bot_token, chat_id, format_pan115_action_result("115 回收站清理", result))
                await delete_telegram_messages(bot_token, chat_id, [source_message_id, telegram_message_id(sent)])
            except Exception as error:
                await send_telegram_text(bot_token, chat_id, f"115 回收站清理失败：{error}")
            return True
        if command == "/zy4k":
            return await handle_zy4k_command(bot_token, chat_id, source_message_id, payload)
        if command == "/123dir":
            transfer_config = normalize_transfer_config(store.read_config())
            # 默认从 115→123 的落地目录往回搬
            dir_id = payload.strip() or str(transfer_config.get("targetDirId") or "0").strip() or "0"
            try:
                task = await transfer_service.enqueue_pan123to115(
                    dir_id,
                    "telegram",
                    chat_id=chat_id,
                    user_id=user_id,
                    message_id=source_message_id,
                )
                sent = await send_telegram_text(
                    bot_token, chat_id,
                    f"📥 123→115 搬运已加入队列：{task.get('title') or dir_id}\n115 目标目录 CID：{task.get('targetDirId') or '0'}",
                )
                await delete_telegram_messages(bot_token, chat_id, [source_message_id, telegram_message_id(sent)])
            except Exception as error:
                await send_telegram_text(bot_token, chat_id, f"123→115 搬运入队失败：{error}")
            return True
        if command == "/123share":
            parts = payload.strip().split(maxsplit=1)
            share_url = parts[0] if parts else ""
            share_pwd = parts[1].strip() if len(parts) > 1 else ""
            if not share_url:
                await send_telegram_text(bot_token, chat_id, "用法：/123share 分享链接 [提取码]（提取码在链接里时可省略）")
                return True
            code_match = PAN123_CODE_RE.search(share_pwd) or PAN123_CODE_RE.search(share_url)
            if code_match:
                share_pwd = code_match.group(1)
            try:
                task = await transfer_service.enqueue_pan123_share_to_115(
                    share_url,
                    share_pwd,
                    "telegram",
                    chat_id=chat_id,
                    user_id=user_id,
                    message_id=source_message_id,
                )
                sent = await send_telegram_text(
                    bot_token, chat_id,
                    f"📥 123 分享→115 搬运已加入队列：{task.get('title') or share_url}\n115 目标目录 CID：{task.get('targetDirId') or '0'}",
                )
                await delete_telegram_messages(bot_token, chat_id, [source_message_id, telegram_message_id(sent)])
            except Exception as error:
                await send_telegram_text(bot_token, chat_id, f"123 分享→115 搬运入队失败：{error}")
            return True
        if command != "/start":
            return False

        transfer_config = normalize_transfer_config(store.read_config())
        path_115 = payload.strip() or str(transfer_config.get("localPath115") or "").strip()
        if not path_115:
            await send_telegram_text(bot_token, chat_id, "请先在后台“115 搬运”配置默认本地盘路径 / CID，也可以使用 /start 路径或CID。")
            return True
        try:
            await transfer_service.enqueue_local_path(
                path_115,
                "telegram",
                chat_id=chat_id,
                user_id=user_id,
                message_id=source_message_id,
            )
        except Exception as error:
            await send_telegram_text(bot_token, chat_id, f"115 本地盘搬运入队失败：{error}")
        return True

    zy4k_match = re.match(r"(?i)^zy4k(?:\s+|$)(.*)$", text, re.S)
    if zy4k_match:
        return await handle_zy4k_command(bot_token, chat_id, source_message_id, zy4k_match.group(1))

    submission_links = extract_submission_links(text)[:3]
    web_share_links = [link for link in submission_links if str(link.get("provider") or "") == "123pan"]
    if web_share_links:
        return await handle_admin_pan123_share_links(
            bot_token,
            chat_id,
            user_id,
            source_message_id,
            text,
            user,
            submission_links,
        )

    # 秒传链接（123FLCPV2…）没有网页分享地址可判断归属，直接走投稿草稿。
    fastlink_links = [link for link in submission_links if str(link.get("provider") or "") == "123fastlink"]
    if fastlink_links:
        return await handle_admin_fastlink_submission(bot_token, chat_id, user_id, source_message_id, text, user)

    share_links = extract_115_links(text)
    offline_links = extract_pan115_offline_links(text)
    if not share_links and not offline_links:
        return False

    if share_links:
        try:
            await transfer_service.enqueue_from_text(
                text,
                "telegram",
                chat_id=chat_id,
                user_id=user_id,
                message_id=source_message_id,
            )
        except Exception as error:
            await send_telegram_text(bot_token, chat_id, f"115 分享搬运入队失败：{error}")

    if offline_links:
        helper = config.get("pan115Helper") if isinstance(config.get("pan115Helper"), dict) else {}
        try:
            result = await submit_115_offline_from_text(helper, text)
            sent = await send_telegram_text(bot_token, chat_id, format_pan115_action_result("115 离线提交", result))
            result_msg_id = telegram_message_id(sent)
            if result_msg_id and source_message_id:
                await delete_telegram_messages(bot_token, chat_id, [source_message_id, result_msg_id])
        except Exception as error:
            await send_telegram_text(bot_token, chat_id, f"115 离线提交失败：{error}")
    return True


FASTLINK_DOCUMENT_SUFFIX_RE = re.compile(r"\.(?:json|123fastlink|123share|txt)$", re.I)
FASTLINK_DOCUMENT_MAX_BYTES = 20 * 1024 * 1024


def build_fastlink_links_from_json(content: str) -> Tuple[List[str], List[str]]:
    """项目标准 JSON（files[].etag/size/path）转 123FLCPV2 文本链接。

    与油猴脚本 buildFastlinkText 同构：`123FLCPV2$<commonPath>%<etag#size#path>$…`。
    返回 (链接列表, 文件名列表)；内容不是秒传 JSON 时返回空。
    """
    try:
        data = json.loads(str(content or ""))
    except (ValueError, TypeError):
        return [], []
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, list) or not files:
        return [], []
    common_path = str(data.get("commonPath") or "")
    entries: List[str] = []
    names: List[str] = []
    for item in files:
        if not isinstance(item, dict):
            continue
        etag = str(item.get("etag") or "").strip()
        size = safe_int(item.get("size"))
        path = str(item.get("path") or item.get("fileName") or "").strip()
        if not etag or not path or size < 0:
            continue
        entries.append(f"{etag}#{size}#{path}")
        names.append(path.rsplit("/", 1)[-1] or path)
    if not entries:
        return [], []
    return [f"123FLCPV2${common_path}%{'$'.join(entries)}"], names


async def handle_admin_fastlink_submission(
    bot_token: str,
    chat_id: int,
    user_id: int,
    source_message_id: int,
    text: str,
    submitter: Dict[str, Any],
    links: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """秒传文本/秒传 JSON 统一走投稿草稿。

    与分享链接一样把 sourceMessageId 记进草稿：发布成功后
    cleanup_submission_draft_messages 会删掉发来的消息和预览。
    """
    if not links:
        links = [
            link
            for link in extract_submission_links(text)
            if str(link.get("provider") or "") == "123fastlink"
        ]
    if not links:
        await send_telegram_text(bot_token, chat_id, "秒传投稿处理失败：没有可以处理的秒传链接")
        return True
    try:
        await submit_submission_links(
            store,
            links,
            "Telegram 投稿",
            chat_id,
            source_text=text,
            owner_chat_id=chat_id,
            owner_user_id=user_id,
            source_message_id=source_message_id,
            max_links=10,
            submitter=submitter,
        )
    except Exception as error:
        await send_telegram_text(bot_token, chat_id, f"秒传投稿处理失败：{error}")
    return True


async def handle_admin_fastlink_document(
    bot_token: str,
    chat_id: int,
    user_id: int,
    source_message_id: int,
    document: Dict[str, Any],
    submitter: Dict[str, Any],
    caption: str = "",
) -> bool:
    file_name = str(document.get("file_name") or "")
    if not FASTLINK_DOCUMENT_SUFFIX_RE.search(file_name):
        return False
    try:
        content = await download_telegram_document_text(bot_token, document)
    except Exception as error:
        await send_telegram_text(bot_token, chat_id, f"读取秒传文件失败：{error}")
        return True
    links, file_names = build_fastlink_links_from_json(content)
    if not links:
        links = [match.group(0) for match in FASTLINK_RE.finditer(content)]
    if not links and caption:
        links = [match.group(0) for match in FASTLINK_RE.finditer(caption)]
    if not links:
        await send_telegram_text(bot_token, chat_id, f"秒传文件 {file_name or '(未命名)'} 里没有识别到秒传链接或秒传 JSON 文件记录。")
        return True
    if not file_names:
        for link in links:
            parsed = parse_fastlink(link)
            name = str(parsed.get("fileName") or "").strip()
            if name and name.lower() not in {existing.lower() for existing in file_names}:
                file_names.append(name)
    title = strip_fastlink_seed_ext(file_name) or "秒传投稿"
    context_lines = [f"🎬：{title}", f"🔗：{links[0]}"]
    context_lines.extend(f"📄：{name}" for name in file_names[:100])
    if len(links) > 1:
        context_lines.append(f"还有 {len(links) - 1} 个秒传链接")
    text = "\n".join(context_lines)
    if caption.strip():
        text = f"{caption.strip()}\n{text}"
    # 频道帖不再附带秒传 JSON 文件：秒传内容由草稿/频道帖的「秒传链接」复制按钮承载
    #（脚本直投推来的二级短链必不超 256 字符按钮上限），草稿不再挂 documents。
    link_dicts = [
        {
            "url": link,
            "cleanUrl": link,
            "provider": "123fastlink",
            "title": title if index == 0 else "",
            "sourceText": text,
        }
        for index, link in enumerate(links)
    ]
    return await handle_admin_fastlink_submission(
        bot_token, chat_id, user_id, source_message_id, text, submitter, links=link_dicts
    )


async def download_telegram_document_text(bot_token: str, document: Dict[str, Any]) -> str:
    file_id = str(document.get("file_id") or "")
    file_size = safe_int(document.get("file_size"))
    if file_size > FASTLINK_DOCUMENT_MAX_BYTES:
        raise ValueError("文件超过 20MB，请先拆分秒传 JSON")
    async with httpx.AsyncClient(timeout=60.0) as client:
        info_response = await client.get(
            f"https://api.telegram.org/bot{bot_token}/getFile",
            params={"file_id": file_id},
        )
        info = info_response.json() if info_response.headers.get("content-type", "").startswith("application/json") else {}
        if info_response.status_code >= 400 or not info.get("ok", True):
            raise ValueError(str(info.get("description") or f"getFile 失败（HTTP {info_response.status_code}）"))
        file_path = str((info.get("result") or {}).get("file_path") or "")
        if not file_path:
            raise ValueError("getFile 未返回文件路径")
        content_response = await client.get(f"https://api.telegram.org/file/bot{bot_token}/{file_path}")
        if content_response.status_code >= 400:
            raise ValueError(f"下载秒传文件失败（HTTP {content_response.status_code}）")
        return content_response.content.decode("utf-8", errors="replace")


async def handle_admin_pan123_share_links(
    bot_token: str,
    chat_id: int,
    user_id: int,
    source_message_id: int,
    source_text: str,
    submitter: Dict[str, Any],
    links: List[Dict[str, Any]],
) -> bool:
    current_uid = await current_pan123_uid()
    if not current_uid:
        await send_telegram_text(
            bot_token, chat_id,
            "123 云盘尚未授权登录（或账号资料获取失败），无法判断分享者 UID 或执行转存。请先到设置页完成 123 账号授权。",
        )
        return True

    submission_links: List[Dict[str, Any]] = []
    missing_passwords: List[Dict[str, Any]] = []
    copy_count = 0
    errors: List[str] = []
    web_link_count = sum(1 for link in links if str(link.get("provider") or "") == "123pan")
    for link in links:
        if str(link.get("provider") or "") != "123pan":
            submission_links.append(link)
            continue
        share_url = str(link.get("cleanUrl") or link.get("url") or "")
        try:
            parsed_share = parse_pan123_share_url(share_url)
            canonical_share_url = f"{parsed_share['origin']}/s/{parsed_share['shareKey']}"
            info = await pan123.get_share_info(canonical_share_url)
            if info.get("expired"):
                raise ValueError("分享已过期")
            share_owner_user_id = safe_int(info.get("userId"))
            if not share_owner_user_id:
                raise ValueError("分享详情未返回 UserID")
            if share_owner_user_id == current_uid:
                submission_links.append(link)
                continue
            password = explicit_pan123_share_password(link, allow_source_fallback=web_link_count == 1)
            if info.get("hasPassword") and not password:
                missing_passwords.append({"link": link, "info": info, "shareUrl": canonical_share_url})
                continue
            await transfer_service.enqueue_pan123_share_copy(
                canonical_share_url,
                password,
                info,
                "telegram",
                chat_id=chat_id,
                user_id=user_id,
                message_id=source_message_id,
            )
            copy_count += 1
        except Exception as error:
            errors.append(f"{share_url}：{error}")

    if len(missing_passwords) == 1:
        pending = missing_passwords[0]
        store.write_value(
            pan123_copy_password_key(user_id),
            {
                "chatId": chat_id,
                "userId": user_id,
                "sourceMessageId": source_message_id,
                "link": pending["link"],
                "info": pending["info"],
                "shareUrl": pending["shareUrl"],
                "expiresAt": time.time() + PAN123_COPY_PASSWORD_TTL_SECONDS,
            },
        )
        await send_telegram_text(bot_token, chat_id, "该第三方 123 分享需要提取码，请在 10 分钟内直接回复 4–8 位提取码。")
    elif len(missing_passwords) > 1:
        await send_telegram_text(bot_token, chat_id, "检测到多个缺少提取码的第三方 123 分享。为避免密码错配，请分别发送每条链接和对应提取码。")

    if submission_links:
        try:
            await submit_submission_links(
                store,
                submission_links,
                "Telegram 投稿",
                chat_id,
                source_text=source_text,
                owner_chat_id=chat_id,
                owner_user_id=user_id,
                source_message_id=source_message_id,
                max_links=3,
                submitter=submitter,
            )
        except Exception as error:
            errors.append(f"投稿处理失败：{error}")
    if errors:
        await send_telegram_text(bot_token, chat_id, "123 分享处理异常：\n" + "\n".join(errors[:3]))
    return bool(submission_links or copy_count or missing_passwords or errors)

def format_zy_bot_report(report: Dict[str, Any]) -> str:
    """把 /zy4k 批量结果整理成一条 Telegram 文本回复。"""
    results = report.get("results") if isinstance(report.get("results"), list) else []
    total = len(results)
    blocks: List[str] = []
    for index, item in enumerate(results, 1):
        if not isinstance(item, dict):
            continue
        prefix = f"{index}. " if total > 1 else ""
        name = str(item.get("name") or "分享链接")
        status = str(item.get("status") or "")
        message = str(item.get("message") or "")
        film = str(item.get("filmTitle") or "")
        warning = str(item.get("warning") or "")
        film_suffix = f"（{film}）" if film else ""
        if status == "done":
            lines = [f"{prefix}✅ {name}：投稿成功{film_suffix}"]
        elif status == "updated":
            lines = [f"{prefix}✅ {name}：已更新原投稿{film_suffix}"]
        elif status == "manual":
            lines = [f"{prefix}🖐 {name}：{message}"]
            candidates = item.get("candidates") if isinstance(item.get("candidates"), list) else []
            if candidates:
                lines.append("候选：" + " / ".join(str(entry) for entry in candidates))
        elif status == "blocked":
            lines = [f"{prefix}⛔ {name}：{message}"]
        elif status == "needLogin":
            lines = [f"{prefix}🔐 {name}：{message}"]
            if "页面" not in message:
                lines.append("请到后台「臻影投稿」页面配置并验证登录 Cookie 后再试。")
        elif status == "skipped":
            lines = [f"{prefix}⏭ {name}：已跳过（{message}）"]
        else:
            lines = [f"{prefix}❌ {name}：{message or '投稿失败'}"]
        if status in ("done", "updated"):
            link = str(item.get("link") or "")
            if link:
                lines.append(link)
            if message and message not in ("投稿成功", "已更新原投稿"):
                lines.append(message)
        if warning:
            lines.append(f"提示：{warning}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) if blocks else "臻影投稿没有处理结果"


async def handle_zy4k_command(
    bot_token: str,
    chat_id: int,
    source_message_id: int,
    payload: str,
) -> bool:
    """机器人 /zy4k 命令：粘贴分享链接直接走臻影投稿（唯一候选自动提交，已投稿自动更新）。"""
    text = str(payload or "").strip()
    if not text:
        await send_telegram_text(
            bot_token, chat_id,
            "用法：/zy4k 123分享链接 [提取码]\n可一次粘贴多条分享链接；多候选、缺 TMDB 标记或登录失效时请到后台「臻影投稿」页面处理。",
        )
        return True
    try:
        report = await zy_service.submit_from_bot(text)
    except ZyRequestError as error:
        await send_telegram_text(bot_token, chat_id, f"臻影投稿失败：{error.message}")
        return True
    except ZyLoginRequired as error:
        await send_telegram_text(
            bot_token, chat_id,
            f"臻影投稿需要先登录：{error.message}\n请到后台「臻影投稿」页面配置并验证登录 Cookie 后再试。",
        )
        return True
    except Exception as error:
        await send_telegram_text(bot_token, chat_id, f"臻影投稿失败：{error or '请求失败'}")
        return True
    await send_telegram_text(bot_token, chat_id, format_zy_bot_report(report))
    if source_message_id:
        await delete_telegram_messages(bot_token, chat_id, [source_message_id])
    return True


async def handle_pending_pan123_copy_password(
    bot_token: str,
    chat_id: int,
    user_id: int,
    source_message_id: int,
    text: str,
) -> bool:
    if not re.fullmatch(r"[A-Za-z0-9]{4,8}", str(text or "").strip()):
        return False
    key = pan123_copy_password_key(user_id)
    pending = store.read_value(key)
    if not isinstance(pending, dict):
        return False
    store.delete_value(key)
    if safe_int(pending.get("chatId")) != chat_id or float(pending.get("expiresAt") or 0) < time.time():
        await send_telegram_text(bot_token, chat_id, "待转存分享的提取码输入已过期，请重新发送分享链接和提取码。")
        return True
    link = pending.get("link") if isinstance(pending.get("link"), dict) else {}
    info = pending.get("info") if isinstance(pending.get("info"), dict) else {}
    try:
        await transfer_service.enqueue_pan123_share_copy(
            str(pending.get("shareUrl") or link.get("cleanUrl") or link.get("url") or ""),
            str(text).strip(),
            info,
            "telegram",
            chat_id=chat_id,
            user_id=user_id,
            message_id=source_message_id,
        )
    except Exception as error:
        await send_telegram_text(bot_token, chat_id, f"123 分享转存入队失败：{error}")
    return True

def pan123_copy_password_key(user_id: int) -> str:
    return f"{PAN123_COPY_PASSWORD_PENDING_PREFIX}{int(user_id or 0)}"

def telegram_pan115_help_text() -> str:
    return "\n".join([
        "115 搬运机器人使用说明：",
        "/start 启动 115 本地盘搬运（后台配置的默认 115 本地盘目录）",
        "/start 路径或CID 搬运指定的 115 本地盘目录",
        "/123dir 目录ID 把 123 网盘目录搬运到 115（根目录填 0）",
        "/123share 分享链接 [提取码] 把 123 分享链接搬运到 115",
        "/zy4k 分享链接 [提取码] 直接投稿到臻影（需先在后台「臻影投稿」配置登录）",
        "/recycle 删除回收站（清空 115 回收站）",
        "",
        "直接发送 115 分享链接和提取码：搬运到 123 云盘",
        "直接发送 magnet / ed2k：提交到 115 助手离线下载",
    ])

def format_pan115_action_result(title: str, result: Dict[str, Any]) -> str:
    total = int(result.get("total") or 0)
    success = int(result.get("success") or 0)
    failed = int(result.get("failed") or 0)
    message = f"{title}完成：成功 {success} / 总计 {total}"
    return f"{message}，失败 {failed}" if failed else message


async def handle_telegram_button_update(update: Dict[str, Any], bot_token: str, config: Dict[str, Any]) -> None:
    callback = update.get("callback_query") if isinstance(update.get("callback_query"), dict) else None
    if callback:
        await handle_submission_callback(store, bot_token, config, callback)
        return
    message = update.get("message") if isinstance(update.get("message"), dict) else None
    if not message:
        return
    chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
    if str(chat.get("type") or "") != "private":
        return
    user = message.get("from") if isinstance(message.get("from"), dict) else {}
    user_id = safe_int(user.get("id"))
    chat_id = safe_int(chat.get("id"))
    if not user_id:
        return

    # 1) 点了"修改"按钮后的下一条消息：作为草稿编辑输入接收
    draft = find_pending_submission_draft(store, chat_id, user_id)
    if draft:
        text = telegram_message_text(message).strip()
        if text:
            await handle_pending_submission_input(store, bot_token, config, draft, text, safe_int(message.get("message_id")))
        return

    # 2) 授权管理员发文本：115 链接→搬运、磁力→115 离线、123 链接→分流（与旧版一致）
    if telegram_admin_allowed(config, user_id):
        await handle_transfer_telegram_update(update, bot_token, config)


async def _transfer_admin_chat_ids() -> List[int]:
    """搬运通知的接收人：telegramAdminUserIds（兼容旧的 allowedUserIds）。"""
    config = store.read_submission_config()
    admin_ids = config.get("telegramAdminUserIds")
    admin_list = [safe_int(value) for value in admin_ids] if isinstance(admin_ids, list) else []
    legacy = config.get("allowedUserIds")
    if legacy and isinstance(legacy, list):
        admin_list.extend(safe_int(value) for value in legacy)
    return list(dict.fromkeys([chat_id for chat_id in admin_list if chat_id]))


def _transfer_bot_token() -> str:
    return str(store.read_submission_config().get("botToken") or "").strip()


async def send_telegram_transfer_queued_messages(tasks: List[Dict[str, Any]]) -> Optional[List[Dict[str, Any]]]:
    """入队通知广播给所有管理员；返回第一个管理员聊天的消息引用供成功后清理。"""
    bot_token = _transfer_bot_token()
    chat_ids = await _transfer_admin_chat_ids()
    if not bot_token or not chat_ids:
        return None
    track_chat_id = chat_ids[0]
    refs: List[Dict[str, Any]] = []
    for task in tasks:
        kind = str(task.get("kind") or "")
        is_pan123_copy = kind == "pan123_share_copy"
        is_pan123to115 = kind == "pan123to115"
        is_local = str(task.get("shareCode") or "").lower().startswith("local:")
        title = str(
            task.get("title")
            or (task.get("sourceText") if is_local else task.get("shareUrl"))
            or "115 任务"
        )
        label = (
            "123 分享转存" if is_pan123_copy
            else ("123→115 搬运" if is_pan123to115 else ("115 本地盘搬运" if is_local else "115 分享搬运"))
        )
        detail = f"\n目标目录 ID：{task.get('targetDirId') or '0'}" if is_pan123_copy else ""
        if is_pan123to115:
            if str(task.get("shareUrl") or "").startswith("123://"):
                detail = f"\n123 源目录 ID：{task.get('sourceDirId') or task.get('sourceText') or '0'}\n115 目标目录 CID：{task.get('targetDirId') or '0'}"
            else:
                detail = f"\n分享链接：{task.get('shareUrl') or ''}\n115 目标目录 CID：{task.get('targetDirId') or '0'}"
        text = f"📥 {label}已加入队列：{title}{detail}\n任务 ID：{str(task.get('id') or '')[:8]}"
        for chat_id in chat_ids:
            try:
                sent = await send_telegram_text(bot_token, chat_id, text)
                message_id = telegram_message_id(sent)
                if chat_id == track_chat_id and message_id:
                    refs.append({"taskId": task.get("id"), "chatId": chat_id, "messageId": message_id})
            except Exception as error:
                logger.warning(
                    "搬运入队通知发送失败：chat_id=%s %s %s",
                    chat_id, type(error).__name__, str(error)[:200],
                )
    return refs or None


async def send_telegram_transfer_status_message(task: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    kind = str(task.get("kind") or "")
    if kind not in {"pan123_share_copy", "pan115_share", "pan123to115"}:
        return None
    status = str(task.get("status") or "")
    if status not in {"success", "failed", "partial"}:
        return None
    bot_token = _transfer_bot_token()
    chat_ids = await _transfer_admin_chat_ids()
    if not bot_token or not chat_ids:
        return None
    is_pan123_copy = kind == "pan123_share_copy"
    is_pan123to115 = kind == "pan123to115"
    is_local = str(task.get("shareCode") or "").lower().startswith("local:")
    if is_pan123_copy:
        title = str(task.get("title") or task.get("shareUrl") or "123 分享")
        label = "123 分享转存"
    elif is_pan123to115:
        title = str(task.get("title") or task.get("shareUrl") or "123 目录")
        label = "123→115 搬运"
    else:
        title = str(task.get("title") or task.get("shareUrl") or ("115 本地盘" if is_local else "115 分享"))
        label = "115 本地盘搬运" if is_local else "115 分享搬运"
    files = task.get("files") or []
    success = len([f for f in files if str(f.get("status")) in {"success", "skipped"}])
    failed_files = [f for f in files if str(f.get("status")) == "failed"]
    failed_count = len(failed_files)
    if status == "success":
        icon = "✅"
        summary = f"成功 {success}，跳过/失败 0"
    elif status == "partial":
        icon = "⚠️"
        summary = f"成功 {success}，失败 {failed_count}"
    else:
        icon = "❌"
        summary = f"失败 {max(1, failed_count)} 个文件"
    text = f"{icon} {label}{'部分失败' if status == 'partial' else '完成' if status == 'success' else '失败'}：{title}\n{summary}"
    if failed_files:
        reason = str(failed_files[0].get("error") or task.get("error") or "未知错误")[:200]
        text += f"\n失败原因：{reason}"
    if is_pan123_copy and safe_int(task.get("remoteTaskId")):
        text += f"\n远端任务 ID：{safe_int(task.get('remoteTaskId'))}"
    first_ref: Optional[Dict[str, Any]] = None
    for chat_id in chat_ids:
        with contextlib.suppress(Exception):
            sent = await send_telegram_text(bot_token, chat_id, text)
            message_id = telegram_message_id(sent)
            if first_ref is None and message_id:
                first_ref = {"chatId": chat_id, "messageId": message_id}
    return first_ref


async def cleanup_telegram_transfer_messages(payload: Dict[str, Any]) -> None:
    """搬运结束后删除 Telegram 里的排队/进度消息和用户的链接消息。"""
    task = payload.get("task") if isinstance(payload.get("task"), dict) else {}
    bot_token = _transfer_bot_token()
    chat_id = safe_int(payload.get("chatId"))
    message_ids = payload.get("messageIds") if isinstance(payload.get("messageIds"), list) else []
    if bot_token and chat_id and message_ids:
        await delete_telegram_messages(bot_token, chat_id, message_ids)


async def send_telegram_account_expired_message(payload: Dict[str, Any]) -> None:
    """115 Cookie 失效告警：发给 telegramAdminUserIds 管理员。"""
    if not isinstance(payload, dict):
        return
    bot_token = _transfer_bot_token()
    if not bot_token:
        return
    chat_ids = await _transfer_admin_chat_ids()
    if not chat_ids:
        return
    account = str(payload.get("account") or "未命名账号")
    reason = str(payload.get("reason") or "未知原因")[:200]
    minutes = safe_int(payload.get("cooldownMinutes")) or 30
    text = (
        f"⚠️ 115 Cookie 已失效：{account}\n"
        f"原因：{reason}\n"
        f"已暂时停用 {minutes} 分钟并改用其他账号，请尽快更新 Cookie。"
    )
    for chat_id in chat_ids:
        with contextlib.suppress(Exception):
            await send_telegram_text(bot_token, chat_id, text)


async def route_submission_text(
    text: str,
    source_label: str,
    submitter: Optional[Dict[str, Any]] = None,
    max_links: int = 10,
) -> Dict[str, Any]:
    """统一分流入口（油猴脚本、后台提交共用）：拿到分享文本后自动分类处理。

    - 第三方 123 分享 → 创建 123 转存任务（搬运到自己网盘）
    - 自己的 123 分享 / 秒传链接 → 生成投稿草稿（后台"投稿草稿"里发布）
    - 115 分享链接（带提取码）→ 创建 115 搬运任务
    - magnet / ed2k → 提交到 115 助手离线下载

    返回的 accepted 是受理条数；失败原因在 failures 列表里，详情看后台日志。
    """
    failures: List[str] = []
    transfers = 0
    offline_count = 0
    drafts = 0

    links = extract_submission_links(text)[:max_links]
    web_link_count = sum(1 for link in links if str(link.get("provider") or "") == "123pan")

    submission_links: List[Dict[str, Any]] = []
    if links:
        current_uid = await current_pan123_uid()
        pan_links = [link for link in links if str(link.get("provider") or "") == "123pan"]
        for link in links:
            if str(link.get("provider") or "") != "123pan":
                submission_links.append(link)

        # 归属判断要逐条打 123 官方分享接口（网络往返），并发查询代替串行，
        # 否则一批 10 条要排队等 10 次往返——这就是"点分享后客户端处理很慢"的主因。
        async def classify_pan123_share(link: Dict[str, Any]) -> tuple:
            """返回 ("draft", link) / ("transfer", link, canonical, password, info) / ("fail", link, 原因)。"""
            share_url = str(link.get("cleanUrl") or link.get("url") or "")
            try:
                if not current_uid:
                    raise RuntimeError("123 云盘尚未授权登录，无法判断分享归属；请先到设置页完成授权")
                parsed_share = parse_pan123_share_url(share_url)
                canonical_share_url = f"{parsed_share['origin']}/s/{parsed_share['shareKey']}"
                info = await asyncio.wait_for(pan123.get_share_info(canonical_share_url), timeout=30.0)
                if info.get("expired"):
                    raise ValueError("分享已过期")
                share_owner_user_id = safe_int(info.get("userId"))
                if not share_owner_user_id:
                    raise ValueError("分享详情未返回 UserID")
                if share_owner_user_id == current_uid:
                    return ("draft", link)
                password = explicit_pan123_share_password(link, allow_source_fallback=web_link_count == 1)
                if info.get("hasPassword") and not password:
                    raise ValueError("分享需要提取码，链接里没有找到")
                return ("transfer", link, canonical_share_url, password, info)
            except Exception as error:
                return ("fail", link, f"{share_url}：{error}")

        classified = await asyncio.gather(*(classify_pan123_share(link) for link in pan_links))
        # 入队保持串行：搬运任务服务有去重/暂停窗口等状态，逐条入队最稳（本身是本地操作，很快）
        for item in classified:
            if item[0] == "draft":
                submission_links.append(item[1])
            elif item[0] == "transfer":
                _, _link, canonical_share_url, password, info = item
                try:
                    await transfer_service.enqueue_pan123_share_copy(canonical_share_url, password, info, source_label)
                    transfers += 1
                except Exception as error:
                    share_url = str(_link.get("cleanUrl") or _link.get("url") or "")
                    failures.append(f"{share_url}：{error}")
            else:
                failures.append(item[2])

    share_links = extract_115_links(text)
    offline_links = extract_pan115_offline_links(text)
    if share_links:
        try:
            tasks = await transfer_service.enqueue_from_text(text, source_label)
            transfers += len(tasks)
        except Exception as error:
            failures.append(f"115 分享搬运：{error}")
    if offline_links:
        submission = store.read_submission_config()
        helper = submission.get("pan115Helper") if isinstance(submission.get("pan115Helper"), dict) else {}
        try:
            offline_result = await submit_115_offline_from_text(helper, text)
            offline_count = int(offline_result.get("success") or 0)
            if offline_count <= 0:
                raise RuntimeError("115 助手离线提交了 0 条")
        except Exception as error:
            failures.append(f"115 离线提交：{error}")

    if submission_links:
        try:
            draft_result = await submit_submission_links(
                store,
                submission_links,
                source_label,
                source_text=text,
                max_links=max_links,
                submitter=submitter,
            )
            drafts = int(draft_result.get("draftCount") or 0)
            draft_error = str(draft_result.get("error") or "").strip()
            if drafts and draft_error:
                logger.warning(f"投稿处理有提示：{draft_error}")
        except Exception as error:
            failures.append(f"投稿处理：{error}")

    accepted = transfers + drafts + offline_count
    if accepted:
        logger.info(
            f"收到投稿：受理 {accepted} 条（转存 {transfers}、投稿草稿 {drafts}、115 离线 {offline_count}）"
            + (f"；失败 {len(failures)} 条" if failures else "")
        )
    else:
        failures.insert(0, "没有可以处理的链接")
    return {
        "accepted": accepted,
        "transfers": transfers,
        "drafts": drafts,
        "offline": offline_count,
        "failures": failures,
    }


def explicit_pan123_share_password(link: Dict[str, Any], allow_source_fallback: bool) -> str:
    share_url = str(link.get("cleanUrl") or link.get("url") or "")
    try:
        query = parse_qs(urlparse(share_url).query)
        password = str((query.get("pwd") or [""])[0]).strip()
        if password:
            return password
    except (TypeError, ValueError):
        pass
    if allow_source_fallback:
        return str(link.get("password") or "").strip()
    return ""


async def pan115_recycle_cleanup_loop() -> None:
    last_run_key = ""
    while True:
        try:
            submission = store.read_submission_config()
            helper = submission.get("pan115Helper") if isinstance(submission.get("pan115Helper"), dict) else {}
            if not helper.get("enabled") or not helper.get("dailyRecycleCleanupEnabled"):
                await asyncio.sleep(30)
                continue

            hour, minute = parse_hhmm(str(helper.get("dailyRecycleCleanupTime") or "03:30"))
            zone = safe_zoneinfo(str(helper.get("dailyRecycleCleanupTimeZone") or "Asia/Shanghai"))
            now = datetime.now(zone)
            run_key = now.strftime("%Y-%m-%d %H:%M")
            if now.hour == hour and now.minute == minute and run_key != last_run_key:
                last_run_key = run_key
                with contextlib.suppress(Exception):
                    await empty_115_recycle(helper)
            await asyncio.sleep(20)
        except asyncio.CancelledError:
            raise
        except Exception:
            await asyncio.sleep(60)


def parse_hhmm(value: str) -> tuple[int, int]:
    match = re.match(r"^\s*(\d{1,2}):(\d{1,2})\s*$", value or "")
    if not match:
        return 3, 30
    hour = max(0, min(23, int(match.group(1))))
    minute = max(0, min(59, int(match.group(2))))
    return hour, minute


def safe_zoneinfo(value: str) -> ZoneInfo:
    try:
        return ZoneInfo(value or "Asia/Shanghai")
    except Exception:
        return ZoneInfo("Asia/Shanghai")


class Pan123OauthStartResponse(BaseModel):
    ok: bool
    authorizeUrl: str
    redirectUri: str
    nonce: str


class Pan123OauthFinishRequest(BaseModel):
    nonce: str = ""
    callbackUrl: str = ""


class Pan123OauthImportRequest(BaseModel):
    refreshToken: str = Field(..., min_length=1)


class SessionResponse(BaseModel):
    backend: bool = True
    authenticated: bool
    user: str = ""
    updatedAt: str = ""
    profile: Optional[Dict[str, Any]] = None
    loginExpired: bool = False


class SubmissionLinkItem(BaseModel):
    name: str = ""
    url: str = ""
    password: str = ""
    # 秒传直投附带的真实文件名/大小上下文（💾 总体积 + 📄 文件名若干），
    # 识别剧集类型、画质、大小全靠它；分享直投不传此字段
    sourceText: str = ""
    # 油猴导出时已去除文件名发布组：客户端对这条跳过发布组识别（乱猜尾段没有意义）
    skipReleaseGroup: bool = False
    # 脚本按完整文件清单算好的结构化识别（seasonEpisode/mediaType），客户端优先于自身启发式
    meta: Optional[Dict[str, Any]] = None


class SubmissionSubmitRequest(BaseModel):
    text: str = ""
    title: str = ""
    shareUrl: str = ""
    # 结构化直通：123 助手分享时直接传链接数组，跳过归属判断（100% 自己的分享场景）
    links: Optional[List[SubmissionLinkItem]] = None
    targetUserId: Optional[int] = None


class SubmissionDisplayPreviewRequest(BaseModel):
    config: Dict[str, Any] = Field(default_factory=dict)
    sample: Dict[str, Any] = Field(default_factory=dict)


class BotTestRequest(BaseModel):
    token: str = ""


class TelegramApiTestRequest(BaseModel):
    apiId: str = ""
    apiHash: str = ""
    session: str = ""


class TelegramSessionStartRequest(BaseModel):
    apiId: str = ""
    apiHash: str = ""
    phone: str = ""


class TelegramSessionVerifyRequest(BaseModel):
    loginId: str = ""
    code: str = ""
    password: str = ""


class TelegramSessionCancelRequest(BaseModel):
    loginId: str = ""


class OwnUserChannelConfigRequest(BaseModel):
    """Configuration submitted from the Telegram Web App for the current user only."""

    channels: List[Dict[str, Any]] = Field(default_factory=list)
    routing: Dict[str, Any] = Field(default_factory=dict)
    channelOwnerUserIds: Optional[List[int]] = None


class ChannelRoutingSimulateRequest(BaseModel):
    """路由规则模拟器：贴一段分享/秒传文本，按当前账号配置试跑路由（不落草稿）。"""

    text: str = ""
    maxLinks: int = 2


class DraftSubmitRequest(BaseModel):
    targetUserId: Optional[int] = None


class TextActionRequest(BaseModel):
    text: str = ""
    targetUserId: Optional[int] = None


class TransferConfigRequest(BaseModel):
    enabled: bool = False
    pan115Cookie: str = ""
    pan115Cookies: List[str] = Field(default_factory=list)
    targetDirId: str = "0"
    localPath115: str = ""
    pan115TargetCid: str = "0"
    pan123OauthApi: str = ""
    excludeSuffix: str = ""
    excludeCid: str = ""
    delete115AfterSuccess: bool = False
    concurrency: int = 5
    pauseEnabled: bool = True
    pauseTimeZone: str = "Asia/Shanghai"
    pauseStartHour: int = 18
    pauseEndHour: int = 1
    downloadMinIntervalMs: int = 2500
    downloadMaxAttempts: int = 5
    downloadRetryBaseMs: int = 8000
    offlinePollMs: int = 15000
    offlineMaxPolls: int = 240
    progressNotifyIntervalMs: int = 60000


class TransferLocalTaskRequest(BaseModel):
    path115: str = ""
    targetUserId: Optional[int] = None


class Transfer123to115TaskRequest(BaseModel):
    sourceDirId: str = "0"
    targetUserId: Optional[int] = None


class Pan115QrSessionRequest(BaseModel):
    device: str = "alipaymini"


def ms_to_iso(ms: int) -> str:
    if ms <= 0:
        return ""
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat().replace("+00:00", "Z")


@app.get("/api/health")
async def health() -> Dict[str, Any]:
    return {"ok": True, "name": "123 Cloud Gateway", "version": "1.0.0"}


@app.get("/api/logs")
async def read_backend_logs(limit: int = Query(1000, ge=1, le=10000)) -> Dict[str, Any]:
    """最近的后端日志（内存环形缓冲），管理后台"运行日志"页面轮询读取。"""
    return {"ok": True, "logs": recent_logs(limit)}


@app.get("/api/admin/status")
async def admin_status() -> Dict[str, Any]:
    session = store.read_session()
    raw_config = store.read_config()
    submission = store.read_submission_config()
    helper_config = submission.get("pan115Helper") if isinstance(submission.get("pan115Helper"), dict) else {}
    transfer_config = raw_config.get("transfer") if isinstance(raw_config.get("transfer"), dict) else {}
    return {
        "ok": True,
        "capabilities": {
            "submissionConfigured": bool(str(submission.get("botToken") or "").strip()),
            "pan115HelperConfigured": bool(helper_config.get("enabled")),
            "transferConfigured": bool(transfer_config.get("enabled")),
        },
        "pan123": await session_payload(refresh_profile=True),
    }


@app.get("/api/123/session", response_model=SessionResponse)
async def read_pan123_session() -> SessionResponse:
    payload = await session_payload(refresh_profile=True)
    return SessionResponse(**payload)


PAN123_OAUTH_PENDING_KEY = "pan123_oauth_pending"
PAN123_OAUTH_PENDING_TTL_SECONDS = 1800


def _pan123_oauth_broker() -> Pan123OauthBroker:
    config = store.read_config()
    transfer_config = config.get("transfer") if isinstance(config.get("transfer"), dict) else {}
    base_url = str(transfer_config.get("pan123OauthApi") or "").strip()
    return Pan123OauthBroker(base_url=base_url) if base_url else Pan123OauthBroker()


@app.post("/api/123/oauth/start", response_model=Pan123OauthStartResponse)
async def start_pan123_oauth() -> Pan123OauthStartResponse:
    """生成 123 官方授权页地址；桌面端弹窗打开，授权后回调地址回传 /oauth/finish。"""
    try:
        info = await _pan123_oauth_broker().authorize_url()
    except Pan123Error as error:
        raise HTTPException(status_code=502, detail=str(error))
    nonce = uuid.uuid4().hex
    store.write_value(PAN123_OAUTH_PENDING_KEY, {
        "nonce": nonce,
        "expiresAt": time.time() + PAN123_OAUTH_PENDING_TTL_SECONDS,
    })
    return Pan123OauthStartResponse(
        ok=True,
        authorizeUrl=str(info.get("authorizeUrl") or ""),
        redirectUri=str(info.get("redirectUri") or ""),
        nonce=nonce,
    )


async def _finish_pan123_authorization(refresh_token: str, access_token: str, expires_in: Optional[int]) -> Dict[str, Any]:
    """持久化 token 并抓取账号资料（昵称/UID），返回会话负载。"""
    store.merge_session({
        "refreshToken": refresh_token,
        "accessToken": access_token,
        "expiresAt": pan123_open_token_expires_at(access_token, {"expiresIn": expires_in} if expires_in else None),
        "loginExpired": False,
    })
    nickname = ""
    profile: Dict[str, Any] = {}
    try:
        client = await transfer_service.create_status_pan123_client()
        profile = await client.get_open_user_info()
        nickname = str(profile.get("nickname") or "")
    except Exception as error:
        logger.warning(f"123 授权成功但获取账号资料失败：{error}")
    store.merge_session({
        "user": nickname or "123 账号",
        "profile": profile or None,
    })
    store.delete_value(PAN123_OAUTH_PENDING_KEY)
    return await session_payload(refresh_profile=True)


@app.post("/api/123/oauth/finish", response_model=SessionResponse)
async def finish_pan123_oauth(request: Pan123OauthFinishRequest) -> SessionResponse:
    """接收授权弹窗/浏览器回传的回调地址，换取并保存 token。"""
    pending = store.read_value(PAN123_OAUTH_PENDING_KEY)
    if not isinstance(pending, dict) or float(pending.get("expiresAt") or 0) < time.time():
        raise HTTPException(status_code=400, detail="授权会话已过期，请重新点击「授权登录」")
    if str(request.nonce or "") != str(pending.get("nonce") or ""):
        raise HTTPException(status_code=400, detail="授权校验失败（nonce 不匹配），请重新发起授权")

    callback_url = str(request.callbackUrl or "").strip()
    parsed = urlparse(callback_url)
    query = parse_qs(parsed.query)
    code = str((query.get("code") or [""])[0]).strip()
    try:
        if code:
            tokens = await _pan123_oauth_broker().exchange_code(code)
            payload = await _finish_pan123_authorization(
                str(tokens.get("refreshToken") or ""),
                str(tokens.get("accessToken") or ""),
                tokens.get("expiresIn"),
            )
        else:
            # 回调已经过中转站 302，直接解析 /#<base64> 里的 token 数据
            data = decode_oplist_callback_fragment(callback_url)
            refresh_token = str(data.get("refresh_token") or "")
            access_token = str(data.get("access_token") or "")
            if not refresh_token:
                raise Pan123Error("回调内容里没有找到 token；请粘贴包含 code= 的完整回调地址")
            payload = await _finish_pan123_authorization(refresh_token, access_token, None)
    except Pan123Error as error:
        raise HTTPException(status_code=502, detail=str(error))
    return SessionResponse(**payload)


@app.post("/api/123/oauth/import", response_model=SessionResponse)
async def import_pan123_refresh_token(request: Pan123OauthImportRequest) -> SessionResponse:
    """手动导入刷新令牌（浏览器模式下从 token 工具页复制）。"""
    try:
        result = await _pan123_oauth_broker().refresh(request.refreshToken.strip())
        payload = await _finish_pan123_authorization(
            str(result.get("refreshToken") or request.refreshToken.strip()),
            str(result.get("accessToken") or ""),
            result.get("expiresIn"),
        )
    except Pan123Error as error:
        raise HTTPException(status_code=400, detail=str(error))
    return SessionResponse(**payload)


@app.post("/api/123/logout")
async def logout_pan123() -> Dict[str, bool]:
    store.clear_session()
    store.delete_value(PAN123_OAUTH_PENDING_KEY)
    return {"ok": True}


@app.get("/api/submission/config")
async def read_submission_config() -> Dict[str, Any]:
    return {"ok": True, "config": store.read_submission_config()}


@app.put("/api/submission/config")
async def write_submission_config(config: Dict[str, Any]) -> Dict[str, Any]:
    return {"ok": True, "config": store.write_submission_config(config)}


@app.post("/api/submission/display/preview")
async def preview_submission_display(request: SubmissionDisplayPreviewRequest) -> Dict[str, Any]:
    return {"ok": True, "preview": build_submission_display_preview(request.config, request.sample)}


def _channel_owner_candidates() -> List[int]:
    """频道主候选 = Bot 管理员 ∪ 已授权频道主（与投稿归属判断共用同一份配置）。"""
    config = store.read_submission_config()
    candidates = positive_user_ids(config.get("telegramAdminUserIds"))
    for user_id in positive_user_ids(config.get("channelOwnerUserIds")):
        if user_id not in candidates:
            candidates.append(user_id)
    return candidates


def _require_channel_owner_user_id(user_id: int) -> int:
    if user_id <= 0:
        raise HTTPException(status_code=404, detail="账号不存在")
    if user_id not in _channel_owner_candidates() and not store.has_user_channel_config(user_id):
        raise HTTPException(status_code=403, detail="该账号不是 Bot 管理员或已授权的频道主")
    return user_id


@app.get("/api/submission/channel-owners")
async def list_channel_owners() -> Dict[str, Any]:
    config = store.read_submission_config()
    candidates = _channel_owner_candidates()
    existing = {int(item.get("ownerUserId") or 0) for item in store.list_users_with_channel_configs()}
    for user_id in sorted(existing):
        if user_id > 0 and user_id not in candidates:
            candidates.append(user_id)
    owners = positive_user_ids(config.get("channelOwnerUserIds"))
    admins = positive_user_ids(config.get("telegramAdminUserIds"))
    default_owner = owners[0] if owners else (admins[0] if admins else (candidates[0] if candidates else 0))
    return {"ok": True, "owners": candidates, "defaultOwnerUserId": default_owner}


@app.get("/api/submission/channel-owners/{user_id}")
async def read_channel_owner_config(user_id: int) -> Dict[str, Any]:
    _require_channel_owner_user_id(user_id)
    return {"ok": True, "config": store.read_user_channel_config(user_id)}


@app.put("/api/submission/channel-owners/{user_id}")
async def write_channel_owner_config(user_id: int, payload: OwnUserChannelConfigRequest) -> Dict[str, Any]:
    _require_channel_owner_user_id(user_id)
    try:
        saved = store.write_user_channel_config(user_id, {"channels": payload.channels, "routing": payload.routing})
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return {"ok": True, "config": saved}


@app.delete("/api/submission/channel-owners/{user_id}")
async def delete_channel_owner_config(user_id: int) -> Dict[str, Any]:
    _require_channel_owner_user_id(user_id)
    deleted = store.delete_user_channel_config(user_id)
    return {"ok": True, "deleted": deleted}


@app.get("/api/submission/routing/schema")
async def get_routing_schema() -> Dict[str, Any]:
    """路由规则字段/取值词表（单一事实源，前端按此渲染条件编辑区）。"""
    return {"ok": True, "schema": routing_schema()}


@app.post("/api/submission/channel-owners/{user_id}/simulate")
async def simulate_channel_routing(user_id: int, payload: ChannelRoutingSimulateRequest) -> Dict[str, Any]:
    """路由规则模拟器：按该账号当前配置试跑一遍路由，返回事实与命中规则（不落草稿、不推送）。"""
    _require_channel_owner_user_id(user_id)
    limit = max(1, min(int(payload.maxLinks or 1), 3))
    links = extract_submission_links(payload.text)[:limit]
    if not links:
        raise HTTPException(status_code=400, detail="文本里没有识别到 123 分享链接或秒传链接")
    results: List[Dict[str, Any]] = []
    for link in links:
        item: Dict[str, Any] = {"url": str(link.get("cleanUrl") or link.get("url") or "")[:120], "provider": str(link.get("provider") or "")}
        try:
            normalized = normalize_submission_link(link, payload.text)
            inspection = await inspect_submission_link(normalized)
            draft = {
                "ownerUserId": user_id,
                "routeOwnerUserId": user_id,
                "share": {
                    "provider": str(normalized.get("provider") or "123pan"),
                    "cleanUrl": str(normalized.get("cleanUrl") or ""),
                    "title": str(normalized.get("title") or ""),
                },
                "inspection": inspection,
                "metadata": {},
                "media": {},
            }
            channel, decision = route_submission_draft(store, user_id, draft)
            item["title"] = str(inspection.get("title") or "")
            item["channel"] = {"id": str(channel.get("id") or ""), "title": str(channel.get("title") or "")} if channel else None
            item["decision"] = {key: value for key, value in decision.items() if key != "facts"}
            item["facts"] = decision.get("facts") or {}
        except Exception as error:
            item["error"] = str(error)
        results.append(item)
    return {"ok": True, "results": results}


@app.get("/api/submission/status")
async def read_submission_status() -> Dict[str, Any]:
    config = store.read_submission_config()
    bot_token = str(config.get("botToken") or "").strip()
    allowed_user_ids = [int(value) for value in config.get("telegramAdminUserIds") or [] if str(value).strip().isdigit() and int(value) > 0]
    user_channel_configs = store.list_users_with_channel_configs()
    return {
        "ok": True,
        "botConfigured": bool(bot_token),
        "telegramApiConfigured": bool(str((config.get("telegramApi") or {}).get("apiId") or "").strip() and str((config.get("telegramApi") or {}).get("apiHash") or "").strip() and str((config.get("telegramApi") or {}).get("session") or "").strip()),
        "tmdbConfigured": bool(str(config.get("tmdbToken") or "").strip()),
        "allowedUserCount": len(allowed_user_ids),
        "channelCount": 0,
        "userChannelCount": len(user_channel_configs),
        "draftCount": len(list_submission_drafts(store, 200)),
        "shareName": str((config.get("templates") or {}).get("shareName") or "123"),
        "updatedAt": str(config.get("updatedAt") or ""),
    }


@app.post("/api/submission/test/bot")
async def test_submission_bot(request: BotTestRequest) -> Dict[str, Any]:
    token = str(request.token or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="请输入 Bot Token")
    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.get(f"https://api.telegram.org/bot{token}/getMe")
    data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    if response.status_code >= 400 or not data.get("ok", True):
        raise HTTPException(status_code=502, detail=str(data.get("description") or f"Telegram {response.status_code}"))
    result = data.get("result") if isinstance(data.get("result"), dict) else {}
    return {"ok": True, "message": f"Bot 已连接：{result.get('username') or result.get('first_name') or 'unknown'}", "result": result}


@app.post("/api/submission/test/tg-api")
async def test_submission_telegram_api(request: TelegramApiTestRequest) -> Dict[str, Any]:
    """用当前配置的用户 Session 连一次 Telegram，验证旧帖清理能不能用。"""
    try:
        message = await TelegramHistoryCleaner().test({
            "apiId": str(request.apiId or "").strip(),
            "apiHash": str(request.apiHash or "").strip(),
            "session": str(request.session or "").strip(),
        })
    except Exception as error:
        raise HTTPException(status_code=502, detail=str(error))
    return {"ok": True, "message": message}


@app.post("/api/submission/telegram/session/start")
async def start_telegram_session(request: TelegramSessionStartRequest) -> Dict[str, Any]:
    """第一步：给手机号发登录验证码。"""
    try:
        return await start_login(request.apiId, request.apiHash, request.phone)
    except TelegramLoginError as error:
        raise HTTPException(status_code=400, detail=str(error))
    except Exception as error:
        raise HTTPException(status_code=502, detail=str(error))


@app.post("/api/submission/telegram/session/verify")
async def verify_telegram_session(request: TelegramSessionVerifyRequest) -> Dict[str, Any]:
    """第二步：验证码（+ 两步验证密码）换 Session，成功后写回投稿配置。"""
    try:
        result = await verify_code(request.loginId, request.code, request.password)
    except TelegramLoginError as error:
        raise HTTPException(status_code=400, detail=str(error))
    except Exception as error:
        raise HTTPException(status_code=502, detail=str(error))

    session = str(result.get("session") or "").strip()
    if session:
        config = store.read_submission_config()
        telegram_api = config.get("telegramApi") if isinstance(config.get("telegramApi"), dict) else {}
        telegram_api = {
            **telegram_api,
            "apiId": str(result.get("apiId") or telegram_api.get("apiId") or "").strip(),
            "apiHash": str(result.get("apiHash") or telegram_api.get("apiHash") or "").strip(),
            "session": session,
        }
        config["telegramApi"] = telegram_api
        store.write_submission_config(config)
        # 旧帖清理用的 client 单例记着旧 session，换 session 后必须让它重建
        reset_telegram_client_state()
        result["saved"] = True
    return result


@app.post("/api/submission/telegram/session/cancel")
async def cancel_telegram_session(request: TelegramSessionCancelRequest) -> Dict[str, Any]:
    """放弃进行中的登录（断开连接、丢弃验证码会话）。"""
    return await cancel_login(request.loginId)


@app.post("/api/submission/submit")
async def submit_submission(request: SubmissionSubmitRequest) -> Dict[str, Any]:
    # 结构化直通：油猴分享进来的是自己的 123 分享链接数组，跳过归属判断
    # （省掉每条一次 get_share_info 官方接口往返），直接扫成投稿草稿并推送。
    if request.links:
        link_dicts: List[Dict[str, Any]] = []
        for item in request.links[:10]:
            url = str(item.url or "").strip()
            if not url:
                continue
            # 秒传直投：123 助手「生成二级链接」推来的是 123FLCPV2$ 秒传链接（短链种子），
            # 原样入草稿；不能走 normalize_web_share_url（那是给 http 分享链接保留 ?pwd= 的）。
            if FASTLINK_RE.match(url):
                link_dicts.append({
                    "provider": "123fastlink",
                    "title": str(item.name or "").strip(),
                    "url": url,
                    "cleanUrl": url,
                    "password": "",
                    "sourceText": str(item.sourceText or "").strip(),
                    "skipReleaseGroup": bool(item.skipReleaseGroup),
                    "meta": item.meta if isinstance(item.meta, dict) else None,
                })
                continue
            password = str(item.password or "").strip()
            if not password:
                try:
                    query = parse_qs(urlparse(url).query)
                    password = str((query.get("pwd") or [""])[0]).strip()
                except (TypeError, ValueError):
                    password = ""
            link_dicts.append({
                "provider": "123pan",
                "title": str(item.name or "").strip(),
                "url": url,
                # cleanUrl 必须保留 ?pwd= 查询串：草稿正文与"网盘"按钮都渲染 cleanUrl，
                # 剥掉查询串 pushed 草稿就没了提取码（老文本路径的 cleanUrl 一直带着 pwd）
                "cleanUrl": normalize_web_share_url(url),
                "password": password,
            })
        if not link_dicts:
            raise HTTPException(status_code=400, detail="links 里没有有效链接")
        source_label = "油猴秒传直投" if all(d["provider"] == "123fastlink" for d in link_dicts) else "油猴分享直投"
        source_text = "\n".join(
            "🎬：" + d["title"] + "\n🔗：" + d["url"] for d in link_dicts
        )
        try:
            draft_result = await submit_submission_links(
                store,
                link_dicts,
                source_label,
                source_text=source_text,
                max_links=10,
                target_user_id=request.targetUserId,
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error))
        except Exception as error:
            raise HTTPException(status_code=502, detail=str(error))
        drafts = int(draft_result.get("draftCount") or 0)
        if not drafts:
            raise HTTPException(status_code=400, detail=str(draft_result.get("error") or "投稿草稿生成失败"))
        payload: Dict[str, Any] = {"ok": True, "draftCount": drafts, **draft_result}
        first_error = str(draft_result.get("error") or "").strip()
        if first_error:
            payload["error"] = first_error
        logger.info("油猴分享直投：草稿 %d 条", drafts)
        return payload

    text = str(request.text or "").strip()
    if not text:
        text = "\n".join(
            part
            for part in [
                f"🎬：{request.title.strip()}" if request.title.strip() else "",
                f"🔗：{request.shareUrl.strip()}" if request.shareUrl.strip() else "",
            ]
            if part
        ).strip()
    try:
        routed = await route_submission_text(text, "油猴投稿", max_links=10)
    except Exception as error:
        raise HTTPException(status_code=502, detail=str(error))
    accepted = int(routed.get("accepted") or 0)
    failures = routed.get("failures") or []
    if not accepted:
        raise HTTPException(status_code=400, detail="；".join(str(item) for item in failures) or "没有可以处理的链接")
    payload: Dict[str, Any] = {"ok": True, "draftCount": accepted, "sentCount": accepted, **routed}
    if failures:
        payload["error"] = f"成功受理 {accepted} 条，失败 {len(failures)} 条：" + "；".join(str(item) for item in failures[:3])
    return payload


@app.get("/api/submission/drafts")
async def read_submission_drafts(limit: int = Query(100, ge=1, le=200)) -> Dict[str, Any]:
    drafts = list_submission_drafts(store, limit)
    return {"ok": True, "drafts": drafts, "count": len(drafts)}


@app.delete("/api/submission/drafts")
async def remove_submission_drafts() -> Dict[str, Any]:
    clear_submission_drafts(store)
    return {"ok": True}


@app.delete("/api/submission/drafts/{draft_id}")
async def remove_submission_draft(draft_id: str) -> Dict[str, Any]:
    delete_submission_draft(store, draft_id)
    return {"ok": True}


@app.post("/api/submission/drafts/{draft_id}/submit")
async def submit_submission_draft(draft_id: str, request: DraftSubmitRequest) -> Dict[str, Any]:
    try:
        result = await submit_existing_draft(store, draft_id, request.targetUserId)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    except Exception as error:
        raise HTTPException(status_code=502, detail=str(error))
    return {"ok": True, **result}


@app.get("/api/pan115-cookie/devices")
async def read_pan115_cookie_devices() -> Dict[str, Any]:
    return {"ok": True, "devices": [{"id": key, "label": value} for key, value in PAN115_QR_DEVICES.items()]}


@app.post("/api/pan115-cookie/sessions")
async def create_pan115_cookie_session(request: Pan115QrSessionRequest) -> Dict[str, Any]:
    try:
        session = await create_pan115_qr_session(request.device)
    except Exception as error:
        raise HTTPException(status_code=502, detail=str(error))
    return {"ok": True, **session}


@app.get("/api/pan115-cookie/sessions/{session_id}/status")
async def read_pan115_cookie_session_status(session_id: str) -> Dict[str, Any]:
    session = get_pan115_qr_session(session_id)
    if not session:
        raise HTTPException(status_code=410, detail="二维码会话已过期，请重新生成")
    try:
        status = await get_pan115_qr_status(session)
    except Exception as error:
        raise HTTPException(status_code=502, detail=str(error))
    if status in (-1, -2):
        pan115_qr_sessions.pop(session_id, None)
    return {
        "ok": True,
        "status": status,
        "statusText": pan115_status_text(status),
        "expiresAt": ms_to_iso(int(session.get("expiresAt") or 0)),
        "expiresInMs": max(0, int(session.get("expiresAt") or 0) - int(time.time() * 1000)),
    }


@app.post("/api/pan115-cookie/sessions/{session_id}/confirm")
async def confirm_pan115_cookie_session(session_id: str) -> Dict[str, Any]:
    session = get_pan115_qr_session(session_id)
    if not session:
        raise HTTPException(status_code=410, detail="二维码会话已过期，请重新生成")
    try:
        confirmed = await confirm_pan115_qr_login(session)
    except Exception as error:
        raise HTTPException(status_code=502, detail=str(error))
    pan115_qr_sessions.pop(session_id, None)
    return {"ok": True, **confirmed}


@app.get("/api/pan115-helper/status")
async def read_pan115_helper_status() -> Dict[str, Any]:
    submission = store.read_submission_config()
    helper = submission.get("pan115Helper") if isinstance(submission.get("pan115Helper"), dict) else {}
    if not helper.get("enabled"):
        return {"ok": True, "enabled": False, "message": "115 助手未启用"}
    try:
        status = await helper_status(helper)
        return {"enabled": True, **status}
    except Exception as error:
        return {"ok": True, "enabled": True, "message": str(error)}


@app.post("/api/pan115-helper/offline")
async def submit_pan115_helper_offline(request: TextActionRequest) -> Dict[str, Any]:
    submission = store.read_submission_config()
    helper = submission.get("pan115Helper") if isinstance(submission.get("pan115Helper"), dict) else {}
    try:
        result = await submit_115_offline_from_text(helper, request.text)
    except Exception as error:
        raise HTTPException(status_code=400, detail=str(error))
    return {**result, "actionOk": bool(result.get("ok")), "ok": True}


@app.post("/api/pan115-helper/recycle/empty")
async def empty_pan115_helper_recycle() -> Dict[str, Any]:
    submission = store.read_submission_config()
    helper = submission.get("pan115Helper") if isinstance(submission.get("pan115Helper"), dict) else {}
    try:
        result = await empty_115_recycle(helper)
    except Exception as error:
        raise HTTPException(status_code=400, detail=str(error))
    return {**result, "actionOk": bool(result.get("ok")), "ok": True}


async def _authorized_pan123_client() -> Any:
    """返回已授权的 123 OpenAPI 客户端（复用 123→115 搬运通道的授权登录态）。

    网盘列目录依赖这个登录态；未授权时 create_status_pan123_client 会抛
    RuntimeError，由调用方转成 HTTPException 呈现给前端。
    """
    return await transfer_service.create_status_pan123_client()


@app.get("/api/pan115-helper/pan123/browse")
async def browse_pan115_helper_pan123(parent_id: int = 0) -> Dict[str, Any]:
    try:
        client = await _authorized_pan123_client()
        return await browse_pan123_dir(client, parent_id)
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(status_code=400, detail=str(error))


@app.get("/api/transfer/config")
async def read_transfer_config() -> Dict[str, Any]:
    return normalize_transfer_config(store.read_config())


@app.put("/api/transfer/config")
async def write_transfer_config(config: TransferConfigRequest) -> Dict[str, Any]:
    payload = normalize_transfer_config(config.dict())
    saved = store.write_config({"transfer": payload})
    transfer_service._remember_config(saved.get("transfer") if isinstance(saved.get("transfer"), dict) else {})
    transfer_service.kick()
    return {"ok": True, "config": normalize_transfer_config(saved)}


@app.get("/api/transfer/tasks")
async def read_transfer_tasks(limit: int = Query(100, ge=1, le=500)) -> List[Dict[str, Any]]:
    return store.list_transfer_tasks(limit)


@app.post("/api/transfer/tasks")
async def create_transfer_tasks(request: TextActionRequest) -> Dict[str, Any]:
    try:
        tasks = await transfer_service.enqueue_from_text(request.text, "admin")
    except Exception as error:
        raise HTTPException(status_code=400, detail=str(error))
    return {"ok": True, "tasks": tasks}


@app.post("/api/transfer/local-tasks")
async def create_local_transfer_task(request: TransferLocalTaskRequest) -> Dict[str, Any]:
    try:
        config = normalize_transfer_config(store.read_config())
        path_115 = str(request.path115 or config.get("localPath115") or "").strip()
        task = await transfer_service.enqueue_local_path(path_115, "admin-local")
    except Exception as error:
        raise HTTPException(status_code=400, detail=str(error))
    return {"ok": True, "task": task}


@app.post("/api/transfer/123to115-tasks")
async def create_pan123to115_transfer_task(request: Transfer123to115TaskRequest) -> Dict[str, Any]:
    try:
        config = normalize_transfer_config(store.read_config())
        # 默认从 115→123 的落地目录往回搬；新建任务可自由指定源目录 ID
        source_dir_id = str(request.sourceDirId or config.get("targetDirId") or "0").strip() or "0"
        task = await transfer_service.enqueue_pan123to115(source_dir_id, "admin-123to115")
    except Exception as error:
        raise HTTPException(status_code=400, detail=str(error))
    return {"ok": True, "task": task}


# --- 影库（movie library）----------------------------------------------------
def _mask_token(token: str) -> Optional[str]:
    token = str(token or "").strip()
    return f"{token[:8]}…" if len(token) > 12 else None


# 影库数据接口在配置了访问令牌后必须带令牌（?token= 或 Bearer），
# 供油猴脚本/远程浏览器随时随地搜索转存；管理类接口与本客户端其他本地接口一致不设门槛。


class LibraryConfigRequest(BaseModel):
    # 全部 Optional：None=未传（保留现值），传了才覆盖——部分字段的保存（如选播放器后自动保存）
    # 不会误清其他设置；传空串=清空该项（播放器回自动检测、目录回默认）
    transferIntervalMs: Optional[int] = None
    transferConcurrency: Optional[int] = None
    exportDir: Optional[str] = None
    videoExtensions: Optional[str] = None
    playerPath: Optional[str] = None
    autoTrash: Optional[bool] = None
    playCachePath: Optional[str] = None
    seedTempPath: Optional[str] = None
    importMode: Optional[str] = None
    enrichUntagged: Optional[bool] = None
    token: str = ""
    clearToken: bool = False


class LibraryTransferRequest(BaseModel):
    dirs: List[str] = Field(default_factory=list)
    includeFiles: List[str] = Field(default_factory=list)
    targetPath: str = ""
    targetDirId: str = "0"
    token: str = ""


def normalize_movie_library_config(raw: Dict[str, Any]) -> Dict[str, Any]:
    cfg = raw.get("movieLibrary") if isinstance(raw.get("movieLibrary"), dict) else raw
    return {
        "token": str(cfg.get("token") or "").strip(),
        "transferIntervalMs": clamp_int(cfg.get("transferIntervalMs"), 0, 10000, 200),
        "transferConcurrency": clamp_int(cfg.get("transferConcurrency"), 1, 10, 5),
        "exportDir": str(cfg.get("exportDir") or "").strip(),
        # 视频扩展名白名单补遗：逗号/空格分隔，导入时与内置默认合并
        "videoExtensions": str(cfg.get("videoExtensions") or "").strip(),
        # 播放：本地播放器路径（空=自动检测 IINA/mpv/VLC）、看完自动移入回收站、播放缓存目录
        # （默认网盘「秒传」目录；早期本地构建存过「影库播放」的自动迁移成默认值）
        "playerPath": str(cfg.get("playerPath") or "").strip(),
        "autoTrash": bool(cfg.get("autoTrash", True)),
        "playCachePath": (
            library_playback.DEFAULT_PLAY_CACHE_PATH
            if str(cfg.get("playCachePath") or "").strip() == library_playback.LEGACY_PLAY_CACHE_PATH
            else str(cfg.get("playCachePath") or "").strip() or library_playback.DEFAULT_PLAY_CACHE_PATH
        ),
        # 二级链接展开时种子文件的临时落脚目录（用完移入回收站），默认网盘「秒传」目录
        "seedTempPath": str(cfg.get("seedTempPath") or "").strip() or library_fastlink_import.DEFAULT_SEED_TEMP_PATH,
        # 重复作品导入策略：merge=只增不减（新文件并入已有作品，保留整理成果）；skip=旧行为（整作品跳过）
        "importMode": "skip" if str(cfg.get("importMode") or "").strip().lower() == "skip" else "merge",
        # 无 {tmdb-N} 标记的作品是否用标题+年份搜 TMDB 自动匹配（有匹配错风险，默认关）
        "enrichUntagged": bool(cfg.get("enrichUntagged", False)),
    }


def _library_config() -> Dict[str, Any]:
    return normalize_movie_library_config(store.read_config())


def _is_loopback(request: Request) -> bool:
    host = str(request.client.host if request.client else "")
    return host in ("127.0.0.1", "::1", "testclient")


def _guard_library_token(request: Request, provided: str = "") -> None:
    """影库数据接口令牌校验：未配置令牌一律放行。"""
    expected = _library_config()["token"]
    if not expected:
        return
    supplied = str(provided or "").strip()
    if not supplied:
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            supplied = auth[7:].strip()
    if supplied and hmac.compare_digest(supplied, expected):
        return
    raise HTTPException(status_code=401, detail="影库访问令牌不正确：请在客户端设置里核对令牌")


# 影库播放编排服务（点播/播放列表/进度回传/看完移回收站），providers 复用上面两个函数；
# web_session_provider 带出油猴「推送登录会话」存档，OpenAPI 直链失败时用网页版接口兜底
playback_service = library_playback.PlaybackService(
    client_provider=_authorized_pan123_client,
    config_provider=_library_config,
    web_session_provider=lambda: store.read_value(PAN_WEB_SESSION_KEY),
)


# ===== 网页端登录会话中转（123 助手「会话复用」）=====
# 已登录浏览器把网页会话（authorToken + LoginUuid）推给客户端存档，同机/局域网内
# 其他浏览器从客户端拉取登录，免去剪贴板来回倒。凭据敏感：鉴权与影库接口同门
# （配置了影库访问令牌就必须携带），后端默认只监听 127.0.0.1。
PAN_WEB_SESSION_KEY = "pan_web_session"


class PanWebSessionRequest(BaseModel):
    authorToken: str = ""
    loginUuid: str = ""
    account: str = ""
    origin: str = ""
    token: str = ""


def _normalize_pan_session_origin(origin: str) -> str:
    """记录推送来源的网盘页 origin（如 https://yun.123pan.cn），拉取端据此跳转。"""
    raw = str(origin or "").strip().rstrip("/")
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}"


def _pan_web_session_payload() -> Dict[str, Any]:
    raw = store.read_value(PAN_WEB_SESSION_KEY)
    data = raw if isinstance(raw, dict) else {}
    return {
        "authorToken": str(data.get("authorToken") or ""),
        "loginUuid": str(data.get("loginUuid") or ""),
        "account": str(data.get("account") or ""),
        "origin": str(data.get("origin") or ""),
        "updatedAt": str(data.get("updatedAt") or ""),
    }


@app.get("/api/pan/session")
async def read_pan_web_session(request: Request, token: str = "") -> Dict[str, Any]:
    _guard_library_token(request, token)
    payload = _pan_web_session_payload()
    return {"ok": True, "empty": not payload["authorToken"], "session": payload}


@app.post("/api/pan/session")
async def write_pan_web_session(request: Request, body: PanWebSessionRequest, token: str = "") -> Dict[str, Any]:
    # 令牌可走 query（脚本统一把 token 拼在 URL 上）或 body.token，其一即可
    _guard_library_token(request, token or body.token)
    author_token = str(body.authorToken or "").strip()
    login_uuid = str(body.loginUuid or "").strip()
    if not author_token or not login_uuid:
        raise HTTPException(status_code=400, detail="会话不完整：需要同时携带 authorToken 与 LoginUuid")
    payload = {
        "authorToken": author_token,
        "loginUuid": login_uuid,
        "account": str(body.account or "").strip(),
        "origin": _normalize_pan_session_origin(body.origin),
        "updatedAt": utc_now_iso(),
    }
    store.write_value(PAN_WEB_SESSION_KEY, payload)
    safe = dict(payload)
    safe["authorToken"] = f"{author_token[:8]}…({len(author_token)} chars)"
    return {"ok": True, "session": safe}


@app.delete("/api/pan/session")
async def clear_pan_web_session(request: Request, token: str = "") -> Dict[str, Any]:
    _guard_library_token(request, token)
    store.delete_value(PAN_WEB_SESSION_KEY)
    return {"ok": True}


def _split_lib_filter(lib: str) -> Optional[List[str]]:
    names = [s.strip() for s in str(lib or "").split(",") if s.strip()]
    return names or None


@app.get("/api/library/config")
async def read_library_config(request: Request) -> Dict[str, Any]:
    cfg = _library_config()
    loopback = _is_loopback(request)
    token = cfg["token"]
    return {
        "ok": True,
        "config": {
            "transferIntervalMs": cfg["transferIntervalMs"],
            "transferConcurrency": cfg.get("transferConcurrency", 5),
            "exportDir": cfg.get("exportDir", ""),
            "videoExtensions": cfg.get("videoExtensions", ""),
            "playerPath": cfg.get("playerPath", ""),
            "autoTrash": bool(cfg.get("autoTrash", True)),
            "playCachePath": cfg.get("playCachePath", library_playback.DEFAULT_PLAY_CACHE_PATH),
            "seedTempPath": cfg.get("seedTempPath", library_fastlink_import.DEFAULT_SEED_TEMP_PATH),
            "importMode": cfg.get("importMode", "merge"),
            "enrichUntagged": bool(cfg.get("enrichUntagged", False)),
            "tokenSet": bool(token),
            # 令牌明文只回给本机管理页；远程浏览器/脚本只能拿到打码预览
            "token": token if loopback else "",
            "tokenPreview": None if loopback else _mask_token(token),
        },
    }


@app.put("/api/library/config")
async def write_library_config(request: LibraryConfigRequest, request_obj: Request) -> Dict[str, Any]:
    current = _library_config()
    token = str(request.token or "").strip()
    if token:
        new_token = token
    elif request.clearToken:
        new_token = ""
    else:
        new_token = current["token"]  # 留空 = 保留现有令牌，避免远程管理页误清
    # 没传的字段（None）保留现值：部分字段保存（选播放器自动保存、固定导出目录）不误清其他设置
    payload = normalize_movie_library_config({
        "movieLibrary": {
            "transferIntervalMs": current["transferIntervalMs"] if request.transferIntervalMs is None else request.transferIntervalMs,
            "transferConcurrency": current.get("transferConcurrency", 5) if request.transferConcurrency is None else request.transferConcurrency,
            "exportDir": current.get("exportDir", "") if request.exportDir is None else str(request.exportDir).strip(),
            "videoExtensions": current.get("videoExtensions", "") if request.videoExtensions is None else str(request.videoExtensions).strip(),
            # playerPath 传空串 = 清空自定义（回到自动检测）
            "playerPath": current.get("playerPath", "") if request.playerPath is None else str(request.playerPath).strip(),
            "autoTrash": bool(current.get("autoTrash", True)) if request.autoTrash is None else bool(request.autoTrash),
            "playCachePath": current.get("playCachePath", library_playback.DEFAULT_PLAY_CACHE_PATH) if request.playCachePath is None else (str(request.playCachePath).strip() or library_playback.DEFAULT_PLAY_CACHE_PATH),
            "seedTempPath": current.get("seedTempPath", library_fastlink_import.DEFAULT_SEED_TEMP_PATH) if request.seedTempPath is None else (str(request.seedTempPath).strip() or library_fastlink_import.DEFAULT_SEED_TEMP_PATH),
            "importMode": current.get("importMode", "merge") if request.importMode is None else ("skip" if str(request.importMode).strip().lower() == "skip" else "merge"),
            "enrichUntagged": bool(current.get("enrichUntagged", False)) if request.enrichUntagged is None else bool(request.enrichUntagged),
            "token": new_token,
        }
    })
    saved = store.write_config({"movieLibrary": payload})
    saved_cfg = normalize_movie_library_config(saved)
    logger.info(
        "影库：配置已保存%s",
        "，访问令牌已更新" if token or request.clearToken else "",
    )
    loopback = _is_loopback(request_obj)
    return {"ok": True, "config": {
        "transferIntervalMs": saved_cfg["transferIntervalMs"],
        "transferConcurrency": saved_cfg.get("transferConcurrency", 5),
        "exportDir": saved_cfg.get("exportDir", ""),
        "videoExtensions": saved_cfg.get("videoExtensions", ""),
        "playerPath": saved_cfg.get("playerPath", ""),
        "autoTrash": bool(saved_cfg.get("autoTrash", True)),
        "playCachePath": saved_cfg.get("playCachePath", library_playback.DEFAULT_PLAY_CACHE_PATH),
        "seedTempPath": saved_cfg.get("seedTempPath", library_fastlink_import.DEFAULT_SEED_TEMP_PATH),
        "importMode": saved_cfg.get("importMode", "merge"),
        "enrichUntagged": bool(saved_cfg.get("enrichUntagged", False)),
        "tokenSet": bool(saved_cfg["token"]),
        "token": saved_cfg["token"] if loopback else "",
        "tokenPreview": None if loopback else _mask_token(saved_cfg["token"]),
    }}


class LibraryExportSaveRequest(BaseModel):
    dir: str = ""
    cat: str = ""
    sub: str = ""
    cats: str = ""
    includeFiles: List[str] = Field(default_factory=list)
    label: str = ""
    token: str = ""


class LibraryOpenDirRequest(BaseModel):
    path: str = ""
    token: str = ""


class LibraryTransferTaskRequest(BaseModel):
    taskId: str = ""
    token: str = ""


def _library_seed_temp_parts() -> List[str]:
    """二级链接展开时种子文件的临时落脚目录（网盘路径拆段）。"""
    return library_fastlink_import.seed_temp_parts(_library_config())


class _FastlinkSeedExpander:
    """一批导入共用的二级链接展开器：123 客户端懒加载（不粘贴种子就绝不碰网盘），
    未授权时把原因记下来，同批后续条目直接复用文案，不重复弹授权异常。"""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = bool(enabled)
        self.client: Any = None
        self.notes: List[str] = []
        self._attempted = False
        self._reason = ""

    async def expand(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        seed = movie_library.fastlink_seed_entry(payload)
        if not seed or not self.enabled:
            return payload
        if not self._attempted:
            self._attempted = True
            try:
                self.client = await _authorized_pan123_client()
            except Exception as error:
                self._reason = (
                    "展开二级链接需要先在「设置 → 123 网盘授权」完成授权（与 123→115 搬运同一套登录态）"
                    f"：{error or '未授权'}"
                )
        if self.client is None:
            raise library_fastlink_import.SeedResolveError(
                self._reason or "展开二级链接需要先在「设置 → 123 网盘授权」完成授权")
        expanded, notes = await library_fastlink_import.expand_payload(
            payload, client=self.client, temp_parts=_library_seed_temp_parts())
        self.notes.extend(notes)
        return expanded


# 二级链接粗筛只读小文件（短链本身必然很小，大文件直接走原有流式路径）
_SEED_PRECHECK_LIMIT = library_fastlink_import.SEED_FILE_PRECHECK_LIMIT


def _read_text_head(path: str) -> str:
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        return handle.read(_SEED_PRECHECK_LIMIT + 1)


async def _import_library_file(
    path: str, name: str, video_ext: Any, mode: str, expander: _FastlinkSeedExpander
) -> Dict[str, Any]:
    """单个影库文件入库。小文件先粗筛是不是二级链接（种子），是就联网展开清单再入库。

    预检只在「确实解析出一条种子」时才接管导入，其余（含 GB 级巨型 JSON、带 BOM 的导出、
    非影库文件）一律回落到原有流式/整读路径，行为与改动前一字不变。"""
    if expander.enabled:
        size = os.path.getsize(path) if os.path.exists(path) else 0
        if 0 < size <= _SEED_PRECHECK_LIMIT:
            text = await asyncio.to_thread(_read_text_head, path)
            if movie_library.looks_like_fastlink_seed_text(text):
                try:
                    parsed = movie_library.parse_library_content(text.lstrip("\ufeff"))
                except ValueError:
                    parsed = None
                seed = movie_library.fastlink_seed_entry(parsed)
                if seed:
                    payload = await expander.expand(parsed)
                    result = await asyncio.to_thread(
                        movie_library_db.import_payload, name, payload, video_ext, mode)
                    await asyncio.to_thread(movie_library_db.recount_source, name)
                    return result
    return await asyncio.to_thread(_import_library_from_path, path, name, video_ext, mode)


@app.post("/api/library/import")
async def import_library_file(
    request: Request, name: str = Query(""), token: str = "", expand: bool = True
) -> Dict[str, Any]:
    """上传影库文件入库（支持 123 助手全部格式：JSON / 秒传文本 / .123share / 二级链接）。
    解析后直接写数据库；贴的是二级链接时自动展开种子内容（expand=false 关闭）。"""
    _guard_library_token(request, token)
    body = await request.body()
    if not body:
        raise HTTPException(status_code=400, detail="文件内容是空的")
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="文件不是 UTF-8 文本")
    try:
        payload = movie_library.parse_library_content(text)
        expander = _FastlinkSeedExpander(enabled=expand)
        payload = await expander.expand(payload)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    safe_name = os.path.basename(str(name or "").strip()) or "导入"
    result = await asyncio.to_thread(
        movie_library_db.import_payload, safe_name, payload, _library_video_ext(), _library_config().get("importMode", "merge"))
    await asyncio.to_thread(movie_library_db.recount_source, safe_name)
    library_enrich_kick.set()
    if expander.notes:
        result["notes"] = expander.notes
    return result


class LibraryImportPathsRequest(BaseModel):
    paths: List[str] = Field(default_factory=list)
    token: str = ""


def _library_video_ext() -> Any:
    """影库设置「自定义视频扩展名」与内置默认合并成判定集合（随配置实时生效）。"""
    return movie_library.video_ext_set(_library_config().get("videoExtensions") or None)


def _import_library_from_path(path: str, name: str, video_ext: Any = None, mode: str = "merge") -> Dict[str, Any]:
    """按路径导入单个影库文件（同步、阻塞，调用方须放线程池）。
    JSON（含 GB 级巨型秒传文件）走流式解析 + 流式入库，不再整读进内存；
    秒传文本 / .123share 沿用整读解析。非影库文件抛 ValueError，由路由记为跳过。"""
    with open(path, "rb") as f:
        head = f.read(64).lstrip(b"\xef\xbb\xbf \t\r\n")
    if head[:1] in (b"[", b"{"):
        try:
            meta, files_iter = movie_library.open_library_stream(path)
        except movie_library.LibraryFullParseFallback:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                payload = movie_library.parse_library_content(f.read())
            return movie_library_db.import_payload(name, payload, video_ext, mode)
        return movie_library_db.import_stream(name, meta["commonPath"], files_iter, video_ext=video_ext, mode=mode)
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        payload = movie_library.parse_library_content(f.read())
    return movie_library_db.import_payload(name, payload, video_ext, mode)


@app.post("/api/library/import/paths")
async def import_library_paths(request: LibraryImportPathsRequest, request_obj: Request) -> Dict[str, Any]:
    """按本地路径批量导入影库文件（桌面端文件选择器）。大文件流式导入，不阻塞事件循环。"""
    _guard_library_token(request_obj, request.token)
    if not request.paths:
        raise HTTPException(status_code=400, detail="请选择要导入的文件")
    video_ext = _library_video_ext()
    import_mode = str(_library_config().get("importMode") or "merge")
    results = []
    expander = _FastlinkSeedExpander()
    for raw_path in request.paths[:50]:
        path = os.path.abspath(os.path.expanduser(str(raw_path or "").strip()))
        base = os.path.basename(path)
        try:
            result = await _import_library_file(path, base, video_ext, import_mode, expander)
            results.append({"file": base, **result})
        except OSError as error:
            results.append({"file": base, "ok": False, "error": f"读取失败：{error}"})
            continue
        except library_fastlink_import.SeedResolveError as error:
            # 二级链接展开失败（未授权/秒传未命中/下载失败）：算真失败，不能混进「非影库文件已跳过」
            results.append({"file": base, "ok": False, "added": 0, "skipped": 0, "fileCount": 0,
                            "error": str(error)})
            continue
        except ValueError as error:
            # 非影库文件/内容无法解析：默认跳过，不算失败
            results.append({"file": base, "ok": True, "added": 0, "skipped": 0, "fileCount": 0,
                            "skippedFile": True, "error": f"非影库文件，已跳过（{error}）"})
            continue
    added = sum(r.get("added", 0) for r in results)
    skipped = sum(r.get("skipped", 0) for r in results)
    merged_works = sum(r.get("mergedWorks", 0) for r in results)
    merged_files = sum(r.get("mergedFiles", 0) for r in results)
    failed = sum(1 for r in results if not r.get("ok"))
    # 同名来源反复重导（增量更新）时，来源计数重算成库内实际总量而不是本次导入增量
    for name in {str(r.get("name")) for r in results if r.get("name")}:
        await asyncio.to_thread(movie_library_db.recount_source, name)
    logger.info(
        f"影库导入：批量导入 {len(results)} 个文件 — 新增 {added} 个作品、并入已有作品 {merged_works} 个"
        f"（新文件 {merged_files} 个）、重复跳过 {skipped} 个、失败 {failed} 个",
    )
    library_enrich_kick.set()
    return {"ok": True, "results": results, "added": added, "skipped": skipped,
            "mergedWorks": merged_works, "mergedFiles": merged_files, "failed": failed}


class LibraryImportDirRequest(BaseModel):
    path: str = ""
    token: str = ""


@app.post("/api/library/import/dir")
async def import_library_dir(request: LibraryImportDirRequest, request_obj: Request) -> Dict[str, Any]:
    """从文件夹一次性批量导入影库索引文件（递归，跳过 _checkpoints/隐藏目录，深度 ≤3）。
    不驻留监控。整个文件夹共享一条来源（= 文件夹名），同一文件夹反复重导只算一条。"""
    _guard_library_token(request_obj, request.token)
    root = os.path.abspath(os.path.expanduser(str(request.path or "").strip()))
    if not os.path.isdir(root):
        raise HTTPException(status_code=400, detail=f"目录不存在：{root}")
    source_name = os.path.basename(root.rstrip(os.sep)) or "文件夹导入"
    walked: List[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        rel = os.path.relpath(dirpath, root)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        if depth >= 3:
            dirnames[:] = []
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "_checkpoints"]
        for f in filenames:
            if f.lower().endswith(movie_library.SCAN_EXTENSIONS):
                walked.append(os.path.join(dirpath, f))
    if not walked:
        raise HTTPException(status_code=404, detail="目录里没有找到影库文件（支持 json/txt/123share）")
    results = []
    added = skipped = failed = 0
    merged_works = merged_files = 0
    video_ext = _library_video_ext()
    import_mode = str(_library_config().get("importMode") or "merge")
    expander = _FastlinkSeedExpander()
    for path in sorted(walked):
        base = os.path.basename(path)
        try:
            r = await _import_library_file(path, source_name, video_ext, import_mode, expander)
        except OSError as error:
            failed += 1
            results.append({"file": base, "status": "失败", "info": f"读取失败：{error}"})
            continue
        except library_fastlink_import.SeedResolveError as error:
            # 二级链接展开失败：算真失败（未授权/秒传未命中），不冒充「非影库文件已跳过」
            failed += 1
            results.append({"file": base, "status": "失败", "info": str(error)})
            continue
        except ValueError as error:
            # 非影库文件/内容无法解析：默认跳过，不算失败
            results.append({"file": base, "status": "跳过", "info": f"非影库文件，已跳过（{error}）"})
            continue
        added += r["added"]
        skipped += r["skipped"]
        merged_works += r.get("mergedWorks", 0)
        merged_files += r.get("mergedFiles", 0)
        results.append({"file": base, "status": "完成", "info": f"新增 {r['added']} · 并入 {r.get('mergedWorks', 0)} · 重复 {r['skipped']} · {r['fileCount']} 个文件"})
    # 同名来源反复重导（增量更新）时，来源计数重算成库内实际总量而不是本次导入增量
    await asyncio.to_thread(movie_library_db.recount_source, source_name)
    logger.info(f"影库导入：文件夹批量导入 {len(walked)} 个文件（来源 {source_name}）— 新增 {added} 个作品、重复跳过 {skipped} 个、失败 {failed} 个")
    library_enrich_kick.set()
    return {"ok": True, "total": len(walked), "added": added, "skipped": skipped,
            "mergedWorks": merged_works, "mergedFiles": merged_files, "failed": failed,
            "source": source_name, "results": results, "notes": expander.notes}


class LibraryImportFastlinkRequest(BaseModel):
    text: str = ""
    expand: bool = True
    token: str = ""


@app.post("/api/library/import/fastlink")
async def import_library_fastlink(request: LibraryImportFastlinkRequest, request_obj: Request) -> Dict[str, Any]:
    """粘贴 123 助手秒传导入：一次可贴多条（秒传链接一行一条、JSON 一份一块），
    逐条入库；贴的是二级链接（短链）时联网展开种子内容后再入库。"""
    _guard_library_token(request_obj, request.token)
    text = str(request.text or "")
    if not text.strip():
        raise HTTPException(status_code=400, detail="请先粘贴秒传链接或影库 JSON")
    if len(text.encode("utf-8")) > library_fastlink_import.MAX_PASTE_BYTES:
        raise HTTPException(status_code=400, detail="粘贴内容过大，请改用「选择影库文件」导入")
    segments = movie_library.split_fastlink_payloads(text)
    if len(segments) > library_fastlink_import.MAX_PAYLOADS:
        raise HTTPException(status_code=400,
                            detail=f"一次最多导入 {library_fastlink_import.MAX_PAYLOADS} 条，请分批粘贴")
    video_ext = _library_video_ext()
    import_mode = str(_library_config().get("importMode") or "merge")
    expander = _FastlinkSeedExpander(enabled=request.expand)
    results: List[Dict[str, Any]] = []
    for index, segment in enumerate(segments, start=1):
        label = movie_library.fastlink_payload_label(segment) or f"第 {index} 条"
        try:
            payload = movie_library.parse_library_content(segment)
            payload = await expander.expand(payload)
            result = await asyncio.to_thread(movie_library_db.import_payload, label, payload, video_ext, import_mode)
            await asyncio.to_thread(movie_library_db.recount_source, label)
            results.append({"label": label, **result, "ok": True})
        except ValueError as error:
            # 单条失败记下来继续跑其余（对齐油猴批量导入的失败隔离语义）
            results.append({"label": label, "ok": False, "added": 0, "skipped": 0,
                            "fileCount": 0, "error": str(error)})
    added = sum(r.get("added", 0) for r in results)
    skipped = sum(r.get("skipped", 0) for r in results)
    merged_works = sum(r.get("mergedWorks", 0) for r in results)
    merged_files = sum(r.get("mergedFiles", 0) for r in results)
    file_count = sum(r.get("fileCount", 0) for r in results)
    failed = sum(1 for r in results if not r.get("ok"))
    logger.info(
        f"影库导入：粘贴秒传 {len(segments)} 条 — 新增 {added} 个作品、并入已有作品 {merged_works} 个"
        f"（新文件 {merged_files} 个）、重复跳过 {skipped} 个、失败 {failed} 条",
    )
    library_enrich_kick.set()
    return {"ok": True, "results": results, "total": len(segments), "added": added, "skipped": skipped,
            "mergedWorks": merged_works, "mergedFiles": merged_files, "fileCount": file_count,
            "failed": failed, "notes": expander.notes}


TMDB_BUILTIN_KEY = "8265bd1679663a7ea12ac168da84d2e8"


def _tmdb_credentials() -> Tuple[str, str]:
    submission = store.read_submission_config()
    token = str(submission.get("tmdbToken") or "").strip()
    lang = str(submission.get("tmdbLanguage") or "").strip() or "zh-CN"
    return token, lang


_tmdb_http_client: Optional[httpx.AsyncClient] = None


def _tmdb_http() -> httpx.AsyncClient:
    """整理循环专用的共享连接池：每个作品 1-2 次 TMDB 请求，复用省掉反复建连的开销。"""
    global _tmdb_http_client
    if _tmdb_http_client is None or _tmdb_http_client.is_closed:
        _tmdb_http_client = httpx.AsyncClient(timeout=15.0)
    return _tmdb_http_client


async def _tmdb_fetch_info(type_: str, tmdb_id: int) -> Optional[Dict[str, Any]]:
    """按类型查 TMDB 详情：客户端配置的 TMDB TOKEN 优先，失败回退内置公开 Key。"""
    token, lang = _tmdb_credentials()
    attempts = []
    if token:
        attempts.append((
            f"https://api.themoviedb.org/3/{type_}/{tmdb_id}?language={lang}",
            {"Authorization": f"Bearer {token}"},
        ))
    attempts.append((
        f"https://api.tmdb.org/3/{type_}/{tmdb_id}?api_key={TMDB_BUILTIN_KEY}&language=zh-CN",
        {},
    ))
    client = _tmdb_http()
    for url, headers in attempts:
        try:
            resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                continue
            return resp.json()
        except Exception:
            continue
    return None


def _tmdb_match_score(info: Dict[str, Any], title: str, year: int) -> int:
    nq = re.sub(r"[\s\W_]+", "", str(title or ""), flags=re.UNICODE).lower()
    name = str(info.get("title") or info.get("name") or "")
    date = str(info.get("release_date") or info.get("first_air_date") or "")
    info_year = int(date[:4]) if date[:4].isdigit() else 0
    score = 0
    if name and nq and nq in re.sub(r"[\s\W_]+", "", name, flags=re.UNICODE).lower():
        score += 2
    if year and info_year == year:
        score += 1
    return score


@app.get("/api/library/poster")
async def library_poster(
    request: Request,
    tmdbId: int = Query(0),
    title: str = "",
    year: int = 0,
    token: str = "",
) -> Dict[str, Any]:
    """海报地址：后端代理 TMDB 并缓存（sqlite），远程浏览器无需能连 TMDB。"""
    _guard_library_token(request, token)
    if tmdbId <= 0:
        return {"ok": True, "url": ""}
    cache_key = f"moviePoster:{tmdbId}"
    cached = store.read_value(cache_key)
    if isinstance(cached, dict) and "url" in cached:
        return {"ok": True, "url": str(cached.get("url") or "")}
    verified = unverified = ""
    for type_ in ("movie", "tv"):
        info = await _tmdb_fetch_info(type_, tmdbId)
        if not info:
            continue
        score = _tmdb_match_score(info, title, year)
        poster = f"https://image.tmdb.org/t/p/w185{info['poster_path']}" if info.get("poster_path") else ""
        if poster and score >= 1 and not verified:
            verified = poster
        if poster and not unverified:
            unverified = poster
    url = verified or unverified
    if url:
        store.write_value(cache_key, {"url": url})
    return {"ok": True, "url": url}


@app.get("/api/library/tmdb/{tmdb_id}")
async def library_tmdb_detail(
    request: Request,
    tmdb_id: int,
    title: str = "",
    year: int = 0,
    token: str = "",
) -> Dict[str, Any]:
    """TMDB 作品详情（简介/评分/类型），sqlite 缓存。"""
    _guard_library_token(request, token)
    cache_key = f"movieTmdb:{tmdb_id}"
    cached = store.read_value(cache_key)
    if isinstance(cached, dict):
        return {"ok": True, "detail": cached}
    best: Optional[Dict[str, Any]] = None
    best_score = -1
    for type_ in ("movie", "tv"):
        info = await _tmdb_fetch_info(type_, tmdb_id)
        if not info:
            continue
        score = _tmdb_match_score(info, title, year)
        if score <= best_score:
            continue
        best_score = score
        best = {
            "title": str(info.get("title") or info.get("name") or ""),
            "year": int(str(info.get("release_date") or info.get("first_air_date") or "")[:4] or 0),
            "overview": str(info.get("overview") or ""),
            "voteAverage": float(info.get("vote_average") or 0),
            "genres": [str(g.get("name") or "") for g in (info.get("genres") or []) if isinstance(g, dict)],
            "posterUrl": f"https://image.tmdb.org/t/p/w185{info['poster_path']}" if info.get("poster_path") else "",
        }
    if best is not None:
        store.write_value(cache_key, best)
    return {"ok": True, "detail": best}


async def _tmdb_fetch_season(tmdb_id: int, season: int) -> Optional[Dict[str, Any]]:
    """查 TMDB 剧集某季详情（季海报 + 分集名）：配置 TOKEN 优先，失败回退内置公开 Key。"""
    token, lang = _tmdb_credentials()
    attempts = []
    if token:
        attempts.append((
            f"https://api.themoviedb.org/3/tv/{tmdb_id}/season/{season}?language={lang}",
            {"Authorization": f"Bearer {token}"},
        ))
    attempts.append((
        f"https://api.tmdb.org/3/tv/{tmdb_id}/season/{season}?api_key={TMDB_BUILTIN_KEY}&language=zh-CN",
        {},
    ))
    async with httpx.AsyncClient(timeout=15.0) as client:
        for url, headers in attempts:
            try:
                resp = await client.get(url, headers=headers)
                if resp.status_code != 200:
                    continue
                return resp.json()
            except Exception:
                continue
    return None


@app.get("/api/library/tmdb/{tmdb_id}/season/{season}")
async def library_tmdb_season(
    request: Request,
    tmdb_id: int,
    season: int,
    token: str = "",
) -> Dict[str, Any]:
    """TMDB 季详情（季海报/分集名），sqlite 缓存；详情页季海报墙与集列表用。"""
    _guard_library_token(request, token)
    cache_key = f"movieTmdbSeason:{tmdb_id}:{season}"
    cached = store.read_value(cache_key)
    if isinstance(cached, dict):
        return {"ok": True, "season": cached}
    info = await _tmdb_fetch_season(tmdb_id, season)
    if not info:
        return {"ok": True, "season": None}
    normalized = {
        "seasonNumber": int(info.get("season_number") or season),
        "name": str(info.get("name") or f"第 {season} 季"),
        "posterUrl": f"https://image.tmdb.org/t/p/w342{info['poster_path']}" if info.get("poster_path") else "",
        "episodes": [
            {
                "episode": int(e.get("episode_number") or 0),
                "name": str(e.get("name") or ""),
                "airDate": str(e.get("air_date") or ""),
            }
            for e in (info.get("episodes") or []) if isinstance(e, dict)
        ],
    }
    store.write_value(cache_key, normalized)
    return {"ok": True, "season": normalized}


# ===== 影库分类充实（后台懒回填队列）=====

def _tmdb_enrich_fields(info: Dict[str, Any], matched_type: str) -> Dict[str, Any]:
    """把 TMDB info 归一成入库分类字段（genres 中文名列表、region 中文桶、海报 URL、评分、简介、年份）。"""
    genres = [str(g.get("name") or "") for g in (info.get("genres") or []) if isinstance(g, dict) and g.get("name")]
    date = str(info.get("release_date") or info.get("first_air_date") or "")
    poster = f"https://image.tmdb.org/t/p/w185{info['poster_path']}" if info.get("poster_path") else ""
    return {
        # media_type 存中文频道（电影/电视剧/纪录片/综艺/动漫/儿童），不再存 movie/tv
        "media_type": movie_library.normalize_channel(matched_type, info),
        "genres": genres,
        "region": movie_library.normalize_region(info.get("origin_country")),
        "poster_path": poster,
        "vote_average": float(info.get("vote_average") or 0),
        "overview": str(info.get("overview") or ""),
        "year": int(date[:4]) if date[:4].isdigit() else None,
        "language": movie_library.normalize_language(info.get("original_language")),
        "air_status": movie_library.normalize_air_status(matched_type, info),
        "popularity": float(info.get("popularity") or 0),
    }


async def _tmdb_enrich_lookup(tmdb_id: int, title: str, year: int, prefer_type: str = "") -> Optional[Dict[str, Any]]:
    """movie/tv 双查择优，返回可直接入库的分类字段；查不到返回 None。
    prefer_type 指定的类型先查，首查命中且标题匹配（评分≥2）就跳过另一类型。
    Emby 式两道校验：
    ① 结构加权——prefer_type 命中且自身有信号（原始评分≥1，至少年份对得上）时排序 +4
       （高于标题+年份满分 3）：目录/视频数证明是分集作品时，同号电影条目（剧场版与剧集
       同名是常态）再匹配也不能反超，「爆上战队奔奔者」tv 译名「爆燃」差一字就是这种情况。
       完全不相干的 preferred 条目（评分 0）不加权——视频数≥2 只是弱信号（电影+花絮也是
       两个视频），不能把标题全对上的另一类型挤掉。
    ② 标题校验门——择优结果原始评分 <2（标题对不上，标记写错/类型错了）按标题重搜
       （限定 prefer_type、不带年份过滤），搜到排序更高的就换；原始评分 0 且搜不到的
       宁缺勿错返回 None 记整理失败，不拿错误条目硬套。"""
    cached = store.read_value(_enrich_cache_key(_tmdb_credentials()[1], tmdb_id))
    if isinstance(cached, dict) and isinstance(cached.get("fields"), dict):
        return cached["fields"]
    types = ("tv", "movie") if prefer_type == "tv" else ("movie", "tv")
    bonus = 4 if prefer_type in ("tv", "movie") else 0

    def _ranked(type_: str, info: Dict[str, Any]) -> Tuple[int, int]:
        raw = _tmdb_match_score(info, title, year)
        boosted = raw + (bonus if type_ == prefer_type and raw > 0 else 0)
        return boosted, raw

    best: Optional[Dict[str, Any]] = None
    best_type = ""
    best_score = -1
    best_raw = -1
    for index, type_ in enumerate(types):
        info = await _tmdb_fetch_info(type_, tmdb_id)
        if info:
            score, raw = _ranked(type_, info)
            if score > best_score:
                best, best_type, best_score, best_raw = info, type_, score, raw
            if index == 0 and best_raw >= 2:
                break
    if best is None:
        return None
    if best_raw < 2:
        search_types = (prefer_type,) if prefer_type in ("tv", "movie") else ("tv", "movie")
        candidate = await _tmdb_search_candidate(title, year, year_filter=False, types=search_types)
        if candidate:
            info = await _tmdb_fetch_info(candidate[0], candidate[1])
            if info:
                score, raw = _ranked(candidate[0], info)
                if score > best_score:
                    best, best_type, best_score, best_raw = info, candidate[0], score, raw
        if best_raw < 1:
            return None
    fields = _tmdb_enrich_fields(best, best_type)
    store.write_value(_enrich_cache_key(_tmdb_credentials()[1], tmdb_id), {"type": best_type, "fields": fields})
    return fields


async def _tmdb_search_candidate(
    title: str, year: int, year_filter: bool = True, types: Tuple[str, ...] = ("tv", "movie"),
) -> Optional[Tuple[str, int]]:
    """按标题+年份搜 TMDB，标题匹配（评分≥2）才认，返回 (类型, tmdb_id)。
    year_filter=False 时不带年份过滤参数（只靠评分择优）——充实兜底用：目录标记
    错误时正确条目的年份可能和目录写的对不上，年份过滤会把正确结果滤掉。
    types 限定搜索的类型（充实兜底按作品结构只搜 tv 或 movie）。"""
    token, lang = _tmdb_credentials()
    query = url_quote(str(title or "").strip())
    client = _tmdb_http()
    best: Optional[Tuple[str, int]] = None
    best_score = 1  # 搜索结果必须至少标题匹配（+2）才采纳
    for type_ in types:
        year_param = "first_air_date_year" if type_ == "tv" else "primary_release_year"
        attempts = []
        if token:
            attempts.append((
                f"https://api.themoviedb.org/3/search/{type_}?query={query}&language={lang}"
                + (f"&{year_param}={int(year)}" if year_filter and year else ""),
                {"Authorization": f"Bearer {token}"},
            ))
        attempts.append((
            f"https://api.tmdb.org/3/search/{type_}?query={query}&api_key={TMDB_BUILTIN_KEY}&language=zh-CN"
            + (f"&{year_param}={int(year)}" if year_filter and year else ""),
            {},
        ))
        for url, headers in attempts:
            try:
                resp = await client.get(url, headers=headers)
                if resp.status_code != 200:
                    continue
                results = resp.json().get("results") or []
                for item in results[:5]:
                    score = _tmdb_match_score(item, title, year)
                    if score > best_score:
                        best, best_score = (type_, int(item.get("id") or 0)), score
            except Exception:
                continue
            if best:
                break
        if best:
            break
    if best and best[1] > 0:
        return best
    return None


async def _tmdb_search_lookup(title: str, year: int) -> Optional[int]:
    """无标记作品选配：按标题+年份搜 TMDB，标题匹配（评分≥2）才认，返回 tmdb_id。"""
    candidate = await _tmdb_search_candidate(title, year)
    return candidate[1] if candidate else None


async def _library_enrich_pass(limit: int = LIBRARY_ENRICH_BATCH) -> int:
    """处理一批 pending：并发查 TMDB 写回成功或计失败重试。返回本批处理条数。"""
    rows = await asyncio.to_thread(movie_library_db.pending_works, limit)
    if rows:
        semaphore = asyncio.Semaphore(LIBRARY_ENRICH_CONCURRENCY)

        async def _one(row: Dict[str, Any]) -> None:
            async with semaphore:
                dirname = row["dir"]
                tmdb_id = row.get("tmdb_id")
                fields = None
                if tmdb_id:
                    try:
                        prefer = _prefer_tmdb_type(row)
                        fields = await _tmdb_enrich_lookup(
                            int(tmdb_id), str(row.get("title") or ""), int(row.get("year") or 0), prefer_type=prefer)
                    except Exception:
                        fields = None
                if fields:
                    await asyncio.to_thread(movie_library_db.apply_enrichment, dirname, fields)
                else:
                    await asyncio.to_thread(movie_library_db.mark_enrich_failure, dirname, LIBRARY_ENRICH_MAX_ATTEMPTS)

        await asyncio.gather(*(_one(row) for row in rows))
        await asyncio.sleep(LIBRARY_ENRICH_REQ_GAP)
    processed = len(rows)
    # 无标记作品选配（设置开启才跑）：标题+年份搜 TMDB，匹配上就排进正常整理队列
    if _library_config().get("enrichUntagged"):
        untagged = await asyncio.to_thread(movie_library_db.untagged_works, LIBRARY_ENRICH_UNTAGGED_BATCH)
        for row in untagged:
            try:
                matched = await _tmdb_search_lookup(str(row.get("title") or ""), int(row.get("year") or 0))
            except Exception:
                matched = None
            if matched:
                await asyncio.to_thread(movie_library_db.assign_tmdb_id, row["dir"], matched)
            else:
                await asyncio.to_thread(movie_library_db.mark_untagged_failure, row["dir"])
            await asyncio.sleep(LIBRARY_ENRICH_REQ_GAP)
    return processed


async def library_enrich_loop() -> None:
    """常驻后台：有 pending 就分批回填，队列空时空闲等待；导入完成后 kick 立刻开工。"""
    while True:
        try:
            n = await _library_enrich_pass()
            if n:
                await asyncio.sleep(LIBRARY_ENRICH_ACTIVE_SEC)
                continue
            try:
                await asyncio.wait_for(library_enrich_kick.wait(), timeout=LIBRARY_ENRICH_IDLE_SEC)
            except asyncio.TimeoutError:
                pass
            library_enrich_kick.clear()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.debug(f"影库分类充实轮询异常：{error}")
            await asyncio.sleep(LIBRARY_ENRICH_IDLE_SEC)


class LibraryTokenRequest(BaseModel):
    token: str = ""


class LibraryEnrichResetRequest(BaseModel):
    token: str = ""
    refreshAll: bool = False


@app.get("/api/library/enrich/status")
async def read_library_enrich_status(request: Request, token: str = "") -> Dict[str, Any]:
    """充实进度统计：{total, pending, ok, failed, none}。"""
    _guard_library_token(request, token)
    stats = await asyncio.to_thread(movie_library_db.enrich_stats)
    return {"ok": True, "stats": stats}


@app.post("/api/library/enrich/start")
async def start_library_enrich(request: LibraryTokenRequest, request_obj: Request) -> Dict[str, Any]:
    """手动触发：立即处理一批 pending（后台循环照常另跑）。"""
    _guard_library_token(request_obj, request.token)
    processed = await _library_enrich_pass()
    return {"ok": True, "processed": processed, "stats": await asyncio.to_thread(movie_library_db.enrich_stats)}


@app.post("/api/library/enrich/reset")
async def reset_library_enrich(request: LibraryEnrichResetRequest, request_obj: Request) -> Dict[str, Any]:
    """重新入队回填：默认只把 failed 打回 pending；refreshAll=true 连 ok 一起重排刷新分类。"""
    _guard_library_token(request_obj, request.token)
    requeued = await asyncio.to_thread(movie_library_db.reset_enrichment, not request.refreshAll)
    library_enrich_kick.set()
    return {"ok": True, "requeued": requeued, "stats": await asyncio.to_thread(movie_library_db.enrich_stats)}


async def _tmdb_identify_candidates(query: str, year: int) -> List[Dict[str, Any]]:
    """手动识别搜索：tv+movie 各取前几条合并（不做标题门槛——用户自己挑，按
    标题匹配与热度排序）。"""
    token, lang = _tmdb_credentials()
    q = url_quote(query.strip())
    client = _tmdb_http()
    seen: set = set()
    results: List[Dict[str, Any]] = []
    for type_ in ("tv", "movie"):
        year_param = "first_air_date_year" if type_ == "tv" else "primary_release_year"
        attempts = []
        if token:
            attempts.append((
                f"https://api.themoviedb.org/3/search/{type_}?query={q}&language={lang}"
                + (f"&{year_param}={int(year)}" if year else ""),
                {"Authorization": f"Bearer {token}"},
            ))
        attempts.append((
            f"https://api.tmdb.org/3/search/{type_}?query={q}&api_key={TMDB_BUILTIN_KEY}&language=zh-CN"
            + (f"&{year_param}={int(year)}" if year else ""),
            {},
        ))
        for url, headers in attempts:
            try:
                resp = await client.get(url, headers=headers)
                if resp.status_code != 200:
                    continue
                for item in (resp.json().get("results") or [])[:6]:
                    tid = int(item.get("id") or 0)
                    key = (type_, tid)
                    if not tid or key in seen:
                        continue
                    seen.add(key)
                    date = str(item.get("release_date") or item.get("first_air_date") or "")
                    results.append({
                        "type": type_,
                        "id": tid,
                        "title": str(item.get("title") or item.get("name") or ""),
                        "originalTitle": str(item.get("original_title") or item.get("original_name") or ""),
                        "year": int(date[:4]) if date[:4].isdigit() else 0,
                        "poster": f"https://image.tmdb.org/t/p/w185{item['poster_path']}" if item.get("poster_path") else "",
                        "popularity": float(item.get("popularity") or 0),
                        "score": _tmdb_match_score(item, query, year),
                    })
            except Exception:
                continue
            if any(r["type"] == type_ for r in results):
                break
    results.sort(key=lambda r: (-r["score"], -r["popularity"]))
    return results[:10]


class LibraryIdentifyApplyRequest(BaseModel):
    dir: str = ""
    type: str = ""
    tmdbId: int = 0
    token: str = ""


@app.get("/api/library/identify/search")
async def identify_search(request: Request, q: str = "", year: int = 0, token: str = "") -> Dict[str, Any]:
    """手动识别：按标题搜 TMDB（电影+剧集合并，不做标题门槛，结果由用户挑选）。"""
    _guard_library_token(request, token)
    query = str(q or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="请输入要搜索的片名")
    candidates = await _tmdb_identify_candidates(query, int(year))
    return {"ok": True, "candidates": candidates}


@app.post("/api/library/identify/apply")
async def identify_apply(request: LibraryIdentifyApplyRequest, request_obj: Request) -> Dict[str, Any]:
    """手动识别修正：直接套用用户选定的 TMDB 条目（人工选择即权威，不过标题校验门），
    写回 tmdb_id 并置为已整理。"""
    _guard_library_token(request_obj, request.token)
    dirname = str(request.dir or "").strip()
    type_ = str(request.type or "").strip().lower()
    if not dirname or type_ not in ("tv", "movie") or request.tmdbId <= 0:
        raise HTTPException(status_code=400, detail="参数不完整：需要作品目录、类型与 TMDB id")
    info = await _tmdb_fetch_info(type_, int(request.tmdbId))
    if not info:
        raise HTTPException(status_code=404, detail="TMDB 条目拉取失败，请稍后再试")
    await asyncio.to_thread(movie_library_db.assign_tmdb_id, dirname, int(request.tmdbId))
    await asyncio.to_thread(movie_library_db.apply_enrichment, dirname, _tmdb_enrich_fields(info, type_))
    work = await asyncio.to_thread(movie_library_db.get_work, dirname)
    if work is None:
        raise HTTPException(status_code=404, detail="作品不存在（可能已被删除）")
    logger.info(f"影库手动识别：{dirname} → {type_} {request.tmdbId}（《{work['title']}》）")
    return {"ok": True, "work": work}


class LibraryDuplicatesMergeRequest(BaseModel):
    keepDir: str = ""
    mergeDirs: List[str] = Field(default_factory=list)
    token: str = ""


@app.get("/api/library/duplicates")
async def list_library_duplicates(request: Request, token: str = "") -> Dict[str, Any]:
    """同一部剧/电影入库了多个目录的分组（按 tmdb_id 判重），供合并去重。"""
    _guard_library_token(request, token)
    groups = await asyncio.to_thread(movie_library_db.duplicate_groups)
    return {"ok": True, "groups": groups}


@app.post("/api/library/duplicates/merge")
async def merge_library_duplicates(request: LibraryDuplicatesMergeRequest, request_obj: Request) -> Dict[str, Any]:
    """把重复目录并入保留目录：文件去重合并（path 相同保留先入库的）、副本的播放记录清除、统计重算。"""
    _guard_library_token(request_obj, request.token)
    keep_dir = str(request.keepDir or "").strip()
    merge_dirs = [str(d or "").strip() for d in request.mergeDirs if str(d or "").strip()]
    if not keep_dir or not merge_dirs:
        raise HTTPException(status_code=400, detail="请选择要保留的作品和至少一个要并入的副本")
    if keep_dir in merge_dirs:
        raise HTTPException(status_code=400, detail="要保留的作品不能同时出现在合并列表里")
    try:
        result = await asyncio.to_thread(movie_library_db.merge_duplicate_works, keep_dir, merge_dirs)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    return {"ok": True, **result}


@app.post("/api/library/export/save")
async def save_library_export(request: LibraryExportSaveRequest, request_obj: Request) -> Dict[str, Any]:
    """服务端直接把秒传 JSON 写进导出目录（不走浏览器下载，大分类也快）。"""
    _guard_library_token(request_obj, request.token)
    cfg = _library_config()
    export_dir = str(cfg.get("exportDir") or "").strip() or os.path.join(str(DATA_DIR), "秒传文件导出")

    payload = None
    default_label = ""
    if request.dir:
        payload = await asyncio.to_thread(movie_library_db.export_work, request.dir)
        default_label = request.dir.rstrip("/").split("/")[-1]
    elif request.cat:
        payload = await asyncio.to_thread(movie_library_db.export_category, request.cat, request.sub)
        default_label = f"{request.cat}-{request.sub}" if request.sub else request.cat
    elif request.cats:
        pairs: List[Tuple[str, str]] = []
        for pair in [p.strip() for p in request.cats.split("|") if p.strip()]:
            if "/" in pair:
                c, s = pair.split("/", 1)
                pairs.append((c, s))
            else:
                pairs.append((pair, ""))
        payload = await asyncio.to_thread(movie_library_db.export_multi, pairs)
        default_label = f"合并导出-{len(pairs)}个分类"
    else:
        raise HTTPException(status_code=400, detail="请指定 dir（作品目录）、cat/sub（分类）或 cats（多分类合并）")
    if payload is None:
        raise HTTPException(status_code=404, detail="没有可导出的内容")

    if request.includeFiles and request.dir:
        keep = set(request.includeFiles)
        payload["files"] = [f for f in payload["files"] if f.get("path") in keep or f.get("fileName") in keep]
        payload["totalFilesCount"] = len(payload["files"])
        payload["totalSize"] = sum(int(f.get("size") or 0) for f in payload["files"])
        payload["formattedTotalSize"] = movie_library.fmt_size(payload["totalSize"])
    if not payload["files"]:
        raise HTTPException(status_code=404, detail="过滤后没有可导出的文件")

    label = "".join(ch for ch in (request.label or default_label) if ch not in '\\/:*?"<>|').strip() or "导出"
    os.makedirs(export_dir, exist_ok=True)
    fname = f"{label}-{time.strftime('%Y%m%d-%H%M%S')}.123fastlink.json"
    fpath = os.path.join(export_dir, fname)
    with open(fpath, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    size_bytes = os.path.getsize(fpath)
    logger.info(
        "影库导出：%s → %s（%d 个文件，%.1f MB）",
        label, fname, payload["totalFilesCount"], size_bytes / 1048576,
    )
    return {
        "ok": True,
        "file": fname,
        "path": export_dir,
        "totalFilesCount": payload["totalFilesCount"],
        "totalSize": payload["totalSize"],
        "formattedTotalSize": payload.get("formattedTotalSize") or movie_library.fmt_size(payload["totalSize"]),
        "sizeBytes": size_bytes,
    }


@app.post("/api/library/export/open")
async def open_library_export_dir(request: LibraryOpenDirRequest, request_obj: Request) -> Dict[str, Any]:
    """打开导出目录（文件管理器）。"""
    _guard_library_token(request_obj, request.token)
    cfg = _library_config()
    export_dir = str(request.path or "").strip() or str(cfg.get("exportDir") or "").strip() \
        or os.path.join(str(DATA_DIR), "秒传文件导出")
    # 还没导出过时目录不存在：自动创建再打开
    os.makedirs(export_dir, exist_ok=True)
    import platform
    import subprocess
    try:
        system = platform.system().lower()  # macOS 返回 "Darwin"，必须 lower
        if system == "darwin":
            subprocess.Popen(["open", export_dir])
        elif system == "windows":
            subprocess.Popen(["explorer", export_dir])
        else:
            subprocess.Popen(["xdg-open", export_dir])
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"打开目录失败：{error}")
    return {"ok": True, "path": export_dir}


class LibrarySourceRequest(BaseModel):
    name: str = ""
    token: str = ""


@app.get("/api/library/sources")
async def read_library_sources() -> Dict[str, Any]:
    return {"ok": True, "sources": movie_library_db.list_sources()}


class LibrarySourcesMergeRequest(BaseModel):
    fromNames: List[str] = Field(default_factory=list)
    toName: str = ""
    token: str = ""


@app.post("/api/library/sources/merge")
async def merge_library_sources(request: LibrarySourcesMergeRequest, request_obj: Request) -> Dict[str, Any]:
    """来源合并：把若干碎来源的作品整体改挂到目标来源名下（内容不变、只改归属），
    删除来源行、目标来源计数重算。用于收敛「一集一个 JSON」积累的碎片来源。"""
    _guard_library_token(request_obj, request.token)
    to_name = str(request.toName or "").strip()
    from_names = [str(n or "").strip() for n in request.fromNames if str(n or "").strip()]
    if not to_name or not from_names:
        raise HTTPException(status_code=400, detail="请选择要合并的来源和目标来源")
    if to_name in from_names:
        raise HTTPException(status_code=400, detail="目标来源不能同时出现在合并列表里")
    moved = await asyncio.to_thread(movie_library_db.merge_sources, from_names, to_name)
    logger.info(f"影库：来源合并 {len(from_names)} 个来源 → {to_name}（改挂 {moved} 个作品）")
    return {"ok": True, "moved": moved, "sources": await asyncio.to_thread(movie_library_db.list_sources)}


@app.post("/api/library/sources/delete")
@app.delete("/api/library/sources")
async def delete_library_source(request: LibrarySourceRequest, request_obj: Request) -> Dict[str, Any]:
    _guard_library_token(request_obj, request.token)
    name = str(request.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="请指定要删除的来源")
    if not movie_library_db.delete_source(name):
        raise HTTPException(status_code=404, detail="来源不存在")
    logger.info(f"影库：已删除来源 {name}（其作品与文件一并移除）")
    return {"ok": True}


@app.get("/api/library/status")
async def read_library_status() -> Dict[str, Any]:
    return {
        "ok": True,
        "status": movie_library_db.totals(),
        "libs": movie_library_db.list_sources(),
    }


@app.get("/api/library/categories")
async def read_library_categories(request: Request, lib: str = "", token: str = "") -> Dict[str, Any]:
    _guard_library_token(request, token)
    cats = await asyncio.to_thread(movie_library_db.categories, _split_lib_filter(lib))
    return {"ok": True, "categories": cats}


@app.get("/api/library/search")
async def search_library(
    request: Request,
    q: str = "",
    cat: str = "",
    sub: str = "",
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    lib: str = "",
    mediaType: str = "",
    genre: str = "",
    region: str = "",
    decade: int = 0,
    sort: str = "",
    language: str = "",
    status: str = "",
    resolution: str = "",
    edition: str = "",
    rating: float = 0,
    tech: str = "",
    enrich: str = "",
    token: str = "",
) -> Dict[str, Any]:
    _guard_library_token(request, token)
    total, results = await asyncio.to_thread(
        movie_library_db.search, q, page, size, cat, sub, _split_lib_filter(lib),
        mediaType, genre, region, decade, sort, language, status, resolution, edition, rating, tech, enrich,
    )
    return {"ok": True, "total": total, "page": page, "size": size, "dirs": results}


@app.get("/api/library/facets")
async def read_library_facets(
    request: Request,
    lib: str = "",
    mediaType: str = "",
    genre: str = "",
    region: str = "",
    decade: int = 0,
    q: str = "",
    language: str = "",
    status: str = "",
    resolution: str = "",
    edition: str = "",
    rating: float = 0,
    tech: str = "",
    token: str = "",
) -> Dict[str, Any]:
    """分类维度候选计数（优爱腾式交叉筛选），供前端动态渲染筛选条。"""
    _guard_library_token(request, token)
    facets = await asyncio.to_thread(
        movie_library_db.facets, mediaType, genre, region, decade, _split_lib_filter(lib), q,
        language, status, resolution, edition, rating, tech,
    )
    return {"ok": True, "facets": facets}


@app.get("/api/library/files")
async def read_library_files(request: Request, dir: str = Query(...), token: str = "") -> Dict[str, Any]:
    _guard_library_token(request, token)
    info = await asyncio.to_thread(movie_library_db.list_files, dir)
    if info is None:
        raise HTTPException(status_code=404, detail="作品不存在（可能已被删除，请重新搜索）")
    return {"ok": True, **info}


@app.get("/api/library/export")
async def export_library_json(
    request: Request,
    dir: str = "",
    cat: str = "",
    sub: str = "",
    cats: str = "",
    lib: str = "",
    mediaType: str = "",
    genre: str = "",
    region: str = "",
    decade: int = 0,
    sort: str = "",
    language: str = "",
    status: str = "",
    edition: str = "",
    rating: float = 0,
    token: str = "",
) -> Dict[str, Any]:
    _guard_library_token(request, token)
    libs = _split_lib_filter(lib)
    payload = None
    if dir:
        payload = await asyncio.to_thread(movie_library_db.export_work, dir)
    elif cat:
        payload = await asyncio.to_thread(movie_library_db.export_category, cat, sub, libs)
    elif cats:
        pairs: List[Tuple[str, str]] = []
        for pair in [p.strip() for p in cats.split("|") if p.strip()]:
            if "/" in pair:
                c, c_sub = pair.split("/", 1)
                pairs.append((c, c_sub))
            else:
                pairs.append((pair, ""))
        payload = await asyncio.to_thread(movie_library_db.export_multi, pairs, libs)
    else:
        raise HTTPException(status_code=400, detail="请指定 dir（作品目录）、cat/sub（分类）或 cats（多分类合并）")
    if payload is None:
        raise HTTPException(status_code=404, detail="没有可导出的内容")
    return {"ok": True, "library": payload}


@app.post("/api/library/transfer")
async def start_library_transfer(request: LibraryTransferRequest, request_obj: Request) -> Dict[str, Any]:
    _guard_library_token(request_obj, request.token)
    dirs = [d.strip() for d in (request.dirs or []) if d.strip()]
    if not dirs:
        raise HTTPException(status_code=400, detail="请选择要转存的作品")
    if len(dirs) > 50:
        raise HTTPException(status_code=400, detail="一次最多转存 50 个作品，分类大包请用导出 JSON 后分批转存")
    client = await _authorized_pan123_client()
    cfg = _library_config()
    works = await asyncio.to_thread(
        movie_library_db.transfer_files, dirs, request.includeFiles or None,
    )
    if not works:
        raise HTTPException(status_code=404, detail="所选作品没有可转存的文件（可能已被删除，请重新搜索）")
    label = dirs[0] if len(dirs) == 1 else f"{len(dirs)} 个作品"
    tid = library_transfer.transfer_manager.start_task(
        client, works, request.targetPath, request.targetDirId or "0",
        cfg["transferIntervalMs"], label,
        concurrency=cfg.get("transferConcurrency", 5),
    )
    library_transfer.transfer_manager.prune()
    logger.info(f"影库转存：已创建转存任务 {tid}（{label} → {request.targetPath or '目录 ' + str(request.targetDirId or '0')}）")
    return {"ok": True, "taskId": tid, "workCount": len(works),
            "fileCount": sum(len(w["files"]) for w in works)}


@app.get("/api/library/transfer/task")
async def read_library_transfer_task(
    request: Request, taskId: str = Query(...), token: str = "",
) -> Dict[str, Any]:
    _guard_library_token(request, token)
    task = library_transfer.transfer_manager.get_task(taskId)
    if task is None:
        raise HTTPException(status_code=404, detail="转存任务不存在或已过期")
    return {"ok": True, "task": task}


@app.post("/api/library/transfer/cancel")
async def cancel_library_transfer_task(request: LibraryTransferTaskRequest, request_obj: Request) -> Dict[str, Any]:
    _guard_library_token(request_obj, request.token)
    if not library_transfer.transfer_manager.request_cancel(request.taskId):
        raise HTTPException(status_code=400, detail="任务不存在或已结束")
    return {"ok": True}


# ===== 影库播放：海报墙点播 → 本地播放器 + 播放记录 + 看完移回收站 =====


class LibraryPlayStartRequest(BaseModel):
    dir: str = ""
    season: int = 0
    episode: int = 0
    filePath: str = ""
    resume: bool = False
    token: str = ""


class LibraryProgressMarkRequest(BaseModel):
    dir: str = ""
    filePath: str = ""
    watched: bool = True
    token: str = ""


class LibraryProgressMarkUntilRequest(BaseModel):
    dir: str = ""
    season: int = 0
    episode: int = 0
    token: str = ""


class LibraryWorksDeleteRequest(BaseModel):
    dirs: List[str] = Field(default_factory=list)
    token: str = ""


class LibraryCategoryDeleteRequest(BaseModel):
    cat: str = ""
    sub: str = ""
    token: str = ""


class LibraryBackupImportRequest(BaseModel):
    path: str = ""
    token: str = ""


@app.post("/api/library/play/start")
async def start_library_play(request: LibraryPlayStartRequest, request_obj: Request) -> Dict[str, Any]:
    """海报墙点播：把当季文件转存进网盘播放缓存目录，生成 m3u 交给本地播放器。"""
    _guard_library_token(request_obj, request.token)
    dir_name = str(request.dir or "").strip()
    if not dir_name:
        raise HTTPException(status_code=400, detail="缺少作品目录")
    try:
        await _authorized_pan123_client()
    except Exception as error:
        raise HTTPException(
            status_code=400,
            detail=f"123 网盘还没授权，暂时不能播放：请到「设置 → 123 网盘授权」完成登录（{error}）",
        )
    # 播放列表地址必须用 127.0.0.1：管理页若从 localhost 打开，request.base_url 会是
    # http://localhost:…，播放器解析 localhost 优先走 IPv6(::1)，而后端只监听 127.0.0.1，
    # 播放器连接被拒（服务端无任何请求日志）。端口取真实请求的 Host 头。
    host_header = str(request_obj.headers.get("host") or "")
    port = host_header.rpartition(":")[2] if ":" in host_header else ""
    if not port.isdigit():
        port = str(os.environ.get("CLOUD123_PORT") or "8000")
    base_url = f"http://127.0.0.1:{port}"
    try:
        result = await playback_service.start_play(
            dir_name, request.season or None, request.episode or None,
            str(request.filePath or "").strip(), bool(request.resume), base_url,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    return {"ok": True, **result}


@app.get("/api/library/play/structure")
async def read_library_play_structure(request: Request, dir: str = Query(...), token: str = "") -> Dict[str, Any]:
    """作品的可播放结构：剧集按季分组的集列表（含已看/断点/备选版本），电影为单条目。"""
    _guard_library_token(request, token)
    info = await asyncio.to_thread(movie_library_db.list_files, dir)
    if info is None:
        raise HTTPException(status_code=404, detail="作品不存在（可能已被删除，请重新搜索）")
    ordered = movie_library.order_play_items(info.get("files") or [])
    records = await asyncio.to_thread(movie_library_db.list_playback, dir)
    by_path = {str(r.get("filePath") or ""): r for r in records}

    def entry_out(entry: Dict[str, Any]) -> Dict[str, Any]:
        f = entry.get("file") or {}
        record = by_path.get(str(f.get("path") or "")) or by_path.get(str(f.get("fileName") or "")) or {}
        return {
            "season": int(entry.get("season") or 0),
            "episode": int(entry.get("episode") or 0),
            "fileName": str(f.get("fileName") or ""),
            "path": str(f.get("path") or ""),
            "size": int(f.get("size") or 0),
            "watched": bool(record.get("watched")),
            "positionSec": round(float(record.get("positionSec") or 0), 1),
            "durationSec": round(float(record.get("durationSec") or 0), 1),
            "alternates": [
                {"fileName": str(a.get("fileName") or ""), "path": str(a.get("path") or ""),
                 "size": int(a.get("size") or 0)}
                for a in (entry.get("alternates") or [])
            ],
        }

    seasons_out = [
        {"season": season, "episodes": [entry_out(e) for e in episodes]}
        for season, episodes in sorted((ordered.get("seasons") or {}).items())
    ]
    standalone = entry_out({"season": 0, "episode": 0, "file": ordered.get("standalone"), "alternates": []}) \
        if ordered.get("standalone") else None
    # 细粒度技术属性（对齐油猴脚本整理识别：DV/HDR/编码/帧率/地区版…），详情 chips 展示
    tech = await asyncio.to_thread(
        movie_library.infer_technical_detailed,
        [str(f.get("fileName") or "") for f in (info.get("files") or []) if isinstance(f, dict) and f.get("isVideo")],
    )
    return {
        "ok": True,
        "isSeries": bool(ordered.get("isSeries")),
        "title": info.get("title") or "",
        "tmdbId": info.get("tmdbId"),
        "seasons": seasons_out,
        "standalone": standalone,
        "tech": tech,
        "active": playback_service.active_for(dir),
    }


# 播放器拉播放列表/直链：会话 id 本身就是凭证（128 位随机、后端默认只监听本机）。
# 播放器发不了自定义 header，这两个接口不走影库令牌门卫。
@app.get("/api/library/play/{session_id}/playlist.m3u")
async def library_play_playlist(session_id: str) -> Response:
    text = playback_service.playlist_m3u(session_id)
    if text is None:
        logger.warning("影库播放：播放器拉播放列表失败（会话 %s 不存在或已过期）", session_id[:8])
        raise HTTPException(status_code=404, detail="播放会话不存在或已过期")
    logger.info("影库播放：播放器已拉取播放列表（会话 %s，%d 个条目）", session_id[:8], text.count("#EXTINF"))
    return Response(content=text, media_type="audio/x-mpegurl")


@app.get("/api/library/play/{session_id}/{index}")
async def library_play_redirect(session_id: str, index: int) -> RedirectResponse:
    """每一集开播时按需取 123 直链并 302（直链 55 秒缓存，不怕过期）。"""
    try:
        url = await playback_service.resolve_item(session_id, index)
    except ValueError as error:
        logger.warning("影库播放：播放器拉第 %s 项失败：%s", index, error)
        raise HTTPException(status_code=404, detail=str(error))
    return RedirectResponse(url, status_code=302)


@app.get("/api/library/progress")
async def read_library_progress(request: Request, dir: str = Query(...), token: str = "") -> Dict[str, Any]:
    """作品播放记录（断点/已看）与正在播放的会话信息。"""
    _guard_library_token(request, token)
    payload = await playback_service.progress_payload(dir)
    return {"ok": True, **payload}


@app.post("/api/library/progress/mark")
async def mark_library_progress(request: LibraryProgressMarkRequest, request_obj: Request) -> Dict[str, Any]:
    """手动标记已看/未看；标已看同样会把网盘里的文件移入回收站。"""
    _guard_library_token(request_obj, request.token)
    try:
        await playback_service.mark_watched(request.dir, request.filePath, request.watched)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    return {"ok": True}


@app.post("/api/library/progress/mark-until")
async def mark_library_progress_until(request: LibraryProgressMarkUntilRequest, request_obj: Request) -> Dict[str, Any]:
    """「看到第 N 集」一键标记：该季 1..N 标已看、之后标未看；新标已看的文件照常移回收站。"""
    _guard_library_token(request_obj, request.token)
    try:
        result = await playback_service.mark_watched_until(request.dir, request.season, request.episode)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    return {"ok": True, **result}


@app.get("/api/library/progress/summary")
async def read_library_progress_summary(request: Request, dirs: str = Query(""), token: str = "") -> Dict[str, Any]:
    """海报墙角标的批量播放摘要（dirs 用 | 分隔，最多 100 个）。"""
    _guard_library_token(request, token)
    dir_list = [d for d in str(dirs or "").split("|") if d][:100]
    summaries = await asyncio.to_thread(movie_library_db.playback_summaries, dir_list)
    return {"ok": True, "summaries": summaries}


@app.get("/api/library/progress/continue")
async def read_library_progress_continue(request: Request, limit: int = 12, token: str = "") -> Dict[str, Any]:
    """「继续观看」栏：最近播放过的作品（附播放摘要）。"""
    _guard_library_token(request, token)
    limit = max(1, min(24, int(limit or 12)))
    items = await asyncio.to_thread(movie_library_db.latest_playback_works, limit)
    summaries = await asyncio.to_thread(movie_library_db.playback_summaries, [i["dir"] for i in items])
    for item in items:
        item["summary"] = summaries.get(item["dir"]) or {}
    return {"ok": True, "items": items}


# ===== 影库删除与备份恢复：删除只在海报墙管理模式做（按来源删的入口已取消） =====


@app.post("/api/library/works/delete")
async def delete_library_works(request: LibraryWorksDeleteRequest, request_obj: Request) -> Dict[str, Any]:
    """海报墙多选删除作品（连同文件与播放记录级联，只动本地数据库不动网盘）。"""
    _guard_library_token(request_obj, request.token)
    dirs = [str(d or "").strip() for d in (request.dirs or []) if str(d or "").strip()]
    if not dirs:
        raise HTTPException(status_code=400, detail="请先勾选要删除的作品")
    if len(dirs) > 200:
        raise HTTPException(status_code=400, detail="一次最多删除 200 个作品，请分批操作")
    result = await asyncio.to_thread(movie_library_db.delete_works, dirs)
    logger.info(
        "影库删除：%d 个作品、%d 个文件、%d 条播放记录已从数据库移除",
        result["works"], result["files"], result["playback"],
    )
    return {"ok": True, **result}


@app.post("/api/library/category/delete")
async def delete_library_category(request: LibraryCategoryDeleteRequest, request_obj: Request) -> Dict[str, Any]:
    """删除整个分类（cat 或 cat/sub）下的全部作品。"""
    _guard_library_token(request_obj, request.token)
    try:
        result = await asyncio.to_thread(
            movie_library_db.delete_category, request.cat, request.sub,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    if not result["works"]:
        raise HTTPException(status_code=404, detail="这个分类下没有作品")
    logger.info(
        "影库删除分类「%s%s」：%d 个作品、%d 个文件、%d 条播放记录已移除",
        request.cat, f"/{request.sub}" if request.sub else "", result["works"], result["files"], result["playback"],
    )
    return {"ok": True, **result}


@app.post("/api/library/backup/export")
async def export_library_backup(request: LibraryTokenRequest, request_obj: Request) -> Dict[str, Any]:
    """导出影库数据库备份（作品 + 文件 + 播放记录 + TMDB 整理结果，一个独立 sqlite 文件）。"""
    _guard_library_token(request_obj, request.token)
    cfg = _library_config()
    export_dir = str(cfg.get("exportDir") or "").strip() or os.path.join(str(DATA_DIR), "秒传文件导出")
    os.makedirs(export_dir, exist_ok=True)
    fname = f"影库备份-{time.strftime('%Y%m%d-%H%M%S')}.db"
    fpath = os.path.join(export_dir, fname)
    try:
        counts = await asyncio.to_thread(movie_library_db.export_backup, fpath)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    size_bytes = os.path.getsize(fpath)
    logger.info(
        "影库备份：已导出 %s（%d 个作品、%d 个文件、%d 条播放记录，%.1f MB）",
        fname, counts.get("library_works", 0), counts.get("library_work_files", 0),
        counts.get("library_playback", 0), size_bytes / 1048576,
    )
    return {
        "ok": True,
        "file": fname,
        "path": export_dir,
        "sizeBytes": size_bytes,
        "works": counts.get("library_works", 0),
        "files": counts.get("library_work_files", 0),
        "playback": counts.get("library_playback", 0),
    }


@app.post("/api/library/backup/import")
async def import_library_backup(request: LibraryBackupImportRequest, request_obj: Request) -> Dict[str, Any]:
    """从备份文件恢复：已存在的作品跳过（保留先入库的），播放记录保留较新的一条。"""
    _guard_library_token(request_obj, request.token)
    src = str(request.path or "").strip()
    if not src:
        raise HTTPException(status_code=400, detail="请先选择备份文件")
    try:
        result = await asyncio.to_thread(movie_library_db.import_backup, src)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    logger.info(
        "影库恢复：从备份导入 %d 个作品（跳过已存在 %d 个）、%d 个文件、%d 条播放记录",
        result.get("library_works", 0), result.get("library_works_skipped", 0),
        result.get("library_work_files", 0), result.get("library_playback", 0),
    )
    return {
        "ok": True,
        "works": result.get("library_works", 0),
        "worksSkipped": result.get("library_works_skipped", 0),
        "files": result.get("library_work_files", 0),
        "playback": result.get("library_playback", 0),
        "sources": result.get("library_sources", 0),
    }


@app.post("/api/transfer/kick")
async def kick_transfer_queue() -> Dict[str, Any]:
    transfer_service.kick()
    return {"ok": True}


@app.get("/api/transfer/account-cooldowns")
async def read_transfer_account_cooldowns() -> Dict[str, Any]:
    return {
        "ok": True,
        "accounts": transfer_service.account_cooldown_snapshot(),
        "cooldownMinutes": round(PAN115_ACCOUNT_COOLDOWN_MS / 60000),
    }


@app.delete("/api/transfer/account-cooldowns")
async def clear_transfer_account_cooldowns() -> Dict[str, Any]:
    names = transfer_service.clear_account_cooldowns()
    return {"ok": True, "cleared": len(names), "accounts": names}


@app.post("/api/transfer/tasks/{task_id}/requeue")
async def requeue_transfer_task(task_id: str) -> Dict[str, Any]:
    try:
        task = await transfer_service.requeue_task(task_id)
    except Exception as error:
        raise HTTPException(status_code=400, detail=str(error))
    return {"ok": True, "task": task}


@app.delete("/api/transfer/tasks/{task_id}")
async def delete_transfer_task(task_id: str) -> Dict[str, Any]:
    try:
        await transfer_service.delete_task(task_id)
    except Exception as error:
        raise HTTPException(status_code=400, detail=str(error))
    return {"ok": True}


@app.get("/api/transfer/offline")
async def read_transfer_offline_tasks() -> Dict[str, Any]:
    try:
        client = await transfer_service.create_status_pan123_client()
        return {"ok": True, "tasks": await client.list_offline_tasks(), "canDelete": False}
    except Exception as error:
        raise HTTPException(status_code=400, detail=str(error))


@app.delete("/api/transfer/offline/{task_id}")
async def delete_transfer_offline_task(task_id: int) -> Dict[str, Any]:
    try:
        client = await transfer_service.create_status_pan123_client()
        await client.delete_offline_tasks([task_id])
    except Exception as error:
        raise HTTPException(status_code=400, detail=str(error))
    return {"ok": True}


@app.delete("/api/transfer/offline/completed")
async def delete_completed_transfer_offline_tasks() -> Dict[str, Any]:
    return {"ok": True, "deleted": 0, "message": "123 OpenAPI 暂不支持列出并删除已完成离线任务"}



# ===== 臻影（zy4k.com）会员投稿 =====


class ZyConfigRequest(BaseModel):
    points: Optional[int] = None
    extraNote: Optional[str] = None
    finished: Optional[bool] = None
    semiAuto: Optional[bool] = None
    cookie: Optional[str] = None


class ZySessionRefreshRequest(BaseModel):
    cookie: Optional[str] = None


class ZyPrepareRequest(BaseModel):
    url: str = ""
    code: str = ""


class ZySubmitRequest(BaseModel):
    draft: Dict[str, Any] = Field(default_factory=dict)
    film: Dict[str, Any] = Field(default_factory=dict)
    editPostId: int = 0


class ZyBatchRequest(BaseModel):
    text: str = ""
    links: Optional[List[Dict[str, Any]]] = None


def _raise_zy_error(error: Exception) -> None:
    if isinstance(error, ZyBatchBusy):
        raise HTTPException(status_code=409, detail=error.message)
    if isinstance(error, ZyLoginRequired):
        raise HTTPException(status_code=401, detail={"message": error.message, "code": "login_required"})
    if isinstance(error, ZyRequestError):
        code = str(getattr(error, "code", "") or "") or ("login_required" if error.status == 401 else "")
        detail: Any = {"message": error.message, "code": code} if code else error.message
        raise HTTPException(status_code=error.status, detail=detail)
    if isinstance(error, ZyDraftBlocked):
        raise HTTPException(status_code=400, detail=error.message)
    if isinstance(error, ZyDraftError):
        raise HTTPException(status_code=400, detail=error.message)
    if isinstance(error, ZyApiError):
        if error.session_expired:
            raise HTTPException(
                status_code=401,
                detail={"message": error.message, "code": "session_expired"},
            )
        if error.email_required:
            raise HTTPException(
                status_code=403,
                detail={"message": error.message, "code": "email_required"},
            )
        raise HTTPException(status_code=400 if error.code == 400 else 502, detail=error.message)
    raise HTTPException(status_code=500, detail=str(error) or "臻影投稿失败")


@app.get("/api/zy/config")
async def read_zy_config() -> Dict[str, Any]:
    return {"ok": True, **zy_service.config_payload()}


@app.put("/api/zy/config")
async def write_zy_config(request: ZyConfigRequest) -> Dict[str, Any]:
    patch = request.model_dump(exclude_unset=True)
    zy_service.write_config(patch)
    return {"ok": True, **zy_service.config_payload()}


@app.post("/api/zy/session/refresh")
async def refresh_zy_session(request: ZySessionRefreshRequest) -> Dict[str, Any]:
    try:
        if request.cookie is not None:
            zy_service.write_config({"cookie": request.cookie})
        result = await zy_service.refresh_session()
    except ZyRequestError as error:
        _raise_zy_error(error)
    except Exception as error:
        _raise_zy_error(error)
    return {"ok": True, **result, "session": zy_service.session_info()}


@app.post("/api/zy/prepare")
async def prepare_zy_submission(request: ZyPrepareRequest) -> Dict[str, Any]:
    try:
        result = await zy_service.prepare(request.url, request.code)
    except Exception as error:
        _raise_zy_error(error)
    return {"ok": True, **result}


@app.post("/api/zy/submit")
async def submit_zy_submission(request: ZySubmitRequest) -> Dict[str, Any]:
    try:
        result = await zy_service.submit(request.draft, request.film, int(request.editPostId or 0))
    except Exception as error:
        _raise_zy_error(error)
    return {"ok": True, "result": result, "session": zy_service.session_info()}


@app.post("/api/zy/batch")
async def start_zy_batch(request: ZyBatchRequest) -> Dict[str, Any]:
    try:
        job = await zy_service.start_batch(request.text, request.links)
    except Exception as error:
        _raise_zy_error(error)
    return {"ok": True, "job": job}


@app.get("/api/zy/batch/current")
async def read_zy_batch_current() -> Dict[str, Any]:
    return {"ok": True, "job": zy_service.get_current_batch()}


@app.get("/api/zy/batch/{job_id}")
async def read_zy_batch(job_id: str) -> Dict[str, Any]:
    job = zy_service.get_batch(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="批量任务不存在或已过期")
    return {"ok": True, "job": job}


@app.post("/api/zy/batch/{job_id}/cancel")
async def cancel_zy_batch(job_id: str) -> Dict[str, Any]:
    try:
        job = zy_service.cancel_batch(job_id)
    except Exception as error:
        _raise_zy_error(error)
    return {"ok": True, "job": job}


PROFILE_TTL_SECONDS = 12 * 3600


def _looks_like_login_expired(message: str) -> bool:
    lowered = message.lower()
    return (
        "expired" in lowered
        or "过期" in message
        or "失效" in message
        or "请登录" in message
        or "授权" in message
        or "unauthorized" in lowered
    )


async def session_payload(refresh_profile: bool = False) -> Dict[str, Any]:
    """123 授权会话状态：refresh token 在即视为已授权，资料用 OpenAPI 抓取并缓存。"""
    session = store.read_session()
    if not session or not session.get("refreshToken"):
        return {"backend": True, "authenticated": False, "user": "", "updatedAt": "", "profile": None, "loginExpired": False}
    profile = session.get("profile")
    login_expired = bool(session.get("loginExpired"))
    fetched_at = profile.get("fetchedAt") if isinstance(profile, dict) and isinstance(profile.get("fetchedAt"), (int, float)) else 0.0
    if not isinstance(profile, dict) or not profile or (refresh_profile and time.time() - float(fetched_at) > PROFILE_TTL_SECONDS):
        fresh = await load_open_profile()
        if fresh.get("uid"):
            fresh["fetchedAt"] = time.time()
            profile = fresh
            login_expired = False
            store.merge_session({"profile": profile, "loginExpired": False})
        elif not isinstance(profile, dict) or not profile:
            profile = fresh
            login_expired = True
            store.merge_session({"profile": None, "loginExpired": True})
        else:
            # 刷新失败（多为授权失效）：保留旧缓存，把状态暴露给前端提示重新授权
            login_expired = _looks_like_login_expired(str(fresh.get("fetchError") or ""))
            store.merge_session({"loginExpired": login_expired})
    return {
        "backend": True,
        "authenticated": True,
        "user": str(session.get("user") or ""),
        "updatedAt": str(session.get("updatedAt") or ""),
        "profile": profile if isinstance(profile, dict) else None,
        "loginExpired": login_expired,
    }


async def load_open_profile() -> Dict[str, Any]:
    """用 OpenAPI 抓取账号资料；失败时返回带 fetchError 的占位（由上层判定登录过期）。"""
    try:
        client = await transfer_service.create_status_pan123_client()
        profile = await client.get_open_user_info()
        profile["fetchedAt"] = time.time()
        return profile
    except Exception as error:
        return {
            "uid": None,
            "nickname": "",
            "headImage": "",
            "passport": "",
            "mail": "",
            "spaceUsed": None,
            "spacePermanent": None,
            "spaceTemp": None,
            "spaceTempExpr": "",
            "vip": None,
            "directTraffic": None,
            "isHideUID": None,
            "httpsCount": None,
            "fetchError": str(error),
        }


async def current_pan123_uid() -> int:
    """当前授权账号的 123 UID（分享归属判断用）；未授权或资料抓取失败返回 0。"""
    session = store.read_session()
    if not session or not session.get("refreshToken"):
        return 0
    profile = session.get("profile") if isinstance(session.get("profile"), dict) else {}
    uid = safe_int(profile.get("uid"))
    if uid:
        return uid
    try:
        client = await transfer_service.create_status_pan123_client()
        fresh = await client.get_open_user_info()
        store.merge_session({"profile": fresh, "loginExpired": False})
        return safe_int(fresh.get("uid"))
    except Exception as error:
        logger.warning(f"获取 123 账号 UID 失败：{error}")
        return 0


def normalize_transfer_config(config: Dict[str, Any]) -> Dict[str, Any]:
    raw = config.get("transfer") if isinstance(config.get("transfer"), dict) else config
    pan115_cookies = raw.get("pan115Cookies") if isinstance(raw.get("pan115Cookies"), list) else []
    pan115_cookies = [str(item or "").strip() for item in pan115_cookies if str(item or "").strip()]
    pan115_cookie = str(raw.get("pan115Cookie") or "\n".join(pan115_cookies) or "").strip()
    if pan115_cookie and not pan115_cookies:
        pan115_cookies = [line.strip() for line in re.split(r"\n\s*\n|[\r\n]+", pan115_cookie) if line.strip()]
    return {
        "enabled": bool(raw.get("enabled")),
        "pan115Cookie": "\n".join(pan115_cookies) if pan115_cookies else pan115_cookie,
        "pan115Cookies": pan115_cookies,
        "targetDirId": str(raw.get("targetDirId") or "0").strip() or "0",
        "localPath115": str(raw.get("localPath115") or raw.get("path115") or raw.get("path_115") or "").strip(),
        "pan115TargetCid": str(raw.get("pan115TargetCid") or "0").strip() or "0",
        "pan123OauthApi": str(raw.get("pan123OauthApi") or "").strip(),
        "excludeSuffix": str(raw.get("excludeSuffix") or raw.get("exclude_suffix") or "").strip(),
        "excludeCid": str(raw.get("excludeCid") or raw.get("exclude_cid") or "").strip(),
        "delete115AfterSuccess": bool(raw.get("delete115AfterSuccess") or raw.get("delete_115")),
        "concurrency": clamp_int(raw.get("concurrency"), 1, 5, 5),
        "pauseEnabled": raw.get("pauseEnabled") is not False,
        "pauseTimeZone": str(raw.get("pauseTimeZone") or "Asia/Shanghai").strip() or "Asia/Shanghai",
        "pauseStartHour": clamp_int(raw.get("pauseStartHour"), 0, 23, 18),
        "pauseEndHour": clamp_int(raw.get("pauseEndHour"), 0, 23, 1),
        "downloadMinIntervalMs": clamp_int(raw.get("downloadMinIntervalMs"), 0, 60000, 2500),
        "downloadMaxAttempts": clamp_int(raw.get("downloadMaxAttempts"), 1, 20, 5),
        "downloadRetryBaseMs": clamp_int(raw.get("downloadRetryBaseMs"), 1000, 120000, 8000),
        "offlinePollMs": clamp_int(raw.get("offlinePollMs"), 3000, 120000, 15000),
        "offlineMaxPolls": clamp_int(raw.get("offlineMaxPolls"), 1, 1000, 240),
        "progressNotifyIntervalMs": clamp_int(raw.get("progressNotifyIntervalMs"), 0, 600000, 60000),
    }


def safe_int(value: Any) -> int:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def clamp_int(value: Any, minimum: int, maximum: int, fallback: int) -> int:
    try:
        number = int(float(str(value).strip()))
    except (TypeError, ValueError):
        number = fallback
    return max(minimum, min(maximum, number))


if ADMIN_WEB_DIR.exists():
    app.mount("/admin/assets", _StrictStaticFiles(directory=str(ADMIN_WEB_DIR / "assets")), name="admin-assets")

    def admin_index_response() -> FileResponse:
        # The HTML shell keeps the Vite asset manifest.  Telegram's in-app
        # browser otherwise holds on to an old shell and keeps loading old
        # JavaScript after a deployment, which looks like a successful save
        # disappearing after a refresh.  Assets themselves remain hashed and
        # may be cached normally.
        return FileResponse(
            str(ADMIN_WEB_DIR / "index.html"),
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )

    @app.get("/")
    async def admin_index() -> FileResponse:
        return admin_index_response()

    @app.get("/admin")
    async def admin_page() -> FileResponse:
        return admin_index_response()

    @app.get("/admin/{page_path:path}")
    async def admin_nested_page(page_path: str) -> FileResponse:
        return admin_index_response()
