use serde_json::{json, Value};
use sqlx::{PgPool, Row};
use std::collections::HashMap;
use std::sync::Arc;

use crate::{
    auth::SessionMeta,
    cache::{CacheKey, RamCache},
    overlay,
};

const GAME_STATS_CONTRACT: i32 = 6;

fn default_screen_categories() -> Value {
    json!({
        "revision": 0,
        "categories": [
            {
                "id": "watching",
                "label": "Watching",
                "default_label": "Watching",
                "description": "",
                "hidden": false,
                "can_rename": false,
                "can_hide": false
            },
            {
                "id": "completed",
                "label": "Completed",
                "default_label": "Completed",
                "description": "",
                "hidden": false,
                "can_rename": false,
                "can_hide": false
            },
            {
                "id": "paused",
                "label": "Paused",
                "default_label": "Paused",
                "description": "",
                "hidden": false,
                "can_rename": false,
                "can_hide": false
            },
            {
                "id": "dropped",
                "label": "Dropped",
                "default_label": "Dropped",
                "description": "",
                "hidden": false,
                "can_rename": false,
                "can_hide": false
            },
            {
                "id": "planning",
                "label": "Planning",
                "default_label": "Planning",
                "description": "",
                "hidden": false,
                "can_rename": false,
                "can_hide": false
            }
        ]
    })
}

fn default_game_categories() -> Value {
    json!({
        "revision": 0,
        "categories": [
            {
                "id": "playing",
                "label": "In Progress",
                "default_label": "In Progress",
                "description": "Currently playing, usually toward a main objective.",
                "hidden": false,
                "can_rename": true,
                "can_hide": true
            },
            {
                "id": "completed",
                "label": "Completed",
                "default_label": "Completed",
                "description": "Achieved your main objective.",
                "hidden": false,
                "can_rename": false,
                "can_hide": false
            },
            {
                "id": "played",
                "label": "Played",
                "default_label": "Played",
                "description": "Played without marking as completed, including endless games and one-off tries.",
                "hidden": false,
                "can_rename": true,
                "can_hide": true
            },
            {
                "id": "paused",
                "label": "Paused",
                "default_label": "Paused",
                "description": "Set aside with the intention of returning.",
                "hidden": false,
                "can_rename": true,
                "can_hide": true
            },
            {
                "id": "dropped",
                "label": "Dropped",
                "default_label": "Dropped",
                "description": "Stopped with no intention of returning.",
                "hidden": false,
                "can_rename": true,
                "can_hide": true
            },
            {
                "id": "planning",
                "label": "Planning",
                "default_label": "Planning",
                "description": "Wishlist or backlog games.",
                "hidden": false,
                "can_rename": true,
                "can_hide": false
            }
        ]
    })
}

fn default_viewer_preferences() -> Value {
    json!({
        "list_categories": {
            "game": default_game_categories()
        },
        "game_min_ratings": 5,
        "game_min_follows": 2,
        "game_upcoming_min_follows": 5,
        "game_released_min_score": 0,
        "hide_ai_artwork": false,
        "hide_ai_voices": false,
        "hide_ai_music": false,
        "include_rereleases": false,
        "auto_confirm": false,
        "auto_approve_uncertain_resume": false,
        "watch_state_sync": "conservative",
        "show_list_counts": false,
        "combine_lists": true,
        "show_movies_series": true,
        "show_games": true,
        "show_game_achievements": true,
        "hide_erotic_games": true,
        "default_sort": "title",
        "low_priority_notifications": true,
        "low_priority_retention_days": 7,
        "show_new_ratings_popup": true,
        "show_season_rating_popup": true,
        "new_season_release_dates": true,
        "new_season_releases": true,
        "game_release_dates": true,
        "game_releases": true,
        "game_dlc_announcements": true,
        "remove_specials_seasons": true
    })
}

fn decode_segment(raw: &str) -> Option<String> {
    if raw.is_empty() || raw.contains('/') {
        return None;
    }
    percent_encoding::percent_decode_str(raw)
        .decode_utf8()
        .ok()
        .map(|s| s.into_owned())
}

/// Serve `GET /api/proxy/tracking/notifications` directly when the viewer has zero
/// retained reviews, zero failed sync jobs, and zero active import drafts.
pub async fn try_direct_notifications(pool: &PgPool, viewer_id: i64) -> Option<Vec<u8>> {
    let row = sqlx::query(
        r#"
        WITH vp AS (
            SELECT
                COALESCE(tp.low_priority_notifications, true) AS low_prio,
                COALESCE(tp.low_priority_retention_days, 7) AS retention_days
            FROM users u
            LEFT JOIN tracking_preferences tp ON tp.user_id = u.id
            WHERE u.id = $1
        )
        SELECT
            EXISTS(
                SELECT 1 FROM tracking_reviews sr, vp
                WHERE sr.user_id = $1
                  AND sr.dismissed_at IS NULL
                  AND sr.kind <> 'outbound_pending'
                  AND (
                      sr.state = 'pending' OR sr.state IS NULL
                      OR sr.created_at >= ((NOW() AT TIME ZONE 'UTC') - make_interval(days => vp.retention_days))
                      OR (CASE
                            WHEN sr.kind IN ('initial_import','initial_cloud_import','conflict','cloud_conflict','rating_conflict','deletion_conflict','unmatched_import','library_conflict','watch_conflict','progress_conflict','resume_conflict') THEN 'high'
                            WHEN sr.kind = 'outbound_pending' THEN 'medium'
                            ELSE COALESCE(NULLIF(sr.priority, ''), 'low')
                          END) <> 'low'
                  )
                  AND (
                      vp.low_prio
                      OR sr.state = 'pending'
                      OR (CASE
                            WHEN sr.kind IN ('initial_import','initial_cloud_import','conflict','cloud_conflict','rating_conflict','deletion_conflict','unmatched_import','library_conflict','watch_conflict','progress_conflict','resume_conflict') THEN 'high'
                            WHEN sr.kind = 'outbound_pending' THEN 'medium'
                            ELSE COALESCE(NULLIF(sr.priority, ''), 'low')
                          END) <> 'low'
                  )
            ) AS has_reviews,
            EXISTS(
                SELECT 1 FROM sync_jobs sj
                WHERE sj.user_id = $1
                  AND sj.status = 'failed'::syncstatus
                  AND (sj.connection_id IS NOT NULL OR sj.source::text IN ('trakt', 'simkl', 'mdblist'))
            ) AS has_failures,
            EXISTS(
                SELECT 1 FROM netflix_import_sessions nis
                WHERE nis.user_id = $1
                  AND nis.expires_at > (NOW() AT TIME ZONE 'UTC')
                  AND nis.status IN ('preparing', 'review', 'committing', 'failed')
            ) AS has_drafts
        "#,
    )
    .bind(viewer_id)
    .fetch_one(pool)
    .await
    .ok()?;

    let has_reviews: bool = row.try_get("has_reviews").ok()?;
    let has_failures: bool = row.try_get("has_failures").ok()?;
    let has_drafts: bool = row.try_get("has_drafts").ok()?;
    if has_reviews || has_failures || has_drafts {
        return None;
    }
    serde_json::to_vec(&json!({
        "pending": 0,
        "results": [],
        "outbound": []
    }))
    .ok()
}

/// Serve `GET /api/proxy/tracking/people/{username}/header` directly via 1 indexed SQL query.
pub async fn try_direct_people_header(
    pool: &PgPool,
    path: &str,
    viewer_id: Option<i64>,
) -> Option<Vec<u8>> {
    let rest = path.strip_prefix("/api/proxy/tracking/people/")?;
    let raw_username = rest.strip_suffix("/header")?;
    let username = decode_segment(raw_username)?;
    let vid = viewer_id.unwrap_or(-1);

    let row = sqlx::query(
        r#"
        SELECT
            u.id::bigint AS id,
            u.username AS username,
            (p.privacy_level = 'public') AS is_public,
            p.bio AS bio,
            p.profile_color AS profile_color,
            (p.avatar_path IS NOT NULL) AS has_avatar,
            p.background_url AS background_url,
            p.background_crop AS background_crop,
            COALESCE(g.enable_logged_out_navigation, false) AS guest_access,
            EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = $2 AND f.following_id = u.id) AS following,
            EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = u.id AND f.following_id = $2) AS follows_you,
            (SELECT tp.combine_lists FROM tracking_preferences tp WHERE tp.user_id = u.id LIMIT 1) AS combine_lists
        FROM users u
        LEFT JOIN user_profiles p ON p.user_id = u.id
        LEFT JOIN global_settings g ON g.id = 1
        WHERE u.username = $1
        "#,
    )
    .bind(&username)
    .bind(vid)
    .fetch_optional(pool)
    .await
    .ok()??;

    let target_id: i64 = row.try_get("id").ok()?;
    let owner = viewer_id == Some(target_id);
    let is_public: bool = row
        .try_get::<Option<bool>, _>("is_public")
        .ok()
        .flatten()
        .unwrap_or(false);
    if !owner && !is_public {
        return None;
    }
    let guest_access: bool = row.try_get("guest_access").unwrap_or(false);
    if viewer_id.is_none() && !guest_access {
        return None;
    }
    let background_url: Option<String> = row.try_get("background_url").ok().flatten();
    if background_url.is_some() {
        return None;
    }
    let uname: String = row.try_get("username").ok()?;
    let bio: Option<String> = row.try_get("bio").ok().flatten();
    let profile_color: String = row
        .try_get::<Option<String>, _>("profile_color")
        .ok()
        .flatten()
        .unwrap_or_else(|| "#3db4f2".into());
    let has_avatar: bool = row.try_get("has_avatar").unwrap_or(false);
    let background_crop: Option<Value> = row.try_get("background_crop").ok().flatten();
    let following: bool = row.try_get("following").unwrap_or(false);
    let follows_you: bool = row.try_get("follows_you").unwrap_or(false);
    let combine_lists: bool = row
        .try_get::<Option<bool>, _>("combine_lists")
        .ok()
        .flatten()
        .unwrap_or(true);

    serde_json::to_vec(&json!({
        "id": target_id,
        "username": uname,
        "display_name": uname,
        "bio": bio,
        "profile_color": profile_color,
        "background_crop": background_crop,
        "background_url": Value::Null,
        "has_avatar": has_avatar,
        "owner": owner,
        "following": following,
        "follows_you": follows_you,
        "combine_lists": combine_lists,
    }))
    .ok()
}

/// Serve `GET /api/proxy/tracking/people/{username}/social` directly via 1 SQL query
/// matching `core/profile_social.py`.
pub async fn try_direct_people_social(
    pool: &PgPool,
    path: &str,
    viewer_id: Option<i64>,
) -> Option<Vec<u8>> {
    let rest = path.strip_prefix("/api/proxy/tracking/people/")?;
    let raw_username = rest.strip_suffix("/social")?;
    let username = decode_segment(raw_username)?;
    let vid = viewer_id.unwrap_or(-1);

    let row = sqlx::query(
        r#"
        SELECT
            u.id::bigint AS id,
            u.username AS username,
            (p.privacy_level = 'public') AS is_public,
            p.bio AS bio,
            p.profile_color AS profile_color,
            (p.avatar_path IS NOT NULL) AS has_avatar,
            p.background_url AS background_url,
            p.background_crop AS background_crop,
            COALESCE(g.enable_logged_out_navigation, false) AS guest_access,
            EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = $2 AND f.following_id = u.id) AS following,
            EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = u.id AND f.following_id = $2) AS follows_you,
            (SELECT tp.combine_lists FROM tracking_preferences tp WHERE tp.user_id = u.id LIMIT 1) AS combine_lists,
            (
                SELECT COALESCE(jsonb_agg(jsonb_build_object(
                    'id', member.id,
                    'username', member.username,
                    'display_name', member.username,
                    'has_avatar', COALESCE(mp.avatar_path, '') <> '',
                    'following', membership.following,
                    'follower', membership.follower
                ) ORDER BY member.id), '[]'::jsonb)
                FROM (
                    SELECT id, bool_or(outbound) AS following, bool_or(NOT outbound) AS follower
                    FROM (
                        SELECT following_id AS id, true AS outbound FROM follows WHERE follower_id = u.id
                        UNION ALL
                        SELECT follower_id AS id, false AS outbound FROM follows WHERE following_id = u.id
                    ) edges
                    GROUP BY id
                ) membership
                JOIN users member ON member.id = membership.id
                JOIN user_profiles mp ON mp.user_id = member.id AND mp.privacy_level = 'public'
            ) AS people
        FROM users u
        LEFT JOIN user_profiles p ON p.user_id = u.id
        LEFT JOIN global_settings g ON g.id = 1
        WHERE u.username = $1
        "#,
    )
    .bind(&username)
    .bind(vid)
    .fetch_optional(pool)
    .await
    .ok()??;

    let target_id: i64 = row.try_get("id").ok()?;
    let owner = viewer_id == Some(target_id);
    let is_public: bool = row
        .try_get::<Option<bool>, _>("is_public")
        .ok()
        .flatten()
        .unwrap_or(false);
    if !owner && !is_public {
        return None;
    }
    let guest_access: bool = row.try_get("guest_access").unwrap_or(false);
    if viewer_id.is_none() && !guest_access {
        return None;
    }
    let background_url: Option<String> = row.try_get("background_url").ok().flatten();
    if background_url.is_some() {
        return None;
    }
    let uname: String = row.try_get("username").ok()?;
    let bio: Option<String> = row.try_get("bio").ok().flatten();
    let profile_color: String = row
        .try_get::<Option<String>, _>("profile_color")
        .ok()
        .flatten()
        .unwrap_or_else(|| "#3db4f2".into());
    let has_avatar: bool = row.try_get("has_avatar").unwrap_or(false);
    let background_crop: Option<Value> = row.try_get("background_crop").ok().flatten();
    let following: bool = row.try_get("following").unwrap_or(false);
    let follows_you: bool = row.try_get("follows_you").unwrap_or(false);
    let combine_lists: bool = row
        .try_get::<Option<bool>, _>("combine_lists")
        .ok()
        .flatten()
        .unwrap_or(true);
    let people: Value = row
        .try_get::<Option<Value>, _>("people")
        .ok()
        .flatten()
        .unwrap_or_else(|| Value::Array(Vec::new()));

    serde_json::to_vec(&json!({
        "id": target_id,
        "username": uname,
        "display_name": uname,
        "bio": bio,
        "profile_color": profile_color,
        "background_crop": background_crop,
        "background_url": Value::Null,
        "has_avatar": has_avatar,
        "owner": owner,
        "following": following,
        "follows_you": follows_you,
        "combine_lists": combine_lists,
        "people": people,
    }))
    .ok()
}

