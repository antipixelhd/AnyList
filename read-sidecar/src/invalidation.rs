use crate::auth::AuthCache;
use crate::cache::{CacheKey, RamCache};
use std::sync::Arc;
use tokio::sync::Mutex;

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Invalidation {
    All,
    Document {
        namespace: String,
        identity: String,
        variant: String,
        schema_version: i32,
    },
    Auth(i64),
    Grant(i64),
    User(i64),
}

pub fn parse_payload(payload: &str) -> Vec<Invalidation> {
    payload
        .lines()
        .filter_map(|line| {
            if line == "*" {
                return Some(Invalidation::All);
            }
            let p: Vec<_> = line.split('|').collect();
            match p.as_slice() {
                ["auth", id] => id.parse().ok().map(Invalidation::Auth),
                ["grant", id] => id.parse().ok().map(Invalidation::Grant),
                ["user", id] => id.parse().ok().map(Invalidation::User),
                [namespace, identity, variant, version] => {
                    version
                        .parse()
                        .ok()
                        .map(|schema_version| Invalidation::Document {
                            namespace: (*namespace).into(),
                            identity: (*identity).into(),
                            variant: (*variant).into(),
                            schema_version,
                        })
                }
                _ => None,
            }
        })
        .collect()
}
pub async fn apply(cache: &Arc<Mutex<RamCache>>, auth_cache: &AuthCache, payload: &str) -> usize {
    let items = parse_payload(payload);
    let mut removed = 0;
    for item in &items {
        if let Invalidation::Auth(id) = item {
            auth_cache.remove(*id).await;
        } else if matches!(item, Invalidation::All) {
            auth_cache.clear().await;
        }
    }
    let mut c = cache.lock().await;
    for item in items {
        match item {
            Invalidation::All => {
                removed += c.entries();
                c.clear();
            }
            Invalidation::Auth(id) => {
                removed += c.remove(&CacheKey::auth(id)) as usize;
                removed += c.remove_prefix(&format!("user:{id}|"));
            }
            Invalidation::Grant(id) => removed += c.remove(&CacheKey::grant(id)) as usize,
            Invalidation::User(id) => {
                removed += c.remove_prefix(&format!("user:{id}|"));
            }
            Invalidation::Document {
                namespace,
                identity,
                variant,
                schema_version,
            } => {
                removed += c.remove(&CacheKey::document(
                    &namespace,
                    &identity,
                    &variant,
                    schema_version,
                )) as usize;
                match namespace.as_str() {
                    "title_detail" | "movie_detail" | "series_detail" | "series_season" => {
                        let needle = format!("/api/proxy/tracking/title/{identity}?");
                        removed += c.remove_matching(|k| k.contains(&needle));
                    }
                    "game_browse" | "game_detail" => {
                        removed +=
                            c.remove_matching(|k| k.contains("/api/proxy/tracking/games/browse?"));
                    }
                    "browse_sections" | "browse_snapshot" => {
                        removed += c.remove_matching(|k| k.contains("/api/proxy/tracking/browse"));
                    }
                    "contributor_details" => {
                        removed +=
                            c.remove_matching(|k| k.contains("/api/proxy/tracking/contributors/"));
                    }
                    _ => {
                        removed += c.remove_matching(|k| k.contains("/api/proxy/tracking/browse"));
                    }
                }
            }
        }
    }
    removed
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn parses_exact_payloads() {
        let p = parse_payload("auth|42\ngrant|9\nmovie_detail|3|original|3\n*");
        assert_eq!(p.len(), 4);
        assert!(matches!(p[0], Invalidation::Auth(42)));
        assert!(matches!(
            p[2],
            Invalidation::Document {
                schema_version: 3,
                ..
            }
        ));
    }
}
