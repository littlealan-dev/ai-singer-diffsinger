import { expect, test, type Page } from "@playwright/test";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { signInAsE2EUser } from "../auth";
import { uploadedSong } from "../support";

const sessionId = "audio-expiry-test";
const duration = 24;

function silentWav(): Buffer {
  const sampleRate = 8_000;
  const dataBytes = duration * sampleRate * 2;
  const wav = Buffer.alloc(44 + dataBytes);
  wav.write("RIFF", 0);
  wav.writeUInt32LE(wav.length - 8, 4);
  wav.write("WAVEfmt ", 8);
  wav.writeUInt32LE(16, 16);
  wav.writeUInt16LE(1, 20);
  wav.writeUInt16LE(1, 22);
  wav.writeUInt32LE(sampleRate, 24);
  wav.writeUInt32LE(sampleRate * 2, 28);
  wav.writeUInt16LE(2, 32);
  wav.writeUInt16LE(16, 34);
  wav.write("data", 36);
  wav.writeUInt32LE(dataBytes, 40);
  return wav;
}

async function playWithFreshLink(page: Page) {
  const xml = await readFile(path.resolve("e2e/fixtures/basic-one-part.xml"));
  const wav = silentWav();
  const now = Math.floor(Date.now() / 1000);
  const renewAt = now + 60;
  const expiresAt = [now - 10, renewAt];
  const apiOrigin = process.env.VITE_API_BASE ?? "http://127.0.0.1:8000";
  const autoplayErrors: string[] = [];
  const audioRequests = new Map<number, number>();
  let progressRequests = 0;

  page.on("console", (message) => {
    if (message.type() === "error" && message.text().includes("Recovered audio autoplay failed")) {
      autoplayErrors.push(message.text());
    }
  });
  await page.route(`${apiOrigin}/**`, async (route) => {
    const url = new URL(route.request().url());
    const json = (body: unknown) => route.fulfill({ json: body });
    if (route.request().method() === "OPTIONS") return route.fulfill({ status: 204 });
    if (url.pathname === "/credits") return json({ balance: 100, reserved: 0, available: 100, is_expired: false, overdrafted: false });
    if (url.pathname === "/readyz") return json({ ready: true, status: "ready" });
    if (url.pathname === "/maintenance/status") return json({ enabled: false, allowed: true });
    if (url.pathname === "/api/voicebanks") return json({ voicebanks: [{ id: "test", name: "Test Voice" }] });
    if (url.pathname === "/sessions") return json({ session_id: sessionId });
    if (url.pathname.endsWith("/solfege-settings")) return json({ system: "movable_do", mode: "major", revision: 1 });
    if (url.pathname.endsWith("/upload")) {
      return json({ session_id: sessionId, song: uploadedSong(sessionId, "score"), score_id: "score", parsed: true });
    }
    if (url.pathname.endsWith("/score")) return route.fulfill({ contentType: "application/xml", body: xml });
    if (url.pathname.endsWith("/chat")) {
      return json({
        type: "chat_progress",
        message: "Preparing take",
        job_id: "take",
        progress_url: `/sessions/${sessionId}/progress?job_id=take`,
      });
    }
    if (url.pathname.endsWith("/progress")) {
      const generation = progressRequests++;
      const exp = expiresAt[generation] ?? renewAt + 3600;
      const token = `${Buffer.from(JSON.stringify({ exp })).toString("base64url")}.test-signature`;
      return json({
        status: "done",
        job_id: "take",
        score_id: "score",
        score_version_no: 1,
        audio_url: `/sessions/${sessionId}/audio?file=take.wav&generation=${generation}&playback_token=${token}`,
        audio_track: { key: "id:solo", label: "Solo", part_id: "solo", part_index: 0 },
        actual_duration_seconds: duration,
      });
    }
    if (url.pathname.endsWith("/audio")) {
      const generation = Number(url.searchParams.get("generation"));
      audioRequests.set(generation, (audioRequests.get(generation) ?? 0) + 1);
      if (generation === 0) return route.fulfill({ status: 401 });
      const headers = { "Accept-Ranges": "bytes", "Cache-Control": "no-store" };
      const range = /^bytes=(\d+)-(\d*)$/.exec(route.request().headers().range ?? "");
      if (!range) return route.fulfill({ contentType: "audio/wav", body: wav, headers });
      const start = Number(range[1]);
      const end = range[2] ? Math.min(Number(range[2]), wav.length - 1) : wav.length - 1;
      if (start > end) {
        return route.fulfill({
          status: 416,
          headers: { ...headers, "Content-Range": `bytes */${wav.length}` },
        });
      }
      return route.fulfill({
        status: 206,
        contentType: "audio/wav",
        body: wav.subarray(start, end + 1),
        headers: { ...headers, "Content-Range": `bytes ${start}-${end}/${wav.length}` },
      });
    }
    return json({});
  });

  await signInAsE2EUser(page, "chat-audio-token-expiry");
  await page.addStyleTag({ content: ".announcement-overlay { display: none !important; }" });
  const declineCookies = page.getByRole("button", { name: "Decline" });
  await declineCookies.waitFor({ state: "visible", timeout: 5_000 }).catch(() => undefined);
  if (await declineCookies.isVisible()) await declineCookies.click();
  await page.getByTestId("score-upload-input").setInputFiles({
    name: "score.xml",
    mimeType: "application/xml",
    buffer: xml,
  });
  await expect(page.getByTestId("score-preview-surface").locator("svg")).toBeVisible();
  await page.getByTestId("chat-input").fill("Sing the solo line");
  await page.getByTestId("send-message").click();

  const audio = page.getByTestId("synthesis-audio");
  const recover = page.getByTestId("synthesis-audio-recover");
  await expect(recover).toBeVisible();
  await expect(audio).not.toHaveAttribute("src");
  await recover.click();
  await expect(audio).toHaveAttribute("src", /[?&]generation=1&/);
  await expect(audio).toBeVisible();
  await expect.poll(() => audio.evaluate((element: HTMLAudioElement) => element.paused)).toBe(false);
  await expect.poll(() => audio.evaluate((element: HTMLAudioElement) => element.currentTime)).toBeGreaterThan(1);
  expect(progressRequests).toBe(2);
  expect(audioRequests.get(1)).toBeGreaterThan(0);

  return {
    audio,
    recover,
    autoplayErrors,
    progressRequests: () => progressRequests,
    audioRequests: (generation: number) => audioRequests.get(generation) ?? 0,
    expireLink: () =>
      page.evaluate((exp) => {
        Date.now = () => (exp + 1) * 1_000;
        window.dispatchEvent(new Event("focus"));
      }, renewAt),
  };
}

