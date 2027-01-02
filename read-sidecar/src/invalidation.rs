use crate::auth::AuthCache;
use crate::cache::{CacheKey, RamCache};
use std::sync::Arc;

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

pub async fn apply(cache: &Arc<RamCache>, auth_cache: &AuthCache, payload: &str) -> usize {
    let items = parse_payload(payload);
    let mut removed = 0;
    for item in &items {
        match item {
            Invalidation::Auth(id) | Invalidation::User(id) => {
                auth_cache.remove(*id).await;
            }
            Invalidation::All => {
                auth_cache.clear().await;
            }
            _ => {}
        }
    }
    for item in items {
        match item {
            Invalidation::All => {
                removed += cache.entries();
                cache.clear();
            }
            Invalidation::Auth(id) => {
                removed += cache.remove(&CacheKey::auth(id)) as usize;
                removed += cache.remove_prefix(&format!("user:{id}|"));
            }
            Invalidation::Grant(id) => removed += cache.remove(&CacheKey::grant(id)) as usize,
            Invalidation::User(id) => {
                removed += cache.remove_prefix(&format!("user:{id}|"));
            }
            Invalidation::Document {
                namespace,
                identity,
                variant,
                schema_version,
            } => {
                removed += cache.remove(&CacheKey::document(
                    &namespace,
                    &identity,
                    &variant,
                    schema_version,
                )) as usize;
                match namespace.as_str() {
                    "title_detail" | "movie_detail" | "series_detail" | "series_season" => {
                        let base = format!("/api/proxy/tracking/title/{identity}");
                        removed += cache.remove_matching(|k| {
                            k.contains(&format!("{base}?")) || k.contains(&format!("{base}/"))
                        });
                    }
                    "screen_related" => {
                        let needle = format!("/api/proxy/tracking/title/{identity}/related");
                        removed += cache.remove_matching(|k| k.contains(&needle));
                    }
                    "game_detail" | "game_related" => {
                        let cat_needle = format!("/api/proxy/catalogue/entities/{identity}/");
                        let work_needle = format!("/api/proxy/tracking/games/works/{identity}/");
                        removed += cache.remove_matching(|k| {
                            k.contains(&cat_needle) || k.contains(&work_needle)
                        });
                    }
                    "game_browse" | "game_browse_feed" => {
                        removed += cache
                            .remove_matching(|k| k.contains("/api/proxy/tracking/games/browse"));
                    }
                    "browse_sections" | "browse_snapshot" => {
                        removed +=
                            cache.remove_matching(|k| k.contains("/api/proxy/tracking/browse"));
                    }
                    "contributor_details" => {
                        removed += cache
                            .remove_matching(|k| k.contains("/api/proxy/tracking/contributors/"));
                    }
                    "profile_overview" | "profile_favorites" | "profile_social"
                    | "profile_list" => {
                        if let Ok(uid) = identity.parse::<i64>() {
                            removed += cache.remove_prefix(&format!("user:{uid}|"));
                        }
                    }
                    _ => {}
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
