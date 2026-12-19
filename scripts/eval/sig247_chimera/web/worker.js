// Renders off the main thread: the engine runs ~3× faster than real time in wasm, so a long
// song takes a while and the page must stay responsive.
import { createSinger, inspectScore, renderScore, encodeWav, loadCantonese } from "./pipeline.js";

let ready = null;
function init() {
  ready ??= (async () => {
    const api = await createSinger(await (await fetch("./chimera_sing.wasm")).arrayBuffer());
    const gunzip = async (url) => new Response((await fetch(url)).body.pipeThrough(new DecompressionStream("gzip"))).text();
    api.call("loadDict", { text: await gunzip("./cmudict.txt.gz") });
    api.call("loadMandarin", { text: await gunzip("./mandarin.txt.gz") });
    loadCantonese(await gunzip("./cantonese.txt.gz"));
    return { api, version: api.call("version") };
  })();
  return ready;
}

self.onmessage = async (e) => {
  const { id, type, bytes, opts } = e.data;
  try {
    if (type === "init") {
      const { version } = await init();
      self.postMessage({ id, ok: true, version });
    } else if (type === "inspect") {
      const m = await inspectScore(bytes, opts);
      const pitches = m.notes.map((n) => n.midi);
      self.postMessage({ id, ok: true, melody: { title: m.title, parts: m.parts, partId: m.partId, verse: m.verse, verses: m.verses, tempos: m.tempos, warnings: m.warnings, notes: m.notes.length, lyrics: m.notes.filter((n) => n.lyric).length, low: Math.min(...pitches), high: Math.max(...pitches), seconds: m.notes.length ? m.notes[m.notes.length - 1].t + m.notes[m.notes.length - 1].dur : 0 } });
    } else if (type === "render") {
      const { api } = await init();
      let last = 0;
      const { samples, report } = await renderScore(api, bytes, opts, (p) => {
        if (p - last > 0.02 || p === 1) {
          last = p;
          self.postMessage({ id, progress: p });
        }
      });
      const wav = encodeWav(samples, report.sampleRate);
      self.postMessage({ id, ok: true, wav, report }, [wav.buffer]);
    }
  } catch (err) {
    self.postMessage({ id, error: String(err?.stack ?? err) });
  }
};
