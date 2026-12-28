import asyncio
import unittest
from unittest.mock import patch

from app import recognition_core as rc
from app.submission import find_submission_media, recognize_submission_metadata
from app.tmdb import (
    tmdb_choose_marked_candidate,
    tmdb_has_exact_title,
    tmdb_pick_recognized_candidate,
    tmdb_recognition_score,
)


def sequence_names(title, count, separator="", padded=True, start=1):
    names = []
    for episode in range(start, start + count):
        number = str(episode).zfill(2) if padded else str(episode)
        names.append(f"{title}{separator}{number}.mp4")
    return names


def candidate(tmdb_id, title, year, media_type, *, seasons=None, popularity=0):
    return {
        "tmdbId": tmdb_id,
        "title": title,
        "originalTitle": title,
        "aliases": [],
        "chineseTitles": [title],
        "englishTitles": [],
        "year": year,
        "mediaType": media_type,
        "popularity": popularity,
        "voteAverage": 0,
        "genres": [],
        "overview": "",
        "posterUrl": "",
        "backdropUrl": "",
        "status": "",
        "seasons": seasons or [],
    }


class EpisodeParseTests(unittest.TestCase):
    def test_cjk_tight_episode_forms(self):
        for file_name, expected in [
            ("向风而行EP01.mp4", 1),
            ("向风而行E01.mp4", 1),
            ("向风而行EP12.1080p.mkv", 12),
            ("向风而行ep03.mkv", 3),
        ]:
            parsed = rc.parse_episode(file_name, 0)
            self.assertEqual(parsed["episode"], expected, file_name)
            self.assertEqual(parsed["text"], f"S01E{expected:02d}", file_name)
            self.assertEqual(rc.infer_title(file_name), "向风而行", file_name)
        # 英文单词内部的 EP 不误伤
        self.assertNotEqual(rc.parse_episode("STEP01.mkv", 0)["episode"], 1)

    def test_episode_ranges_and_spec_tail(self):
        self.assertEqual(rc.parse_episode("向风而行EP01-02.mp4", 0)["text"], "S01E01-E02")
        self.assertEqual(rc.parse_episode("向风而行EP01-EP02.mp4", 0)["text"], "S01E01-E02")
        spec_tail = rc.parse_episode("向风而行EP01-720.mp4", 0)
        self.assertEqual(spec_tail["episode"], 1)
        self.assertEqual(spec_tail["endEpisode"], 0)
        single = rc.parse_episode("向风而行EP05.mp4", 0)
        self.assertEqual((single["episode"], single["endEpisode"]), (5, 0))

    def test_resolution_and_year_not_episode(self):
        year = rc.find_year("Movie.720x576.2001.mkv")
        self.assertIsNotNone(year)
        self.assertEqual(year[0], "2001")
        self.assertIsNone(rc.find_year("Movie.1920x1080.mkv"))
        self.assertFalse(rc.looks_like_tv("Movie.2020.TV.Cut.1080p.BluRay.mkv"))
        self.assertFalse(rc.looks_like_tv("Movie.2020.TV-1080p.mkv"))
        self.assertFalse(rc.looks_like_tv("Movie S02 2024"))
        self.assertTrue(rc.looks_like_tv("剧名.S02E05.1080p.mkv"))


