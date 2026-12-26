# Proactive assistant for elderly people

Python 3.12, `uv`, FastAPI, Celery, Postgres (psycopg 3 and plain SQL, no ORM), LangGraph, Sarvam.

## Never
- Never print, copy or commit `.env`, or anything in it. `.env.example` holds names and defaults only.
- No real phone numbers or people's names in the repo. Tests use made-up numbers.
- `DIAL_MODE=fake` is the default. Real calls are the user's decision.

## Commands
```
docker compose up -d --wait postgres redis     # what the tests need (ports 5433 and 6380)
uv run pytest                                  # all; or uv run pytest tests/foundation
uv run ruff check . && uv run ruff format .    # lint and format
scripts/scan_secrets.sh                        # the secret scan CI runs, over every commit (not in a worktree)
cp .env.example .env && docker compose up --build    # everything; http://localhost:8000/healthz
uv run scripts/check_brain.py [path to .env]   # one real model call, no phone call
docker compose down                            # add -v to also empty the database
```
The schema is loaded only into an empty database: after a change to `app/schema.sql`, run `docker compose down -v`.

## Several worktrees at once
They share one Postgres and Redis (the ports are fixed). Tests make their own database per checkout.
- If `docker ps` shows `elder-assistant-postgres-1` running, just run the tests. Do not start it again.
- Never run `docker compose down`, or `up` for the whole stack, while another worktree is using it.
- A `docker-compose.yml` from before the `schema` service, or one with other Postgres settings, still replaces the
  shared container on `up`.

## Rules in the code
- Time: `clock.now()`, never `datetime.now()`. SQL `now()` is for audit columns only.
- Database: `with db.transaction() as tx:`. Before changing a person's errands, `db.lock_person(tx, person_id)`.
- Before queueing a call and again before placing it: `guard.may_contact(...)`. "not_now" is a delay, not a failed try.
- `app/schema.sql` and `app/contracts.py` are shared by everything: agree a change first.
- A new kind of errand is a new file in `errand_types/`, not code.
- Fixtures for tests are described at the top of `tests/conftest.py`.
