"""Mutable in-memory Markdown draft documents with deferred paste publishing.

Agents (`Orchestrator`, `DataAgent`, `CodeResearcher`) write, edit, read, and
clear a session-scoped `DraftDocument` freely with zero network side effects.
The draft is converted to a paste link (via `upload_to_bin(..., markdown=True)`)
at most once, right when the final reply is ready to be sent to the user.

Documents target BorkedBin's exact Markdown renderer: Python-Markdown
(`markdown>=3.10.2`) with `extensions=["fenced_code", "tables", _SafeMarkdownExtension()]`
and an 80-character title limit.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from bot.ai_help.client import (
    ContextTracker,
    OpenCodeClient,
    ToolError,
    format_overflow_document,
    summarize_overflow_paste,
    summarize_overflow_reply,
)
from bot.ai_help.sanitize import split_for_chat, utf16_len
from bot.ai_help.transcript import Transcript
from bot.ai_help.types import Tool

logger = logging.getLogger(__name__)

MAX_DOCUMENT_BYTES = 64 * 1024
MAX_TITLE_CHARS = 80
MAX_READ_CHARS = 10_000
# Max chat reply length (including the paste URL) when a document is already published.
DOCUMENT_REPLY_MAX_CHARS = 300
# Max plain chat reply length (no drafted document) before auto-uploading to a paste.
AUTO_PASTE_MAX_CHARS = 560
# The `N: ` prefix `read` puts on each line, which a model may copy into old_text.
LINE_PREFIX_RE = re.compile(r"^\d+: ")
DOCUMENT_URL_PLACEHOLDER = "{{document_url}}"

# Single braces too: models sometimes write `{document_url}`.
_PLACEHOLDER_RE = re.compile(r"\{\{?\s*document_url\s*\}\}?", re.IGNORECASE)
_INLINE_CODE_RE = re.compile(r"`+[^`]*`+")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_HTML_TAG_RE = re.compile(
    r"</?(?:a|b|blockquote|br|code|dd|del|details|div|dl|dt|em|h[1-6]|hr|i|img|li|ol|p|pre|"
    r"s|script|span|strong|style|sub|summary|sup|table|tbody|td|th|thead|tr|u|ul)(?:\s+[^>]*)?/?>",
    re.IGNORECASE,
)
_STRIKETHROUGH_RE = re.compile(r"~~\S(?:.*?\S)?~~")
_TASK_LIST_RE = re.compile(r"^\s*[-*+]\s+\[[ xX]\]\s+")
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$")

BORKEDBIN_MARKDOWN_GUIDE = (
    "Documents use standard Python-Markdown with `fenced_code` (```) and pipe `tables` only "
    "(BorkedBin flavor): always put a blank line before lists and tables, use 4-space indentation "
    "for nested lists, and wrap links as [label](https://...) or <https://...>. "
    "Do NOT use raw HTML tags (like <br> or <details> — they are escaped), GFM strikethrough (~~), "
    "task checkboxes (- [x]), GitHub alerts (> [!NOTE]), Mermaid, or LaTeX."
)

PLAYER_TERMS_GUIDE = (
    "Write game terms the way the game shows them on screen and the way chat types them, not the "
    "way the source code names them. Code often counts or names things differently from what "
    "players see: the tower, for example, numbers every part 1-60 straight through as a \"step\", "
    "while players see the floor and part (\"Floor 4, part 2\", typed `!tower 4-2`), so never say "
    "\"step 32\" — say \"4-2\". Internal numbers and names never appear in chat or documents unless "
    "the user specifically asked for code details."
)


def normalize_title(title: str | None) -> str:
    """Normalize a document title to a single line within BorkedBin's 80-char limit."""
    if not title:
        return ""
    return " ".join(str(title).split())[:MAX_TITLE_CHARS]


