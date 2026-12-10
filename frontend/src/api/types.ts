// Short names for the generated API types. Never declare an API type by hand:
// edit the backend schema and run `make api-types`, so the browser code always
// compiles against the API the server actually serves.
import type { components } from "./schema";

type Schemas = components["schemas"];

export type DocumentStatus = Schemas["DocumentStatus"];
export type DocumentSummary = Schemas["DocumentSummary"];
export type DocumentListResponse = Schemas["DocumentListResponse"];
export type DocumentStatusResponse = Schemas["DocumentStatusResponse"];
export type UploadAcceptedResponse = Schemas["UploadAcceptedResponse"];
export type ChatRequest = Schemas["ChatRequest"];
export type ChatResponse = Schemas["ChatResponse"];
export type Source = Schemas["Source"];
export type ErrorResponse = Schemas["ErrorResponse"];
