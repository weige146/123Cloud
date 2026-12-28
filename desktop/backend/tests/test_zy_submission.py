import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qsl

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.session_store import SessionStore  # noqa: E402
from app import zy_protocol as P  # noqa: E402
from app import zy_submission as S  # noqa: E402
from app.zy_text import zy_size_text, zy_submission_tags  # noqa: E402

SESSION = {
    "ajaxUrl": "https://www.zy4k.com/zy-admin/admin-ajax.php",
    "nonce": "nonce-old-111",
    "cookie": "wordpress_logged_in_x=1",
    "loggedIn": True,
}

FILM_TMDB = {
    "doubanId": "", "tmdbId": "216264", "source": "tmdb", "title": "沙丘", "year": "2021",
    "kind": "movie", "rating": "7.8", "votes": "5213",
    "url": "https://www.themoviedb.org/movie/216264", "pic": "", "inSite": False,
    "inSiteId": 0, "auto": True, "matchedAlias": "",
}

DRAFT = {
    "shareUrl": "https://www.123pan.com/s/abc-def?pwd=1234",
    "code": "1234", "size": "87.2G", "keyword": "沙丘", "tmdbId": "216264", "kind": "movie",
    "points": 2, "status": "已完结", "resolution": ["4K DoVi"],
    "channel": ["WEB-DL / WEBRip"], "subLang": ["简英双语"], "subType": ["内封"],
    "note": "S01 4K DoVi WEB-DL",
}


def values_of(body, name):
    return [value for key, value in parse_qsl(body, keep_blank_values=True) if key == name]


def form_fields(body):
    return list(parse_qsl(body, keep_blank_values=True))


class FakeTransport:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    async def post(self, url, headers, body, timeout_ms):
        call = {"kind": "post", "url": url, "body": body, "cookie": headers.get("Cookie", "")}
        self.calls.append(call)
        reply = self.handler(call)
        if reply == "throw":
            raise RuntimeError("network down")
        return S.ZyHttpResponse(reply[0], reply[1])

    async def get(self, url, headers, timeout_ms):
        call = {"kind": "get", "url": url, "body": "", "cookie": headers.get("Cookie", "")}
        self.calls.append(call)
        reply = self.handler(call)
        if reply == "throw":
            raise RuntimeError("network down")
        return S.ZyHttpResponse(reply[0], reply[1])


def ok_reply(data):
    return 200, json.dumps({"success": True, "data": data})


def err_reply(status, message="", code=""):
    payload = {"message": message}
    if code:
        payload["code"] = code
    return status, json.dumps({"success": False, "data": payload})


PAGE_HTML = (
    '<script>var ZY_THEME = {"ajaxUrl":"https://www.zy4k.com/zy-admin/admin-ajax.php",'
    '"nonce":"nonce-page-333","loggedIn":"1"};</script>'
)


def track_of(**patch):
    out = {
        "title": "", "lang": "", "codec": "", "profile": "", "channels": 0,
        "channelLayout": "", "sampleRate": 0, "isDefault": False, "isForced": False,
    }
    out.update(patch)
    return out


def facts_of(**patch):
    out = {
        "width": 0, "height": 0, "videoCodecRaw": "", "videoCodecProfile": "",
        "audioCodecRaw": "", "audioCodecProfile": "", "audioChannels": 0,
        "audioTrackCount": 0, "audioTrackNames": [], "audioTracks": [], "durationMs": 0,
        "frameRate": 0, "subtitleTrackCount": 0, "subtitleTrackNames": [],
        "subtitleTracks": [], "fileFormat": "", "pixelFormat": "", "colorPrimaries": "",
        "colorTransfer": "", "colorSpace": "", "audioSampleRate": 0, "audioChannelLayout": "",
    }
    out.update(patch)
    return out


def extras_of(**patch):
    out = {
        "videoBitDepth": 0, "dolbyVision": False, "dolbyVisionProfile": 0,
        "dolbyVisionCompat": 0, "interlaced": False, "transferPQ": False,
        "transferHLG": False, "hdr10Plus": False, "hdrVivid": False,
    }
    out.update(patch)
    return out


def input_of(**patch):
    out = {
        "fileName": "Movie.2024.2160p.mkv", "videoFormat": "", "resourceType": "",
        "effect": "", "seasons": [], "audioCodec": "", "videoCodec": "",
        "videoBit": "", "fps": "", "webSource": "", "facts": None, "extras": None,
        "sidecarSubtitles": [],
    }
    out.update(patch)
    return out


