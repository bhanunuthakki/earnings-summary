"""The calibration cases of the DCF workbook judge: ``evals/dcf_workbook_cases.json`` as files.

``write <folder>`` makes a database and a workbook for each case, with every formula worked out
again, and prints the command that judges it. ``read <folder>`` says which defects the stored
grades found. This module makes no model call.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from kernel import dcf_judge, dcf_readiness, dcf_workbook
from kernel.dcf_book import a1
from kernel.dcf_drivers import CASES as CASE_NAMES
from kernel.dcf_reading import Reading, is_formula, is_number
from kernel.store import KernelStore
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic

FILE = Path(__file__).resolve().parents[1] / "evals" / "dcf_workbook_cases.json"
SET = cast(dict[str, Any], json.loads(FILE.read_text("utf-8")))
CASES = {str(c["id"]): cast(dict[str, Any], c) for c in SET["cases"]}
TICKER = str(SET["ticker"])
DAY = "2026-11-21"
_ADDRESS = re.compile(r"\s*'?([^'!]+)'?!\$?[A-Z]+\$?([0-9]+)")
PRICE = 70.0
CONSENSUS = {"revenue": (1_080.0, 1_260.0, 1_450.0), "eps": (2.05, 2.6, 3.1)}
# A year that a careful reader has nothing to say against: the reported part is the filed quarters,
# the fourth quarter that is left goes on from them, revenue is inside the guidance and near the
# consensus, the value is near the price, and no case buys back half of the shares.
INPUTS = {
    **{k: v for k, v in synthetic.ACV.items() if k not in ("adr_ratio", "fx_to_usd")},
    **kit.year_to_date(),
    "price": PRICE,
    "open:core_acv_m": 945.0,
    "open:overlay_acv_m": 19.0,
    "open:receivables_m": 165.0,
    "open:deferred_revenue_m": 288.0,
    "one_off_pct:1": 0.002,
    **dict.fromkeys([f"{case}:sbc:y1" for case in CASE_NAMES], 0.136),
    "bear:sbc:y2": 0.130,
    "base:sbc:y2": 0.128,
    "bull:sbc:y2": 0.125,
    **dict.fromkeys([f"{case}:sales_marketing:y1" for case in CASE_NAMES], 0.28),
    "bear:sales_marketing:y2": 0.285,
    "base:sales_marketing:y2": 0.275,
    "bull:sales_marketing:y2": 0.270,
    "bear:capex:y1": 0.055,
    "base:capex:y1": 0.053,
    "bull:capex:y1": 0.052,
    "bear:deferred_revenue:y1": 0.30,
    "buyback_share": 0.25,
    "bear:buyback_price_growth": 0.04,
    "base:buyback_price_growth": 0.08,
    "bull:buyback_price_growth": 0.12,
}


def evidence(store: KernelStore) -> None:
    kit.evidence(store, TICKER, price=PRICE, consensus=CONSENSUS)


def _line(read: Reading, place: Mapping[str, Any], case: Mapping[str, Any]) -> int:
    """The one row that a case names by tab, heading and label. A case can type another label into
    the row, so the row has the one name in the clean file and the other in the case's own."""
    where = ("tab", "heading", "label")
    names = {place["label"]} | {
        x["type"]
        for x in case["edits"]
        if x["columns"] == "A" and all(x[k] == place[k] for k in where)
    }
    (found,) = [x for x in read.under(place["tab"], place["heading"]) if x.label in names]
    return found.number


def expected(case: Mapping[str, Any], read: Reading) -> set[tuple[str, int]]:
    """The rows of the defect, in the clean workbook or in the case's own."""
    return {(str(x["tab"]), _line(read, x, case)) for x in case["expected"]}


def _add(store: KernelStore, case: Mapping[str, Any]) -> dict[str, int]:
    """Store the rows of a case; gives the id of each named one."""
    issuer = store.issuer_id(TICKER)
    names: dict[str, int] = {}
    store.begin()
    for x in case.get("series", []):
        held = {k: v for k, v in x.items() if k != "name"}
        held |= {"ticker": x["series_key"].split(":")[1], "observed_on": kit.ON}
        held |= {"publisher": "test", "captured_at": f"{kit.ON}T00:00:00+00:00"}
        (names[x["name"]],) = store.add_series(
            [held | {"detail_json": None, "supersedes_id": None}]
        )
    for x in case.get("facts", []):
        held = {k: v for k, v in x.items() if k not in ("name", "metric")}
        held |= {"metric_key": x["metric"], "issuer_id": issuer, "document_id": 900}
        held |= {"dims_json": "{}", "kind": "reported", "status": "admitted"}
        label = str(x["metric"]).removeprefix("fin:").replace("_", " ")
        store.ensure_metrics([{"key": x["metric"], "family": "financial", "label": label}])
        names[x["name"]] = store.insert_one("facts", held | {"extractor": "kernel.extract.test"})
    for x in case.get("checks", []):
        store.insert_one("thesis_checks", {**x, "issuer_id": issuer, "checked_at": DAY})
    store.commit()
    return names


