"""``kernel.judge``: the reply parser every eval uses. Judge choice and queued runs are covered in
``test_judge_and_grace.py``."""

from __future__ import annotations

import pytest

from kernel import judge

WON = {"winner": "A"}


@pytest.mark.parametrize(
    ("reply", "want"),
    [
        ('{"winner": "A"}', WON),
        ('My verdict:\n{"winner": "A"}\nDone.', WON),
        ('```json\n{"winner": "A"}\n```', WON),
        ('```json\n{"winner": "A"}\n```\nNote: {not json}', WON),
        ('```json {"winner": "A"}```', WON),
        ('```\n{"winner": "A"}', WON),  # a fence that never closes
        ('{"winner": "A"}\n{"winner": "B"}', None),  # two answers are none
        ("{bad json}", None),
        ('{"winner": "A"', None),
        ('["A"]', None),
        ("} {", None),
        ("```", None),
        ("", None),
    ],
)
def test_parse_json_reads_the_one_object_in_a_reply(
    reply: str, want: dict[str, str] | None
) -> None:
    assert judge.parse_json(reply) == want
