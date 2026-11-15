"""Entry point: python -m jaapje"""

import argparse
import asyncio
import json
import logging
import os
import signal
from importlib.metadata import version
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import types

from providers.nrc.module.media import Media
from providers.nrc.module.player import Player
from providers.nrc.module.service import NRCProvider
from providers.nrc.module.source import Source

from .admin import DEFAULT_INTERFACE, DEFAULT_PORT, AdminPanel
from .agent import DEFAULT_MODEL, JaapjeAgent, VadConfig
from .audio import AudioConfig, AudioHAL, PlaybackSpeechGate
from .calibration import GATE_THRESHOLD_ENV_KEY
from .config import ConfigurationError, GateConfig, HardwareConfig
from .console import ConsoleSink
from .habit_analysis import HabitAnalysis
from .habit_extraction import DEFAULT_MODEL as ANALYSIS_MODEL
from .habit_extraction import MISSION_PATH, ExtractionConfig
from .health import RuntimeHealth
from .lifecycle import Cleanup, blocking
from .memory import MemoryStore, MemoryWorker
from .tools import create_registry
from .transcript import (
    ConversationTranscript,
    TranscriptConfig,
    TranscriptWriter,
    disabled_snapshot,
)
from .usb_watchdog import find_alsa_capture_device, probe_capture_health
from .xvf import AECConvergenceMonitor, XVFPreflightError, preflight_hardware

logger = logging.getLogger("jaapje")

ENV_PATH = Path(__file__).parent.parent.parent / ".env"
PERSONALITY_PATH = Path(__file__).parent.parent.parent / "personality.txt"
MEMORY_ROOT = Path(__file__).parent.parent.parent / "memory"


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
        "--model",
        default=os.getenv("JAAPJE_GEMINI_MODEL", DEFAULT_MODEL),
        help="Gemini Live model (then JAAPJE_GEMINI_MODEL in .env; "
        f"default: {DEFAULT_MODEL}); no automatic fallback",
    )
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
        "--playback-prebuffer-ms",
        type=int,
        default=800,
        help="model playback buffered before initial/restarted emission in ms "
        "(default: 800; 0 disables; independent of captured gate pre-roll)",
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
        help="ms of speech-like audio Gemini's VAD requires before committing to start-of-speech",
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
    parser.add_argument(
        "--memory-root",
        type=Path,
        default=Path(os.getenv("JAAPJE_MEMORY_ROOT") or MEMORY_ROOT),
        help="Markdown memory directory (then JAAPJE_MEMORY_ROOT in .env; "
        "default: the application's memory/ directory)",
    )
    parser.add_argument(
        "--memory-state-dir",
        type=Path,
        default=Path(state) if (state := os.getenv("JAAPJE_MEMORY_STATE_DIR")) else None,
        help="operational memory state, e.g. note-number allocation (then "
        "JAAPJE_MEMORY_STATE_DIR in .env; default: <memory root>/.state)",
    )
    parser.add_argument(
        "--habit-analysis-model",
        default=os.getenv("JAAPJE_HABIT_ANALYSIS_MODEL", ANALYSIS_MODEL),
        help="non-Live nightly text model; no automatic fallback or same-night retry",
    )
    parser.add_argument(
        "--habit-mission",
        type=Path,
        default=Path(os.getenv("JAAPJE_HABIT_MISSION") or MISSION_PATH),
        help="editable nightly scope guidance, read afresh every run",
    )
    persistence = parser.add_mutually_exclusive_group()
    persistence.add_argument(
        "--transcript-dir",
        type=Path,
        help="opt in to private JSONL text persistence in this directory (prefer SSD; "
        "30 days/100 MiB; not learning input)",
    )
    persistence.add_argument(
        "--diagnostic-log-dir",
        type=Path,
        help="SSD diagnostic profile: JSONL with tool events, 12 months/5 GB, the only "
        "learning input; requires --diagnostic-mount",
    )
    persistence.add_argument(
        "--no-transcripts",
        action="store_true",
        help="explicitly disable text persistence and learning (the default); "
        "memory reads stay enabled",
    )
    parser.add_argument(
        "--diagnostic-mount",
        type=Path,
        help="mount point (the SSD) that must hold --diagnostic-log-dir; if it is not "
        "mounted, nothing is logged (no SD-card fallback)",
    )
    admin = parser.add_mutually_exclusive_group()
    admin.add_argument(
        "--admin-interface",
        default=os.getenv("JAAPJE_ADMIN_INTERFACE", DEFAULT_INTERFACE),
        help="network interface whose IPv4 address the admin panel binds (then "
        f"JAAPJE_ADMIN_INTERFACE in .env; default: {DEFAULT_INTERFACE}); if it is absent "
        "the panel does not start (never another address)",
    )
    admin.add_argument(
        "--no-admin-panel",
        action="store_true",
        help="do not serve the admin panel",
    )
    parser.add_argument(
        "--admin-port",
        type=int,
        default=int(os.getenv("JAAPJE_ADMIN_PORT", str(DEFAULT_PORT))),
        help=f"admin panel TCP port (then JAAPJE_ADMIN_PORT in .env; default: {DEFAULT_PORT})",
    )
    args = parser.parse_args()

    try:
        transcript_config(args)  # Reject inconsistent flags before touching hardware.
        memory_store(args)
        await _run(args)
    except ConfigurationError as exc:
        parser.error(str(exc))


