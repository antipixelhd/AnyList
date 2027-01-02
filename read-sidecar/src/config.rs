use std::env;

#[derive(Clone, Debug)]
pub struct Config {
    pub host: String,
    pub port: u16,
    pub ram_budget_mb: usize,
    pub db_pool_max: u32,
    pub database_url: Option<String>,
    pub secret_key: Option<String>,
    pub preview_slot: Option<String>,
    pub server_url: Option<String>,
    pub additional_public_origins: Vec<String>,
    pub upstream_frontend_url: String,
    pub upstream_backend_url: String,
}

impl Config {
    pub fn from_env() -> anyhow::Result<Self> {
        let port = env::var("RUST_READ_PORT")
            .unwrap_or_else(|_| "7332".into())
            .parse()?;
        let ram_budget_mb = env::var("RUST_READ_RAM_BUDGET_MB")
            .unwrap_or_else(|_| "256".into())
            .parse()?;
        let db_pool_max = env::var("RUST_READ_DB_POOL_MAX")
            .unwrap_or_else(|_| "24".into())
            .parse()
            .unwrap_or(24);
        let frontend_default = if env::var("PREVIEW_SLOT").ok().as_deref() == Some("beta") {
            "http://127.0.0.1:8001"
        } else {
            "http://127.0.0.1:3000"
        };
        let backend_default = if env::var("PREVIEW_SLOT").ok().as_deref() == Some("beta") {
            "http://127.0.0.1:8101"
        } else {
            "http://127.0.0.1:7331"
        };
        let additional_public_origins = env::var("ADDITIONAL_PUBLIC_ORIGINS")
            .unwrap_or_default()
            .split(',')
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(String::from)
            .collect();
        Ok(Self {
            host: env::var("RUST_READ_HOST").unwrap_or_else(|_| "127.0.0.1".into()),
            port,
            ram_budget_mb,
            db_pool_max,
            database_url: env::var("DATABASE_URL").ok().map(normalize_database_url),
            secret_key: env::var("SECRET_KEY").ok(),
            preview_slot: env::var("PREVIEW_SLOT").ok(),
            server_url: env::var("SERVER_URL").ok(),
            additional_public_origins,
            upstream_frontend_url: env::var("UPSTREAM_FRONTEND_URL")
                .unwrap_or_else(|_| frontend_default.into()),
            upstream_backend_url: env::var("UPSTREAM_BACKEND_URL")
                .unwrap_or_else(|_| backend_default.into()),
        })
    }
}

pub fn normalize_database_url(value: String) -> String {
    value
        .strip_prefix("postgresql+asyncpg://")
        .map_or(value.clone(), |rest| format!("postgresql://{rest}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn normalizes_asyncpg() {
        assert_eq!(
            normalize_database_url("postgresql+asyncpg://u:p@h/db".into()),
            "postgresql://u:p@h/db"
        );
    }
}
