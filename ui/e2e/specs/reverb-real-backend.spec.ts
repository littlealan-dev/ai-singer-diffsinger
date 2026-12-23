import { expect, test, type Page } from "@playwright/test";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { signInAsE2EUser } from "../auth";
import { getE2EState } from "../support";

// A room against the real local backend: a real take, the room saved with the
// Song, back after a reload, and heard on the public Share page.
const fixture = path.resolve(import.meta.dirname, "..", "fixtures", "basic-one-part.xml");

async function send(page: Page, message: string) {
  await expect(page.getByTestId("chat-input")).toBeEnabled({ timeout: 60_000 });
  await page.getByTestId("chat-input").fill(message);
  await page.getByTestId("send-message").click();
}

test("a room chosen for a real take is saved, survives a reload and reaches the Share page", async ({
  page, request, browser, baseURL,
}) => {
  test.setTimeout(700_000);
  await page.addInitScript(() => {
    document.addEventListener("DOMContentLoaded", () => {
      const style = document.createElement("style");
      style.textContent = ".announcement-overlay { display: none !important; }";
      document.head.append(style);
    });
  });
  await signInAsE2EUser(page, `reverb-real-${Date.now()}`);
  const cookies = page.getByRole("button", { name: "Decline" });
  await cookies.waitFor({ state: "visible", timeout: 3_000 }).catch(() => undefined);
  if (await cookies.isVisible()) await cookies.click();
  await page.getByTestId("score-upload-input").setInputFiles({
    name: "Room Hymn.xml", mimeType: "application/xml", buffer: await readFile(fixture),
  });
  await expect(page).toHaveURL(/\/app\/song\/[0-9a-f]{32}$/, { timeout: 60_000 });
  const songId = page.url().split("/").pop()!;
  await send(page, "[e2e:basic] prepare this fixture");
  await expect(page.getByTestId("chat-stream")).toContainText("ready to quote", { timeout: 60_000 });
  await send(page, "[e2e:confirm] Start the quoted synthesis.");
  await expect(page.locator(".score-track-row.vocal-track")).toHaveCount(1, { timeout: 540_000 });

  const control = page.getByTestId("reverb-control");
  const trigger = control.locator("button[aria-haspopup='listbox']");
  const savedRoom = async () => {
    const state = (await getE2EState(page, request, songId)) as { player?: { reverb?: unknown } };
    return state.player?.reverb;
  };
  await expect(trigger).toContainText("Off");
  await trigger.click();
  await control.getByRole("option", { name: "Church", exact: true }).click();
  await expect.poll(savedRoom).toEqual({ space: "church", amountPercent: 30, presetVersion: "v1" });
  await page.reload();
  await expect(trigger).toContainText("Church", { timeout: 30_000 });

  await page.getByTestId("share-song").click();
  await page.getByRole("dialog", { name: "Before you share" }).getByRole("button", { name: "Share" }).click();
  const link = page.getByRole("dialog", { name: "Share this song" }).getByRole("textbox", { name: "Share link" });
  await expect(link).toHaveValue(/\/s\/[A-Za-z0-9_-]{22}$/);
  const viewer = await (await browser.newContext({ baseURL })).newPage();
  const room = viewer.waitForResponse((response) => response.url().includes("/reverb/v1/church-"));
  await viewer.goto(await link.inputValue());
  await viewer.getByRole("button", { name: "Play", exact: true }).click();
  expect((await room).status()).toBe(200);
  await expect(viewer.getByRole("button", { name: "Pause", exact: true })).toBeVisible({ timeout: 30_000 });
  await expect(viewer.getByTestId("reverb-control")).toHaveCount(0);
  await viewer.context().close();
});
