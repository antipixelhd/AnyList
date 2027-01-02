use serde_json::{json, Map, Value};
use sqlx::{PgPool, Row};
use std::collections::HashMap;

use crate::auth::SessionMeta;

#[derive(Clone, Debug)]
struct TrackedOverlay {
    status: String,
    progress: i32,
    manual_score: Option<f64>,
    rating_mode: String,
    season_scores: Value,
    favorite: bool,
    start_date: Option<String>,
    finish_date: Option<String>,
    rewatch_count: i32,
    notes: Option<String>,
}

pub fn effective_score(
    rating_mode: &str,
    manual_score: Option<f64>,
    season_scores: &Value,
) -> Option<f64> {
    if rating_mode == "season" {
        if let Some(obj) = season_scores.as_object() {
            let nums: Vec<f64> = obj.values().filter_map(|v| v.as_f64()).collect();
            if !nums.is_empty() {
                let avg = nums.iter().sum::<f64>() / (nums.len() as f64);
                return Some((avg * 100.0).round() / 100.0);
            }
        }
    }
    manual_score
}

fn apply_editor_context(
    row: &mut Map<String, Value>,
    entry: Option<&TrackedOverlay>,
    favorite_table: bool,
    available: bool,
    desired: bool,
) {
    let is_fav = favorite_table || entry.map(|e| e.favorite).unwrap_or(false);
    row.insert("favorite".into(), Value::Bool(is_fav));
    if let Some(e) = entry {
        let eff = effective_score(&e.rating_mode, e.manual_score, &e.season_scores);
        let entry_obj = json!({
            "status": e.status,
            "progress": e.progress,
            "manual_score": e.manual_score,
            "rating_mode": e.rating_mode,
            "score": eff,
            "season_scores": e.season_scores,
            "favorite": is_fav,
            "start_date": e.start_date,
            "finish_date": e.finish_date,
            "rewatch_count": e.rewatch_count,
            "notes": e.notes,
        });
        row.insert("entry".into(), entry_obj);
        row.insert("list_status".into(), Value::String(e.status.clone()));
        row.insert("score".into(), eff.map(Value::from).unwrap_or(Value::Null));
        row.insert("rating_mode".into(), Value::String(e.rating_mode.clone()));
    } else {
        row.insert("entry".into(), Value::Null);
        row.insert("list_status".into(), Value::Null);
        row.insert("score".into(), Value::Null);
        row.insert("rating_mode".into(), Value::String("manual".into()));
    }
    row.insert(
        "editor_library".into(),
        json!({
            "available": available,
            "desired": desired,
        }),
    );
}

fn collect_game_work_ids(items: &[Value], out: &mut Vec<i64>) {
    for item in items {
        if let Some(id) = item.get("id").and_then(|v| v.as_i64()) {
            out.push(id);
        }
    }
}

fn apply_game_cards_overlay(
    items: &mut [Value],
    by_work: &HashMap<i64, (Option<String>, Option<f64>)>,
) {
    for item in items.iter_mut() {
        if let Some(obj) = item.as_object_mut() {
            let wid = obj.get("id").and_then(|v| v.as_i64());
            let (status, score) = wid
                .and_then(|id| by_work.get(&id).cloned())
                .unwrap_or((None, None));
            obj.insert(
                "list_status".into(),
                status.map(Value::String).unwrap_or(Value::Null),
            );
            obj.insert(
                "score".into(),
                score.map(Value::from).unwrap_or(Value::Null),
            );
        }
    }
}

