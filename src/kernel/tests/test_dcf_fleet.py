"""Which model each company needs (``dcf_tier``), and every company's Sheet at once: the index, the
bulk push, a Sheet linked by hand, the Drive folder, and a Sheet that is in the trash or gone."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from kernel import __main__ as cli
from kernel import dcf, dcf_check, dcf_drivers, dcf_sheets, dcf_tier, gdrive, reader, reader_v4
from kernel.store import KernelStore
from kernel.tests.dcf_sheet_kit import DriveFiles, saved
from kernel.tests.dcf_synthetic import FCFF

FOLDER = "Counterread DCFs"
WHY = "The drivers are not disclosed"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    """ACME and NOW are held, BETA and GAMA under evaluation, WATC is watched. ACME and BETA have
    a model; NOW alone has a driver specification."""
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.begin()
    for name in ("ACME", "NOW"):
        kernel.ensure_issuer(name, list_type="portfolio")
    for name, on_list in (("BETA", "evaluation"), ("GAMA", "evaluation"), ("WATC", "watchlist")):
        kernel.add_to_list(on_list, name, added_at="2026-11-01T00:00:00+00:00")
    kernel.commit()
    for name in ("ACME", "BETA"):
        saved(kernel, name, "fcff", dict(FCFF), on="2026-11-01")
    yield kernel
    kernel.close()


def _push(store: KernelStore, ticker: str, drive: DriveFiles, **how: Any) -> dict[str, Any]:
    return dcf_sheets.push(store, ticker, drive, media=str, **how)


def _all(store: KernelStore, drive: DriveFiles | None = None, **how: Any) -> dict[str, Any]:
    lines = dcf_sheets.push_all(store, client=drive, media=str, **how)
    return {x["ticker"]: (x["action"], x["reason"]) for x in lines}


def _states(store: KernelStore, drive: DriveFiles | None = None) -> dict[str, str]:
    rows = dcf_sheets.index(store, check_drive=drive is not None, client=drive)
    return {r["ticker"]: r["sync"] for r in rows}


# --- the tier --------------------------------------------------------------------------------


def test_the_list_of_a_company_sets_its_tier(store: KernelStore) -> None:
    names = ("ACME", "NOW", "BETA", "GAMA", "WATC", "ELSE")
    assert {t: dcf_tier.of(store, t).state for t in names} == {
        "ACME": "tier_a_pending",
        "NOW": "tier_a",
        "BETA": "tier_b",
        "GAMA": "tier_b",
        "WATC": "none",
        "ELSE": "none",
    }
    store.begin()
    store.set_portfolio(["ACME", "NOW", "BETA"])  # bought: the tier follows
    store.commit()
    assert dcf_tier.of(store, "BETA").state == "tier_a_pending"


def test_an_override_is_a_preview_until_saved_and_default_ends_it(store: KernelStore) -> None:
    shown = dcf_tier.set_tier(store, "acme", "tier_b", WHY)
    assert shown["status"] == "preview" and shown["by"] == "owner"
    assert (shown["before"], shown["after"]) == ("tier_a_pending", "tier_b")
    assert not store.runs("dcf_tier_override:ACME")

    dcf_tier.set_tier(store, "acme", "tier_b", f" {WHY}\n", save_run=True)
    dcf_tier.set_tier(store, "WATC", "tier_a", "Next to buy", save_run=True)
    held = dcf_tier.of(store, "ACME")
    assert held.state == "tier_b" and held.override and held.override["reason"] == WHY
    assert dcf_tier.of(store, "WATC").state == "tier_a_pending"
    assert "WATC" in _states(store)  # the owner asked for a model, so the index lists it

    done = dcf_tier.set_tier(store, "ACME", "default", "They are disclosed now", save_run=True)
    assert done["after"] == "tier_a_pending"
    held = dcf_tier.of(store, "ACME")
    assert held.state == "tier_a_pending" and held.override is None
    assert len(store.runs("dcf_tier_override:ACME")) == 2  # both choices stay


@pytest.mark.parametrize(
    ("ticker", "tier", "reason", "words"),
    [
        ("ACME", "tier_c", WHY, "unknown tier"),
        ("ACME", "none", "  ", "needs a reason"),
        ("ELSE", "tier_b", WHY, "not a company"),
    ],
)
def test_a_tier_is_refused(
    store: KernelStore, ticker: str, tier: str, reason: str, words: str
) -> None:
    with pytest.raises(dcf.DcfError, match=words):
        dcf_tier.set_tier(store, ticker, tier, reason, save_run=True)


def test_the_reader_shows_the_tier_and_who_set_it(store: KernelStore, tmp_path: Path) -> None:
    def section(ticker: str) -> str:
        issuer = store.issuer_id(ticker)
        assert issuer is not None
        return reader_v4.dcf_summary(store, issuer, ticker)

    def library(ticker: str) -> str:
        page = reader_v4.library(store, tmp_path)
        return page.split(f"data-href='/c/{ticker}'", 1)[1].split("</tr>", 1)[0]

    def absent() -> list[str]:
        waiting = {"trades": 0, "challenges": 0, "alerts": 0}
        found = reader_v4.issues(store, tmp_path, waiting)
        return [i.title for i in found if i.title.startswith("No DCF model")]

    for page in (section("ACME"), library("ACME")):
        assert "<span class='k-pill k-pill-accent'" in page and ">Tier A pending</span>" in page
    assert ">Tier A</span>" in section("NOW")  # no model yet, and one is needed
    assert "<span class='k-state'" in library("BETA") and ">Tier B</span>" in library("BETA")
    assert section("WATC") == "" and "Set by you" not in library("ACME")
    assert absent() == ["No DCF model for 2 companies"]

    dcf_tier.set_tier(store, "ACME", "tier_b", WHY, save_run=True)
    dcf_tier.set_tier(store, "GAMA", "none", "Valued on assets", save_run=True)
    for page in (section("ACME"), library("ACME")):
        assert ">Tier B</span>" in page and ">Set by you</span>" in page
        assert f"{WHY}. The Portfolio default is Tier A." in page
    assert ">No DCF needed</span>" in library("GAMA")
    assert absent() == ["No DCF model for 1 company"]  # none is needed for GAMA
    assert reader_v4.step_name("dcf_tier_override:ACME") == "DCF tier choice"


# --- the index -------------------------------------------------------------------------------


def test_the_index_has_one_row_for_each_company(store: KernelStore) -> None:
    drive = DriveFiles()
    sheet = _push(store, "ACME", drive)
    rows = {r["ticker"]: r for r in dcf_sheets.index(store)}
    assert list(rows) == ["ACME", "NOW", "BETA", "GAMA"]  # by list, then by name
    acme, run = rows["ACME"], dcf.latest(store, "ACME")
    assert run is not None
    want: dict[str, Any] = {
        "list": "Portfolio",
        "tier": "tier_a_pending",
        "override": None,
        "run": run["id"],
        "run_date": "2026-11-01",
        "engine": "fcff",
        "sheet_id": sheet["sheet_id"],
        "url": sheet["url"],
        "sync": "in_sync",
        "drive_checked": False,
        "review": "cannot_judge",
        "grade": "ungraded",
    }
    assert {k: acme[k] for k in want} == want
    assert (rows["BETA"]["sync"], rows["GAMA"]["sync"]) == ("unlinked", "no_model")
    assert rows["GAMA"]["run"] is None and rows["GAMA"]["review"] is None
    whole = dcf_sheets.index(store, include_watchlist=True)
    assert (whole[-1]["ticker"], whole[-1]["tier"]) == ("WATC", "none")
    saved(store, "ACME", "fcff", dict(FCFF) | {"exit_multiple": 9.0}, on="2026-11-02")
    assert _states(store)["ACME"] == "sheet_behind"


def test_the_index_finds_an_edited_a_trashed_and_a_missing_sheet(store: KernelStore) -> None:
    drive = DriveFiles()
    acme, beta = (_push(store, t, drive)["sheet_id"] for t in ("ACME", "BETA"))
    assert _states(store, drive)["ACME"] == "in_sync"
    drive.touch(acme)
    assert _states(store, drive)["ACME"] == "owner_edited"
    drive.held[acme]["trashed"] = True
    del drive.held[beta]
    found = _states(store, drive)
    assert (found["ACME"], found["BETA"]) == ("trashed", "trashed")
    drive.down.add(beta)  # Drive fails for one: it is not known, and the others still show
    rows = {r["ticker"]: r for r in dcf_sheets.index(store, check_drive=True, client=drive)}
    assert (rows["BETA"]["sync"], rows["BETA"]["drive_checked"]) == ("unknown", False)
    assert "HTTP 500" in rows["BETA"]["sync_why"] and rows["ACME"]["sync"] == "trashed"


def test_a_sheet_that_drive_stamps_late_is_not_edited(store: KernelStore) -> None:
    """Drive can answer an upload with a time before the last one that it gives the new Sheet."""

    class Late(DriveFiles):
        def create(self, **how: Any) -> Any:
            made = super().create(**how)
            answer = dict(cast(Any, made.result))
            self.held[answer["id"]]["modifiedTime"] = "2026-11-01T00:01:01.700Z"
            made.result = answer
            return made

    drive = Late()
    sheet = _push(store, "ACME", drive)["sheet_id"]
    held = json.loads(store.runs("dcf_sheet:ACME")[-1]["detail_json"])
    assert held["modified_time"] == "2026-11-01T00:01:01.700Z"  # read back, not the answer
    at = "2026-11-01T00:01:{}Z"
    for later, state in (("11.700", "in_sync"), ("11.701", "owner_edited")):
        drive.held[sheet]["modifiedTime"] = at.format(later)
        assert _states(store, drive)["ACME"] == state
        assert (dcf_sheets.edited_since(store, "ACME", drive) is None) is (state == "in_sync")


def test_a_failed_look_after_the_upload_still_records_the_sheet(store: KernelStore) -> None:
    class Fails(DriveFiles):
        def create(self, **how: Any) -> Any:
            made = super().create(**how)
            self.down.add(str(cast(Any, made.result)["id"]))
            return made

    sheet = _push(store, "ACME", Fails())["sheet_id"]
    held = json.loads(store.runs("dcf_sheet:ACME")[-1]["detail_json"])
    assert (held["sheet_id"], held["modified_time"]) == (sheet, "2026-11-01T00:01:00.000Z")


# --- a Sheet that is gone --------------------------------------------------------------------


def test_nothing_goes_to_or_comes_from_a_sheet_in_the_trash(store: KernelStore) -> None:
    drive = DriveFiles()
    old = _push(store, "ACME", drive)["sheet_id"]
    drive.held[old]["trashed"] = True
    sent = list(drive.calls)
    with pytest.raises(dcf_sheets.SheetGoneError, match="in the Drive trash; restore it"):
        _push(store, "ACME", drive)
    with pytest.raises(dcf_sheets.SheetGoneError, match="in the Drive trash"):
        dcf_sheets.pull(store, "ACME", drive, on="2026-11-02")
    assert drive.calls == sent
    made = _push(store, "ACME", drive, overwrite=True)
    assert made["created"] and made["sheet_id"] != old
    record = json.loads(store.runs("dcf_sheet:ACME")[-1]["detail_json"])
    assert record["replaced"] == old and not record["overwrote"]
    assert _states(store, drive)["ACME"] == "in_sync"
    page = reader.sheet_gone_page("ACME", "the Sheet is in the Drive trash")
    assert "Make a new Sheet" in page and "name='overwrite' value='1'" in page


def test_a_drive_failure_is_not_a_missing_sheet(store: KernelStore) -> None:
    drive = DriveFiles()
    drive.down.add(_push(store, "ACME", drive)["sheet_id"])
    with pytest.raises(gdrive.DriveError, match="HTTP 500"):
        _push(store, "ACME", drive, overwrite=True)  # it may exist: no second Sheet is made
    assert len(store.runs("dcf_sheet:ACME")) == 1


# --- the folder ------------------------------------------------------------------------------


def test_a_new_sheet_goes_into_the_folder(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    drive = DriveFiles()
    first = _push(store, "ACME", drive, folder="Bob's \\ DCFs")["sheet_id"]
    (folder,) = [f for f in drive.held.values() if f["mimeType"] == dcf_sheets.FOLDER]
    assert folder["name"] == "Bob's \\ DCFs" and drive.held[first]["parents"] == [folder["id"]]
    monkeypatch.setenv(dcf_sheets.FOLDER_ENV, "Bob's \\ DCFs")
    second = _push(store, "BETA", drive)["sheet_id"]  # found by its name, not made twice
    assert drive.held[second]["parents"] == [folder["id"]]
    assert len(drive.held) == 3


def test_the_folder_comes_from_the_file_beside_the_database(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dashboard runs as another account, which has no environment of the owner."""
    path = store.path.with_name(dcf_sheets.FOLDER_FILE)
    assert dcf_sheets.wanted_folder(store) is None
    path.write_text(json.dumps({"folder": f" {FOLDER} "}), "utf-8-sig")  # as PowerShell writes it
    assert dcf_sheets.wanted_folder(store) == FOLDER
    drive = DriveFiles()
    first = _push(store, "ACME", drive)["sheet_id"]
    (folder,) = [f["id"] for f in drive.held.values() if f["mimeType"] == dcf_sheets.FOLDER]
    _all(store, drive, dry_run=False)
    assert [f["parents"] for f in drive.held.values() if f["id"] != folder] == [[folder]] * 2

    monkeypatch.setenv(dcf_sheets.FOLDER_ENV, "Of the owner")
    assert dcf_sheets.wanted_folder(store) == "Of the owner"
    assert dcf_sheets.wanted_folder(store, "Asked for") == "Asked for"
    monkeypatch.delenv(dcf_sheets.FOLDER_ENV)
    drive.held[first]["trashed"] = True
    made = len(drive.held)
    for bad, why in (("{", "unreadable"), ("[]", "names no"), ('{"folder": ""}', "names no")):
        path.write_text(bad, "utf-8")
        with pytest.raises(dcf.DcfError, match=why):
            _push(store, "ACME", drive, overwrite=True)
    assert len(drive.held) == made  # a Sheet never lands in the wrong place unsaid


