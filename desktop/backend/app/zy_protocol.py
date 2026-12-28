"""臻影（zy4k.com）会员投稿协议纯逻辑（无网络、无 IO）。

移植自 APP 的 `model/ZySubmitProtocol.ets`，口径以 2026-12-21 版《会员投稿详细API》为准：
- 数组字段按 `key[]` 重复传；枚举值逐字对齐（含「 / 」两侧空格）。
- `member_submit` 必须带 `url`；`douban_id` / `tmdb_id` 二选一；`edit_post_id` 仅编辑模式带。
- `member_submit_probe` 只认 `found` + `post_id`，`link` 有就取、没有按站点规则 `?p=<id>` 拼。
- `pan_guess` 响应按多别名宽容解析，只接受能映射到文档枚举的值，映射不上的原样丢弃；
  一条原始值都没映射上时标记 `unmapped`，调用方据此决定是否改用更慢的 `pan_guess_files`。
- nonce 失效 403 从投稿页 HTML 的 `ZY_THEME.nonce` 重新取，只重试一次。
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import quote


# ===== 站点与请求参数 =====
ZY4K_SITE = "https://www.zy4k.com"
ZY4K_SUBMIT_PAGE = "https://www.zy4k.com/member/submit/"
ZY4K_MEMBER_PAGE = "https://www.zy4k.com/member/"
ZY4K_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
ZY4K_CALL_TIMEOUT_MS = 20000
ZY_GUESS_TIMEOUT_MS = 4000
ZY_GUESS_FILES_TIMEOUT_MS = 8000
ZY_SITE_DETAIL_CONCURRENCY = 4
ZY4K_DEFAULT_POINTS = 2
ZY_PREFETCH_CONCURRENCY = 3
ZY_BATCH_CONCURRENCY = 2
ZY_BATCH_SUBMIT_GAP_MS = 300

ZY_GUESS_CACHE_TTL_MS = 10 * 60 * 1000
ZY_PROBE_CACHE_TTL_MS = 60 * 1000
ZY_SEARCH_CACHE_TTL_MS = 5 * 60 * 1000

ZY_POINTS_MIN = 0
ZY_POINTS_MAX = 10
ZY_EXTRA_NOTE_MAX_LENGTH = 120

# ===== 站点投稿表单固定选项（逐字一致） =====
ZY_RESOLUTION_OPTIONS: List[str] = [
    "480P", "720P", "1080P", "2K", "4K", "4K HDR", "4K DoVi", "8K",
]
ZY_CHANNEL_OPTIONS: List[str] = [
    "蓝光原盘 / ISO", "蓝光原盘 / REMUX", "BDRip / BluRayEncode", "HDTV / HDTVRip", "WEB-DL / WEBRip",
]
ZY_SUB_LANG_OPTIONS: List[str] = [
    "生肉", "简中", "繁中", "简英双语", "繁英双语", "简日双语", "繁日双语", "简韩双语", "繁韩双语",
]
ZY_SUB_TYPE_OPTIONS: List[str] = ["内嵌", "外挂", "内封"]
# 提交表单的三档；`链接失效` 是文档兼容值，只在编辑旧数据或站点猜测时出现。
ZY_STATUS_OPTIONS: List[str] = ["连载中", "已完结", "疑似失效"]
ZY_STATUS_ALL: List[str] = ["已完结", "连载中", "链接失效", "疑似失效"]

# 投稿仅支持文件夹（单文件没有目录名可识别 TMDB ID）；单条与批量共用同一文案。
ZY_FOLDER_ONLY_MESSAGE = "只支持投稿文件夹"


def zy_text_of(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def zy_number_of(value: Any) -> float:
    if value is None:
        return 0
    if isinstance(value, bool):
        return 1 if value else 0
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed == parsed and parsed not in (float("inf"), float("-inf")) else 0


def _zy_int(value: Any) -> int:
    number = zy_number_of(value)
    return int(number) if number == int(number) else 0


def _zy_bool(value: Any) -> bool:
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("", "0", "false", "no", "off"):
            return False
        return True
    return bool(value)


def parse_film_search_items(items: Any) -> List[Dict[str, Any]]:
    """film_search 候选解析：`in_site>0` 或 `match=site` 都算站内已有；`auto=1` 唯一匹配。"""
    candidates: List[Dict[str, Any]] = []
    if not isinstance(items, list):
        return candidates
    for item in items:
        if not isinstance(item, dict):
            continue
        aka = item.get("aka")
        if not isinstance(aka, list):
            aka = []
        in_site_id = _zy_int(item.get("in_site"))
        matched_alias_raw = item.get("matched_alias")
        if isinstance(matched_alias_raw, str) and matched_alias_raw:
            matched_alias = matched_alias_raw
        else:
            matched_alias = " / ".join(str(part) for part in aka)
        candidates.append({
            "doubanId": zy_text_of(item.get("id")),
            "tmdbId": zy_text_of(item.get("tmdb_id")),
            "source": str(item.get("source") or ""),
            "title": zy_text_of(item.get("title")),
            "year": zy_text_of(item.get("year")),
            "kind": str(item.get("kind") or ""),
            "rating": zy_text_of(item.get("rating")),
            "votes": zy_text_of(item.get("votes")),
            "url": str(item.get("url") or ""),
            "pic": str(item.get("pic") or ""),
            "inSite": in_site_id > 0 or item.get("match") == "site",
            "inSiteId": in_site_id,
            "auto": zy_number_of(item.get("auto")) > 0,
            "matchedAlias": matched_alias,
        })
    return candidates


def build_submit_fields(draft: Dict[str, Any], film: Dict[str, Any], edit_post_id: int = 0) -> List[Tuple[str, str]]:
    """`member_submit` 的字段组装（顺序与站点表单一致；数组字段用 `key[]` 重复）。"""
    fields: List[Tuple[str, str]] = []

    def put(name: str, value: Any) -> None:
        fields.append((name, zy_text_of(value) if not isinstance(value, str) else value))

    put("url", draft.get("shareUrl", ""))
    if edit_post_id > 0:
        put("edit_post_id", f"{edit_post_id}")
    put("code", draft.get("code", ""))
    put("size", draft.get("size", ""))
    points = _zy_int(draft.get("points"))
    put("points", f"{points}")
    status = zy_text_of(draft.get("status"))
    if not status:
        status = "连载中"
    put("status", status)
    kind = draft.get("kind")
    put("status_fallback", ("连载中" if status == "已完结" else status) if kind == "tv" else "已完结")
    put("film_keyword", draft.get("keyword", ""))
    if zy_text_of(film.get("tmdbId")):
        put("tmdb_id", film.get("tmdbId"))
    else:
        put("douban_id", film.get("doubanId", ""))
    # 候选资料跟着 ID 一起提交：TMDb 电影与剧集是两套编号，只给数字 ID 时服务端可能补成另一种类型。
    in_site_id = _zy_int(film.get("inSiteId"))
    if in_site_id > 0:
        put("film_target", f"{in_site_id}")
    put("film_title", film.get("title", ""))
    put("film_year", film.get("year", ""))
    put("film_kind", film.get("kind", ""))
    put("film_rating", film.get("rating", ""))
    put("film_votes", film.get("votes", ""))
    put("film_url", film.get("url", ""))
    for value in draft.get("resolution") or []:
        put("resolution[]", value)
    for value in draft.get("channel") or []:
        put("channel[]", value)
    for value in draft.get("subLang") or []:
        put("sub_lang[]", value)
    for value in draft.get("subType") or []:
        put("sub_type[]", value)
    put("note", draft.get("note", ""))
    rejected = draft.get("rejected")
    if rejected is not None:
        put("zy_rejected", json.dumps(rejected, ensure_ascii=False, separators=(",", ":")))
    return fields


def _js_encode_uri_component(value: str) -> str:
    # encodeURIComponent 不转义 !'()*，其余与 quote(safe='-_.~') 一致。
    return quote(str(value), safe="-_.!~*'()")


def encode_zy_form(action: str, nonce: str, fields: Sequence[Tuple[str, str]]) -> str:
    """表单主体编码：action + nonce 置前，字段按出现顺序 urlencode 并用 `&` 连接。"""
    pairs = [
        f"action={_js_encode_uri_component(action)}",
        f"nonce={_js_encode_uri_component(nonce)}",
    ]
    for name, value in fields:
        pairs.append(f"{_js_encode_uri_component(name)}={_js_encode_uri_component(value)}")
    return "&".join(pairs)


def parse_zy_probe(data: Dict[str, Any], site_base: str) -> Dict[str, Any]:
    """`member_submit_probe` 响应解析：`found` 为真或 `post_id>0` 即视为已投过。"""
    post_id = _zy_int(data.get("post_id"))
    found = _zy_bool(data.get("found")) or post_id > 0
    if not found or post_id <= 0:
        return {"postId": 0, "link": ""}
    raw_link = data.get("link")
    link = raw_link.strip() if isinstance(raw_link, str) and raw_link.strip() else f"{site_base}/?p={post_id}"
    return {"postId": post_id, "link": link}


def parse_submit_result(data: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "message": zy_text_of(data.get("message")),
        "id": _zy_int(data.get("id")),
        "link": zy_text_of(data.get("link")),
        "film": zy_text_of(data.get("film")),
        "created": _zy_bool(data.get("created")),
        "updated": _zy_bool(data.get("updated")),
        "reward": _zy_int(data.get("reward")),
    }


def _guess_tokens(value: Any) -> List[str]:
    """把字符串 / 数字 / 数组字段归一成去重后的候选列表（逗号、顿号、竖线分隔，不按 `/` 拆：枚举自带 ` / `）。"""
    if value is None:
        return []
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return [str(value)]
    raw: Sequence[Any] = value if isinstance(value, list) else [value]
    tokens: List[str] = []
    for item in raw:
        for part in re.split(r"[,，、|]", str(item)):
            trimmed = part.strip()
            if trimmed and trimmed not in tokens:
                tokens.append(trimmed)
    return tokens


def normalize_zy_resolution(value: str) -> str:
    upper = re.sub(r"\s+", " ", str(value or "").strip().upper())
    for option in ZY_RESOLUTION_OPTIONS:
        if option.upper() == upper:
            return option
    compact = re.sub(r"[\s_-]", "", upper)
    if compact in ("4KDOVI", "DOVI", "4KDV", "DV"):
        return "4K DoVi"
    if compact in ("4KHDR", "HDR", "HDR10", "HDR10PLUS"):
        return "4K HDR"
    if compact in ("2160P", "UHD", "4KHEVC"):
        return "4K"
    if compact in ("1440P", "2KHEVC"):
        return "2K"
    if compact in ("1080", "FHD"):
        return "1080P"
    if compact == "720":
        return "720P"
    if compact == "480":
        return "480P"
    return ""


def normalize_zy_channel(value: str) -> str:
    raw = str(value or "")
    upper = raw.strip().upper()
    for option in ZY_CHANNEL_OPTIONS:
        if option.upper() == upper:
            return option
    if "ISO" in upper or "原盘ISO" in raw:
        return "蓝光原盘 / ISO"
    if "REMUX" in upper:
        return "蓝光原盘 / REMUX"
    if "BDRIP" in upper or "BLURAYENCODE" in upper or "原盘压制" in raw:
        return "BDRip / BluRayEncode"
    if "HDTV" in upper:
        return "HDTV / HDTVRip"
    if "WEB" in upper:
        return "WEB-DL / WEBRip"
    return ""


def normalize_zy_sub_lang(value: str) -> str:
    trimmed = str(value or "").strip()
    for option in ZY_SUB_LANG_OPTIONS:
        if option == trimmed:
            return option
    lower = re.sub(r"[\s_&+.\-]", "", trimmed.lower())
    if lower in ("生肉", "raw", "none"):
        return "生肉"
    if lower in ("简英", "简英双语", "chseng", "scen", "简英字幕"):
        return "简英双语"
    if lower in ("繁英", "繁英双语", "chteng", "tceng"):
        return "繁英双语"
    if lower in ("简日", "简日双语", "chsjp", "scjp"):
        return "简日双语"
    if lower in ("繁日", "繁日双语", "chtjp", "tcjp"):
        return "繁日双语"
    if lower in ("简韩", "简韩双语", "chskr", "sckr"):
        return "简韩双语"
    if lower in ("繁韩", "繁韩双语", "chtkr", "tckr"):
        return "繁韩双语"
    if lower in ("简", "简中", "chs", "sc", "zhcn", "简体"):
        return "简中"
    if lower in ("繁", "繁中", "cht", "tc", "zhtw", "繁体"):
        return "繁中"
    return ""


def normalize_zy_sub_type(value: str) -> str:
    trimmed = str(value or "").strip()
    for option in ZY_SUB_TYPE_OPTIONS:
        if option == trimmed:
            return option
    if "内封" in trimmed:
        return "内封"
    if "内嵌" in trimmed or "硬字幕" in trimmed:
        return "内嵌"
    if "外挂" in trimmed:
        return "外挂"
    return ""


def normalize_zy_status(value: str) -> str:
    trimmed = str(value or "").strip()
    for option in ZY_STATUS_ALL:
        if option == trimmed:
            return option
    lower = trimmed.lower()
    if "疑似" in trimmed:
        return "疑似失效"
    if "失效" in trimmed or lower in ("invalid", "dead"):
        return "链接失效"
    if "完结" in trimmed or lower in ("completed", "finished", "ended"):
        return "已完结"
    if "连载" in trimmed or lower in ("ongoing", "airing"):
        return "连载中"
    return ""


def _guess_layer(raw: Dict[str, Any]) -> Dict[str, Any]:
    layer: Dict[str, Any] = {
        "rawCount": 0,
        "size": zy_text_of(raw.get("size")),
        "resolution": [],
        "channel": [],
        "subLang": [],
        "subType": [],
        "status": "",
    }
    groups = [
        (("resolution", "resolutions", "video_quality", "quality"), "resolution", normalize_zy_resolution),
        (("channel", "channels"), "channel", normalize_zy_channel),
        (("sub_lang", "sub_langs", "subtitle_langs"), "subLang", normalize_zy_sub_lang),
        (("sub_type", "sub_types", "subtitle_types"), "subType", normalize_zy_sub_type),
    ]
    for keys, target, normalize in groups:
        for key in keys:
            if key not in raw:
                continue
            for token in _guess_tokens(raw.get(key)):
                layer["rawCount"] += 1
                mapped = normalize(token)
                if mapped and mapped not in layer[target]:
                    layer[target].append(mapped)
    if "status" in raw:
        for token in _guess_tokens(raw.get("status")):
            layer["rawCount"] += 1
            mapped = normalize_zy_status(token)
            if mapped and not layer["status"]:
                layer["status"] = mapped
    return layer


def guess_from_reply(data: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """`pan_guess` / `pan_guess_files` 响应容错解析：依次看 data 自身与 guess/result/fields/tags/auto 层。"""
    layers: List[Dict[str, Any]] = []
    if isinstance(data, dict):
        layers.append(_guess_layer(data))
        for key in ("guess", "result", "fields", "tags", "auto"):
            nested = data.get(key)
            if isinstance(nested, dict):
                layers.append(_guess_layer(nested))
    merged: Dict[str, Any] = {
        "size": "",
        "resolution": [],
        "channel": [],
        "subLang": [],
        "subType": [],
        "status": "",
        "unmapped": False,
        "hasData": False,
    }
    raw_count = 0
    for layer in layers:
        raw_count += layer["rawCount"]
        if not merged["size"] and layer["size"]:
            merged["size"] = layer["size"]
        for field in ("resolution", "channel", "subLang", "subType"):
            for value in layer[field]:
                if value not in merged[field]:
                    merged[field].append(value)
        if not merged["status"] and layer["status"]:
            merged["status"] = layer["status"]
    mapped_count = (
        len(merged["resolution"]) + len(merged["channel"]) + len(merged["subLang"])
        + len(merged["subType"]) + (1 if merged["status"] else 0)
    )
    merged["hasData"] = mapped_count > 0 or bool(merged["size"])
    merged["unmapped"] = raw_count > 0 and mapped_count == 0
    return merged


def _same_list(left: Sequence[str], right: Sequence[str]) -> bool:
    return sorted(left) == sorted(right)


def merge_zy_guess(local: Dict[str, Any], guess: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """本地字段与站点猜测合并：本地优先，站点猜测只补空项；冲突字段写 conflicts 供提示。"""
    merged: Dict[str, Any] = {
        "size": local.get("size", ""),
        "resolution": list(local.get("resolution") or []),
        "channel": list(local.get("channel") or []),
        "subLang": list(local.get("subLang") or []),
        "subType": list(local.get("subType") or []),
        "status": local.get("status", ""),
        "applied": [],
        "conflicts": [],
    }
    if not guess:
        return merged
    if guess.get("size"):
        if not local.get("size"):
            merged["size"] = guess["size"]
            merged["applied"].append("容量")
        elif str(local.get("size", "")).upper() != str(guess["size"]).upper():
            merged["conflicts"].append(f"容量（本地 {local.get('size', '')}，站点 {guess['size']}）")
    labels = {"resolution": "清晰度", "channel": "渠道", "subLang": "字幕语言", "subType": "字幕形式"}
    for field in ("resolution", "channel", "subLang", "subType"):
        values = guess.get(field) or []
        if not values:
            continue
        local_values = list(local.get(field) or [])
        if not local_values:
            merged[field] = list(values)
            merged["applied"].append(labels[field])
        elif not _same_list(local_values, values):
            merged["conflicts"].append(
                f"{labels[field]}（本地 {'、'.join(local_values)}，站点 {'、'.join(values)}）"
            )
    if not local.get("status") and guess.get("status"):
        merged["status"] = guess["status"]
        merged["applied"].append("状态")
    return merged


def merge_draft_guess(draft: Dict[str, Any], guess: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """批量投稿把站点的 pan_guess 并入草稿：本地识别优先、只补空项，冲突项返回给调用方提示。"""
    if not guess:
        return {"draft": dict(draft), "conflicts": []}
    local = {
        "size": draft.get("size", ""),
        "resolution": list(draft.get("resolution") or []),
        "channel": list(draft.get("channel") or []),
        "subLang": list(draft.get("subLang") or []),
        "subType": list(draft.get("subType") or []),
        "status": draft.get("status", ""),
    }
    merged = merge_zy_guess(local, guess)
    output = {
        "shareUrl": draft.get("shareUrl", ""),
        "code": draft.get("code", ""),
        "size": merged["size"],
        "keyword": draft.get("keyword", ""),
        "tmdbId": draft.get("tmdbId", ""),
        "kind": draft.get("kind", ""),
        "points": draft.get("points", 0),
        "status": merged["status"],
        "resolution": merged["resolution"],
        "channel": merged["channel"],
        "subLang": merged["subLang"],
        "subType": merged["subType"],
        "note": draft.get("note", ""),
    }
    if "rejected" in draft:
        output["rejected"] = draft["rejected"]
    return {"draft": output, "conflicts": merged["conflicts"]}


_NONCE_RE = re.compile(r"""\\*["']?nonce\\*["']?\s*:\s*\\*["']([A-Za-z0-9_-]{4,})\\*["']""")
_THEME_STR_RE = re.compile(r"""\\*["']?%s\\*["']?\s*:\s*\\*["']([^"'\\]*(?:\\.[^"'\\]*)*)\\*["']""")
_LOGIN_RE = re.compile(r"""\\*["']?loggedIn\\*["']?\s*:\s*\\*["']?([^"',}\s\\]+)""")


