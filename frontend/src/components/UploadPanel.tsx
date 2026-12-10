import { type SubmitEvent, useRef, useState } from "react";

import { type ApiError, toApiError, uploadDocument } from "../api/client";
import { ErrorNotice } from "./ErrorNotice";

// What the API accepts (app/services: PDF, TXT, CSV). `accept` only filters
// the file picker; the server decides, and a 400 explains a refusal.
const ACCEPTED_TYPES = ".pdf,.txt,.csv,application/pdf,text/plain,text/csv";

interface Props {
  onUploaded: () => void;
}

export function UploadPanel({ onUploaded }: Props) {
  const input = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [accepted, setAccepted] = useState<string | null>(null);

  const submit = async (event: SubmitEvent<HTMLFormElement>): Promise<void> => {
    event.preventDefault();
    if (file === null) {
      return;
    }
    setUploading(true);
    setError(null);
    setAccepted(null);
    try {
      const result = await uploadDocument(file);
      setAccepted(result.filename);
      setFile(null);
      if (input.current !== null) {
        input.current.value = "";
      }
      onUploaded();
    } catch (caught) {
      setError(toApiError(caught));
    } finally {
      setUploading(false);
    }
  };

  return (
    <section className="panel" aria-labelledby="upload-heading">
      <h2 id="upload-heading">Upload a policy document</h2>
      <form onSubmit={(event) => void submit(event)}>
        <label htmlFor="upload-file">PDF, TXT or CSV, up to 10 MB</label>
        <input
          id="upload-file"
          ref={input}
          type="file"
          accept={ACCEPTED_TYPES}
          // Locked while a file is on its way: the input is cleared when the
          // upload finishes, which would discard a file chosen meanwhile.
          disabled={uploading}
          onChange={(event) => {
            setFile(event.target.files?.[0] ?? null);
          }}
        />
        <button type="submit" disabled={file === null || uploading}>
          {uploading ? "Uploading…" : "Upload"}
        </button>
      </form>
      {accepted !== null && (
        <p className="notice" role="status">
          Accepted <strong>{accepted}</strong>. It is being processed; the list below shows when it
          is ready.
        </p>
      )}
      {error !== null && <ErrorNotice error={error} />}
    </section>
  );
}
