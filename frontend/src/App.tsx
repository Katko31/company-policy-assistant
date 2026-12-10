import { ChatPanel } from "./components/ChatPanel";
import { DocumentList } from "./components/DocumentList";
import { PanelBoundary } from "./components/PanelBoundary";
import { UploadPanel } from "./components/UploadPanel";
import { useDocuments } from "./hooks/useDocuments";

export function App() {
  const { documents, total, loading, error, refresh } = useDocuments();
  // Only a complete list can show that nothing is ready: past the first page
  // a ready document may simply not be shown.
  const nothingReady =
    !loading &&
    error === null &&
    total === documents.length &&
    !documents.some((document) => document.status === "ready");

  return (
    <>
      <header className="app-header">
        <h1>Company Policy Assistant</h1>
        <p>Answers come only from the uploaded documents, with the passages they rely on.</p>
      </header>
      <main className="layout">
        <div className="column">
          <PanelBoundary name="upload form">
            <UploadPanel onUploaded={refresh} />
          </PanelBoundary>
          <PanelBoundary name="document list">
            <DocumentList
              documents={documents}
              total={total}
              loading={loading}
              error={error}
              onRetry={refresh}
            />
          </PanelBoundary>
        </div>
        <div className="column">
          {nothingReady && (
            <p className="notice" role="status">
              No document is ready yet: questions can be asked, but nothing can be cited.
            </p>
          )}
          <PanelBoundary name="chat">
            <ChatPanel />
          </PanelBoundary>
        </div>
      </main>
    </>
  );
}
