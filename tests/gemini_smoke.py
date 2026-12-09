"""Run manually: uv run --locked --env-file .env python tests/gemini_smoke.py --help"""

import argparse
import os
import sqlite3
from dataclasses import replace
from uuid import uuid4

from aisteddfod_benchmarks.config import ModelConfig, load_suites, project_root
from aisteddfod_benchmarks.runner import run_evaluation


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a small Gemini API smoke test")
    parser.add_argument("--model", required=True, help="Gemini model ID available to your project")
    parser.add_argument("--rpm", type=float, required=True, help="Request limit for this run")
    parser.add_argument("--cases", type=int, choices=(1, 4), default=1)
    args = parser.parse_args()

    if not os.getenv("GEMINI_API_KEY"):
        parser.error("Set GEMINI_API_KEY before running this test")

    model = ModelConfig(
        "gemini-smoke", "Gemini smoke test", "openai_compatible", args.model,
        "GEMINI_API_KEY", "https://generativelanguage.googleapis.com/v1beta/openai",
        supports_seed=False,
    )
    root = project_root()
    suites, revision = load_suites()
    suite = next(suite for suite in suites if suite.id == "ccc-priod-ddull")
    suite = replace(suite, max_tokens=256)
    run_id, database, completed, errors = run_evaluation(
        models=[model], suites=[suite], root=root, techiaith_revision=revision,
        run_id=f"gemini-smoke-{uuid4().hex}", max_cases=args.cases,
        workers=args.cases, rpm=args.rpm,
    )
    with sqlite3.connect(database) as connection:
        saved = connection.execute(
            "SELECT COUNT(*) FROM results WHERE run_id = ? AND status = 'completed'",
            (run_id,),
        ).fetchone()[0]
    print(f"Saved {saved} completed results to {database}")
    if completed != args.cases or errors or saved != args.cases:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
