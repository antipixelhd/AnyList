use axum::{
    body::Body,
    http::{HeaderValue, Method, Request, StatusCode},
    response::{IntoResponse, Response},
};
use futures_util::TryStreamExt;
use serde_json::Value;
use std::collections::hash_map::DefaultHasher;
use std::hash::{Hash, Hasher};
use std::sync::Arc;

use crate::{
    app::AppState,
    auth::{self, AuthKind},
    cache::CacheKey,
    config::Config,
};

const SECURITY_HEADERS: [(&str, &str); 5] = [
    ("x-frame-options", "DENY"),
    ("x-content-type-options", "nosniff"),
    ("referrer-policy", "strict-origin-when-cross-origin"),
    ("permissions-policy", "camera=(), microphone=(), geolocation=()"),
    ("content-security-policy-report-only", "script-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; report-uri /api/csp-report; report-to csp"),
];
const ALLOWED_REDIRECT_HOSTS: [&str; 5] = [
    "image.tmdb.org",
    "artworks.thetvdb.com",
    "images.igdb.com",
    "cdn2.steamgriddb.com",
    "images.metahub.space",
];

pub fn apply_security_headers(response: &mut Response) {
    for (name, value) in SECURITY_HEADERS {
        response
            .headers_mut()
            .insert(name, HeaderValue::from_static(value));
    }
}

fn safe_redirect(location: &str) -> bool {
    url::Url::parse(location).ok().is_some_and(|target| {
        target.scheme() == "https"
            && target.username().is_empty()
            && target.password().is_none()
            && ALLOWED_REDIRECT_HOSTS.contains(&target.host_str().unwrap_or(""))
    })
}

const MAX_CACHEABLE_BODY_BYTES: usize = 2 * 1024 * 1024;

pub fn jittered_ttl(key: &str) -> std::time::Duration {
    let mut hasher = DefaultHasher::new();
    key.hash(&mut hasher);
    if key.contains("/api/proxy/tracking/profile/")
        || key.contains("/api/proxy/tracking/games/users/")
        || key.contains("/api/proxy/tracking/people/")
        || key.contains("/api/proxy/tracking/home/")
        || key.contains("/api/proxy/tracking/notifications")
        || key.ends_with("/social?")
    {
        let jitter_secs = hasher.finish() % 30;
        return std::time::Duration::from_secs(60 + jitter_secs);
    }
    if key.contains("/scores?") || key.contains("/ratings?") || key.contains("/info?") {
        let jitter_secs = hasher.finish() % 60;
        return std::time::Duration::from_secs(300 + jitter_secs);
    }
    let jitter_secs = hasher.finish() % 300;
    std::time::Duration::from_secs(900 + jitter_secs)
}

fn is_hop_by_hop(name: &str) -> bool {
    matches!(
        name,
        "connection"
            | "keep-alive"
            | "proxy-authenticate"
            | "proxy-authorization"
            | "te"
            | "trailers"
            | "transfer-encoding"
            | "upgrade"
    )
}

fn is_numeric_id(s: &str) -> bool {
    !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit())
}

/// Shared catalog/detail endpoints whose settled responses can be served directly
/// from a single shared RAM entry to all eligible authenticated users with zero SQL.
pub fn is_zero_sql_shared_route(path: &str) -> bool {
    if matches!(
        path,
        "/api/proxy/tracking/browse/facets" | "/api/proxy/tracking/games/browse/facets"
    ) {
        return true;
    }
    if let Some(rest) = path.strip_prefix("/api/proxy/tracking/title/") {
        if let Some((id, sub)) = rest.split_once('/') {
            return is_numeric_id(id) && matches!(sub, "people" | "related" | "scores");
        }
    }
    if let Some(rest) = path.strip_prefix("/api/proxy/tracking/games/works/") {
        if let Some((id, sub)) = rest.split_once('/') {
            return is_numeric_id(id) && matches!(sub, "info" | "ratings");
        }
    }
    false
}

