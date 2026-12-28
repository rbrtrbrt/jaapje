"""Authorized Dedicon EKT reader rendered in headless system Chromium over CDP.

EKT content files carry an encrypted body that only the official reader renders. This
module does NOT decrypt anything: it opens the provider-issued reader capability in a
throwaway private Chromium profile, navigates its own contents menu group by group and
reads the rendered article DOM (`div.article` children) — the same text a speech-software
user gets. The capability URL is sent only over the local DevTools socket, never on a
command line, in logs or in errors; the profile directory is deleted after every use.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
import stat
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

from .source_models import ArticleRef, Secret, SourceError, StorageError

LOG = logging.getLogger("providers.passend_lezen.reader")

TOC_ITEMS = "li.toc-list__item--subsection--level-1"

# The reader can start with the contents pane hidden and closes it on article
# selection. Wait for the toolbar on initial load, then reopen only when needed.
_TOC_BUTTON = """[...document.querySelectorAll('button.button-toolbar')]
  .find(b => b.innerText.includes('Inhoudsopgave'))"""

_GROUP_SCRIPT = """
async ({index, label, articles, selected, timeoutMs, tocSize, groupSelector}, menuButton) => {
  const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim();
  const deadline = Date.now() + timeoutMs;
  const pause = () => new Promise(r => setTimeout(r, 100));
  const articleSelector = 'li.toc-list__item--subsection--level-2';
  const results = [];
  let currentFile = articles[0]?.content_file;
  for (let position = 0; position < articles.length; position++) {
    const ref = articles[position];
    if (!selected.includes(ref.anchor)) continue;
    // Each expansion can replace the menu. Level-2 rows follow their level-1
    // row in document order, not necessarily under the same DOM parent.
    let opened = false, expanded = false, control;
    while (true) {
      const rows = [...document.querySelectorAll(`${groupSelector},${articleSelector}`)];
      const groups = rows.filter(row => row.matches(groupSelector));
      if (!groups.length) {
        const button = menuButton();
        if (!opened && button) { button.click(); opened = true; }
      } else {
        if (groups.length !== tocSize) return {error: 'structure_mismatch'};
        const group = groups[index];
        const heading = group.querySelector('button.toc-list__section-button');
        if (!heading || !norm(heading.textContent).endsWith(label)) return {error: 'toc_label_mismatch'};
        const first = rows.indexOf(group) + 1;
        const end = groups[index + 1] ? rows.indexOf(groups[index + 1]) : rows.length;
        if (first < end) {
          if (end - first !== articles.length) return {error: 'article_navigation_mismatch'};
          control = rows[first + position].querySelector('button.toc-list__section-button');
          if (!control || !norm(control.textContent).endsWith(ref.title)) return {error: 'article_navigation_mismatch'};
          break;
        }
        if (!expanded) {
          const toggle = group.querySelector('button.open-button');
          if (!toggle) return {error: 'article_navigation_mismatch'};
          toggle.click();
          expanded = true;
        }
      }
      if (Date.now() > deadline) return {error: 'timeout'};
      await pause();
    }
    const previous = [...document.querySelectorAll('.text-content [id]')]
      .filter(e => e.id === ref.fragment).map(e => e.closest('div.article'));
    const fileChanged = currentFile !== ref.content_file;
    // The rendered title can contain a literal &amp; where the TOC has &.
    const expected = norm(ref.title);
    const escaped = expected.replaceAll('&', '&amp;');
    control.click();
    await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
    let container;
    while (true) {
      const matches = [...document.querySelectorAll('.text-content [id]')]
        .filter(e => e.id === ref.fragment)
        .map(e => e.closest('div.article'))
        .filter(e => e && (!fileChanged || !previous.includes(e))
          && [expected, escaped].includes(norm(e.querySelector('.articleTitle')?.textContent)));
      const unique = [...new Set(matches)];
      // The article may render before the old contents pane finishes closing.
      if (unique.length === 1 && !document.querySelector(groupSelector)) {
        container = unique[0]; break;
      }
      if (Date.now() > deadline) return {error: 'timeout'};
      await pause();
    }
    currentFile = ref.content_file;
    results.push({
      anchor: ref.anchor, content_file: ref.content_file, fragment: ref.fragment,
      container_id: container.id,
      blocks: [...container.children].map(c => ({
        tag: c.tagName.toLowerCase(),
        role: (typeof c.className === 'string' ? c.className : '').trim(),
        text: c.textContent || ''
      })),
      full_text: container.textContent || ''
    });
  }
  return {articles: results};
}
"""


@dataclass(frozen=True, slots=True)
class GroupRequest:
    index: int
    label: str
    articles: tuple[ArticleRef, ...]
    selected: tuple[str, ...]


class ReaderRenderer(Protocol):
    async def render(
        self, reader_url: Secret, toc_size: int, groups: Sequence[GroupRequest]
    ) -> list[Mapping[str, Any]]: ...


class CdpTransport(Protocol):
    async def send(self, message: str) -> None: ...

    async def receive(self, timeout: float) -> str: ...


class BrowserHandle(Protocol):
    transport: CdpTransport

    async def aclose(self) -> None: ...


def _failure(reason: str) -> SourceError:
    return SourceError("The authorized newspaper reader could not render the edition.", reason=reason, retry="later")


class CdpSession:
    """Request/response correlation over one DevTools browser connection."""

    def __init__(self, transport: CdpTransport, clock: Callable[[], float] = time.monotonic) -> None:
        self._transport = transport
        self._clock = clock
        self._next = 0

    async def call(
        self, method: str, params: Mapping[str, Any] | None = None, *, session: str | None = None, timeout: float = 30
    ) -> dict[str, Any]:
        self._next += 1
        message: dict[str, Any] = {"id": self._next, "method": method, "params": dict(params or {})}
        if session is not None:
            message["sessionId"] = session
        try:
            await asyncio.wait_for(self._transport.send(json.dumps(message)), timeout)
        except TimeoutError:
            raise _failure("reader_timeout") from None
        except Exception:
            raise _failure("reader_transport") from None
        deadline = self._clock() + timeout
        while True:
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise _failure("reader_timeout")
            try:
                raw = await self._transport.receive(remaining)
            except TimeoutError:
                raise _failure("reader_timeout") from None
            except Exception:
                raise _failure("reader_transport") from None
            try:
                reply = json.loads(raw)
            except ValueError:
                raise _failure("reader_protocol") from None
            if not isinstance(reply, dict) or cast(dict[str, Any], reply).get("id") != self._next:
                continue  # an event or a late reply to an abandoned call
            body = cast(dict[str, Any], reply)
            if "error" in body:
                # CDP error texts can echo request parameters such as the reader URL.
                raise _failure("reader_protocol")
            result = body.get("result")
            return cast(dict[str, Any], result) if isinstance(result, dict) else {}

    async def evaluate(self, expression: str, *, session: str, timeout: float, await_promise: bool = False) -> Any:
        result = await self.call(
            "Runtime.evaluate",
            {"expression": expression, "awaitPromise": await_promise, "returnByValue": True},
            session=session,
            timeout=timeout,
        )
        if "exceptionDetails" in result:
            raise _failure("reader_script_failed")
        value = result.get("result")
        return cast(dict[str, Any], value).get("value") if isinstance(value, dict) else None


class ChromiumReader:
    """Renders reader groups; every `render` call uses and then deletes a fresh profile."""

    def __init__(
        self,
        profile_root: Path,
        *,
        executable: Path = Path("/usr/bin/chromium"),
        launch_timeout: float = 30,
        load_timeout: float = 60,
        group_timeout: float = 20,
        start: Callable[[Path], Awaitable[BrowserHandle]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._profile_root = profile_root
        self._executable = executable
        self._launch_timeout = launch_timeout
        self._load_timeout = load_timeout
        self._group_timeout = group_timeout
        self._start = start or self._launch
        self._clock = clock

    async def render(
        self, reader_url: Secret, toc_size: int, groups: Sequence[GroupRequest]
    ) -> list[Mapping[str, Any]]:
        try:
            info = self._profile_root.lstat()
        except OSError as error:
            raise StorageError("The private reader profile root is unavailable.", reason="missing_directory") from error
        if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
            raise StorageError("The reader profile root must be a private directory.", reason="unsafe_directory")
        profile = Path(tempfile.mkdtemp(prefix="reader-", dir=self._profile_root))
        try:
            try:
                handle = await asyncio.wait_for(self._start(profile), self._launch_timeout)
            except TimeoutError:
                raise _failure("reader_timeout") from None
            try:
                return await self._render(CdpSession(handle.transport, self._clock), reader_url, toc_size, groups)
            finally:
                await handle.aclose()
        finally:
            shutil.rmtree(profile, ignore_errors=True)

    async def _render(
        self, cdp: CdpSession, reader_url: Secret, toc_size: int, groups: Sequence[GroupRequest]
    ) -> list[Mapping[str, Any]]:
        target = await cdp.call("Target.createTarget", {"url": "about:blank"})
        attached = await cdp.call("Target.attachToTarget", {"targetId": target.get("targetId"), "flatten": True})
        session = attached.get("sessionId")
        if not isinstance(session, str):
            raise _failure("reader_protocol")
        navigation = await cdp.call("Page.navigate", {"url": reader_url.reveal()}, session=session)
        if navigation.get("errorText"):
            raise _failure("reader_navigation_failed")
        deadline = self._clock() + self._load_timeout
        while True:
            count = await cdp.evaluate(
                f"document.querySelectorAll({json.dumps(TOC_ITEMS)}).length || ({_TOC_BUTTON} ? 'closed' : 0)",
                session=session, timeout=10,
            )
            if count == "closed" or (isinstance(count, int) and count > 0):
                break
            if self._clock() > deadline:
                raise _failure("reader_timeout")
            await asyncio.sleep(0.25)
        if count != "closed" and count != toc_size:
            raise _failure("reader_structure_mismatch")
        rendered: list[Mapping[str, Any]] = []
        for group in groups:
            arguments = json.dumps(
                {
                    "index": group.index,
                    "tocSize": toc_size,
                    "groupSelector": TOC_ITEMS,
                    "label": group.label,
                    "articles": [
                        {"anchor": a.anchor, "title": a.title, "content_file": a.content_file, "fragment": a.fragment}
                        for a in group.articles
                    ],
                    "selected": list(group.selected),
                    "timeoutMs": int(self._group_timeout * 1000),
                }
            )
            value = await cdp.evaluate(
                f"({_GROUP_SCRIPT})({arguments}, () => {_TOC_BUTTON})",
                session=session,
                timeout=self._group_timeout + 10,
                await_promise=True,
            )
            if not isinstance(value, dict):
                raise _failure("reader_protocol")
            result = cast(dict[str, Any], value)
            if result.get("error"):
                LOG.warning("Reader group %d failed: %s", group.index, result.get("error"))
                raise _failure(f"reader_{result['error']}")
            rendered.append(result)
        with contextlib.suppress(SourceError):
            await cdp.call("Browser.close", timeout=5)
        return rendered

    async def _launch(self, profile: Path) -> BrowserHandle:
        if not os.access(self._executable, os.X_OK):
            raise SourceError("Headless Chromium is not installed.", reason="renderer_unavailable")
        process = await asyncio.create_subprocess_exec(
            str(self._executable),
            "--headless=new",
            "--remote-debugging-port=0",
            "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-sync",
            "--disable-background-networking",
            "--mute-audio",
            "about:blank",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            port_file = profile / "DevToolsActivePort"
            deadline = self._clock() + self._launch_timeout
            while not port_file.exists():
                if process.returncode is not None or self._clock() > deadline:
                    raise SourceError("Headless Chromium did not start.", reason="renderer_unavailable")
                await asyncio.sleep(0.1)
            await asyncio.sleep(0.1)
            port, path = (port_file.read_text().splitlines() + ["", ""])[:2]
            if not port.isdigit() or not path.startswith("/devtools/browser/"):
                raise SourceError("Headless Chromium did not start.", reason="renderer_unavailable")
            return await _ChromiumHandle.connect(process, f"ws://127.0.0.1:{port}{path}")
        except BaseException:
            await _stop(process)
            raise


async def _stop(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(process.wait(), 5)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()


class _CurlTransport:
    def __init__(self, socket: Any) -> None:
        self._socket = socket

    async def send(self, message: str) -> None:
        await self._socket.send_str(message)

    async def receive(self, timeout: float) -> str:
        data = await asyncio.wait_for(self._socket.recv_str(), timeout)
        return cast(str, data)


class _ChromiumHandle:
    def __init__(self, process: asyncio.subprocess.Process, session: Any, socket: Any) -> None:
        self._process = process
        self._session = session
        self._socket = socket
        self.transport: CdpTransport = _CurlTransport(socket)

    @classmethod
    async def connect(cls, process: asyncio.subprocess.Process, url: str) -> _ChromiumHandle:
        from curl_cffi.requests import AsyncSession

        session: Any = AsyncSession()
        try:
            socket = await session.ws_connect(url)
        except Exception:
            await session.close()
            raise SourceError("Could not connect to headless Chromium.", reason="renderer_unavailable") from None
        return cls(process, session, socket)

    async def aclose(self) -> None:
        with contextlib.suppress(Exception):
            await self._socket.close()
        with contextlib.suppress(Exception):
            await self._session.close()
        await _stop(self._process)
