# Core conventions: settings, startup checks, logging

- **Every secret is a `SecretStr`.** `Settings` has **no** `@computed_field` at
  all — those appear in `repr()` and `model_dump()`, and the rule is absolute
  even for a boolean like "is a key configured". Use a plain `@property`;
  `test_no_computed_fields_are_exposed` enforces it. Derived state worth seeing
  is logged explicitly in `lifespan` (`app/main.py`).
- **Settings that contradict each other are checked in `startup.py`, not field
  validators**, which see one value at a time. Examples:
  `EMBEDDING_DIMENSIONS=1024` vs the fixed `Vector(1536)` column;
  `verify_embedding_model_width` (ada-002 rejects `dimensions`, 3-large without
  it returns 3072); `verify_reaper_threshold`. Add new cross-cutting checks
  there so they fail before traffic is accepted.
- **Logging must never fail a request.** `extra` keys colliding with
  `LogRecord` attributes (`filename`, `module`, `name`, …) raise `KeyError`.
  `get_logger` returns an adapter that renames them with a `ctx_` prefix
  (`tests/unit/test_logging.py`); still avoid reserved names.
- Never put credentials, full prompts, chunk text or full LLM responses into
  logs or telemetry attributes.