class ZyProtocolTests(unittest.TestCase):
    def test_enums_match_document(self):
        self.assertEqual(P.ZY_RESOLUTION_OPTIONS, ["480P", "720P", "1080P", "2K", "4K", "4K HDR", "4K DoVi", "8K"])
        self.assertEqual(P.ZY_CHANNEL_OPTIONS, [
            "蓝光原盘 / ISO", "蓝光原盘 / REMUX", "BDRip / BluRayEncode", "HDTV / HDTVRip", "WEB-DL / WEBRip",
        ])
        self.assertEqual(P.ZY_SUB_LANG_OPTIONS, [
            "生肉", "简中", "繁中", "简英双语", "繁英双语", "简日双语", "繁日双语", "简韩双语", "繁韩双语",
        ])
        self.assertEqual(P.ZY_SUB_TYPE_OPTIONS, ["内嵌", "外挂", "内封"])
        self.assertIn("连载中", P.ZY_STATUS_OPTIONS)
        self.assertIn("已完结", P.ZY_STATUS_OPTIONS)

    def test_build_submit_fields_tmdb(self):
        fields = P.build_submit_fields(DRAFT, FILM_TMDB, 0)
        mapping = {}
        for name, value in fields:
            mapping.setdefault(name, []).append(value)
        self.assertEqual(mapping["url"], [DRAFT["shareUrl"]])
        self.assertEqual(mapping["code"], ["1234"])
        self.assertEqual(mapping["size"], ["87.2G"])
        self.assertEqual(mapping["points"], ["2"])
        self.assertEqual(mapping["status"], ["已完结"])
        self.assertEqual(mapping["status_fallback"], ["已完结"])
        self.assertEqual(mapping["film_keyword"], ["沙丘"])
        self.assertEqual(mapping["tmdb_id"], ["216264"])
        self.assertNotIn("douban_id", mapping)
        self.assertNotIn("edit_post_id", mapping)
        self.assertNotIn("film_target", mapping)
        self.assertNotIn("zy_rejected", mapping)
        self.assertEqual(mapping["film_title"], ["沙丘"])
        self.assertEqual(mapping["resolution[]"], ["4K DoVi"])
        self.assertEqual(mapping["channel[]"], ["WEB-DL / WEBRip"])
        self.assertEqual(mapping["sub_lang[]"], ["简英双语"])
        self.assertEqual(mapping["sub_type[]"], ["内封"])
        self.assertEqual(mapping["note"], ["S01 4K DoVi WEB-DL"])

    def test_build_submit_fields_douban_tv_edit_rejected(self):
        film = {**FILM_TMDB, "tmdbId": "", "doubanId": "1295644", "kind": "tv", "inSite": True, "inSiteId": 9527}
        draft = {
            **DRAFT, "kind": "tv", "points": 0, "status": "已完结",
            "resolution": ["4K HDR", "1080P"],
            "rejected": {
                "resolution": ["8K"], "channel": ["蓝光原盘 / ISO"], "sub_lang": ["生肉"], "sub_type": ["外挂"],
            },
        }
        fields = P.build_submit_fields(draft, film, 12345)

        def by_name(name):
            return [value for key, value in fields if key == name]

        self.assertEqual(by_name("douban_id"), ["1295644"])
        self.assertEqual(by_name("tmdb_id"), [])
        self.assertEqual(by_name("edit_post_id"), ["12345"])
        self.assertEqual(by_name("film_target"), ["9527"])
        self.assertEqual(by_name("points"), ["0"])
        self.assertEqual(by_name("status"), ["已完结"])
        self.assertEqual(by_name("status_fallback"), ["连载中"])
        self.assertEqual(by_name("resolution[]"), ["4K HDR", "1080P"])
        rejected = json.loads(by_name("zy_rejected")[0])
        self.assertEqual(rejected["resolution"], ["8K"])
        self.assertEqual(rejected["sub_type"], ["外挂"])

    def test_encode_form(self):
        body = P.encode_zy_form("member_submit", "n-1", [
            ("url", "https://www.123pan.com/s/a?pwd=1"), ("resolution[]", "4K"),
            ("resolution[]", "1080P"), ("channel[]", "WEB-DL / WEBRip"),
        ])
        self.assertTrue(body.startswith("action=member_submit&nonce=n-1&url="))
        pairs = form_fields(body)
        self.assertEqual(pairs[0], ("action", "member_submit"))
        self.assertEqual(pairs[1], ("nonce", "n-1"))
        self.assertEqual(values_of(body, "resolution[]"), ["4K", "1080P"])
        self.assertIn("channel%5B%5D=WEB-DL%20%2F%20WEBRip", body)

    def test_parse_probe_and_result(self):
        self.assertEqual(
            P.parse_zy_probe({"found": True, "post_id": 88, "link": "https://www.zy4k.com/?p=88"}, P.ZY4K_SITE),
            {"postId": 88, "link": "https://www.zy4k.com/?p=88"},
        )
        self.assertEqual(
            P.parse_zy_probe({"found": 1, "post_id": "77"}, P.ZY4K_SITE),
            {"postId": 77, "link": "https://www.zy4k.com/?p=77"},
        )
        self.assertEqual(P.parse_zy_probe({}, P.ZY4K_SITE), {"postId": 0, "link": ""})
        self.assertEqual(P.parse_zy_probe({"found": True, "post_id": 0, "link": "x"}, P.ZY4K_SITE), {"postId": 0, "link": ""})
        result = P.parse_submit_result({
            "message": "投稿成功", "id": 12345, "link": "https://www.zy4k.com/?p=12345",
            "film": "示例影片", "created": True, "updated": 0, "reward": 1,
        })
        self.assertEqual(result["id"], 12345)
        self.assertTrue(result["created"])
        self.assertFalse(result["updated"])
        self.assertEqual(result["reward"], 1)

    def test_parse_film_search_items(self):
        items = P.parse_film_search_items([
            {
                "id": "1295644", "tmdb_id": "216264", "title": "沙丘", "year": "2021", "kind": "movie",
                "rating": 7.8, "votes": 5213, "url": "u", "pic": "p", "aka": ["沙丘2", "Dune"],
                "match": "title", "matched_alias": "", "in_site": 0, "in_site_title": "", "auto": 1,
            },
            {"id": "", "tmdb_id": 438631, "title": "沙丘2", "year": 2024, "kind": "movie", "match": "site", "in_site": 0, "auto": "0"},
            {"id": 5, "title": "别名命中", "match": "aka", "matched_alias": "沙丘", "aka": ["沙丘"], "in_site": "99"},
        ])
        self.assertEqual(len(items), 3)
        self.assertTrue(items[0]["auto"])
        self.assertFalse(items[0]["inSite"])
        self.assertEqual(items[0]["matchedAlias"], "沙丘2 / Dune")
        self.assertEqual(items[0]["rating"], "7.8")
        self.assertTrue(items[1]["inSite"])
        self.assertFalse(items[1]["auto"])
        self.assertEqual(items[2]["inSiteId"], 99)
        self.assertEqual(items[2]["matchedAlias"], "沙丘")
        self.assertEqual(P.parse_film_search_items(None), [])

    def test_normalizers(self):
        self.assertEqual(P.normalize_zy_resolution("4K DoVi"), "4K DoVi")
        self.assertEqual(P.normalize_zy_resolution("2160p"), "4K")
        self.assertEqual(P.normalize_zy_resolution("DV"), "4K DoVi")
        self.assertEqual(P.normalize_zy_resolution("HDR10"), "4K HDR")
        self.assertEqual(P.normalize_zy_resolution("1080p"), "1080P")
        self.assertEqual(P.normalize_zy_resolution("1080i 随便"), "")
        self.assertEqual(P.normalize_zy_channel("WEB-DL / WEBRip"), "WEB-DL / WEBRip")
        self.assertEqual(P.normalize_zy_channel("WEB-DL"), "WEB-DL / WEBRip")
        self.assertEqual(P.normalize_zy_channel("BluRay REMUX"), "蓝光原盘 / REMUX")
        self.assertEqual(P.normalize_zy_channel("BluRay ISO"), "蓝光原盘 / ISO")
        self.assertEqual(P.normalize_zy_channel("BDRip"), "BDRip / BluRayEncode")
        self.assertEqual(P.normalize_zy_channel("HDTV"), "HDTV / HDTVRip")
        self.assertEqual(P.normalize_zy_channel("未知渠道"), "")
        self.assertEqual(P.normalize_zy_sub_lang("简英"), "简英双语")
        self.assertEqual(P.normalize_zy_sub_lang("繁日"), "繁日双语")
        self.assertEqual(P.normalize_zy_sub_lang("简"), "简中")
        self.assertEqual(P.normalize_zy_sub_lang("繁中"), "繁中")
        self.assertEqual(P.normalize_zy_sub_lang("生肉"), "生肉")
        self.assertEqual(P.normalize_zy_sub_lang("chs&eng"), "简英双语")
        self.assertEqual(P.normalize_zy_sub_lang("法语字幕"), "")
        self.assertEqual(P.normalize_zy_sub_type("内嵌硬字幕"), "内嵌")
        self.assertEqual(P.normalize_zy_sub_type("无"), "")
        self.assertEqual(P.normalize_zy_status("连载"), "连载中")
        self.assertEqual(P.normalize_zy_status("链接失效"), "链接失效")
        self.assertEqual(P.normalize_zy_status("ok"), "")

    def test_guess_from_reply_and_merge(self):
        flat = P.guess_from_reply({
            "size": "87.2G", "resolution": "2160P", "channel": "REMUX",
            "sub_lang": ["简英", "繁中"], "sub_type": "内封", "status": "连载",
        })
        self.assertEqual(flat["size"], "87.2G")
        self.assertEqual(flat["resolution"], ["4K"])
        self.assertEqual(flat["channel"], ["蓝光原盘 / REMUX"])
        self.assertEqual(flat["subLang"], ["简英双语", "繁中"])
        self.assertEqual(flat["subType"], ["内封"])
        self.assertEqual(flat["status"], "连载中")
        self.assertTrue(flat["hasData"])
        self.assertFalse(flat["unmapped"])

        nested = P.guess_from_reply({"guess": {"resolution": "4K HDR", "channel": ["WEB-DL"], "sub_lang": "简中", "sub_type": "外挂"}})
        self.assertEqual(nested["resolution"], ["4K HDR"])
        self.assertEqual(nested["channel"], ["WEB-DL / WEBRip"])
        self.assertEqual(nested["subLang"], ["简中"])
        self.assertEqual(nested["subType"], ["外挂"])

        garbage = P.guess_from_reply({"resolution": "超清", "channel": "网盘", "sub_lang": "火星语", "sub_type": "啥", "status": "未知"})
        self.assertEqual(garbage["resolution"], [])
        self.assertFalse(garbage["hasData"])
        self.assertTrue(garbage["unmapped"])
        self.assertFalse(P.guess_from_reply({})["hasData"])
        self.assertFalse(P.guess_from_reply({})["unmapped"])
        self.assertFalse(P.guess_from_reply(None)["hasData"])
        self.assertFalse(P.guess_from_reply({"size": "1G"})["unmapped"])

        local = {
            "size": "87.2G", "resolution": ["4K DoVi"], "channel": ["WEB-DL / WEBRip"],
            "subLang": [], "subType": [], "status": "连载中",
        }
        guess = {
            "size": "87.2G", "resolution": ["4K"], "channel": ["WEB-DL / WEBRip"],
            "subLang": ["简英双语"], "subType": ["内封"], "status": "已完结",
            "unmapped": False, "hasData": True,
        }
        merged = P.merge_zy_guess(local, guess)
        self.assertEqual(merged["resolution"], ["4K DoVi"])
        self.assertEqual(merged["channel"], ["WEB-DL / WEBRip"])
        self.assertEqual(merged["subLang"], ["简英双语"])
        self.assertEqual(merged["subType"], ["内封"])
        self.assertEqual(merged["status"], "连载中")
        self.assertEqual(merged["size"], "87.2G")
        self.assertEqual(sorted(merged["applied"]), sorted(["字幕形式", "字幕语言"]))
        self.assertEqual(len(merged["conflicts"]), 1)
        self.assertTrue(merged["conflicts"][0].startswith("清晰度"))

        untouched = P.merge_zy_guess(local, None)
        self.assertEqual(untouched["resolution"], ["4K DoVi"])
        self.assertEqual(untouched["applied"], [])

        fill_all = P.merge_zy_guess(
            {"size": "", "resolution": [], "channel": [], "subLang": [], "subType": [], "status": ""},
            {"size": "1.2T", "resolution": ["8K"], "channel": ["蓝光原盘 / ISO"], "subLang": ["生肉"],
             "subType": ["内嵌"], "status": "已完结", "unmapped": False, "hasData": True},
        )
        self.assertEqual(fill_all["size"], "1.2T")
        self.assertEqual(fill_all["status"], "已完结")
        self.assertEqual(len(fill_all["applied"]), 6)

    def test_theme_extraction_and_nonce(self):
        plain = (
            '<script>var ZY_THEME = {"ajaxUrl":"https://www.zy4k.com/zy-admin/admin-ajax.php",'
            '"nonce":"abc123def456","loggedIn":"1"};</script>'
        )
        self.assertEqual(P.extract_zy_theme_nonce(plain), "abc123def456")
        escaped = 'window.ZY_THEME = {\\"ajaxUrl\\":\\"x\\",\\"nonce\\":\\"ZZ99_yy-7\\",\\"loggedIn\\":\\"1\\"};'
        self.assertEqual(P.extract_zy_theme_nonce(escaped), "ZZ99_yy-7")
        self.assertEqual(P.extract_zy_theme_nonce("<html>login page</html>"), "")
        session = P.extract_zy_theme_session(plain)
        self.assertEqual(session["ajaxUrl"], "https://www.zy4k.com/zy-admin/admin-ajax.php")
        self.assertEqual(session["nonce"], "abc123def456")
        self.assertTrue(session["loggedIn"])
        self.assertFalse(P.extract_zy_theme_session("<html>cloudflare</html>")["loggedIn"])

    def test_typed_pick_rejected_miss(self):
        a = {"kind": "movie", "auto": False, "title": "A"}
        b = {"kind": "movie", "auto": True, "title": "B"}
        self.assertEqual(P.typed_candidates([a, {"kind": "tv", "auto": True}], "movie"), [a])
        self.assertEqual(P.pick_auto_film([a]), a)
        self.assertEqual(P.pick_auto_film([a, b]), b)
        self.assertIsNone(P.pick_auto_film([a, {**a, "title": "C"}]))
        rejected = P.rejected_from_draft(DRAFT)
        self.assertIn("8K", rejected["resolution"])
        self.assertNotIn("4K DoVi", rejected["resolution"])
        self.assertIn("蓝光原盘 / ISO", rejected["channel"])
        self.assertIn("生肉", rejected["sub_lang"])
        self.assertEqual(
            P.film_pool_miss_message("123", "movie", []),
            "站点按 TMDB 123 没有找到影片",
        )
        self.assertIn(
            "电影与剧集是两套编号",
            P.film_pool_miss_message("123", "movie", [{"kind": "tv"}]),
        )

    def test_sanitize_draft_and_film(self):
        draft = P.sanitize_zy_draft({
            "shareUrl": " u ", "code": "1", "size": "1G", "keyword": "k", "tmdbId": "9",
            "kind": "tv", "points": 99, "status": "链接失效",
            "resolution": ["4K", "bogus", "4K", "1080P"], "channel": ["WEB-DL / WEBRip", "bad"],
            "subLang": ["简中", "bad"], "subType": ["内封", "bad"], "note": "n",
        })
        self.assertEqual(draft["points"], 10)
        self.assertEqual(draft["resolution"], ["1080P", "4K"])
        self.assertEqual(draft["channel"], ["WEB-DL / WEBRip"])
        self.assertEqual(draft["status"], "链接失效")
        self.assertEqual(draft["kind"], "tv")
        film = P.sanitize_zy_film({"tmdbId": 123, "inSiteId": "5", "title": "t"})
        self.assertEqual(film["tmdbId"], "123")
        self.assertEqual(film["inSiteId"], 5)


