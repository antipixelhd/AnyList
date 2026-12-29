use axum::{
    body::Body,
    extract::State,
    http::{Request, StatusCode},
    response::{IntoResponse, Json, Response},
};
use serde_json::json;
use sqlx::postgres::PgListener;
use std::sync::{
    atomic::{AtomicBool, AtomicU64, Ordering},
    Arc,
};
use tokio::sync::Mutex;
use tracing::{info, warn};

use crate::proxy;
use crate::{
    auth::{self, AuthCache, AuthKind},
    cache::{CacheKey, RamCache},
    config::Config,
    invalidation,
};

pub struct AppState {
    pub config: Config,
    pub cache: Arc<Mutex<RamCache>>,
    pub auth_cache: AuthCache,
    pub listener_connected: Arc<AtomicBool>,
    pub fallbacks: AtomicU64,
    pub auth_cache_hits: AtomicU64,
    pub auth_cache_misses: AtomicU64,
    pub client: reqwest::Client,
}
impl AppState {
    pub async fn new(config: Config) -> anyhow::Result<Self> {
        Ok(Self {
            config: config.clone(),
            cache: Arc::new(Mutex::new(RamCache::new(config.ram_budget_mb))),
            auth_cache: AuthCache::default(),
            listener_connected: Arc::new(AtomicBool::new(false)),
            fallbacks: AtomicU64::new(0),
            auth_cache_hits: AtomicU64::new(0),
            auth_cache_misses: AtomicU64::new(0),
            client: reqwest::Client::builder()
                .redirect(reqwest::redirect::Policy::none())
                .pool_max_idle_per_host(128)
                .build()?,
        })
    }
    pub fn start_listener(self: &Arc<Self>) {
        let Some(url) = self.config.database_url.clone() else {
            return;
        };
        let this = Arc::clone(self);
        tokio::spawn(async move {
            let mut backoff = Duration::from_secs(1);
            loop {
                match PgListener::connect(&url).await {
                    Ok(mut listener) => {
                        if let Err(e) = listener.listen("anylist_rm_inval").await {
                            warn!(%e,"read sidecar LISTEN failed");
                            this.listener_connected.store(false, Ordering::Relaxed);
                            this.cache.lock().await.clear();
                            this.auth_cache.disconnect().await;
                        } else {
                            info!("read sidecar invalidation listener connected");
                            this.listener_connected.store(true, Ordering::Relaxed);
                            this.auth_cache.connect().await;
                            backoff = Duration::from_secs(1);
                            loop {
                                match listener.recv().await {
                                    Ok(notification) => {
                                        invalidation::apply(
                                            &this.cache,
                                            &this.auth_cache,
                                            notification.payload(),
                                        )
                                        .await;
                                    }
                                    Err(e) => {
                                        warn!(%e,"read sidecar invalidation listener disconnected");
                                        break;
                                    }
                                }
                            }
                            this.listener_connected.store(false, Ordering::Relaxed);
                            this.cache.lock().await.clear();
                            this.auth_cache.disconnect().await;
                        }
                    }
                    Err(e) => {
                        warn!(%e,"read sidecar could not connect invalidation listener");
                        this.listener_connected.store(false, Ordering::Relaxed);
                        this.cache.lock().await.clear();
                        this.auth_cache.disconnect().await;
                    }
                }
                tokio::time::sleep(backoff).await;
                backoff = (backoff * 2).min(Duration::from_secs(30));
            }
        });
    }
}
use std::time::Duration;

pub async fn health(State(state): State<Arc<AppState>>) -> impl IntoResponse {
    let c = state.cache.lock().await;
    Json(
        json!({"status": if state.listener_connected.load(Ordering::Relaxed) {"healthy"} else {"degraded"}, "listener_connected": state.listener_connected.load(Ordering::Relaxed), "cache_entries": c.entries(), "cache_bytes": c.bytes(), "ram_budget_mb": state.config.ram_budget_mb, "hits": c.hits(), "misses": c.misses(), "fallbacks": state.fallbacks.load(Ordering::Relaxed), "auth_cache_hits": state.auth_cache_hits.load(Ordering::Relaxed), "auth_cache_misses": state.auth_cache_misses.load(Ordering::Relaxed)}),
    )
}

