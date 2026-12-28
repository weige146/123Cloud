import asyncio
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.session_store import SessionStore
from app.defaults import DEFAULT_SUBMISSION_CONFIG
from app.submission import (
    build_submission_draft,
    build_submission_preview_markup,
    build_share_markup_row,
    collect_release_group,
    append_submission_draft,
    database_note_mode,
    extract_release_group,
    is_completed_media,
    save_share_media_cache,
    get_share_media_cache,
    save_submission_draft,
    select_submission_channel,
    send_submission_preview,
    send_submission_preview_result,
    share_media_cache_key,
    publish_submission_draft,
    find_submission_media,
    inspect_fastlink,
    inspect_web_share,
    should_use_cached_media,
    submission_publication_identity,
    submission_publication_message_ids,
    build_submission_resource_name,
    recognize_submission_metadata,
    apply_submission_meta_overrides,
    summarize_season_episodes,
    render_submission_caption,
    send_telegram_rich_message,
    submission_publication_identity,
    submit_submission_links,
    draft_channel_allowed,
    get_submission_draft,
    handle_submission_callback,
    submission_channel_candidates,
    telegram_submission_allowed,
    schedule_published_submission_history_cleanup,
    _detect_multi_version_note,
)
from app.submission_routing import decide_submission_channel, extract_routing_facts