def test_a_folder_id_must_be_a_folder_this_app_can_see() -> None:
    drive, known, other = DriveFiles(), "F" * 33, "S" * 33
    drive.add(known, dcf_sheets.FOLDER)
    drive.add(other, dcf_sheets.SHEET)
    assert dcf_sheets.folder_id(drive, known) == known
    address = f"https://drive.google.com/drive/folders/{known}?usp=sharing"
    assert dcf_sheets.folder_id(drive, address) == known
    with pytest.raises(dcf.DcfError, match="not a folder"):
        dcf_sheets.folder_id(drive, other)
    with pytest.raises(dcf.DcfError, match="cannot see it"):
        dcf_sheets.folder_id(drive, "X" * 33)
    for n in range(2):
        drive.add(f"twin-{n}", dcf_sheets.FOLDER, FOLDER)
    with pytest.raises(dcf.DcfError, match="more than one"):
        dcf_sheets.folder_id(drive, FOLDER)
    assert not drive.calls


# --- the bulk push ---------------------------------------------------------------------------


def test_push_all_shows_first_and_then_brings_every_sheet_up_to_date(store: KernelStore) -> None:
    drive = DriveFiles()
    plan = {
        "ACME": ("would_create", "unlinked"),
        "NOW": ("skipped", "no_model"),
        "BETA": ("would_create", "unlinked"),
        "GAMA": ("skipped", "no_model"),
    }
    assert _all(store) == plan and _all(store, drive, folder=FOLDER) == plan
    assert not drive.held and not store.runs("dcf_sheet:ACME")

    done = _all(store, drive, folder=FOLDER, dry_run=False)
    assert (done["ACME"], done["BETA"]) == (("created", "unlinked"),) * 2
    assert drive.calls == [
        f"create {FOLDER}",
        "create ACME DCF (Counterread)",
        "create BETA DCF (Counterread)",
    ]
    (folder,) = [f["id"] for f in drive.held.values() if f["mimeType"] == dcf_sheets.FOLDER]
    assert [f["parents"] for f in drive.held.values() if f["id"] != folder] == [[folder]] * 2

    saved(store, "BETA", "fcff", dict(FCFF) | {"exit_multiple": 9.0}, on="2026-11-02")
    done = _all(store, drive, folder=FOLDER, dry_run=False)
    assert done["ACME"] == ("skipped", "in_sync") and done["BETA"] == ("updated", "sheet_behind")
    assert drive.calls[3:] == ["update BETA DCF (Counterread)"]


