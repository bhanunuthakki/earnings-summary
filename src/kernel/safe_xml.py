"""Safe XML parsing over the standard library (no ``defusedxml`` dependency).

Guards the XML prolog with Expat to forbid entity declarations and external references
before delegating full parsing to C-accelerated ``xml.etree.ElementTree.fromstring``.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import NoReturn
from xml.parsers import expat

Element = ET.Element
ParseError = ET.ParseError

_CHUNK_BYTES = 4096


class _PrologClearError(Exception):
    """Raised on the root start element once the XML prolog passes without entities."""


def _forbid(*_args: object) -> NoReturn:
    raise ParseError("XML entity declarations and external references are forbidden")


def _prolog_done(_name: str, _attrs: object) -> NoReturn:
    raise _PrologClearError


def fromstring(data: bytes | str) -> ET.Element:
    """Parse XML text or bytes, rejecting entity declarations and external references."""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    guard = expat.ParserCreate()
    guard.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    guard.EntityDeclHandler = _forbid
    guard.UnparsedEntityDeclHandler = _forbid
    guard.ExternalEntityRefHandler = _forbid
    guard.StartElementHandler = _prolog_done
    try:
        view = memoryview(raw)
        total = len(view)
        for offset in range(0, total, _CHUNK_BYTES):
            chunk = bytes(view[offset : offset + _CHUNK_BYTES])
            guard.Parse(chunk, offset + _CHUNK_BYTES >= total)
    except _PrologClearError:
        pass
    except expat.ExpatError as err:
        raise ParseError(str(err)) from err
    return ET.fromstring(raw)
