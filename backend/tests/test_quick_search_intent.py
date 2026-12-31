"""Evaluation & regression suite for local cross-category Quick Search intent scoring and acronyms."""
from datetime import date
import os
from pathlib import Path
import sys
import unittest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.quick_search_intent import (
    acronym_index_query_key,
    acronym_query_key,
    score_contributor_item,
    score_game_item,
    score_screen_item,
    title_acronyms,
)

TODAY = date(2026, 12, 27)


def _best_category(query: str, candidates: dict[str, dict]) -> tuple[str, dict[str, float]]:
    scores: dict[str, float] = {}
    for cat, item in candidates.items():
        if cat in ("movie", "series"):
            scores[cat] = score_screen_item(query, item, today=TODAY)
        elif cat == "game":
            scores[cat] = score_game_item(query, item, today=TODAY)
        elif cat in ("people", "studio"):
            scores[cat] = score_contributor_item(query, item, kind=cat)
    winner = max(scores, key=lambda k: scores[k])
    return winner, scores


class TestAcronymGeneration(unittest.TestCase):
    def test_generates_expected_franchise_acronyms(self):
        self.assertIn("gta6", title_acronyms("Grand Theft Auto VI"))
        self.assertIn("gta5", title_acronyms("Grand Theft Auto V"))
        self.assertIn("rdr2", title_acronyms("Red Dead Redemption 2"))
        self.assertIn("bg3", title_acronyms("Baldur's Gate 3"))
        self.assertIn("tlou", title_acronyms("The Last of Us"))
        self.assertIn("lotr", title_acronyms("The Lord of the Rings: The Fellowship of the Ring"))
        self.assertIn("got", title_acronyms("Game of Thrones"))
        self.assertIn("ff7", title_acronyms("Final Fantasy VII"))
        self.assertIn("ff7", title_acronyms("Final Fantasy VII Remake"))
        self.assertIn("ff7r", title_acronyms("Final Fantasy VII Remake"))
        self.assertIn("re4", title_acronyms("Resident Evil 4"))
        self.assertIn("ds3", title_acronyms("Dark Souls III"))
        self.assertIn("gow", title_acronyms("God of War"))
        self.assertIn("himym", title_acronyms("How I Met Your Mother"))
        self.assertIn("atla", title_acronyms("Avatar: The Last Airbender"))
        self.assertIn("botw", title_acronyms("The Legend of Zelda: Breath of the Wild"))
        self.assertIn("cod", title_acronyms("Call of Duty: Modern Warfare"))
        self.assertIn("itsv", title_acronyms("Spider-Man: Into the Spider-Verse"))

    def test_rejects_unsafe_two_letter_and_junk_acronyms(self):
        self.assertEqual(title_acronyms("Dark"), ())
        self.assertEqual(title_acronyms("Red Dead"), ())  # 2 letters without digit
        self.assertEqual(title_acronyms("A B C"), ())  # mostly 1-char tokens
        self.assertIsNone(acronym_query_key("it"))
        self.assertIsNone(acronym_query_key("dc"))
        self.assertIsNone(acronym_query_key("re"))
        self.assertIsNone(acronym_query_key("elden ring"))
        self.assertIsNone(acronym_index_query_key("tenet"))
        self.assertEqual(acronym_query_key("himym"), "himym")
        self.assertIsNone(acronym_index_query_key("himym"))

    def test_query_normalization_maps_roman_and_spaced_numerals(self):
        self.assertEqual(acronym_query_key("gta 6"), "gta6")
        self.assertEqual(acronym_query_key("GTA VI"), "gta6")
        self.assertEqual(acronym_query_key("gta6"), "gta6")
        self.assertEqual(acronym_query_key("RDR 2"), "rdr2")
        self.assertEqual(acronym_query_key("rdr2"), "rdr2")
        self.assertEqual(acronym_query_key("BG 3"), "bg3")
        self.assertEqual(acronym_query_key("ff vii"), "ff7")
        self.assertEqual(acronym_query_key("TLOU"), "tlou")
        self.assertEqual(acronym_query_key("LOTR"), "lotr")
        self.assertEqual(acronym_query_key("got"), "got")


