"""Markdown helpers for pastes: escaping text and building pipe tables."""
from __future__ import annotations

import re
from typing import Sequence

# Characters that start Markdown formatting inside a line. The pipe is left to
# `md_cell`, which every table cell goes through.
_SPECIAL = re.compile(r"([\\`*_\[\]<>~])")

_ALIGN = {"l": "---", "r": "---:", "c": ":---:"}


def md_escape(text: object) -> str:
    """Text shown as is: `some_name` stays `some_name` instead of turning italic."""
    return _SPECIAL.sub(r"\\\1", str(text))


def md_cell(value: object) -> str:
    """A table cell: pipes escaped and line breaks flattened, nothing else changed."""
    return str(value).replace("|", "\\|").replace("\n", " ")


def md_table(headers: Sequence[str], rows: Sequence[Sequence[object]], align: str | None = None) -> str:
    """A pipe table. Cells are written as given, apart from `md_cell`.

    `align` has one letter per column: `l`, `r` or `c`. Without it every column
    keeps the renderer's default (left).
    """
    if align is None:
        rule = "|" + "---|" * len(headers)
    else:
        if len(align) != len(headers):
            raise ValueError(f"align has {len(align)} columns, the table has {len(headers)}")
        rule = "|" + "|".join(_ALIGN[a] for a in align) + "|"
    lines = ["| " + " | ".join(md_cell(h) for h in headers) + " |", rule]
    lines += ["| " + " | ".join(md_cell(c) for c in row) + " |" for row in rows]
    return "\n".join(lines)
