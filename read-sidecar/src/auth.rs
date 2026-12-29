use std::collections::HashMap;
use std::sync::Arc;
use std::time::{Duration, Instant};

use axum::http::{HeaderMap, Method};
use jsonwebtoken::{decode, Algorithm, DecodingKey, Validation};
use serde::Deserialize;
use tokio::sync::RwLock;

#[derive(Clone, Debug, Deserialize)]
#[allow(dead_code)]
pub struct Claims {
    pub exp: usize,
    pub sub: serde_json::Value,
    #[serde(default)]
    pub session_version: i32,
    #[serde(rename = "type", default)]
    pub token_type: Option<String>,
    #[serde(default)]
    pub jti: Option<serde_json::Value>,
    #[serde(default)]
    pub scope: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum AuthKind {
    Anonymous,
    Session { user_id: i64, session_version: i32 },
    Device { user_id: i64, grant_id: i64 },
    ApiKey,
}

#[derive(Clone, Debug)]
#[allow(dead_code)]
pub struct AuthResult {
    pub kind: AuthKind,
    pub token: Option<String>,
}

pub fn session_cookie_name(slot: Option<&str>) -> Result<String, String> {
    match slot {
        None => Ok("token".into()),
        Some(value)
            if value == "beta"
                || (value.starts_with("development-")
                    && value[12..].parse::<u64>().map(|n| n > 0).unwrap_or(false)) =>
        {
            Ok(format!("anylist_{}_token", value.replace('-', "_")))
        }
        Some(_) => Err("Invalid PREVIEW_SLOT".into()),
    }
}

pub fn extract_cookie(value: Option<&str>, target: &str) -> Option<String> {
    value?
        .split(';')
        .filter_map(|part| part.trim().split_once('='))
        .find_map(|(name, raw)| {
            if name.trim() != target {
                return None;
            }
            let raw = raw.trim().trim_matches('"');
            Some(percent_decode(raw).unwrap_or_else(|| raw.to_string()))
        })
}
fn percent_decode(value: &str) -> Option<String> {
    percent_encoding::percent_decode_str(value)
        .decode_utf8()
        .ok()
        .map(|s| s.into_owned())
}

pub fn verify_jwt(token: &str, secret: &str) -> Result<Claims, String> {
    let mut validation = Validation::new(Algorithm::HS256);
    validation.validate_exp = true;
    let data = decode::<Claims>(
        token,
        &DecodingKey::from_secret(secret.as_bytes()),
        &validation,
    )
    .map_err(|_| "invalid token".to_string())?;
    let claims = data.claims;
    let sub = as_i64(&claims.sub).ok_or_else(|| "invalid sub".to_string())?;
    if sub <= 0 {
        return Err("invalid sub".into());
    }
    if let Some(kind) = &claims.token_type {
        if kind != "device" {
            return Err("invalid token type".into());
        }
    }
    if claims.token_type.as_deref() == Some("device")
        && (claims.jti.as_ref().and_then(as_i64).is_none())
    {
        return Err("invalid device grant".into());
    }
    Ok(claims)
}
fn as_i64(value: &serde_json::Value) -> Option<i64> {
    value
        .as_i64()
        .or_else(|| value.as_str().and_then(|s| s.parse().ok()))
}

pub fn is_same_origin(
    headers: &HeaderMap,
    server_url: Option<&str>,
    additional: &[String],
) -> bool {
    let origin = match headers.get("origin").and_then(|v| v.to_str().ok()) {
        Some(v) => v,
        None => return false,
    };
    let host = headers
        .get("host")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("localhost");
    let proto = headers
        .get("x-forwarded-proto")
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.split(',').next())
        .unwrap_or("http")
        .trim();
    let forwarded = headers
        .get("x-forwarded-host")
        .and_then(|v| v.to_str().ok());
    let configured = server_url
        .into_iter()
        .chain(additional.iter().map(String::as_str))
        .filter_map(|s| url::Url::parse(s).ok())
        .find(|u| {
            u.host_str() == Some(host) || Some(u.host_str().unwrap_or_default()) == forwarded
        });
    configured
        .map(|u| u.origin().ascii_serialization() == origin)
        .unwrap_or_else(|| format!("{proto}://{host}") == origin)
}