async fn overlay_games_browse_or_sections(
    pool: &PgPool,
    user_id: i64,
    mut doc: Value,
) -> Option<Vec<u8>> {
    let mut work_ids: Vec<i64> = Vec::new();
    if let Some(sections) = doc.get("sections").and_then(|v| v.as_array()) {
        for shelf in sections {
            if let Some(results) = shelf.get("results").and_then(|v| v.as_array()) {
                collect_game_work_ids(results, &mut work_ids);
            }
        }
    } else {
        let results = doc.get("results").and_then(|v| v.as_array())?;
        collect_game_work_ids(results, &mut work_ids);
    }

    let mut by_work: HashMap<i64, (Option<String>, Option<f64>)> = HashMap::new();
    if !work_ids.is_empty() {
        let rows = sqlx::query(
            r#"
            SELECT w.work_id,
                   ge.status AS ge_status,
                   ge.score::double precision AS ge_score,
                   cs.status AS cs_status,
                   cs.score::double precision AS cs_score
            FROM unnest($2::bigint[]) AS w(work_id)
            LEFT JOIN game_entries ge
              ON ge.work_id = w.work_id AND ge.user_id = $1
            LEFT JOIN game_child_states cs
              ON cs.work_id = w.work_id AND cs.user_id = $1 AND cs.base_entry_id IS NOT NULL
            WHERE ge.work_id IS NOT NULL OR cs.work_id IS NOT NULL
            "#,
        )
        .bind(user_id)
        .bind(&work_ids)
        .fetch_all(pool)
        .await
        .ok()?;
        for row in rows {
            let wid: i64 = row.try_get("work_id").ok()?;
            let ge_status: Option<String> = row.try_get("ge_status").ok().flatten();
            let ge_score: Option<f64> = row.try_get("ge_score").ok().flatten();
            let cs_status: Option<String> = row.try_get("cs_status").ok().flatten();
            let cs_score: Option<f64> = row.try_get("cs_score").ok().flatten();
            let list_status = ge_status.clone().or(cs_status);
            let score = if ge_status.is_some() {
                ge_score
            } else {
                cs_score
            };
            by_work.insert(wid, (list_status, score));
        }
    }

    if let Some(sections) = doc.get_mut("sections").and_then(|v| v.as_array_mut()) {
        for shelf in sections.iter_mut() {
            if let Some(results) = shelf.get_mut("results").and_then(|v| v.as_array_mut()) {
                apply_game_cards_overlay(results, &by_work);
            }
        }
    } else if let Some(results) = doc.get_mut("results").and_then(|v| v.as_array_mut()) {
        apply_game_cards_overlay(results, &by_work);
    }
    serde_json::to_vec(&doc).ok()
}

async fn fetch_screen_overlays(
    pool: &PgPool,
    user_id: i64,
    media_ids: &[i64],
    tmdb_ids: &[i64],
) -> Option<(
    HashMap<i64, (Option<TrackedOverlay>, bool, bool)>,
    HashMap<(String, i64), (Option<TrackedOverlay>, bool, bool)>,
)> {
    let mut by_id = HashMap::new();
    let mut by_ext = HashMap::new();
    if media_ids.is_empty() && tmdb_ids.is_empty() {
        return Some((by_id, by_ext));
    }
    let rows = sqlx::query(
        r#"
        SELECT m.id::bigint AS media_id,
               m.media_type::text AS media_type,
               m.tmdb_id::bigint AS tmdb_id,
               te.status AS te_status,
               te.progress AS te_progress,
               te.manual_score::double precision AS te_manual_score,
               te.rating_mode AS te_rating_mode,
               te.season_scores AS te_season_scores,
               te.favorite AS te_favorite,
               te.start_date::text AS te_start_date,
               te.finish_date::text AS te_finish_date,
               te.rewatch_count AS te_rewatch_count,
               te.notes AS te_notes,
               (mf.media_id IS NOT NULL) AS is_fav,
               (sli.media_id IS NOT NULL) AS is_desired
        FROM media m
        LEFT JOIN tracked_entries te ON te.media_id = m.id AND te.user_id = $1
        LEFT JOIN media_favorites mf ON mf.media_id = m.id AND mf.user_id = $1
        LEFT JOIN streaming_library_intents sli ON sli.media_id = m.id AND sli.user_id = $1
        WHERE (m.id = ANY($2::bigint[]) OR m.tmdb_id = ANY($3::bigint[]))
          AND (te.id IS NOT NULL OR mf.media_id IS NOT NULL OR sli.media_id IS NOT NULL)
        "#,
    )
    .bind(user_id)
    .bind(media_ids)
    .bind(tmdb_ids)
    .fetch_all(pool)
    .await
    .ok()?;

    for row in rows {
        let mid: i64 = row.try_get("media_id").ok()?;
        let mtype: String = row.try_get("media_type").unwrap_or_default();
        let tmdb_id: Option<i64> = row.try_get("tmdb_id").ok().flatten();
        let te_status: Option<String> = row.try_get("te_status").ok().flatten();
        let entry = te_status.map(|status| TrackedOverlay {
            status,
            progress: row.try_get("te_progress").unwrap_or(0),
            manual_score: row.try_get("te_manual_score").ok().flatten(),
            rating_mode: row
                .try_get::<Option<String>, _>("te_rating_mode")
                .ok()
                .flatten()
                .unwrap_or_else(|| "manual".into()),
            season_scores: row
                .try_get::<Option<Value>, _>("te_season_scores")
                .ok()
                .flatten()
                .unwrap_or_else(|| json!({})),
            favorite: row.try_get("te_favorite").unwrap_or(false),
            start_date: row.try_get("te_start_date").ok().flatten(),
            finish_date: row.try_get("te_finish_date").ok().flatten(),
            rewatch_count: row.try_get("te_rewatch_count").unwrap_or(0),
            notes: row.try_get("te_notes").ok().flatten(),
        });
        let is_fav: bool = row.try_get("is_fav").unwrap_or(false);
        let is_desired: bool = row.try_get("is_desired").unwrap_or(false);
        by_id.insert(mid, (entry.clone(), is_fav, is_desired));
        if let Some(tid) = tmdb_id {
            by_ext.insert(
                (mtype.to_ascii_lowercase(), tid),
                (entry, is_fav, is_desired),
            );
        }
    }
    Some((by_id, by_ext))
}