/// Serve `GET /api/proxy/tracking/people/{username}/favorites` directly via PostgreSQL.
pub async fn try_direct_people_favorites(
    pool: &PgPool,
    path: &str,
    query: Option<&str>,
    viewer_id: Option<i64>,
    can_access_games: bool,
) -> Option<Vec<u8>> {
    let rest = path.strip_prefix("/api/proxy/tracking/people/")?;
    let raw_username = rest.strip_suffix("/favorites")?;
    let username = decode_segment(raw_username)?;

    let mut show_screen = true;
    let mut show_games = true;
    let mut game_offset: i64 = 0;
    if let Some(q) = query {
        for (k, v) in url::form_urlencoded::parse(q.as_bytes()) {
            match k.as_ref() {
                "show_screen" => show_screen = v != "false" && v != "0",
                "show_games" => show_games = v != "false" && v != "0",
                "game_offset" => game_offset = v.parse().ok()?,
                _ => return None,
            }
        }
    }
    if game_offset < 0 {
        return None;
    }

    let vid = viewer_id.unwrap_or(-1);
    let row = sqlx::query(
        r#"
        SELECT
            u.id::bigint AS id,
            u.username AS username,
            (p.privacy_level = 'public') AS is_public,
            p.bio AS bio,
            p.profile_color AS profile_color,
            (p.avatar_path IS NOT NULL) AS has_avatar,
            p.background_url AS background_url,
            p.background_crop AS background_crop,
            COALESCE(g.enable_logged_out_navigation, false) AS guest_access,
            COALESCE(g.show_anime, false) AS show_anime,
            EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = $2 AND f.following_id = u.id) AS following,
            EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = u.id AND f.following_id = $2) AS follows_you,
            (SELECT tp.combine_lists FROM tracking_preferences tp WHERE tp.user_id = u.id LIMIT 1) AS combine_lists,
            (SELECT tp.favorite_order FROM tracking_preferences tp WHERE tp.user_id = u.id LIMIT 1) AS favorite_order,
            (
                SELECT COALESCE(jsonb_agg(jsonb_build_object(
                    'id', m.id,
                    'type', m.media_type::text,
                    'title', m.title,
                    'poster', COALESCE(
                        CASE WHEN (m.tmdb_data -> '_anylist_images' ->> 'version')::int = 6
                             THEN m.tmdb_data -> '_anylist_images' ->> 'primary_poster'
                             ELSE NULL END,
                        m.poster_path
                    ),
                    'is_anime', COALESCE(m.is_anime, false)
                ) ORDER BY m.id), '[]'::jsonb)
                FROM (
                    SELECT media_id FROM media_favorites WHERE user_id = u.id
                    UNION
                    SELECT media_id FROM tracked_entries WHERE user_id = u.id AND favorite IS TRUE
                ) fav
                JOIN media m ON m.id = fav.media_id
            ) AS raw_screen,
            (SELECT count(*)::bigint FROM game_favorites gf WHERE gf.user_id = u.id) AS game_total,
            (
                SELECT COALESCE(jsonb_agg(jsonb_build_object(
                    'id', sub.id,
                    'type', 'game',
                    'title', sub.name,
                    'poster', sub.image_url
                ) ORDER BY sub.pos NULLS LAST, sub.id), '[]'::jsonb)
                FROM (
                    SELECT ce.id, ce.name, ce.image_url, gf.position AS pos
                    FROM game_favorites gf
                    JOIN catalogue_entities ce ON ce.id = gf.work_id AND ce.kind = 'game'
                    WHERE gf.user_id = u.id
                    ORDER BY gf.position ASC NULLS LAST, gf.work_id ASC
                    OFFSET $3 LIMIT 50
                ) sub
            ) AS game_items
        FROM users u
        LEFT JOIN user_profiles p ON p.user_id = u.id
        LEFT JOIN global_settings g ON g.id = 1
        WHERE u.username = $1
        "#,
    )
    .bind(&username)
    .bind(vid)
    .bind(game_offset)
    .fetch_optional(pool)
    .await
    .ok()??;

    let target_id: i64 = row.try_get("id").ok()?;
    let owner = viewer_id == Some(target_id);
    let is_public: bool = row
        .try_get::<Option<bool>, _>("is_public")
        .ok()
        .flatten()
        .unwrap_or(false);
    if !owner && !is_public {
        return None;
    }
    let guest_access: bool = row.try_get("guest_access").unwrap_or(false);
    if viewer_id.is_none() && !guest_access {
        return None;
    }
    let background_url: Option<String> = row.try_get("background_url").ok().flatten();
    if background_url.is_some() {
        return None;
    }

    let uname: String = row.try_get("username").ok()?;
    let show_anime: bool = row.try_get("show_anime").unwrap_or(false);
    let favorite_order: Option<Value> = row.try_get("favorite_order").ok().flatten();
    let order_map: HashMap<i64, usize> = favorite_order
        .and_then(|v| v.as_array().cloned())
        .map(|arr| {
            arr.iter()
                .enumerate()
                .filter_map(|(i, x)| x.as_i64().map(|id| (id, i)))
                .collect()
        })
        .unwrap_or_default();

    let mut screen_cards: Vec<Value> = Vec::new();
    if show_screen || !owner {
        if let Some(Value::Array(items)) =
            row.try_get::<Option<Value>, _>("raw_screen").ok().flatten()
        {
            let mut filtered: Vec<(usize, i64, Value)> = items
                .into_iter()
                .filter_map(|mut item| {
                    let obj = item.as_object_mut()?;
                    let is_anime = obj
                        .remove("is_anime")
                        .and_then(|v| v.as_bool())
                        .unwrap_or(false);
                    if !show_anime && is_anime {
                        return None;
                    }
                    let id = obj.get("id").and_then(|v| v.as_i64())?;
                    let pos = order_map.get(&id).copied().unwrap_or(order_map.len());
                    Some((pos, id, item))
                })
                .collect();
            filtered.sort_by_key(|(pos, id, _)| (*pos, *id));
            screen_cards = filtered.into_iter().map(|(_, _, v)| v).collect();
        }
    }

    let games_val = if can_access_games && (show_games || !owner) {
        let total: i64 = row.try_get("game_total").unwrap_or(0);
        let items: Value = row
            .try_get::<Option<Value>, _>("game_items")
            .ok()
            .flatten()
            .unwrap_or_else(|| Value::Array(Vec::new()));
        json!({"total": total, "items": items})
    } else {
        Value::Null
    };

    serde_json::to_vec(&json!({
        "profile": {
            "id": target_id,
            "username": uname,
            "display_name": uname,
            "bio": row.try_get::<Option<String>, _>("bio").ok().flatten(),
            "profile_color": row.try_get::<Option<String>, _>("profile_color").ok().flatten().unwrap_or_else(|| "#3db4f2".into()),
            "background_crop": row.try_get::<Option<Value>, _>("background_crop").ok().flatten(),
            "background_url": Value::Null,
            "has_avatar": row.try_get("has_avatar").unwrap_or(false),
            "owner": owner,
            "following": row.try_get("following").unwrap_or(false),
            "follows_you": row.try_get("follows_you").unwrap_or(false),
            "combine_lists": row.try_get::<Option<bool>, _>("combine_lists").ok().flatten().unwrap_or(true),
        },
        "screen": screen_cards,
        "games": games_val,
    }))
    .ok()
}

/// Serve `GET /api/proxy/tracking/games/users/{username}/favorites` directly when the
/// user has 0 game favorites and default game categories (common fast path).
pub async fn try_direct_games_favorites(
    pool: &PgPool,
    path: &str,
    query: Option<&str>,
    viewer_id: i64,
    can_access_games: bool,
) -> Option<Vec<u8>> {
    if !can_access_games {
        return None;
    }
    let rest = path.strip_prefix("/api/proxy/tracking/games/users/")?;
    let raw_username = rest.strip_suffix("/favorites")?;
    let username = decode_segment(raw_username)?;
    let mut offset: i64 = 0;
    let mut limit: i64 = 50;
    if let Some(q) = query {
        for (k, v) in url::form_urlencoded::parse(q.as_bytes()) {
            match k.as_ref() {
                "offset" => offset = v.parse().ok()?,
                "limit" => limit = v.parse().ok()?,
                _ => return None,
            }
        }
    }

    let row = sqlx::query(
        r#"
        SELECT
            u.id::bigint AS id,
            u.username AS username,
            (p.privacy_level = 'public') AS is_public,
            p.bio AS bio,
            p.profile_color AS profile_color,
            (p.avatar_path IS NOT NULL) AS has_avatar,
            p.background_url AS background_url,
            p.background_crop AS background_crop,
            EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = $2 AND f.following_id = u.id) AS following,
            EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = u.id AND f.following_id = $2) AS follows_you,
            (SELECT tp.combine_lists FROM tracking_preferences tp WHERE tp.user_id = u.id LIMIT 1) AS combine_lists,
            (us.preferences -> 'list_categories') IS NOT NULL AS has_custom_cats,
            (SELECT count(*)::bigint FROM game_favorites gf WHERE gf.user_id = u.id) AS fav_total
        FROM users u
        LEFT JOIN user_profiles p ON p.user_id = u.id
        LEFT JOIN user_settings us ON us.user_id = u.id
        WHERE u.username = $1
        "#,
    )
    .bind(&username)
    .bind(viewer_id)
    .fetch_optional(pool)
    .await
    .ok()??;

    let target_id: i64 = row.try_get("id").ok()?;
    let owner = viewer_id == target_id;
    let is_public: bool = row
        .try_get::<Option<bool>, _>("is_public")
        .ok()
        .flatten()
        .unwrap_or(false);
    if !owner && !is_public {
        return None;
    }
    let background_url: Option<String> = row.try_get("background_url").ok().flatten();
    let has_custom_cats: bool = row.try_get("has_custom_cats").unwrap_or(false);
    let fav_total: i64 = row.try_get("fav_total").unwrap_or(0);
    if background_url.is_some() || has_custom_cats || fav_total > 0 {
        return None;
    }

    let uname: String = row.try_get("username").ok()?;
    serde_json::to_vec(&json!({
        "category_presentation": default_game_categories(),
        "results": [],
        "total": 0,
        "offset": offset,
        "limit": limit,
        "profile": {
            "id": target_id,
            "username": uname,
            "display_name": uname,
            "bio": row.try_get::<Option<String>, _>("bio").ok().flatten(),
            "profile_color": row.try_get::<Option<String>, _>("profile_color").ok().flatten().unwrap_or_else(|| "#3db4f2".into()),
            "background_crop": row.try_get::<Option<Value>, _>("background_crop").ok().flatten(),
            "background_url": Value::Null,
            "has_avatar": row.try_get("has_avatar").unwrap_or(false),
            "owner": owner,
            "following": row.try_get("following").unwrap_or(false),
            "follows_you": row.try_get("follows_you").unwrap_or(false),
            "combine_lists": row.try_get::<Option<bool>, _>("combine_lists").ok().flatten().unwrap_or(true),
        },
        "status_counts": {},
        "group_counts": {},
        "genres": [],
        "years": [],
    }))
    .ok()
}

