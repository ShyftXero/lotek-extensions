"""live-table.js in Chromium: rows that arrive must not disturb the reader, and no value becomes markup."""

from __future__ import annotations

import json

import pytest

playwright = pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright

from lotek_kit.assets import asset_text

MOUNT = """() => {
  document.body.innerHTML = '<div id="t"></div>';
  window.t = lotekLiveTable.mount(document.getElementById("t"), {
    storageKey: "test", label: "Things", defaultSort: { key: "n", dir: "asc" },
    columns: [{ key: "n", label: "No.", hrefKey: "url" }, { key: "name", label: "Name" },
              { key: "extra", label: "Extra", hidden: true }]
  });
}"""
HEADERS = "() => [...document.querySelectorAll('th')].map(th => th.dataset.key)"
NUMBERS = "() => [...document.querySelectorAll('tbody tr')].map(tr => tr.cells[0].textContent)"


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except playwright.Error as exc:
            pytest.skip(f"no browser: {exc}")
        yield browser
        browser.close()


@pytest.fixture
def page(browser):
    page = browser.new_page()
    # A real origin: localStorage is refused on about:blank.
    page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<body></body>"))
    page.goto("http://kit.test/")
    for name in ("reorder.js", "live-table.js"):
        page.add_script_tag(content=asset_text(name))
    # With a host that styles buttons, as every host does: `hidden` must still hide.
    page.add_style_tag(content=asset_text("live-table.css") + " :root body .btn { display: inline-block }")
    page.evaluate(MOUNT)
    yield page
    page.close()


def _add(page, *rows):
    page.evaluate("rows => window.t.upsert(rows)", list(rows))


def _row(n, **more):
    return {"id": f"r{n}", "n": n, "name": f"name {n}"} | more


def test_it_says_what_an_empty_table_means(page):
    message = page.locator(".lk-table-message")
    assert message.inner_text() == "Loading…"
    page.evaluate("window.t.message('Nothing yet.')")
    assert message.inner_text() == "Nothing yet."
    _add(page, _row(1))
    assert message.is_hidden() and page.locator(".lk-table-more").is_hidden()
    assert page.locator(".lk-table-count").inner_text() == "1 row"


def test_a_new_row_keeps_sort_order_columns_and_visibility(page):
    _add(page, _row(2), _row(10), _row(1))
    assert page.evaluate(NUMBERS) == ["1", "2", "10"]  # as numbers, not as text
    page.click("th[data-key=n] button")
    page.click("summary")
    page.get_by_role("checkbox", name="Extra").check()
    page.get_by_role("button", name="Move Extra earlier").click()
    page.get_by_role("checkbox", name="Name").uncheck()
    _add(page, _row(5, extra="new"))
    assert page.evaluate(HEADERS) == ["n", "extra"]
    assert page.evaluate(NUMBERS) == ["10", "5", "2", "1"]
    assert page.get_attribute("th[data-key=n]", "aria-sort") == "descending"
    page.evaluate(MOUNT)  # a reload
    _add(page, _row(1), _row(3))
    assert page.evaluate(HEADERS) == ["n", "extra"] and page.evaluate(NUMBERS) == ["3", "1"]


def test_an_update_keeps_the_focus_and_the_row_node(page):
    _add(page, _row(1, url="/a"), _row(3, url="/c"))
    page.focus("tbody tr:nth-child(2) a")
    _add(page, _row(2, url="/b"), _row(3, url="/c"))
    assert page.evaluate("document.activeElement.getAttribute('href')") == "/c"


SELECT = "node => getSelection().selectAllChildren(node)"
SELECTED = "getSelection().toString()"
FOCUSED = "document.activeElement.textContent"


def test_a_changed_cell_leaves_the_focus_and_the_selection_in_its_row(page):
    _add(page, _row(1, url="/a"), _row(2, url="/b"))
    page.focus("tbody tr:nth-child(2) a")
    page.locator("tbody tr:nth-child(2) a").evaluate(SELECT)
    _add(page, _row(2, url="/b", name="changed"))
    assert page.locator("tbody tr").nth(1).inner_text().split() == ["2", "changed"]
    assert page.evaluate("document.activeElement.getAttribute('href')") == "/b"
    assert page.evaluate(SELECTED) == "2"


def test_a_changed_cell_keeps_the_focus_that_is_in_it(page):
    _add(page, _row(1, url="/a"))
    page.focus("tbody a")
    _add(page, _row(1, url="/other"))
    assert page.evaluate("document.activeElement.getAttribute('href')") == "/other"
    # A host may put something focusable into a cell, as lotek does with each time.
    page.evaluate("document.querySelector('tbody tr').cells[1].innerHTML = '<time tabindex=0>name 1</time>'")
    page.focus("tbody time")
    for name in ("later", "later still"):
        _add(page, _row(1, url="/other", name=name))
        assert page.evaluate(FOCUSED) == name


