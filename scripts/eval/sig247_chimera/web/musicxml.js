// MusicXML / MXL → one solo melody: notes timed in seconds with their lyric syllables.
// Dependency-free (no DOMParser) so the page and the Node bench share it.
//
// Scope for the SIG-247 test: one part, one voice, a solo melody line. Chords sing their top note,
// other voices and grace/cue notes are skipped, ties merge, repeats are sung straight through
// (all with warnings). Tempo comes from <sound tempo> / <metronome> marks, the first mark applying
// from beat 0, or a fallback.

// ------------------------------------------------------------------ tiny XML tree
const ENT = { lt: "<", gt: ">", amp: "&", quot: '"', apos: "'", nbsp: " " };
function unescapeXml(s) {
  return s.replace(/&(#x[0-9a-fA-F]+|#\d+|\w+);/g, (m, e) => {
    if (e[0] === "#") return String.fromCodePoint(e[1] === "x" ? parseInt(e.slice(2), 16) : parseInt(e.slice(1), 10));
    return ENT[e] ?? m;
  });
}

export function parseXml(text) {
  const root = { name: "#root", attrs: {}, children: [], text: "" };
  const stack = [root];
  const re = /<!--[\s\S]*?-->|<\?[\s\S]*?\?>|<!\[CDATA\[([\s\S]*?)\]\]>|<!DOCTYPE[^>[]*(\[[\s\S]*?\])?\s*>|<\/([^\s>]+)\s*>|<([^\s/>]+)((?:\s+[^\s=/>]+\s*=\s*(?:"[^"]*"|'[^']*'))*)\s*(\/?)>|([^<]+)/g;
  let m;
  while ((m = re.exec(text))) {
    const top = stack[stack.length - 1];
    if (m[1] !== undefined) top.text += m[1];
    else if (m[3]) {
      if (stack.length > 1) stack.pop();
    } else if (m[4]) {
      const attrs = {};
      for (const a of (m[5] || "").matchAll(/([^\s=]+)\s*=\s*(?:"([^"]*)"|'([^']*)')/g)) attrs[a[1]] = unescapeXml(a[2] ?? a[3]);
      const el = { name: m[4], attrs, children: [], text: "" };
      top.children.push(el);
      if (!m[6]) stack.push(el);
    } else if (m[7] !== undefined) top.text += unescapeXml(m[7]);
  }
  return root;
}

const kids = (el, name) => el.children.filter((c) => c.name === name);
const kid = (el, name) => el.children.find((c) => c.name === name);
const txt = (el, name) => {
  const k = el && kid(el, name);
  return k ? k.text.trim() : null;
};
function* walk(el) {
  yield el;
  for (const c of el.children) yield* walk(c);
}

// ------------------------------------------------------------------ MXL (zip) container
async function inflateRaw(bytes) {
  const ds = new DecompressionStream("deflate-raw");
  const out = new Response(new Blob([bytes]).stream().pipeThrough(ds));
  return new Uint8Array(await out.arrayBuffer());
}

async function unzipEntries(buf) {
  const u8 = new Uint8Array(buf);
  const dv = new DataView(u8.buffer, u8.byteOffset, u8.byteLength);
  let eocd = -1;
  for (let i = u8.length - 22; i >= Math.max(0, u8.length - 65557); i--) {
    if (dv.getUint32(i, true) === 0x06054b50) {
      eocd = i;
      break;
    }
  }
  if (eocd < 0) throw new Error("not a zip (MXL) file");
  const count = dv.getUint16(eocd + 10, true);
  let p = dv.getUint32(eocd + 16, true);
  const entries = new Map();
  const dec = new TextDecoder();
  for (let i = 0; i < count; i++) {
    if (dv.getUint32(p, true) !== 0x02014b50) throw new Error("bad zip central directory");
    const method = dv.getUint16(p + 10, true);
    const csize = dv.getUint32(p + 20, true);
    const nlen = dv.getUint16(p + 28, true), xlen = dv.getUint16(p + 30, true), clen = dv.getUint16(p + 32, true);
    const local = dv.getUint32(p + 42, true);
    const name = dec.decode(u8.subarray(p + 46, p + 46 + nlen));
    entries.set(name, { method, csize, local });
    p += 46 + nlen + xlen + clen;
  }
  return {
    names: [...entries.keys()],
    async read(name) {
      const e = entries.get(name);
      if (!e) throw new Error(`zip: no ${name}`);
      const l = e.local;
      const start = l + 30 + dv.getUint16(l + 26, true) + dv.getUint16(l + 28, true);
      const data = u8.subarray(start, start + e.csize);
      if (e.method === 0) return data;
      if (e.method === 8) return inflateRaw(data);
      throw new Error(`zip: compression method ${e.method} not supported`);
    },
  };
}

/** bytes of a .musicxml/.xml/.mxl file → its MusicXML text */
export async function scoreText(bytes) {
  const u8 = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  if (u8[0] === 0x50 && u8[1] === 0x4b) {
    const zip = await unzipEntries(u8);
    const dec = new TextDecoder();
    let root = null;
    if (zip.names.includes("META-INF/container.xml")) {
      const c = dec.decode(await zip.read("META-INF/container.xml"));
      root = c.match(/full-path\s*=\s*"([^"]+)"/)?.[1] ?? null;
    }
    root ??= zip.names.find((n) => !n.startsWith("META-INF/") && /\.(xml|musicxml)$/i.test(n));
    if (!root) throw new Error("MXL: no score inside");
    return dec.decode(await zip.read(root));
  }
  // UTF-16 files start with a BOM
  if (u8[0] === 0xff && u8[1] === 0xfe) return new TextDecoder("utf-16le").decode(u8);
  if (u8[0] === 0xfe && u8[1] === 0xff) return new TextDecoder("utf-16be").decode(u8);
  return new TextDecoder().decode(u8);
}

// ------------------------------------------------------------------ the melody
const STEP = { C: 0, D: 2, E: 4, F: 5, G: 7, A: 9, B: 11 };

/**
 * @returns {{ title, parts: {id,name}[], partId, notes: Note[], tempos: {beat,bpm}[], warnings: string[], verses: string[], measures: Measure[] }}
 * Note: { t, dur, beat, beats, midi, lyric: {text, syllabic, extend} | null, measure }
 * Measure: { number, beat, t }, one per written <measure> of the sung part, in written order
 *   (the order a score viewer draws them; repeats are not unrolled, as they are not sung twice)
 */
export function readMelody(xmlText, { partId = null, verse = null, fallbackBpm = 90, bpmOverride = null } = {}) {
  const doc = parseXml(xmlText);
  const score = doc.children.find((c) => c.name === "score-partwise");
  if (!score) {
    if (doc.children.some((c) => c.name === "score-timewise")) throw new Error("score-timewise MusicXML is not supported; export partwise");
    throw new Error("not a MusicXML score");
  }
  const warnings = [];
  const title = txt(kid(score, "work") ?? { children: [] }, "work-title") ?? txt(score, "movement-title") ?? "";
  const partList = kid(score, "part-list");
  const parts = partList ? kids(partList, "score-part").map((p) => ({ id: p.attrs.id, name: txt(p, "part-name") ?? p.attrs.id })) : [];
  const partEls = kids(score, "part");
  if (!partEls.length) throw new Error("the score has no parts");
  const part = partId ? partEls.find((p) => p.attrs.id === partId) : partEls[0];
  if (!part) throw new Error(`no part ${partId}`);
  if (partEls.length > 1) warnings.push(`the score has ${partEls.length} parts; singing ${part.attrs.id} (${parts.find((p) => p.id === part.attrs.id)?.name ?? ""})`);

  // tempo marks from every part, at quarter-note positions
  const tempos = [];
  const raw = []; // events of the chosen part
  const measures = []; // the chosen part's measures: { number, beat }
  const verses = new Set();
  let chordTops = 0, otherVoices = new Set(), graces = 0, repeats = 0;
  for (const p of partEls) {
    let divisions = 1, pos = 0; // pos in quarter notes
    let lastDur = 0;
    for (const m of kids(p, "measure")) {
      const mstart = pos;
      if (p === part) measures.push({ number: m.attrs.number ?? "?", beat: mstart });
      let mpos = 0, mmax = 0;
      for (const el of m.children) {
        if (el.name === "attributes") {
          const d = txt(el, "divisions");
          if (d) divisions = Number(d);
        } else if (el.name === "backup") {
          mpos -= Number(txt(el, "duration")) / divisions;
        } else if (el.name === "forward") {
          mpos += Number(txt(el, "duration")) / divisions;
        } else if (el.name === "direction" || el.name === "sound") {
          for (const e of walk(el)) {
            if (e.name === "sound" && e.attrs.tempo) tempos.push({ beat: mstart + mpos, bpm: Number(e.attrs.tempo), src: "sound" });
            if (e.name === "metronome") {
              const unit = txt(e, "beat-unit"), pm = Number(txt(e, "per-minute"));
              const dotted = !!kid(e, "beat-unit-dot");
              const q = { whole: 4, half: 2, quarter: 1, eighth: 0.5, "16th": 0.25 }[unit];
              if (q && pm > 0) tempos.push({ beat: mstart + mpos, bpm: pm * q * (dotted ? 1.5 : 1), src: "metronome" });
            }
          }
        } else if (el.name === "barline" && p === part) {
          if (kid(el, "repeat")) repeats++;
        } else if (el.name === "note") {
          const isChord = !!kid(el, "chord");
          const dur = Number(txt(el, "duration") ?? 0) / divisions;
          const at = isChord ? mpos - lastDur : mpos;
          if (p === part) {
            if (kid(el, "grace") || kid(el, "cue")) {
              graces++;
              continue;
            }
            const voice = txt(el, "voice") ?? "1";
            const pitch = kid(el, "pitch");
            const midi = pitch ? 12 * (Number(txt(pitch, "octave")) + 1) + STEP[txt(pitch, "step")] + Math.round(Number(txt(pitch, "alter") ?? 0)) : 0;
            const ties = kids(el, "tie").map((t) => t.attrs.type);
            for (const n of walk(el)) if (n.name === "tied") ties.push(n.attrs.type);
            const lyrics = kids(el, "lyric").map((l) => {
              const texts = kids(l, "text").map((t) => t.text);
              const number = l.attrs.number ?? "1";
              verses.add(number);
              return { number, text: texts.join(kid(l, "elision") ? "‿" : ""), syllabic: txt(l, "syllabic") ?? "single", extend: !!kid(l, "extend") };
            });
            const unpitched = !!kid(el, "unpitched");
            raw.push({ measure: m.attrs.number ?? "?", beat: mstart + at, beats: dur, voice, midi, rest: !!kid(el, "rest") || unpitched, chord: isChord, ties, lyrics, hidden: el.attrs["print-object"] === "no" });
          }
          if (!isChord) {
            mpos += dur;
            lastDur = dur;
          }
        }
        mmax = Math.max(mmax, mpos);
      }
      pos = mstart + mmax;
    }
  }
  if (graces) warnings.push(`${graces} grace/cue note(s) skipped`);
  if (repeats) warnings.push("repeat barlines are sung straight through (write repeats out to hear them)");

  // the voice to sing: the first voice that has a pitched note
  const voice = raw.find((e) => !e.rest)?.voice ?? "1";
  // chords: keep the top note at each onset (its lyric, or any lyric at that onset)
  const byOnset = new Map();
  for (const e of raw) {
    if (e.voice !== voice) {
      if (!e.rest) otherVoices.add(e.voice);
      continue;
    }
    const k = e.beat.toFixed(6);
    const cur = byOnset.get(k);
    if (!cur) byOnset.set(k, e);
    else {
      chordTops++;
      const lyr = cur.lyrics.length ? cur.lyrics : e.lyrics;
      if (e.midi > cur.midi) byOnset.set(k, { ...e, lyrics: lyr.length ? lyr : e.lyrics });
      else if (!cur.lyrics.length && e.lyrics.length) cur.lyrics = e.lyrics;
    }
  }
  if (otherVoices.size) warnings.push(`voice(s) ${[...otherVoices].join(", ")} skipped; singing voice ${voice}`);
  if (chordTops) warnings.push(`${chordTops} chord note(s): the top note is sung`);
  const events = [...byOnset.values()].sort((a, b) => a.beat - b.beat);

  // verse: the requested one, else the lowest-numbered
  const verseList = [...verses].sort((a, b) => Number(a) - Number(b) || a.localeCompare(b));
  const useVerse = verse && verses.has(String(verse)) ? String(verse) : verseList[0] ?? "1";

  // tempo map (quarter-note beats → seconds); the first mark applies from beat 0
  tempos.sort((a, b) => a.beat - b.beat);
  const marks = [];
  for (const t of tempos) if (!marks.length || Math.abs(marks[marks.length - 1].beat - t.beat) > 1e-6) marks.push(t);
  let map;
  if (bpmOverride) map = [{ beat: 0, bpm: bpmOverride }];
  else if (marks.length) map = [{ beat: 0, bpm: marks[0].bpm }, ...marks.slice(1)];
  else {
    map = [{ beat: 0, bpm: fallbackBpm }];
    warnings.push(`no tempo mark: ${fallbackBpm} BPM`);
  }
  const secAt = (beat) => {
    let s = 0;
    for (let i = 0; i < map.length; i++) {
      const a = map[i].beat, b = i + 1 < map.length ? Math.min(map[i + 1].beat, beat) : beat;
      if (b <= a) break;
      s += ((b - a) * 60) / map[i].bpm;
    }
    return s;
  };

  // notes: ties merged, rests dropped (gaps are rests)
  const notes = [];
  let tieOpen = false;
  for (const e of events) {
    if (e.rest || e.midi <= 0) {
      tieOpen = false;
      continue;
    }
    const last = notes[notes.length - 1];
    if (tieOpen && last && last.midi === e.midi && Math.abs(last.beat + last.beats - e.beat) < 1e-6 && e.ties.includes("stop")) {
      last.beats += e.beats;
      tieOpen = e.ties.includes("start");
      continue;
    }
    tieOpen = e.ties.includes("start");
    const ly = e.lyrics.find((l) => l.number === useVerse) ?? null;
    notes.push({ beat: e.beat, beats: e.beats, midi: e.midi, lyric: ly && ly.text.trim() ? ly : null, measure: e.measure });
  }
  for (const n of notes) {
    n.t = secAt(n.beat);
    n.dur = secAt(n.beat + n.beats) - n.t;
  }
  for (const m of measures) m.t = secAt(m.beat);
  return { title, parts, partId: part.attrs.id, voice, verse: useVerse, verses: verseList, notes, tempos: map, warnings, measures };
}