pub async fn direct_game_statistics_value(
    pool: &PgPool,
    username: &str,
    section: &str,
    viewer_id: i64,
    can_access_games: bool,
) -> Option<Value> {
    if !can_access_games || section != "overview" {
        return None;
    }
    let row = sqlx::query(
        r#"
        SELECT
            u.id::bigint AS id,
            u.username AS username,
            (p.privacy_level = 'public') AS is_public,
            p.bio AS bio,
            p.profile_color AS profile_color,
            (p.avatar_path IS NOT NULL) AS has_avatar,
            p.background_url AS background_url,
            p.background_crop AS background_crop,
            EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = $2 AND f.following_id = u.id) AS following,
            EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = u.id AND f.following_id = $2) AS follows_you,
            (SELECT tp.combine_lists FROM tracking_preferences tp WHERE tp.user_id = u.id LIMIT 1) AS combine_lists,
            (us.preferences -> 'list_categories') IS NOT NULL AS has_custom_cats,
            s.user_id::bigint AS stats_uid,
            s.generation AS generation,
            s.source_revision AS source_revision,
            s.computed_source_revision AS computed_source_revision,
            s.metadata_revision AS metadata_revision,
            s.metadata_source_revision AS metadata_source_revision,
            s.contract_version AS contract_version,
            to_char(s.computed_at, 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS computed_iso,
            (s.lease_until IS NOT NULL AND s.lease_until > (NOW() AT TIME ZONE 'UTC')) AS refreshing,
            GREATEST(3, LEAST(60, COALESCE(EXTRACT(EPOCH FROM (s.next_due_at - (NOW() AT TIME ZONE 'UTC')))::int + 1, 3))) AS retry_after,
            s.error_code AS error_code,
            (jsonb_typeof(s.payload -> 'overview') = 'object') AS cached,
            s.payload -> 'overview' AS overview_data
        FROM users u
        LEFT JOIN user_profiles p ON p.user_id = u.id
        LEFT JOIN user_settings us ON us.user_id = u.id
        LEFT JOIN game_stats_state s ON s.user_id = u.id
        WHERE u.username = $1
        "#,
    )
    .bind(username)
    .bind(viewer_id)
    .fetch_optional(pool)
    .await
    .ok()??;

    let target_id: i64 = row.try_get("id").ok()?;
    let owner = viewer_id == target_id;
    let is_public: bool = row
        .try_get::<Option<bool>, _>("is_public")
        .ok()
        .flatten()
        .unwrap_or(false);
    if !owner && !is_public {
        return None;
    }
    let background_url: Option<String> = row.try_get("background_url").ok().flatten();
    let has_custom_cats: bool = row.try_get("has_custom_cats").unwrap_or(false);
    if background_url.is_some() || has_custom_cats {
        return None;
    }

    let stats_uid: Option<i64> = row.try_get("stats_uid").ok().flatten();
    // Let Python enqueue + notify game_statistics worker on brand-new missing rows.
    stats_uid?;
    let cached: bool = row
        .try_get::<Option<bool>, _>("cached")
        .ok()
        .flatten()
        .unwrap_or(false);
    let contract: Option<i32> = row.try_get("contract_version").ok().flatten();
    let src_rev: Option<i64> = row.try_get("source_revision").ok().flatten();
    let comp_src_rev: Option<i64> = row.try_get("computed_source_revision").ok().flatten();
    let meta_rev: Option<i64> = row.try_get("metadata_revision").ok().flatten();
    let cur_meta_rev: Option<i64> = row.try_get("metadata_source_revision").ok().flatten();
    let overview_data: Option<Value> = row.try_get("overview_data").ok().flatten();

    let ready = cached
        && overview_data.is_some()
        && contract == Some(GAME_STATS_CONTRACT)
        && src_rev == comp_src_rev
        && meta_rev == cur_meta_rev;
    if !ready {
        // Let Python expedite next_due_at / wake worker when stale or pending.
        return None;
    }

    let uname: String = row.try_get("username").ok()?;
    let following: bool = row.try_get("following").unwrap_or(false);
    let follows_you: bool = row.try_get("follows_you").unwrap_or(false);
    let combine_lists: bool = row
        .try_get::<Option<bool>, _>("combine_lists")
        .ok()
        .flatten()
        .unwrap_or(true);

    Some(json!({
        "category_presentation": default_game_categories(),
        "profile": {
            "id": target_id,
            "username": uname,
            "display_name": uname,
            "bio": row.try_get::<Option<String>, _>("bio").ok().flatten(),
            "profile_color": row.try_get::<Option<String>, _>("profile_color").ok().flatten().unwrap_or_else(|| "#3db4f2".into()),
            "background_crop": row.try_get::<Option<Value>, _>("background_crop").ok().flatten(),
            "background_url": Value::Null,
            "has_avatar": row.try_get("has_avatar").unwrap_or(false),
            "owner": owner,
            "following": following,
            "follows_you": follows_you,
            "combine_lists": combine_lists,
        },
        "owner": owner,
        "following": following,
        "follows_you": follows_you,
        "combine_lists": combine_lists,
        "domain": "game",
        "section": "overview",
        "status": "ready",
        "generation": row.try_get::<Option<i64>, _>("generation").ok().flatten(),
        "computed_at": row.try_get::<Option<String>, _>("computed_iso").ok().flatten(),
        "refreshing": row.try_get::<Option<bool>, _>("refreshing").ok().flatten().unwrap_or(false),
        "data": overview_data,
        "rankings": Value::Null,
        "page": 1,
        "total": Value::Null,
        "has_more": false,
        "retry_after": row.try_get::<Option<i32>, _>("retry_after").ok().flatten().unwrap_or(3),
    }))
}

pub async fn try_direct_game_statistics(
    pool: &PgPool,
    path: &str,
    query: Option<&str>,
    viewer_id: i64,
    can_access_games: bool,
) -> Option<Vec<u8>> {
    let rest = path.strip_prefix("/api/proxy/tracking/games/users/")?;
    let raw_username = rest.strip_suffix("/statistics")?;
    let username = decode_segment(raw_username)?;
    let mut section = "overview".to_string();
    if let Some(q) = query {
        for (k, v) in url::form_urlencoded::parse(q.as_bytes()) {
            match k.as_ref() {
                "section" => section = v.into_owned(),
                "sort" if v == "count" => {}
                "page" if v == "1" => {}
                "include_sorts" if v == "false" || v == "0" => {}
                _ => return None,
            }
        }
    }
    let val = direct_game_statistics_value(pool, &username, &section, viewer_id, can_access_games)
        .await?;
    serde_json::to_vec(&val).ok()
}

/// Serve `GET /api/proxy/tracking/title/{media_id}/social` directly when there are
/// no `tracking_activity` rows for the viewer or followed friends on that title.
pub async fn try_direct_title_social(pool: &PgPool, path: &str, viewer_id: i64) -> Option<Vec<u8>> {
    let rest = path.strip_prefix("/api/proxy/tracking/title/")?;
    let id_str = rest.strip_suffix("/social")?;
    let media_id: i64 = id_str.parse().ok()?;

    let meta_row = sqlx::query(
        r#"
        SELECT
            m.media_type::text AS media_type,
            COALESCE(m.is_anime, false) AS is_anime,
            COALESCE(g.show_anime, false) AS show_anime,
            EXISTS(
                SELECT 1 FROM tracking_activity ta
                WHERE ta.media_id = m.id
                  AND (
                      ta.user_id = $2
                      OR ta.user_id IN (SELECT following_id FROM follows WHERE follower_id = $2)
                  )
            ) AS has_activity,
            EXISTS(
                SELECT 1 FROM activity_cards ac
                WHERE ac.subject_id = m.id
                  AND ac.kind = m.media_type::text
                  AND (
                      ac.author_id = $2
                      OR ac.author_id IN (SELECT following_id FROM follows WHERE follower_id = $2)
                  )
            ) AS has_cards
        FROM media m
        LEFT JOIN global_settings g ON g.id = 1
        WHERE m.id = $1 AND m.media_type IN ('movie', 'series')
        "#,
    )
    .bind(media_id)
    .bind(viewer_id)
    .fetch_optional(pool)
    .await
    .ok()??;

    let is_anime: bool = meta_row.try_get("is_anime").unwrap_or(false);
    let show_anime: bool = meta_row.try_get("show_anime").unwrap_or(false);
    if is_anime && !show_anime {
        return None;
    }
    let has_activity: bool = meta_row.try_get("has_activity").unwrap_or(true);
    let has_cards: bool = meta_row.try_get("has_cards").unwrap_or(true);
    if has_activity || has_cards {
        return None;
    }
    let media_type: String = meta_row.try_get("media_type").ok()?;

    let rows = sqlx::query(
        r#"
        SELECT
            u.id::bigint AS uid,
            u.username AS username,
            COALESCE(p.display_name, u.username) AS display_name,
            (p.avatar_path IS NOT NULL) AS has_avatar,
            te.status AS status,
            te.rating_mode AS rating_mode,
            te.manual_score::double precision AS manual_score,
            te.season_scores AS season_scores
        FROM tracked_entries te
        JOIN users u ON u.id = te.user_id
        LEFT JOIN user_profiles p ON p.user_id = u.id
        WHERE te.media_id = $1
          AND (
              u.id = $2
              OR (
                  p.privacy_level = 'public'
                  AND u.id IN (SELECT following_id FROM follows WHERE follower_id = $2)
              )
          )
        "#,
    )
    .bind(media_id)
    .bind(viewer_id)
    .fetch_all(pool)
    .await
    .ok()?;

    let status_rank = |s: &str| match s {
        "completed" => 0,
        "watching" => 1,
        "paused" => 2,
        "dropped" => 3,
        "planning" => 4,
        _ => 5,
    };

    let mut people_items: Vec<(usize, bool, i64, bool, String, Value)> =
        Vec::with_capacity(rows.len());
    for r in rows {
        let uid: i64 = r.try_get("uid").ok()?;
        let uname: String = r.try_get("username").ok()?;
        let dname: String = r.try_get("display_name").unwrap_or_else(|_| uname.clone());
        let has_avatar: bool = r.try_get("has_avatar").unwrap_or(false);
        let status: String = r.try_get("status").ok()?;
        let rating_mode: String = r
            .try_get::<Option<String>, _>("rating_mode")
            .ok()
            .flatten()
            .unwrap_or_else(|| "manual".into());
        let manual_score: Option<f64> = r.try_get("manual_score").ok().flatten();
        let season_scores: Value = r
            .try_get::<Option<Value>, _>("season_scores")
            .ok()
            .flatten()
            .unwrap_or_else(|| json!({}));
        let score = overlay::effective_score(&rating_mode, manual_score, &season_scores);
        let is_self = uid == viewer_id;
        let sort_score = score.map(|s| -(s * 100.0).round() as i64).unwrap_or(0);
        let val = json!({
            "id": uid,
            "username": uname,
            "display_name": dname,
            "has_avatar": has_avatar,
            "status": status,
            "score": score.map(Value::from).unwrap_or(Value::Null),
            "self": is_self,
        });
        people_items.push((
            status_rank(&status),
            score.is_none(),
            sort_score,
            !is_self,
            dname.to_lowercase(),
            val,
        ));
    }
    people_items.sort_by(|a, b| (a.0, a.1, a.2, a.3, &a.4).cmp(&(b.0, b.1, b.2, b.3, &b.4)));
    let people: Vec<Value> = people_items.into_iter().map(|x| x.5).collect();

    serde_json::to_vec(&json!({
        "type": media_type,
        "people": people,
        "activities": [],
        "following_activities": [],
    }))
    .ok()
}

/// Serve `GET /api/proxy/tracking/home/activity` directly when followed users have zero
/// recent `activity_cards`, `tracking_activity`, or `game_activity` rows.
pub async fn try_direct_home_activity(
    pool: &PgPool,
    viewer_id: i64,
    query: Option<&str>,
) -> Option<Vec<u8>> {
    let mut screen = true;
    let mut games = true;
    if let Some(q) = query {
        for (k, v) in url::form_urlencoded::parse(q.as_bytes()) {
            match k.as_ref() {
                "screen" => screen = v != "false" && v != "0",
                "games" => games = v != "false" && v != "0",
                _ => return None,
            }
        }
    }
    let row = sqlx::query(
        r#"
        SELECT
            EXISTS(
                SELECT 1 FROM activity_cards ac
                JOIN follows f ON f.following_id = ac.author_id
                JOIN user_profiles p ON p.user_id = ac.author_id AND p.privacy_level = 'public'
                WHERE f.follower_id = $1
            ) AS has_cards,
            ($2 AND EXISTS(
                SELECT 1 FROM tracking_activity ta
                JOIN follows f ON f.following_id = ta.user_id
                JOIN user_profiles p ON p.user_id = ta.user_id AND p.privacy_level = 'public'
                WHERE f.follower_id = $1
            )) AS has_screen,
            ($3 AND EXISTS(
                SELECT 1 FROM game_activity ga
                JOIN follows f ON f.following_id = ga.user_id
                JOIN user_profiles p ON p.user_id = ga.user_id AND p.privacy_level = 'public'
                WHERE f.follower_id = $1
            )) AS has_games
        "#,
    )
    .bind(viewer_id)
    .bind(screen)
    .bind(games)
    .fetch_one(pool)
    .await
    .ok()?;
    let has_cards: bool = row.try_get("has_cards").unwrap_or(true);
    let has_screen: bool = row.try_get("has_screen").unwrap_or(true);
    let has_games: bool = row.try_get("has_games").unwrap_or(true);
    if has_cards || has_screen || has_games {
        return None;
    }
    serde_json::to_vec(&json!({
        "results": [],
        "unavailable": [],
    }))
    .ok()
}