fn collect_card_ids(cards: &[Value], media_ids: &mut Vec<i64>, tmdb_ids: &mut Vec<i64>) {
    for card in cards {
        if let Some(id) = card.get("id").and_then(|v| v.as_i64()) {
            media_ids.push(id);
        }
        if let Some(tid) = card.get("tmdb_id").and_then(|v| v.as_i64()) {
            tmdb_ids.push(tid);
        }
    }
}

fn apply_cards_overlay(
    cards: &mut [Value],
    by_id: &HashMap<i64, (Option<TrackedOverlay>, bool, bool)>,
    by_ext: &HashMap<(String, i64), (Option<TrackedOverlay>, bool, bool)>,
    available: bool,
) -> usize {
    let mut tracked_count = 0;
    for card in cards.iter_mut() {
        if let Some(obj) = card.as_object_mut() {
            let id = obj.get("id").and_then(|v| v.as_i64());
            let ext = obj
                .get("type")
                .and_then(|v| v.as_str())
                .zip(obj.get("tmdb_id").and_then(|v| v.as_i64()))
                .map(|(t, tid)| (t.to_ascii_lowercase(), tid));
            let matched = id
                .and_then(|mid| by_id.get(&mid))
                .or_else(|| ext.as_ref().and_then(|k| by_ext.get(k)));
            let (entry, fav, desired) = match matched {
                Some((e, f, d)) => (e.as_ref(), *f, *d),
                None => (None, false, false),
            };
            if entry.is_some() {
                tracked_count += 1;
            }
            apply_editor_context(obj, entry, fav, available, desired);
        }
    }
    tracked_count
}

async fn overlay_browse_or_sections(
    pool: &PgPool,
    user_id: i64,
    available: bool,
    mut doc: Value,
) -> Option<Vec<u8>> {
    let mut media_ids = Vec::new();
    let mut tmdb_ids = Vec::new();
    if let Some(sections) = doc.get("sections").and_then(|v| v.as_array()) {
        for shelf in sections {
            if let Some(cards) = shelf.get("results").and_then(|v| v.as_array()) {
                collect_card_ids(cards, &mut media_ids, &mut tmdb_ids);
            }
        }
    } else {
        let cards = doc.get("results").and_then(|v| v.as_array())?;
        collect_card_ids(cards, &mut media_ids, &mut tmdb_ids);
    }
    let (by_id, by_ext) = fetch_screen_overlays(pool, user_id, &media_ids, &tmdb_ids).await?;
    if let Some(sections) = doc.get_mut("sections").and_then(|v| v.as_array_mut()) {
        for shelf in sections.iter_mut() {
            if let Some(cards) = shelf.get_mut("results").and_then(|v| v.as_array_mut()) {
                apply_cards_overlay(cards, &by_id, &by_ext, available);
            }
        }
    } else if let Some(cards) = doc.get_mut("results").and_then(|v| v.as_array_mut()) {
        apply_cards_overlay(cards, &by_id, &by_ext, available);
    }
    serde_json::to_vec(&doc).ok()
}

