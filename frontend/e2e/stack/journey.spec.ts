// The whole service, as a user meets it: upload a document, wait for the
// worker to index it, ask a question it answers, see the citation.
//
// Runs against containers started by `make e2e` with the fake provider: its
// embeddings are lexical, so a question sharing rare words with the document
// retrieves it, and its model answers with the passage it found. Every run
// uses a fresh made-up word, so a document left by an earlier run (the stack
// database is not wiped) can never be the one retrieved.
import { expect, test } from "@playwright/test";

// Ingestion is asynchronous: queue, worker, extraction, embedding.
const INDEXING_TIMEOUT_MS = 60_000;
// The test as a whole: indexing plus loading, uploading and asking. A step's
// own timeout cannot outlast the test's (30 s by default), so the wait for
// Ready alone would otherwise be cut short.
const JOURNEY_TIMEOUT_MS = INDEXING_TIMEOUT_MS + 30_000;

test("upload a policy, wait until it is ready, and get a cited answer", async ({ page }) => {
  test.setTimeout(JOURNEY_TIMEOUT_MS);
  const word = `zorblax${String(Date.now())}`;
  const filename = `${word}-travel.txt`;
  const policy = `Travel policy. Flights to Quuxville under the ${word} allowance are capped at 777 euros.`;

  await page.goto("/");
  await page.getByLabel(/PDF, TXT or CSV/).setInputFiles({
    name: filename,
    mimeType: "text/plain",
    buffer: Buffer.from(policy),
  });
  await page.getByRole("button", { name: "Upload" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Accepted" })).toContainText(filename);

  const row = page.getByRole("row", { name: new RegExp(filename) });
  await expect(row).toContainText("Ready", { timeout: INDEXING_TIMEOUT_MS });

  await page
    .getByLabel("Question")
    .fill(`What is the cap for flights to Quuxville under the ${word} allowance?`);
  await page.getByRole("button", { name: "Ask" }).click();

  const turn = page.getByRole("listitem").filter({ hasText: "What is the cap" });
  await expect(turn).toContainText("777 euros");
  await expect(turn.getByText(/^Sources/)).toBeVisible();
  await expect(turn).toContainText(filename);
  await expect(page.getByText("The documents do not cover this question")).toBeHidden();
});
