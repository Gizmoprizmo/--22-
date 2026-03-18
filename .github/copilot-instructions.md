# Copilot Instructions for "Адимов Даниял ПО-22"

This repository contains a **single Python script**. There is no build system, tests, or submodules. The file name and user-facing strings are written in Russian.

## Big picture

- The workspace started as a single Python script (`Адимов Даниял ПО-22`) implementing a simple calculator:
  - prompts the user for two numbers in Russian (`Введите первое число`, etc.)
  - computes sum, difference, product, and division
  - guards against division by zero by returning an error string
  - prints the results with Russian labels
- The repository now also contains a minimal web application (`app.py` plus requirements, README) that demonstrates how to query 1688's internal MTOP API using Playwright and Flask.  This second component is unrelated to the calculator and can be seen as a prototype for "a site" that retrieves product data.
- The calculator script executes with the Python interpreter directly:
  ```bash
  python "Адимов Даниял ПО-22"
  ```
  (`py` or `python3` work as well.)

## Developer workflows

- **Running:** just run the script; it interacts via `input()`.
- **Editing:** modify the single Python file. There are no tests or automated checks, so keep changes simple and verify by running manually.
- **Refactoring:** if adding functions or extracting logic, keep the I/O in Russian or explain why it was changed.
- There's no package installation or special tooling.

## Patterns and conventions

- The code uses **Russian text** for all prompts and output; preserve language unless instructed otherwise.
- Numerical inputs are cast to `float` immediately; the rest of the math uses standard operations.
- Division-by-zero is handled by assigning a string (`"Ошибка: деление на ноль"`) rather than raising or printing directly.
- The file name has spaces and Cyrillic characters – treat it literally in scripts.

## Suggestions for AI assistants

- When adding features (new operations, command‑line arguments, looping) follow the style of the existing script: minimal dependencies, clear Russian prompts, and simple control flow.
- If refactoring into functions or modules, keep a one‑line `if __name__ == "__main__":` entry point that mirrors current behavior.
- Avoid introducing external libraries or complexity; the goal is educational/simple computation.
- Be careful with file name handling; example utility commands should quote the name or rename it if necessary.

> ⚠️ There is no existing test harness for either the calculator or the web application. Any proposed change should be verified manually by running the relevant script and exercising its behavior.

## New web app patterns

- `app.py` is a simple Flask server with a Playwright context shared at import time.  The context loads a persistent `state.json` so that cookies survive across restarts.
- Helper functions compute the MTOP `sign` and perform `context.request.post` calls.  A new request object is constructed for each call with a fresh `t` timestamp and newly calculated sign.
- Two endpoints exist as examples:
  - `/offer/<id>` returns basic information for a given offer id (title, price, image) using the `mtop.mbox.fc.common.gateway` API.
  - `/search?q=…` demonstrates issuing a simple keyword search through the `mtop.relationrecommend.wirelessrecommend.recommend` API.
- When editing or extending the web app, preserve Russian strings only if new user‑facing output is required; backend code stays in English.
- Running the server requires installing dependencies (`flask`, `playwright`) and executing `playwright install chromium` once.
- The first launch should be watched: the browser window will open and the user must solve any captcha / login.  Repeat visits reuse the stored cookies.
- Keep the scraper code minimal; do not introduce external services.  If scaling is needed, mention that real‑world use should add caching, rate‑limiting, proxy rotation, and error handling for expired sessions.

If any part of these instructions is unclear or you need additional details, please ask the user for clarification.