pub async fn overlay_contributor_value(
    pool: &PgPool,
    user_id: i64,
    available: bool,
    mut doc: Value,
) -> Option<Value> {
    let mut media_ids = Vec::new();
    let mut tmdb_ids = Vec::new();
    let works = doc.get("works").and_then(|v| v.as_array())?;
    collect_card_ids(works, &mut media_ids, &mut tmdb_ids);
    let (by_id, by_ext) = fetch_screen_overlays(pool, user_id, &media_ids, &tmdb_ids).await?;
    let tracked = if let Some(works) = doc.get_mut("works").and_then(|v| v.as_array_mut()) {
        apply_cards_overlay(works, &by_id, &by_ext, available)
    } else {
        0
    };
    if let Some(obj) = doc.as_object_mut() {
        obj.insert("list_count".into(), Value::from(tracked as u64));
    }
    Some(doc)
}

async fn overlay_contributor(
    pool: &PgPool,
    user_id: i64,
    available: bool,
    doc: Value,
) -> Option<Vec<u8>> {
    let out = overlay_contributor_value(pool, user_id, available, doc).await?;
    serde_json::to_vec(&out).ok()
}

const TITLE_ENTRY_MEDIA_KEYS: [&str; 32] = [
    "adult",
    "backdrop",
    "budget",
    "creators",
    "episode_count",
    "episode_runtime",
    "external_scores_updated_at",
    "genres",
    "id",
    "imdb_id",
    "imdb_score",
    "is_anime",
    "last_air_date",
    "networks",
    "original_language",
    "original_title",
    "overview",
    "poster",
    "release_date",
    "release_status",
    "rt_audience_score",
    "rt_critic_score",
    "runtime",
    "season_count",
    "studios",
    "tagline",
    "title",
    "tmdb_id",
    "tmdb_score",
    "tvdb_id",
    "type",
    "year",
];

fn project_friends_json(raw_friends: Option<Value>) -> Value {
    let Some(Value::Array(items)) = raw_friends else {
        return Value::Array(Vec::new());
    };
    let mut out = Vec::with_capacity(items.len());
    for item in items {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let rating_mode = obj
            .get("rating_mode")
            .and_then(|v| v.as_str())
            .unwrap_or("manual");
        let manual_score = obj.get("manual_score").and_then(|v| v.as_f64());
        let season_scores = obj
            .get("season_scores")
            .cloned()
            .unwrap_or_else(|| json!({}));
        let eff = effective_score(rating_mode, manual_score, &season_scores);
        out.push(json!({
            "id": obj.get("id").cloned().unwrap_or(Value::Null),
            "username": obj.get("username").cloned().unwrap_or(Value::Null),
            "display_name": obj.get("display_name").cloned().unwrap_or(Value::Null),
            "has_avatar": obj.get("has_avatar").and_then(|v| v.as_bool()).unwrap_or(false),
            "status": obj.get("status").cloned().unwrap_or(Value::Null),
            "score": eff.map(Value::from).unwrap_or(Value::Null),
        }));
    }
    Value::Array(out)
}

