use std::collections::HashMap;
use std::time::{Duration, Instant};

use serde_json::Value;

#[derive(Clone, Debug, Hash, Eq, PartialEq)]
pub struct CacheKey(pub String);
impl CacheKey {
    pub fn document(namespace: &str, identity: &str, variant: &str, schema_version: i32) -> Self {
        Self(format!("{namespace}|{identity}|{variant}|{schema_version}"))
    }
    pub fn auth(id: i64) -> Self {
        Self(format!("auth|{id}"))
    }
    pub fn grant(id: i64) -> Self {
        Self(format!("grant|{id}"))
    }
}
#[derive(Clone, Debug)]
struct Entry {
    bytes: Vec<u8>,
    touched: u64,
    expires: Instant,
}
#[derive(Debug)]
#[allow(dead_code)]
pub struct RamCache {
    budget: usize,
    bytes: usize,
    clock: u64,
    entries: HashMap<CacheKey, Entry>,
    hits: u64,
    misses: u64,
}
#[allow(dead_code)]
impl RamCache {
    pub fn new(megabytes: usize) -> Self {
        Self {
            budget: megabytes.saturating_mul(1024 * 1024),
            bytes: 0,
            clock: 0,
            entries: HashMap::new(),
            hits: 0,
            misses: 0,
        }
    }
    pub fn put_json(&mut self, key: CacheKey, value: &Value, ttl: Duration) -> Result<(), String> {
        let canonical = serde_json::to_vec(value).map_err(|e| e.to_string())?;
        let compressed = zstd::encode_all(canonical.as_slice(), 3).map_err(|e| e.to_string())?;
        self.put_bytes(key, compressed, ttl);
        Ok(())
    }
    pub fn put_bytes(&mut self, key: CacheKey, bytes: Vec<u8>, ttl: Duration) {
        if bytes.len() > self.budget {
            self.entries.remove(&key);
            return;
        }
        if let Some(old) = self.entries.remove(&key) {
            self.bytes = self.bytes.saturating_sub(old.bytes.len());
        }
        self.clock += 1;
        self.bytes += bytes.len();
        self.entries.insert(
            key,
            Entry {
                bytes,
                touched: self.clock,
                expires: Instant::now() + ttl,
            },
        );
        self.evict();
    }
    pub fn get_bytes(&mut self, key: &CacheKey) -> Option<Vec<u8>> {
        let now = Instant::now();
        let expired = self
            .entries
            .get(key)
            .map(|e| e.expires <= now)
            .unwrap_or(false);
        if expired {
            self.remove(key);
            self.misses += 1;
            return None;
        }
        let entry = self.entries.get_mut(key);
        if let Some(e) = entry {
            self.clock += 1;
            e.touched = self.clock;
            self.hits += 1;
            zstd::decode_all(e.bytes.as_slice()).ok()
        } else {
            self.misses += 1;
            None
        }
    }
    pub fn put_raw_json(&mut self, key: CacheKey, raw: &[u8], ttl: Duration) -> Result<(), String> {
        let compressed = zstd::encode_all(raw, 3).map_err(|e| e.to_string())?;
        self.put_bytes(key, compressed, ttl);
        Ok(())
    }
    pub fn remove_prefix(&mut self, prefix: &str) -> usize {
        self.remove_matching(|k| k.starts_with(prefix))
    }
    pub fn remove_matching<F: Fn(&str) -> bool>(&mut self, pred: F) -> usize {
        let keys: Vec<CacheKey> = self
            .entries
            .keys()
            .filter(|k| pred(&k.0))
            .cloned()
            .collect();
        let mut removed = 0;
        for k in keys {
            if self.remove(&k) {
                removed += 1;
            }
        }
        removed
    }
    pub fn get_json(&mut self, key: &CacheKey) -> Option<Value> {
        self.get_bytes(key)
            .and_then(|b| serde_json::from_slice(&b).ok())
    }
    pub fn remove(&mut self, key: &CacheKey) -> bool {
        if let Some(e) = self.entries.remove(key) {
            self.bytes = self.bytes.saturating_sub(e.bytes.len());
            true
        } else {
            false
        }
    }
    pub fn clear(&mut self) {
        self.entries.clear();
        self.bytes = 0;
    }
    fn evict(&mut self) {
        while self.bytes > self.budget {
            if let Some(key) = self
                .entries
                .iter()
                .min_by_key(|(_, e)| e.touched)
                .map(|(k, _)| k.clone())
            {
                self.remove(&key);
            } else {
                break;
            }
        }
    }
    pub fn entries(&self) -> usize {
        self.entries.len()
    }
    pub fn bytes(&self) -> usize {
        self.bytes
    }
    pub fn hits(&self) -> u64 {
        self.hits
    }
    pub fn misses(&self) -> u64 {
        self.misses
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn compressed_budget_evicts_lru() {
        let mut c = RamCache::new(1);
        let v = serde_json::json!({"x":"a".repeat(800_000)});
        c.put_json(CacheKey("a".into()), &v, Duration::from_secs(60))
            .unwrap();
        let _ = c.get_json(&CacheKey("a".into()));
        c.put_json(
            CacheKey("b".into()),
            &serde_json::json!({"x":"b".repeat(800_000)}),
            Duration::from_secs(60),
        )
        .unwrap();
        assert!(c.bytes() <= 1024 * 1024);
        assert!(c.entries() <= 2);
    }
}
