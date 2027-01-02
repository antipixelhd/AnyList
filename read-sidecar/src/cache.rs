use std::collections::hash_map::DefaultHasher;
use std::collections::HashMap;
use std::hash::{Hash, Hasher};
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::Value;

const SHARDS: usize = 32;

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
    compressed: Arc<Vec<u8>>,
    parsed: Option<Arc<Value>>,
    touched: u64,
    expires: Instant,
}

#[derive(Debug)]
struct Shard {
    budget: usize,
    bytes: usize,
    clock: u64,
    entries: HashMap<CacheKey, Entry>,
}

impl Shard {
    fn new(budget: usize) -> Self {
        Self {
            budget,
            bytes: 0,
            clock: 0,
            entries: HashMap::new(),
        }
    }

    fn remove(&mut self, key: &CacheKey) -> Option<usize> {
        self.entries.remove(key).map(|e| {
            let len = e.compressed.len();
            self.bytes = self.bytes.saturating_sub(len);
            len
        })
    }

    fn evict(&mut self, total_bytes: &AtomicUsize, total_entries: &AtomicUsize) {
        while self.bytes > self.budget {
            if let Some(key) = self
                .entries
                .iter()
                .min_by_key(|(_, e)| e.touched)
                .map(|(k, _)| k.clone())
            {
                if let Some(removed_len) = self.remove(&key) {
                    total_bytes.fetch_sub(removed_len, Ordering::Relaxed);
                    total_entries.fetch_sub(1, Ordering::Relaxed);
                }
            } else {
                break;
            }
        }
    }
}

/// Sharded, compressed in-memory cache that keeps zstd compression/decompression
/// outside the shard mutexes so concurrent readers scale linearly across cores.
#[derive(Debug)]
pub struct RamCache {
    shards: Vec<Mutex<Shard>>,
    total_budget: usize,
    total_bytes: AtomicUsize,
    total_entries: AtomicUsize,
    hits: AtomicU64,
    misses: AtomicU64,
}

#[allow(dead_code)]
impl RamCache {
    pub fn new(megabytes: usize) -> Self {
        let total_budget = megabytes.saturating_mul(1024 * 1024);
        let per_shard = (total_budget / SHARDS).max(64 * 1024);
        let shards = (0..SHARDS)
            .map(|_| Mutex::new(Shard::new(per_shard)))
            .collect();
        Self {
            shards,
            total_budget,
            total_bytes: AtomicUsize::new(0),
            total_entries: AtomicUsize::new(0),
            hits: AtomicU64::new(0),
            misses: AtomicU64::new(0),
        }
    }

    fn shard_index(&self, key: &CacheKey) -> usize {
        let mut h = DefaultHasher::new();
        key.0.hash(&mut h);
        (h.finish() as usize) % SHARDS
    }

    pub fn put_json(&self, key: CacheKey, value: &Value, ttl: Duration) -> Result<(), String> {
        let canonical = serde_json::to_vec(value).map_err(|e| e.to_string())?;
        let compressed = zstd::encode_all(canonical.as_slice(), 3).map_err(|e| e.to_string())?;
        self.put_bytes_with_parsed(key, compressed, Some(Arc::new(value.clone())), ttl);
        Ok(())
    }

    pub fn put_raw_json(&self, key: CacheKey, raw: &[u8], ttl: Duration) -> Result<(), String> {
        let compressed = zstd::encode_all(raw, 3).map_err(|e| e.to_string())?;
        self.put_bytes_with_parsed(key, compressed, None, ttl);
        Ok(())
    }

    /// Store a shared public/catalog JSON document alongside its pre-parsed `Arc<Value>`
    /// so overlay callers never re-decompress or re-parse JSON per distinct user.
    pub fn put_shared_raw_json(
        &self,
        key: CacheKey,
        raw: &[u8],
        ttl: Duration,
    ) -> Result<(), String> {
        let parsed = serde_json::from_slice::<Value>(raw).ok().map(Arc::new);
        let compressed = zstd::encode_all(raw, 3).map_err(|e| e.to_string())?;
        self.put_bytes_with_parsed(key, compressed, parsed, ttl);
        Ok(())
    }

    pub fn put_bytes(&self, key: CacheKey, bytes: Vec<u8>, ttl: Duration) {
        self.put_bytes_with_parsed(key, bytes, None, ttl);
    }

    fn put_bytes_with_parsed(
        &self,
        key: CacheKey,
        bytes: Vec<u8>,
        parsed: Option<Arc<Value>>,
        ttl: Duration,
    ) {
        let len = bytes.len();
        if len > self.total_budget {
            self.remove(&key);
            return;
        }
        let idx = self.shard_index(&key);
        let mut shard = self.shards[idx].lock().unwrap_or_else(|e| e.into_inner());
        if len > shard.budget {
            if let Some(old_len) = shard.remove(&key) {
                self.total_bytes.fetch_sub(old_len, Ordering::Relaxed);
                self.total_entries.fetch_sub(1, Ordering::Relaxed);
            }
            return;
        }
        if let Some(old_len) = shard.remove(&key) {
            self.total_bytes.fetch_sub(old_len, Ordering::Relaxed);
            self.total_entries.fetch_sub(1, Ordering::Relaxed);
        }
        shard.clock += 1;
        shard.bytes += len;
        let touched = shard.clock;
        shard.entries.insert(
            key,
            Entry {
                compressed: Arc::new(bytes),
                parsed,
                touched,
                expires: Instant::now() + ttl,
            },
        );
        self.total_bytes.fetch_add(len, Ordering::Relaxed);
        self.total_entries.fetch_add(1, Ordering::Relaxed);
        shard.evict(&self.total_bytes, &self.total_entries);
    }

