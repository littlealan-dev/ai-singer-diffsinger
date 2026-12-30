use super::*;
use axum::{
    body::{to_bytes, Body},
    http::Request,
};
use serde_json::Value;
use std::{
    io::{BufRead, BufReader, Read, Write},
    net::TcpStream,
    path::PathBuf,
    process::{Command, Stdio},
    thread,
    time::Instant,
};
use tower::ServiceExt;

async fn post_pdf(path: &str, data: impl Into<Body>, status: StatusCode) -> Bytes {
    let request = Request::post(path)
        .header("content-type", "application/pdf")
        .body(data.into())
        .unwrap();
    let response = app(Arc::new(Notify::new()), READ_LIMIT, review)
        .oneshot(request)
        .await
        .unwrap();
    assert_eq!(response.status(), status);
    assert_eq!(response.headers()["copyistRev"], reader::REV);
    assert_eq!(response.headers()["readerVersion"], reader::VERSION);
    to_bytes(response.into_body(), usize::MAX).await.unwrap()
}

#[tokio::test]
async fn rejects_non_pdf_and_oversized_bodies() {
    for path in ["/read", "/facts"] {
        let bad = post_pdf(path, "hello", StatusCode::BAD_REQUEST).await;
        assert_eq!(bad, r#"{"code":"not_pdf"}"#);
        let mut data = vec![0; MAX_BYTES + 1];
        data[..5].copy_from_slice(b"%PDF-");
        let large = post_pdf(path, data, StatusCode::PAYLOAD_TOO_LARGE).await;
        assert_eq!(large, r#"{"code":"pdf_too_large"}"#);
        // An exactly full body makes it to the PDF signature check.
        post_pdf(path, vec![0; MAX_BYTES], StatusCode::BAD_REQUEST).await;
    }
}

#[tokio::test]
async fn refusal_is_a_successful_read() {
    let body = post_pdf("/read", "%PDF-1.4\n%%EOF", StatusCode::OK).await;
    let result: Value = serde_json::from_slice(&body).unwrap();
    assert!(!result["refusal"]["reason"].as_str().unwrap().is_empty());
    assert_eq!(result["pages"], json!([]));
    assert_eq!(result["stats"]["bars"], 0);
}

#[tokio::test]
async fn panic_is_a_json_error() {
    let router = app(Arc::new(Notify::new()), READ_LIMIT, |_| {
        panic!("failed read")
    });
    let req = Request::post("/read").body(Body::from("%PDF-1.4")).unwrap();
    let response = router.oneshot(req).await.unwrap();
    assert_eq!(response.status(), StatusCode::INTERNAL_SERVER_ERROR);
    assert_eq!(
        to_bytes(response.into_body(), 1024).await.unwrap(),
        r#"{"code":"read_crashed","detail":"failed read"}"#
    );
}

/// The draft of a PDF of ours (MuseScore's print of a few bars, see `testdata/`), with nothing
/// left unread.
async fn full_draft(pdf: &'static [u8]) -> String {
    let body = post_pdf("/read", pdf, StatusCode::OK).await;
    let result: Value = serde_json::from_slice(&body).unwrap();
    assert_eq!(result["refusal"], Value::Null);
    assert_eq!(result["unread"], json!([]));
    result["musicxml"].as_str().unwrap().to_string()
}

#[tokio::test]
async fn long_rests_last_as_many_bars_as_the_number_over_them() {
    // four bars' rests of 2, 5, 12 and 24 bars among five bars of notes, printed as thick lines
    // and (up to 9 bars) as the old style's rest signs
    for pdf in [
        include_bytes!("../testdata/long_rests.pdf").as_slice(),
        include_bytes!("../testdata/long_rests_old_style.pdf").as_slice(),
    ] {
        let xml = full_draft(pdf).await;
        let sung: Vec<usize> = (xml.split("<measure ").skip(1).enumerate())
            .filter(|(_, bar)| bar.contains("<pitch>"))
            .map(|(i, _)| i + 1)
            .collect();
        assert_eq!(xml.matches("<measure ").count(), 48);
        assert_eq!(sung, [1, 4, 10, 23, 48]);
    }
}

#[tokio::test]
async fn only_a_repeat_s_brackets_are_endings() {
    // two endings; and boxed section numbers 1 and 2, the 2 right under the row above
    let xml = full_draft(include_bytes!("../testdata/endings.pdf")).await;
    let starts: Vec<(usize, &str)> = (xml.split("<measure ").skip(1).enumerate())
        .flat_map(|(i, bar)| bar.split("<ending ").skip(1).map(move |e| (i + 1, e)))
        .filter(|(_, e)| e.split('>').next().unwrap().contains("start"))
        .map(|(bar, e)| (bar, e.split('"').nth(1).unwrap()))
        .collect();
    assert_eq!(starts, [(4, "1"), (6, "2")]);
}

#[tokio::test]
async fn corpus_golden_reviews_and_facts() {
    let Some(root) = env::var_os("SIG246_CORPUS") else {
        writeln!(
            std::io::stderr(),
            "Skipping two golden PDFs: set SIG246_CORPUS to the phase 0 corpus directory"
        )
        .unwrap();
        return;
    };
    for (name, bars, questions) in [
        ("02_en_sullivan_long_day_closes", 67, 1),
        ("03_en_weelkes_say_dear", 74, 1),
    ] {
        let pdf = std::fs::read(
            PathBuf::from(&root)
                .join("cpdl")
                .join(format!("{name}.pdf")),
        )
        .unwrap();
        let body = post_pdf("/read", pdf.clone(), StatusCode::OK).await;
        let result: Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(result["refusal"], Value::Null, "{name}");
        assert_eq!(result["stats"]["bars"], bars, "{name}");
        assert_eq!(
            result["questions"].as_array().unwrap().len(),
            questions,
            "{name}"
        );
        let xml = result["musicxml"].as_str().unwrap();
        assert_eq!(
            xml.split("</part>")
                .next()
                .unwrap()
                .matches("<measure ")
                .count(),
            bars
        );
        assert_eq!(result["pages"][0]["page"], 1);
        assert_eq!(
            result["pages"][0]["bars"][0]["bbox"]
                .as_array()
                .unwrap()
                .len(),
            4
        );
        // sig246_facts.rs prints this string verbatim. Avoid dumping the PDF
        // text into test logs if even one byte of the response differs.
        let reference = fm_vector::sig246_facts(&pdf).unwrap();
        let actual = post_pdf("/facts", pdf, StatusCode::OK).await;
        assert!(
            actual.as_ref() == reference.as_bytes(),
            "{name} facts differ"
        );
    }
}

// Exercise real HTTP flushing and process exit without a slow or pathological PDF.
#[test]
fn timeout_exit() {
    const CHILD: &str = "FERMATA_TIMEOUT_TEST_CHILD";
    if env::var_os(CHILD).is_some() {
        tokio::runtime::Runtime::new().unwrap().block_on(async {
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            writeln!(std::io::stdout(), "addr={}", listener.local_addr().unwrap()).unwrap();
            serve(listener, Duration::from_millis(50), |_| {
                thread::sleep(Duration::from_secs(10));
                StatusCode::OK.into_response()
            })
            .await
            .unwrap();
        });
        return;
    }
    let mut child = Command::new(env::current_exe().unwrap())
        .args(["--exact", "tests::timeout_exit"])
        .env(CHILD, "1")
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let stdout = BufReader::new(child.stdout.take().unwrap());
    let addr = stdout
        .lines()
        .map_while(Result::ok)
        .find_map(|line| line.strip_prefix("addr=").map(str::to_owned))
        .unwrap();
    let mut client = TcpStream::connect(addr).unwrap();
    client
        .set_read_timeout(Some(Duration::from_secs(3)))
        .unwrap();
    client.write_all(b"POST /read HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/pdf\r\nContent-Length: 5\r\nConnection: close\r\n\r\n%PDF-").unwrap();
    let mut reply = String::new();
    let received = client.read_to_string(&mut reply);
    let start = Instant::now();
    while child.try_wait().unwrap().is_none() {
        if start.elapsed() > Duration::from_secs(3) {
            child.kill().unwrap();
            child.wait().unwrap();
            panic!("reader stayed alive after timeout");
        }
        thread::sleep(Duration::from_millis(10));
    }
    assert_eq!(child.wait().unwrap().code(), Some(1));
    received.unwrap();
    assert!(reply.starts_with("HTTP/1.1 503"));
    assert!(reply.ends_with(r#"{"code":"read_timeout"}"#));
}
