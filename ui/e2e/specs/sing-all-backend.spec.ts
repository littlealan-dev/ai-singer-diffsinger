import { expect, test, type APIRequestContext, type Page } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { firebaseIdToken, signInAsE2EUser } from "../auth";

// Sing All against the real backend and workers, with the regression LLM.
// Run through e2e/run.mjs; the mocked card tests are in sing-all.spec.ts.

const API_BASE = "http://127.0.0.1:8000";
const FIRESTORE = "http://127.0.0.1:8080/v1/projects/demo-sightsinger-e2e/databases/(default)/documents";
const fixtures = path.resolve(import.meta.dirname, "..", "fixtures");

// A retry would reuse the user, whose Sing All may still be running.
test.describe.configure({ mode: "serial", retries: 0 });

const card = (page: Page) => page.getByTestId("sing-all-card");

async function signIn(page: Page, testId: string) {
  await signInAsE2EUser(page, testId);
  await expect(page.getByRole("heading", { name: "Studio Chat" })).toBeVisible();
  const declineCookies = page.getByRole("button", { name: "Decline" });
  if (await declineCookies.isVisible()) await declineCookies.click({ force: true });
  const releaseNotes = page.getByRole("button", { name: "Awesome, let's go!" });
  await releaseNotes.waitFor({ state: "visible", timeout: 2_000 }).catch(() => undefined);
  if (await releaseNotes.isVisible()) await releaseNotes.click({ force: true });
}

// Seed the emulator's paid entitlement once onboarding has fetched its test credits.
async function moveToAPaidPlan(page: Page) {
  // The auth emulator gives the user its own uid; read it from the ID token.
  const token = await firebaseIdToken(page);
  const uid: string = JSON.parse(Buffer.from(token.split(".")[1], "base64url").toString()).user_id;
  const response = await fetch(
    `${FIRESTORE}/users/${uid}?updateMask.fieldPaths=billing`,
    {
      method: "PATCH",
      headers: { Authorization: "Bearer owner", "Content-Type": "application/json" },
      body: JSON.stringify({
        fields: { billing: { mapValue: { fields: {
          activePlanKey: { stringValue: "solo_monthly" },
          family: { stringValue: "solo" },
          billingInterval: { stringValue: "month" },
          stripeSubscriptionStatus: { stringValue: "active" },
        } } } },
      }),
    },
  );
  expect(response.ok, await response.text()).toBeTruthy();
}

/** The ended email's outbox document, or null; it is server-only, so read it as the emulator owner. */
async function outboxDocument(jobId: string, status: string): Promise<Record<string, any> | null> {
  const response = await fetch(`${FIRESTORE}/mailOutbox/${jobId}-${status}`,
    { headers: { Authorization: "Bearer owner" } });
  if (response.status === 404) return null;
  const text = await response.text();
  expect(response.ok, text).toBeTruthy();
  return JSON.parse(text).fields;
}

async function uploadFixture(page: Page, filename: string): Promise<string> {
  const upload = page.waitForResponse(
    (response) => new URL(response.url()).pathname.endsWith("/upload") && response.request().method() === "POST",
  );
  await page.getByTestId("score-upload-input").setInputFiles(path.join(fixtures, filename));
  const response = await upload;
  expect(response.ok()).toBeTruthy();
  const match = new URL(response.url()).pathname.match(/^\/sessions\/([^/]+)\/upload$/);
  expect(match?.[1]).toBeTruthy();
  await expect(page.getByTestId("score-preview-surface").locator("svg").first()).toBeVisible();
  await expect(page.getByTestId("chat-input")).toBeEnabled();
  return match![1];
}