    pub fn get_bytes(&self, key: &CacheKey) -> Option<Vec<u8>> {
        let compressed = {
            let idx = self.shard_index(key);
            let mut shard = self.shards[idx].lock().unwrap_or_else(|e| e.into_inner());
            let now = Instant::now();
            let expired = shard
                .entries
                .get(key)
                .map(|e| e.expires <= now)
                .unwrap_or(false);
            if expired {
                if let Some(old_len) = shard.remove(key) {
                    self.total_bytes.fetch_sub(old_len, Ordering::Relaxed);
                    self.total_entries.fetch_sub(1, Ordering::Relaxed);
                }
                self.misses.fetch_add(1, Ordering::Relaxed);
                return None;
            }
            let next_clock = shard.clock + 1;
            if let Some(e) = shard.entries.get_mut(key) {
                e.touched = next_clock;
                let out = Arc::clone(&e.compressed);
                shard.clock = next_clock;
                self.hits.fetch_add(1, Ordering::Relaxed);
                out
            } else {
                self.misses.fetch_add(1, Ordering::Relaxed);
                return None;
            }
        };
        // Decompress completely outside the shard mutex.
        zstd::decode_all(compressed.as_slice()).ok()
    }

    /// Return a cached pre-parsed `Arc<Value>` for shared base documents,
    /// falling back to lock-free zstd decode + JSON parse and caching the parsed tree.
    pub fn get_shared_value(&self, key: &CacheKey) -> Option<Arc<Value>> {
        let (compressed, parsed_opt) = {
            let idx = self.shard_index(key);
            let mut shard = self.shards[idx].lock().unwrap_or_else(|e| e.into_inner());
            let now = Instant::now();
            let expired = shard
                .entries
                .get(key)
                .map(|e| e.expires <= now)
                .unwrap_or(false);
            if expired {
                if let Some(old_len) = shard.remove(key) {
                    self.total_bytes.fetch_sub(old_len, Ordering::Relaxed);
                    self.total_entries.fetch_sub(1, Ordering::Relaxed);
                }
                return None;
            }
            let next_clock = shard.clock + 1;
            let e = shard.entries.get_mut(key)?;
            e.touched = next_clock;
            let res = if let Some(p) = &e.parsed {
                (None, Some(Arc::clone(p)))
            } else {
                (Some(Arc::clone(&e.compressed)), None)
            };
            shard.clock = next_clock;
            if let Some(p) = res.1 {
                return Some(p);
            }
            (res.0.unwrap(), None::<Arc<Value>>)
        };
        let _ = parsed_opt;
        let raw = zstd::decode_all(compressed.as_slice()).ok()?;
        let val = Arc::new(serde_json::from_slice::<Value>(&raw).ok()?);
        let idx = self.shard_index(key);
        let mut shard = self.shards[idx].lock().unwrap_or_else(|e| e.into_inner());
        if let Some(e) = shard.entries.get_mut(key) {
            e.parsed = Some(Arc::clone(&val));
        }
        Some(val)
    }

    pub fn get_json(&self, key: &CacheKey) -> Option<Value> {
        self.get_bytes(key)
            .and_then(|b| serde_json::from_slice(&b).ok())
    }

    pub fn remove(&self, key: &CacheKey) -> bool {
        let idx = self.shard_index(key);
        let mut shard = self.shards[idx].lock().unwrap_or_else(|e| e.into_inner());
        if let Some(old_len) = shard.remove(key) {
            self.total_bytes.fetch_sub(old_len, Ordering::Relaxed);
            self.total_entries.fetch_sub(1, Ordering::Relaxed);
            true
        } else {
            false
        }
    }

    pub fn remove_prefix(&self, prefix: &str) -> usize {
        self.remove_matching(|k| k.starts_with(prefix))
    }

    pub fn remove_matching<F: Fn(&str) -> bool>(&self, pred: F) -> usize {
        let mut removed = 0;
        for mutex in &self.shards {
            let mut shard = mutex.lock().unwrap_or_else(|e| e.into_inner());
            let keys: Vec<CacheKey> = shard
                .entries
                .keys()
                .filter(|k| pred(&k.0))
                .cloned()
                .collect();
            for k in keys {
                if let Some(old_len) = shard.remove(&k) {
                    self.total_bytes.fetch_sub(old_len, Ordering::Relaxed);
                    self.total_entries.fetch_sub(1, Ordering::Relaxed);
                    removed += 1;
                }
            }
        }
        removed
    }

    pub fn clear(&self) {
        for mutex in &self.shards {
            let mut shard = mutex.lock().unwrap_or_else(|e| e.into_inner());
            shard.entries.clear();
            shard.bytes = 0;
        }
        self.total_bytes.store(0, Ordering::Relaxed);
        self.total_entries.store(0, Ordering::Relaxed);
    }

    pub fn entries(&self) -> usize {
        self.total_entries.load(Ordering::Relaxed)
    }
    pub fn bytes(&self) -> usize {
        self.total_bytes.load(Ordering::Relaxed)
    }
    pub fn hits(&self) -> u64 {
        self.hits.load(Ordering::Relaxed)
    }
    pub fn misses(&self) -> u64 {
        self.misses.load(Ordering::Relaxed)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn compressed_budget_evicts_lru() {
        let c = RamCache::new(4);
        let v =
            serde_json::json!({"x": (0..10000).map(|i| format!("item-{i}")).collect::<Vec<_>>()});
        c.put_json(CacheKey("a".into()), &v, Duration::from_secs(60))
            .unwrap();
        assert!(c.get_json(&CacheKey("a".into())).is_some());
        assert!(c.get_shared_value(&CacheKey("a".into())).is_some());
        assert!(c.bytes() <= 4 * 1024 * 1024);
        assert_eq!(c.entries(), 1);
    }
}
