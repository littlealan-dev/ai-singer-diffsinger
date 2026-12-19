// Score bytes → CHIMERA render. Shared by the page's worker and the Node bench, so both sing the
// same thing.
import { scoreText, readMelody } from "./musicxml.js";
import { lyricsToSyllables } from "./lyrics.js";
export { loadCantonese } from "./lyrics.js";
import { applyStyle } from "./styles.js";

/** The wrapper wasm (sing-wasm) with a JSON call interface. */
export async function createSinger(wasmBytes) {
  const { instance } = await WebAssembly.instantiate(wasmBytes, {});
  const x = instance.exports;
  const enc = new TextEncoder(), dec = new TextDecoder();
  const call = (fn, args = {}) => {
    const bytes = enc.encode(JSON.stringify({ fn, ...args }));
    const p = x.sw_alloc(bytes.length);
    new Uint8Array(x.memory.buffer, p, bytes.length).set(bytes);
    x.sw_call(p, bytes.length);
    x.sw_free(p, bytes.length);
    return JSON.parse(dec.decode(new Uint8Array(x.memory.buffer, x.sw_result_ptr(), x.sw_result_len())));
  };
  const render = (n) => {
    const p = x.sw_render(n);
    const m = x.sw_rendered();
    return p ? new Float32Array(x.memory.buffer, p, m).slice() : new Float32Array(0);
  };
  return { call, render };
}

/** Singer presets: a body (CHIMERA blends male/female/child anatomy) and a comfortable range. */
export const VOICES = {
  soprano: { label: "Soprano (female body)", body: { female: 1, child: 0 }, range: [60, 81] },
  alto: { label: "Alto (female body)", body: { female: 0.85, child: 0 }, range: [55, 74] },
  tenor: { label: "Tenor (male body)", body: { female: 0, child: 0 }, range: [48, 69] },
  bass: { label: "Bass (male body)", body: { female: 0, child: 0 }, range: [40, 62] },
  // a new singer by parameters only (SIG-247 "effort to add a singer"): a bigger male anatomy,
  // longer folds; vowel targets keep the male calibration
  bigbass: { label: "Bass, larger anatomy (experimental)", body: { female: 0, child: 0 }, shape: { scale: 1.1, pharynx: 1.06, foldLength: 1.2 }, range: [40, 62] },
  child: { label: "Child", body: { female: 0, child: 1 }, range: [60, 79] },
};

/** The octave shift that best fits a melody into a voice's range (whole octaves only). */
export function fitOctave(notes, voice) {
  const [lo, hi] = VOICES[voice]?.range ?? [48, 81];
  const mid = (lo + hi) / 2;
  const ps = notes.map((n) => n.midi);
  const centre = (Math.min(...ps) + Math.max(...ps)) / 2;
  return 12 * Math.round((mid - centre) / 12);
}

/** Read a score: melody, parts, verses, warnings (no rendering). */
export async function inspectScore(bytes, opts = {}) {
  const xml = await scoreText(bytes);
  return readMelody(xml, opts);
}

/**
 * @param opts { lang, voice, transpose ("auto" | semitones), style, intensity, overrides,
 *               bpm (override), fallbackBpm, partId, verse, sampleRate }
 */
