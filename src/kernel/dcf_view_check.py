"""What the DCF page shows, read from its HTML, and the automated checks that it works.

``read`` gives one addressed line for each thing the owner sees: the KPI strip, the columns of the
default view, the side panel of each row, and the editable inputs. ``faults`` gives what is broken.
No model is called: a page with a fault is not worth a judge's opinion on how well it reads.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser

GRADE_KPI = "Grade & checks"  # the page shows the latest grade; a judge must not see it
KPIS = 5  # fair value, range, discount rate, Year-5 exit IRR, Year-10 exit IRR
EMPTY = "—"
_VOID = frozenset({"input", "br", "hr", "img", "meta", "link"})
_CITE_LEAK = re.compile(r"\[[fpsqte]:[\w.@-]+\]")
_RUN_LEAK = re.compile(r"\b(?:live\s+)?run\s+#\d+\b", re.IGNORECASE)
_RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_ACTUAL = re.compile(r"FY\d\dA")
_FORECAST = re.compile(r"FY\d\dE")
_EXIT_KPIS = frozenset({"Year-5 Exit IRR", "Year-10 Exit IRR"})
_FIRST_COL_SEL = re.compile(
    r"(?:(?:th|td)|:(?:is|where)\(\s*(?:th|td)(?:\s*,\s*(?:th|td))*\s*\)):first-child$"
    r"|:(?:is|where)\(\s*(?:th|td):first-child(?:\s*,\s*(?:th|td):first-child)*\s*\)$"
)


@dataclass
class _Node:
    tag: str
    attrs: dict[str, str]
    parts: list[_Node | str] = field(default_factory=list["_Node | str"])

    def walk(self) -> Iterator[_Node]:
        yield self
        for part in self.parts:
            if isinstance(part, _Node):
                yield from part.walk()

    def all(self, tag: str = "", *, cls: str = "", attr: str = "") -> list[_Node]:
        return [
            n
            for n in self.walk()
            if (not tag or n.tag == tag)
            and (not cls or cls in n.attrs.get("class", "").split())
            and (not attr or attr in n.attrs)
        ]

    def text(self) -> str:
        words = (p if isinstance(p, str) else p.text() for p in self.parts)
        return " ".join(" ".join(words).split())


class _Tree(HTMLParser):
    def __init__(self, html: str) -> None:
        super().__init__()
        self.root = _Node("", {})
        self.open = [self.root]
        self.feed(html)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _Node(tag, {k: v or "" for k, v in attrs})
        self.open[-1].parts.append(node)
        if tag not in _VOID:
            self.open.append(node)

    def handle_endtag(self, tag: str) -> None:
        for depth in range(len(self.open) - 1, 0, -1):
            if self.open[depth].tag == tag:
                del self.open[depth:]
                return

    def handle_data(self, data: str) -> None:
        self.open[-1].parts.append(data)


def _kpis(root: _Node) -> list[tuple[str, str, str]]:
    """The label, value and note of each KPI, without the one that shows a grade."""
    found: list[tuple[str, str, str]] = []
    for tile in root.all("div", cls="dcf-kpi"):
        shown = [n.text() for n in (*tile.all(cls="k-label"), *tile.all(cls="dcf-kpi-val"))]
        note = " ".join(n.text() for n in tile.all(cls="dcf-kpi-sub"))
        if len(shown) == 2 and shown[0] != GRADE_KPI:
            found.append((shown[0], shown[1], note))
    return found


def _tables(root: _Node) -> tuple[list[_Node], list[_Node]]:
    """The header cells and the rows of the model grid."""
    grids = root.all("table", cls="dcf-grid")
    return (grids[0].all("th"), grids[0].all("tr", attr="data-dcf-row")) if grids else ([], [])


def _cell(node: _Node) -> str:
    """A figure as the owner sees it, with the tier that its colored dot stands for."""
    tier = next((n.attrs.get("title", "") for n in node.all("span", cls="dcf-dot")), "")
    return f"{node.text()} ({tier})" if tier else node.text()


def read(html: str) -> dict[str, str]:
    """What the page shows in its default view, one line for each address."""
    root = _Tree(html).root
    out = {
        f"view:kpi:{n}": " | ".join(x for x in tile if x) for n, tile in enumerate(_kpis(root), 1)
    }
    heads, rows = _tables(root)
    for row in rows:
        key, cells = row.attrs["data-dcf-row"], row.all("td")
        shown = [cells[0].text()] if cells else []
        for head, cell in zip(heads[1:], cells[1:], strict=False):
            if "hidden" in cell.attrs:
                continue
            divider = "|| " if "dcf-divider" in cell.attrs.get("class", "").split() else ""
            shown.append(f"{divider}{head.text()}: {_cell(cell)}")
        out[f"view:row:{key}"] = "; ".join(shown)
    for panel in root.all("template"):
        name = panel.attrs.get("id", "").removeprefix("dcf-tpl-")
        out[f"view:panel:{name}"] = f"{panel.attrs.get('data-title', '')}: {panel.text()}"
    for bar in root.all("div", cls="dcf-ws-bar"):
        out["view:legend"] = bar.text()
    for facts in root.all("section", cls="dcf-facts"):
        out["view:computed"] = facts.text()
    for item in root.all("label", cls="dcf-yellow-item"):
        for entry in item.all("input"):
            key = entry.attrs.get("name", "").removeprefix("in:")
            out[f"view:input:{key}"] = f"{item.text()}: {entry.attrs.get('value') or 'blank'}"
    return out


def _kpi_faults(root: _Node, *, optional_kpis: Collection[str] = ()) -> Iterator[str]:
    kpis = _kpis(root)
    if len(kpis) != KPIS:
        yield f"kpi: the strip has {len(kpis)} value tiles, not {KPIS}"
    allowed = set(optional_kpis)
    for label, value, note in kpis:
        if not value or EMPTY in value:
            if label in _EXIT_KPIS and (label in allowed or note.strip() == "Not configured"):
                continue
            yield f"kpi: {label} is empty"


def _split_selectors(selector: str) -> list[str]:
    """Split a CSS selector list on top-level commas, preserving ``:is(th, td)``."""
    parts: list[str] = []
    depth, start = 0, 0
    for idx, ch in enumerate(selector):
        if ch in "([":
            depth += 1
        elif ch in ")]" and depth > 0:
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(selector[start:idx].strip())
            start = idx + 1
    parts.append(selector[start:].strip())
    return [p for p in parts if p]


def _sticky_faults(root: _Node, css: str) -> Iterator[str]:
    """Only the first column may be pinned, and it must cover what scrolls under it."""
    pinned = False
    for found in _RULE.finditer(_COMMENT.sub("", css)):
        selector, body = found[1].strip(), "".join(found[2].split())
        if "dcf-grid" not in selector or "position:sticky" not in body or "left:" not in body:
            continue
        pinned = True
        names = _split_selectors(selector)
        yield from (
            f"sticky: {n} pins a second column" for n in names if not _FIRST_COL_SEL.search(n)
        )
        has_bg = "background:" in body or "background-color:" in body
        if not has_bg or "z-index:" not in body:
            yield "sticky: the pinned column does not cover the cells that scroll under it"
    if not pinned:
        yield "sticky: no column is pinned"
    heads, rows = _tables(root)
    cells = [*heads, *(cell for row in rows for cell in row.all("td"))]
    if any("sticky" in cell.attrs.get("style", "") for cell in cells):
        yield "sticky: a grid cell sets its own pinned position"


def _view_faults(root: _Node) -> Iterator[str]:
    """Two fiscal years, the last twelve months, and four forecast years show by default."""
    heads, rows = _tables(root)
    if not heads or not rows:
        yield "view: the model grid is empty"
        return
    grid = [row.all("td") for row in rows]
    if any(len(cells) != len(heads) for cells in grid):
        yield "view: a row and the header have different numbers of columns"
        return
    held = {
        head.text(): "hidden" not in head.attrs
        for n, head in enumerate(heads)
        if n and any(cells[n].text() != EMPTY for cells in grid)
    }
    if any(("hidden" in c.attrs) != ("hidden" in h.attrs) for cells in grid
           for h, c in zip(heads, cells, strict=True)):  # fmt: skip
        yield "view: a cell and its header do not hide together"
    if held.get("LTM") is False:
        yield "view: the last twelve months are hidden"
    for name, pattern, usual, require_any in (
        ("fiscal", _ACTUAL, 2, False),
        ("forecast", _FORECAST, 4, True),
    ):
        years = [shown for label, shown in held.items() if pattern.fullmatch(label)]
        want = min(usual, len(years))
        if sum(years) != want or (require_any and not want):
            yield f"view: {sum(years)} {name} years show by default, not {want or usual}"


def _input_faults(root: _Node, run_id: int) -> Iterator[str]:
    forms = root.all("form", cls="dcf-quick-form")
    entries = [e for form in forms for e in form.all("input", cls="dcf-yellow-input")]
    if not entries:
        yield "inputs: no yellow input can be edited"
        return
    form = forms[0]
    for entry in entries:
        name, value = entry.attrs.get("name", ""), entry.attrs.get("value", "")
        if not name.startswith("in:") or {"disabled", "readonly"} & set(entry.attrs):
            yield f"inputs: {name or 'an input'} cannot be edited"
        try:
            float(value or 0)
        except ValueError:
            yield f"inputs: {name} does not hold a number"
    guard = [e.attrs.get("value") for e in form.all("input")
             if e.attrs.get("name") == "expected_run_id"]  # fmt: skip
    if form.attrs.get("method") != "post" or guard != [str(run_id)]:
        yield "inputs: the form does not save against this run"
    if {b.attrs.get("value") for b in form.all("button")} < {"preview", "save"}:
        yield "inputs: the form has no preview or no save"


def _panel_faults(
    root: _Node, turns: Collection[str], *, expect_quotes: bool = False
) -> Iterator[str]:
    """Each row opens a panel, the panel can fill half the screen, and each quote is verbatim."""
    sides = root.all("aside", attr="data-dcf-side")
    if not sides or not sides[0].all("button", attr="data-dcf-expand"):
        yield "panel: no split-screen side panel"
    panels = {n.attrs.get("id", "").removeprefix("dcf-tpl-"): n for n in root.all("template")}
    for row in _tables(root)[1]:
        if (key := row.attrs["data-dcf-row"]) not in panels:
            yield f"panel: {key} opens no panel"
    quotes = [q for panel in panels.values() for q in panel.all("div", cls="dcf-quote")]
    if expect_quotes and not quotes:
        yield "panel: the stored calls give no quote"
    for quote in quotes:
        said = " ".join(p.text() for p in quote.all("p")).strip("“”").removesuffix("...")
        if not said or not any(said in turn for turn in turns):
            yield f"panel: a quote is not in a stored call: {said[:60]}"
        if not {"dcf-q-P", "dcf-q-C"} & set(quote.attrs["class"].split()):
            yield "panel: a quote does not say if it is prepared or Q&A"


def _non_quote_text(node: _Node) -> str:
    """Page text outside verbatim call-quote paragraphs (``.dcf-quote p``)."""
    out: list[str] = []

    def walk(cur: _Node, *, in_quote: bool) -> None:
        now_quote = in_quote or (
            cur.tag == "div" and "dcf-quote" in cur.attrs.get("class", "").split()
        )
        for part in cur.parts:
            if isinstance(part, str):
                if not (now_quote and cur.tag == "p"):
                    out.append(part)
            else:
                walk(part, in_quote=now_quote)

    walk(node, in_quote=False)
    return " ".join(" ".join(out).split())


def faults(
    html: str,
    css: str,
    *,
    run_id: int,
    turns: Collection[str],
    expect_quotes: bool = False,
    optional_kpis: Collection[str] = (),
) -> tuple[str, ...]:
    """Every automated check the page fails. ``turns`` are the speaker turns of the stored calls,
    with single spaces."""
    root = _Tree(html).root
    found = [
        *_kpi_faults(root, optional_kpis=optional_kpis),
        *_sticky_faults(root, css),
        *_view_faults(root),
        *_input_faults(root, run_id),
        *_panel_faults(root, turns, expect_quotes=expect_quotes),
    ]
    leaks = dict.fromkeys(
        [
            *(m[0] for m in _CITE_LEAK.finditer(root.text())),
            *(m[0] for m in _RUN_LEAK.finditer(_non_quote_text(root))),
        ]
    )
    found += [f"leak: the page shows the internal ID {leak}" for leak in leaks]
    return tuple(dict.fromkeys(found))
