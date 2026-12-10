import { defineConfig, devices } from "@playwright/test";

// Two suites, one runner:
//
// - `ui`: the built page served by `vite preview`, every API call answered by
//   a mock (e2e/ui/fixtures.ts). Fast and deterministic; covers the states a
//   real backend rarely produces on demand (502, 504, a malformed body).
// - `stack`: the real service in containers (`make e2e`): upload, worker,
//   retrieval, answer. One journey; it proves the parts fit together.
//
// No retries. A test that passes on the second attempt is a race in the page
// or the test, and a retry would hide it; the trace of the failure is kept.

const CI = Boolean(process.env.CI);
const PREVIEW_URL = "http://127.0.0.1:4173";

// The stack suite uploads a document and asks a question, so it runs only
// when asked for (`make e2e` sets E2E_STACK=1) and only against the address
// given -- the one `make e2e` started and checked. There is no default: a
// fallback to :8000 would send the test's upload into the development stack.
const STACK = process.env.E2E_STACK === "1";
const STACK_URL = process.env.E2E_BASE_URL;
if (STACK && !STACK_URL) {
  throw new Error("E2E_STACK=1 needs E2E_BASE_URL: run the stack suite through `make e2e`");
}

// Playwright empties its output directory when a run starts. Each run writes
// to its own, or a second run (`make e2e` twice at once, or the UI suite
// meanwhile) deletes the traces the first is still writing. `make e2e` names
// it after its Compose project; everything stays under test-results/.
// Traces and the HTML report are siblings inside it: a report inside the
// output directory would be emptied with it (Playwright refuses that layout).
const RUN_DIR = process.env.E2E_OUTPUT_DIR ?? (STACK ? "test-results/stack" : "test-results/ui");

export default defineConfig({
  outputDir: `${RUN_DIR}/artifacts`,
  forbidOnly: CI,
  retries: 0,
  fullyParallel: true,
  reporter: CI
    ? [["list"], ["html", { open: "never", outputFolder: `${RUN_DIR}/report` }]]
    : [["list"]],
  use: {
    ...devices["Desktop Chrome"],
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  // One suite per run: plain `playwright test` is the mocked UI suite and can
  // never reach a real API.
  projects: STACK
    ? [{ name: "stack", testDir: "e2e/stack", use: { baseURL: STACK_URL } }]
    : [{ name: "ui", testDir: "e2e/ui", use: { baseURL: PREVIEW_URL } }],
  // The stack suite talks to running containers and needs no page server.
  webServer: STACK
    ? undefined
    : {
        command: "npm run build && vite preview --port 4173 --strictPort --host 127.0.0.1",
        url: PREVIEW_URL,
        reuseExistingServer: !CI,
        timeout: 60_000,
      },
});