for (const eventType of ["waiting", "stalled"]) {
  test(`refreshes and resumes when stale chat audio dispatches ${eventType}`, async ({ page }) => {
    const player = await playWithFreshLink(page);
    const { audio } = player;
    const originalProgress = player.progressRequests();
    await player.expireLink();
    await expect(audio).toBeVisible();
    expect(await audio.evaluate((element: HTMLAudioElement) => element.paused)).toBe(false);
    expect(player.progressRequests()).toBe(originalProgress);

    const resumeAt = await audio.evaluate((element: HTMLAudioElement, type) => {
      const before = element.currentTime;
      element.dispatchEvent(new Event(type));
      return before;
    }, eventType);

    await expect.poll(player.progressRequests, { timeout: 5_000 }).toBe(originalProgress + 1);
    await expect(audio).toHaveAttribute("src", /[?&]generation=2&/);
    await expect.poll(() => audio.evaluate((element: HTMLAudioElement) => element.paused)).toBe(false);
    await expect.poll(() => audio.evaluate((element: HTMLAudioElement) => element.currentTime))
      .toBeGreaterThan(resumeAt - 0.5);
    expect(player.audioRequests(2)).toBeGreaterThan(0);
    expect(player.progressRequests()).toBe(originalProgress + 1);
    expect(player.autoplayErrors).toEqual([]);
  });
}

test("resets the hidden chat audio element when a paused link expires", async ({ page }) => {
  const player = await playWithFreshLink(page);
  const { audio } = player;
  const pausedAt = await audio.evaluate((element: HTMLAudioElement) => {
    element.pause();
    return element.currentTime;
  });
  await expect(audio).toBeVisible();
  await player.expireLink();
  await expect(player.recover).toBeVisible();
  await expect(audio).not.toHaveAttribute("src");
  const oldRequests = player.audioRequests(1);
  const networkState = () => audio.evaluate((element: HTMLAudioElement) => element.networkState);
  const empty = await audio.evaluate(() => HTMLMediaElement.NETWORK_EMPTY);
  await expect.poll(networkState, { timeout: 5_000 }).toBe(empty);
  // Give any pending retry time to reach the mocked audio route.
  await page.waitForTimeout(500);
  expect(player.audioRequests(1)).toBe(oldRequests);

  expect(await audio.evaluate((element: HTMLAudioElement) => element.currentTime)).toBeCloseTo(pausedAt, 1);
  await audio.evaluate((element: HTMLAudioElement) => {
    element.addEventListener("seeked", () => {
      element.dataset.resumedAt = String(element.currentTime);
    }, { once: true });
  });
  await player.recover.click();
  await expect(audio).toHaveAttribute("src", /[?&]generation=2&/);
  await expect.poll(async () => Number(await audio.getAttribute("data-resumed-at")), { timeout: 5_000 })
    .toBeGreaterThan(pausedAt - 0.5);
  await expect.poll(() => audio.evaluate((element: HTMLAudioElement) => element.paused)).toBe(false);
});

test("does not refresh a stale link when seeking inside the buffered audio", async ({ page }) => {
  const player = await playWithFreshLink(page);
  const { audio } = player;
  const originalProgress = player.progressRequests();
  await expect.poll(() => audio.evaluate((element: HTMLAudioElement) =>
    element.buffered.length ? element.buffered.end(0) - element.buffered.start(0) : 0
  )).toBeGreaterThan(2);
  await player.expireLink();
  const target = await audio.evaluate((element: HTMLAudioElement) => {
    const bufferedTime = element.buffered.start(0) + 1;
    element.currentTime = bufferedTime;
    return bufferedTime;
  });
  await expect.poll(() => audio.evaluate((element: HTMLAudioElement) => element.currentTime))
    .toBeGreaterThan(target + 0.25);
  expect(await audio.evaluate((element: HTMLAudioElement) => element.paused)).toBe(false);
  await expect(audio).toHaveAttribute("src", /[?&]generation=1&/);
  expect(player.progressRequests()).toBe(originalProgress);
});
