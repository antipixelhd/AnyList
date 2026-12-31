use axum::{
    body::Body,
    http::{HeaderValue, Method, Request, StatusCode},
    response::{IntoResponse, Response},
};
use futures_util::TryStreamExt;
use std::sync::Arc;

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

use crate::{
    app::AppState,
    auth::{self, AuthKind},
    config::Config,
};

use std::collections::hash_map::DefaultHasher;
use std::hash::{Hash, Hasher};

const MAX_CACHEABLE_BODY_BYTES: usize = 2 * 1024 * 1024;

pub fn jittered_ttl(key: &str) -> std::time::Duration {
    let mut hasher = DefaultHasher::new();
    key.hash(&mut hasher);
    if key.contains("/api/proxy/tracking/profile/")
        || key.contains("/api/proxy/tracking/games/users/")
        || key.contains("/api/proxy/tracking/people/")
    {
        let jitter_secs = hasher.finish() % 30;
        return std::time::Duration::from_secs(60 + jitter_secs);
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

pub fn supported_cache_key(request: &Request<Body>) -> Option<String> {
    if request.method() != Method::GET {
        return None;
    }
    let path = request.uri().path();
    let is_title = path
        .strip_prefix("/api/proxy/tracking/title/")
        .map(|id| !id.is_empty() && id.bytes().all(|b| b.is_ascii_digit()))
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
    let is_games_user_list = path
        .strip_prefix("/api/proxy/tracking/games/users/")
        .map(|rest| {
            let parts: Vec<&str> = rest.split('/').collect();
            parts.len() == 2 && !parts[0].is_empty() && parts[1] == "list"
        })
        .unwrap_or(false);
    let is_people_overview = path
        .strip_prefix("/api/proxy/tracking/people/")
        .map(|rest| {
            let parts: Vec<&str> = rest.split('/').collect();
            parts.len() == 2 && !parts[0].is_empty() && parts[1] == "overview"
        })
        .unwrap_or(false);
    let supported = is_title
        || is_contrib
        || is_profile_route
        || is_games_user_list
        || is_people_overview
        || path == "/api/proxy/tracking/games/browse"
        || path == "/api/proxy/tracking/browse"
        || path == "/api/proxy/tracking/browse/sections";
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
    miss_label: &'static str,
) -> Response {
    let (parts, body) = request.into_parts();
    let base = if parts.uri.path().starts_with("/api/proxy/") {
        &state.config.upstream_backend_url
    } else {
        &state.config.upstream_frontend_url
    };
    let suffix = if parts.uri.path().starts_with("/api/proxy/") {
        parts.uri.path().trim_start_matches("/api/proxy")
    } else {
        parts.uri.path()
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
    for (name, value) in &parts.headers {
        let lower = name.as_str();
        if lower == "host" || is_hop_by_hop(lower) {
            continue;
        }
        if cache_fill_key.is_some() && lower == "accept-encoding" {
            continue;
        }
        // W3C trace context is intentionally forwarded unchanged.  It carries
        // no credentials and lets the backend correlate sidecar and API logs.
        builder = builder.header(name, value);
    }
    if cache_fill_key.is_some() {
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
    if let Some(key) = cache_fill_key {
        if status == StatusCode::OK && is_json && !is_encoded {
            if let Ok(bytes) = upstream.bytes().await {
                if !bytes.is_empty() && bytes.len() <= MAX_CACHEABLE_BODY_BYTES {
                    let ttl = jittered_ttl(&key);
                    let _ = state.cache.lock().await.put_raw_json(
                        crate::cache::CacheKey(key),
                        &bytes,
                        ttl,
                    );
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
            ram_budget_mb: 1,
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
        let res = forward(state, req, None, "miss").await;
        assert_eq!(res.status(), StatusCode::CREATED);
        assert_eq!(res.headers()["x-anylist-sidecar"], "fallback");
    }
}
