"""Game tracking contracts use catalogue identity, never a legacy Media id."""
from schemas_list_categories import CategoryPresentation
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator
from core.game_time import round_game_seconds

GameStatus = Literal['planning', 'playing', 'played', 'paused', 'completed', 'dropped']
AchievementMode = Literal['percentage', 'count', 'targeted']
Seconds = Annotated[int, Field(strict=True, ge=0, le=2**53 - 1), AfterValidator(round_game_seconds)]
GameBannerArtworkId = Annotated[str, Field(pattern=r'^(steamgriddb\.hero:[1-9][0-9]{0,15}|igdb\.image:[A-Za-z0-9]{1,40})$')]


class GameSubject(BaseModel):
    kind: Literal['game'] = 'game'
    catalogue_id: int


class ChildPatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: int | None = Field(None, ge=1)
    status: GameStatus | None = None
    score: float | None = Field(None, ge=0, le=10, allow_inf_nan=False)
    start_date: date | None = None
    finish_date: date | None = None

    @field_validator('score')
    @classmethod
    def score_increment(cls, value):
        from core.tracking_rules import normalize_score
        return normalize_score(value, 0.1)


class GamePatch(ChildPatch):
    favorite: bool | None = None
    notes: str | None = Field(None, max_length=20000)
    total_seconds: Seconds | None = None
    completion_seconds: Seconds | None = None
    replay_count: int | None = Field(None, strict=True, ge=0, le=2147483647)
    achievement_mode: AchievementMode | None = None
    achievement_count: int | None = Field(None, strict=True, ge=0, le=2147483647)
    achievement_percentage: float | None = Field(None, ge=0, le=100, allow_inf_nan=False)
    unlocked_ids: list[Annotated[int, Field(strict=True, gt=0)]] | None = Field(None, max_length=20000)
    unlock_updates: dict[Annotated[int, Field(gt=0)], bool] | None = Field(None, max_length=20000)
    expected_achievement_total: int | None = Field(None, strict=True, ge=0)
    confirm_simplified: bool = False


class AchievementSummary(BaseModel):
    availability: Literal['unknown', 'partial', 'complete', 'none'] = 'unknown'
    total: int | None = None
    definitions_available: bool = False
    mode: AchievementMode | None = None
    count: int | None = None
    percentage: float | None = None
    exact_count: int = 0


class GameEntryOut(BaseModel):
    subject: GameSubject
    title: str
    year: str | None = None
    genres: list[str] = Field(default_factory=list)
    image_url: str | None = None
    backdrop: str | None = None
    backdrop_mobile: str | None = None
    editor_hero: str | None = None
    pinned_banner: str | None = None
    pinned_banner_artwork_id: GameBannerArtworkId | None = Field(default=None, exclude_if=lambda value: value is None)
    background_status: dict = Field(default_factory=dict)
    game_class: str
    base_work_id: int | None = None
    listed: bool = False
    status: GameStatus | None = None
    score: float | None = None
    notes: str | None = None
    start_date: date | None = None
    finish_date: date | None = None
    total_seconds: int | None = None
    completion_seconds: int | None = None
    completion_observed_at: datetime | None = None
    completion_source: str | None = None
    completion_comparison_eligible: bool = False
    replay_count: int | None = None
    favorite: bool = False
    revision: int | None = None
    updated_at: datetime | None = None
    achievements: AchievementSummary = Field(default_factory=AchievementSummary)


class GameListProfile(BaseModel):
    id: int
    username: str
    display_name: str
    profile_color: str = '#3db4f2'
    background_crop: dict | None = None
    background_url: str | None = None
    has_avatar: bool = False
    owner: bool = False
    following: bool = False
    follows_you: bool = False
    combine_lists: bool = True


class GamePlayingOut(BaseModel):
    results: list[GameEntryOut]
    total: int


# id, server-normalized title, status, score, seconds, updated, year, genres,
# favorite, base work, canonical title order. No editor state or artwork.
GameListIndexRow = tuple[int, str, GameStatus, float | None, int | None,
    str | None, str | None, list[str], bool, int | None, int]


class GameListIndexOut(BaseModel):
    category_presentation: CategoryPresentation = Field(default_factory=CategoryPresentation)
    complete: bool
    results: list[GameListIndexRow] = Field(default_factory=list)


class GameListOut(BaseModel):
    local_filter_index: GameListIndexOut | None = Field(default=None, exclude_if=lambda value: value is None)
    resident_rows: list[dict] | None = Field(default=None, exclude_if=lambda value: value is None)
    category_presentation: CategoryPresentation = Field(default_factory=CategoryPresentation)
    results: list[GameEntryOut]
    total: int
    offset: int
    limit: int
    profile: GameListProfile
    status_counts: dict[GameStatus, int] = Field(default_factory=dict)
    group_counts: dict[GameStatus, int] = Field(default_factory=dict)
    genres: list[str] = Field(default_factory=list)
    years: list[str] = Field(default_factory=list)


class FavoritePatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    favorite: bool


class GameFavoriteOrder(BaseModel):
    model_config = ConfigDict(extra='forbid')
    work_ids: list[Annotated[int, Field(strict=True, gt=0)]] = Field(min_length=1, max_length=200)

    @field_validator('work_ids')
    @classmethod
    def unique_work_ids(cls, value):
        if len(set(value)) != len(value):
            raise ValueError('Each game must occur once')
        return value


class GameStateBatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    work_ids: list[Annotated[int, Field(strict=True, gt=0)]] = Field(max_length=250)


class AchievementOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    app_id: str
    api_name: str
    name: str
    description: str | None = None
    icon_url: str | None = None
    locked_icon_url: str | None = None
    group_id: str | None = None
    group_name: str | None = None
    group_order: int | None = None
    hidden: bool
    global_percentage: float | None = None
    unlocked: bool = False
    steam_unlocked: bool | None = None


class AchievementGroup(BaseModel):
    id: str
    name: str
    order: int
    total: int


class AchievementPage(BaseModel):
    has_groups: bool = False
    groups: list[AchievementGroup] = Field(default_factory=list)
    results: list[AchievementOut]
    total: int
    offset: int
    limit: int
    steam_app_id: str | None = None
    achievement_catalogue: dict | None = None
