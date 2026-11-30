"""``chain.*``: value-chain peers per segment (first slice of the value-chain design; no LLM).

The map (``kernel/chains/<T>.json``) lists per segment of the issuer its competitors and
suppliers, each bound to the one reported line that compares: a metric and its exact
``dims`` as ``segments`` labels the filer's XBRL members, or ``fin:*`` with no dims for a
whole company. It holds names and bindings, never figures. ``comparable`` is ``direct``,
``partial`` or ``none``; only direct competitor lines enter an aggregate, and a line with
fewer than 4 of the issuer's last 8 quarters on file is shown as unavailable.

- ``sync``: each mapped peer becomes an issuer on ``list_type = 'peer'`` (a followed name
  keeps its list) and gets companyfacts, the XBRL instances its segment lines need and
  recent market data. ``loop.covered`` reads the portfolio and evaluation list only, so a
  peer gets no readout, thesis check, transcript, insider sync, sweep or DCF.
- Q1, per competitor group: each direct peer's forward P/E, price to trailing sales, FCF
  yield and revenue growth (whole company), and the median of three or more peers
  (``valuation`` rows). A peer whose line is under half its revenue stays out of the
  median. Then the mix-weighted peer price to sales beside the issuer's own.
- Q2, per segment over the last 8 quarters aligned to the nearest calendar quarter end:
  line growth against the peers' aggregate growth (the same members both years), the gap,
  share of the tracked set and its 4-quarter change, and operating margin against the peer
  median (derived facts through ``calc.derive_group``; FX through ``fx`` series). A peer is
  left out of a quarter, with the reason, when its line is missing in either year, the
  year-ago figure is on an earlier basis, a recast lies between the two, or no FX rate
  converts it. Suppliers show their line growth beside the issuer's.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from statistics import median
from typing import Any, cast

from kernel import acquire, calc, extract, facts, market, segments, valuation
from kernel.facts import ResolvedFact
from kernel.store import KernelStore

QUARTERS, MIN_QUARTERS, MIN_PEERS = 8, 4, 3
PURE_PLAY = 50.0  # percent of revenue a peer's line needs for its multiples to join a median
HISTORY_DAYS = 3 * 366 + 120  # 8 quarters, their year-ago quarters and a filing lag
TRENDS = ("line_growth@1", "group_growth@1", "growth_gap@1", "set_share@1", "set_share_change@1")
MARGINS = ("line_margin@1", "peer_margin_median@1")
MEASURES = {"forward_pe": "x", "price_to_sales": "x", "fcf_yield": "ratio", "revenue_growth": "%"}
LABELS = ("forward P/E", "price/sales", "FCF yield", "revenue growth")


@dataclass(frozen=True)
class Line:
    metric: str
    dims: str  # canonical JSON
    operating: Line | None = None

    @property
    def member(self) -> tuple[str, str] | None:
        """(axis, member label) as ``segments.history`` names it; None for a whole company."""
        loaded = cast(dict[str, str], json.loads(self.dims))
        if not loaded:
            return None
        within = loaded.pop("segment") if len(loaded) > 1 else None
        axis, name = next(iter(loaded.items()))
        return axis, f"{name} · {within}" if within else name

    @property
    def label(self) -> str:
        return self.member[1] if self.member else f"{self.metric} (whole company)"


@dataclass(frozen=True)
class Link:
    name: str
    ticker: str | None
    role: str
    comparable: str
    line: Line | None
    reason: str


@dataclass(frozen=True)
class Segment:
    name: str
    line: Line | None
    links: tuple[Link, ...]


@dataclass(frozen=True)
class Map:
    ticker: str
    status: str
    segments: tuple[Segment, ...]


def _line(raw: object) -> Line | None:
    if not isinstance(raw, dict):
        return None
    found = cast(dict[str, Any], raw)
    dims = json.dumps(found.get("dims") or {}, sort_keys=True)
    return Line(str(found["metric"]), dims, _line(found.get("operating")))


def parse(doc: Mapping[str, Any]) -> Map:
    out: list[Segment] = []
    for raw in cast(list[dict[str, Any]], doc.get("segments") or []):
        links = tuple(
            Link(
                str(k["name"]),
                str(k["ticker"]).upper() if k.get("ticker") else None,
                str(k["role"]),
                str(k["comparable"]) if k.get("line") and k.get("ticker") else "none",
                _line(k.get("line")),
                str(k.get("reason") or ""),
            )
            for k in cast(list[dict[str, Any]], raw.get("links") or [])
        )
        out.append(Segment(str(raw["name"]), _line(raw.get("line")), links))
    return Map(str(doc["ticker"]).upper(), str(doc.get("status") or "proposed"), tuple(out))


def load(ticker: str) -> Map | None:
    path = resources.files("kernel").joinpath("chains", f"{ticker.upper()}.json")
    return parse(json.loads(path.read_text("utf-8"))) if path.is_file() else None


# ------------------------------------------------------------------ ingest


def sync(store: KernelStore, chain: Map, today: dt.date) -> dict[str, dict[str, Any]]:
    """The issuer and each peer: companyfacts, segment instances (when a segment line is
    bound) and market data. Network steps run in autocommit; a failure is that name's."""
    since = (today - dt.timedelta(days=HISTORY_DAYS)).isoformat()
    lines = [(chain.ticker, s.line) for s in chain.segments] + [
        (str(k.ticker), k.line) for s in chain.segments for k in s.links if k.comparable != "none"
    ]
    out: dict[str, dict[str, Any]] = {}
    source = market.Yahoo()
    with store.autocommit():
        for ticker in sorted({t for t, _ in lines}, key=lambda t: (t != chain.ticker, t)):
            peer = ticker != chain.ticker
            _ = store.mark_peer(ticker) if peer else store.ensure_issuer(ticker)
            got = acquire.sec_sync(store, ticker=ticker, period_end=today.isoformat())
            done: dict[str, Any] = {"companyfacts": _extract(store, got)}
            if any(t == ticker and line and line.member for t, line in lines):
                found = acquire.sec_instances(store, ticker=ticker, since=since)
                done["instances"] = sorted({_extract(store, item) for item in found})
            synced = market.sync(store, ticker, source, today=today, peer=peer)
            done["market"] = synced.reasons or synced.status
            out[ticker] = done
    return out


