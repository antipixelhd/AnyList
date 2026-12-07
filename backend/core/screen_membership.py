"""Canonical Screen membership shared by profile indexes and card consumers."""

from dataclasses import dataclass, field

from sqlalchemy import BigInteger, String, case, column, func, select, table

MOVIE = 'profile_movie_membership'
SERIES = 'profile_series_membership'
_revisions = table('read_model_source_revisions', column('scope', String),
                   column('source_id', BigInteger), column('revision', BigInteger))


def revision(owner_id):
    """A viewer-bound revision read in the same statement as its source data."""
    def current(scope):
        return func.coalesce(select(_revisions.c.revision).where(
            _revisions.c.scope == scope, _revisions.c.source_id == owner_id).scalar_subquery(), 0)

    return func.concat(owner_id, ':', current(MOVIE), ':', current(SERIES))


def is_current(owner_id, show_anime, expected):
    return func.concat(revision(owner_id), ':', case((show_anime.is_(True), 1), else_=0)) == expected


@dataclass
class Snapshot:
    scope: str
    revision: str | None = None
    rows: list[tuple] = field(default_factory=list)

    def payload(self, show_anime):
        return {'scope': self.scope, 'revision': f'{self.revision}:{int(show_anime)}', 'rows': self.rows}


def bounded_work_ids(works, *, allow_unbound=False):
    """Omit works proven to have no local list identity and bound the count payload."""
    ids = []
    for work in works:
        if work.get('id'):
            ids.append(work['id'])
        elif not allow_unbound:
            return None
    return ids if len(ids) <= 128 else None