def memory_store(args: argparse.Namespace) -> MemoryStore:
    state_dir: Path | None = args.memory_state_dir
    try:
        return MemoryStore(
            args.memory_root.expanduser(), None if state_dir is None else state_dir.expanduser()
        )
    except ValueError as exc:
        raise ConfigurationError(str(exc)) from exc


def transcript_config(args: argparse.Namespace) -> TranscriptConfig | None:
    """The #34 opt-in transcript, the #49 SSD diagnostic profile, or neither."""
    if (args.diagnostic_log_dir is None) != (args.diagnostic_mount is None):
        raise ConfigurationError("--diagnostic-log-dir and --diagnostic-mount go together")
    if args.diagnostic_log_dir is not None:
        try:
            return TranscriptConfig.diagnostic(
                args.diagnostic_log_dir.expanduser(), args.diagnostic_mount.expanduser()
            )
        except ValueError as exc:
            raise ConfigurationError(str(exc)) from None
    if args.transcript_dir is not None:
        return TranscriptConfig(directory=args.transcript_dir.expanduser())
    return None


async def _run_monitored_session(
    agent: JaapjeAgent,
    convergence: AECConvergenceMonitor,
    analysis_task: asyncio.Task[None] | None = None,
) -> None:
    """Own hardware assurance across all provider sessions, including backoff."""
    agent.hal.set_model_audio_observer(convergence.observe)
    agent.health.aec_convergence("monitoring", emitted_seconds=convergence.emitted_seconds)

    async def check_convergence() -> None:
        try:
            emitted = await convergence.run()
        except Exception as exc:
            agent.health.aec_convergence("failed", emitted_seconds=convergence.emitted_seconds)
            agent.health.fault("aec_convergence_failure")
            logger.error("[Jaapje] AEC convergence failed: %s", exc)
            logger.info("[Health] %s", json.dumps(agent.health_snapshot(), sort_keys=True))
            agent.hal.clear_playback()
            agent.request_shutdown()
            raise
        agent.health.aec_convergence("converged", emitted_seconds=emitted)
        logger.info("[Jaapje] AEC converged after %.3fs emitted model audio", emitted)
        logger.info("[Health] %s", json.dumps(agent.health_snapshot(), sort_keys=True))

    monitor = asyncio.create_task(check_convergence(), name="aec-convergence")
    voice = asyncio.create_task(agent.run_session(), name="voice-runtime")
    primary: BaseException | None = None
    cleanup = Cleanup()
    try:
        watched = {monitor, voice}
        if analysis_task is not None:
            watched.add(analysis_task)
        while True:
            done, _ = await asyncio.wait(watched, return_when=asyncio.FIRST_COMPLETED)
            if analysis_task is not None and analysis_task in done:
                # Operator shutdown cancels (or, before it ran, stops) analysis
                # long before voice closes; keep supervising voice so its errors
                # stay primary. serve() returns only after request_shutdown().
                watched.remove(analysis_task)
                if not analysis_task.cancelled():
                    analysis_task.result()
            # Inspect hardware first even if voice completion races its result.
            if monitor in done:
                monitor.result()
                watched.remove(monitor)
            if voice in done:
                voice.result()
                break
    except BaseException as exc:
        primary = exc
    finally:
        agent.request_shutdown()
        if not voice.done():
            # Give the existing per-session cleanup stages their bounded chance
            # to finish before resorting to bounded task cancellation.
            await cleanup.run("voice runtime stop", asyncio.shield(voice), timeout=25.0)
        elif not voice.cancelled():
            error = voice.exception()
            if isinstance(error, Exception) and error is not primary:
                cleanup.errors.append(error)
        # Retrieve a monitor failure racing voice completion or cancellation.
        if monitor.done() and not monitor.cancelled():
            error = monitor.exception()
            if isinstance(error, Exception) and error is not primary:
                if primary is None or isinstance(primary, asyncio.CancelledError):
                    primary = error
                else:
                    cleanup.errors.append(error)
        await cleanup.tasks((monitor, voice))
    cleanup.finish(primary)