class TestCrossCategoryIntentScoring(unittest.TestCase):
    """Verify 30+ realistic cross-domain quick-search clashes."""

    def test_elden_ring_full_prefix_and_typo_pick_game_over_announced_movie(self):
        candidates = {
            "movie": {
                "title": "Elden Ring",
                "popularity": 28.0,
                "vote_count": 0,
                "vote_average": 0.0,
                "release_date": "2028-06-01",
            },
            "game": {
                "title": "Elden Ring",
                "rating_count": 2600,
                "hypes": 450,
                "total_rating": 95.0,
                "release_date": "2022-02-25",
                "game_class": "game",
            },
        }
        for q in ("elden ring", "elden ri", "elden rign"):
            winner, scores = _best_category(q, candidates)
            self.assertEqual(winner, "game", f"{q}: {scores}")
            self.assertGreaterEqual(scores["game"] - scores["movie"], 12.0, f"{q}: {scores}")

    def test_elden_ri_beats_obscure_exact_movie_named_elden_ri(self):
        winner, scores = _best_category(
            "elden ri",
            {
                "movie": {"title": "Elden Ri", "popularity": 1.2, "vote_count": 3, "release_date": "2019-01-01"},
                "game": {"title": "Elden Ring", "rating_count": 2600, "hypes": 450, "total_rating": 95.0, "release_date": "2022-02-25", "game_class": "game"},
            },
        )
        self.assertEqual(winner, "game", scores)
        self.assertGreaterEqual(scores["game"] - scores["movie"], 6.0, scores)

    def test_hyped_unreleased_games_beat_weak_movies_without_beating_proven_blockbusters(self):
        # GTA VI (unreleased, huge hype) vs weak movie
        winner, scores = _best_category(
            "gta 6",
            {
                "game": {"title": "Grand Theft Auto VI", "rating_count": 0, "hypes": 1400, "release_date": "2027-05-26", "game_class": "game"},
                "movie": {"title": "GTA: The Documentary", "popularity": 4.0, "vote_count": 15, "release_date": "2015-01-01"},
            },
        )
        self.assertEqual(winner, "game", scores)
        self.assertGreaterEqual(scores["game"] - scores["movie"], 15.0, scores)

        # Hollow Knight: Silksong partial query
        winner, scores = _best_category(
            "hollow knight silk",
            {
                "game": {"title": "Hollow Knight: Silksong", "rating_count": 0, "hypes": 600, "release_date": "2027-02-01", "game_class": "game"},
                "movie": {"title": "Hollow Man", "popularity": 22.0, "vote_count": 2400, "release_date": "2000-08-04"},
            },
        )
        self.assertEqual(winner, "game", scores)

        # Obscure 2-hype indie game must NOT beat a proven blockbuster movie with same exact title
        winner, scores = _best_category(
            "inception",
            {
                "movie": {"title": "Inception", "popularity": 95.0, "vote_count": 36000, "vote_average": 8.4, "release_date": "2010-07-16"},
                "game": {"title": "Inception", "rating_count": 0, "hypes": 2, "release_date": "2027-01-01", "game_class": "game"},
            },
        )
        self.assertEqual(winner, "movie", scores)
        self.assertGreaterEqual(scores["movie"] - scores["game"], 18.0, scores)

    def test_acronyms_route_to_iconic_work_and_respect_literal_hits(self):
        cases = [
            (
                "rdr2",
                {
                    "game": {"title": "Red Dead Redemption 2", "rating_count": 3200, "hypes": 300, "total_rating": 96.0, "release_date": "2018-10-26", "game_class": "game"},
                    "movie": {"title": "RDR", "popularity": 1.0, "vote_count": 5, "release_date": "2010-01-01"},
                },
                "game",
            ),
            (
                "bg3",
                {
                    "game": {"title": "Baldur's Gate 3", "rating_count": 2100, "hypes": 400, "total_rating": 96.0, "release_date": "2023-08-03", "game_class": "game"},
                    "movie": {"title": "BG", "popularity": 1.0, "vote_count": 2, "release_date": "2014-01-01"},
                },
                "game",
            ),
            (
                "got",
                {
                    "series": {"title": "Game of Thrones", "popularity": 220.0, "vote_count": 23000, "vote_average": 8.4, "release_date": "2011-04-17"},
                    "movie": {"title": "Got", "popularity": 1.5, "vote_count": 4, "release_date": "2012-01-01"},
                },
                "series",
            ),
            (
                "lotr",
                {
                    "movie": {"title": "The Lord of the Rings: The Fellowship of the Ring", "popularity": 140.0, "vote_count": 24000, "vote_average": 8.4, "release_date": "2001-12-19"},
                    "game": {"title": "The Lord of the Rings: Gollum", "rating_count": 90, "hypes": 50, "total_rating": 38.0, "release_date": "2023-05-25", "game_class": "game"},
                },
                "movie",
            ),
            (
                "himym",
                {
                    "series": {"title": "How I Met Your Mother", "popularity": 110.0, "vote_count": 4800, "vote_average": 8.2, "release_date": "2005-09-19"},
                    "movie": {"title": "Him", "popularity": 12.0, "vote_count": 80, "release_date": "2025-09-19"},
                },
                "series",
            ),
            (
                "ff7",
                {
                    "game": {"title": "Final Fantasy VII", "rating_count": 1900, "total_rating": 91.0, "release_date": "1997-01-31", "game_class": "game"},
                    "movie": {"title": "Final Fantasy VII: Advent Children", "popularity": 28.0, "vote_count": 1100, "vote_average": 7.1, "release_date": "2005-09-14"},
                },
                "game",
            ),
            # Literal hit "Her" must still beat any acronym match
            (
                "her",
                {
                    "movie": {"title": "Her", "popularity": 55.0, "vote_count": 14000, "vote_average": 7.9, "release_date": "2013-12-18"},
                    "game": {"title": "High Energy Racing", "rating_count": 25, "total_rating": 72.0, "release_date": "2020-01-01", "game_class": "game"},
                },
                "movie",
            ),
        ]
        for q, cands, expected in cases:
            winner, scores = _best_category(q, cands)
            self.assertEqual(winner, expected, f"{q}: {scores}")

    def test_people_and_studios_beat_documentaries_and_prefix_clashes(self):
        cases = [
            (
                "tom cruise",
                {
                    "people": {"name": "Tom Cruise", "_works": 55, "_reach": 120.0, "_votes": 18000, "_popularity": 75.0},
                    "movie": {"title": "Tom Cruise: The Last Movie Star", "popularity": 6.0, "vote_count": 30, "release_date": "2022-01-01"},
                },
                "people",
            ),
            (
                "tom cru",
                {
                    "people": {"name": "Tom Cruise", "_works": 55, "_reach": 120.0, "_votes": 18000, "_popularity": 75.0},
                    "movie": {"title": "Tom Cruise: An Unauthorized Biography", "popularity": 3.0, "vote_count": 12, "release_date": "2014-01-01"},
                },
                "people",
            ),
            (
                "robert patterson",
                {
                    "people": {"name": "Robert Pattinson", "_works": 42, "_reach": 110.0, "_votes": 16000, "_popularity": 52.0},
                    "movie": {"title": "Patterson", "popularity": 2.0, "vote_count": 5, "release_date": "2011-01-01"},
                },
                "people",
            ),
            (
                "hideo kojima",
                {
                    "people": {"name": "Hideo Kojima", "_works": 2, "_game_works": 22, "_reach": 25.0, "_votes": 400, "_popularity": 12.0},
                    "movie": {"title": "Hideo Kojima: Connecting Worlds", "popularity": 10.0, "vote_count": 45, "release_date": "2023-06-17"},
                },
                "people",
            ),
            (
                "fromsoft",
                {
                    "studio": {"name": "FromSoftware", "_works": 0, "_game_works": 45, "_search_aliases": ["FromSoft"]},
                    "game": {"title": "FromSoft Collection", "rating_count": 1, "release_date": "2020-01-01", "game_class": "bundle"},
                },
                "studio",
            ),
            (
                "studio ghibli",
                {
                    "studio": {"name": "Studio Ghibli", "_works": 48, "_reach": 110.0, "_votes": 16000},
                    "movie": {"title": "The Kingdom of Dreams and Madness", "popularity": 12.0, "vote_count": 280, "release_date": "2013-11-16"},
                },
                "studio",
            ),
            (
                "pixar",
                {
                    "studio": {"name": "Pixar", "_works": 65, "_reach": 150.0, "_votes": 22000},
                    "movie": {"title": "The Pixar Story", "popularity": 14.0, "vote_count": 420, "release_date": "2007-08-28"},
                },
                "studio",
            ),
            (
                "a24",
                {
                    "studio": {"name": "A24", "_works": 140, "_reach": 130.0, "_votes": 12000},
                    "movie": {"title": "A24 Documentary", "popularity": 2.0, "vote_count": 5, "release_date": "2022-01-01"},
                },
                "studio",
            ),
            (
                "nintendo",
                {
                    "studio": {"name": "Nintendo", "_works": 12, "_game_works": 300, "_reach": 80.0, "_votes": 8000},
                    "game": {"title": "Nintendo Switch Sports", "rating_count": 140, "total_rating": 71.0, "release_date": "2022-04-29", "game_class": "game"},
                },
                "studio",
            ),
        ]
        for q, cands, expected in cases:
            winner, scores = _best_category(q, cands)
            self.assertEqual(winner, expected, f"{q}: {scores}")

    def test_classic_movies_series_and_games_with_leading_articles_and_numerals(self):
        cases = [
            (
                "matrix",
                {
                    "movie": {"title": "The Matrix", "popularity": 85.0, "vote_count": 25000, "vote_average": 8.2, "release_date": "1999-03-31"},
                    "studio": {"name": "Matrix Pictures", "_works": 4, "_reach": 10.0, "_votes": 80},
                },
                "movie",
            ),
            (
                "primer",
                {
                    "movie": {"title": "Primer", "popularity": 18.0, "vote_count": 2100, "vote_average": 6.8, "release_date": "2004-10-08"},
                    "game": {"title": "Space Primer Ultra", "rating_count": 500, "total_rating": 80.0, "release_date": "2021-01-01", "game_class": "game"},
                },
                "movie",
            ),
            (
                "witcher 3",
                {
                    "game": {"title": "The Witcher 3: Wild Hunt", "rating_count": 3800, "total_rating": 94.0, "release_date": "2015-05-19", "game_class": "game"},
                    "series": {"title": "The Witcher", "popularity": 120.0, "vote_count": 5800, "vote_average": 8.1, "release_date": "2019-12-20"},
                },
                "game",
            ),
            (
                "cyberpunk",
                {
                    "game": {"title": "Cyberpunk 2077", "rating_count": 2400, "total_rating": 86.0, "release_date": "2020-12-10", "game_class": "game"},
                    "series": {"title": "Cyberpunk: Edgerunners", "popularity": 65.0, "vote_count": 1400, "vote_average": 8.6, "release_date": "2022-09-13"},
                },
                "game",
            ),
            (
                "breaking bad",
                {
                    "series": {"title": "Breaking Bad", "popularity": 320.0, "vote_count": 14500, "vote_average": 8.9, "release_date": "2008-01-20"},
                    "game": {"title": "Breaking Bad: Criminal Elements", "rating_count": 12, "total_rating": 52.0, "release_date": "2019-06-06", "game_class": "game"},
                },
                "series",
            ),
            (
                "the bear",
                {
                    "series": {"title": "The Bear", "popularity": 135.0, "vote_count": 1400, "vote_average": 8.3, "release_date": "2022-06-23"},
                    "movie": {"title": "The Bear", "popularity": 14.0, "vote_count": 480, "vote_average": 7.4, "release_date": "1988-10-19"},
                },
                "series",
            ),
        ]
        for q, cands, expected in cases:
            winner, scores = _best_category(q, cands)
            self.assertEqual(winner, expected, f"{q}: {scores}")

    def test_true_multi_domain_ties_stay_within_hysteresis_band(self):
        # The Last of Us is a mega-hit in both Series and Game; scores should be close (< 6pt diff).
        _, scores = _best_category(
            "the last of us",
            {
                "series": {"title": "The Last of Us", "popularity": 210.0, "vote_count": 5600, "vote_average": 8.6, "release_date": "2023-01-15"},
                "game": {"title": "The Last of Us", "rating_count": 2900, "total_rating": 93.0, "release_date": "2013-06-14", "game_class": "game"},
            },
        )
        self.assertLess(abs(scores["series"] - scores["game"]), 6.0, scores)


if __name__ == "__main__":
    unittest.main()
