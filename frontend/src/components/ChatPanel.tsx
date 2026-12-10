import { type SubmitEvent, type KeyboardEvent, useState } from "react";

import { type ApiError, askQuestion, toApiError } from "../api/client";
import type { ChatResponse, Source } from "../api/types";
import { ErrorNotice } from "./ErrorNotice";

// ChatRequest.question has maxLength 10000 in the OpenAPI document. Enforced
// here only to stop typing; the server's 422 is the real check.
export const MAX_QUESTION_LENGTH = 10_000;

// One exchange. A discriminated union: `response` exists only on an answered
// turn and `error` only on a failed one, and the compiler holds every render
// path to that.
type Turn = { id: number; question: string } & (
  | { state: "pending" }
  | { state: "answered"; response: ChatResponse }
  | { state: "failed"; error: ApiError }
);

function SourceList({ sources }: { sources: Source[] }) {
  return (
    <details className="sources" open>
      <summary>Sources ({sources.length})</summary>
      <ol>
        {sources.map((source) => (
          <li key={source.chunk_id}>
            <span className="source-ref">[{source.context_ref}]</span> {source.document}
            {source.page != null && <>, page {source.page}</>}
            <span className="hint"> · similarity {source.similarity.toFixed(2)}</span>
          </li>
        ))}
      </ol>
    </details>
  );
}

function Answer({ response }: { response: ChatResponse }) {
  const sources = response.sources ?? [];
  return (
    <div className="answer">
      {!response.sufficient_context && (
        <p className="notice notice-warning" role="status">
          The documents do not cover this question, so there is no grounded answer.
        </p>
      )}
      {/* Rendered as text: React escapes it. An answer is model output, never markup. */}
      <p className="answer-text">{response.answer}</p>
      {sources.length > 0 && <SourceList sources={sources} />}
    </div>
  );
}

export function ChatPanel() {
  const [turns, setTurns] = useState<Turn[]>([]);
  const [question, setQuestion] = useState("");
  const [conversationId, setConversationId] = useState<string | null>(null);
  const [nextId, setNextId] = useState(1);

  const pending = turns.some((turn) => turn.state === "pending");
  const canSend = question.trim().length > 0 && !pending;

  const send = async (): Promise<void> => {
    if (!canSend) {
      return;
    }
    const id = nextId;
    const asked = question.trim();
    setNextId(id + 1);
    setQuestion("");
    setTurns((current) => [...current, { id, question: asked, state: "pending" }]);

    const settle = (done: Turn): void => {
      setTurns((current) => current.map((turn) => (turn.id === id ? done : turn)));
    };
    try {
      const response = await askQuestion({ question: asked, conversation_id: conversationId });
      // The server creates the conversation on the first question and later
      // questions are stored under it. It groups the record only: retrieval
      // and the model see the current question alone (no memory yet).
      setConversationId(response.conversation_id);
      settle({ id, question: asked, state: "answered", response });
    } catch (caught) {
      settle({ id, question: asked, state: "failed", error: toApiError(caught) });
    }
  };

  const onSubmit = (event: SubmitEvent<HTMLFormElement>): void => {
    event.preventDefault();
    void send();
  };

  // Enter sends, Shift+Enter starts a new line, as in most chat tools.
  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>): void => {
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      void send();
    }
  };

  const startOver = (): void => {
    setTurns([]);
    setConversationId(null);
  };

  return (
    <section className="panel chat" aria-labelledby="chat-heading">
      <div className="chat-header">
        <h2 id="chat-heading">Ask about company policy</h2>
        <button type="button" onClick={startOver} disabled={pending || turns.length === 0}>
          New conversation
        </button>
      </div>

      <p className="hint">
        Each question is answered on its own: earlier questions are not taken into account, so ask
        in full (“Can I book a €240 hotel in Paris?”, not “And in Paris?”).
      </p>

      <ol className="turns" aria-live="polite">
        {turns.map((turn) => (
          <li key={turn.id} className="turn">
            <p className="question">{turn.question}</p>
            {turn.state === "pending" && <p className="hint">Thinking…</p>}
            {turn.state === "answered" && <Answer response={turn.response} />}
            {turn.state === "failed" && <ErrorNotice error={turn.error} />}
          </li>
        ))}
      </ol>

      <form className="ask" onSubmit={onSubmit}>
        <label htmlFor="question">Question</label>
        <textarea
          id="question"
          rows={3}
          maxLength={MAX_QUESTION_LENGTH}
          placeholder="Can I book a €240 hotel in Paris?"
          value={question}
          onChange={(event) => {
            setQuestion(event.target.value);
          }}
          onKeyDown={onKeyDown}
        />
        <button type="submit" disabled={!canSend}>
          {pending ? "Waiting…" : "Ask"}
        </button>
      </form>
    </section>
  );
}
