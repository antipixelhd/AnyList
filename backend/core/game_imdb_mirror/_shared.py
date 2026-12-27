# ruff: noqa: F401,F403,F405,F722,F811
"""Fast evidence-backed IGDB-to-IMDb mapping against a complete local IGDB mirror."""
import asyncio
import json
import logging
import re
import sqlite3
import uuid
from collections import Counter
from datetime import timedelta, timezone
from pathlib import Path

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert

from core import catalogue
from core.config import settings
from core.enrichment_retry import content_recheck, requested_coverage
from core.game_content import erotic_game
from core.game_credit_parents import (
    KIND as PARENT_KIND,
    VERSION as PARENT_VERSION,
    automatic_parent_valid,
    parent_proposal,
    variant_parent,
)
from core.game_imdb_bindings import BINDING_REVISION, context, validate_support, verified_bindings, shared_editions
from core.game_imdb_discovery_source import game_reference, project_game
from core.game_imdb_enrichment import CREDIT_OBSERVATION, JOB, now
from core.game_imdb_mapping import game_mapping
from core.game_imdb_snapshot import title_header
from core.game_mapping_policy import corroboration_useful
from core.game_title_candidates import IDENTITY_FIELDS, candidate_scope
from core.game_source_cache import GameSourceCache
from core.game_title_match import (
    VERSION as MATCHER_VERSION,
    decide,
    spelling,
    title_formats,
    valid_binding_evidence,
    years,
)
from core.game_types import CREDIT_CHILDREN, capabilities, igdb_game_class, mobile_only
from core.game_version_scope import VERSION as SCOPE_VERSION, predates_version
from core.game_work import Priority, job_key
from core.wikidata_claims import best_claims, qualified, snak_value
from models.catalogue import CatalogueEntity, CatalogueIdentity, MetadataSnapshot
from models.game_mapping import GameMappingGeneration, GameMappingReference
from models.game_runner import GameWorkDemand

log = logging.getLogger(__name__)

COMPACT_FIELDS = (
    'id', 'name', 'slug', 'alternative_names', 'first_release_date', 'release_dates',
    'game_type', 'version_parent', 'parent_game', 'websites', 'external_games',
    'involved_companies', 'platforms', 'ports', 'genres', 'cover', 'remakes', 'remasters', 'expanded_games', 'themes',
)
ANNUAL_RE = re.compile(r'(.+?)\s+(?:\(([0-9]{4})\)|([0-9]{4}))\Z')
EPISODE_RE = re.compile(r'^(.*?)(?::\s*|\s+[-–—]\s+)(episode\s+(?:[0-9]+|[a-z]+))\s*\Z', re.IGNORECASE)

__all__ = [name for name in globals() if name not in {"__builtins__", "__all__"}]
