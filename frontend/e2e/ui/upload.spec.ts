import { aDocument, aList, expect, fail, test } from "./fixtures";

const FILE = { name: "travel.txt", mimeType: "text/plain", buffer: Buffer.from("Hotels: 250") };

test("an accepted upload is confirmed and the list picks it up", async ({ page, api }) => {
  const uploaded = aDocument({ filename: "travel.txt", status: "pending", chunk_count: 0 });
  await api.documents((_, call) => aList(call === 1 ? [] : [uploaded]));
  await api.upload(() => ({
    document_id: uploaded.id,
    filename: "travel.txt",
    status: "pending",
    status_url: `/api/v1/documents/${uploaded.id}`,
  }));

  await page.goto("/");
  await page.getByLabel(/PDF, TXT or CSV/).setInputFiles(FILE);
  await page.getByRole("button", { name: "Upload" }).click();

  await expect(page.getByRole("status").filter({ hasText: "Accepted" })).toContainText(
    "travel.txt",
  );
  await expect(page.getByRole("row", { name: /travel\.txt/ })).toContainText("Queued");
  expect(api.uploads).toEqual(["travel.txt"]);
});

test("a refused upload shows the service's reason", async ({ page, api }) => {
  await api.documents(() => aList([]));
  await api.upload(() =>
    fail(400, "ingestion_error", "Unsupported file type: only PDF, TXT and CSV are accepted."),
  );

  await page.goto("/");
  await page.getByLabel(/PDF, TXT or CSV/).setInputFiles(FILE);
  await page.getByRole("button", { name: "Upload" }).click();

  const alert = page.getByRole("alert");
  await expect(alert).toContainText("Unsupported file type");
  await expect(alert).toContainText("ingestion_error");
});

test("the file input is locked while an upload is in flight", async ({ page, api }) => {
  // Regression: finishing upload A cleared the input and lost a file B
  // chosen in the meantime.
  let release = (): void => undefined;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  await api.documents(() => aList([]));
  await api.upload(async () => {
    await held;
    return {
      document_id: "00000000-0000-4000-8000-000000000999",
      filename: "travel.txt",
      status: "pending",
      status_url: "/api/v1/documents/00000000-0000-4000-8000-000000000999",
    };
  });

  await page.goto("/");
  const input = page.getByLabel(/PDF, TXT or CSV/);
  await input.setInputFiles(FILE);
  await page.getByRole("button", { name: "Upload" }).click();

  await expect(page.getByRole("button", { name: "Uploading…" })).toBeDisabled();
  await expect(input).toBeDisabled();
  release();
  await expect(input).toBeEnabled();
});
