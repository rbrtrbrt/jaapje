import asyncio
from contextlib import asynccontextmanager

from google.genai import live
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.frames import CloseCode

from jaapje.agent import DEFAULT_MODEL, live_client
from jaapje.lifecycle import Cleanup, blocking


def test_live_session_closes_before_cleanup_deadline_without_peer_reply(monkeypatch):
    async def silent_peer(ws):
        await ws.recv()  # Live setup
        # Otherwise websockets automatically answers close frames, even outside recv().
        ws.transport.pause_reading()
        await ws.send('{"setupComplete": {}}')
        await ws.wait_closed()

    async def run():
        # Only the server gets an immediate timeout, to release the paused peer on test exit.
        async with serve(silent_peer, "127.0.0.1", 0, close_timeout=0) as server:
            port = server.sockets[0].getsockname()[1]
            connection = None

            @asynccontextmanager
            async def loopback(_uri, *, ssl, **kwargs):
                nonlocal connection
                async with connect(f"ws://127.0.0.1:{port}", proxy=None, **kwargs) as connection:
                    yield connection

            monkeypatch.setattr(live, "ws_connect", loopback)
            client = live_client("dummy-key")
            cleanup = Cleanup()
            try:
                session = client.aio.live.connect(model=DEFAULT_MODEL)
                async with asyncio.timeout(4):
                    await session.__aenter__()
                loop = asyncio.get_running_loop()
                started = loop.time()
                await cleanup.run("session close", session.__aexit__(None, None, None))
                elapsed = loop.time() - started
                close_code = connection.close_code
            finally:
                await cleanup.run("async client close", client.aio.aclose())
                await cleanup.run("client close", blocking(client.close))
            cleanup.finish()
            assert close_code == CloseCode.ABNORMAL_CLOSURE
            assert 1.9 <= elapsed < 3.5  # Two-second handshake, not immediate abort or outer guard.

    asyncio.run(run())