def strip_document_placeholder(text: str) -> str:
    """Remove any `{{document_url}}` placeholder cleanly without leaving awkward punctuation."""
    if not text or not _PLACEHOLDER_RE.search(text):
        return text
    cleaned = _PLACEHOLDER_RE.sub("", text)
    cleaned = re.sub(r"\s+([,.;!?])", r"\1", cleaned)
    cleaned = re.sub(r"\s*[:\-—–]\s*(?=$|[.!?])", "", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned.strip()


def lint_borkedbin_markdown(content: str) -> list[str]:
    """Return non-blocking warnings for Markdown constructs unsupported by BorkedBin.

    Skips fenced code blocks and inline code spans to avoid false positives.

    Args:
        content: Markdown document content.

    Returns:
        A list of short actionable warning strings (empty when clean).
    """
    if not content:
        return []
    lines = content.splitlines()
    in_fence = False
    fence_char = ""
    fence_len = 0
    has_html = False
    has_gfm_extra = False
    missing_blank_before_table = False
    missing_blank_before_list = False

    prev_kind = "blank"  # "blank" | "text" | "list" | "table" | "heading" | "quote" | "fence"
    for idx, line in enumerate(lines):
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                prev_kind = "fence"
                continue
            if marker[0] == fence_char and len(marker) >= fence_len and line.strip() == marker:
                in_fence = False
                prev_kind = "fence"
                continue
        if in_fence:
            continue

        stripped = line.strip()
        if not stripped:
            prev_kind = "blank"
            continue

        prose = _INLINE_CODE_RE.sub("", line)
        if not has_html and _HTML_TAG_RE.search(prose):
            has_html = True
        if not has_gfm_extra and (_STRIKETHROUGH_RE.search(prose) or _TASK_LIST_RE.match(line)):
            has_gfm_extra = True

        # Check whether this line starts a pipe table (current line has '|' and next line is separator).
        is_table_header = (
            "|" in stripped
            and idx + 1 < len(lines)
            and bool(_TABLE_SEP_RE.match(lines[idx + 1]))
        )
        if is_table_header:
            if prev_kind == "text":
                missing_blank_before_table = True
            prev_kind = "table"
            continue
        if _TABLE_SEP_RE.match(line) or (prev_kind == "table" and "|" in stripped):
            prev_kind = "table"
            continue

        if stripped.startswith("#"):
            prev_kind = "heading"
            continue
        if stripped.startswith(">"):
            prev_kind = "quote"
            continue
        if _LIST_ITEM_RE.match(line):
            if prev_kind == "text":
                missing_blank_before_list = True
            prev_kind = "list"
            continue
        if prev_kind == "list" and (line.startswith("    ") or line.startswith("\t")):
            continue

        prev_kind = "text"

    warnings: list[str] = []
    if has_html:
        warnings.append("Raw HTML tags are escaped on BorkedBin; replace them with Markdown.")
    if has_gfm_extra:
        warnings.append("BorkedBin does not render GFM strikethrough (~~) or task checkboxes (- [x]).")
    if missing_blank_before_table:
        warnings.append("Add a blank line before pipe tables so Python-Markdown renders them.")
    if missing_blank_before_list:
        warnings.append("Add a blank line before lists so Python-Markdown renders them.")
    return warnings


@dataclass(frozen=True)
class DocumentSnapshot:
    """Immutable point-in-time snapshot of a `DraftDocument` for rollback."""

    title: str
    content: str
    version: int
    last_edited_by: str | None
    last_edit_token: str | None


class DraftDocument:
    """Thread-safe mutable Markdown draft scoped to one session or research job."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._title: str = ""
        self._content: str = ""
        self._version: int = 0
        self._last_edited_by: str | None = None
        self._last_edit_token: str | None = None
        self.published_url: str | None = None
        self.published_version: int | None = None

    def to_state(self) -> dict[str, Any]:
        """The document's state as JSON-safe data, for a saved `!ask` thread."""
        with self._lock:
            return {
                "title": self._title,
                "content": self._content,
                "version": self._version,
                "last_edited_by": self._last_edited_by,
                "published_url": self.published_url,
                "published_version": self.published_version,
            }

    @classmethod
    def from_state(cls, state: dict[str, Any] | None) -> DraftDocument:
        """Rebuild a document saved by `to_state` (an empty one for None).

        Args:
            state: The saved state.

        Returns:
            The restored document.
        """
        doc = cls()
        if not state:
            return doc
        doc._title = str(state.get("title") or "")
        doc._content = str(state.get("content") or "")
        doc._version = int(state.get("version") or 0)
        edited_by = state.get("last_edited_by")
        doc._last_edited_by = str(edited_by) if edited_by else None
        url = state.get("published_url")
        doc.published_url = str(url) if url else None
        published_version = state.get("published_version")
        doc.published_version = int(published_version) if isinstance(published_version, int) else None
        return doc

    def unchanged_since_publish(self) -> bool:
        """Whether the document was published and hasn't been edited since."""
        with self._lock:
            return self.published_url is not None and self.published_version == self._version

    @property
    def title(self) -> str:
        with self._lock:
            return self._title

    @property
    def content(self) -> str:
        with self._lock:
            return self._content

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    @property
    def last_edited_by(self) -> str | None:
        with self._lock:
            return self._last_edited_by

    def is_empty(self) -> bool:
        """Whether the document currently has no non-whitespace content."""
        with self._lock:
            return not self._content.strip()

    def byte_size(self) -> int:
        """Current UTF-8 byte length of the document content."""
        with self._lock:
            return len(self._content.encode("utf-8"))

    def line_count(self) -> int:
        """Current number of lines in the document content."""
        with self._lock:
            return len(self._content.splitlines()) if self._content else 0

    def summary(self) -> dict[str, Any]:
        """Compact metadata summary safe to include in prompts or tool results."""
        with self._lock:
            exists = bool(self._content.strip())
            return {
                "exists": exists,
                "title": self._title,
                "bytes": len(self._content.encode("utf-8")),
                "lines": len(self._content.splitlines()) if self._content else 0,
                "version": self._version,
                "last_edited_by": self._last_edited_by,
            }

    def snapshot(self) -> DocumentSnapshot:
        """Capture the current document state for later rollback."""
        with self._lock:
            return DocumentSnapshot(
                title=self._title,
                content=self._content,
                version=self._version,
                last_edited_by=self._last_edited_by,
                last_edit_token=self._last_edit_token,
            )

    def restore_if_token(self, snap: DocumentSnapshot, token: str) -> bool:
        """Restore `snap` if this document was last mutated by `token`.

        Used to roll back partial `DataAgent` edits when a lookup is cancelled by
        a user steer without clobbering unrelated concurrent edits.

        Args:
            snap: Pre-call snapshot captured before the cancellable call started.
            token: Unique edit token passed to the cancelled agent call.

        Returns:
            True if the document was rolled back, False otherwise.
        """
        with self._lock:
            if self._version == snap.version or self._last_edit_token != token:
                return False
            self._title = snap.title
            self._content = snap.content
            self._version = snap.version
            self._last_edited_by = snap.last_edited_by
            self._last_edit_token = snap.last_edit_token
            return True

    @staticmethod
    def _check_size(text: str) -> int:
        size = len(text.encode("utf-8"))
        if size > MAX_DOCUMENT_BYTES:
            raise ToolError(f"Document content is limited to {MAX_DOCUMENT_BYTES // 1024} KB (got {size} bytes)")
        return size

    def write(
        self,
        content: str,
        *,
        title: str | None = None,
        agent: str | None = None,
        edit_token: str | None = None,
    ) -> dict[str, Any]:
        """Create or replace the entire document content (and optional title)."""
        text = str(content)
        if not text.strip():
            raise ToolError("Document content cannot be empty; use action='clear' to discard the document")
        size = self._check_size(text)
        clean_title = normalize_title(title) if title is not None else None
        with self._lock:
            if clean_title is not None:
                self._title = clean_title
            self._content = text
            self._version += 1
            self._last_edited_by = agent
            self._last_edit_token = edit_token
            out_title = self._title
            version = self._version
            lines = len(text.splitlines())
        return {
            "status": "ok",
            "action": "write",
            "title": out_title,
            "bytes": size,
            "lines": lines,
            "version": version,
        }

    def edit(
        self,
        *,
        old_text: str | None = None,
        new_text: str | None = None,
        replace_all: bool = False,
        title: str | None = None,
        agent: str | None = None,
        edit_token: str | None = None,
    ) -> dict[str, Any]:
        """Apply an exact substring replacement and/or update the document title."""
        clean_title = normalize_title(title) if title is not None else None
        has_text_edit = old_text is not None
        if not has_text_edit and clean_title is None:
            raise ToolError("Pass old_text and new_text to edit content, or title to rename the document")
        if has_text_edit:
            old = str(old_text)
            if not old:
                raise ToolError("old_text cannot be empty")
            if new_text is None:
                raise ToolError("Pass new_text when editing content (use empty string '' to delete old_text)")
            new = str(new_text)
        else:
            old = ""
            new = ""

        with self._lock:
            if not self._content.strip():
                raise ToolError("Document is empty; use action='write' first")
            updated = self._content
            replacements = 0
            if has_text_edit:
                occurrences = updated.count(old)
                if occurrences == 0:
                    if LINE_PREFIX_RE.match(old):
                        raise ToolError(
                            "old_text was not found in the document. It starts with a line number like 'N: '; "
                            "leave out the line numbers that read adds"
                        )
                    raise ToolError("old_text was not found in the document; call document(action='read') to inspect it")
                if occurrences > 1 and not replace_all:
                    raise ToolError(
                        f"old_text matched {occurrences} times; include more surrounding context or pass replace_all=true"
                    )
                if replace_all:
                    updated = updated.replace(old, new)
                    replacements = occurrences
                else:
                    updated = updated.replace(old, new, 1)
                    replacements = 1
                if not updated.strip():
                    raise ToolError("Edit would leave the document empty; use action='clear' to discard it")
            size = self._check_size(updated)
            if clean_title is not None:
                self._title = clean_title
            self._content = updated
            self._version += 1
            self._last_edited_by = agent
            self._last_edit_token = edit_token
            out_title = self._title
            version = self._version
            lines = len(updated.splitlines())
        return {
            "status": "ok",
            "action": "edit",
            "title": out_title,
            "replacements": replacements,
            "bytes": size,
            "lines": lines,
            "version": version,
        }

    def read(self, *, start_line: int | None = None, end_line: int | None = None) -> dict[str, Any]:
        """Read the current draft (optionally sliced by 1-based line numbers).

        Each line of `content` is prefixed with its line number as `N: `, like
        `src_read`. The prefixes aren't part of the document.
        """
        with self._lock:
            if not self._content.strip():
                return {"exists": False, "title": "", "version": self._version, "bytes": 0, "total_lines": 0}
            title = self._title
            content = self._content
            version = self._version
            last_edited_by = self._last_edited_by

        all_lines = content.splitlines()
        total_lines = len(all_lines)
        start = max(1, int(start_line)) if start_line is not None else 1
        end = min(total_lines, int(end_line)) if end_line is not None else total_lines
        if start > total_lines:
            sliced = ""
            shown_range = f"{start}-{end}"
        elif end < start:
            raise ToolError("end_line must be >= start_line")
        else:
            sliced = number_lines(all_lines[start - 1 : end], start)
            shown_range = f"{start}-{end}"

        truncated = False
        if len(sliced) > MAX_READ_CHARS:
            sliced = sliced[:MAX_READ_CHARS] + "\n… (truncated; pass start_line/end_line to read more)"
            truncated = True

        result: dict[str, Any] = {
            "exists": True,
            "title": title,
            "version": version,
            "last_edited_by": last_edited_by,
            "bytes": len(content.encode("utf-8")),
            "total_lines": total_lines,
            "showing_lines": shown_range,
            "content": sliced,
        }
        if truncated:
            result["truncated"] = True
        return result

    def clear(self, *, agent: str | None = None, edit_token: str | None = None) -> dict[str, Any]:
        """Discard the current draft so no paste will be uploaded when replying."""
        with self._lock:
            had_content = bool(self._content.strip())
            self._title = ""
            self._content = ""
            self._version += 1
            self._last_edited_by = agent
            self._last_edit_token = edit_token
            version = self._version
        return {
            "status": "cleared",
            "action": "clear",
            "had_content": had_content,
            "version": version,
        }


def number_lines(lines: list[str], start: int = 1) -> str:
    """Join `lines` with each one prefixed `N: `, counting from `start`."""
    return "\n".join(f"{n}: {line}" for n, line in enumerate(lines, start))


def make_document_tool(
    doc: DraftDocument,
    *,
    agent: str,
    transcript: Transcript | None = None,
    edit_token: str | None = None,
) -> Tool:
    """Build the unified `document` tool bound to `doc` for one agent run.

    Args:
        doc: The session-scoped mutable draft document.
        agent: Agent name recorded as `last_edited_by` (`"orchestrator"`, `"data"`, `"researcher"`).
        transcript: Optional session transcript (reserved for future event hooks).
        edit_token: Optional per-call token enabling rollback if the call is cancelled.

    Returns:
        A `Tool` named `"document"` supporting `write`, `edit`, `read`, and `clear`.
    """
    _ = transcript  # tool calls are already logged by run_agent_loop

    async def document(
        action: str,
        title: str | None = None,
        content: str | None = None,
        old_text: str | None = None,
        new_text: str | None = None,
        replace_all: bool = False,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        if act == "write":
            if content is None:
                raise ToolError("action='write' requires content")
            res = doc.write(content, title=title, agent=agent, edit_token=edit_token)
            warnings = lint_borkedbin_markdown(doc.content)
            if warnings:
                res["warnings"] = warnings
            res["note"] = (
                f"Draft saved (not uploaded yet). It will be converted to a paste link when the final "
                f"reply is sent. Reference it with {DOCUMENT_URL_PLACEHOLDER} in the chat reply."
            )
            return res
        if act == "edit":
            res = doc.edit(
                old_text=old_text,
                new_text=new_text,
                replace_all=bool(replace_all),
                title=title,
                agent=agent,
                edit_token=edit_token,
            )
            warnings = lint_borkedbin_markdown(doc.content)
            if warnings:
                res["warnings"] = warnings
            return res
        if act == "read":
            return doc.read(start_line=start_line, end_line=end_line)
        if act == "clear":
            return doc.clear(agent=agent, edit_token=edit_token)
        raise ToolError(f"Unknown document action {action!r}. Use one of: write, edit, read, clear.")

    description = (
        "Draft, inspect, edit, or discard the session's Markdown document for structured or longer answers "
        "(tables, lists, item/build comparisons, formula breakdowns, multi-step guides). "
        "Changes stay in memory with no upload until the final reply is sent to the user (at most one paste link). "
        f"Use {DOCUMENT_URL_PLACEHOLDER} in a short 1-sentence chat headline (under 220 chars) where you want the link "
        "(or call action='clear' to discard). Markdown flavor (BorkedBin): Python-Markdown with fenced_code and pipe "
        "tables only; put a blank line before lists/tables, use 4-space nested lists, no raw HTML, no ~~strikethrough~~ "
        "or - [x] task lists."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["write", "edit", "read", "clear"],
                "description": (
                    "write: create/replace full document; "
                    "edit: replace old_text with new_text (and/or rename title); "
                    "read: inspect current draft, each line prefixed with its number as 'N: ' (the prefix "
                    "is not part of the text, so leave it out of old_text); "
                    "clear: discard draft so no paste is created."
                ),
            },
            "title": {
                "type": "string",
                "description": f"Optional document title (max {MAX_TITLE_CHARS} chars).",
            },
            "content": {
                "type": "string",
                "description": "Markdown text for action='write' (max 64 KB total).",
            },
            "old_text": {
                "type": "string",
                "description": "Exact existing text to replace for action='edit', without read's 'N: ' line prefixes.",
            },
            "new_text": {
                "type": "string",
                "description": "Replacement text for action='edit' (use '' to delete old_text).",
            },
            "replace_all": {
                "type": "boolean",
                "description": "Replace every occurrence of old_text for action='edit' (default false).",
            },
            "start_line": {
                "type": "integer",
                "description": "Optional 1-based start line for action='read'.",
            },
            "end_line": {
                "type": "integer",
                "description": "Optional 1-based end line for action='read'.",
            },
        },
        "required": ["action"],
    }
    return Tool("document", description, parameters, document)