/// Serve `GET /api/proxy/tracking/profile/{username}/stats/summary` directly from PostgreSQL,
/// matching `core/tracking_services/profile.py:profile_stats`.
pub async fn try_direct_profile_stats_summary(
    pool: &PgPool,
    path: &str,
    query: Option<&str>,
    viewer_id: Option<i64>,
) -> Option<Vec<u8>> {
    let rest = path.strip_prefix("/api/proxy/tracking/profile/")?;
    let raw_username = rest.strip_suffix("/stats/summary")?;
    let username = decode_segment(raw_username)?;
    let mut media_type = "all".to_string();
    let mut year: Option<i32> = None;
    if let Some(q) = query {
        for (k, v) in url::form_urlencoded::parse(q.as_bytes()) {
            match k.as_ref() {
                "media_type" => {
                    if !matches!(v.as_ref(), "all" | "movie" | "series") {
                        return None;
                    }
                    media_type = v.into_owned();
                }
                "year" if !v.is_empty() => {
                    year = Some(v.parse().ok()?);
                }
                _ => return None,
            }
        }
    }
    let vid = viewer_id.unwrap_or(-1);
    let header_row = sqlx::query(
        r#"
        SELECT
            u.id::bigint AS id,
            u.username AS username,
            (p.privacy_level = 'public') AS is_public,
            p.bio AS bio,
            p.profile_color AS profile_color,
            (p.avatar_path IS NOT NULL) AS has_avatar,
            p.background_url AS background_url,
            COALESCE(g.enable_logged_out_navigation, false) AS guest_access,
            COALESCE(g.show_anime, false) AS show_anime,
            EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = $2 AND f.following_id = u.id) AS following,
            EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = u.id AND f.following_id = $2) AS follows_you,
            (SELECT tp.combine_lists FROM tracking_preferences tp WHERE tp.user_id = u.id LIMIT 1) AS combine_lists
        FROM users u
        LEFT JOIN user_profiles p ON p.user_id = u.id
        LEFT JOIN global_settings g ON g.id = 1
        WHERE u.username = $1
        "#,
    )
    .bind(&username)
    .bind(vid)
    .fetch_optional(pool)
    .await
    .ok()??;

    let target_id: i64 = header_row.try_get("id").ok()?;
    let owner = viewer_id == Some(target_id);
    let is_public: bool = header_row
        .try_get::<Option<bool>, _>("is_public")
        .ok()
        .flatten()
        .unwrap_or(false);
    if !owner && !is_public {
        return None;
    }
    let guest_access: bool = header_row.try_get("guest_access").unwrap_or(false);
    if viewer_id.is_none() && !guest_access {
        return None;
    }
    let background_url: Option<String> = header_row.try_get("background_url").ok().flatten();
    if background_url.is_some() {
        return None;
    }
    let show_anime: bool = header_row.try_get("show_anime").unwrap_or(false);

    let entry_rows = sqlx::query(
        r#"
        SELECT
            te.status AS status,
            te.rating_mode AS rating_mode,
            te.manual_score::double precision AS manual_score,
            te.season_scores AS season_scores,
            m.id::bigint AS media_id,
            m.media_type::text AS media_type,
            m.tmdb_id::bigint AS tmdb_id,
            m.tvdb_id::bigint AS tvdb_id,
            COALESCE(m.is_anime, false) AS is_anime,
            m.tmdb_data -> 'genres' AS genres
        FROM tracked_entries te
        JOIN media m ON m.id = te.media_id
        WHERE te.user_id = $1
          AND m.media_type IN ('movie', 'series')
          AND ($2 = 'all' OR m.media_type::text = $2)
        "#,
    )
    .bind(target_id)
    .bind(&media_type)
    .fetch_all(pool)
    .await
    .ok()?;

    let mut statuses: HashMap<String, i64> = HashMap::from([
        ("planning".into(), 0),
        ("watching".into(), 0),
        ("paused".into(), 0),
        ("dropped".into(), 0),
        ("completed".into(), 0),
        ("plan_to_watch".into(), 0),
    ]);
    let mut total_entries: i64 = 0;
    let mut scores: Vec<f64> = Vec::new();
    let mut genres: HashMap<String, i64> = HashMap::new();
    let mut excluded_movies: Vec<i64> = Vec::new();
    let mut planning_tmdbs: Vec<i64> = Vec::new();
    let mut planning_tvdbs: Vec<i64> = Vec::new();

    for r in entry_rows {
        let is_anime: bool = r.try_get("is_anime").unwrap_or(false);
        if !show_anime && is_anime {
            continue;
        }
        let st: String = r.try_get("status").ok()?;
        let mt: String = r.try_get("media_type").ok()?;
        let mid: i64 = r.try_get("media_id").ok()?;
        if st == "planning" {
            if mt == "movie" {
                excluded_movies.push(mid);
            } else {
                if let Some(tid) = r.try_get::<Option<i64>, _>("tmdb_id").ok().flatten() {
                    planning_tmdbs.push(tid);
                }
                if let Some(vid_tv) = r.try_get::<Option<i64>, _>("tvdb_id").ok().flatten() {
                    planning_tvdbs.push(vid_tv);
                }
            }
            continue;
        }
        total_entries += 1;
        *statuses.entry(st).or_insert(0) += 1;
        let rating_mode: String = r
            .try_get::<Option<String>, _>("rating_mode")
            .ok()
            .flatten()
            .unwrap_or_else(|| "manual".into());
        let manual_score: Option<f64> = r.try_get("manual_score").ok().flatten();
        let season_scores: Value = r
            .try_get::<Option<Value>, _>("season_scores")
            .ok()
            .flatten()
            .unwrap_or_else(|| json!({}));
        if let Some(sc) = overlay::effective_score(&rating_mode, manual_score, &season_scores) {
            if sc > 0.0 {
                scores.push(sc);
            }
        }
        if let Some(Value::Array(gs)) = r.try_get::<Option<Value>, _>("genres").ok().flatten() {
            for g in gs {
                let name = g
                    .as_str()
                    .or_else(|| g.get("name").and_then(|v| v.as_str()));
                if let Some(n) = name {
                    *genres.entry(n.to_string()).or_insert(0) += 1;
                }
            }
        }
    }

    let agg_row = sqlx::query(
        r#"
        WITH excluded_shows AS (
            SELECT id FROM shows
            WHERE (cardinality($5::bigint[]) > 0 AND tmdb_id = ANY($5::bigint[]))
               OR (cardinality($6::bigint[]) > 0 AND tvdb_id = ANY($6::bigint[]))
        ),
        filtered AS (
            SELECT
                m.id AS mid,
                m.media_type::text AS mtype,
                m.show_id AS show_id,
                m.season_number AS season_number,
                COALESCE(m.runtime, 0)::bigint AS runtime,
                GREATEST(COALESCE(we.play_count, 1), 1)::bigint AS plays,
                we.watched_at AS watched_at
            FROM watch_events we
            JOIN media m ON m.id = we.media_id
            WHERE we.user_id = $1
              AND we.completed IS TRUE
              AND m.media_type IN ('movie', 'episode')
              AND ($2 = 'all' OR ($2 = 'movie' AND m.media_type = 'movie') OR ($2 = 'series' AND m.media_type = 'episode'))
              AND ($3::int IS NULL OR (we.watched_at IS NOT NULL AND EXTRACT(YEAR FROM we.watched_at)::int = $3))
              AND NOT (m.media_type = 'movie' AND m.id = ANY($4::bigint[]))
              AND NOT (m.media_type = 'episode' AND m.show_id IN (SELECT id FROM excluded_shows))
        )
        SELECT
            COUNT(DISTINCT CASE WHEN mtype = 'movie' THEN mid END)::bigint AS movies,
            COUNT(DISTINCT CASE WHEN mtype = 'episode' THEN mid END)::bigint AS episodes,
            COUNT(DISTINCT CASE WHEN mtype = 'episode' THEN show_id END)::bigint AS shows,
            COUNT(DISTINCT CASE WHEN mtype = 'episode' AND show_id IS NOT NULL AND season_number > 0
                THEN show_id::text || ':' || COALESCE(season_number, 0)::text END)::bigint AS seasons,
            COALESCE(SUM(plays), 0)::bigint AS plays,
            COALESCE(SUM(CASE WHEN watched_at IS NOT NULL THEN runtime * plays ELSE 0 END), 0)::bigint AS minutes,
            (
                SELECT COALESCE(jsonb_agg(jsonb_build_object(
                    'month', sub.month,
                    'movies', sub.movies,
                    'episodes', sub.episodes
                ) ORDER BY sub.month), '[]'::jsonb)
                FROM (
                    SELECT
                        to_char(watched_at, 'YYYY-MM') AS month,
                        COALESCE(SUM(CASE WHEN mtype = 'movie' THEN plays ELSE 0 END), 0)::bigint AS movies,
                        COALESCE(SUM(CASE WHEN mtype = 'episode' THEN plays ELSE 0 END), 0)::bigint AS episodes
                    FROM filtered
                    WHERE watched_at IS NOT NULL
                    GROUP BY to_char(watched_at, 'YYYY-MM')
                ) sub
            ) AS activity
        FROM filtered
        "#,
    )
    .bind(target_id)
    .bind(&media_type)
    .bind(year)
    .bind(&excluded_movies)
    .bind(&planning_tmdbs)
    .bind(&planning_tvdbs)
    .fetch_one(pool)
    .await
    .ok()?;

    let movies: i64 = agg_row.try_get("movies").unwrap_or(0);
    let episodes: i64 = agg_row.try_get("episodes").unwrap_or(0);
    let shows: i64 = agg_row.try_get("shows").unwrap_or(0);
    let seasons: i64 = agg_row.try_get("seasons").unwrap_or(0);
    let plays: i64 = agg_row.try_get("plays").unwrap_or(0);
    let minutes: i64 = agg_row.try_get("minutes").unwrap_or(0);
    let activity: Value = agg_row
        .try_get::<Option<Value>, _>("activity")
        .ok()
        .flatten()
        .unwrap_or_else(|| Value::Array(Vec::new()));

    let mut dist_counts = [0i64; 101];
    for &sc in &scores {
        let bucket = (sc * 10.0).round() as i64;
        if (1..=100).contains(&bucket) {
            dist_counts[bucket as usize] += 1;
        }
    }
    let distribution: Vec<Value> = (1..=100)
        .map(|i| json!({"score": (i as f64) / 10.0, "count": dist_counts[i]}))
        .collect();
    let avg_score = if scores.is_empty() {
        Value::Null
    } else {
        let avg = scores.iter().sum::<f64>() / (scores.len() as f64);
        Value::from((avg * 10.0).round() / 10.0)
    };
    let mut genre_list: Vec<(String, i64)> = genres.into_iter().collect();
    genre_list.sort_by(|a, b| (-a.1, &a.0).cmp(&(-b.1, &b.0)));
    let genre_json: Vec<Value> = genre_list
        .into_iter()
        .map(|(g, c)| json!({"genre": g, "count": c}))
        .collect();

    let uname: String = header_row.try_get("username").ok()?;
    serde_json::to_vec(&json!({
        "profile": {
            "id": target_id,
            "username": uname,
            "display_name": uname,
            "bio": header_row.try_get::<Option<String>, _>("bio").ok().flatten(),
            "profile_color": header_row.try_get::<Option<String>, _>("profile_color").ok().flatten().unwrap_or_else(|| "#3db4f2".into()),
            "has_avatar": header_row.try_get("has_avatar").unwrap_or(false),
            "background_url": Value::Null,
        },
        "owner": owner,
        "following": header_row.try_get("following").unwrap_or(false),
        "follows_you": header_row.try_get("follows_you").unwrap_or(false),
        "combine_lists": header_row.try_get::<Option<bool>, _>("combine_lists").ok().flatten().unwrap_or(true),
        "media_type": media_type,
        "year": year,
        "current": {
            "total": total_entries,
            "statuses": statuses,
        },
        "viewing": {
            "unique_titles": movies + shows,
            "unique_movies": movies,
            "unique_episodes": episodes,
            "unique_seasons": seasons,
            "repeat_views": (plays - movies - episodes).max(0),
            "estimated_watch_minutes": minutes,
        },
        "scores": {
            "average": avg_score,
            "rated": scores.len(),
            "distribution": distribution,
        },
        "genres": genre_json,
        "activity": activity,
    }))
    .ok()
}

