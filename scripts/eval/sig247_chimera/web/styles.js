// Singing styles as rules: a style name and an intensity (0..1) → CHIMERA controls.
//
// CHIMERA has no "warm" or "cry" knob. It has physical ones: lung pressure, fold tension,
// breathiness (abduction), closure brightness, fry, roughness (jitter/shimmer/period doubling),
// vibrato and drift for the voice source; larynx height, epilarynx and ventricular narrowing, lips,
// jaw and tongue for the tract; per-note pitch bends; and timed gestures. This file is the
// interpretation layer SIG-247 asks about: each style is a hand-written rule from voice-science
// descriptions (Sundberg; Estill / Complete Vocal Technique vocabulary) to those knobs, in the same
// way Tune the Angels maps its vowel/breath/purity/grace knobs (tta_core/src/tuning.rs).
//
// A style returns:
//   source        voice-wide SourcePatch (camelCase engine names)
//   articOffsets  added to every planned target of an articulator (cm or 0..1)
//   articHold     held all song for articulators the planner leaves alone
//   vibrato       sung vibrato depth on held vowels (cents)
//   perNote(n, ctx) → { bends?: Bend[], events?: {t, source}[], gestures?: Gesture[] }

const lerp = (a, b, k) => a + (b - a) * k;

export const BASE_SOURCE = { pressure: 9.0, tension: 0.55, breathiness: 0.15, brightness: 0.25, roughness: 0.1, fry: 0, drift: 5, vibratoRate: 6.0 };

