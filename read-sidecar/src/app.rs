use axum::{
    body::Body,
    extract::State,
    http::{Request, StatusCode},
    response::{IntoResponse, Json, Response},
};
use serde_json::json;
use sqlx::postgres::{PgListener, PgPoolOptions};
use sqlx::PgPool;
use std::collections::HashMap;
use std::sync::{
    atomic::{AtomicBool, AtomicU64, Ordering},
    Arc,
};
use std::time::Duration;
use tokio::sync::{Mutex, Notify};
use tracing::{info, warn};

use crate::{
    auth::{self, AuthCache, AuthKind, SessionMeta},
    cache::{CacheKey, RamCache},
    config::Config,
    invalidation, overlay, proxy,
};

pub struct AppState {
    pub config: Config,
    pub cache: Arc<Mutex<RamCache>>,
    pub auth_cache: AuthCache,
    pub pool: Option<PgPool>,
    pub inflight: Arc<Mutex<HashMap<String, Arc<Notify>>>>,
    pub listener_connected: Arc<AtomicBool>,
    pub fallbacks: AtomicU64,
    pub overlay_hits: AtomicU64,
    pub auth_cache_hits: AtomicU64,
    pub auth_cache_misses: AtomicU64,
    pub client: reqwest::Client,
}
impl AppState {
    pub async fn new(config: Config) -> anyhow::Result<Self> {
        let pool = match config.database_url.as_deref() {
            Some(url) => PgPoolOptions::new()
                .max_connections(16)
                .acquire_timeout(Duration::from_secs(2))
                .connect_lazy(url)
                .ok(),
            None => None,
        };
        Ok(Self {
            config: config.clone(),
            cache: Arc::new(Mutex::new(RamCache::new(config.ram_budget_mb))),
            auth_cache: AuthCache::default(),
            pool,
            inflight: Arc::new(Mutex::new(HashMap::new())),
            listener_connected: Arc::new(AtomicBool::new(false)),
            fallbacks: AtomicU64::new(0),
            overlay_hits: AtomicU64::new(0),
            auth_cache_hits: AtomicU64::new(0),
            auth_cache_misses: AtomicU64::new(0),
            client: reqwest::Client::builder()
                .redirect(reqwest::redirect::Policy::none())
                .pool_max_idle_per_host(128)
                .build()?,
        })
    }