def test_push_all_never_replaces_an_edited_or_trashed_sheet_unasked(store: KernelStore) -> None:
    drive = DriveFiles()
    acme, beta = (_push(store, t, drive)["sheet_id"] for t in ("ACME", "BETA"))
    drive.touch(acme)
    drive.held[beta]["trashed"] = True
    sent = list(drive.calls)
    done = _all(store, drive, dry_run=False)
    assert done["ACME"] == ("skipped", "owner_edited") and done["BETA"] == ("skipped", "trashed")
    assert drive.calls == sent
    done = _all(store, drive, dry_run=False, overwrite=True)
    assert done["ACME"] == ("updated", "owner_edited") and done["BETA"] == ("created", "trashed")


def test_push_all_skips_a_blocked_workbook_and_goes_on(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = dcf_check.check

    def check(store: KernelStore, row: Any, path: Path, **how: Any) -> dcf_check.Report:
        if row["ticker"] == "ACME":
            return dcf_check.Report((dcf_check.Finding("L1-x", "block", (), "a broken total"),))
        return real(store, row, path, **how)

    monkeypatch.setattr(dcf_check, "check", check)
    assert _all(store)["ACME"] == ("skipped", "blocked")  # the preview says so too
    drive = DriveFiles()
    done = _all(store, drive, dry_run=False)
    assert done["ACME"] == ("skipped", "blocked") and done["BETA"] == ("created", "unlinked")
    assert drive.calls == ["create BETA DCF (Counterread)"]


def test_push_all_follows_the_tier_and_the_list(store: KernelStore) -> None:
    assert set(_all(store, include_evaluation=False)) == {"ACME", "NOW"}
    dcf_tier.set_tier(store, "BETA", "none", "Valued on assets", save_run=True)
    assert _all(store)["BETA"] == ("skipped", "no_tier")


def test_a_sheet_of_an_older_layout_is_behind(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    drive = DriveFiles()
    _push(store, "ACME", drive)
    monkeypatch.setattr(dcf_sheets.dcf_workbook, "LAYOUT_VERSION", 99)
    assert _states(store)["ACME"] == "sheet_behind"


# --- a linked Sheet --------------------------------------------------------------------------


def test_a_link_is_a_preview_until_saved_and_protects_what_the_sheet_holds(
    store: KernelStore,
) -> None:
    drive = DriveFiles()
    sheet = drive.add("made-before", dcf_sheets.SHEET, "ACME DCF")
    shown = dcf_sheets.link(store, "acme", f"https://docs.google.com/spreadsheets/d/{sheet}/edit")
    assert shown["status"] == "preview" and not shown["drive_checked"]
    assert shown["sheet_id"] == sheet and not store.runs("dcf_sheet:ACME")

    done = dcf_sheets.link(store, "ACME", sheet, save=True, client=drive)
    assert done["status"] == "saved" and done["name"] == "ACME DCF"
    assert dcf_sheets.sheet_id(store, "ACME") == sheet
    assert _states(store)["ACME"] == _states(store, drive)["ACME"] == "owner_edited"
    with pytest.raises(dcf_sheets.SheetEditedError, match="pull first"):
        _push(store, "ACME", drive)  # the kernel never read what is in it
    assert not _push(store, "ACME", drive, overwrite=True)["created"]
    assert _states(store, drive)["ACME"] == "in_sync"


def test_a_link_back_to_a_sheet_of_the_kernel_keeps_what_is_known_of_it(
    store: KernelStore,
) -> None:
    drive = DriveFiles()
    first = _push(store, "ACME", drive)["sheet_id"]
    other = drive.add("other", dcf_sheets.SHEET)
    dcf_sheets.link(store, "ACME", other, save=True, client=drive)
    back = dcf_sheets.link(store, "ACME", first, save=True, client=drive)
    assert back["replaced"] == other and _states(store, drive)["ACME"] == "in_sync"
    drive.touch(first)
    assert _states(store, drive)["ACME"] == "owner_edited"


def test_a_link_is_refused(store: KernelStore) -> None:
    drive = DriveFiles()
    taken = _push(store, "BETA", drive)["sheet_id"]
    drive.add("binned", dcf_sheets.SHEET, trashed=True)
    drive.add("folder", dcf_sheets.FOLDER)
    for ticker, sheet, words in (
        ("ACME", taken, "is the Sheet of BETA"),
        ("ACME", "binned", "in the Drive trash"),
        ("ACME", "absent", "sees only the Sheets it made"),
        ("ACME", "folder", "not a Google Sheet"),
        ("ACME", "no id", "not a Sheet ID"),
        ("ELSE", "absent", "not a company"),
    ):
        with pytest.raises(dcf.DcfError, match=words):
            dcf_sheets.link(store, ticker, sheet, save=True, client=drive)
    assert not store.runs("dcf_sheet:ACME")


def test_a_link_is_refused_for_a_sheet_of_a_company_on_no_list(store: KernelStore) -> None:
    """GONE left the lists and never had a model; the record of its Sheet still holds."""
    drive, moved = DriveFiles(), "gone-second"
    for sheet in ("gone-first", moved):
        drive.add(sheet, dcf_sheets.SHEET)
        store.ensure_issuer("GONE")
        dcf_sheets.link(store, "GONE", sheet, save=True, client=drive)
    assert dcf.latest(store, "GONE") is None
    assert "GONE" not in {r["ticker"] for r in dcf_sheets.index(store)}
    for save in (False, True):  # the preview says so too
        with pytest.raises(dcf.DcfError, match="is the Sheet of GONE"):
            dcf_sheets.link(store, "ACME", moved, save=save, client=drive)
    # Only the newest pointer counts: GONE let the first Sheet go.
    assert dcf_sheets.link(store, "ACME", "gone-first", save=True, client=drive)["replaced"] is None
    assert store.jobs("dcf_sheet:") == ["dcf_sheet:ACME", "dcf_sheet:GONE"]


# --- the commands ----------------------------------------------------------------------------


def test_the_commands(
    store: KernelStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    drive = DriveFiles()
    monkeypatch.setattr(dcf_sheets, "upload_body", str)

    def refuse() -> Any:
        raise AssertionError("a preview opened Drive")

    def run(*args: str) -> tuple[int, str]:
        code = cli.main(["dcf", args[0], "--db", str(tmp_path / "k.db"), *args[1:]])
        got = capsys.readouterr()
        return code, got.out + got.err

    monkeypatch.setattr(dcf_sheets, "drive", refuse)
    code, text = run("index")
    head, *rows = text.splitlines()
    assert code == 0 and head.split()[:3] == ["ticker", "list", "tier"]
    assert rows[0].split()[:3] == ["ACME", "Portfolio", "tier_a_pending"]
    assert "Drive was not read" in text
    code, text = run("index", "--json", "--include-watchlist")
    assert code == 0 and "WATC" in text
    code, text = run("push-all", "--folder", FOLDER)
    assert code == 0 and "2 would create, 2 skipped" in text and "nothing was sent" in text
    tier = ("set-tier", "--ticker", "ACME", "--reason", WHY)
    assert run(*tier)[0] == 2
    code, text = run(*tier, "--tier", "tier_b")
    assert code == 0 and json.loads(text)["status"] == "preview"
    code, text = run(*tier, "--tier", "tier_b", "--save")
    assert code == 0 and dcf_tier.of(store, "ACME").state == "tier_b"
    assert run("link", "--ticker", "ACME")[0] == 2
    assert run("link", "--ticker", "ACME", "--sheet-id", "s-1")[0] == 0

    monkeypatch.setattr(dcf_sheets, "drive", lambda: drive)
    code, text = run("link", "--ticker", "ACME", "--sheet-id", "s-1", "--save")
    assert code == 1 and "s-1" not in drive.held and "cannot see it" in text
    code, text = run("push-all", "--folder", FOLDER, "--apply", "--portfolio-only")
    assert code == 0 and "1 created, 1 skipped" in text and "BETA" not in text
    drive.down.add(str(dcf_sheets.sheet_id(store, "ACME")))
    code, text = run("push-all", "--apply")
    assert code == 1 and "HTTP 500" in text and "1 failed" in text
    assert dcf_sheets.sheet_id(store, "BETA")  # one failure did not stop the other


def test_every_driver_specification_reads() -> None:
    """The tier asks for the specification on each page, so a bad file must not reach one."""
    folder = Path(dcf_drivers.__file__).with_name("dcf_specs")
    names = [p.stem for p in folder.glob("*.json")]
    assert names and all(dcf_drivers.load_spec(n) for n in names)


class _NoShare(DriveFiles):
    """A Drive that refuses to share a file until ``open`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.open = False
        self.shared: list[str] = []

    def permissions(self) -> Any:
        return SimpleNamespace(create=self._share)

    def _share(self, *, fileId: str, body: dict[str, Any], **_: Any) -> Any:  # noqa: N803
        def execute() -> dict[str, Any]:
            if not self.open:
                raise gdrive.DriveError("Drive POST HTTP 403", status=403)
            self.shared.append(f"{fileId} {body['emailAddress']}")
            return {"id": "p1"}

        return SimpleNamespace(execute=execute)


def test_a_sheet_that_cannot_be_shared_is_recorded_and_shared_later(store: KernelStore) -> None:
    drive, owner = _NoShare(), "owner@example.com"
    with pytest.raises(dcf.DcfError, match="recorded but not shared"):
        _push(store, "ACME", drive, share_with=owner)
    assert not store.in_transaction
    (record,) = store.runs("dcf_sheet:ACME")
    assert json.loads(record["detail_json"])["sheet_id"] == "file-1"
    assert _states(store, drive)["ACME"] == "in_sync"

    drive.open = True
    again = _push(store, "ACME", drive, share_with=owner)
    assert (again["sheet_id"], again["created"]) == ("file-1", False)  # no second Sheet
    assert drive.shared == [f"file-1 {owner}"]
    assert [c for c in drive.calls if c.startswith("create")] == ["create ACME DCF (Counterread)"]
