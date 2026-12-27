"""Unified local cross-category intent scoring and safe title acronym generation.

Used by Quick Search endpoints (titles, games, people, studios) to attach a
calibrated ``intent_score`` (0..100) so mobile Quick Search can automatically
pick the most relevant category tab completely locally without extra round-trips
or external APIs.
"""
from __future__ import annotations

from datetime import date
from difflib import SequenceMatcher
from functools import lru_cache
import math
import re
import unicodedata
from typing import Iterable

from core.catalog_search import (
    _LEADING_ARTICLES,
    _ROMAN_NUMERALS,
    fuzzy_name_match,
    search_normalize,
    search_token_similarity,
)
from core.discovery_policy import numeric

_ARABIC_TO_ROMAN = {str(num): roman for roman, num in _ROMAN_NUMERALS.items()}
_TITLE_SPLIT_RE = re.compile(r"\s*:\s*|\s+[-–—]\s+")
_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)
_ACRONYM_QUERY_RE = re.compile(r"^[a-z]{2,8}(?:\s*(?:[0-9]{1,2}|[ivx]{1,4}))?$", re.IGNORECASE)
_STOPWORDS = frozenset({"the", "a", "an", "of", "and", "in", "on", "to", "for", "at", "by"})


def _fold_words(value: str) -> list[str]:
    if not value:
        return []
    folded = unicodedata.normalize("NFKD", str(value).casefold())
    folded = "".join(ch for ch in folded if not unicodedata.combining(ch))
    # Strip apostrophes inside words so "Baldur's Gate 3" -> ["baldurs", "gate", "3"]
    # rather than ["baldur", "s", "gate", "3"] (which would produce "bsg3" instead of "bg3").
    cleaned = folded.replace("'", "").replace("\u2019", "")
    return _WORD_RE.findall(cleaned)


def _norm_numeral_token(token: str, *, allow_single_i: bool = True) -> str:
    if token.isdecimal():
        return str(int(token))
    if token == "i" and not allow_single_i:
        return token
    if token in _ROMAN_NUMERALS:
        return str(_ROMAN_NUMERALS[token])
    return token


def _emit_acronym_forms(tokens: list[str], out: set[str]) -> None:
    """Emit safe canonical acronym forms (always Arabic numerals, compact) for one token sequence."""
    if not 2 <= len(tokens) <= 8:
        return
    # Reject titles made mostly of 1-character tokens (e.g. "A B C"), ignoring pronoun "i".
    non_numeric = [t for t in tokens if not t.isdecimal() and (t == "i" or t not in _ROMAN_NUMERALS)]
    if not non_numeric or sum(len(t) == 1 and t != "i" for t in non_numeric) > len(non_numeric) // 2:
        return

    parts: list[str] = []
    letter_count = 0
    has_digit = False
    last_idx = len(tokens) - 1
    for idx, tok in enumerate(tokens):
        # Treat standalone "i" as the letter "i" unless it is a trailing sequel numeral.
        norm_num = _norm_numeral_token(tok, allow_single_i=(idx == last_idx and len(tokens) >= 3))
        if norm_num.isdecimal():
            parts.append(norm_num)
            has_digit = True
        else:
            parts.append(tok[0])
            letter_count += 1

    compact = "".join(parts)
    # Require >= 3 letters, OR >= 2 letters plus a number (e.g. "bg3", "ff7", "re4", "ds3").
    # Never emit bare 2-letter acronyms ("it", "re", "dc") to avoid prefix/word collisions.
    if letter_count >= 3 or (letter_count >= 2 and has_digit):
        if len(compact) <= 10:
            out.add(compact)


