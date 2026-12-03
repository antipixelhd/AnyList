"""Prepared follow membership with live profile visibility and viewer relationships."""

import logging
import os

from sqlalchemy import Integer, Text, bindparam, case, delete, func, literal, or_, select, text, true
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, insert
from sqlalchemy.exc import SQLAlchemyError

from core import profile_documents, read_models
from core.config import settings
from core.tracking_access import authorize_profile_context, profile_context_query
from models import Follow, GlobalSettings, User, UserProfileData
from models.base import PrivacyLevel


NAMESPACE = 'profile_social'
VERSION = 1
CAP = 1000
MIN_VISIBLE_MEMBERS = 256
logger = logging.getLogger(__name__)


def enabled():
    return settings.profile_social_read_model is True or (
        settings.profile_social_read_model is None and os.getenv('PREVIEW_SLOT') == 'beta')


def document():
    return read_models.current_profile_document(NAMESPACE, 'membership', VERSION).alias('social_document')


# The prepared and fallback arms share one hydration and one authorization snapshot.
_PEOPLE = """
    SELECT coalesce(jsonb_agg(jsonb_build_object(
        'id', member.id, 'username', member.username, 'display_name', member.username,
        'has_avatar', coalesce(profile.avatar_path, '') <> '',
        'following', membership.following, 'follower', membership.follower
    ) ORDER BY member.id), '[]'::jsonb) AS people
    FROM ({membership}) membership
    JOIN users member ON member.id = membership.id
    JOIN user_profiles profile ON profile.user_id = member.id AND profile.privacy_level = 'public'
"""
_LIVE_EDGES = """
    SELECT id, bool_or(outbound) AS following, bool_or(NOT outbound) AS follower
    FROM (
        SELECT following_id AS id, true AS outbound FROM follows WHERE follower_id = users.id {fallback}
        UNION ALL
        SELECT follower_id AS id, false AS outbound FROM follows WHERE following_id = users.id {fallback}
    ) edges
    GROUP BY id
"""
_PREPARED_EDGES = """
    UNION ALL
    SELECT id, following, follower
    FROM jsonb_to_recordset(social_document.payload -> 'members') AS member(id int, following bool, follower bool)
"""


def with_counts(query, payload):
    followers = select(func.count()).select_from(Follow).where(Follow.following_id == User.id).scalar_subquery()
    following = select(func.count()).select_from(Follow).where(Follow.follower_id == User.id).scalar_subquery()
    return query.add_columns(
        func.coalesce(payload['follower_count'].as_integer(), followers).label('follower_count'),
        func.coalesce(payload['following_count'].as_integer(), following).label('following_count'),
    )


async def read(db, background, username, viewer, *, counts=False):
    query = profile_context_query(username, viewer, include_preferences=False)
    prepared = enabled()
    payload = literal(None, JSONB)
    fallback = ''
    if prepared:
        projection = document()
        payload = projection.c.payload
        query = query.outerjoin(projection, true())
        fallback = "AND (social_document.payload -> 'members') IS NULL"
    membership = _LIVE_EDGES.format(fallback=fallback) + (_PREPARED_EDGES if prepared else '')
    people = text(_PEOPLE.format(membership=membership)).columns(people=JSONB).scalar_subquery()
    public = UserProfileData.privacy_level == PrivacyLevel.public
    allowed = or_(public, User.id == viewer.id) if viewer else public & GlobalSettings.enable_logged_out_navigation
    query = query.add_columns(case((allowed, people)).label('people'), payload.is_not(None).label('prepared'))
    if counts:
        query = with_counts(query, payload)
    row = (await db.execute(query)).one_or_none()
    profile = authorize_profile_context(row, viewer)
    if prepared and not row.prepared and len(row.people) >= MIN_VISIBLE_MEMBERS:
        background.add_task(build, db.bind, (row.id,))
    profile['people'] = row.people
    if counts:
        profile['counts'] = {'following': row.following_count, 'followers': row.follower_count}
    return profile