async function api(page: Page, request: APIRequestContext, pathname: string) {
  const token = await firebaseIdToken(page);
  const response = await request.get(`${API_BASE}${pathname}`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  expect(response.ok(), `${pathname}: ${response.status()} ${await response.text()}`).toBeTruthy();
  return response.json();
}

test("Sing All runs from the chat button to its receipt, with every response in the contract's shape", async (
  { page, request },
) => {
  await signIn(page, "sing-all-backend-run");
  const songId = await uploadFixture(page, "sing-all-two-voices-piano.xml");
  await moveToAPaidPlan(page);

  // The button's chat message: the regression LLM answers with open_sing_all.
  const chat = page.waitForResponse((response) => new URL(response.url()).pathname.endsWith("/chat"));
  const firstQuote = page.waitForResponse((response) => new URL(response.url()).pathname === "/sing-all/quote");
  await page.getByTestId("sing-all-button").click();
  const chatBody = await (await chat).json();
  expect(chatBody).toMatchObject({ type: "chat_text", singAll: { language: "en", solfegeOnly: false } });

  const quoteResponse = await firstQuote;
  expect(quoteResponse.status(), await quoteResponse.text()).toBe(200);
  const quote = await quoteResponse.json();
  expect(quote).toMatchObject({ blocked: null, options: { language: "en", mode: "lyrics" } });
  for (const field of ["quoteId", "rows", "voices", "lines", "total", "balance", "notes", "style", "choicesHash"]) {
    expect(quote, field).toHaveProperty(field);
  }
  for (const field of ["languages", "solfegeOnly", "verse", "verses", "repeats", "repeatsAvailable"]) {
    expect(quote.options, field).toHaveProperty(field);
  }
  // Sing All makes no mixes: Download zip makes and charges them (SIG-238).
  expect(quote.options).not.toHaveProperty("mixes");
  expect(quote.options).not.toHaveProperty("mixFiles");
  expect(quote.lines.map((line: { kind: string }) => line.kind)).not.toContain("mixes");
  expect(quote.rows.map((row: { name: string }) => row.name)).toEqual(["Soprano", "Alto"]);
  expect(quote.rows.every((row: { include: boolean }) => row.include)).toBe(true);
  expect(quote.lines.map((line: { kind: string }) => line.kind)).toContain("total");
  expect(quote.voices.length).toBeGreaterThan(0);

  await expect(card(page)).toContainText("2 vocal parts · English");
  const singIt = page.getByTestId("sing-all-sing-it");
  await expect(singIt).toHaveText(`Sing it · ${quote.total} cr`);

  // Customise → a style note → Apply makes the style call and a new quote.
  await card(page).getByRole("button", { name: /Customise/ }).click();
  await card(page).getByRole("textbox", { name: "Style notes" }).fill("Warm and soft");
  const styledQuote = page.waitForResponse((response) => new URL(response.url()).pathname === "/sing-all/quote");
  await card(page).getByRole("button", { name: "Apply" }).click();
  const styled = await (await styledQuote).json();
  expect(styled.style.note).toBe("Warm and soft");
  expect(Object.keys(styled.style.controls).sort()).toEqual(
    styled.rows.map((row: { rowId: string }) => row.rowId).sort(),
  );
  await expect(card(page)).toContainText("English · Warm and soft");
  await expect(card(page).getByRole("table", { name: "Parts & voices" }).getByRole("columnheader", { name: "Style" })).toBeVisible();

  // Give the live player a known rebalanced level so the slider assertions
  // do not depend on the waveform produced by the test voicebank.
  const playerReads: Array<{ source_job_id: string; key: string; volume: number }[]> = [];
  await page.route(`**/songs/${songId}/player`, async (route) => {
    const response = await route.fetch();
    if (!response.ok()) return route.fulfill({ response });
    const player = await response.json();
    player.vocals = player.vocals.map((vocal: { key: string }, index: number) => ({
      ...vocal, volume: index === 0 ? 0.41 : 0.72,
    }));
    playerReads.push(player.vocals);
    await route.fulfill({ response, json: player });
  });

  // Show a 3-credit quote in both places, then let the backend reject the
  // stale manifest. Only the next click can start or reuse the export.
  const displayedManifest = "0".repeat(64);
  let showStalePrice = true;
  let posts = 0;
  let releaseStart: () => void = () => {};
  const startGate = new Promise<void>((resolve) => { releaseStart = resolve; });
  const zipApi = `**/songs/${songId}/zip`;
  const interceptZip = async (route: import("@playwright/test").Route) => {
    if (route.request().method() === "POST") {
      posts += 1;
      showStalePrice = false;
      if (posts === 2) await startGate;
      return route.continue();
    }
    if (showStalePrice) {
      const response = await route.fetch();
      const quote = await response.json();
      const json = quote.state === "blocked" ? quote : {
        ...quote, state: "quote", blocked: null, manifest_hash: displayedManifest,
        credits: 3, mixes_to_make: 3, error: null,
      };
      return route.fulfill({ response, json });
    }
    return route.continue();
  };
  await page.route(zipApi, interceptZip);

  // Sing it answers the job's Progress.
  const started = page.waitForResponse(
    (response) => new URL(response.url()).pathname === "/sing-all/jobs" && response.request().method() === "POST",
  );
  await singIt.click();
  const startedResponse = await started;
  expect(startedResponse.status(), await startedResponse.text()).toBe(200);
  const progress = await startedResponse.json();
  expect(progress).toMatchObject({ songId, status: "running", cancelRequested: false });
  for (const field of ["jobId", "title", "stage", "endReason", "choices", "counts", "rows", "credits",
    "receipt", "notes", "elapsedS", "remainingS", "render", "createdAt", "endedAt"]) {
    expect(progress, field).toHaveProperty(field);
  }
  const jobId: string = progress.jobId;
  expect(progress.emailOnEnd).toBe(true);
  expect(progress).not.toHaveProperty("notifyEmail");
  await expect(card(page)).toContainText("You can close this page. We'll email you when it's done.");
  await expect(page.getByTestId("sing-all-pill")).toContainText("Sing All");

  const active = await api(page, request, "/sing-all/active");
  expect(active.job === null || active.job.jobId === jobId).toBe(true);

  // Two real takes on the synthesis worker.
  await expect(card(page)).toContainText("Done: every part is sung", { timeout: 540_000 });
  await expect(page.getByTestId("sing-all-pill")).toHaveCount(0);
  await expect(card(page).locator(".sing-all-receipt")).toBeVisible();

  const ended = await api(page, request, `/sing-all/jobs/${jobId}`);
  expect(ended).toMatchObject({
    jobId, songId, status: "completed", stage: "done", endReason: null,
    counts: { takes: { done: 2, failed: 0, total: 2 } },
    credits: { reserved: 0, charged: styled.total, refunded: 0 },
    remainingS: null,
  });
  expect(ended.receipt.length).toBeGreaterThan(0);
  expect(ended.rows.map((row: { takes: { status: string }[] }) => row.takes.map((take) => take.status)))
    .toEqual([["done"], ["done"]]);
  // A new job made no mixes and charged none (SIG-238 §5.4).
  expect(ended.choices.mixes).toBe("none");
  expect(ended.package).toEqual({ state: "done", mixes: { done: 0, total: 0 } });
  expect(ended.receipt.map((row: { type: string }) => row.type)).not.toContain("mixes");
  await expect(card(page)).not.toContainText("Mixing");

  await expect.poll(() => playerReads.some((vocals) => vocals.length === 2)).toBe(true);
  const twoVocals = playerReads.find((vocals) => vocals.length === 2)!;
  const firstVocal = page.getByTestId(`score-vocal-track-${twoVocals[0].key}`);
  const secondVocal = page.getByTestId(`score-vocal-track-${twoVocals[1].key}`);
  const firstSlider = firstVocal.getByRole("slider");
  await expect(firstSlider).toHaveValue("0.41");
  await expect(secondVocal.getByRole("slider")).toHaveValue("0.72");

  const mixSave = () => page.waitForResponse((response) =>
    new URL(response.url()).pathname === `/songs/${songId}/player/mix` && response.request().method() === "PUT");
  const moved = mixSave();
  await firstSlider.focus();
  await firstSlider.press("ArrowRight");
  const movedResponse = await moved;
  expect(movedResponse.ok()).toBe(true);
  const movedVocals = movedResponse.request().postDataJSON().vocals;
  expect(movedVocals.find((vocal: { key: string }) => vocal.key === twoVocals[0].key).volume).toBeCloseTo(0.42);
  expect(movedVocals.find((vocal: { key: string }) => vocal.key === twoVocals[1].key)).not.toHaveProperty("volume");
  const saved = await api(page, request, `/songs/${songId}/player`);
  expect(saved.vocals.find((vocal: { key: string }) => vocal.key === twoVocals[0].key).volume).toBeCloseTo(0.42);
  const muted = mixSave();
  await secondVocal.getByTitle("Mute track").click();
  const mutedResponse = await muted;
  expect(mutedResponse.ok()).toBe(true);
  const mutedVocals = mutedResponse.request().postDataJSON().vocals;
  expect(mutedVocals.every((vocal: { volume?: number }) => vocal.volume === undefined)).toBe(true);
  expect(mutedVocals.find((vocal: { key: string }) => vocal.key === twoVocals[1].key).muted).toBe(true);

  // The first Download zip after a Sing All makes its mixes. A rename first checks the
  // stale-quote path; the download then exercises the real worker and polling.
  const rename = await request.patch(`${API_BASE}/songs/${songId}`, {
    headers: { Authorization: `Bearer ${await firebaseIdToken(page)}` },
    data: { title: "Song ZIP practice" },
  });
  expect(rename.ok()).toBe(true);

  const barButton = page.locator(".score-zoom-group").getByTestId("sing-all-download");
  const cardButton = card(page).getByTestId("sing-all-download");
  await expect(barButton).toHaveText("Download Zip (3 cr)");
  await expect(cardButton).toHaveText("Download Zip (3 cr)");
  const postResponse = () => page.waitForResponse((response) =>
    new URL(response.url()).pathname === `/songs/${songId}/zip` && response.request().method() === "POST");
  const changed = postResponse();
  await cardButton.click({ timeout: 15_000 });
  const changedResponse = await changed;
  expect(changedResponse.request().postDataJSON()).toEqual({ manifest_hash: displayedManifest, credits: 3 });
  expect(changedResponse.status()).toBe(409);
  const changedQuote = (await changedResponse.json()).quote;
  expect(changedQuote.state).toBe("quote");
  // Sing All made no mixes, so the zip makes them all: the piano sounds, so a full mix and
  // one part mix per part, one credit each (SIG-238).
  expect(changedQuote).toMatchObject({ mixes_to_make: 3, credits: 3 });
  await expect(card(page)).toContainText("The price changed. Click again to download.");
  await expect(cardButton).toHaveText("Download Zip (3 cr)");
  await expect(barButton).toHaveText("Download Zip (3 cr)");
  expect(posts).toBe(1);

  const downloadResponse = () => page.waitForResponse((response) =>
    new URL(response.url()).pathname.startsWith(`/songs/${songId}/zip/`) &&
    new URL(response.url()).pathname.endsWith("/download"));
  const fileDownload = page.waitForEvent("download");
  const linkResponse = downloadResponse();
  const startedExport = postResponse();
  await barButton.click({ timeout: 15_000 });
  await expect(barButton).toBeDisabled();
  await expect(cardButton).toHaveText("Preparing…");
  await expect(page.getByTestId("score-upload-input")).toBeDisabled();
  releaseStart();
  expect((await startedExport).status()).toBe(202);
  const link = await (await linkResponse).json();
  expect(link.file_name).toMatch(/ - Sing All\.zip$/);
  const zipPath = test.info().outputPath("sing-all.zip");
  await (await fileDownload).saveAs(zipPath);
  const entries = execFileSync("unzip", ["-Z1", zipPath], { encoding: "utf8" }).split("\n").filter(Boolean);
  const root = link.file_name.replace(/\.zip$/, "");
  expect(entries.every((entry) => entry.startsWith(`${root}/`))).toBe(true);
  const top = [...new Set(entries.map((entry) => entry.slice(root.length + 1).split("/")[0]))].sort();
  expect(top).toEqual(["1 Solo vocals", "2 Part-dominant mixes", "3 Full mixes", "4 Instrumentals",
    "5 Voicebank credits", "README.txt"]);
  expect(entries.filter((entry) => entry.includes("/3 Full mixes/"))).toEqual([
    `${root}/3 Full mixes/Full mix (lyrics).mp3`]);
  expect(entries.filter((entry) => entry.includes("/1 Solo vocals/"))).toHaveLength(2);

  await expect(cardButton).toHaveText("Download Zip");
  const cached = postResponse();
  const again = page.waitForEvent("download");
  const againLink = downloadResponse();
  await cardButton.click({ timeout: 15_000 });
  const joined = await cached;
  expect(joined.status()).toBe(200);
  expect(await joined.json()).toMatchObject({ state: "ready", credits: 0, export_id: changedQuote.export_id });
  expect(await (await againLink).json()).toMatchObject({ file_name: link.file_name });
  const reusedPath = await (await again).path();
  expect(await readFile(reusedPath)).toEqual(await readFile(zipPath));
  await page.unroute(zipApi, interceptZip);
  expect((await api(page, request, "/sing-all/active")).job).toBeNull();

  // The Song: two lyrics tracks, the history ids, and no Sing All child among its jobs.
  const workspace = await api(page, request, `/songs/${songId}/workspace`);
  const vocals = workspace.player?.vocals ?? [];
  expect(vocals).toHaveLength(2);
  expect(vocals.every((vocal: { mode?: string }) => vocal.mode === "lyrics")).toBe(true);
  expect((workspace.messages ?? []).filter((message: { singAllJobId?: string }) => message.singAllJobId === jobId))
    .not.toHaveLength(0);
  expect(JSON.stringify(workspace.jobs ?? [])).not.toContain(jobId);

  // A reload shows the ended card again from the Song's history.
  await page.reload({ waitUntil: "domcontentloaded" });
  await expect(card(page)).toContainText("Done: every part is sung");

  // The end queued one email to the signed-in address. The harness sends it to a closed
  // port, so it stays unsent with one failed attempt, for the sweeper to retry.
  const outbox = await outboxDocument(jobId, "completed");
  expect(outbox).not.toBeNull();
  expect(outbox!.to.stringValue).toMatch(/@example\.test$/);
  expect(outbox!.state.stringValue).toBe("pending");
  expect(outbox!.attempts.integerValue).toBe("1");
  expect(outbox!.lastError.stringValue).toBe("transport_error");

  // The email's link opens the Song on the job's card.
  await page.goto(`/jobs/${jobId}`);
  await expect(page).toHaveURL(new RegExp(`/app/song/${songId}$`));
  await expect(page.locator(`[data-sing-all-job="${jobId}"]`).getByTestId("sing-all-card").first())
    .toBeInViewport();
});

test("Stop next to Send ends the run, and every credit is either charged or refunded", async ({ page, request }) => {
  await signIn(page, "sing-all-backend-stop");
  const songId = await uploadFixture(page, "sing-all-two-voices-piano.xml");
  await moveToAPaidPlan(page);

  const firstQuote = page.waitForResponse((response) => new URL(response.url()).pathname === "/sing-all/quote");
  await page.getByTestId("sing-all-button").click();
  const quote = await (await firstQuote).json();
  expect(quote.blocked).toBeNull();
  const started = page.waitForResponse(
    (response) => new URL(response.url()).pathname === "/sing-all/jobs" && response.request().method() === "POST",
  );
  await page.getByTestId("sing-all-sing-it").click();
  const jobId: string = (await (await started).json()).jobId;

  // Stop asks first, then stops the Song's work, Sing All included.
  await page.getByTestId("stop-work").click();
  const confirm = page.locator(".composer-stop-confirm");
  await expect(confirm).toContainText("Stop Sing All?");
  const stopped = page.waitForResponse((response) => new URL(response.url()).pathname === `/sessions/${songId}/stop`);
  await confirm.getByRole("button", { name: "Stop" }).click();
  const stopResponse = await stopped;
  expect(stopResponse.status(), await stopResponse.text()).toBe(200);
  const stop = await stopResponse.json();
  expect(stop.singAll).toMatchObject({ jobId });
  expect(["stopping", "too_late"]).toContain(stop.singAll.result);
  // A Sing All child is never listed as the Song's own work.
  expect(stop.jobs).toEqual([]);

  // How far it got depends on timing: stopped in time, or too late and completed.
  const headline = stop.singAll.result === "stopping" ? "Stopped" : "Done: every part is sung";
  await expect(card(page)).toContainText(headline, { timeout: 300_000 });
  await expect(page.getByTestId("sing-all-pill")).toHaveCount(0);
  await expect(page.getByTestId("stop-work")).toHaveCount(0);

  const ended = await api(page, request, `/sing-all/jobs/${jobId}`);
  expect(ended.status).toBe(stop.singAll.result === "stopping" ? "cancelled" : "completed");
  expect(ended.stage).toBe("done");
  expect(ended.credits.reserved).toBe(0);
  expect(ended.credits.charged + ended.credits.refunded).toBe(quote.total);
  if (ended.status === "cancelled") expect(ended.endReason).toBe("stopped");
  // A stopped job sends no email.
  if (ended.status === "cancelled") {
    for (const status of ["completed", "partial", "failed", "cancelled"]) {
      expect(await outboxDocument(jobId, status), status).toBeNull();
    }
  }
  expect((await api(page, request, "/sing-all/active")).job).toBeNull();
  // The player keeps exactly the takes that were made.
  const workspace = await api(page, request, `/songs/${songId}/workspace`);
  expect(workspace.player?.vocals ?? []).toHaveLength(ended.counts.takes.done);
  // The Sing All button works again.
  await expect(page.getByTestId("sing-all-button")).toBeEnabled();
});