def _extract(store: KernelStore, got: acquire.Acquired) -> str:
    if got.document_id is None or got.reused:
        return got.reason or got.status
    try:
        return extract.document(store, got.document_id).status
    except Exception as error:  # one bad document must not stop the other names
        if store.in_transaction:
            store.rollback()
        return f"failed: {type(error).__name__}"


# ------------------------------------------------------------------ quarterly lines


def calendar_quarter(end: str) -> str:
    """The calendar quarter end nearest ``end`` (Oracle's 30 November is 31 December)."""
    day = dt.date.fromisoformat(end[:10])
    ends = [
        dt.date(day.year + y, m, d)
        for y in (-1, 0, 1)
        for m, d in ((3, 31), (6, 30), (9, 30), (12, 31))
    ]
    return min(ends, key=lambda e: abs((e - day).days)).isoformat()


def year_ago(quarter: str) -> str:
    return f"{int(quarter[:4]) - 1}{quarter[4:]}"


@dataclass
class Quarterly:
    facts: dict[str, ResolvedFact] = field(default_factory=dict[str, ResolvedFact])
    notes: dict[str, str] = field(default_factory=dict[str, str])  # quarter -> history note
    recasts: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])  # quarter, cite


def quarterly(store: KernelStore, ticker: str, line: Line | None) -> Quarterly:
    """A line's quarters by calendar quarter end. A segment line reads ``segments.history``:
    a derived quarter whose inputs were restated stays out and a rename carries over."""
    out = Quarterly()
    if line is None:
        return out
    member = line.member
    if member is None:
        for (end, kind), fact in calc.series(store, ticker, line.metric).items():
            if (kind or "").startswith("Q") and fact.value is not None:
                out.facts[calendar_quarter(end)] = fact
        return out
    by_id = {f.fact_id: f for f in facts.get(store, ticker, [line.metric]).facts}
    for table in segments.history(store, ticker, QUARTERS + 4):
        if table.metric != line.metric or table.axis != member[0]:
            continue
        for end, found in table.breaks.items():
            if found.get("kind") == "recast" and member[1] in found.get("after", []):
                out.recasts.append((calendar_quarter(end), str(found.get("cite"))))
        for (end, _), cell in zip(table.periods, dict(table.rows).get(member[1], []), strict=False):
            fact = by_id.get(int(cell.cite[3:-1])) if cell.value is not None and cell.cite else None
            if fact is not None:
                out.facts[calendar_quarter(end)] = fact
                out.notes[calendar_quarter(end)] = cell.note or ""
    return out


