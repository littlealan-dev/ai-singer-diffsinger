import { expect, test, type Page } from "@playwright/test";
import { readFile } from "node:fs/promises";
import path from "node:path";

import { signInAsE2EUser } from "../auth";

// Each take joins the player when its audio has downloaded and decoded, so a
// take listed first can join after a take listed below it (on prod, downloads
// finish in any order). The player once gave tracks their ids by list
// position: the late take got the id of the take already in the player, the
// engine kept only one track per id, and the other track's audio started on
// Play but was out of reach of Stop. Here the first take's download is held
// until the second take is in the player; Play must then start each take once,
// and Stop must stop them all.

const SESSION_ID = "late-take-stop";
const TAKE_SECONDS = 30;

function silentWav(seconds: number): Buffer {
  const sampleRate = 8_000;
  const dataBytes = Math.round(seconds * sampleRate) * 2;
  const header = Buffer.alloc(44);
  header.write("RIFF", 0);
  header.writeUInt32LE(36 + dataBytes, 4);
  header.write("WAVEfmt ", 8);
  header.writeUInt32LE(16, 16);
  header.writeUInt16LE(1, 20);
  header.writeUInt16LE(1, 22);
  header.writeUInt32LE(sampleRate, 24);
  header.writeUInt32LE(sampleRate * 2, 28);
  header.writeUInt16LE(2, 32);
  header.writeUInt16LE(16, 34);
  header.write("data", 36);
  header.writeUInt32LE(dataBytes, 40);
  return Buffer.concat([header, Buffer.alloc(dataBytes)]);
}

const take = (jobId: string, partId: string, label: string) => ({
  status: "done",
  job_id: jobId,
  job_kind: "synthesis",
  step: "done",
  message: `Here is the ${label} take.`,
  progress: 1,
  audio_url: `/sessions/${SESSION_ID}/audio?file=${jobId}.wav`,
  audio_track: { key: `id:${partId}`, label, part_id: partId, verse_number: "1" },
  expand_repeats: false,
  actual_duration_seconds: TAKE_SECONDS,
});

async function mockBackend(page: Page): Promise<{ releaseFirstTake: () => void }> {
  const xml = await readFile(path.resolve("e2e/fixtures/basic-one-part.xml"));
  const takes = [take("job-women", "Women", "Women"), take("job-men", "Men", "Men")];
  let releaseFirstTake = () => undefined;
  const firstTakeHeld = new Promise<void>((resolve) => {
    releaseFirstTake = resolve;
  });
  let chats = 0;
  await page.route("http://127.0.0.1:8000/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const json = (body: unknown) => route.fulfill({ json: body });
    if (request.method() === "OPTIONS") return route.fulfill({ status: 204 });
    const p = url.pathname;
    if (p === "/credits") {
      return json({ balance: 100, reserved: 0, available: 100, is_expired: false, overdrafted: false });
    }
    if (p === "/readyz") return json({ ready: true, status: "ready" });
    if (p === "/maintenance/status") return json({ enabled: false, allowed: true });
    if (p === "/api/voicebanks") return json({ voicebanks: [{ id: "test", name: "Test Voice" }] });
    if (p === "/sessions") return json({ session_id: SESSION_ID });
    if (p.endsWith("/solfege-settings")) return json({ system: "movable_do", mode: "major", revision: 1 });
    if (p.endsWith("/upload")) {
      return json({
        session_id: SESSION_ID,
        score_id: "score-late-take",
        parsed: true,
        current_score: { version: 1 },
        score_summary: {
          duration_seconds: TAKE_SECONDS,
          parts: [
            { part_id: "Women", part_index: 0, part_name: "Women", has_lyrics: true },
            { part_id: "Men", part_index: 1, part_name: "Men", has_lyrics: true },
          ],
        },
        performance_midi: null,
      });
    }
    if (p.endsWith("/score")) return route.fulfill({ contentType: "application/xml", body: xml });
    if (p.endsWith("/synthesis-estimate")) return route.fulfill({ status: 503, json: {} });
    if (p.endsWith("/audio")) {
      // The player's decoder downloads the whole file; the chat's <audio>
      // element asks for ranges and is never held.
      const decoder = !request.headers()["range"];
      if (decoder && url.searchParams.get("file") === "job-women.wav") await firstTakeHeld;
      return route.fulfill({ contentType: "audio/wav", body: silentWav(TAKE_SECONDS) });
    }
    if (p.endsWith("/chat")) {
      const completed = takes[Math.min(chats, takes.length - 1)];
      chats += 1;
      const accepted = {
        type: "chat_progress",
        message: "Starting the take.",
        job_id: completed.job_id,
        progress_url: `/sessions/${SESSION_ID}/progress?job_id=${completed.job_id}`,
      };
      const body = [
        `event: accepted\ndata: ${JSON.stringify(accepted)}\n`,
        `event: completed\ndata: ${JSON.stringify(completed)}\n`,
      ].join("\n");
      return route.fulfill({ status: 200, contentType: "text/event-stream", body: `${body}\n` });
    }
    if (p.endsWith("/progress")) {
      const jobId = url.searchParams.get("job_id");
      return json(takes.find((t) => t.job_id === jobId) ?? takes[0]);
    }
    return json({});
  });
  return { releaseFirstTake: () => releaseFirstTake() };
}

