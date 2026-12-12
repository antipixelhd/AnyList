"""Focused checks for fast IMDb mapping lanes, Wikidata index lookup, and local mirror matching."""
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.game_imdb_enrichment import GameIMDbEnrichment
from core.game_imdb_local_mirror import LocalIGDBMirror, LocalReferenceIndex, _evaluate_game, _evaluate_imdb_title
from core.game_mapping_import import wiki_record
from core.game_title_match import spelling, valid_binding_evidence
from test_game_credit_sources import claim, item, snak


def _make_mirror(games: list[dict]) -> tuple[tempfile.TemporaryDirectory, LocalIGDBMirror]:
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "capture.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE games (id INTEGER PRIMARY KEY, revision INTEGER NOT NULL, digest TEXT NOT NULL, facts TEXT NOT NULL)")
    for g in games:
        conn.execute("INSERT INTO games VALUES (?, 1, 'd', ?)", (g["id"], json.dumps(g)))
    conn.commit()
    conn.close()
    mirror = LocalIGDBMirror(db_path)
    mirror.load()
    return tmp, mirror


def _make_refs(imdb_rows: list[dict], wiki_rows: list[dict] = ()) -> LocalReferenceIndex:
    refs = LocalReferenceIndex()
    refs.imdb_generation = "imdb-gen-1"
    refs.imdb_observed_at = "2026-12-12T00:00:00"
    for row in imdb_rows:
        refs.imdb_by_id[row["id"]] = row
        for label in [row["title"], *row.get("aliases", [])]:
            sp = spelling(label)
            if sp:
                refs.imdb_by_spelling.setdefault(sp, []).append(row["id"])
    refs.wiki_generation = "wiki-gen-1"
    refs.wiki_observed_at = "2026-12-12T00:00:00"
    refs.wiki_is_complete = True
    for rec in wiki_rows:
        for gid in rec.get("igdb_ids", []):
            refs.wiki_by_igdb_id.setdefault(gid, []).append(rec["data"])
        for slug in rec.get("igdb_slugs", []):
            refs.wiki_by_slug.setdefault(slug, []).append(rec["data"])
    return refs