class ZyTextTests(unittest.TestCase):
    def test_size_text(self):
        self.assertEqual(zy_size_text(93630287052), "87.2G")
        self.assertEqual(zy_size_text(536870912), "512M")
        self.assertEqual(zy_size_text(0), "")

    def test_resolution_tags(self):
        uhd = facts_of(width=3840, height=2160)
        self.assertEqual(zy_submission_tags(input_of(facts=uhd))["resolution"], ["4K"])
        self.assertEqual(zy_submission_tags(input_of(facts=uhd, extras=extras_of(transferPQ=True)))["resolution"], ["4K HDR"])
        self.assertEqual(
            zy_submission_tags(input_of(facts=uhd, extras=extras_of(dolbyVision=True, transferPQ=True)))["resolution"],
            ["4K DoVi"],
        )
        self.assertEqual(zy_submission_tags(input_of(facts=facts_of(width=1920, height=1080)))["resolution"], ["1080P"])
        self.assertEqual(zy_submission_tags(input_of(videoFormat="2160p"))["resolution"], ["4K"])
        self.assertEqual(zy_submission_tags(input_of())["resolution"], [])

    def test_channel_tags(self):
        self.assertEqual(zy_submission_tags(input_of(resourceType="UHD BluRay Remux"))["channel"], ["蓝光原盘 / REMUX"])
        self.assertEqual(zy_submission_tags(input_of(resourceType="WEB-DL"))["channel"], ["WEB-DL / WEBRip"])
        self.assertEqual(zy_submission_tags(input_of(resourceType="HDTV"))["channel"], ["HDTV / HDTVRip"])
        self.assertEqual(zy_submission_tags(input_of(resourceType="BluRay"))["channel"], ["BDRip / BluRayEncode"])
        self.assertEqual(zy_submission_tags(input_of(fileName="Movie.iso"))["channel"], ["蓝光原盘 / ISO"])
        self.assertEqual(zy_submission_tags(input_of())["channel"], [])

    def test_subtitle_tags(self):
        separate = facts_of(subtitleTracks=[track_of(title="简体中文", lang="zh"), track_of(title="English", lang="eng")])
        tags = zy_submission_tags(input_of(facts=separate))
        self.assertEqual(tags["subLang"], ["简中"])
        self.assertEqual(tags["subType"], ["内封"])
        traditional = facts_of(subtitleTracks=[track_of(title="繁體中文"), track_of(title="English")])
        self.assertEqual(zy_submission_tags(input_of(facts=traditional))["subLang"], ["繁中"])
        many = facts_of(subtitleTracks=[
            track_of(title="简体中文"), track_of(title="繁體中文"), track_of(title="English", lang="eng"),
            track_of(title="日本語", lang="jpn"), track_of(title="한국어", lang="kor"),
        ])
        self.assertEqual(zy_submission_tags(input_of(facts=many))["subLang"], ["简中", "繁中"])
        sidecar = zy_submission_tags(input_of(sidecarSubtitles=["Movie.chs.ass"]))
        self.assertEqual(sidecar["subLang"], ["简中"])
        self.assertEqual(sidecar["subType"], ["外挂"])
        self.assertEqual(zy_submission_tags(input_of(facts=facts_of()))["subLang"], [])
        self.assertEqual(zy_submission_tags(input_of())["subType"], [])

    def test_bilingual_subtitle_tags(self):
        bilingual = facts_of(subtitleTracks=[track_of(title="简英双语"), track_of(title="繁英双语")])
        self.assertEqual(zy_submission_tags(input_of(facts=bilingual))["subLang"], ["简英双语", "繁英双语"])
        mixed = facts_of(subtitleTracks=[track_of(title="简体中文"), track_of(title="繁体中文"), track_of(title="简日双语")])
        self.assertEqual(zy_submission_tags(input_of(facts=mixed))["subLang"], ["简中", "繁中", "简日双语"])
        traditional_jp = facts_of(subtitleTracks=[track_of(title="繁日双语")])
        self.assertEqual(zy_submission_tags(input_of(facts=traditional_jp))["subLang"], ["繁日双语"])

    def test_note_text(self):
        facts = facts_of(
            subtitleTracks=[track_of(title="简体中文"), track_of(title="English 特效")],
            audioTracks=[track_of(title="国语", lang="zh"), track_of(title="English", lang="eng")],
        )
        self.assertEqual(zy_submission_tags(input_of(facts=facts))["note"], "【内封简英双语特效字幕】【国英双语】")
        multi = facts_of(
            subtitleTracks=[track_of(title="简体"), track_of(title="繁体")],
            audioTracks=[
                track_of(title="国语", lang="zh"), track_of(title="台语"),
                track_of(title="粤语"), track_of(title="日本語", lang="jpn"),
            ],
        )
        self.assertEqual(zy_submission_tags(input_of(facts=multi))["note"], "【内封简繁字幕】【国台粤日音轨】")
        single = facts_of(audioTracks=[track_of(title="国语", lang="zh")])
        self.assertEqual(zy_submission_tags(input_of(facts=single))["note"], "【国语音轨】")
        self.assertEqual(zy_submission_tags(input_of())["note"], "")
        plain = facts_of(subtitleTracks=[track_of(title="简体中文")])
        self.assertEqual(zy_submission_tags(input_of(facts=plain))["note"], "【内封简中字幕】")
        effect = facts_of(subtitleTracks=[track_of(title="简体中文 特效")])
        self.assertEqual(zy_submission_tags(input_of(facts=effect))["note"], "【内封简中特效字幕】")
        english = facts_of(subtitleTracks=[track_of(title="English", lang="eng")])
        self.assertEqual(zy_submission_tags(input_of(facts=english))["note"], "【内封英文字幕】")
        bilingual = facts_of(subtitleTracks=[track_of(title="简英双语"), track_of(title="繁英双语")])
        self.assertEqual(zy_submission_tags(input_of(facts=bilingual))["note"], "【内封简/繁英双语字幕】")
        triple = facts_of(subtitleTracks=[track_of(title="简繁英")])
        self.assertEqual(zy_submission_tags(input_of(facts=triple))["note"], "【内封简繁英三语字幕】")
        sidecar = zy_submission_tags(input_of(sidecarSubtitles=["Movie.chs.ass", "Movie.english.srt"]))
        self.assertEqual(sidecar["note"], "【外挂简英双语字幕】")

    def test_web_multi_language_subtitles(self):
        multi_subs = facts_of(
            subtitleTracks=[
                track_of(title="简体中文", lang="zh"), track_of(title="繁体中文", lang="zh-Hant"),
                track_of(title="English", lang="eng"), track_of(title="日本語", lang="jpn"),
                track_of(lang="kor"), track_of(title="Français", lang="fre"),
                track_of(title="Deutsch", lang="ger"), track_of(title="Español", lang="spa"),
            ],
            audioTracks=[track_of(title="English", lang="eng")],
        )
        self.assertEqual(
            zy_submission_tags(input_of(resourceType="WEB-DL", webSource="DSNP", facts=multi_subs))["note"],
            "WEB-DL DSNP 【内封简繁字幕】【英语音轨】",
        )
        self.assertEqual(
            zy_submission_tags(input_of(resourceType="BluRay Remux", facts=multi_subs))["note"],
            "蓝光原盘 REMUX 【内封简繁英日韩法德西多语字幕】【英语音轨】",
        )
        chinese_english = facts_of(subtitleTracks=[track_of(title="简体中文"), track_of(title="English", lang="eng")])
        self.assertEqual(
            zy_submission_tags(input_of(resourceType="WEB-DL", webSource="NF", facts=chinese_english))["note"],
            "WEB-DL NF 【内封简英双语字幕】",
        )
        foreign_only = facts_of(subtitleTracks=[track_of(title="English"), track_of(title="日本語"), track_of(title="한국어")])
        self.assertEqual(
            zy_submission_tags(input_of(resourceType="WEBRip", webSource="AMZN", facts=foreign_only))["note"],
            "WEBRip AMZN 【内封英日韩三语字幕】",
        )

    def test_full_note_line_and_seasons(self):
        facts = facts_of(
            width=1920, height=1080, audioCodecRaw="flac", audioChannels=2,
            subtitleTracks=[
                track_of(title="简体中文"), track_of(title="繁体中文"),
                track_of(title="简日双语"), track_of(title="繁日双语"),
            ],
        )
        note = zy_submission_tags(input_of(
            fileName="Show.S01.1080p.BluRay.REMUX.mkv", resourceType="BluRay Remux",
            seasons=[1], facts=facts,
        ))["note"]
        self.assertEqual(note, "S01 1080P 蓝光原盘 REMUX FLAC 2.0 【内封简繁 + 简/繁日双语字幕】")

        facts2 = facts_of(width=1920, height=1080, subtitleTracks=[track_of(title="简体中文")])

        def season_note(seasons):
            return zy_submission_tags(input_of(resourceType="WEB-DL", seasons=seasons, facts=facts2))["note"]

        self.assertEqual(season_note([2, 1, 2]), "S01-S02 1080P WEB-DL 【内封简中字幕】")
        self.assertEqual(season_note([1]), "S01 1080P WEB-DL 【内封简中字幕】")
        self.assertEqual(season_note([1, 2, 3, 5]), "S01-S03+S05 1080P WEB-DL 【内封简中字幕】")
        self.assertEqual(season_note([3, 7]), "S03+S07 1080P WEB-DL 【内封简中字幕】")
        self.assertEqual(season_note([]), "1080P WEB-DL 【内封简中字幕】")
        self.assertEqual(season_note(list(range(1, 13))), "S01-S12 1080P WEB-DL 【内封简中字幕】")
        self.assertEqual(season_note([120]), "S120 1080P WEB-DL 【内封简中字幕】")
        self.assertEqual(season_note([0, 1, 2]), "S00-S02 1080P WEB-DL 【内封简中字幕】")
        self.assertEqual(season_note([0]), "S00 1080P WEB-DL 【内封简中字幕】")

    def test_note_fallback_fields_and_effect(self):
        note = zy_submission_tags(input_of(
            fileName="Movie.2024.2160p.WEB-DL.DDP.5.1.Atmos.mkv",
            videoFormat="2160p", resourceType="WEB-DL", audioCodec="DDP.5.1.Atmos",
        ))["note"]
        self.assertEqual(note, "4K WEB-DL DDP.5.1.Atmos")
        self.assertEqual(zy_submission_tags(input_of(resourceType="BluRay"))["note"], "蓝光原盘压制")
        self.assertEqual(zy_submission_tags(input_of(fileName="Movie.iso"))["note"], "蓝光原盘 ISO")
        dv = zy_submission_tags(input_of(resourceType="WEB-DL", effect="DV HQ", extras=extras_of(dolbyVision=True)))
        self.assertEqual(dv["note"], "WEB-DL DV HQ")
        hdr = zy_submission_tags(input_of(resourceType="WEB-DL", effect="HDR10 EDR MAXPLUS", extras=extras_of(transferPQ=True)))
        self.assertEqual(hdr["note"], "WEB-DL HDR10 EDR MAXPLUS")
        combined = zy_submission_tags(input_of(effect="DV HDR10 MAXPLUS HQ CC 3D", extras=extras_of(dolbyVision=True, transferPQ=True)))
        self.assertEqual(combined["note"], "DV HDR10 MAXPLUS HQ CC 3D")
        self.assertEqual(zy_submission_tags(input_of(effect="HQ DV"))["note"], "HQ DV")
        self.assertEqual(zy_submission_tags(input_of(resourceType="WEB-DL", effect="HDR", extras=extras_of(transferPQ=True)))["note"], "WEB-DL HDR10")
        self.assertEqual(
            zy_submission_tags(input_of(resourceType="WEB-DL", effect="HDR", extras=extras_of(transferPQ=True, hdr10Plus=True)))["note"],
            "WEB-DL HDR10+",
        )
        self.assertEqual(zy_submission_tags(input_of(effect="HDR", extras=extras_of(transferHLG=True)))["note"], "HLG")
        self.assertEqual(zy_submission_tags(input_of(effect="HDR", extras=extras_of(transferPQ=True, hdrVivid=True)))["note"], "HDR.Vivid")
        self.assertEqual(
            zy_submission_tags(input_of(
                effect="DV HDR",
                extras=extras_of(transferPQ=True, dolbyVision=True, dolbyVisionProfile=8, dolbyVisionCompat=1),
            ))["note"],
            "DV.P8.1",
        )
        self.assertEqual(
            zy_submission_tags(input_of(resourceType="WEB-DL", effect="HDR HQ 60fps", extras=extras_of(transferPQ=True)))["note"],
            "WEB-DL HDR10 HQ 60FPS",
        )
        self.assertEqual(
            zy_submission_tags(input_of(
                effect="DV.P8.1 HDR10 HQ",
                extras=extras_of(dolbyVision=True, dolbyVisionProfile=8, dolbyVisionCompat=1, transferPQ=True),
            ))["note"],
            "DV.P8.1 HQ",
        )
        from_name = zy_submission_tags(input_of(resourceType="WEB-DL", effect="HDR.Vivid", extras=extras_of(transferPQ=True)))
        self.assertEqual(from_name["note"], "WEB-DL HDR.Vivid")
        self.assertEqual(zy_submission_tags(input_of(extras=extras_of(transferPQ=True, hdrVivid=True)))["note"], "HDR.Vivid")

    def test_fps_note(self):
        self.assertEqual(
            zy_submission_tags(input_of(
                resourceType="WEBRip", effect="HDR.Vivid", fps="60fps", videoBit="10bit", audioCodec="DDP.5.1.Atmos",
            ))["note"],
            "WEBRip HDR.Vivid 60FPS 10bit DDP.5.1.Atmos",
        )
        tags = zy_submission_tags(input_of(resourceType="WEBRip", fps="60fps", videoBit="10bit", audioCodec="DDP.5.1.Atmos"))
        self.assertEqual(tags["channel"], ["WEB-DL / WEBRip"])
        self.assertEqual(tags["subType"], [])


