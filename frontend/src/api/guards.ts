// Runtime checks that a successful response has the shape its generated type
// promises. The types say what the server should send; nothing in TypeScript
// checks what it did send. A proxy, a different build of the API, or a bug
// answering `200 {}` would otherwise flow into state typed as a document list
// and crash the render.
//
// Deliberately shallow: required fields and their primitive types, which is
// what the components read. They are typed against the generated types, so a
// renamed field fails to compile here; a new required field does not, so
// extend the guard when a component starts reading one.
import type {
  ChatResponse,
  DocumentListResponse,
  DocumentStatus,
  DocumentSummary,
  Source,
  UploadAcceptedResponse,
} from "./types";

type Guard<T> = (value: unknown) => value is T;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

const isString = (value: unknown): value is string => typeof value === "string";
const isNumber = (value: unknown): value is number => typeof value === "number";
const isOptional =
  <T>(guard: Guard<T>) =>
  (value: unknown): value is T | null | undefined =>
    value === undefined || value === null || guard(value);

// A Record over the union, so a status added to the backend fails to compile
// here until the guard knows it.
const STATUSES: Record<DocumentStatus, true> = {
  pending: true,
  processing: true,
  ready: true,
  failed: true,
};

function isDocumentStatus(value: unknown): value is DocumentStatus {
  return isString(value) && Object.hasOwn(STATUSES, value);
}

export function isDocumentSummary(value: unknown): value is DocumentSummary {
  return (
    isRecord(value) &&
    isString(value.id) &&
    isString(value.filename) &&
    isDocumentStatus(value.status) &&
    isNumber(value.chunk_count) &&
    isString(value.created_at) &&
    isOptional(isString)(value.failure_reason)
  );
}

export function isDocumentList(value: unknown): value is DocumentListResponse {
  return (
    isRecord(value) &&
    isNumber(value.total) &&
    Array.isArray(value.documents) &&
    value.documents.every(isDocumentSummary)
  );
}

export function isUploadAccepted(value: unknown): value is UploadAcceptedResponse {
  return isRecord(value) && isString(value.document_id) && isString(value.filename);
}

function isSource(value: unknown): value is Source {
  return (
    isRecord(value) &&
    isString(value.document) &&
    isString(value.chunk_id) &&
    isString(value.context_ref) &&
    isOptional(isNumber)(value.page) &&
    isNumber(value.similarity)
  );
}

export function isChatResponse(value: unknown): value is ChatResponse {
  return (
    isRecord(value) &&
    isString(value.answer) &&
    isString(value.conversation_id) &&
    typeof value.sufficient_context === "boolean" &&
    (value.sources === undefined || (Array.isArray(value.sources) && value.sources.every(isSource)))
  );
}

export type { Guard };
