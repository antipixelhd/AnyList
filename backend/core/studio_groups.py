"""Reviewed presentation groups, separate from provider identity and history.

Membership requires a documented common production brand and concurrent activity;
neither a shared prefix nor overlapping work dates establishes a relationship.
Keep predecessor/rebranded studios out of their successor's group.
"""
from sqlalchemy import Integer, String, and_, case, cast, literal, or_, select
from models.catalogue import CatalogueEntity, CatalogueIdentity

# DC itself identifies DC Comics and Vertigo as concurrent DC Entertainment
# brands, rather than successive names:
# https://www.dc.com/blog/2012/01/19/dc-entertainment-reveals-new-brand-identity
# https://www.dc.com/blog/2015/06/24/dc-entertainment-takes-center-stage-at-comic-con-international-san-diego-2015
# Provider credits overlap during that period. DC Films (128064/10576) and
# DC Studios (184898) remain separate historical studio eras.
GROUPS = {429: {'name': 'DC Entertainment', 'members': (429, 9993, 165407),
    'search_names': ('DC', 'DC Comics', 'DC Entertainment', 'DC Vertigo', 'Vertigo')}}
ROOTS = {member: root for root, group in GROUPS.items() for member in group['members']}


def matching_studio_members(term):
    return tuple(member for group in GROUPS.values() if any(term.casefold() in name.casefold()
        for name in group['search_names']) for member in group['members'])


def studio_root(native):
    return ROOTS.get(native, native)


def studio_members(native):
    root = studio_root(native)
    return GROUPS[root]['members'] if root in GROUPS else (native,)


def studio_companies(native):
    members = studio_members(native)
    return '|'.join(map(str, members)) if len(members) > 1 else native


def studio_root_expression(native):
    return case(ROOTS, value=native, else_=native)


def studio_companies_expression(native):
    return case({root: str(studio_companies(root)) for root in GROUPS}, value=native, else_=cast(native, String))


def studio_display_name(native, fallback):
    return GROUPS.get(studio_root(native), {}).get('name', fallback)


def studio_entity_ids(native, entity_id=None):
    if isinstance(native, int) or native is None:
        company = CatalogueIdentity.external_id.in_([str(i) for i in studio_members(native) if i])
    else:
        company = or_(CatalogueIdentity.external_id == cast(native, String), *(and_(
            native == root, CatalogueIdentity.external_id.in_(tuple(map(str, group['members'])))
        ) for root, group in GROUPS.items()))
    roots = select(CatalogueIdentity.entity_id.label('id')).where(
        CatalogueIdentity.namespace == 'tmdb.company', company,
    )
    if entity_id is not None:
        roots = roots.union(select(literal(entity_id, Integer).label('id'))
                            if isinstance(entity_id, int) else select(entity_id.label('id')))
    root = roots.subquery()
    entity = CatalogueEntity.__table__.alias()
    direct = select(entity.c.id).select_from(root.join(entity, entity.c.id == root.c.id)
        ).where(entity.c.kind == 'organization')
    aliases = select(entity.c.id).select_from(root.join(entity, entity.c.canonical_company_id == root.c.id)
        ).where(entity.c.kind == 'organization')
    return select(direct.union(aliases).subquery().c.id)
