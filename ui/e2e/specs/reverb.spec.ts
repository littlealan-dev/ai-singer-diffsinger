import { expect, test, type Page } from "@playwright/test";
import { readFile } from "node:fs/promises";
import path from "node:path";

import { signInAsE2EUser } from "../auth";

// Reverb: the room the whole mix is heard in. One setting for each Song, chosen in the
// Tracks & Stems header or in chat, saved with the mix, and used by the player, the recorded WAV and
// the zip. It must never start a singing job.
//
// The backend is mocked with two Songs that are already sung. The sound itself is compared
// with the room files, which are the ones the server mixes with.

type Setting = { space: string; amount_percent: number; preset_version: string };
const SAMPLE_RATE = 48_000;
const OFF: Setting = { space: "off", amount_percent: 30, preset_version: "v1" };

function wav(channels: Float32Array[], sampleRate = SAMPLE_RATE): Buffer {
  const frames = channels[0].length;
  const bytes = frames * channels.length * 2;
  const file = Buffer.alloc(44 + bytes);
  file.write("RIFF", 0);
  file.writeUInt32LE(36 + bytes, 4);
  file.write("WAVEfmt ", 8);
  file.writeUInt32LE(16, 16);
  file.writeUInt16LE(1, 20);
  file.writeUInt16LE(channels.length, 22);
  file.writeUInt32LE(sampleRate, 24);
  file.writeUInt32LE(sampleRate * channels.length * 2, 28);
  file.writeUInt16LE(channels.length * 2, 32);
  file.writeUInt16LE(16, 34);
  file.write("data", 36);
  file.writeUInt32LE(bytes, 40);
  for (let frame = 0; frame < frames; frame += 1) {
    channels.forEach((channel, index) => {
      file.writeInt16LE(Math.round(channel[frame] * 32_767), 44 + (frame * channels.length + index) * 2);
    });
  }
  return file;
}

/** Reads a PCM WAV of 16 or 24 bits. */
function readWav(file: Buffer): { rate: number; channels: Float32Array[] } {
  let at = 12;
  let rate = 0;
  let count = 0;
  let bits = 0;
  while (at + 8 <= file.length) {
    const name = file.toString("latin1", at, at + 4);
    const size = file.readUInt32LE(at + 4);
    if (name === "fmt ") {
      count = file.readUInt16LE(at + 10);
      rate = file.readUInt32LE(at + 12);
      bits = file.readUInt16LE(at + 22);
    }
    if (name === "data") {
      const width = bits / 8;
      const frames = Math.floor(Math.min(size, file.length - at - 8) / width / count);
      const channels = Array.from({ length: count }, () => new Float32Array(frames));
      for (let frame = 0; frame < frames; frame += 1) {
        for (let channel = 0; channel < count; channel += 1) {
          const value = file.readIntLE(at + 8 + (frame * count + channel) * width, width);
          channels[channel][frame] = value / 2 ** (bits - 1);
        }
      }
      return { rate, channels };
    }
    at += 8 + size + (size % 2);
  }
  throw new Error("No audio in the WAV.");
}

const room = async (space: string, rate: number) =>
  readWav(await readFile(path.resolve(`public/reverb/v1/${space}-${rate}.wav`)));

const energy = (samples: Float32Array | number[], from = 0, to = samples.length) => {
  let sum = 0;
  for (let index = from; index < to; index += 1) sum += samples[index] ** 2;
  return sum;
};
const decibels = (ratio: number) => 10 * Math.log10(ratio);

/** Short claps, so that where the sound starts and how it rings are both plain to measure. */
function claps(seconds: number, times: number[], level: number): Float32Array {
  const audio = new Float32Array(Math.round(seconds * SAMPLE_RATE));
  for (const time of times) {
    const start = Math.round(time * SAMPLE_RATE);
    for (let index = 0; index < 240; index += 1) {
      audio[start + index] = level * Math.exp(-index / 40) * Math.cos(index * 0.35);
    }
  }
  return audio;
}

const FINISHED_SING_ALL = {
  jobId: "job-1", songId: "one", title: "one", status: "succeeded", stage: "zipping", endReason: null,
  cancelRequested: false,
  choices: { language: "en", solfegeOnly: false, mode: "lyrics", verse: "1", repeats: false, mixes: "all" },
  counts: { splits: { done: 0, total: 0 }, takes: { done: 1, failed: 0, total: 1 } },
  rows: [{
    rowId: "voice", name: "voice", voice: "test", voiceName: "Test Voice", split: false,
    takes: [{ mode: "lyrics", status: "done", reason: null }],
  }],
  credits: { reserved: 0, charged: 1, refunded: 0 }, receipt: [], notes: [], elapsedS: 20, remainingS: null,
  render: { state: "ended", placeInLine: null }, package: { state: "done", mixes: { done: 0, total: 0 } },
  createdAt: "2026-01-01T00:00:00Z", endedAt: "2026-01-01T00:01:00Z",
};

type Backend = {
  settings: () => Record<string, Setting | null>;
  saves: () => Array<{ song: string; reverb?: Setting }>;
  zipStarts: () => Setting[];
  zipQuotes: () => number;
  chats: () => Setting[];
  jobRequests: () => string[];
  answerChat: (reverb: Setting | null) => void;
  failSaves: (fail: boolean) => void;
};

/** An instrument part that the score plays with this General MIDI program. */
type Instrument = { id: string; label: string; program: number };

