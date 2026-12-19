import { STYLES, BASE_SOURCE, applyStyle } from "./styles.js";
import { VOICES } from "./pipeline.js";
import { scoreText } from "./musicxml.js";

const $ = (id) => document.getElementById(id);
const worker = new Worker("./worker.js", { type: "module" });
let seq = 0;
const pending = new Map();
worker.onmessage = (e) => {
  const m = e.data;
  const p = pending.get(m.id);
  if (!p) return;
  if (m.progress !== undefined) return p.progress?.(m.progress);
  pending.delete(m.id);
  m.error ? p.reject(new Error(m.error)) : p.resolve(m);
};
function ask(type, payload = {}, progress) {
  const id = ++seq;
  return new Promise((resolve, reject) => {
    pending.set(id, { resolve, reject, progress });
    worker.postMessage({ id, type, ...payload });
  });
}

// ------------------------------------------------------------------ controls
const CONTROLS = [
  // [group, key, label, min, max, step, unit]
  ["source", "pressure", "lung pressure", 3, 16, 0.1, "cmH₂O"],
  ["source", "tension", "fold tension", 0, 1, 0.01, ""],
  ["source", "breathiness", "breathiness", 0, 1, 0.01, ""],
  ["source", "brightness", "brightness", 0, 1, 0.01, ""],
  ["source", "roughness", "roughness", 0, 1, 0.01, ""],
  ["source", "fry", "vocal fry", 0, 1, 0.01, ""],
  ["vibrato", "vibrato", "vibrato depth", 0, 150, 1, "c"],
  ["source", "vibratoRate", "vibrato rate", 3, 8, 0.1, "Hz"],
  ["source", "drift", "pitch drift", 0, 30, 0.5, "c"],
  ["articOffsets", "larynx", "larynx height ±", -1.2, 1.2, 0.05, "cm"],
  ["articOffsets", "lipProt", "lip protrusion ±", -0.3, 0.6, 0.05, "cm"],
  ["articOffsets", "lipWidth", "lip spread ±", -0.3, 0.4, 0.05, ""],
  ["articOffsets", "jaw", "jaw opening ±", -0.3, 0.6, 0.05, "cm"],
  ["articHold", "epilarynx", "epilarynx narrow", 0, 1, 0.01, ""],
  ["articHold", "ventricular", "ventricular folds", 0, 1, 0.01, ""],
];
const DEFAULTS = { source: BASE_SOURCE, vibrato: { vibrato: 35 }, articOffsets: {}, articHold: {} };

for (const [k, v] of Object.entries(VOICES)) $("voice").add(new Option(v.label, k));
$("transpose").add(new Option("Auto (fit the voice's range)", "auto"));
for (let s = 24; s >= -24; s--) $("transpose").add(new Option(s === 0 ? "0" : `${s > 0 ? "+" : ""}${s} semitones`, String(s)));
for (const [k, v] of Object.entries(STYLES)) $("style").add(new Option(v.label, k));

const ctlEls = CONTROLS.map(([group, key, label, min, max, step, unit]) => {
  const row = document.createElement("div");
  row.className = "ctl off";
  row.innerHTML = `<input type="checkbox"><span class="name">${label}</span><input type="range" min="${min}" max="${max}" step="${step}"><span class="v"></span>`;
  $("controls").append(row);
  const [cb, , range, v] = row.children;
  const show = () => (v.textContent = `${Number(range.value).toFixed(step < 0.1 ? 2 : 1)}${unit ? " " + unit : ""}`);
  range.oninput = () => {
    cb.checked = true;
    row.classList.remove("off");
    show();
    refresh();
  };
  cb.onchange = () => {
    row.classList.toggle("off", !cb.checked);
    refresh();
  };
  return { group, key, cb, range, show, row };
});

function bodyCtl(id) {
  const row = $(id);
  const [cb, , range, v] = row.children;
  const show = () => (v.textContent = Number(range.value).toFixed(2));
  range.oninput = () => {
    cb.checked = true;
    row.classList.remove("off");
    show();
  };
  cb.onchange = () => row.classList.toggle("off", !cb.checked);
  return { cb, range, show, row };
}
const bodyF = bodyCtl("bodyF"), bodyC = bodyCtl("bodyC");

function overrides() {
  const o = { source: {}, articOffsets: {}, articHold: {} };
  for (const c of ctlEls) {
    if (!c.cb.checked) continue;
    const x = Number(c.range.value);
    if (c.group === "vibrato") o.vibrato = x;
    else o[c.group][c.key] = x;
  }
  return o;
}

