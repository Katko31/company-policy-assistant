import { POLL_INTERVAL_MS } from "../../src/hooks/useDocuments";
import { aDocument, aList, expect, fail, reply, test, unreachable } from "./fixtures";

const NOTHING_READY = "No document is ready yet";

test("an empty list invites an upload and warns that nothing can be cited", async ({
  page,
  api,
}) => {
  await api.documents(() => aList([]));

  await page.goto("/");

  await expect(page.getByText("No documents yet")).toBeVisible();
  await expect(page.getByText(NOTHING_READY)).toBeVisible();
});

test("a document is followed from queued to ready, and polling then stops", async ({
  page,
  api,
}) => {
  // The page polls on a timer; the fake clock moves it without waiting.
  await page.clock.install();
  const document = aDocument({ filename: "travel.pdf" });
  const states = ["pending", "processing", "ready"] as const;
  await api.documents((_, call) => {
    const status = states[Math.min(call, states.length) - 1] ?? "ready";
    return aList([{ ...document, status, chunk_count: status === "ready" ? 12 : 0 }]);
  });

  await page.goto("/");
  const row = page.getByRole("row", { name: /travel\.pdf/ });

  await expect(row).toContainText("Queued");
  await page.clock.runFor(POLL_INTERVAL_MS);
  await expect(row).toContainText("Processing");
  await page.clock.runFor(POLL_INTERVAL_MS);
  await expect(row).toContainText("Ready");
  await expect(row).toContainText("12");
  await expect(page.getByText(NOTHING_READY)).toBeHidden();

  // Settled: further ticks pass without another request. Proving an absence
  // needs real time after each tick: a fired timer's request is answered
  // asynchronously, and only then would a still-running loop schedule the
  // next one. Without the pause, a loop that never stops still counted 3.
  for (let tick = 0; tick < 3; tick += 1) {
    await page.clock.runFor(POLL_INTERVAL_MS);
    await page.waitForTimeout(150);
  }
  expect(api.listCalls).toBe(3);
});

test("a failed document says why", async ({ page, api }) => {
  await api.documents(() =>
    aList([
      aDocument({
        filename: "broken.csv",
        status: "failed",
        chunk_count: 0,
        failure_reason: "The CSV has no usable rows.",
      }),
    ]),
  );

  await page.goto("/");

  const row = page.getByRole("row", { name: /broken\.csv/ });
  await expect(row).toContainText("Failed");
  await expect(row).toContainText("The CSV has no usable rows.");
});

test("a list error shows the service's message and code, and Retry recovers", async ({
  page,
  api,
}) => {
  await api.documents((_, call) =>
    call === 1
      ? fail(503, "queue_unavailable", "The processing queue is unavailable.")
      : aList([aDocument({ filename: "back.txt" })]),
  );

  await page.goto("/");
  const alert = page.getByRole("alert");
  await expect(alert).toContainText("The processing queue is unavailable.");
  await expect(alert).toContainText("queue_unavailable");

  await alert.getByRole("button", { name: "Retry" }).click();

  await expect(page.getByRole("row", { name: /back\.txt/ })).toBeVisible();
  await expect(page.getByRole("alert")).toBeHidden();
});

test("an unreachable API is reported as such, not as an empty list", async ({ page, api }) => {
  await api.documents(() => unreachable);

  await page.goto("/");

  await expect(page.getByRole("alert")).toContainText("could not be reached");
  await expect(page.getByText("No documents yet")).toBeHidden();
});

test("a malformed success is an error with a retry, and the chat keeps working", async ({
  page,
  api,
}) => {
  await api.documents(() => reply(200, {}));

  await page.goto("/");

  const alert = page.getByRole("alert");
  await expect(alert).toContainText("unexpected format");
  await expect(alert).toContainText("unexpected_response");
  await expect(page.getByLabel("Question")).toBeEditable();
});

test("past the first page, 'nothing ready' is not claimed", async ({ page, api }) => {
  // The ready document is number 101 and not on the page.
  const shown = Array.from({ length: 100 }, () => aDocument({ status: "failed" }));
  await api.documents(() => aList(shown, 101));

  await page.goto("/");

  await expect(page.getByText("Showing the newest 100 of 101")).toBeVisible();
  await expect(page.getByText(NOTHING_READY)).toBeHidden();
});
