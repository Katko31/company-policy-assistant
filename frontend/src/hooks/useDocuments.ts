import { useCallback, useEffect, useState } from "react";

import { type ApiError, isAbort, listDocuments, toApiError } from "../api/client";
import type { DocumentStatus, DocumentSummary } from "../api/types";

// Ingestion runs in the worker; the list is polled while anything is still
// moving. Polling stops once every document is ready or failed, so an idle
// page makes no requests.
export const POLL_INTERVAL_MS = 1500;

export function isInProgress(status: DocumentStatus): boolean {
  return status === "pending" || status === "processing";
}

interface DocumentsState {
  documents: DocumentSummary[];
  total: number;
  loading: boolean;
  error: ApiError | null;
  /** Load the list again now, e.g. after an upload; restarts polling. */
  refresh: () => void;
}

export function useDocuments(): DocumentsState {
  const [documents, setDocuments] = useState<DocumentSummary[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<ApiError | null>(null);
  // Bumping the generation re-runs the effect: the old loop is cancelled
  // (its request aborted, its timer cleared) and a new one starts at once.
  const [generation, setGeneration] = useState(0);

  const refresh = useCallback(() => {
    setGeneration((current) => current + 1);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    let timer: number | undefined;

    // A chain of timeouts, not setInterval: the next request is scheduled only
    // after the previous one finished, so slow responses never pile up.
    const load = async (): Promise<void> => {
      try {
        const page = await listDocuments(controller.signal);
        setDocuments(page.documents);
        setTotal(page.total);
        setError(null);
        if (page.documents.some((document) => isInProgress(document.status))) {
          timer = window.setTimeout(() => void load(), POLL_INTERVAL_MS);
        }
      } catch (caught) {
        if (isAbort(caught)) {
          return;
        }
        // Polling stops on an error; the list offers a retry. Retrying on its
        // own forever would hide that the API is down.
        setError(toApiError(caught));
      } finally {
        if (!controller.signal.aborted) {
          setLoading(false);
        }
      }
    };

    void load();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [generation]);

  return { documents, total, loading, error, refresh };
}
