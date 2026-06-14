"""[bold]Test script: verify PyAudio HAL works on this machine.[/]

Lists audio devices, records 3 seconds of audio, plays a test tone.
"""

import math
import struct
import sys
import time

from .audio import PLAYBACK_HARDWARE_RATE, AudioHAL


def generate_tone(frequency: float, duration: float, volume: float = 0.3) -> bytes:
    """Generate a sine wave tone as raw PCM bytes."""
    num_samples = int(PLAYBACK_HARDWARE_RATE * duration)
    samples = bytearray()
    for i in range(num_samples):
        value = int(volume * 32767 * math.sin(2 * math.pi * frequency * i / PLAYBACK_HARDWARE_RATE))
        samples.extend(struct.pack("<h", value))
    return bytes(samples)


def main() -> None:
    hal = AudioHAL()

    print("=== Audio HAL Test ===\n")

    print("Beschikbare audio apparaten:")
    for dev in hal.list_devices():
        icon = (
            "\U0001f3a4"
            if dev["max_input_channels"] > 0 and dev["max_output_channels"] == 0
            else "\U0001f50a"
            if dev["max_output_channels"] > 0 and dev["max_input_channels"] == 0
            else "\U0001f3a4\U0001f50a"
        )
        print(f"  {icon} [{dev['index']}] {dev['name']}")

    print("\n--- Opname test (3 seconden) ---")
    print("Spreek iets in...")
    sys.stdout.flush()
    start = time.time()
    audio = hal.record(duration=3.0)
    elapsed = time.time() - start
    print(f"  Opgenomen: {len(audio)} bytes in {elapsed:.2f}s ({len(audio) / elapsed:.0f} bytes/s)")

    print("\n--- Afspeeltest (toon) ---")
    tone = generate_tone(frequency=440, duration=0.5)
    hal.play(tone)
    time.sleep(0.1)
    hal.play(generate_tone(frequency=880, duration=0.3))
    print("  Toon afgespeeld.")

    hal.shutdown()
    print("\nHAL test geslaagd!")


if __name__ == "__main__":
    main()
