import asyncio
import unittest

from app.submission import build_submission_draft, build_zy_style_submission_note, recognize_submission_metadata


MEDIA = {
    "tmdbId": 424242,
    "mediaType": "tv",
    "title": "测试剧集",
    "originalTitle": "",
    "aliases": [],
    "year": "2026",
    "status": "Ended",
    "seasons": [{"seasonNumber": 1, "episodeCount": 12}],
    "genres": [],
    "overview": "简介",
    "posterUrl": "https://image.tmdb.org/t/p/w780/p.jpg",
}

CONFIG = {
    "templates": {"caption": "{resourceBlock}"},
    "channels": [
        {"id": "private", "title": "私有", "enabled": True, "isDefault": True, "role": "private"},
    ],
    "routing": {"fallbackChannelId": "private"},
}


class ChannelZyStyleNoteTests(unittest.TestCase):
    def _draft(self, inspection, *, link_extra=None, provider="123pan"):
        link = {
            "provider": provider,
            "cleanUrl": "https://example.123pan.com/s/share",
            "sourceText": inspection.get("title", ""),
        }
        if link_extra:
            link.update(link_extra)
        return asyncio.run(build_submission_draft(CONFIG, link, inspection, provider, dict(MEDIA)))

    def test_channel_note_reuses_zy_note_text(self):
        files = [
            f"Season 1/Show.S01E{episode:02d}.2160p.WEB-DL.HDR.60FPS.HEVC.AAC.mkv"
            for episode in range(1, 13)
        ]
        inspection = {
            "title": "测试剧集 (2026) {tmdb-424242}",
            "fileNames": files,
            "size": "51.4 GB",
            "rawText": "\n".join(files),
        }
        draft = self._draft(inspection)
        self.assertEqual(draft["metadata"]["note"], "S01 4K WEB-DL HDR 60FPS HEVC AAC")
        self.assertIn("<blockquote>S01 4K WEB-DL HDR 60FPS HEVC AAC</blockquote>", draft["caption"])
        self.assertNotIn("S01E01-E12", draft["caption"])

    def test_channel_note_includes_sidecar_subtitles(self):
        files = [
            "Season 1/Show.S01E01.2160p.WEB-DL.HDR.60FPS.HEVC.AAC.mkv",
            "Season 1/Show.S01E01.chs.srt",
            "Season 1/Show.S01E01.eng.ass",
        ]
        inspection = {
            "title": "测试剧集 (2026) {tmdb-424242}",
            "fileNames": files,
            "rawText": "\n".join(files),
        }
        note = build_zy_style_submission_note(recognize_submission_metadata(inspection["title"], inspection, {}), inspection)
        self.assertTrue(note.startswith("S01 4K WEB-DL HDR 60FPS HEVC AAC"))
        self.assertIn("外挂", note)
        self.assertIn("字幕", note)

    def test_explicit_link_note_wins_over_zy_note(self):
        files = ["Movie.2024.1080p.BluRay.x264.AAC.mkv"]
        inspection = {"title": "电影 (2024) {tmdb-424242}", "fileNames": files, "rawText": "\n".join(files)}
        draft = self._draft(inspection, link_extra={"note": "手动备注"})
        self.assertEqual(draft["metadata"]["note"], "手动备注")
        self.assertIn("<blockquote>手动备注</blockquote>", draft["caption"])

    def test_multi_version_note_wins_over_zy_note(self):
        files = [
            "Season 1 2160p/Show.S01E01.mkv",
            "Season 1 1080p/Show.S01E01.mkv",
        ]
        inspection = {"title": "测试剧集 (2026) {tmdb-424242}", "fileNames": files, "rawText": "\n".join(files)}
        draft = self._draft(inspection)
        note = draft["metadata"].get("note") or ""
        self.assertIn("2160p", note)
        self.assertIn("1080p", note)
        self.assertIn("更新至 E01", note)
        self.assertNotIn("4K", note)

    def test_no_video_files_leaves_note_empty(self):
        files = ["Season 1/Show.S01E01.chs.srt"]
        inspection = {"title": "测试剧集 (2026) {tmdb-424242}", "fileNames": files, "rawText": "\n".join(files)}
        metadata = recognize_submission_metadata(inspection["title"], inspection, {})
        self.assertEqual(build_zy_style_submission_note(metadata, inspection), "")


if __name__ == "__main__":
    unittest.main()