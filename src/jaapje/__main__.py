"""Entry point: python -m jaapje"""

import argparse
import asyncio
import logging
import os
import signal
import sys
from pathlib import Path
from typing import cast

from dotenv import load_dotenv
from google.genai import types
from speexdsp import EchoCanceller as SpeexEchoCanceller

from .aec import EchoCanceller as SoftwareEchoCanceller
from .aec import StreamingEchoCanceller
from .agent import JaapjeAgent, VadConfig
from .audio import PLAYBACK_HARDWARE_RATE, SAMPLE_WIDTH, AudioHAL
from .barge_in import BargeInPolicy, BargeInRung
from .tools import create_registry

logger = logging.getLogger("jaapje")

ENV_PATH = Path(__file__).parent.parent.parent / ".env"
PERSONALITY_PATH = Path(__file__).parent.parent.parent / "personality.txt"

SOFTWARE_AEC_FRAME_SIZE = 256
"""speexdsp frame size, samples — matches scripts/aec_probe.py's default."""
SOFTWARE_AEC_FILTER_LENGTH = 2048
"""speexdsp echo tail length, samples — matches scripts/aec_probe.py's default."""


def resolve_device(hal: AudioHAL, value: str) -> int:
    """Accept a device index or a name fragment (e.g. "XVF3800") and resolve to an index."""
    try:
        return int(value)
    except ValueError:
        return hal.find_device(value)


async def main_async() -> None:
    load_dotenv(ENV_PATH)

    parser = argparse.ArgumentParser(description="Jaapje — voice-first AI assistant")
    parser.add_argument(
        "--input-device",
        default=None,
        help="Audio input device index, or a name fragment (e.g. XVF3800) — "
        "prefer the name, since ALSA card indices shift across a USB re-plug",
    )
    parser.add_argument(
        "--output-device",
        default=None,
        help="Audio output device index, or a name fragment (e.g. XVF3800)",
    )
    parser.add_argument(
        "--barge-in-rung",
        choices=[rung.value for rung in BargeInRung],
        default=BargeInRung.TURN_GATED.value,
        help="Spike #22 §9 fallback ladder rung (default: turn_gated, today's "
        "behaviour — mic gated off while Jaapje plays or speaks)",
    )
    parser.add_argument(
        "--blanking-window-ms",
        type=float,
        default=200.0,
        help="§8 E2 — ms of mic audio dropped at the start of each playback "
        "burst under the 'blanked' rung",
    )
    parser.add_argument(
        "--vad-start-sensitivity",
        choices=["low", "high"],
        default="low",
        help="Gemini's own server-side VAD sensitivity for committing to "
        "'user started speaking' (default: low, to resist residual-echo blips)",
    )
    parser.add_argument(
        "--vad-prefix-padding-ms",
        type=int,
        default=400,
        help="ms of speech-like audio Gemini's VAD requires before committing "
        "to start-of-speech",
    )
    parser.add_argument(
        "--silence-ms",
        type=int,
        default=600,
        help="ms of server-side VAD silence needed to finish a user turn (default: 600)",
    )
    parser.add_argument(
        "--software-aec",
        action="store_true",
        help="Run a persistent speexdsp echo canceller in the production "
        "audio callback, using the exact mono chunk about to be played as "
        "the far reference — a second-stage cleanup on top of hardware AEC "
        "(streaming, unlike scripts/aec_probe.py's offline probe; §0.9 "
        "measured it live, still fails C1, see docs/spike-22-aec-plan.md). "
        "Only cancels echo on mic audio that the barge-in rung would "
        "forward anyway, so it has no effect under the default 'turn_gated' "
        "rung — pair with --barge-in-rung full to actually exercise it",
    )
    parser.add_argument(
        "--software-aec-filter-length",
        type=int,
        default=SOFTWARE_AEC_FILTER_LENGTH,
        help="speexdsp echo tail length, samples at 16kHz (default 2048 = "
        "128ms) — needs to cover the room's real echo path (speaker delay + "
        "reverb tail); too short and the filter can't model the echo no "
        "matter how well it adapts. Only meaningful with --software-aec",
    )
    args = parser.parse_args()

    level = logging.DEBUG if os.getenv("JAAPJE_DEBUG") else logging.INFO
    logging.basicConfig(level=level, format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")

    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        logger.error("GEMINI_API_KEY is niet ingesteld in .env")
        sys.exit(1)

    barge_in_policy = BargeInPolicy(
        rung=BargeInRung(args.barge_in_rung),
        blanking_window_seconds=args.blanking_window_ms / 1000.0,
    )
    software_aec = None
    if args.software_aec:
        canceller = cast(
            SoftwareEchoCanceller,
            SpeexEchoCanceller.create(
                SOFTWARE_AEC_FRAME_SIZE,
                args.software_aec_filter_length,
                PLAYBACK_HARDWARE_RATE,
                1,
                1,
            ),
        )
        software_aec = StreamingEchoCanceller(
            canceller, frame_bytes=SOFTWARE_AEC_FRAME_SIZE * SAMPLE_WIDTH
        )
    hal = AudioHAL(barge_in_policy=barge_in_policy, software_aec=software_aec)
    logger.info("[Jaapje] Barge-in rung: %s", barge_in_policy.rung.value)
    logger.info(
        "[Jaapje] Software AEC: %s",
        f"enabled (filter_length={args.software_aec_filter_length})" if software_aec else "disabled",
    )
    personality = PERSONALITY_PATH.read_text(encoding="utf-8")

    vad_sensitivity = (
        types.StartSensitivity.START_SENSITIVITY_LOW
        if args.vad_start_sensitivity == "low"
        else types.StartSensitivity.START_SENSITIVITY_HIGH
    )
    vad_config = VadConfig(
        start_sensitivity=vad_sensitivity,
        prefix_padding_ms=args.vad_prefix_padding_ms,
        silence_duration_ms=args.silence_ms,
    )
    agent = JaapjeAgent(
        hal=hal,
        registry=create_registry(),
        api_key=api_key,
        personality_prompt=personality,
        vad_config=vad_config,
    )
    agent.print_devices()

    if args.input_device is not None:
        agent.set_input_device(resolve_device(hal, args.input_device))
    if args.output_device is not None:
        agent.set_output_device(resolve_device(hal, args.output_device))

    loop = asyncio.get_running_loop()

    def _on_sigint() -> None:
        logger.info("\nAfsluiten...")
        loop.call_soon_threadsafe(agent.shutdown)

    loop.add_signal_handler(signal.SIGINT, _on_sigint)

    print("\n=== Jaapje — Spraakgestuurd ===\n")
    print("Spreek in de microfoon. Druk Ctrl+C om te stoppen.\n")
    print("Bijvoorbeeld: 'Jaapje, hoe laat is het?' of 'Wat is er in het nieuws?'\n")

    try:
        await agent.run_session()
    except asyncio.CancelledError:
        pass
    except Exception as e:
        logger.error("Onverwachte fout: %s", e)
    finally:
        agent.shutdown()
        logger.info("Tool calls uitgevoerd: %d", agent.tool_call_count)


def main() -> None:
    asyncio.run(main_async())


if __name__ == "__main__":
    main()