class BareSequenceTests(unittest.TestCase):
    def test_39_episode_bare_sequence_grouped(self):
        names = sequence_names("向风而行", 39)
        mapping = rc.bare_sequence_map(names)
        self.assertEqual(len(mapping), 39)
        for position, file_name in enumerate(names):
            hit = mapping[file_name]
            self.assertEqual(hit["title"], "向风而行")
            self.assertEqual(hit["episode"], position + 1)
        group = rc.analyze_group(names, "向风而行")
        self.assertEqual(group["groupTitle"], "向风而行")
        self.assertTrue(group["groupTv"])
        self.assertEqual(group["seasonEpisode"], "S01E01-E39")

    def test_separator_variants(self):
        for separator in [" ", ".", "-", "_"]:
            names = sequence_names("向风而行", 5, separator)
            mapping = rc.bare_sequence_map(names)
            self.assertEqual(len(mapping), 5, separator)
            self.assertEqual(mapping[names[0]]["title"], "向风而行")
            self.assertEqual(mapping[names[4]]["episode"], 5)

    def test_movies_short_unpadded_gaps_and_high_start_not_inferred(self):
        cases = [
            ["唐人街探案1.mp4", "唐人街探案2.mp4", "唐人街探案3.mp4"],
            ["叶问1.mp4", "叶问2.mp4", "叶问3.mp4", "叶问4.mp4"],
            sequence_names("向风而行", 5, "", padded=False),
            ["向风而行01.mp4", "向风而行02.mp4", "向风而行04.mp4", "向风而行05.mp4", "向风而行06.mp4"],
            ["向风而行05.mp4", "向风而行06.mp4", "向风而行07.mp4", "向风而行08.mp4", "向风而行09.mp4"],
        ]
        for names in cases:
            self.assertEqual(len(rc.bare_sequence_map(names)), 0, names)
        mixed = sequence_names("向风而行", 5) + ["同目录电影.2024.mp4"]
        mapping = rc.bare_sequence_map(mixed)
        self.assertEqual(len(mapping), 5)
        self.assertNotIn("同目录电影.2024.mp4", mapping)

    def test_long_unpadded_sequence_inferred(self):
        names = sequence_names("长剧", 12, "", padded=False)
        mapping = rc.bare_sequence_map(names)
        self.assertEqual(len(mapping), 12)
        self.assertEqual(mapping["长剧12.mp4"]["episode"], 12)

    def test_year_difference_subtitle_difference_and_year_numbers_rejected(self):
        cases = [
            ["系列01.2020.mp4", "系列02.2021.mp4", "系列03.2022.mp4", "系列04.2023.mp4", "系列05.2024.mp4"],
            ["向风而行01.mp4", "向风而行02.mp4", "向风而行番外03.mp4", "向风而行04.mp4", "向风而行05.mp4", "向风而行06.mp4"],
            ["年份电影2019.mp4", "年份电影2020.mp4", "分辨率样片.720x576.mp4", "分辨率样片.1280x720.mp4", "分辨率样片.1920x1080.mp4"],
        ]
        for names in cases:
            self.assertEqual(len(rc.bare_sequence_map(names)), 0, names)

    def test_shared_year_backfilled(self):
        names = ["向风而行01.mp4", "向风而行02.mp4", "向风而行03.mp4", "向风而行04.mp4", "向风而行05.2022.mp4"]
        mapping = rc.bare_sequence_map(names)
        self.assertEqual(len(mapping), 5)
        self.assertEqual({hit["year"] for hit in mapping.values()}, {"2022"})

    def test_explicit_episodes_witness_but_are_not_rewritten(self):
        names = ["向风而行S01E01.mkv", "向风而行02.mp4", "向风而行第03集.mp4", "向风而行04.mp4", "向风而行05.mp4"]
        mapping = rc.bare_sequence_map(names)
        self.assertEqual(set(mapping.keys()), {"向风而行02.mp4", "向风而行04.mp4", "向风而行05.mp4"})
        self.assertEqual(mapping["向风而行02.mp4"]["episode"], 2)
        explicit_only = ["向风而行第01集.mp4", "向风而行第02集.mp4", "向风而行S01E03.mkv", "向风而行S01E04.mkv"]
        self.assertEqual(len(rc.bare_sequence_map(explicit_only)), 0)
        unpadded_mix = ["向风而行1.mp4", "向风而行S01E02.mkv", "向风而行3.mp4", "向风而行4.mp4", "向风而行5.mp4"]
        self.assertEqual(len(rc.bare_sequence_map(unpadded_mix)), 0)

    def test_range_file_counts_as_sequence_evidence(self):
        names = ["向风而行01-02.mp4"] + sequence_names("向风而行", 37, "", True, 3)
        mapping = rc.bare_sequence_map(names)
        self.assertEqual(len(mapping), 38)
        self.assertEqual(mapping["向风而行01-02.mp4"]["episode"], 1)
        self.assertEqual(mapping["向风而行01-02.mp4"]["endEpisode"], 2)
        self.assertEqual(mapping["向风而行39.mp4"]["episode"], 39)
        # 纯电影合集包不能靠连号范围凑成剧集
        self.assertEqual(len(rc.bare_sequence_map(["电影合集1-2.mkv", "电影合集3-4.mkv", "电影合集5-6.mkv"])), 0)
        self.assertEqual(len(rc.bare_sequence_map(["叶问1-4.mp4"])), 0)

    def test_title_ending_with_digit_still_inferred(self):
        names = sequence_names("爱情公寓5", 5, " ")
        mapping = rc.bare_sequence_map(names)
        self.assertEqual(len(mapping), 5)
        self.assertEqual(mapping[names[0]]["title"], "爱情公寓5")