# ------------------------------------------------------------------ figures


@dataclass(frozen=True)
class Fig:
    value: float | None
    cite: str | None = None
    unit: str = "%"
    why: str | None = None

    def text(self) -> str:
        if self.value is None:
            return f"unavailable: {self.why}"
        shown = {
            "x": f"{self.value:.1f}x",
            "ratio": f"{self.value * 100:.1f}%",
            "pp": f"{self.value:+.1f}pp",
        }.get(self.unit, f"{self.value:.1f}%")
        return f"{shown} {self.cite}"


def _row(row: sqlite3.Row | None, why: str | None) -> Fig:
    if row is None:
        return Fig(None, why=(why or "not computed").replace("_", " "))
    return Fig(float(row["value"]), f"[s:{row['id']}]", str(row["unit"]))


def _fact(got: tuple[int, float] | calc.Failure, unit: str = "%") -> Fig:
    if isinstance(got, calc.Failure):
        return Fig(None, why=got.reason.replace("_", " "))
    return Fig(got[1], f"[f:{got[0]}]", unit)


def _group(
    store: KernelStore,
    ticker: str,
    name: str,
    end: ResolvedFact,
    dims: Mapping[str, str],
    parts: Sequence[calc.Part],
) -> Fig:
    got = calc.derive_group(store, ticker, name, end.period_end, end.period_type, dims, parts)
    return _fact(got, "pp" if calc.GROUP_FORMULAS[name][0] == "pp" else "%")


def company(store: KernelStore, ticker: str, as_of: dt.date) -> dict[str, Fig]:
    """Forward P/E, price to trailing sales, FCF yield and the latest revenue growth."""
    forward, why = valuation.forward(store, ticker, as_of)
    sales, sales_why = valuation.price_to_sales(store, ticker, as_of)
    fcf, _, fcf_why = valuation.fcf_yield(store, ticker, as_of)
    quarters = sorted(
        k for k in calc.series(store, ticker, "fin:revenue") if (k[1] or "Q")[0] == "Q"
    )
    growth = (
        calc.derive(store, ticker, "revenue_yoy@1", *quarters[-1])
        if quarters
        else calc.Failure("revenue_yoy@1", "", "no_quarterly_revenue")
    )
    return {
        "forward_pe": _row(forward.get("forward_pe"), why),
        "price_to_sales": _row(sales, sales_why),
        "fcf_yield": _row(fcf, fcf_why),
        "revenue_growth": _fact(
            growth if isinstance(growth, calc.Failure) else (growth[0], growth[1].value)
        ),
    }


def line_share(store: KernelStore, ticker: str, line: Line, dims: Mapping[str, str]) -> Fig | None:
    """The last four quarters of ``line`` over the same quarters of company revenue."""
    if line.member is None:
        return None
    own = quarterly(store, ticker, line).facts
    total = quarterly(store, ticker, Line("fin:revenue", "{}")).facts
    window = [q for q in sorted(own) if q in total][-4:]
    if len(window) < 4:
        return Fig(None, why="fewer than four quarters of the line and of revenue")
    parts = [
        calc.Part("issuer", "now", m, f[q])
        for m, f in (("line", own), ("company", total))
        for q in window
    ]
    return _group(store, ticker, "line_share@1", own[window[-1]], dims, parts)


@dataclass
class Peer:
    link: Link
    figures: dict[str, Fig]
    share: Fig | None  # the line's share of the peer's revenue; None for a whole company
    in_median: bool


