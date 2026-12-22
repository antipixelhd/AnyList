"""Partial-title candidate retrieval rules, never cross-provider identity matching."""
import re
import unicodedata

from core.catalog_search import fuzzy_name_match, search_normalize, search_rank


def normalized(value):
    # Discovery spelling only. Never use this key to bind provider identities.
    folded = ''.join(char for char in unicodedata.normalize('NFKD', value.casefold())
                     if not unicodedata.combining(char))
    return ' '.join(re.findall(r'[^\W_]+', folded.replace("'", '').replace('’', '')))


def broader_query(query):
    value = query.strip()
    if not re.fullmatch(r"[^\W_]+(?:[’'][^\W_]+)*(?:\s+[^\W_]+(?:[’'][^\W_]+)*)*", value):
        return None
    words = search_normalize(value).split()
    if not words:
        return None
    # One stable bounded fallback stream, including for a single mistyped word.
    # Keeping its prefix permits minor suffix errors without provider fan-out.
    broader = value.rsplit(None, 1)[0] if len(words)>1 else words[0][:max(3, len(words[0])//2)] if len(words[0])>=5 else ''
    if len(words)>1 and len(words[0])>=6:
        broader=words[0][:max(3,len(words[0])//2)]
    return broader if len(broader) >= 2 else None


def matches_partial(query, title):
    return fuzzy_name_match(query, title, threshold=.72)


def rank(query, title):
    return search_rank(normalized(query), {'name': normalized(title)})
