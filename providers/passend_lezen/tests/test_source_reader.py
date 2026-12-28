"""ChromiumReader's DevTools conversation and local, synthetic reader DOM."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from providers.passend_lezen.module.source_models import (
    ArticleRef,
    Secret,
    SourceError,
    StorageError,
)
from providers.passend_lezen.module.source_reader import ChromiumReader, GroupRequest

URL = "https://apps.dedicon.nl/player/bpl/?url=https://resources.dedicon.nl/contentEKT/x/ncc.html"


class FakeBrowser:
    """Answers CDP calls; `Runtime.evaluate` answers come from `evaluations` in order."""

    def __init__(self, evaluations: list[Any], *, events: bool = True) -> None:
        self.sent: list[dict[str, Any]] = []
        self.evaluations = list(evaluations)
        self.inbox: asyncio.Queue[str] = asyncio.Queue()
        self.events = events
        self.closed = False
        self.transport = self

    async def send(self, message: str) -> None:
        request = json.loads(message)
        self.sent.append(request)
        method = request["method"]
        result: dict[str, Any] = {}
        if method == "Target.createTarget":
            result = {"targetId": "T1"}
        elif method == "Target.attachToTarget":
            result = {"sessionId": "S1"}
        elif method == "Runtime.evaluate":
            value = self.evaluations.pop(0)
            result = value if isinstance(value, dict) and "exceptionDetails" in value else {"result": {"value": value}}
        if self.events:
            await self.inbox.put(json.dumps({"method": "Page.frameNavigated", "params": {}}))
            await self.inbox.put(json.dumps({"id": 10_000, "result": {}}))
        await self.inbox.put(json.dumps({"id": request["id"], "result": result}))

    async def receive(self, timeout: float) -> str:
        return await asyncio.wait_for(self.inbox.get(), timeout)

    async def aclose(self) -> None:
        self.closed = True


def profile_root(tmp_path: Path) -> Path:
    root = tmp_path / "profiles"
    root.mkdir(mode=0o700)
    return root


def reader(tmp_path: Path, browser: FakeBrowser, seen: list[Path]) -> ChromiumReader:
    async def start(profile: Path) -> FakeBrowser:
        assert profile.is_dir() and profile.parent == tmp_path / "profiles"
        seen.append(profile)
        return browser

    return ChromiumReader(profile_root(tmp_path), start=start, load_timeout=1, group_timeout=1)


GROUPS = [
    GroupRequest(0, "Binnenland 002", (ArticleRef("d1e23", "First", "one.html", "d1e23"),), ("d1e23",)),
    GroupRequest(2, "Opinie 017", (ArticleRef("d1e55", "Second", "two.html", "d1e55"),), ("d1e55",)),
]
ARTICLE = {"articles": [{"fragment": "d1e23", "blocks": [], "full_text": ""}]}


@pytest.fixture
def local_reader(tmp_path: Path) -> tuple[ChromiumReader, Secret]:
    chromium = shutil.which("chromium")
    if chromium is None:
        pytest.skip("Chromium is required for local reader DOM navigation")
    page = tmp_path / "reader.html"
    page.write_text(
        """<!doctype html>
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'">
<button class="button-toolbar" onclick="draw()">Open Inhoudsopgave en bladwijzers</button>
<ul class="toc-list"></ul><div class="text-content"></div>
<script>
const groups = [
  {label: 'Binnenland 002', open: false, articles: [['A & B', 'Eerste'], ['A & B', 'Tweede']]},
  {label: 'Opinie 017', open: true, articles: [['Column', 'Derde']]}
];
const menu = document.querySelector('.toc-list');
function draw() {
  menu.innerHTML = groups.map(({label, open, articles}, i) => `
    <li class="toc-list__item--subsection--level-1">
      <button class="open-button ${open ? 'open-button--active' : ''}" data-group="${i}"></button>
      <button class="toc-list__section-button" data-group="${i}">${label}</button>
    </li>` + (open ? '<li><ul>' + articles.map(([title], j) => `
    <li class="toc-list__item--subsection--level-2">
      <button class="toc-list__section-button" data-group="${i}" data-entry="${j}">${title}</button>
    </li>`).join('') + '</ul></li>' : '')).join('');
}
menu.onclick = ({target}) => {
  const group = groups[target.dataset.group];
  if (target.classList.contains('open-button')) {
    group.open = !group.open;
    draw();  // Detach all rows; clicks on stale controls no longer reach the menu.
    return;
  }
  const [title, body] = group.articles[target.dataset.entry ?? 0];
  setTimeout(() => menu.replaceChildren(), 150);
  document.querySelector('.text-content').innerHTML = `
    <div class="article" id="story"><h2 class="articleTitle" id="shared"></h2><p>${body}</p></div>`;
  document.querySelector('.articleTitle').textContent = title.replaceAll('&', '&amp;');
};
</script>""",
        encoding="utf-8",
    )
    renderer = ChromiumReader(profile_root(tmp_path), executable=Path(chromium), load_timeout=3, group_timeout=2)
    return renderer, Secret(page.as_uri())


_NEWS = (
    ArticleRef("first", "A & B", "one.html", "shared"),
    ArticleRef("second", "A & B", "two.html", "shared"),
)
_COLUMN = ArticleRef("third", "Column", "three.html", "shared")


async def test_reader_selects_sibling_rows_after_expansion(local_reader: tuple[ChromiumReader, Secret]) -> None:
    renderer, url = local_reader
    groups = [
        GroupRequest(0, "Binnenland 002", _NEWS, ("second",)),
        GroupRequest(1, "Opinie 017", (_COLUMN,), ("third",)),
    ]
    rendered = await renderer.render(url, 2, groups)
    assert [
        [(article["anchor"], article["blocks"][-1]["text"]) for article in group["articles"]]
        for group in rendered
    ] == [[("second", "Tweede")], [("third", "Derde")]]


async def test_reader_rejects_sibling_from_next_group(local_reader: tuple[ChromiumReader, Secret]) -> None:
    renderer, url = local_reader
    wrong_group = GroupRequest(0, "Binnenland 002", (*_NEWS, _COLUMN), ("third",))
    with pytest.raises(SourceError) as error:
        await renderer.render(url, 2, [wrong_group])
    assert error.value.reason == "reader_article_navigation_mismatch"


async def test_render_navigates_in_an_attached_session_and_cleans_up(tmp_path: Path) -> None:
    browser = FakeBrowser([0, 3, ARTICLE, ARTICLE])
    seen: list[Path] = []
    result = await reader(tmp_path, browser, seen).render(Secret(URL), 3, GROUPS)
    assert result == [ARTICLE, ARTICLE]
    methods = [m["method"] for m in browser.sent]
    assert methods[:3] == ["Target.createTarget", "Target.attachToTarget", "Page.navigate"]
    assert methods[-1] == "Browser.close" and browser.closed
    navigate = browser.sent[2]
    assert navigate["sessionId"] == "S1" and navigate["params"]["url"] == URL
    assert sum(URL in json.dumps(m) for m in browser.sent) == 1
    group_calls = [m for m in browser.sent if "toc-list__section-button" in m["params"].get("expression", "")]
    assert ['"index": 0' in group_calls[0]["params"]["expression"], '"index": 2' in group_calls[1]["params"]["expression"]] == [True, True]
    assert all(m["params"]["awaitPromise"] for m in group_calls)
    assert not seen[0].exists()


async def test_contents_menu_of_another_size_is_a_structure_mismatch(tmp_path: Path) -> None:
    browser = FakeBrowser([5])
    seen: list[Path] = []
    with pytest.raises(SourceError) as error:
        await reader(tmp_path, browser, seen).render(Secret(URL), 3, GROUPS)
    assert error.value.reason == "reader_structure_mismatch"
    assert browser.closed and not seen[0].exists()


async def test_group_script_errors_fail_without_echoing_the_url(tmp_path: Path) -> None:
    browser = FakeBrowser([3, {"error": "toc_label_mismatch"}])
    with pytest.raises(SourceError) as error:
        await reader(tmp_path, browser, []).render(Secret(URL), 3, GROUPS)
    assert error.value.reason == "reader_toc_label_mismatch"
    assert "dedicon" not in str(error.value)


async def test_script_exception_is_a_reader_failure(tmp_path: Path) -> None:
    browser = FakeBrowser([3, {"exceptionDetails": {"text": URL}}])
    with pytest.raises(SourceError) as error:
        await reader(tmp_path, browser, []).render(Secret(URL), 3, GROUPS)
    assert error.value.reason == "reader_script_failed" and URL not in str(error.value)


async def test_reader_that_never_shows_contents_times_out(tmp_path: Path) -> None:
    browser = FakeBrowser([0] * 50, events=False)
    with pytest.raises(SourceError) as error:
        await ChromiumReader(profile_root(tmp_path), start=lambda _p: _ready(browser), load_timeout=0.3).render(
            Secret(URL), 3, GROUPS
        )
    assert error.value.reason == "reader_timeout"


async def _ready(browser: FakeBrowser) -> FakeBrowser:
    return browser


async def test_non_private_profile_root_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "shared"
    root.mkdir(mode=0o755)
    root.chmod(0o755)
    with pytest.raises(StorageError):
        await ChromiumReader(root, start=lambda _p: _ready(FakeBrowser([]))).render(Secret(URL), 1, GROUPS)


@pytest.mark.parametrize("operation", ["send", "receive"])
async def test_reader_transport_failures_are_sanitized_and_cleanup_profiles(tmp_path: Path, operation: str) -> None:
    class BrokenBrowser(FakeBrowser):
        async def send(self, message: str) -> None:
            if operation == "send":
                raise OSError(URL)
            await super().send(message)

        async def receive(self, timeout: float) -> str:
            raise OSError(URL)

    browser = BrokenBrowser([])
    seen: list[Path] = []
    with pytest.raises(SourceError) as error:
        await reader(tmp_path, browser, seen).render(Secret(URL), 3, GROUPS)
    assert error.value.reason == "reader_transport"
    assert URL not in str(error.value) and error.value.__cause__ is None
    assert browser.closed and not seen[0].exists()


async def test_reader_launch_timeout_cleans_up_the_private_profile(tmp_path: Path) -> None:
    seen: list[Path] = []

    async def stalled_start(profile: Path) -> FakeBrowser:
        seen.append(profile)
        await asyncio.Event().wait()
        return FakeBrowser([])

    renderer = ChromiumReader(profile_root(tmp_path), start=stalled_start, launch_timeout=0.01)
    with pytest.raises(SourceError) as error:
        await asyncio.wait_for(renderer.render(Secret(URL), 3, GROUPS), timeout=0.5)
    assert error.value.reason == "reader_timeout"
    assert len(seen) == 1 and not seen[0].exists()