/// Serve `GET /api/proxy/tracking/people/{username}/overview` directly from PostgreSQL
/// when the profile's prepared `profile_overview:summary` and `profile_favorites` documents
/// exist (or when activity is empty and live summaries are lightweight).
pub async fn direct_people_overview_value(
    pool: &PgPool,
    username: &str,
    viewer_id: Option<i64>,
    can_access_games: bool,
    show_screen: bool,
    show_games: bool,
) -> Option<Value> {
    let vid = viewer_id.unwrap_or(-1);
    let row = sqlx::query(
        r#"
        SELECT
            u.id::bigint AS id,
            u.username AS username,
            (p.privacy_level = 'public') AS is_public,
            p.bio AS bio,
            p.profile_color AS profile_color,
            (p.avatar_path IS NOT NULL) AS has_avatar,
            p.background_url AS background_url,
            p.background_crop AS background_crop,
            COALESCE(g.enable_logged_out_navigation, false) AS guest_access,
            COALESCE(g.show_anime, false) AS show_anime,
            EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = $2 AND f.following_id = u.id) AS following,
            EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = u.id AND f.following_id = $2) AS follows_you,
            (SELECT tp.combine_lists FROM tracking_preferences tp WHERE tp.user_id = u.id LIMIT 1) AS combine_lists,
            EXISTS(SELECT 1 FROM activity_cards ac WHERE ac.author_id = u.id) AS has_cards,
            EXISTS(SELECT 1 FROM tracking_activity ta WHERE ta.user_id = u.id) AS has_screen_act,
            EXISTS(SELECT 1 FROM game_activity ga WHERE ga.user_id = u.id) AS has_game_act,
            (
                SELECT jsonb_object_agg(d.namespace || ':' || d.variant, d.payload)
                FROM read_model_documents d
                WHERE d.identity = u.id::text
                  AND NOT d.deleted AND NOT d.stale
                  AND (
                      (d.namespace = 'profile_overview' AND d.variant = 'summary' AND d.schema_version = 2)
                      OR (d.namespace = 'profile_favorites' AND d.variant IN ('screen', 'game') AND d.schema_version = 6)
                  )
            ) AS docs
        FROM users u
        LEFT JOIN user_profiles p ON p.user_id = u.id
        LEFT JOIN global_settings g ON g.id = 1
        WHERE u.username = $1
        "#,
    )
    .bind(username)
    .bind(vid)
    .fetch_optional(pool)
    .await
    .ok()??;

    let target_id: i64 = row.try_get("id").ok()?;
    let owner = viewer_id == Some(target_id);
    let is_public: bool = row
        .try_get::<Option<bool>, _>("is_public")
        .ok()
        .flatten()
        .unwrap_or(false);
    if !owner && !is_public {
        return None;
    }
    let guest_access: bool = row.try_get("guest_access").unwrap_or(false);
    if viewer_id.is_none() && !guest_access {
        return None;
    }
    let background_url: Option<String> = row.try_get("background_url").ok().flatten();
    if background_url.is_some() {
        return None;
    }
    let has_cards: bool = row.try_get("has_cards").unwrap_or(true);
    let has_screen_act: bool = row.try_get("has_screen_act").unwrap_or(true);
    let has_game_act: bool = row.try_get("has_game_act").unwrap_or(true);
    if has_cards || has_screen_act || has_game_act {
        return None;
    }
    let docs = row.try_get::<Option<Value>, _>("docs").ok().flatten();
    let show_anime: bool = row.try_get("show_anime").unwrap_or(false);
    let screen_visible = show_screen || !owner;
    let games_visible = can_access_games && (show_games || !owner);

    let summaries = if let Some(s) = docs
        .as_ref()
        .and_then(|d| d.get("profile_overview:summary"))
        .and_then(|sd| sd.get(if show_anime { "visible" } else { "filtered" }))
    {
        s.clone()
    } else {
        // Compute live summaries directly in PostgreSQL for brand-new cold accounts
        // so they never stall Python on first visit.
        let screen_rows = sqlx::query(
            r#"
            SELECT
                m.media_type::text AS media_type,
                COALESCE(m.is_anime, false) AS is_anime,
                te.status AS status,
                te.rating_mode AS rating_mode,
                te.manual_score::double precision AS manual_score,
                te.season_scores AS season_scores,
                m.tmdb_data -> 'genres' AS genres
            FROM tracked_entries te
            JOIN media m ON m.id = te.media_id
            WHERE te.user_id = $1 AND m.media_type IN ('movie', 'series')
            "#,
        )
        .bind(target_id)
        .fetch_all(pool)
        .await
        .ok()?;

        let mut mv_total = 0i64;
        let mut mv_scores: Vec<f64> = Vec::new();
        let mut mv_genres: HashMap<String, i64> = HashMap::new();
        let mut sr_total = 0i64;
        let mut sr_scores: Vec<f64> = Vec::new();
        let mut sr_genres: HashMap<String, i64> = HashMap::new();

        for r in screen_rows {
            let is_anime: bool = r.try_get("is_anime").unwrap_or(false);
            if !show_anime && is_anime {
                continue;
            }
            let st: String = r.try_get("status").unwrap_or_default();
            if st == "planning" {
                continue;
            }
            let mt: String = r.try_get("media_type").unwrap_or_default();
            let rating_mode: String = r
                .try_get::<Option<String>, _>("rating_mode")
                .ok()
                .flatten()
                .unwrap_or_else(|| "manual".into());
            let manual_score: Option<f64> = r.try_get("manual_score").ok().flatten();
            let season_scores: Value = r
                .try_get::<Option<Value>, _>("season_scores")
                .ok()
                .flatten()
                .unwrap_or_else(|| json!({}));
            let eff = overlay::effective_score(&rating_mode, manual_score, &season_scores)
                .filter(|&x| x > 0.0);
            let gs = r.try_get::<Option<Value>, _>("genres").ok().flatten();
            let (total_ref, scores_ref, genres_ref) = if mt == "movie" {
                (&mut mv_total, &mut mv_scores, &mut mv_genres)
            } else {
                (&mut sr_total, &mut sr_scores, &mut sr_genres)
            };
            *total_ref += 1;
            if let Some(sc) = eff {
                scores_ref.push(sc);
            }
            if let Some(Value::Array(arr)) = gs {
                for g in arr {
                    if let Some(n) = g
                        .as_str()
                        .or_else(|| g.get("name").and_then(|v| v.as_str()))
                    {
                        *genres_ref.entry(n.to_string()).or_insert(0) += 1;
                    }
                }
            }
        }

        let watch_row = sqlx::query(
            r#"
            SELECT
                COALESCE(SUM(CASE WHEN m.media_type = 'movie' THEN COALESCE(m.runtime, 0) * GREATEST(COALESCE(we.play_count, 1), 1) ELSE 0 END), 0)::bigint AS mv_mins,
                COALESCE(SUM(CASE WHEN m.media_type = 'episode' THEN COALESCE(m.runtime, 0) * GREATEST(COALESCE(we.play_count, 1), 1) ELSE 0 END), 0)::bigint AS sr_mins
            FROM watch_events we
            JOIN media m ON m.id = we.media_id
            WHERE we.user_id = $1 AND we.completed IS TRUE AND we.watched_at IS NOT NULL
              AND m.media_type IN ('movie', 'episode')
            "#,
        )
        .bind(target_id)
        .fetch_one(pool)
        .await
        .ok()?;
        let mv_mins: i64 = watch_row.try_get("mv_mins").unwrap_or(0);
        let sr_mins: i64 = watch_row.try_get("sr_mins").unwrap_or(0);

        let game_rows = sqlx::query(
            r#"
            SELECT
                ge.status AS status,
                ge.score::double precision AS score,
                COALESCE(ge.total_seconds, ge.completion_seconds, 0)::bigint AS secs,
                ce.attributes -> 'genres' AS genres
            FROM game_entries ge
            JOIN catalogue_entities ce ON ce.id = ge.work_id AND ce.kind = 'game'
            WHERE ge.user_id = $1
            "#,
        )
        .bind(target_id)
        .fetch_all(pool)
        .await
        .ok()?;
        let mut gm_total = 0i64;
        let mut gm_scores: Vec<f64> = Vec::new();
        let mut gm_secs = 0i64;
        let mut gm_genres: HashMap<String, i64> = HashMap::new();
        for r in game_rows {
            let st: String = r.try_get("status").unwrap_or_default();
            if st == "planning" {
                continue;
            }
            gm_total += 1;
            gm_secs += r.try_get::<i64, _>("secs").unwrap_or(0);
            if let Some(sc) = r.try_get::<Option<f64>, _>("score").ok().flatten() {
                if sc > 0.0 {
                    gm_scores.push(sc);
                }
            }
            if let Some(Value::Array(arr)) = r.try_get::<Option<Value>, _>("genres").ok().flatten()
            {
                for g in arr {
                    if let Some(n) = g
                        .as_str()
                        .or_else(|| g.get("name").and_then(|v| v.as_str()))
                    {
                        *gm_genres.entry(n.to_string()).or_insert(0) += 1;
                    }
                }
            }
        }

        let fmt_summary =
            |total: i64, scores: &[f64], mins: Value, genres: HashMap<String, i64>| {
                let avg = if scores.is_empty() {
                    Value::Null
                } else {
                    let a = scores.iter().sum::<f64>() / (scores.len() as f64);
                    Value::from((a * 10.0).round() / 10.0)
                };
                let mut gl: Vec<(String, i64)> = genres.into_iter().collect();
                gl.sort_by(|a, b| (-a.1, &a.0).cmp(&(-b.1, &b.0)));
                let gj: Vec<Value> = gl
                    .into_iter()
                    .take(8)
                    .map(|(g, c)| json!({"genre": g, "count": c}))
                    .collect();
                json!({
                    "current": {"total": total},
                    "viewing": {"estimated_watch_minutes": mins},
                    "scores": {"average": avg},
                    "genres": gj,
                })
            };

        json!({
            "movie": fmt_summary(mv_total, &mv_scores, Value::from(mv_mins), mv_genres),
            "series": fmt_summary(sr_total, &sr_scores, Value::from(sr_mins), sr_genres),
            "game": fmt_summary(gm_total, &gm_scores, Value::from(((gm_secs as f64) / 60.0).round()), gm_genres),
        })
    };

    let screen_favorites = if screen_visible {
        if let Some(cards) = docs
            .as_ref()
            .and_then(|d| d.get("profile_favorites:screen"))
            .and_then(|fd| fd.get("cards"))
            .and_then(|c| c.as_array())
        {
            let filtered: Vec<Value> = cards
                .iter()
                .filter_map(|c| {
                    let mut m = c.as_object()?.clone();
                    let is_anime = m.remove("anime").and_then(|v| v.as_bool()).unwrap_or(false);
                    if !show_anime && is_anime {
                        return None;
                    }
                    Some(Value::Object(m))
                })
                .collect();
            Value::Array(filtered)
        } else {
            let fav_rows = sqlx::query(
                r#"
                SELECT
                    m.id::bigint AS id,
                    m.media_type::text AS media_type,
                    m.title AS title,
                    COALESCE(
                        CASE WHEN (m.tmdb_data -> '_anylist_images' ->> 'version')::int = 6
                             THEN m.tmdb_data -> '_anylist_images' ->> 'primary_poster'
                             ELSE NULL END,
                        m.poster_path
                    ) AS poster,
                    COALESCE(m.is_anime, false) AS is_anime
                FROM (
                    SELECT media_id FROM media_favorites WHERE user_id = $1
                    UNION
                    SELECT media_id FROM tracked_entries WHERE user_id = $1 AND favorite IS TRUE
                ) fav
                JOIN media m ON m.id = fav.media_id
                ORDER BY m.id
                "#,
            )
            .bind(target_id)
            .fetch_all(pool)
            .await
            .ok()?;
            let mut out = Vec::new();
            for r in fav_rows {
                let is_anime: bool = r.try_get("is_anime").unwrap_or(false);
                if !show_anime && is_anime {
                    continue;
                }
                out.push(json!({
                    "id": r.try_get::<i64, _>("id").ok()?,
                    "type": r.try_get::<String, _>("media_type").ok()?,
                    "title": r.try_get::<String, _>("title").ok()?,
                    "poster": r.try_get::<Option<String>, _>("poster").ok().flatten(),
                }));
            }
            Value::Array(out)
        }
    } else {
        Value::Array(Vec::new())
    };

    let game_favorites = if games_visible {
        if let Some(cards) = docs
            .as_ref()
            .and_then(|d| d.get("profile_favorites:game"))
            .and_then(|fd| fd.get("cards"))
            .and_then(|c| c.as_array())
        {
            Value::Array(cards.iter().take(8).cloned().collect())
        } else {
            let gf_rows = sqlx::query(
                r#"
                SELECT ce.id::bigint AS id, ce.name AS title, ce.image_url AS poster
                FROM game_favorites gf
                JOIN catalogue_entities ce ON ce.id = gf.work_id AND ce.kind = 'game'
                WHERE gf.user_id = $1
                ORDER BY gf.position ASC NULLS LAST, gf.work_id ASC
                LIMIT 8
                "#,
            )
            .bind(target_id)
            .fetch_all(pool)
            .await
            .ok()?;
            let out: Vec<Value> = gf_rows
                .into_iter()
                .filter_map(|r| {
                    Some(json!({
                        "id": r.try_get::<i64, _>("id").ok()?,
                        "type": "game",
                        "title": r.try_get::<String, _>("title").ok()?,
                        "poster": r.try_get::<Option<String>, _>("poster").ok().flatten(),
                    }))
                })
                .collect();
            Value::Array(out)
        }
    } else {
        Value::Array(Vec::new())
    };

    let uname: String = row.try_get("username").ok()?;
    Some(json!({
        "profile": {
            "id": target_id,
            "username": uname,
            "display_name": uname,
            "bio": row.try_get::<Option<String>, _>("bio").ok().flatten(),
            "profile_color": row.try_get::<Option<String>, _>("profile_color").ok().flatten().unwrap_or_else(|| "#3db4f2".into()),
            "background_crop": row.try_get::<Option<Value>, _>("background_crop").ok().flatten(),
            "background_url": Value::Null,
            "has_avatar": row.try_get("has_avatar").unwrap_or(false),
            "owner": owner,
            "following": row.try_get("following").unwrap_or(false),
            "follows_you": row.try_get("follows_you").unwrap_or(false),
            "combine_lists": row.try_get::<Option<bool>, _>("combine_lists").ok().flatten().unwrap_or(true),
        },
        "summaries": summaries,
        "screen_favorites": screen_favorites,
        "game_favorites": game_favorites,
        "screen_activity": [],
        "game_activity": [],
    }))
}

pub async fn try_direct_people_overview(
    pool: &PgPool,
    path: &str,
    query: Option<&str>,
    viewer_id: Option<i64>,
    can_access_games: bool,
) -> Option<Vec<u8>> {
    let rest = path.strip_prefix("/api/proxy/tracking/people/")?;
    let raw_username = rest.strip_suffix("/overview")?;
    let username = decode_segment(raw_username)?;
    let mut show_screen = true;
    let mut show_games = true;
    if let Some(q) = query {
        for (k, v) in url::form_urlencoded::parse(q.as_bytes()) {
            match k.as_ref() {
                "show_screen" => show_screen = v != "false" && v != "0",
                "show_games" => show_games = v != "false" && v != "0",
                _ => return None,
            }
        }
    }
    let val = direct_people_overview_value(
        pool,
        &username,
        viewer_id,
        can_access_games,
        show_screen,
        show_games,
    )
    .await?;
    serde_json::to_vec(&val).ok()
}