class SubmissionDraftTests(unittest.TestCase):
    def test_submission_prefers_douban_rating_from_source_text(self):
        draft = asyncio.run(
            build_submission_draft(
                {"templates": {"caption": "🍿 豆瓣评分：{doubanRating}"}},
                {
                    "url": "123FLCPV2$%f#1#demo.mkv",
                    "cleanUrl": "123FLCPV2$%f#1#demo.mkv",
                    "provider": "123fastlink",
                    "sourceText": "哪吒之魔童闹海 (2025) ⭐豆瓣 8.5",
                },
                {"title": "哪吒之魔童闹海 (2025)", "fileNames": ["Ne.Zha.2.2025.2160p.mkv"]},
                "秒传链接",
                {"tmdbId": 980477, "mediaType": "movie", "title": "哪吒之魔童闹海", "year": "2025"},
            )
        )

        self.assertEqual(draft["media"]["doubanRating"], 8.5)
        self.assertIn("🍿 豆瓣评分：8.5/10", draft["caption"])

    def test_cached_media_is_enriched_with_douban_rating(self):
        cached_media = {
            "tmdbId": 1292052,
            "imdbId": "tt0111161",
            "mediaType": "movie",
            "title": "肖申克的救赎",
            "year": "1994",
            "overview": "希望让人自由",
            "posterUrl": "https://image.tmdb.org/t/p/w780/poster.jpg",
        }
        fetch = AsyncMock(
            return_value={
                "doubanRating": 9.7,
                "doubanUrl": "https://movie.douban.com/subject/1292052/",
                "doubanId": "1292052",
            }
        )

        with patch("app.tmdb.fetch_douban_rating", fetch):
            draft = asyncio.run(
                build_submission_draft(
                    {"tmdbToken": "token", "templates": {"caption": "{doubanRating}"}},
                    {"url": "https://www.123pan.com/s/demo", "cleanUrl": "https://www.123pan.com/s/demo"},
                    {"title": "肖申克的救赎 (1994)", "fileNames": []},
                    "Telegram 投稿",
                    cached_media,
                )
            )

        self.assertEqual(draft["media"]["doubanRating"], 9.7)
        self.assertEqual(draft["caption"], '<a href="https://movie.douban.com/subject/1292052/">9.7/10</a>')
        fetch.assert_awaited_once_with("tt0111161", "肖申克的救赎", "1994", "movie")

    def test_collaborator_post_uses_its_telegram_identity_instead_of_global_share_name(self):
        config = {
            "telegramAdminUserIds": [101],
            "templates": {
                "shareName": "管理员名称",
                "shareUrl": "https://example.test/admin-share",
                "caption": "👤 分享：{shareLink}",
            },
        }
        draft = asyncio.run(
            build_submission_draft(
                config,
                {"url": "https://www.123pan.com/s/demo", "cleanUrl": "https://www.123pan.com/s/demo", "title": "Demo"},
                {"title": "Demo", "fileNames": []},
                "Telegram 投稿",
                {"title": "Demo", "mediaType": "movie", "year": "2026", "overview": "简介", "posterUrl": "https://image.tmdb.org/t/p/w780/p.jpg"},
                owner_user_id=202,
                submitter={"id": 202, "username": "friend_submitter", "first_name": "朋友"},
            )
        )

        self.assertEqual(draft["submitter"]["username"], "friend_submitter")
        self.assertIn("👤 分享：@friend_submitter", draft["caption"])
        self.assertNotIn("管理员名称", draft["caption"])
        self.assertEqual(build_share_markup_row(draft, config)[0]["text"], "@friend_submitter网盘")

    def test_collaborator_only_sees_granted_channels_and_cannot_use_foreign_callback(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            config = store.write_submission_config({"botToken": "telegram-token", "telegramAdminUserIds": [101], "channelOwnerUserIds": [101]})
            store.write_user_channel_config(
                101,
                {"channels": [{"id": "allowed", "title": "Allowed", "chatId": "-1001", "allowedUserIds": [202]}, {"id": "hidden", "title": "Hidden", "chatId": "-1002", "allowedUserIds": [303]}], "routing": {}},
            )
            self.assertTrue(telegram_submission_allowed(config, 202, store))
            self.assertTrue(telegram_submission_allowed(config, 303, store))
            self.assertFalse(telegram_submission_allowed(config, 404, store))
            self.assertEqual([item["channel"]["title"] for item in submission_channel_candidates(store, 202)], ["Allowed"])

            save_submission_draft(
                store,
                {
                    "id": "collab-draft",
                    "ownerChatId": 202,
                    "ownerUserId": 202,
                    "routeOwnerUserId": 101,
                    "channelId": "allowed",
                    "share": {"cleanUrl": "https://www.123pan.com/s/demo"},
                },
            )
            # TG 回调交互已移除：授权用户只能通过后台发布自己的草稿
            self.assertTrue(draft_channel_allowed(store, get_submission_draft(store, "collab-draft"), 202))
            self.assertFalse(draft_channel_allowed(store, get_submission_draft(store, "collab-draft"), 303))

    def test_shared_channel_skips_telethon_history_scan(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            store.write_user_channel_config(101, {"channels": [{"id": "a", "title": "A", "chatId": "-100-shared"}], "routing": {}})
            store.write_user_channel_config(202, {"channels": [{"id": "b", "title": "B", "chatId": "-100-shared"}], "routing": {}})

            async def run() -> None:
                with patch("app.submission.cleanup_published_submission_history", AsyncMock()) as cleanup:
                    schedule_published_submission_history_cleanup(
                        store,
                        {"telegramApi": {"apiId": "1", "apiHash": "hash", "session": "session"}},
                        {"id": "draft"},
                        "-100-shared",
                        1,
                    )
                    await asyncio.sleep(0)
                    cleanup.assert_not_awaited()

            asyncio.run(run())
    def test_fastlink_generates_legacy_style_submission_draft(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            store.write_submission_config(
                {
                    "botToken": "telegram-token",
                    "allowedUserIds": [123456],
                    "channels": [
                        {"id": "private", "title": "私有", "chatId": "-1001", "enabled": True, "isDefault": True, "role": "private"}
                    ],
                    "routing": {"fallbackChannelId": "private", "releaseGroupChannelId": "private"},
                }
            )
            send_mock = AsyncMock()
            with patch("app.submission.send_telegram_text", send_mock):
                result = asyncio.run(
                    submit_submission_links(
                        store,
                        [
                            {
                                "url": "123FLCPV2$%f#1024#Renegade.Immortal.S01E01.mkv",
                                "cleanUrl": "123FLCPV2$%f#1024#Renegade.Immortal.S01E01.mkv",
                                "provider": "123fastlink",
                                "title": "仙逆 (2023) {tmdb-223911}",
                                "sourceText": "🎬：仙逆 (2023) {tmdb-223911}\n💾：1 GB\n📄：仙逆.2023.S01E01.2160p.WEB-DL.H265.mkv\n🔗：123FLCPV2$%f#1024#Renegade.Immortal.S01E01.mkv",
                                "inspection": {
                                    "title": "仙逆 (2023) {tmdb-223911}",
                                    "fileNames": ["仙逆.2023.S01E01.2160p.WEB-DL.H265.mkv"],
                                    "size": "1GB",
                                    "rawText": "仙逆.2023.S01E01.2160p.WEB-DL.H265.mkv",
                                },
                            }
                        ],
                        "秒传链接",
                        123456,
                    )
                )

            self.assertEqual(result["draftCount"], 1)
            self.assertEqual(result["sentCount"], 1)
            draft = result["drafts"][0]
            self.assertEqual(draft["channelTitle"], "私有")
            self.assertEqual(draft["channelId"], "")
            self.assertEqual(draft["share"]["provider"], "123fastlink")
            self.assertTrue(draft["sent"])
            self.assertEqual(draft["sentCount"], 1)
            self.assertIn("📺 TMDB: 223911", draft["caption"])
            self.assertIn("📣 路由：私有", draft["caption"])
            self.assertIn("🖥️ 画质：2160p", draft["caption"])
            self.assertIn("💽 视频：WEB-DL", draft["caption"])
            self.assertNotIn("🔗：123FLCPV2", draft["caption"])
            send_mock.assert_awaited_once()
            token, chat_id, text = send_mock.await_args.args
            self.assertEqual(token, "telegram-token")
            self.assertEqual(chat_id, 123456)
            self.assertIn("📺 TMDB: 223911", text)
            self.assertEqual(send_mock.await_args.kwargs.get("parse_mode"), "HTML")
            self.assertIn("reply_markup", send_mock.await_args.kwargs)

    def test_channel_auto_push_publishes_directly_without_preview(self):
        """频道开启 autoPush 时，路由命中的投稿跳过草稿预览直接发布；关闭时维持草稿预览。"""
        for auto_push, expect_published in ((True, True), (False, False)):
            with self.subTest(auto_push=auto_push), tempfile.TemporaryDirectory() as directory:
                store = SessionStore(Path(directory))
                store.write_submission_config(
                    {
                        "botToken": "telegram-token",
                        "allowedUserIds": [123456],
                        "channels": [
                            {"id": "private", "title": "私有", "chatId": "-1001", "enabled": True, "isDefault": True, "role": "private", "autoPush": auto_push}
                        ],
                        "routing": {"fallbackChannelId": "private", "releaseGroupChannelId": "private"},
                    }
                )
                calls = []

                async def fake_telegram_post(token, method, payload, timeout=20.0):
                    calls.append((method, payload.get("chat_id")))
                    if method in {"sendMessage", "sendPhoto"}:
                        return {"message_id": 77}
                    return {}

                with patch("app.submission.telegram_post", side_effect=fake_telegram_post), \
                        patch("app.submission.check_telegram_chat_access", AsyncMock(return_value="")), \
                        patch("app.submission.cleanup_published_submission_history", AsyncMock(return_value="")), \
                        patch("app.submission.cleanup_previous_submission_publications", AsyncMock(return_value="")):
                    result = asyncio.run(
                        submit_submission_links(
                            store,
                            [
                                {
                                    "url": "123FLCPV2$%f#1024#Renegade.Immortal.S01E01.mkv",
                                    "cleanUrl": "123FLCPV2$%f#1024#Renegade.Immortal.S01E01.mkv",
                                    "provider": "123fastlink",
                                    "title": "仙逆 (2023) {tmdb-223911}",
                                    "sourceText": "🎬：仙逆 (2023) {tmdb-223911}\n💽：1 GB\n📄：仙逆.2023.S01E01.2160p.WEB-DL.H265.mkv",
                                    "inspection": {
                                        "title": "仙逆 (2023) {tmdb-223911}",
                                        "fileNames": ["仙逆.2023.S01E01.2160p.WEB-DL.H265.mkv"],
                                        "size": "1GB",
                                        "rawText": "仙逆.2023.S01E01.2160p.WEB-DL.H265.mkv",
                                    },
                                }
                            ],
                            "秒传链接",
                            123456,
                        )
                    )

                self.assertEqual(result["draftCount"], 1)
                sent_chats = [chat for method, chat in calls if method in {"sendMessage", "sendPhoto"}]
                if expect_published:
                    self.assertEqual(result["publishedCount"], 1)
                    self.assertIsNone(get_submission_draft(store, result["drafts"][0]["id"]))
                    self.assertIn("-1001", sent_chats)
                    self.assertNotIn(123456, sent_chats)
                else:
                    self.assertEqual(result["publishedCount"], 0)
                    self.assertIsNotNone(get_submission_draft(store, result["drafts"][0]["id"]))
                    self.assertIn(123456, sent_chats)
                    self.assertNotIn("-1001", sent_chats)

    def test_fastlink_direct_push_skip_release_group_flag_controls_recognition(self):
        """油猴直投带 skipReleaseGroup 标记时客户端跳过发布组识别；不带标记维持原识别。"""
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            store.write_submission_config(
                {
                    "botToken": "telegram-token",
                    "allowedUserIds": [123456],
                    "channels": [
                        {"id": "private", "title": "私有", "chatId": "-1001", "enabled": True, "isDefault": True, "role": "private"}
                    ],
                    "routing": {"fallbackChannelId": "private", "releaseGroupChannelId": "private"},
                }
            )
            send_mock = AsyncMock()

            def build_link(skip_release_group: bool):
                link = {
                    "url": "123FLCPV2$%f#1024#Renegade.Immortal.S01E01.mkv",
                    "cleanUrl": "123FLCPV2$%f#1024#Renegade.Immortal.S01E01.mkv",
                    "provider": "123fastlink",
                    "title": "仙逆 (2023) {tmdb-223911}",
                    "sourceText": "🎬：仙逆 (2023) {tmdb-223911}\n💾：1 GB\n📄：仙逆.2023.S01E01.2160p.WEB-DL.H265-HiveWeb.mkv",
                    "inspection": {
                        "title": "仙逆 (2023) {tmdb-223911}",
                        "fileNames": ["仙逆.2023.S01E01.2160p.WEB-DL.H265-HiveWeb.mkv"],
                        "size": "1GB",
                        "rawText": "仙逆.2023.S01E01.2160p.WEB-DL.H265-HiveWeb.mkv",
                    },
                }
                if skip_release_group:
                    link["skipReleaseGroup"] = True
                return link

            def submit(skip_release_group: bool):
                with patch("app.submission.send_telegram_text", send_mock):
                    return asyncio.run(submit_submission_links(store, [build_link(skip_release_group)], "秒传链接", 123456))

            control = submit(False)["drafts"][0]
            self.assertEqual(control["metadata"].get("releaseGroup"), "HiveWeb", "不带标记时维持原有发布组识别")

            skipped = submit(True)["drafts"][0]
            self.assertFalse(skipped["metadata"].get("releaseGroup"), "带 skipReleaseGroup 标记应跳过发布组识别")
            self.assertNotIn("HiveWeb", skipped["caption"])

    def test_summarize_season_episodes_bare_episode_numbers(self):
        """裸集号命名（第1季/2021.E101.mkv）要按目录推季号统计全量集数；不能退回目录名里的「100集」。"""
        files = [f"万界独尊 (2021) {{tmdb-122612}}/第1季/2021.E{n}.mkv" for n in range(1, 131)]
        self.assertEqual(summarize_season_episodes(files), "S01E01-E130")
        # Season N 目录与 SNN 目录同样认季号
        self.assertEqual(summarize_season_episodes([f"Show/Season 02/E{n}.mkv" for n in (5, 7)]), "S02E05-E07")
        self.assertEqual(summarize_season_episodes(["Show/S03/E1.mkv", "Show/S03/E2.mkv"]), "S03E01-E02")
        # 无季目录按第 1 季
        self.assertEqual(summarize_season_episodes(["2021.E101.mkv", "2021.E102.mkv"]), "S01E101-E102")
        # 跨季裸集号各自归季
        multi = [f"番/第1季/E{n}.mkv" for n in (1, 2)] + [f"番/第2季/E{n}.mkv" for n in (1, 2, 3)]
        self.assertEqual(summarize_season_episodes(multi), "S01-S02")
        # SxxEyy 老格式行为不变；纯技术尾缀不得被裸集号误伤
        self.assertEqual(summarize_season_episodes(["Show.S01E05.mkv", "Show.S01E07.mkv"]), "S01E05-E07")
        self.assertEqual(summarize_season_episodes(["Movie.2020.1080p.WEB-DL.x265-EAC3.Atmos-HiveWeb.mkv"]), "")

    def test_fastlink_direct_push_meta_release_group_feeds_routing(self):
        """脚本去组直投的秒传 = stripped 档（频道主自己重发布、已洗组名），即使 meta 带回原始组名
        也不落 detected→私有；原始组名仍留在 routingMeta 供「stripped + 组∉白名单」细规则可选用。"""
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            store.write_submission_config({"botToken": "telegram-token", "allowedUserIds": [123456]})
            store.write_user_channel_config(
                123456,
                {
                    "channels": [
                        {"id": "private", "title": "私有", "chatId": "-1001", "enabled": True, "isDefault": True, "role": "private"},
                        {"id": "fastlink", "title": "秒传频道", "chatId": "-1002", "enabled": True, "role": ""},
                    ],
                    "routing": {
                        "version": 2,
                        "publicReleaseGroups": ["HiveWeb"],
                        "rules": [
                            {"id": "r1", "name": "非白名单发布组", "when": {"releaseGroupState": ["detected"], "releaseGroupWhitelist": ["notIn"]}, "channelId": "private"},
                            {"id": "r2", "name": "去组秒传帖", "when": {"releaseGroupState": ["stripped"]}, "channelId": "fastlink"},
                        ],
                        "fallbackChannelId": "",
                    },
                },
            )
            file_names = [f"Show.S01E{n}.2026.2160p.WEB-DL.10bit.HEVC.mkv" for n in range(1, 5)]
            source_text = "🎬：京城奇探 (2026)\n💾：8 GB\n" + "\n".join(f"📄：{name}" for name in file_names)
            send_mock = AsyncMock()

            def submit(extra):
                link = {
                    "url": "123FLCPV2$%f#1024#京城奇探.123fastlink.json",
                    "cleanUrl": "123FLCPV2$%f#1024#京城奇探.123fastlink.json",
                    "provider": "123fastlink",
                    "title": "京城奇探 (2026)",
                    "sourceText": source_text,
                    "skipReleaseGroup": True,
                    "meta": {"seasonEpisode": "S01E01-E04", "mediaType": "tv", **extra},
                    "inspection": {"title": "京城奇探 (2026)", "fileNames": file_names, "size": "8 GB", "rawText": source_text},
                }
                with patch("app.submission.send_telegram_text", send_mock):
                    return asyncio.run(submit_submission_links(store, [link], "秒传链接", 123456))["drafts"][0]

            with_group = submit({"releaseGroup": "WiKi", "releaseGroupStripped": "1"})
            self.assertEqual(with_group["routingMeta"]["releaseGroup"], "WiKi", "原始组名仍带进路由事实供细规则用")
            self.assertNotIn("releaseGroup", with_group["metadata"], "meta 组名只喂路由，不参与识别渲染")
            # 关键：开了去组的秒传 = stripped 档（频道主自己重发布），即使原始有组也不落 detected→私有
            self.assertEqual(with_group["routeChannelId"], "fastlink")
            self.assertEqual(with_group["routeDecision"]["ruleName"], "去组秒传帖")

            stripped_only = submit({})
            self.assertEqual(stripped_only["routeChannelId"], "fastlink")
            self.assertEqual(stripped_only["routeDecision"]["ruleName"], "去组秒传帖")

    def test_recognize_bare_episode_fastlink_uses_file_count_not_folder_claim(self):
        """直投上下文只有裸集号文件 + 目录名写着「100集」时，集数按文件实况（130 集）识别。"""
        file_names = [f"万界独尊 2021 100集(4K)/第1季/2021.E{n}.mkv" for n in range(1, 131)]
        source_text = "🎬：万界独尊 (2021) {tmdb-122612}\n💾：217 GB\n" + "\n".join(f"📄：{name}" for name in file_names)
        metadata = recognize_submission_metadata(
            source_text,
            {"title": "万界独尊 (2021) {tmdb-122612}", "fileNames": file_names, "size": "217 GB", "rawText": source_text},
            {},
        )
        self.assertEqual(metadata["seasonEpisode"], "S01E01-E130")
        self.assertEqual(metadata["mediaType"], "tv")

    def test_fastlink_direct_push_meta_episode_range_wins(self):
        """脚本 meta 的结构化识别逐字段优先；原盘显示映射等客户端逻辑照常套在 meta 原始值上。"""
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            store.write_submission_config(
                {
                    "botToken": "telegram-token",
                    "allowedUserIds": [123456],
                    "channels": [
                        {"id": "private", "title": "私有", "chatId": "-1001", "enabled": True, "isDefault": True, "role": "private"}
                    ],
                    "routing": {"fallbackChannelId": "private", "releaseGroupChannelId": "private"},
                }
            )
            file_names = [f"万界独尊 2021 100集(4K)/第1季/2021.E{n}.mkv" for n in range(1, 101)]
            source_text = "🎬：万界独尊 (2021) {tmdb-122612}\n💾：217 GB\n" + "\n".join(f"📄：{name}" for name in file_names)
            send_mock = AsyncMock()

            def submit(meta):
                link = {
                    "url": "123FLCPV2$%f#1024#万界独尊.123fastlink.json",
                    "cleanUrl": "123FLCPV2$%f#1024#万界独尊.123fastlink.json",
                    "provider": "123fastlink",
                    "title": "万界独尊 (2021) {tmdb-122612}",
                    "sourceText": source_text,
                    "inspection": {
                        "title": "万界独尊 (2021) {tmdb-122612}",
                        "fileNames": file_names,
                        "size": "217 GB",
                        "rawText": source_text,
                    },
                }
                if meta is not None:
                    link["meta"] = meta
                    # 真实场景成套：带 meta 的秒传是脚本开了「去除发布组」导出的
                    link["skipReleaseGroup"] = True
                with patch("app.submission.send_telegram_text", send_mock):
                    return asyncio.run(submit_submission_links(store, [link], "秒传链接", 123456))["drafts"][0]

            control = submit(None)
            self.assertEqual(control["metadata"]["seasonEpisode"], "S01E01-E100", "无 meta 时客户端按样本识别（裸集号）")

            with_meta = submit(
                {
                    "seasonEpisode": "S01E01-E486",
                    "mediaType": "tv",
                    "quality": "2160p",
                    "source": "UHD BluRay Remux",
                    "videoCodec": "H265",
                    "audioCodec": "TrueHD.7.1.Atmos",
                    "fps": "25fps",
                    "bitDepth": "10bit",
                }
            )
            self.assertEqual(with_meta["metadata"]["seasonEpisode"], "S01E01-E486", "脚本全量算出的季集范围应覆盖截断样本")
            self.assertEqual(with_meta["metadata"]["mediaType"], "tv")
            self.assertEqual(with_meta["metadata"]["quality"], "2160p")
            self.assertEqual(with_meta["metadata"]["source"], "UHD BluRay Remux", "meta 传原始识别值")
            self.assertEqual(with_meta["metadata"]["resourceType"], "UHD BluRay Remux")
            self.assertEqual(with_meta["metadata"]["audioCodec"], "TrueHD.7.1.Atmos")
            # 频道备注默认复用臻影备注口径（zy_submission_tags）：原盘源识别成「蓝光原盘 REMUX」写进备注
            self.assertIn("蓝光原盘 REMUX", with_meta["caption"])
            self.assertNotIn("蓝光原盘 REMUX", control["caption"], "对照草稿没有原盘信号，不误写原盘备注")

    def test_fastlink_json_preview_does_not_send_seed_document_to_bot(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            store.write_submission_config(
                {
                    "botToken": "telegram-token",
                    "allowedUserIds": [123456],
                    "templates": {"caption": "🎬 <b>{title}</b>\n{shareUrl}\n📣 路由：{routeChannel}"},
                    "channels": [
                        {"id": "private", "title": "私有", "chatId": "-1001", "enabled": True, "isDefault": True, "role": "private"}
                    ],
                }
            )
            send_text = AsyncMock(return_value={"message_id": 88})
            send_document = AsyncMock(return_value={"message_id": 89})
            link = {
                "url": "123fastlink-json://abc/Season.123fastlink.json",
                "cleanUrl": "123fastlink-json://abc/Season.123fastlink.json",
                "provider": "123fastlink",
                "title": "仙逆 (2023) {tmdb-223911}",
                "sourceText": "🎬：仙逆 (2023) {tmdb-223911}\n📄：仙逆.S01E01.2160p.WEB-DL.mkv\n📎：Season.123fastlink.json",
                "inspection": {
                    "title": "仙逆 (2023) {tmdb-223911}",
                    "fileNames": ["仙逆.S01E01.2160p.WEB-DL.mkv"],
                    "size": "1GB",
                    "rawText": "仙逆.S01E01.2160p.WEB-DL.mkv",
                },
                "documents": [
                    {
                        "type": "fastlink_json",
                        "fileName": "Season.123fastlink.json",
                        "mimeType": "application/json",
                        "content": '{"files":[]}',
                    }
                ],
            }

            with patch("app.submission.send_telegram_text", send_text), patch("app.submission.send_telegram_document", send_document):
                result = asyncio.run(submit_submission_links(store, [link], "秒传链接", 123456))

            draft = result["drafts"][0]
            self.assertEqual(draft["documents"][0]["fileName"], "Season.123fastlink.json")
            self.assertNotIn("123fastlink-json://", draft["caption"])
            send_document.assert_not_called()
            rows = send_text.await_args.kwargs["reply_markup"]["inline_keyboard"]
            self.assertFalse(any(row[0].get("text") == "秒传链接" for row in rows))
            self.assertTrue(any(row[0].get("text") == "📣 发布到频道" for row in rows))

    def test_media_cache_rejected_when_title_mismatches(self):
        """TMDB 电影/剧集两套 ID 空间同数字撞库：缓存标题与本次识别标题对不上时必须弃用重新识别。"""
        cached = {
            "tmdbId": 272272, "mediaType": "movie", "title": "The Jilting of Granny Weatherall", "year": "1980",
            "overview": "旧简介", "posterUrl": "https://image.tmdb.org/t/p/w780/old.jpg", "backdropUrl": "",
        }
        metadata = {"tmdbId": 272272, "mediaType": "tv", "title": "J Music", "year": "2023"}
        self.assertIsNone(should_use_cached_media(cached, metadata))
        # 标题对得上照常命中
        good = {
            "tmdbId": 272272, "mediaType": "tv", "title": "J Music", "year": "2023",
            "overview": "", "posterUrl": "https://image.tmdb.org/t/p/w780/p.jpg", "backdropUrl": "",
        }
        self.assertEqual(should_use_cached_media(good, metadata), good)
        # 识别标题缺失时不误伤（维持旧行为）
        self.assertEqual(should_use_cached_media(cached, {"tmdbId": 272272}), cached)

    def test_media_cache_empty_display_data_reidentifies(self):
        """识别时 TMDB 条目还是空壳（无海报无简介），空结果被缓存后永远不自愈；
        自动识别的缓存三样全空必须弃用重查，手动指定的是用户明确选择保持复用。"""
        empty = {"tmdbId": 200851, "mediaType": "tv", "title": "凌云壮志包青天", "year": "2005"}
        metadata = {"tmdbId": 200851, "mediaType": "tv", "title": "凌云壮志包青天", "year": "2005"}
        self.assertIsNone(should_use_cached_media(dict(empty), metadata, "auto"))
        self.assertIsNone(should_use_cached_media(dict(empty), metadata))
        self.assertEqual(should_use_cached_media(dict(empty), metadata, "manual"), empty)
        # 有海报（或仅有背景图/简介）照常命中
        rich = {**empty, "posterUrl": "https://image.tmdb.org/t/p/w780/p.jpg"}
        self.assertEqual(should_use_cached_media(rich, metadata), rich)
        overview_only = {**empty, "overview": "后来补的简介"}
        self.assertEqual(should_use_cached_media(overview_only, metadata), overview_only)

    def test_empty_auto_cache_reidentifies_and_selfheals(self):
        """空海报缓存重推时弃用重查：拿到 TMDB 新数据进草稿，并写回缓存完成自愈。"""
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            link = "123FLCPV2$%f#1024#Empty.Cache.2026.2160p.WEB-DL-HiveWeb.mkv"
            stale = {
                "tmdbId": 301345, "mediaType": "tv", "title": "京城奇探", "year": "2026",
                "originalTitle": "", "aliases": [], "overview": "", "posterUrl": "", "backdropUrl": "",
                "voteAverage": None, "genres": [], "status": "", "tmdbUrl": "https://www.themoviedb.org/tv/301345",
            }
            store.write_submission_config(
                {
                    "tmdbToken": "token",
                    "allowedUserIds": [123456],
                    "channels": [
                        {"id": "private", "title": "私有", "chatId": "-1001", "enabled": True, "isDefault": True, "role": "private"}
                    ]
                }
            )
            save_share_media_cache(store, link, stale, "auto")

            refreshed = {**stale, "overview": "新简介", "posterUrl": "https://image.tmdb.org/t/p/w780/new.jpg", "voteAverage": 7.0}
            find_calls = []

            async def fake_find(token, language, tmdb_id, media_type, force_refresh=False):
                find_calls.append(force_refresh)
                return [dict(refreshed)]

            async def fake_douban(imdb_id="", title="", year="", media_type=""):
                return None

            with patch("app.tmdb.tmdb_find_by_id", side_effect=fake_find), \
                    patch("app.tmdb.fetch_douban_rating", side_effect=fake_douban):
                result = asyncio.run(
                    submit_submission_links(
                        store,
                        [
                            {
                                "url": link,
                                "cleanUrl": link,
                                "provider": "123fastlink",
                                "title": "京城奇探 (2026) {tmdb-301345}",
                                "sourceText": "🎬：京城奇探 (2026) {tmdb-301345}\n📄：Empty.Cache.2026.2160p.WEB-DL-HiveWeb.mkv\n🔗：" + link,
                                "inspection": {
                                    "title": "京城奇探 (2026) {tmdb-301345}",
                                    "fileNames": ["Empty.Cache.2026.2160p.WEB-DL-HiveWeb.mkv"],
                                    "size": "1GB",
                                    "rawText": "Empty.Cache.2026.2160p.WEB-DL-HiveWeb.mkv",
                                },
                            }
                        ],
                        "秒传链接",
                    )
                )

            draft = result["drafts"][0]
            self.assertEqual(find_calls, [True])
            self.assertEqual(draft["media"]["posterUrl"], "https://image.tmdb.org/t/p/w780/new.jpg")
            self.assertIn("新简介", draft["caption"])
            healed = get_share_media_cache(store, link)
            self.assertEqual(healed.get("media", {}).get("posterUrl"), "https://image.tmdb.org/t/p/w780/new.jpg")
            self.assertEqual(healed.get("source"), "auto")

    def test_find_media_searches_title_when_id_result_mismatches(self):
        """ID 直查到的片子标题与识别标题对不上（ID 撞库/标记打错）时，补标题搜索让评分裁决。"""
        async def fake_find(token, language, tmdb_id, media_type, force_refresh=False):
            if media_type == "tv":
                return [{
                    "tmdbId": 272272, "mediaType": "tv", "title": "The Jilting of Granny Weatherall",
                    "originalTitle": "", "aliases": [], "year": "1980", "voteAverage": 4.0, "genres": [],
                }]
            return []

        async def fake_search(token, language, query, year, media_type, limit=12, force_refresh=False):
            assert query == "J Music" and year == "2023"
            return [{
                "tmdbId": 345678, "mediaType": "tv", "title": "J Music",
                "originalTitle": "", "aliases": [], "year": "2023", "voteAverage": 0, "genres": [],
            }]

        metadata = {"tmdbId": 272272, "mediaType": "tv", "title": "J Music", "year": "2023"}
        inspection = {"fileNames": ["Season 1/J Music.2023.S01E01.1080p.MyTVSuper.WEB-DL.H265.AAC-ADWeb.mkv"]}
        with patch("app.tmdb.tmdb_find_by_id", side_effect=fake_find), \
                patch("app.tmdb.tmdb_search_candidates", side_effect=fake_search):
            media = asyncio.run(find_submission_media({"tmdbToken": "token"}, metadata, inspection))

        self.assertEqual(media["tmdbId"], 345678)
        self.assertEqual(media["title"], "J Music")
        self.assertEqual(media["mediaType"], "tv")

    def test_fastlink_source_context_feeds_inspection(self):
        """秒传直投上下文：脚本推来的 💾 总体积 + 📄 真实文件名要喂给识别，
        种子名本身没有画质/大小/集数信息（否则会把种子文件自己当成作品识别）。"""
        link = {
            "url": "123FLCPV2$%2AVLL53Urfzyr9I4Cyx2rX#36835#J Music (2023) {tmdb-272272}.123fastlink.json",
            "cleanUrl": "123FLCPV2$%2AVLL53Urfzyr9I4Cyx2rX#36835#J Music (2023) {tmdb-272272}.123fastlink.json",
            "provider": "123fastlink",
            "title": "J Music (2023) {tmdb-272272}",
            "sourceText": (
                "🎬：J Music (2023) {tmdb-272272}\n💾：6.1GB\n"
                "📄：Season 1/J Music.2023.S01E01.1080p.MyTVSuper.WEB-DL.H265.AAC-ADWeb.mkv\n"
                "📄：Season 1/J Music.2023.S01E02.1080p.MyTVSuper.WEB-DL.H265.AAC-ADWeb.mkv"
            ),
        }
        inspection = inspect_fastlink(link)

        self.assertEqual(inspection["size"], "6.1GB")
        self.assertEqual(
            inspection["fileNames"],
            [
                "Season 1/J Music.2023.S01E01.1080p.MyTVSuper.WEB-DL.H265.AAC-ADWeb.mkv",
                "Season 1/J Music.2023.S01E02.1080p.MyTVSuper.WEB-DL.H265.AAC-ADWeb.mkv",
            ],
        )
        # 没有上下文时回退种子名，不至于空手
        fallback = inspect_fastlink({**link, "sourceText": ""})
        self.assertIn("J Music (2023)", fallback["title"])
        self.assertEqual(fallback["size"], "35.97 KB")

    def test_submission_resubmitting_same_link_cleans_stale_draft_message(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            store.write_submission_config(
                {
                    "botToken": "telegram-token",
                    "allowedUserIds": [123456],
                    "channels": [
                        {"id": "private", "title": "私有", "chatId": "-1001", "enabled": True, "isDefault": True, "role": "private"}
                    ],
                    "routing": {"fallbackChannelId": "private", "releaseGroupChannelId": "private"},
                }
            )
            message_id = 100
            deleted = []

            async def fake_send_text(*args, **kwargs):
                nonlocal message_id
                message_id += 1
                return {"message_id": message_id}

            async def fake_delete_messages(_token, chat_id, ids):
                deleted.append((chat_id, list(ids)))

            link = {
                "url": "123FLCPV2$%f#1024#Renegade.Immortal.S01E01.mkv",
                "cleanUrl": "123FLCPV2$%f#1024#Renegade.Immortal.S01E01.mkv",
                "provider": "123fastlink",
                "title": "仙逆 (2023) {tmdb-223911}",
                "sourceText": "🎬：仙逆 (2023) {tmdb-223911}\n💾：1 GB\n📄：仙逆.2023.S01E01.2160p.WEB-DL.H265.mkv\n🔗：123FLCPV2$%f#1024#Renegade.Immortal.S01E01.mkv",
                "inspection": {
                    "title": "仙逆 (2023) {tmdb-223911}",
                    "fileNames": ["仙逆.2023.S01E01.2160p.WEB-DL.H265.mkv"],
                    "size": "1GB",
                    "rawText": "仙逆.2023.S01E01.2160p.WEB-DL.H265.mkv",
                },
            }
            with patch("app.submission.send_telegram_text", side_effect=fake_send_text), patch("app.submission.delete_telegram_messages", side_effect=fake_delete_messages):
                first = asyncio.run(submit_submission_links(store, [link], "秒传链接", 123456))
                second = asyncio.run(submit_submission_links(store, [link], "秒传链接", 123456))

            drafts = store.read_value("submission_drafts")
            self.assertEqual(len(drafts), 1)
            self.assertEqual(drafts[0]["id"], second["drafts"][0]["id"])
            self.assertNotEqual(first["drafts"][0]["id"], second["drafts"][0]["id"])
            self.assertEqual(deleted, [(123456, [0, 101, 0])])

    def test_web_share_inspection_keeps_api_file_info_and_size(self):
        async def fake_fetch(_link, _share_key, parent_file_id):
            if parent_file_id == 0:
                return [{"FileId": 10, "FileName": "京城奇探 (2026)", "Type": 1, "Size": 1073741824}]
            return [{"FileId": 11, "FileName": "Cases.Between.Us.S01E01.2026.2160p.WEB-DL.H.265.AAC-HiveWeb.mp4", "Type": 0, "Size": 1073741824}]

        with patch("app.submission.fetch_share_items", side_effect=fake_fetch):
            result = asyncio.run(inspect_web_share({"cleanUrl": "https://1813278387.share.123pan.cn/123pan/test?pwd=ABCD", "password": "ABCD"}))

        self.assertEqual(result["title"], "京城奇探 (2026)")
        self.assertEqual(result["size"], "1 GB")
        self.assertEqual(
            result["fileNames"],
            [
                "京城奇探 (2026)",
                "京城奇探 (2026)/Cases.Between.Us.S01E01.2026.2160p.WEB-DL.H.265.AAC-HiveWeb.mp4",
            ],
        )

    def test_submission_source_label_mapping_matches_legacy_display_rules(self):
        config = {
            "ruleConfig": {
                "display": {
                    "sourceLabels": [
                        {"enabled": True, "source": "UHD BluRay Remux", "template": "{{resolution4k}}蓝光原盘REMUX", "order": 100},
                        {"enabled": True, "source": "BluRay Remux", "template": "{{resolution}}蓝光原盘REMUX", "order": 90},
                    ]
                }
            }
        }

        name = build_submission_resource_name(
            {"quality": "2160p", "source": "UHD BluRay Remux", "videoCodec": "HEVC", "audioCodec": "TrueHD", "releaseGroup": "Group"},
            [],
            config,
        )

        self.assertIn("4K蓝光原盘REMUX", name)
        self.assertIn("HEVC", name)
        self.assertIn("[Group]", name)

    def test_submission_resource_name_hdr_vivid_without_duplicate_hdr(self):
        """HDR.Vivid 文件名不应在资源行里再补一个 HDR（回归：HDR.Vivid HDR）。"""
        files = [
            "A Father's Debt.2026.S01E01.2160p.WEB-DL.HDR.Vivid.60fps.H265.DDP.2.0-HiveWeb.mkv",
            "A Father's Debt.2026.S01E02.2160p.WEB-DL.HDR.Vivid.60fps.H265.DDP.2.0-HiveWeb.mkv",
        ]
        metadata = recognize_submission_metadata("", {"fileNames": files}, {})
        name = build_submission_resource_name(metadata, files, {})
        self.assertIn("HDR.Vivid", name)
        self.assertNotIn("HDR.Vivid HDR", name)
        self.assertEqual(name.upper().count("HDR"), 1)

    def test_submission_resource_name_keeps_hdr10_plus(self):
        """HDR10+ 不应被降级成 HDR10，也不应与 HDR 重复。"""
        files = [
            "Show.2025.S01E01.2160p.WEB-DL.HDR10+.60fps.H265.DDP.2.0-HiveWeb.mkv",
            "Show.2025.S01E02.2160p.WEB-DL.HDR10+.60fps.H265.DDP.2.0-HiveWeb.mkv",
        ]
        metadata = recognize_submission_metadata("", {"fileNames": files}, {})
        name = build_submission_resource_name(metadata, files, {})
        self.assertIn("HDR10+", name)
        self.assertNotIn("HDR10 HDR", name)
        self.assertNotIn("HDR10 HDR10", name)

    def test_submission_resource_name_dedups_high_quality_inside_effect(self):
        """脚本直投 meta 的 effect 汇总里已含 HQ，资源行不应再写一遍（回归：HQ DV HQ）。"""
        files = [
            "Show.2026.S01E01.2160p.WEB-DL.YOUKU.HQ.DV.60fps.H265.AAC.2.0.mkv",
            "Show.2026.S01E02.2160p.WEB-DL.YOUKU.HQ.DV.60fps.H265.AAC.2.0.mkv",
        ]
        metadata = recognize_submission_metadata("", {"fileNames": files}, {})
        # 油猴秒传直投带过来的 effect 是合并值（DV + 高规格），客户端 highQuality 另算一份
        metadata = apply_submission_meta_overrides(metadata, {"effect": "DV HQ"})
        self.assertEqual(metadata["highQuality"], "HQ")
        name = build_submission_resource_name(metadata, files, {})
        self.assertEqual(name.upper().count("HQ"), 1)
        self.assertIn("DV", name)
        self.assertNotIn("HQ DV HQ", name)

    def test_submission_resource_name_dedups_edr_inside_effect(self):
        """EDR 走独立槽位、effect 里也可能带 EDR，同样不能写两遍。"""
        files = ["Show.2026.S01E01.2160p.WEB-DL.EDR.60fps.H265.AAC.2.0.mkv"]
        metadata = recognize_submission_metadata("", {"fileNames": files}, {})
        metadata = apply_submission_meta_overrides(metadata, {"effect": "DV EDR"})
        name = build_submission_resource_name(metadata, files, {})
        self.assertEqual(name.upper().count("EDR"), 1)

    def test_submission_resource_name_keeps_multi_word_values_in_order(self):
        """逐词去重不能打乱或丢掉多词字段（HDR.Vivid / UHD BluRay Remux 这类）。"""
        files = ["Show.2026.S01E01.2160p.UHD.BluRay.Remux.HDR.Vivid.H265.DTS-HD.MA.5.1-Group.mkv"]
        metadata = recognize_submission_metadata("", {"fileNames": files}, {})
        name = build_submission_resource_name(metadata, files, {})
        self.assertIn("UHD BluRay Remux", name)
        self.assertIn("HDR.Vivid", name)
        self.assertEqual(name.upper().count("HDR"), 1)
        self.assertEqual(name.upper().count("REMUX"), 1)

    def test_fastlink_copy_text_button_only_within_telegram_limit(self):
        """超过 copy_text 256 字符上限的多文件秒传链接不应生成复制按钮。"""
        draft = lambda link: {
            "id": "draft-1",
            "share": {"cleanUrl": link, "provider": "123fastlink"},
        }
        short_link = "123FLCPV2$abc#1024#Show.S01E01.mkv"
        long_link = "123FLCPV2$" + "很长的路径/" + "x" * 300

        for markup_builder in (build_submission_preview_markup,):
            markup = markup_builder(draft(short_link), {}, None)
            self.assertIn("copy_text", str(markup))
            overflow = markup_builder(draft(long_link), {}, None)
            self.assertNotIn("copy_text", str(overflow))
            self.assertIn("发布到频道", str(overflow))  # 其余键盘保留

        row = build_share_markup_row(draft(short_link), {})
        self.assertIn("copy_text", str(row))
        self.assertIsNone(build_share_markup_row(draft(long_link), {}))

    def test_submission_reuses_legacy_share_media_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            link = "123FLCPV2$%f#1024#Cached.Movie.2026.2160p.WEB-DL-HiveWeb.mkv"
            cached_media = {
                "tmdbId": 301345,
                "mediaType": "tv",
                "title": "京城奇探",
                "year": "2026",
                "overview": "缓存简介",
                "posterUrl": "https://image.tmdb.org/t/p/w780/poster.jpg",
                "backdropUrl": "https://image.tmdb.org/t/p/w1280/backdrop.jpg",
                "voteAverage": 8.0,
                "genres": ["剧情"],
                "status": "Ended",
                "tmdbUrl": "https://www.themoviedb.org/tv/301345",
            }
            store.write_submission_config(
                {
                    "allowedUserIds": [123456],
                    "channels": [
                        {"id": "private", "title": "私有", "chatId": "-1001", "enabled": True, "isDefault": True, "role": "private"}
                    ]
                }
            )
            save_share_media_cache(store, link, cached_media, "manual")

            result = asyncio.run(
                submit_submission_links(
                    store,
                    [
                        {
                            "url": link,
                            "cleanUrl": link,
                            "provider": "123fastlink",
                            "title": "京城奇探 (2026)",
                            "sourceText": "🎬：京城奇探 (2026)\n📄：Cached.Movie.2026.2160p.WEB-DL-HiveWeb.mkv\n🔗：" + link,
                            "inspection": {
                                "title": "京城奇探 (2026)",
                                "fileNames": ["Cached.Movie.2026.2160p.WEB-DL-HiveWeb.mkv"],
                                "size": "1GB",
                                "rawText": "Cached.Movie.2026.2160p.WEB-DL-HiveWeb.mkv",
                            },
                        }
                    ],
                    "秒传链接",
                )
            )

            draft = result["drafts"][0]
            self.assertEqual(draft["media"]["tmdbId"], 301345)
            self.assertEqual(draft["media"]["posterUrl"], "https://image.tmdb.org/t/p/w780/poster.jpg")
            self.assertIn("缓存简介", draft["caption"])

    def test_preview_uses_photo_when_media_image_exists(self):
        draft = {
            "id": "draft1",
            "caption": "🎬 <b>京城奇探 (2026)</b>",
            "share": {"provider": "123fastlink", "cleanUrl": "123FLCPV2$%f#1#a.mkv"},
            "media": {"backdropUrl": "https://image.tmdb.org/t/p/w1280/backdrop.jpg", "posterUrl": ""},
        }
        photo_mock = AsyncMock()
        text_mock = AsyncMock()
        edit_caption_mock = AsyncMock()
        with patch("app.submission.send_telegram_photo", photo_mock), \
             patch("app.submission.send_telegram_text", text_mock), \
             patch("app.submission.edit_telegram_message_caption", edit_caption_mock):
            sent = asyncio.run(send_submission_preview("telegram-token", 123456, draft, {"templates": {"shareName": "123"}}))

        self.assertEqual(sent, 1)
        photo_mock.assert_awaited_once()
        text_mock.assert_not_called()
        edit_caption_mock.assert_awaited_once()
        self.assertEqual(photo_mock.await_args[0][:3], ("telegram-token", 123456, "https://image.tmdb.org/t/p/w1280/backdrop.jpg"))
        self.assertEqual(photo_mock.await_args[0][3], "")
        self.assertEqual(edit_caption_mock.await_args[0][3], "🎬 <b>京城奇探 (2026)</b>")
        self.assertIsNotNone(edit_caption_mock.await_args[0][4])

    def test_release_group_and_route_match_legacy_project_rules(self):
        config = {
            "channels": [
                {"id": "private", "title": "私有", "enabled": True, "role": "private"},
                {"id": "updating", "title": "公开-更新", "enabled": True, "role": "public_updating"},
                {"id": "completed", "title": "公开-完结", "enabled": True, "role": "public_completed"},
            ],
            "routing": {
                "publicReleaseGroups": ["HiveWeb"],
                "releaseGroupChannelId": "private",
                "noReleaseGroupCompletedChannelId": "completed",
                "noReleaseGroupUpdatingChannelId": "updating",
            },
            "ruleConfig": {"recognition": {"releaseGroups": ["Mo Cuishle"]}},
        }
        self.assertEqual(extract_release_group("Cases.Between.Us.S01E01.2026.2160p.WEB-DL.60FPS.H.265.AAC-HiveWeb.mp4", config), "HiveWeb")
        self.assertEqual(extract_release_group("Movie.Name.2026.2160p.WEB-DL-Mo Cuishle.mkv", config), "Mo Cuishle")
        self.assertEqual(extract_release_group("Movie.Name.2026.1080p.WEB-DL-10.mkv", config), "10")
        self.assertEqual(
            collect_release_group(
                [
                    "航海王 (1999) {tmdb-37854}/Season 10",
                    "航海王 (1999) {tmdb-37854}/Season 1/One Piece.1999.S01E01.1080p.NF.H264.DDP 2.0-HHWEB.mkv",
                ],
                config,
            ),
            "HHWEB",
        )
        self.assertEqual(
            collect_release_group(
                [
                    "Example (2026)/Season 10",
                    "Example (2026)/Season 10/Example.S10E01.1080p.WEB-DL-10.mkv",
                ],
                config,
            ),
            "10",
        )
        no_group = recognize_submission_metadata(
            "Example (2026)",
            {
                "title": "Example (2026)",
                "fileNames": [
                    "Example (2026)/Season 10",
                    "Example (2026)/Season 10/Example.S10E01.1080p.WEB-DL.mkv",
                ],
                "rawText": "",
            },
            config,
        )
        self.assertNotIn("releaseGroup", no_group)

        draft = {
            "media": {"mediaType": "tv", "status": "Ended", "seasons": [{"seasonNumber": 1, "episodeCount": 12}]},
            "metadata": {"seasonEpisode": "S01E01-E07", "releaseGroup": "HiveWeb"},
            "inspection": {
                "title": "京城奇探 (2026) 完结",
                "fileNames": [f"Cases.Between.Us.S01E{episode:02d}.2026.2160p.WEB-DL.60FPS.H.265.AAC-HiveWeb.mp4" for episode in range(1, 8)],
            },
        }
        self.assertFalse(is_completed_media(draft))
        self.assertEqual(select_submission_channel(config, draft)["id"], "updating")

        completed_draft = {
            **draft,
            "media": {"mediaType": "tv", "status": "Returning Series", "seasons": [{"seasonNumber": 1, "episodeCount": 12}]},
            "metadata": {"seasonEpisode": "S01E01-E12", "releaseGroup": "HiveWeb"},
            "inspection": {
                "title": "京城奇探 (2026)",
                "fileNames": [f"Cases.Between.Us.S01E{episode:02d}.2026.2160p.WEB-DL.60FPS.H.265.AAC-HiveWeb.mp4" for episode in range(1, 13)],
            },
        }
        self.assertTrue(is_completed_media(completed_draft))
        self.assertEqual(select_submission_channel(config, completed_draft)["id"], "completed")

        mixed_version_files = [
            *[f"Season 1 2160p/Show.S01E{episode:02d}.2160p.WEB-DL.HiveWeb.mp4" for episode in range(1, 13)],
            *[f"Season 1 1080p/Show.S01E{episode:02d}.1080p.WEB-DL.PTer.mp4" for episode in range(1, 8)],
        ]
        mixed_version_draft = {
            **completed_draft,
            "inspection": {
                "title": "京城奇探 (2026)",
                "fileNames": mixed_version_files,
            },
        }
        self.assertFalse(is_completed_media(mixed_version_draft))
        self.assertEqual(select_submission_channel(config, mixed_version_draft)["id"], "updating")
        mixed_note = _detect_multi_version_note(mixed_version_files, config, completed_draft["media"])
        mixed_lines = mixed_note.splitlines()
        self.assertEqual(len(mixed_lines), 2)
        self.assertIn("2160p", mixed_lines[0])
        self.assertIn("完结", mixed_lines[0])
        self.assertIn("1080p", mixed_lines[1])
        self.assertIn("更新至 E07", mixed_lines[1])

        private_draft = {
            **draft,
            "metadata": {"seasonEpisode": "S01E01-E07", "releaseGroup": "Mo Cuishle"},
        }
        self.assertEqual(select_submission_channel(config, private_draft)["id"], "private")

    def test_streaming_source_tag_not_misdetected_as_release_group(self):
        """流媒体 WEB-DL 命名里「编码/音效-来源」组合（H.264-NF、Atmos-NF、x264-DSNP）不是发布组——
        连字符分支已按尾段（NF 是来源）正确拒绝，点/空格兜底不得把带连字符的整段误捞成组；
        真发布组（连字符尾段 NTb/HiveWeb、配置组）照常识别。这类误判会把秒传帖从公开错分到私有。"""
        config = {"ruleConfig": {"recognition": {"releaseGroups": ["Mo Cuishle"]}}}
        for name in [
            "Fakhar.S01E01.1080p.WEB-DL.AAC2.0.H.264-NF.mkv",
            "Fakhar.S01E01.2026.1080p.WEB-DL.AVC.DDP.5.1.Atmos-NF.mkv",
            "Fakhar.S01E01.1080p.WEB-DL.H264-ATVP.mkv",
            "Fakhar.S01E01.1080p.WEB-DL.x264-DSNP.mkv",
            "Fakhar.S01E01.2026.1080p.WEB-DL-DDP5.1-Atmos.mkv",
        ]:
            self.assertEqual(extract_release_group(name, config), "", f"流媒体来源标签不该被当发布组：{name}")
        self.assertEqual(extract_release_group("Some.Show.S01E01.1080p.WEB-DL.H264-NTb.mkv", config), "NTb")
        self.assertEqual(extract_release_group("Show.S01E01.WEB-DL.HiveWeb.mkv", config), "HiveWeb")
        self.assertEqual(extract_release_group("Movie.Name.2026.2160p.WEB-DL-Mo Cuishle.mkv", config), "Mo Cuishle")

    def test_streaming_fastlink_routes_to_public_when_group_is_false_positive(self):
        """Netflix WEB-DL 秒传（文件名 H.264-NF）：识别不到真发布组 → 发布组状态 none → 命中「秒传+无组→公开」规则。"""
        channels = [
            {"id": "private", "title": "私有", "chatId": "-1001", "enabled": True, "isDefault": True, "role": "private"},
            {"id": "public", "title": "公开", "chatId": "-1002", "enabled": True, "role": "public_completed"},
        ]
        routing = {"version": 2, "publicReleaseGroups": [], "fallbackChannelId": "", "rules": [
            {"id": "r1", "name": "秒传", "enabled": True, "when": {"linkType": ["fastlink"], "releaseGroupState": ["stripped", "none"]}, "channelId": "public"},
            {"id": "r2", "name": "默认", "enabled": True, "when": {}, "channelId": "private"},
        ]}
        draft = {
            "share": {"provider": "123fastlink", "cleanUrl": "123FLCPV2$%f#1024#seed.json", "title": "疯狂穷富翁 (2026)"},
            "media": {"mediaType": "movie", "status": "Released", "tmdbId": 1763619},
            "metadata": {"mediaType": "movie", "quality": "1080p", "source": "WEB-DL"},
            "inspection": {"title": "疯狂穷富翁 (2026)", "fileNames": ["Fakhar.2026.1080p.WEB-DL.AAC2.0.H.264-NF.mkv"]},
        }
        facts = extract_routing_facts(draft)
        self.assertEqual(facts["releaseGroupState"], "none", "H.264-NF 不得被误判成发布组")
        channel, decision = decide_submission_channel(channels, routing, draft)
        self.assertEqual(channel["id"], "public")
        self.assertEqual(decision["ruleName"], "秒传")

    def test_share_and_fastlink_use_tmdb_episode_count_for_completed_season(self):
        config = {
            "templates": {"caption": "{resourceBlock}"},
            "channels": [
                {"id": "updating", "title": "公开-更新", "enabled": True, "role": "public_updating"},
                {"id": "completed", "title": "公开-完结", "enabled": True, "role": "public_completed"},
            ],
            "routing": {
                "noReleaseGroupCompletedChannelId": "completed",
                "noReleaseGroupUpdatingChannelId": "updating",
            },
        }
        media = {
            "tmdbId": 312541,
            "mediaType": "tv",
            "title": "大明暗影三百忠魂",
            "year": "2026",
            "status": "Ended",
            "seasons": [{"seasonNumber": 1, "episodeCount": 12}],
            "genres": [],
            "overview": "简介",
            "posterUrl": "https://image.tmdb.org/t/p/w780/p.jpg",
        }
        files = [f"Season 1/Show.S01E{episode:02d}.2160p.WEB-DL.HDR.60FPS.HEVC.AAC.mkv" for episode in range(1, 13)]
        inspection = {"title": "大明暗影三百忠魂 (2026) {tmdb-312541}", "fileNames": files, "size": "51.4 GB", "rawText": "\n".join(files)}

        for provider, clean_url in (
            ("123pan", "https://example.123pan.com/s/share"),
            ("123fastlink", "123fastlink-json://seed/Season.123fastlink.json"),
        ):
            with self.subTest(provider=provider):
                draft = asyncio.run(
                    build_submission_draft(
                        config,
                        {"provider": provider, "cleanUrl": clean_url, "sourceText": inspection["title"]},
                        inspection,
                        provider,
                        media,
                    )
                )
                self.assertEqual(draft["metadata"]["seasonEpisode"], "S01")
                # 频道备注复用臻影备注口径：2160p → 4K、季号 S01、其余技术项一致
                self.assertIn("S01 4K WEB-DL HDR 60FPS HEVC AAC", draft["caption"])
                self.assertNotIn("S01E01-E12", draft["caption"])
                self.assertEqual(draft["routeChannelId"], "completed")

    def test_fastlink_share_media_cache_key_keeps_full_link(self):
        link = "123FLCPV2$%f#1024#Cached.Movie.2026.2160p.WEB-DL-HiveWeb.mkv"
        self.assertEqual(share_media_cache_key(link), link.lower())

    def test_telegram_publish_callback_sends_channel_post_and_deletes_draft(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            store.write_submission_config(
                {
                    "botToken": "telegram-token",
                    "allowedUserIds": [123456],
                    "templates": {"shareName": "123", "caption": "🎬 <b>{title}</b>\n📣 路由：{routeChannel}\n👤 分享：{shareLink}"},
                    "channels": [
                        {"id": "pub", "title": "公开", "chatId": "-1002", "enabled": True, "isDefault": True, "role": "public_completed"}
                    ],
                }
            )
            draft = save_submission_draft(
                store,
                {
                    "id": "draft1",
                    "status": "draft",
                    "ownerChatId": 123456,
                    "ownerUserId": 123456,
                    "sourceMessageId": 10,
                    "previewMessageId": 20,
                    "interactionMessageIds": [30],
                    "share": {"provider": "123pan", "cleanUrl": "https://www.123pan.com/s/abc?pwd=ONWA"},
                    "inspection": {"title": "电影 (2026)", "fileNames": ["Movie.2026.2160p.WEB-DL-HiveWeb.mkv"]},
                    "metadata": {"title": "电影", "year": "2026", "mediaType": "movie", "quality": "2160p", "source": "WEB-DL"},
                    "media": {"title": "电影", "year": "2026", "mediaType": "movie", "tmdbId": 1, "genres": [], "overview": "", "posterUrl": "https://image.example/poster.jpg"},
                    "caption": "预览",
                    "text": "预览",
                },
            )
            self.assertEqual(draft["id"], "draft1")
            calls = []

            async def fake_telegram_post(token, method, payload, timeout=20.0):
                calls.append((method, payload))
                if method in {"sendMessage", "sendPhoto"}:
                    return {"message_id": 99 if payload.get("chat_id") == "-1002" else 51}
                return {}

            # TG 回调已移除：后台草稿页直接调 publish_submission_draft
            with patch("app.submission.telegram_post", side_effect=fake_telegram_post):
                result = asyncio.run(publish_submission_draft(
                    store, "telegram-token", store.read_submission_config(),
                    get_submission_draft(store, "draft1"),
                ))

            self.assertTrue(result["ok"])
            self.assertTrue(any(method == "getChat" and payload["chat_id"] == "-1002" for method, payload in calls))
            sent = [payload for method, payload in calls if method in {"sendMessage", "sendPhoto"} and payload.get("chat_id") == "-1002"]
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["caption"], "")
            edit = next(payload for method, payload in calls if method == "editMessageCaption" and payload["chat_id"] == "-1002")
            self.assertNotIn("路由：", edit["caption"])
            self.assertEqual(edit["reply_markup"]["inline_keyboard"][0][0]["text"], "123网盘")
            self.assertEqual(store.read_value("submission_drafts"), [])

    def test_preview_publish_button_callback_publishes_draft(self):
        """草稿预览上的「发布到频道」按钮：回调后发布到频道并删除草稿。"""
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            store.write_submission_config(
                {
                    "botToken": "telegram-token",
                    "allowedUserIds": [123456],
                    "templates": {"shareName": "123", "caption": "🎬 <b>{title}</b>\n👤 分享：{shareLink}"},
                    "channels": [
                        {"id": "pub", "title": "公开", "chatId": "-1002", "enabled": True, "isDefault": True, "role": "public_completed"}
                    ],
                }
            )
            save_submission_draft(
                store,
                {
                    "id": "draft-btn",
                    "status": "draft",
                    "ownerChatId": 123456,
                    "ownerUserId": 123456,
                    "share": {"provider": "123pan", "cleanUrl": "https://www.123pan.com/s/abc?pwd=ONWA"},
                    "inspection": {"title": "电影 (2026)", "fileNames": ["Movie.2026.2160p.WEB-DL-HiveWeb.mkv"]},
                    "metadata": {"title": "电影", "year": "2026", "mediaType": "movie", "quality": "2160p", "source": "WEB-DL"},
                    "media": {"title": "电影", "year": "2026", "mediaType": "movie", "tmdbId": 1, "genres": [], "overview": ""},
                    "caption": "预览",
                    "text": "预览",
                },
            )
            calls = []

            async def fake_telegram_post(token, method, payload, timeout=20.0):
                calls.append((method, payload))
                if method in {"sendMessage", "sendPhoto"}:
                    return {"message_id": 99 if payload.get("chat_id") == "-1002" else 51}
                return {}

            callback = {
                "id": "cb1",
                "data": "sub:draft-btn:publish",
                "from": {"id": 123456},
                "message": {"message_id": 20, "chat": {"id": 123456, "type": "private"}},
            }
            with patch("app.submission.telegram_post", side_effect=fake_telegram_post):
                result = asyncio.run(handle_submission_callback(
                    store, "telegram-token", store.read_submission_config(), callback
                ))

            self.assertTrue(result["ok"])
            sent = [payload for method, payload in calls if method in {"sendMessage", "sendPhoto"} and payload.get("chat_id") == "-1002"]
            self.assertEqual(len(sent), 1)
            self.assertEqual(store.read_value("submission_drafts"), [])

    def test_photo_caption_edit_failure_deletes_blank_photo_without_text_fallback(self):
        calls = []

        async def fake_telegram_post(token, method, payload, timeout=20.0):
            calls.append((method, payload))
            if method == "sendPhoto":
                return {"message_id": 99}
            if method == "editMessageCaption":
                raise ValueError("caption edit failed")
            return {}

        with patch("app.submission.telegram_post", side_effect=fake_telegram_post), self.assertLogs("app.submission", level="WARNING") as logs:
            with self.assertRaisesRegex(ValueError, "caption edit failed"):
                asyncio.run(
                    send_telegram_rich_message(
                        "telegram-token",
                        "-1002",
                        "<blockquote>4K蓝光原盘REMUX</blockquote>",
                        "https://image.example/poster.jpg",
                        {"inline_keyboard": [[{"text": "123网盘", "url": "https://www.123pan.com/s/abc"}]]},
                    )
                )

        self.assertIn("Telegram caption edit failed; removing blank photo", "\n".join(logs.output))
        self.assertEqual([method for method, _payload in calls], ["sendPhoto", "editMessageCaption", "deleteMessage"])
        self.assertEqual(calls[0][1]["caption"], "")
        self.assertEqual(calls[2][1], {"chat_id": "-1002", "message_id": 99})
        self.assertNotIn("sendMessage", [method for method, _payload in calls])

    def test_telegram_publish_callback_cleanup_survives_expired_callback_answer(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            store.write_submission_config(
                {
                    "botToken": "telegram-token",
                    "allowedUserIds": [123456],
                    "templates": {"shareName": "123", "caption": "🎬 <b>{title}</b>\n👤 分享：{shareLink}"},
                    "channels": [
                        {"id": "pub", "title": "公开", "chatId": "-1002", "enabled": True, "isDefault": True, "role": "public_completed"}
                    ],
                }
            )
            save_submission_draft(
                store,
                {
                    "id": "draft1",
                    "status": "draft",
                    "ownerChatId": 123456,
                    "ownerUserId": 123456,
                    "sourceMessageId": 10,
                    "previewMessageId": 20,
                    "interactionMessageIds": [30],
                    "share": {"provider": "123pan", "cleanUrl": "https://www.123pan.com/s/abc?pwd=ONWA"},
                    "inspection": {"title": "电影 (2026)", "fileNames": ["Movie.2026.2160p.WEB-DL-HiveWeb.mkv"]},
                    "metadata": {"title": "电影", "year": "2026", "mediaType": "movie", "quality": "2160p", "source": "WEB-DL"},
                    "media": {"title": "电影", "year": "2026", "mediaType": "movie", "tmdbId": 1, "genres": [], "overview": ""},
                    "databaseNote": {
                        "noteContent": '<span style="font-weight: bold;">频道富文本备注</span>',
                        "plainText": "频道富文本备注",
                    },
                    "caption": "预览",
                    "text": "预览",
                },
            )
            calls = []

            async def fake_telegram_post(token, method, payload, timeout=20.0):
                calls.append((method, payload))
                if method == "answerCallbackQuery":
                    raise ValueError("query is too old and response timeout expired")
                if method in {"sendMessage", "sendPhoto"}:
                    return {"message_id": 99 if payload.get("chat_id") == "-1002" else 51}
                return {}

            # callback 应答已随 TG 交互移除；answerCallbackQuery 失败不再出现
            with patch("app.submission.telegram_post", side_effect=fake_telegram_post):
                result = asyncio.run(publish_submission_draft(
                    store, "telegram-token", store.read_submission_config(),
                    get_submission_draft(store, "draft1"),
                ))

            self.assertTrue(result["ok"])
            deleted_ids = [payload["message_id"] for method, payload in calls if method == "deleteMessage"]
            self.assertEqual(deleted_ids, [10, 20, 30])
            channel_message = next(payload for method, payload in calls if method == "sendMessage" and payload.get("chat_id") == "-1002")
            self.assertIn("<b>频道富文本备注</b>", channel_message["text"])
            self.assertEqual(store.read_value("submission_drafts"), [])

    def test_telegram_publish_schedules_channel_history_cleanup_after_message_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            store.write_submission_config(
                {
                    "botToken": "telegram-token",
                    "allowedUserIds": [123456],
                    "telegramApi": {"apiId": "100", "apiHash": "hash", "session": "session"},
                    "templates": {"shareName": "123", "caption": "🎬 <b>{title}</b>\n👤 分享：{shareLink}"},
                    "channels": [
                        {"id": "pub", "title": "公开", "chatId": "-1002", "enabled": True, "isDefault": True, "role": "public_completed"}
                    ],
                }
            )
            save_submission_draft(
                store,
                {
                    "id": "draft1",
                    "status": "draft",
                    "ownerChatId": 123456,
                    "ownerUserId": 123456,
                    "sourceMessageId": 10,
                    "previewMessageId": 20,
                    "interactionMessageIds": [30],
                    "share": {"provider": "123pan", "cleanUrl": "https://www.123pan.com/s/abc?pwd=ONWA"},
                    "inspection": {"title": "电影 (2026)", "fileNames": ["Movie.2026.2160p.WEB-DL-HiveWeb.mkv"]},
                    "metadata": {"title": "电影", "year": "2026", "mediaType": "movie", "quality": "2160p", "source": "WEB-DL"},
                    "media": {"title": "电影", "year": "2026", "mediaType": "movie", "tmdbId": 1, "genres": [], "overview": ""},
                    "caption": "预览",
                    "text": "预览",
                },
            )
            events = []

            async def fake_telegram_post(token, method, payload, timeout=20.0):
                if method == "deleteMessage":
                    events.append(("delete", payload["message_id"]))
                if method in {"sendMessage", "sendPhoto"}:
                    return {"message_id": 99 if payload.get("chat_id") == "-1002" else 51}
                return {}

            async def fake_cleanup(config, draft, chat_id, message_id):
                events.append(("history", message_id))
                return ""

            async def run_publish():
                result = await publish_submission_draft(
                    store, "telegram-token", store.read_submission_config(),
                    get_submission_draft(store, "draft1"),
                )
                await asyncio.sleep(0)
                return result

            with patch("app.submission.telegram_post", side_effect=fake_telegram_post), patch("app.submission.cleanup_published_submission_history", side_effect=fake_cleanup):
                result = asyncio.run(run_publish())

            self.assertTrue(result["ok"])
            self.assertEqual(events[:3], [("delete", 10), ("delete", 20), ("delete", 30)])
            self.assertIn(("history", 99), events)

    def test_telegram_publish_channel_old_post_cleanup_toggle(self):
        """频道 cleanupOldPosts 开关：显式 false 时两条旧帖清理路径都不跑；缺省或 true 维持清理（默认开）。"""
        for cleanup_flag, should_cleanup in ((False, False), (None, True), (True, True)):
            with self.subTest(cleanup_flag=cleanup_flag), tempfile.TemporaryDirectory() as directory:
                store = SessionStore(Path(directory))
                channel = {"id": "pub", "title": "公开", "chatId": "-1002", "enabled": True, "isDefault": True, "role": "public_completed"}
                if cleanup_flag is not None:
                    channel["cleanupOldPosts"] = cleanup_flag
                store.write_submission_config(
                    {
                        "botToken": "telegram-token",
                        "allowedUserIds": [123456],
                        "telegramApi": {"apiId": "100", "apiHash": "hash", "session": "session"},
                        "templates": {"shareName": "123", "caption": "🎬 <b>{title}</b>\n👤 分享：{shareLink}"},
                        "channels": [channel],
                    }
                )
                save_submission_draft(
                    store,
                    {
                        "id": "draft1",
                        "status": "draft",
                        "ownerChatId": 123456,
                        "ownerUserId": 123456,
                        "share": {"provider": "123pan", "cleanUrl": "https://www.123pan.com/s/abc?pwd=ONWA"},
                        "inspection": {"title": "电影 (2026)", "fileNames": ["Movie.2026.2160p.WEB-DL-HiveWeb.mkv"]},
                        "metadata": {"title": "电影", "year": "2026", "mediaType": "movie", "quality": "2160p", "source": "WEB-DL"},
                        "media": {"title": "电影", "year": "2026", "mediaType": "movie", "tmdbId": 1, "genres": [], "overview": ""},
                        "caption": "预览",
                        "text": "预览",
                    },
                )
                events = []

                async def fake_telegram_post(token, method, payload, timeout=20.0):
                    if method in {"sendMessage", "sendPhoto"}:
                        return {"message_id": 99}
                    return {}

                async def fake_history(config, draft, chat_id, message_id):
                    events.append(("history", message_id))
                    return ""

                async def run_publish():
                    with patch("app.submission.telegram_post", side_effect=fake_telegram_post), \
                        patch("app.submission.cleanup_published_submission_history", side_effect=fake_history), \
                        patch("app.submission.cleanup_previous_submission_publications", AsyncMock(return_value="")) as local_mock:
                        result = await publish_submission_draft(
                            store, "telegram-token", store.read_submission_config(),
                            get_submission_draft(store, "draft1"),
                        )
                        await asyncio.sleep(0)
                    return result, local_mock

                result, local_mock = asyncio.run(run_publish())
                self.assertTrue(result["ok"])
                self.assertEqual(local_mock.await_count, 1 if should_cleanup else 0, "本地历史清理未按开关执行")
                self.assertEqual(("history", 99) in events, should_cleanup, "TG API 全频道清理未按开关执行")

    def test_telegram_publish_deletes_previous_channel_post_from_database_history_even_when_fastlink_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            config = store.write_submission_config(
                {
                    "botToken": "telegram-token",
                    "allowedUserIds": [123456],
                    "templates": {"shareName": "123", "caption": "🎬 <b>{title}</b>\n{tmdbMarker}\n{resourceBlock}\n👤 分享：{shareLink}"},
                    "channels": [
                        {"id": "pub", "title": "公开", "chatId": "-1002", "enabled": True, "isDefault": True, "role": "public_completed"}
                    ],
                }
            )
            draft = save_submission_draft(
                store,
                {
                    "id": "draft-history",
                    "status": "draft",
                    "ownerChatId": 123456,
                    "ownerUserId": 123456,
                    "share": {"provider": "123fastlink", "cleanUrl": "123fastlink-json://new/Season.123fastlink.json"},
                    "inspection": {"title": "电影 (2026)", "fileNames": ["Movie.2026.2160p.WEB-DL.H265.mkv"]},
                    "metadata": {"title": "电影", "year": "2026", "mediaType": "movie", "quality": "2160p", "source": "WEB-DL", "videoCodec": "H265"},
                    "media": {"title": "电影", "year": "2026", "mediaType": "movie", "tmdbId": 363093, "genres": [], "overview": ""},
                    "caption": "预览",
                    "text": "预览",
                    "documents": [
                        {
                            "type": "fastlink_json",
                            "fileName": "Season.123fastlink.json",
                            "mimeType": "application/json",
                            "content": '{"files":[]}',
                        }
                    ],
                },
            )
            identity = submission_publication_identity(draft, config)
            store.record_submission_publication(
                {
                    **identity,
                    "channelChatId": "-1002",
                    "channelId": "pub",
                    "messageId": 50,
                    "shareUrl": "123FLCPV2$%old#1#Season.123fastlink.json",
                    "seedMessageIds": [51],
                    "fastLink": True,
                    "draftId": "old-draft",
                }
            )
            deleted = []

            async def fake_telegram_post(token, method, payload, timeout=20.0):
                if method == "deleteMessage":
                    deleted.append(payload)
                return {}

            send_document = AsyncMock(return_value={"message_id": 100})
            with patch("app.submission.check_telegram_chat_access", AsyncMock(return_value="")), patch(
                "app.submission.send_telegram_rich_message", AsyncMock(return_value={"message_id": 99})
            ), patch("app.submission.send_telegram_document", send_document), patch("app.submission.telegram_post", side_effect=fake_telegram_post):
                result = asyncio.run(publish_submission_draft(store, "telegram-token", config, draft))

            self.assertTrue(result["ok"])
            # 频道帖不再附带秒传 JSON 文件：fastlink 草稿的 documents 被跳过，
            # 秒传内容由「秒传链接」复制按钮承载；旧帖清理与发布记录照常
            self.assertEqual(result["seedMessageIds"], [])
            send_document.assert_not_called()
            self.assertEqual(deleted, [{"chat_id": "-1002", "message_id": 51}, {"chat_id": "-1002", "message_id": 50}])
            publications = store.find_submission_publications("-1002", identity["identityKey"], 0)
            self.assertEqual([item["messageId"] for item in publications], [99])
            self.assertEqual(publications[0]["seedMessageIds"], [])


class TelethonPublishButtonsTests(unittest.TestCase):
    """长文案频道路由：内联按钮是 bot 专属（用户账号发的消息 Telegram 静默丢按钮），
    带分享按钮的帖子必须走 Bot API，只有无按钮的帖子才用 Client API 合并长文案。"""

    def test_rich_message_long_caption_with_buttons_keeps_bot_api_split(self):
        calls = []

        async def fake_telegram_post(token, method, payload, timeout=20.0):
            calls.append((method, payload))
            if method == "sendPhoto":
                return {"message_id": 11}
            if method == "sendMessage":
                return {"message_id": 12}
            return {}

        long_caption = "🎬 " + "剧情".join(["长"] * 600)
        markup = {"inline_keyboard": [[{"text": "123网盘", "url": "https://www.123pan.com/s/abc?pwd=ONWA"}]]}
        via_client = AsyncMock(return_value=types.SimpleNamespace(id=77))
        with patch("app.submission.send_telegram_photo_via_client", via_client), patch("app.submission.telegram_post", side_effect=fake_telegram_post):
            result = asyncio.run(
                send_telegram_rich_message(
                    "telegram-token", "-1002", long_caption, "https://image.example/poster.jpg", markup, parse_mode="HTML", config={"telegramApi": {"apiId": 1}}
                )
            )

        self.assertEqual(result, {"message_id": 12, "photoMessageId": 11})
        via_client.assert_not_awaited()
        self.assertEqual([method for method, _payload in calls], ["sendPhoto", "sendMessage"])
        self.assertEqual(calls[0][1]["caption"], "")
        self.assertEqual(calls[1][1]["reply_markup"], markup)

    def test_rich_message_long_caption_without_buttons_uses_client_merge(self):
        calls = []

        async def fake_telegram_post(token, method, payload, timeout=20.0):
            calls.append(method)
            return {}

        long_caption = "🎬 " + "剧情".join(["长"] * 600)
        via_client = AsyncMock(return_value=types.SimpleNamespace(id=77))
        with patch("app.submission.send_telegram_photo_via_client", via_client), patch("app.submission.telegram_post", side_effect=fake_telegram_post):
            result = asyncio.run(
                send_telegram_rich_message(
                    "telegram-token", "-1002", long_caption, "https://image.example/poster.jpg", None, parse_mode="HTML", config={"telegramApi": {"apiId": 1}}
                )
            )

        self.assertEqual(result, {"message_id": 77})
        via_client.assert_awaited_once()
        self.assertEqual(calls, [])

    def test_publish_records_split_photo_message_for_later_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            config = {
                "botToken": "telegram-token",
                "allowedUserIds": [123456],
                "templates": {"shareName": "123", "caption": "🎬 <b>{title}</b>\n👤 分享：{shareLink}"},
                "channels": [
                    {"id": "pub", "title": "公开", "chatId": "-1002", "enabled": True, "isDefault": True, "role": "public_completed"}
                ],
            }
            store.write_submission_config(config)
            draft = {
                "id": "draft1",
                "status": "draft",
                "ownerChatId": 123456,
                "ownerUserId": 123456,
                "sourceMessageId": 10,
                "previewMessageId": 20,
                "interactionMessageIds": [],
                "share": {"provider": "123pan", "cleanUrl": "https://www.123pan.com/s/abc?pwd=ONWA"},
                "metadata": {"title": "电影", "year": "2026", "mediaType": "movie", "quality": "2160p", "source": "WEB-DL"},
                "media": {"title": "电影", "year": "2026", "mediaType": "movie", "tmdbId": 1, "genres": [], "overview": ""},
                "caption": "预览",
                "text": "预览",
            }
            save_submission_draft(store, draft)
            rich_message = AsyncMock(return_value={"message_id": 99, "photoMessageId": 98})
            with patch("app.submission.check_telegram_chat_access", AsyncMock(return_value="")), patch(
                "app.submission.send_telegram_rich_message", rich_message
            ), patch("app.submission.telegram_post", AsyncMock(return_value={})):
                result = asyncio.run(publish_submission_draft(store, "telegram-token", config, get_submission_draft(store, "draft1")))

            self.assertTrue(result["ok"])
            publications = store.find_submission_publications("-1002", submission_publication_identity(draft, config)["identityKey"], 0)
            self.assertEqual(len(publications), 1)
            self.assertIn(98, submission_publication_message_ids(publications[0]))


class RecognitionCollisionTests(unittest.TestCase):
    def test_legacy_season_rule_does_not_match_audio_channels(self):
        config = {
            **DEFAULT_SUBMISSION_CONFIG,
            "recognitionRules": [
                {
                    "enabled": True,
                    "pattern": r"(?<seasonEpisode>S\d{1,2}(?:(?:E|EP)\d{1,4})?)",
                    "flags": "i",
                },
                *DEFAULT_SUBMISSION_CONFIG["recognitionRules"],
            ],
        }

        for audio in ("DTS5.1", "DTS7.1"):
            metadata = recognize_submission_metadata(
                audio,
                {"title": audio, "fileNames": [audio], "rawText": ""},
                config,
            )
            self.assertNotIn("seasonEpisode", metadata)
            self.assertEqual(metadata["audioCodec"], audio)

    def test_media_field_collision_matrix(self):
        cases = [
            (
                "Movie.2026.2160p.NF.WEB-DL.HDR.H265.10bit.DTS5.1-HiveWeb.mkv",
                {
                    "quality": "2160p",
                    "source": "WEB-DL",
                    "resourceType": "WEB-DL",
                    "webSource": "NF",
                    "effect": "HDR",
                    "videoCodec": "HEVC",
                    "bitDepth": "10bit",
                    "audioCodec": "DTS5.1",
                    "releaseGroup": "HiveWeb",
                },
            ),
            (
                "Movie.2026.2160p.WEB-DL.H.265.60FPS.DDP5.1.Atmos-HiveWeb.mkv",
                {"videoCodec": "HEVC", "fps": "60FPS", "audioCodec": "DDP5.1 Atmos"},
            ),
            (
                "Movie.2026.2160p.WEB-DL.TrueHD7.1.Atmos-HiveWeb.mkv",
                {"audioCodec": "TrueHD7.1 Atmos"},
            ),
            (
                "Movie.2026.2160p.WEB-DL.AV3A.2.0.H.265-HiveWeb.mkv",
                {"audioCodec": "AV3A2.0"},
            ),
            (
                "Movie.2026.1080p.WEB-DL.Atmos-HiveWeb.mkv",
                {"audioCodec": "Atmos"},
            ),
            (
                "Show.S01-S03.2026.1080p.WEB-DL.AAC-HiveWeb.mkv",
                {"seasonEpisode": "S01-S03", "releaseGroup": "HiveWeb"},
            ),
        ]

        for file_name, expected in cases:
            metadata = recognize_submission_metadata(
                file_name,
                {"title": file_name, "fileNames": [file_name], "size": "12 GB", "rawText": ""},
                DEFAULT_SUBMISSION_CONFIG,
            )
            for field, value in expected.items():
                self.assertEqual(metadata.get(field), value, (file_name, field))
            self.assertEqual(metadata["size"], "12 GB")
            self.assertNotEqual(metadata.get("fps"), "265.60FPS")
            self.assertNotIn(metadata.get("releaseGroup"), {"S01", "S03", "S01-S03"})


class MultiVersionNoteTests(unittest.TestCase):
    """Test _detect_multi_version_note for TV season folders and multi-version movies."""

    def test_single_version_tv_returns_empty(self):
        """Single version TV should return empty (let resource_block handle it)."""
        files = ["Show.S01E01.2160p.WEB-DL.HEVC.AAC-HiveWeb.mkv"]
        self.assertEqual(_detect_multi_version_note(files), "")

    def test_single_version_movie_returns_empty(self):
        """Single movie file should return empty."""
        files = ["Movie.2024.2160p.WEB-DL.HEVC.AAC-HiveWeb.mkv"]
        self.assertEqual(_detect_multi_version_note(files), "")

    def test_empty_file_list_returns_empty(self):
        self.assertEqual(_detect_multi_version_note([]), "")

    def test_multi_version_tv_season_folders(self):
        """Multi-version TV with two in-place season folders (version info in name) should generate two note lines."""
        files = [
            "Season 1 2160p/Show.S01E01.2160p.WEB-DL.DV.HEVC.AAC-HiveWeb.mkv",
            "Season 1 2160p/Show.S01E02.2160p.WEB-DL.DV.HEVC.AAC-HiveWeb.mkv",
            "Season 1 1080p/Show.S01E01.1080p.WEB-DL.HEVC.AAC-PTer.mkv",
            "Season 1 1080p/Show.S01E02.1080p.WEB-DL.HEVC.AAC-PTer.mkv",
        ]
        note = _detect_multi_version_note(files)
        lines = note.split("\n")
        self.assertEqual(len(lines), 2)
        # First line: Season 1 with 2160p HiveWeb
        self.assertIn("S01", lines[0])
        self.assertIn("2160p", lines[0])
        self.assertIn("HiveWeb", lines[0])
        # Second line: Season 1 with 1080p PTer
        self.assertIn("S01", lines[1])
        self.assertIn("1080p", lines[1])
        self.assertIn("PTer", lines[1])

    def test_different_versions_across_seasons_do_not_generate_multi_version_note(self):
        files = [
            "Season 1/Show.S01E01.2160p.WEB-DL.HEVC.AAC-HiveWeb.mkv",
            "Season 2/Show.S02E01.1080p.WEB-DL.HEVC.AAC-PTer.mkv",
        ]

        self.assertEqual(_detect_multi_version_note(files), "")

    def test_multi_version_tv_ignores_completed_folder_text_without_tmdb_counts(self):
        files = [
            "Season 1 完结 2160p/Show.S01E01.2160p.WEB-DL.HEVC.AAC-HiveWeb.mkv",
            "Season 1 完结 2160p/Show.S01E08.2160p.WEB-DL.HEVC.AAC-HiveWeb.mkv",
            "Season 1 完结 1080p/Show.S01E01.1080p.WEB-DL.HEVC.AAC-PTer.mkv",
            "Season 1 完结 1080p/Show.S01E08.1080p.WEB-DL.HEVC.AAC-PTer.mkv",
        ]
        note = _detect_multi_version_note(files)
        self.assertIn("S01", note)
        self.assertIn("含 E01、E08", note)
        self.assertNotIn(" 完结", note)

    def test_multi_version_tv_uses_tmdb_episode_count_for_completed_status(self):
        files = [
            *[f"Season 1 2160p/Show.S01E{episode:02d}.2160p.WEB-DL.HEVC.AAC-HiveWeb.mkv" for episode in range(1, 9)],
            *[f"Season 1 1080p/Show.S01E{episode:02d}.1080p.WEB-DL.HEVC.AAC-PTer.mkv" for episode in range(1, 9)],
        ]
        media = {"mediaType": "tv", "status": "Returning Series", "seasons": [{"seasonNumber": 1, "episodeCount": 8}]}
        note = _detect_multi_version_note(files, media=media)
        self.assertIn("S01", note)
        self.assertIn("完结", note)
        self.assertNotIn("更新至", note)

    def test_multi_version_tv_with_episode_progress(self):
        """Multi-version TV season folders should not call gapped episodes an update."""
        files = [
            "Season 1 2160p/Show.S01E01.2160p.WEB-DL.HEVC.AAC-HiveWeb.mkv",
            "Season 1 2160p/Show.S01E05.2160p.WEB-DL.HEVC.AAC-HiveWeb.mkv",
            "Season 1 1080p/Show.S01E01.1080p.WEB-DL.HEVC.AAC-PTer.mkv",
            "Season 1 1080p/Show.S01E05.1080p.WEB-DL.HEVC.AAC-PTer.mkv",
        ]
        note = _detect_multi_version_note(files)
        self.assertIn("含 E01、E05", note)

    def test_historical_max_and_hmax_folders_merge_into_one_semantic_version(self):
        files = [
            *[f"Season 1 2160p MAX WEB-DL H265 AAC Group/Show.S01E{episode:02d}.mkv" for episode in range(1, 4)],
            "Season 1 4K HMAX WEB DL HEVC AAC Group/Show.S01E04.mkv",
        ]

        self.assertEqual(_detect_multi_version_note(files), "")

    def test_historical_max_and_hmax_episodes_are_merged_before_progress(self):
        files = [
            *[f"Season 1 2160p MAX WEB-DL H265 AAC Group/Show.S01E{episode:02d}.mkv" for episode in range(1, 4)],
            "Season 1 4K HMAX WEB DL HEVC AAC Group/Show.S01E04.mkv",
            "Season 1 1080p NF WEB-DL AVC AAC Other/Show.S01E01.mkv",
        ]

        note = _detect_multi_version_note(files)

        self.assertEqual(len(note.splitlines()), 2)
        self.assertIn("2160p MAX WEB-DL HEVC AAC [Group] 更新至 E04", note)
        self.assertIn("1080p NF WEB-DL AVC AAC [Other] 更新至 E01", note)

    def test_gapped_episode_status_compresses_multiple_ranges(self):
        files = [
            *[
                f"Season 1 2160p MAX WEB-DL HEVC AAC Group/Show.S01E{episode:02d}.mkv"
                for episode in (1, 3, 4, 5)
            ],
            "Season 1 1080p NF WEB-DL AVC AAC Other/Show.S01E01.mkv",
        ]

        note = _detect_multi_version_note(files)

        self.assertIn("含 E01、E03-E05", note)
        self.assertNotIn("更新至 E05", note)

    def test_multi_version_movie_two_versions(self):
        """Two distinct movie versions should generate two note lines."""
        files = [
            "Movie.2024.2160p.WEB-DL.DV.HEVC.Atmos-HiveWeb.mkv",
            "Movie.2024.1080p.BluRay.HEVC.DTS-PTer.mkv",
        ]
        note = _detect_multi_version_note(files)
        lines = note.split("\n")
        self.assertEqual(len(lines), 2)
        # Check both versions are present
        all_text = note
        self.assertIn("2160p", all_text)
        self.assertIn("1080p", all_text)
        self.assertIn("HiveWeb", all_text)
        self.assertIn("PTer", all_text)

    def test_multi_version_movie_keeps_each_file_fields_on_its_own_line(self):
        folder = "消失的人 (2026) {tmdb-1658653}"
        files = [
            folder,
            "Vanishing Point.2026.2160p.WEB-DL.50fps.H265.AAC-HiveWeb.mp4",
            f"{folder}/Vanishing Point.2026.2160p.WEB-DL.50fps.H265.AAC-HiveWeb.mp4",
            f"{folder}/Vanishing Point.2026.2160p.WEB-DL.HDR.60fps.H265.FLAC-HiveWeb.mp4",
            f"{folder}/Vanishing Point.2026.2160p.WEB-DL.HQ.DV.60fps.H265.DTS5.1-HiveWeb.mp4",
            f"{folder}/Vanishing Point.2026.2160p.WEB-DL.HQ.DV.H265.DTS5.1-HiveWeb.mp4",
        ]

        self.assertEqual(
            _detect_multi_version_note(files),
            "\n".join(
                [
                    "2160p WEB-DL 50FPS HEVC AAC [HiveWeb]",
                    "2160p WEB-DL HDR 60FPS HEVC FLAC [HiveWeb]",
                    "2160p WEB-DL HQ DV 60FPS HEVC DTS5.1 [HiveWeb]",
                    "2160p WEB-DL HQ DV HEVC DTS5.1 [HiveWeb]",
                ]
            ),
        )

    def test_multi_version_movie_same_version_returns_empty(self):
        """Multiple files with same version signature should return empty."""
        files = [
            "Movie.2024.2160p.WEB-DL.HEVC.AAC-HiveWeb.mkv",
            "Movie.2024.2160p.WEB-DL.HEVC.AAC-HiveWeb.mkv",
        ]
        self.assertEqual(_detect_multi_version_note(files), "")

    def test_multi_version_tv_with_dv_effect(self):
        """Multi-version TV with DV effect should include it in note."""
        files = [
            "Season 1 2160p DV/Show.S01E01.2160p.WEB-DL.DV.60FPS.HEVC.AAC-HiveWeb.mkv",
            "Season 1 2160p DV/Show.S01E02.2160p.WEB-DL.DV.60FPS.HEVC.AAC-HiveWeb.mkv",
            "Season 1 1080p/Show.S01E01.1080p.WEB-DL.HEVC.AAC-PTer.mkv",
            "Season 1 1080p/Show.S01E02.1080p.WEB-DL.HEVC.AAC-PTer.mkv",
        ]
        note = _detect_multi_version_note(files)
        self.assertIn("DV", note)
        self.assertIn("HiveWeb", note)

    def test_single_version_tv_season_folder_returns_empty(self):
        """Single version TV with season folder should return empty (use resource_block)."""
        files = [
            "Season 1/Show.S01E01.2160p.WEB-DL.DV.60FPS.HEVC.AAC-HiveWeb.mkv",
        ]
        self.assertEqual(_detect_multi_version_note(files), "")

    def test_plain_season_folder_with_multiple_versions_returns_empty(self):
        """Plain 'Season N' folders (no version info) should not trigger multi-version notes."""
        files = [
            "Season 1/Show.S01E01.2160p.WEB-DL.HEVC.AAC-HHWEB.mkv",
            "Season 1/Show.S01E02.2160p.WEB-DL.HEVC.AAC-HHWEB.mkv",
            "Season 1/Show.S01E01.2160p.WEB-DL.HEVC.AAC-ADWeb.mkv",
            "Season 1/Show.S01E02.2160p.WEB-DL.HEVC.AAC-ADWeb.mkv",
        ]
        self.assertEqual(_detect_multi_version_note(files), "")

    def test_inplace_season_folder_with_multiple_versions_generates_note(self):
        """In-place season folders (with version info in name) should trigger multi-version notes."""
        files = [
            "Season 1 2160p WEB-DL HEVC AAC HHWEB/Show.S01E01.2160p.WEB-DL.HEVC.AAC-HHWEB.mkv",
            "Season 1 2160p WEB-DL HEVC AAC HHWEB/Show.S01E02.2160p.WEB-DL.HEVC.AAC-HHWEB.mkv",
            "Season 1 2160p WEB-DL HEVC AAC ADWeb/Show.S01E01.2160p.WEB-DL.HEVC.AAC-ADWeb.mkv",
            "Season 1 2160p WEB-DL HEVC AAC ADWeb/Show.S01E02.2160p.WEB-DL.HEVC.AAC-ADWeb.mkv",
        ]
        note = _detect_multi_version_note(files)
        self.assertNotEqual(note, "")
        lines = note.splitlines()
        self.assertEqual(len(lines), 2)

    def test_multi_version_same_season_flat_files(self):
        """Flat TV files (no season folders) should not generate multi-version notes (in-place only)."""
        files = [
            "Show.S01E01.2160p.WEB-DL.HEVC.AAC-HiveWeb.mkv",
            "Show.S01E02.2160p.WEB-DL.HEVC.AAC-HiveWeb.mkv",
            "Show.S01E01.1080p.BluRay.HEVC.DTS-PTer.mkv",
            "Show.S01E02.1080p.BluRay.HEVC.DTS-PTer.mkv",
        ]
        self.assertEqual(_detect_multi_version_note(files), "")

    def test_cross_season_different_versions_flat_files_returns_empty(self):
        """Cross-season different versions with flat files should return empty."""
        files = [
            "Show.S01E01.2160p.WEB-DL.HEVC.AAC-HiveWeb.mkv",
            "Show.S01E02.2160p.WEB-DL.HEVC.AAC-HiveWeb.mkv",
            "Show.S02E01.1080p.BluRay.HEVC.DTS-PTer.mkv",
            "Show.S02E02.1080p.BluRay.HEVC.DTS-PTer.mkv",
        ]
        self.assertEqual(_detect_multi_version_note(files), "")

    def test_cross_season_7_seasons_different_attributes_returns_empty(self):
        """Cross-season 7 seasons with different attributes should return empty (screenshot scenario)."""
        files = [
            *[f"Show.S0{i}E01.2160p.WEB-DL.HEVC.AAC-StarfallWeb.mkv" for i in range(1, 7)],
            "Show.S07E01.2160p.HDR10.10bit.HEVC.DDP-AiiMUpScale.mkv",
        ]
        self.assertEqual(_detect_multi_version_note(files), "")

    def test_single_version_flat_tv_files_returns_empty(self):
        """Single version TV with flat files should return empty."""
        files = [
            "Show.S01E01.2160p.WEB-DL.HEVC.AAC-HiveWeb.mkv",
            "Show.S01E02.2160p.WEB-DL.HEVC.AAC-HiveWeb.mkv",
        ]
        self.assertEqual(_detect_multi_version_note(files), "")

    def test_same_quality_different_effect_season_folders(self):
        """Same quality/release group but different HDR/DV effect in season folders should be multi-version."""
        files = [
            "Season 3 2160p DV HMAX WEB-DL HDR H265 DDP5.1.Atmos HiveWeb/Show.S03E01.mkv",
            "Season 3 2160p DV HMAX WEB-DL HDR H265 DDP5.1.Atmos HiveWeb/Show.S03E02.mkv",
            "Season 3 2160p DV MAX HMAX WEB-DL H265 DDP5.1.Atmos HiveWeb/Show.S03E01.mkv",
            "Season 3 2160p DV MAX HMAX WEB-DL H265 DDP5.1.Atmos HiveWeb/Show.S03E02.mkv",
        ]
        note = _detect_multi_version_note(files)
        self.assertNotEqual(note, "")
        lines = note.splitlines()
        self.assertEqual(len(lines), 2)
        # One line should have HDR, the other should not
        hdr_lines = [l for l in lines if "HDR" in l]
        no_hdr_lines = [l for l in lines if "HDR" not in l]
        self.assertEqual(len(hdr_lines), 1)
        self.assertEqual(len(no_hdr_lines), 1)

    def test_same_quality_different_effect_flat_files(self):
        """Flat TV files (no season folders) should not generate multi-version notes even with different effects."""
        files = [
            "Show.S01E01.2160p.WEB-DL.DV.HDR.HEVC.AAC-HiveWeb.mkv",
            "Show.S01E02.2160p.WEB-DL.DV.HDR.HEVC.AAC-HiveWeb.mkv",
            "Show.S01E01.2160p.WEB-DL.DV.HEVC.AAC-HiveWeb.mkv",
            "Show.S01E02.2160p.WEB-DL.DV.HEVC.AAC-HiveWeb.mkv",
        ]
        self.assertEqual(_detect_multi_version_note(files), "")

    def test_database_rich_note_is_snapshotted_as_safe_telegram_html(self):
        draft = asyncio.run(
            build_submission_draft(
                {"templates": {"caption": "{title}\n{resourceBlock}"}},
                {
                    "url": "https://www.123pan.com/s/demo",
                    "cleanUrl": "https://www.123pan.com/s/demo",
                    "title": "Demo",
                    "databaseNote": {
                        "noteContent": '<p>第一行 <strong>加粗</strong><img src="x"></p><script>bad()</script>',
                        "plainText": "第一行 加粗 bad()",
                    },
                },
                {"title": "Demo", "fileNames": []},
                "分享",
            )
        )

        self.assertEqual(draft["databaseNote"]["plainText"], "第一行 加粗 bad()")
        self.assertIn("<b>加粗</b>", draft["databaseNote"]["telegramHtml"])
        self.assertNotIn("<img", draft["databaseNote"]["telegramHtml"])
        self.assertNotIn("<script", draft["databaseNote"]["telegramHtml"])
        self.assertIn("📝 数据库备注", draft["caption"])

    def test_harmony_css_note_keeps_rich_text_in_preview_and_channel_caption(self):
        # This is the exact style shape currently persisted by
        # StyledString.toHtml on HarmonyOS. Telegram does not support CSS, so
        # the submission converter must turn it into its HTML entities.
        harmony_note = (
            '<div ><p><span style="font-size: 16.00px;font-style: normal;font-weight: bold;'
            'color: #172033FF;font-family: sans-serif;stroke-width: 0.00px;'
            'stroke-color: #172033FF;font-superscript: normal;line-height: 25.00px;">'
            '粗体备注</span></p><span style="font-style: italic;text-decoration: underline;">'
            '斜体下划线</span><span style="text-decoration: line-through;">删除线</span>'
            '<span style="font-family: monospace;">代码</span></div>'
        )
        config = {"templates": {"caption": "{title}"}}
        draft = asyncio.run(
            build_submission_draft(
                config,
                {
                    "url": "https://www.123pan.com/s/demo",
                    "cleanUrl": "https://www.123pan.com/s/demo",
                    "title": "Demo",
                    "databaseNote": {"noteContent": harmony_note, "plainText": "粗体备注\n斜体下划线删除线代码"},
                },
                {"title": "Demo", "fileNames": []},
                "分享",
                {"title": "Demo", "posterUrl": "https://image.example/poster.jpg"},
            )
        )

        telegram_html = draft["databaseNote"]["telegramHtml"]
        self.assertIn("<b>粗体备注</b>", telegram_html)
        self.assertIn("<i><u>斜体下划线</u></i>", telegram_html)
        self.assertIn("<s>删除线</s>", telegram_html)
        self.assertIn("<code>代码</code>", telegram_html)
        # Preview and publish both start from this same rich caption; only the
        # route line differs for a channel post.
        self.assertIn("<b>粗体备注</b>", draft["caption"])
        self.assertIn("<b>粗体备注</b>", render_submission_caption(draft, config, include_route=False))
        with patch("app.submission.send_telegram_photo_then_edit_caption", AsyncMock(return_value={"message_id": 9})) as send:
            result = asyncio.run(send_submission_preview_result("token", 1, draft, config))
        self.assertEqual(result["sentCount"], 1)
        self.assertIn("<b>粗体备注</b>", send.await_args.args[3])

    def test_macos_note_does_not_render_document_styles_as_database_note_text(self):
        macos_note = """<html>
<head>
<meta http-equiv="Content-Type" content="text/html; charset=utf-8">
<style type="text/css">
p.p1 {margin: 0.0px 0.0px 12.0px 0.0px; font: 16.0px 'PingFang SC'; color: #000000; -webkit-text-stroke: #0f121c}
p.p2 {margin: 0.0px 0.0px 0.0px 0.0px; font: 16.0px 'PingFang SC'; color: #000000; -webkit-text-stroke: #0f121c}
span.s1 {font-kerning: none}
</style>
</head>
<body>
<p class="p1"><span class="s1">国台粤日四语</span></p>
<p class="p1"><span class="s1">内封简繁特效字幕</span></p>
<p class="p2"><span class="s1">新增超分版本</span></p>
</body>
</html>"""
        draft = asyncio.run(
            build_submission_draft(
                {"templates": {"caption": "{title}"}},
                {
                    "url": "https://www.123pan.com/s/demo",
                    "cleanUrl": "https://www.123pan.com/s/demo",
                    "title": "Demo",
                    "databaseNote": {
                        "noteContent": macos_note,
                        "plainText": "国台粤日四语\n内封简繁特效字幕\n新增超分版本",
                    },
                },
                {"title": "Demo", "fileNames": []},
                "分享",
            )
        )

        telegram_html = draft["databaseNote"]["telegramHtml"]
        self.assertEqual(telegram_html, "国台粤日四语\n内封简繁特效字幕\n新增超分版本")
        self.assertNotIn("p.p1", draft["caption"])
        self.assertNotIn("font-kerning", draft["caption"])
        self.assertIn("📝 数据库备注：\n国台粤日四语\n内封简繁特效字幕\n新增超分版本", draft["caption"])

    def test_database_note_survives_draft_storage_for_channel_publish(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            draft = asyncio.run(
                build_submission_draft(
                    {"templates": {"caption": "{title}\n{resourceBlock}"}},
                    {
                        "url": "https://www.123pan.com/s/demo",
                        "cleanUrl": "https://www.123pan.com/s/demo",
                        "title": "Demo",
                        "databaseNote": {"noteContent": "<p><strong>频道备注</strong></p>", "plainText": "频道备注"},
                    },
                    {"title": "Demo", "fileNames": []},
                    "分享",
                )
            )

            restored = append_submission_draft(store, draft)

            self.assertEqual(restored["databaseNote"]["plainText"], "频道备注")
            self.assertIn("<b>频道备注</b>", restored["databaseNote"]["telegramHtml"])
            self.assertEqual(restored["databaseNote"]["mode"], "rich")
            self.assertIn("📝 数据库备注", render_submission_caption(restored, {"templates": {"caption": "{title}"}}, include_route=False))

    def test_rich_note_parse_failure_retries_plaintext_and_remembers_token_capability(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            config = {"templates": {"caption": "{title}\n{resourceBlock}"}}
            draft = asyncio.run(
                build_submission_draft(
                    config,
                    {
                        "url": "https://www.123pan.com/s/demo",
                        "cleanUrl": "https://www.123pan.com/s/demo",
                        "title": "Demo",
                        "databaseNote": {"noteContent": "<b>富文本</b>", "plainText": "富文本"},
                    },
                    {"title": "Demo", "fileNames": []},
                    "分享",
                )
            )
            with patch(
                "app.submission.send_telegram_text",
                AsyncMock(side_effect=[ValueError("Can't parse entities"), ValueError("Can't parse entities"), {"message_id": 9}]),
            ) as send:
                result = asyncio.run(send_submission_preview_result("token-a", 1, draft, config, store=store))

            self.assertEqual(result["sentCount"], 1)
            self.assertEqual(draft["databaseNote"]["mode"], "plain")
            self.assertIn("【数据库的备注信息】", draft["caption"])
            self.assertEqual(database_note_mode(store, "token-a"), "plain")
            self.assertEqual(database_note_mode(store, "token-b"), "rich")
            self.assertEqual(send.await_count, 3)


if __name__ == "__main__":
    unittest.main()