async function mockBackend(
  page: Page, initial: Record<string, Setting | null>, zipReady = false, instruments: Instrument[] = [],
): Promise<Backend> {
  const xml = await readFile(path.resolve("e2e/fixtures/basic-one-part.xml"));
  const settings = { ...initial };
  const saves: Array<{ song: string; reverb?: Setting }> = [];
  const zipStarts: Setting[] = [];
  let programs = instruments.map((instrument) => instrument.program);
  let zipQuotes = 0;
  const chats: Setting[] = [];
  const jobRequests: string[] = [];
  let chatReverb: Setting | null = null;
  let saveFails = false;
  const takes: Record<string, Buffer> = {
    voice: wav([claps(2, [0.5], 0.5)]),
    second: wav([claps(2, [1], 0.2)]),
  };
  const vocal = (song: string, take: string, index: number) => ({
    key: `id:${take}`, part_id: take, part_index: index, label: take, verse_number: "1",
    take_signature: null, source_job_id: `${song}-${take}`, expand_repeats: false,
    duration_seconds: 2, voice_name: "Test Voice", muted: false, solo: false, volume: 1,
    audio_url: `/sessions/${song}/audio?file=${take}.wav`,
    progress_url: `/sessions/${song}/progress?job_id=${song}-${take}`,
  });
  const quote = (song: string) => {
    const setting = settings[song];
    const active = setting && setting.space !== "off" && setting.amount_percent > 0;
    const changed = instruments.some((instrument, index) => instrument.program !== programs[index]);
    const credits = active || changed ? 2 : 0;
    return {
      state: "available", blocked: null, credits, mixes_to_make: credits,
      manifest_hash: `${active ? `${setting.space}-${setting.amount_percent}` : "dry"}:${programs}`,
      export_id: null, error: null,
    };
  };
  await page.route("**/soundfonts/FluidR3_GM.sf2", (route) => route.fulfill({ status: 404 }));
  await page.route("http://127.0.0.1:8000/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const at = url.pathname;
    const json = (body: unknown, status = 200) => route.fulfill({ status, json: body });
    if (request.method() === "OPTIONS") return route.fulfill({ status: 204 });
    if (at === "/credits") {
      return json({ balance: 100, reserved: 0, available: 100, is_expired: false, overdrafted: false });
    }
    if (at === "/readyz") return json({ ready: true, status: "ready" });
    if (at === "/maintenance/status") return json({ enabled: false, allowed: true });
    if (at === "/api/voicebanks") return json({ voicebanks: [{ id: "test", name: "Test Voice" }] });
    if (at === "/sessions") return json({ session_id: "new" });
    if (at === "/songs") return json({ songs: [] });
    if (at === "/sing-all/jobs/job-1") return json(FINISHED_SING_ALL);
    if (at.startsWith("/public/s/link")) {
      if (at.endsWith("/score")) return route.fulfill({ contentType: "application/xml", body: xml });
      if (at.endsWith("/audio")) return route.fulfill({ contentType: "audio/wav", body: takes.voice });
      return json({
        title: "Shared", is_owner: false, song_id: null,
        score: {
          version: 1, url: "/public/s/link/score",
          summary: { duration_seconds: 2, performance_measure_map: null, performance_midi: null },
        },
        player: {
          repeats: false, instruments: [], bus: { muted: false, solo: false, level_db: 0 }, midi_url: null,
          reverb: settings.one,
          vocals: [{
            key: "id:voice", mode: "lyrics", label: "Voice", duration_seconds: 2, voice_name: "Voice A",
            muted: false, solo: false, volume: 1, audio_url: "/public/s/link/audio?track=voice",
          }],
        },
        credits: { voices: ["Voice A"] },
      });
    }
    const song = /^\/(?:sessions|songs)\/([^/]+)/.exec(at)?.[1] ?? "";
    if (at.endsWith("/workspace")) {
      return json({
        session_id: song,
        song: { id: song, title: song, title_edited: false, created_at: "2026-01-01T00:00:00Z" },
        score: {
          score_id: `score-${song}`,
          current_score: { version: 1 },
          score_summary: {
            duration_seconds: 2,
            parts: [
              { part_id: "voice", part_index: 0, part_name: "voice", has_lyrics: true },
              { part_id: "second", part_index: 1, part_name: "second", has_lyrics: true },
            ],
            performance_midi: instruments.length ? {
              version: 1, has_instrumental_parts: true,
              original_midi_available: false, expanded_midi_available: false,
              instrumental_parts: instruments.map(({ id, label, program }, index) => ({
                part_index: index + 2, part_id: id, raw_part_id: id, label, eligible: true,
                has_lyrics: false, midi_program: program, percussion: false,
              })),
            } : null,
          },
          solfege_settings: { system: "movable_do", mode: "major", revision: 1 },
        },
        // A finished Sing All, so the score bar has its zip.
        messages: zipReady ? [{
          id: "turn-1", role: "assistant", content: "", timestamp: "2026-01-01T00:00:00Z", singAllJobId: "job-1",
        }] : [],
        jobs: [],
        player: {
          score_id: `score-${song}`, revision: 1, repeats: false,
          vocals: [vocal(song, "voice", 0), vocal(song, "second", 1)],
          instruments: [], bus: { muted: false, solo: false, level_db: 0 },
          reverb: settings[song],
        },
      });
    }
    if (at.endsWith("/player/mix")) {
      const mix = request.postDataJSON();
      saves.push({ song, reverb: mix.reverb });
      if (saveFails) return json({ detail: "Down." }, 500);
      if (mix.reverb) settings[song] = mix.reverb;
      programs = instruments.map(({ id, program }) =>
        mix.instruments.find((row: { raw_part_id: string }) => row.raw_part_id === id)?.gm_program ?? program);
      return json({ revision: saves.length + 1 });
    }
    if (at.endsWith("/zip")) {
      if (request.method() === "POST") {
        zipStarts.push(settings[song]!);
        const confirmed = request.postDataJSON().manifest_hash;
        if (confirmed !== quote(song).manifest_hash) {
          return json({ code: "quote_changed", message: "The price changed.", quote: quote(song) }, 409);
        }
        return json({ ...quote(song), state: "building" });
      }
      zipQuotes += 1;
      return json(quote(song));
    }
    if (at.endsWith("/chat")) {
      chats.push(settings[song]!);
      if (chatReverb) settings[song] = chatReverb;
      return json({ type: "chat_text", message: "Done.", ...(chatReverb ? { reverb: chatReverb } : {}) });
    }
    if (at.endsWith("/audio")) {
      return route.fulfill({
        contentType: "audio/wav", body: takes[url.searchParams.get("file")!.replace(".wav", "")],
      });
    }
    if (at.endsWith("/score")) return route.fulfill({ contentType: "application/xml", body: xml });
    if (at.endsWith("/solfege-settings")) return json({ system: "movable_do", mode: "major", revision: 1 });
    if (/synthesize|sing-all|export-mix/.test(at) && request.method() === "POST") jobRequests.push(at);
    return json({});
  });
  return {
    settings: () => settings,
    saves: () => saves,
    zipStarts: () => zipStarts,
    zipQuotes: () => zipQuotes,
    chats: () => chats,
    jobRequests: () => jobRequests,
    answerChat: (reverb) => { chatReverb = reverb; },
    failSaves: (fail) => { saveFails = fail; },
  };
}

