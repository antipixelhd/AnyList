"""Category exclusions shared by profile defaults and catalogue filtering."""

# Keep the preference ID separate from TVDB's 36, which is TMDB's History.
AWARDS_SHOW = -36
EXCLUDABLE_CATEGORIES = frozenset({AWARDS_SHOW, 99, 10402, 10770, 10763, 10764, 10766, 10767})

# TheTVDB labels the same categories differently from TMDB.
CATEGORY_ALIASES = {10767: ('Talk Show',), 10766: ('Soap Opera',), AWARDS_SHOW: ('Awards Show',)}


def default_excluded_categories() -> list[int]:
    return sorted(EXCLUDABLE_CATEGORIES)