/// Core `/auth/page-context` base builder in Rust `sqlx` matching `core/auth_services/page_context.py`.
/// Returns `(base_context_map, user_username, can_access_games)` or `None` to fall back to Python.
#[allow(clippy::too_many_arguments)]
async fn build_page_context_base(
    pool: &PgPool,
    user_id: i64,
    session_version: i32,
    include_notifications: bool,
    include_library_availability: bool,
    library_profile: Option<&str>,
    reuse_viewer: bool,
    known_revision: Option<&str>,
) -> Option<(serde_json::Map<String, Value>, bool)> {
    if !reuse_viewer {
        // Legacy callers expect full settings schema (provider keys, etc.); let Python handle.
        return None;
    }
    let row = sqlx::query(
        r#"
        SELECT
            u.id::bigint AS id,
            u.email AS email,
            u.username AS username,
            u.role::text AS role,
            u.api_key AS api_key,
            u.is_admin AS is_admin,
            u.games_access AS games_access,
            u.totp_enabled AS totp_enabled,
            u.email_confirmed AS email_confirmed,
            (u.password_hash IS NOT NULL) AS has_password,
            to_char(u.created_at, 'YYYY-MM-DD"T"HH24:MI:SS.US') AS created_at,
            (us.user_id IS NOT NULL) AS has_settings,
            (us.preferences IS NOT NULL AND us.preferences <> '{}'::jsonb) AS has_custom_settings_prefs,
            us.blur_explicit AS blur_explicit,
            us.time_format_24h AS time_format_24h,
            (us.rpdb_api_key IS NOT NULL AND us.rpdb_api_key <> '') AS has_rpdb_key,
            us.radarr_customize_on_add AS radarr_customize_on_add,
            us.sonarr_customize_on_add AS sonarr_customize_on_add,
            (tp.user_id IS NOT NULL) AS has_tracking_prefs,
            (p.user_id IS NOT NULL) AS has_profile,
            p.background_crop AS background_crop,
            p.minimum_movie_runtime AS minimum_movie_runtime,
            p.excluded_categories AS excluded_categories,
            p.background_url AS background_url,
            p.bio AS bio,
            p.country AS country,
            p.streaming_services AS streaming_services,
            p.metadata_language AS metadata_language,
            p.privacy_level::text AS privacy_level,
            p.avatar_path AS avatar_path,
            p.profile_color AS profile_color,
            p.apply_site_wide AS apply_site_wide,
            CASE WHEN us.user_id IS NOT NULL THEN
                md5(concat_ws(':', 'viewer-context-v1', u.id, u.session_version,
                    COALESCE(us.xmin::text, '-'),
                    COALESCE(tp.xmin::text, '-'),
                    COALESCE(p.xmin::text, '-'),
                    COALESCE(g.xmin::text, '-')))
            ELSE NULL END AS viewer_revision,
            EXISTS(
                SELECT 1 FROM media_server_connections msc
                WHERE msc.user_id = u.id AND msc.type IN ('stremio', 'nuvio', 'jellyfin')
            ) AS has_lib,
            EXISTS(
                SELECT 1 FROM tracking_reviews sr
                WHERE sr.user_id = u.id
                  AND sr.dismissed_at IS NULL
                  AND sr.kind <> 'outbound_pending'
                  AND (
                      sr.state = 'pending' OR sr.state IS NULL
                      OR sr.created_at >= ((NOW() AT TIME ZONE 'UTC') - make_interval(days => COALESCE(tp.low_priority_retention_days, 7)))
                      OR (CASE
                            WHEN sr.kind IN ('initial_import','initial_cloud_import','conflict','cloud_conflict','rating_conflict','deletion_conflict','unmatched_import','library_conflict','watch_conflict','progress_conflict','resume_conflict') THEN 'high'
                            WHEN sr.kind = 'outbound_pending' THEN 'medium'
                            ELSE COALESCE(NULLIF(sr.priority, ''), 'low')
                          END) <> 'low'
                  )
                  AND (
                      COALESCE(tp.low_priority_notifications, true)
                      OR sr.state = 'pending'
                      OR (CASE
                            WHEN sr.kind IN ('initial_import','initial_cloud_import','conflict','cloud_conflict','rating_conflict','deletion_conflict','unmatched_import','library_conflict','watch_conflict','progress_conflict','resume_conflict') THEN 'high'
                            WHEN sr.kind = 'outbound_pending' THEN 'medium'
                            ELSE COALESCE(NULLIF(sr.priority, ''), 'low')
                          END) <> 'low'
                  )
            ) AS has_reviews,
            EXISTS(
                SELECT 1 FROM sync_jobs sj
                WHERE sj.user_id = u.id
                  AND sj.status = 'failed'::syncstatus
                  AND (sj.connection_id IS NOT NULL OR sj.source::text IN ('trakt', 'simkl', 'mdblist'))
            ) AS has_failures,
            EXISTS(
                SELECT 1 FROM netflix_import_sessions nis
                WHERE nis.user_id = u.id
                  AND nis.expires_at > (NOW() AT TIME ZONE 'UTC')
                  AND nis.status IN ('preparing', 'review', 'committing', 'failed')
            ) AS has_drafts
        FROM users u
        LEFT JOIN user_profiles p ON p.user_id = u.id
        LEFT JOIN user_settings us ON us.user_id = u.id
        LEFT JOIN tracking_preferences tp ON tp.user_id = u.id
        LEFT JOIN global_settings g ON g.id = 1
        WHERE u.id = $1 AND u.session_version = $2
        "#,
    )
    .bind(user_id)
    .bind(session_version)
    .fetch_optional(pool)
    .await
    .ok()??;

    let has_custom_settings_prefs: bool = row.try_get("has_custom_settings_prefs").unwrap_or(false);
    let has_tracking_prefs: bool = row.try_get("has_tracking_prefs").unwrap_or(false);
    let background_url: Option<String> = row.try_get("background_url").ok().flatten();
    if background_url.is_some() {
        return None;
    }
    if include_notifications {
        let has_reviews: bool = row.try_get("has_reviews").unwrap_or(true);
        let has_failures: bool = row.try_get("has_failures").unwrap_or(true);
        let has_drafts: bool = row.try_get("has_drafts").unwrap_or(true);
        if has_reviews || has_failures || has_drafts {
            return None;
        }
    }

    let viewer_revision: Option<String> = row.try_get("viewer_revision").ok().flatten();
    let revision_matches = viewer_revision.is_some()
        && known_revision.is_some()
        && viewer_revision.as_deref() == known_revision;

    // If we need to emit full preferences and the user has custom preference rows, defer to Python.
    if !revision_matches && (has_custom_settings_prefs || has_tracking_prefs) {
        return None;
    }

    let uname: String = row.try_get("username").ok()?;
    let is_admin: bool = row.try_get("is_admin").unwrap_or(false);
    let games_access: bool = row.try_get("games_access").unwrap_or(false);
    let can_access_games = is_admin || games_access;

    let user_val = json!({
        "email": row.try_get::<String, _>("email").ok()?,
        "username": uname,
        "role": row.try_get::<String, _>("role").ok()?,
        "id": user_id,
        "api_key": row.try_get::<String, _>("api_key").ok()?,
        "display_name": uname,
        "is_admin": is_admin,
        "can_access_games": can_access_games,
        "totp_enabled": row.try_get("totp_enabled").unwrap_or(false),
        "email_confirmed": row.try_get("email_confirmed").unwrap_or(true),
        "has_password": row.try_get("has_password").unwrap_or(true),
        "created_at": row.try_get::<String, _>("created_at").ok()?,
    });

    let (settings_val, prefs_val, profile_val) = if revision_matches {
        (Value::Null, Value::Null, Value::Null)
    } else {
        let has_settings: bool = row.try_get("has_settings").unwrap_or(false);
        let settings = if has_settings {
            json!({
                "blur_explicit": row.try_get::<Option<bool>, _>("blur_explicit").ok().flatten(),
                "time_format_24h": row.try_get::<Option<bool>, _>("time_format_24h").ok().flatten(),
                "has_rpdb_key": row.try_get("has_rpdb_key").unwrap_or(false),
                "radarr_customize_on_add": row.try_get::<Option<bool>, _>("radarr_customize_on_add").ok().flatten(),
                "sonarr_customize_on_add": row.try_get::<Option<bool>, _>("sonarr_customize_on_add").ok().flatten(),
            })
        } else {
            json!({
                "blur_explicit": Value::Null,
                "time_format_24h": Value::Null,
                "has_rpdb_key": false,
                "radarr_customize_on_add": Value::Null,
                "sonarr_customize_on_add": Value::Null,
            })
        };
        let avatar_path: Option<String> = row.try_get("avatar_path").ok().flatten();
        let avatar_url = avatar_path.map(|_| Value::String(format!("/profile/avatar/{user_id}")));
        let has_profile: bool = row.try_get("has_profile").unwrap_or(false);
        let profile = if has_profile {
            json!({
                "background_crop": row.try_get::<Option<Value>, _>("background_crop").ok().flatten(),
                "minimum_movie_runtime": row.try_get::<Option<i32>, _>("minimum_movie_runtime").ok().flatten().unwrap_or(30),
                "excluded_categories": row.try_get::<Option<Value>, _>("excluded_categories").ok().flatten().unwrap_or_else(|| json!([-36, 99, 10402, 10763, 10764, 10766, 10767, 10770])),
                "background_url": Value::Null,
                "bio": row.try_get::<Option<String>, _>("bio").ok().flatten(),
                "country": row.try_get::<Option<String>, _>("country").ok().flatten(),
                "streaming_services": row.try_get::<Option<Value>, _>("streaming_services").ok().flatten().unwrap_or_else(|| Value::Array(Vec::new())),
                "metadata_language": row.try_get::<Option<String>, _>("metadata_language").ok().flatten(),
                "privacy_level": row.try_get::<Option<String>, _>("privacy_level").ok().flatten().unwrap_or_else(|| "private".into()),
                "avatar_url": avatar_url.unwrap_or(Value::Null),
                "profile_color": row.try_get::<Option<String>, _>("profile_color").ok().flatten().unwrap_or_else(|| "#3db4f2".into()),
                "apply_site_wide": row.try_get("apply_site_wide").unwrap_or(false),
            })
        } else {
            json!({
                "background_crop": Value::Null,
                "minimum_movie_runtime": 30,
                "excluded_categories": [-36, 99, 10402, 10763, 10764, 10766, 10767, 10770],
                "background_url": Value::Null,
                "bio": Value::Null,
                "country": Value::Null,
                "streaming_services": [],
                "metadata_language": Value::Null,
                "privacy_level": "private",
                "avatar_url": Value::Null,
                "profile_color": "#3db4f2",
                "apply_site_wide": false,
            })
        };
        (settings, default_viewer_preferences(), profile)
    };

    let has_lib_bool: bool = row.try_get("has_lib").unwrap_or(false);
    let has_streaming_library = if include_library_availability {
        Value::Bool(has_lib_bool)
    } else if let Some(lp) = library_profile {
        if lp == uname {
            Value::Bool(has_lib_bool)
        } else {
            Value::Null
        }
    } else {
        Value::Null
    };

    let notifications_val = if include_notifications {
        json!({"pending": 0, "results": [], "outbound": []})
    } else {
        Value::Null
    };

    let mut map = serde_json::Map::new();
    map.insert("user".into(), user_val);
    map.insert("settings".into(), settings_val);
    map.insert("preferences".into(), prefs_val);
    map.insert("profile".into(), profile_val);
    map.insert("notifications".into(), notifications_val);
    map.insert("has_streaming_library".into(), has_streaming_library);
    map.insert(
        "viewer_revision".into(),
        viewer_revision.map(Value::String).unwrap_or(Value::Null),
    );
    Some((map, can_access_games))
}

/// Serve `/api/proxy/auth/page-context*` directly from Rust `sqlx` + warm RAM cache,
/// offloading signed-in SSR page loads completely from Python!
pub async fn try_direct_page_context(
    pool: &PgPool,
    cache: &Arc<RamCache>,
    path: &str,
    query: Option<&str>,
    user_id: i64,
    session_version: i32,
    meta: &SessionMeta,
) -> Option<Vec<u8>> {
    let mut params: HashMap<String, String> = HashMap::new();
    if let Some(q) = query {
        for (k, v) in url::form_urlencoded::parse(q.as_bytes()) {
            params.insert(k.into_owned(), v.into_owned());
        }
    }
    let bool_param = |key: &str, default: bool| -> bool {
        params
            .get(key)
            .map(|v| v != "false" && v != "0")
            .unwrap_or(default)
    };
    let viewer_revision = params.get("viewer_revision").map(|s| s.as_str());

    if path == "/api/proxy/auth/page-context" {
        let include_notifications = bool_param("include_notifications", true);
        let include_lib = bool_param("include_library_availability", false);
        let lib_profile = params.get("library_profile").map(|s| s.as_str());
        let reuse_viewer = bool_param("reuse_viewer", false);
        let (map, _) = build_page_context_base(
            pool,
            user_id,
            session_version,
            include_notifications,
            include_lib,
            lib_profile,
            reuse_viewer,
            viewer_revision,
        )
        .await?;
        return serde_json::to_vec(&Value::Object(map)).ok();
    }

    if let Some(id_str) = path.strip_prefix("/api/proxy/auth/page-context/detail/title/") {
        let media_id: i64 = id_str.parse().ok()?;
        let pub_key = CacheKey(format!("/api/proxy/tracking/title/{media_id}?"));
        let pub_doc = cache.get_shared_value(&pub_key)?;
        let (mut map, _) = build_page_context_base(
            pool,
            user_id,
            session_version,
            true,
            true,
            None,
            true,
            viewer_revision,
        )
        .await?;
        let mut detail_val =
            overlay::overlay_title_detail_value(pool, user_id, media_id, (*pub_doc).clone())
                .await?;
        // Match `detail_page_context(..., episodes=False)`: strip episode arrays from seasons
        if let Some(seasons) = detail_val.get_mut("seasons").and_then(|v| v.as_array_mut()) {
            for s in seasons.iter_mut() {
                if let Some(so) = s.as_object_mut() {
                    so.insert("episodes".into(), Value::Array(Vec::new()));
                }
            }
        }
        map.insert(
            "detail".into(),
            json!({"status_code": 200, "data": detail_val}),
        );
        return serde_json::to_vec(&Value::Object(map)).ok();
    }

    if let Some(id_str) = path.strip_prefix("/api/proxy/auth/page-context/detail/game/") {
        if !meta.can_access_games {
            return None;
        }
        if params.contains_key("country") {
            return None;
        }
        let include_req = bool_param("include_requirements", true);
        let work_id: i64 = id_str.parse().ok()?;
        let shared_key = CacheKey(format!(
            "shared_auth|/api/proxy/catalogue/entities/{work_id}/details?"
        ));
        let shared_doc = cache.get_shared_value(&shared_key)?;
        let (mut map, _) = build_page_context_base(
            pool,
            user_id,
            session_version,
            true,
            false,
            None,
            true,
            viewer_revision,
        )
        .await?;
        let mut detail_val =
            overlay::overlay_game_details_value(pool, user_id, work_id, (*shared_doc).clone())
                .await?;
        if !include_req {
            if let Some(gi) = detail_val
                .get_mut("game_info")
                .and_then(|v| v.as_object_mut())
            {
                gi.insert("requirements".into(), Value::Null);
            }
        }
        map.insert(
            "detail".into(),
            json!({"status_code": 200, "data": detail_val}),
        );
        return serde_json::to_vec(&Value::Object(map)).ok();
    }

    if let Some(rest) = path.strip_prefix("/api/proxy/auth/page-context/contributor/") {
        if !meta.default_discovery_prefs {
            return None;
        }
        let (kind, raw_key) = rest.split_once('/')?;
        if !matches!(kind, "person" | "studio") || raw_key.is_empty() || raw_key.contains('/') {
            return None;
        }
        let has_non_default = params.iter().any(|(k, v)| match k.as_str() {
            "viewer_revision" | "defer_cold" => false,
            "media_type" => v != "all",
            "list_scope" => v != "all",
            "page" => v != "1",
            "source" => !v.is_empty(),
            _ => true,
        });
        if has_non_default {
            return None;
        }
        let key_decoded = decode_segment(raw_key)?;
        let pub_key = CacheKey(format!(
            "/api/proxy/tracking/contributors/{kind}/{key_decoded}?category_candidates=true&include_tab_snapshot=true"
        ));
        let pub_doc = cache.get_shared_value(&pub_key)?;
        let (mut map, _) = build_page_context_base(
            pool,
            user_id,
            session_version,
            true,
            false,
            None,
            true,
            viewer_revision,
        )
        .await?;
        let contrib_val = overlay::overlay_contributor_value(
            pool,
            user_id,
            meta.has_streaming_library,
            (*pub_doc).clone(),
        )
        .await?;
        map.insert(
            "contributor".into(),
            json!({"status_code": 200, "data": contrib_val}),
        );
        return serde_json::to_vec(&Value::Object(map)).ok();
    }

    if let Some(raw_u) = path.strip_prefix("/api/proxy/auth/page-context/statistics/") {
        let username = decode_segment(raw_u)?;
        let include_notifications = bool_param("include_notifications", true);
        let include_lib = bool_param("include_library_availability", false);
        let reuse_viewer = bool_param("reuse_viewer", true);
        let domain = params.get("domain").map(|s| s.as_str()).unwrap_or("screen");
        let section = params
            .get("section")
            .map(|s| s.as_str())
            .unwrap_or("overview");
        let (mut map, can_access_games) = build_page_context_base(
            pool,
            user_id,
            session_version,
            include_notifications,
            false,
            if include_lib { Some(&username) } else { None },
            reuse_viewer,
            viewer_revision,
        )
        .await?;
        let stats_data = if domain == "game" {
            direct_game_statistics_value(pool, &username, section, user_id, can_access_games)
                .await?
        } else {
            let media_type = params
                .get("media_type")
                .map(|s| s.as_str())
                .unwrap_or("all");
            if !matches!(media_type, "all" | "movie" | "series") {
                return None;
            }
            overlay::direct_profile_stats_overview_value(
                pool,
                &username,
                media_type,
                Some(section),
                Some(user_id),
            )
            .await?
        };
        map.insert(
            "statistics".into(),
            json!({"status_code": 200, "data": stats_data}),
        );
        return serde_json::to_vec(&Value::Object(map)).ok();
    }

    if let Some(raw_u) = path.strip_prefix("/api/proxy/auth/page-context/profile/") {
        let username = decode_segment(raw_u)?;
        let include_notifications = bool_param("include_notifications", true);
        let include_lib = bool_param("include_library_availability", false);
        let (mut map, can_access_games) = build_page_context_base(
            pool,
            user_id,
            session_version,
            include_notifications,
            false,
            if include_lib { Some(&username) } else { None },
            true,
            viewer_revision,
        )
        .await?;
        let overview_data = direct_people_overview_value(
            pool,
            &username,
            Some(user_id),
            can_access_games,
            true,
            true,
        )
        .await?;
        map.insert(
            "overview".into(),
            json!({"status_code": 200, "data": overview_data}),
        );
        return serde_json::to_vec(&Value::Object(map)).ok();
    }

    None
}