const control = (page: Page) => page.getByTestId("reverb-control");
const trigger = (page: Page) => control(page).getByRole("button");
const amount = (page: Page) => page.getByRole("slider", { name: "Reverb amount" });
const option = (page: Page, name: string) => control(page).getByRole("option", { name, exact: true });
const choose = async (page: Page, name: string) => {
  await trigger(page).click();
  await option(page, name).click();
};

async function openSong(page: Page, song: string) {
  await page.goto(`/app/song/${song}`);
  await page.addStyleTag({ content: ".announcement-overlay { display: none !important; }" });
  await expect(page.getByRole("button", { name: "Download mix in real time" })).toBeEnabled();
}

test("one setting for each Song: rooms, the amount, Off and 0% come back after a reload", async ({ page }, info) => {
  const backend = await mockBackend(page, { one: { ...OFF }, two: { ...OFF } });
  await signInAsE2EUser(page, info.testId);
  await openSong(page, "one");

  await expect(trigger(page)).toContainText("Off");
  await expect(amount(page)).toBeDisabled();
  await expect(control(page).locator(".reverb-amount")).toHaveText("–");

  await choose(page, "Studio");
  await expect(amount(page)).toHaveValue("30");
  const dial = (await control(page).locator(".reverb-knob").boundingBox())!;
  const x = dial.x + dial.width / 2;
  const y = dial.y + dial.height / 2;
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x, y - 15, { steps: 5 });
  await page.mouse.up();
  await expect(amount(page)).toHaveValue("45");
  for (const name of ["Church", "Off", "Cathedral"]) await choose(page, name);
  await expect(amount(page)).toHaveValue("45");
  await expect.poll(() => backend.settings().one).toEqual({ space: "cathedral", amount_percent: 45, preset_version: "v1" });
  // The changes were made within the save delay of each other, so they were not saved one by one.
  expect(backend.saves().length).toBeLessThan(6);

  await openSong(page, "one");
  await expect(trigger(page)).toContainText("Cathedral");
  await expect(amount(page)).toHaveValue("45");

  // 0% keeps the room and the knob.
  await amount(page).focus();
  await page.keyboard.press("Home");
  await expect(amount(page)).toHaveValue("0");
  await expect(amount(page)).toBeEnabled();
  await expect.poll(() => backend.settings().one?.amount_percent).toBe(0);
  await openSong(page, "one");
  await expect(trigger(page)).toContainText("Cathedral");
  await expect(amount(page)).toHaveValue("0");

  await openSong(page, "two");
  await expect(trigger(page)).toContainText("Off");
  expect(backend.settings().two).toEqual(OFF);
  expect(backend.jobRequests()).toEqual([]);
});

test("whoever finished the tour before rooms sees one tip on the Reverb control, once", async ({ page }, info) => {
  await mockBackend(page, { one: { ...OFF, space: "studio" } });
  await page.addInitScript(() => {
    for (const tour of ["sightsinger.feature-tour-done", "sightsinger.sing-all-tour-done"]) {
      if (!localStorage.getItem(tour)) localStorage.setItem(tour, "true");
    }
  });
  // Before the latest release announcement, which the tour would wait for.
  await page.clock.setFixedTime(new Date("2026-08-01T12:00:00Z"));
  await signInAsE2EUser(page, info.testId, { featureTour: true });
  await page.waitForTimeout(500);
  const tip = page.getByTestId("feature-tour");
  await expect(tip).toHaveCount(0); // No score, so no Reverb control yet.

  await openSong(page, "one");
  await expect(tip.locator(".feature-tour-title")).toHaveText("Reverb");
  await expect(tip.locator(".feature-tour-body")).toContainText("New songs start in Studio at 30%.");
  await expect(control(page)).toHaveClass(/feature-tour-target/);
  await expect(trigger(page)).toContainText("Studio");
  await expect(amount(page)).toHaveValue("30");
  // The tip stays right under the control, also when the toolbar above it changes height.
  const gap = async () => {
    const [target, bubble] = [await control(page).boundingBox(), await tip.boundingBox()];
    return Math.round(bubble!.y - target!.y - target!.height);
  };
  await expect.poll(gap).toBe(12);
  await page.addStyleTag({ content: ".score-header { padding-bottom: 40px; }" });
  await expect.poll(gap).toBe(12);
  await page.screenshot({ path: info.outputPath("reverb-tip.png") });
  await tip.getByRole("button", { name: "Done" }).click();
  await expect(tip).toHaveCount(0);

  await openSong(page, "one");
  await expect(control(page)).toBeVisible();
  await page.waitForTimeout(500);
  await expect(tip).toHaveCount(0);
});