export const STYLES = {
  neutral: {
    label: "Neutral (engine defaults)",
    about: "What `chimera render notes` uses: 9 cmH₂O, tension 0.55, 35 cents of vibrato blooming on held vowels.",
    make: () => ({}),
  },
  straight: {
    label: "Straight tone (rehearsal / early music)",
    about: "No vibrato, minimal drift: a choral straight tone.",
    make: (k) => ({ vibrato: lerp(35, 0, k), source: { drift: lerp(5, 1, k), roughness: lerp(0.1, 0.04, k) } }),
  },
  warm: {
    label: "Warm / dark",
    about: "Lowered larynx and rounder lips lengthen the tract (all formants drop), softer fold closure (less high-frequency energy), slightly lax and breathier, a little more vibrato.",
    make: (k) => ({
      source: { brightness: lerp(0.25, 0.1, k), tension: lerp(0.55, 0.48, k), breathiness: lerp(0.15, 0.22, k) },
      articOffsets: { larynx: -0.7 * k, lipProt: 0.25 * k },
      vibrato: lerp(35, 45, k),
    }),
  },
  bright: {
    label: "Bright / ringing (twang)",
    about: "Narrowed epilarynx (aryepiglottic 'twang', the singer's-formant region), slightly raised larynx and spread lips, sharper closure.",
    make: (k) => ({
      source: { brightness: lerp(0.25, 0.6, k), tension: lerp(0.55, 0.6, k) },
      articOffsets: { larynx: 0.35 * k, lipWidth: 0.2 * k },
      articHold: { epilarynx: 0.55 * k },
    }),
  },
  breathy: {
    label: "Breathy / intimate",
    about: "Folds held apart (abduction), less lung pressure, lax folds, darker closure, light vibrato.",
    make: (k) => ({
      source: { breathiness: lerp(0.15, 0.65, k), pressure: lerp(9, 6.8, k), tension: lerp(0.55, 0.42, k), brightness: lerp(0.25, 0.15, k) },
      vibrato: lerp(35, 18, k),
    }),
  },
  belt: {
    label: "Pressed / belt-like",
    about: "High lung pressure and fold tension (short open phase), bright abrupt closure, raised larynx, more open jaw, some twang.",
    make: (k) => ({
      source: { pressure: lerp(9, 14, k), tension: lerp(0.55, 0.85, k), brightness: lerp(0.25, 0.65, k), breathiness: lerp(0.15, 0.05, k) },
      articOffsets: { larynx: 0.45 * k, jaw: 0.25 * k },
      articHold: { epilarynx: 0.3 * k },
      vibrato: lerp(35, 25, k),
    }),
  },
  fry: {
    label: "Vocal fry onsets",
    about: "Each phrase starts in fry (low double-pulsed folds) and releases into the sung pitch from a little below; phrase ends fall back into fry.",
    make: (k) => ({
      perNote: (n, ctx) => {
        const out = { events: [], bends: [] };
        if (ctx.phraseStart) {
          const onset = n.t - 0.08;
          out.events.push({ t: onset, source: { fry: 0.85 * k, tension: 0.4 } });
          out.events.push({ t: n.t + Math.min(0.28, n.dur * 0.6), source: { fry: 0, tension: ctx.base.tension } });
          out.bends.push({ at: "start", len: 0.35, max: 0.25, st: -2.5 * k });
        }
        if (ctx.phraseEnd && n.dur > 0.3) {
          out.events.push({ t: n.t + n.dur - Math.min(0.2, n.dur * 0.35), source: { fry: 0.7 * k } });
          out.events.push({ t: n.t + n.dur + 0.05, source: { fry: 0 } });
        }
        return out;
      },
    }),
  },
  cry: {
    label: "Cry / sob (emotional pop)",
    about: "Thin, lighter folds with a slightly raised larynx (CVT/Estill 'cry'), breathier and rougher; sob onsets (a scoop from below after a brief glottal catch) on phrase starts and long notes; falling 'breaks' at phrase ends; faster, wider, less regular vibrato.",
    make: (k) => ({
      source: { breathiness: lerp(0.15, 0.4, k), tension: lerp(0.55, 0.45, k), roughness: lerp(0.1, 0.3, k), brightness: lerp(0.25, 0.3, k), drift: lerp(5, 14, k), vibratoRate: lerp(6, 6.8, k) },
      articOffsets: { larynx: 0.3 * k },
      vibrato: lerp(35, 55, k),
      perNote: (n, ctx) => {
        const out = { bends: [], gestures: [] };
        const sob = ctx.phraseStart || (n.dur > 0.55 && ctx.index % 2 === 0);
        if (sob) {
          out.bends.push({ at: "start", len: 0.3, max: 0.16, st: -1.8 * k });
          // the catch: the folds pressed shut for ~35 ms just before the vowel
          out.gestures.push({ t0: n.t - 0.05, t1: n.t - 0.015, rampIn: 0.01, rampOut: 0.015, strength: 3 * k, targets: { closure: 1 } });
        }
        if (ctx.phraseEnd && n.dur > 0.3) out.bends.push({ at: "end", len: 0.3, max: 0.3, st: -3 * k });
        return out;
      },
    }),
  },
  whisper: {
    label: "Whisper",
    about: "No fold vibration: turbulence at the glottis only.",
    make: () => ({ source: { voiced: false, pressure: 8, breathiness: 0.7 } }),
  },
  growl: {
    label: "Growl / rasp",
    about: "Ventricular (false) folds narrowed, high roughness (jitter, shimmer, period doubling), more pressure.",
    make: (k) => ({
      source: { roughness: lerp(0.1, 0.75, k), pressure: lerp(9, 12, k), tension: lerp(0.55, 0.65, k) },
      articHold: { ventricular: 0.6 * k, epilarynx: 0.2 * k },
    }),
  },
  operatic: {
    label: "Operatic / classical",
    about: "Lowered larynx with a narrowed epilarynx (dark vowels plus the singer's formant), more pressure, wide slow vibrato.",
    make: (k) => ({
      source: { pressure: lerp(9, 11.5, k), tension: lerp(0.55, 0.6, k), brightness: lerp(0.25, 0.4, k), vibratoRate: lerp(6, 5.6, k) },
      articOffsets: { larynx: -0.5 * k, lipProt: 0.15 * k },
      articHold: { epilarynx: 0.45 * k },
      vibrato: lerp(35, 80, k),
    }),
  },
};

/** Merge a style (and manual overrides) into the song request fields. */
export function applyStyle(name, intensity, notes, phraseOf, overrides = {}) {
  const st = (STYLES[name] ?? STYLES.neutral).make(intensity);
  const source = { ...(st.source ?? {}), ...(overrides.source ?? {}) };
  const base = { ...BASE_SOURCE, ...source };
  const articOffsets = { ...(st.articOffsets ?? {}), ...(overrides.articOffsets ?? {}) };
  const articHold = { ...(st.articHold ?? {}), ...(overrides.articHold ?? {}) };
  const vibrato = overrides.vibrato ?? st.vibrato ?? 35;
  const events = [], gestures = [];
  const bends = notes.map(() => []);
  if (st.perNote) {
    notes.forEach((n, i) => {
      const r = st.perNote(n, { index: i, base, ...phraseOf(i) }) ?? {};
      if (r.bends) bends[i].push(...r.bends);
      if (r.events) events.push(...r.events);
      if (r.gestures) gestures.push(...r.gestures);
    });
  }
  return { source, articOffsets, articHold, vibrato, events, gestures, bends };
}
