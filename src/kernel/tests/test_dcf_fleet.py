"""Which model each company needs (``dcf_tier``) and driver specification integrity."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from kernel import dcf, dcf_drivers, dcf_tier, reader_v4
from kernel.store import KernelStore
from kernel.tests.dcf_sheet_kit import saved
from kernel.tests.dcf_synthetic import FCFF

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


def test_every_driver_specification_reads() -> None:
    """The tier asks for the specification on each page, so a bad file must not reach one."""
    folder = Path(dcf_drivers.__file__).with_name("dcf_specs")
    names = [p.stem for p in folder.glob("*.json")]
    assert names and all(dcf_drivers.load_spec(n) for n in names)
