// Score lyrics → one CHIMERA Syllable per sung note.
//
//   en, tr, fi  the engine's own front ends (English: CMUdict + letter-to-sound rules)
//   es, es-rioplatense, es-castellano  the engine's Spanish front end in its three dialect presets
//   zh          Mandarin through the engine's front end: Han characters (its MIT lexicon) or pinyin
//   yue         Cantonese: Han characters through ToJyutping's dictionary, or Jyutping; Jyutping → IPA by rule
//   la          ecclesiastical (Italianate) Latin, rules below
//   de          German, rules below (stage pronunciation simplified)
//   fr          French, classical sung diction, rules below
//   it          Italian, rules below
//   pt          Brazilian Portuguese, rules below
//   ipa         each score syllable is written in IPA ("ˈdɔ", "mi", "num")
//
// The rule front ends are the SIG-247 test of "a new language is pronunciation rules, a lexicon and
// native-speaker review, not a new voicebank": each is ~40-400 lines of rules, written for this
// evaluation and not reviewed by a native speaker.

const seg = (ipa, extra = {}) => ({ ipa, ...extra });

/** The notes' lyrics as words: pieces (score syllables) and melisma notes after each piece. */
export function scoreWords(notes) {
  const words = [];
  let open = null;
  const leading = [];
  notes.forEach((n, i) => {
    const l = n.lyric;
    if (!l) {
      const w = open ?? words[words.length - 1];
      if (!w) leading.push(i);
      else w.holds[w.holds.length - 1].push(i);
      return;
    }
    if (!open || l.syllabic === "single" || l.syllabic === "begin") {
      open = { pieces: [], noteIdx: [], holds: [], measure: n.measure };
      words.push(open);
    }
    open.pieces.push(l.text.trim());
    open.noteIdx.push(i);
    open.holds.push([]);
    if (l.syllabic === "single" || l.syllabic === "end") open = null;
  });
  return { words, leading };
}

const letters = (s) =>
  s
    .toLowerCase()
    .replace(/[æ]/g, "ae")
    .replace(/[œ]/g, "oe")
    .normalize("NFD")
    // accents go (Dóminus → dominus); the umlaut on a, o, u stays for German
    .replace(/[̀-ͯ]/g, (m, off, str) => (m === "̈" && /[aou]/.test(str[off - 1]) ? m : ""))
    .normalize("NFC")
    .replace(/[^a-zäöüß]/g, "");

// ------------------------------------------------------------------ Latin (ecclesiastical)
const LA_FRONT = /^(e|i|y|ae|oe)/;
function g2pLatin(word) {
  const w = word.replace(/[äöü]/g, (c) => ({ ä: "a", ö: "o", ü: "u" })[c]).replace(/ß/g, "ss");
  const out = []; // {ipa, v: bool, at}
  const isV = (c) => /[aeiouy]/.test(c ?? "");
  let i = 0;
  while (i < w.length) {
    const c = w[i], rest = w.slice(i), next = w[i + 1], after = w.slice(i + 1);
    const push = (ipa, v, n = 1, at = i) => {
      out.push({ ipa, v, at });
      i += n;
    };
    if (rest.startsWith("ae") || rest.startsWith("oe")) push("ɛ", true, 2);
    else if (rest.startsWith("au")) push("aʊ", true, 2);
    else if (c === "i" && isV(next) && (i === 0 || isV(w[i - 1]))) push("j", false); // iam, eius
    else if (c === "j") push("j", false);
    else if (isV(c)) push({ a: "a", e: "ɛ", i: "i", o: "ɔ", u: "u", y: "i" }[c], true);
    else if (rest.startsWith("qu")) {
      out.push({ ipa: "k", v: false, at: i }, { ipa: "w", v: false, at: i + 1 });
      i += 2;
    } else if (rest.startsWith("ngu") && isV(w[i + 3])) {
      out.push({ ipa: "ŋ", v: false, at: i }, { ipa: "g", v: false, at: i + 1 }, { ipa: "w", v: false, at: i + 2 });
      i += 3;
    } else if (rest.startsWith("sc") && LA_FRONT.test(w.slice(i + 2))) push("ʃ", false, 2);
    else if (rest.startsWith("xc") && LA_FRONT.test(w.slice(i + 2))) {
      out.push({ ipa: "k", v: false, at: i }, { ipa: "ʃ", v: false, at: i + 1 });
      i += 2;
    } else if (rest.startsWith("cc") && LA_FRONT.test(w.slice(i + 2))) {
      out.push({ ipa: "t", v: false, at: i }, { ipa: "tʃ", v: false, at: i + 1 });
      i += 2;
    } else if (rest.startsWith("ch")) push("k", false, 2);
    else if (rest.startsWith("ph")) push("f", false, 2);
    else if (rest.startsWith("th")) push("t", false, 2);
    else if (rest.startsWith("rh")) push("r", false, 2);
    else if (rest.startsWith("gn")) {
      out.push({ ipa: "ɲ", v: false, at: i + 1 }); // the ɲ starts the next syllable (a-gnus → a-ɲus)
      i += 2;
    } else if (c === "c") push(LA_FRONT.test(after) ? "tʃ" : "k", false);
    else if (c === "g") push(LA_FRONT.test(after) ? "dʒ" : "g", false);
    else if (c === "h") {
      if (w === "mihi" || w === "nihil") push("k", false);
      else i++; // silent
    } else if (rest.startsWith("ti") && isV(w[i + 2]) && !/[stx]/.test(w[i - 1] ?? "")) push("ts", false); // gratia
    else if (c === "x") {
      out.push({ ipa: "k", v: false, at: i }, { ipa: "s", v: false, at: i });
      i++;
    } else if (c === "z") push("dz", false);
    else if (c === "n" && /^(c[^eiy]|c$|g[^eiy]|g$|qu|x|k)/.test(after) && !after.startsWith("ce") && !after.startsWith("ge")) push("ŋ", false);
    else if ("bdfklmnprstv".includes(c)) push(c === "r" ? "r" : c, false);
    else if (c === "w") push("v", false);
    else i++;
  }
  return out;
}

// ------------------------------------------------------------------ German
const DE_LONG_MONO_SHORT = new Set(["das", "des", "es", "mit", "im", "in", "ist", "bis", "um", "ob", "an", "man", "hat", "was", "ab", "ins", "am", "un", "und", "wenn", "denn", "dann", "von", "vom", "zum", "zur"]);
const DE_LONG_WORDS = new Set(["hoch", "nach", "buch", "tuch"]);
const DE_PREFIX = /^(be|ge|er|ver|zer|ent|emp|miss)/;
const DE_VOWEL = { a: ["a", "a"], e: ["e", "ɛ"], i: ["i", "ɪ"], o: ["o", "ɔ"], u: ["u", "ʊ"], ä: ["ɛ", "ɛ"], ö: ["ø", "œ"], ü: ["y", "y"], y: ["y", "y"] }; // [long, short]; ʏ has no sound in the engine yet → y

// In "wir betreten", release the long [i] into unstressed [ɐ] on the same note.
// Keep the R's timing budget so the native planner can still squeeze short notes.
function vocalizeGermanFinalR(syls, api, body) {
  let duration;
  for (let i = 0; i + 1 < syls.length; i++) {
    const s = syls[i], next = syls[i + 1];
    if (!s.wordEnd || s.phraseEnd || s.nucleus.ipa !== "i") continue;
    if (s.coda.length !== 1 || s.coda[0].ipa !== "ʁ") continue;
    if (next.melisma || !next.onset.length || next.onset[0].ipa === "ʔ") continue;
    duration ??= api.call("sungCodaDuration", { ipa: "ʁ", body });
    if (!Number.isFinite(duration) || duration <= 0) throw Error("Missing sung R duration in CHIMERA wrapper");
    s.coda[0] = seg("ɐ", { dur: duration });
  }
}

// After a "ch" the tongue tip comes up from far back: CHIMERA's gum-ridge [t] strikes the
// palate on the way and sticks there, a hard release that sounds like "tsch" ("Nacht",
// "Tochter"). Its dental [t̪] closes at the teeth, as German singers do.
function dentalTAfterGermanCh(syls) {
  let prev;
  const assimilate = (c) => {
    const out = c.ipa === "t" && (prev === "x" || prev === "ç") ? { ...c, ipa: "t̪" } : c;
    prev = c.ipa;
    return out;
  };
  for (const s of syls) {
    if (!s.melisma) {
      s.onset = s.onset.map(assimilate);
      prev = undefined; // the vowel
      s.coda = s.coda.map(assimilate);
    }
    if (s.phraseEnd) prev = undefined;
  }
}

