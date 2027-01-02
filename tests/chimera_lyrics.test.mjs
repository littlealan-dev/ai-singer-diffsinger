import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { lyricsToSyllables } from "../src/chimera/lyrics.mjs";
import { createSinger, cutPoints } from "../src/chimera/worker.mjs";

const wasm = new URL("../src/chimera/wrapper/target/wasm32-unknown-unknown/release/chimera_sing.wasm", import.meta.url);
const api = await createSinger(readFileSync(wasm));

function line(words, dur = 0.5) {
  return words.map((text, i) => ({
    t: 0.4 + i * dur, dur, midi: 65, lyric: text ? { text, syllabic: "single" } : null,
  }));
}

test("German word-final R after long i opens into a vowel before a consonant", () => {
  const notes = line(["Wir", "sind", "mir", "zu", "dir", "sei", "ihr", "seid", "vier", "Mann"]);
  const { words, warnings } = lyricsToSyllables(notes, "de", api);
  assert.deepEqual(warnings, []);
  assert.deepEqual(words.filter((_, i) => i % 2 === 0).map(w => w.ipa), ["viɐ", "miɐ", "diɐ", "ʔiɐ", "fiɐ"]);
});

test("leave breaks, held notes, vowel onsets and other R contexts alone", () => {
  const notes = line(["Wir", "sind", "wir,", "sind", "wir", null, "sind", "wir", "am", "Tor", "wird", "frei", "mir"]);
  notes[0].dur -= 0.1;
  const { syls } = lyricsToSyllables(notes, "de", api);
  for (const i of [0, 2, 4, 7, 9, 10, 12]) assert.equal(syls[i].coda[0].ipa, "ʁ");
  assert.equal(syls[11].onset[1].ipa, "ʁ");
  const ipa = lyricsToSyllables(line(["viʁ", "da"]), "ipa", api);
  assert.equal(ipa.syls[0].coda[0].ipa, "ʁ");
});

test("the planner keeps the original R slot even when a short note squeezes it", () => {
  for (const female of [0, 1]) {
    const body = { female, child: 0 };
    for (const dur of [0.5, 0.12]) {
      const notes = line(["Wir", "sind"], dur);
      const { syls } = lyricsToSyllables(notes, "de", api, body);
      const song = { body, notes: notes.map((n, i) => ({ ...n, syl: syls[i] })) };
      const trial = api.call("prepare", { song });
      syls[0].coda = [{ ipa: "ʁ" }];
      const original = api.call("prepare", { song });
      assert.equal(trial.segments[2].ipa, "ɐ");
      assert.equal(original.segments[2].ipa, "ʁ");
      const timing = plan => plan.segments.map(({ t0, t1 }) => [t0, t1]);
      assert.deepEqual(timing(trial), timing(original));
      assert.equal(trial.samples, original.samples);
    }
  }
});

const en = (words, dur = 0.5) => {
  const notes = line(words, dur);
  const { syls, warnings } = lyricsToSyllables(notes, "en", api);
  assert.deepEqual(warnings, []);
  return notes.map(({ t, dur, midi }, i) => ({ t, dur, midi, syl: syls[i] }));
};

function prepare(song) {
  const plan = api.call("prepare", { song });
  assert.equal(plan.error, undefined);
  return plan;
}

test("English final T follows two different word boundaries and a held vowel", () => {
  const notes = en(["cut", null, "now", "hot", "soup"]);
  const original = prepare({ notes });
  const updated = prepare({ notes, language: "en" });
  assert.equal(updated.gestures, original.gestures + 2);
  assert.deepEqual({ ...updated, gestures: original.gestures }, original);
  assert.deepEqual(prepare({ notes, language: "en" }), updated);
  assert.deepEqual(prepare({ notes, language: "de" }), original);
});

test("keep breaks, clusters, other releases and explicit controls intact", () => {
  const rest = en(["cut", "now"]);
  rest[1].t += 0.25;
  const internal = en(["cut", "now"]);
  internal[0].syl.wordEnd = false;
  for (const notes of [rest, internal, en(["cut,", "now"]), en(["cut", null, "a"]),
                       en(["lost", "now"]), en(["cut", "tea"]), en(["hot"])]) {
    assert.deepEqual(prepare({ notes, language: "en" }), prepare({ notes }));
  }
  const notes = en(["cut", "now"]);
  for (const control of [{articHold: {velum: 0}}, {articOffsets: {velum: 0.01}},
                         {gestures: [{t0: 0.5, t1: 0.7, rampIn: 0.02, rampOut: 0.02,
                                      strength: 1, targets: {closure: 0.1}}]}]) {
    assert.deepEqual(prepare({ notes, ...control, language: "en" }), prepare({ notes, ...control }));
  }
});

