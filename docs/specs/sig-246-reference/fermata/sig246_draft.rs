//! SIG-246 benchmark helper (local only): read a PDF in review mode, as the web app does, and
//! write the draft MusicXML, the .fmn and the questions (with latent readings) as JSON.
//! usage: sig246_draft SCORE.pdf OUTDIR
fn main() {
    let a: Vec<String> = std::env::args().collect();
    let bytes = std::fs::read(&a[1]).expect("reading the PDF");
    let out = std::path::Path::new(&a[2]);
    std::fs::create_dir_all(out).unwrap();
    let t = std::time::Instant::now();
    match fm_vector::read_pdf_review(&bytes) {
        Ok(r) => {
            std::fs::write(out.join("draft.musicxml"), &r.reading.musicxml).unwrap();
            std::fs::write(out.join("draft.fmn"), &r.reading.fmn).unwrap();
            let qs: Vec<String> = r.questions.iter().map(|q| q.to_json()).collect();
            let lat: Vec<String> = r.latent.iter().map(|q| q.to_json()).collect();
            std::fs::write(
                out.join("questions.json"),
                format!("{{\"questions\":[\n{}\n],\n\"latent\":[\n{}\n]}}", qs.join(",\n"), lat.join(",\n")),
            )
            .unwrap();
            let mut kinds = std::collections::BTreeMap::new();
            for q in &r.questions {
                *kinds.entry(q.kind.as_str()).or_insert(0) += 1;
            }
            println!(
                "ok\tms {}\tsystems {}\tbars {}\tnotes {}\tsyllables {}\tunread {}\tquestions {}\tlatent {}\t{:?}",
                t.elapsed().as_millis(), r.reading.systems, r.reading.bars, r.reading.notes,
                r.reading.syllables, r.reading.unread.len(), r.questions.len(), r.latent.len(), kinds
            );
        }
        Err(e) => {
            println!("refused\t{}", e.why);
            std::process::exit(1);
        }
    }
}
