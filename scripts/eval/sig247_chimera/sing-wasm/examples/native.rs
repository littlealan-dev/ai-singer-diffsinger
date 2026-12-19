//! Native throughput check: render a song request dumped by `bench/render.mjs dump=<file>` with the
//! same wrapper code, compiled for this CPU instead of wasm.
//!   cargo run --release --example native -- song.json [out.raw]
use std::time::Instant;

fn call(req: &serde_json::Value) -> serde_json::Value {
    let bytes = serde_json::to_vec(req).unwrap();
    let code = unsafe { chimera_sing::sw_call(bytes.as_ptr(), bytes.len()) };
    let out: serde_json::Value = unsafe { serde_json::from_slice(std::slice::from_raw_parts(chimera_sing::sw_result_ptr(), chimera_sing::sw_result_len())).unwrap() };
    assert_eq!(code, 0, "{out}");
    out
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let song: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(&args[1]).unwrap()).unwrap();
    let t0 = Instant::now();
    let prep = call(&serde_json::json!({ "fn": "prepare", "song": song }));
    let t1 = Instant::now();
    let total = prep["samples"].as_u64().unwrap() as usize;
    let mut out: Vec<f32> = Vec::with_capacity(total);
    loop {
        let p = chimera_sing::sw_render(1 << 15);
        let n = chimera_sing::sw_rendered();
        if n == 0 {
            break;
        }
        out.extend_from_slice(unsafe { std::slice::from_raw_parts(p, n) });
    }
    let t2 = Instant::now();
    let secs = total as f64 / prep["sampleRate"].as_f64().unwrap();
    let render = (t2 - t1).as_secs_f64();
    println!("{{\"audio_s\":{secs:.2},\"plan_ms\":{:.1},\"render_s\":{render:.3},\"realtime_x\":{:.2}}}", (t1 - t0).as_secs_f64() * 1000.0, secs / render);
    if let Some(path) = args.get(2) {
        let bytes: Vec<u8> = out.iter().flat_map(|x| x.to_le_bytes()).collect();
        std::fs::write(path, bytes).unwrap();
    }
}