async def _run(args: argparse.Namespace) -> None:
    level = logging.DEBUG if os.getenv("JAAPJE_DEBUG") else logging.INFO
    console = ConsoleSink()
    console.setFormatter(logging.Formatter("%(asctime)s [%(name)s] %(levelname)s: %(message)s"))
    root = logging.getLogger()
    previous_handlers = root.handlers[:]
    previous_level = root.level
    root.handlers = [console]
    root.setLevel(level)
    health = RuntimeHealth()
    hal: AudioHAL | None = None
    writer: TranscriptWriter | None = None
    memory: MemoryWorker | None = None
    agent: JaapjeAgent | None = None
    nrc: NRCProvider | None = None
    source: Source | None = None
    media: Media | None = None
    panel: AdminPanel | None = None
    health_task: asyncio.Task[None] | None = None
    analysis: HabitAnalysis | None = None
    analysis_task: asyncio.Task[None] | None = None
    primary: BaseException | None = None
    cleanup = Cleanup()
    loop = asyncio.get_running_loop()
    current = asyncio.current_task()
    installed: list[signal.Signals] = []

    def stop() -> None:
        if analysis is not None:
            analysis.request_shutdown()
        if agent is not None:
            agent.request_shutdown()
        elif current is not None:
            current.cancel()

    try:
        hal = AudioHAL(AudioConfig(playback_prebuffer_ms=args.playback_prebuffer_ms))
        logger.info(
            "[Jaapje] Playback prebuffer: %dms (initial and confirmed-starvation restart; "
            "0 disables; independent of captured gate pre-roll)",
            args.playback_prebuffer_ms,
        )
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(signum, stop)
            installed.append(signum)
        api_key = os.getenv("GEMINI_API_KEY")
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is niet ingesteld in .env")
        personality = Path(os.getenv("PERSONALITY_PATH", str(PERSONALITY_PATH))).read_text(
            encoding="utf-8"
        )
        logger.info(
            "[Jaapje] Gemini model: %s; google-genai: %s", args.model, version("google-genai")
        )
        hardware_config = HardwareConfig(xvf_host_path=resolve_xvf_host_path(args.xvf_host_path))
        try:
            preflight = preflight_hardware(hardware_config)
        except XVFPreflightError as exc:
            logger.error("[Jaapje] XVF3800 preflight mislukt: %s", exc)
            raise
        logger.info(
            "[Jaapje] XVF3800 preflight OK: firmware %s, host_tool revision %s",
            ".".join(str(part) for part in preflight.report.firmware),
            preflight.report.host_tool_revision,
        )
        alsa_device = find_alsa_capture_device()
        if alsa_device is None:
            raise RuntimeError("Kon geen ALSA-opnameapparaat voor de XVF3800 vinden")
        capture_health = probe_capture_health(alsa_device)
        if not capture_health.healthy:
            raise RuntimeError(
                "XVF3800 opname reageert niet. Koppel USB opnieuw aan, of draai "
                "scripts/xvf3800_watchdog.py --reset."
            )
        logger.info("[Jaapje] XVF3800 opname OK (%s)", alsa_device)
        memory = MemoryWorker(memory_store(args))
        initialized = await memory.initialize()
        logger.info("[Jaapje] Geheugen: %s (%s)", args.memory_root, initialized.status)
        persistence = transcript_config(args)
        if persistence is not None:
            writer = TranscriptWriter(persistence)
        logger.info(
            "[Jaapje] Transcripts: %s; learning input %s",
            persistence.profile if persistence else "disabled",
            "enabled" if persistence and persistence.learning else "disabled",
        )
        analysis = HabitAnalysis(
            memory,
            persistence,
            lambda: genai.Client(api_key=api_key),
            health=health,
            mission=args.habit_mission.expanduser(),
            extraction_config=ExtractionConfig(model=args.habit_analysis_model),
        )
        await analysis.initialize()
        analysis_task = asyncio.create_task(analysis.serve(), name="habit-analysis")
        transcript = ConversationTranscript(writer)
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
        nrc_root = Path(
            os.getenv("NRC_DATA_DIR", str(Path.home() / ".local/share/jaapje/nrc"))
        ).expanduser()
        source = Source(
            nrc_root,
            username=os.getenv("NRC_USERNAME"),
            password=os.getenv("NRC_PASSWORD"),
        )
        media = Media(nrc_root, source, api_key=api_key)
        nrc = NRCProvider(source, media, Player(hal), nrc_root)
        agent = JaapjeAgent(
            hal=hal,
            registry=create_registry(memory, nrc),
            api_key=api_key,
            system_instruction=memory.instruction_provider(personality),
            model=args.model,
            gate=gate,
            vad_config=VadConfig(
                start_sensitivity=(
                    types.StartSensitivity.START_SENSITIVITY_LOW
                    if args.vad_start_sensitivity == "low"
                    else types.StartSensitivity.START_SENSITIVITY_HIGH
                ),
                prefix_padding_ms=args.vad_prefix_padding_ms,
                silence_duration_ms=args.silence_ms,
            ),
            health=health,
            transcript=transcript,
            console=console,
            memory=memory,
        )
        agent.print_devices()
        if args.input_device is not None:
            agent.set_input_device(resolve_device(hal, args.input_device))
        if args.output_device is not None:
            agent.set_output_device(resolve_device(hal, args.output_device))
        console.write(
            "\n=== Jaapje — Spraakgestuurd ===\n"
            "Spreek na de stijgende toon; een dalende toon betekent dat de microfoon dicht is. "
            "Ctrl+C om te stoppen."
        )
        if args.no_admin_panel:
            health.admin_panel("disabled")
        else:
            panel = AdminPanel(health, agent.health_snapshot, memory, analysis=analysis, loop=loop)
            panel.start(args.admin_interface, args.admin_port)
        health_task = asyncio.create_task(agent.report_health(), name="runtime-health")
        await _run_monitored_session(agent, preflight.convergence, analysis_task)
    except asyncio.CancelledError:
        # SIGINT/SIGTERM before session startup are also operator shutdown.
        pass
    except BaseException as exc:
        primary = exc
        health.fault("runtime_failure")
        logger.error("[Jaapje] Runtime gestopt (%s)", type(exc).__name__)
    finally:
        if analysis is not None:
            await cleanup.run("habit analysis", analysis.close(), timeout=7.0)
        if agent is not None:
            await cleanup.run("agent shutdown", agent.shutdown(), timeout=12.0)
        else:
            if nrc is not None:
                await cleanup.run("startup NRC cleanup", nrc.close())
            else:
                if media is not None:
                    await cleanup.run("startup media cleanup", media.close())
                if source is not None:
                    await cleanup.run("startup source cleanup", source.close())
            if hal is not None:
                await cleanup.run("startup audio cleanup", blocking(hal.shutdown))
        # Before memory: an in-flight panel page may still be reading storage.
        if panel is not None:
            await cleanup.run("admin panel", panel.close(), timeout=6.0)
        if health_task is not None:
            await cleanup.tasks((health_task,))
        if memory is not None:
            await cleanup.run("memory storage", memory.close())
        if writer is not None and not await writer.close():
            health.fault("transcript_failure")
            cleanup.errors.append(RuntimeError("transcript persistence or flush failed"))
        if cleanup.errors:
            health.increment("cleanup_failures", len(cleanup.errors))
        health.connection("stopped")
        snapshot = agent.health_snapshot(final=True) if agent else health.snapshot(final=True)
        snapshot["transcript"] = writer.snapshot() if writer else disabled_snapshot()
        snapshot["console"] = console.snapshot()
        logger.info("[Health] %s", json.dumps(snapshot, sort_keys=True))
        if agent is not None:
            logger.info("Tool calls uitgevoerd: %d", agent.tool_call_count)
        for signum in installed:
            loop.remove_signal_handler(signum)
        # Close output last: it cannot delay releasing audio, sessions or clients.
        if not await console.aclose():
            cleanup.errors.append(RuntimeError("console output failed or close timed out"))
        root.handlers = previous_handlers
        root.setLevel(previous_level)
        console.close()
    cleanup.finish(primary)


def main() -> None:
    try:
        asyncio.run(main_async())
    except Exception, KeyboardInterrupt:
        # The output sink may itself be blocked. Do not write synchronously here.
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