test("a backend without rooms shows no Reverb control and saves no room", async ({ page }, info) => {
  const backend = await mockBackend(page, { one: null });
  await signInAsE2EUser(page, info.testId);
  await openSong(page, "one");
  await expect(control(page)).toHaveCount(0);
  await page.getByRole("button", { name: /mute/i }).first().click();
  await expect.poll(() => backend.saves().length).toBe(1);
  expect(backend.saves()[0]).toEqual({ song: "one", reverb: undefined });
});

test("the room list and the knob work with the keyboard, the ring and at both ends", async ({ page }, info) => {
  await mockBackend(page, { one: { ...OFF } });
  await signInAsE2EUser(page, info.testId);
  await openSong(page, "one");

  await trigger(page).focus();
  await page.keyboard.press("Enter");
  const list = page.getByRole("listbox", { name: "Reverb room" });
  await expect(list).toBeFocused();
  await page.keyboard.press("ArrowDown");
  await page.keyboard.press("Escape");
  await expect(list).toBeHidden();
  await expect(trigger(page)).toBeFocused();
  await expect(trigger(page)).toContainText("Off");

  await page.keyboard.press("Enter");
  await page.keyboard.press("ArrowDown");
  await page.keyboard.press("ArrowDown");
  await page.keyboard.press("Space");
  await expect(trigger(page)).toContainText("Concert hall");
  await expect(trigger(page)).toBeFocused();

  await trigger(page).click();
  await expect(option(page, "Concert hall")).toHaveAttribute("aria-selected", "true");
  await page.getByRole("heading", { name: "Studio Chat" }).click();
  await expect(list).toBeHidden();

  await amount(page).focus();
  await page.keyboard.press("ArrowUp");
  await expect(amount(page)).toHaveValue("31");
  await expect(amount(page)).toHaveAttribute("aria-valuetext", "31%");
  await page.keyboard.press("End");
  await page.keyboard.press("ArrowUp");
  await expect(amount(page)).toHaveValue("100");

  // Around the ring: the top is 50%. Past an end it stops there and does not wrap.
  const dial = (await control(page).locator(".reverb-knob").boundingBox())!;
  const point = (degrees: number) => ({
    x: dial.x + dial.width / 2 + 16 * Math.sin((degrees * Math.PI) / 180),
    y: dial.y + dial.height / 2 - 16 * Math.cos((degrees * Math.PI) / 180),
  });
  const turn = async (from: number, to: number) => {
    await page.mouse.move(point(from).x, point(from).y);
    await page.mouse.down();
    const step = from < to ? 5 : -5;
    for (let angle = from; angle !== to; angle += step) await page.mouse.move(point(angle).x, point(angle).y);
    await page.mouse.move(point(to).x, point(to).y);
    await page.mouse.up();
  };
  await turn(60, 0);
  await expect(amount(page)).toHaveValue("50");
  await turn(0, 230);
  await expect(amount(page)).toHaveValue("100");
  await turn(0, -230);
  await expect(amount(page)).toHaveValue("0");
  // Up and down from the centre, past the end and back.
  const centre = { x: dial.x + dial.width / 2, y: dial.y + dial.height / 2 };
  await page.mouse.move(centre.x, centre.y);
  await page.mouse.down();
  await page.mouse.move(centre.x, centre.y + 60);
  await expect(amount(page)).toHaveValue("0");
  await page.mouse.move(centre.x, centre.y - 20);
  await expect(amount(page)).toHaveValue("20");
  await page.mouse.up();
});

test("chat and the control show the same room, and a change just made reaches chat first", async ({ page }, info) => {
  const backend = await mockBackend(page, { one: { ...OFF } });
  await signInAsE2EUser(page, info.testId);
  await openSong(page, "one");
  const say = async (text: string) => {
    await page.getByRole("textbox").first().fill(text);
    await page.keyboard.press("Enter");
  };
  await choose(page, "Church");
  backend.answerChat({ space: "church", amount_percent: 20, preset_version: "v1" });
  await say("a little less reverb");
  await expect(amount(page)).toHaveValue("20");
  expect(backend.chats()).toEqual([{ space: "church", amount_percent: 30, preset_version: "v1" }]);
  backend.answerChat({ space: "off", amount_percent: 20, preset_version: "v1" });
  await say("turn reverb off");
  await expect(trigger(page)).toContainText("Off");
  await expect(amount(page)).toBeDisabled();
  expect(backend.jobRequests()).toEqual([]);
});

