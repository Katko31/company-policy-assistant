// The only module that talks to the API. Components call these functions and
// never `fetch` directly, so error handling lives in one place.
import { type Guard, isChatResponse, isDocumentList, isUploadAccepted } from "./guards";
import type { paths } from "./schema";
import type {
  ChatRequest,
  ChatResponse,
  DocumentListResponse,
  ErrorResponse,
  UploadAcceptedResponse,
} from "./types";

/** A failed call, carrying the service's own code and safe message. */
export class ApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

// Codes for failures that never reached the service's error handler. The
// service's own codes come from ErrorResponse.
const NETWORK_ERROR = "network_error";
const UNEXPECTED_RESPONSE = "unexpected_response";

// Only paths the API declares: a typo, or a route removed from the backend,
// fails the type check after `make api-types`.
type ApiPath = keyof paths;

interface RequestOptions {
  method?: "GET" | "POST";
  query?: Record<string, string | number>;
  json?: unknown;
  form?: FormData;
  signal?: AbortSignal;
}

function isErrorResponse(body: unknown): body is ErrorResponse {
  if (typeof body !== "object" || body === null || !("error" in body)) {
    return false;
  }
  const { error } = body;
  return (
    typeof error === "object" &&
    error !== null &&
    "code" in error &&
    "message" in error &&
    typeof error.code === "string" &&
    typeof error.message === "string"
  );
}

async function request<T>(
  path: ApiPath,
  isExpected: Guard<T>,
  options: RequestOptions = {},
): Promise<T> {
  const url = new URL(path, window.location.origin);
  for (const [key, value] of Object.entries(options.query ?? {})) {
    url.searchParams.set(key, String(value));
  }

  const headers: Record<string, string> = { Accept: "application/json" };
  let body: BodyInit | undefined;
  if (options.json !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(options.json);
  } else if (options.form !== undefined) {
    // No Content-Type: the browser sets multipart/form-data with its boundary.
    body = options.form;
  }

  let response: Response;
  try {
    response = await fetch(url, {
      method: options.method ?? "GET",
      headers,
      body: body ?? null,
      signal: options.signal ?? null,
    });
  } catch (error) {
    // A cancelled request is the caller's decision, not a failure to report.
    if (error instanceof DOMException && error.name === "AbortError") {
      throw error;
    }
    throw new ApiError(0, NETWORK_ERROR, "The service could not be reached. Is the API running?");
  }

  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    if (isErrorResponse(payload)) {
      throw new ApiError(response.status, payload.error.code, payload.error.message);
    }
    // A proxy or a server that is not ours (Vite with the API down) answers
    // without our error body.
    throw new ApiError(
      response.status,
      UNEXPECTED_RESPONSE,
      `The service answered ${String(response.status)} without an explanation.`,
    );
  }
  // Checked, not cast: the generated type is what the server should send, the
  // guard is what it did send (guards.ts).
  if (!isExpected(payload)) {
    throw new ApiError(
      response.status,
      UNEXPECTED_RESPONSE,
      "The service answered in an unexpected format.",
    );
  }
  return payload;
}

export function toApiError(error: unknown): ApiError {
  return error instanceof ApiError
    ? error
    : new ApiError(0, UNEXPECTED_RESPONSE, "Something went wrong in the page.");
}

export function isAbort(error: unknown): boolean {
  return error instanceof DOMException && error.name === "AbortError";
}

export function listDocuments(signal?: AbortSignal): Promise<DocumentListResponse> {
  // 100 is the API's maximum page; a longer list is out of scope for this page.
  return request("/api/v1/documents", isDocumentList, { query: { limit: 100 }, signal });
}

export function uploadDocument(file: File): Promise<UploadAcceptedResponse> {
  const form = new FormData();
  form.append("file", file);
  return request("/api/v1/documents/upload", isUploadAccepted, { method: "POST", form });
}

export function askQuestion(question: ChatRequest): Promise<ChatResponse> {
  return request("/api/v1/chat", isChatResponse, { method: "POST", json: question });
}