/// Serve default unfiltered `GET /api/proxy/tracking/profile/{username}/movie/list`
/// directly from PostgreSQL (covering both SSR `include_resident_list=true` and client API reads).
pub async fn try_direct_profile_movie_list(
    pool: &PgPool,
    path: &str,
    query: Option<&str>,
    viewer_id: Option<i64>,
    has_streaming_library: bool,
) -> Option<Vec<u8>> {
    let rest = path.strip_prefix("/api/proxy/tracking/profile/")?;
    let raw_username = rest.strip_suffix("/movie/list")?;
    let username = decode_segment(raw_username)?;

    let mut limit: usize = 100;
    let mut include_resident = false;
    let mut include_local_filters = false;
    if let Some(q) = query {
        for (k, v) in url::form_urlencoded::parse(q.as_bytes()) {
            match k.as_ref() {
                "sort" if v.is_empty() || v == "title" => {}
                "offset" if v.is_empty() || v == "0" => {}
                "limit" => {
                    limit = v.parse::<usize>().ok()?.clamp(1, 100);
                }
                "q" | "genre" | "status" | "year" if v.is_empty() => {}
                "favorites" if v == "false" || v == "0" => {}
                "include_resident_list" => include_resident = v != "false" && v != "0",
                "include_local_filters" => include_local_filters = v != "false" && v != "0",
                _ => return None,
            }
        }
    }

    let vid = viewer_id.unwrap_or(-1);
    let header_row = sqlx::query(
        r#"
        SELECT
            u.id::bigint AS id,
            u.username AS username,
            (p.privacy_level = 'public') AS is_public,
            p.bio AS bio,
            p.profile_color AS profile_color,
            (p.avatar_path IS NOT NULL) AS has_avatar,
            p.background_url AS background_url,
            p.background_crop AS background_crop,
            COALESCE(g.enable_logged_out_navigation, false) AS guest_access,
            COALESCE(g.show_anime, false) AS show_anime,
            EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = $2 AND f.following_id = u.id) AS following,
            EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = u.id AND f.following_id = $2) AS follows_you,
            (SELECT tp.combine_lists FROM tracking_preferences tp WHERE tp.user_id = u.id LIMIT 1) AS combine_lists,
            (us.preferences -> 'list_categories' -> 'screen') IS NOT NULL AS has_custom_cats
        FROM users u
        LEFT JOIN user_profiles p ON p.user_id = u.id
        LEFT JOIN user_settings us ON us.user_id = u.id
        LEFT JOIN global_settings g ON g.id = 1
        WHERE u.username = $1
        "#,
    )
    .bind(&username)
    .bind(vid)
    .fetch_optional(pool)
    .await
    .ok()??;

    let target_id: i64 = header_row.try_get("id").ok()?;
    let owner = viewer_id == Some(target_id);
    let is_public: bool = header_row
        .try_get::<Option<bool>, _>("is_public")
        .ok()
        .flatten()
        .unwrap_or(false);
    if !owner && !is_public {
        return None;
    }
    let guest_access: bool = header_row.try_get("guest_access").unwrap_or(false);
    if viewer_id.is_none() && !guest_access {
        return None;
    }
    if header_row
        .try_get::<Option<String>, _>("background_url")
        .ok()
        .flatten()
        .is_some()
        || header_row.try_get("has_custom_cats").unwrap_or(false)
    {
        return None;
    }
    let show_anime: bool = header_row.try_get("show_anime").unwrap_or(false);

    let rows = sqlx::query(
        r#"
        SELECT
            m.id::bigint AS id,
            m.title AS title,
            m.original_title AS original_title,
            m.poster_path AS poster_path,
            m.backdrop_path AS backdrop_path,
            m.release_date AS release_date,
            COALESCE(m.is_anime, false) AS is_anime,
            m.tmdb_data -> 'genres' AS genres,
            m.tmdb_data ->> 'tagline' AS tagline,
            CASE WHEN (m.tmdb_data -> '_anylist_images' ->> 'version')::int = 6
                 THEN m.tmdb_data -> '_anylist_images' ->> 'primary_poster'
                 ELSE NULL END AS primary_poster,
            CASE WHEN (m.tmdb_data -> '_anylist_images' ->> 'version')::int = 6
                 THEN m.tmdb_data -> '_anylist_images' ->> 'primary_backdrop'
                 ELSE NULL END AS primary_backdrop,
            te.status AS status,
            te.rating_mode AS rating_mode,
            te.manual_score::double precision AS manual_score,
            te.season_scores AS season_scores,
            te.progress AS progress,
            te.favorite AS te_favorite,
            te.start_date::text AS start_date,
            te.finish_date::text AS finish_date,
            te.rewatch_count AS rewatch_count,
            te.notes AS notes,
            to_char(te.updated_at, 'YYYY-MM-DD"T"HH24:MI:SS.US') AS updated_at,
            (mf.media_id IS NOT NULL) AS mf_favorite,
            (sli.media_id IS NOT NULL AND sli.desired IS TRUE) AS desired
        FROM tracked_entries te
        JOIN media m ON m.id = te.media_id
        LEFT JOIN media_favorites mf ON mf.media_id = m.id AND mf.user_id = $1
        LEFT JOIN streaming_library_intents sli ON sli.media_id = m.id AND sli.user_id = $2
        WHERE te.user_id = $1 AND m.media_type = 'movie'
        "#,
    )
    .bind(target_id)
    .bind(vid)
    .fetch_all(pool)
    .await
    .ok()?;

    let status_rank = |s: &str| match s {
        "watching" => 0usize,
        "completed" => 1,
        "paused" => 2,
        "dropped" => 3,
        "planning" | "plan_to_watch" => 4,
        _ => 5,
    };

    struct MovieItem {
        id: i64,
        title_lower: String,
        status: String,
        score: Option<f64>,
        progress: i32,
        updated_at: Option<String>,
        year: String,
        genres: Vec<String>,
        favorite: bool,
        card: Value,
    }

    let mut items: Vec<MovieItem> = Vec::with_capacity(rows.len());
    let mut status_counts: HashMap<String, i64> = HashMap::new();
    let mut group_counts: HashMap<String, i64> = HashMap::new();
    let mut genres_set: std::collections::BTreeSet<String> = std::collections::BTreeSet::new();
    let mut years_set: std::collections::BTreeSet<String> = std::collections::BTreeSet::new();

    for r in rows {
        let is_anime: bool = r.try_get("is_anime").unwrap_or(false);
        if !show_anime && is_anime {
            continue;
        }
        let id: i64 = r.try_get("id").ok()?;
        let title: String = r.try_get("title").ok()?;
        let original_title: Option<String> = r.try_get("original_title").ok().flatten();
        let poster_path: Option<String> = r.try_get("poster_path").ok().flatten();
        let primary_poster: Option<String> = r.try_get("primary_poster").ok().flatten();
        let backdrop_path: Option<String> = r.try_get("backdrop_path").ok().flatten();
        let primary_backdrop: Option<String> = r.try_get("primary_backdrop").ok().flatten();
        let release_date: Option<String> = r.try_get("release_date").ok().flatten();
        let year = release_date
            .as_deref()
            .filter(|s| s.len() >= 4)
            .map(|s| s[..4].to_string())
            .unwrap_or_default();
        if !year.is_empty() {
            years_set.insert(year.clone());
        }
        let mut row_genres: Vec<String> = Vec::new();
        if let Some(Value::Array(arr)) = r.try_get::<Option<Value>, _>("genres").ok().flatten() {
            for g in arr {
                if let Some(n) = g
                    .as_str()
                    .or_else(|| g.get("name").and_then(|v| v.as_str()))
                {
                    row_genres.push(n.to_string());
                    genres_set.insert(n.to_string());
                }
            }
        }
        let status: String = r.try_get("status").ok()?;
        let rating_mode: String = r
            .try_get::<Option<String>, _>("rating_mode")
            .ok()
            .flatten()
            .unwrap_or_else(|| "manual".into());
        let manual_score: Option<f64> = r.try_get("manual_score").ok().flatten();
        let season_scores: Value = r
            .try_get::<Option<Value>, _>("season_scores")
            .ok()
            .flatten()
            .unwrap_or_else(|| json!({}));
        let score = overlay::effective_score(&rating_mode, manual_score, &season_scores);
        let progress: i32 = r.try_get("progress").unwrap_or(0);
        let favorite = r.try_get::<bool, _>("te_favorite").unwrap_or(false)
            || r.try_get::<bool, _>("mf_favorite").unwrap_or(false);
        let start_date: Option<String> = r.try_get("start_date").ok().flatten();
        let finish_date: Option<String> = r.try_get("finish_date").ok().flatten();
        let rewatch_count: i32 = r.try_get("rewatch_count").unwrap_or(0);
        let notes: Option<String> = if owner {
            r.try_get("notes").ok().flatten()
        } else {
            None
        };
        let updated_at: Option<String> = r.try_get("updated_at").ok().flatten();
        let desired: bool = r.try_get("desired").unwrap_or(false);
        let poster = primary_poster.or(poster_path);
        let backdrop = primary_backdrop.or(backdrop_path);
        let bg_state = if backdrop.is_some() {
            "ready"
        } else {
            "pending"
        };

        *status_counts.entry(status.clone()).or_insert(0) += 1;
        *group_counts.entry(status.clone()).or_insert(0) += 1;

        let card = json!({
            "id": id,
            "title": title,
            "type": "movie",
            "poster": poster,
            "backdrop": backdrop,
            "year": year,
            "release_date": release_date,
            "original_title": original_title,
            "tagline": r.try_get::<Option<String>, _>("tagline").ok().flatten(),
            "genres": row_genres,
            "status": status,
            "rating_mode": rating_mode,
            "score": score.map(Value::from).unwrap_or(Value::Null),
            "progress": progress,
            "favorite": favorite,
            "rewatch_count": rewatch_count,
            "updated_at": updated_at,
            "notes": notes,
            "availability_dot": false,
            "availability_reason": Value::Null,
            "background_status": {"state": bg_state},
            "entry": {
                "status": status,
                "progress": progress,
                "manual_score": manual_score.map(Value::from).unwrap_or(Value::Null),
                "rating_mode": rating_mode,
                "score": score.map(Value::from).unwrap_or(Value::Null),
                "season_scores": season_scores,
                "favorite": favorite,
                "start_date": start_date,
                "finish_date": finish_date,
                "rewatch_count": rewatch_count,
                "notes": notes,
            },
            "editor_library": {
                "available": has_streaming_library,
                "desired": desired,
            },
        });

        items.push(MovieItem {
            id,
            title_lower: title.to_lowercase(),
            status,
            score,
            progress,
            updated_at,
            year,
            genres: row_genres,
            favorite,
            card,
        });
    }

    items.sort_by(|a, b| {
        (status_rank(&a.status), &a.title_lower, a.id).cmp(&(
            status_rank(&b.status),
            &b.title_lower,
            b.id,
        ))
    });

    let total = items.len();
    if include_resident && total > limit {
        // Large paginated resident lists stay on Python's windowing builder.
        return None;
    }

    let results: Vec<Value> = items.iter().take(limit).map(|i| i.card.clone()).collect();
    let years: Vec<String> = years_set.into_iter().rev().collect();
    let genres: Vec<String> = genres_set.into_iter().collect();
    let uname: String = header_row.try_get("username").ok()?;

    let mut payload = json!({
        "offset": 0,
        "total": total,
        "status_counts": status_counts,
        "group_counts": group_counts,
        "genres": genres,
        "years": years,
        "results": results,
        "profile": {
            "id": target_id,
            "username": uname,
            "display_name": uname,
            "bio": header_row.try_get::<Option<String>, _>("bio").ok().flatten(),
            "profile_color": header_row.try_get::<Option<String>, _>("profile_color").ok().flatten().unwrap_or_else(|| "#3db4f2".into()),
            "background_crop": header_row.try_get::<Option<Value>, _>("background_crop").ok().flatten(),
            "background_url": Value::Null,
            "has_avatar": header_row.try_get("has_avatar").unwrap_or(false),
            "owner": owner,
            "following": header_row.try_get("following").unwrap_or(false),
            "follows_you": header_row.try_get("follows_you").unwrap_or(false),
            "combine_lists": header_row.try_get::<Option<bool>, _>("combine_lists").ok().flatten().unwrap_or(true),
        },
        "category_presentation": default_screen_categories(),
    });

    if include_resident || include_local_filters {
        let index_rows: Vec<Value> = items
            .iter()
            .enumerate()
            .map(|(idx, it)| {
                json!([
                    it.id,
                    it.title_lower,
                    it.status,
                    it.score.map(Value::from).unwrap_or(Value::Null),
                    it.progress,
                    it.updated_at,
                    if it.year.is_empty() {
                        Value::Null
                    } else {
                        Value::String(it.year.clone())
                    },
                    it.genres,
                    it.favorite,
                    Value::Null,
                    idx + 1,
                ])
            })
            .collect();
        if let Some(obj) = payload.as_object_mut() {
            if include_resident {
                obj.insert("resident_rows".into(), Value::Array(Vec::new()));
            }
            if include_local_filters || include_resident {
                obj.insert(
                    "local_filter_index".into(),
                    json!({"complete": true, "results": index_rows}),
                );
            }
        }
    }

    serde_json::to_vec(&payload).ok()
}