def valuations(
    store: KernelStore, chain: Map, segment: Segment, as_of: dt.date, usable: set[str]
) -> tuple[list[Peer], dict[str, Fig]]:
    """Q1: each direct competitor's whole-company figures and the group medians."""
    peers: list[Peer] = []
    direct = [k for k in segment.links if "competitor" in k.role and k.comparable == "direct"]
    for link in (k for k in direct if k.ticker in usable and k.line):
        assert link.ticker and link.line
        dims = {"chain": f"{chain.ticker}:{segment.name}"}
        share = line_share(store, link.ticker, link.line, dims)
        pure = share is None or (share.value or 0.0) >= PURE_PLAY
        peers.append(Peer(link, company(store, link.ticker, as_of), share, pure))
    medians: dict[str, Fig] = {}
    slug = segment.name.lower().replace(" ", "_")
    for measure, unit in MEASURES.items():
        found = [p.figures[measure] for p in peers if p.in_median and p.figures[measure].value]
        n, m = len(found), len(direct)
        if n < MIN_PEERS:
            medians[measure] = Fig(None, why=f"too few peers ({n} of {m})")
            continue
        row = valuation.save(
            store,
            chain.ticker,
            f"chain:{slug}:{measure}_median",
            as_of.isoformat(),
            median(float(f.value or 0.0) for f in found),
            "percent" if unit == "%" else unit,
            [str(f.cite) for f in found],
            f"median of the direct peers' {measure}",
            n=n,
            m=m,
        )
        medians[measure] = Fig(float(row["value"]), f"[s:{row['id']}] ({n} of {m})", unit)
    return peers, medians


@dataclass
class Quarter:
    quarter: str
    figures: dict[str, Fig]
    members: list[str]
    left_out: list[str]


def trends(store: KernelStore, chain: Map, segment: Segment, usable: set[str]) -> list[Quarter]:
    """Q2: the line against the direct competitors' aggregate, quarter by quarter."""
    if segment.line is None:
        return []
    own = quarterly(store, chain.ticker, segment.line)
    own_op = quarterly(store, chain.ticker, segment.line.operating)
    peers = [
        (
            str(k.ticker),
            quarterly(store, str(k.ticker), k.line),
            quarterly(store, str(k.ticker), k.line and k.line.operating),
        )
        for k in segment.links
        if "competitor" in k.role and k.comparable == "direct" and k.ticker in usable
    ]
    currency = next((f.currency for f in own.facts.values() if f.currency), None) or "USD"
    formulas = TRENDS + (MARGINS if segment.line.operating else ())
    out: list[Quarter] = []
    for quarter in sorted(own.facts)[-QUARTERS:]:
        then = year_ago(quarter)
        now, members, left_out = own.facts[quarter], list[str](), list[str]()
        parts = [calc.Part("issuer", "now", "line", now)]
        parts += (
            [calc.Part("issuer", "year_ago", "line", own.facts[then])] if then in own.facts else []
        )
        parts += (
            [calc.Part("issuer", "now", "operating", own_op.facts[quarter])]
            if quarter in own_op.facts
            else []
        )
        for ticker, line, operating in peers:
            this, before = line.facts.get(quarter), line.facts.get(then)
            recast = [c for q, c in line.recasts if then < q <= quarter]
            rate = (
                market.to_currency(store, 1.0, this.currency or currency, currency, this.period_end)
                if this
                else None
            )
            why = (
                f"no line {'this quarter' if this is None else 'a year earlier'}"
                if this is None or before is None
                else "year-ago figure on an earlier basis"
                if line.notes.get(then) == "earlier basis"
                else f"segment recast {recast[0]}"
                if recast
                else f"no FX rate {this.currency} to {currency}"
                if rate is None
                else None
            )
            if why or this is None or before is None or rate is None:
                left_out.append(f"{ticker}: {why}")
                continue
            members.append(ticker)
            parts += [
                calc.Part(ticker, "now", "line", this, *rate),
                calc.Part(ticker, "year_ago", "line", before, *rate),
            ]
            if quarter in operating.facts:
                parts.append(calc.Part(ticker, "now", "operating", operating.facts[quarter], *rate))
        figures = {
            n: _group(store, chain.ticker, n, now, {"chain": segment.name}, parts) for n in formulas
        }
        out.append(Quarter(quarter, figures, members, left_out))
    return out


