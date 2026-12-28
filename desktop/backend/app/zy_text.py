"""臻影投稿的表单勾选项与备注文案（纯逻辑，无网络）。

移植自 APP 的 `model/ZySubmissionText.ets`，口径逐项对齐：
- 勾选项取站点投稿表单的固定值；备注按 123Cloud 的分享写法拼一行「完整信息」：
  `S01 1080P 蓝光原盘 REMUX FLAC 2.0 内封简繁 + 简/繁日双语字幕[Misaki]`，
  末尾再补音轨语种（如【国英双语】）。
- 事实来源与详情页同源：分辨率 / 编码 / 轨道来自媒体探测，HDR 与杜比视界来自容器字节，
  文件名只负责资源类型与探测失败时的画质兜底。认不出的项一律不写，不补默认值：
  字幕只认探测得到的字幕轨（内封）与同目录的字幕文件（外挂），读不到就不填字幕信息。
- 123Cloud 后端没有本机媒体探测：草稿构建时 facts / extras 传 None，
  勾选与备注由文件名识别 + 同目录字幕文件决定；探测事实与容器补充事实的数据结构
  与 APP 一致，后续接入探测时可直接喂入。

语种顺序不跟容器轨道顺序、也不跟目录文件列表顺序走：一律按 SHORT_ORDER 的权重排序。
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional


# 语种名 → 字幕简称。简繁单列，其余按常见分享写法取首字。
SUBTITLE_SHORT: Dict[str, str] = {
    "简体中文": "简",
    "繁体中文": "繁",
    "中文": "简",
    "英语": "英",
    "日语": "日",
    "韩语": "韩",
    "法语": "法",
    "德语": "德",
    "俄语": "俄",
    "西班牙语": "西",
    "意大利语": "意",
    "葡萄牙语": "葡",
    "阿拉伯语": "阿",
    "泰语": "泰",
    "印地语": "印",
}

# 字幕简称 → 备注里的单语种写法：单字直接接「字幕」会断词，单独出现时写可读名。
SUBTITLE_NOTE_LABEL: Dict[str, str] = {
    "简": "简中",
    "繁": "繁中",
    "英": "英文",
    "日": "日文",
    "韩": "韩文",
    "法": "法文",
    "德": "德文",
    "俄": "俄文",
    "西": "西文",
    "意": "意文",
    "葡": "葡文",
    "阿": "阿文",
    "泰": "泰文",
    "印": "印文",
}

# 语种名 → 音轨简称；中文音轨按分享惯例写「国」。
AUDIO_SHORT: Dict[str, str] = {
    "简体中文": "国",
    "繁体中文": "国",
    "中文": "国",
    "英语": "英",
    "日语": "日",
    "韩语": "韩",
    "法语": "法",
    "德语": "德",
    "俄语": "俄",
    "西班牙语": "西",
    "意大利语": "意",
    "葡萄牙语": "葡",
    "阿拉伯语": "阿",
    "泰语": "泰",
    "印地语": "印",
}

# 语种简称的排序权重：中文（简 / 繁 / 国 / 台 / 粤）在前，随后英语、日语、韩语，其余按常见分享写法次序。
SHORT_ORDER: List[str] = [
    "简", "繁", "国", "台", "粤", "英", "日", "韩", "法", "德", "俄", "西", "意", "葡", "阿", "泰", "印",
]

# 站点字幕勾选项的顺序；备注之外只勾站点真实存在的选项。
SUB_LANG_OPTIONS: List[str] = [
    "生肉", "简中", "繁中", "简英双语", "繁英双语", "简日双语", "繁日双语", "简韩双语", "繁韩双语",
]

# 单条轨里确实同时带两种语言时，才勾对应的双语选项。
BILINGUAL_SUB_LANG: Dict[str, str] = {
    "简+英": "简英双语",
    "繁+英": "繁英双语",
    "简+日": "简日双语",
    "繁+日": "繁日双语",
    "简+韩": "简韩双语",
    "繁+韩": "繁韩双语",
}

# 标题里的简体线索：简 / chs / GB2312 的 GB，以及「中英」「中字」这类只写「中」的写法。
HINT_SIMPLIFIED = re.compile(r"简|chs|(?:^|[^a-z])gb(?:[^a-z]|$)|中(?:英|字|日|韩|双)")

# 标题里的繁体线索。
HINT_TRADITIONAL = re.compile(r"繁|cht|big5")

# 标题里的英语线索：`eng` 按整词匹配，避免把 Bengali 这类词里的 eng 认成英语。
HINT_ENGLISH = re.compile(r"英|english|(?:^|[^a-z])eng(?:[^a-z]|$)")

# 标题里的日语线索。
HINT_JAPANESE = re.compile(r"日|japanese|(?:^|[^a-z])jpn(?:[^a-z]|$)")

# 标题里的韩语线索。
HINT_KOREAN = re.compile(r"韩|korean|(?:^|[^a-z])kor(?:[^a-z]|$)")

# 音轨标题里的国语线索：国语 / 国配 / 普通话 / mandarin，以及「国英」「国粤」这类把「国」写在合写前面的写法。
HINT_MANDARIN = re.compile(r"国语|国配|普通话|mandarin|国(?:英|粤|台|日|韩|双)")

# 常见语种识别表：顺序即优先级，简繁必须排在「中文」之前（与 APP TrackLabels 一致）。
COMMON_LANGUAGES = [
    ("简体中文", ["简体", "simplified", "zh-hans", "zh-cn", "chs"]),
    ("繁体中文", ["繁体", "繁體", "traditional", "zh-hant", "zh-tw", "cht"]),
    ("中文", ["中文", "chinese", "国语", "普通话", "粤语", "cantonese"]),
    ("英语", ["英语", "英語", "英文", "english"]),
    ("日语", ["日语", "日本語", "japanese"]),
    ("韩语", ["韩语", "韩文", "한국어", "korean"]),
    ("德语", ["德语", "deutsch", "german"]),
    ("法语", ["法语", "français", "francais", "french"]),
    ("意大利语", ["意大利语", "italiano", "italian"]),
    ("西班牙语", ["西班牙语", "español", "espanol", "castellano", "spanish"]),
    ("葡萄牙语", ["葡萄牙语", "português", "portugues", "portuguese"]),
    ("俄语", ["俄语", "русский", "russian"]),
    ("阿拉伯语", ["阿拉伯语", "العربية", "arabic"]),
    ("捷克语", ["捷克语", "čeština", "cestina", "czech"]),
    ("斯洛伐克语", ["斯洛伐克语", "slovenčina", "slovencina", "slovak"]),
    ("斯洛文尼亚语", ["斯洛文尼亚语", "slovenščina", "slovenscina", "slovenian"]),
    ("丹麦语", ["丹麦语", "dansk", "danish"]),
    ("瑞典语", ["瑞典语", "svenska", "swedish"]),
    ("挪威语", ["挪威语", "norsk", "norwegian"]),
    ("芬兰语", ["芬兰语", "suomi", "finnish"]),
    ("荷兰语", ["荷兰语", "nederlands", "dutch"]),
    ("希腊语", ["希腊语", "ελληνικά", "greek"]),
    ("匈牙利语", ["匈牙利语", "magyar", "hungarian"]),
    ("波兰语", ["波兰语", "polski", "polish"]),
    ("罗马尼亚语", ["罗马尼亚语", "română", "romana", "romanian"]),
    ("土耳其语", ["土耳其语", "türkçe", "turkce", "turkish"]),
    ("乌克兰语", ["乌克兰语", "українська", "ukrainian"]),
    ("希伯来语", ["希伯来语", "עברית", "hebrew"]),
    ("泰语", ["泰语", "ไทย", "thai"]),
    ("越南语", ["越南语", "tiếng việt", "vietnamese"]),
    ("印地语", ["印地语", "हिन्दी", "hindi"]),
    ("印尼语", ["印尼语", "bahasa indonesia", "indonesian"]),
    ("马来语", ["马来语", "bahasa melayu", "malay"]),
    ("波斯语", ["波斯语", "فارسی", "persian", "farsi"]),
    ("克罗地亚语", ["克罗地亚语", "hrvatski", "croatian"]),
    ("塞尔维亚语", ["塞尔维亚语", "srpski", "serbian"]),
    ("保加利亚语", ["保加利亚语", "български", "bulgarian"]),
    ("加泰罗尼亚语", ["加泰罗尼亚语", "català", "catalan"]),
    ("菲律宾语", ["菲律宾语", "filipino", "tagalog"]),
]

LANGUAGE_LABELS: Dict[str, str] = {
    "chs": "简体中文", "sc": "简体中文", "zh-cn": "简体中文", "zh-hans": "简体中文", "zh-sg": "简体中文",
    "cht": "繁体中文", "tc": "繁体中文", "zh-tw": "繁体中文", "zh-hk": "繁体中文", "zh-hant": "繁体中文",
    "zh": "中文", "chi": "中文", "zho": "中文", "cn": "中文", "cmn": "中文",
    "en": "英语", "eng": "英语",
    "ja": "日语", "jpn": "日语",
    "ko": "韩语", "kor": "韩语",
    "fr": "法语", "fra": "法语", "fre": "法语",
    "de": "德语", "deu": "德语", "ger": "德语",
    "ru": "俄语", "rus": "俄语",
    "es": "西班牙语", "spa": "西班牙语",
    "pt": "葡萄牙语", "por": "葡萄牙语",
    "it": "意大利语", "ita": "意大利语",
    "ar": "阿拉伯语", "ara": "阿拉伯语",
    "cs": "捷克语", "cze": "捷克语", "ces": "捷克语",
    "sk": "斯洛伐克语", "slo": "斯洛伐克语", "slk": "斯洛伐克语",
    "sl": "斯洛文尼亚语", "slv": "斯洛文尼亚语",
    "da": "丹麦语", "dan": "丹麦语",
    "sv": "瑞典语", "swe": "瑞典语",
    "no": "挪威语", "nor": "挪威语", "nb": "挪威语", "nob": "挪威语",
    "fi": "芬兰语", "fin": "芬兰语",
    "nl": "荷兰语", "dut": "荷兰语", "nld": "荷兰语",
    "el": "希腊语", "gre": "希腊语", "ell": "希腊语",
    "hu": "匈牙利语", "hun": "匈牙利语",
    "pl": "波兰语", "pol": "波兰语",
    "ro": "罗马尼亚语", "rum": "罗马尼亚语", "ron": "罗马尼亚语",
    "tr": "土耳其语", "tur": "土耳其语",
    "uk": "乌克兰语", "ukr": "乌克兰语",
    "he": "希伯来语", "heb": "希伯来语", "iw": "希伯来语",
    "th": "泰语", "tha": "泰语",
    "vi": "越南语", "vie": "越南语",
    "hi": "印地语", "hin": "印地语",
    "id": "印尼语", "ind": "印尼语",
    "ms": "马来语", "may": "马来语", "msa": "马来语",
    "fa": "波斯语", "per": "波斯语", "fas": "波斯语",
    "hr": "克罗地亚语", "hrv": "克罗地亚语",
    "sr": "塞尔维亚语", "srp": "塞尔维亚语",
    "bg": "保加利亚语", "bul": "保加利亚语",
    "ca": "加泰罗尼亚语", "cat": "加泰罗尼亚语",
    "tl": "菲律宾语", "fil": "菲律宾语",
    "und": "未标注",
}

_CLASSIFIED_LABELS = {label for label, _words in COMMON_LANGUAGES}

# 字幕文件扩展名（与 APP FileTypeAssets 的 SUBTITLE 分类一致；lrc 也归字幕分类）。
SUBTITLE_EXTENSIONS = {
    "ass", "dfxp", "idx", "sami", "sbv", "scc", "smi", "srt", "ssa", "sub", "sup", "ttml", "vtt",
}


def language_label(code: str) -> str:
    key = str(code or "").lower().replace("_", "-")
    return LANGUAGE_LABELS.get(key, str(code or ""))


def common_track_language(name: str) -> str:
    value = str(name or "").lower()
    for label, words in COMMON_LANGUAGES:
        if any(word in value for word in words):
            return label
    return ""


def track_language_name(track: Dict[str, Any]) -> str:
    lang = str(track.get("lang") or "").strip()
    if lang:
        label = language_label(lang)
        if label != "未标注" and label in _CLASSIFIED_LABELS:
            return label
    return common_track_language(str(track.get("title") or ""))


def zy_size_text(bytes_value: Any) -> str:
    """站点「大小」字段口径：`87.2G` / `512M` / `3.4T`，整数不带小数。"""
    try:
        value = float(bytes_value or 0)
    except (TypeError, ValueError):
        return ""
    if value != value or value <= 0:
        return ""
    units = ["B", "K", "M", "G", "T"]
    unit = 0
    while value >= 1024 and unit < len(units) - 1:
        value /= 1024
        unit += 1
    rounded = round(value * 10) / 10
    text = str(int(rounded)) if float(rounded).is_integer() else f"{rounded:.1f}"
    return f"{text}{units[unit]}"


def _empty_facts() -> Dict[str, Any]:
    return {
        "width": 0, "height": 0, "videoCodecRaw": "", "videoCodecProfile": "",
        "audioCodecRaw": "", "audioCodecProfile": "", "audioChannels": 0,
        "audioTrackCount": 0, "audioTrackNames": [], "audioTracks": [],
        "durationMs": 0, "frameRate": 0, "subtitleTrackCount": 0,
        "subtitleTrackNames": [], "subtitleTracks": [], "fileFormat": "",
        "pixelFormat": "", "colorPrimaries": "", "colorTransfer": "", "colorSpace": "",
        "audioSampleRate": 0, "audioChannelLayout": "",
    }


def _empty_extras() -> Dict[str, Any]:
    return {
        "videoBitDepth": 0, "dolbyVision": False, "dolbyVisionProfile": 0,
        "dolbyVisionCompat": 0, "interlaced": False, "transferPQ": False,
        "transferHLG": False, "hdr10Plus": False, "hdrVivid": False,
    }


def _normalize_input(input_data: Dict[str, Any]) -> Dict[str, Any]:
    data = {
        "fileName": "Movie.2024.2160p.mkv",
        "videoFormat": "", "resourceType": "", "effect": "", "seasons": [],
        "audioCodec": "", "videoCodec": "", "videoBit": "", "fps": "", "webSource": "",
        "facts": None, "extras": None, "sidecarSubtitles": [],
    }
    data.update(input_data or {})
    if isinstance(data.get("facts"), dict):
        data["facts"] = {**_empty_facts(), **data["facts"]}
    if isinstance(data.get("extras"), dict):
        data["extras"] = {**_empty_extras(), **data["extras"]}
    data["sidecarSubtitles"] = list(data.get("sidecarSubtitles") or [])
    data["seasons"] = list(data.get("seasons") or [])
    return data


def video_codec_label(raw: str) -> str:
    text = str(raw or "").lower()
    if not text:
        return ""
    exact = {
        "avc1": "AVC", "avc2": "AVC", "avc3": "AVC", "avc4": "AVC",
        "dva1": "AVC", "dvav": "AVC", "h264": "AVC",
        "hev1": "HEVC", "hvc1": "HEVC", "dvh1": "HEVC", "dvhe": "HEVC", "hevc": "HEVC",
        "av01": "AV1", "av1": "AV1",
        "vvc1": "VVC", "vvi1": "VVC", "vvc": "VVC", "h266": "VVC",
        "vp09": "VP9", "vp9": "VP9", "vp8": "VP8",
        "mp4v": "MPEG4", "mpeg4": "MPEG4",
        "mpeg2video": "MPEG-2", "vc1": "VC-1",
        "avs3": "AVS3", "avs2": "AVS2",
    }.get(text)
    if exact:
        return exact
    if "hevc" in text or "h.265" in text or "h265" in text:
        return "HEVC"
    if "avc" in text or "h.264" in text or "h264" in text:
        return "AVC"
    if "av1" in text:
        return "AV1"
    if "vvc" in text or "h.266" in text or "h266" in text:
        return "VVC"
    if "vp9" in text:
        return "VP9"
    if "mpeg-2" in text or "mpeg2" in text:
        return "MPEG-2"
    if "mpeg-4" in text or "mpeg4" in text or "mp4v" in text or "xvid" in text or "divx" in text:
        return "MPEG4"
    if "vc-1" in text or "vc1" in text:
        return "VC-1"
    if "avs3" in text:
        return "AVS3"
    if "avs2" in text:
        return "AVS2"
    return ""


def audio_codec_label(raw: str, profile: str = "") -> str:
    text = str(raw or "").lower()
    detail = str(profile or "").lower()
    if not text:
        return ""
    enhanced_ac3 = any(
        token in text
        for token in ("e-ac-3", "eac-3", "eac3", "ec-3", "dd+", "ddp", "dolby digital plus")
    ) or "eac3" in detail
    if "atmos" in detail or "atmos" in text:
        if "truehd" in detail or "mlpfba" in detail or "truehd" in text:
            return "TrueHD.Atmos"
        return "DDP.Atmos" if enhanced_ac3 else "Atmos"
    if enhanced_ac3:
        return "DDP"
    if "ac-3" in text or "ac3" in text or "dolby digital" in text:
        return "DD"
    if "truehd" in text:
        return "TrueHD"
    if text == "dca" or "dts" in text:
        if "dts:x" in detail or "dtsx" in detail or detail == "x":
            return "DTS:X"
        if "express" in detail:
            return "DTS Express"
        if "hd ma" in detail or "master audio" in detail or ("hd" in text and "ma" in text):
            return "DTS-HD MA"
        if "hra" in detail or "high resolution" in detail:
            return "DTS-HD HRA"
        if "dtsh" in text or "dtsl" in text:
            return "DTS-HD MA"
        return "DTS"
    if "he-aac" in text or "heaac" in text or "he-aac" in detail or "heaac" in detail or "sbr" in detail:
        return "HE-AAC"
    if "aac" in text or text == "mp4a":
        return "AAC"
    if "flac" in text:
        return "FLAC"
    if "opus" in text:
        return "Opus"
    if "pcm" in text or "sowt" in text or "twos" in text:
        return "LPCM"
    if "vorbis" in text:
        return "Vorbis"
    if "alac" in text:
        return "ALAC"
    if "ape" in text or "monkey" in text:
        return "APE"
    if "layer 1" in detail or re.search(r"\bmp1\b", text):
        return "MP1"
    if "layer 2" in detail or re.search(r"\bmp2\b", text):
        return "MP2"
    if "mp3" in text or text.endswith("/l3"):
        return "MP3"
    if "av3a" in text:
        return "AV3A"
    return ""


def channels_label(channels: Any, layout: str = "") -> str:
    text = str(layout or "").strip()
    parts = re.match(r"^(\d+)\.(\d+)(?:\.(\d+))?$", text)
    if parts:
        bed = int(parts.group(1))
        lfe = int(parts.group(2))
        height = int(parts.group(3)) if parts.group(3) is not None else 0
        if bed > 0 and lfe >= 0 and height >= 0:
            return f"{bed}.{lfe}" + (f".{height}" if height > 0 else "")
    try:
        count = int(channels or 0)
    except (TypeError, ValueError):
        count = 0
    if count >= 8:
        return "7.1"
    if count >= 6:
        return "5.1"
    if count == 2:
        return "2.0"
    if count == 1:
        return "1.0"
    return ""


def dolby_vision_label(profile: Any, compat: Any) -> str:
    try:
        p = int(profile or 0)
        c = int(compat or 0)
    except (TypeError, ValueError):
        return "DV"
    if p <= 0:
        return "DV"
    if p == 8 and c in (1, 2, 4):
        return f"DV.P8.{c}"
    return f"DV.P{p}"


def normalize_fps_label(value: str) -> str:
    return re.sub(r"fps$", "FPS", str(value or "").strip(), flags=re.I)


def zy_submission_tags(input_data: Dict[str, Any]) -> Dict[str, Any]:
    """表单勾选项 + 备注文案：一份输入同时产出，两边口径一致。"""
    data = _normalize_input(input_data)
    facts = data["facts"]
    container_tracks: List[Dict[str, Any]] = facts["subtitleTracks"] if facts else []
    audio_tracks: List[Dict[str, Any]] = facts["audioTracks"] if facts else []
    sidecar_names: List[str] = data["sidecarSubtitles"]
    sidecar_shorts = _name_shorts(sidecar_names)

    # 字幕只认探测得到的事实：容器里有字幕轨就是内封，同目录有字幕文件就是外挂；
    # 什么都读不到就不填字幕信息（烧进画面的内嵌在容器里没有痕迹，探测不出来）。
    subtitles: List[str] = []
    if container_tracks:
        if _web_multi_language_subtitles(data, container_tracks):
            chinese = _chinese_subtitle_shorts(container_tracks)
            effect = "特效" if _has_effect_subtitle(container_tracks) else ""
            subtitles.append(f"内封{_singles_phrase(chinese)}{effect}字幕")
        else:
            subtitles.append(f"内封{_container_phrase(container_tracks)}")
    if sidecar_names:
        subtitles.append(f"外挂{_singles_phrase(sidecar_shorts)}字幕")

    tech = " ".join(
        value
        for value in [
            _season_note_text(data["seasons"]),
            _resolution_tier(data),
            _source_note_text(data["fileName"], data["resourceType"]),
            str(data["webSource"] or ""),
            _effect_note_text(data),
            normalize_fps_label(data["fps"]),
            _bit_depth_note_text(data),
            _video_codec_note_text(data),
            _audio_note_text(data),
        ]
        if value
    )

    # 字幕与音轨各自成项、都进【】，音轨排在字幕后面。
    items: List[str] = []
    if subtitles:
        items.append("，".join(subtitles))
    audio = _audio_text(audio_tracks)
    if audio:
        items.append(audio)
    bracketed = "".join(f"【{value}】" for value in items)

    return {
        "resolution": _resolution_tags(data),
        "channel": _channel_tags(data["fileName"], data["resourceType"]),
        "subLang": _sub_lang_tags(container_tracks, sidecar_names),
        "subType": _sub_type_tags(bool(container_tracks), bool(sidecar_names)),
        "note": " ".join(value for value in [tech, bracketed] if value),
    }


# ---------- 备注里的技术项 ----------


def _season_note_text(seasons: Iterable[Any]) -> str:
    unique: List[int] = []
    for value in seasons or []:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if isinstance(value, bool):
            continue
        if float(value) == number and number >= 0 and number not in unique:
            unique.append(number)
    unique.sort()
    if not unique:
        return ""
    mark = lambda value: f"S{value:02d}"
    parts: List[str] = []
    start = unique[0]
    previous = unique[0]
    for index in range(1, len(unique) + 1):
        value = unique[index] if index < len(unique) else -1
        if value == previous + 1:
            previous = value
            continue
        parts.append(mark(start) if start == previous else f"{mark(start)}-{mark(previous)}")
        start = value
        previous = value
    return "+".join(parts)


def _source_note_text(file_name: str, resource_type: str) -> str:
    name = str(file_name or "").lower()
    if name.endswith(".iso") or "bdmv" in name:
        return "蓝光原盘 ISO"
    kind = str(resource_type or "").lower()
    if "remux" in kind:
        return "蓝光原盘 REMUX"
    if "webrip" in kind:
        return "WEBRip"
    if "web" in kind:
        return "WEB-DL"
    if "hdtv" in kind:
        return "HDTV"
    if "bluray" in kind or "bdrip" in kind:
        return "蓝光原盘压制"
    return ""


def _audio_note_text(data: Dict[str, Any]) -> str:
    facts = data["facts"]
    if facts and facts["audioCodecRaw"]:
        codec = audio_codec_label(facts["audioCodecRaw"], facts["audioCodecProfile"])
        channels = channels_label(facts["audioChannels"], facts["audioChannelLayout"])
        return f"{codec} {channels}".strip()
    return str(data["audioCodec"] or "").strip()


def _video_codec_note_text(data: Dict[str, Any]) -> str:
    facts = data["facts"]
    if facts and facts["videoCodecRaw"]:
        return video_codec_label(facts["videoCodecRaw"])
    return str(data["videoCodec"] or "").strip()


def _bit_depth_note_text(data: Dict[str, Any]) -> str:
    extras = data["extras"]
    if extras and int(extras.get("videoBitDepth") or 0) > 8:
        return f"{int(extras['videoBitDepth'])}bit"
    return str(data["videoBit"] or "").strip()


def _effect_key(value: str) -> str:
    return re.sub(r"[\s._-]+", "", str(value or "")).upper()


def _push_effect_unique(items: List[str], value: str) -> None:
    key = _effect_key(value)
    if key and not any(_effect_key(item) == key for item in items):
        items.append(value)


def _effect_has_token(effect: str, key: str) -> bool:
    return any(_effect_key(token) == key for token in str(effect or "").strip().split())


def _superseded_effect_token(token: str, data: Dict[str, Any]) -> bool:
    extras = data["extras"]
    if not extras:
        return False
    key = _effect_key(token)
    # HDR Vivid 的容器色彩仍是 PQ，不能只按 PQ 认成 HDR10。
    vivid = bool(extras.get("hdrVivid")) or _effect_has_token(data["effect"], "HDRVIVID")
    if extras.get("dolbyVision") and re.match(r"^(?:DV|DOVI|DOLBYVISION)", key):
        return True
    if extras.get("dolbyVision") and int(extras.get("dolbyVisionProfile") or 0) > 0 and key in {"HDR10", "HLG"}:
        return True
    if key == "HDR10" and ((extras.get("transferPQ") or extras.get("hdr10Plus")) or (vivid and not extras.get("dolbyVision"))):
        return True
    if key == "HDR" and (
        extras.get("transferPQ") or extras.get("transferHLG") or extras.get("hdr10Plus") or extras.get("hdrVivid")
        or (extras.get("dolbyVision") and int(extras.get("dolbyVisionProfile") or 0) > 0)
    ):
        return True
    if extras.get("hdr10Plus") and re.match(r"^(?:HDR10\+?|HDR10PLUS)$", key):
        return True
    if extras.get("transferHLG") and key == "HLG":
        return True
    return bool(extras.get("hdrVivid")) and key == "HDRVIVID"


def _effect_note_text(data: Dict[str, Any]) -> str:
    extras = data["extras"]
    parts: List[str] = []
    filename_vivid = _effect_has_token(data["effect"], "HDRVIVID")
    if extras:
        dv_has_profile = bool(extras.get("dolbyVision")) and int(extras.get("dolbyVisionProfile") or 0) > 0
        vivid = bool(extras.get("hdrVivid")) or filename_vivid
        if extras.get("dolbyVision"):
            _push_effect_unique(parts, dolby_vision_label(extras.get("dolbyVisionProfile"), extras.get("dolbyVisionCompat")))
        if extras.get("hdr10Plus"):
            _push_effect_unique(parts, "HDR10+")
        elif extras.get("transferPQ") and not dv_has_profile and not vivid:
            _push_effect_unique(parts, "HDR10")
        if extras.get("transferHLG") and not dv_has_profile:
            _push_effect_unique(parts, "HLG")
        if extras.get("hdrVivid"):
            _push_effect_unique(parts, "HDR.Vivid")
    for token in str(data["effect"] or "").strip().split():
        if not token or _superseded_effect_token(token, data):
            continue
        _push_effect_unique(parts, normalize_fps_label(token))
    return " ".join(parts)


def _push_unique(items: List[str], value: str) -> None:
    if value and value not in items:
        items.append(value)


def _short_rank(short: str) -> int:
    return SHORT_ORDER.index(short) if short in SHORT_ORDER else len(SHORT_ORDER)


def _ordered_shorts(shorts: Iterable[str]) -> List[str]:
    return sorted(list(shorts), key=_short_rank)


def _resolution_tier(data: Dict[str, Any]) -> str:
    facts = data["facts"]
    if facts and facts["width"] > 0 and facts["height"] > 0:
        long_side = max(facts["width"], facts["height"])
        short_side = min(facts["width"], facts["height"])
        if long_side >= 7680 or short_side >= 4320:
            return "8K"
        if long_side >= 3840 or short_side >= 2160:
            return "4K"
        if long_side >= 2560 or short_side >= 1440:
            return "2K"
        if short_side >= 1080 or long_side >= 1920:
            return "1080P"
        if short_side >= 720:
            return "720P"
        return "480P"
    fmt = str(data["videoFormat"] or "").lower()
    if "8k" in fmt or "4320" in fmt:
        return "8K"
    if "2160" in fmt or "4k" in fmt:
        return "4K"
    if "1440" in fmt or "2k" in fmt:
        return "2K"
    if "1080" in fmt:
        return "1080P"
    if "720" in fmt:
        return "720P"
    if "576" in fmt or "540" in fmt or "480" in fmt:
        return "480P"
    return ""


def _resolution_tags(data: Dict[str, Any]) -> List[str]:
    tier = _resolution_tier(data)
    if not tier:
        return []
    if tier == "4K":
        if _has_dolby_vision(data):
            return ["4K DoVi"]
        if _has_hdr(data):
            return ["4K HDR"]
    return [tier]


def _has_dolby_vision(data: Dict[str, Any]) -> bool:
    extras = data["extras"]
    if extras and extras.get("dolbyVision"):
        return True
    effect = str(data["effect"] or "").lower()
    return "dv" in effect or "dolby vision" in effect


def _has_hdr(data: Dict[str, Any]) -> bool:
    extras = data["extras"]
    if extras and (
        extras.get("transferPQ") or extras.get("transferHLG") or extras.get("hdr10Plus") or extras.get("hdrVivid")
    ):
        return True
    facts = data["facts"]
    if facts:
        transfer = str(facts.get("colorTransfer") or "").lower()
        if any(token in transfer for token in ("pq", "2084", "hlg", "b67")):
            return True
    return "hdr" in str(data["effect"] or "").lower()


def _channel_tags(file_name: str, resource_type: str) -> List[str]:
    name = str(file_name or "").lower()
    if name.endswith(".iso") or "bdmv" in name or "原盘" in name:
        return ["蓝光原盘 / ISO"]
    kind = str(resource_type or "").lower()
    if "remux" in kind:
        return ["蓝光原盘 / REMUX"]
    if "web" in kind:
        return ["WEB-DL / WEBRip"]
    if "hdtv" in kind:
        return ["HDTV / HDTVRip"]
    if "bluray" in kind or "bdrip" in kind:
        return ["BDRip / BluRayEncode"]
    return []


# ---------- 字幕 / 音轨语种 ----------


def _track_shorts(track: Dict[str, Any]) -> List[str]:
    title = str(track.get("title") or "").lower()
    shorts: List[str] = []
    if HINT_SIMPLIFIED.search(title):
        shorts.append("简")
    if HINT_TRADITIONAL.search(title):
        shorts.append("繁")
    if HINT_ENGLISH.search(title):
        shorts.append("英")
    if HINT_JAPANESE.search(title):
        shorts.append("日")
    if HINT_KOREAN.search(title):
        shorts.append("韩")
    if not shorts:
        label = track_language_name(track)
        short = SUBTITLE_SHORT.get(label, "")
        if short:
            shorts.append(short)
    return shorts


def _name_shorts(names: Iterable[str]) -> List[str]:
    shorts: List[str] = []
    for name in names or []:
        label = common_track_language(name)
        _push_unique(shorts, SUBTITLE_SHORT.get(label, ""))
    return shorts


def _sub_lang_tags(tracks: List[Dict[str, Any]], sidecar_names: List[str]) -> List[str]:
    tags: List[str] = []

    def push_languages(shorts: List[str]) -> None:
        ordered = _ordered_shorts(shorts)
        if len(ordered) == 2:
            bilingual = BILINGUAL_SUB_LANG.get(f"{ordered[0]}+{ordered[1]}", "")
            if bilingual:
                _push_unique(tags, bilingual)
                return
        # 站点没有单独的英文 / 日文等选项时，只保留确凿的中文字幕事实。
        if "简" in ordered:
            _push_unique(tags, "简中")
        if "繁" in ordered:
            _push_unique(tags, "繁中")

    for track in tracks:
        push_languages(_track_shorts(track))
    for name in sidecar_names:
        push_languages(_name_shorts([name]))
    return sorted(tags, key=lambda item: SUB_LANG_OPTIONS.index(item) if item in SUB_LANG_OPTIONS else len(SUB_LANG_OPTIONS))


def _sub_type_tags(has_container: bool, has_sidecar: bool) -> List[str]:
    tags: List[str] = []
    if has_container:
        tags.append("内封")
    if has_sidecar:
        tags.append("外挂")
    return tags


def _has_effect_subtitle(tracks: List[Dict[str, Any]]) -> bool:
    return any("特效" in str(track.get("title") or "") for track in tracks)


def _language_count_text(shorts: List[str]) -> str:
    foreign = any(value not in ("简", "繁") for value in shorts)
    if not foreign:
        return ""
    if len(shorts) == 2:
        return "双语"
    return "三语" if len(shorts) == 3 else "多语"


def _singles_phrase(shorts: List[str]) -> str:
    if not shorts:
        return ""
    ordered = _ordered_shorts(shorts)
    if len(ordered) == 1:
        return SUBTITLE_NOTE_LABEL.get(ordered[0], ordered[0])
    return f"{''.join(ordered)}{_language_count_text(ordered)}"


def _container_phrase(tracks: List[Dict[str, Any]]) -> str:
    singles: List[str] = []
    pairs: List[List[str]] = []
    others: List[List[str]] = []
    for track in tracks:
        shorts = _track_shorts(track)
        if len(shorts) == 1:
            _push_unique(singles, shorts[0])
        elif len(shorts) == 2:
            pairs.append(shorts)
        elif len(shorts) > 2:
            others.append(shorts)

    parts: List[str] = []
    if singles:
        parts.append(_singles_phrase(singles))

    # 双语轨按共有的那一门语言（tail）归组：简英 + 繁英 → 简/繁英双语。
    tails: List[str] = []
    heads_by_tail: Dict[str, List[str]] = {}
    for pair in pairs:
        tail = pair[1]
        heads = heads_by_tail.get(tail)
        if heads is None:
            heads_by_tail[tail] = [pair[0]]
            tails.append(tail)
        elif pair[0] not in heads:
            heads.append(pair[0])
    for tail in _ordered_shorts(tails):
        heads = _ordered_shorts(heads_by_tail.get(tail, []))
        parts.append(f"{'/'.join(heads)}{tail}{_language_count_text([heads[0], tail])}")

    for group in others:
        ordered = _ordered_shorts(group)
        parts.append(f"{''.join(ordered)}{_language_count_text(ordered)}")
    return f"{' + '.join(parts)}{'特效字幕' if _has_effect_subtitle(tracks) else '字幕'}"


CHINESE_SUBTITLE_SHORTS: List[str] = ["简", "繁"]


def _chinese_subtitle_shorts(tracks: List[Dict[str, Any]]) -> List[str]:
    shorts: List[str] = []
    for track in tracks:
        for short in _track_shorts(track):
            if short in CHINESE_SUBTITLE_SHORTS:
                _push_unique(shorts, short)
    return _ordered_shorts(shorts)


def _web_multi_language_subtitles(data: Dict[str, Any], tracks: List[Dict[str, Any]]) -> bool:
    web = bool(str(data["webSource"] or "").strip()) or "web" in str(data["resourceType"] or "").lower()
    if not web:
        return False
    shorts: List[str] = []
    for track in tracks:
        for short in _track_shorts(track):
            _push_unique(shorts, short)
    chinese = [value for value in shorts if value in CHINESE_SUBTITLE_SHORTS]
    foreign = [value for value in shorts if value not in CHINESE_SUBTITLE_SHORTS]
    return bool(chinese) and len(foreign) >= 2


def _audio_short(track: Dict[str, Any]) -> str:
    title = str(track.get("title") or "").lower()
    lang = str(track.get("lang") or "").lower()
    if "粤语" in title or "cantonese" in title or "yue" in lang:
        return "粤"
    if "台语" in title or "闽南" in title or "taiwanese" in title or "nan" in lang:
        return "台"
    if HINT_MANDARIN.search(title):
        return "国"
    label = track_language_name(track)
    return AUDIO_SHORT.get(label, "")


def _audio_text(tracks: List[Dict[str, Any]]) -> str:
    shorts: List[str] = []
    for track in tracks:
        _push_unique(shorts, _audio_short(track))
    if not shorts:
        return ""
    text = "".join(_ordered_shorts(shorts))
    if len(shorts) == 1:
        return f"{text}语音轨"
    return f"{text}双语" if len(shorts) == 2 else f"{text}音轨"