pub async fn overlay_title_detail_value(
    pool: &PgPool,
    user_id: i64,
    media_id: i64,
    mut doc: Value,
) -> Option<Value> {
    let row = sqlx::query(
        r#"
        SELECT (
            EXISTS(SELECT 1 FROM collections WHERE user_id = $1 AND media_id = $2)
            OR EXISTS(SELECT 1 FROM streaming_library_intents WHERE user_id = $1 AND media_id = $2)
        ) AS has_complex_state,
        EXISTS(SELECT 1 FROM media_favorites WHERE user_id = $1 AND media_id = $2) AS is_fav,
        te.status AS te_status,
        te.progress AS te_progress,
        te.manual_score::double precision AS te_manual_score,
        te.rating_mode AS te_rating_mode,
        te.season_scores AS te_season_scores,
        te.favorite AS te_favorite,
        te.start_date::text AS te_start_date,
        te.finish_date::text AS te_finish_date,
        te.rewatch_count AS te_rewatch_count,
        te.notes AS te_notes,
        to_char(te.updated_at, 'YYYY-MM-DD"T"HH24:MI:SS.US') AS te_updated_at,
        (
            SELECT jsonb_agg(jsonb_build_object(
                'id', fu.id,
                'username', fu.username,
                'display_name', fp.display_name,
                'has_avatar', (fp.avatar_path IS NOT NULL),
                'status', fte.status,
                'rating_mode', fte.rating_mode,
                'manual_score', fte.manual_score::double precision,
                'season_scores', fte.season_scores
            ))
            FROM tracked_entries fte
            JOIN users fu ON fu.id = fte.user_id
            JOIN user_profiles fp ON fp.user_id = fu.id
            JOIN follows fl ON fl.following_id = fu.id
            WHERE fl.follower_id = $1
              AND fp.privacy_level = 'public'
              AND fte.media_id = $2
        ) AS raw_friends
        FROM (SELECT 1) AS _one
        LEFT JOIN tracked_entries te ON te.user_id = $1 AND te.media_id = $2
        "#,
    )
    .bind(user_id)
    .bind(media_id)
    .fetch_one(pool)
    .await
    .ok()?;
    let has_complex_state: bool = row.try_get("has_complex_state").ok()?;
    if has_complex_state {
        return None;
    }
    let is_fav_table: bool = row.try_get("is_fav").unwrap_or(false);
    let te_status: Option<String> = row.try_get("te_status").ok().flatten();
    let raw_friends: Option<Value> = row.try_get("raw_friends").ok().flatten();
    let friends = project_friends_json(raw_friends);

    if let Some(obj) = doc.as_object_mut() {
        obj.insert("friends".into(), friends);
        if let Some(status) = te_status {
            let rating_mode = row
                .try_get::<Option<String>, _>("te_rating_mode")
                .ok()
                .flatten()
                .unwrap_or_else(|| "manual".into());
            let manual_score: Option<f64> = row.try_get("te_manual_score").ok().flatten();
            let season_scores: Value = row
                .try_get::<Option<Value>, _>("te_season_scores")
                .ok()
                .flatten()
                .unwrap_or_else(|| json!({}));
            let te_fav: bool = row.try_get("te_favorite").unwrap_or(false);
            let is_fav = is_fav_table || te_fav;
            let eff = effective_score(&rating_mode, manual_score, &season_scores);
            let mut entry_map = Map::new();
            for key in TITLE_ENTRY_MEDIA_KEYS {
                if let Some(val) = obj.get(key) {
                    entry_map.insert(key.into(), val.clone());
                }
            }
            entry_map.insert("status".into(), Value::String(status));
            entry_map.insert(
                "progress".into(),
                Value::from(row.try_get::<i32, _>("te_progress").unwrap_or(0)),
            );
            entry_map.insert(
                "manual_score".into(),
                manual_score.map(Value::from).unwrap_or(Value::Null),
            );
            entry_map.insert("rating_mode".into(), Value::String(rating_mode));
            entry_map.insert("score".into(), eff.map(Value::from).unwrap_or(Value::Null));
            entry_map.insert("season_scores".into(), season_scores);
            entry_map.insert("favorite".into(), Value::Bool(is_fav));
            entry_map.insert(
                "start_date".into(),
                row.try_get::<Option<String>, _>("te_start_date")
                    .ok()
                    .flatten()
                    .map(Value::String)
                    .unwrap_or(Value::Null),
            );
            entry_map.insert(
                "finish_date".into(),
                row.try_get::<Option<String>, _>("te_finish_date")
                    .ok()
                    .flatten()
                    .map(Value::String)
                    .unwrap_or(Value::Null),
            );
            entry_map.insert(
                "rewatch_count".into(),
                Value::from(row.try_get::<i32, _>("te_rewatch_count").unwrap_or(0)),
            );
            entry_map.insert(
                "notes".into(),
                row.try_get::<Option<String>, _>("te_notes")
                    .ok()
                    .flatten()
                    .map(Value::String)
                    .unwrap_or(Value::Null),
            );
            entry_map.insert(
                "updated_at".into(),
                row.try_get::<Option<String>, _>("te_updated_at")
                    .ok()
                    .flatten()
                    .map(Value::String)
                    .unwrap_or(Value::Null),
            );
            obj.insert("entry".into(), Value::Object(entry_map));
            obj.insert("favorite".into(), Value::Bool(is_fav));
        } else if is_fav_table {
            obj.insert("favorite".into(), Value::Bool(true));
        }
        if obj.get("scores_pending").and_then(|v| v.as_bool()) == Some(false) {
            obj.insert("scores_pending".into(), Value::Bool(true));
        }
    }
    Some(doc)
}

