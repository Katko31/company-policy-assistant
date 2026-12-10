import { aList, aSource, anAnswer, expect, fail, test } from "./fixtures";

test.beforeEach(async ({ api }) => {
  await api.documents(() => aList([]));
});

test("an answer is shown with the passages it relies on", async ({ page, api }) => {
  await api.chat(() =>
    anAnswer({
      answer: "Hotels in Paris are capped at €250 per night [chunk-1].",
      sources: [aSource({ document: "travel-policy.pdf", page: 4, context_ref: "chunk-1" })],
    }),
  );

  await page.goto("/");
  await page.getByLabel("Question").fill("Can I book a €240 hotel in Paris?");
  await page.getByRole("button", { name: "Ask" }).click();

  const turn = page.getByRole("listitem").filter({ hasText: "Can I book a €240 hotel in Paris?" });
  await expect(turn).toContainText("capped at €250 per night");
  await expect(turn.getByText("Sources (1)")).toBeVisible();
  await expect(turn).toContainText("[chunk-1] travel-policy.pdf, page 4");
  expect(api.chatRequests).toEqual([
    { question: "Can I book a €240 hotel in Paris?", conversation_id: null },
  ]);
});

test("an uncovered question says so instead of looking like an answer", async ({ page, api }) => {
  await api.chat(() =>
    anAnswer({
      answer: "The provided policy documents do not contain enough information.",
      sources: [],
      sufficient_context: false,
    }),
  );

  await page.goto("/");
  await page.getByLabel("Question").fill("What is the parking policy?");
  await page.getByRole("button", { name: "Ask" }).click();

  await expect(page.getByText("The documents do not cover this question")).toBeVisible();
  await expect(page.getByText(/^Sources/)).toBeHidden();
});

test("follow-up questions join the conversation until a new one is started", async ({
  page,
  api,
}) => {
  const conversation = "00000000-0000-4000-8000-0000000000c1";
  await api.chat(() => anAnswer({ conversation_id: conversation }));
  const question = page.getByLabel("Question");

  await page.goto("/");
  // Enter sends; Shift+Enter would start a new line instead.
  await question.fill("First question?");
  await question.press("Enter");
  // The answer, not the input: the input stays editable while a question is
  // pending, and Enter is ignored until it settles.
  await expect(page.getByRole("listitem").filter({ hasText: "First question?" })).toContainText(
    "capped",
  );
  await question.fill("Second question?");
  await question.press("Enter");
  await expect(page.getByRole("listitem").filter({ hasText: "Second question?" })).toContainText(
    "capped",
  );

  await expect(page.getByRole("button", { name: "New conversation" })).toBeEnabled();
  await page.getByRole("button", { name: "New conversation" }).click();
  await expect(page.getByText("First question?")).toBeHidden();
  await question.fill("Third question?");
  await question.press("Enter");
  await expect(page.getByText("Third question?")).toBeVisible();

  await expect.poll(() => api.chatRequests.length).toBe(3);
  expect(api.chatRequests.map((request) => request.conversation_id)).toEqual([
    null,
    conversation,
    null,
  ]);
});

test("Shift+Enter adds a line instead of sending", async ({ page, api }) => {
  await api.chat(() => anAnswer());
  const question = page.getByLabel("Question");

  await page.goto("/");
  await question.fill("Line one");
  await question.press("Shift+Enter");
  await question.pressSequentially("line two");

  await expect(question).toHaveValue("Line one\nline two");
  expect(api.chatRequests).toEqual([]);
});

for (const [status, code, message] of [
  [422, "guardrail_violation", "The question looks like an attempt to change the instructions."],
  [502, "llm_error", "The language model is unavailable."],
  [504, "llm_timeout", "The language model did not respond in time."],
] as const) {
  test(`a ${String(status)} is shown with its message and code`, async ({ page, api }) => {
    await api.chat(() => fail(status, code, message));

    await page.goto("/");
    await page.getByLabel("Question").fill("Can I book a €240 hotel in Paris?");
    await page.getByRole("button", { name: "Ask" }).click();

    const alert = page.getByRole("alert");
    await expect(alert).toContainText(message);
    await expect(alert).toContainText(code);
    // The form is usable again: a failure must not leave the chat waiting.
    await expect(page.getByLabel("Question")).toBeEditable();
  });
}

test("an answer containing markup is shown as text, never run", async ({ page, api }) => {
  // The answer is model output, and a document can steer it: it is untrusted.
  const markup = `<img src="x" onerror="window.__injected = true">`;
  await api.chat(() => anAnswer({ answer: `See ${markup}` }));

  await page.goto("/");
  await page.getByLabel("Question").fill("Anything?");
  await page.getByRole("button", { name: "Ask" }).click();

  await expect(page.getByText(markup)).toBeVisible();
  await expect(page.locator(".turn img")).toHaveCount(0);
  expect(await page.evaluate(() => "__injected" in window)).toBe(false);
});