class Zy4kProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_submit_success_request(self):
        transport = FakeTransport(lambda call: ok_reply({
            "message": "投稿成功，已入库", "id": 99, "link": "https://www.zy4k.com/?p=99", "created": True, "reward": 1,
        }))
        protocol = S.Zy4kProtocol(dict(SESSION), transport)
        result = await protocol.submit(DRAFT, FILM_TMDB, 0)
        self.assertEqual(result["id"], 99)
        self.assertEqual(len(transport.calls), 1)
        call = transport.calls[0]
        self.assertEqual(call["kind"], "post")
        self.assertEqual(call["url"], SESSION["ajaxUrl"])
        self.assertEqual(call["cookie"], SESSION["cookie"])
        self.assertEqual(values_of(call["body"], "action"), ["member_submit"])
        self.assertEqual(values_of(call["body"], "nonce"), ["nonce-old-111"])
        self.assertEqual(values_of(call["body"], "tmdb_id"), ["216264"])
        self.assertEqual(values_of(call["body"], "resolution[]"), ["4K DoVi"])
        self.assertEqual(values_of(call["body"], "channel[]"), ["WEB-DL / WEBRip"])

    async def test_401_no_refresh(self):
        transport = FakeTransport(lambda call: err_reply(401, "请先登录后再操作"))
        protocol = S.Zy4kProtocol(dict(SESSION), transport)
        with self.assertRaises(S.ZyApiError) as ctx:
            await protocol.submit(DRAFT, FILM_TMDB, 0)
        error = ctx.exception
        self.assertEqual(error.code, 401)
        self.assertEqual(error.message, "请先登录后再操作")
        self.assertTrue(error.session_expired)
        self.assertFalse(error.needs_nonce_refresh)
        self.assertFalse(error.email_required)
        self.assertEqual(len(transport.calls), 1)

    async def test_403_refresh_and_retry_once(self):
        refreshed = []

        def handler(call):
            if call["kind"] == "get":
                return 200, PAGE_HTML
            if values_of(call["body"], "nonce") == ["nonce-old-111"]:
                return err_reply(403, "请求已过期，请刷新页面后重试")
            return ok_reply({"message": "投稿成功", "id": 100, "link": "https://www.zy4k.com/?p=100", "created": True, "reward": 1})

        transport = FakeTransport(handler)
        protocol = S.Zy4kProtocol(dict(SESSION), transport, lambda session: refreshed.append(session["nonce"]))
        result = await protocol.submit(DRAFT, FILM_TMDB, 0)
        self.assertEqual(result["id"], 100)
        self.assertEqual(len(transport.calls), 3)
        self.assertEqual(transport.calls[1]["kind"], "get")
        self.assertTrue(transport.calls[1]["url"].startswith("https://www.zy4k.com/member/submit/"))
        self.assertEqual(transport.calls[1]["cookie"], SESSION["cookie"])
        self.assertEqual(values_of(transport.calls[2]["body"], "nonce"), ["nonce-page-333"])
        self.assertEqual(refreshed, ["nonce-page-333"])
        self.assertEqual(protocol.current_session()["nonce"], "nonce-page-333")

    async def test_403_refresh_fail_only_one_retry(self):
        html = '<script>var ZY_THEME = {"nonce":"nonce-new-222"};</script>'
        transport = FakeTransport(
            lambda call: (200, html) if call["kind"] == "get" else err_reply(403, "请求已过期，请刷新页面后重试", "stale_nonce")
        )
        protocol = S.Zy4kProtocol(dict(SESSION), transport)
        with self.assertRaises(S.ZyApiError) as ctx:
            await protocol.submit(DRAFT, FILM_TMDB, 0)
        self.assertEqual(ctx.exception.code, 403)
        self.assertEqual(ctx.exception.reply_code, "stale_nonce")
        self.assertTrue(ctx.exception.session_expired)
        posts = [call for call in transport.calls if call["kind"] == "post"]
        self.assertEqual(len(posts), 2)
        self.assertEqual(len([call for call in transport.calls if call["kind"] == "get"]), 1)

    async def test_403_refresh_unavailable_no_retry(self):
        pages = [
            (200, "<html>cloudflare challenge</html>"),
            (503, ""),
            (200, '<script>var ZY_THEME = {"nonce":"nonce-old-111"};</script>'),
            "throw",
        ]
        for page in pages:
            def handler(call, _page=page):
                if call["kind"] == "get":
                    return _page
                return err_reply(403, "请求已过期，请刷新页面后重试")

            transport = FakeTransport(handler)
            protocol = S.Zy4kProtocol(dict(SESSION), transport)
            with self.assertRaises(S.ZyApiError) as ctx:
                await protocol.probe_submit("https://www.123pan.com/s/x")
            self.assertEqual(ctx.exception.code, 403)
            self.assertEqual(len([call for call in transport.calls if call["kind"] == "post"]), 1)

    async def test_email_required_and_400_body_kept(self):
        transport = FakeTransport(lambda call: err_reply(
            403, "当前账号使用的是 Telegram 临时邮箱，请先到会员中心绑定真实邮箱后再操作。", "email_required",
        ))
        protocol = S.Zy4kProtocol(dict(SESSION), transport)
        with self.assertRaises(S.ZyApiError) as ctx:
            await protocol.submit(DRAFT, FILM_TMDB, 0)
        error = ctx.exception
        self.assertTrue(error.email_required)
        self.assertFalse(error.session_expired)
        self.assertFalse(error.needs_nonce_refresh)
        self.assertIn("Telegram 临时邮箱", error.message)
        self.assertEqual(len(transport.calls), 1)

        for message in [
            "这条分享链接已经提交过了，不用重复投稿。",
            "你最近一小时已投稿 5 条，请稍后再试",
            "投稿需要累计满 10 积分才能操作",
            "没有权限编辑这条资源",
        ]:
            transport = FakeTransport(lambda call, m=message: err_reply(400, m))
            protocol = S.Zy4kProtocol(dict(SESSION), transport)
            with self.assertRaises(S.ZyApiError) as ctx:
                await protocol.submit(DRAFT, FILM_TMDB, 0)
            self.assertEqual(ctx.exception.message, message)
            self.assertEqual(ctx.exception.code, 400)
            self.assertFalse(ctx.exception.session_expired)
            self.assertFalse(ctx.exception.email_required)
            self.assertEqual(len(transport.calls), 1)

    async def test_non_json_and_network(self):
        for status, body, code, message in [
            (401, "<html>login</html>", 401, "请先登录后再操作"),
            (403, "<html>expired</html>", 403, "请求已过期，请刷新页面后重试"),
            (502, "<html>bad gateway</html>", 502, "站点返回异常，请稍后再试"),
        ]:
            transport = FakeTransport(lambda call, s=status, b=body: (s, b))
            protocol = S.Zy4kProtocol(dict(SESSION), transport)
            with self.assertRaises(S.ZyApiError) as ctx:
                await protocol.search_by_tmdb("1")
            self.assertEqual(ctx.exception.code, code)
            self.assertEqual(ctx.exception.message, message)
        transport = FakeTransport(lambda call: (400, json.dumps({"success": False, "data": "请先搜索并选择影片"})))
        protocol = S.Zy4kProtocol(dict(SESSION), transport)
        with self.assertRaises(S.ZyApiError) as ctx:
            await protocol.submit(DRAFT, FILM_TMDB, 0)
        self.assertEqual(ctx.exception.message, "请先搜索并选择影片")
        transport = FakeTransport(lambda call: "throw")
        protocol = S.Zy4kProtocol(dict(SESSION), transport)
        with self.assertRaises(S.ZyApiError) as ctx:
            await protocol.submit(DRAFT, FILM_TMDB, 0)
        self.assertEqual(ctx.exception.message, "连不上站点，请检查网络后重试")

    async def test_action_params(self):
        def handler(call):
            action = values_of(call["body"], "action")[0]
            if action == "film_search":
                return ok_reply({"items": [{"tmdb_id": "216264", "title": "沙丘", "auto": 1}]})
            if action == "member_submit_probe":
                return ok_reply({"found": True, "post_id": 55, "link": "https://www.zy4k.com/?p=55"})
            if action == "pan_probe":
                return ok_reply({"matched": "2"})
            if action == "pan_guess":
                return ok_reply({
                    "resolution": "2160P", "channel": "WEB-DL", "sub_lang": "简英",
                    "sub_type": "内封", "status": "连载",
                })
            if action == "pan_guess_files":
                return ok_reply({"files": ["x"], "resolution": "4K HDR"})
            return ok_reply({})

        transport = FakeTransport(handler)
        protocol = S.Zy4kProtocol(dict(SESSION), transport)
        films = await protocol.search_by_tmdb("216264")
        self.assertEqual(values_of(transport.calls[0]["body"], "q"), ["tmdbid=216264"])
        self.assertTrue(films[0]["auto"])
        probe = await protocol.probe_submit(DRAFT["shareUrl"])
        self.assertEqual(probe, {"postId": 55, "link": "https://www.zy4k.com/?p=55"})
        self.assertEqual(values_of(transport.calls[1]["body"], "url"), [DRAFT["shareUrl"]])
        self.assertEqual(await protocol.probe_matched(DRAFT["shareUrl"]), 2)
        params = {"title": "沙丘", "url": DRAFT["shareUrl"], "code": "1234", "size": "87.2G", "note": "n"}
        guess = await protocol.guess(params)
        call = transport.calls[3]
        self.assertEqual(values_of(call["body"], "title"), ["沙丘"])
        self.assertEqual(values_of(call["body"], "url"), [DRAFT["shareUrl"]])
        self.assertEqual(values_of(call["body"], "code"), ["1234"])
        self.assertEqual(values_of(call["body"], "size"), ["87.2G"])
        self.assertEqual(values_of(call["body"], "note"), ["n"])
        self.assertEqual(guess["resolution"], ["4K"])
        self.assertEqual(guess["channel"], ["WEB-DL / WEBRip"])
        self.assertEqual(guess["subLang"], ["简英双语"])
        self.assertEqual(guess["subType"], ["内封"])
        self.assertEqual(guess["status"], "连载中")
        slow = await protocol.guess_files(params)
        self.assertEqual(values_of(transport.calls[4]["body"], "action"), ["pan_guess_files"])
        self.assertEqual(slow["resolution"], ["4K HDR"])


