# MCP Log Analytics Repository Guidance

## Runtime

- Target Ubuntu with Python 3.11 or newer; local development may use Python 3.12.
- The service entrypoint is `server.py`; use `./manage.sh` for local lifecycle commands.
- Run tests with `.venv/bin/pytest -q`.

## Data And Security

- Keep Volcengine credentials, dashboard passwords, session secrets, and MCP tokens only in `.env` or the deployment secret store.
- Never commit `.env`, `data/`, `logs/`, or `run/`. SQLite contains raw user questions and feedback.
- Treat `event=knowledge_feedback` as the canonical feedback record. A `mcp_tool_call` with `tool_name=knowledge_feedback` is only a mirrored call metric.
- Render all log-derived frontend text as text, never as HTML.

## Compatibility

- Preserve the default historical start date `2026-08-01` unless the user explicitly changes it.
- Keep REST and MCP statistics on the same `AnalyticsService` implementation so their counts cannot drift.
- Do not deploy, publish, or copy raw log data without explicit user authorization.