function refresh() {
  const name = $("style").value, k = Number($("intensity").value);
  $("styleAbout").textContent = STYLES[name].about;
  const st = applyStyle(name, k, [], () => ({}), {});
  for (const c of ctlEls) {
    if (c.cb.checked) continue;
    const val = c.group === "vibrato" ? st.vibrato : st[c.group][c.key] ?? DEFAULTS[c.group][c.key] ?? 0;
    c.range.value = val;
    c.show();
  }
  const v = VOICES[$("voice").value];
  if (!bodyF.cb.checked) (bodyF.range.value = v.body.female), bodyF.show();
  if (!bodyC.cb.checked) (bodyC.range.value = v.body.child), bodyC.show();
  const eff = applyStyle(name, k, [], () => ({}), overrides());
  $("effective").textContent = JSON.stringify({ body: body(), vibratoCents: eff.vibrato, source: { ...BASE_SOURCE, ...eff.source }, articOffsets: eff.articOffsets, articHold: eff.articHold, perNoteRules: STYLES[name].make(k).perNote ? "yes (bends, timed source changes, gestures per note)" : "none" }, null, 1);
}
const body = () => ({ female: Number(bodyF.range.value), child: Number(bodyC.range.value) });
for (const id of ["style", "intensity", "voice"]) $(id).addEventListener("input", refresh);

// ------------------------------------------------------------------ score preview (OpenSheetMusicDisplay)
const preview = { osmd: null, score: null, measure: null };

/** Draw `s` ({ name, bytes }) in the preview; null clears it. Resolves once it is drawn. */
async function showScore(s, note = "") {
  if (preview.score === s && s) return;
  preview.score = s;
  preview.measure = null;
  $("measureBox").hidden = true;
  $("previewNote").textContent = note;
  if (!s) {
    $("osmd").innerHTML = "";
    $("sheetEmpty").hidden = false;
    return;
  }
  $("sheetEmpty").hidden = true;
  try {
    const xml = await scoreText(s.bytes);
    // no title or credits in the drawing: the card header shows the title, and a long one is clipped there
    preview.osmd ??= new opensheetmusicdisplay.OpenSheetMusicDisplay($("osmd"), { autoResize: true, backend: "svg", drawTitle: false, drawSubtitle: false, drawComposer: false, drawLyricist: false, drawCredits: false, drawPartNames: true });
    await preview.osmd.load(xml);
    if (preview.score !== s) return; // another score was loaded meanwhile
    preview.osmd.zoom = 0.8;
    preview.osmd.render();
    $("sheet").scrollTop = 0;
  } catch (err) {
    if (preview.score !== s) return;
    $("osmd").innerHTML = `<div class="bad">The preview cannot draw this score: ${String(err.message ?? err).split("\n")[0]}</div>`;
    console.error(err);
  }
}

/** Box measure `i` (index in written order) across every staff of its system; null hides the box. */
function highlightMeasure(i) {
  const box = $("measureBox");
  const list = preview.osmd?.GraphicSheet?.MeasureList;
  if (i == null || !list?.length) {
    box.hidden = true;
    preview.measure = null;
    return;
  }
  // a measure drawn inside a multi-bar rest has no drawing of its own: box the bar it is drawn in
  let k = Math.min(i, list.length - 1);
  while (k > 0 && !list[k]?.some((g) => g?.PositionAndShape)) k--;
  const staves = (list[k] ?? []).filter((g) => g?.PositionAndShape);
  if (!staves.length) return void (box.hidden = true);
  const u = 10 * preview.osmd.zoom; // OSMD units → CSS pixels
  const ps = staves.map((g) => g.PositionAndShape);
  const x0 = Math.min(...ps.map((p) => p.AbsolutePosition.x));
  const x1 = Math.max(...ps.map((p) => p.AbsolutePosition.x + p.Size.width));
  const sys = staves[0].ParentStaffLine?.ParentMusicSystem?.PositionAndShape;
  const y0 = sys ? sys.AbsolutePosition.y + sys.BorderMarginTop : ps[0].AbsolutePosition.y - 2;
  const y1 = sys ? sys.AbsolutePosition.y + sys.BorderMarginBottom : ps.at(-1).AbsolutePosition.y + 6;
  const host = $("osmd");
  Object.assign(box.style, { left: `${host.offsetLeft + x0 * u - 2}px`, top: `${host.offsetTop + y0 * u}px`, width: `${(x1 - x0) * u + 4}px`, height: `${(y1 - y0) * u}px` });
  box.hidden = false;
  if (preview.measure !== i) {
    const sheet = $("sheet");
    const top = box.offsetTop, bottom = top + box.offsetHeight;
    if (top < sheet.scrollTop || bottom > sheet.scrollTop + sheet.clientHeight) sheet.scrollTo({ top: Math.max(0, top - 12), behavior: "smooth" });
  }
  preview.measure = i;
}

