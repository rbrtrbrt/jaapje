"""Entry point: python -m jaapje"""

import argparse
import asyncio
import logging
import os
import signal
import sys
from pathlib import Path

from dotenv import load_dotenv

from .agent import JaapjeAgent
from .audio import AudioHAL
from .tools import create_registry

logger = logging.getLogger("jaapje")

ENV_PATH = Path(__file__).parent.parent.parent / ".env"
PERSONALITY_PATH = Path(__file__).parent.parent.parent / "personality.txt"


async def main_async() -> None:
    load_dotenv(ENV_PATH)

    parser = argparse.ArgumentParser(description="Jaapje — voice-first AI assistant")
    parser.add_argument("--input-device", type=int, default=None, help="Audio input device index")
    parser.add_argument("--output-device", type=int, default=None, help="Audio output device index")
    args = parser.parse_args()

    level = logging.DEBUG if os.getenv("JAAPJE_DEBUG") else logging.INFO
    logging.basicConfig(level=level, format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")

    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        logger.error("GEMINI_API_KEY is niet ingesteld in .env")
        sys.exit(1)

    hal = AudioHAL()
    personality = PERSONALITY_PATH.read_text(encoding="utf-8")

    agent = JaapjeAgent(
        hal=hal, registry=create_registry(), api_key=api_key, personality_prompt=personality
    )
    agent.print_devices()

    if args.input_device is not None:
        agent.set_input_device(args.input_device)
    if args.output_device is not None:
        agent.set_output_device(args.output_device)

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