@pytest.mark.parametrize("reader", [1, 2, 3])
@pytest.mark.parametrize("moved, to", [(1, 9), (3, 0), (2, 9), (2, 0)])
def test_a_row_that_changes_its_place_leaves_the_focus_and_the_selection(page, reader, moved, to):
    _add(page, *[{"id": f"r{n}", "n": n, "name": f"name {n}", "url": f"/{n}"} for n in (1, 2, 3)])
    link = page.locator(f"tbody a[href='/{reader}']")
    link.focus()
    link.locator("xpath=../../td[2]").evaluate(SELECT)
    _add(page, {"id": f"r{moved}", "n": to, "name": f"name {moved}", "url": f"/{moved}"})
    numbers = [int(n) for n in page.evaluate(NUMBERS)]
    assert numbers == sorted(numbers) and to in numbers and len(numbers) == 3
    assert page.evaluate("document.activeElement.getAttribute('href')") == f"/{reader}"
    assert page.evaluate(SELECTED) == f"name {reader}"


def test_replace_removes_what_is_gone_and_keeps_the_rest(page):
    _add(page, _row(1, url="/a"), _row(2, url="/b"), _row(3, url="/c"))
    page.focus("tbody tr:nth-child(3) a")
    page.evaluate("rows => window.t.replace(rows)", [_row(3, url="/c"), _row(4, url="/d")])
    assert page.evaluate(NUMBERS) == ["3", "4"]
    assert page.locator(".lk-table-count").inner_text() == "2 rows"
    assert page.evaluate("document.activeElement.getAttribute('href')") == "/c"
    page.evaluate("window.t.replace([])")
    assert page.locator(".lk-table-message").is_visible()


def test_a_column_moves_with_the_keyboard_and_the_focus_follows(page):
    page.click("summary")
    button = page.get_by_role("button", name="Move No. later")
    button.focus()
    page.keyboard.press("Enter")
    assert page.evaluate(HEADERS) == ["name", "n"]
    assert page.evaluate("document.activeElement.getAttribute('aria-label')") == "Move No. later"
    page.keyboard.press("Enter")
    assert page.evaluate("document.activeElement.getAttribute('aria-label')") == "Move No. earlier"


def test_the_last_visible_column_cannot_be_hidden(page):
    page.click("summary")
    page.get_by_role("checkbox", name="Name").uncheck()
    assert page.get_by_role("checkbox", name="No.").is_disabled()


def test_a_value_is_text_and_only_a_same_origin_path_is_a_link(page):
    hostile = '<img src=x onerror="window.__xss=1">'
    links = ["/fine", "//evil.example", "/\\evil.example", "javascript:window.__xss=1", "https://evil.example", None]
    _add(page, *[_row(n, name=hostile, url=url) for n, url in enumerate(links)])
    assert page.locator("tbody a").count() == 1 and page.locator("tbody img").count() == 0
    assert page.locator("tbody tr").first.locator("td").nth(1).inner_text() == hostile
    assert page.evaluate("window.__xss") is None


def test_a_long_table_shows_a_part_and_says_so(page):
    _add(page, *[_row(n) for n in range(501)])
    assert page.locator("tbody tr").count() == 500
    more = page.locator(".lk-table-more")
    assert more.inner_text() == "Show more (1 not shown)"
    more.click()
    assert page.locator("tbody tr").count() == 501 and more.is_hidden()


@pytest.mark.parametrize("saved", [
    None, 5, {"order": 3, "hidden": "x", "sort": {"key": "gone"}},
    {"order": ["gone", "a", "a"], "hidden": ["a", "b"], "sort": None},
])
def test_a_saved_state_that_does_not_fit_falls_back(page, saved):
    state = page.evaluate(
        "saved => lotekLiveTable.restore(saved, [{key: 'a'}, {key: 'b'}], {key: 'a', dir: 'desc'})", saved)
    assert state == {"order": ["a", "b"], "hidden": [], "sort": {"key": "a", "dir": "desc"}}, json.dumps(saved)


def test_an_empty_value_sorts_last_in_both_directions(page):
    for direction in ("asc", "desc"):
        assert page.evaluate("dir => lotekLiveTable.compare(null, 1, dir)", direction) == 1
        assert page.evaluate("dir => lotekLiveTable.compare('a', '', dir)", direction) == -1