class EpisodeFormTests(unittest.TestCase):
    def test_episode_form_under_named_season_folder(self):
        files = ["01 郭女侠怒砸同福店.mkv", "02 佟掌柜秒点迷路人.mkv", "03 受委屈腐竹跑断腿.mkv"]
        mapping = rc.episode_form_group_map(files, "武林外传 第1季/Season 1")
        self.assertEqual(len(mapping), 3)
        self.assertEqual(mapping[files[0]]["title"], "武林外传")
        self.assertEqual(mapping[files[0]]["season"], 1)
        self.assertEqual(mapping[files[2]]["episode"], 3)
        group = rc.analyze_group(files, "武林外传 第1季")
        self.assertEqual(group["groupTitle"], "武林外传")
        self.assertTrue(group["groupTv"])
        self.assertEqual(group["seasonEpisode"], "S01E01-E03")

    def test_folder_context_variants(self):
        season2 = rc.episode_form_folder_context(["Season 2", "武林外传", "剧库"])
        self.assertEqual(season2["title"], "武林外传")
        self.assertEqual(season2["season"], 2)
        self.assertIsNone(rc.episode_form_folder_context(["第2季", "下载"]))
        self.assertIsNone(rc.episode_form_folder_context(["Season 1", "电影库"]))
        self.assertIsNone(rc.episode_form_folder_context(["Season 1", "国剧"]))
        # 深度之外才出现的剧名目录不硬凑
        self.assertIsNone(rc.episode_form_folder_context(["Season 1", "1080p", "2024", "向风而行"]))
        near = rc.episode_form_folder_context(["Season 1", "武林外传", "下载"])
        self.assertEqual(near["title"], "武林外传")

    def test_no_season_folder_requires_three_distinct_episodes(self):
        self.assertEqual(len(rc.episode_form_group_map(["01 甲集.mkv", "02 乙集.mkv"], "武林外传")), 0)
        mapping = rc.episode_form_group_map(["01 甲集.mkv", "02 乙集.mkv", "03 丙集.mkv"], "武林外传")
        self.assertEqual(len(mapping), 3)
        self.assertEqual(mapping["01 甲集.mkv"]["season"], 1)

    def test_numeric_titles_excluded_from_episode_form(self):
        for file_name in ["101忠狗.mkv", "12.猴子.1995.mkv", "2001 太空漫游.mkv", "21 Jump Street.mkv"]:
            mapping = rc.episode_form_group_map([file_name, "02 乙集.mkv"], "武林外传/Season 1")
            self.assertNotIn(file_name, mapping)

    def test_explicit_season_kept_including_special_season_zero(self):
        files = ["S00E01 特别篇集名.mkv", "S00E02 另一特典.mkv", "S00E03 第三特典.mkv"]
        mapping = rc.episode_form_group_map(files, "武林外传 第1季/Season 1")
        self.assertEqual(len(mapping), 3)
        self.assertEqual(mapping[files[0]]["season"], 0)
        group = rc.analyze_group(files, "武林外传 第1季")
        self.assertEqual(group["files"][files[0]]["season"], 0)
        self.assertEqual(group["files"][files[0]]["episode"], 1)
        self.assertEqual(group["files"][files[0]]["text"], "S00E01")

    def test_tech_mode_value(self):
        self.assertEqual(rc.tech_mode_value(["2160p", "2160p", "1080p", "", ""], ""), "2160p")
        self.assertEqual(rc.tech_mode_value(["", ""], "1080p"), "1080p")
        self.assertEqual(rc.tech_mode_value([], "1080p"), "1080p")


