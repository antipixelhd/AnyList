"""Primary portrait observations from an already requested person profile."""

import re

from httpx import HTTPStatusError


def tmdb_path(value):
    return value if isinstance(value, str) and re.fullmatch(r'/[A-Za-z0-9_.-]+', value) else None


def tmdb_observation(profile, *, checked_at, recheck_after):
    """Only an explicit provider null confirms a missing portrait."""
    path = tmdb_path(profile.get('profile_path'))
    if path:
        state = 'available'
    elif 'profile_path' in profile and profile['profile_path'] is None:
        state = 'missing'
    else:
        state = 'unknown'
    return {'provider': 'tmdb', 'state': state, 'checked_at': checked_at.isoformat(),
            'recheck_after': recheck_after.isoformat()}


def check_error(error):
    if isinstance(error, HTTPStatusError) and error.response.status_code in (401, 403):
        return 'permission_denied'
    return 'unavailable'
