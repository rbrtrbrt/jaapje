"""Entry point: python -m jaapje"""

import argparse
import asyncio
import inspect
import json
import logging
import os
import signal
import time
from collections.abc import Awaitable, Callable
from importlib.metadata import version
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from google import genai
from google.genai import types

from .admin import (
    DEFAULT_INTERFACE,
    DEFAULT_PORT,
    RESTART_EXIT_STATUS,
    AdminPanel,
    AudioDiagnostics,
    LogRing,
    Route,
    RouteInfo,
    ToneFormat,
    ToneReport,
    capture_service_info,
)
from .agent import DEFAULT_MODEL, JaapjeAgent, VadConfig
from .announcements import AnnouncementKind, Announcer, load_announcements
from .audio import AudioConfig, AudioHAL, PlaybackSpeechGate
from .calibration import GATE_THRESHOLD_ENV_KEY
from .config import ConfigurationError, ContentConfig, GateConfig, HardwareConfig
from .console import ConsoleSink
from .content_host import ContentHost
from .content_runtime import ContentRuntime, open_content
from .conversation_archive import ArchiveConfig, ConversationArchive
from .habit_analysis import HabitAnalysis
from .habit_extraction import DEFAULT_MODEL as ANALYSIS_MODEL
from .habit_extraction import MISSION_PATH, ExtractionConfig
from .health import RuntimeHealth
from .lifecycle import Cleanup, blocking
from .memory import MemoryStore, MemoryWorker
from .outage import InternetMonitor, OutageController, tcp_reachable
from .provenance import CallContext
from .tools import create_registry
from .transcript import (
    ConversationTranscript,
    TranscriptBrowser,
    TranscriptConfig,
    TranscriptWriter,
    disabled_snapshot,
)
from .usb_watchdog import find_alsa_capture_device, probe_capture_health
from .wake_word import CachedLiveKitWakeWordDetector
from .xvf import AECConvergenceMonitor, XVFPreflightError, preflight_hardware

logger = logging.getLogger("jaapje")