class RecognitionIntegrationTests(unittest.TestCase):
    def test_recognize_metadata_bare_sequence_title_and_group_tech(self):
        names = sequence_names("向风而行", 12)
        names[0] = "向风而行01.2160p.WEB-DL.H265.AAC.mkv"
        inspection = {"title": "向风而行", "fileNames": names, "rawText": "向风而行"}
        metadata = recognize_submission_metadata("向风而行", inspection, {})
        self.assertEqual(metadata["title"], "向风而行")
        self.assertEqual(metadata["mediaType"], "tv")
        self.assertEqual(metadata["seasonEpisode"], "S01E01-E12")
        self.assertEqual(metadata["quality"], "2160p")
        self.assertEqual(metadata["source"], "WEB-DL")
        self.assertEqual(metadata["videoCodec"], "HEVC")
        self.assertEqual(metadata["audioCodec"], "AAC")

    def test_tmdb_recognition_scoring_matches_app_formula(self):
        title, year, season = "某剧集", "2022", 0
        tv_exact = candidate(101, "某剧集", "2022", "tv")
        movie_other = candidate(102, "别的电影", "2022", "movie")
        self.assertTrue(tmdb_has_exact_title(tv_exact, title))
        self.assertFalse(tmdb_has_exact_title(movie_other, title))
        self.assertEqual(tmdb_recognition_score(tv_exact, title, year, season, "movie"), 200)
        self.assertEqual(tmdb_recognition_score(movie_other, title, year, season, "movie"), 160)
        self.assertEqual(tmdb_recognition_score(tv_exact, title, year, season, "tv"), 440)
        neutral = tmdb_recognition_score(tv_exact, title, year, season, "movie", True)
        penalized = tmdb_recognition_score(tv_exact, title, year, season, "movie", False)
        self.assertEqual(neutral - penalized, 160)
        chosen = tmdb_pick_recognized_candidate([movie_other, tv_exact], title, year, season, "movie")
        self.assertEqual(chosen["tmdbId"], 101)
        # 同分平局保守留给主类型（排在前面的）
        primary_tie = candidate(104, "某剧集", "2022", "movie")
        self.assertEqual(tmdb_pick_recognized_candidate([primary_tie, tv_exact], title, year, season, "movie")["tmdbId"], 104)
        # 跨类型弱匹配不硬塞
        weak_cross = candidate(103, "某剧集纪录片番外长标题", "1999", "tv")
        self.assertIsNone(tmdb_pick_recognized_candidate([weak_cross], title, year, 0, "movie"))

    def test_tmdb_marked_id_choose_without_threshold(self):
        title, year, season = "某剧集", "2022", 0
        movie = candidate(777, "完全不相干的电影名", "1980", "movie")
        tv = candidate(777, "某剧集", "2022", "tv")
        picked = tmdb_choose_marked_candidate([movie, tv], title, year, season, "movie")
        self.assertEqual(picked["tmdbId"], 777)
        self.assertEqual(picked["mediaType"], "tv")

    def test_find_media_tv_second_season_search_without_year(self):
        calls = []

        async def fake_search(token, language, query, year="", media_type=None, limit=12, force_refresh=False):
            calls.append((query, year, media_type))
            return [candidate(501, "某剧", "2020", "tv", seasons=[{"seasonNumber": 2, "episodeCount": 8}])]

        metadata = {"mediaType": "tv", "title": "某剧", "year": "2024", "seasonEpisode": "S02E01"}
        inspection = {"title": "某剧", "fileNames": ["某剧.S02E01.1080p.mkv"]}
        with patch("app.tmdb.tmdb_search_candidates", side_effect=fake_search):
            media = asyncio.run(find_submission_media({"tmdbToken": "token"}, metadata, inspection))
        self.assertEqual(calls[0], ("某剧", "", "tv"))
        self.assertEqual(media["tmdbId"], 501)
        self.assertEqual(media["mediaType"], "tv")

    def test_find_media_marked_id_with_tv_evidence_fetches_primary_then_fallback(self):
        find_calls = []

        async def fake_find(token, language, tmdb_id, media_type=None, force_refresh=False):
            find_calls.append(media_type)
            if media_type == "tv":
                return []
            return [candidate(900, "某剧", "2022", "movie")]

        metadata = {"tmdbId": 900, "mediaType": "tv", "title": "某剧", "year": "2022", "seasonEpisode": "S01E01"}
        inspection = {"title": "某剧", "fileNames": ["某剧.S01E01.1080p.mkv"]}
        with patch("app.tmdb.tmdb_find_by_id", side_effect=fake_find), \
                patch("app.tmdb.tmdb_search_candidates", return_value=[]):
            media = asyncio.run(find_submission_media({"tmdbToken": "token"}, metadata, inspection))
        self.assertEqual(find_calls[:2], ["tv", "movie"])
        self.assertEqual(media["tmdbId"], 900)
        self.assertEqual(media["mediaType"], "movie")

    def test_find_media_marked_id_without_evidence_compares_both_types(self):
        async def fake_find(token, language, tmdb_id, media_type=None, force_refresh=False):
            if media_type == "movie":
                return [candidate(777, "完全不相干的电影名", "1980", "movie")]
            return [candidate(777, "某剧集", "2022", "tv")]

        metadata = {"tmdbId": 777, "mediaType": "movie", "title": "某剧集", "year": "2022"}
        inspection = {"title": "某剧集 (2022) {tmdb-777}", "fileNames": ["某剧集.2022.1080p.mkv"]}
        with patch("app.tmdb.tmdb_find_by_id", side_effect=fake_find):
            media = asyncio.run(find_submission_media({"tmdbToken": "token"}, metadata, inspection))
        self.assertEqual(media["mediaType"], "tv")
        self.assertEqual(media["tmdbId"], 777)

    def test_find_media_cross_type_multi_fallback_when_primary_type_misses(self):
        calls = []

        async def fake_search(token, language, query, year="", media_type=None, limit=12, force_refresh=False):
            calls.append((year, media_type))
            if media_type == "movie":
                return [candidate(801, "毫不相干", "1990", "movie")]
            if media_type is None:
                return [candidate(802, "某剧集", "2022", "tv")]
            return []

        metadata = {"mediaType": "movie", "title": "某剧集", "year": "2022"}
        inspection = {"title": "某剧集 (2022)", "fileNames": ["某剧集.2022.1080p.mkv"]}
        with patch("app.tmdb.tmdb_search_candidates", side_effect=fake_search):
            media = asyncio.run(find_submission_media({"tmdbToken": "token"}, metadata, inspection))
        self.assertEqual(calls[0], ("2022", "movie"))
        self.assertIn(("", None), calls)
        self.assertEqual(media["tmdbId"], 802)
        self.assertEqual(media["mediaType"], "tv")


if __name__ == "__main__":
    unittest.main()