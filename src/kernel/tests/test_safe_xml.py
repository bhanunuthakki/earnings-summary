"""Hermetic tests for ``kernel.safe_xml``."""

from __future__ import annotations

from pathlib import Path

import pytest

from kernel import safe_xml

SCHEDULE = Path(__file__).resolve().parents[1] / "schedule"


def test_parses_namespaced_utf8_and_utf16_and_repo_tasks() -> None:
    xml = (
        b'<?xml version="1.0"?>'
        b'<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance">'
        b'<xbrli:unit id="u1">USD &amp; EUR</xbrli:unit>'
        b"</xbrli:xbrl>"
    )
    root = safe_xml.fromstring(xml)
    assert root.tag == "{http://www.xbrl.org/2003/instance}xbrl"
    assert root.findtext("{http://www.xbrl.org/2003/instance}unit") == "USD & EUR"

    utf16 = '<?xml version="1.0" encoding="UTF-16"?><Task><Command>run.bat</Command></Task>'.encode(
        "utf-16"
    )
    assert safe_xml.fromstring(utf16).findtext("Command") == "run.bat"

    for task in sorted(SCHEDULE.glob("*.task.xml")):
        parsed = safe_xml.fromstring(task.read_bytes())
        assert parsed.tag.endswith("Task")


def test_allows_doctype_without_entities_and_makes_no_network_call() -> None:
    doc = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE ownershipDocument SYSTEM "http://127.0.0.1:1/unreachable.dtd">'
        b"<ownershipDocument><issuer><issuerCik>0000123456</issuerCik></issuer></ownershipDocument>"
    )
    root = safe_xml.fromstring(doc)
    assert root.findtext("issuer/issuerCik") == "0000123456"


@pytest.mark.parametrize(
    "payload",
    [
        b'<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;">]><lolz>&lol2;</lolz>',
        b'<!DOCTYPE x [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><x>&xxe;</x>',
        b'<!DOCTYPE x [<!ENTITY % pe SYSTEM "http://127.0.0.1:1/pe"> %pe;]><x/>',
        b"<!DOCTYPE x [<!ENTITY % pe \"<!ENTITY inner 'boom'>\"> %pe;]><x>&inner;</x>",
        b'<!DOCTYPE x [<!NOTATION n SYSTEM "cmd"><!ENTITY u SYSTEM "f" NDATA n>]><x/>',
        b'<root><!DOCTYPE x [<!ENTITY a "b">]></root>',
        b'<root><!ENTITY a "b"></root>',
        b"<root>&undeclared;</root>",
        b"not xml at all",
        b"",
        '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE x [<!ENTITY a "b">]><Task>&a;</Task>'.encode(
            "utf-16"
        ),
    ],
)
def test_rejects_entity_declarations_external_refs_and_malformed_xml(payload: bytes) -> None:
    with pytest.raises(safe_xml.ParseError):
        safe_xml.fromstring(payload)