function g2pGerman(word, pieceStarts) {
  const w = word;
  const out = [];
  const isV = (c) => /[aeiouäöüy]/.test(c ?? "");
  // which piece (score syllable) a letter is in, and whether that piece is stressed
  const pieceOf = (at) => {
    let k = 0;
    for (let j = 0; j < pieceStarts.length; j++) if (at >= pieceStarts[j]) k = j;
    return k;
  };
  const stressedPiece = pieceStarts.length > 1 && DE_PREFIX.test(w) && w.match(DE_PREFIX)[0].length === pieceStarts[1] ? 1 : 0;
  const mono = pieceStarts.length === 1;
  let i = 0;
  let prevVowel = null; // last vowel letter group, for ch
  while (i < w.length) {
    const c = w[i], rest = w.slice(i);
    const push = (ipa, v, n = 1, at = i) => {
      out.push({ ipa, v, at });
      i += n;
    };
    if (i === 0 && isV(c)) out.push({ ipa: "ʔ", v: false, at: 0 }); // a vowel-initial word starts with a glottal stop
    // diphthongs and long spellings
    if (rest.startsWith("ie")) {
      prevVowel = "i";
      push("i", true, 2);
      continue;
    }
    if (/^(ei|ey|ai|ay)/.test(rest)) {
      prevVowel = "i";
      push("aɪ", true, 2);
      continue;
    }
    if (/^(eu|äu)/.test(rest)) {
      prevVowel = "i";
      push("ɔɪ", true, 2); // ɔʏ: the engine's nearest diphthong
      continue;
    }
    if (rest.startsWith("au")) {
      prevVowel = "u";
      push("aʊ", true, 2);
      continue;
    }
    if (isV(c)) {
      const piece = pieceOf(i);
      const stressed = piece === stressedPiece || mono;
      let n = 1;
      let long;
      if (w[i + 1] === c && c !== "ä" && c !== "ö" && c !== "ü") {
        long = true;
        n = 2;
      } else if (w[i + 1] === "h" && !isV(w[i + 2])) {
        long = true;
        n = 2; // the h only lengthens
      } else {
        // consonant letters before the next vowel (ch/sch/ck count as two)
        let j = i + 1;
        while (j < w.length && !isV(w[j])) j++;
        const cons = w.slice(i + 1, j);
        const consCount = cons.replace(/sch/g, "ʃʃ").replace(/ch/g, "xx").replace(/ck/g, "kk").length;
        if (j >= w.length) long = consCount === 0 || (mono && consCount === 1 && !DE_LONG_MONO_SHORT.has(w)) || DE_LONG_WORDS.has(w);
        else long = consCount <= 1 || DE_LONG_WORDS.has(w);
      }
      let ipa;
      if (c === "e" && !stressed) {
        // unstressed e: -er → ɐ, else schwa
        ipa = w[i + 1] === "r" && !isV(w[i + 2]) ? "ɐ" : "ə";
        if (ipa === "ɐ") n = 2;
      } else ipa = DE_VOWEL[c][long ? 0 : 1];
      prevVowel = c;
      push(ipa, true, n);
      continue;
    }
    // consonants
    const nextIsV = isV(w[i + 1]);
    if (rest.startsWith("tsch")) push("tʃ", false, 4);
    else if (rest.startsWith("sch")) push("ʃ", false, 3);
    else if (rest.startsWith("chs")) {
      out.push({ ipa: "k", v: false, at: i }, { ipa: "s", v: false, at: i + 2 });
      i += 3;
    } else if (rest.startsWith("ch")) push(prevVowel && "aou".includes(prevVowel) ? "x" : "ç", false, 2);
    else if (rest.startsWith("ck")) push("k", false, 2, i + 1);
    else if (rest.startsWith("tz")) push("ts", false, 2, i + 1);
    else if (rest.startsWith("pf")) push("pf", false, 2);
    else if (rest.startsWith("ph")) push("f", false, 2);
    else if (rest.startsWith("th")) push("t", false, 2);
    else if (rest.startsWith("qu")) {
      out.push({ ipa: "k", v: false, at: i }, { ipa: "v", v: false, at: i + 1 });
      i += 2;
    } else if (rest.startsWith("ng")) push("ŋ", false, 2);
    else if (rest.startsWith("nk")) push("ŋ", false, 1);
    else if (/^(sp|st)/.test(rest) && i === 0) push("ʃ", false, 1); // Stein, Sprache
    else if (c === "g" && i >= 1 && w[i - 1] === "i" && (i + 1 >= w.length || !isV(w[i + 1]))) push("ç", false); // -ig → ɪç
    else if (c === "ß") push("s", false);
    else if (c === "s") {
      const voiced = nextIsV && (i === 0 || isV(w[i - 1]) || /[lmnr]/.test(w[i - 1]));
      if (w[i + 1] === "s") push("s", false, 2, i + 1);
      else push(voiced ? "z" : "s", false);
    } else if (c === "z") push("ts", false);
    else if (c === "x") {
      out.push({ ipa: "k", v: false, at: i }, { ipa: "s", v: false, at: i });
      i++;
    } else if (c === "v") push("f", false);
    else if (c === "w") push("v", false);
    else if (c === "j") push("j", false);
    else if (c === "h") {
      if (nextIsV) push("h", false);
      else i++;
    } else if (c === "r") push("ʁ", false);
    else if ("bdg".includes(c)) {
      // final devoicing: at the end of the word or before a consonant
      const dev = i + 1 >= w.length || (!isV(w[i + 1]) && !/[lr]/.test(w[i + 1]));
      push(dev ? { b: "p", d: "t", g: "k" }[c] : c, false);
    } else if ("fklmnpt".includes(c)) {
      // a doubled consonant is one sound, starting the next syllable (Him-mel → hɪ-məl)
      if (w[i + 1] === c) push(c, false, 2, i + 1);
      else push(c, false);
    } else i++;
  }
  return out;
}