/// Routes that can populate a `shared_auth|{route_key}` entry from an authenticated
/// response when the payload is settled and carries no private viewer state.
pub fn is_shared_auth_fillable(path: &str) -> bool {
    if is_zero_sql_shared_route(path) {
        return true;
    }
    if let Some(rest) = path.strip_prefix("/api/proxy/catalogue/entities/") {
        if let Some(id) = rest.strip_suffix("/details") {
            return is_numeric_id(id);
        }
    }
    false
}

/// Routes whose public (anonymous) snapshot is also used as a pre-parsed base for overlays.
pub fn is_public_overlay_base(path: &str) -> bool {
    if matches!(
        path,
        "/api/proxy/tracking/browse"
            | "/api/proxy/tracking/browse/sections"
            | "/api/proxy/tracking/games/browse"
            | "/api/proxy/tracking/games/browse/sections"
    ) {
        return true;
    }
    if let Some(id) = path.strip_prefix("/api/proxy/tracking/title/") {
        return is_numeric_id(id);
    }
    path.starts_with("/api/proxy/tracking/contributors/")
}

/// Validate that an authenticated upstream JSON response is settled and contains zero
/// private per-user state before storing it in the shared `shared_auth|` cache.
pub fn should_fill_shared_auth(path: &str, bytes: &[u8]) -> bool {
    let Ok(doc) = serde_json::from_slice::<Value>(bytes) else {
        return false;
    };
    if path == "/api/proxy/tracking/browse/facets"
        || path == "/api/proxy/tracking/games/browse/facets"
    {
        return true;
    }
    if let Some(rest) = path.strip_prefix("/api/proxy/tracking/title/") {
        if rest.ends_with("/people") {
            let credits_ok = doc.get("credits_status").and_then(|v| v.as_str()) == Some("cached");
            let primary_ok = doc
                .get("primary_status")
                .and_then(|v| v.get("pending"))
                .and_then(|v| v.as_bool())
                == Some(false);
            return credits_ok && primary_ok;
        }
        if rest.ends_with("/related") {
            return doc.get("related_pending").and_then(|v| v.as_bool()) == Some(false);
        }
        if rest.ends_with("/scores") {
            return doc
                .get("score_status")
                .and_then(|v| v.get("state"))
                .and_then(|v| v.as_str())
                .map(|s| s != "pending")
                .unwrap_or(false);
        }
    }
    if let Some(rest) = path.strip_prefix("/api/proxy/tracking/games/works/") {
        if rest.ends_with("/info") {
            let pending = doc
                .get("status")
                .and_then(|v| v.get("pending"))
                .and_then(|v| v.as_bool())
                .unwrap_or(true);
            let country_src = doc
                .get("country_source")
                .and_then(|v| v.as_str())
                .unwrap_or("");
            return !pending && (country_src == "fallback" || country_src == "explicit");
        }
        if rest.ends_with("/ratings") {
            let pending = doc
                .get("status")
                .and_then(|v| v.get("pending"))
                .and_then(|v| v.as_bool())
                .unwrap_or(true);
            return !pending;
        }
    }
    if path.starts_with("/api/proxy/catalogue/entities/") && path.ends_with("/details") {
        let untracked = doc
            .get("entry")
            .map(|e| e.is_null() || e.get("listed").and_then(|v| v.as_bool()) == Some(false))
            .unwrap_or(false);
        let not_fav = doc.get("favorite").and_then(|v| v.as_bool()) == Some(false);
        let no_pin = doc
            .get("entry")
            .and_then(|e| e.get("pinned_banner"))
            .map(|v| v.is_null())
            .unwrap_or(true);
        let meta_ready = doc
            .get("game_metadata_status")
            .and_then(|v| v.get("pending"))
            .and_then(|v| v.as_bool())
            != Some(true);
        return untracked && not_fav && no_pin && meta_ready;
    }
    false
}

