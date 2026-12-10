# Frontend conventions

Vite + React 19 + TypeScript (strict), served by the API at `/` from the
image (`app/api/frontend.py`) and by Vite on :5173 in development
(`make fe-dev`, proxying the API to :8000). Node from `.nvmrc`.

## The API contract

- **API types are generated, never written by hand.** `make api-types`
  exports `openapi.json` from `create_app()` and runs openapi-typescript into
  `src/api/schema.ts`; `src/api/types.ts` only gives them short names. Change
  the backend schema, then regenerate. Two checks close the chain:
  `tests/unit/test_openapi_export.py` (JSON vs application) and
  `npm run api-types:check` in `make fe-check` (TypeScript vs JSON).
- **Every error is an `ErrorResponse`** and every route declares its failure
  statuses (`app/core/CLAUDE.md`), so the error body is generated too.
- **TypeScript is pinned to 5.9**: typescript-eslint supports `<6.1` and
  openapi-typescript `^5`. Never `--legacy-peer-deps`; it hides the conflict.
- `api/client.ts` is the only caller of `fetch`. Paths are `keyof paths`, so a
  removed route fails the type check.
- **Every success is shape-checked before it reaches state** (`api/guards.ts`).
  A generated type says what the server should send, not what it sent: a
  `200 {}` once blanked the page. Guards are shallow, typed against the
  generated types; a renamed field fails to compile, a new required field
  does not, so extend the guard when a component starts reading one.
- Unions from the API are mapped with `Record<Union, …>` (`STATUS_LABELS`,
  guards' `STATUSES`): a status added to the backend fails to compile until
  it is handled.

## Rendering and security

- **Everything from the API renders as text.** An answer is model output a
  document can steer. ESLint bans `dangerouslySetInnerHTML`; a UI test checks
  that markup in an answer is shown, not run.
- **The page has a strict CSP without `'unsafe-inline'`** (`PAGE_HEADERS`):
  no inline script or style, no `style=` in markup.
- Each panel has its own error boundary (`PanelBoundary`): a render error
  otherwise unmounts the whole tree.
- The page sends no telemetry and logs nothing beyond the console.

## Behaviour that looks like a bug and is not

- **The chat has no memory.** `conversation_id` groups the stored history;
  retrieval and the model see the current question only. The page says so.
- Polling runs only while a document is `pending` or `processing`, as a
  `setTimeout` chain (never `setInterval`), and stops on an error with a
  Retry button rather than retrying forever.
- "No document is ready" is claimed only for a complete list: past the first
  page a ready document may not be shown.
- The file input is locked during an upload: finishing upload A cleared the
  input and lost a file B chosen meanwhile.

Accepted limits: the list shows the newest 100 documents (the API's page
maximum); `HEAD /` is 405 (the page route is `GET` only); response guards are
shallow (above); `make e2e` rebuilds the image every run (about 35 s warm).

## Browser tests (Playwright)

- **Two suites, one per run.** `make e2e-ui` (default `playwright test`): the
  built page on `vite preview` with every API call mocked. `make e2e`: one
  journey against the full stack. The stack suite runs only with
  `E2E_STACK=1` and **requires** `E2E_BASE_URL`; there is no default, so it
  can never upload into the development stack.
- **UI tests never reach a real API.** The `api` fixture fails a test for any
  unmocked call, and `vite preview` has its proxy switched off. Mocks are
  built from the generated types; replies are tagged (`reply`, `unreachable`),
  because a success body can have a `status` field of its own.
- **`make e2e` is a throwaway Compose project per run**
  (`docker-compose.e2e.yml`): own database, queue and volumes, container names
  and host ports reset, a Docker-chosen loopback port, `LLM_PROVIDER=fake`
  forced over `.env`, logs on failure, `down -v` always. Its exit code is the
  test's, or the cleanup's when the test passed. `test_compose.py` pins it.
- **Each run has its own directory** under `test-results/` (`artifacts/` and
  `report/` side by side): Playwright empties its output directory at start,
  and a concurrent run deleted another's traces.
- **No retries.** A test that passes on a second attempt is a race; keep the
  trace and fix it.
- **Wait for the result, not for the input.** The question field stays
  editable while a question is pending; wait for the answer before the next
  one. Timers go through `page.clock`; **proving an absence** (polling
  stopped) needs a little real time after each tick, or a loop that never
  stops still passes.
- A step's timeout cannot outlast the test's (30 s): a long wait needs
  `test.setTimeout` covering the whole journey.
- Any new guard is proven by breaking it, as everywhere in this repository.
