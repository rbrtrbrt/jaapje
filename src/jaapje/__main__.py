"""Entry point: python -m jaapje"""

import argparse
import asyncio
import logging
import os
import signal
import sys
from pathlib import Path

from dotenv import load_dotenv
from google.genai import types

from .agent import JaapjeAgent, VadConfig
from .audio import AudioHAL, PlaybackSpeechGate
from .calibration import GATE_THRESHOLD_ENV_KEY
from .config import GateConfig, HardwareConfig
from .tools import create_registry
from .usb_watchdog import find_alsa_capture_device, probe_capture_health
from .xvf import XVFPreflightError, preflight_hardware

logger = logging.getLogger("jaapje")

ENV_PATH = Path(__file__).parent.parent.parent / ".env"
PERSONALITY_PATH = Path(__file__).parent.parent.parent / "personality.txt"


def resolve_device(hal: AudioHAL, value: str) -> int:
    """Accept a device index or a name fragment (e.g. "XVF3800") and resolve to an index."""
    try:
        return int(value)
    except ValueError:
        return hal.find_device(value)


def resolve_xvf_host_path(cli_value: str | None) -> Path:
    """--xvf-host-path, then XVF_HOST_PATH, then HardwareConfig's own default
    (jaapje's flat tools/xvf3800/xvf_host)."""
    if cli_value is not None:
        return Path(cli_value).expanduser()
    env_value = os.getenv("XVF_HOST_PATH")
    if env_value is not None:
        return Path(env_value).expanduser()
    return HardwareConfig().xvf_host_path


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
        "--no-barge-in-gate",
        action="store_true",
        help="disable PlaybackSpeechGate entirely — forward every captured "
        "frame unfiltered (no residual-echo suppression at all)",
    )
    parser.add_argument(
        "--gate-threshold-dbfs",
        type=float,
        default=float(os.getenv(GATE_THRESHOLD_ENV_KEY, "-26.0")),
        help="dBFS level a 40ms frame must reach to count as active speech "
        f"(default: -26.0, then {GATE_THRESHOLD_ENV_KEY} in .env — see "
        "scripts/calibrate.py)",
    )
    parser.add_argument(
        "--gate-window-ms",
        type=int,
        default=int(os.getenv("JAAPJE_GATE_WINDOW_MS", "600")),
        help="sliding window over which active frames are counted "
        "(default: 600, then JAAPJE_GATE_WINDOW_MS in .env)",
    )
    parser.add_argument(
        "--gate-min-active-ms",
        type=int,
        default=int(os.getenv("JAAPJE_GATE_MIN_ACTIVE_MS", "280")),
        help="active frame duration within the window required to open the "
        "gate (default: 280, then JAAPJE_GATE_MIN_ACTIVE_MS in .env)",
    )
    parser.add_argument(
        "--gate-preroll-ms",
        type=int,
        default=int(os.getenv("JAAPJE_GATE_PREROLL_MS", "800")),
        help="captured audio retained and released once the gate opens, so "
        "Gemini hears the start of real speech instead of just what's left "
        "after confirmation (default: 800, then JAAPJE_GATE_PREROLL_MS in .env)",
    )
    parser.add_argument(
        "--xvf-host-path",
        default=None,
        help="path to the pinned xvf_host executable (then XVF_HOST_PATH env "
        "var, then tools/xvf3800/xvf_host)",
    )
    args = parser.parse_args()

    level = logging.DEBUG if os.getenv("JAAPJE_DEBUG") else logging.INFO
    logging.basicConfig(level=level, format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")

    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        logger.error("GEMINI_API_KEY is niet ingesteld in .env")
        sys.exit(1)

    hardware_config = HardwareConfig(xvf_host_path=resolve_xvf_host_path(args.xvf_host_path))
    try:
        preflight = preflight_hardware(hardware_config)
    except XVFPreflightError as exc:
        logger.error("[Jaapje] XVF3800 preflight mislukt: %s", exc)
        sys.exit(1)
    logger.info(
        "[Jaapje] XVF3800 preflight OK: firmware %s, host_tool revision %s",
        ".".join(str(part) for part in preflight.report.firmware),
        preflight.report.host_tool_revision,
    )

    # A wedged XVF3800 capture endpoint (found live 2026-08-14) reliably
    # fails a direct arecord read — the control-plane preflight above can't
    # catch it, since it only exercises the separate HID interface. See
    # usb_watchdog.py's module docstring for why this probes independently
    # rather than relying on jaapje's own PyAudio stream. Read-only, like
    # the preflight above: on failure this never attempts a fix itself —
    # see scripts/xvf3800_watchdog.py.
    alsa_device = find_alsa_capture_device()
    if alsa_device is None:
        logger.error("[Jaapje] Kon geen ALSA-opnameapparaat voor de XVF3800 vinden")
        sys.exit(1)
    capture_health = probe_capture_health(alsa_device)
    if not capture_health.healthy:
        logger.error(
            "[Jaapje] XVF3800 opname reageert niet (%s): %s. Koppel de USB-kabel "
            "los en opnieuw aan, of draai scripts/xvf3800_watchdog.py --reset.",
            alsa_device,
            capture_health.detail,
        )
        sys.exit(1)
    logger.info("[Jaapje] XVF3800 opname OK (%s)", alsa_device)

    hal = AudioHAL()
    gate = None
    if not args.no_barge_in_gate:
        gate = PlaybackSpeechGate(
            GateConfig(
                threshold_dbfs=args.gate_threshold_dbfs,
                window_ms=args.gate_window_ms,
                min_active_ms=args.gate_min_active_ms,
                preroll_ms=args.gate_preroll_ms,
            )
        )
    logger.info(
        "[Jaapje] Barge-in gate: %s",
        f"enabled (threshold={args.gate_threshold_dbfs}dBFS, window={args.gate_window_ms}ms, "
        f"min_active={args.gate_min_active_ms}ms, preroll={args.gate_preroll_ms}ms)"
        if gate is not None
        else "disabled",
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
        gate=gate,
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