pub async fn handle(State(state): State<Arc<AppState>>, request: Request<Body>) -> Response {
    let path = request.uri().path().to_string();
    let mut cache_fill_key: Option<String> = None;
    if path.starts_with("/api/proxy/") {
        let cookie_name = auth::session_cookie_name(state.config.preview_slot.as_deref())
            .unwrap_or_else(|_| "token".into());
        let auth = auth::classify(
            request.headers(),
            request.uri().query().unwrap_or(""),
            &cookie_name,
            state.config.secret_key.as_deref(),
        );
        if !proxy::allowed_write_or_same_origin(&request, &auth, &state.config) {
            return (
                StatusCode::FORBIDDEN,
                [("x-anylist-sidecar", "fallback")],
                Json(json!({"detail":"Origin does not match server"})),
            )
                .into_response();
        }
        if request.method() == axum::http::Method::GET {
            if let AuthKind::Session {
                user_id,
                session_version,
            } = &auth.kind
            {
                if state.auth_cache.get(*user_id).await == Some(*session_version) {
                    state.auth_cache_hits.fetch_add(1, Ordering::Relaxed);
                } else {
                    state.auth_cache_misses.fetch_add(1, Ordering::Relaxed);
                }
            }
            if matches!(auth.kind, AuthKind::Anonymous)
                && state.listener_connected.load(Ordering::Relaxed)
            {
                if let Some(key) = proxy::supported_cache_key(&request) {
                    if let Some(raw_bytes) =
                        state.cache.lock().await.get_bytes(&CacheKey(key.clone()))
                    {
                        let mut response = Response::new(Body::from(raw_bytes));
                        *response.status_mut() = StatusCode::OK;
                        response.headers_mut().insert(
                            "content-type",
                            axum::http::HeaderValue::from_static("application/json"),
                        );
                        response.headers_mut().insert(
                            "x-anylist-sidecar",
                            axum::http::HeaderValue::from_static("hit"),
                        );
                        response.headers_mut().insert(
                            "cache-control",
                            axum::http::HeaderValue::from_static("private, no-store"),
                        );
                        proxy::apply_security_headers(&mut response);
                        return response;
                    }
                    cache_fill_key = Some(key);
                }
            }
        }
    }
    state.fallbacks.fetch_add(1, Ordering::Relaxed);
    proxy::forward(state, request, cache_fill_key).await
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn disconnected_listener_is_fail_closed() {
        let s = AppState::new(Config {
            host: "127.0.0.1".into(),
            port: 1,
            ram_budget_mb: 1,
            database_url: None,
            secret_key: None,
            preview_slot: None,
            server_url: None,
            additional_public_origins: vec![],
            upstream_frontend_url: "http://127.0.0.1".into(),
            upstream_backend_url: "http://127.0.0.1".into(),
        })
        .await
        .unwrap();
        s.auth_cache.connect().await;
        s.auth_cache.put(1, 2).await;
        s.auth_cache.disconnect().await;
        assert!(s.auth_cache.get(1).await.is_none());
    }

    #[tokio::test]
    async fn cache_fill_hit_and_invalidation_lifecycle() {
        use axum::{routing::any, Router};
        use tokio::net::TcpListener;

        let upstream = Router::new().fallback(any(|| async {
            (
                StatusCode::OK,
                [("content-type", "application/json")],
                r#"{"id":47426,"ok":true}"#,
            )
        }));
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            axum::serve(listener, upstream).await.unwrap();
        });
        let s = Arc::new(
            AppState::new(Config {
                host: "127.0.0.1".into(),
                port: 1,
                ram_budget_mb: 1,
                database_url: None,
                secret_key: None,
                preview_slot: None,
                server_url: Some("https://beta.anylist.win".into()),
                additional_public_origins: vec![],
                upstream_frontend_url: format!("http://{addr}"),
                upstream_backend_url: format!("http://{addr}"),
            })
            .await
            .unwrap(),
        );
        s.listener_connected.store(true, Ordering::Relaxed);

        let req1 = Request::builder()
            .uri("/api/proxy/tracking/title/47426")
            .body(Body::empty())
            .unwrap();
        let res1 = handle(State(Arc::clone(&s)), req1).await;
        assert_eq!(res1.status(), StatusCode::OK);
        assert_eq!(res1.headers()["x-anylist-sidecar"], "miss");

        let req2 = Request::builder()
            .uri("/api/proxy/tracking/title/47426")
            .body(Body::empty())
            .unwrap();
        let res2 = handle(State(Arc::clone(&s)), req2).await;
        assert_eq!(res2.status(), StatusCode::OK);
        assert_eq!(res2.headers()["x-anylist-sidecar"], "hit");

        let removed =
            invalidation::apply(&s.cache, &s.auth_cache, "title_detail|47426|default|1").await;
        assert_eq!(removed, 1);

        let req3 = Request::builder()
            .uri("/api/proxy/tracking/title/47426")
            .body(Body::empty())
            .unwrap();
        let res3 = handle(State(Arc::clone(&s)), req3).await;
        assert_eq!(res3.headers()["x-anylist-sidecar"], "miss");

        let bad_post = Request::builder()
            .method(axum::http::Method::POST)
            .uri("/api/proxy/tracking/catalog/movie/123")
            .header("host", "beta.anylist.win")
            .header("x-forwarded-proto", "https")
            .header("origin", "https://evil.example")
            .body(Body::empty())
            .unwrap();
        let res_post = handle(State(Arc::clone(&s)), bad_post).await;
        assert_eq!(res_post.status(), StatusCode::FORBIDDEN);
    }
}
