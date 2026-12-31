import { expect, type Page } from "@playwright/test";
import { signInForRun } from "./accounts";

/** What the browser stores once every tip of the Sing All tour has been seen. */
export const ALL_TIPS_SEEN = JSON.stringify([
  "my-songs", "share-song", "sing-all", "sing-all-customise", "sing-all-action", "sing-all-zip", "reverb",
]);

export async function signInAsE2EUser(
  page: Page,
  testId: string,
  { featureTour = false }: { featureTour?: boolean } = {},
): Promise<void> {
  if (!featureTour) {
    // The one-time feature tour covers controls that other tests click.
    await page.addInitScript((seen) => {
      localStorage.setItem("sightsinger.feature-tour-done", "true");
      localStorage.setItem("sightsinger.sing-all-tour-done", seen);
    }, ALL_TIPS_SEEN);
  }
  await page.goto("/app");
  await signInForRun(page, `e2e-${testId.replace(/[^a-z0-9-]/gi, "-")}`);
  await page.evaluate(async () => {
    const firebase = await import("/src/firebase.ts");
    const token = await firebase.getIdToken();
    const response = await fetch("http://127.0.0.1:8000/credits", {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (!response.ok) throw new Error(`Unable to seed E2E credits: ${response.status}`);
  });
  await page.reload();
  await expect(page.getByRole("heading", { name: "Studio Chat" })).toBeVisible();
}

export async function firebaseIdToken(page: Page): Promise<string> {
  return page.evaluate(async () => {
    const firebase = await import("/src/firebase.ts");
    const token = await firebase.getIdToken();
    if (!token) throw new Error("E2E Firebase identity token is missing.");
    return token;
  });
}
