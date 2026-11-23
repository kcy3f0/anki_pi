# Anki Pi - Agent Instructions

## Project Overview
Flask + FSRS spaced repetition web app for Raspberry Pi/Intranet. Key components:
- **Backend**: `app.py` (Flask routes), `database.py` (Strangler Fig facade), `domain/`, `repos/`, `schedulers/`, `adapters/`, `notifiers/`, `forms.py` (WTForms), `config.py` (env config)
- **Frontend**: Templates in `templates/`, static assets in `static/`
- **Database**: `flashcards.db` (SQLite, auto-created)

## Quick Start (Development)
```bash
# Linux/Raspberry Pi
./install.sh    # Creates venv (or reuses .venv), .env, systemd service, starts on port 10000

# Windows
.\install.ps1   # Creates venv (or reuses .venv), .env, desktop shortcut
```

## Running the App
```bash
# Direct (dev)
source .venv/bin/activate  # or .\.venv\Scripts\activate on Windows (use venv\ if created by install)
python app.py              # Runs on 0.0.0.0:10000

# Production (Linux)
sudo systemctl start anki_pi
sudo systemctl status anki_pi
```

## Key Commands
| Task | Command |
|------|---------|
| Install runtime deps | `.venv/bin/python -m pip install -r requirements.txt` (or `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`) |
| Install dev/lint deps | `.venv/bin/python -m pip install -r requirements-dev.txt` |
| Update app | `./update.sh` or `.\update.ps1` (backs up DB with rotation, git pulls, updates deps) |
| Restore DB | `./restore.sh` or `.\restore.ps1` (lists backups, restores via `scripts/sqlite_restore.py`) |
| Run unit & API tests | `python -m unittest discover -s tests -v` |
| Run integration suite | `python test_exam_scheduling.py` |
| Run pytest suite | `pytest -v` |
| Run JS tests | `node --test tests/*.test.cjs` |
| Lint & format | `ruff check .` / `ruff format --check .` |
| Type check & security | `mypy --config-file pyproject.toml .` / `bandit -c pyproject.toml -r .` |

## Testing
- **Unit & API tests (`tests/`)**:
  - `tests/test_api.py` (Flask endpoints, forms, CSRF)
  - `tests/test_routes_and_notifier.py` (folder/deck/card/study/settings/exam routes, `is_safe_url`, `DiscordNotifier`)
  - `tests/test_regressions.py` (SQLite persistence, backup/restore, `database_path`, day cutoff)
  - `tests/test_report_fixes.py` (`InMemoryAdapter` domain & scheduler regressions)
  - `tests/study_state.test.cjs` (Node `vm` tests for study state logic)
- **Integration suite**: `test_exam_scheduling.py` (exam scheduling, FSRS retention/rollover, card merging)
- **Isolation**: All tests use temporary SQLite files (`DATABASE_PATH` override) or `InMemoryAdapter`, never the production `flashcards.db`.

## Architecture Notes
- **Strangler Fig layout**: `database.py` preserves legacy function signatures and delegates to `repos/`, `schedulers/`, `adapters/`, `notifiers/`, and `domain/`. See `CONTEXT.md` and `docs/adr/`.
- **FSRS scheduling**: `schedulers/fsrc_scheduler.py` (`FsrcSchedulerImpl.review`) and `database.py` (`submit_card_review`) use the `fsrs` package.
- **Exam scheduling**: `schedulers/exam_scheduler.py` (`ExamSchedulerImpl.distribute`, `get_due_cards`, `process_expired`).
- **Day rollover**: 04:00 UTC+8 cutoff (`domain/time_provider.py` `SystemTimeProvider.day_cutoff_utc`, re-exported as `database.get_day_cutoff_utc`).
- **Duplicate merging**: Cards with same `front` merge backs (`repos/card_repo.py` `CardRepoImpl.add`, `import_csv`).
- **Discord webhook**: Async daemon thread in `notifiers/discord_notifier.py` (`DiscordNotifier.notify`).

## Database Schema (Key Tables)
Defined in `adapters/schema.py`:
- `folders`, `decks`, `deck_folders` (many-to-many)
- `cards`, `card_decks` (many-to-many)
- `exams`, `exam_decks`, `exam_folders`
- `revlog`, `review_requests` (review history + idempotency keys)
- `settings` (key-value: `desired_retention`, `fsrs_weights`, `daily_new_limit`)

## Environment Variables (`.env`)
```
SECRET_KEY=...           # Auto-generated on install
DISCORD_WEBHOOK_URL=...  # Optional
DATABASE_PATH=flashcards.db  # Default
```

## Common Gotchas
1. **Don't run install/update as root** - Linux scripts check `EUID != 0`
2. **DB is gitignored** - backups in `backups/` are created via `scripts/sqlite_backup.py`
3. **Virtual env naming** - dev environments often use `.venv/`, while `install.sh` / `install.ps1` create `venv/` unless `.venv/` already exists (scripts detect both)
4. **Port 10000** - configured in `app.py` (`app.run`) and systemd service
5. **CSRF protection** - POST form routes validate CSRF (`EmptyForm()` / WTForms); `/study/api/review` accepts JSON
6. **Timezone handling**: DB stores UTC; day cutoff at 04:00 local (UTC+8)

## File Structure
```
anki_pi/
├── app.py                   # Flask app & routes
├── database.py              # Strangler Fig facade
├── config.py                # Config from .env
├── forms.py                 # WTForms definitions
├── domain/                  # Domain models, events, protocols, time provider
├── repos/                   # Card, folder/deck, settings repositories
├── schedulers/              # FSRS and exam schedulers
├── adapters/                # SqliteAdapter, InMemoryAdapter, schema
├── notifiers/               # DiscordNotifier, NullNotifier
├── scripts/                 # database_path.py, sqlite_backup.py, sqlite_restore.py
├── tests/                   # unittest & Node test suites
├── test_exam_scheduling.py  # Integration tests (standalone & pytest-compatible)
├── pyproject.toml           # pytest, ruff, mypy, bandit config
├── requirements.txt         # Runtime deps: Flask, Flask-WTF, python-dotenv, fsrs, requests
├── requirements-dev.txt     # Dev/lint/test deps
├── install.sh / .ps1        # Setup scripts
├── update.sh / .ps1         # Update scripts (backup -> pull -> deps -> restart)
├── restore.sh / .ps1        # DB restore from backups/
├── templates/               # Jinja2 templates
├── static/                  # CSS/JS
├── flashcards.db            # SQLite DB (gitignored)
├── backups/                 # Auto-created on update
└── .venv/                   # Virtual env (gitignored)
```

## Important Patterns
- **DB access**: Use `SqliteAdapter` (`adapters/sqlite_adapter.py`) or `database.get_db_connection()` (`row_factory=sqlite3.Row`)
- **Transactions**: Use `adapter.transaction(...)` or `with conn:` context manager for auto-commit/rollback
- **Datetime**: `format_datetime_for_db()` / `parse_db_datetime()` / `TimeProvider` handle UTC ISO format
- **Flash messages**: All user feedback via `flash()` with categories: success/warning/danger/info
- **Redirects**: Use `is_safe_url()` for referrer redirects

## Agent skills

### Issue tracker

GitHub Issues via `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Default five canonical labels (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout (`CONTEXT.md` + `docs/adr/` at repo root). See `docs/agents/domain.md`.