// the render being followed: { audio, score, measures: [{number, t}] }; one animation loop at a time
let following = null, loop = 0;
const measureAt = (measures, t) => {
  let i = 0;
  while (i + 1 < measures.length && measures[i + 1].t <= t) i++;
  return i;
};
async function follow(audio, s, measures) {
  following = { audio, score: s, measures };
  await showScore(s, s.melody.title || s.name);
  const id = ++loop;
  const step = () => {
    if (id !== loop || following?.audio !== audio) return;
    // the preview now shows another score (one was loaded while this render plays): no box
    if (preview.score !== s) return highlightMeasure(null);
    highlightMeasure(measureAt(measures, audio.currentTime));
    if (!audio.paused && !audio.ended) requestAnimationFrame(step);
  };
  step();
}
// OSMD redraws itself when the window is resized: box the measure again on the new layout
let resizeTimer = 0;
addEventListener("resize", () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => preview.measure != null && highlightMeasure(preview.measure), 400);
});

// ------------------------------------------------------------------ score loading
let score = null; // { name, bytes, melody }
const midiName = (m) => ["C", "C♯", "D", "E♭", "E", "F", "F♯", "G", "A♭", "A", "B♭", "B"][m % 12] + (Math.floor(m / 12) - 1);

async function load(name, bytes, lang) {
  $("scoreInfo").innerHTML = "Reading…";
  try {
    const { melody } = await ask("inspect", { bytes: bytes.slice(0), opts: {} });
    score = { name, bytes, melody };
    if (lang) $("lang").value = lang;
    $("verse").innerHTML = "";
    for (const v of melody.verses.length ? melody.verses : ["1"]) $("verse").add(new Option(`verse ${v}`, v));
    const tempo = melody.tempos.map((t) => `${Math.round(t.bpm)}${t.beat ? ` from beat ${t.beat}` : ""}`).join(", ");
    $("scoreInfo").innerHTML = `<p><b>${melody.title || name}</b> · part ${melody.partId} · ${melody.notes} notes (${melody.lyrics} with lyrics) · ${midiName(melody.low)}–${midiName(melody.high)} · ♩ = ${tempo} · ${melody.seconds.toFixed(1)} s</p>` + melody.warnings.map((w) => `<div class="warn">⚠ ${w}</div>`).join("");
    $("go").disabled = false;
    showScore(score, melody.title || name);
  } catch (err) {
    score = null;
    $("go").disabled = true;
    showScore(null);
    $("scoreInfo").innerHTML = `<div class="bad">${err.message.split("\n")[0]}</div>`;
  }
}

const drop = $("drop");
drop.onclick = () => $("file").click();
drop.onkeydown = (e) => (e.key === "Enter" || e.key === " ") && $("file").click();
$("file").onchange = async () => {
  const f = $("file").files[0];
  if (f) load(f.name, new Uint8Array(await f.arrayBuffer()));
};
drop.ondragover = (e) => {
  e.preventDefault();
  drop.classList.add("over");
};
drop.ondragleave = () => drop.classList.remove("over");
drop.ondrop = async (e) => {
  e.preventDefault();
  drop.classList.remove("over");
  const f = e.dataTransfer.files[0];
  if (f) load(f.name, new Uint8Array(await f.arrayBuffer()));
};
for (const b of document.querySelectorAll("[data-score]")) {
  b.onclick = async () => {
    const r = await fetch(`../scores/${b.dataset.score}`);
    load(b.dataset.score, new Uint8Array(await r.arrayBuffer()), b.dataset.lang);
  };
}