test("a room that can't be loaded plays dry, says so, and can be tried again", async ({ page }, info) => {
  await mockBackend(page, { one: { ...OFF } });
  await signInAsE2EUser(page, info.testId);
  await openSong(page, "one");
  let missing = true;
  await page.route("**/reverb/v1/church-*.wav", (route) => (missing ? route.fulfill({ status: 404 }) : route.continue()));
  await choose(page, "Church");
  const notice = page.getByText("Room unavailable. Playing without reverb.");
  await expect(notice).toBeVisible();
  await page.getByRole("button", { name: "Play score player" }).click();
  await expect(page.getByRole("button", { name: "Pause score player" })).toBeVisible();

  // A recording that would silently be dry is refused.
  await page.getByRole("button", { name: "Stop score player" }).click();
  await page.getByRole("button", { name: "Download mix in real time" }).click();
  await expect(page.getByText("The reverb room couldn't be loaded, so the mix wasn't recorded.")).toBeVisible();

  missing = false;
  await notice.getByRole("button", { name: "Retry" }).click();
  await expect(notice).toBeHidden();
  missing = true;
  await choose(page, "Studio");
  await expect(notice).toBeHidden();
});

const openOutputHarness = async (page: Page) => {
  await page.goto("/e2e/fixtures/reverb-harness.html");
  await page.waitForFunction(() => "renderMix" in window);
};

/** How late the limiter plays the mix. */
const limiterFrames = (rate: number) => Math.floor(0.006 * rate);

/** Plays a mix through the player's own output. */
const renderMix = async (page: Page, mix: {
  rate: number; seconds: number; left: Float32Array; right: Float32Array; setting: Setting | null;
}) => {
  const text = (samples: Float32Array) => Buffer.from(samples.buffer).toString("base64");
  const samples = (base64: string) => new Float32Array(Uint8Array.from(Buffer.from(base64, "base64")).buffer);
  const { ready, left, right } = await page.evaluate((args) => (window as any).renderMix(args), {
    ...mix, left: text(mix.left), right: text(mix.right),
  });
  return { ready: ready as boolean, left: samples(left), right: samples(right) };
};

for (const { rate, fileRate } of [
  { rate: 44_100, fileRate: 44_100 }, { rate: 48_000, fileRate: 48_000 }, { rate: 32_000, fileRate: 48_000 },
]) {
  test(`the player's room sounds as the room files say at ${rate} Hz`, async ({ page }) => {
    await openOutputHarness(page);
    // One click on each side, so each side's room is heard by itself. Below the limiter's level.
    const clickAt = Math.round(0.2 * rate);
    const click = (level: number) => new Float32Array(clickAt + 1).fill(level, clickAt);
    const at = clickAt + limiterFrames(rate);
    const render = (setting: Setting | null, seconds: number) =>
      renderMix(page, { rate, seconds, left: click(0.8), right: click(0.4), setting });
    for (const space of ["studio", "concert_hall", "church", "cathedral"]) {
      const file = await room(space, fileRate);
      const wet = await render(
        { space, amount_percent: 40, preset_version: "v1" }, Math.ceil(file.channels[0].length / fileRate + 1),
      );
      expect(wet.ready).toBe(true);
      for (const [side, level] of [["left", 0.8], ["right", 0.4]] as const) {
        const recorded = wet[side];
        const expected = file.channels[side === "left" ? 0 : 1];
        const label = `${space} ${side}`;
        expect(recorded[at], `${label}: the dry sound`).toBeCloseTo(level, 1);
        // Fewer samples per second at a lower rate, each counting for more.
        const should = energy(expected) * (fileRate / rate) * (0.4 * level) ** 2;
        const difference = Math.abs(decibels(energy(recorded, at + 1) / should));
        expect(difference, `${label}: level in dB`).toBeLessThan(rate === fileRate ? 0.05 : 0.5);
        if (rate !== fileRate) continue;
        // Sample for sample, up to the last frame of the room.
        let worst = 0;
        for (let index = 1; index < expected.length; index += 1) {
          worst = Math.max(worst, Math.abs(recorded[at + index] - expected[index] * 0.4 * level));
        }
        expect(worst, `${label}: every sample`).toBeLessThan(1e-4);
      }
    }
    for (const dry of [{ ...OFF, space: "church", amount_percent: 0 }, OFF, null]) {
      const { left, right } = await render(dry, 1);
      expect(energy(left)).toBeCloseTo(0.8 ** 2, 4);
      expect(energy(right)).toBeCloseTo(0.4 ** 2, 4);
    }
  });
}

test("a mix that is too loud is turned down only while it is, with the balance kept", async ({ page }) => {
  await openOutputHarness(page);
  const rate = 48_000;
  // Two tracks at 440 and 1000 Hz: a second at a normal level, a second 6 dB over full scale,
  // and two more at the normal level.
  const loud = (index: number) => (index >= rate && index < 2 * rate ? 5 : 1);
  const tone = (hertz: number, index: number) => Math.sin((2 * Math.PI * hertz * index) / rate);
  const mix = (low: number, high: number) => Float32Array.from({ length: 4 * rate }, (_, index) =>
    loud(index) * (low * tone(440, index) + high * tone(1000, index)));
  const sides = { left: mix(0.3, 0.1), right: mix(0.1, 0.05) };
  const heard = await renderMix(page, { rate, seconds: 4.1, ...sides, setting: OFF });
  const late = limiterFrames(rate);

  /** How loud one tone is over 0.5 s. */
  const level = (samples: Float32Array, hertz: number, from: number) => {
    let sine = 0;
    let cosine = 0;
    for (let index = from; index < from + rate / 2; index += 1) {
      sine += samples[index] * Math.sin((2 * Math.PI * hertz * index) / rate);
      cosine += samples[index] * Math.cos((2 * Math.PI * hertz * index) / rate);
    }
    return Math.hypot(sine, cosine) / (rate / 4);
  };
  const change = (side: "left" | "right", hertz: number, second: number) => 20 * Math.log10(
    level(heard[side], hertz, second * rate + late) / level(sides[side], hertz, second * rate),
  );
  const tracks = [["left", 440], ["left", 1000], ["right", 440], ["right", 1000]] as const;

  const peak = (from: number, to: number) => Math.max(...[heard.left, heard.right].map((side) =>
    side.subarray(from, to).reduce((highest, sample) => Math.max(highest, Math.abs(sample)), 0)));
  // The browser's limiter is not exact: a jump of 6 dB slips a little over full scale at first.
  expect(20 * Math.log10(peak(0, heard.left.length))).toBeLessThan(0.5);
  expect(peak(1.1 * rate, 2 * rate)).toBeLessThan(1);
  for (const [side, hertz] of tracks) {
    expect(Math.abs(change(side, hertz, 0.25)), `${side} ${hertz} before`).toBeLessThan(0.01);
    expect(Math.abs(change(side, hertz, 3.25)), `${side} ${hertz} after`).toBeLessThan(0.01);
  }
  const drops = tracks.map(([side, hertz]) => change(side, hertz, 1.25));
  expect(Math.max(...drops)).toBeLessThan(-6);
  expect(Math.max(...drops) - Math.min(...drops), "the balance").toBeLessThan(0.1);
});

