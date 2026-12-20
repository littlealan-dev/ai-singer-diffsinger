# Fermata reader

The reader uses [copyist](https://github.com/fermata-music/copyist/tree/d14013965ffc3fdc3f52cb7b6872e4382f5aa226)
by Ed Wei and the copyist contributors under the [MIT](vendor/fm-vector/LICENSE-MIT)
or [Apache 2.0](vendor/fm-vector/LICENSE-APACHE) license.

`vendor/fm-vector/src` is the library source from `crates/fm-vector/src` at that
revision, with `docs/specs/sig-246-reference/fermata/fm-vector-lib.patch` applied
to expose the validator's PDF facts. The standalone manifest resolves the upstream
workspace dependencies and pins fm-transcribe (including fm-score) to the same
commit. No PDF fixtures are included.