pub fn supported_cache_key(request: &Request<Body>) -> Option<String> {
    if request.method() != Method::GET {
        return None;
    }
    let path = request.uri().path();
    let is_title = path
        .strip_prefix("/api/proxy/tracking/title/")
        .map(|rest| {
            is_numeric_id(rest)
                || rest
                    .split_once('/')
                    .map(|(id, sub)| {
                        is_numeric_id(id)
                            && matches!(sub, "people" | "related" | "scores" | "social")
                    })
                    .unwrap_or(false)
        })
        .unwrap_or(false);
    let is_contrib = path
        .strip_prefix("/api/proxy/tracking/contributors/")
        .and_then(|rest| rest.split_once('/'))
        .map(|(kind, key)| {
            matches!(kind, "person" | "studio" | "actor" | "staff")
                && !key.is_empty()
                && !key.contains('/')
        })
        .unwrap_or(false);
    let is_profile_route = path
        .strip_prefix("/api/proxy/tracking/profile/")
        .map(|rest| {
            let parts: Vec<&str> = rest.split('/').collect();
            (parts.len() == 3
                && !parts[0].is_empty()
                && matches!(parts[1], "movie" | "series" | "all")
                && parts[2] == "list")
                || (parts.len() == 3
                    && !parts[0].is_empty()
                    && parts[1] == "stats"
                    && matches!(parts[2], "overview" | "summary"))
        })
        .unwrap_or(false);
    let is_games_user_route = path
        .strip_prefix("/api/proxy/tracking/games/users/")
        .map(|rest| {
            let parts: Vec<&str> = rest.split('/').collect();
            parts.len() == 2
                && !parts[0].is_empty()
                && matches!(parts[1], "list" | "favorites" | "statistics")
        })
        .unwrap_or(false);
    let is_games_work_route = path
        .strip_prefix("/api/proxy/tracking/games/works/")
        .and_then(|rest| rest.split_once('/'))
        .map(|(id, sub)| is_numeric_id(id) && matches!(sub, "info" | "ratings"))
        .unwrap_or(false);
    let is_catalogue_detail = path
        .strip_prefix("/api/proxy/catalogue/entities/")
        .and_then(|rest| rest.split_once('/'))
        .map(|(id, sub)| is_numeric_id(id) && matches!(sub, "details" | "public-details"))
        .unwrap_or(false);
    let is_people_route = path
        .strip_prefix("/api/proxy/tracking/people/")
        .map(|rest| {
            let parts: Vec<&str> = rest.split('/').collect();
            parts.len() == 2
                && !parts[0].is_empty()
                && matches!(parts[1], "overview" | "header" | "favorites" | "social")
        })
        .unwrap_or(false);
    let is_home_or_notif = matches!(
        path,
        "/api/proxy/tracking/home/panels"
            | "/api/proxy/tracking/home/activity"
            | "/api/proxy/tracking/home/progress"
            | "/api/proxy/tracking/notifications"
    );
    let supported = is_title
        || is_contrib
        || is_profile_route
        || is_games_user_route
        || is_games_work_route
        || is_catalogue_detail
        || is_people_route
        || is_home_or_notif
        || path == "/api/proxy/tracking/games/browse"
        || path == "/api/proxy/tracking/games/browse/sections"
        || path == "/api/proxy/tracking/games/browse/facets"
        || path == "/api/proxy/tracking/browse"
        || path == "/api/proxy/tracking/browse/sections"
        || path == "/api/proxy/tracking/browse/facets";
    if !supported {
        return None;
    }
    let mut pairs: Vec<(String, String)> = match request.uri().query() {
        Some(q) => url::form_urlencoded::parse(q.as_bytes())
            .map(|(k, v)| (k.into_owned(), v.into_owned()))
            .collect(),
        None => Vec::new(),
    };
    if pairs.iter().any(|(k, _)| k == "token" || k == "api_key") {
        return None;
    }
    if is_profile_route && path.ends_with("/list") {
        pairs.retain(|(k, v)| {
            !matches!(
                (k.as_str(), v.as_str()),
                ("sort", "title")
                    | ("offset", "0")
                    | ("limit", "100")
                    | ("q", "")
                    | ("genre", "")
                    | ("status", "")
                    | ("favorites", "false")
                    | ("include_local_filters", "false")
                    | ("include_resident_list", "false")
            )
        });
    } else if is_games_user_route && path.ends_with("/list") {
        pairs.retain(|(k, v)| {
            !matches!(
                (k.as_str(), v.as_str()),
                ("sort", "title")
                    | ("offset", "0")
                    | ("limit", "50")
                    | ("q", "")
                    | ("genre", "")
                    | ("status", "")
                    | ("favorites", "false")
                    | ("complete", "false")
                    | ("grouped", "false")
                    | ("include_resident_list", "false")
            )
        });
    }
    pairs.sort();
    let canonical_query = url::form_urlencoded::Serializer::new(String::new())
        .extend_pairs(pairs)
        .finish();
    Some(format!("{path}?{canonical_query}"))
}

