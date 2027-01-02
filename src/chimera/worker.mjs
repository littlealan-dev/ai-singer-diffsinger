// Thin, one-shot host for the pinned Rust/WASM wrapper.
import { readFileSync, writeFileSync, appendFileSync } from "node:fs";
import { gunzipSync } from "node:zlib";
import { lyricsToSyllables } from "./lyrics.mjs";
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

/** Where a long take may be divided: [seconds, kind] at the first sound of each syllable.
 *  The kind is the break before it: "phrase" (punctuation or a gap), "word" or "syllable". */
export function cutPoints(notes, segments) {
  const vowel = (s) => s?.kind === "vowel";
  const cuts = [];
  notes.forEach(({ t, syl }, i) => {
    if (!i || syl.melisma) return;
    // Start from the nucleus sounding on the beat and step back over its onset.
    let at = segments.findLastIndex((s) => s.t0 <= t + 1e-3);
    const consonants = syl.onset.filter((s) => s.ipa !== "u̠").length;
    if (consonants) {
      // A nucleus may begin early, or after a short medial vowel (Cantonese gw, kw).
      while (vowel(segments[at - 1])) at--;
      at -= consonants;
    }
    const start = segments[at]?.t0;
    const before = notes[i - 1];
    const kind = before.syl.phraseEnd ? "phrase" : before.syl.wordEnd ? "word" : "syllable";
    if (start > before.t && start <= t + 1e-3) cuts.push([start, kind]);
  });
  return cuts;
}

async function main() {
  const [wasm, output] = process.argv.slice(2);
  const api = await createSinger(readFileSync(wasm));
  if (output === "--catalog") {
    return { ...api.call("version"), articulators: api.call("articulators"), node: process.version };
  }
  const { projection, controls, limit } = JSON.parse(readFileSync(0, "utf8"));
  const { body, vibrato, articHold, articOffsets, bodyShape, vowelRounding, dsp, soulx, cantonese_mode, ...source } = controls;
  const { notes, language } = projection;
  if (language === "en") {
    const dict = gunzipSync(readFileSync(new URL("./cmudict.txt.gz", import.meta.url)));
    if (api.call("loadDict", { text: dict.toString("utf8") }) !== true) {
      throw Error("Could not load the English pronunciation dictionary");
    }
  }
  const { syls, warnings } = lyricsToSyllables(notes, language, api, body, Boolean(soulx));
  if (warnings.length) throw Error(warnings.slice(0, 3).join(" / "));
  const song = {
    sampleRate: 48000, language, body, bodyShape, combinedSinger: Boolean(soulx), vowelRounding: vowelRounding?.amount, vibrato, source, articHold, articOffsets, tail: 0.6,
    notes: notes.map(({ t, dur, midi, pitch }, i) => {
      const syl = syls[i];
      if (!syl || !syl.nucleus) throw Error("Missing lyric nucleus");
      if (language === "yue" && pitch && !syl.melisma) syl.pitch = pitch;
      return { t: t+0.4, dur, midi, syl };
    }),
  };
  const plan = api.call("prepare", {song});
  if (plan.error) throw Error(plan.error);
  if (Object.values(plan.skipped).some(x => x.length)) throw Error("Unmapped IPA in selected lyrics");
  if (plan.earliest < -1e-6) throw Error("Pickup exceeds available lead");
  if (!plan.samples || plan.samples > (limit+1)*48000) throw Error("Invalid planned duration");
  writeFileSync(output, "", {flag:"wx"});
  for (let i=0; i < plan.samples;) {
    const block = api.render(Math.min(32768,plan.samples-i));
    if (!block.length || i+block.length>plan.samples) throw Error("Incomplete renderer output");
    appendFileSync(output, Buffer.from(block.buffer));
    i+=block.length;
  }
  if (soulx) {
    writeFileSync(output + ".segments", JSON.stringify(plan.segments), {flag:"wx"});
    writeFileSync(output + ".cuts", JSON.stringify(cutPoints(song.notes, plan.segments)), {flag:"wx"});
  }
  return { render_frames: plan.samples };
}
if (import.meta.main) {
  try { process.stdout.write(JSON.stringify(await main())); }
  catch (error) { process.stdout.write(JSON.stringify({error:String(error.message).slice(0,400)})); }
}
