"""The Code Researcher's grep, run by `SourceSandbox.grep` in a child process.

Python's `re` holds the GIL for a whole match, and a careless pattern on a long
line (RavenNest has JSON files that are one line of a million characters) can
take minutes. In the bot's own process that froze every thread, so the search
runs here instead, where the parent can kill it after a timeout.

Reads a JSON job from stdin and writes the result as JSON to stdout. Uses only
the standard library, so it starts fast with `python -I`.

Job: {"pattern": str, "files": [[rel, absolute path], ...], "limit": int,
"max_file_bytes": int, "max_line_chars": int, "binary_suffixes": [str, ...]}
Result: {"matches": [[rel, line number, text], ...], "truncated": bool}
"""

import json
import os
import re
import sys


def snippet(line: str, match: re.Match, max_chars: int) -> str:
    """The line, or for a long one the part around the match."""
    text = line.strip()
    if len(text) <= max_chars:
        return text
    start = max(0, match.start() - max_chars // 3)
    part = line[start:start + max_chars].strip()
    return ("…" if start > 0 else "") + part


# A match within a line is a match within the file, unless the pattern looks past the
# line: anchors and lookarounds.
_CONTEXT_TOKENS = ("^", "$", "\\A", "\\Z", "\\z", "(?=", "(?!", "(?<")
# Pieces that can run across lines. Across a whole file they can turn a search that is
# linear per line into a quadratic one, so these patterns are searched line by line only.
_CROSSING_TOKENS = ("[^", "\\D", "\\W", "\\n", "\\r", "\\x", "\\u", "\\U", "\\N", "\\0", "\\t", "\\v", "\\f")


def whole_text_prefilter(regex: re.Pattern) -> bool:
    """Whether one search of the whole file can rule it out before the per-line search.

    That search runs in C, and most files have no match, so their lines are never split.
    """
    pattern = regex.pattern
    if regex.flags & re.DOTALL or any(ord(ch) < 0x20 for ch in pattern):
        return False
    return not any(token in pattern for token in (*_CONTEXT_TOKENS, *_CROSSING_TOKENS))


def grep(job: dict) -> dict:
    regex = re.compile(job["pattern"])
    prefilter = whole_text_prefilter(regex)
    limit = job["limit"]
    max_file_bytes = job["max_file_bytes"]
    max_line_chars = job["max_line_chars"]
    binary_suffixes = frozenset(job["binary_suffixes"])
    matches = []
    for rel, full in job["files"]:
        if os.path.splitext(full)[1].lower() in binary_suffixes:
            continue
        try:
            with open(full, "rb") as f:
                if os.fstat(f.fileno()).st_size > max_file_bytes:
                    continue
                # Check for a binary file before reading all of it (Unity textures, models)
                head = f.read(1024)
                if b"\0" in head:
                    continue
                data = head + f.read()
        except OSError:
            continue
        text = data.decode("utf-8", errors="replace")
        if prefilter and regex.search(text) is None:
            continue
        for number, line in enumerate(text.splitlines(), 1):
            match = regex.search(line)
            if match is None:
                continue
            if len(matches) >= limit:
                return {"matches": matches, "truncated": True}
            matches.append([rel, number, snippet(line, match, max_line_chars)])
    return {"matches": matches, "truncated": False}


def main() -> None:
    job = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    sys.stdout.buffer.write(json.dumps(grep(job)).encode("utf-8"))


if __name__ == "__main__":
    main()
