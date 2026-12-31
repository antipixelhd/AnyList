"""Shared person and production-company pages; private state belongs to the viewer."""

from typing import Literal

from pydantic import BaseModel, Field

ContributorKind = Literal["actor", "staff", "studio"]
PersonCreditRole = Literal['actor', 'staff']
ContributorDomains = dict[Literal['movie', 'series', 'game'], Literal['unknown', 'available', 'empty', 'unavailable']]
PersonTabRoles = dict[PersonCreditRole, ContributorDomains]
ContributorMediaScope = Literal["all", "movie", "series", "game"]
ListScope = Literal["all", "in", "out"]


class ContributorImageStatus(BaseModel):
    state: Literal['ready', 'unavailable', 'deferred']
    error: str | None = None
    retry_after: int = Field(default=0, ge=0)


class ContributorImages(BaseModel):
    posters: list[str] = Field(default_factory=list, max_length=5)
    image_status: ContributorImageStatus


class ContributorAvailability(BaseModel):
    key: str
    requested_key: str | None = None
    domains: ContributorDomains | None = None
    roles: PersonTabRoles | None = None
    pending: bool
    retry_after: int = Field(default=3,ge=1,le=3600)


class ContributorLink(BaseModel):
    label: str
    href: str


class ContributorCreditSource(BaseModel):
    kind: Literal['dlc','expansion','update','episode','edition','port']
    title: str


class ContributorAppearanceSeason(BaseModel):
    label: str
    year: str
    roles: list[str]


class ContributorAppearance(BaseModel):
    label: str
    poster: str | None = Field(default=None, exclude_if=lambda value: value is None)
    seasons: list[ContributorAppearanceSeason]


class ContributorEpisodeCredit(BaseModel):
    season: int
    episode: int
    title: str
    roles: list[str]


class ContributorEpisodeCredits(BaseModel):
    episodes: list[ContributorEpisodeCredit]
    next_season: int | None


class ContributorWork(BaseModel):
    key: str
    id: int | None = None
    tmdb_id: int | None = None
    type: Literal["movie", "series", "game"]
    game_class: str | None = None
    base_work_id: int | None = Field(default=None,exclude_if=lambda value:value is None)
    base_listed: bool | None = Field(default=None,exclude_if=lambda value:value is None)
    title: str
    poster: str | None = None
    backdrop: str | None = None
    href: str | None = None
    year: str = ""
    release_date: str | None = None
    roles: list[str] = Field(default_factory=list)
    characters: list[str] = Field(default_factory=list)
    characters_pending: bool = Field(default=False,exclude_if=lambda value:not value)
    credit_sources: list[ContributorCreditSource] = Field(default_factory=list,exclude_if=lambda value:not value)
    has_episode_credits: bool = Field(default=False, exclude_if=lambda value: not value)
    appearance: ContributorAppearance | None = Field(default=None, exclude_if=lambda value: value is None)
    list_status: str | None = None
    score: float | None = None
    rating_mode: str = "manual"
    entry: dict | None = None
    editor_library: dict | None = None
    category_ids: list[int] = Field(default_factory=list, exclude_if=lambda value: not value)


class ContributorPage(BaseModel):
    kind: ContributorKind
    key: str
    name: str
    image: str | None = None
    banner: str | None = None
    description: str | None = None
    birthday: str | None = None
    deathday: str | None = None
    place_of_birth: str | None = None
    department: str | None = None
    aliases: list[str] = Field(default_factory=list)
    countries: list[str] = Field(default_factory=list)
    headquarters: str | None = None
    links: list[ContributorLink] = Field(default_factory=list)
    roles: list[str] = Field(default_factory=list)
    role_options: list[PersonCreditRole] = Field(default_factory=list, exclude_if=lambda value: not value)
    tab_roles: PersonTabRoles | None = Field(default=None, exclude_if=lambda value: value is None)
    tab_domains: ContributorDomains | None = Field(default=None, exclude_if=lambda value: value is None)
    tab_availability_current: bool = Field(default=False, exclude_if=lambda value: not value)
    tab_availability_retry_after: int | None = Field(default=None, exclude_if=lambda value: value is None)
    primary_label: str | None = Field(default=None, exclude_if=lambda value: value is None)
    works: list[ContributorWork]
    known_works: int
    list_count: int | None = None
    membership_work_ids: list[int] | None = Field(default=None, exclude_if=lambda value: value is None)
    total: int | None = None
    page: int
    has_more: bool
    next_cursor: str | None = None
    source: Literal["local", "provider"] = "local"
    notice: str | None = None
    game_person_status: dict | None = None
    game_company_status: dict | None = None
    category_exclusions: list[int] = Field(default_factory=list, exclude_if=lambda value: not value)