async def counts_for_profile(db, user_id):
    query = select().select_from(User).where(User.id == user_id)
    payload = literal(None, JSONB)
    if enabled():
        membership = document()
        query = query.outerjoin(membership, true())
        payload = membership.c.payload
    row = (await db.execute(with_counts(query, payload))).one_or_none()
    return (row.follower_count, row.following_count) if row else (0, 0)


_BUILD = text("""
    SELECT owners.id, following, followers,
        CASE WHEN cardinality(following) > :cap THEN
            (SELECT count(*) FROM follows WHERE follower_id = owners.id)
            ELSE cardinality(following) END AS following_count,
        CASE WHEN cardinality(followers) > :cap THEN
            (SELECT count(*) FROM follows WHERE following_id = owners.id)
            ELSE cardinality(followers) END AS follower_count
    FROM users owners
    CROSS JOIN LATERAL (
        SELECT ARRAY(SELECT following_id FROM follows WHERE follower_id = owners.id LIMIT :limit) AS following,
               ARRAY(SELECT follower_id FROM follows WHERE following_id = owners.id LIMIT :limit) AS followers
        OFFSET 0
    ) members
    WHERE owners.id = ANY(:owners)
    ORDER BY owners.id
""").bindparams(bindparam('owners', type_=ARRAY(Integer)))


async def build(engine, user_ids):
    owners = tuple(sorted(set(user_ids)))
    try:
        async with profile_documents.publication(engine, owners, (NAMESPACE, owners)) as db:
            if db is None:
                return
            current = document()
            query = select(User.id).outerjoin(current, true()).where(User.id.in_(owners), current.c.payload.is_(None))
            due = (await db.scalars(query)).all()
            if not due:
                return
            rows = (await db.execute(_BUILD, {'owners': due, 'cap': CAP, 'limit': CAP + 1})).all()
            revisions = await read_models.observe_sources(db, [read_models.Source(NAMESPACE, row.id) for row in rows])
            await db.execute(text("SET LOCAL lock_timeout = '50ms'"))
            for row in rows:
                payload = {'following_count': row.following_count, 'follower_count': row.follower_count}
                if row.following_count + row.follower_count <= CAP:
                    following, followers = set(row.following), set(row.followers)
                    payload['members'] = [
                        dict(id=peer, following=peer in following, follower=peer in followers)
                        for peer in sorted(following | followers)
                    ]
                source = read_models.Source(NAMESPACE, row.id)
                key = read_models.DocumentKey(NAMESPACE, str(row.id), 'membership', VERSION)
                await read_models.publish(db, key, {source: revisions[source]}, payload)
    except SQLAlchemyError as error:
        logger.warning('Prepared profile social membership deferred (%s)', type(error).__name__)


_STORED = text("""
    SELECT identity FROM read_model_documents
    WHERE namespace = :namespace AND variant = 'membership' AND schema_version = :version
""").bindparams(namespace=NAMESPACE, version=VERSION).columns(identity=Text).subquery()


async def commit_follow(db, background, mutation, actor, target):
    warmed = ()
    if enabled():
        changed = mutation.returning(Follow.id).cte()
        warmed = (await db.scalars(select(_STORED.c.identity)
            .where(_STORED.c.identity.in_((str(actor), str(target))), select(changed.c.id).exists()))).all()
    else:
        await db.execute(mutation)
    await db.commit()
    if warmed:
        background.add_task(build, db.bind, tuple(map(int, warmed)))


async def add_follow(db, background, actor, target):
    mutation = insert(Follow).values(follower_id=actor, following_id=target).on_conflict_do_nothing(constraint='uq_follow')
    await commit_follow(db, background, mutation, actor, target)


async def remove_follow(db, background, actor, target):
    mutation = delete(Follow).where(Follow.follower_id == actor, Follow.following_id == target)
    await commit_follow(db, background, mutation, actor, target)