test("the recorded WAV has the room and all of its tail, and Off records it dry", async ({ page }, info) => {
  await mockBackend(page, { one: { ...OFF } });
  await signInAsE2EUser(page, info.testId);
  await openSong(page, "one");
  const record = async () => {
    const download = page.waitForEvent("download");
    await page.getByRole("button", { name: "Download mix in real time" }).click();
    await expect(page.getByRole("button", { name: "Cancel real-time mix download" })).toBeVisible();
    await expect(page.getByText("Bouncing mix")).toBeVisible();
    await expect(page.getByTestId("score-upload-input")).toBeDisabled();
    await expect(trigger(page)).toBeDisabled();
    return readWav(await readFile((await (await download).path())!));
  };
  const dry = await record();
  await choose(page, "Church");
  await amount(page).focus();
  await page.keyboard.press("End");
  const wet = await record();
  expect(wet.rate).toBe(dry.rate);
  const file = await room("church", wet.rate === 44_100 ? 44_100 : 48_000);

  const start = (audio: Float32Array) => audio.findIndex((sample) => Math.abs(sample) > 0.2);
  const dryStart = start(dry.channels[0]);
  const wetStart = start(wet.channels[0]);
  const second = Math.round(0.5 * wet.rate);
  for (const channel of [0, 1]) {
    // What the first clap alone makes of the room, before the second clap 0.5 s later.
    const clap = dry.channels[channel].subarray(dryStart - 20, dryStart + 400);
    const expected = new Float32Array(second);
    file.channels[channel].forEach((sample, delay) => {
      if (delay >= second || !sample) return;
      for (let index = 0; index < clap.length && index + delay < second; index += 1) {
        expected[index + delay] += clap[index] * sample;
      }
    });
    const heard = wet.channels[channel].slice(wetStart - 20, wetStart - 20 + second);
    clap.forEach((sample, index) => { heard[index] -= sample; });
    const from = 500;
    const to = second - 100;
    expect(Math.abs(decibels(energy(heard, from, to) / energy(expected, from, to)))).toBeLessThan(0.5);
    // The same wave, at most one sample apart.
    const match = [-2, -1, 0, 1, 2].map((shift) => {
      let sum = 0;
      for (let index = from; index < to; index += 1) sum += heard[index + shift] * expected[index];
      return sum / Math.sqrt(energy(heard, from, to) * energy(expected, from, to));
    });
    expect(Math.abs(match.indexOf(Math.max(...match)) - 2)).toBeLessThanOrEqual(1);
    expect(Math.max(...match)).toBeGreaterThan(0.9);
  }
  // The room rings to its last frame after the last clap, and the file goes on past that.
  const roomFrames = file.channels[0].length;
  expect(wet.channels[0].length).toBeGreaterThan(wetStart + second + roomFrames);
  expect(wet.channels[0].every((sample) => Math.abs(sample) < 0.99)).toBe(true);

  // Cancel does not wait for the tail.
  await page.getByRole("button", { name: "Download mix in real time" }).click();
  await expect(page.getByText("Bouncing mix")).toBeVisible();
  await page.getByRole("button", { name: "Cancel real-time mix download" }).click();
  await expect(page.getByRole("button", { name: "Download mix in real time" })).toBeVisible({ timeout: 1500 });
});

test("at the end of the score the playhead waits for the room, then goes back; Play and Stop end the wait", async ({ page }, info) => {
  await mockBackend(page, { one: { ...OFF, space: "church" } });
  await signInAsE2EUser(page, info.testId);
  await openSong(page, "one");
  const time = page.locator(".score-player-seek-time");
  const play = page.getByRole("button", { name: "Play score player" });
  const pause = page.getByRole("button", { name: "Pause score player" });
  await play.click();
  await expect(pause).toBeVisible();
  await expect(play).toBeVisible();
  await expect(time).toHaveText("0:02 / 0:02");
  await page.waitForTimeout(1500);
  await expect(time).toHaveText("0:02 / 0:02");
  await expect(time).toHaveText("0:00 / 0:02", { timeout: 4000 });

  await play.click();
  await expect(pause).toBeVisible();
  await expect(play).toBeVisible();
  await expect(time).toHaveText("0:02 / 0:02");
  // Play during the wait starts again from the beginning.
  await play.click();
  await expect(pause).toBeVisible();
  await expect(time).toHaveText("0:01 / 0:02");
  await expect(play).toBeVisible();
  await page.getByRole("button", { name: "Stop score player" }).click();
  await expect(time).toHaveText("0:00 / 0:02");
});