    pub async fn verify_session(&self, user_id: i64, session_version: i32) -> Option<SessionMeta> {
        if let Some(meta) = self.auth_cache.get(user_id).await {
            self.auth_cache_hits.fetch_add(1, Ordering::Relaxed);
            return (meta.session_version == session_version).then_some(meta);
        }
        self.auth_cache_misses.fetch_add(1, Ordering::Relaxed);
        let pool = self.pool.as_ref()?;
        let row: Result<Option<(i32, bool, bool, bool)>, _> = sqlx::query_as(
            r#"
            SELECT u.session_version,
                   (u.is_admin OR u.games_access) AS can_access_games,
                   (us.user_id IS NULL OR NOT (
                       COALESCE(us.preferences, '{}'::jsonb) ?| ARRAY['show_anime', 'excluded_genres', 'min_runtime', 'region', 'hide_erotic_games']
                   )) AS default_discovery_prefs,
                   EXISTS(SELECT 1 FROM media_server_connections msc WHERE msc.user_id = u.id) AS has_streaming_library
            FROM users u
            LEFT JOIN user_settings us ON us.user_id = u.id
            WHERE u.id = $1
            "#,
        )
        .bind(user_id)
        .fetch_optional(pool)
        .await;
        match row {
            Ok(Some((
                db_version,
                can_access_games,
                default_discovery_prefs,
                has_streaming_library,
            ))) => {
                let meta = SessionMeta {
                    session_version: db_version,
                    can_access_games,
                    default_discovery_prefs,
                    has_streaming_library,
                };
                if self.listener_connected.load(Ordering::Relaxed) {
                    self.auth_cache.put(user_id, meta.clone()).await;
                }
                (db_version == session_version).then_some(meta)
            }
            _ => None,
        }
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
pub async fn health(State(state): State<Arc<AppState>>) -> impl IntoResponse {
    let c = state.cache.lock().await;
    Json(
        json!({"status": if state.listener_connected.load(Ordering::Relaxed) {"healthy"} else {"degraded"}, "listener_connected": state.listener_connected.load(Ordering::Relaxed), "cache_entries": c.entries(), "cache_bytes": c.bytes(), "ram_budget_mb": state.config.ram_budget_mb, "hits": c.hits(), "misses": c.misses(), "overlay_hits": state.overlay_hits.load(Ordering::Relaxed), "fallbacks": state.fallbacks.load(Ordering::Relaxed), "auth_cache_hits": state.auth_cache_hits.load(Ordering::Relaxed), "auth_cache_misses": state.auth_cache_misses.load(Ordering::Relaxed)}),
    )
}

fn build_cached_response(raw_bytes: Vec<u8>, hit_label: &'static str) -> Response {
    let mut response = Response::new(Body::from(raw_bytes));
    *response.status_mut() = StatusCode::OK;
    response.headers_mut().insert(
        "content-type",
        axum::http::HeaderValue::from_static("application/json"),
    );
    response.headers_mut().insert(
        "x-anylist-sidecar",
        axum::http::HeaderValue::from_static(hit_label),
    );
    response.headers_mut().insert(
        "cache-control",
        axum::http::HeaderValue::from_static("private, no-store"),
    );
    proxy::apply_security_headers(&mut response);
    response
}

struct ResolvedCache {
    full_key: String,
    hit_label: &'static str,
    miss_label: &'static str,
    session_ctx: Option<(i64, SessionMeta)>,
}

pub async fn handle(State(state): State<Arc<AppState>>, request: Request<Body>) -> Response {
    let path = request.uri().path().to_string();
    let method = request.method().clone();
    let mut cache_fill_key: Option<String> = None;
    let mut miss_label: &'static str = "miss";
    let mut evict_user_id: Option<i64> = None;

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
        if method != axum::http::Method::GET && method != axum::http::Method::HEAD {
            if let AuthKind::Session { user_id, .. } | AuthKind::Device { user_id, .. } = auth.kind
            {
                state
                    .cache
                    .lock()
                    .await
                    .remove_prefix(&format!("user:{user_id}|"));
                evict_user_id = Some(user_id);
            }
        } else if method == axum::http::Method::GET
            && state.listener_connected.load(Ordering::Relaxed)
        {
            if let Some(route_key) = proxy::supported_cache_key(&request) {
                let resolved_cache = match auth.kind {
                    AuthKind::Anonymous => Some(ResolvedCache {
                        full_key: route_key.clone(),
                        hit_label: "hit",
                        miss_label: "miss",
                        session_ctx: None,
                    }),
                    AuthKind::Session {
                        user_id,
                        session_version,
                    } => state
                        .verify_session(user_id, session_version)
                        .await
                        .map(|meta| ResolvedCache {
                            full_key: format!("user:{user_id}|{route_key}"),
                            hit_label: "hit-auth",
                            miss_label: "miss-auth",
                            session_ctx: Some((user_id, meta)),
                        }),
                    _ => None,
                };
                if let Some(ResolvedCache {
                    full_key,
                    hit_label: hit_lbl,
                    miss_label: miss_lbl,
                    session_ctx,
                }) = resolved_cache
                {
                    if let Some(raw_bytes) = state
                        .cache
                        .lock()
                        .await
                        .get_bytes(&CacheKey(full_key.clone()))
                    {
                        return build_cached_response(raw_bytes, hit_lbl);
                    }
                    if let Some(pool) = state.pool.as_ref() {
                        if path.ends_with("/stats/overview")
                            && path.starts_with("/api/proxy/tracking/profile/")
                        {
                            let viewer_id = session_ctx.as_ref().map(|(uid, _)| *uid);
                            if let Some(direct_bytes) = overlay::try_direct_profile_stats_overview(
                                pool,
                                &path,
                                request.uri().query(),
                                viewer_id,
                            )
                            .await
                            {
                                let ttl = proxy::jittered_ttl(&full_key);
                                let _ = state.cache.lock().await.put_raw_json(
                                    CacheKey(full_key),
                                    &direct_bytes,
                                    ttl,
                                );
                                state.overlay_hits.fetch_add(1, Ordering::Relaxed);
                                return build_cached_response(direct_bytes, "hit-overlay");
                            }
                        }
                    }
                    if let (Some((user_id, meta)), Some(pool)) = (session_ctx, state.pool.as_ref())
                    {
                        let public_bytes = state
                            .cache
                            .lock()
                            .await
                            .get_bytes(&CacheKey(route_key.clone()));
                        if let Some(pub_bytes) = public_bytes {
                            if let Some(overlaid) = overlay::try_overlay_from_public(
                                pool, &path, user_id, &meta, &pub_bytes,
                            )
                            .await
                            {
                                let ttl = proxy::jittered_ttl(&full_key);
                                let _ = state.cache.lock().await.put_raw_json(
                                    CacheKey(full_key),
                                    &overlaid,
                                    ttl,
                                );
                                state.overlay_hits.fetch_add(1, Ordering::Relaxed);
                                return build_cached_response(overlaid, "hit-overlay");
                            }
                        }
                    }
                    let waiter = {
                        let mut inflight = state.inflight.lock().await;
                        if let Some(existing) = inflight.get(&full_key) {
                            Some(Arc::clone(existing))
                        } else {
                            inflight.insert(full_key.clone(), Arc::new(Notify::new()));
                            None
                        }
                    };
                    if let Some(notify) = waiter {
                        let _ =
                            tokio::time::timeout(Duration::from_secs(5), notify.notified()).await;
                        if let Some(raw_bytes) = state
                            .cache
                            .lock()
                            .await
                            .get_bytes(&CacheKey(full_key.clone()))
                        {
                            return build_cached_response(raw_bytes, hit_lbl);
                        }
                    } else {
                        cache_fill_key = Some(full_key);
                        miss_label = miss_lbl;
                    }
                }
            }
        }
    }

    state.fallbacks.fetch_add(1, Ordering::Relaxed);
    let inflight_key = cache_fill_key.clone();
    let response = proxy::forward(Arc::clone(&state), request, cache_fill_key, miss_label).await;
    if let Some(key) = inflight_key {
        if let Some(notify) = state.inflight.lock().await.remove(&key) {
            notify.notify_waiters();
        }
    }
    if let Some(user_id) = evict_user_id {
        state
            .cache
            .lock()
            .await
            .remove_prefix(&format!("user:{user_id}|"));
    }
    response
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
        s.auth_cache
            .put(
                1,
                SessionMeta {
                    session_version: 2,
                    can_access_games: true,
                    default_discovery_prefs: true,
                    has_streaming_library: false,
                },
            )
            .await;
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

    #[tokio::test]
    async fn signed_in_cache_is_viewer_isolated_and_evicts_on_write_or_notify() {
        use axum::{routing::any, Router};
        use chrono::{Duration as ChronoDuration, Utc};
        use jsonwebtoken::{encode, EncodingKey, Header};
        use tokio::net::TcpListener;

        let calls = Arc::new(AtomicU64::new(0));
        let calls_ref = Arc::clone(&calls);
        let upstream = Router::new().fallback(any(move |req: Request<Body>| {
            let calls_ref = Arc::clone(&calls_ref);
            async move {
                let n = calls_ref.fetch_add(1, Ordering::SeqCst) + 1;
                let has_auth = req.headers().contains_key("authorization");
                (
                    StatusCode::OK,
                    [("content-type", "application/json")],
                    format!(r#"{{"call":{n},"auth":{has_auth}}}"#),
                )
            }
        }));
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            axum::serve(listener, upstream).await.unwrap();
        });

        let secret = "test-secret-key-for-signed-in-isolation";
        let s = Arc::new(
            AppState::new(Config {
                host: "127.0.0.1".into(),
                port: 1,
                ram_budget_mb: 1,
                database_url: None,
                secret_key: Some(secret.into()),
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
        s.auth_cache.connect().await;
        s.auth_cache
            .put(
                10,
                SessionMeta {
                    session_version: 1,
                    can_access_games: true,
                    default_discovery_prefs: true,
                    has_streaming_library: false,
                },
            )
            .await;
        s.auth_cache
            .put(
                20,
                SessionMeta {
                    session_version: 1,
                    can_access_games: true,
                    default_discovery_prefs: true,
                    has_streaming_library: false,
                },
            )
            .await;

        let exp = (Utc::now() + ChronoDuration::minutes(10)).timestamp() as usize;
        let tok1 = encode(
            &Header::default(),
            &json!({"sub": 10, "session_version": 1, "exp": exp}),
            &EncodingKey::from_secret(secret.as_bytes()),
        )
        .unwrap();
        let tok2 = encode(
            &Header::default(),
            &json!({"sub": 20, "session_version": 1, "exp": exp}),
            &EncodingKey::from_secret(secret.as_bytes()),
        )
        .unwrap();

        // User 10 miss-auth -> hit-auth
        let r1 = handle(
            State(Arc::clone(&s)),
            Request::builder()
                .uri("/api/proxy/tracking/title/47426")
                .header("authorization", format!("Bearer {tok1}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await;
        assert_eq!(r1.headers()["x-anylist-sidecar"], "miss-auth");

        let r1_hit = handle(
            State(Arc::clone(&s)),
            Request::builder()
                .uri("/api/proxy/tracking/title/47426")
                .header("authorization", format!("Bearer {tok1}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await;
        assert_eq!(r1_hit.headers()["x-anylist-sidecar"], "hit-auth");

        // User 20 MUST NOT get User 10's cached entry (viewer isolation!)
        let r2 = handle(
            State(Arc::clone(&s)),
            Request::builder()
                .uri("/api/proxy/tracking/title/47426")
                .header("authorization", format!("Bearer {tok2}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await;
        assert_eq!(r2.headers()["x-anylist-sidecar"], "miss-auth");

        // User 10 mutation evicts ONLY User 10's cache
        let _w = handle(
            State(Arc::clone(&s)),
            Request::builder()
                .method(axum::http::Method::POST)
                .uri("/api/proxy/tracking/entries")
                .header("authorization", format!("Bearer {tok1}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await;

        let r1_after = handle(
            State(Arc::clone(&s)),
            Request::builder()
                .uri("/api/proxy/tracking/title/47426")
                .header("authorization", format!("Bearer {tok1}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await;
        assert_eq!(r1_after.headers()["x-anylist-sidecar"], "miss-auth");

        // User 20 is still warm, then evicted by push `user|20`
        let r2_still_hit = handle(
            State(Arc::clone(&s)),
            Request::builder()
                .uri("/api/proxy/tracking/title/47426")
                .header("authorization", format!("Bearer {tok2}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await;
        assert_eq!(r2_still_hit.headers()["x-anylist-sidecar"], "hit-auth");

        let removed = invalidation::apply(&s.cache, &s.auth_cache, "user|20").await;
        assert_eq!(removed, 1);
    }
}
