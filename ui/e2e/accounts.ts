import { appendFileSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import type { Page } from "@playwright/test";

const AUTH_EMULATOR = "http://127.0.0.1:9099";

/** Signs in, and notes the account so it is deleted when the run ends. */
export async function signInForRun(page: Page, uid: string): Promise<void> {
  const token = await page.evaluate(async (identity) => {
    const firebase = await import("/src/firebase.ts");
    await firebase.signInForE2E(identity, `${identity}@example.test`);
    return firebase.getIdToken();
  }, uid);
  if (!token) throw new Error("E2E Firebase identity token is missing after sign-in.");
  if (process.env.E2E_ACCOUNTS_FILE) appendFileSync(process.env.E2E_ACCOUNTS_FILE, `${uid} ${token}\n`);
}

/**
 * Playwright's global setup. The Auth emulator may be the local stack's own, so what it
 * returns runs after the last test, passed or not, and deletes the accounts of this run only.
 */
export default function setUp(): () => Promise<void> {
  const folder = mkdtempSync(path.join(tmpdir(), "e2e-accounts-"));
  const file = path.join(folder, "accounts.txt");
  writeFileSync(file, "");
  process.env.E2E_ACCOUNTS_FILE = file;
  return async () => {
    const accounts = new Map(
      readFileSync(file, "utf8").split("\n").filter(Boolean).map((line) => line.split(" ") as [string, string]),
    );
    const left: string[] = [];
    for (const [uid, idToken] of accounts) {
      const response = await fetch(
        `${AUTH_EMULATOR}/identitytoolkit.googleapis.com/v1/accounts:delete?key=fake-api-key`,
        { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ idToken }) },
      ).catch(() => null);
      if (!response?.ok) left.push(`${uid} (${response ? await response.text() : "no answer"})`);
    }
    rmSync(folder, { recursive: true });
    if (left.length) console.warn(`Test accounts left in the Auth emulator: ${left.join(", ")}`);
  };
}
