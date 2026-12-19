// Which IPA symbols the engine sings as written, per language inventory (SIG-247: "flag unsupported
// symbols"). Uses the engine's own skipped_ipa: unknown symbols, symbols with no sound yet, and
// marks it ignores.
//   node bench/ipa_coverage.mjs
import { readFileSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { createSinger } from "../web/pipeline.js";

const web = join(dirname(fileURLToPath(import.meta.url)), "../web");
const api = await createSinger(readFileSync(join(web, "chimera_sing.wasm")));

const INVENTORIES = {
  "Latin (ecclesiastical)": "a ɛ e i ɔ o u j w p b t d k g f v s z m n ŋ ɲ l ʎ r ɾ tʃ dʒ ts dz ʃ kʃ ɛu̯ aʊ̯",
  German: "iː ɪ eː ɛ ɛː ə ɐ aː a oː ɔ uː ʊ yː ʏ øː œ aɪ̯ aʊ̯ ɔʏ̯ p b t d k g ʔ pf ts tʃ dʒ f v s z ʃ ʒ ç x χ ʁ r ɾ h m n ŋ l j ɐ̯ n̩ l̩",
  French: "i e ɛ a ɑ ɔ o u y ø œ ə ɛ̃ ɑ̃ ɔ̃ œ̃ j ɥ w p b t d k g f v s z ʃ ʒ m n ɲ ŋ l ʁ",
  Italian: "i e ɛ a ɔ o u j w p b t d k g f v s z ʃ ʒ ts dz tʃ dʒ m n ɲ ŋ l ʎ r ɾ ː",
  Spanish: "i e a o u j w p b β t d ð k g ɣ f θ s x ʝ tʃ m n ɲ ŋ l ʎ r ɾ",
  "Portuguese (Brazilian)": "a ɐ e ɛ i o ɔ u ɐ̃ ẽ ĩ õ ũ j w j̃ w̃ ɐ̃w̃ õj̃ ẽj̃ ɐ̃j̃ p b t d k g f v s z ʃ ʒ m n ɲ l ʎ ɾ x h ʁ tʃ dʒ",
  "English (GA)": "i ɪ e ɛ æ ɑ ɔ o ʊ u ʌ ə ɚ ɝ aɪ aʊ ɔɪ eɪ oʊ p b t d k g f v θ ð s z ʃ ʒ h tʃ dʒ m n ŋ l ɹ j w ɾ",
  "Cantonese (Jyutping-style IPA)": "i y u ɛː œː ɔː aː ɐ ɵ e o ei ɐi ai ɐu au ou ɵy ɔi ui iu p pʰ t tʰ k kʰ kʷ kʷʰ ts tsʰ f s h m n ŋ l j w p̚ t̚ k̚ m̩ ŋ̍ ˥ ˧˥ ˧ ˨˩ ˩˧ ˨",
  "Mandarin (pinyin IPA)": "a o ɤ i u y ɿ ʅ ɚ ai ei au ou p pʰ t tʰ k kʰ ts tsʰ tʂ tʂʰ tɕ tɕʰ f s ʂ ɕ x ʐ m n ŋ l",
};

for (const [lang, inv] of Object.entries(INVENTORIES)) {
  const syms = inv.split(/\s+/);
  const bad = [];
  for (const s of syms) {
    const r = api.call("skipped", { text: s });
    const why = [...r.unknown.map((x) => `${x}: unknown`), ...r.noSound.map((x) => `${x}: no sound yet`), ...r.ignoredMarks.map((x) => `${x}: mark ignored`)];
    if (why.length) bad.push(`${s} (${why.join("; ")})`);
  }
  console.log(`${lang}: ${syms.length - bad.length}/${syms.length} as written`);
  if (bad.length) console.log("   " + bad.join("\n   "));
}