async def _publish_draft(
    *,
    doc: DraftDocument,
    reply: str,
    paste: Callable[[str, str, bool], Awaitable[str | None]],
    fallback_title: str,
    budget: int,
    client: OpenCodeClient,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[Tool] | None,
    session_id: str | None,
    transcript: Transcript | None,
    agent: str,
    context: ContextTracker | None,
    auto_overflow: bool = False,
) -> tuple[str, str | None]:
    """Upload a non-empty `DraftDocument` once and fit the chat reply around its URL."""
    title = normalize_title(doc.title) or normalize_title(fallback_title) or "Document"
    content = doc.content
    url: str | None = None
    try:
        url = await paste(title, content, True)
    except Exception:
        logger.warning("Document paste upload failed (%s)", agent, exc_info=True)
        url = None

    if url:
        doc.published_url = url
        doc.published_version = doc.version
        if transcript is not None:
            extra = {"auto_overflow": True} if auto_overflow else {}
            transcript.side_effect(
                "paste",
                title=title,
                url=url,
                bytes=doc.byte_size(),
                version=doc.version,
                edited_by=doc.last_edited_by,
                agent=agent,
                **extra,
            )
        if _PLACEHOLDER_RE.search(reply):
            final_text = _PLACEHOLDER_RE.sub(url, reply)
        elif reply.strip():
            final_text = reply if url in reply else f"{reply.strip()} {url}"
        else:
            final_text = f"Here are the full details: {url}"

        doc_reply_budget = min(budget, DOCUMENT_REPLY_MAX_CHARS)
        if split_for_chat(final_text, doc_reply_budget, max_parts=1) is None:
            final_text = await summarize_overflow_reply(
                client,
                model=model,
                messages=messages,
                url=url,
                tools=tools,
                session_id=session_id,
                transcript=transcript,
                agent=agent,
                context=context,
            )
        return final_text, url

    if transcript is not None:
        transcript.event(
            "document_publish_failed",
            agent=agent,
            title=title,
            bytes=doc.byte_size(),
            version=doc.version,
        )
    stripped = strip_document_placeholder(reply)
    notice = "I couldn't upload the full document right now."
    final_text = f"{stripped} ({notice})" if stripped else notice
    return final_text, None