export async function renderScore(api, bytes, opts = {}, onProgress = () => {}) {
  const t0 = performance.now();
  const xml = await scoreText(bytes);
  const melody = readMelody(xml, { partId: opts.partId, verse: opts.verse, fallbackBpm: opts.fallbackBpm ?? 90, bpmOverride: opts.bpm || null });
  if (!melody.notes.length) throw new Error("no sung notes in the part");
  const voice = opts.voice ?? "soprano";
  const body = opts.body ?? VOICES[voice]?.body ?? { female: 1, child: 0 };
  const shift = opts.transpose === "auto" || opts.transpose === undefined ? fitOctave(melody.notes, voice) : Number(opts.transpose);
  const lang = opts.lang ?? "en";
  const lyr = lyricsToSyllables(melody.notes, lang, api, body);

  // phrases: notes that touch; a rest ends a phrase
  const lead = 0.4; // seconds of silence before the first note (onset consonants come early)
  const notes = melody.notes.map((n) => ({ ...n, t: n.t + lead }));
  const phraseIdx = [];
  let p = 0;
  notes.forEach((n, i) => {
    if (i > 0 && n.t > notes[i - 1].t + notes[i - 1].dur + 1e-3) p++;
    phraseIdx.push(p);
  });
  // a phrase ends at a rest or, unless opts.breaths === "rests", where the lyric's punctuation takes a breath
  const breath = (i) => opts.breaths !== "rests" && lyr.breathAfter.has(i);
  const restAfter = (i) => i === notes.length - 1 || phraseIdx[i + 1] !== phraseIdx[i];
  const phraseOf = (i) => ({ phraseStart: i === 0 || restAfter(i - 1) || breath(i - 1), phraseEnd: restAfter(i) || breath(i) });
  const style = applyStyle(opts.style ?? "neutral", opts.intensity ?? 0.7, notes, phraseOf, opts.overrides ?? {});

  const songNotes = notes.map((n, i) => {
    const syl = structuredClone(lyr.syls[i]);
    // a breath: before every rest, and (unless opts.breaths === "rests") after lyric punctuation;
    // the engine takes it from the end of that note (up to 120 ms)
    if (phraseOf(i).phraseEnd) syl.phraseEnd = true;
    if (style.bends[i].length && !syl.melisma) syl.pitch = [...(syl.pitch ?? []), ...style.bends[i]];
    return { t: n.t, dur: n.dur, midi: n.midi + shift, syl };
  });
  const song = {
    sampleRate: opts.sampleRate ?? 48000,
    body,
    vibrato: style.vibrato,
    source: style.source,
    articOffsets: style.articOffsets,
    articHold: style.articHold,
    notes: songNotes,
    events: style.events,
    gestures: style.gestures,
    tail: 0.6,
    bodyShape: opts.bodyShape ?? VOICES[voice]?.shape ?? {},
  };
  const tPrep = performance.now();
  const prep = api.call("prepare", { song });
  if (prep.error) throw new Error(prep.error);
  const tPlan = performance.now();
  const out = new Float32Array(prep.samples);
  const chunk = 1 << 15;
  for (let done = 0; done < prep.samples; ) {
    const part = api.render(chunk);
    if (!part.length) break;
    out.set(part, done);
    done += part.length;
    onProgress(done / prep.samples);
  }
  const tRender = performance.now();
  let peak = 0;
  for (const s of out) peak = Math.max(peak, Math.abs(s));
  const audioSec = prep.samples / prep.sampleRate;
  const report = {
    title: melody.title,
    partId: melody.partId,
    verse: melody.verse,
    verses: melody.verses,
    tempos: melody.tempos,
    lang,
    voice,
    body,
    transpose: shift,
    style: { name: opts.style ?? "neutral", intensity: opts.intensity ?? 0.7, source: style.source, articOffsets: style.articOffsets, articHold: style.articHold, vibrato: style.vibrato, events: style.events.length, gestures: style.gestures.length, bends: style.bends.reduce((a, b) => a + b.length, 0) },
    notes: songNotes.map((n, i) => ({ t: n.t, dur: n.dur, midi: n.midi, text: n.syl.text, melisma: !!n.syl.melisma, ...phraseOf(i) })),
    // when each written measure starts in the audio (s), for the page's score preview
    measures: melody.measures.map((m) => ({ number: m.number, t: m.t + lead })),
    phrases: prep.phrases,
    breaths: songNotes.filter((n, i) => breath(i) && !restAfter(i)).length,
    words: lyr.words,
    warnings: [...melody.warnings, ...lyr.warnings],
    skipped: prep.skipped,
    segments: prep.segments,
    sampleRate: prep.sampleRate,
    seconds: audioSec,
    peak,
    timing: { parseMs: tPrep - t0, planMs: tPlan - tPrep, renderMs: tRender - tPlan, realtimeFactor: audioSec / ((tRender - tPlan) / 1000) },
  };
  return { samples: out, report };
}

/** 16-bit PCM mono WAV, normalised to −1 dBFS when `normalise`. */
export function encodeWav(samples, sampleRate, normalise = true) {
  let peak = 0;
  for (const s of samples) peak = Math.max(peak, Math.abs(s));
  const g = normalise && peak > 0 ? 0.891 / peak : 1;
  const buf = new ArrayBuffer(44 + samples.length * 2);
  const v = new DataView(buf);
  const str = (o, s) => [...s].forEach((c, i) => v.setUint8(o + i, c.charCodeAt(0)));
  str(0, "RIFF");
  v.setUint32(4, 36 + samples.length * 2, true);
  str(8, "WAVEfmt ");
  v.setUint32(16, 16, true);
  v.setUint16(20, 1, true);
  v.setUint16(22, 1, true);
  v.setUint32(24, sampleRate, true);
  v.setUint32(28, sampleRate * 2, true);
  v.setUint16(32, 2, true);
  v.setUint16(34, 16, true);
  str(36, "data");
  v.setUint32(40, samples.length * 2, true);
  for (let i = 0; i < samples.length; i++) v.setInt16(44 + i * 2, Math.max(-1, Math.min(1, samples[i] * g)) * 32767, true);
  return new Uint8Array(buf);
}