// ------------------------------------------------------------------ shared by French, Italian, Portuguese
/** Lower case with the accents kept; apostrophes kept only where they elide (French l'âme). */
const lettersAcc = (keepApostrophe) => (s) =>
  s
    .toLowerCase()
    .replace(/[’ʼ`´]/g, "'")
    .normalize("NFC")
    .replace(keepApostrophe ? /[^a-zà-öø-ÿœæ']/g : /[^a-zà-öø-ÿœæ]/g, "")
    .replace(/^'+|'+$/g, "");

const IPA_VOWELS = "aeiouyɑɛɔœøəɐɪʊæʌɤɨʉɯɵɘɜɞɶɒ";
/** A short IPA string → phones (for the few irregular words written out in IPA). */
const ipaPhones = (str, at) => (str.match(/(?:tʃ|dʒ|ts|dz|.)̃?/gu) ?? []).map((ipa) => ({ ipa, v: IPA_VOWELS.includes(ipa[0]), at }));

const vowelGroups = (w, isV) => {
  let n = 0;
  for (let k = 0; k < w.length; k++) if (isV(w[k]) && !isV(w[k - 1])) n++;
  return n;
};

// ------------------------------------------------------------------ French (classical sung diction)
// Sung French: a mute e is sung (ə) when the score gives it its own note and silent otherwise; the r
// is the singers' tongue-tip r; liaison after the usual short words (les‿anges).
const FR_V = "aàâäeéèêëiîïoôöuùûüyÿœæ";
const frV = (c) => !!c && FR_V.includes(c);
const FR_FRONT = "eéèêëiîïy";
const FR_R = "r";
const FR_E_MONO = new Set(["les", "des", "mes", "tes", "ses", "ces"]);
const FR_ER_OPEN = new Set(["mer", "fer", "cher", "fier", "hier", "hiver", "enfer", "amer", "ver", "vers", "envers", "travers", "univers", "divers", "pervers", "tiers", "cancer", "éther", "jupiter", "lucifer"]);
// -ent words that are not a verb's silent plural ending (besides one-syllable words and -ment)
const FR_ENT_NASAL = new Set(["argent", "présent", "absent", "content", "serpent", "parent", "torrent", "accent", "talent", "ardent", "prudent", "innocent", "orient", "occident", "souvent", "client", "patient", "violent", "évident", "excellent", "éminent", "adolescent", "président", "régent", "agent", "urgent", "fervent", "couvent", "différent", "indifférent", "intelligent", "diligent", "équivalent", "omniprésent", "puissant"]);
// verbs whose silent plural ending happens to be -ment
const FR_ENT_MUTE = new Set(["aiment", "dorment", "endorment", "ferment", "sèment", "charment", "forment", "animent", "allument", "fument", "consument", "expriment", "désarment", "calment", "nomment", "proclament", "acclament", "réclament", "enflamment", "affirment", "confirment"]);
// irregular words, written out per piece count (1 piece, 2 pieces, …; "|" between pieces)
const FR_IRREG = {
  fils: ["fis"], christ: ["krist"], sept: ["sɛt"], huit: ["ɥit"], six: ["sis"], dix: ["dis"], cinq: ["sɛ̃k"], os: ["ɔs"], but: ["byt"], net: ["nɛt"],
  sens: ["sɑ̃s"], mars: ["mars"], ours: ["urs"], lis: ["lis"], lys: ["lis"], ouest: ["wɛst"], clef: ["kle"], eu: ["y"], eus: ["y"], eut: ["y"],
  femme: ["fam", "fa|mə"], femmes: ["fam", "fa|mə"], hélas: [null, "e|las"], jadis: [null, "ʒa|dis"], monsieur: [null, "mə|sjø"], second: [null, "sə|gɔ̃"], seconde: [null, "sə|gɔ̃d", "sə|gɔ̃|də"],
  ennemi: [null, "ɛn|mi", "ɛ|nə|mi"], ennemis: [null, "ɛn|mi", "ɛ|nə|mi"], hautbois: ["obwa", "o|bwa"],
  solennel: [null, null, "sɔ|la|nɛl"], solennelle: [null, null, "sɔ|la|nɛl", "sɔ|la|nɛ|lə"],
};
const FR_ILL_L = new Set(["ville", "villes", "mille", "milles", "tranquille", "tranquilles", "village", "villages", "million", "millions", "lille"]);
const FR_L_SILENT = new Set(["gentil", "fusil", "outil", "sourcil", "persil", "nombril"]);
// liaison: the silent final consonant sounds before a word starting with a vowel or a mute h
const FR_LIAISON = Object.fromEntries([
  ...["les", "des", "mes", "tes", "ses", "ces", "aux", "nos", "vos", "leurs", "nous", "vous", "ils", "elles", "dans", "sans", "chez", "sous", "très", "plus", "tous", "toutes", "quels", "quelles", "deux", "trois", "doux", "mais"].map((w) => [w, "z"]),
  ...["on", "en", "un", "mon", "ton", "son", "aucun", "bien", "rien", "divin", "bon", "plein", "certain"].map((w) => [w, "n"]),
  ...["est", "c'est", "n'est", "sont", "ont", "tout", "petit", "grand", "quand", "saint", "cent", "font", "vont"].map((w) => [w, "t"]),
]);
const FR_H_ASPIRE = /^h(aut|éro|ont|ors|ain|âte|ardi|asard|aine|arpe|élas|urle|ibou|amea|aïr)/;
const FR_NO_LIAISON_BEFORE = new Set(["et", "ou", "oui", "onze", "onzième"]);
/** The consonant a word hands to a following vowel (liaison): the short words above, and verb endings. */
function frLiaison(word) {
  if (FR_LIAISON[word]) return FR_LIAISON[word];
  if (/[^aeiouy]ent$/.test(word) && !frEntNasal(word)) return "t"; // chantent‿un
  if (/ez$/.test(word) && word.length > 3) return "z"; // venez‿adorer
  return null;
}

/** A French word ends in -ent: a sounding nasal (moment, dent) or a verb's silent plural (chantent)? */
function frEntNasal(core) {
  const base = core.replace(/s$/, "");
  if (vowelGroups(base, frV) === 1) return true;
  if (/[vt]ient$/.test(base)) return true;
  if (FR_ENT_MUTE.has(base)) return false;
  return FR_ENT_NASAL.has(base) || base.endsWith("ment");
}

function g2pFrench(word, pieceStarts) {
  const out = [];
  const pieceOf = (at) => {
    let k = 0;
    for (let j = 0; j < pieceStarts.length; j++) if (at >= pieceStarts[j]) k = j;
    return k;
  };
  const ap = word.lastIndexOf("'");
  if (ap < 0 && FR_IRREG[word]) {
    const forms = FR_IRREG[word];
    const form = forms[pieceStarts.length - 1];
    const parts = form?.split("|");
    if (parts?.length === pieceStarts.length) return parts.flatMap((p, k) => ipaPhones(p, pieceStarts[k]));
  }
  if (ap > 0) frScan(word, 0, ap, true, pieceOf, out); // l' d' j' qu' c' jusqu': the clitic's consonants all sound
  frScan(word, ap + 1, word.length, false, pieceOf, out);
  return out;
}

function frScan(w, start, end, elided, pieceOf, out) {
  const core = w.slice(start, end);
  const mono = vowelGroups(core, frV) === 1;
  const add = (ipa, v, at, extra) => out.push({ ipa, v, at, ...extra });
  const isV = (k) => k < end && frV(w[k]);
  const front = (k) => k < end && FR_FRONT.includes(w[k]);
  const same = (a, b) => pieceOf(a) === pieceOf(b);
  // n/m after a vowel spelling makes it nasal unless a vowel or another n/m follows (bon, bonne, ami)
  const nasalNext = (k) => k < end && "nm".includes(w[k]) && (k + 1 >= end || (!frV(w[k + 1]) && !"nmh".includes(w[k + 1])));
  // final e / es / verb -ent: the mute e
  const muteTail = (k) => {
    const t = w.slice(k, end);
    return t === "e" || (t === "es" && !mono) || ((t === "ent" || t === "ents") && !frEntNasal(core));
  };
  // only silent letters left (temps, doigts, grand, nez): b p d g t x z s at the end of a word
  const silentTail = (k) => !elided && /^[bpdgtxzs]+$/.test(w.slice(k, end));
  const euQuality = (k) => {
    const t = w.slice(k, end);
    if (!t || /^[sxtd]$/.test(t) || /^ses?$/.test(t) || /^se$/.test(t)) return "ø"; // Dieu, deux, heureuse
    return isV(k) ? "ø" : "œ"; // fleur, cœur, seul, jeune
  };
  const eQuality = (i) => {
    const t = w.slice(i, end);
    if (t === "e") return { ipa: "ə", mute: true };
    if (t === "es") return mono ? { ipa: FR_E_MONO.has(core) ? "e" : "ɛ" } : { ipa: "ə", mute: true };
    if (core === "et") return { ipa: "e" };
    if (core === "est") return { ipa: "ɛ" };
    if (/^ers?$/.test(t)) return { ipa: mono || FR_ER_OPEN.has(core) ? "ɛ" : "e" };
    if (/^(ez|ed|eds)$/.test(t)) return { ipa: "e" };
    if (/^ets?$/.test(t)) return { ipa: "ɛ" };
    const n1 = w[i + 1], n2 = w[i + 2];
    if (i + 1 < end && !frV(n1)) {
      if (n1 === "x" || n2 === n1) return { ipa: "ɛ" }; // belle, terre, messe
      if (same(i, i + 1)) return { ipa: "ɛ" }; // a consonant closes the sung syllable (ves-pre, ciel)
      if (i + 2 < end && !frV(n2) && !(/[bcdfgkptv]/.test(n1) && /[lr]/.test(n2)) && !["ch", "ph", "th", "gn"].includes(n1 + n2)) return { ipa: "ɛ" };
    }
    return { ipa: "ə" }; // open syllable: le, de-vant, re-gret
  };
  let i = start;
  while (i < end) {
    const c = w[i], r = w.slice(i, end);
    let m;
    if (c === "'") {
      i++;
      continue;
    }
    if (frV(c)) {
      // vowel + il / ill: travail, soleil, fauteuil, œil, accueil, merveille
      if ((m = r.match(/^(a|e|eu|œu|oeu|ou|ue|œ)(ill|il$)/))) {
        add({ a: "a", e: "ɛ", eu: "œ", œu: "œ", oeu: "œ", ou: "u", ue: "œ", œ: "œ" }[m[1]], true, i);
        add("j", false, i + m[1].length + 1);
        i += m[0].length;
        continue;
      }
      if (r.startsWith("eau")) {
        add("o", true, i);
        i += 3;
        continue;
      }
      if ((m = r.match(/^(œu|oeu)/))) {
        add(euQuality(i + m[0].length), true, i);
        i += m[0].length;
        continue;
      }
      if (c === "œ") {
        add("œ", true, i);
        i++;
        continue;
      }
      if ((m = r.match(/^(ai|aî|ei|eî)/))) {
        const k = i + 2;
        if (nasalNext(k)) {
          add("ɛ̃", true, i);
          i = k + 1;
          continue;
        }
        add(r === "ai" ? "e" : "ɛ", true, i); // j'ai, chanterai; but mais, fait, peine
        i = k;
        continue;
      }
      if (r.startsWith("ay") && isV(i + 2)) {
        add("ɛ", true, i);
        add("j", false, i + 1);
        i += 2;
        continue;
      }
      if (r.startsWith("au")) {
        add("o", true, i);
        i += 2;
        continue;
      }
      if ((m = r.match(/^(eu|eû)/))) {
        add(euQuality(i + 2), true, i);
        i += 2;
        continue;
      }
      if ((m = r.match(/^(oi|oî)/))) {
        add("w", false, i);
        if (nasalNext(i + 2)) {
          add("ɛ̃", true, i + 1);
          i += 3;
        } else {
          add("a", true, i + 1);
          i += 2;
        }
        continue;
      }
      if (r.startsWith("oy") && isV(i + 2)) {
        add("w", false, i);
        add("a", true, i);
        add("j", false, i + 1);
        i += 2;
        continue;
      }
      if ((m = r.match(/^(ou|où|oû)/))) {
        if (isV(i + 2) && same(i, i + 2) && !muteTail(i + 2)) add("w", false, i); // oui, jouer (on one note)
        else add("u", true, i);
        i += 2;
        continue;
      }
      if (c === "e") {
        if (i === start && /^e(nn|mm)/.test(r) && !core.startsWith("ennemi")) {
          add("ɑ̃", true, i); // ennui, emmener
          i++;
          continue;
        }
        if (/^ents?$/.test(r) && !frEntNasal(core)) {
          add("ə", true, i, { mute: true }); // chantent: the ending is a mute e
          i = end;
          continue;
        }
        if (nasalNext(i + 1)) {
          add(i > start && "iyé".includes(w[i - 1]) ? "ɛ̃" : "ɑ̃", true, i); // bien, européen; enfant, temps
          i += 2;
          continue;
        }
        const q = eQuality(i);
        add(q.ipa, true, i, q.mute ? { mute: true } : {});
        i++;
        continue;
      }
      if ("aàâä".includes(c)) {
        if (c !== "à" && nasalNext(i + 1)) {
          add("ɑ̃", true, i);
          i += 2;
          continue;
        }
        add("a", true, i);
        i++;
        continue;
      }
      if ("iîïyÿ".includes(c)) {
        if (c !== "ï" && nasalNext(i + 1)) {
          add("ɛ̃", true, i); // vin, simple, symbole? (only before a consonant)
          i += 2;
          continue;
        }
        if (c !== "ï" && isV(i + 1) && same(i, i + 1) && !muteTail(i + 1)) add("j", false, i); // ciel, Dieu, yeux
        else add("i", true, i, c === "ï" ? { acc: true } : {});
        i++;
        continue;
      }
      if ("oôö".includes(c)) {
        if (nasalNext(i + 1)) {
          add("ɔ̃", true, i);
          i += 2;
          continue;
        }
        const after = w.slice(i + 1, end);
        add(c === "ô" || /^(s|t|ts|x|d|ds|p|ps|z)?$/.test(after) || /^(se|ses|sent)$/.test(after) ? "o" : "ɔ", true, i);
        i++;
        continue;
      }
      if ("uùûü".includes(c)) {
        if (c === "u" && nasalNext(i + 1)) {
          add("œ̃", true, i); // un, parfum, humble
          i += 2;
          continue;
        }
        if (isV(i + 1) && same(i, i + 1) && !muteTail(i + 1)) add("ɥ", false, i); // nuit, lui
        else add("y", true, i);
        i++;
        continue;
      }
      add({ é: "e", è: "ɛ", ê: "ɛ", ë: "ɛ" }[c] ?? "ə", true, i);
      i++;
      continue;
    }
    // consonants
    if (r.startsWith("sch")) {
      add("ʃ", false, i);
      i += 3;
    } else if (r.startsWith("ch")) {
      const hard = /^ch[rl]/.test(r) || /^ch(œ|oe)/.test(r) || /^(é|e)cho|^orchestr/.test(core);
      add(hard ? "k" : "ʃ", false, i);
      i += 2;
    } else if (r.startsWith("ph")) {
      add("f", false, i);
      i += 2;
    } else if (r.startsWith("th")) {
      add("t", false, i);
      i += 2;
    } else if (r.startsWith("rh")) {
      add(FR_R, false, i);
      i += 2;
    } else if (r.startsWith("gn")) {
      add("ɲ", false, i + 1); // the ɲ starts the next syllable (si-gne)
      i += 2;
    } else if (r.startsWith("qu")) {
      add("k", false, i);
      i += 2;
    } else if (r.startsWith("gu") && front(i + 2)) {
      add("g", false, i);
      i += 2;
    } else if (r.startsWith("ge") && "aâoôu".includes(w[i + 2] ?? "")) {
      add("ʒ", false, i); // mangeons, Georges
      i += 2;
    } else if (r.startsWith("cc")) {
      if (front(i + 2)) add("k", false, i), add("s", false, i + 1); // accent
      else add("k", false, i + 1);
      i += 2;
    } else if (c === "ç") {
      add("s", false, i);
      i++;
    } else if (c === "c") {
      if (elided) add("s", false, i); // c'est
      else if (i + 1 >= end && w[i - 1] === "n") {
        // blanc, banc: silent
      } else if (/^cts?$/.test(r) && w.slice(i - 3, i) === "spe") {
        i = end; // respect, aspect
        continue;
      } else add(front(i + 1) ? "s" : "k", false, i);
      i++;
    } else if (c === "g") {
      if (silentTail(i)) i = end; // sang, long, doigt
      else {
        add(w[i + 1] === "g" ? "g" : front(i + 1) ? "ʒ" : "g", false, w[i + 1] === "g" ? i + 1 : i);
        i += w[i + 1] === "g" ? 2 : 1;
      }
    } else if (c === "s") {
      if (w[i + 1] === "s") {
        add("s", false, i + 1);
        i += 2;
      } else if (r.startsWith("sc") && front(i + 2)) {
        add("s", false, i + 1); // descendre, scène
        i += 2;
      } else if (silentTail(i)) i = end;
      else {
        add(i > start && frV(w[i - 1]) && isV(i + 1) ? "z" : "s", false, i); // rose; penser, esprit
        i++;
      }
    } else if (c === "t") {
      if (w[i + 1] === "t") {
        add("t", false, i + 1);
        i += 2;
      } else if (/^ti(on|el|al|ence|eux|euse)/.test(r) && i > start && !"sx".includes(w[i - 1])) {
        add("s", false, i); // nation, essentiel, patience; but question
        i++;
      } else if (silentTail(i)) i = end;
      else {
        add("t", false, i);
        i++;
      }
    } else if (c === "x") {
      if (i + 1 >= end && !elided) i = end; // deux, voix, aux
      else {
        if (i === start + 1 && w[start] === "e" && isV(i + 1)) add("g", false, i), add("z", false, i); // exemple, exil
        else add("k", false, i), add("s", false, i);
        i++;
      }
    } else if (c === "z") {
      if (i + 1 >= end && !elided) i = end; // nez, chez
      else {
        add("z", false, i);
        i++;
      }
    } else if (c === "h") i++;
    else if (c === "l") {
      if (w[i + 1] === "l") {
        add(w[i - 1] === "i" && !FR_ILL_L.has(core) ? "j" : "l", false, i + 1); // fille, famille; but ville, belle
        i += 2;
      } else if (i + 1 >= end && !elided && FR_L_SILENT.has(core)) i++;
      else {
        add("l", false, i);
        i++;
      }
    } else if (c === "r") {
      if (w[i + 1] === "r") {
        add(FR_R, false, i + 1);
        i += 2;
      } else if (w[i - 1] === "e" && /^rs?$/.test(r) && !elided && !(mono || FR_ER_OPEN.has(core))) i = end; // chanter, premiers
      else {
        add(FR_R, false, i);
        i++;
      }
    } else if ("bdp".includes(c)) {
      if (w[i + 1] === c) {
        add(c, false, i + 1);
        i += 2;
      } else if (silentTail(i)) i = end; // trop, pied, plomb
      else {
        add(c, false, i);
        i++;
      }
    } else if ("fmn".includes(c)) {
      if (w[i + 1] === c) {
        add(c, false, i + 1); // homme, bonne, année (one consonant, starting the next syllable)
        i += 2;
      } else {
        add(c, false, i);
        i++;
      }
    } else if (c === "j") {
      add("ʒ", false, i);
      i++;
    } else if ("kvw".includes(c)) {
      add(c, false, i);
      i++;
    } else if (c === "q") {
      add("k", false, i); // cinq, coq
      i++;
    } else i++;
  }
}

// ------------------------------------------------------------------ Italian
// Standard Italian. Unaccented e and o are sung closed (è ò open); s between vowels is [z], as most
// singers do; a double consonant closes one syllable and opens the next (bel-lo).
const IT_V = "aàáeèéiìíoòóuùú";
const itV = (c) => !!c && IT_V.includes(c);
const IT_FRONT = "eèéiìí";
const IT_VOWEL = { a: "a", à: "a", á: "a", e: "e", é: "e", è: "ɛ", i: "i", ì: "i", í: "i", o: "o", ó: "o", ò: "ɔ", u: "u", ù: "u", ú: "u" };
function g2pItalian(w, pieceStarts = [0]) {
  const out = [];
  const add = (ipa, v, at, extra) => out.push({ ipa, v, at, ...extra });
  const front = (k) => IT_FRONT.includes(w[k] ?? "");
  const pieceOf = (at) => pieceStarts.filter((s) => at >= s).length;
  // after c, g, sc, gl an unaccented i before another vowel in the same sung syllable only softens
  // the consonant (ciao, giorno, lascia, figlio); when the score gives the i its own note it is
  // sung (Lu-ci-a, ma-gi-a)
  const softI = (k) => w[k] === "i" && itV(w[k + 1]) && pieceOf(k) === pieceOf(k + 1);
  let i = 0;
  while (i < w.length) {
    const c = w[i], r = w.slice(i);
    if (itV(c)) {
      add(IT_VOWEL[c], true, i, "àáèéìíòóùú".includes(c) ? { acc: true } : {});
      i++;
    } else if (r.startsWith("gli")) {
      add("ʎ", false, i);
      i += softI(i + 2) ? 3 : 2; // figlio; gli, figli keep the i
    } else if (r.startsWith("gn")) {
      add("ɲ", false, i);
      i += 2;
    } else if (r.startsWith("sch")) {
      add("s", false, i), add("k", false, i + 1);
      i += 3;
    } else if (r.startsWith("sc") && front(i + 2)) {
      add("ʃ", false, i);
      i += softI(i + 2) ? 3 : 2;
    } else if (r.startsWith("ch") || r.startsWith("gh")) {
      add(c === "c" ? "k" : "g", false, i);
      i += 2;
    } else if ((r.startsWith("cc") || r.startsWith("gg")) && front(i + 2)) {
      add(c === "c" ? "t" : "d", false, i), add(c === "c" ? "tʃ" : "dʒ", false, i + 1); // accento, oggi
      i += softI(i + 2) ? 3 : 2;
    } else if ((c === "c" || c === "g") && front(i + 1)) {
      add(c === "c" ? "tʃ" : "dʒ", false, i);
      i += softI(i + 1) ? 2 : 1;
    } else if (r.startsWith("qu")) {
      add("k", false, i), add("w", false, i + 1);
      i += 2;
    } else if (r.startsWith("gu") && itV(w[i + 2])) {
      add("g", false, i), add("w", false, i + 1);
      i += 2;
    } else if (c === "z") {
      if (w[i + 1] === "z") add("t", false, i), add("ts", false, i + 1);
      else add(i === 0 ? "dz" : "ts", false, i);
      i += w[i + 1] === "z" ? 2 : 1;
    } else if (c === "s") {
      if (w[i + 1] === "s") add("s", false, i), add("s", false, i + 1);
      else add((i > 0 && itV(w[i - 1]) && itV(w[i + 1])) || /[bdglmnrv]/.test(w[i + 1] ?? "") ? "z" : "s", false, i);
      i += w[i + 1] === "s" ? 2 : 1;
    } else if (c === "h") i++;
    else if (c === "j") {
      add("j", false, i);
      i++;
    } else if (c === "x") {
      add("k", false, i), add("s", false, i);
      i++;
    } else if (c === "y") {
      add("i", true, i);
      i++;
    } else if (c === "w") {
      add("v", false, i);
      i++;
    } else if ("bcdfgklmnpqrtv".includes(c)) {
      add(c === "c" || c === "q" ? "k" : c, false, i); // each letter of a double consonant sounds: it is long
      i++;
    } else i++;
  }
  return out;
}

// ------------------------------------------------------------------ Portuguese (Brazilian)
// Brazilian Portuguese as sung: unstressed final -a -e -o are ɐ i u, t and d before i are tʃ dʒ, the
// strong r (initial, rr, after n l s) is [x], other r a tap, l at the end of a syllable is [w].
// Unaccented stressed e and o are sung closed (é ó open). Nasalised glides (mãe, pão) sound as plain
// j w after the nasal vowel: the engine has no nasal glides.
const PT_V = "aáàâãeéêiíoóôõuúü";
const ptV = (c) => !!c && PT_V.includes(c);
const PT_FRONT = "eéêií";
const PT_ORAL = { a: "a", á: "a", à: "a", â: "ɐ", e: "e", é: "ɛ", ê: "e", i: "i", í: "i", o: "o", ó: "ɔ", ô: "o", u: "u", ú: "u", ü: "u" };
const PT_NASAL = { a: "ɐ̃", á: "ɐ̃", à: "ɐ̃", â: "ɐ̃", ã: "ɐ̃", e: "ẽ", é: "ẽ", ê: "ẽ", i: "ĩ", í: "ĩ", o: "õ", ó: "õ", ô: "õ", õ: "õ", u: "ũ", ú: "ũ", ü: "ũ" };
const PT_CLITIC = new Set(["o", "os", "a", "as", "e", "de", "do", "dos", "da", "das", "no", "nos", "na", "nas", "em", "um", "uns", "me", "te", "se", "lhe", "lhes", "que", "por", "com", "sem", "mas", "nem", "ao", "aos", "pelo", "pela", "pelos", "pelas", "num", "numa"]);

/** Is the last syllable unstressed (casa, noite, glória) rather than stressed (Jesus, amor, irmão)? */
function ptFinalUnstressed(w) {
  if (PT_CLITIC.has(w)) return true;
  const groups = [...w.matchAll(/[aáàâãeéêiíoóôõuúü]+/g)];
  if (groups.length <= 1) return false;
  const last = groups[groups.length - 1];
  const marked = w.search(/[áéíóúâêô]/);
  if (marked >= 0) return marked < last.index;
  if (/[ãõ]/.test(last[0])) return false;
  return /([aeo]s?|am|em|ens)$/.test(w);
}

function g2pPortuguese(w) {
  const out = [];
  const add = (ipa, v, at, extra) => out.push({ ipa, v, at, ...extra });
  const front = (k) => PT_FRONT.includes(w[k] ?? "");
  const nasalNext = (k) => "mn".includes(w[k] ?? "-") && (k + 1 >= w.length || (!ptV(w[k + 1]) && w[k + 1] !== "h"));
  const reduce = ptFinalUnstressed(w);
  const lastV = /[aeo]s?$/.test(w) ? w.length - (w.endsWith("s") ? 2 : 1) : -1;
  let i = 0;
  while (i < w.length) {
    const c = w[i], r = w.slice(i);
    if (ptV(c)) {
      if (r.startsWith("ão")) add("ɐ̃", true, i), add("w", false, i + 1), (i += 2);
      else if (r.startsWith("ãe")) add("ɐ̃", true, i), add("j", false, i + 1), (i += 2);
      else if (r.startsWith("õe")) add("õ", true, i), add("j", false, i + 1), (i += 2);
      else if (r.startsWith("ou")) add("o", true, i), (i += 2);
      else if (/^[eéê](m|ns)$/.test(r)) {
        add("ẽ", true, i), add("j", false, i + 1); // também, homem, parabéns
        i = r.endsWith("s") ? w.length - 1 : w.length;
      } else if (r === "am") add("ɐ̃", true, i), add("w", false, i + 1), (i += 2); // cantam
      else if (c === "ã" || c === "õ") add(PT_NASAL[c], true, i), i++;
      else if (nasalNext(i + 1)) add(PT_NASAL[c], true, i), (i += 2); // santo, tempo, fim, onde, um
      else {
        let ipa = PT_ORAL[c];
        if (reduce && i === lastV) ipa = (PT_CLITIC.has(w) ? { e: "i", o: "u" } : { a: "ɐ", e: "i", o: "u" })[c] ?? ipa; // a, nas stay [a]
        add(ipa, true, i, "áéíóúâêô".includes(c) ? { acc: true } : {});
        i++;
      }
      continue;
    }
    if (r.startsWith("lh")) add("ʎ", false, i), (i += 2);
    else if (r.startsWith("nh")) add("ɲ", false, i), (i += 2);
    else if (r.startsWith("ch")) add("ʃ", false, i), (i += 2);
    else if (r.startsWith("rr")) add("x", false, i + 1), (i += 2);
    else if (r.startsWith("ss")) add("s", false, i + 1), (i += 2);
    else if (r.startsWith("sç") || (r.startsWith("sc") && front(i + 2))) add("s", false, i + 1), (i += 2); // nascer, desça
    else if (r.startsWith("qu") || (r.startsWith("gu") && ptV(w[i + 2]))) {
      add(c === "q" ? "k" : "g", false, i);
      if (!front(i + 2)) add("w", false, i + 1); // quando, água; but que, guerra
      i += 2;
    } else if (c === "ç") add("s", false, i), i++;
    else if (c === "c") add(front(i + 1) ? "s" : "k", false, i), i++;
    else if (c === "g") add(front(i + 1) ? "ʒ" : "g", false, i), i++;
    else if (c === "j") add("ʒ", false, i), i++;
    else if (c === "h") i++;
    else if (c === "x") add(i === 1 && w[0] === "e" && ptV(w[2]) ? "z" : "ʃ", false, i), i++; // exemplo; xícara, caixa
    else if (c === "s") {
      const fin = i + 1 >= w.length;
      add(!fin && ((i > 0 && ptV(w[i - 1]) && ptV(w[i + 1])) || /[bdglmnrvz]/.test(w[i + 1])) ? "z" : "s", false, i);
      i++;
    } else if (c === "z") add(i + 1 >= w.length ? "s" : "z", false, i), i++;
    else if (c === "r") add(i === 0 || "nls".includes(w[i - 1]) ? "x" : "ɾ", false, i), i++;
    else if (c === "l") add(i + 1 >= w.length || !ptV(w[i + 1]) ? "w" : "l", false, i), i++; // Brasil, alma
    else if (c === "y") add("i", true, i), i++;
    else if ("bdfkmnptvw".includes(c)) add(c, false, i), i++;
    else i++;
  }
  // t and d before i are tʃ dʒ (tia, dia, noite, cidade)
  for (let k = 0; k + 1 < out.length; k++) {
    if ((out[k].ipa === "t" || out[k].ipa === "d") && /^[iĩ]/.test(out[k + 1].ipa)) out[k] = { ...out[k], ipa: out[k].ipa === "t" ? "tʃ" : "dʒ" };
  }
  return out;
}

/**
 * Two vowels in one sung syllable: an unaccented i u y beside another vowel becomes its glide (j w
 * ɥ): rising before it (pia-no, cuo-re), falling after it (mai, noi-te, Deus). Of two high vowels
 * the second glides (lui, muito) unless it is accented (più).
 */
function glideVowels(ph) {
  const GLIDE = { i: "j", u: "w", y: "ɥ" };
  ph = ph.slice();
  for (;;) {
    const vs = ph.map((p, k) => (p.v && !p.mute ? k : -1)).filter((k) => k >= 0);
    let changed = false;
    for (let a = 0; a + 1 < vs.length && !changed; a++) {
      if (vs[a + 1] !== vs[a] + 1) continue;
      const x = ph[vs[a]], y = ph[vs[a + 1]];
      const hx = GLIDE[x.ipa] && !x.acc, hy = GLIDE[y.ipa] && !y.acc;
      const k = hx && hy ? vs[a + 1] : hx ? vs[a] : hy ? vs[a + 1] : -1;
      if (k >= 0) {
        ph[k] = { ...ph[k], ipa: GLIDE[ph[k].ipa], v: false };
        changed = true;
      }
    }
    if (!changed) return ph;
  }
}

// ------------------------------------------------------------------ Mandarin
const HAN = /\p{Script=Han}/u;
/**
 * Han-character lyrics read a phrase at a time, so the engine's lexicon can choose each polyphone's
 * reading from its neighbours (银行 yín háng, 行走 xíng zǒu). Consecutive all-Han words up to a
 * punctuation mark are read together; each returned syllable carries its character, which hands the
 * syllables back to the notes. A run that does not split cleanly (erhua 花儿) falls back to word by word.
 */
function mandarinRuns(words, api) {
  const out = new Map();
  let run = [];
  const flush = () => {
    if (!run.length) return;
    const pieces = run.flatMap((wi) => words[wi].pieces.map((p, j) => ({ wi, j, han: [...p].filter((ch) => HAN.test(ch)).join("") })));
    const syls = api.call("lyrics", { text: pieces.map((p) => p.han).join(""), lang: "en" });
    const per = new Map(run.map((wi) => [wi, []]));
    let k = 0, ok = Array.isArray(syls);
    for (const p of pieces) {
      if (!ok) break;
      const got = [];
      let txt = "";
      while (k < syls.length && txt.length < p.han.length) txt += syls[k].text, got.push(syls[k++]);
      if (txt !== p.han || !got.length) ok = false;
      else per.get(p.wi)[p.j] = fold(got, 1)[0];
    }
    if (ok && k === syls.length) for (const [wi, ws] of per) out.set(wi, ws);
    run = [];
  };
  words.forEach((w, wi) => {
    const han = w.pieces.every((p) => HAN.test(p) && !/[A-Za-z0-9]/.test(p));
    if (!han) return flush();
    run.push(wi);
    if (BREATH_MARK.test(w.pieces[w.pieces.length - 1])) flush();
  });
  flush();
  return out;
}

// ------------------------------------------------------------------ Cantonese
// Han characters → Jyutping through ToJyutping's dictionary (BSD-2-Clause; build_cantonese_dict.py
// exports it), read as ToJyutping reads: at each character the longest entry that starts there wins,
// so a phrase chooses its characters' readings (銀行 ngan4 hong4, 行走 hang4 zau2). Jyutping → IPA
// by rule. The tone number is not sung: the written melody is the pitch.
let YUE = null, YUE_MAX = 1;
export function loadCantonese(text) {
  YUE = new Map();
  for (const line of text.split("\n")) {
    const t = line.indexOf("\t");
    if (t <= 0) continue;
    const k = line.slice(0, t);
    YUE.set(k, line.slice(t + 1).split(" "));
    YUE_MAX = Math.max(YUE_MAX, [...k].length);
  }
}

function yueRead(chars) {
  const out = new Array(chars.length).fill(null);
  for (let i = 0; i < chars.length; ) {
    let n = Math.min(YUE_MAX, chars.length - i);
    for (; n >= 1; n--) {
      const r = YUE?.get(chars.slice(i, i + n).join(""));
      if (r && r.length === n) {
        r.forEach((jp, q) => (out[i + q] = jp));
        break;
      }
    }
    i += Math.max(n, 1);
  }
  return out;
}

const YUE_ONSET = { b: "p", p: "pʰ", m: "m", f: "f", d: "t", t: "tʰ", n: "n", l: "l", g: "k", k: "kʰ", ng: "ŋ", h: "h",
  gw: "kw", kw: "kʰw", w: "w", z: "ts", c: "tsʰ", s: "s", j: "j" }; // kʷ as k + w: the engine has no ʷ
const YUE_NUCLEUS = { aa: "a", a: "ɐ", e: "ɛ", i: "i", o: "ɔ", u: "u", oe: "œ", eo: "ø", yu: "y" }; // ɵ (eo) has no sound yet: ø
const YUE_SYL = /^(ng|gw|kw|[bpmfdtnlgkhwzcsj])?(aa|oe|eo|yu|a|e|i|o|u)(ng|[iumnptk])?([1-6])?$/;

// LSHK finals. Syllabic m/ng are parsed separately.
const YUE_FINALS = new Set((
  "i ip it ik im in ing iu yu yut yun u up ut uk um un ung ui e ep et ek em en eng ei eu " +
  "eot eon eoi oe oet oek oeng o ot ok on ong oi ou a ap at ak am an ang ai au " +
  "aa aap aat aak aam aan aang aai aau"
).split(" "));

function cantoneseTiming(syl, jp) {
  // Bare /p t k/ inherit English aspiration if this bit is omitted. Schedule the
  // release before the vowel beat and let plan_song fit adjacent consonants.
  // The planner accepts a voiced nasal as the pitch-bearing nucleus. Do not
  // turn 唔 /m̩/ or 五 /ŋ̍/ into a schwa followed by a nasal.
  if (/^h?(m|ng)[1-6]?$/.test(jp)) {
    syl.nucleus = { ipa: syl.coda[0].ipa, stress: 1 };
    syl.coda = [];
  }
  const final = jp.replace(/[1-6]$/, "").replace(/^(ng|gw|kw|[bpmfdtnlgkhwzcsj])/, "");
  if (final === "eoi") {
    syl.nucleus.ipa = "œy";
    syl.offglideShare = 0.30;
    syl.coda = [];
  }
  const coda = syl.coda[0];
  if (coda && ["p","t","k"].includes(coda.ipa)) {
    coda.aspirated = false;
    coda.shortRamp = true;
    coda.dur = final.startsWith("aa") ? 0.065 : 0.097;
  }
  if (coda && ["m", "n", "ŋ"].includes(coda.ipa)) {
    syl.closing = 0.20;
    syl.nasalLead = 0.32;
    coda.dur = coda.ipa === "ŋ" ? 0.105 : 0.095;
  }
  const first = syl.onset[0];
  if (first?.ipa === "f") {
    first.dur = 0.145;
    syl.voiceLag = 0.025;
  }
  if (first?.ipa === "h") {
    first.dur = 0.125;
  }
  syl.onsetShare = 0.55;
  if (first && ["p", "t", "k", "ts"].includes(first.ipa)) {
    first.aspirated = /^[ptkc]/.test(jp);
    if (first.aspirated) first.vot = first.ipa === "p" ? 0.107 : first.ipa === "k" ? 0.061 : 0.082;
    if (first.ipa === "k" && first.aspirated) first.dur = 0.105;
    if (!first.aspirated) first.shortRamp = true;
    if (first.ipa === "ts") first.dur = first.aspirated ? 0.105 : 0.076;
    // A rounded release masks some of the air cue in kw. Let the planner
    // fit the longer aspiration and the medial together on short notes.
    if (first.ipa === "k" && jp.startsWith("kw")) first.vot = 0.098;
    syl.voiceLag = first.vot ?? 0.015;
  }
  // Cantonese gw/kw share the velar closure and lip rounding. An independent
  // consonant /w/ can sound lateral here. Use the planner's back-u medial
  // so the main vowel carries the beat. Preserve the stop's aspiration.
  if (/^[gk]w/.test(jp) && first?.ipa === "k" && syl.onset[1]?.ipa === "w") {
    if (["ɔ", "a"].includes(syl.nucleus.ipa)) {
      syl.onset.pop();
      syl.nucleus.ipa = "u̠" + syl.nucleus.ipa;
    } else {
      // Other nuclei lack a native rising compound. Mirror the pinned
      // sing.rs medial_glide timing in the fitted onset, counting lag once.
      const medialSeconds = 0.050;
      syl.onset[1] = { ipa: "u̠", dur: medialSeconds + syl.voiceLag };
      syl.voiceLag = 0;
    }
  }
  // The calibrated /o/ target brings the checked Cantonese vowel closer
  // to spoken uk than the English "hood" target. Keep ung, u and ok distinct.
  if (final === "uk") syl.nucleus.ipa = "o";
  return syl;
}

/** One Jyutping syllable ("ngan4") → IPA ("ŋɐn"), or null when it isn't Jyutping. */
function jyutpingToIpa(jp) {
  jp = jp.toLowerCase();
  // the syllabic nasals (唔 m4, 五 ng5, 噷 hm6) need a vowel to carry the note: ə + nasal, as the
  // engine sings Mandarin 嗯
  const nasal = jp.match(/^(h?)(m|ng)([1-6])?$/);
  if (nasal) return nasal[1] + "ə" + (nasal[2] === "m" ? "m" : "ŋ");
  const m = jp.match(YUE_SYL);
  if (!m) return null;
  const [, on = "", nu, co = ""] = m;
  if (!YUE_FINALS.has(nu + co)) return null;
  let v = YUE_NUCLEUS[nu];
  if (nu === "i" && (co === "ng" || co === "k")) v = "ɪ"; // sing, sik
  if (nu === "u" && (co === "ng" || co === "k")) v = "ʊ"; // sung, suk
  if (nu === "e" && co === "i") v = "e"; // sei
  if (nu === "o" && co === "u") v = "o"; // sou
  // the i offglide is rounded after a rounded vowel (oi [ɔy], ui [uy], eoi [ɵy])
  const coda = co === "i" ? (["o", "u", "eo"].includes(nu) ? "ɥ" : "j") : co === "u" ? "w" : co === "ng" ? "ŋ" : co;
  return (YUE_ONSET[on] ?? "") + v + coda;
}

/**
 * Each word's pieces → [{ text, jp }] per sung syllable. Runs of all-Han words up to a punctuation
 * mark are read together (phrase context); a piece written in Latin letters is read as Jyutping.
 */
function cantoneseReadings(words) {
  const out = new Map();
  const hanOf = (p) => [...p].filter((ch) => HAN.test(ch));
  let run = [];
  const flush = () => {
    const read = yueRead(run.flatMap((wi) => words[wi].pieces.flatMap(hanOf)));
    let i = 0;
    for (const wi of run) out.set(wi, words[wi].pieces.map((p) => hanOf(p).map((ch) => ({ text: ch, jp: read[i++] }))));
    run = [];
  };
  words.forEach((w, wi) => {
    if (w.pieces.every((p) => HAN.test(p))) {
      run.push(wi);
      if (BREATH_MARK.test(w.pieces[w.pieces.length - 1])) flush();
      return;
    }
    flush();
    out.set(wi, w.pieces.map((p) => (p.toLowerCase().match(/[a-z]+[1-6]?/g) ?? []).map((jp) => ({ text: jp, jp }))));
  });
  flush();
  return out;
}

// ------------------------------------------------------------------ assembling syllables
const BREATH_MARK = /[,;.:!?，。；：！？、]["'”’)）」』]*$/;
// a vowel written with a combining tilde is the engine's nasalised vowel (ɑ̃ → ɑ, nasalized)
const vseg = (ipa, extra = {}) => (ipa.includes("̃") ? seg(ipa.replace("̃", ""), { nasalized: true, ...extra }) : seg(ipa, extra));

// Two full vowels on one note (ciao, Latin and German pairs the glide pass does not see): when the
// second is a mid or high vowel on the same side of the mouth as one of the engine's diphthongs that
// starts on the first, the note sings that diphthong (a+o → aʊ, a+e → aɪ, o+e → oi); other pairs
// keep the first vowel and drop the second, with a warning.
const ONE_NOTE_DIPHTHONG = {
  a: { o: "aʊ", ɔ: "aʊ", u: "aʊ", e: "aɪ", ɛ: "aɪ", i: "aɪ" },
  ɔ: { e: "ɔɪ", ɛ: "ɔɪ", i: "ɔɪ" },
  o: { e: "oi", ɛ: "oi", i: "oi", u: "oʊ" },
};

function phonesToSyllable(phones, text, warnings, measure) {
  // a mute e (French) is sung only when it is the syllable's one vowel
  if (phones.some((p) => p.v && !p.mute)) phones = phones.filter((p) => !p.mute);
  const onset = [], coda = [];
  let nucleus = null, merged = false;
  for (const p of phones) {
    if (!p.v) (nucleus ? coda : onset).push(seg(p.ipa));
    else if (!nucleus) nucleus = vseg(p.ipa, { stress: 1 });
    else {
      const diph = !merged && !coda.length && !nucleus.nasalized && ONE_NOTE_DIPHTHONG[nucleus.ipa]?.[p.ipa];
      if (diph) {
        nucleus = { ...nucleus, ipa: diph };
        merged = true;
      } else warnings.push(`m${measure} "${text}": a second vowel ${p.ipa} in one note is dropped`);
    }
  }
  return nucleus ? { text, onset, nucleus, coda, wordEnd: false, phraseEnd: false } : null;
}

/** Merge dictionary syllables so they fit `k` notes: extra syllables fold into the last one. */
function fold(syls, k) {
  const out = syls.slice(0, k);
  for (const s of syls.slice(k)) {
    const last = out[out.length - 1];
    last.coda = [...last.coda, ...s.onset, ...s.coda];
    last.text += s.text;
  }
  return out;
}

// the rule front ends: how a score syllable is spelt into letters, the rules, whether two vowels in
// one sung syllable make a diphthong (French, Italian, Portuguese) or the second is dropped
const RULES = {
  la: { letters, g2p: g2pLatin },
  de: { letters, g2p: g2pGerman },
  fr: { letters: lettersAcc(true), g2p: g2pFrench, glide: true },
  it: { letters: lettersAcc(false), g2p: g2pItalian, glide: true },
  pt: { letters: lettersAcc(false), g2p: g2pPortuguese, glide: true },
};

// the page's Spanish entries → the engine's Spanish dialect presets
const SPANISH_DIALECT = { es: "neutro", "es-rioplatense": "rioplatense", "es-castellano": "castellano" };

const melismaOf = (s) => ({ text: "~", onset: [], nucleus: { ...s.nucleus }, coda: [], melisma: true, wordEnd: s.wordEnd, phraseEnd: false });
const ah = () => ({ text: "ah", onset: [], nucleus: { ipa: "a", stress: 1 }, coda: [], wordEnd: true, phraseEnd: false });

/**
 * @param notes melody notes from readMelody
 * @param lang  "en" | "tr" | "fi" | "es" | "es-rioplatense" | "es-castellano" | "zh" | "yue" | "la" | "de"
 *              | "fr" | "it" | "pt" | "ipa"
 * @param api   the wasm singer (createSinger)
 * @returns { syls: Syllable[] (one per note), words: {measure, text, ipa}[], warnings: string[] }
 */
export function lyricsToSyllables(notes, lang, api, body, combined = false) {
  const warnings = [];
  const syls = new Array(notes.length).fill(null);
  const report = [];
  const breathAfter = new Set(); // notes whose word ends in , ; . : ! ? (a breath may follow)
  const { words, leading } = scoreWords(notes);
  for (const i of leading) syls[i] = ah();
  if (leading.length) warnings.push(`${leading.length} note(s) before the first lyric sing "ah"`);
  if (!words.length) warnings.push("the part has no lyrics: every note sings \"ah\"");
  const zhRead = lang === "zh" ? mandarinRuns(words, api) : new Map();
  const yueReads = lang === "yue" ? cantoneseReadings(words) : new Map();
  if (lang === "yue" && !YUE && words.some(w => w.pieces.some(p => HAN.test(p)))) warnings.push("the Cantonese dictionary is not loaded: only Jyutping lyrics can be read");
  let liaison = null; // French: the consonant the previous word hands to this one (les‿anges)

  for (const [wi, w] of words.entries()) {
    const k = w.pieces.length;
    let ws; // k syllables, one per piece
    const label = w.pieces.join("-");
    let jyutping = null; // Cantonese: the readings, shown in the pronunciation table
    if (lang === "ipa") {
      ws = w.pieces.map((p) => {
        const r = api.call("ipaSyllable", { text: p.replace(/^\/|\/$/g, ""), body });
        if (r.error) {
          warnings.push(`m${w.measure} "${p}": ${r.error}`);
          return ah();
        }
        for (const n of r.notes) warnings.push(`m${w.measure} ${n}`);
        return r.syl;
      });
    } else if (zhRead.has(wi)) {
      ws = zhRead.get(wi);
    } else if (lang === "yue") {
      const read = yueReads.get(wi);
      jyutping = read.map((items) => items.map((x) => x.jp ?? "?").join(" ")).join(" ");
      ws = read.map((items, j) => {
        const sy = [];
        for (const { text, jp } of items) {
          const ipa = jp && jyutpingToIpa(jp);
          if (!ipa) {
            warnings.push(`m${w.measure} "${text}": ${jp ? `"${jp}" is not Jyutping` : "no Cantonese reading in the dictionary"}`);
            continue;
          }
          const r = api.call("ipaSyllable", { text: ipa, body });
          if (r.error) warnings.push(`m${w.measure} "${text}" /${ipa}/: ${r.error}`);
          else sy.push(cantoneseTiming({ ...r.syl, text, nucleus: { ...r.syl.nucleus, stress: 1 } }, jp));
        }
        if (!sy.length) return ah();
        if (sy.length > 1) warnings.push(`m${w.measure} "${w.pieces[j]}": ${sy.length} syllables on one note, folded`);
        return fold(sy, 1)[0];
      });
    } else if (RULES[lang]) {
      const rule = RULES[lang];
      const norm = w.pieces.map(rule.letters);
      const word = norm.join("");
      const starts = [];
      norm.reduce((a, p) => (starts.push(a), a + p.length), 0);
      const phones = rule.g2p(word, starts);
      let byPiece = norm.map(() => []);
      for (const p of phones) {
        let j = 0;
        for (let q = 0; q < starts.length; q++) if (p.at >= starts[q]) j = q;
        byPiece[j].push(p);
      }
      if (rule.glide) byPiece = byPiece.map(glideVowels);
      ws = byPiece.map((ph, j) => phonesToSyllable(ph, w.pieces[j], warnings, w.measure));
      // A piece with no vowel. Inside a word its consonants join the previous syllable's coda and its
      // note holds that vowel (the coda waits for the last note). At the start of a word (j-e, ch-œur)
      // they join the next syllable's onset, which is sung from this note and held over the next.
      for (let j = 0; j < k; j++) {
        if (ws[j]) continue;
        const prev = ws.slice(0, j).reverse().find(Boolean);
        const n = prev ? -1 : ws.findIndex((s, q) => q > j && s);
        if (prev) {
          warnings.push(`m${w.measure} "${w.pieces[j]}" has no vowel: its consonants join the previous syllable`);
          prev.coda.push(...byPiece[j].map((p) => seg(p.ipa)));
          ws[j] = melismaOf(prev);
        } else if (n > j) {
          warnings.push(`m${w.measure} "${w.pieces[j]}" has no vowel: it starts the next syllable, held over both notes`);
          const head = ws[n];
          head.onset = [...byPiece.slice(j, n).flat().map((p) => seg(p.ipa)), ...head.onset];
          head.text = w.pieces.slice(j, n + 1).join("");
          ws[j] = head;
          for (let q = j + 1; q <= n; q++) ws[q] = melismaOf(head);
          j = n;
        } else {
          warnings.push(`m${w.measure} "${label}" has no vowel: sung "ah"`);
          ws[j] = ah();
        }
      }
      if (lang === "fr") {
        // a vowel-initial word (anges, oiseaux, yeux, hommes; not a h aspiré) takes the previous word's
        // liaison consonant (les‿anges), or else its last sounding consonant (enchaînement: il‿est,
        // nouvel‿hymne), so the consonant is sung on this word's note
        const vowelStart = frV(word[0]) || (word[0] === "h" && !FR_H_ASPIRE.test(word));
        if (liaison && vowelStart && !ws[0].melisma && !FR_NO_LIAISON_BEFORE.has(word)) {
          if (liaison.syl) ws[0].onset.unshift(liaison.syl.coda.pop());
          else ws[0].onset.unshift(seg(liaison.c));
        }
        const last = ws[k - 1];
        const c = frLiaison(word);
        liaison = BREATH_MARK.test(w.pieces[k - 1]) ? null : c ? { c } : last.coda.length && !last.melisma ? { syl: last } : null;
      }
    } else {
      const joined = w.pieces.join("").replace(/’/g, "'");
      const dialect = SPANISH_DIALECT[lang]; // Spanish: the engine's front end, in one of its dialect presets
      let r = api.call("lyrics", { text: joined, lang: dialect ? "es" : lang === "zh" ? "en" : lang, dialect });
      if (r.error || !r.length) {
        warnings.push(`m${w.measure} "${label}": the ${lang} front end read no syllables`);
        r = [ah()];
      }
      if (r.length > k) {
        warnings.push(`m${w.measure} "${label}": ${r.length} syllables on ${k} note(s), folded`);
        ws = fold(r, k);
      } else if (r.length < k) {
        warnings.push(`m${w.measure} "${label}": ${r.length} syllable(s) on ${k} notes, the last vowel holds`);
        ws = [...r];
        while (ws.length < k) ws.push(melismaOf(ws[ws.length - 1]));
      } else ws = r;
    }
    if (BREATH_MARK.test(w.pieces[k - 1])) {
      const lastHolds = w.holds[k - 1];
      breathAfter.add(lastHolds.length ? lastHolds[lastHolds.length - 1] : w.noteIdx[k - 1]);
    }
    ws.forEach((s, j) => {
      s.wordEnd = j === k - 1;
      s.phraseEnd = false;
      syls[w.noteIdx[j]] = s;
      for (const h of w.holds[j]) syls[h] = melismaOf(s);
    });
    report.push({ measure: w.measure, text: jyutping ? `${label} (${jyutping})` : label, ws }); // IPA written at the end: French liaison moves consonants between words
  }
  // Resolve breaks before applying pronunciation rules that span two words.
  notes.forEach(({ t, dur }, i) => {
    syls[i] ??= ah();
    syls[i].phraseEnd = !notes[i + 1] || notes[i + 1].t > t + dur + 0.001 || breathAfter.has(i);
  });
  if (lang === "yue") {
    // Re-articulate a vowel-initial syllable following a checked final.
    // Let the song planner fit the oral stop and glottal onset together.
    let previous;
    for (let i = 0; i < syls.length; i++) {
      const s = syls[i];
      if (s.melisma) continue;
      if (previous && !syls[i - 1].phraseEnd && !s.onset.length && !["m", "ŋ"].includes(s.nucleus.ipa)
          && ["p", "t", "k"].includes(previous.coda[0]?.ipa)) {
        s.onset.push({ipa: "ʔ", dur: Math.min(0.076, 0.15 * notes[i-1].dur)});
      }
      previous = s;
    }
  }
  if (lang === "de") {
    vocalizeGermanFinalR(syls, api, body);
    if (combined) dentalTAfterGermanCh(syls);
  }
  const cons = (x) => x.ipa + (x.aspirated ? "ʰ" : "");
  const ipaOf = (s) => (s.melisma ? "~" : [...s.onset.map(cons), s.nucleus.ipa + (s.nucleus.nasalized ? "\u0303" : ""), ...s.coda.map(cons)].join(""));
  const wordIpa = report.map(({ measure, text, ws }) => ({ measure, text, ipa: ws.map(ipaOf).join(".") }));
  return { syls, words: wordIpa, warnings, breathAfter };
}
