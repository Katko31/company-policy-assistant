import type { ApiError } from "../api/client";
import type { DocumentStatus, DocumentSummary } from "../api/types";
import { ErrorNotice } from "./ErrorNotice";

// A Record over the generated union: if the backend adds a status, this
// object stops compiling until the new one gets a label.
const STATUS_LABELS: Record<DocumentStatus, string> = {
  pending: "Queued",
  processing: "Processing",
  ready: "Ready",
  failed: "Failed",
};

interface Props {
  documents: DocumentSummary[];
  total: number;
  loading: boolean;
  error: ApiError | null;
  onRetry: () => void;
}

export function DocumentList({ documents, total, loading, error, onRetry }: Props) {
  return (
    <section className="panel" aria-labelledby="documents-heading">
      <h2 id="documents-heading">Documents</h2>
      {error !== null && <ErrorNotice error={error} onRetry={onRetry} />}
      {loading && documents.length === 0 && <p>Loading…</p>}
      {!loading && error === null && documents.length === 0 && (
        <p>No documents yet. Upload one to start asking questions.</p>
      )}
      {documents.length > 0 && (
        <table>
          <thead>
            <tr>
              <th scope="col">File</th>
              <th scope="col">Status</th>
              <th scope="col">Passages</th>
              <th scope="col">Uploaded</th>
            </tr>
          </thead>
          <tbody>
            {documents.map((document) => (
              <tr key={document.id}>
                <td>{document.filename}</td>
                <td>
                  <span className={`status status-${document.status}`}>
                    {STATUS_LABELS[document.status]}
                  </span>
                  {document.failure_reason != null && (
                    <p className="failure-reason">{document.failure_reason}</p>
                  )}
                </td>
                <td>{document.chunk_count}</td>
                <td>
                  <time dateTime={document.created_at}>
                    {new Date(document.created_at).toLocaleString()}
                  </time>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {total > documents.length && (
        <p className="hint">
          Showing the newest {documents.length} of {total}.
        </p>
      )}
    </section>
  );
}