async def finalize_document_reply(
    *,
    doc: DraftDocument | None,
    reply: str,
    paste: Callable[[str, str, bool], Awaitable[str | None]] | None,
    fallback_title: str,
    budget: int,
    client: OpenCodeClient,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[Tool] | None = None,
    session_id: str | None = None,
    transcript: Transcript | None = None,
    agent: str = "agent",
    context: ContextTracker | None = None,
) -> tuple[str, str | None]:
    """Publish the draft document (if non-empty) and prepare the final chat reply.

    This is called only once the agent has finished and its reply is ready to be
    sent to the user:
    - If `doc` has content and `paste` is configured, uploads once with
      `markdown=True`, substitutes `{{document_url}}` (or appends the URL if
      omitted), and condenses the chat reply without a second upload if it
      exceeds one short Twitch message (`min(budget, DOCUMENT_REPLY_MAX_CHARS)`).
    - If `doc` was already published (an earlier turn of a resumed `!ask`) and
      hasn't changed since, nothing is uploaded again: `{{document_url}}` becomes
      the earlier link, and the link isn't appended otherwise.
    - If `doc` is empty, cleared, or unchanged and the chat reply overflows 2
      Twitch messages or exceeds `AUTO_PASTE_MAX_CHARS`, first gives the model a
      recovery turn to format the full answer into `doc` in clean Markdown before
      uploading; falls back to `summarize_overflow_paste` only if no formatted
      document is written.

    Args:
        doc: Session draft document, or None if unavailable.
        reply: Raw final chat reply returned by the agent loop.
        paste: Async callable `(title, content, markdown) -> url | None`.
        fallback_title: Title used when the draft has no title (or for overflow).
        budget: First-message UTF-16 character budget for Twitch chat.
        client: OpenCode client for overflow condensation turns.
        model: Model id for overflow condensation turns.
        messages: Conversation history ending with the agent's reply.
        tools: Tool definitions from the conversation (kept unchanged to preserve
            prompt KV cache; stray tool calls are refused in Python).
        session_id: Session id for routing/caching.
        transcript: Optional session transcript.
        agent: Agent name for transcript logging.
        context: The conversation's tracker, for overflow condensation turns.

    Returns:
        `(final_reply, paste_url)` where `paste_url` is None if no paste was uploaded
        (or, for an unchanged earlier document, its link wasn't used).
    """
    text = reply or ""
    unchanged = doc is not None and not doc.is_empty() and doc.unchanged_since_publish()
    if unchanged and doc is not None and doc.published_url and _PLACEHOLDER_RE.search(text):
        return _PLACEHOLDER_RE.sub(doc.published_url, text), doc.published_url
    if doc is not None and not doc.is_empty() and paste is not None and not unchanged:
        return await _publish_draft(
            doc=doc,
            reply=text,
            paste=paste,
            fallback_title=fallback_title,
            budget=budget,
            client=client,
            model=model,
            messages=messages,
            tools=tools,
            session_id=session_id,
            transcript=transcript,
            agent=agent,
            context=context,
        )

    cleaned = strip_document_placeholder(text)
    if (
        cleaned
        and paste is not None
        and (
            split_for_chat(cleaned, budget, max_parts=2) is None
            or utf16_len(" ".join(cleaned.split())) > AUTO_PASTE_MAX_CHARS
        )
    ):
        doc_tool = next((t for t in (tools or ()) if t.name == "document"), None)
        if doc is not None and doc_tool is not None:
            version_before = doc.version
            headline = await format_overflow_document(
                client,
                model=model,
                messages=messages,
                doc_tool=doc_tool,
                tools=list(tools or ()),
                check_written=lambda: doc.version != version_before and not doc.is_empty(),
                session_id=session_id,
                transcript=transcript,
                agent=agent,
                context=context,
            )
            if headline is not None and doc.version != version_before and not doc.is_empty():
                return await _publish_draft(
                    doc=doc,
                    reply=headline,
                    paste=paste,
                    fallback_title=fallback_title,
                    budget=budget,
                    client=client,
                    model=model,
                    messages=messages,
                    tools=tools,
                    session_id=session_id,
                    transcript=transcript,
                    agent=agent,
                    context=context,
                    auto_overflow=True,
                )
        summary, url = await summarize_overflow_paste(
            client,
            model=model,
            messages=messages,
            full_text=cleaned,
            paste=paste,
            title=normalize_title(fallback_title) or "Answer",
            tools=tools,
            session_id=session_id,
            transcript=transcript,
            agent=agent,
            context=context,
        )
        if url:
            return summary, url
    return cleaned, None