def latest_growth(store: KernelStore, chain: Map, segment: Segment, link: Link) -> str:
    """A peer line's growth in its latest quarter on file, stored on the peer."""
    line = quarterly(store, str(link.ticker), link.line)
    if not line.facts:
        return "unavailable: no quarter on file"
    quarter = max(line.facts)
    now, before = line.facts[quarter], line.facts.get(year_ago(quarter))
    if before is None:
        return f"unavailable: no line a year before {now.period_end}"
    parts = [
        calc.Part("issuer", "now", "line", now),
        calc.Part("issuer", "year_ago", "line", before),
    ]
    dims = {"chain": f"{chain.ticker}:{segment.name}"}
    got = _group(store, str(link.ticker), "line_growth@1", now, dims, parts)
    return f"{got.text()} (quarter to {now.period_end})"


# ------------------------------------------------------------------ output


def compare(store: KernelStore, chain: Map, as_of: dt.date) -> str:
    """``kernel chain <T>``: the Q1 and Q2 tables per segment, every figure cited."""
    own = company(store, chain.ticker, as_of)
    out = [
        f"# {chain.ticker} value chain (map: {chain.status}), as of {as_of.isoformat()}",
        f"{chain.ticker}: "
        + "; ".join(f"{k} {v.text()}" for k, v in zip(LABELS, own.values(), strict=True)),
    ]
    recent = sorted(quarterly(store, chain.ticker, Line("fin:revenue", "{}")).facts)[-QUARTERS:]
    weights: list[tuple[Fig, Fig]] = []
    for segment in chain.segments:
        out += [
            "",
            f"## {segment.name}: {chain.ticker} line {segment.line.label if segment.line else 'none'}",
        ]
        usable: set[str] = set()
        for link in segment.links:
            if link.ticker and link.line and link.comparable != "none":
                on_file = quarterly(store, link.ticker, link.line).facts
                count = sum(1 for q in recent if q in on_file)
                if count >= MIN_QUARTERS:
                    usable.add(link.ticker)
                else:
                    out.append(
                        f"- {link.ticker} {link.line.label}: unavailable: {count} of the last {QUARTERS} quarters on file"
                    )
        if any("competitor" in k.role and k.comparable == "direct" for k in segment.links):
            out += _q1(store, chain, segment, as_of, usable, weights)
            out += _q2(store, chain, segment, usable)
        suppliers = [k for k in segment.links if k.role == "supplier" and k.ticker in usable]
        if suppliers:
            out.append(f"Suppliers: line growth beside {chain.ticker}'s")
            for row in reversed(
                trends(store, chain, Segment(segment.name, segment.line, ()), set())[-4:]
            ):
                out.append(f"- {chain.ticker} {row.quarter}: {row.figures['line_growth@1'].text()}")
            out += [
                f"- {k.ticker} {k.line.label if k.line else ''}: {latest_growth(store, chain, segment, k)}"
                for k in suppliers
            ]
        for k in segment.links:
            if k.comparable == "partial" and k.ticker in usable and k.line:
                out.append(
                    f"- partial, not in aggregates: {k.ticker} {k.line.label}: latest growth {latest_growth(store, chain, segment, k)}; {k.reason}"
                )
            elif k.comparable == "none":
                out.append(f"- {k.name} ({k.role}): unavailable: {k.reason}")
    return "\n".join([*out, "", _mix(store, chain, as_of, own["price_to_sales"], weights)])


