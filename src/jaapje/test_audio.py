"""[bold]Test script: verify PyAudio HAL works on this machine.[/]

Lists audio devices, records 3 seconds of audio, plays a test tone.
"""

import asyncio
import math
import struct
import sys
import time

from .audio import CAPTURE_STALL_SECONDS, PLAYBACK_HARDWARE_RATE, AudioHAL


def generate_tone(frequency: float, duration: float, volume: float = 0.3) -> bytes:
    """Generate a sine wave tone as raw PCM bytes."""
    num_samples = int(PLAYBACK_HARDWARE_RATE * duration)
    samples = bytearray()
    for i in range(num_samples):
        value = int(volume * 32767 * math.sin(2 * math.pi * frequency * i / PLAYBACK_HARDWARE_RATE))
        samples.extend(struct.pack("<h", value))
    return bytes(samples)


def main() -> None:
    asyncio.run(_run())


async def _run() -> None:
    hal = AudioHAL()
    try:
        print("=== Audio HAL Test ===\n")
        print("Beschikbare audio apparaten:")
        for dev in hal.list_devices():
            print(f"  [{dev['index']}] {dev['name']}")

        device = hal.find_device("XVF3800")
        hal.set_input_device(device)
        hal.set_output_device(device)
        print("\nRoute: XVF3800, dezelfde full-duplex route als de toepassing.")
        print("--- Opname test (3 seconden, alleen in geheugen) ---")
        print("Begint over 5 seconden. Zeg dan: Dit is een korte microfoontest.")
        sys.stdout.flush()
        await asyncio.sleep(5)
        print("Spreek nu...")
        sys.stdout.flush()
        hal.start_input_stream()
        start = time.monotonic()
        received = 0
        target = 3 * hal.config.input_sample_rate * hal.config.sample_width
        async with asyncio.timeout(3.0 + CAPTURE_STALL_SECONDS):
            while received < target:
                captured = await hal.receive_capture()
                if captured.chunk.dropped_before:
                    raise RuntimeError("Audio capture dropped frames during the smoke test")
                received += len(captured.chunk.data)
        elapsed = time.monotonic() - start
        print(f"  Opgenomen: {received} bytes in {elapsed:.2f}s")

        print("\n--- Afspeeltest: twee korte tonen via XVF3800 ---")
        sys.stdout.flush()
        tone = (
            generate_tone(frequency=440, duration=0.5)
            + bytes(PLAYBACK_HARDWARE_RATE // 10 * hal.config.sample_width)
            + generate_tone(frequency=880, duration=0.3)
        )
        report = await hal.render_diagnostic(tone)
        if report.outcome != "completed":
            raise RuntimeError(f"Audio playback did not complete: {report.outcome}")
        print("  Tonen verwerkt door de uitvoercallback; controleer zelf of ze hoorbaar waren.")
    finally:
        hal.shutdown()
    print("\nHAL test geslaagd!")


if __name__ == "__main__":
    main()
