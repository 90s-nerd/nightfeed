# Browser checks

These optional checks run a real Flask app with a temporary SQLite database and
fixture extraction/downloaders. They do not use your configured feeds, database,
SMTP server, or downloader connections.

Install the browser extra and its Chromium, then run every check from the
repository root:

```bash
pip install ".[browser]"
playwright install chromium
python tests/ui/run_all.py
```

Name checks to run only those, such as `python tests/ui/run_all.py check_auth check_tasks`,
and use `--jobs` to change how many run at once. Each script also runs on its own.
CI runs all of them on every pull request and before publishing an image.

The checks cover responsive layouts and themes, feed creation/editing and
preview, search timing, browser-local timestamps, download submission states,
hint alignment, and notification menus. Screenshots, reports and logs are
written to the ignored `.test-preview/` directory. The regular backend suite remains
`python -m unittest discover -s tests -q`.

Feature fixtures complete real owner onboarding and supply an authenticated session
to each browser context. Authentication is never disabled. `check_auth.py` exercises
the unauthenticated boundary, onboarding, login/logout, security settings, session
CSRF and scoped API-key creation in desktop and mobile layouts. It also checks
profile edits, read-only SSO-managed names, account menus, card spacing and compact
form widths, including the profile editor in the dark theme.

`check_assistant.py` verifies provider activation, real preview cards, approved
creation, persistent conversation history, internal search, context/cost display,
audit access, MCP settings and the composer on mobile and desktop. Synthetic audio
exercises transcription and starting, stopping and cancelling microphone dictation
without requiring physical microphone access or a live AI key. Continuous
conversation mode has been removed.
It also verifies the fixed redirect for unrelated questions and recovery to
stored-content search. Scope decisions use fixtures; no paid calls are made.

`check_tasks.py` covers topic-watch follow-up selections, multiple delivery channels,
expiry, preview, persistent creation, pause/resume, editing, archiving, delivery
history, responsive dark layouts and management without an AI provider. Provider
and delivery fixtures prevent live AI, SMTP or push requests.
