use serde_json::{json, Value};
use std::collections::BTreeSet;
use std::time::Instant;

pub const REV: &str = "d14013965ffc3fdc3f52cb7b6872e4382f5aa226";
pub const VERSION: &str = env!("CARGO_PKG_VERSION");

fn questions(items: &[fm_vector::Question]) -> serde_json::Result<Vec<Value>> {
    items
        .iter()
        .map(|q| serde_json::from_str(&q.to_json()))
        .collect()
}

pub fn read(pdf: &[u8]) -> serde_json::Result<Value> {
    let start = Instant::now();
    let review = match fm_vector::read_pdf_review(pdf) {
        Ok(review) => review,
        Err(refusal) => {
            return Ok(json!({
                "copyistRev": REV, "readerVersion": VERSION,
                "refusal": {"reason": refusal.why},
                "musicxml": "", "fmn": "", "pages": [], "unread": [],
                "questions": [], "latent": [],
                "stats": {"ms": start.elapsed().as_millis(), "systems": 0, "bars": 0,
                          "notes": 0, "syllables": 0}
            }));
        }
    };
    let reading = review.reading;
    let pages: Vec<_> = review
        .pages
        .iter()
        .enumerate()
        .map(|(index, [width, height])| {
            let mut systems = BTreeSet::new();
            let mut bars = Vec::new();
            for place in review.bars.iter().filter(|b| b.page == index) {
                systems.insert(place.system);
                let [left, _, right, _] = place.frame;
                for (staff, top, bottom) in &place.staves {
                    bars.push(json!({"number": place.bar, "staff": staff,
                                 "bbox": [left, top, right, bottom]}));
                }
            }
            json!({"page": index + 1, "width_pt": width, "height_pt": height,
               "systems": systems.len(), "bars": bars})
        })
        .collect();
    let unread: Vec<_> = reading
        .unread
        .iter()
        .map(|u| json!({"bar": u.bar, "staff": u.staff, "reason": u.why}))
        .collect();
    Ok(json!({
        "copyistRev": REV, "readerVersion": VERSION,
        "refusal": null, "musicxml": reading.musicxml, "fmn": reading.fmn,
        "pages": pages, "unread": unread, "questions": questions(&review.questions)?,
        "latent": questions(&review.latent)?,
        "stats": {"ms": start.elapsed().as_millis(), "systems": reading.systems,
                  "bars": reading.bars, "notes": reading.notes, "syllables": reading.syllables}
    }))
}
