use std::{env, net::SocketAddr, sync::Arc};

use axum::{routing::any, Router};
use tracing::info;

mod app;
mod auth;
mod cache;
mod config;
mod invalidation;
mod overlay;
mod proxy;

use app::AppState;
use config::Config;

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    tracing_subscriber::fmt()
        .with_env_filter(env::var("RUST_LOG").unwrap_or_else(|_| "info".into()))
        .init();
    let config = Config::from_env()?;
    let state = Arc::new(AppState::new(config.clone()).await?);
    state.start_listener();
    let app = Router::new()
        .route("/health", axum::routing::get(app::health))
        .fallback(any(app::handle))
        .with_state(state);
    let addr: SocketAddr = format!("{}:{}", config.host, config.port).parse()?;
    info!(%addr, "anylist read sidecar listening");
    let listener = tokio::net::TcpListener::bind(addr).await?;
    axum::serve(listener, app).await?;
    Ok(())
}
