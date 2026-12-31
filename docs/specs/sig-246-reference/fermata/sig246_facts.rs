//! SIG-246 gate helper (local only): `sig246_facts SCORE.pdf` prints the PDF's facts as JSON.
fn main() {
    let a: Vec<String> = std::env::args().collect();
    let bytes = std::fs::read(&a[1]).expect("reading the PDF");
    match fm_vector::sig246_facts(&bytes) {
        Ok(s) => print!("{s}"),
        Err(e) => {
            eprintln!("{e}");
            std::process::exit(1);
        }
    }
}
