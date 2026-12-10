import type { ApiError } from "../api/client";

interface Props {
  error: ApiError;
  onRetry?: () => void;
}

// The message is the service's own safe text (never a vendor error); the code
// is shown too, because it is what a log search or a bug report needs.
export function ErrorNotice({ error, onRetry }: Props) {
  return (
    <div className="notice notice-error" role="alert">
      <p>{error.message}</p>
      <p className="notice-code">
        Error code: <code>{error.code}</code>
      </p>
      {onRetry !== undefined && (
        <button type="button" onClick={onRetry}>
          Retry
        </button>
      )}
    </div>
  );
}
