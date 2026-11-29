"""``sweep.run``: disclosure changes found in code, kept as ``alerts`` the owner can dismiss.

Three detectors, all deterministic (legacy ``run_disclosure_change_sweep``):

- ``metric_discontinued`` / ``metric_relabeled``: an XBRL tag in the latest companyfacts
  snapshot that stopped appearing in the issuer's filings for longer than its own longest
  earlier gap (counted per axis: annual and quarterly filings apart). A tag of the same
  taxonomy that starts within two filings of the stop, at a value within 25%, makes it a
  relabel, not a discontinuation.
- ``item_reworded`` / ``item_added`` / ``item_removed``: an annual-report item whose
  sentences are a quarter or more new against the prior annual report.
- ``executive_speaker_change``: an executive who spoke on the prior quarter's call and not
  on this one, or the reverse.

Each alert body cites its evidence (``[f:]`` or ``[p:]``); a finding already stored is not
added again, and a dismissed one stays dismissed.
"""

from __future__ import annotations

import datetime as dt
import itertools
import json
import re
from collections import defaultdict
from typing import Any, cast

import requests

from kernel import acquire, extract
from kernel.store import KernelStore

ANNUAL_FORMS = {"10-K", "20-F", "40-F", "10-K/A", "20-F/A"}
QUARTERLY_FORMS = {"10-Q", "10-Q/A", "6-K"}
RECENT_FILINGS = 8  # a stop older than two years of filings is history, not news
MIN_APPEARANCES = 6
SHINGLE = 8
NEW_SHARE = 0.35  # most items change 5-25% a year; past a third is a rewrite
MIN_SHINGLES = 300  # short items (Other information) change wholesale every year
NUMBERS_ITEMS = {"8", "15", "16", "18", "19"}  # statements and exhibits: facts cover them
PARSED_SHARE = 0.8  # fewer items than this share of the other filing's is a parse gap
_WORD = re.compile(r"[a-z0-9]+")


def _alert(store: KernelStore, issuer_id: int, kind: str, body: str) -> int:
    if store.alert_exists(issuer_id, kind, body):
        return 0
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    store.insert_one(
        "alerts", {"issuer_id": issuer_id, "kind": kind, "body": body, "created_at": stamp}
    )
    return 1


# --- XBRL tag lifecycle ---------------------------------------------------------------------


