// Render scores with the same pipeline as the page, in Node (wasm, single thread).
//
//   node bench/render.mjs <score> <out-stem> [key=value ...]
//     lang=en|la|de|fr|it|pt|es|es-rioplatense|es-castellano|zh|yue|ipa|tr|fi  voice=soprano|alto|tenor|bass|child  style=<styles.js name>
//     intensity=0..1  transpose=auto|<semitones>  bpm=<n>  sampleRate=<Hz>  vibrato=<cents>
//
// Writes <out-stem>.wav (normalised to −1 dBFS) and <out-stem>.json (the render report: notes,
// planned segments, timing, warnings, unsupported IPA).
import { readFileSync, writeFileSync, mkdirSync } from "node:fs";
import { gunzipSync } from "node:zlib";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { createSinger, renderScore, encodeWav, loadCantonese } from "../web/pipeline.js";

const web = join(dirname(fileURLToPath(import.meta.url)), "../web");
const [score, stem, ...kv] = process.argv.slice(2);
if (!score || !stem) {
  console.error("usage: node bench/render.mjs <score> <out-stem> [key=value ...]");
  process.exit(1);
}
const opts = Object.fromEntries(kv.map((s) => s.split("=")).map(([k, v]) => [k, isNaN(Number(v)) || v === "" ? v : Number(v)]));
if (opts.vibrato !== undefined) opts.overrides = { vibrato: opts.vibrato };
const api = await createSinger(readFileSync(join(web, "chimera_sing.wasm")));
api.call("loadDict", { text: gunzipSync(readFileSync(join(web, "cmudict.txt.gz"))).toString() });
api.call("loadMandarin", { text: gunzipSync(readFileSync(join(web, "mandarin.txt.gz"))).toString() });
loadCantonese(gunzipSync(readFileSync(join(web, "cantonese.txt.gz"))).toString());
if (opts.dump) {
  // also write the song request (for the native example)
  const orig = api.call;
  api.call = (fn, args) => {
    if (fn === "prepare") writeFileSync(opts.dump, JSON.stringify(args.song));
    return orig(fn, args);
  };
}
const mem0 = process.memoryUsage().rss;
const { samples, report } = await renderScore(api, readFileSync(score), opts);
report.rssMB = process.memoryUsage().rss / 2 ** 20;
report.rssDeltaMB = (process.memoryUsage().rss - mem0) / 2 ** 20;
mkdirSync(dirname(stem), { recursive: true });
writeFileSync(`${stem}.wav`, encodeWav(samples, report.sampleRate));
writeFileSync(`${stem}.json`, JSON.stringify(report, null, 1));
const t = report.timing;
console.log(`${stem}.wav  ${report.seconds.toFixed(2)} s audio, render ${(t.renderMs / 1000).toFixed(2)} s (${t.realtimeFactor.toFixed(2)}× real time), peak ${report.peak.toFixed(3)}`);
if (report.warnings.length) console.log("  warnings:\n   " + report.warnings.join("\n   "));
const sk = report.skipped;
if (sk.unknown.length || sk.noSound.length || sk.ignoredMarks.length) console.log("  IPA not sung as written:", JSON.stringify(sk));
