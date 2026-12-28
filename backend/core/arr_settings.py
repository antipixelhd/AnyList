"""Effective Radarr and Sonarr settings for user and global connections."""

from models.global_settings import GlobalSettings
from models.users import UserSettings


def _effective_arr(
    prefix: str, user_settings: UserSettings | None, global_settings: GlobalSettings | None
):
    fields = (f"{prefix}_url", f"{prefix}_token", f"{prefix}_root_folder", f"{prefix}_quality_profile")
    for s in (user_settings, global_settings):
        if s and all(getattr(s, f, None) for f in fields):
            return s
    return None


def _effective_radarr(user_settings: UserSettings | None, global_settings: GlobalSettings | None):
    """Return the settings object whose Radarr config is fully configured, user first."""
    return _effective_arr("radarr", user_settings, global_settings)


def _effective_sonarr(user_settings: UserSettings | None, global_settings: GlobalSettings | None):
    """Return the settings object whose Sonarr config is fully configured, user first."""
    return _effective_arr("sonarr", user_settings, global_settings)
