"""Identify branded wrestling programming in Browse feeds."""

import re

from sqlalchemy import func, or_


# Use promotion names at the start of the title. A general wrestling keyword
# also matches scripted films and competition stories.
WRESTLING_PROMOTION = r'^(all elite wrestling|aew|wwe|wwf|wcw|tna wrestling|impact wrestling)([ :–—-]|$)'
_wrestling_promotion = re.compile(WRESTLING_PROMOTION, re.IGNORECASE)


def wrestling_program(item):
    return any(_wrestling_promotion.match(item.get(field) or '')
               for field in ('title', 'name', 'original_title', 'original_name'))


def exclude_wrestling_programs(query, media):
    return query.where(~or_(
        *(func.coalesce(title, '').op('~*')(WRESTLING_PROMOTION)
          for title in (media.title, media.original_title)),
    ))