ENV_PATH = Path(__file__).parent.parent.parent / ".env"
PERSONALITY_PATH = Path(__file__).parent.parent.parent / "personality.txt"
MEMORY_ROOT = Path(__file__).parent.parent.parent / "memory"
WAKE_MODEL = Path(__file__).resolve().parents[2] / "wakeword-training" / "jaapje.onnx"
WAKE_MEL = Path(__file__).resolve().parents[2] / "wakeword-training" / "melspectrogram.pinned.onnx"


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
        "--wake-model", type=Path,
        default=Path(os.getenv("JAAPJE_WAKE_MODEL", str(WAKE_MODEL))),
        help="cached wake classifier path (then JAAPJE_WAKE_MODEL)",
    )
    parser.add_argument(
        "--wake-mel", type=Path,
        default=Path(os.getenv("JAAPJE_WAKE_MEL", str(WAKE_MEL))),
        help="required pinned mel frontend (then JAAPJE_WAKE_MEL; never stock mel)",
    )
    parser.add_argument(
        "--wake-threshold", type=float,
        default=float(os.getenv("JAAPJE_WAKE_THRESHOLD", "0.4")),
        help="cached wake score threshold (then JAAPJE_WAKE_THRESHOLD; default 0.4)",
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
    parser.add_argument(
        "--conversation-recording-dir", type=Path,
        default=Path(os.environ["JAAPJE_CONVERSATION_RECORDING_DIR"])
        if os.getenv("JAAPJE_CONVERSATION_RECORDING_DIR") else None,
        help="private conversation audio directory; enables admin controls, not recording",
    )
    parser.add_argument(
        "--conversation-recording-mount", type=Path,
        default=Path(os.environ["JAAPJE_CONVERSATION_RECORDING_MOUNT"])
        if os.getenv("JAAPJE_CONVERSATION_RECORDING_MOUNT") else None,
        help="required SSD mount for conversation audio; no SD-card fallback",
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
    parser.add_argument("--data-dir", type=Path,
                        default=Path(os.environ["JAAPJE_DATA_DIR"]) if os.getenv("JAAPJE_DATA_DIR") else None,
                        help="explicit SSD instance root; enables local reading/music tools")
    parser.add_argument("--storage-mount", type=Path,
                        default=Path(os.getenv("JAAPJE_STORAGE_MOUNT", "/mnt/ssd")))
    parser.add_argument("--pl-data-dir", type=Path,
                        default=Path(os.environ["JAAPJE_PL_DATA_DIR"]) if os.getenv("JAAPJE_PL_DATA_DIR") else None)
    parser.add_argument("--music-state-dir", type=Path,
                        default=Path(os.environ["JAAPJE_MUSIC_STATE_DIR"]) if os.getenv("JAAPJE_MUSIC_STATE_DIR") else None)
    parser.add_argument("--music-root", type=Path,
                        default=Path(os.getenv("JAAPJE_MUSIC_ROOT", "/mnt/ssd/music")))
    parser.add_argument("--music-device",
                        default=os.getenv("JAAPJE_MUSIC_DEVICE", "USB Composite Device"))
    parser.add_argument("--cache-cap-percent", type=float,
                        default=float(os.getenv("JAAPJE_CACHE_CAP_PERCENT", "80")))
    parser.add_argument("--tts-authorized", choices=("true", "false"),
                        default=os.getenv("JAAPJE_TTS_AUTHORIZED", "false"),
                        help="administrator external-text-processing/spending authorization, not inferred from credentials")
    args = parser.parse_args()

    try:
        transcript_config(args)  # Reject inconsistent flags before touching hardware.
        recording_config(args)
        memory_store(args)
        content_config(args)
        await _run(args)
    except ConfigurationError as exc:
        parser.error(str(exc))


def content_config(args: argparse.Namespace) -> ContentConfig | None:
    if args.data_dir is None:
        return None
    if args.tts_authorized not in {"true", "false"}:
        raise ConfigurationError("JAAPJE_TTS_AUTHORIZED must be true or false")
    return ContentConfig(
        data_dir=args.data_dir.expanduser(),
        storage_mount=args.storage_mount.expanduser(),
        music_root=args.music_root.expanduser(),
        pl_data_dir=None if args.pl_data_dir is None else args.pl_data_dir.expanduser(),
        music_state_dir=None if args.music_state_dir is None else args.music_state_dir.expanduser(),
        music_device_name=args.music_device,
        tts_authorized=args.tts_authorized == "true",
        cache_cap_percent=args.cache_cap_percent,
    )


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


def recording_config(args: argparse.Namespace) -> ArchiveConfig | None:
    """Configure the mounted archive capability; persisted admin consent is separate."""
    directory, mount = args.conversation_recording_dir, args.conversation_recording_mount
    if (directory is None) != (mount is None):
        raise ConfigurationError(
            "--conversation-recording-dir and --conversation-recording-mount go together"
        )
    if directory is None:
        return None
    directory, mount = directory.expanduser(), mount.expanduser()
    if not directory.is_absolute() or not mount.is_absolute():
        raise ConfigurationError("conversation recording paths must be absolute")
    directory, mount = Path(os.path.abspath(directory)), Path(os.path.abspath(mount))
    if directory == mount or not directory.is_relative_to(mount):
        raise ConfigurationError("recording directory must be inside its mount point")
    try:
        return ArchiveConfig(directory=directory, mount_point=mount)
    except ValueError as exc:
        raise ConfigurationError(str(exc)) from None


async def _run_monitored_session(
    agent: JaapjeAgent,
    convergence: AECConvergenceMonitor,
    analysis_task: asyncio.Task[None] | None = None,
    *,
    before_audio: Callable[[], Awaitable[None]] | None = None,
    supervised_tasks: tuple[asyncio.Task[None], ...] = (),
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
        watched.update(supervised_tasks)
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
            for task in supervised_tasks:
                if task in done:
                    task.result()
                    watched.discard(task)
                    if not agent.is_shutdown:
                        raise RuntimeError(f"process task ended unexpectedly: {task.get_name()}")
            if voice in done:
                voice.result()
                break
    except BaseException as exc:
        primary = exc
    finally:
        agent.request_shutdown()
        if before_audio is not None:
            await cleanup.run("local services before audio", before_audio(), timeout=30.0)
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
        await cleanup.tasks((monitor, voice, *supervised_tasks))
        await cleanup.run("process audio shutdown", agent.shutdown(), timeout=12.0)
    cleanup.finish(primary)


async def probe_live(api_key: str, model: str) -> None:
    """Bounded recovery-only empty Live establishment; no audio, tools or cues."""
    client = genai.Client(api_key=api_key)
    cleanup = Cleanup()
    primary: BaseException | None = None
    try:
        async with asyncio.timeout(15.0):
            async with client.aio.live.connect(
                model=model,
                config=types.LiveConnectConfig(response_modalities=[types.Modality.AUDIO]),
            ):
                pass
    except BaseException as exc:
        primary = exc
    finally:
        await cleanup.run("probe async client", client.aio.aclose())
        await cleanup.run("probe client", blocking(client.close))
    cleanup.finish(primary)


async def _run(args: argparse.Namespace) -> None:
    level = logging.DEBUG if os.getenv("JAAPJE_DEBUG") else logging.INFO
    console = ConsoleSink()
    console.setFormatter(logging.Formatter("%(asctime)s [%(name)s] %(levelname)s: %(message)s"))
    root = logging.getLogger()
    previous_handlers = root.handlers[:]
    previous_level = root.level
    logs = LogRing(secrets=(os.environ[key] for key in (
        "GEMINI_API_KEY", "PASSEND_LEZEN_EMAIL", "PASSEND_LEZEN_PASSWORD",
        "NRC_USERNAME", "NRC_PASSWORD",
    ) if key in os.environ))
    root.handlers = [console, logs]
    root.setLevel(level)
    health = RuntimeHealth()
    hal: AudioHAL | None = None
    writer: TranscriptWriter | None = None
    recordings: ConversationArchive | None = None
    memory: MemoryWorker | None = None
    agent: JaapjeAgent | None = None
    host = ContentHost()
    activation_lock = asyncio.Lock()
    outage: OutageController | None = None
    internet_task: asyncio.Task[None] | None = None
    panel: AdminPanel | None = None
    transcript_browser: TranscriptBrowser | None = None
    health_task: asyncio.Task[None] | None = None
    analysis: HabitAnalysis | None = None
    analysis_task: asyncio.Task[None] | None = None
    content: ContentRuntime | None = None
    content_task: asyncio.Task[None] | None = None
    diagnostics: AudioDiagnostics | None = None
    restart_requested = False
    services_closed = False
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

    def request_restart() -> None:
        nonlocal restart_requested
        restart_requested = True
        stop()

    async def close_local_services() -> None:
        nonlocal services_closed
        if services_closed:
            return
        services_closed = True
        stages = Cleanup()
        if outage is not None:
            await stages.run("outage supervision", outage.close())
        if diagnostics is not None:
            await stages.run("audio diagnostics", diagnostics.close(), timeout=6)
        if panel is not None:
            await stages.run("admin panel", panel.close(), timeout=6)
        if transcript_browser is not None:
            await stages.run("transcript browser", blocking(transcript_browser.close))
        await stages.tasks(tuple(task for task in (internet_task, content_task) if task is not None))
        if content is not None:
            await stages.run("local content", content.close(), timeout=20)
        stages.finish()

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
        archive_config = recording_config(args)
        if archive_config is not None:
            recordings = ConversationArchive(archive_config)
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
        speech_hal = hal

        async def play_host_audio(pcm: bytes) -> None:
            duration = len(pcm) / 32_000
            speech_hal.enqueue_local_audio(pcm, 16000)
            try:
                await blocking(
                    lambda: speech_hal.flush_audio(timeout=duration + 2), timeout=duration + 3
                )
                if not speech_hal.model_audio_drained() or speech_hal.is_playing():
                    raise TimeoutError("host announcement did not physically drain")
            except BaseException:
                speech_hal.clear_playback()
                raise

        announcer = Announcer(load_announcements(), play_host_audio)
        outage = OutageController(
            host=host, announce=announcer,
            probe_live=lambda: probe_live(api_key, args.model),
            output_silent_for=hal.output_silent_for,
            activation_lock=activation_lock, clock=time.monotonic,
        )
        detector = CachedLiveKitWakeWordDetector(
            model_paths=[args.wake_model.expanduser()],
            mel_pinned_path=args.wake_mel.expanduser(),
            threshold=args.wake_threshold,
        )
        agent = JaapjeAgent(
            hal=hal,
            registry=create_registry(memory),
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
            detector=detector,
            host=host,
            outage=outage,
            activation_lock=activation_lock,
            repeat_guidance=lambda: announcer(AnnouncementKind.REPEAT),
            announce=announcer,
            recordings=recordings,
        )
        agent.print_devices()
        if args.input_device is not None:
            agent.set_input_device(resolve_device(hal, args.input_device))
        if args.output_device is not None:
            agent.set_output_device(resolve_device(hal, args.output_device))
        content_settings = content_config(args)
        if content_settings is not None:
            content = await open_content(
                content_settings, hal=hal, host=host, memory=memory, api_key=api_key,
            )
            content.music_tools.volume_only = agent.is_volume_only_request
            agent.extra_declarations.extend(content.install(agent.registry))
            content_task = asyncio.create_task(content.serve(agent), name="content-runtime")

        memory_owner = memory

        async def refresh_settings() -> None:
            if content is not None:
                await content.refresh_preferences()
                return
            pref = await memory_owner.effective_preference("speech_volume")
            if pref.status == "fallback":
                speech_hal.set_speech_gain(speech_hal.baseline_speech_gain)
            elif pref.status == "explicit" and isinstance(pref.value, (int, float)):
                speech_hal.set_speech_gain(float(pref.value))

        original_instruction = agent.system_instruction

        async def instruction_with_settings() -> str:
            if content is not None:
                content.projection.rebuild()
            await refresh_settings()
            return await original_instruction()

        agent.system_instruction = instruction_with_settings
        original_preference = agent.registry.get("setPreference")
        if original_preference is None:
            raise RuntimeError("canonical preference handler is missing")

        async def preference_with_settings(arguments: dict[str, Any], context: CallContext) -> object:
            response = original_preference(arguments, context)
            if inspect.isawaitable(response):
                response = await response
            await refresh_settings()
            return response

        agent.registry.register("setPreference", preference_with_settings)
        await refresh_settings()

        hifi = content.hifi if content is not None else hal.create_hifi_output(args.music_device)

        def diagnostic_routes() -> tuple[RouteInfo, ...]:
            speech = speech_hal.speech_output_snapshot()
            music_output = hifi.snapshot()
            return (
                RouteInfo("speech", str(speech.get("device") or "XVF3800"),
                          speech.get("available") is True, str(speech.get("reason")) if speech.get("reason") else None),
                RouteInfo("hifi", str(music_output.get("device") or args.music_device),
                          music_output.get("available") is True,
                          str(music_output.get("reason")) if music_output.get("reason") else None),
            )

        async def pause_for_diagnostic() -> None:
            host.pause()

        async def play_diagnostic(route: Route, pcm: bytes, fmt: ToneFormat) -> ToneReport:
            if route == "speech":
                return await speech_hal.render_diagnostic(pcm)
            try:
                frames = await hifi.render_diagnostic(
                    pcm, sample_rate=fmt.sample_rate, channels=fmt.channels, sample_width=fmt.sample_width
                )
                return ToneReport("completed", frames)
            except asyncio.CancelledError:
                hifi.stop()
                raise
            except Exception:
                return ToneReport("failed", 0, "output_unavailable")

        running_agent = agent
        diagnostics = AudioDiagnostics(
            routes=diagnostic_routes, conversation_active=lambda: running_agent.activation is not None,
            pause_content=pause_for_diagnostic, play_tone=play_diagnostic,
            activation_lock=activation_lock,
        )

        def runtime_state() -> dict[str, object]:
            return {
                "as_of": time.time(), "host": host.snapshot(),
                "conversation": running_agent.health_snapshot().get("connection"),
                "outage": outage.health_snapshot(),
                "content": content.snapshot() if content is not None else {"state": "not_configured"},
            }

        service_info = await asyncio.to_thread(capture_service_info, Path(__file__).resolve().parents[2])
        console.write(
            "\n=== Jaapje — Spraakgestuurd ===\n"
            "Zeg Jaapje om een gesprek te beginnen. Alleen na de stijgende toon is de "
            "verbinding klaar; na de dalende toon luistert Jaapje weer lokaal. Ctrl+C stopt."
        )
        async def admin_progress_snapshot() -> dict[str, Any]:
            if content is None:
                return {"status": "unavailable", "reason": "not_configured"}
            return content.provider.progress_snapshot()

        async def admin_correct_progress(entity_id: str, revision: int, state: str) -> dict[str, Any]:
            if content is None:
                return {"status": "unavailable", "reason": "not_configured"}
            return content.provider.correct_progress(
                entity_id=entity_id, expected_revision=revision, state=state,
            )

        if args.no_admin_panel:
            health.admin_panel("disabled")
        else:
            live_writer = writer
            transcript_browser = TranscriptBrowser(
                persistence,
                current_segment=(lambda: live_writer.current_segment)
                if live_writer is not None else None,
            )
            panel = AdminPanel(
                health, agent.health_snapshot, memory, analysis=analysis, loop=loop,
                logs=logs, runtime_state=runtime_state, service=service_info,
                request_restart=request_restart, diagnostics=diagnostics,
                progress_snapshot=admin_progress_snapshot if content is not None else None,
                correct_progress=admin_correct_progress if content is not None else None,
                recordings=recordings, transcripts=transcript_browser,
            )
            panel.start(args.admin_interface, args.admin_port)
        health_task = asyncio.create_task(agent.report_health(), name="runtime-health")
        internet_task = asyncio.create_task(
            InternetMonitor(tcp_reachable(), outage.report_failure).run(), name="internet-monitor"
        )
        await _run_monitored_session(
            agent, preflight.convergence, analysis_task, before_audio=close_local_services,
            supervised_tasks=tuple(task for task in (content_task, internet_task) if task is not None),
        )
    except asyncio.CancelledError:
        # SIGINT/SIGTERM before session startup are also operator shutdown.
        pass
    except BaseException as exc:
        primary = exc
        health.fault("runtime_failure")
        logger.error("[Jaapje] Runtime gestopt (%s)", type(exc).__name__)
    finally:
        await cleanup.run("local services", close_local_services(), timeout=30)
        if analysis is not None:
            await cleanup.run("habit analysis", analysis.close(), timeout=7.0)
        if agent is not None:
            await cleanup.run("agent shutdown", agent.shutdown(), timeout=12.0)
        else:
            if hal is not None:
                await cleanup.run("startup audio cleanup", blocking(hal.shutdown))
        # The panel/content owners were closed before final audio release.
        if health_task is not None:
            await cleanup.tasks((health_task,))
        if memory is not None:
            await cleanup.run("memory storage", memory.close())
        if writer is not None and not await writer.close():
            health.fault("transcript_failure")
            cleanup.errors.append(RuntimeError("transcript persistence or flush failed"))
        if recordings is not None and not await recordings.close():
            health.fault("conversation_recording_failure")
            cleanup.errors.append(RuntimeError("conversation recording persistence or flush failed"))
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
        logs.close()
    cleanup.finish(primary)
    if restart_requested:
        raise SystemExit(RESTART_EXIT_STATUS)


def main() -> None:
    try:
        asyncio.run(main_async())
    except Exception, KeyboardInterrupt:
        # The output sink may itself be blocked. Do not write synchronously here.
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
