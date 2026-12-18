from typing import TYPE_CHECKING
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, Enum, Float, ForeignKey, Integer, String, Text, event, func, Index
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base, MediaType

if TYPE_CHECKING:
    from .show import Show
    from .collection import Collection
    from .events import WatchEvent
    from .ratings import Rating
    from .lists import ListItem



class Media(Base):
    __tablename__ = "media"
    __table_args__ = (
        Index("idx_media_tmdb_type", "tmdb_id", "media_type"),
        Index("idx_media_show_season_episode", "show_id", "season_number", "episode_number"),
        Index("idx_media_type_release_date", "media_type", "release_date"),
        Index("idx_media_type_tmdb_rating", "media_type", "tmdb_rating"),
        Index("idx_media_tvdb_type", "tvdb_id", "media_type"),
        Index("idx_media_imdb", "imdb_id"),
    )

    id             : Mapped[int]             = mapped_column(Integer, primary_key=True)
    # Provider identities. A row can carry any combination; tmdb_id is never a
    # TVDB id in disguise (that convention ended with migration tvdb1st). For
    # episodes, tvdb_id is the TVDB *episode* id, which is stable across
    # TheTVDB's alternate orderings - only (season, number) positions differ.
    tmdb_id        : Mapped[Optional[int]]   = mapped_column(Integer)
    tvdb_id        : Mapped[Optional[int]]   = mapped_column(Integer)
    imdb_id        : Mapped[Optional[str]]   = mapped_column(String(20))
    media_type     : Mapped[MediaType]       = mapped_column(Enum(MediaType), nullable=False)
    title          : Mapped[str]             = mapped_column(String(500), nullable=False)
    original_title : Mapped[Optional[str]]   = mapped_column(String(500))
    overview       : Mapped[Optional[str]]   = mapped_column(Text)
    poster_path    : Mapped[Optional[str]]   = mapped_column(String(500))
    backdrop_path  : Mapped[Optional[str]]   = mapped_column(String(500))
    release_date   : Mapped[Optional[str]]   = mapped_column(String(20))
    runtime        : Mapped[Optional[int]]   = mapped_column(Integer)
    tmdb_rating    : Mapped[Optional[float]] = mapped_column(Float)
    imdb_rating    : Mapped[Optional[float]] = mapped_column(Float)
    rt_critic_score: Mapped[Optional[float]] = mapped_column(Float)
    rt_audience_score: Mapped[Optional[float]] = mapped_column(Float)
    external_scores_updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    tagline        : Mapped[Optional[str]]   = mapped_column(Text)
    status         : Mapped[Optional[str]]   = mapped_column(String(100))
    tmdb_data      : Mapped[Optional[dict]]  = mapped_column(JSONB)
    tvdb_air_schedule : Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True))
    screen_character_observation: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), deferred=True)
    adult          : Mapped[bool]            = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    is_anime       : Mapped[bool]            = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # Episodes only ↓
    show_id        : Mapped[Optional[int]]   = mapped_column(ForeignKey("shows.id", ondelete="SET NULL"))
    season_number  : Mapped[Optional[int]]   = mapped_column(Integer)
    episode_number : Mapped[Optional[int]]   = mapped_column(Integer)
    created_at     : Mapped[datetime]        = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at     : Mapped[datetime]        = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)

    show         : Mapped[Optional["Show"]]   = relationship(back_populates="episodes")
    collections  : Mapped[list["Collection"]] = relationship(back_populates="media")
    watch_events : Mapped[list["WatchEvent"]] = relationship(back_populates="media")
    ratings      : Mapped[list["Rating"]]     = relationship(back_populates="media")
    list_items   : Mapped[list["ListItem"]]   = relationship(back_populates="media")


# Compute the public ordering in the index on writes, rather than scanning and
# sorting every provider document for every warm browse request.
from core.browse_metrics import ImdbVotes, ImdbRank
Index('idx_media_imdb_votes', Media.media_type, ImdbVotes(Media.tmdb_data).desc().nulls_last(),
    Media.id, postgresql_where=Media.adult.is_(False)).ddl_if(dialect='postgresql')
Index('idx_media_imdb_rank', Media.media_type, ImdbRank(Media.tmdb_data).asc().nulls_last(),
    Media.id, postgresql_where=Media.adult.is_(False)).ddl_if(dialect='postgresql')


def _sync_media_is_anime(_mapper, _connection, target: Media) -> None:
    if target.media_type not in (MediaType.movie, MediaType.series) or not isinstance(target.tmdb_data, dict):
        target.is_anime = False
        return
    from core.tracking_projection import is_anime_data
    target.is_anime = is_anime_data(target.tmdb_data)


event.listen(Media, 'before_insert', _sync_media_is_anime)
event.listen(Media, 'before_update', _sync_media_is_anime)