def _q1(
    store: KernelStore,
    chain: Map,
    segment: Segment,
    as_of: dt.date,
    usable: set[str],
    weights: list[tuple[Fig, Fig]],
) -> list[str]:
    peers, medians = valuations(store, chain, segment, as_of, usable)
    out = ["Q1 valuation, whole company: forward P/E | price/sales | FCF yield | revenue growth"]
    for p in peers:
        note = "" if p.share is None else f"; line is {p.share.text()} of revenue"
        note += "" if p.in_median else " (not in the median)"
        out.append(
            f"- {p.link.ticker}: " + " | ".join(p.figures[m].text() for m in MEASURES) + note
        )
    out.append("- median: " + " | ".join(medians[m].text() for m in MEASURES))
    if segment.line and segment.line.metric.endswith("revenue"):
        share = line_share(store, chain.ticker, segment.line, {"chain": segment.name})
        weights.append((share or Fig(100.0, "(whole company)"), medians["price_to_sales"]))
    return out


def _q2(store: KernelStore, chain: Map, segment: Segment, usable: set[str]) -> list[str]:
    rows = list(reversed(trends(store, chain, segment, usable)))
    margin = bool(segment.line and segment.line.operating)
    out = [
        "Q2 trends by calendar quarter (tracked set: the line and the direct peers with both years):",
        "quarter | line growth | peer aggregate growth | gap | share of tracked set | share change 4Q"
        + (" | margin | peer median margin" if margin else ""),
    ]
    for row in rows:
        cells = " | ".join(row.figures[n].text() for n in TRENDS + (MARGINS if margin else ()))
        other = (
            " (share: not the latest row's peers)"
            if rows and row.members != rows[0].members
            else ""
        )
        out.append(f"- {row.quarter} | {cells} | peers: {', '.join(row.members) or 'none'}{other}")
        out += [f"    left out {why}" for why in row.left_out]
    for k in segment.links:
        if "competitor" in k.role and k.comparable == "direct" and k.ticker in usable and k.line:
            out.append(
                f"- {k.ticker} {k.line.label}: latest growth {latest_growth(store, chain, segment, k)}"
            )
    return out


def _mix(
    store: KernelStore, chain: Map, as_of: dt.date, own: Fig, weights: Sequence[tuple[Fig, Fig]]
) -> str:
    """The issuer's line shares times each group's median price/sales, over lines with one."""
    used = [(w, m) for w, m in weights if w.value is not None and m.value is not None]
    if not used:
        return (
            f"Mix-weighted peer price/sales: unavailable: no group has a median; own {own.text()}"
        )
    covered = sum(float(w.value or 0.0) for w, _ in used)
    value = sum(float(w.value or 0.0) * float(m.value or 0.0) for w, m in used) / covered
    row = valuation.save(
        store,
        chain.ticker,
        "chain:mix_weighted_price_to_sales",
        as_of.isoformat(),
        value,
        "x",
        [str(c).split(" ")[0] for w, m in used for c in (w.cite, m.cite)],
        "sum of line share x the line's peer median price/sales over the lines with a median, "
        "divided by their share of revenue",
        covered_percent=covered,
    )
    return (
        f"Mix-weighted peer price/sales {value:.1f}x [s:{row['id']}] (lines with a median: "
        f"{covered:.0f}% of revenue) against {chain.ticker}'s own {own.text()}"
    )


# ------------------------------------------------------------------ CLI


def register(commands: Any) -> None:
    """Add ``chain`` to ``kernel``'s parser (``commands`` is its subparsers action)."""
    chain = commands.add_parser("chain", help="value-chain peers per segment: Q1 and Q2 tables")
    chain.add_argument("ticker")
    chain.add_argument("--db", type=Path, required=True)
    chain.add_argument("--sync", action="store_true", help="first fetch the names (SEC, Yahoo)")
    chain.add_argument("--as-of", help="YYYY-MM-DD; today by default")


def run(args: argparse.Namespace) -> int:
    chain = load(args.ticker)
    if chain is None:
        print(f"no value-chain map for {args.ticker.upper()}")
        return 1
    store = KernelStore.open(args.db) if args.db.exists() else KernelStore.create(args.db)
    day = dt.date.fromisoformat(args.as_of) if args.as_of else dt.date.today()
    if args.sync:
        print(json.dumps(sync(store, chain, day), indent=2))
    print(compare(store, chain, day))
    store.close()
    return 0