def _theme_slice(html: str) -> str:
    if not html:
        return ""
    index = html.find("ZY_THEME")
    return html[index:index + 4000] if index >= 0 else html[:4000]


def extract_zy_theme_nonce(html: str) -> str:
    """从投稿页 HTML 里取 `ZY_THEME.nonce`（403 过期自动刷新用）；找不到返回空串。"""
    if not html:
        return ""
    match = _NONCE_RE.search(_theme_slice(html))
    return match.group(1) if match else ""


def _theme_string(html: str, key: str) -> str:
    if not html:
        return ""
    pattern = _THEME_STR_RE.pattern % re.escape(key)
    match = re.search(pattern, _theme_slice(html))
    if not match:
        return ""
    return match.group(1).replace("\\/", "/").replace("\\\\", "\\")


def extract_zy_theme_session(html: str) -> Dict[str, Any]:
    """从投稿页 HTML 读 `ZY_THEME` 的接口地址、nonce 与登录标记（替代 APP WebView 读页面）。"""
    ajax_url = _theme_string(html, "ajaxUrl")
    nonce = extract_zy_theme_nonce(html)
    login_match = _LOGIN_RE.search(_theme_slice(html)) if html else None
    login_value = login_match.group(1).strip().lower() if login_match else ""
    logged_in = login_value in ("1", "true") and bool(ajax_url) and bool(nonce)
    return {"ajaxUrl": ajax_url, "nonce": nonce, "loggedIn": logged_in}


