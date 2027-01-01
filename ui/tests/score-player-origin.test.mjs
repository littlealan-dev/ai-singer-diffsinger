// The player's score origin: no browser, server or React DOM. A take with a lead
// (CHIMERA: score zero 0.4 s into the file) must keep its lead on every start from
// the beginning, and every other track must still meet it at score zero.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import ts from "typescript";

const load = (source) => {
  const js = ts.transpileModule(source, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 },
  }).outputText;
  return import(`data:text/javascript,${encodeURIComponent(js)}`);
};

const { scoreToTransportTime, scoreTimeControls } = await load(
  readFileSync(new URL("../src/player/scoreTime.ts", import.meta.url), "utf8")
);

// The layout step of the engine: each track is placed on the shared transport.
const engine = readFileSync(new URL("../src/player/ScorePlayerEngine.tsx", import.meta.url), "utf8");
const start = engine.indexOf("  const origins = playerVocalTracks.map(");
const end = engine.indexOf("  // The player is still catching up", start);
assert.ok(start >= 0 && end > start, "track layout block not found in ScorePlayerEngine.tsx");
const layout = new Function(
  "playerVocalTracks", "configuredMidiTracks", "stableAudioTracks", "useMemo",
  `${ts.transpileModule(engine.slice(start, end), {
    compilerOptions: { target: ts.ScriptTarget.ES2022 },
  }).outputText}\nreturn { origin, tracks };`,
);

const LEAD = 0.4;
const RATE = 48000;

// A transport that behaves like the playlist library's: play() without a time
// resumes from the current position, and stop() returns there.
function fakeTransport() {
  const state = { current: 0, started: [] };
  return {
    state,
    controls: {
      play: async (time) => {
        const at = time ?? state.current;
        state.current = at;
        state.started.push(at);
      },
      pause: () => {},
      stop: () => {},
      seekTo: (time) => { state.current = time; },
      setCurrentTime: (time) => { state.current = time; },
      setMasterVolume: () => {},
    },
  };
}

test("score time 0 is the true start; later times line up with the score", () => {
  const cases = [
    [0, LEAD, 0],
    [-1, LEAD, 0],
    [12, LEAD, 12 + LEAD],
    [0, 0, 0],
    [12, 0, 12],
  ];
  for (const [seconds, origin, expected] of cases) {
    assert.equal(scoreToTransportTime(seconds, origin), expected, `score ${seconds} s, origin ${origin} s`);
  }
});

test("Stop then Play starts at the lead, as a first Play does", async () => {
  const { state, controls: transport } = fakeTransport();
  const controls = scoreTimeControls(() => transport, () => LEAD);

  await controls.play(); // first Play after loading
  // The app's Stop: stop, then back to the beginning.
  controls.stop();
  controls.setCurrentTime(0);
  await controls.play();
  // The real-time mix starts with play(0).
  await controls.play(0);
  assert.deepEqual(state.started, [0, 0, 0]);
});

test("a seek inside the song and a resume keep score alignment", async () => {
  const { state, controls: transport } = fakeTransport();
  const controls = scoreTimeControls(() => transport, () => LEAD);

  controls.seekTo(12);
  await controls.play();
  controls.seekTo(0);
  await controls.play();
  assert.deepEqual(state.started, [12 + LEAD, 0]);
});

test("the MIDI and a zero-origin take start at the lead; the CHIMERA take at 0", () => {
  const clip = (name) => ({ name, clips: [{ startSample: 0, sampleRate: RATE, startTick: 7 }] });
  const result = layout(
    [{ scoreZeroSeconds: LEAD }, {}],
    [clip("midi")],
    [clip("chimera"), clip("diffsinger")],
    (compute) => compute(),
  );
  assert.equal(result.origin, LEAD);
  const starts = Object.fromEntries(result.tracks.map((track) => [track.name, track.clips[0].startSample]));
  assert.deepEqual(starts, { midi: LEAD * RATE, chimera: 0, diffsinger: LEAD * RATE });
  // At transport 0 the CHIMERA take plays its lead; score zero is at transport 0.4 s for all.
  const scoreZero = scoreToTransportTime(1e-9, LEAD) - 1e-9;
  assert.ok(Math.abs(scoreZero * RATE - starts.midi) < 1);
});
