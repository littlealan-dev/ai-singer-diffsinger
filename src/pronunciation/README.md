# Hong Kong Cantonese phrase readings

Resolve Han lyrics before mapping Jyutping to engine phones or triggering pitch gestures. The shared Python API is `src.pronunciation.cantonese.readings(text)`. For review use `resolve(text, audit=True)`. CHIMERA's score adapter keeps punctuation, passes explicitly supplied Jyutping through and skips held notes. It stops a linguistic run on punctuation or an explicit reading. Musical rests alone do not split a word.

## Resolution

1. Explicit score readings win. Put reviewed phrase preferences in `yue_hk.json`, with alternatives and provenance. Prefer longer reviewed phrases starting at the same position. Never replace a character everywhere because of a single performance.
2. Within each remaining span, use the longest available public phrase starting at each position. Keep all overlapping evidence for audits. Match complete pronunciation sequences rather than choosing each character independently.
3. Use the contextual ToJyutping reading to select among evidence. A single compatible option can complete missing syllables. Retain an existing contextual reading when dictionaries conflict with it. For example, a colloquial entry for 十九 appears in both sources and should not replace the ordinary numeral automatically.
4. Review flags distinguish no multi-character entry, ambiguous alternatives, disagreement between the two sources, disagreement with the contextual reading, and genuinely missing syllables. A lookup gap on a single character is not itself a pronunciation error. The worker fails with the measure number if a required reading is still missing.

## Rebuild the offline index

The bundled `yue.tsv.gz` file contains 224,053 distinct multi-character phrases. Its tab-separated columns are Han word, Words.hk candidates and Rime candidates. Each source column is a comma-separated set of space-separated Jyutping sequences. A candidate must have one tone-numbered syllable for every Han character. Variant markers are removed, duplicates merged and entries sorted. The worker opens the local index lazily. No network or model call is needed.

- [Words.hk 粵典 word list](https://words.hk/faiman/analysis/wordslist/) · [JSON](https://words.hk/faiman/analysis/wordslist.json). The word list is marked public domain by Words.hk. Input SHA-256 `45163a99003f0d9773ba9ec8b17a364f97b6467febf8bd9528016d67a8c183ae`.
- [Rime Cantonese](https://github.com/rime/rime-cantonese) by CanCLID and contributors · [Jyutping word file](https://github.com/rime/rime-cantonese/blob/main/jyut6ping3.words.dict.yaml), version 2026.12.28. [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The file was filtered and reformatted as described above. Keep this attribution with redistributed data. Input SHA-256 `10c11da85426f226e3d77cae11454842c3e39aa9001a4199c3626822d7b6bfa4`.

From the repository root, run the following with the two saved source files. For refreshed downloads, review the printed counts and hashes and update the attribution before shipping.

```sh
python -m scripts.eval.cantonese.build_lexicon wordslist.json jyut6ping3.words.dict.yaml src/pronunciation/yue.tsv.gz
python -m pytest tests/test_cantonese_readings.py
```

## Audit a new take

Use the lyric token JSON or a generated CHIMERA live player containing the original Han characters. The JSON report contains per-span decisions and the source dictionary matches, including overlaps. Keep song-specific reports local. To create a separate updated copy of a generated listening page, supply an unused output path with `--write-player`. The tool refuses to replace unreviewed changes or a manual reading that differs from the expected baseline. It leaves the rest of the player intact.

```sh
python -m scripts.eval.cantonese.audit_readings tokens.json audit.json
python -m scripts.eval.cantonese.audit_readings listen.html page-audit.json --write-player reviewed.html
```
