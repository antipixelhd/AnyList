"""Shared, secret-free catalogue identity namespace preflight rules.

The production mirror must keep an immutable entity kind when beta has reused
an integer ID for another kind.  These rules are intentionally conservative.
Conflicting identities are reported and skipped for operator review.
"""

IDENTITY_NAMESPACE_KINDS: dict[str, frozenset[str]] = {
    "tmdb.movie": frozenset({"movie"}),
    "tmdb.series": frozenset({"series"}),
    "tvdb.movie": frozenset({"movie"}),
    "tvdb.series": frozenset({"series"}),
    "imdb.title": frozenset({"movie", "series", "game"}),
    "imdb.person": frozenset({"person"}),
    "tmdb.person": frozenset({"person"}),
    "tvdb.person": frozenset({"person"}),
    "tmdb.company": frozenset({"organization"}),
    "tmdb.network": frozenset({"organization"}),
    "tvdb.company": frozenset({"organization"}),
    "igdb.game": frozenset({"game"}),
    "igdb.character": frozenset({"character"}),
    "igdb.company": frozenset({"organization"}),
    "igdb.collection": frozenset({"game_collection"}),
    "igdb.release": frozenset({"release"}),
    "igdb.game_version": frozenset({"release"}),
    "rawg.game": frozenset({"game"}),
    "rawg.developer": frozenset({"organization"}),
    "rawg.publisher": frozenset({"organization"}),
    "rawg.release": frozenset({"release"}),
    "openlibrary.book": frozenset({"book"}),
    "openlibrary.edition": frozenset({"edition"}),
    "openlibrary.author": frozenset({"person"}),
    "hardcover.book": frozenset({"book"}),
    "hardcover.author": frozenset({"person"}),
    "hardcover.publisher": frozenset({"organization"}),
    "hardcover.character": frozenset({"character"}),
    "hardcover.edition": frozenset({"edition"}),
    "hardcover.series": frozenset({"book_series"}),
    "isbn.10": frozenset({"edition"}),
    "isbn.13": frozenset({"edition"}),
    "steam.app": frozenset({"game"}),
    "itad.game": frozenset({"game"}),
}


def namespace_matches_kind(namespace: str, kind: str) -> bool:
    """Return whether a qualified provider identity is valid for an entity kind."""
    return kind in IDENTITY_NAMESPACE_KINDS.get(namespace, frozenset())
