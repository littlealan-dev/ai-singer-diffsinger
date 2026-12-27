# Fermata reader

The reader uses [copyist](https://github.com/fermata-music/copyist/tree/d14013965ffc3fdc3f52cb7b6872e4382f5aa226)
by Ed Wei and the copyist contributors under the [MIT](vendor/fm-vector/LICENSE-MIT)
or [Apache 2.0](vendor/fm-vector/LICENSE-APACHE) license.

`vendor/fm-vector/src` is the library source from `crates/fm-vector/src` at that
revision, with these patches from `docs/specs/sig-246-reference/fermata/` applied in
this order:

* `fm-vector-lib.patch` exposes the validator's PDF facts.
* `unnamed-noteworthy-font.patch` recognises NoteWorthy Composer's music font by its
  noteheads when the PDF does not give its name.
* `long-rests.patch` reads a rest over several bars by its sign (a filled bar, a thick
  line or the old style's rest signs) and the number centred on it, in any font. A rest
  whose number cannot be read leaves that bar unread, not the whole PDF.
* `type-1-fonts.patch` tells Type 1 fonts apart by their content, not by their size.
* `repeat-endings.patch` takes a line over a number for a repeat ending's bracket only
  where it turns down beside the number and is no box.

The standalone manifest resolves the upstream workspace dependencies and pins
fm-transcribe (including fm-score) to the same commit. The library's own tests need the
PDF fixtures in upstream's `crates/fm-vector/tests/fixtures`, which are not included.

`vendor/hayro-font` is [hayro-font](https://crates.io/crates/hayro-font) 0.5.0 by its
authors under the [MIT](vendor/hayro-font/LICENSE-MIT) or
[Apache 2.0](vendor/hayro-font/LICENSE-APACHE) license, with its Foxit fonts under
[their own](vendor/hayro-font/assets/LICENSE_FOXIT). One function is added,
`OutlineGlyph::font_key`, which `type-1-fonts.patch` needs.

`testdata/` holds PDFs printed for these tests with MuseScore 4 from a few bars of our own.