@lru_cache(maxsize=16384)
def title_acronyms(name: str, aliases: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Generate safe canonical initialisms for a title and its optional aliases.

    Examples:
        "Grand Theft Auto VI" -> ("gta6",)
        "Red Dead Redemption 2" -> ("rdr2",)
        "Baldur's Gate 3" -> ("bg3",)
        "The Last of Us" -> ("tlou", "lou")
        "The Lord of the Rings: The Fellowship of the Ring" -> ("lotr", "tlotr", ...)
        "Game of Thrones" -> ("got",)
        "Final Fantasy VII Remake" -> ("ff7", "ff7r")
        "How I Met Your Mother" -> ("himym",)
        "The Legend of Zelda: Breath of the Wild" -> ("botw", "loz", "tloz", ...)
    """
    out: set[str] = set()
    sources = [name, *aliases]
    for raw in sources:
        if not isinstance(raw, str) or not raw.strip():
            continue
        segments = [raw]
        split_parts = _TITLE_SPLIT_RE.split(raw, maxsplit=1)
        if len(split_parts) == 2:
            head, tail = split_parts[0].strip(), split_parts[1].strip()
            if head and head != raw:
                segments.append(head)
            # Include multi-word subtitles ("Breath of the Wild" -> "botw",
            # "Tears of the Kingdom" -> "totk", "Knights of the Old Republic" -> "kotor").
            if tail and 3 <= len(_fold_words(tail)) <= 6:
                segments.append(tail)
        for seg in segments:
            words = _fold_words(seg)
            if len(words) < 2:
                continue
            # Full phrase initials (keeps "the" for TLOU, ATLA, TLOTR).
            _emit_acronym_forms(words, out)
            # Leading-article stripped initials ("The Lord of the Rings" -> "lotr", "The Last of Us" -> "lou").
            if words[0] in _LEADING_ARTICLES and len(words) >= 3:
                _emit_acronym_forms(words[1:], out)
            # Trailing suffix stripped when a single word follows a numeral
            # ("Final Fantasy VII Remake" -> "ff7" as well as "ff7r").
            if len(words) >= 4 and _norm_numeral_token(words[-2], allow_single_i=False).isdecimal() and not _norm_numeral_token(words[-1], allow_single_i=False).isdecimal():
                _emit_acronym_forms(words[:-1], out)
                if words[0] in _LEADING_ARTICLES and len(words[:-1]) >= 3:
                    _emit_acronym_forms(words[1:-1], out)
            # Significant-words-only initials only when >=3 significant words remain.
            sig = [w for w in words if w not in _STOPWORDS]
            if 3 <= len(sig) < len(words):
                _emit_acronym_forms(sig, out)
    return tuple(sorted(out))


@lru_cache(maxsize=4096)
def acronym_query_key(term: str) -> str | None:
    """Return a canonical compact acronym key if ``term`` looks like an acronym query.

    Examples:
        "gta 6" / "GTA VI" / "gta6" -> "gta6"
        "rdr 2" / "RDR2" -> "rdr2"
        "tlou" -> "tlou"
        "bg3" / "bg 3" -> "bg3"
        "dc" / "it" / "elden ring" -> None
    """
    raw = (term or "").strip()
    if not raw or len(raw) > 16:
        return None
    if not _ACRONYM_QUERY_RE.fullmatch(raw):
        return None
    # Split alpha/digit boundary so "rdr2" -> ["rdr", "2"], "gta vi" -> ["gta", "vi"].
    folded = unicodedata.normalize("NFKD", raw.casefold())
    folded = "".join(ch for ch in folded if not unicodedata.combining(ch))
    spaced = re.sub(r"(?<=[a-z])(?=[0-9])|(?<=[0-9])(?=[a-z])", " ", folded)
    tokens = _WORD_RE.findall(spaced)
    if not tokens or len(tokens) > 2:
        return None
    if len(tokens) == 1:
        tok = tokens[0]
        # Bare 2-letter tokens are never acronym queries ("it", "dc", "re").
        if len(tok) < 3 or tok.isdecimal():
            return None
        # Handle glued Roman numeral suffix on common 3+2 forms? No—keep exact token
        # unless space-separated (e.g. "gta vi" -> len==2) so normal words like "matrix"
        # aren't mangled. ("gtavi" still matches if stored, or exact token "tlou", "lotr", "got".)
        return tok
    letters, suffix = tokens[0], tokens[1]
    if not letters.isalpha() or len(letters) < 2:
        return None
    norm_suffix = _norm_numeral_token(suffix)
    if not norm_suffix.isdecimal():
        return None
    return f"{letters}{norm_suffix}"


def acronym_index_query_key(term: str) -> str | None:
    """Return only compact keys worth sending to the acronym SQL index.

    Intent scoring still recognizes longer initialisms such as HIMYM. The
    indexed SQL branch is reserved for short forms and numeric sequel forms so
    ordinary words such as Tenet do not pay for or enter that branch.
    """
    key = acronym_query_key(term)
    if key is None or (not any(ch.isdigit() for ch in key) and len(key) > 4):
        return None
    return key


def _clamp(value: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if value < lo else hi if value > hi else value


def _is_future_date(release_date: str | None, *, today: date | None = None) -> bool:
    if not release_date or not isinstance(release_date, str):
        return False
    try:
        parsed = date.fromisoformat(release_date[:10])
    except ValueError:
        return False
    ref = today or date.today()
    return parsed > ref


def _days_until(release_date: str | None, *, today: date | None = None) -> int | None:
    if not release_date or not isinstance(release_date, str):
        return None
    try:
        parsed = date.fromisoformat(release_date[:10])
    except ValueError:
        return None
    ref = today or date.today()
    return (parsed - ref).days


def screen_prominence(
    *,
    popularity: float | None = 0.0,
    vote_count: int | None = 0,
    vote_average: float | None = None,
    release_date: str | None = None,
    today: date | None = None,
) -> float:
    """Calibrated [0, 1] prominence for a movie or series."""
    pop = max(0.0, numeric(popularity) or 0.0)
    votes = max(0.0, numeric(vote_count) or 0.0)
    avg = _clamp((numeric(vote_average) or 0.0) / 10.0)

    votes_s = _clamp(math.log1p(votes) / math.log1p(25_000.0))
    pop_s = _clamp(math.log1p(pop) / math.log1p(250.0))

    future = _is_future_date(release_date, today=today)
    if votes <= 0 or future:
        # Announced/unreleased titles (e.g. announced Elden Ring movie with 0 votes)
        # must not rival proven released blockbusters, unless release is imminent
        # and TMDB popularity is genuinely blockbuster-level.
        days = _days_until(release_date, today=today)
        imminent = days is not None and 0 <= days <= 90 and pop >= 80.0
        cap = 0.52 if imminent else 0.36
        base = 0.48 * pop_s + 0.15 * votes_s
        return round(_clamp(base, 0.0, cap), 4)

    # Low-vote titles (e.g., < 25 votes, documentaries/shorts) stay bounded even
    # if TMDB popularity briefly spikes.
    score = 0.56 * votes_s + 0.34 * pop_s + 0.10 * avg
    if votes < 25:
        score = min(score, 0.42 + 0.20 * votes_s)
    return round(_clamp(score), 4)


def game_prominence(
    *,
    rating_count: int | None = 0,
    hypes: int | None = 0,
    total_rating: float | None = None,
    release_date: str | None = None,
    game_class: str | None = "game",
    today: date | None = None,
) -> float:
    """Calibrated [0, 1] prominence for an IGDB game."""
    ratings = max(0.0, numeric(rating_count) or 0.0)
    hype = max(0.0, numeric(hypes) or 0.0)
    avg = _clamp((numeric(total_rating) or 0.0) / 100.0)

    # Real IGDB top games peak around 2,500–4,500 rating_count; 3,000 is p99.95+.
    ratings_s = _clamp(math.log1p(ratings) / math.log1p(3_000.0))
    hype_s = _clamp(math.log1p(hype) / math.log1p(800.0))

    class_mult = {
        "game": 1.00,
        "remake": 0.98,
        "remaster": 0.92,
        "expanded_game": 0.92,
        "standalone_expansion": 0.88,
        "expansion": 0.86,
        "bundle": 0.78,
        "dlc": 0.76,
    }.get((game_class or "game").casefold(), 0.78)

    if ratings <= 0:
        # Unreleased hyped games (e.g. GTA VI, Silksong) get real prominence
        # proportional to IGDB hypes, capped below proven mega-hits.
        if hype <= 0:
            return round(0.08 * class_mult, 4)
        return round(_clamp(0.76 * hype_s * class_mult, 0.0, 0.76), 4)

    # Released games: rating_count dominates; hypes and total_rating assist.
    if avg <= 0:
        base = 0.78 * ratings_s + 0.22 * hype_s
    else:
        base = 0.68 * ratings_s + 0.17 * hype_s + 0.15 * avg
    # Guard against very small rating counts looking like mid-tier hits solely from 100% score.
    if ratings < 5:
        base = min(base, 0.35 + 0.25 * max(ratings_s, hype_s))
    return round(_clamp(base * class_mult), 4)


def contributor_prominence(
    *,
    kind: str,
    works: int | None = 0,
    game_works: int | None = 0,
    reach: float | None = 0.0,
    votes: int | None = 0,
    popularity: float | None = None,
    recognition: float | None = None,
) -> float:
    """Calibrated [0, 1] prominence for a person or studio."""
    w_screen = max(0.0, numeric(works) or 0.0)
    w_game = max(0.0, numeric(game_works) or 0.0)
    r_val = max(0.0, numeric(reach) or 0.0)
    v_val = max(0.0, numeric(votes) or 0.0)
    p_val = numeric(popularity)

    reach_s = _clamp(math.log1p(r_val) / math.log1p(250.0))
    votes_s = _clamp(math.log1p(v_val) / math.log1p(25_000.0))

    if kind == "studio":
        total_works = w_screen + 2.0 * w_game
        works_s = _clamp(math.log1p(total_works) / math.log1p(120.0))
        if w_screen > 0 and (v_val > 0 or r_val > 0):
            score = 0.42 * works_s + 0.33 * votes_s + 0.25 * reach_s
            if w_game > 0:
                score = min(1.0, score + 0.06 * _clamp(math.log1p(w_game) / math.log1p(40.0)))
        elif w_game > 0:
            # Game-only studio (e.g. FromSoftware, Supergiant, Valve).
            # Game studios have fewer works than mega film studios (10-40 games = iconic).
            game_s = _clamp(math.log1p(w_game) / math.log1p(35.0))
            score = 0.18 + 0.72 * game_s
        elif recognition is not None and recognition > 0:
            score = _clamp(recognition / 22.0)
        else:
            score = 0.15 * works_s
        return round(_clamp(score), 4)

    # Person
    total_works = w_screen + 1.5 * w_game
    works_s = _clamp(math.log1p(total_works) / math.log1p(80.0))
    if p_val is not None and p_val > 0:
        pop_s = _clamp(math.log1p(p_val) / math.log1p(60.0))
        score = 0.40 * pop_s + 0.24 * works_s + 0.22 * votes_s + 0.14 * reach_s
    elif w_screen > 0 and (v_val > 0 or r_val > 0):
        score = 0.38 * works_s + 0.36 * votes_s + 0.26 * reach_s
    elif w_game > 0:
        # Game-only creator/voice actor (e.g. Hideo Kojima, Hidetaka Miyazaki, Troy Baker).
        game_s = _clamp(math.log1p(w_game) / math.log1p(25.0))
        score = 0.16 + 0.70 * game_s
    elif recognition is not None and recognition > 0:
        score = _clamp(recognition / 24.0)
    else:
        score = 0.15 * works_s
    return round(_clamp(score), 4)


def _match_one_name(query_norm: str, query_tokens: list[str], candidate_name: str, *, is_alias: bool) -> tuple[float, float]:
    """Return ``(lexical, coverage)`` in ``[0, 1]`` for one candidate string."""
    cand_norm = search_normalize(candidate_name)
    if not cand_norm or not query_norm:
        return 0.0, 0.0

    alias_scale = 0.97 if is_alias else 1.0
    if cand_norm == query_norm:
        return 1.0 * alias_scale, 1.0

    if cand_norm.startswith(query_norm):
        # Prefix coverage rewards tighter matches ("Elden Ring" > "Elden Ring: Shadow of the Erdtree").
        cov = _clamp(len(query_norm) / max(len(cand_norm), 1))
        # Extra precision when prefix ends on a word boundary or mid-last-word of a 2+ word title.
        is_word_boundary = len(cand_norm) > len(query_norm) and cand_norm[len(query_norm)] == " "
        lex = (0.92 if is_word_boundary else 0.90) * alias_scale
        return lex, cov

    # Word-boundary phrase match inside the candidate name.
    if f" {query_norm} " in f" {cand_norm} ":
        cov = _clamp(len(query_norm) / max(len(cand_norm), 1))
        return 0.82 * alias_scale, cov

    # Substring match.
    if query_norm in cand_norm:
        cov = _clamp(len(query_norm) / max(len(cand_norm), 1))
        return 0.74 * alias_scale, cov

    # Token-level fuzzy / typo match (reuses backend's guarded matcher).
    cand_tokens = cand_norm.split()
    if query_tokens and cand_tokens and fuzzy_name_match(query_norm, cand_norm, threshold=0.72):
        sims = [max(search_token_similarity(qt, ct) for ct in cand_tokens) for qt in query_tokens]
        mean_sim = sum(sims) / len(sims)
        token_cov = _clamp(len(query_tokens) / max(len(cand_tokens), 1))
        # Check whether query tokens align with the start of the candidate name.
        starts_aligned = search_token_similarity(query_tokens[0], cand_tokens[0]) >= 0.72
        lex = (0.78 if starts_aligned else 0.72) * (0.85 + 0.15 * mean_sim) * alias_scale
        return _clamp(lex), _clamp(0.5 * token_cov + 0.5 * mean_sim)

    # Weak fallback similarity (for provider-returned matches on translated/unknown aliases).
    ratio = SequenceMatcher(None, query_norm, cand_norm).ratio()
    return _clamp(0.55 * ratio * alias_scale), _clamp(ratio)


def lexical_match_score(
    query: str,
    primary_name: str,
    *,
    aliases: Iterable[str] = (),
    original_names: Iterable[str] = (),
    acronyms: Iterable[str] | None = None,
) -> tuple[float, float, str]:
    """Compute best ``(L, C, match_kind)`` across primary name, aliases, original names, and acronyms."""
    query_norm = search_normalize(query)
    if not query_norm:
        return 0.0, 0.0, "none"
    query_tokens = query_norm.split()

    best_l, best_c, kind = 0.0, 0.0, "weak"
    l0, c0 = _match_one_name(query_norm, query_tokens, primary_name, is_alias=False)
    best_l, best_c = l0, c0
    kind = "exact" if l0 >= 0.99 else "prefix" if l0 >= 0.89 else "infix" if l0 >= 0.73 else "fuzzy" if l0 >= 0.55 else "weak"

    alias_list: list[str] = []
    for extra in (*original_names, *aliases):
        if isinstance(extra, dict):
            val = extra.get("name")
        else:
            val = extra
        if isinstance(val, str) and val.strip():
            alias_list.append(val.strip())
            la, ca = _match_one_name(query_norm, query_tokens, val, is_alias=True)
            if (la, ca) > (best_l, best_c):
                best_l, best_c = la, ca
                kind = "alias_exact" if la >= 0.96 else "alias_prefix" if la >= 0.86 else "alias"

    # Safe generated acronym check (e.g. "gta 6", "rdr2", "bg3", "tlou", "lotr", "got").
    q_acr = acronym_query_key(query)
    if q_acr:
        cand_acronyms = (
            set(acronyms)
            if acronyms is not None
            else set(title_acronyms(primary_name, tuple(alias_list)))
        )
        if q_acr in cand_acronyms and (0.94, 0.95) > (best_l, best_c):
            best_l, best_c, kind = 0.94, 0.95, "acronym"

    return round(best_l, 4), round(best_c, 4), kind


def compute_intent_score(lexical: float, coverage: float, prominence: float) -> float:
    """Combine lexical match, coverage, and calibrated prominence into a 0..100 score.

    Formula:
        S = 100 * (0.56 * L + 0.16 * C + 0.28 * P * (0.40 + 0.60 * L))

    Properties:
    - Lexical intent dominates, so exact niche works beat popular unrelated substrings.
    - Prominence carries up to 28 points on exact/prefix matches, cleanly separating
      blockbuster franchises ("Elden Ring" game) from announced/obscure same-name
      entries ("Elden Ring" movie) even on partial prefixes ("elden ri").
    - Prominence is gated by ``(0.40 + 0.60 * L)`` so weak fuzzy matches cannot
      ride popularity to hijack literal matches.
    """
    l_val = _clamp(lexical)
    c_val = _clamp(coverage)
    p_val = _clamp(prominence)
    score = 100.0 * (0.56 * l_val + 0.16 * c_val + 0.28 * p_val * (0.40 + 0.60 * l_val))
    return round(_clamp(score, 0.0, 100.0), 2)


def score_screen_item(query: str, item: dict, *, today: date | None = None) -> float:
    primary = item.get("title") or item.get("name") or ""
    originals = [v for v in (item.get("original_title"), item.get("original_name")) if v]
    aliases = item.get("aliases") or ()
    lex, cov, _ = lexical_match_score(query, primary, aliases=aliases, original_names=originals)
    prom = screen_prominence(
        popularity=item.get("popularity"),
        vote_count=item.get("vote_count") if item.get("vote_count") is not None else item.get("imdb_votes"),
        vote_average=item.get("vote_average"),
        release_date=item.get("release_date") or item.get("first_air_date"),
        today=today,
    )
    return compute_intent_score(lex, cov, prom)


def score_game_item(query: str, item: dict, *, today: date | None = None) -> float:
    primary = item.get("title") or item.get("name") or ""
    aliases = [*(item.get("alternative_names") or ()), *(item.get("former_names") or ())]
    lex, cov, _ = lexical_match_score(query, primary, aliases=aliases)
    prom = game_prominence(
        rating_count=item.get("rating_count"),
        hypes=item.get("hypes"),
        total_rating=item.get("total_rating"),
        release_date=item.get("release_date"),
        game_class=item.get("game_class"),
        today=today,
    )
    return compute_intent_score(lex, cov, prom)


def score_contributor_item(query: str, item: dict, *, kind: str) -> float:
    primary = item.get("name") or ""
    aliases = item.get("_search_aliases") or ()
    lex, cov, _ = lexical_match_score(query, primary, aliases=aliases)
    prom = contributor_prominence(
        kind=kind,
        works=item.get("_screen_works", item.get("_works")),
        game_works=item.get("_game_works", 0),
        reach=item.get("_reach", 0),
        votes=item.get("_votes", 0),
        popularity=item.get("_popularity"),
        recognition=item.get("_recognition"),
    )
    return compute_intent_score(lex, cov, prom)