test("rooms change while playing, a late room is dropped, and nothing is sung again", async ({ page }, info) => {
  const backend = await mockBackend(page, { one: { ...OFF } });
  await signInAsE2EUser(page, info.testId);
  await openSong(page, "one");
  const requests: string[] = [];
  page.on("request", (request) => requests.push(new URL(request.url()).pathname));
  let releaseChurch: () => void = () => {};
  const held = new Promise<void>((resolve) => { releaseChurch = resolve; });
  await page.route("**/reverb/v1/church-*.wav", async (route) => { await held; await route.continue(); });

  await page.getByRole("button", { name: "Play score player" }).click();
  await expect(page.getByRole("button", { name: "Pause score player" })).toBeVisible();
  const score = page.locator(".score-body");
  const before = await score.boundingBox();
  await choose(page, "Church");
  await trigger(page).click();
  expect(await score.boundingBox()).toEqual(before);
  await option(page, "Studio").click();
  releaseChurch();
  await expect(trigger(page)).toContainText("Studio");
  await page.getByRole("button", { name: "Stop score player" }).click();
  // The Church room arrived last and must not have replaced Studio: a recording's tail tells.
  const download = page.waitForEvent("download");
  const started = Date.now();
  await page.getByRole("button", { name: "Download mix in real time" }).click();
  const recorded = readWav(await readFile((await (await download).path())!));
  expect(Date.now() - started).toBeGreaterThan(2000);
  const seconds = recorded.channels[0].length / recorded.rate;
  expect(seconds).toBeGreaterThan(2.5);
  expect(seconds).toBeLessThan(4.5);
  await expect.poll(() => backend.settings().one?.space).toBe("studio");
  expect(requests.filter((at) => at.endsWith("/audio"))).toEqual([]);
  expect(backend.jobRequests()).toEqual([]);
});

test("the zip is priced for the room, and never made with a room other than the one shown", async ({ page }, info) => {
  const backend = await mockBackend(page, { one: { ...OFF } }, true);
  await signInAsE2EUser(page, info.testId);
  await openSong(page, "one");
  const zip = page.locator(".score-zoom-group").getByTestId("sing-all-download");
  await expect(zip).toHaveText("Download Zip");
  await choose(page, "Church");
  await zip.click();
  await expect(zip).toHaveText("Download Zip (2 cr)");
  expect(backend.zipStarts()).toEqual([{ space: "church", amount_percent: 30, preset_version: "v1" }]);
  // The room can't be saved: no zip rather than one with the old room.
  backend.failSaves(true);
  await choose(page, "Studio");
  await zip.click();
  await expect(zip).toBeEnabled();
  expect(backend.zipStarts()).toHaveLength(1);
  backend.failSaves(false);
  await choose(page, "Off");
  await expect(zip).toHaveText("Download Zip");
});

test("the zip is priced again when any one of the instruments changes, and not for its volume", async ({ page }, info) => {
  const backend = await mockBackend(page, { one: { ...OFF } }, true, [
    { id: "P2", label: "Piano", program: 0 },
    { id: "P3", label: "Flute", program: 73 },
    { id: "P4", label: "Violin", program: 40 },
  ]);
  await signInAsE2EUser(page, info.testId);
  await openSong(page, "one");
  // The third row is under the cookie banner.
  await page.addStyleTag({ content: ".cookie-banner { display: none !important; }" });
  const zip = page.locator(".score-zoom-group").getByTestId("sing-all-download");
  const picker = (label: string) => page.getByRole("button", { name: `${label} instrument sound` });
  const change = async (label: string, group: string, sound: string) => {
    await picker(label).click();
    const back = page.locator(".score-track-instrument-menu-back");
    if (await back.isVisible()) await back.click();
    await page.getByRole("menuitem", { name: group, exact: true }).click();
    await page.getByRole("menuitemradio", { name: sound, exact: true }).click();
  };
  await expect(zip).toHaveText("Download Zip");

  await change("Piano", "Organ", "Church Organ");
  await expect(picker("Piano")).toContainText("Church Organ");
  await expect(zip).toHaveText("Download Zip (2 cr)");
  await page.screenshot({ path: info.outputPath("organ-chosen.png") });
  await change("Piano", "Piano", "Acoustic Grand Piano");
  await expect(zip).toHaveText("Download Zip");
  // The last of three, which is not the first row.
  await change("Violin", "Organ", "Church Organ");
  await expect(zip).toHaveText("Download Zip (2 cr)");

  const saves = backend.saves().length;
  const quotes = backend.zipQuotes();
  await page.getByRole("slider", { name: /Flute.*volume/i }).fill("0.2");
  await expect.poll(() => backend.saves().length).toBeGreaterThan(saves);
  await page.waitForTimeout(500);
  expect(backend.zipQuotes()).toBe(quotes);
});

