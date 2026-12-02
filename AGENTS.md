# AGENTS.md

Keep this file a short context router. Put product truth in `BUSINESS.md` and
focused `business/*` modules instead of expanding this file.

## Local rules

- Preserve durable user explanations and corrections in the appropriate local
  source of truth during the same task.
- Add project-specific routing here only when it prevents repeated mistakes or
  unnecessary context loading.

## Project routing

- Work personally by default; use subagents only with the user's explicit permission.
- This repository owns Vibecoding Core; the sibling repository owns the other component.
- Read BUSINESS.md and the relevant docs before changing behavior or deployment.
- Run make check. Production code must not import the sibling implementation.
- Preserve native session identity, durable queues, full alex host access and
  independent bot updates. Never add model prompts or execution approval gates.
- Keep credentials and runtime state outside Git and logs.
- Write project artifacts in English.