def typed_candidates(found: Sequence[Dict[str, Any]], kind: str) -> List[Dict[str, Any]]:
    """按资源类型筛候选：只认与资源同类型的候选（候选没给类型时不筛）。"""
    typed = [item for item in found if item.get("kind")]
    if not typed:
        return list(found)
    return [item for item in typed if item.get("kind") == kind]


def pick_auto_film(candidates: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """自动选片：候选只有一部直接用；多部时只认唯一 auto=1 的候选，否则返回 None 交给用户选。"""
    if len(candidates) == 1:
        return candidates[0]
    hit: Optional[Dict[str, Any]] = None
    for item in candidates:
        if item.get("auto"):
            if hit is not None:
                return None
            hit = item
    return hit


def rejected_from_draft(draft: Dict[str, Any]) -> Dict[str, List[str]]:
    """由草稿生成编辑模式的 zy_rejected 清单：草稿没勾的选项全部明确取消。"""
    return {
        "resolution": [item for item in ZY_RESOLUTION_OPTIONS if item not in (draft.get("resolution") or [])],
        "channel": [item for item in ZY_CHANNEL_OPTIONS if item not in (draft.get("channel") or [])],
        "sub_lang": [item for item in ZY_SUB_LANG_OPTIONS if item not in (draft.get("subLang") or [])],
        "sub_type": [item for item in ZY_SUB_TYPE_OPTIONS if item not in (draft.get("subType") or [])],
    }


def film_pool_miss_message(tmdb_id: str, kind: str, found: Sequence[Dict[str, Any]]) -> str:
    """按 TMDB 搜片后没有可自动提交的候选时的失败文案（单条与批量共用）。"""
    if not found:
        return f"站点按 TMDB {tmdb_id} 没有找到影片"
    first_kind = found[0].get("kind") or ""
    found_kind = "剧集" if first_kind == "tv" else "电影"
    want_kind = "剧集" if kind == "tv" else "电影"
    return (
        f"站点按 TMDB {tmdb_id} 找到的是{found_kind}，而这个资源是{want_kind}："
        "TMDB 的电影与剧集是两套编号，请确认文件夹名里的 TMDB ID"
    )


# ===== 批量投稿纯逻辑 =====
BATCH_STATUSES = ("waiting", "running", "done", "updated", "failed", "cancelled", "skipped")


def summarize_batch(entries: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    summary: Dict[str, Any] = {
        "total": len(entries), "waiting": 0, "running": 0, "done": 0, "updated": 0,
        "failed": 0, "cancelled": 0, "skipped": 0, "finished": False,
    }
    for entry in entries:
        status = entry.get("status")
        if status in summary and status != "total":
            summary[status] += 1
    summary["finished"] = summary["waiting"] == 0 and summary["running"] == 0
    return summary


def batch_progress_text(entries: Sequence[Dict[str, Any]], running: bool) -> str:
    summary = summarize_batch(entries)
    done_total = summary["done"] + summary["updated"]
    stopped_total = summary["cancelled"] + summary["skipped"]
    if running:
        return (
            f"进行中：已完成 {done_total}/{summary['total']}，失败 {summary['failed']}"
            + (f"，取消/跳过 {stopped_total}" if stopped_total > 0 else "")
        )
    return (
        f"共 {summary['total']} 项：投稿 {summary['done']}，更新 {summary['updated']}，失败 {summary['failed']}"
        + (f"，取消/跳过 {stopped_total}" if stopped_total > 0 else "")
    )


_BATCH_ABORT_PATTERNS = [
    re.compile(r"最近一小时.*已投稿.*条"),
    re.compile(r"每小时投稿上限|投稿上限"),
    re.compile(r"投稿需要累计满.*积分"),
    re.compile(r"投稿功能已关闭"),
    re.compile(r"账号被关闭投稿权限"),
    re.compile(r"账号封禁|账号已被封禁"),
    re.compile(r"投稿.*频繁|操作.*频繁"),
]


def is_zy_batch_abort_message(message: str) -> bool:
    """整批中止类的站点 400 文案识别（只认账户级限制；普通 400 只失败当前项）。"""
    if not message:
        return False
    return any(pattern.search(message) for pattern in _BATCH_ABORT_PATTERNS)


def clamp_points(value: Any) -> int:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ZY4K_DEFAULT_POINTS
    if number != number:
        return ZY4K_DEFAULT_POINTS
    return int(min(ZY_POINTS_MAX, max(ZY_POINTS_MIN, round(number))))


def sanitize_zy_draft(draft: Dict[str, Any]) -> Dict[str, Any]:
    """把前端提交回来的表单字段收敛到站点固定枚举（按站点顺序去重）；非法值丢弃。"""
    def clean_list(values: Any, options: Sequence[str]) -> List[str]:
        chosen = []
        if isinstance(values, list):
            for value in values:
                text = zy_text_of(value)
                if text in options and text not in chosen:
                    chosen.append(text)
        return [option for option in options if option in chosen]

    status = zy_text_of(draft.get("status"))
    if status not in ZY_STATUS_ALL:
        status = "连载中"
    rejected = draft.get("rejected")
    cleaned_rejected: Optional[Dict[str, List[str]]] = None
    if isinstance(rejected, dict):
        cleaned_rejected = {
            "resolution": clean_list(rejected.get("resolution"), ZY_RESOLUTION_OPTIONS),
            "channel": clean_list(rejected.get("channel"), ZY_CHANNEL_OPTIONS),
            "sub_lang": clean_list(rejected.get("sub_lang"), ZY_SUB_LANG_OPTIONS),
            "sub_type": clean_list(rejected.get("sub_type"), ZY_SUB_TYPE_OPTIONS),
        }
    output: Dict[str, Any] = {
        "shareUrl": zy_text_of(draft.get("shareUrl")),
        "code": zy_text_of(draft.get("code")),
        "size": zy_text_of(draft.get("size")),
        "keyword": zy_text_of(draft.get("keyword")),
        "tmdbId": zy_text_of(draft.get("tmdbId")),
        "kind": "tv" if draft.get("kind") == "tv" else "movie",
        "points": clamp_points(draft.get("points")),
        "status": status,
        "resolution": clean_list(draft.get("resolution"), ZY_RESOLUTION_OPTIONS),
        "channel": clean_list(draft.get("channel"), ZY_CHANNEL_OPTIONS),
        "subLang": clean_list(draft.get("subLang"), ZY_SUB_LANG_OPTIONS),
        "subType": clean_list(draft.get("subType"), ZY_SUB_TYPE_OPTIONS),
        "note": str(draft.get("note") or ""),
    }
    if cleaned_rejected is not None:
        output["rejected"] = cleaned_rejected
    return output


def sanitize_zy_film(film: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "doubanId": zy_text_of(film.get("doubanId")),
        "tmdbId": zy_text_of(film.get("tmdbId")),
        "source": zy_text_of(film.get("source")),
        "title": zy_text_of(film.get("title")),
        "year": zy_text_of(film.get("year")),
        "kind": zy_text_of(film.get("kind")),
        "rating": zy_text_of(film.get("rating")),
        "votes": zy_text_of(film.get("votes")),
        "url": str(film.get("url") or ""),
        "pic": str(film.get("pic") or ""),
        "inSite": bool(film.get("inSite")),
        "inSiteId": _zy_int(film.get("inSiteId")),
        "auto": bool(film.get("auto")),
        "matchedAlias": zy_text_of(film.get("matchedAlias")),
    }