pub fn requires_same_origin(
    method: &Method,
    path: &str,
    has_session: bool,
    has_bearer: bool,
) -> bool {
    if matches!(*method, Method::GET | Method::HEAD | Method::OPTIONS) {
        return false;
    }
    if !has_bearer && path.starts_with("/api/proxy/tracking/catalog/") {
        return true;
    }
    !path.starts_with("/api/proxy/") || (has_session && !has_bearer)
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SessionMeta {
    pub session_version: i32,
    pub can_access_games: bool,
    pub default_discovery_prefs: bool,
    pub has_streaming_library: bool,
}

#[derive(Clone, Default)]
pub struct AuthCache {
    entries: Arc<RwLock<HashMap<i64, (Instant, SessionMeta)>>>,
    pub healthy: Arc<RwLock<bool>>,
}
#[allow(dead_code)]
impl AuthCache {
    pub async fn clear(&self) {
        self.entries.write().await.clear();
    }
    pub async fn remove(&self, user: i64) {
        self.entries.write().await.remove(&user);
    }
    pub async fn disconnect(&self) {
        *self.healthy.write().await = false;
        self.clear().await;
    }
    pub async fn connect(&self) {
        *self.healthy.write().await = true;
        self.clear().await;
    }
    pub async fn get(&self, user: i64) -> Option<SessionMeta> {
        if !*self.healthy.read().await {
            return None;
        };
        self.entries
            .read()
            .await
            .get(&user)
            .and_then(|(at, v)| (at.elapsed() < Duration::from_secs(300)).then(|| v.clone()))
    }
    pub async fn put(&self, user: i64, meta: SessionMeta) {
        if *self.healthy.read().await {
            self.entries
                .write()
                .await
                .insert(user, (Instant::now(), meta));
        }
    }
}

pub fn classify(
    headers: &HeaderMap,
    query: &str,
    cookie_name: &str,
    secret: Option<&str>,
) -> AuthResult {
    let bearer = headers
        .get("authorization")
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.strip_prefix("Bearer "))
        .map(str::to_string);
    let cookie = extract_cookie(
        headers.get("cookie").and_then(|v| v.to_str().ok()),
        cookie_name,
    );
    let token = bearer.clone().or(cookie);
    if let (Some(t), Some(key)) = (token.as_deref(), secret) {
        if let Ok(claims) = verify_jwt(t, key) {
            let uid = as_i64(&claims.sub).unwrap();
            if claims.token_type.as_deref() == Some("device") {
                return AuthResult {
                    kind: AuthKind::Device {
                        user_id: uid,
                        grant_id: as_i64(claims.jti.as_ref().unwrap()).unwrap(),
                    },
                    token: Some(t.into()),
                };
            }
            return AuthResult {
                kind: AuthKind::Session {
                    user_id: uid,
                    session_version: claims.session_version,
                },
                token: Some(t.into()),
            };
        }
    }
    let query_api = url::form_urlencoded::parse(query.as_bytes())
        .find(|(k, _)| k == "api_key")
        .map(|(_, v)| v.into_owned());
    if query_api.is_some() || headers.contains_key("x-api-key") {
        return AuthResult {
            kind: AuthKind::ApiKey,
            token: None,
        };
    }
    AuthResult {
        kind: AuthKind::Anonymous,
        token: None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::{Duration as ChronoDuration, Utc};
    use jsonwebtoken::{encode, EncodingKey, Header};
    #[test]
    fn cookie_names() {
        assert_eq!(session_cookie_name(None).unwrap(), "token");
        assert_eq!(
            session_cookie_name(Some("development-2")).unwrap(),
            "anylist_development_2_token"
        );
        assert!(session_cookie_name(Some("prod")).is_err());
    }
    #[test]
    fn csrf_origin() {
        let mut h = HeaderMap::new();
        h.insert("origin", "https://anylist.win".parse().unwrap());
        h.insert("host", "anylist.win".parse().unwrap());
        assert!(is_same_origin(&h, Some("https://anylist.win"), &[]));
    }
    #[test]
    fn jwt_cases() {
        let secret = "exact secret";
        let mk = |exp| {
            encode(
                &Header::default(),
                &serde_json::json!({"sub":"7","exp":exp,"session_version":2}),
                &EncodingKey::from_secret(secret.as_bytes()),
            )
            .unwrap()
        };
        let valid = mk((Utc::now() + ChronoDuration::minutes(1)).timestamp() as usize);
        assert_eq!(verify_jwt(&valid, secret).unwrap().session_version, 2);
        let expired = mk((Utc::now() - ChronoDuration::minutes(5)).timestamp() as usize);
        assert!(verify_jwt(&expired, secret).is_err());
        let mut bad = valid.clone();
        bad.push('x');
        assert!(verify_jwt(&bad, secret).is_err());
        let device=encode(&Header::default(), &serde_json::json!({"sub":7,"exp":(Utc::now()+ChronoDuration::minutes(1)).timestamp(),"type":"device","jti":3}), &EncodingKey::from_secret(secret.as_bytes())).unwrap();
        assert_eq!(
            verify_jwt(&device, secret).unwrap().token_type.as_deref(),
            Some("device")
        );
    }
}