def _typed(
    case: Mapping[str, Any], read: Reading, names: Mapping[str, int], facts: Mapping[str, int]
) -> dict[kit.Place, Any]:
    """What a case types into the clean workbook, by cell."""
    out: dict[kit.Place, Any] = {}
    for x in case["edits"]:
        number = _line(read, x, case)
        rows = {y.label: y.number for y in read.under(x["tab"], x["heading"])}

        def filled(text: Any, col: str, rows: Mapping[str, int] = rows) -> Any:
            if not isinstance(text, str):
                return text
            text = text.replace("{col}", col)
            for kind, held in (("row", rows), ("id", names), ("fact", facts)):
                for name, value in held.items():
                    text = text.replace(f"{{{kind}:{name}}}", str(value))
            return text

        first, _, last = str(x["columns"]).partition(":")
        for n in range(ord(first), ord(last or first) + 1):
            place, new = (x["tab"], f"{chr(n)}{number}"), filled(x["type"], chr(n))
            if "find" in x:
                was, find = str(read.book[place[0]][place[1]].value), filled(x["find"], chr(n))
                if was.count(find) != 1:
                    raise ValueError(f"{place} does not hold {find!r} once: {was}")
                new = was.replace(find, new)
            out[place] = new
    return out


def worked_out(content: bytes, path: Path) -> bytes:
    """The workbook with every figure worked out again by the ``formulas`` engine."""
    path.write_bytes(content)
    read, sheet = Reading(content), kit.Recalculated(path)
    solution = sheet.solve()
    figures: dict[kit.Place, Any] = {}
    for (tab, row, col), value in read.typed.items():
        held = read.figures.get((tab, row, col))
        if not is_formula(value) or not (is_number(held) or isinstance(held, str)):
            continue
        got = sheet.cell(solution, tab, a1(row, col))
        figures[tab, a1(row, col)] = str(got) if isinstance(got, str) else float(got)
    return kit.changed(content, figures=figures)


def build(
    case: Mapping[str, Any], folder: Path, *, work_out: bool = False
) -> tuple[KernelStore, Path]:
    """The database and the workbook of a case. Without ``work_out`` each formula shows the figure
    it had in the clean workbook."""
    folder.mkdir(parents=True, exist_ok=True)
    store = kit.store_for(folder, TICKER)
    evidence(store)
    row = kit.saved(store, TICKER, "driver:acv", INPUTS)
    content = dcf_workbook.build(row, store, DAY).content
    read = Reading(content)
    lines = [k for k in store.issuer_metric_keys(1) if k.startswith("fin:")]
    facts = {
        f"{f.metric_key} {f.period_end} {f.period_type}": int(f.fact_id)
        for f in dcf_readiness.reported(store, TICKER, lines, kit.ON)
    }
    typed = _typed(case, read, _add(store, case), facts)
    path = folder / "workbook.xlsx"
    was = {(t, a1(r, c)): v for (t, r, c), v in read.figures.items()}
    figures = {k: was.get(k) for k, v in typed.items() if str(v).startswith("=")}
    content = kit.changed(content, typed, figures=figures) if typed else content
    path.write_bytes(worked_out(content, path) if work_out and typed else content)
    return store, path


def caught(case: Mapping[str, Any], detail: Mapping[str, Any], read: Reading) -> bool:
    """Whether a stored grade found the defect: one finding of an allowed severity that points to
    an expected row and says what is wrong there. Its own words must match each group of
    ``content``; the quote does not count, because it is only a copy of the cell. For the clean
    case, whether the grade has no P0 and no P1."""
    findings = cast(list[dict[str, Any]], detail["findings"])
    if not case["severity"]:
        return bool(detail["scores"]) and all(f["severity"] == "P2" for f in findings)
    rows = expected(case, read)
    for f in findings:
        named = [m.groups() for x in (f["cell"], *f["evidence"]) if (m := _ADDRESS.match(x))]
        said = f"{f['defect']} {f['effect']}"
        told = all(re.search(group, said, re.IGNORECASE) for group in case["content"])
        there = bool({(tab, int(row)) for tab, row in named} & rows)
        if f["severity"] in case["severity"] and there and told:
            return True
    return False


def _write(folder: Path) -> None:
    for name, case in CASES.items():
        store, path = build(case, folder / name, work_out=True)
        store.close()
        print(
            f"python -m kernel eval dcf --db {folder / name / 'k.db'} --ticker {TICKER} "
            f"--path {path} --no-gate"
        )


def _read(folder: Path) -> None:
    for name, case in CASES.items():
        store = KernelStore.open(folder / name / "k.db")
        read = Reading(folder / name / "workbook.xlsx")
        grades = [json.loads(r["detail_json"]) for r in store.runs(dcf_judge.CALIBRATION)]
        store.close()
        found = sum(caught(case, g, read) for g in grades)
        holds = sum(g["result"] == "hold" for g in grades)
        print(f"{name}: right in {found} of {len(grades)} grades; {holds} on hold")


if __name__ == "__main__":
    verbs = {"write": _write, "read": _read}
    if len(sys.argv) != 3 or sys.argv[1] not in verbs:
        sys.exit("usage: python -m kernel.tests.dcf_judge_cases write|read <folder>")
    verbs[sys.argv[1]](Path(sys.argv[2]))
