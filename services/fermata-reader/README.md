# Fermata reader

`scripts/start_all_dev.sh` starts the reader with the other dev services. To run
it alone in the foreground, use `scripts/run_fermata_reader_local.sh` with port
8091 free. It binds to loopback. Configure the local API with
`FERMATA_READER_URL=http://127.0.0.1:8091` and `FERMATA_READER_AUTH=none`.
The client defaults to Google ID tokens and a 30-second timeout.
The container listens on all interfaces on `$PORT` and relies on the private
service boundary for authentication. Build with this directory as the Docker
context.

`GET /healthz` returns the reader and copyist versions. POST the original
`application/pdf` bytes to `/read` for a review or `/facts` for the validator.
Every response includes the versions in the `copyistRev` and `readerVersion`
headers so the facts body stays identical to the phase 0 output.

* A refusal is a successful review with a reason, empty draft strings, empty
  lists and zero counts. A malformed request without a PDF signature gets 400.
* Pages start at 1. Each page has a system count and one bounding box per
  staff-bar in points from the top left. Bar numbers are printed labels.
  Questions and latent readings retain copyist's own zero-based page indexes.
* One parser runs at a time. A read exceeding 25 seconds returns 503 and the
  instance exits. Restart the local script if this happens during development.

Run `cargo test --release` here. Set `SIG246_CORPUS` to the directory containing
`cpdl/` to include both golden scores. Keep the corpus outside the repository.
See [credits](CREDITS.md) for the upstream pin and patches.