def lifecycle(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Stopped tags in one companyfacts payload (pure): the tag, its axis, last filing and
    value, and the tag that replaced it when one did."""
    seen: dict[str, dict[str, list[tuple[str, float]]]] = {"annual": {}, "quarterly": {}}
    for taxonomy, concepts in cast(dict[str, dict[str, Any]], payload.get("facts") or {}).items():
        for tag, concept in concepts.items():
            for entries in cast(dict[str, list[dict[str, Any]]], concept.get("units", {})).values():
                for entry in entries:
                    form = str(entry.get("form", ""))
                    axis = (
                        "annual"
                        if form in ANNUAL_FORMS
                        else "quarterly"
                        if form in QUARTERLY_FORMS
                        else None
                    )
                    if axis and entry.get("accn") and entry.get("filed"):
                        key = f"{taxonomy}:{tag}"
                        seen[axis].setdefault(key, []).append(
                            (f"{entry['filed']}|{entry['accn']}", float(entry["val"]))
                        )
    found: list[dict[str, Any]] = []
    stopped_on: dict[str, set[str]] = defaultdict(set)
    for axis, tags in seen.items():
        filings = sorted({f for rows in tags.values() for f, _ in rows})
        order = {f: i for i, f in enumerate(filings)}
        first = {tag: min(order[f] for f, _ in rows) for tag, rows in tags.items()}
        for tag, rows in tags.items():
            marks = sorted({order[f] for f, _ in rows})
            if len(marks) < MIN_APPEARANCES:
                continue
            gap = max((b - a - 1 for a, b in itertools.pairwise(marks)), default=0)
            silence = len(filings) - 1 - marks[-1]
            if silence <= max(gap, 1) or silence > RECENT_FILINGS:
                continue
            stopped_on[tag].add(axis)
            last_filing = filings[marks[-1]]
            last_value = next(v for f, v in reversed(sorted(rows)) if f == last_filing)
            taxonomy = tag.split(":")[0]
            successor = next(
                (
                    other
                    for other, start in sorted(first.items(), key=lambda item: item[1])
                    if other != tag
                    and other.startswith(taxonomy + ":")
                    and marks[-1] - 1 <= start <= marks[-1] + 2
                    and last_value
                    and 0.8 <= abs(max(tags[other])[1] / last_value) <= 1.25
                ),
                None,
            )
            found.append(
                {
                    "tag": tag,
                    "axis": axis,
                    "last_filed": last_filing.split("|")[0],
                    "accession": last_filing.split("|")[1],
                    "last_value": last_value,
                    "silent_filings": silence,
                    "longest_gap": gap,
                    "successor": successor,
                }
            )
    alive = {tag for axis, tags in seen.items() for tag in tags if axis not in stopped_on[tag]}
    return [f for f in found if f["tag"] not in alive]  # still filed on another axis


def _tags(store: KernelStore, issuer_id: int) -> int:
    docs = store.documents(issuer_id=issuer_id, kinds=["sec_companyfacts_snapshot"])
    if not docs or not docs[0]["sha256"] or not store.blob(str(docs[0]["sha256"])).is_file():
        return 0
    loaded: object = json.loads(store.blob(str(docs[0]["sha256"])).read_bytes())
    if not isinstance(loaded, dict):
        return 0
    added = 0
    for item in lifecycle(cast(dict[str, Any], loaded)):
        kind = "metric_relabeled" if item["successor"] else "metric_discontinued"
        tail = f"; it continues as {item['successor']}" if item["successor"] else ""
        body = (
            f"{item['tag']} has not appeared in the last {item['silent_filings']} "
            f"{item['axis']} filings (its longest earlier gap was {item['longest_gap']}); "
            f"last filed {item['last_filed']} in accession {item['accession']}{tail}. "
            f"[d:{docs[0]['id']}]"
        )
        added += _alert(store, issuer_id, f"disclosure:{kind}", body)
    return added


# --- annual-report items --------------------------------------------------------------------


def _shingles(text: str) -> set[str]:
    """Eight-word runs with figures and years masked, so this year's numbers in an
    unchanged sentence are not new wording."""
    words = ["#" if w[0].isdigit() else w for w in _WORD.findall(text.lower())]
    return {" ".join(words[i : i + SHINGLE]) for i in range(len(words) - SHINGLE + 1)}


def _items(store: KernelStore, document_id: int) -> dict[str, tuple[str, int]]:
    """``Part <p> Item <n>`` -> (text, first passage id) of one filing's numbered items.
    Titles are left out of the key: filers change their case and wording year to year."""
    out: dict[str, tuple[str, int]] = {}
    for row in store.passages(document_id=document_id):
        locator = json.loads(row["locator_json"] or "{}")
        if not locator.get("item") or locator.get("item") == "cover":
            continue
        key = f"Part {locator.get('part') or '-'} Item {locator['item']}"
        text, first = out.get(key, ("", int(row["id"])))
        out[key] = (f"{text} {row['text']}", first)
    return out


def items(
    current: dict[str, tuple[str, int]], prior: dict[str, tuple[str, int]]
) -> list[tuple[str, str, int]]:
    """(kind, sentence, passage id) for items added, removed or reworded (pure)."""
    out: list[tuple[str, str, int]] = []
    for key, (text, first) in current.items():
        if key not in prior:
            out.append(("item_added", f"{key} is new in this annual report", first))
            continue
        now, before = _shingles(text), _shingles(prior[key][0])
        new = len(now - before) / len(now) if len(now) >= MIN_SHINGLES else 0.0
        if new >= NEW_SHARE and key.rsplit(" ", 1)[-1] not in NUMBERS_ITEMS:
            line = f"{key}: {round(100 * new)} percent of its wording is new since the prior annual report"
            out.append(("item_reworded", line, first))
    out += [
        ("item_removed", f"{key} is no longer in the annual report", first)
        for key, (_, first) in prior.items()
        if key not in current
    ]
    return out


def _prior_annual(store: KernelStore, ticker: str, issuer_id: int) -> list[Any]:
    """The two newest annual reports; the older one is fetched once when only one is held."""
    held = store.documents(issuer_id=issuer_id, kinds=["sec_annual_report"])
    if len(held) != 1 or not held[0]["accession"]:
        return held
    cik = acquire.cik_for(ticker)
    if cik is None:
        return held
    loaded: object = json.loads(
        acquire.get(acquire.SEC_SUBMISSIONS_URL.format(cik=f"{int(cik):010d}"))
    )
    submissions = cast(dict[str, Any], loaded) if isinstance(loaded, dict) else {}
    recent = cast(dict[str, list[str]], submissions.get("filings", {}).get("recent", {}))
    annual = [
        i for i, form in enumerate(recent.get("form", [])) if form in {"10-K", "20-F", "40-F"}
    ]
    older = [i for i in annual if recent["accessionNumber"][i] != held[0]["accession"]]
    if not older:
        return held
    i = older[0]
    folder = acquire.SEC_ARCHIVE_URL.format(
        cik=int(cik), folder=recent["accessionNumber"][i].replace("-", "")
    )
    got = acquire.store_bytes(
        store,
        ticker=ticker,
        source="sec_edgar",
        kind="sec_annual_report",
        url=folder + recent["primaryDocument"][i],
        content=acquire.get(folder + recent["primaryDocument"][i]),
        period_end=recent["reportDate"][i] or recent["filingDate"][i],
        accession=recent["accessionNumber"][i],
    )
    if got.document_id is not None:
        extract.document(store, got.document_id)
    return store.documents(issuer_id=issuer_id, kinds=["sec_annual_report"])


def _annual(store: KernelStore, ticker: str, issuer_id: int) -> int | str:
    held = _prior_annual(store, ticker, issuer_id)
    if len(held) < 2:
        return 0
    current, prior = _items(store, int(held[0]["id"])), _items(store, int(held[1]["id"]))
    if min(len(current), len(prior)) < PARSED_SHARE * max(len(current), len(prior)):
        return "sections_unparsed"  # one filing's items were not found: no change is claimed
    found = items(current, prior)
    return sum(
        _alert(store, issuer_id, f"disclosure:{kind}", f"{line}. [p:{pid}]")
        for kind, line, pid in found
    )


# --- call speakers --------------------------------------------------------------------------


def executives(rows: list[Any]) -> dict[str, int]:
    """Executive speakers of one call -> their first passage id. Titled management turns
    when the transcript has titles, else the speakers of the first six non-operator turns
    (prepared remarks come before questions)."""
    out: dict[str, int] = {}
    titled = [
        r for r in rows if json.loads(r["locator_json"] or "{}").get("speaker_role") == "management"
    ]
    for row in (
        titled or [r for r in rows if r["speaker"] and r["speaker"].lower() != "operator"][:6]
    ):
        out.setdefault(str(row["speaker"]), int(row["id"]))
    return out


def _speakers(store: KernelStore, issuer_id: int) -> int:
    calls: dict[str, list[Any]] = {}
    for doc in store.documents(issuer_id=issuer_id, kinds=sorted(extract.TRANSCRIPT_KINDS)):
        rows = store.passages(document_id=int(doc["id"]))
        end = str(doc["period_end"] or "")[:10]
        if "remarks" in str(doc["url"] or "").lower():
            continue  # prepared remarks name only the speakers who read them
        if rows and end and end not in calls:
            calls[end] = rows
    ends = sorted(calls)
    if len(ends) < 2:
        return 0
    now, before = executives(calls[ends[-1]]), executives(calls[ends[-2]])
    added = 0
    for name in sorted(set(before) - set(now)):
        added += _alert(
            store,
            issuer_id,
            "disclosure:executive_speaker_change",
            f"{name} spoke on the {ends[-2]} call and not on the {ends[-1]} call. [p:{before[name]}]",
        )
    for name in sorted(set(now) - set(before)):
        added += _alert(
            store,
            issuer_id,
            "disclosure:executive_speaker_change",
            f"{name} spoke on the {ends[-1]} call and not on the {ends[-2]} call. [p:{now[name]}]",
        )
    return added


def run(store: KernelStore, ticker: str) -> dict[str, int | str]:
    """All three detectors for one issuer; a fetch failure stops only the annual detector."""
    issuer_id = store.ensure_issuer(ticker)
    done: dict[str, int | str] = {
        "tags": _tags(store, issuer_id),
        "speakers": _speakers(store, issuer_id),
    }
    try:
        done["items"] = _annual(store, ticker, issuer_id)
    except (requests.RequestException, ValueError) as error:
        done["items"] = f"fetch_failed:{type(error).__name__}"
    return done