async fn overlay_title_detail(
    pool: &PgPool,
    user_id: i64,
    media_id: i64,
    doc: Value,
) -> Option<Vec<u8>> {
    let out = overlay_title_detail_value(pool, user_id, media_id, doc).await?;
    serde_json::to_vec(&out).ok()
}

/// Overlay viewer game tracking / favorite / friends state onto a warm untracked
/// approved `/catalogue/entities/{id}/details` snapshot. Falls back to Python when
/// the viewer has tracked this game or pinned a custom banner.
pub async fn overlay_game_details_value(
    pool: &PgPool,
    user_id: i64,
    work_id: i64,
    mut doc: Value,
) -> Option<Value> {
    let row = sqlx::query(
        r#"
        SELECT (
            EXISTS(SELECT 1 FROM game_entries WHERE user_id = $1 AND work_id = $2)
            OR EXISTS(SELECT 1 FROM game_child_states WHERE user_id = $1 AND work_id = $2)
            OR EXISTS(
                SELECT 1 FROM user_profiles
                WHERE user_id = $1 AND game_banners ? ($2::text)
            )
        ) AS has_viewer_state,
        EXISTS(SELECT 1 FROM game_favorites WHERE user_id = $1 AND work_id = $2) AS is_fav,
        (
            SELECT jsonb_agg(jsonb_build_object(
                'id', fu.id,
                'username', fu.username,
                'display_name', COALESCE(fp.display_name, fu.username),
                'has_avatar', (fp.avatar_path IS NOT NULL),
                'status', fge.status,
                'score', fge.score::double precision
            ) ORDER BY fge.score DESC NULLS LAST, fu.username)
            FROM game_entries fge
            JOIN users fu ON fu.id = fge.user_id
            JOIN user_profiles fp ON fp.user_id = fu.id
            JOIN follows fl ON fl.following_id = fu.id
            WHERE fl.follower_id = $1
              AND fp.privacy_level = 'public'
              AND fge.work_id = $2
        ) AS friends
        "#,
    )
    .bind(user_id)
    .bind(work_id)
    .fetch_one(pool)
    .await
    .ok()?;
    let has_viewer_state: bool = row.try_get("has_viewer_state").ok()?;
    if has_viewer_state {
        return None;
    }
    let is_fav: bool = row.try_get("is_fav").unwrap_or(false);
    let friends: Value = row
        .try_get::<Option<Value>, _>("friends")
        .ok()
        .flatten()
        .unwrap_or_else(|| Value::Array(Vec::new()));
    let friends_avg = if let Value::Array(ref arr) = friends {
        let scores: Vec<f64> = arr
            .iter()
            .filter_map(|f| f.get("score").and_then(|s| s.as_f64()))
            .collect();
        if scores.is_empty() {
            Value::Null
        } else {
            let avg = scores.iter().sum::<f64>() / (scores.len() as f64);
            Value::from((avg * 10.0).round() / 10.0)
        }
    } else {
        Value::Null
    };
    if let Some(obj) = doc.as_object_mut() {
        obj.insert("favorite".into(), Value::Bool(is_fav));
        if let Some(gs) = obj.get_mut("game_state").and_then(|v| v.as_object_mut()) {
            gs.insert("favorite".into(), Value::Bool(is_fav));
        }
        obj.insert("friends".into(), friends);
        obj.insert("friends_average".into(), friends_avg);
    }
    Some(doc)
}

