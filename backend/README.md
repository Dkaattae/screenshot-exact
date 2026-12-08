# Backend

FastAPI service that implements [`../openapi.yaml`](../openapi.yaml).

## Run

```sh
cd backend
uv sync
uv run uvicorn app.main:create_app --factory --reload
```

The API runs on http://localhost:8000, and interactive docs are at `/docs`. Uploaded
files go to `backend/data/files`. The database is `TRYON_DATABASE_URL`: Postgres in
Docker (`docker compose up db` from the repo root, then the URL in `.env.example`), or
SQLite at `backend/data/app.db` when unset. Settings are listed in `.env.example`.

`app.main:create_site` serves the API at `/api` and, with `TRYON_FRONTEND_DIR` set, the
built frontend at `/` (any path that isn't a file gets `_shell.html`, so client routes
like `/wardrobe` load). This is what the Docker image runs; see the root README.

To point the frontend at it, set `VITE_USE_MOCKS=false` and
`VITE_API_BASE_URL=http://localhost:8000`. The frontend has no sign-in screen yet, so
until it does, requests from the frontend will get 401.

## Test

```sh
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

`tests/test_contract.py` fails if the served endpoints or success status codes drift
from `openapi.yaml`.

Tests use a throwaway SQLite file by default. To run them against Postgres, point
`TRYON_TEST_DATABASE_URL` at a database used only for tests, since every table is dropped
after each test:

```sh
docker compose exec db psql -U tryon -c 'create database tryon_test'
TRYON_TEST_DATABASE_URL=postgresql+psycopg://tryon:tryon@localhost:5433/tryon_test uv run pytest
```

## What's here

- **Auth** (`app/security.py`): email and password, hashed with Argon2. Sign-in
  returns a JWT access token (HS256, 7 days by default). In `/users/{user_id}/` paths,
  `user_id` is `me` or your own id; another user's data is 403 or 404.
- **Storage** (`app/storage.py`): files on local disk. The database stores keys, and
  responses carry signed URLs that expire after an hour. Uploads must be JPEG, PNG or
  WebP, at most 15 MB, and the file's leading bytes must match its type.
- **Seed data** (`app/seed.py`): 2 default bodies and 3 preset backgrounds, created on
  first start.

## The generation loop (`app/jobs.py`)

Code fixes the order; a model only answers the one call it gets:

```
for view in front, side, back:
    up to 3 attempts: reserve budget -> render -> file check -> judge
        PASS -> next view   RETRY -> apply the judge's fix   WEAK -> stop for a person
all 3 PASS -> reserve budget -> submit video (ticket on the job) -> poll -> MP4 check
```

- **Judge** (`app/review.py`, `app/rubric.yaml`): a vision model scores each still against
  a versioned rubric and suggests a fix. Code, not the model, maps the scores to PASS,
  RETRY or WEAK. With `TRYON_JUDGE_API_KEY` set, the judge is a vision model on Nebius
  Token Factory; otherwise it's the backend's own judge (the fake one always passes).
- **Limits**: 3 attempts per still, 2 video submits, a judge re-asked at most twice for
  valid JSON (constants in `app/jobs.py`), and a per-job GPU budget guard
  (`TRYON_JOB_BUDGET_USD` with per-step estimates). A still that never passes fails the job
  before any later GPU work; a video that fails or times out leaves the job `done` with
  its stills.
- **Trace** (`app/trace.py`): every step writes one `job_events` row: renders, checks,
  judge verdicts with the rubric version, budget decisions, video ticket states and the
  run's `stop_reason`. Check a job's trace and print its cost by step and view:

  ```sh
  uv run python -m app.check_trace <job_id>                    # from the database
  uv run python -m app.check_trace <job_id> --export t.jsonl   # also save it
  uv run python -m app.check_trace --file t.jsonl
  ```

The job's video state, `stop_reason` and trace aren't in the API response yet.

Tables are created on startup and not migrated, so a database created before this change
lacks the new `jobs` columns: `docker compose down -v` (or delete `data/app.db`) to recreate it.

## Not implemented yet

- **Image and video models** (`app/generation.py`): with the default
  `TRYON_GENERATION_BACKEND=none` every model raises `GenerationNotImplemented`, so jobs end
  as `failed` with "Image generation is not implemented yet." Set it to `fake` to run the
  whole loop locally with placeholder images and video. The render and video models plug in
  behind `Models` once the experiments in `roadmap.md` pick them. Jobs run in-process after
  the response (FastAPI background tasks); move them to a worker before the video model is
  real, since a video can take minutes.

- **Free-text edits** (`app/rules.py` `edit_state`): keyword matching, same as the
  frontend mock, standing in for the LLM parser.
- **Migrations**: tables are created on startup. Add Alembic before the schema changes
  under real data.
- **Accounts**: no password reset, email verification, refresh tokens or rate limiting
  on sign-in.