test("the Share page plays the owner's room, without a control, and dry when it can't be loaded", async ({ page }) => {
  await mockBackend(page, { one: { ...OFF, space: "church" } });
  const rooms: number[] = [];
  let missing = false;
  await page.route("**/reverb/v1/church-*.wav", (route) => (missing ? route.fulfill({ status: 404 }) : route.continue()));
  page.on("response", (response) => {
    if (response.url().includes("/reverb/v1/church-")) rooms.push(response.status());
  });
  const listen = async () => {
    await page.goto("/s/link");
    await page.getByRole("button", { name: "Play", exact: true }).click();
    await expect(page.getByRole("button", { name: "Pause", exact: true })).toBeVisible();
    await expect.poll(() => rooms.length).toBeGreaterThan(0);
    await expect(page.getByTestId("reverb-control")).toHaveCount(0);
  };
  await listen();
  expect(rooms[0]).toBe(200);
  // Heard: the playhead waits at the end of the score while the room rings.
  const time = page.locator(".score-player-seek-time");
  await expect(page.getByRole("button", { name: "Play", exact: true })).toBeVisible();
  await expect(time).toHaveText("0:02 / 0:02");
  await expect(time).toHaveText("0:00 / 0:02");

  missing = true;
  rooms.length = 0;
  await listen();
  expect(rooms[0]).toBe(404);
  await expect(page.getByRole("button", { name: "Play", exact: true })).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
});

for (const width of [1920, 1440, 1200, 1024, 700, 390, 320]) {
  test(`the Reverb control fits the Tracks & Stems header at ${width} px`, async ({ page }, info) => {
    await page.setViewportSize({ width, height: 900 });
    await mockBackend(page, { one: { ...OFF, space: "concert_hall", amount_percent: 45 } }, true);
    await signInAsE2EUser(page, info.testId);
    await openSong(page, "one");
    const cookies = page.getByRole("button", { name: "Decline" });
    if (await cookies.isVisible()) await cookies.click();
    await control(page).scrollIntoViewIfNeeded();
    const box = (await control(page).boundingBox())!;
    const header = (await page.locator(".score-tracks-header").boundingBox())!;
    expect(box.x).toBeGreaterThanOrEqual(header.x);
    expect(box.x + box.width).toBeLessThanOrEqual(header.x + header.width);
    expect(box.y).toBeGreaterThanOrEqual(header.y);
    expect(box.y + box.height).toBeLessThanOrEqual(header.y + header.height);
    const title = (await page.locator(".score-tracks-header-title").boundingBox())!;
    const actions = (await page.locator(".score-tracks-header-actions").boundingBox())!;
    for (const other of [title, actions]) {
      const apart = other.x >= box.x + box.width || other.x + other.width <= box.x
        || other.y >= box.y + box.height || other.y + other.height <= box.y;
      expect(apart).toBe(true);
    }
    // Two rows, or one between the title and the buttons where the panel is wide.
    if (box.y < title.y + title.height) expect(box.x + box.width).toBeLessThanOrEqual(actions.x);
    if (width <= 600) expect(box.height).toBeGreaterThanOrEqual(44);
    const tracks = (await page.locator(".score-tracks-list").boundingBox())!;
    expect(tracks.height).toBeGreaterThan(90);
    await page.screenshot({ path: info.outputPath(`bar-${width}.png`) });

    await trigger(page).click();
    const list = (await page.getByRole("listbox").boundingBox())!;
    expect(list.x).toBeGreaterThanOrEqual(0);
    expect(list.x + list.width).toBeLessThanOrEqual(width);
    if (width <= 600) {
      expect((await option(page, "Church").boundingBox())!.height).toBeGreaterThanOrEqual(44);
    }
    await page.screenshot({ path: info.outputPath(`list-${width}.png`) });
    // The last room is on top of the tracks and the score, so it can be clicked.
    await option(page, "Cathedral").click();
    await expect(trigger(page)).toContainText("Cathedral");

    // Hiding the panel hides the control and keeps the room.
    await page.getByTitle("Collapse Tracks & Stems").click();
    await expect(control(page)).toBeHidden();
    await page.getByTitle("Expand Tracks & Stems").click();
    await expect(trigger(page)).toContainText("Cathedral");
  });
}

for (const zip of [true, false]) {
  for (const width of [1920, 1440, 1280, 1024, 900, 700, 390, 320]) {
    test(`every score bar button is in reach at ${width} px ${zip ? "with" : "without"} a zip`, async ({ page }, info) => {
      await page.setViewportSize({ width, height: 900 });
      // With a room its zip has a price, which makes the button wider.
      await mockBackend(page, { one: zip ? { ...OFF, space: "church", amount_percent: 30 } : { ...OFF } }, zip);
      await signInAsE2EUser(page, info.testId);
      await openSong(page, "one");
      const cookies = page.getByRole("button", { name: "Decline" });
      if (await cookies.isVisible()) await cookies.click();
      const bar = page.locator(".score-controls");
      await expect(bar.getByRole("button", { name: /Download Zip \(\d+ cr\)/ })).toHaveCount(zip ? 1 : 0);
      await bar.scrollIntoViewIfNeeded();
      await page.screenshot({ path: info.outputPath(`toolbar-${width}-${zip ? "zip" : "plain"}.png`) });
      const panel = (await page.getByTestId("score-preview").boundingBox())!;
      const buttons = await bar.locator("button, input").all();
      expect(buttons.length).toBeGreaterThan(8);
      for (const button of buttons) {
        const name = await button.getAttribute("aria-label") ?? await button.innerText();
        const box = (await button.boundingBox())!;
        expect(box.x, name).toBeGreaterThanOrEqual(panel.x);
        expect(box.x + box.width, name).toBeLessThanOrEqual(panel.x + panel.width);
        // Nothing lies over it.
        const onTop = await button.evaluate((element) => {
          element.scrollIntoView({ block: "center" });
          const { x, y, width: wide, height } = element.getBoundingClientRect();
          return element.contains(document.elementFromPoint(x + wide / 2, y + height / 2));
        });
        expect(onTop, name).toBe(true);
      }
    });
  }
}
