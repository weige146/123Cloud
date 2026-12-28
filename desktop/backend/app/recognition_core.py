"""投稿识别核心（移植自 APP 的 `organize/EpisodeParser.ets` 与 `organize/NameParser.ets`）。

123Cloud 原有识别（从 123-helper 脚本移植）能处理 `SxxEyy`、裸 `EPxx`/`Exx` 与单文件技术词，
但缺少 APP 整理识别后来补齐的几类能力；这里按 APP 同一口径补齐，供投稿机器人（草稿识别）
与臻影投稿共用：

1. 季集解析阶梯与 `EpisodeParser` 对齐：多集连写/区间、`第N季第M集`、紧贴中文剧名的
   `向风而行EP01` / `向风而行EP01-02`、`01 集名` 前导形态（排除 `101忠狗`、`12.猴子.1995`、
   带独立上映年的前导数字）、`720x576` 像素对不当 `季x集`。
2. 中文剧名裸编号序列（`向风而行01.mp4` …）：只对同目录视频簇做保守推断，至少 5 个不同集号、
   严格 `1..N`、短序列要求 1~9 号由显式集号或补零裸编号支撑、≥12 集长序列可接受未补零；
   连号范围（`剧名01-02`）只作证据并随簇改写区间；纯电影合集包保持电影。
3. 集名形态上下文（`武林外传 第1季/Season 1/01 郭女侠怒砸同福店.mkv`）：目录剥掉季段得剧名，
   目录有季标记时单集也采信，无季标记要求 ≥3 个不同集号；S00 特典季保留。
4. 误判源头修复：`find_year` 排除 `1920x1080` 宽边与分辨率；`looks_like_tv` 不再把 `TV版` /
   `TV.Cut` / `TV-1080p` 当剧集，`S02 2024` 短季号后跟上映年不算剧集特征；标题推断剥掉像素尺寸对。
5. 组级技术规格与发布组：同目录视频 8 个技术字段取众数（并列取先出现），全空字段退回目录名；
   发布组取首个非空视频发布组。

纯逻辑、无网络、无状态；输入是文件名/相对路径与目录提示，输出可直接喂给投稿草稿识别。
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

VIDEO_EXT_RE = re.compile(
    r"\.(?:mkv|mk3d|mp4|m4v|avi|mov|qt|rmvb|rm|wmv|asf|flv|f4v|webm|mpeg|mpg|mpe|m2v|ts|m2ts|mts|m2t|tp|trp|rec|3gp|3g2|ogv|vob|divx|mxf|wtv)$",
    re.I,
)

CHINESE_NUMBER_CHARS = "0-9零〇一二两兩三四五六七八九十百千万萬壹贰貳叁參肆伍陆陸柒捌玖拾佰仟廿卅卌"
_CN_EPISODE_UNIT = "[期集话話]"
_CHINESE_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "兩": 2, "三": 3,
    "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
    "壹": 1, "贰": 2, "貳": 2, "叁": 3, "參": 3, "肆": 4, "伍": 5,
    "陆": 6, "陸": 6, "柒": 7, "捌": 8, "玖": 9,
}
_CHINESE_UNITS = {
    "十": 10, "拾": 10, "廿": 20, "卅": 30, "卌": 40,
    "百": 100, "佰": 100, "千": 1000, "仟": 1000, "万": 10000, "萬": 10000,
}
_CHINESE_DIRECT_UNITS = {"廿", "卅", "卌"}

_CJK_CHAR_RE = re.compile(r"[\u3400-\u9fff]")
_CJK_END_RE = re.compile(r"[\u3400-\u9fff]$")
_CJK_ANYWERE_RE = re.compile(r"[\u3400-\u9fff]")

ORGANIZE_CONTEXT_DEPTH = 3

# ---------------------------------------------------------------------------
# EpisodeParser 移植
# ---------------------------------------------------------------------------


def chinese_number(value: str) -> int:
    """中文数字解析：不认识的字符返回 0；与 APP `EpisodeParser.chineseNumber` 同口径。"""
    text = str(value or "").strip()
    if not text:
        return 0
    if text.isdigit():
        return int(text)
    total = 0
    current = 0
    for character in text:
        digit = _CHINESE_DIGITS.get(character)
        if digit is not None:
            current = digit
            continue
        if character in _CHINESE_DIRECT_UNITS:
            total += _CHINESE_UNITS.get(character, 0)
            current = 0
            continue
        unit = _CHINESE_UNITS.get(character)
        if unit is not None:
            total += (current or 1) * unit
            current = 0
            continue
        return 0
    return total + current


_SEASON_EPISODE_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])S(\d{1,3})[ ._-]*E(\d{1,5})((?:[ ._-]*(?:E|-E?|\+E?|~E?)(\d{1,5})(?![\dpi]))*)",
    re.I,
)
_SEASON_X_EPISODE_PATTERN = re.compile(
    r"(?:^|[ ._\-\[【])(\d{1,2})x(\d{1,5})(?:\s*[-~–—]\s*(?:E)?\s*(\d{1,5}))?(?=$|[ ._\-\]】])",
    re.I,
)
_EPISODE_RANGE_PATTERN = re.compile(
    r"(?:^|[ ._\-\[【])(?:E|EP|Episode)\s*(\d{1,5})\s*[-~到至]\s*(?:E|EP|Episode)?\s*(\d{1,5})(?=$|[ ._\-\]】])",
    re.I,
)
_BARE_EPISODE_RANGE_PATTERN = re.compile(
    r"(?:^|[ ._\-\[【])(?:E|EP|Episode)\s*(\d{1,5})\s*(?:E|EP|Episode|\+)\s*(?:E|EP|Episode)?\s*(\d{1,5})(?=$|[ ._\-\]】])",
    re.I,
)
_CN_EPISODE_RANGE_PATTERN = re.compile(
    rf"第\s*([{CHINESE_NUMBER_CHARS}]+)\s*(?:{_CN_EPISODE_UNIT})?\s*[-~到至]\s*(?:第\s*)?([{CHINESE_NUMBER_CHARS}]+)\s*{_CN_EPISODE_UNIT}"
)
_CN_SEASON_EPISODE_PAIR_PATTERN = re.compile(
    rf"(?:第\s*)?([{CHINESE_NUMBER_CHARS}]+)\s*季[^\d\u3400-\u9fffA-Za-z]{{0,8}}第\s*([{CHINESE_NUMBER_CHARS}]+)\s*{_CN_EPISODE_UNIT}"
)
_SEASON_EPISODE_CROSS_PATTERN = re.compile(
    r"(?:Season|第)\s*(\d{1,3})\s*(?:季)?[^\d]{0,8}(?:Episode|Ep|E|第)\s*(\d{1,5})",
    re.I,
)
_CN_EPISODE_PATTERN = re.compile(rf"第\s*([{CHINESE_NUMBER_CHARS}]+)\s*{_CN_EPISODE_UNIT}")
_BARE_EPISODE_PATTERN = re.compile(
    r"(?:^|[ ._\-[【])(EP?|第)\s*(\d{1,5})(?:\s*[集期])?(?=$|[ ._\-\]】])",
    re.I,
)
# 中文剧名紧贴 EP/E 的集号（`向风而行EP01`）：标题尾巴规则已剥 EP01，解析器也必须认。
_CJK_EP_TOKEN_PATTERN = re.compile(
    r"[\u3400-\u9fff]EP?\s*(\d{1,5})(?:\s*[集期])?(?=$|[ ._\-\]】])",
    re.I,
)
# 中文剧名紧贴 EP/E 的区间集号（`向风而行EP01-02` / `EP01-EP02`）：必须优先于单集匹配。
_CJK_EP_RANGE_PATTERN = re.compile(
    r"[\u3400-\u9fff]EP?\s*(\d{1,5})\s*[-~到至]\s*(?:EP?\s*)?(\d{1,5})(?:\s*[集期])?(?=$|[ ._\-\]】])",
    re.I,
)
_LEADING_EPISODE_PATTERN = re.compile(
    r"^\s*E?(\d{1,4})(?:\s*[-~到至]\s*E?(\d{1,4}))?(?=$|[ ._\-\u00B7\u3400-\u9fff])",
    re.I,
)
_SEASON_ONLY_PATTERN = re.compile(r"(?:Season\s*|(?<![A-Za-z0-9])S)(\d{1,3})(?:\s*季)?(?![A-Za-z0-9])", re.I)
_NAMED_SEASON_PATTERN = re.compile(rf"(?:第\s*)?([{CHINESE_NUMBER_CHARS}]+)\s*季")
_EXPLICIT_SE_PATTERN = re.compile(
    r"(?:(?<![A-Za-z0-9])S\d{1,3}[ ._-]*E\d{1,5})|(?:(?:Season|第)\s*\d{1,3}\s*(?:季)?[^\d]{0,8}(?:Episode|Ep|E|第)\s*\d{1,5})",
    re.I,
)
_EXPLICIT_SEASON_PATTERN = re.compile(
    r"(?:^|[^A-Za-z0-9])S(\d{1,3})(?=(?:E\d+)*(?:$|[^A-Za-z0-9]))|\bSeason\s*(\d{1,3})\b",
    re.I,
)
_RELEASE_YEAR_PATTERN = re.compile(r"(?:^|[ ._\-\[【])(?:19|20)\d{2}(?=$|[ ._\-\]】])")


def _season_episode_text(season: int, episode: int, end_episode: int = 0) -> str:
    text = f"S{season:02d}E{episode:02d}"
    if end_episode and end_episode > 0:
        text += f"-E{end_episode:02d}"
    return text


def _episode(
    season: int,
    episode: int,
    end_episode: int = 0,
    part: int = 0,
    special_kind: str = "",
) -> Dict[str, Any]:
    return {
        "season": int(season),
        "episode": int(episode),
        "endEpisode": int(end_episode or 0),
        "part": int(part or 0),
        "specialKind": str(special_kind or ""),
        "text": _season_episode_text(int(season), int(episode), int(end_episode or 0)) if episode > 0 else "",
    }


def _match_season_episode_mark(text: str) -> Optional[Dict[str, Any]]:
    match = _SEASON_EPISODE_PATTERN.search(text)
    if not match:
        return None
    season = int(match.group(1))
    episode = int(match.group(2))
    tail = match.group(3) or ""
    split_mark = re.match(r"^[ ._-]*-([1-9])$", tail)
    if split_mark:
        after = text[match.end():match.end() + 1]
        if after and not re.match(r"[A-Za-z0-9]", after):
            part = int(split_mark.group(1))
            result = _episode(season, episode, 0, part)
            result["text"] = f"{result['text']}-{part}"
            return result
    end_episode = int(match.group(4) or 0)
    return _episode(season, episode, end_episode)


def _match_compact_season_episode(text: str) -> Optional[Dict[str, Any]]:
    match = _SEASON_X_EPISODE_PATTERN.search(text)
    if not match:
        return None
    season = int(match.group(1))
    episode = int(match.group(2))
    end_episode = int(match.group(3) or 0)
    # 720x576 / 640x360 等像素尺寸不是 `季x集`（季号正则已限 1-2 位，这里兜底 32x240 这类窄写尺寸）。
    if season >= 32 and episode >= 200:
        return None
    return _episode(season, episode, end_episode)


def _match_episode_range(text: str, fallback_season: int) -> Optional[Dict[str, Any]]:
    match = _EPISODE_RANGE_PATTERN.search(text)
    if not match:
        return None
    season = int(fallback_season or 1)
    episode = int(match.group(1))
    end_episode = int(match.group(2) or 0)
    return _episode(season, episode, end_episode)


def _match_bare_episode_range(text: str, fallback_season: int) -> Optional[Dict[str, Any]]:
    match = _BARE_EPISODE_RANGE_PATTERN.search(text)
    if not match:
        return None
    season = int(fallback_season or 1)
    episode = int(match.group(1))
    end_episode = int(match.group(2) or 0)
    return _episode(season, episode, end_episode)


def _match_chinese_episode_range(text: str, fallback_season: int) -> Optional[Dict[str, Any]]:
    match = _CN_EPISODE_RANGE_PATTERN.search(text)
    if not match:
        return None
    episode = chinese_number(match.group(1))
    end_episode = chinese_number(match.group(2))
    if episode <= 0 or end_episode <= 0:
        return None
    return _episode(int(fallback_season or 1), episode, end_episode)


def _match_chinese_season_episode_pair(text: str) -> Optional[Dict[str, Any]]:
    match = _CN_SEASON_EPISODE_PAIR_PATTERN.search(text)
    if not match:
        return None
    episode = chinese_number(match.group(2))
    if episode <= 0:
        return None
    season = chinese_number(match.group(1))
    return _episode(season, episode, 0)


def _match_season_episode_words(text: str) -> Optional[Dict[str, Any]]:
    match = _SEASON_EPISODE_CROSS_PATTERN.search(text)
    if not match:
        return None
    return _episode(int(match.group(1)), int(match.group(2)), 0)


def _match_chinese_episode_number(text: str, fallback_season: int) -> Optional[Dict[str, Any]]:
    match = _CN_EPISODE_PATTERN.search(text)
    if not match:
        return None
    episode = chinese_number(match.group(1))
    if episode <= 0:
        return None
    return _episode(int(fallback_season or 1), episode, 0)


def _match_bare_episode_number(text: str, fallback_season: int) -> Optional[Dict[str, Any]]:
    season = int(fallback_season or 1)
    # 紧贴中文的 EP 区间先于一切单集匹配：`EP01-EP02` 若走分隔符单集正则会被认成孤立的 E02。
    glued_range = _CJK_EP_RANGE_PATTERN.search(text)
    if glued_range:
        start = int(glued_range.group(1))
        end = int(glued_range.group(2))
        year_like = (1900 <= start <= 2100) or (1900 <= end <= 2100)
        # 跨度过大的“区间”多半是 EP01-720 这类规格残段，不是双集。
        if start > 0 and end >= start and end - start <= 50 and not year_like:
            return _episode(season, start, end if end > start else 0)
    match = _BARE_EPISODE_PATTERN.search(text)
    if not match:
        glued = _CJK_EP_TOKEN_PATTERN.search(text)
        if not glued:
            return None
        glued_episode = int(glued.group(1))
        if glued_episode <= 0:
            return None
        return _episode(season, glued_episode, 0)
    episode = int(match.group(2))
    if episode <= 0:
        return None
    return _episode(season, episode, 0)


def _match_leading_episode_form(text: str, fallback_season: int) -> Optional[Dict[str, Any]]:
    match = _LEADING_EPISODE_PATTERN.search(text)
    if not match:
        return None
    episode = int(match.group(1))
    end_episode = int(match.group(2) or 0)
    after_digits = text[match.end():match.end() + 1]
    rest = re.sub(r"^[ ._\-\u00B7]+", "", text[match.end():]).strip()
    year_like = end_episode == 0 and 1900 <= episode <= 2100
    glued_title_number = bool(_CJK_CHAR_RE.match(after_digits or ""))
    has_release_year = bool(_RELEASE_YEAR_PATTERN.search(text))
    if (
        episode <= 0
        or year_like
        or (rest and not _CJK_ANYWERE_RE.search(rest))
        or glued_title_number
        or (end_episode == 0 and has_release_year)
    ):
        return None
    return _episode(int(fallback_season or 1), episode, end_episode)


def _match_season_only(text: str, fallback_season: int) -> Dict[str, Any]:
    season_only = _SEASON_ONLY_PATTERN.search(text)
    named = None if season_only else _NAMED_SEASON_PATTERN.search(text)
    if season_only:
        season = int(season_only.group(1))
    elif named:
        season = chinese_number(named.group(1))
    else:
        season = int(fallback_season or 1)
    return {
        "season": season if season > 0 else int(fallback_season or 1),
        "episode": 0,
        "endEpisode": 0,
        "part": 0,
        "specialKind": "",
        "text": "",
    }


def parse_episode(name: str, fallback_season: int = 1) -> Dict[str, Any]:
    """季集解析阶梯（与 APP `EpisodeParser.parse` 同优先级，命中即返回）。"""
    text = str(name or "")
    for matcher in (
        _match_season_episode_mark,
        _match_compact_season_episode,
        lambda value: _match_episode_range(value, fallback_season),
        lambda value: _match_bare_episode_range(value, fallback_season),
        lambda value: _match_chinese_episode_range(value, fallback_season),
        _match_chinese_season_episode_pair,
        _match_season_episode_words,
        lambda value: _match_chinese_episode_number(value, fallback_season),
        lambda value: _match_bare_episode_number(value, fallback_season),
        lambda value: _match_leading_episode_form(value, fallback_season),
    ):
        parsed = matcher(text)
        if parsed is not None:
            return parsed
    return _match_season_only(text, fallback_season)


def has_explicit_season_episode(value: str) -> bool:
    return bool(_EXPLICIT_SE_PATTERN.search(str(value or "")))


def file_has_explicit_season_episode(file_name: str) -> bool:
    """换个兜底季号解析结果不变才算显式季集（`第1集` 这类纯集号不算）。"""
    name = str(file_name or "")
    if not name:
        return False
    with_default = parse_episode(name, 0)
    if not with_default.get("text"):
        return False
    with_alt = parse_episode(name, 97)
    return with_alt.get("text") == with_default.get("text")


def season_number_from_text(value: str) -> Optional[int]:
    """从文本取季号（`S02` / `Season 2` / `第2季`/`第二季`）；识别不到返回 None。"""
    text = str(value or "").replace("：", ":").strip()
    explicit = _EXPLICIT_SEASON_PATTERN.search(text)
    if explicit:
        raw = explicit.group(1) or explicit.group(2)
        if raw is not None:
            return int(raw)
    named = _NAMED_SEASON_PATTERN.search(text)
    if not named:
        return None
    number = chinese_number(named.group(1))
    return number if number >= 0 else None


def is_video_file(name: str) -> bool:
    return bool(VIDEO_EXT_RE.search(str(name or "")))


# ---------------------------------------------------------------------------
# NameParser 移植（标题/年份与组识别）
# ---------------------------------------------------------------------------

_CHINESE_SEASON_SOURCE = rf"(?:第\s*)?[{CHINESE_NUMBER_CHARS}]+\s*季"
_STRIP_PART_MARKERS = re.compile(
    rf"(?:^|[\s._·-])(?:(?:Part|Pt)[ ._-]*\d+|第\s*[{CHINESE_NUMBER_CHARS}]+\s*部分)(?=$|[\s._·-])",
    re.I,
)
_INFER_TITLE_TAIL = re.compile(
    rf"(?:{_CHINESE_SEASON_SOURCE}|第\s*\d+\s*[期集]|\d{{1,4}}\s*[集话話]全?|\d{{4}}[.\-]\d{{1,2}}[.\-]\d{{1,2}}|\d{{8}}|EP?\s*\d+|Part\s*\d+)\s*$",
    re.I,
)
_INFER_TITLE_TOKEN_PATTERN = re.compile(
    rf"(?<![A-Za-z0-9])(?:S\d{{1,3}}(?:E\d{{1,5}})?|Season\s*\d+|EP?\d{{1,5}}|Complete|4320p|2160p|1440p|1080p|720p|WEB[- ]?DL|WEBRip|Blu[- ]?Ray|REMUX|HDTV|UHDTV|AVS3|AVS2|H[ .]?26[45]|HEVC|AVC|DDP?|AAC|FLAC|AV3A|HDR10\+?|DoVi|DV)(?![A-Za-z0-9])|{_CHINESE_SEASON_SOURCE}",
    re.I,
)
_CHANNEL_PREFIX = re.compile(r"^\s*[A-Za-z]{1,5}TV(?:[ ._-]?\d[\dA-Za-z]*)?(?=\s|$)", re.I)
_WEAK_FILE_TITLE = re.compile(
    rf"^(?:unknown|未识别媒体|season\s*\d{{1,3}}|s\d{{1,3}}(?:e\d{{1,5}})?|第?\s*[{CHINESE_NUMBER_CHARS}]+\s*季|e(?:p(?:isode)?)?\s*\d{{0,5}}|第?\s*\d{{1,5}}\s*[集期话話]?)$",
    re.I,
)
_TRAILING_BARE_EPISODE_PATTERN = re.compile(r"^(.+?)([\s._-]+)?(\d{1,4})$")
_TRAILING_BARE_RANGE_PATTERN = re.compile(r"^(.+?)[\s._-]?(\d{1,3})\s*[-~到至]\s*(\d{1,3})$")
_TMDB_MARK_RE = re.compile(r"(?:tmdbid|tmdb)[=\-_: ]?(\d{2,10})", re.I)
_YEAR_PATTERN = re.compile(r"((?:19|20)\d{2})(?!\d|p|x|X)")

BARE_SEQUENCE_MIN_EPISODES = 5
BARE_SEQUENCE_LONG_EPISODES = 12

_EPISODE_FORM_MARKER_PREFIX = re.compile(
    r"^(?:S\d{1,3}E\d{1,5}(?:\s*[-~]\s*E?\d{1,5})?|第\s*\d{1,4}\s*[期集话話])\s*[._\-\u00B7]?\s*",
    re.I,
)
_EPISODE_FORM_NUMBER_PREFIX = re.compile(
    r"^(?:EP?\s*)?\d{1,4}(?:\s*[-~到至]\s*\d{1,4})?[\s._\-\u00B7]+",
    re.I,
)
_FOLDER_SEASON_SUFFIX = re.compile(
    rf"[\s._\-~～]*[（(\[【]?\s*(?:Season\s*\d{{1,3}}|S\d{{1,3}}|第\s*[{CHINESE_NUMBER_CHARS}]+\s*季)\s*[)）\]】]*$",
    re.I,
)
_FOLDER_LEADING_BRACKETS_TAIL = re.compile(r"[\s._\-·（(\[【]+$")
_EPISODE_FORM_GENERIC_FOLDER = re.compile(
    r"^(?:电影|电视剧|剧集|影视|国剧|美剧|韩剧|日剧|港剧|台剧|国产剧|番剧|动漫|综艺|纪录片)(?:库|合集)?$",
    re.I,
)
_BRACKET_TAG_SUFFIX = re.compile(
    r"(?:频道|电视台|電視台|卫视|衛視|广播电台|廣播電台|电台|電台|字幕组|字幕組|字幕|工作组|工作組|制作组|製作組|发布组|發佈組|發布組|资源组|資源組|压制组|壓制組|翻译组|翻譯組|剪辑组|剪輯組|工作室|影业|影業|传媒|傳媒|小组|小組|联盟|聯盟|出品|压制|壓制|搬运|搬運|录播|錄播|连载中|連載中|陆续更新|陸續更新|持续更新|持續更新)$"
)
_BRACKET_TAG_WORDS = re.compile(
    r"^(?:4K|8K|2K|2160|1080|720|480|360|FHD|UHDTV|UHD|HDTV|HQ|SDR|HDR|HDR10|HDR10\+|Dolby|杜比|杜比視界|杜比视界|全景声|全景聲|Atmos|国语|國語|粤语|粵語|闽南语|閩南語|中字|简繁|簡繁|简中|繁中|简体|簡體|繁体|繁體|中英|双语|雙語|内封|內封|内嵌|內嵌|外挂|外掛|生肉|熟肉|官中|无字|無字|中文字幕|完整版|未删减|未刪減|无删减|無刪減|无水印|高清|蓝光|藍光|原盘|原盤|修复|修復|珍藏|典藏|重制|重製|合集|完结|完結|加长|加長|导演剪辑|導演剪輯|精校|精修|DECSS|REMUX|WEB[- .]?DL|WEBRip|BluRay|Blu[- ]?Ray|HDTV|BDRip|HDRip|DVDRip|DoVi|3D|IMAX|60fps|小体积|小體積|高码|高碼|高压|高壓|官方|独家|獨家|首发|首發|资源|資源|补档|補檔|存档|存檔|DVD|ISO)(?=$|[^A-Za-z0-9])",
    re.I,
)
_WEAK_FOLDER_WORDS = {
    "合集", "电影", "电视剧", "剧集", "动漫", "综艺", "纪录片", "儿童", "演唱会",
    "下载", "离线", "媒体库", "我的媒体", "新建文件夹", "其他", "未分类", "待整理",
    "transfer", "downloads", "download", "movies", "movie", "tv", "tv shows", "tvshows",
    "anime", "season", "seasons", "specials", "extras", "media", "library",
}
_NOISE_FOLDER_WORDS = {
    "chs", "cht", "chi", "eng", "jpn", "kor", "tha", "vie", "may", "ind",
    "gb", "big5", "gbk", "srt", "ass", "ssa", "sub", "subs", "dub",
    "字幕", "中字", "中英", "中英字幕", "简繁", "简体", "繁体", "简中", "繁中",
    "双语", "国语", "粤语", "日语", "英语", "韩语", "内封", "内嵌", "外挂",
    "无字", "生肉", "熟肉", "完整版", "重制版", "sample", "noname",
    "hd", "sd", "re", "proper", "repack", "rerip",
}
_TECH_FOLDER_TOKEN = re.compile(
    r"^(?:\d{3,4}p|[248]k|uhd|fhd|qhd|hd|sd|webdl|webrip|bluray|bdrip|remux|hdtv|uhdtv|hdrip|"
    r"dvdrip|h26[45]|x26[45]|hevc|avc|av1|aac|ac3|ddp?|truehd|dts|atmos|hdr10\+?|hdr|dovi|dv|"
    r"sdr|hlg|10bit|8bit|\d{2,3}fps)$"
)

_SIMPLIFIED_MAP = str.maketrans({
    "鏈": "链", "鋸": "锯", "錄": "录", "製": "制", "發": "发", "佈": "布", "壓": "压",
    "譯": "译", "輯": "辑", "業": "业", "傳": "传", "組": "组", "團": "团", "聯": "联",
    "盟": "盟", "搬": "搬", "運": "运", "連": "连", "續": "续", "體": "体", "碼": "码",
    "檔": "档", "獨": "独", "補": "补", "國": "国", "語": "语", "粵": "粤", "閩": "闽",
    "簡": "简", "繁": "繁", "內": "内", "雙": "双", "掛": "挂", "無": "无", "刪": "删",
    "減": "减", "藍": "蓝", "盤": "盘", "復": "复", "製": "制", "導": "导", "剪": "剪",
    "輯": "辑", "藝": "艺", "綜": "综", "電": "电", "視": "视", "衛": "卫", "廣": "广",
    "播": "播", "電": "电", "臺": "台", "灣": "湾", "區": "区", "畫": "画", "質": "质",
    "聲": "声", "視": "视", "界": "界", "圍": "围", "執": "执", "轉": "转", "換": "换",
})


def to_simplified(value: str) -> str:
    return str(value or "").translate(_SIMPLIFIED_MAP)


def cjk_character_count(value: str) -> int:
    return len(_CJK_CHAR_RE.findall(str(value or "")))


def clean_name(value: str) -> str:
    text = re.sub(r'[\\/:*?"<>|]+', " ", str(value or ""))
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\.{2,}", ".", text)
    return text.strip()[:255]


def find_year(text: str) -> Optional[Tuple[str, int]]:
    """取第一个「左侧不是数字、右侧不是数字/p/x」的 19xx/20xx。"""
    for match in _YEAR_PATTERN.finditer(str(text or "")):
        before = match.string[match.start() - 1] if match.start() > 0 else ""
        if before and before.isdigit():
            continue
        return match.group(1), match.start()
    return None


def extract_year(value: str) -> str:
    take = find_year(str(value or ""))
    return take[0] if take else ""


def extract_tmdb_id(value: str) -> str:
    match = _TMDB_MARK_RE.search(str(value or ""))
    return match.group(1) if match else ""


def strip_pixel_dimension_pairs(text: str) -> str:
    """剥掉像素尺寸对（`720x576` / `1920x1080`），避免 `NxM` 混进推断标题或抢先被当年份。"""
    def replace(match: "re.Match[str]") -> str:
        parts = re.split(r"x", match.group(0), flags=re.I)
        if len(parts) < 2:
            return match.group(0)
        try:
            width = int(parts[0].strip())
            height = int(parts[1].strip())
        except ValueError:
            return match.group(0)
        return " " if width >= 300 and height >= 200 else match.group(0)

    return re.sub(r"\d{2,4}\s*x\s*\d{2,4}", replace, str(text or ""), flags=re.I)


def is_weak_loose_title(title: str) -> bool:
    text = re.sub(r"\s+", " ", re.sub(r"[._-]+", " ", str(title or ""))).strip()
    if not text or re.fullmatch(r"\d{1,4}", text):
        return True
    return bool(_WEAK_FILE_TITLE.fullmatch(text))


def split_stem(value: str) -> str:
    dot = str(value or "").rfind(".")
    if dot <= 0 or dot == len(str(value or "")) - 1:
        return str(value or "")
    return str(value or "")[:dot]


def _infer_title_from_stem(stem: str) -> str:
    working = str(stem or "")
    working = _TMDB_MARK_RE.sub(" ", working)
    working = re.sub(r"[_.]+", " ", working)
    working = strip_pixel_dimension_pairs(working)
    working = _CHANNEL_PREFIX.sub(" ", working)
    year = find_year(working)
    if year is not None and year[1] >= 2:
        working = working[:year[1]]
    token = _INFER_TITLE_TOKEN_PATTERN.search(working)
    if token is not None and token.start() >= 2:
        working = working[:token.start()]
    chinese_lead = re.match(r"^([\u3400-\u9fff][\u3400-\u9fff\s·]{1,70}?)(?=\s+[A-Za-z])", working)
    if chinese_lead:
        working = chinese_lead.group(1)
    working = re.sub(r"\[[^\]]*]|\([^)]*\)|（[^）]*）|【[^】]*】", " ", working)
    working = _STRIP_PART_MARKERS.sub(" ", working)
    working = _INFER_TITLE_TAIL.sub(" ", working)
    working = re.sub(r"[\s([{【._-]+$", " ", working)
    working = re.sub(r"\s+", " ", working).strip()
    return to_simplified(working)


def _bracket_content_looks_like_tag(content: str) -> bool:
    text = str(content or "").strip()
    if not text:
        return True
    if _BRACKET_TAG_SUFFIX.search(text):
        return True
    return bool(_BRACKET_TAG_WORDS.match(text))


def infer_title(value: str) -> str:
    raw_stem = split_stem(str(value or ""))
    brackets = [item.strip() for item in re.findall(r"[\[【]([^\]】]{2,80})[\]】]", raw_stem)]
    chinese_brackets = [item for item in brackets if _CJK_ANYWERE_RE.search(item)]
    title_brackets = [item for item in chinese_brackets if not _bracket_content_looks_like_tag(item)]
    stem_outside = re.sub(r"[\[【][^\]】]*[\]】]", " ", raw_stem)
    from_brackets = ""
    if title_brackets:
        candidate = re.sub(r"^.*[\u3400-\u9fff]{1,8}(?:频道|电视台|字幕组|工作室|出品|压制)[\u3400-\u9fffA-Za-z0-9]*?\s+", "", title_brackets[0]).strip()
        candidate = re.sub(r"^[A-Za-z]{1,5}TV(?:[ ._-]?\d[\dA-Za-z]*)?(?=\s|$)", "", candidate, flags=re.I).strip()
        from_brackets = _infer_title_from_stem(candidate)
    from_outside = _infer_title_from_stem(stem_outside)
    if from_brackets and from_outside and from_outside != from_brackets:
        # 「【组名/频道名】剧名」结构：括号内是短词、括号外是干净标题时取括号外。
        if len(title_brackets[0]) <= 6:
            return from_outside
    if from_brackets:
        return from_brackets
    if from_outside:
        return from_outside
    return chinese_brackets[0] if chinese_brackets else ""


def resolve_title_year(name: str) -> Tuple[str, str]:
    """标题与年份：标题走括号/技术词/像素尺寸处理后的推断，年份取首个合法年。"""
    text = str(name or "")
    title = infer_title(text)
    # 文件名尾部裸编号留给裸序列分支判断，先去尾编号再抽取标题年份（不影响显式季集文件）。
    return title, extract_year(text)


_CHINESE_SEASON_SOURCE_RE = re.compile(_CHINESE_SEASON_SOURCE, re.I)
_TV_FEATURE_PATTERN = re.compile(
    rf"(?<![A-Za-z0-9])S\d{{1,3}}E\d{{1,5}}|(?<![A-Za-z0-9])S\d{{1,2}}(?!\d)(?![\s._-]*(?:19|20)\d{{2}})|Season\s*\d+|{_CHINESE_SEASON_SOURCE}|第\s*[{CHINESE_NUMBER_CHARS}]+\s*[集期]|[全共]\s*\d{{1,4}}\s*[集话話期]|综艺|真人秀|连续剧|电视剧|番剧",
    re.I,
)


def looks_like_tv(value: str) -> bool:
    """剧集特征：显式 SxxEyy、未跟上映年的短季号、季/集/综艺/电视剧/番剧字样；`TV版` 不算。"""
    return bool(_TV_FEATURE_PATTERN.search(str(value or "")))


# ---------------------------------------------------------------------------
# 裸编号序列 / 集名形态 / 组规格
# ---------------------------------------------------------------------------


def trailing_bare_episode(value: str) -> Optional[Dict[str, Any]]:
    """识别标题尾部的裸集号：只收中文剧名后的编号。"""
    text = str(value or "").strip()
    match = _TRAILING_BARE_EPISODE_PATTERN.match(text)
    if not match:
        return None
    raw_title = match.group(1)
    separator = match.group(2) or ""
    digits = match.group(3)
    # 无分隔符时前一段必须以汉字收尾，避免英文单词尾字母紧贴数字被当裸编号。
    if not separator and not _CJK_END_RE.search(raw_title):
        return None
    title = re.sub(r"[\s._-]+$", "", raw_title).strip()
    episode = int(digits)
    # 连号范围（`剧名01-02`）交给范围分支作证据，不当单集，避免剥出 `剧名01` 污染簇键。
    if cjk_character_count(title) < 2 or episode <= 0 or _TRAILING_BARE_RANGE_PATTERN.match(text):
        return None
    if 1900 <= episode <= 2100:
        return None
    if re.search(r"\d{2,4}\s*x\s*$", title, re.I) or re.search(r"\d{2,4}\s*x\s*\d{2,4}", text, re.I):
        return None
    if season_number_from_text(title) is not None:
        return None
    return {"title": title, "episode": episode, "padded": len(digits) >= 2}


def is_valid_bare_sequence_title(title: str) -> bool:
    return bool(title) and cjk_character_count(title) >= 2 and not is_weak_loose_title(title)


def trailing_bare_range(value: str) -> Optional[Dict[str, Any]]:
    """中文剧名后的连号范围（`向风而行01-02`）：只作序列证据，跨度 ≤4 集。"""
    text = str(value or "").strip()
    match = _TRAILING_BARE_RANGE_PATTERN.match(text)
    if not match:
        return None
    title = re.sub(r"[\s._-]+$", "", match.group(1)).strip()
    start = int(match.group(2))
    end = int(match.group(3))
    if not _CJK_END_RE.search(title) or cjk_character_count(title) < 2 or title[-1].isdigit():
        return None
    if start <= 0 or end < start or end - start > 3:
        return None
    if (1900 <= start <= 2100) or (1900 <= end <= 2100):
        return None
    if season_number_from_text(title) is not None:
        return None
    return {
        "title": title,
        "start": start,
        "end": end,
        "padded": len(match.group(2)) >= 2 or len(match.group(3)) >= 2,
    }


def _episode_title_after_prefix(title: str) -> str:
    text = str(title or "").strip()
    if _EPISODE_FORM_MARKER_PREFIX.match(text):
        return _EPISODE_FORM_MARKER_PREFIX.sub("", text, count=1).strip()
    if _EPISODE_FORM_NUMBER_PREFIX.match(text):
        return _EPISODE_FORM_NUMBER_PREFIX.sub("", text, count=1).strip()
    return ""


def tech_mode_value(values: Sequence[str], folder_value: str) -> str:
    """组内某技术字段的众数值（并列取先出现的文件名），全空则退回目录兜底值。"""
    counts: Dict[str, int] = {}
    best = ""
    best_count = 0
    for value in values:
        if not value:
            continue
        next_count = counts.get(value, 0) + 1
        counts[value] = next_count
        if next_count > best_count:
            best = value
            best_count = next_count
    return best if best else str(folder_value or "")


def bare_sequence_map(filenames: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """同目录裸编号序列推断：只返回通过保守阈值的裸编号文件。

    条件：同一归一中文标题、不同年份不超过一个、至少 5 个不同集号且严格从 1 连续到 N。
    同剧名的显式集号成员（`SxxEyy` / `第NN集` / `EP`）参与集号连续性与补零证据但不进入结果；
    5~11 集短序列要求 1~9 号由显式集号或补零裸编号支撑，12 集以上长序列凭长度与连续性采信。
    """
    clusters: Dict[str, Dict[str, Any]] = {}
    for filename in filenames:
        if not is_video_file(filename):
            continue
        base = str(filename or "").replace("\\", "/").split("/")[-1]
        parsed_episode = parse_episode(base, 1)
        resolved_title, resolved_year = resolve_title_year(base)
        member: Optional[Dict[str, Any]] = None
        supports_padding = False
        if parsed_episode["episode"] > 0:
            if not is_valid_bare_sequence_title(resolved_title):
                continue
            member = {
                "filename": filename,
                "title": resolved_title,
                "episode": parsed_episode["episode"],
                "endEpisode": parsed_episode["endEpisode"],
                "bare": False,
            }
            supports_padding = True
        else:
            range_hit = trailing_bare_range(resolved_title)
            if range_hit is not None:
                range_title = resolve_title_year(range_hit["title"])[0]
                if not is_valid_bare_sequence_title(range_title):
                    continue
                member = {
                    "filename": filename,
                    "title": range_title,
                    "episode": range_hit["start"],
                    "endEpisode": range_hit["end"],
                    "bare": True,
                }
                supports_padding = bool(range_hit["padded"])
            else:
                trailing = trailing_bare_episode(resolved_title)
                if trailing is None:
                    continue
                title = resolve_title_year(trailing["title"])[0]
                if not is_valid_bare_sequence_title(title):
                    continue
                member = {
                    "filename": filename,
                    "title": title,
                    "episode": trailing["episode"],
                    "endEpisode": 0,
                    "bare": True,
                }
                supports_padding = bool(trailing["padded"])
        key = re.sub(r"[\s._-]+", "", member["title"]).lower()
        cluster = clusters.get(key)
        if cluster is None:
            cluster = {
                "title": member["title"],
                "years": set(),
                "episodes": {},
                "singles": set(),
                "members": [],
            }
            clusters[key] = cluster
        if resolved_year:
            cluster["years"].add(resolved_year)
        covered_end = (
            member["endEpisode"]
            if member["endEpisode"] > member["episode"] and member["endEpisode"] - member["episode"] <= 50
            else member["episode"]
        )
        for episode in range(member["episode"], covered_end + 1):
            supported = cluster["episodes"].get(episode) is True or supports_padding
            cluster["episodes"][episode] = supported
        if member["endEpisode"] == 0:
            cluster["singles"].add(member["episode"])
        cluster["members"].append(member)

    result: Dict[str, Dict[str, Any]] = {}
    for cluster in clusters.values():
        if len(cluster["years"]) > 1:
            continue
        numbers = sorted(cluster["episodes"].keys())
        count = len(numbers)
        if count < BARE_SEQUENCE_MIN_EPISODES or numbers[0] != 1 or numbers[-1] != count:
            continue
        # 序列必须主要由单集文件站住：纯合集包（电影1-2/3-4/5-6）不能靠范围证据凑成剧集。
        if len(cluster["singles"]) < BARE_SEQUENCE_MIN_EPISODES:
            continue
        if count < BARE_SEQUENCE_LONG_EPISODES:
            for episode in range(1, min(9, count) + 1):
                if cluster["episodes"].get(episode) is not True:
                    break
            else:
                pass
            if any(cluster["episodes"].get(episode) is not True for episode in range(1, min(9, count) + 1)):
                continue
        shared_year = next(iter(cluster["years"])) if len(cluster["years"]) == 1 else ""
        for member in cluster["members"]:
            if member["bare"]:
                result[member["filename"]] = {
                    "title": cluster["title"],
                    "episode": member["episode"],
                    "year": shared_year,
                    "endEpisode": member["endEpisode"],
                }
    return result


def season_of_folder(folder: str) -> int:
    """季目录记号 → 季号；`Season 1` / `S01` / `第1季`，其余 -1。"""
    trimmed = str(folder or "").strip()
    long_form = re.match(r"^[Ss]eason[\s._-]*(\d{1,3})$", trimmed)
    if long_form:
        return int(long_form.group(1))
    short_form = re.match(r"^[Ss](\d{1,3})$", trimmed)
    if short_form:
        return int(short_form.group(1))
    chinese = re.match(r"^第\s*(\d{1,3})\s*季$", trimmed)
    if chinese:
        return int(chinese.group(1))
    return -1


def _normalize_separators(value: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[._\-]+", " ", str(value or ""))).strip().lower()


def _is_weak_folder_name(folder: str) -> bool:
    normalized = _normalize_separators(folder)
    if len(str(folder or "").strip()) < 2 or not normalized:
        return True
    if normalized.isdigit():
        return True
    if season_of_folder(folder) >= 0:
        return True
    if re.fullmatch(r"\d+\s?[集话話]", normalized):
        return True
    if normalized in _WEAK_FOLDER_WORDS or normalized in _NOISE_FOLDER_WORDS:
        return True
    compact = re.sub(r"[\s._-]+", "", str(folder or "").strip().lower())
    if compact and _TECH_FOLDER_TOKEN.match(compact):
        return True
    return False


def _parent_folders(file_name: str, folder_hint: str = "") -> List[str]:
    """由近到远的父目录列表：路径里的父目录 + 分享目录提示（提示可以是单层目录名或含层级路径）。"""
    segments = str(file_name or "").replace("\\", "/").split("/")
    folders = [segment.strip() for segment in reversed(segments[:-1]) if segment.strip()]
    hint = str(folder_hint or "").strip()
    if hint:
        hint_parts = [part.strip() for part in hint.replace("\\", "/").split("/") if part.strip()]
        for part in reversed(hint_parts):
            if not is_video_file(part) and part not in folders:
                folders.append(part)
    return folders


def episode_form_folder_context(folders: Sequence[str]) -> Optional[Dict[str, Any]]:
    """集名形态的目录上下文：纯季目录（Season 1）跳过做剧名但提供季号；首个非弱目录剥掉尾部季段后作为剧名。"""
    season = -1
    for folder in folders[:ORGANIZE_CONTEXT_DEPTH]:
        if season < 0:
            direct = season_of_folder(folder)
            season = direct if direct >= 0 else (season_number_from_text(folder) if season_number_from_text(folder) is not None else -1)
    for folder in folders[:ORGANIZE_CONTEXT_DEPTH]:
        if season_of_folder(folder) >= 0 or _is_weak_folder_name(folder):
            continue
        stripped = _FOLDER_SEASON_SUFFIX.sub("", folder)
        stripped = _FOLDER_LEADING_BRACKETS_TAIL.sub("", stripped).strip()
        if len(stripped) < 2 or _EPISODE_FORM_GENERIC_FOLDER.match(stripped):
            continue
        resolved_title, resolved_year = resolve_title_year(stripped)
        if (
            len(resolved_title) < 2
            or is_weak_loose_title(resolved_title)
            or _is_weak_folder_name(resolved_title)
        ):
            continue
        return {"title": resolved_title, "year": resolved_year, "season": season}
    return None


def episode_form_group_map(
    filenames: Sequence[str],
    folder_hint: str = "",
) -> Dict[str, Dict[str, Any]]:
    """同目录集名形态聚合：文件名「集号 + 集名」且目录有非弱剧名时命中。"""
    result: Dict[str, Dict[str, Any]] = {}
    candidates: Dict[str, Dict[str, Any]] = {}
    episodes: set = set()
    # 路径里各自可能在不同父目录下：按文件名所在目录分别取目录上下文。
    for file_name in filenames:
        if not is_video_file(file_name):
            continue
        folders = _parent_folders(file_name, folder_hint)
        context = episode_form_folder_context(folders)
        if context is None:
            continue
        fallback_season = context["season"] if context["season"] >= 0 else 1
        base = str(file_name or "").replace("\\", "/").split("/")[-1]
        parsed_episode = parse_episode(base, fallback_season)
        if parsed_episode["episode"] <= 0:
            continue
        resolved_title, _year = resolve_title_year(base)
        episode_title = _episode_title_after_prefix(resolved_title)
        if not episode_title or cjk_character_count(episode_title) < 1 or is_weak_loose_title(episode_title):
            continue
        if file_has_explicit_season_episode(base):
            season = parsed_episode["season"]
        elif context["season"] >= 0:
            season = context["season"]
        else:
            season = parsed_episode["season"] if parsed_episode["season"] > 0 else 1
        candidates[file_name] = {
            "title": context["title"],
            "year": context["year"],
            "season": season,
            "episode": parsed_episode["episode"],
            "endEpisode": parsed_episode["endEpisode"],
            "contextSeason": context["season"],
        }
        episodes.add(parsed_episode["episode"])
    # 目录无季标记时按目录分组检查：每组不同集号 ≥3 才采信；目录带季标记时单集也采信。
    by_context: Dict[str, List[str]] = {}
    context_cache: Dict[str, Optional[Dict[str, Any]]] = {}
    for file_name, hit in candidates.items():
        folders = _parent_folders(file_name, folder_hint)
        key = "|".join(folders[:ORGANIZE_CONTEXT_DEPTH])
        context_cache[key] = episode_form_folder_context(folders)
        by_context.setdefault(key, []).append(file_name)
    for key, names in by_context.items():
        context = context_cache.get(key)
        if context and context["season"] < 0:
            distinct = {candidates[name]["episode"] for name in names}
            if len(distinct) < 3:
                continue
        for name in names:
            result[name] = candidates[name]
    return result


def episode_from_hint(file_name: str, parsed: Dict[str, Any], fallback_season: int) -> Dict[str, Any]:
    base = str(file_name or "").replace("\\", "/").split("/")[-1]
    season = parsed.get("season") or fallback_season or 1
    episode = parsed.get("episode") or 0
    end_episode = parsed.get("endEpisode") or 0
    text = _season_episode_text(int(season), int(episode), int(end_episode)) if episode > 0 else ""
    return {**parsed, "season": int(season), "episode": int(episode), "endEpisode": int(end_episode), "text": text}


def format_episode(season: int, episode: int, end_episode: int = 0) -> str:
    return _season_episode_text(int(season), int(episode), int(end_episode or 0))


def season_episode_summary(
    episodes: Iterable[Tuple[int, int, int]],
) -> str:
    """把 (season, episode, endEpisode) 汇总成 `S01E01-E12` / `S01-S02`；空返回 ''。"""
    grouped: Dict[int, List[Tuple[int, int]]] = {}
    for season, episode, end_episode in episodes:
        if episode <= 0:
            continue
        grouped.setdefault(int(season), []).append((int(episode), max(int(episode), int(end_episode or 0))))
    if not grouped:
        return ""
    seasons = sorted(grouped.keys())
    if len(seasons) == 1:
        season = seasons[0]
        starts = [item[0] for item in grouped[season]]
        ends = [item[1] for item in grouped[season]]
        return format_episode(season, min(starts), max(ends))
    return f"S{seasons[0]:02d}-S{seasons[-1]:02d}"


def analyze_group(
    file_names: Sequence[str],
    folder_hint: str = "",
) -> Dict[str, Any]:
    """整组识别：返回每个视频的标题/类型/季集、组标题与季集汇总（供投稿识别与臻影草稿共用）。"""
    videos = [name for name in file_names if is_video_file(name)]
    bare_hits = bare_sequence_map(videos)
    episode_forms = episode_form_group_map(videos, folder_hint)
    per_file: Dict[str, Dict[str, Any]] = {}
    folder_season = -1
    context_title = ""
    context_year = ""
    for video in videos:
        base = str(video or "").replace("\\", "/").split("/")[-1]
        folders = _parent_folders(video, folder_hint)
        context = episode_form_folder_context(folders)
        if context is not None:
            if context["season"] >= 0 and folder_season < 0:
                folder_season = context["season"]
            if not context_title and context["title"]:
                context_title = context["title"]
                context_year = context["year"]
        path_season = season_of_folder(folders[0]) if folders else -1
        if path_season < 0:
            for folder in folders[:ORGANIZE_CONTEXT_DEPTH]:
                path_season = season_of_folder(folder)
                if path_season < 0:
                    detected = season_number_from_text(folder)
                    path_season = detected if detected is not None else -1
                if path_season >= 0:
                    break
        parsed = parse_episode(base, path_season if path_season >= 0 else 1)
        if (
            path_season >= 0
            and parsed["episode"] > 0
            and not file_has_explicit_season_episode(base)
        ):
            parsed = episode_from_hint(base, parsed, path_season)
        resolved_title, resolved_year = resolve_title_year(base)
        entry: Dict[str, Any] = {
            "title": resolved_title,
            "year": resolved_year,
            "season": int(parsed["season"] or 1),
            "episode": int(parsed["episode"] or 0),
            "endEpisode": int(parsed["endEpisode"] or 0),
            "text": str(parsed.get("text") or ""),
            "kind": "tv" if parsed["episode"] > 0 or looks_like_tv(base) else "movie",
        }
        bare_hit = bare_hits.get(video)
        if bare_hit is not None:
            season = path_season if path_season > 0 else (parsed["season"] if parsed["season"] > 0 else 1)
            entry.update({
                "title": bare_hit["title"],
                "year": bare_hit["year"] or resolved_year,
                "season": season,
                "episode": bare_hit["episode"],
                "endEpisode": bare_hit["endEpisode"],
                "text": format_episode(season, bare_hit["episode"], bare_hit["endEpisode"]),
                "kind": "tv",
                "bareSequence": True,
            })
        form_hit = episode_forms.get(video)
        if form_hit is not None and bare_hit is None:
            entry.update({
                "title": form_hit["title"],
                "year": form_hit["year"] or resolved_year,
                "season": form_hit["season"],
                "episode": form_hit["episode"],
                "endEpisode": form_hit["endEpisode"],
                "text": format_episode(form_hit["season"], form_hit["episode"], form_hit["endEpisode"]),
                "kind": "tv",
                "episodeForm": True,
            })
        per_file[video] = entry

    # 组级类型判定（≥半数视频带显式季集/裸序列/集名形态，或裸编号命中）与组标题。
    tv_files = [entry for entry in per_file.values() if entry["kind"] == "tv"]
    group_tv = bool(videos) and (len(tv_files) * 2 >= len(videos))
    group_title = ""
    group_year = ""
    for entry in per_file.values():
        if entry.get("bareSequence"):
            group_title = entry["title"]
            group_year = entry.get("year") or ""
            break
    if not group_title:
        for entry in per_file.values():
            if entry.get("episodeForm"):
                group_title = entry["title"]
                group_year = entry.get("year") or ""
                break
    if not group_title and context_title:
        group_title = context_title
        group_year = group_year or context_year
    if not group_year:
        years = {entry.get("year") for entry in per_file.values() if entry.get("year")}
        if len(years) == 1:
            group_year = next(iter(years))
    summary = season_episode_summary(
        (entry["season"], entry["episode"], entry["endEpisode"])
        for entry in per_file.values()
        if entry["episode"] > 0
    )
    explicit_tv_evidence = any(
        entry["kind"] == "tv" and (entry["episode"] > 0 or looks_like_tv(entry["title"] or ""))
        for entry in per_file.values()
    )
    return {
        "videos": videos,
        "files": per_file,
        "bareSequences": bare_hits,
        "episodeForms": episode_forms,
        "groupTitle": group_title,
        "groupYear": group_year,
        "groupTv": group_tv,
        "seasonEpisode": summary,
        "folderSeason": folder_season,
        "hasTvEvidence": explicit_tv_evidence,
    }


def season_episode_seasons(summary: str) -> List[int]:
    """从 `S01E01-E12` / `S01-S02` 取季号列表（供臻影备注/季号徽记）。"""
    text = str(summary or "").strip()
    if not text:
        return []
    range_match = re.match(r"^S(\d{1,3})\s*-\s*S(\d{1,3})$", text, re.I)
    if range_match:
        start = int(range_match.group(1))
        end = int(range_match.group(2))
        if end < start:
            return [start]
        return list(range(start, end + 1))
    hit = re.search(r"S(\d{1,3})", text, re.I)
    return [int(hit.group(1))] if hit else []