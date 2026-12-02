"""Shared discovery eligibility; tuning never performs provider work."""
from dataclasses import dataclass
import math


DEFAULT_MIN_POPULARITY = 14
DEFAULT_MIN_VOTES = 250
BROWSE_POLICY_VERSION = 1
BROWSE_MIN_RUNTIME = 30
BROWSE_MIN_POPULARITY = 25


def numeric(value):
    try:
        result = float(value)
        return result if math.isfinite(result) and result >= 0 else None
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class DiscoveryPolicy:
    min_votes: int = 0
    min_popularity: float = 0

    def _thresholds(self):
        return [(field, minimum) for field, minimum in (
            ('vote_count', self.min_votes), ('popularity', self.min_popularity)) if minimum > 0]

    def accepts(self, item):
        # These are explicitly TMDB counts, never IMDb's different population.
        thresholds = self._thresholds()
        return not thresholds or any((numeric(item.get(field)) or 0) >= minimum
                                     for field, minimum in thresholds)

    def could_accept(self, item):
        """Unknown summary evidence can still qualify after detail enrichment."""
        thresholds = self._thresholds()
        return not thresholds or any(numeric(item.get(field)) is None
                                     or numeric(item.get(field)) >= minimum
                                     for field, minimum in thresholds)

    def sql_clause(self, data):
        from sqlalchemy import Float, func, or_, true
        clauses = [func.coalesce(data[field].astext.cast(Float), 0) >= minimum
                   for field, minimum in self._thresholds()]
        return or_(*clauses) if clauses else true()


def screen_thresholds(surface, *, unfiltered=False):
    if unfiltered or surface == 'upcoming':
        return {'min_votes': 0, 'min_popularity': 0}
    popularity = DEFAULT_MIN_POPULARITY if surface == 'search' else BROWSE_MIN_POPULARITY
    return {'min_votes': DEFAULT_MIN_VOTES, 'min_popularity': popularity}
