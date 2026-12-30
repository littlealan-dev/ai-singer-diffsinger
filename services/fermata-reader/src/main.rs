mod reader;

use axum::{
    body::Bytes,
    extract::{rejection::BytesRejection, DefaultBodyLimit, State},
    http::StatusCode,
    middleware,
    response::{IntoResponse, Response},
    routing::{get, post},
    Json, Router,
};
use serde_json::{json, value::RawValue};
use std::{env, process, sync::Arc, time::Duration};
use tokio::{
    net::TcpListener,
    sync::{Notify, Semaphore},
    task::JoinError,
    time::timeout,
};

const MAX_BYTES: usize = 20 * 1024 * 1024;
const READ_LIMIT: Duration = Duration::from_secs(25);

#[derive(Clone)]
struct Reader {
    slot: Arc<Semaphore>,
    shutdown: Arc<Notify>,
    limit: Duration,
}

fn error(status: StatusCode, code: &str) -> Response {
    (status, Json(json!({"code": code}))).into_response()
}

/// The original error goes along for the backend's log. The backend never shows it to the user.
fn failure(status: StatusCode, code: &str, detail: impl ToString) -> Response {
    (
        status,
        Json(json!({"code": code, "detail": detail.to_string()})),
    )
        .into_response()
}

/// What the parser said as it panicked.
fn crashed(e: JoinError) -> Response {
    let detail = match e.try_into_panic() {
        Ok(panic) => match (panic.downcast_ref::<String>(), panic.downcast_ref::<&str>()) {
            (Some(text), _) => text.clone(),
            (_, Some(text)) => text.to_string(),
            _ => "panic without a message".to_string(),
        },
        Err(e) => e.to_string(),
    };
    failure(StatusCode::INTERNAL_SERVER_ERROR, "read_crashed", detail)
}

fn review(pdf: &[u8]) -> Response {
    match reader::read(pdf) {
        Ok(value) => Json(value).into_response(),
        Err(e) => failure(StatusCode::INTERNAL_SERVER_ERROR, "read_crashed", e),
    }
}

fn facts(pdf: &[u8]) -> Response {
    match fm_vector::sig246_facts(pdf) {
        // Validate the generated JSON but preserve the reference output byte for byte.
        Ok(body) => match serde_json::from_str::<&RawValue>(&body) {
            Ok(_) => (
                [(axum::http::header::CONTENT_TYPE, "application/json")],
                body,
            )
                .into_response(),
            Err(e) => failure(StatusCode::INTERNAL_SERVER_ERROR, "read_crashed", e),
        },
        Err(e) => failure(StatusCode::UNPROCESSABLE_ENTITY, "unreadable", e),
    }
}

type Parser = fn(&[u8]) -> Response;

async fn parse(reader: Reader, body: Result<Bytes, BytesRejection>, parser: Parser) -> Response {
    let pdf = match body {
        Ok(pdf) if pdf.starts_with(b"%PDF-") => pdf,
        Err(e) if e.status() == StatusCode::PAYLOAD_TOO_LARGE => {
            return error(StatusCode::PAYLOAD_TOO_LARGE, "pdf_too_large")
        }
        _ => return error(StatusCode::BAD_REQUEST, "not_pdf"),
    };
    let Ok(slot) = reader.slot.try_acquire_owned() else {
        return error(StatusCode::SERVICE_UNAVAILABLE, "reader_busy");
    };
    // The supervisor outlives a disconnected HTTP client. A stuck parser must
    // still bring down this instance, even if nobody is waiting for the reply.
    let supervisor = tokio::spawn(async move {
        let work = tokio::task::spawn_blocking(move || {
            let _slot = slot;
            parser(&pdf)
        });
        match timeout(reader.limit, work).await {
            Ok(Ok(response)) => response,
            Ok(Err(e)) => crashed(e),
            Err(_) => {
                reader.shutdown.notify_one();
                error(StatusCode::SERVICE_UNAVAILABLE, "read_timeout")
            }
        }
    });
    supervisor.await.unwrap_or_else(crashed)
}

fn app(shutdown: Arc<Notify>, limit: Duration, read: Parser) -> Router {
    Router::new()
        .route(
            "/healthz",
            get(|| async {
                Json(json!({"copyistRev": reader::REV, "readerVersion": reader::VERSION}))
            }),
        )
        .route(
            "/read",
            post(move |State(state), body| parse(state, body, read)),
        )
        .route(
            "/facts",
            post(|State(state), body| parse(state, body, facts)),
        )
        .layer(DefaultBodyLimit::max(MAX_BYTES))
        .layer(middleware::map_response(|mut response: Response| async {
            response
                .headers_mut()
                .insert("copyistRev", reader::REV.parse().unwrap());
            response
                .headers_mut()
                .insert("readerVersion", reader::VERSION.parse().unwrap());
            response
        }))
        .with_state(Reader {
            slot: Arc::new(Semaphore::new(1)),
            shutdown,
            limit,
        })
}

async fn serve(listener: TcpListener, limit: Duration, read: Parser) -> std::io::Result<()> {
    let shutdown = Arc::new(Notify::new());
    let router = app(shutdown.clone(), limit, read);
    axum::serve(listener, router)
        .with_graceful_shutdown(async move {
            shutdown.notified().await;
            // Give HTTP a chance to flush the 503, bounded even for a stalled peer.
            tokio::spawn(async {
                tokio::time::sleep(Duration::from_secs(1)).await;
                process::exit(1);
            });
        })
        .await?;
    // Dropping the Tokio runtime would wait forever on the blocking read.
    process::exit(1)
}

#[tokio::main]
async fn main() -> std::io::Result<()> {
    let port = env::var("PORT").unwrap_or_else(|_| "8091".into());
    // The message can quote the score: these logs are private, and a crash can't be found without it.
    std::panic::set_hook(Box::new(|info| {
        eprintln!("fermata-reader: {}", info.to_string().replace('\n', " "))
    }));
    let host = if env::args().nth(1).as_deref() == Some("--local") {
        "127.0.0.1"
    } else {
        "0.0.0.0"
    };
    let listener = TcpListener::bind(format!("{host}:{port}")).await?;
    serve(listener, READ_LIMIT, review).await
}

#[cfg(test)]
mod tests;