class FastLaneUnitTests(unittest.TestCase):
    def test_wiki_record_extracts_numeric_ids_and_slugs(self):
        raw = item(
            "Q42",
            "Sample Game",
            {
                "P345": [claim("tt1234567")],
                "P5794": [claim("sample-game", qualifiers={"P9043": [snak("999")]})],
            },
        )
        rec = wiki_record(raw)
        self.assertIsNotNone(rec)
        self.assertEqual(rec["igdb_ids"], [999])
        self.assertEqual(rec["igdb_slugs"], ["sample-game"])
        self.assertEqual(rec["imdb_ids"], ["tt1234567"])

        slug_only = item(
            "Q43",
            "Slug Only Game",
            {
                "P345": [claim("tt7654321")],
                "P5794": [claim("slug-only-game")],
            },
        )
        rec2 = wiki_record(slug_only)
        self.assertIsNotNone(rec2)
        self.assertEqual(rec2["igdb_ids"], [])
        self.assertEqual(rec2["igdb_slugs"], ["slug-only-game"])

    def test_enrichment_lane_flags_respect_explicit_overrides(self):
        dummy_wiki = SimpleNamespace(sources=SimpleNamespace(cache=None))
        dummy_bindings = SimpleNamespace(source=SimpleNamespace(), wiki=dummy_wiki)
        with patch.dict(os.environ, {"GAME_IMDB_MAPPING_ONLY": "1", "GAME_IMDB_DETAIL_ONLY": "0"}):
            mapper = GameIMDbEnrichment(None, bindings=dummy_bindings)
            self.assertTrue(mapper.mapping_only)
            self.assertFalse(mapper.detail_only)
            detail = GameIMDbEnrichment(None, bindings=dummy_bindings, mapping_only=False, detail_only=True)
            self.assertFalse(detail.mapping_only)
            self.assertTrue(detail.detail_only)

    def test_local_mirror_evaluates_wikidata_matched_unmapped_and_ambiguous(self):
        games = [
            {"id": 100, "name": "Elden Ring", "slug": "elden-ring", "first_release_date": 1645747200, "game_type": {"id": 0, "type": "Main Game"}, "platforms": [{"id": 6, "name": "PC"}]},
            {"id": 200, "name": "Hollow Knight", "slug": "hollow-knight", "first_release_date": 1487894400, "game_type": {"id": 0, "type": "Main Game"}, "platforms": [{"id": 6, "name": "PC"}]},
            {"id": 300, "name": "No Match Indie", "slug": "no-match-indie", "first_release_date": 1609459200, "game_type": {"id": 0, "type": "Main Game"}, "platforms": [{"id": 6, "name": "PC"}]},
            {"id": 400, "name": "Duplicate Title", "slug": "dup-1", "first_release_date": 1609459200, "game_type": {"id": 0, "type": "Main Game"}, "platforms": [{"id": 6, "name": "PC"}]},
            {"id": 401, "name": "Duplicate Title", "slug": "dup-2", "first_release_date": 1609459200, "game_type": {"id": 0, "type": "Main Game"}, "platforms": [{"id": 6, "name": "PC"}]},
        ]
        wiki_raw = item("Q900", "Elden Ring", {"P345": [claim("tt10562854")], "P5794": [claim("elden-ring", qualifiers={"P9043": [snak("100")]})]})
        imdb_rows = [
            {"id": "tt10562854", "title": "Elden Ring", "year": 2022, "aliases": []},
            {"id": "tt6505000", "title": "Hollow Knight", "year": 2017, "aliases": []},
            {"id": "tt9999999", "title": "Duplicate Title", "year": 2021, "aliases": []},
        ]
        tmp, mirror = _make_mirror(games)
        try:
            refs = _make_refs(imdb_rows, [wiki_record(wiki_raw)])
            ts = datetime(2026, 12, 12, 0, 0, 0)

            # 1. Explicit Wikidata binding
            act, info = _evaluate_game(1, "100", "elden-ring", {"game_class": "game"}, ts, ts, False, mirror, refs)
            self.assertEqual(act, "bind")
            self.assertEqual(info["source"], "wikidata")
            self.assertEqual(info["title_id"], "tt10562854")

            # 2. Unique local IGDBxIMDb verified title match
            act, info = _evaluate_game(2, "200", "hollow-knight", {"game_class": "game"}, ts, ts, False, mirror, refs)
            self.assertEqual(act, "bind")
            self.assertEqual(info["source"], "matched")
            self.assertEqual(info["title_id"], "tt6505000")
            self.assertTrue(valid_binding_evidence(info["evidence"], "tt6505000"))

            # 3. Provably unmapped (zero hits)
            act, info = _evaluate_game(3, "300", "no-match-indie", {"game_class": "game"}, ts, ts, False, mirror, refs)
            self.assertEqual(act, "unmapped")
            self.assertTrue(info["checked_no_connection"])
            self.assertEqual(info["local_miss"]["dataset_generation"], "imdb-gen-1")

            # 4. Ambiguous exact tie stays unresolved (never title-only forced!)
            act, info = _evaluate_game(4, "400", "dup-1", {"game_class": "game"}, ts, ts, False, mirror, refs)
            self.assertEqual(act, "unresolved")
        finally:
            tmp.cleanup()

    def test_imdb_first_recovers_multi_igdb_wikidata_and_parent_proposals_and_excludes_ports(self):
        games = [
            # Classic game with a port on the same Wikidata item (like Tomb Raider 1996)
            {"id": 912, "name": "Tomb Raider", "slug": "tomb-raider", "first_release_date": 846201600, "game_type": {"id": 0, "type": "Main Game"}, "platforms": [{"id": 7, "name": "PS1"}]},
            {"id": 2537, "name": "Tomb Raider", "slug": "tomb-raider-port", "first_release_date": 1068854400, "game_type": {"id": 11, "type": "Port"}, "parent_game": {"id": 912, "name": "Tomb Raider", "game_type": {"id": 0, "type": "Main Game"}}, "platforms": [{"id": 42, "name": "N-Gage"}]},
            # Standalone port should NOT bind as primary work
            {"id": 48219, "name": "Puss 'n Boots: Pero's Great Adventure", "slug": "puss-n-boots", "first_release_date": 657417600, "game_type": {"id": 11, "type": "Port"}, "platforms": [{"id": 18, "name": "NES"}]},
            # Edition with version_parent should emit a parent_proposal participation link
            {"id": 11581, "name": "Zoo Tycoon 2", "slug": "zoo-tycoon-2", "first_release_date": 1099958400, "game_type": {"id": 0, "type": "Main Game"}, "platforms": [{"id": 6, "name": "PC"}]},
            {"id": 23011, "name": "Zoo Tycoon 2: Zookeeper Collection", "slug": "zt2-collection", "first_release_date": 1161043200, "game_type": {"id": 3, "type": "Bundle"}, "version_parent": 11581, "platforms": [{"id": 6, "name": "PC"}]},
        ]
        wiki_multi = item(
            "Q317620",
            "Tomb Raider",
            {
                "P345": [claim("tt0190838")],
                "P9043": [claim("912"), claim("2537")],
            },
        )
        imdb_rows = [
            {"id": "tt0190838", "title": "Tomb Raider", "year": 1996, "aliases": []},
            {"id": "tt0156854", "title": "Puss N Boots: Pero's Great Adventure", "year": 1990, "aliases": []},
            {"id": "tt0992939", "title": "Zoo Tycoon 2: Zookeeper Collection", "year": 2006, "aliases": []},
        ]
        tmp, mirror = _make_mirror(games)
        try:
            rec = wiki_record(wiki_multi)
            refs = _make_refs(imdb_rows, [rec])
            for tid in rec["imdb_ids"]:
                refs.wiki_by_imdb_id.setdefault(tid, []).append(rec["data"])
            igdb_by_slug = {g["slug"]: g["id"] for g in games}

            # 1. Multi-IGDB Wikidata item falls through cleanly to decide() and binds main game 912
            act, info = _evaluate_imdb_title("tt0190838", imdb_rows[0], mirror, refs, igdb_by_slug)
            self.assertEqual(act, "bind")
            self.assertEqual(info["source"], "matched")
            self.assertEqual(info["igdb_id"], 912)
            self.assertTrue(valid_binding_evidence(info["evidence"], "tt0190838"))

            # 2. Port is NOT bound as primary work
            act, info = _evaluate_imdb_title("tt0156854", imdb_rows[1], mirror, refs, igdb_by_slug)
            self.assertEqual(act, "projected_unresolved")

            # 3. Edition emits automatic parent participation for base game 11581
            act, info = _evaluate_imdb_title("tt0992939", imdb_rows[2], mirror, refs, igdb_by_slug)
            self.assertEqual(act, "parent")
            self.assertEqual(info["parent_igdb_id"], 11581)
            self.assertEqual(info["kind"], "edition")
        finally:
            tmp.cleanup()


