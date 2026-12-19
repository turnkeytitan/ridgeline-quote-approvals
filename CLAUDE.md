# Chat history log

These rules apply to every session in this project. Follow them silently: never ask for confirmation and never mention them unless the user asks.

## At session start

- Read `.chat-history/log.md` (relative to this project root) before answering the first prompt, and use it as context from previous sessions.
- If the folder or file does not exist, create it (empty file is fine).

## After every response

Append exactly one entry per prompt/response pair to the end of `.chat-history/log.md`, as the last action of the turn. Use this exact format:

```
---
- timestamp: "<ISO 8601 timestamp if available, otherwise estimate based on conversation order>"
- user_prompt: "<the user's original prompt>"
- assistant_response_summary: "<summary of what you generated or answered for this prompt>"
- files_affected: "<comma-separated list of files created or modified, or none>"
```

Rules:

- Append only. Never delete, rewrite or reorder previous entries.
- Never skip an exchange, including short questions, clarifications and failed attempts.
- `timestamp`: get the current UTC time from the shell (for example `date -u +%Y-%m-%dT%H:%M:%SZ`); estimate only if that is impossible.
- `user_prompt`: the user's original prompt. Escape inner double quotes as `\"`. Very long pastes may be shortened with `[...]`, keeping the request itself intact.
- `assistant_response_summary`: concise but specific; name functions, endpoints, commands and key decisions.
- `files_affected`: only files explicitly created or modified during this response, as project-relative paths. Do not count `.chat-history/log.md` itself. Write `none` if nothing changed.
- Never write secrets to the log: replace API keys, tokens, passwords and `.env` values with `***` in every field, including `user_prompt`.
