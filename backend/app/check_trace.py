"""Check a job's trace against the contract in app/trace.py and print its totals.

    uv run python -m app.check_trace <job_id>                  # from the database
    uv run python -m app.check_trace <job_id> --export t.jsonl # also save it as JSON Lines
    uv run python -m app.check_trace --file t.jsonl            # a saved trace

Exits 1 if the trace breaks the contract.
"""

import argparse
import json
import sys
from pathlib import Path

from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.db import make_engine
from app.jobs import MAX_STILL_ATTEMPTS, MAX_VIDEO_ATTEMPTS
from app.trace import Event, check, load_events, summarize, to_jsonl


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("job_id", nargs="?")
    parser.add_argument("--file", type=Path, help="read a saved events JSON Lines file")
    parser.add_argument("--export", type=Path, help="write the trace as JSON Lines")
    args = parser.parse_args(argv)
    if bool(args.job_id) == bool(args.file):
        parser.error("give a job id or --file, not both")

    if args.file:
        events = [Event.model_validate_json(line) for line in args.file.read_text().splitlines()]
    else:
        engine = make_engine(Settings().database_url)
        with sessionmaker(engine)() as db:
            events = load_events(db, args.job_id)
        if not events:
            print(f"No events for job {args.job_id}", file=sys.stderr)
            return 1
    if args.export:
        args.export.write_text(to_jsonl(events))

    for e in events:
        detail = " ".join(
            f"{k}={v}"
            for k, v in (
                ("view", e.view),
                ("attempt", e.attempt),
                ("verdict", e.verdict),
                ("cost", e.cost_usd or None),
                ("stop", e.stop_reason),
            )
            if v is not None
        )
        print(f"{e.seq:>3} {e.kind:<9} {e.name:<18} {detail}")
    problems = check(events, MAX_STILL_ATTEMPTS, MAX_VIDEO_ATTEMPTS)
    for problem in problems:
        print(f"FAIL {problem}")
    print(json.dumps(summarize(events), indent=2))
    print(f"{len(events)} events, {len(problems)} problems")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