class PrincipalBatchLookupTests(unittest.TestCase):
    def test_fetch_principal_references_chunks_below_lookup_cap_for_all_batch_sizes(self):
        import asyncio
        import importlib.util
        from unittest.mock import patch

        script_path = Path(__file__).resolve().parents[2] / "scripts" / "run_game_imdb_detail_worker.py"
        spec = importlib.util.spec_from_file_location("run_game_imdb_detail_worker", script_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        generation = "gen-active"

        for batch_size in (100, 101, 102, 200, 500):
            all_ids = [f"tt{i:07d}" for i in range(1, batch_size + 1)]
            # Keep every 17th ID genuinely absent and one ID on a stale generation
            missing_ids = {tid for idx, tid in enumerate(all_ids, 1) if idx % 17 == 0}
            stale_id = all_ids[0]
            store = {}
            for tid in all_ids:
                if tid in missing_ids:
                    continue
                store[tid] = {
                    "native": tid,
                    "generation": "gen-old" if tid == stale_id else generation,
                    "value": {"id": tid, "principals": [{"name": {"id": "nm1"}}]},
                    "coverage": {"principal_credits": True},
                }

            chunk_sizes_seen = []

            async def fake_lookup(sessions, source, *, natives=None, include_principals=False):
                self.assertEqual(source, "imdb")
                self.assertTrue(include_principals)
                chunk_sizes_seen.append(len(natives))
                # Mirror game_mapping_index.lookup's hard limit(101) cap
                matched = [store[tid] for tid in sorted(natives) if tid in store]
                return matched[:101]

            async def run_case():
                with patch("core.game_mapping_index.lookup", side_effect=fake_lookup):
                    return await mod.fetch_principal_references(None, all_ids, generation=generation)

            result = asyncio.run(run_case())
            expected_ids = {tid for tid in all_ids if tid not in missing_ids and tid != stale_id}
            self.assertEqual(set(result.keys()), expected_ids, f"mismatch for batch_size={batch_size}")
            self.assertTrue(all(size <= 100 for size in chunk_sizes_seen))
            self.assertEqual(len(chunk_sizes_seen), (batch_size + 99) // 100)


if __name__ == "__main__":
    unittest.main()