pub fn allowed_write_or_same_origin(
    request: &Request<Body>,
    auth: &auth::AuthResult,
    config: &Config,
) -> bool {
    if matches!(
        *request.method(),
        Method::GET | Method::HEAD | Method::OPTIONS
    ) {
        return true;
    }
    let has_session = matches!(auth.kind, AuthKind::Session { .. });
    let has_bearer = request.headers().get("authorization").is_some();
    if auth::requires_same_origin(
        request.method(),
        request.uri().path(),
        has_session,
        has_bearer,
    ) {
        auth::is_same_origin(
            request.headers(),
            config.server_url.as_deref(),
            &config.additional_public_origins,
        )
    } else {
        true
    }
}

pub async fn forward(
    state: Arc<AppState>,
    request: Request<Body>,
    cache_fill_key: Option<String>,
    shared_auth_fill_key: Option<String>,
    miss_label: &'static str,
) -> Response {
    let (parts, body) = request.into_parts();
    let req_path = parts.uri.path().to_string();
    let base = if req_path.starts_with("/api/proxy/") {
        &state.config.upstream_backend_url
    } else {
        &state.config.upstream_frontend_url
    };
    let suffix = if req_path.starts_with("/api/proxy/") {
        req_path.trim_start_matches("/api/proxy")
    } else {
        req_path.as_str()
    };
    let target = format!(
        "{}{}{}",
        base.trim_end_matches('/'),
        suffix,
        parts
            .uri
            .query()
            .map(|q| format!("?{q}"))
            .unwrap_or_default()
    );
    let mut builder = state.client.request(parts.method.clone(), &target);
    let want_cache = cache_fill_key.is_some() || shared_auth_fill_key.is_some();
    for (name, value) in &parts.headers {
        let lower = name.as_str();
        if lower == "host" || is_hop_by_hop(lower) {
            continue;
        }
        if want_cache && lower == "accept-encoding" {
            continue;
        }
        builder = builder.header(name, value);
    }
    if want_cache {
        builder = builder.header("accept-encoding", "identity");
    }
    let host = parts
        .headers
        .get("host")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("");
    let proto = parts
        .headers
        .get("x-forwarded-proto")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("http");
    builder = builder
        .header("x-forwarded-host", host)
        .header("x-forwarded-proto", proto);
    if !parts.headers.contains_key("authorization") {
        let cookie_name = auth::session_cookie_name(state.config.preview_slot.as_deref())
            .unwrap_or_else(|_| "token".into());
        let query_token = parts.uri.query().and_then(|query| {
            url::form_urlencoded::parse(query.as_bytes())
                .find(|(k, _)| k == "token")
                .map(|(_, v)| v.into_owned())
        });
        let cookie_token = auth::extract_cookie(
            parts.headers.get("cookie").and_then(|v| v.to_str().ok()),
            &cookie_name,
        );
        if let Some(token) = query_token.or(cookie_token) {
            if token.contains(['\r', '\n', '\0']) {
                return (
                    StatusCode::BAD_REQUEST,
                    [("x-anylist-sidecar", "fallback")],
                    "Invalid authorization",
                )
                    .into_response();
            }
            builder = builder.header("authorization", format!("Bearer {token}"));
        }
    }
    let stream = body.into_data_stream().map_err(std::io::Error::other);
    let result = builder
        .body(reqwest::Body::wrap_stream(stream))
        .send()
        .await;
    let upstream = match result {
        Ok(v) => v,
        Err(_) => {
            return (
                StatusCode::BAD_GATEWAY,
                [("x-anylist-sidecar", "fallback")],
                "Upstream unavailable",
            )
                .into_response()
        }
    };
    let status =
        StatusCode::from_u16(upstream.status().as_u16()).unwrap_or(StatusCode::BAD_GATEWAY);
    if status.is_redirection() {
        if let Some(location) = upstream
            .headers()
            .get("location")
            .and_then(|v| v.to_str().ok())
        {
            if !safe_redirect(location) {
                return (
                    StatusCode::BAD_GATEWAY,
                    [("x-anylist-sidecar", "fallback")],
                    "Proxy refused redirect",
                )
                    .into_response();
            }
        }
    }
    let headers = upstream.headers().clone();
    let is_json = headers
        .get("content-type")
        .and_then(|v| v.to_str().ok())
        .map(|v| v.to_ascii_lowercase().contains("application/json"))
        .unwrap_or(false);
    let is_encoded = headers.contains_key("content-encoding");
    if want_cache && status == StatusCode::OK && is_json && !is_encoded {
        if let Ok(bytes) = upstream.bytes().await {
            if !bytes.is_empty() && bytes.len() <= MAX_CACHEABLE_BODY_BYTES {
                if let Some(key) = cache_fill_key {
                    let ttl = jittered_ttl(&key);
                    if !key.starts_with("user:") && is_public_overlay_base(&req_path) {
                        let _ = state.cache.put_shared_raw_json(CacheKey(key), &bytes, ttl);
                    } else {
                        let _ = state.cache.put_raw_json(CacheKey(key), &bytes, ttl);
                    }
                }
                if let Some(skey) = shared_auth_fill_key {
                    if should_fill_shared_auth(&req_path, &bytes) {
                        let ttl = jittered_ttl(&skey);
                        if req_path.ends_with("/details") {
                            if let Ok(mut doc) = serde_json::from_slice::<Value>(&bytes) {
                                if let Some(obj) = doc.as_object_mut() {
                                    obj.insert("friends".into(), Value::Array(Vec::new()));
                                    obj.insert("friends_average".into(), Value::Null);
                                }
                                let _ = state.cache.put_json(CacheKey(skey), &doc, ttl);
                            }
                        } else {
                            let _ = state.cache.put_raw_json(CacheKey(skey), &bytes, ttl);
                        }
                    }
                }
            }
            let mut response = Response::new(Body::from(bytes));
            *response.status_mut() = status;
            for (name, value) in &headers {
                if !is_hop_by_hop(name.as_str()) {
                    response.headers_mut().append(name, value.clone());
                }
            }
            response
                .headers_mut()
                .insert("x-anylist-sidecar", HeaderValue::from_static(miss_label));
            apply_security_headers(&mut response);
            return response;
        }
        return (
            StatusCode::BAD_GATEWAY,
            [("x-anylist-sidecar", "fallback")],
            "Upstream read error",
        )
            .into_response();
    }
    let mut response = Response::new(Body::from_stream(
        upstream.bytes_stream().map_err(std::io::Error::other),
    ));
    *response.status_mut() = status;
    for (name, value) in &headers {
        if !is_hop_by_hop(name.as_str()) {
            response.headers_mut().append(name, value.clone());
        }
    }
    response
        .headers_mut()
        .insert("x-anylist-sidecar", HeaderValue::from_static("fallback"));
    apply_security_headers(&mut response);
    response
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::{routing::any, Router};
    use tokio::net::TcpListener;
    #[tokio::test]
    async fn mock_upstream_streams_fallback() {
        let app = Router::new().fallback(any(|| async {
            (
                StatusCode::CREATED,
                [("cache-control", "max-age=3")],
                "streamed",
            )
        }));
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            axum::serve(listener, app).await.unwrap();
        });
        let cfg = Config {
            host: "127.0.0.1".into(),
            port: 1,
            ram_budget_mb: 4,
            db_pool_max: 4,
            database_url: None,
            secret_key: None,
            preview_slot: None,
            server_url: None,
            additional_public_origins: vec![],
            upstream_frontend_url: format!("http://{addr}"),
            upstream_backend_url: format!("http://{addr}"),
        };
        let state = Arc::new(AppState::new(cfg).await.unwrap());
        let req = Request::builder()
            .uri("/other")
            .body(Body::empty())
            .unwrap();
        let res = forward(state, req, None, None, "miss").await;
        assert_eq!(res.status(), StatusCode::CREATED);
        assert_eq!(res.headers()["x-anylist-sidecar"], "fallback");
    }
}
