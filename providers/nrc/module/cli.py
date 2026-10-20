"""JSON CLI and persistent JSON-lines reader for the same seven voice tools."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
from pathlib import Path
from typing import Any, cast

from dotenv import load_dotenv

from .contracts import Json, NRCError
from .media import Media
from .player import Player
from .service import NRCProvider
from .source import Source
from .validation import TOOLS


def emit(value: Json) -> None:
    print(json.dumps(value, ensure_ascii=False), flush=True)


async def _run(args: argparse.Namespace) -> int:
    load_dotenv(args.env_file or ".env", override=False)
    root = Path(
        args.data_dir or os.environ.get("NRC_DATA_DIR", "~/.local/share/jaapje/nrc")
    ).expanduser()
    hal: Any = None
    if args.audio:
        from jaapje.audio import AudioConfig, AudioHAL

        hal = AudioHAL(AudioConfig())
        if args.output_device is not None:
            hal.set_output_device(args.output_device)
    source = Source(
        root,
        username=os.environ.get("NRC_USERNAME"),
        password=os.environ.get("NRC_PASSWORD"),
    )
    media = Media(root, source, api_key=os.environ.get("GEMINI_API_KEY"))
    provider = NRCProvider(source, media, Player(hal), root)
    event_task: asyncio.Task[None] | None = None
    try:
        if args.command == "call":
            arguments = json.loads(args.arguments)
            if not isinstance(arguments, dict):
                raise NRCError("nrc.argument", "Arguments must be a JSON object.")
            result = await provider.call(args.tool, cast(Json, arguments))
            if result.get("status") == "accepted":
                await provider.tasks[result["job_id"]]
                result = provider.jobs[result["job_id"]]["result"]
            emit(result)
            if args.audio:
                while provider.is_playing or provider.autoplay or provider.pending:
                    await asyncio.sleep(0.1)
            return 1 if "error" in result else 0

        async def events() -> None:
            while True:
                emit(await provider.events.get())

        event_task = asyncio.create_task(events(), name="nrc-cli-events")
        while line := await asyncio.to_thread(sys.stdin.readline):
            try:
                request = json.loads(line)
                if not isinstance(request, dict):
                    raise ValueError("Not an object")
                request = cast(Json, request)
                result = await provider.call(
                    str(request.get("tool", "")),
                    request.get("arguments", {}),
                    function_call_id=request.get("id"),
                )
                emit({"id": request.get("id"), **result})
            except ValueError, TypeError:
                emit(
                    NRCError(
                        "nrc.argument", "Expected a JSON object with tool and arguments."
                    ).envelope()
                )
        return 0
    finally:
        if event_task:
            event_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await event_task
        try:
            await provider.close()
        finally:
            if hal is not None:
                await asyncio.to_thread(hal.shutdown)


def main() -> int:
    parser = argparse.ArgumentParser(description="NRC edition reader: the seven Jaapje tools.")
    parser.add_argument(
        "--env-file", help="Private dotenv file (default .env; never passed to tools)"
    )
    parser.add_argument(
        "--data-dir", help="Private persistent storage; production should use the SSD"
    )
    parser.add_argument(
        "--audio", action="store_true", help="Enable actual AudioHAL speaker output"
    )
    parser.add_argument("--output-device", type=int, help="PyAudio output device index")
    commands = parser.add_subparsers(dest="command", required=True)
    call = commands.add_parser("call", help="Run a tool and await its job result")
    call.add_argument("tool", choices=TOOLS)
    call.add_argument("arguments", help="JSON object matching the tool schema")
    commands.add_parser("serve", help="Persistent JSONL input with asynchronous job events")
    try:
        return asyncio.run(_run(parser.parse_args()))
    except NRCError as exc:
        emit(exc.envelope())
        return 1
    except ValueError, OSError:
        emit(
            NRCError(
                "nrc.argument", "Invalid CLI input or inaccessible local configuration."
            ).envelope()
        )
        return 1
    except KeyboardInterrupt:
        return 130