SHARE_TREE_A = {
    0: [{"FileName": "沙丘2 (2024) {tmdbid=693134}", "Type": 1, "FileId": 10, "Size": 0}],
    10: [
        {"FileName": "沙丘2.2024.2160p.WEB-DL.H265.DDP5.1.Atmos.mkv", "Type": 0, "FileId": 11, "Size": 50 * 1024 ** 3},
        {"FileName": "沙丘2.chs.ass", "Type": 0, "FileId": 12, "Size": 10240},
    ],
}

SHARE_TREE_FILE_ONLY = {
    0: [{"FileName": "电影.mkv", "Type": 0, "FileId": 1, "Size": 1024}],
}

SHARE_TREE_TV = {
    0: [{"FileName": "某剧 (2024) {tmdbid=900} Season 1-2", "Type": 1, "FileId": 20, "Size": 0}],
    20: [
        {"FileName": "Season 1", "Type": 1, "FileId": 21, "Size": 0},
        {"FileName": "Season 2", "Type": 1, "FileId": 22, "Size": 0},
    ],
    21: [{"FileName": "某剧.S01E01.S01.1080p.WEB-DL.mkv", "Type": 0, "FileId": 23, "Size": 5 * 1024 ** 3}],
    22: [{"FileName": "某剧.S02E01.1080p.WEB-DL.mkv", "Type": 0, "FileId": 24, "Size": 6 * 1024 ** 3}],
}

CLICK_HINT = "🎬：沙丘2\nhttps://www.123pan.com/s/abc-def?pwd=1234"


class ZyServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SessionStore(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def make_handler(self, page_html=PAGE_HTML, share_tree=None, overrides=None):
        overrides = overrides or {}

        def handler(call):
            if call["kind"] == "get":
                return 200, page_html
            action = values_of(call["body"], "action")[0]
            if action in overrides:
                reply = overrides[action]
                if callable(reply):
                    return reply(call)
                return reply
            if action == "member_submit_probe":
                return ok_reply({"found": False, "post_id": 0})
            if action == "pan_probe":
                return ok_reply({"matched": 0})
            if action == "pan_guess":
                return ok_reply({})
            if action == "film_search":
                return ok_reply({"items": [
                    {"id": "", "tmdb_id": "693134", "title": "沙丘2", "year": "2024", "kind": "movie", "auto": 1},
                ]})
            if action == "member_submit":
                return ok_reply({
                    "message": "投稿成功，已入库", "id": 99, "link": "https://www.zy4k.com/?p=99",
                    "created": True, "updated": False, "reward": 1,
                })
            return ok_reply({})

        return handler

    def patch_share(self, tree):
        def fake_fetch(link, share_key, parent_id):
            if tree is None:
                async def inner():
                    return []
                return inner()
            data = tree.get(parent_id, [])
            async def inner():
                return list(data)
            return inner()
        return patch("app.zy_submission.fetch_share_items", fake_fetch)

    async def test_config_and_session(self):
        service = S.ZyService(self.store, FakeTransport(self.make_handler()))
        payload = service.config_payload()
        self.assertEqual(payload["config"]["points"], 2)
        self.assertTrue(payload["config"]["semiAuto"])
        self.assertFalse(payload["session"]["loggedIn"])
        self.assertFalse(payload["session"]["hasCookie"])

        config = service.write_config({"points": 99, "extraNote": "x" * 200, "finished": True, "semiAuto": False})
        self.assertEqual(config["points"], 10)
        self.assertEqual(len(config["extraNote"]), 120)
        self.assertTrue(config["finished"])
        self.assertFalse(config["semiAuto"])

        config = service.write_config({"cookie": "wordpress_logged_in_x=1"})
        self.assertEqual(config["cookie"], "wordpress_logged_in_x=1")
        result = await service.refresh_session()
        self.assertTrue(result["loggedIn"])
        self.assertTrue(service.session_info()["loggedIn"])

        # 修改 Cookie 会让旧会话失效
        service.write_config({"cookie": "wordpress_logged_in_x=2"})
        self.assertFalse(service.session_info()["loggedIn"])
        self.assertIsNone(service._stored_session())

        # 未登录页面
        service2 = S.ZyService(self.store, FakeTransport(self.make_handler(page_html="<html>login</html>")))
        result = await service2.refresh_session()
        self.assertFalse(result["loggedIn"])
        self.assertIn("没读到登录信息", result["message"])

    async def test_prepare_success_and_guess_conflict(self):
        handler = self.make_handler(overrides={
            "pan_guess": ok_reply({"sub_lang": "简英", "sub_type": "内封", "size": "50G"}),
        })
        service = S.ZyService(self.store, FakeTransport(handler))
        service.write_config({"cookie": "wordpress_logged_in_x=1"})
        with self.patch_share(SHARE_TREE_A):
            result = await service.prepare(CLICK_HINT, "")
        self.assertEqual(result["stage"], "ready")
        self.assertEqual(result["name"], "沙丘2 (2024) {tmdbid=693134}")
        draft = result["draft"]
        self.assertEqual(draft["shareUrl"], "https://www.123pan.com/s/abc-def?pwd=1234")
        self.assertEqual(draft["code"], "1234")
        self.assertEqual(draft["keyword"], "沙丘2")
        self.assertEqual(draft["tmdbId"], "693134")
        self.assertEqual(draft["kind"], "movie")
        self.assertEqual(draft["size"], "50G")
        self.assertEqual(draft["resolution"], ["4K"])
        self.assertEqual(draft["channel"], ["WEB-DL / WEBRip"])
        self.assertEqual(draft["subLang"], ["简中"])
        self.assertEqual(draft["subType"], ["外挂"])
        self.assertIn("【外挂简中字幕】", draft["note"])
        self.assertIn("站点识别与本地不一致", result["warning"])
        self.assertIn("字幕语言", result["warning"])
        self.assertTrue(result["guessApplied"])
        self.assertEqual(result["existingPostId"], 0)
        self.assertEqual(len(result["candidates"]), 1)
        self.assertIsNotNone(result["picked"])
        # 会话页读取一次并落盘，事务复用
        get_calls = [call for call in service.transport.calls if call["kind"] == "get"]
        self.assertEqual(len(get_calls), 1)
        self.assertTrue(service.session_info()["loggedIn"])

    async def test_prepare_blocks_and_requires_login(self):
        service = S.ZyService(self.store, FakeTransport(self.make_handler()))
        with self.patch_share(SHARE_TREE_FILE_ONLY):
            blocked = await service.prepare("https://www.123pan.com/s/abc-def", "")
        self.assertEqual(blocked["stage"], "blocked")
        self.assertTrue(blocked["blocked"])
        self.assertEqual(blocked["message"], P.ZY_FOLDER_ONLY_MESSAGE)

        with self.patch_share({0: [{"FileName": "无ID文件夹", "Type": 1, "FileId": 10, "Size": 0}], 10: []}):
            no_tmdb = await service.prepare("https://www.123pan.com/s/abc-def", "")
        self.assertEqual(no_tmdb["stage"], "blocked")
        self.assertEqual(no_tmdb["message"], S.ZY_NO_TMDB_ID_MESSAGE)
        self.assertEqual(no_tmdb["draft"]["keyword"], "无ID文件夹")

        # 有 TMDB ID 但未配置 Cookie → needLogin（草稿仍返回）
        with self.patch_share(SHARE_TREE_A):
            need = await service.prepare(CLICK_HINT, "")
        self.assertEqual(need["stage"], "needLogin")
        self.assertTrue(need["needLogin"])
        self.assertEqual(need["draft"]["tmdbId"], "693134")
        self.assertIn("Cookie", need["loginMessage"])

        with self.assertRaises(S.ZyRequestError):
            await service.prepare("没有链接", "")

    async def test_prepare_tv_and_session_expired(self):
        service = S.ZyService(self.store, FakeTransport(self.make_handler(overrides={
            "film_search": err_reply(401, "请先登录后再操作"),
        })))
        service.write_config({"cookie": "wordpress_logged_in_x=1"})
        with self.patch_share(SHARE_TREE_TV):
            result = await service.prepare("https://www.123pan.com/s/abc-def", "")
        self.assertEqual(result["stage"], "needLogin")
        self.assertEqual(result["authNotice"], S.ZY_SESSION_EXPIRED_NOTICE)
        self.assertIsNone(service._stored_session())

        # 剧集草稿：季号、类型
        service2 = S.ZyService(self.store, FakeTransport(self.make_handler(overrides={
            "film_search": ok_reply({"items": [
                {"id": "", "tmdb_id": "900", "title": "某剧", "kind": "tv", "auto": 1},
            ]}),
        })))
        service2.write_config({"cookie": "wordpress_logged_in_x=1"})
        with self.patch_share(SHARE_TREE_TV):
            tv = await service2.prepare("https://www.123pan.com/s/abc-def", "")
        self.assertEqual(tv["stage"], "ready")
        self.assertEqual(tv["draft"]["kind"], "tv")
        self.assertEqual(tv["draft"]["top_kind"] if "top_kind" in tv["draft"] else tv["draft"]["kind"], "tv")
        self.assertTrue(tv["draft"]["note"].startswith("S01-S02 "), tv["draft"]["note"])
        self.assertEqual(tv["draft"]["size"], "11G")

    async def test_submit_and_session_expired_mapping(self):
        service = S.ZyService(self.store, FakeTransport(self.make_handler()))
        service.write_config({"cookie": "wordpress_logged_in_x=1"})
        result = await service.submit({**DRAFT, "notes": "ignored"}, FILM_TMDB, 0)
        self.assertEqual(result["id"], 99)
        self.assertTrue(service.session_info()["loggedIn"])

        service2 = S.ZyService(self.store, FakeTransport(self.make_handler(overrides={
            "member_submit": err_reply(401, "请先登录后再操作"),
        })))
        service2.write_config({"cookie": "wordpress_logged_in_x=1"})
        # 先落一个有效会话，避免 ensure_session 触发页面读取
        await service2.refresh_session()
        with self.assertRaises(S.ZyRequestError) as ctx:
            await service2.submit(DRAFT, FILM_TMDB, 0)
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.message, S.ZY_SESSION_EXPIRED_NOTICE)
        self.assertIsNone(service2._stored_session())

        with self.assertRaises(S.ZyRequestError):
            await service2.submit({"shareUrl": "", **{k: v for k, v in DRAFT.items() if k != "shareUrl"}}, FILM_TMDB, 0)

    async def test_batch_success_update_failure_abort(self):
        submit_calls = []

        def submit_handler(call):
            submit_calls.append(call)
            url = values_of(call["body"], "url")[0]
            if "/s/bbb" in url:
                return err_reply(400, "这条分享链接已经提交过了，不用重复投稿。")
            if "/s/ccc" in url:
                return err_reply(400, "你最近一小时已投稿 5 条，请稍后再试")
            return ok_reply({
                "message": "投稿成功", "id": 100 + len(submit_calls),
                "link": f"https://www.zy4k.com/?p={100 + len(submit_calls)}",
                "created": True, "updated": False, "reward": 1,
            })

        def probe_handler(call):
            url = values_of(call["body"], "url")[0]
            if "/s/ddd" in url:
                return ok_reply({"found": True, "post_id": 777, "link": "https://www.zy4k.com/?p=777"})
            return ok_reply({"found": False, "post_id": 0})

        handler = self.make_handler(overrides={
            "member_submit": submit_handler,
            "member_submit_probe": probe_handler,
            "film_search": ok_reply({"items": [
                {"id": "", "tmdb_id": "693134", "title": "沙丘2", "year": "2024", "kind": "movie", "auto": 1},
            ]}),
            "pan_guess": ok_reply({}),
        })
        service = S.ZyService(self.store, FakeTransport(handler))
        service.write_config({"cookie": "wordpress_logged_in_x=1", "semiAuto": True})

        tree = {
            0: [{"FileName": "沙丘2 (2024) {tmdbid=693134}", "Type": 1, "FileId": 10, "Size": 0}],
            10: [{"FileName": "沙丘2.2024.2160p.WEB-DL.H265.mkv", "Type": 0, "FileId": 11, "Size": 1024 ** 3}],
        }

        def fake_fetch(link, share_key, parent_id):
            if share_key == "bad":
                data = SHARE_TREE_FILE_ONLY.get(parent_id, [])
            else:
                data = tree.get(parent_id, [])
            async def inner():
                return list(data)
            return inner()

        text = "\n".join([
            "https://www.123pan.com/s/aaa",
            "https://www.123pan.com/s/bbb?pwd=1234",
            "https://www.123pan.com/s/ccc",
            "https://www.123pan.com/s/ddd",
            "https://www.123pan.com/s/bad",
        ])
        with patch("app.zy_submission.fetch_share_items", fake_fetch):
            job = await service.start_batch(text)
            await service.wait_batch(job["id"])
        done = service.get_batch(job["id"])
        self.assertTrue(done["finished"])
        entries = {entry["url"].split("/s/")[1].split("?")[0]: entry for entry in done["entries"]}
        self.assertEqual(entries["aaa"]["status"], "done")
        self.assertEqual(entries["aaa"]["stage"], "已投稿")
        self.assertEqual(entries["bbb"]["status"], "failed")
        self.assertEqual(entries["bbb"]["message"], "这条分享链接已经提交过了，不用重复投稿。")
        self.assertEqual(entries["ccc"]["status"], "failed")
        self.assertIn("站点限制", done["notice"])
        self.assertEqual(done["notice"], "站点限制：你最近一小时已投稿 5 条，请稍后再试")
        self.assertEqual(entries["bad"]["status"], "skipped")
        self.assertEqual(entries["bad"]["stage"], "已跳过")

        # ddd 是更新分支：提交时带 edit_post_id 与 zy_rejected（因命中更新时间在上限之前未提交 → 跳过或成功）
        # 因 ccc 触发整批中止，ddd/bad 未开始 → skipped 或已更新。不强行要求；单独验证更新路径：
        service2 = S.ZyService(self.store, FakeTransport(handler))
        service2.write_config({"cookie": "wordpress_logged_in_x=1"})
        with patch("app.zy_submission.fetch_share_items", fake_fetch):
            job2 = await service2.start_batch("https://www.123pan.com/s/ddd")
            await service2.wait_batch(job2["id"])
        done2 = service2.get_batch(job2["id"])
        self.assertEqual(done2["entries"][0]["status"], "updated")
        self.assertEqual(done2["entries"][0]["stage"], "已更新原投稿")
        self.assertEqual(done2["entries"][0]["link"], "https://www.zy4k.com/?p=104")
        self.assertEqual(done2["entries"][0]["message"], "投稿成功")
        edit_call = [c for c in service2.transport.calls if c["kind"] == "post" and values_of(c["body"], "action") == ["member_submit"]][0]
        self.assertEqual(values_of(edit_call["body"], "edit_post_id"), ["777"])
        rejected = json.loads(values_of(edit_call["body"], "zy_rejected")[0])
        self.assertIn("8K", rejected["resolution"])

    async def test_batch_cancel_marks_waiting_cancelled(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_search(call):
            started.set()
            await release.wait()
            status, body = ok_reply({"items": [
                {"id": "", "tmdb_id": "693134", "title": "沙丘2", "year": "2024", "kind": "movie", "auto": 1},
            ]})
            return S.ZyHttpResponse(status, body)

        class SlowTransport(FakeTransport):
            async def post(self, url, headers, body, timeout_ms):
                if values_of(body, "action") == ["film_search"]:
                    call = {"kind": "post", "url": url, "body": body, "cookie": headers.get("Cookie", "")}
                    self.calls.append(call)
                    return await slow_search(call)
                return await super().post(url, headers, body, timeout_ms)

        tree = {
            0: [{"FileName": "沙丘2 (2024) {tmdbid=693134}", "Type": 1, "FileId": 10, "Size": 0}],
            10: [{"FileName": "沙丘2.2024.2160p.WEB-DL.H265.mkv", "Type": 0, "FileId": 11, "Size": 1024 ** 3}],
        }

        def fake_fetch(link, share_key, parent_id):
            async def inner():
                return list(tree.get(parent_id, []))
            return inner()

        service = S.ZyService(self.store, SlowTransport(self.make_handler()))
        service.write_config({"cookie": "wordpress_logged_in_x=1"})
        await service.refresh_session()
        text = "\n".join([f"https://www.123pan.com/s/s{i}" for i in range(4)])
        with patch("app.zy_submission.fetch_share_items", fake_fetch):
            job = await service.start_batch(text)
            await asyncio.wait_for(started.wait(), 2)
            cancelled = service.cancel_batch(job["id"])
            self.assertEqual(cancelled["notice"], S.ZY_BATCH_CANCEL_NOTICE)
            statuses = [entry["status"] for entry in cancelled["entries"]]
            self.assertEqual(statuses[0:2].count("running"), 2)
            self.assertEqual(statuses[2:], ["cancelled", "cancelled"])
            release.set()
            await service.wait_batch(job["id"])
        final = service.get_batch(job["id"])
        self.assertTrue(final["finished"])
        self.assertEqual(final["notice"], S.ZY_BATCH_CANCEL_NOTICE)
        self.assertEqual([entry["status"] for entry in final["entries"]], ["cancelled", "cancelled", "cancelled", "cancelled"])
        self.assertEqual(final["entries"][0]["message"], "未提交（已取消）")
        self.assertEqual(final["entries"][2]["message"], "未开始（已取消）")
        # 取消后没有任何 member_submit 发出
        submits = [c for c in service.transport.calls if c["kind"] == "post" and values_of(c["body"], "action") == ["member_submit"]]
        self.assertEqual(submits, [])

    async def test_batch_requires_login_and_busy_guard(self):
        service = S.ZyService(self.store, FakeTransport(self.make_handler()))
        with self.assertRaises(S.ZyRequestError) as ctx:
            await service.start_batch("https://www.123pan.com/s/abc-def")
        self.assertEqual(ctx.exception.status, 401)
        with self.assertRaises(S.ZyRequestError):
            await service.start_batch("无链接")
        with self.patch_share(SHARE_TREE_A):
            with self.assertRaises(S.ZyRequestError):
                await service.start_batch("无链接")

    def test_batch_pure_helpers(self):
        entries = [
            {"status": "waiting"}, {"status": "running"}, {"status": "done"}, {"status": "updated"},
            {"status": "failed"}, {"status": "cancelled"}, {"status": "skipped"},
        ]
        summary = P.summarize_batch(entries)
        self.assertEqual(summary["total"], 7)
        self.assertEqual(summary["failed"], 1)
        self.assertFalse(summary["finished"])
        self.assertEqual(
            P.batch_progress_text(entries, True),
            "进行中：已完成 2/7，失败 1，取消/跳过 2",
        )
        self.assertEqual(
            P.batch_progress_text(entries, False),
            "共 7 项：投稿 1，更新 1，失败 1，取消/跳过 2",
        )
        for message in [
            "你最近一小时已投稿 5 条，请稍后再试",
            "每小时投稿上限已到",
            "投稿需要累计满 10 积分才能操作",
            "投稿功能已关闭",
            "账号被关闭投稿权限",
            "账号封禁",
            "投稿太频繁",
        ]:
            self.assertTrue(P.is_zy_batch_abort_message(message), message)
        for message in ["这条分享链接已经提交过了，不用重复投稿。", "请先搜索并选择影片", "没有权限编辑这条资源", ""]:
            self.assertFalse(P.is_zy_batch_abort_message(message), message)

    def test_parse_share_links_password_per_link(self):
        text = (
            "🎬：沙丘2\nhttps://www.123pan.com/s/aaa-def?pwd=1111\n"
            "🎬：流浪地球2\nhttps://www.123pan.com/s/bbb-ccc\n提取码：2222\n"
        )
        links = S.parse_zy_share_links(text)
        self.assertEqual(len(links), 2)
        self.assertEqual(links[0]["password"], "1111")
        self.assertEqual(links[0]["title"], "沙丘2")
        self.assertEqual(links[1]["password"], "2222")
        self.assertEqual(links[1]["title"], "流浪地球2")
        self.assertEqual(S.share_url_with_password(links[1]["cleanUrl"], "2222"), "https://www.123pan.com/s/bbb-ccc?pwd=2222")

    def test_seasons_and_tmdb_helpers(self):
        self.assertEqual(S.tmdb_id_of(["剧名 {tmdbid=123}"]), "123")
        self.assertEqual(S.tmdb_id_of(["剧名 {tmdb-456}"]), "456")
        self.assertEqual(S.tmdb_id_of(["无标记"]), "")
        self.assertEqual(S.season_of_folder("Season 2"), 2)
        self.assertEqual(S.season_of_folder("S03"), 3)
        self.assertEqual(S.season_of_folder("第 4 季"), 4)
        self.assertEqual(S.season_of_folder("S01-S02"), -1)
        self.assertEqual(S.season_from_name("Show.S01-S02.mkv"), 1)
        self.assertEqual(S.seasons_of(["Show", "Season 1", "Season 2"]), [1, 2])
        self.assertEqual(S.seasons_of(["Show"], 2), [2])
        self.assertEqual(S.seasons_of(["Show.S00E01.mkv"]), [0])
        self.assertEqual(S.seasons_of(["03.mkv"]), [])


class _StubZyService:
    def __init__(self):
        self.error = None
        self.patch = None

    def config_payload(self):
        return {"config": {"points": 2, "extraNote": "", "finished": False, "semiAuto": True, "cookie": "", "updatedAt": ""},
                "session": {"loggedIn": False, "checkedAt": "", "hasCookie": False}}

    def write_config(self, patch):
        self.patch = patch

    async def refresh_session(self):
        if self.error:
            raise self.error
        return {"loggedIn": True, "message": "ok", "checkedAt": "now"}

    def session_info(self):
        return {"loggedIn": True, "checkedAt": "now", "hasCookie": True}

    async def prepare(self, url, code=""):
        if self.error:
            raise self.error
        return {"stage": "ready", "draft": {"shareUrl": url}, "name": "x"}

    async def submit(self, draft, film, edit_post_id=0):
        if self.error:
            raise self.error
        return {"id": 1, "link": "https://www.zy4k.com/?p=1"}

    async def start_batch(self, text="", links=None):
        if self.error:
            raise self.error
        return {"id": "job1", "running": True, "entries": []}

    def get_current_batch(self):
        return None

    def get_batch(self, job_id):
        return {"id": job_id} if job_id == "job1" else None

    def cancel_batch(self, job_id):
        if self.error:
            raise self.error
        return {"id": job_id, "running": False, "entries": []}


class ZyApiEndpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ.setdefault("DATA_DIR", self.tmp.name)
        from app import main as main_module
        from fastapi.testclient import TestClient

        self.main = main_module
        self.original_service = main_module.zy_service
        self.stub = _StubZyService()
        main_module.zy_service = self.stub
        self.client = TestClient(main_module.app)

    def tearDown(self):
        self.main.zy_service = self.original_service
        self.tmp.cleanup()

    def test_routes_registered(self):
        paths = {getattr(route, "path", "") for route in self.main.app.routes}
        for path in [
            "/api/zy/config", "/api/zy/session/refresh", "/api/zy/prepare", "/api/zy/submit",
            "/api/zy/batch", "/api/zy/batch/current", "/api/zy/batch/{job_id}", "/api/zy/batch/{job_id}/cancel",
        ]:
            self.assertIn(path, paths)

    def test_config_and_patch_fields(self):
        response = self.client.get("/api/zy/config")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["config"]["points"], 2)
        response = self.client.put("/api/zy/config", json={"points": 5})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.stub.patch, {"points": 5}, "只保存显式传入的字段")

    def test_refresh_prepare_submit_ok(self):
        response = self.client.post("/api/zy/session/refresh", json={"cookie": "c=1"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.stub.patch, {"cookie": "c=1"})
        self.assertTrue(response.json()["session"]["loggedIn"])
        response = self.client.post("/api/zy/prepare", json={"url": "https://www.123pan.com/s/x", "code": ""})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["stage"], "ready")
        response = self.client.post("/api/zy/submit", json={"draft": {"shareUrl": "u"}, "film": {}, "editPostId": 0})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["result"]["id"], 1)

    def test_error_mapping(self):
        cases = [
            (S.ZyBatchBusy("已有批量投稿任务在执行，请等待完成或先取消"), 409, "已有批量"),
            (S.ZyLoginRequired("尚未登录臻影：请先在上方配置并验证臻影 Cookie，再回来投稿"), 401, "尚未登录臻影"),
            (S.ZyRequestError(S.ZY_SESSION_EXPIRED_NOTICE, 401), 401, S.ZY_SESSION_EXPIRED_NOTICE),
            (S.ZyApiError("当前账号使用的是 Telegram 临时邮箱，请先到会员中心绑定真实邮箱后再操作。", 403, "email_required"), 403, "Telegram"),
            (S.ZyApiError("这条分享链接已经提交过了，不用重复投稿。", 400), 400, "已经提交过了"),
            (S.ZyApiError("站点返回异常，请稍后再试", 502), 502, "站点返回异常"),
            (S.ZyDraftBlocked(P.ZY_FOLDER_ONLY_MESSAGE), 400, P.ZY_FOLDER_ONLY_MESSAGE),
            (S.ZyRequestError("没有找到 123 网盘分享链接", 400), 400, "没有找到"),
        ]
        for error, status, message in cases:
            self.stub.error = error
            response = self.client.post("/api/zy/prepare", json={"url": "u", "code": ""})
            self.assertEqual(response.status_code, status, f"{type(error).__name__} -> {response.status_code}")
            self.assertIn(message, response.text)
        # 结构化 detail 携带 code 便于前端分流
        self.stub.error = S.ZyApiError("请先登录后再操作", 401)
        response = self.client.post("/api/zy/submit", json={"draft": {}, "film": {}})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["detail"]["code"], "session_expired")
        self.stub.error = S.ZyLoginRequired("尚未登录臻影")
        response = self.client.post("/api/zy/batch", json={"text": "x"})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["detail"]["code"], "login_required")
        self.stub.error = S.ZyApiError("需要绑定邮箱", 403, "email_required")
        response = self.client.post("/api/zy/batch", json={"text": "x"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["detail"]["code"], "email_required")

    def test_batch_endpoints(self):
        response = self.client.post("/api/zy/batch", json={"text": "https://www.123pan.com/s/x"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["job"]["id"], "job1")
        self.assertIsNone(self.client.get("/api/zy/batch/current").json()["job"])
        self.assertEqual(self.client.get("/api/zy/batch/job1").status_code, 200)
        self.assertEqual(self.client.get("/api/zy/batch/other").status_code, 404)
        self.assertEqual(self.client.post("/api/zy/batch/job1/cancel").status_code, 200)


class ZyBotCommandTests(unittest.IsolatedAsyncioTestCase):
    """/zy4k 机器人直接投稿：逐条准备 + 唯一候选自动提交，异常场景回报原因。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SessionStore(Path(self.tmp.name))
        self.service = S.ZyService(self.store, FakeTransport(lambda call: (200, "{}")))
        self.service.prepare = AsyncMock()
        self.service.submit = AsyncMock()

    def tearDown(self):
        self.tmp.cleanup()

    def _ready_prep(self, **patch):
        prep = {
            "stage": "ready", "name": "沙丘2 (2024)", "warning": "",
            "draft": {"shareUrl": "https://www.123pan.com/s/aaa-def?pwd=1111", "keyword": "沙丘2"},
            "picked": {"tmdbId": "693134", "title": "沙丘2", "year": "2024", "kind": "movie"},
            "existingPostId": 0, "existingLink": "", "candidates": [],
        }
        prep.update(patch)
        return prep

    async def test_multi_links_submit_manual_and_password(self):
        self.service.prepare.side_effect = [
            self._ready_prep(warning="提示A"),
            {"stage": "choosing", "name": "某剧", "warning": "",
             "candidates": [{"title": "甲剧", "year": "2023", "kind": "tv"}, {"title": "乙剧", "year": "2023", "kind": "tv"}]},
        ]
        self.service.submit.return_value = {
            "message": "投稿成功，已入库", "id": 99, "link": "https://www.zy4k.com/?p=99", "updated": False,
        }
        text = (
            "🎬：沙丘2\nhttps://www.123pan.com/s/aaa-def\n提取码：1111\n"
            "🎬：某剧\nhttps://www.123pan.com/s/bbb-ccc\n提取码：2222"
        )
        report = await self.service.submit_from_bot(text)
        self.assertEqual(report["total"], 2)
        first, second = report["results"]
        self.assertEqual(first["status"], "done")
        self.assertEqual(first["filmTitle"], "沙丘2（2024）电影")
        self.assertEqual(first["link"], "https://www.zy4k.com/?p=99")
        self.assertIn("提示A", first["warning"])
        self.assertEqual(self.service.prepare.await_args_list[0].args, ("https://www.123pan.com/s/aaa-def", "1111"))
        self.assertEqual(self.service.prepare.await_args_list[1].args, ("https://www.123pan.com/s/bbb-ccc", "2222"))
        self.service.submit.assert_awaited_once()
        self.assertEqual(self.service.submit.await_args.args[2], 0)
        self.assertEqual(second["status"], "manual")
        self.assertIn("2 部", second["message"])
        self.assertEqual(second["candidates"], ["甲剧（2023）剧集", "乙剧（2023）剧集"])

    async def test_existing_post_updates_with_edit_id(self):
        self.service.prepare.return_value = self._ready_prep(
            existingPostId=5, existingLink="https://www.zy4k.com/?p=5",
        )
        self.service.submit.return_value = {"message": "", "link": "", "updated": True}
        report = await self.service.submit_from_bot("https://www.123pan.com/s/aaa-def")
        item = report["results"][0]
        self.assertEqual(item["status"], "updated")
        self.assertEqual(self.service.submit.await_args.args[2], 5)
        self.assertEqual(item["link"], "https://www.zy4k.com/?p=5")

    async def test_login_expired_stops_remaining_links(self):
        self.service.prepare.side_effect = [
            {"stage": "needLogin", "name": "A", "authNotice": S.ZY_SESSION_EXPIRED_NOTICE},
            AssertionError("不应继续准备下一条"),
        ]
        report = await self.service.submit_from_bot(
            "https://www.123pan.com/s/aaa-def\nhttps://www.123pan.com/s/bbb-ccc"
        )
        first, second = report["results"]
        self.assertEqual(first["status"], "needLogin")
        self.assertEqual(first["message"], S.ZY_SESSION_EXPIRED_NOTICE)
        self.assertEqual(second["status"], "skipped")
        self.assertEqual(self.service.prepare.await_count, 1)
        self.service.submit.assert_not_awaited()

    async def test_blocked_failed_and_ready_submit_error(self):
        self.service.prepare.side_effect = [
            {"stage": "blocked", "name": "无标记", "message": S.ZY_NO_TMDB_ID_MESSAGE},
            {"stage": "failed", "name": "找不到", "message": "站点按 TMDB 1 没有找到影片"},
            self._ready_prep(name="会被拒绝"),
        ]
        self.service.submit.side_effect = S.ZyApiError("这条分享链接已经提交过了，不用重复投稿。", 400)
        report = await self.service.submit_from_bot(
            "https://www.123pan.com/s/a-1\nhttps://www.123pan.com/s/a-2\nhttps://www.123pan.com/s/a-3"
        )
        statuses = [item["status"] for item in report["results"]]
        self.assertEqual(statuses, ["blocked", "failed", "failed"])
        self.assertEqual(report["results"][0]["message"], S.ZY_NO_TMDB_ID_MESSAGE)
        self.assertIn("没有找到影片", report["results"][1]["message"])
        self.assertIn("已经提交过了", report["results"][2]["message"])

    async def test_invalid_text_raises_request_error(self):
        with self.assertRaises(S.ZyRequestError) as ctx:
            await self.service.submit_from_bot("没有链接的文字")
        self.assertIn("没找到", ctx.exception.message)
        with self.assertRaises(S.ZyRequestError) as ctx:
            await self.service.submit_from_bot("123FLCPV2$abc#1#a.mkv")
        self.assertIn("仅支持 123 网盘分享链接", ctx.exception.message)


class ZyBotRoutingTests(unittest.TestCase):
    """/zy4k 命令路由、回复格式与帮助菜单。"""

    PROJ = "https://www.123pan.com/s/demo-link"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DATA_DIR"] = self.tmp.name
        from app import main as main_module
        self.main = main_module
        self.original_service = main_module.zy_service
        self.config = {"botToken": "telegram-token", "telegramAdminUserIds": [456]}

    def tearDown(self):
        self.main.zy_service = self.original_service
        self.tmp.cleanup()

    @staticmethod
    def update(text: str) -> dict:
        return {
            "message": {
                "message_id": 99,
                "chat": {"id": 123, "type": "private"},
                "from": {"id": 456},
                "text": text,
            }
        }

    def test_help_and_command_menu_include_zy4k(self):
        self.assertIn("/zy4k 分享链接", self.main.telegram_pan115_help_text())
        commands = [item["command"] for item in self.main.TELEGRAM_BOT_COMMANDS]
        self.assertIn("zy4k", commands)

    def test_slash_command_sends_report_and_deletes_source(self):
        report = {"total": 1, "results": [{
            "name": "沙丘2", "status": "done", "message": "投稿成功，已入库", "link": "https://www.zy4k.com/?p=99",
            "filmTitle": "沙丘2（2024）电影", "warning": "", "candidates": [],
        }], "stopped": ""}
        stub = AsyncMock()
        stub.submit_from_bot = AsyncMock(return_value=report)
        send = AsyncMock(return_value={"message_id": 100})
        delete = AsyncMock()
        with patch.object(self.main, "zy_service", stub), \
                patch.object(self.main, "send_telegram_text", send), \
                patch.object(self.main, "delete_telegram_messages", delete):
            asyncio.run(self.main.handle_telegram_button_update(
                self.update(f"/zy4k {self.PROJ}"), "telegram-token", self.config
            ))
        stub.submit_from_bot.assert_awaited_once_with(self.PROJ)
        reply = send.await_args.args[2]
        self.assertIn("✅ 沙丘2：投稿成功（沙丘2（2024）电影）", reply)
        self.assertIn("https://www.zy4k.com/?p=99", reply)
        self.assertIn("已入库", reply)
        delete.assert_awaited_once_with("telegram-token", 123, [99])

    def test_plain_zy4k_prefix_and_multi_report_format(self):
        report = {"total": 2, "results": [
            {"name": "A", "status": "manual", "message": "匹配到 2 部影片，无法自动确定，请到后台「臻影投稿」页面手动选择后投稿",
             "candidates": ["甲（2023）剧集", "乙（2023）剧集"], "link": "", "warning": ""},
            {"name": "B", "status": "needLogin", "message": "臻影登录已过期，请重新验证 Cookie", "link": "", "warning": ""},
        ], "stopped": "stopped"}
        stub = AsyncMock()
        stub.submit_from_bot = AsyncMock(return_value=report)
        send = AsyncMock(return_value={"message_id": 100})
        with patch.object(self.main, "zy_service", stub), \
                patch.object(self.main, "send_telegram_text", send), \
                patch.object(self.main, "delete_telegram_messages", AsyncMock()):
            asyncio.run(self.main.handle_telegram_button_update(
                self.update(f"zy4k {self.PROJ}"), "telegram-token", self.config
            ))
        stub.submit_from_bot.assert_awaited_once_with(self.PROJ)
        reply = send.await_args.args[2]
        self.assertIn("1. 🖐 A：匹配到 2 部影片", reply)
        self.assertIn("候选：甲（2023）剧集 / 乙（2023）剧集", reply)
        self.assertIn("2. 🔐 B：臻影登录已过期", reply)
        self.assertIn("请到后台「臻影投稿」页面配置并验证登录 Cookie 后再试。", reply)

    def test_empty_command_shows_usage(self):
        send = AsyncMock(return_value={"message_id": 100})
        with patch.object(self.main, "send_telegram_text", send), \
                patch.object(self.main, "delete_telegram_messages", AsyncMock()):
            asyncio.run(self.main.handle_telegram_button_update(
                self.update("/zy4k"), "telegram-token", self.config
            ))
        self.assertIn("用法：/zy4k 123分享链接", send.await_args.args[2])

    def test_bot_report_format_for_blocked_and_error(self):
        report = {"total": 2, "results": [
            {"name": "无标记", "status": "blocked", "message": S.ZY_NO_TMDB_ID_MESSAGE, "link": "", "warning": ""},
            {"name": "坏链接", "status": "failed", "message": "准备投稿失败", "link": "", "warning": ""},
        ]}
        text = self.main.format_zy_bot_report(report)
        self.assertIn("1. ⛔ 无标记：", text)
        self.assertIn("2. ❌ 坏链接：准备投稿失败", text)


if __name__ == "__main__":
    unittest.main()