// ------------------------------------------------------------------ rendering
let firstRender = true;
$("go").onclick = async () => {
  if (!score) return;
  const opts = {
    lang: $("lang").value,
    voice: $("voice").value,
    body: body(),
    transpose: $("transpose").value,
    verse: $("verse").value || null,
    bpm: Number($("bpm").value) || null,
    sampleRate: Number($("sr").value),
    breaths: $("breaths").value,
    style: $("style").value,
    intensity: Number($("intensity").value),
    overrides: overrides(),
  };
  $("go").disabled = true;
  $("prog").hidden = false;
  $("prog").value = 0;
  $("status").textContent = " Planning and simulating the airway…";
  try {
    const r = await ask("render", { bytes: score.bytes.slice(0), opts }, (p) => ($("prog").value = p));
    addRender(r.wav, r.report, opts);
    $("status").textContent = ` Done: ${r.report.seconds.toFixed(1)} s of audio in ${(r.report.timing.renderMs / 1000).toFixed(1)} s (${r.report.timing.realtimeFactor.toFixed(1)}× real time).`;
  } catch (err) {
    $("status").innerHTML = ` <span class="bad">${err.message.split("\n")[0]}</span>`;
    console.error(err);
  } finally {
    $("go").disabled = false;
    $("prog").hidden = true;
  }
};

function addRender(wav, rep, opts) {
  if (firstRender) $("renders").innerHTML = "";
  firstRender = false;
  const url = URL.createObjectURL(new Blob([wav], { type: "audio/wav" }));
  const div = document.createElement("div");
  div.className = "render";
  const tweaks = Object.entries(opts.overrides).flatMap(([g, o]) => (typeof o === "object" ? Object.entries(o).map(([k, v]) => `${k} ${v}`) : [`${g} ${o}`]));
  const label = `${rep.title || score.name} · ${VOICES[opts.voice].label.split(" (")[0]} · ${STYLES[opts.style].label}${opts.style === "neutral" ? "" : ` ${Math.round(opts.intensity * 100)}%`}`;
  const sk = rep.skipped;
  const skipped = [...sk.unknown.map((s) => `${s} (unknown)`), ...sk.noSound.map((s) => `${s} (no sound yet)`), ...sk.ignoredMarks.map((s) => `${s} (mark ignored)`)];
  const fname = `${(rep.title || score.name).replace(/[^\w]+/g, "-").replace(/-+$/, "")}_${opts.voice}_${opts.style}.wav`;
  div.innerHTML = `
    <div class="label">${label}</div>
    <div class="meta">${opts.lang} · transpose ${rep.transpose >= 0 ? "+" : ""}${rep.transpose} · ${rep.notes.length} notes, ${rep.phrases} phrase(s), ${rep.breaths} breath(s) at punctuation · ${rep.seconds.toFixed(1)} s audio rendered in ${(rep.timing.renderMs / 1000).toFixed(1)} s (${rep.timing.realtimeFactor.toFixed(1)}× real time) at ${rep.sampleRate / 1000} kHz${tweaks.length ? " · manual: " + tweaks.join(", ") : ""}</div>
    <audio controls src="${url}"></audio>
    <div><a href="${url}" download="${fname}">Download WAV</a></div>
    ${skipped.length ? `<div class="warn">IPA not sung as written: ${skipped.join(", ")}</div>` : ""}
    ${rep.warnings.length ? `<details><summary>${rep.warnings.length} warning(s)</summary><ul>${rep.warnings.map((w) => `<li>${w}</li>`).join("")}</ul></details>` : ""}
    <details><summary>Pronunciation (${rep.words.length} words)</summary><table><tr><th>bar</th><th>lyric</th><th>IPA sung</th></tr>${rep.words.map((w) => `<tr><td>${w.measure}</td><td>${w.text}</td><td class="ipa">${w.ipa}</td></tr>`).join("")}</table></details>
    <details><summary>Engine controls used</summary><pre>${JSON.stringify(rep.style, null, 1)}</pre></details>`;
  $("renders").prepend(div);
  const audio = div.querySelector("audio");
  // the score preview follows this render while it plays, and jumps with it when it is skipped
  const s = score;
  audio.addEventListener("play", () => follow(audio, s, rep.measures));
  audio.addEventListener("seeked", () => follow(audio, s, rep.measures));
  audio.addEventListener("ended", () => following?.audio === audio && highlightMeasure(null));
  for (const a of document.querySelectorAll("#renders audio")) if (a !== audio) a.pause();
  audio.play().catch(() => {});
}

refresh();
ask("init")
  .then((r) => ($("engine").textContent = `engine ${r.version.engineRev.slice(0, 7)}`))
  .catch((err) => ($("engine").textContent = "engine failed to load: " + err.message));