/// Attempt to synthesize an exact signed-in response from a warm pre-parsed public/shared
/// snapshot plus a single indexed SQL overlay query (or zero SQL for pure catalog routes).
pub async fn try_overlay_from_public(
    pool: &PgPool,
    path: &str,
    user_id: i64,
    meta: &SessionMeta,
    public_doc: &Value,
) -> Option<Vec<u8>> {
    if path == "/api/proxy/tracking/games/browse"
        || path == "/api/proxy/tracking/games/browse/sections"
    {
        if !meta.can_access_games || !meta.default_discovery_prefs {
            return None;
        }
        return overlay_games_browse_or_sections(pool, user_id, public_doc.clone()).await;
    }
    if path == "/api/proxy/tracking/browse" || path == "/api/proxy/tracking/browse/sections" {
        if !meta.default_discovery_prefs {
            return None;
        }
        return overlay_browse_or_sections(
            pool,
            user_id,
            meta.has_streaming_library,
            public_doc.clone(),
        )
        .await;
    }
    if path.starts_with("/api/proxy/tracking/contributors/") {
        if !meta.default_discovery_prefs {
            return None;
        }
        return overlay_contributor(
            pool,
            user_id,
            meta.has_streaming_library,
            public_doc.clone(),
        )
        .await;
    }
    if let Some(id_str) = path.strip_prefix("/api/proxy/tracking/title/") {
        if let Ok(media_id) = id_str.parse::<i64>() {
            return overlay_title_detail(pool, user_id, media_id, public_doc.clone()).await;
        }
    }
    if let Some(rest) = path.strip_prefix("/api/proxy/catalogue/entities/") {
        if let Some(id_str) = rest.strip_suffix("/details") {
            if !meta.can_access_games {
                return None;
            }
            if let Ok(work_id) = id_str.parse::<i64>() {
                let out =
                    overlay_game_details_value(pool, user_id, work_id, public_doc.clone()).await?;
                return serde_json::to_vec(&out).ok();
            }
        }
    }
    None
}

const STATS_CONTRACT_VERSION: i32 = 14;
const SCREEN_STATS_TABS: [&str; 4] = ["genres", "actors", "studios", "staff"];

fn filter_overview_section(overview: Option<Value>, section: Option<&str>) -> Value {
    let Some(mut obj_val) = overview else {
        return Value::Null;
    };
    let Some(sec) = section else {
        return obj_val;
    };
    if let Some(map) = obj_val.as_object_mut() {
        if sec == "overview" {
            for key in SCREEN_STATS_TABS {
                map.insert(key.into(), Value::Array(Vec::new()));
            }
        } else if SCREEN_STATS_TABS.contains(&sec) {
            for key in SCREEN_STATS_TABS {
                if key != sec {
                    map.insert(key.into(), Value::Array(Vec::new()));
                }
            }
        }
    }
    obj_val
}

