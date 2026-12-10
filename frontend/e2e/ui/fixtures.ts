// The mocked API for the `ui` suite. Responses are built from the generated
// types, so a mock cannot drift from the real API's shape without failing the
// type check.
import { test as base, expect, type Page, type Request, type Route } from "@playwright/test";

import type {
  ChatRequest,
  ChatResponse,
  DocumentListResponse,
  DocumentSummary,
  ErrorResponse,
  Source,
  UploadAcceptedResponse,
} from "../../src/api/types";

// A response the mock sends instead of a success body: an explicit status, or
// no response at all. Tagged, because a success body can itself have a
// `status` field (an accepted upload's is "pending").
interface Reply {
  kind: "reply";
  status: number;
  body: unknown;
}
interface Abort {
  kind: "abort";
}

type Handler<T> = (
  request: Request,
  call: number,
) => Reply | Abort | T | Promise<Reply | Abort | T>;

export const unreachable: Abort = { kind: "abort" };

export function reply(status: number, body: unknown): Reply {
  return { kind: "reply", status, body };
}

export function errorBody(code: string, message: string): ErrorResponse {
  return { error: { code, message } };
}

export function fail(status: number, code: string, message: string): Reply {
  return reply(status, errorBody(code, message));
}

let sequence = 0;

export function aDocument(overrides: Partial<DocumentSummary> = {}): DocumentSummary {
  sequence += 1;
  return {
    id: `00000000-0000-4000-8000-${String(sequence).padStart(12, "0")}`,
    filename: `policy-${String(sequence)}.txt`,
    content_type: "text/plain",
    status: "ready",
    chunk_count: 3,
    created_at: "2026-12-10T09:30:00Z",
    failure_reason: null,
    ...overrides,
  };
}

export function aList(
  documents: DocumentSummary[],
  total = documents.length,
): DocumentListResponse {
  return { total, documents };
}

export function aSource(overrides: Partial<Source> = {}): Source {
  return {
    document: "travel-policy.pdf",
    chunk_id: "00000000-0000-4000-8000-00000000c001",
    context_ref: "chunk-1",
    page: 2,
    similarity: 0.81,
    ...overrides,
  };
}

export function anAnswer(overrides: Partial<ChatResponse> = {}): ChatResponse {
  return {
    answer: "Hotels in Paris are capped at €250 per night.",
    sources: [aSource()],
    conversation_id: "00000000-0000-4000-8000-0000000000aa",
    request_id: "00000000-0000-4000-8000-0000000000bb",
    sufficient_context: true,
    ...overrides,
  };
}

function isTagged(value: unknown): value is Reply | Abort {
  return typeof value === "object" && value !== null && "kind" in value;
}

async function answer(route: Route, result: unknown, okStatus: number): Promise<void> {
  const response = isTagged(result) ? result : reply(okStatus, result);
  if (response.kind === "abort") {
    // What the browser sees when nothing listens: fetch rejects.
    await route.abort("connectionrefused");
    return;
  }
  await route.fulfill({
    status: response.status,
    contentType: "application/json",
    body: JSON.stringify(response.body),
  });
}

class ApiMock {
  readonly chatRequests: ChatRequest[] = [];
  readonly uploads: string[] = [];
  listCalls = 0;

  private readonly page: Page;

  constructor(page: Page) {
    this.page = page;
  }

  /** Answer GET /api/v1/documents; the handler sees the call number (1-based). */
  async documents(handler: Handler<DocumentListResponse>): Promise<void> {
    await this.page.route("**/api/v1/documents?*", async (route) => {
      this.listCalls += 1;
      await answer(route, await handler(route.request(), this.listCalls), 200);
    });
  }

  async upload(handler: Handler<UploadAcceptedResponse>): Promise<void> {
    await this.page.route("**/api/v1/documents/upload", async (route) => {
      // The multipart body names the file; enough to know what was sent.
      const match = /filename="([^"]+)"/.exec(route.request().postData() ?? "");
      this.uploads.push(match?.[1] ?? "");
      await answer(route, await handler(route.request(), this.uploads.length), 202);
    });
  }

  async chat(handler: Handler<ChatResponse>): Promise<void> {
    await this.page.route("**/api/v1/chat", async (route) => {
      this.chatRequests.push(route.request().postDataJSON() as ChatRequest);
      await answer(route, await handler(route.request(), this.chatRequests.length), 200);
    });
  }
}

export const test = base.extend<{ api: ApiMock }>({
  api: async ({ page }, use) => {
    const unmocked: string[] = [];
    // Registered first, so every specific mock (registered later) wins over
    // it. Whatever reaches it is a call the test did not expect.
    await page.route(/\/(api|health)(\/|$)/, async (route) => {
      unmocked.push(`${route.request().method()} ${new URL(route.request().url()).pathname}`);
      await route.abort("failed");
    });

    await use(new ApiMock(page));

    expect(unmocked, "API calls the test did not mock").toEqual([]);
  },
});

export { expect };
