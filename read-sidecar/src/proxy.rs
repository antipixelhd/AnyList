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

pub fn supported_cache_key(request: &Request<Body>) -> Option<String> {
    if request.method() != Method::GET {
        return None;
    }
    let path = request.uri().path();
    let supported = path
        .strip_prefix("/api/proxy/tracking/title/")
        .map(|id| id.parse::<u64>().is_ok() && !id.is_empty())
        .unwrap_or(false)
        || path == "/api/proxy/tracking/games/browse"
        || path == "/api/proxy/tracking/browse";
    if !supported || request.uri().query().is_some() {
        return None;
    }
    Some(format!("{}?", path))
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

pub async fn forward(state: Arc<AppState>, request: Request<Body>) -> Response {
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
        if name != "host" {
            builder = builder.header(name, value);
        }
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
    let mut response = Response::new(Body::from_stream(
        upstream.bytes_stream().map_err(std::io::Error::other),
    ));
    *response.status_mut() = status;
    for (name, value) in &headers {
        response.headers_mut().append(name, value.clone());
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
        let res = forward(state, req).await;
        assert_eq!(res.status(), StatusCode::CREATED);
        assert_eq!(res.headers()["x-anylist-sidecar"], "fallback");
    }
}