pub async fn direct_profile_stats_overview_value(
    pool: &PgPool,
    username: &str,
    media_type: &str,
    section: Option<&str>,
    viewer_id: Option<i64>,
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
            EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = $2 AND f.following_id = u.id) AS following,
            EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = u.id AND f.following_id = $2) AS follows_you,
            (SELECT tp.combine_lists FROM tracking_preferences tp WHERE tp.user_id = u.id LIMIT 1) AS combine_lists,
            s.user_id::bigint AS stats_owner,
            to_char(s.next_due_at, 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS next_due_iso,
            s.error_code AS error_code,
            (s.lease_token IS NOT NULL AND s.lease_until IS NOT NULL AND s.lease_until > (NOW() AT TIME ZONE 'UTC')) AS lease_active,
            sn.id::bigint AS generation,
            sn.contract_version AS contract_version,
            to_char(sn.computed_at, 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS computed_iso,
            CASE WHEN sn.id IS NOT NULL THEN sn.payload -> $3 ELSE NULL END AS overview,
            to_char((NOW() AT TIME ZONE 'UTC'), 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS now_iso
        FROM users u
        LEFT JOIN user_profiles p ON p.user_id = u.id
        LEFT JOIN global_settings g ON g.id = 1
        LEFT JOIN user_stats_state s ON s.user_id = u.id
        LEFT JOIN user_stats_snapshots sn ON sn.id = s.active_snapshot_id AND sn.user_id = s.user_id
        WHERE u.username = $1
        "#,
    )
    .bind(username)
    .bind(vid)
    .bind(media_type)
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
    let generation: Option<i64> = row.try_get("generation").ok().flatten();
    let contract_version: Option<i32> = row.try_get("contract_version").ok().flatten();
    if generation.is_some() && contract_version != Some(STATS_CONTRACT_VERSION) {
        return None;
    }

    let stats_owner: Option<i64> = row.try_get("stats_owner").ok().flatten();
    let now_iso: String = row.try_get("now_iso").ok()?;
    let next_update_at: String = if stats_owner.is_none() {
        sqlx::query("INSERT INTO user_stats_state (user_id) VALUES ($1) ON CONFLICT DO NOTHING")
            .bind(target_id)
            .execute(pool)
            .await
            .ok()?;
        now_iso
    } else {
        row.try_get::<Option<String>, _>("next_due_iso")
            .ok()
            .flatten()
            .unwrap_or(now_iso)
    };

    let target_username: String = row.try_get("username").ok()?;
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
    let error_code: Option<String> = row.try_get("error_code").ok().flatten();
    let lease_active: bool = row.try_get("lease_active").unwrap_or(false);
    let computed_iso: Option<String> = row.try_get("computed_iso").ok().flatten();
    let raw_overview: Option<Value> = row.try_get("overview").ok().flatten();

    let status = if raw_overview.is_some() {
        "ready"
    } else if error_code.is_some() {
        "error"
    } else {
        "pending"
    };
    let overview_val = filter_overview_section(raw_overview, section);

    Some(json!({
        "owner": owner,
        "following": following,
        "follows_you": follows_you,
        "combine_lists": combine_lists,
        "profile": {
            "id": target_id,
            "username": target_username,
            "display_name": target_username,
            "bio": bio,
            "profile_color": profile_color,
            "background_crop": background_crop,
            "background_url": Value::Null,
            "has_avatar": has_avatar,
        },
        "status": status,
        "generation": generation,
        "computed_at": computed_iso,
        "next_update_at": next_update_at,
        "refreshing": lease_active,
        "overview": overview_val,
    }))
}

/// Serve `GET /api/proxy/tracking/profile/{username}/stats/overview` directly from PostgreSQL
/// without touching Python when the profile is accessible and the snapshot contract is current.
pub async fn try_direct_profile_stats_overview(
    pool: &PgPool,
    path: &str,
    query: Option<&str>,
    viewer_id: Option<i64>,
) -> Option<Vec<u8>> {
    let rest = path.strip_prefix("/api/proxy/tracking/profile/")?;
    let raw_username = rest.strip_suffix("/stats/overview")?;
    if raw_username.is_empty() || raw_username.contains('/') {
        return None;
    }
    let username = percent_encoding::percent_decode_str(raw_username)
        .decode_utf8()
        .ok()?
        .into_owned();

    let mut media_type = "all".to_string();
    let mut section: Option<String> = None;
    if let Some(q) = query {
        for (k, v) in url::form_urlencoded::parse(q.as_bytes()) {
            match k.as_ref() {
                "media_type" => {
                    if !matches!(v.as_ref(), "all" | "movie" | "series") {
                        return None;
                    }
                    media_type = v.into_owned();
                }
                "section" => {
                    if !v.is_empty() {
                        if !matches!(
                            v.as_ref(),
                            "overview" | "genres" | "actors" | "studios" | "staff"
                        ) {
                            return None;
                        }
                        section = Some(v.into_owned());
                    }
                }
                _ => return None,
            }
        }
    }

    let val = direct_profile_stats_overview_value(
        pool,
        &username,
        &media_type,
        section.as_deref(),
        viewer_id,
    )
    .await?;
    serde_json::to_vec(&val).ok()
}