/** Records every take-length audio source the page starts, and whether it was stopped. */
async function recordTakeSources(page: Page) {
  await page.addInitScript(() => {
    type Source = { stopped: boolean; ended: boolean };
    const sources: Source[] = [];
    (window as unknown as { __takeSources: Source[] }).__takeSources = sources;
    const proto = AudioBufferSourceNode.prototype;
    const start = proto.start;
    const stop = proto.stop;
    proto.start = function (this: AudioBufferSourceNode & { __source?: Source }, ...args: Parameters<typeof start>) {
      const result = start.apply(this, args);
      if (this.buffer && this.buffer.duration > 20) {
        const source = { stopped: false, ended: false };
        this.__source = source;
        sources.push(source);
        this.addEventListener("ended", () => {
          source.ended = true;
        });
      }
      return result;
    };
    proto.stop = function (this: AudioBufferSourceNode & { __source?: Source }, ...args: Parameters<typeof stop>) {
      if (this.__source) this.__source.stopped = true;
      return stop.apply(this, args);
    };
    // The playout keeps its tracks in a Map by track id; note every audio track
    // it stores, to read the mute of the ones that are sounding.
    type PlayoutTrack = { activeSources: Set<unknown>; muteGain: { gain: { value: number } }; track: { name: string } };
    const tracks: PlayoutTrack[] = [];
    (window as unknown as { __playoutTracks: PlayoutTrack[] }).__playoutTracks = tracks;
    const set = Map.prototype.set;
    Map.prototype.set = function (this: Map<unknown, unknown>, key: unknown, value: unknown) {
      const track = value as Partial<PlayoutTrack> | null;
      if (track && typeof track === "object" && track.activeSources instanceof Set && track.muteGain && track.track) {
        tracks.push(track as PlayoutTrack);
      }
      return set.call(this, key, value) as Map<unknown, unknown>;
    };
  });
}

/** The mute gain of each sounding take, by its name. */
const soundingTakeMutes = (page: Page) =>
  page.evaluate(() => {
    type PlayoutTrack = { activeSources: Set<unknown>; muteGain: { gain: { value: number } }; track: { name: string } };
    const tracks = (window as unknown as { __playoutTracks: PlayoutTrack[] }).__playoutTracks;
    return Object.fromEntries(
      tracks
        .filter((track) => track.activeSources.size > 0 && ["Women", "Men"].includes(track.track.name))
        .map((track) => [track.track.name, track.muteGain.gain.value])
    );
  });

const takeSources = (page: Page) =>
  page.evaluate(() => {
    const sources = (window as unknown as { __takeSources: { stopped: boolean; ended: boolean }[] }).__takeSources;
    return {
      started: sources.length,
      sounding: sources.filter((source) => !source.stopped && !source.ended).length,
    };
  });

test("Stop stops every take when a take listed first joins the player last", async ({ page }) => {
  test.setTimeout(120_000);
  const backend = await mockBackend(page);
  await recordTakeSources(page);
  await signInAsE2EUser(page, "score-player-late-take-stop");
  await page.addStyleTag({ content: ".announcement-overlay { display: none !important; }" });
  // The cookie banner covers the composer, including the Send button.
  const declineCookies = page.getByRole("button", { name: "Decline" });
  await declineCookies.waitFor({ state: "visible", timeout: 5_000 }).catch(() => undefined);
  if (await declineCookies.isVisible()) await declineCookies.click();

  const xml = await readFile(path.resolve("e2e/fixtures/basic-one-part.xml"));
  await page.getByTestId("score-upload-input").setInputFiles({ name: "score.xml", mimeType: "application/xml", buffer: xml });
  await expect(page.getByTestId("score-preview-surface").locator("svg").first()).toBeVisible();

  const seek = page.locator(".score-player-seek-slider");
  const play = page.getByRole("button", { name: "Play score player" });
  const pause = page.getByRole("button", { name: "Pause score player" });
  const stop = page.getByRole("button", { name: "Stop score player" });

  // Women is listed first, but its audio is held; Men joins the player alone.
  await page.getByTestId("chat-input").fill("sing Women");
  await page.getByTestId("send-message").click();
  await expect(page.getByText("Here is the Women take.")).toBeVisible();
  const menDownloaded = page.waitForResponse(
    (response) => response.url().includes("file=job-men.wav") && !response.request().headers()["range"]
  );
  await page.getByTestId("chat-input").fill("sing Men");
  await page.getByTestId("send-message").click();
  await expect(page.getByText("Here is the Men take.")).toBeVisible();
  await menDownloaded;
  // Time for Men's audio to decode and its engine to be built.
  await page.waitForTimeout(2_000);

  // Women's audio arrives last and joins above Men.
  backend.releaseFirstTake();
  await expect(seek).toBeEnabled({ timeout: 30_000 });
  // The mixer reaches the take it was set for, not the other one.
  await page.getByTestId("score-vocal-track-id:Men").getByRole("button", { name: "Mute track" }).click();

  await play.click();
  await expect(pause).toBeVisible({ timeout: 15_000 });
  await expect.poll(async () => (await takeSources(page)).started, { timeout: 15_000 }).toBe(2);
  // Each take plays once.
  await page.waitForTimeout(1_000);
  expect(await takeSources(page)).toEqual({ started: 2, sounding: 2 });
  expect(await soundingTakeMutes(page)).toEqual({ Women: 1, Men: 0 });

  await stop.click();
  await expect(play).toBeVisible();
  await expect.poll(async () => (await takeSources(page)).sounding, { timeout: 5_000 }).toBe(0);
});
