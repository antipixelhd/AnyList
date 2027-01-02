use std::{env, net::SocketAddr, sync::Arc};

use axum::{routing::any, Router};
use tracing::info;

mod app;
mod auth;
mod cache;
mod config;
mod direct;
mod invalidation;
mod overlay;
mod proxy;

use app::AppState;
use config::Config;

async fn bind_listener(addr: SocketAddr) -> anyhow::Result<tokio::net::TcpListener> {
    let socket = match addr {
        SocketAddr::V4(_) => tokio::net::TcpSocket::new_v4()?,
        SocketAddr::V6(_) => tokio::net::TcpSocket::new_v6()?,
    };
    socket.set_reuseaddr(true)?;
    socket.bind(addr)?;
    Ok(socket.listen(2048)?)
}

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
    info!(%addr, ram_budget_mb = config.ram_budget_mb, db_pool_max = config.db_pool_max, "anylist read sidecar listening");
    let listener = bind_listener(addr).await?;
    axum::serve(listener, app).await?;
    Ok(())
}
