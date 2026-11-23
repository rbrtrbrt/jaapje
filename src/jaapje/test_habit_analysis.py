"""Administrator-selected, real-Gemini extraction inspection; NEVER publishes.

Example: task test-habit-analysis -- --log-dir tests/fixtures/habit_analysis/logs \
    --memory-root tests/fixtures/habit_analysis/memory --until 2026-10-20
"""

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Sequence
from dataclasses import asdict
from datetime import date, datetime, time
from pathlib import Path

from dotenv import load_dotenv
from google import genai

from .habit_extraction import (
    DEFAULT_MODEL,
    LOCAL_ZONE,
    MISSION_PATH,
    ExtractionConfig,
    ExtractionFailed,
    MissionError,
    extract_habits,
    read_mission,
    reconstruct_log,
)
from .memory import HabitsUnreadable, MemoryStore, merge_habits
from .transcript import read_transcripts


def _midnight(day: date | None) -> datetime | None:
    return None if day is None else datetime.combine(day, time.min, LOCAL_ZONE)


async def run(args: argparse.Namespace) -> int:
    # Mission failure happens before any client/network activity.
    try:
        mission = read_mission(args.mission.expanduser())
    except MissionError as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    snapshot = MemoryStore(args.memory_root.expanduser(), args.memory_state_dir).read_habits()
    if isinstance(snapshot, HabitsUnreadable):
        print(f"FAILED: habits unreadable ({snapshot.reason})", file=sys.stderr)
        return 1
    try:
        log = reconstruct_log(
            read_transcripts(
                args.log_dir.expanduser(),
                since=_midnight(args.since),
                until=_midnight(args.until),
            )
        )
    except OSError:
        print("FAILED: diagnostic log directory unreadable", file=sys.stderr)
        return 1
    print(
        "WARNING: supplied log text and habit memory are sent to Gemini. No habits will be written."
    )
    print(
        json.dumps(
            {
                "completed_user_turns": log.completed_user_turns,
                "source_dates": sorted(map(str, log.source_dates)),
                "skipped_log_lines": log.skipped_lines,
                "sequence_gaps": log.sequence_gaps,
                "damaged_turns": log.damaged_turns,
                "model": args.model,
            },
            ensure_ascii=False,
        )
    )
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        print("FAILED: GEMINI_API_KEY is not set", file=sys.stderr)
        return 1
    client = genai.Client(api_key=api_key)
    try:
        extraction = await extract_habits(
            client,
            snapshot,
            log,
            mission,
            args.current_date,
            ExtractionConfig(args.model, args.timeout, args.max_prompt_chars),
        )
    finally:
        try:
            await client.aio.aclose()
        finally:
            client.close()
    if isinstance(extraction, ExtractionFailed):
        print(f"FAILED: {extraction.reason}", file=sys.stderr)
        return 1
    print("\nVALIDATED CANDIDATES (operations remain proposals)")
    for observation in extraction.observations:
        fields = asdict(observation) | {"prompted": sorted(observation.prompted)}
        print(json.dumps(fields, ensure_ascii=False, default=str))
    print("\nREJECTED CANDIDATES")
    for rejection in extraction.rejections:
        print(json.dumps(asdict(rejection), ensure_ascii=False))
    plan = merge_habits(snapshot, extraction.observations, args.until)
    print("\nDRY-RUN MERGE (not published)")
    for rejection in plan.rejections:
        print(json.dumps(asdict(rejection), ensure_ascii=False))
    for topic, text in plan.texts.items():
        print(f"\n--- {topic} ---\n{text}")
    print(
        "\nSUMMARY "
        + json.dumps(
            {
                "chunks": extraction.chunks,
                "validated": len(extraction.observations),
                "rejected": len(extraction.rejections),
                "rejection_counts": extraction.rejection_counts(),
                "merge_accepted": list(plan.accepted),
                "merge_rejection_counts": plan.rejection_counts(),
                "would_change_topics": sorted(plan.texts),
                "published": False,
            },
            ensure_ascii=False,
        )
    )
    return 0


def main(argv: Sequence[str] | None = None) -> None:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log-dir", type=Path, required=True, help="diagnostic-*.jsonl directory")
    parser.add_argument("--since", type=date.fromisoformat, help="inclusive Europe/Amsterdam date")
    parser.add_argument(
        "--until",
        type=date.fromisoformat,
        default=datetime.now(LOCAL_ZONE).date(),
        help="exclusive source-date cutoff",
    )
    parser.add_argument(
        "--current-date",
        type=date.fromisoformat,
        default=datetime.now(LOCAL_ZONE).date(),
        help="run date, not evidence",
    )
    parser.add_argument("--mission", type=Path, default=MISSION_PATH)
    parser.add_argument(
        "--memory-root",
        type=Path,
        default=Path(os.getenv("JAAPJE_MEMORY_ROOT") or MISSION_PATH.parent / "memory"),
    )
    parser.add_argument(
        "--memory-state-dir",
        type=Path,
        default=Path(s) if (s := os.getenv("JAAPJE_MEMORY_STATE_DIR")) else None,
    )
    parser.add_argument("--model", default=DEFAULT_MODEL, help="non-Live Gemini text model")
    parser.add_argument(
        "--timeout", type=float, default=120.0, help="seconds per chunk; no retries"
    )
    parser.add_argument(
        "--max-prompt-chars",
        type=int,
        default=400_000,
        help="whole-prompt context budget, including repeated memory",
    )
    args = parser.parse_args(argv)
    if args.since is not None and args.since >= args.until:
        parser.error("--since must precede --until")
    raise SystemExit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