/// Serve default unfiltered `GET /api/proxy/tracking/games/users/{username}/list`
/// directly from PostgreSQL (covering both SSR `grouped=true&include_resident_list=true` and client API reads).
pub async fn try_direct_games_user_list(
    pool: &PgPool,
    path: &str,
    query: Option<&str>,
    viewer_id: i64,
    can_access_games: bool,
) -> Option<Vec<u8>> {
    if !can_access_games {
        return None;
    }
    let rest = path.strip_prefix("/api/proxy/tracking/games/users/")?;
    let raw_username = rest.strip_suffix("/list")?;
    let username = decode_segment(raw_username)?;

    let mut limit: usize = 50;
    let mut include_resident = false;
    if let Some(q) = query {
        for (k, v) in url::form_urlencoded::parse(q.as_bytes()) {
            match k.as_ref() {
                "sort" if v.is_empty() || v == "title" => {}
                "offset" if v.is_empty() || v == "0" => {}
                "limit" => {
                    limit = v.parse::<usize>().ok()?.clamp(1, 200);
                }
                "q" | "genre" | "status" | "year" if v.is_empty() => {}
                "favorites" | "complete" if v == "false" || v == "0" => {}
                "grouped" => {}
                "include_resident_list" => include_resident = v != "false" && v != "0",
                _ => return None,
            }
        }
    }

    let header_row = sqlx::query(
        r#"
        SELECT
            u.id::bigint AS id,
            u.username AS username,
            (p.privacy_level = 'public') AS is_public,
            p.bio AS bio,
            p.profile_color AS profile_color,
            (p.avatar_path IS NOT NULL) AS has_avatar,
            p.background_url AS background_url,
            p.background_crop AS background_crop,
            (p.game_banners IS NOT NULL AND p.game_banners <> '{}'::jsonb) AS has_banners,
            EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = $2 AND f.following_id = u.id) AS following,
            EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = u.id AND f.following_id = $2) AS follows_you,
            (SELECT tp.combine_lists FROM tracking_preferences tp WHERE tp.user_id = u.id LIMIT 1) AS combine_lists,
            (us.preferences -> 'list_categories') IS NOT NULL AS has_custom_cats,
            EXISTS(SELECT 1 FROM game_child_states cs WHERE cs.user_id = u.id) AS has_children
        FROM users u
        LEFT JOIN user_profiles p ON p.user_id = u.id
        LEFT JOIN user_settings us ON us.user_id = u.id
        WHERE u.username = $1
        "#,
    )
    .bind(&username)
    .bind(viewer_id)
    .fetch_optional(pool)
    .await
    .ok()??;

    let target_id: i64 = header_row.try_get("id").ok()?;
    let owner = viewer_id == target_id;
    let is_public: bool = header_row
        .try_get::<Option<bool>, _>("is_public")
        .ok()
        .flatten()
        .unwrap_or(false);
    if !owner && !is_public {
        return None;
    }
    if header_row
        .try_get::<Option<String>, _>("background_url")
        .ok()
        .flatten()
        .is_some()
        || header_row.try_get("has_custom_cats").unwrap_or(false)
        || header_row.try_get("has_banners").unwrap_or(false)
        || header_row.try_get("has_children").unwrap_or(false)
    {
        return None;
    }

    let rows = sqlx::query(
        r#"
        SELECT
            ce.id::bigint AS work_id,
            ce.name AS title,
            ce.image_url AS image_url,
            ce.attributes ->> 'release_date' AS release_date,
            COALESCE(ce.attributes ->> 'game_class', 'game') AS game_class,
            ce.attributes -> 'genres' AS genres,
            ce.attributes -> 'achievement_catalogue' AS ach_cat,
            ge.status AS status,
            ge.score::double precision AS score,
            ge.notes AS notes,
            ge.start_date::text AS start_date,
            ge.finish_date::text AS finish_date,
            ge.total_seconds AS total_seconds,
            ge.completion_seconds AS completion_seconds,
            to_char(ge.completion_observed_at, 'YYYY-MM-DD"T"HH24:MI:SS.US') AS completion_observed_at,
            ge.completion_source AS completion_source,
            ge.replay_count AS replay_count,
            ge.achievement_mode AS ach_mode,
            ge.achievement_count AS ach_count,
            ge.achievement_percentage::double precision AS ach_pct,
            ge.revision AS revision,
            to_char(ge.updated_at, 'YYYY-MM-DD"T"HH24:MI:SS.US') AS updated_at,
            (gf.work_id IS NOT NULL) AS is_fav,
            (
                SELECT count(*)::bigint
                FROM game_achievement_unlocks gau
                JOIN game_achievements ga ON ga.id = gau.achievement_id AND ga.active IS TRUE
                WHERE gau.user_id = $1 AND gau.work_id = ce.id
            ) AS exact_count
        FROM game_entries ge
        JOIN catalogue_entities ce ON ce.id = ge.work_id AND ce.kind = 'game'
        LEFT JOIN game_favorites gf ON gf.user_id = $1 AND gf.work_id = ce.id
        WHERE ge.user_id = $1
        "#,
    )
    .bind(target_id)
    .fetch_all(pool)
    .await
    .ok()?;

    let status_rank = |s: &str| match s {
        "playing" => 0usize,
        "completed" => 1,
        "played" => 2,
        "paused" => 3,
        "dropped" => 4,
        "planning" => 5,
        _ => 6,
    };

    struct GameItem {
        id: i64,
        title_lower: String,
        status: String,
        score: Option<f64>,
        total_seconds: Option<i64>,
        updated_at: Option<String>,
        year: Option<String>,
        genres: Vec<String>,
        favorite: bool,
        card: Value,
    }

    let mut items: Vec<GameItem> = Vec::with_capacity(rows.len());
    let mut status_counts: HashMap<String, i64> = HashMap::new();
    let mut group_counts: HashMap<String, i64> = HashMap::new();
    let mut genres_set: std::collections::BTreeSet<String> = std::collections::BTreeSet::new();
    let mut years_set: std::collections::BTreeSet<String> = std::collections::BTreeSet::new();

    for r in rows {
        let work_id: i64 = r.try_get("work_id").ok()?;
        let title: String = r.try_get("title").ok()?;
        let image_url: Option<String> = r.try_get("image_url").ok().flatten();
        let release_date: Option<String> = r.try_get("release_date").ok().flatten();
        let year = release_date
            .as_deref()
            .filter(|s| s.len() >= 4)
            .map(|s| s[..4].to_string());
        if let Some(ref y) = year {
            years_set.insert(y.clone());
        }
        let game_class: String = r
            .try_get::<Option<String>, _>("game_class")
            .ok()
            .flatten()
            .unwrap_or_else(|| "game".into());
        let mut row_genres: Vec<String> = Vec::new();
        if let Some(Value::Array(arr)) = r.try_get::<Option<Value>, _>("genres").ok().flatten() {
            for g in arr {
                if let Some(n) = g
                    .as_str()
                    .or_else(|| g.get("name").and_then(|v| v.as_str()))
                {
                    row_genres.push(n.to_string());
                    genres_set.insert(n.to_string());
                }
            }
        }
        let status: String = r.try_get("status").ok()?;
        let score: Option<f64> = r.try_get("score").ok().flatten();
        let notes: Option<String> = if owner {
            r.try_get("notes").ok().flatten()
        } else {
            None
        };
        let total_seconds: Option<i64> = r.try_get("total_seconds").ok().flatten();
        let completion_seconds: Option<i64> = r.try_get("completion_seconds").ok().flatten();
        let updated_at: Option<String> = r.try_get("updated_at").ok().flatten();
        let favorite: bool = r.try_get("is_fav").unwrap_or(false);
        let exact_count: i64 = r.try_get("exact_count").unwrap_or(0);
        let ach_cat: Option<Value> = r.try_get("ach_cat").ok().flatten();
        let availability = ach_cat
            .as_ref()
            .and_then(|v| v.get("status"))
            .and_then(|v| v.as_str())
            .filter(|s| matches!(*s, "unknown" | "partial" | "complete" | "none"))
            .unwrap_or("unknown");
        let ach_total = ach_cat
            .as_ref()
            .and_then(|v| v.get("total"))
            .and_then(|v| v.as_i64())
            .filter(|&n| n >= 0);
        let defs_avail = ach_cat
            .as_ref()
            .and_then(|v| v.get("definitions_complete"))
            .and_then(|v| v.as_bool())
            .unwrap_or(false);

        *status_counts.entry(status.clone()).or_insert(0) += 1;
        *group_counts.entry(status.clone()).or_insert(0) += 1;

        let card = json!({
            "subject": {"kind": "game", "catalogue_id": work_id},
            "title": title,
            "year": year,
            "genres": row_genres,
            "image_url": image_url,
            "backdrop": Value::Null,
            "backdrop_mobile": Value::Null,
            "editor_hero": Value::Null,
            "pinned_banner": Value::Null,
            "background_status": {"state": "pending"},
            "game_class": game_class,
            "base_work_id": Value::Null,
            "listed": true,
            "status": status,
            "score": score.map(Value::from).unwrap_or(Value::Null),
            "notes": notes,
            "start_date": r.try_get::<Option<String>, _>("start_date").ok().flatten(),
            "finish_date": r.try_get::<Option<String>, _>("finish_date").ok().flatten(),
            "total_seconds": total_seconds,
            "completion_seconds": completion_seconds,
            "completion_observed_at": r.try_get::<Option<String>, _>("completion_observed_at").ok().flatten(),
            "completion_source": r.try_get::<Option<String>, _>("completion_source").ok().flatten(),
            "completion_comparison_eligible": false,
            "replay_count": r.try_get::<Option<i32>, _>("replay_count").ok().flatten(),
            "favorite": favorite,
            "revision": r.try_get::<i32, _>("revision").unwrap_or(1),
            "updated_at": updated_at,
            "achievements": {
                "availability": availability,
                "total": ach_total,
                "definitions_available": defs_avail,
                "mode": r.try_get::<Option<String>, _>("ach_mode").ok().flatten(),
                "count": r.try_get::<Option<i32>, _>("ach_count").ok().flatten(),
                "percentage": r.try_get::<Option<f64>, _>("ach_pct").ok().flatten(),
                "exact_count": exact_count,
            },
        });

        items.push(GameItem {
            id: work_id,
            title_lower: title.to_lowercase(),
            status,
            score,
            total_seconds,
            updated_at,
            year,
            genres: row_genres,
            favorite,
            card,
        });
    }

    items.sort_by(|a, b| {
        (status_rank(&a.status), &a.title_lower, a.id).cmp(&(
            status_rank(&b.status),
            &b.title_lower,
            b.id,
        ))
    });

    let total = items.len();
    if include_resident && total > limit {
        return None;
    }

    let results: Vec<Value> = items.iter().take(limit).map(|i| i.card.clone()).collect();
    let years: Vec<String> = years_set.into_iter().rev().collect();
    let genres: Vec<String> = genres_set.into_iter().collect();
    let uname: String = header_row.try_get("username").ok()?;

    let mut payload = json!({
        "category_presentation": default_game_categories(),
        "results": results,
        "total": total,
        "offset": 0,
        "limit": limit,
        "profile": {
            "id": target_id,
            "username": uname,
            "display_name": uname,
            "bio": header_row.try_get::<Option<String>, _>("bio").ok().flatten(),
            "profile_color": header_row.try_get::<Option<String>, _>("profile_color").ok().flatten().unwrap_or_else(|| "#3db4f2".into()),
            "background_crop": header_row.try_get::<Option<Value>, _>("background_crop").ok().flatten(),
            "background_url": Value::Null,
            "has_avatar": header_row.try_get("has_avatar").unwrap_or(false),
            "owner": owner,
            "following": header_row.try_get("following").unwrap_or(false),
            "follows_you": header_row.try_get("follows_you").unwrap_or(false),
            "combine_lists": header_row.try_get::<Option<bool>, _>("combine_lists").ok().flatten().unwrap_or(true),
        },
        "status_counts": status_counts,
        "group_counts": group_counts,
        "genres": genres,
        "years": years,
    });

    if include_resident {
        let index_rows: Vec<Value> = items
            .iter()
            .enumerate()
            .map(|(idx, it)| {
                json!([
                    it.id,
                    it.title_lower,
                    it.status,
                    it.score.map(Value::from).unwrap_or(Value::Null),
                    it.total_seconds,
                    it.updated_at,
                    it.year,
                    it.genres,
                    it.favorite,
                    Value::Null,
                    idx + 1,
                ])
            })
            .collect();
        if let Some(obj) = payload.as_object_mut() {
            obj.insert("resident_rows".into(), Value::Array(Vec::new()));
            obj.insert(
                "local_filter_index".into(),
                json!({
                    "category_presentation": {"revision": 0, "categories": []},
                    "complete": true,
                    "results": index_rows,
                }),
            );
        }
    }

    serde_json::to_vec(&payload).ok()
}