test("Cantonese gw/kw round during the onset and retain the aspiration contrast", () => {
  for (const female of [0, 1]) {
    const body = { female, child: 0 };
    for (const dur of [0.15, 0.55]) {
      const notes = line(["gwong1", "kwok3", "gwaa1", "kwai1", "gwit1", "gong1", "wong4"], dur);
      const { syls, warnings } = lyricsToSyllables(notes, "yue", api, body);
      assert.deepEqual(warnings, []);
      assert.deepEqual(syls.map(s => s.nucleus.ipa), ["u̠ɔ", "u̠ɔ", "u̠a", "ɐ", "i", "ɔ", "ɔ"]);
      assert.deepEqual(syls.slice(0, 5).map(s => s.onset[0].aspirated), [false,true,false,true,false]);
      assert.deepEqual(syls.map(s => s.onset.map(o => o.ipa).join("")), ["k","k","k","ku̠","ku̠","k","w"]);
      const song = { body, language:"yue", notes: notes.map((n,i) => ({ ...n, syl:syls[i] })) };
      const plan = api.call("prepare", { song });
      assert.ok(!plan.error, plan.error);
      assert.equal(plan.segments.filter(s => s.ipa === "u̠").length, 5);
      assert.ok(plan.segments.every(s => s.t1 >= s.t0 && Number.isFinite(s.t1)));
    }
  }
});

test("Cantonese uk has its own target, without changing ung, ok, yu or u", () => {
  for (const female of [0, 1]) {
    const body = { female, child: 0 };
    const { syls, warnings } = lyricsToSyllables(
      line(["muk6", "guk1", "uk", "luk6", "mung4", "mok6", "jyu4", "gu2"]), "yue", api, body);
    assert.deepEqual(warnings, []);
    assert.deepEqual(syls.map(s => s.nucleus.ipa), ["o","o","o","o","ʊ","ɔ","y","u"]);
    for (const s of syls.slice(0,4)) {
      assert.equal(s.coda[0].ipa, "k");
      assert.equal(s.coda[0].aspirated, false);
    }
  }
});

test("Cantonese kw has extra aspiration without changing plain k, w or gw", () => {
  const { syls, warnings } = lyricsToSyllables(
    line(["gwong1", "kwong4", "kong3", "wong4", "kwai1", "gwai1"]), "yue", api);
  assert.deepEqual(warnings, []);
  const [gw, kw, k, w, kwai, gwai] = syls;
  assert.equal(gw.onset[0].aspirated, false);
  assert.equal(gwai.onset[0].aspirated, false);
  assert.equal(w.onset[0].ipa, "w");
  assert.equal(k.onset[0].vot, 0.061);
  assert.ok(kw.onset[0].vot > k.onset[0].vot);
  assert.equal(kw.voiceLag, kw.onset[0].vot);
  assert.equal(kwai.onset[0].vot, kw.voiceLag);
  assert.equal(kwai.onset[1].dur, 0.050 + kw.voiceLag);
  assert.equal(kwai.voiceLag, 0);
});

test("a take may be cut at the first sound of every syllable", () => {
  const cases = {
    de: [["Al-", "les", "schläft,", null, "ein-", "sam", "wacht"], "ʔlʃʔzv", "syllable word phrase syllable word"],
    en: [["A", "sweet", "sound.", null, "am", "see", "spring"], "ʌssæss", "word word phrase word word"],
    yue: [["hoi2", "bin3", "taam5，", null, "gwong1", "kwok3", "oi3"], "hptkkʔ", "word word phrase word word"],
  };
  for (const [language, [words, sounds, kinds]] of Object.entries(cases)) {
    for (const dur of [0.3, 0.8]) {
      const notes = line(words.map(w => w?.replace("-", "")), dur);
      notes.forEach((n, i) => {
        if (words[i]?.endsWith("-")) n.lyric.syllabic = "begin";
        if (words[i - 1]?.endsWith("-")) n.lyric.syllabic = "end";
      });
      const { syls, warnings } = lyricsToSyllables(notes, language, api, undefined, true);
      assert.deepEqual(warnings, []);
      const sung = notes.map((n, i) => ({ ...n, syl: syls[i] }));
      const { segments } = prepare({ notes: sung, language, combinedSinger: true });
      const cuts = cutPoints(sung, segments);
      assert.equal(cuts.map(c => c[1]).join(" "), kinds);
      const first = cuts.map(([t]) => segments.find(s => s.t0 === t).ipa.normalize("NFD")[0]);
      assert.equal(first.join(""), sounds.slice(1), `${language} ${dur}`);
      for (const [t] of cuts) {
        assert.ok(!segments.some(s => s.kind === "vowel" && s.t0 < t - 1e-6 && s.t1 > t + 1e-6));
      }
    }
  }
});
