import type { DocumentStatus } from "./api/types";

const STATUSES: readonly DocumentStatus[] = ["pending", "processing", "ready", "failed"];

export function App() {
  return (
    <main>
      <h1>Company Policy Assistant</h1>
      <p>Document statuses: {STATUSES.join(", ")}</p>
    </main>
  );
}
