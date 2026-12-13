"""Conversations as HTML, for `/s/<thread_id>` and the `!aisessions` pages at `/h/<id>`.

Both pages show a conversation the same way, built straight from the
`Conversation` the `!aisession` paste is made from, so they never show more than
the paste: the same lines, the same redaction, the same tool descriptions
(`render_single`). The bot's `[AI] ` prefix is left off, since its lines are
labelled.

Each line keeps its UTC time in a `<time datetime>`; `conv.js` shows it in the
viewer's time zone. All text is HTML-escaped. Only http(s) URLs, and the site's
own bare chat links (`rf.borkedcube.moe/d/…`, which older transcripts have), become
links. A link to a published document shows its title when `doc_title` knows it.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bot.ai_help.chat_transcript import (
    SKIPPED_TOOLS,
    AgentNote,
    THREAD_ID_RE,
    ChatLine,
    Conversation,
    SessionFile,
    ToolCall,
    _plain,
    channel_tag,
    describe_run,
    span_text,
)

DocTitle = Callable[[str], "str | None"]

_SESSION_ID_RE = re.compile(r"(?<![0-9A-Za-z])[0-9a-f]{12}(?![0-9A-Za-z])")
FILE_KEY_RE = re.compile(r"^[0-9a-f]{10}$")
# Subagents inside subagents, at most this deep.
MAX_DEPTH = 4
MAX_DETAIL_CHARS = 20_000

_URL_RE = re.compile(r"https?://\S+")
_DOC_PATH_RE = re.compile(r"/d/([0-9a-f]{16})/?$")
_TRAILING = ").,;:!?'\""
OUTCOME_CLASSES = {
    "answered": "ok", "running": "live", "parked": "ok", "stopped": "bad", "no reply": "bad",
    "error": "bad", "failed": "bad", "cancelled": "bad",
}


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def time_html(ts: float, *, fmt: str = "time") -> str:
    """A `<time>` with its UTC text; `conv.js` rewrites it in local time.

    Args:
        ts: Epoch seconds.
        fmt: `time` (`14:32:05`), `short` (`14:32`), `day` (`Dec 6 14:32`) or `date` (`Sunday, Dec 6`).
    """
    dt = datetime.fromtimestamp(ts, UTC)
    if fmt == "time":
        text = dt.strftime("%H:%M:%S")
    elif fmt == "short":
        text = dt.strftime("%H:%M")
    elif fmt == "day":
        text = f"{dt.strftime('%b')} {dt.day} {dt.strftime('%H:%M')}"
    else:
        text = f"{dt.strftime('%A, %b')} {dt.day}"
    return (f'<time datetime="{_iso(ts)}" data-fmt="{fmt}" title="{_iso(ts).replace("T", " ")[:-1]} UTC">'
            f"{text}</time>")


class Linker:
    """Turns a chat line's text into escaped HTML with links, and marks search matches.

    Args:
        site_host: The site's host (`rf.borkedcube.moe`), whose bare links become links; empty for none.
        doc_title: A published document's title by its id, or None.
        highlight: Text to mark (case-insensitive); empty for none.
    """

    def __init__(self, site_host: str = "", doc_title: DocTitle | None = None, highlight: str = ""):
        self.site_host = site_host.lower()
        self.doc_title = doc_title
        self.highlight = " ".join(highlight.split())
        parts = [r"https?://\S+"]
        if self.site_host:
            parts.append(re.escape(self.site_host) + r"/[A-Za-z0-9_./?=&#%-]+")
        self._link_re = re.compile("|".join(parts), re.IGNORECASE)
        self._mark_re = re.compile(re.escape(self.highlight), re.IGNORECASE) if self.highlight else None

    def text(self, raw: str) -> str:
        """Escaped, with matches in `<mark>`."""
        if self._mark_re is None:
            return html.escape(raw, quote=False)
        out: list[str] = []
        pos = 0
        for m in self._mark_re.finditer(raw):
            out.append(html.escape(raw[pos:m.start()], quote=False))
            out.append(f"<mark>{html.escape(m.group(0), quote=False)}</mark>")
            pos = m.end()
        out.append(html.escape(raw[pos:], quote=False))
        return "".join(out)

    def link(self, target: str) -> str:
        href = target if target.lower().startswith(("http://", "https://")) else f"https://{target}"
        attrs = 'rel="nofollow noopener noreferrer" target="_blank"'
        m = _DOC_PATH_RE.search(href.split("?", 1)[0].split("#", 1)[0])
        own = self.site_host and href.lower().split("://", 1)[1].startswith(self.site_host + "/")
        if m is not None and own and self.doc_title is not None:
            title = self.doc_title(m.group(1))
            if title:
                return (f'<a class="doc-link" href="{html.escape(href)}" {attrs}>'
                        f'<span class="doc-icon" aria-hidden="true">▤</span>{html.escape(title, quote=False)}</a>')
        return f'<a href="{html.escape(href)}" {attrs}>{html.escape(target, quote=False)}</a>'

    def line(self, raw: str) -> str:
        clean = _plain(raw)
        out: list[str] = []
        pos = 0
        for m in self._link_re.finditer(clean):
            target = m.group(0).rstrip(_TRAILING)
            if not target:
                continue
            out.append(self.text(clean[pos:m.start()]))
            out.append(self.link(target))
            pos = m.start() + len(target)
        out.append(self.text(clean[pos:]))
        return "".join(out)


def outcome_html(outcome: str) -> str:
    cls = OUTCOME_CLASSES.get(outcome, "muted")
    return f'<span class="outcome outcome-{cls}">{html.escape(outcome)}</span>'


def heading_html(conv: Conversation, now: float, *, link: str | None = None) -> str:
    """The conversation's header: start time, who, channels, length, outcome; all of it a link to its page when given."""
    span = (now - conv.start) if conv.running else (conv.last - conv.start)
    when = time_html(conv.start, fmt="day")
    chips = "".join(
        f'<span class="chip" data-channel="{html.escape(c.lstrip("#").lower())}">{html.escape(channel_tag(c))}</span>'
        for c in conv.channels
    )
    who = html.escape(conv.owner or "someone")
    body = (
        f'<span class="conv-when">{when}</span> <span class="conv-who">{who}</span>'
        f'{" " + chips if chips else ""} <span class="conv-meta">{span_text(span)}</span> {outcome_html(conv.outcome)}'
    )
    return f'<a class="conv-link" href="{html.escape(link)}">{body}</a>' if link else body


def redact(text: str) -> str:
    """`text` without anything shaped like a session or thread id (12 hex digits)."""
    return _SESSION_ID_RE.sub("…", text)


def file_key(path: str) -> str:
    """A transcript's key in step links: a hash of its file name, so no session id shows."""
    return hashlib.sha1(Path(path).name.encode("utf-8")).hexdigest()[:10]


class Steps:
    """A conversation's sessions as a tree, for listing tool calls and the subagents they started.

    A subagent hangs under the `delegate_task` call that started it (same session,
    same `task_id`), or under the last call its parent made before it started.

    Args:
        conv: The conversation.
        base: `/s/<thread_id>`, where a step's arguments and result load from; None for no loading.
        agent_base: Where a subagent's tab is: `""` on its own page (links are `#a-<key>`), the
            page's link elsewhere (`/s/<thread_id>#a-<key>`), or None to show subagents inline.
    """

    def __init__(self, conv: Conversation, base: str | None, agent_base: str | None = None):
        self.conv = conv
        self.base = base
        self.agent_base = agent_base
        files = [*conv.sessions, *conv.children]
        self.files = {f.session_id: f for f in files}
        self.starts = {f.session_id: f.started for f in files}
        self._kids: dict[str, list[SessionFile]] = {}
        for f in sorted(conv.children, key=lambda f: f.started):
            if f.parent_session_id:
                self._kids.setdefault(f.parent_session_id, []).append(f)
        self._attached: dict[str, dict[int, list[SessionFile]]] = {}
        self._first, self._runs = self._chain_runs(conv.children)

    def _chain_runs(self, children: Sequence[SessionFile]) -> tuple[dict[str, SessionFile], dict[str, list[SessionFile]]]:
        """Each subagent run's first run, and each first run's runs in order.

        A `task_message` to a finished subagent starts a new run (its own transcript, naming the
        run it continues in `resumed_from`), possibly in a later turn of the thread. Transcripts
        without `resumed_from` fall back to an earlier run of the same task in the same session.
        """
        first: dict[str, SessionFile] = {}
        last_of_task: dict[tuple[str, str], SessionFile] = {}
        for f in sorted(children, key=lambda f: f.started):
            prev = self.files.get(f.resumed_from or "")
            if prev is None and f.parent_session_id and f.task_id:
                prev = last_of_task.get((f.parent_session_id, f.task_id))
            first[f.session_id] = first.get(prev.session_id, prev) if prev is not None and prev is not f else f
            if f.parent_session_id and f.task_id:
                last_of_task[(f.parent_session_id, f.task_id)] = f
        runs: dict[str, list[SessionFile]] = {}
        for f in sorted(children, key=lambda f: f.started):
            runs.setdefault(first[f.session_id].session_id, []).append(f)
        return first, runs

    def first_run(self, f: SessionFile) -> SessionFile:
        """The run that started `f`'s subagent: whose tab `f` shows in."""
        return self._first.get(f.session_id, f)

    def runs(self, f: SessionFile) -> list[SessionFile]:
        """Every run of `f`'s subagent, in order (just `f` for a subagent never followed up)."""
        return self._runs.get(self.first_run(f).session_id, [f])

    def turn_runs(self, f: SessionFile) -> list[SessionFile]:
        """`f` and the later runs of its subagent started by the same session (the same turn)."""
        return [r for r in self.runs(f)
                if r is f or (r.started >= f.started and r.parent_session_id == f.parent_session_id)]

    def _leads(self, f: SessionFile) -> bool:
        """Whether `f` is its subagent's first run in its parent's session (later ones go with it)."""
        return not any(r.parent_session_id == f.parent_session_id and r.started < f.started
                       for r in self.runs(f) if r is not f)

    def calls_of(self, f: SessionFile) -> list[ToolCall]:
        return sorted((c for c in f.calls if c.tool not in SKIPPED_TOOLS), key=lambda c: c.start)

    def children_of(self, call: ToolCall) -> list[SessionFile]:
        attached = self._attached.get(call.origin)
        if attached is None:
            attached = self._attach(call.origin)
            self._attached[call.origin] = attached
        return attached.get(call.line, [])

    def _attach(self, session_id: str) -> dict[int, list[SessionFile]]:
        parent = self.files.get(session_id)
        kids = self._kids.get(session_id, [])
        out: dict[int, list[SessionFile]] = {}
        if parent is None or not kids:
            return out
        calls = self.calls_of(parent)
        for kid in kids:
            if not self._leads(kid):
                continue
            call = next((c for c in calls if c.tool == "delegate_task" and kid.task_id and c.task_id == kid.task_id),
                        None)
            if call is None:
                earlier = [c for c in calls if c.start <= kid.started]
                call = earlier[-1] if earlier else (calls[0] if calls else None)
            if call is not None:
                out.setdefault(call.line, []).append(kid)
        return out

    def src(self, call: ToolCall) -> str | None:
        f = self.files.get(call.origin)
        if self.base is None or f is None or call.line < 0:
            return None
        return f"{self.base}/step/{file_key(f.path)}/{call.line}"

    def title_of(self, f: SessionFile) -> str:
        parent = self.files.get(f.parent_session_id or "")
        if parent is not None and f.task_id and parent.task_titles.get(f.task_id):
            return parent.task_titles[f.task_id]
        return f.title


AGENT_LABELS = {"research": "Code check", "audit": "Audit", "data": "Live-data lookup"}


def _seconds(value: float) -> str:
    return f"{value:.1f}s" if value < 10 else span_text(value)


def _step_body(call: ToolCall, steps: Steps, linker: Linker) -> tuple[str, str]:
    """A tool call's classes and its summary (opening to its arguments and result, when it can load them)."""
    f = steps.files.get(call.origin)
    titles = f.task_titles if f is not None else {}
    desc = linker.text(redact(describe_run([call], titles, steps.starts)))
    meta = [f'<code class="tool-name">{html.escape(call.tool)}</code>']
    if call.duration is not None and not call.running:
        meta.append(_seconds(call.duration))
    summary = (f'{time_html(call.start)} <span class="step-text">{desc}</span> '
               f'<span class="step-meta">{" · ".join(meta)}</span>')
    cls = "step" + (" step-failed" if call.failed else "") + (" step-running" if call.running else "")
    src = steps.src(call)
    if src is not None and f is not None:
        key = f"s-{file_key(f.path)}-{call.line}"
        body = (f'<details class="step-details" data-k="{key}" data-src="{html.escape(src)}"><summary>{summary}</summary>'
                f'<div class="step-body"></div></details>')
    else:
        body = f'<div class="step-summary">{summary}</div>'
    return cls, body


def _kids_html(call: ToolCall, steps: Steps, linker: Linker, depth: int) -> str:
    """The subagents a call started: links to their tabs, or (without tabs) their whole transcripts."""
    if steps.agent_base is None:
        return "".join(child_html(kid, steps, linker, depth + 1) for kid in steps.children_of(call))
    if depth >= MAX_DEPTH:
        return ""
    return "".join(agent_link_html(kid, steps, linker) for kid in steps.children_of(call))


def step_html(call: ToolCall, steps: Steps, linker: Linker, depth: int = 0, *, kids: bool = True) -> str:
    """One tool call: its description, and (when it can load them) its arguments and result on opening.

    With `kids=False` the subagents it started are left out (its run shows their links instead).
    """
    cls, body = _step_body(call, steps, linker)
    return f'<li class="{cls}">{body}{_kids_html(call, steps, linker, depth) if kids else ""}</li>'


def agent_key(f: SessionFile) -> str:
    """A subagent's tab id: `a-<file key>`, so no session id shows."""
    return f"a-{file_key(f.path)}"


MAIN_KEY = "a-main"


def _agent_state(f: SessionFile, steps: Steps) -> str:
    if f.finished is None:
        return "running" if steps.conv.running else "stopped"
    return f.outcome or "done"


def _agent_head(runs: Sequence[SessionFile], steps: Steps, linker: Linker) -> str:
    """Kind, title, step count, duration and outcome of a subagent's runs (the last run's outcome):
    a link card's and a tab heading's text."""
    f, last = runs[0], runs[-1]
    label = AGENT_LABELS.get(f.trigger, "Subagent")
    title = steps.title_of(steps.first_run(f))
    n = sum(len(steps.calls_of(r)) for r in runs)
    meta = [f"{n} step{'s' if n != 1 else ''}"]
    if len(runs) > 1:
        meta.append(f"{len(runs) - 1} follow-up{'s' if len(runs) != 2 else ''}")
    durations = [r.duration_s for r in runs if r.duration_s is not None]
    if durations:
        meta.append(span_text(sum(durations)))
    return (f'<span class="child-kind">{html.escape(label)}</span>'
            f'{" " + linker.text(chr(34) + _plain(title) + chr(34)) if title else ""} '
            f'<span class="step-meta">{" · ".join(meta)}</span> {outcome_html(_agent_state(last, steps))}')


def agent_link_html(f: SessionFile, steps: Steps, linker: Linker) -> str:
    """A subagent in its parent's steps: one line linking to its tab (a follow-up's goes to its first run's)."""
    key = agent_key(steps.first_run(f))
    href = f"{steps.agent_base or ''}#{key}"
    return (f'<a class="agent-link" href="{html.escape(href)}" data-agent="{key}">'
            f'<span class="agent-arrow" aria-hidden="true">→</span> '
            f'{_agent_head(steps.turn_runs(f), steps, linker)}</a>')


@dataclass
class AgentTab:
    """A subagent's tab on `/s/<thread_id>`: the strip's link, the panel's heading and its lines."""

    key: str
    state: str  # An outcome class (`live`, `ok`, `bad`, `muted`), for the tab's mark
    tab: str  # HTML inside the strip's link
    head: str  # HTML of the panel's heading
    lines: list[str] = field(default_factory=list)  # Each `<li>` of the panel

    def as_dict(self) -> dict[str, Any]:
        return {"key": self.key, "state": self.state, "tab": self.tab, "head": self.head, "lines": self.lines}


def _agent_tree(steps: Steps) -> list[tuple[SessionFile, SessionFile | None, int]]:
    """Every subagent with a tab (its first run), with its parent run (None for the conversation's) and depth."""
    out: list[tuple[SessionFile, SessionFile | None, int]] = []

    def walk(f: SessionFile, depth: int) -> None:
        for call in steps.calls_of(f):
            for kid in steps.children_of(call):
                if steps.first_run(kid) is kid:
                    out.append((kid, f if depth else None, depth + 1))
                if depth + 1 < MAX_DEPTH:
                    for run in steps.turn_runs(kid):
                        walk(run, depth + 1)

    for session in steps.conv.sessions:
        walk(session, 0)
    return sorted(out, key=lambda item: item[0].started)


def _calls_run_html(
    calls: Sequence[ToolCall],
    desc: str,
    key: str,
    steps: Steps,
    linker: Linker,
    *,
    depth: int = 0,
) -> str:
    """A collapsible run of tool calls: its summary and count, opening to every step.

    The subagents its calls started show as links under the summary, outside the collapse,
    when they have tabs (inline transcripts stay inside, under their step).
    """
    icon = '<span class="tools-icon" aria-hidden="true">⚙</span> '
    text = linker.text(_plain(desc))
    if not calls:
        return f'{icon}{text}'
    n = len(calls)
    kids = sum(len(steps.children_of(c)) for c in calls) if depth < MAX_DEPTH else 0
    count = f"{n} step{'s' if n != 1 else ''}" + (f", {kids} subagent{'s' if kids != 1 else ''}" if kids else "")
    inline = steps.agent_base is None
    items = "".join(step_html(c, steps, linker, depth, kids=inline) for c in calls)
    links = "" if inline else "".join(_kids_html(c, steps, linker, depth) for c in calls)
    return (f'<details class="run" data-k="{key}"><summary>{icon}{text} <span class="step-meta">· {count}</span>'
            f'</summary><ol class="steps">{items}</ol></details>{links}')


def _note_buckets(calls: Sequence[ToolCall], notes: Sequence[tuple[str, AgentNote]]) -> list[list[ToolCall]]:
    """The calls before the first note, then the calls after each note.

    Args:
        calls: Tool calls, in order.
        notes: `(session id, note)` pairs, in order. A note comes before a call of its own
            session by transcript line, and before another session's by time.
    """
    buckets: list[list[ToolCall]] = [[] for _ in range(len(notes) + 1)]
    for call in calls:
        idx = 0
        for origin, note in notes:
            if origin == call.origin and note.line >= 0 and call.line >= 0:
                precedes = note.line < call.line
            else:
                precedes = note.at <= call.start
            if not precedes:
                break
            idx += 1
        buckets[idx].append(call)
    return buckets


@dataclass(frozen=True)
class ParentMessage(AgentNote):
    """A message from a subagent's parent (`task_message`), placed among the subagent's notes by time.

    `line` is the line of its record in the parent's transcript.
    """


def _ask_line(who: str, text: str, at: float, key: str, linker: Linker, anchor: str = "") -> str:
    """A line of what a subagent was told: its prompt, or a follow-up from its parent. Long ones fold.

    `anchor` is the line's id: a follow-up run's old tab id, so links to it still land here.
    """
    text = redact(text)
    if len(text) <= 280 and "\n" not in text.strip():
        body = f'<span class="msg-text child-text">{linker.text(text)}</span>'
    else:
        preview = " ".join(text.split())[:160]
        body = (f'<details class="agent-prompt" data-k="{key}"><summary>'
                f'<span class="msg-text">{linker.text(preview)}…</span></summary>'
                f'<div class="child-text">{linker.text(text)}</div></details>')
    ident = f' id="{anchor}"' if anchor else ""
    return (f'<li class="msg msg-ask"{ident}><span class="msg-time">{time_html(at)}</span>'
            f'<span class="msg-body"><span class="msg-who">{html.escape(who)}</span> {body}</span></li>')


def note_html(note: AgentNote, linker: Linker) -> str:
    """An agent's note: one line of what it's checking, between its tool runs."""
    text = linker.line(redact(note.text))
    if not text:
        return ""
    return (f'<li class="msg msg-note"><span class="msg-time">{time_html(note.at)}</span>'
            f'<span class="msg-body"><span class="msg-text">{text}</span></span></li>')


def _noted_run_lines(calls: Sequence[ToolCall], notes: Sequence[tuple[str, AgentNote]], steps: Steps,
                     linker: Linker, depth: int = 0) -> list[str]:
    """Notes as lines of their own, with the tool calls between them folded into collapsible runs.

    A run after a note is keyed by the note's line (`r-<file key>-<line>`), which never changes as
    the run grows, so an open run stays open across live redraws. A run before any note is keyed
    by its first call, as a run without notes always was.
    """
    lines: list[str] = []
    buckets = _note_buckets(calls, notes)
    for i, group in enumerate(buckets):
        owner_key = ""
        if i > 0:
            origin, mark = notes[i - 1]
            owner = steps.files.get(origin)
            owner_key = file_key(owner.path) if owner is not None else "x"
            if isinstance(mark, ParentMessage):
                # Its line is in the parent's transcript: `m` keeps it apart from the parent's own keys.
                owner_key += "-m"
                lines.append(_ask_line("follow-up", mark.text, mark.at, f"t-{owner_key}{mark.line}", linker))
            else:
                note = note_html(mark, linker)
                if note:
                    lines.append(note)
        if not group:
            continue
        first = group[0]
        f = steps.files.get(first.origin)
        if i > 0:
            key = f"r-{owner_key}-{notes[i - 1][1].line}"
        else:
            key = f"r-{file_key(f.path) if f is not None else 'x'}-{first.line}"
        desc = redact(describe_run(group, f.task_titles if f is not None else {}, steps.starts))
        lines.append(f'<li class="msg msg-tools"><span class="msg-time">{time_html(first.start)}</span>'
                     f'<span class="msg-body">{_calls_run_html(group, desc, key, steps, linker, depth=depth)}'
                     f'</span></li>')
    return lines


def _parent_messages(f: SessionFile, steps: Steps) -> list[tuple[str, AgentNote]]:
    """The `task_message`s `f`'s parent sent it while it ran, or while it was queued.

    A message after a run finished is left out: either it resumed the task as a new run,
    whose prompt it is, or it was refused.
    """
    parent = steps.files.get(f.parent_session_id or "")
    if parent is None or not f.task_id:
        return []
    runs = sorted((k for k in steps.conv.children
                   if k.parent_session_id == f.parent_session_id and k.task_id == f.task_id),
                  key=lambda k: k.started)
    out: list[tuple[str, AgentNote]] = []
    for m in parent.task_messages:
        if m.task_id != f.task_id:
            continue
        started = [k for k in runs if k.started <= m.at]
        owner = started[-1] if started else (runs[0] if runs else None)
        if owner is None or owner.session_id != f.session_id:
            continue
        if f.finished is not None and m.at > f.finished:
            continue
        if m.text.strip() == f.question.strip() and abs(m.at - f.started) < 2.0:
            # The message that resumed the task: this run's prompt, logged as it started.
            continue
        out.append((parent.session_id, ParentMessage(at=m.at, text=m.text, line=m.line)))
    return out


def _agent_step_lines(f: SessionFile, steps: Steps, linker: Linker, depth: int) -> list[str]:
    """A subagent's notes and its parent's follow-ups, with the tool calls between them folded into runs."""
    marks = [(f.session_id, n) for n in f.notes]
    messages = _parent_messages(f, steps)
    if messages:
        marks = sorted([*marks, *messages], key=lambda m: m[1].at)
    return _noted_run_lines(steps.calls_of(f), marks, steps, linker, depth)


def _answer_line(f: SessionFile, linker: Linker) -> str:
    when = time_html(f.finished) if f.finished is not None else ""
    return (f'<li class="msg msg-bot"><span class="msg-time">{when}</span>'
            f'<span class="msg-body"><span class="msg-who">answer</span> '
            f'<span class="msg-text child-text">{linker.line(redact(f.final_reply or ""))}</span></span></li>')


def agent_tabs(steps: Steps, linker: Linker) -> list[AgentTab]:
    """Each subagent's tab, in the order they started: what it was asked, its notes and step runs, and its answer.

    A follow-up after it finished (a new run) continues the same tab: the follow-up, then that run's steps and answer.
    """
    tabs: list[AgentTab] = []
    for f, parent, depth in _agent_tree(steps):
        runs = steps.runs(f)
        key = agent_key(f)
        label = AGENT_LABELS.get(f.trigger, "Subagent")
        title = _plain(steps.title_of(f))
        state = OUTCOME_CLASSES.get(_agent_state(runs[-1], steps), "muted")
        nested = '<span class="tab-nested" aria-hidden="true">↳</span> ' if depth > 1 else ""
        tab = f'{nested}<span class="tab-kind">{html.escape(label)}</span>'
        if title:
            tab += f' <span class="tab-title">{linker.text(title)}</span>'
        back_key = agent_key(steps.first_run(parent)) if parent is not None else MAIN_KEY
        back_label = AGENT_LABELS.get(parent.trigger, "Subagent") if parent is not None else "Conversation"
        head = (f'<a class="agent-back" href="#{back_key}">← {html.escape(back_label)}</a> '
                f'{_agent_head(runs, steps, linker)}')
        lines: list[str] = []
        for i, run in enumerate(runs):
            if run.question:
                who, anchor = ("follow-up", agent_key(run)) if i else ("prompt", "")
                lines.append(_ask_line(who, run.question, run.started, f"t-{file_key(run.path)}", linker, anchor))
            lines.extend(_agent_step_lines(run, steps, linker, depth))
            if run.final_reply:
                lines.append(_answer_line(run, linker))
        tabs.append(AgentTab(key=key, state=state, tab=tab, head=head, lines=lines))
    return tabs


def child_html(f: SessionFile, steps: Steps, linker: Linker, depth: int) -> str:
    """A subagent's session inline: what it was asked, every step it took (and its own subagents), and its answer.

    For pages without tabs (a conversation without a real thread id).
    """
    runs = steps.turn_runs(f)
    key = f"c-{file_key(f.path)}"
    head = _agent_head(runs, steps, linker)
    body = ""
    for i, run in enumerate(runs):
        if run.question:
            body += (f'<details class="child-task" data-k="t-{file_key(run.path)}">'
                     f'<summary>{"Follow-up" if i or run is not steps.first_run(run) else "Prompt"}</summary>'
                     f'<div class="child-text">{linker.text(redact(run.question))}</div></details>')
        calls = steps.calls_of(run)
        items = "".join(step_html(c, steps, linker, depth) for c in calls) if depth < MAX_DEPTH else ""
        if items:
            body += f'<ol class="steps">{items}</ol>'
        if run.final_reply:
            body += (f'<div class="child-answer"><span class="msg-who">answer</span> '
                     f'<span class="child-text">{linker.line(redact(run.final_reply))}</span></div>')
    return (f'<details class="child" data-k="{key}"><summary>{head}</summary><div class="child-body">'
            f'{body}</div></details>')


def run_html(line: ChatLine, steps: Steps, linker: Linker) -> str:
    """A run of tool calls: its one-sentence description, opening to every call."""
    if not line.calls:
        return f'<span class="tools-icon" aria-hidden="true">⚙</span> {linker.text(_plain(line.text))}'
    first = line.calls[0]
    f = steps.files.get(first.origin)
    key = f"r-{file_key(f.path) if f is not None else 'x'}-{first.line}"
    return _calls_run_html(line.calls, line.text, key, steps, linker)


def writer_html(line: ChatLine, steps: Steps, linker: Linker) -> str:
    """The chat writer's step: what it did, opening to the brief it was handed (and why it fell back, if it did).

    A fallback reads in the failed steps' colour. Without a page to load the brief
    from, it's just the sentence.
    """
    icon = '<span class="tools-icon" aria-hidden="true">✎</span> '
    text = f'<span class="step-text">{linker.text(redact(_plain(line.text)))}</span>'
    if not line.calls:
        return f"{icon}{text}"
    call = line.calls[0]
    meta = [f'<code class="tool-name">{html.escape(call.tool)}</code>']
    if call.duration is not None:
        meta.append(_seconds(call.duration))
    summary = f'{icon}{text} <span class="step-meta">· {" · ".join(meta)}</span>'
    f = steps.files.get(call.origin)
    src = steps.src(call)
    if src is None or f is None:
        return f'<span class="step-summary">{summary}</span>'
    return (f'<details class="step-details writer-step" data-k="w-{file_key(f.path)}-{call.line}" '
            f'data-src="{html.escape(src)}"><summary>{summary}</summary><div class="step-body"></div></details>')


def truncated_html(line: ChatLine, steps: Steps, linker: Linker) -> str:
    """A truncated chat message's backup line: opens to the full untruncated text.

    Args:
        line: The conversation's `truncated` line.
        steps: Conversation step index for resolving the step detail endpoint.
        linker: Text linker for escaping and linkifying URLs.

    Returns:
        HTML for the collapsible truncated-message backup.
    """
    icon = '<span class="tools-icon" aria-hidden="true">✂</span> '
    text = f'<span class="step-text">{linker.text(redact(_plain(line.text)))}</span>'
    if not line.calls:
        return f"{icon}{text}"
    call = line.calls[0]
    meta = [f'<code class="tool-name">{html.escape(call.tool)}</code>']
    source = call.arguments.get("source")
    if isinstance(source, str) and source:
        meta.append(html.escape(source))
    summary = f'{icon}{text} <span class="step-meta">· {" · ".join(meta)}</span>'
    f = steps.files.get(call.origin)
    src = steps.src(call)
    if src is None or f is None:
        return f'<span class="step-summary">{summary}</span>'
    return (f'<details class="step-details truncated-step" data-k="x-{file_key(f.path)}-{call.line}" '
            f'data-src="{html.escape(src)}"><summary>{summary}</summary><div class="step-body"></div></details>')


STEP_KINDS = frozenset({"tool_call", "tool_start", "subagent_complete", "chat_writer", "chat_truncated"})
MAX_STEP_LINE_BYTES = 4 * 1024 * 1024


def read_step(path: str, number: int) -> dict[str, Any] | None:
    """Record `number` (0-based line) of a transcript, if it's a tool call; None otherwise."""
    try:
        with open(path, "rb") as f:
            for i, raw in enumerate(f):
                if i == number:
                    if len(raw) > MAX_STEP_LINE_BYTES or not raw.endswith(b"\n"):
                        return None
                    record = json.loads(raw)
                    break
            else:
                return None
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) and record.get("kind") in STEP_KINDS else None


def step_detail_html(record: dict[str, Any]) -> str:
    """A step's arguments and result, from its transcript record (loaded when the step is opened)."""
    parts: list[str] = []
    if record.get("kind") == "chat_writer":
        return _writer_detail_html(record)
    if record.get("kind") == "chat_truncated":
        return _truncated_detail_html(record)
    if record.get("kind") == "subagent_complete":
        state = str(record.get("state") or "")
        summary = str(record.get("summary") or "")
        parts.append(_block("state", state or "finished", "step-args"))
        if summary:
            parts.append(_block("summary", summary, "step-result"))
        return "".join(parts)
    args = record.get("arguments")
    if args not in (None, {}, ""):
        parts.append(_block("arguments", _pretty(args), "step-args"))
    if record.get("kind") == "tool_start":
        parts.append('<p class="muted">Still running.</p>')
    else:
        error = record.get("error")
        if error:
            parts.append(_block("error", _pretty(error), "step-error"))
        result = record.get("result")
        if result not in (None, ""):
            parts.append(_block("result", _pretty(result), "step-result"))
        if not error and result in (None, ""):
            parts.append('<p class="muted">No result.</p>')
    return "".join(parts)


def _writer_detail_html(record: dict[str, Any]) -> str:
    """A `chat_writer` step's model, sizes, fallback error and the brief it was handed."""
    facts: list[str] = []
    if record.get("model"):
        facts.append(f"model: {record['model']}")
    for key, label in (("brief_chars", "brief"), ("reply_chars", "reply")):
        if isinstance(record.get(key), int):
            facts.append(f"{label}: {record[key]:,} characters")
    if isinstance(record.get("duration_s"), (int, float)):
        facts.append(f"took: {_seconds(float(record['duration_s']))}")
    parts: list[str] = []
    if facts:
        parts.append(_block("writer", "\n".join(facts), "step-args"))
    if record.get("fallback"):
        parts.append('<p class="muted">Fell back: the brief went to chat as the reply, fitted to its length.</p>')
        if record.get("error"):
            parts.append(_block("error", str(record["error"]), "step-error"))
    brief = record.get("brief")
    if isinstance(brief, str) and brief:
        parts.append(_block("brief", brief, "step-result"))
    else:
        parts.append('<p class="muted">No brief recorded.</p>')
    return "".join(parts)


def _truncated_detail_html(record: dict[str, Any]) -> str:
    """A `chat_truncated` backup's full untruncated message and truncation metadata."""
    parts: list[str] = []
    full_text = record.get("full_text")
    if isinstance(full_text, str) and full_text:
        parts.append(_block("full message", full_text, "step-result"))
    else:
        parts.append('<p class="muted">No full message recorded.</p>')
    facts: list[str] = []
    if record.get("source"):
        facts.append(f"source: {record['source']}")
    for key, label in (("full_chars", "full"), ("sent_chars", "sent")):
        if isinstance(record.get(key), int):
            facts.append(f"{label}: {record[key]:,} characters")
    if isinstance(record.get("budget"), int):
        facts.append(f"budget: {record['budget']:,} UTF-16 units")
    if facts:
        parts.append(_block("truncation", "\n".join(facts), "step-args"))
    return "".join(parts)


def _pretty(value: Any) -> str:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return value
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, indent=1, default=str)


def _block(label: str, text: str, cls: str) -> str:
    text = redact(text)
    if len(text) > MAX_DETAIL_CHARS:
        text = text[:MAX_DETAIL_CHARS] + f"\n… ({len(text) - MAX_DETAIL_CHARS:,} more characters)"
    return f'<div class="{cls}"><span class="step-label">{label}</span><pre>{html.escape(text, quote=False)}</pre></div>'


def line_html(conv: Conversation, line: ChatLine, linker: Linker, steps: Steps | None = None) -> str:
    """One `<li>` of a conversation."""
    stamp = time_html(line.at)
    where = ""
    if conv.spans_channels and line.role not in ("tools", "writer", "truncated") and line.channel:
        where = f' <span class="chip chip-small">{html.escape(channel_tag(line.channel))}</span>'
    if line.role == "truncated":
        steps = steps or Steps(conv, page_link(conv))
        return (f'<li class="msg msg-truncated"><span class="msg-time">{stamp}</span>'
                f'<span class="msg-body">{truncated_html(line, steps, linker)}</span></li>')
    if line.role == "writer":
        steps = steps or Steps(conv, page_link(conv))
        failed = " step-failed" if any(c.failed for c in line.calls) else ""
        return (f'<li class="msg msg-tools msg-writer"><span class="msg-time">{stamp}</span>'
                f'<span class="msg-body{failed}">{writer_html(line, steps, linker)}</span></li>')
    if line.role == "tools":
        steps = steps or Steps(conv, page_link(conv))
        return (f'<li class="msg msg-tools"><span class="msg-time">{stamp}</span>'
                f'<span class="msg-body">{run_html(line, steps, linker)}</span></li>')
    if line.role == "bot":
        who, cls = "bot", "msg-bot"
    elif line.role == "follow_up":
        who, cls = line.who or "someone", "msg-follow"
    else:
        who, cls = line.who or "someone", "msg-ask"
    tag = ' <span class="muted">(follow-up)</span>' if line.role == "follow_up" else ""
    return (f'<li class="msg {cls}"><span class="msg-time">{stamp}</span>'
            f'<span class="msg-body"><span class="msg-who">{html.escape(who)}</span>{tag}{where} '
            f'<span class="msg-text">{linker.line(line.text)}</span></span></li>')


def _run_notes(line: ChatLine, steps: Steps, upto: dict[str, int]) -> list[tuple[str, AgentNote]]:
    """The orchestrator's notes for a run of tool calls: those after its previous run, up to the run's last call.

    Args:
        line: The run.
        steps: The conversation's sessions.
        upto: Each session's last call line in the runs so far; updated.
    """
    last: dict[str, int] = {}
    for call in line.calls:
        if call.line >= 0:
            last[call.origin] = max(last.get(call.origin, -1), call.line)
    out: list[tuple[str, AgentNote]] = []
    for origin, end in last.items():
        f = steps.files.get(origin)
        low = upto.get(origin, -1)
        upto[origin] = end
        if f is not None:
            out.extend((origin, n) for n in f.notes if low < n.line < end)
    return sorted(out, key=lambda pair: pair[1].at)


def lines_html(conv: Conversation, linker: Linker, steps: Steps | None = None) -> list[str]:
    """Each line of a conversation as an `<li>`. A run of tool calls with the orchestrator's notes
    becomes the notes, each a line of its own, with the calls between them folded into runs."""
    steps = steps or Steps(conv, page_link(conv))
    out: list[str] = []
    upto: dict[str, int] = {}
    for line in conv.lines:
        notes = _run_notes(line, steps, upto) if line.role == "tools" and line.calls else []
        if notes:
            out.extend(_noted_run_lines(line.calls, notes, steps, linker))
        else:
            out.append(line_html(conv, line, linker, steps))
    return out


def page_link(conv: Conversation, base: str = "") -> str | None:
    """`<base>/s/<thread_id>`, or None for a conversation without a real thread id."""
    return f"{base}/s/{conv.key}" if THREAD_ID_RE.fullmatch(conv.key) else None


def card_html(conv: Conversation, now: float, linker: Linker, *, base: str = "") -> str:
    """A whole conversation as an `<article>`, for the `!aisessions` page."""
    users = html.escape(conv.owner.lower() if conv.owner else "")
    channels = html.escape(" ".join(c.lstrip("#").lower() for c in conv.channels))
    state = "live" if conv.running else "done"
    # Subagents link to their tabs on the conversation's own page.
    steps = Steps(conv, page_link(conv), agent_base=page_link(conv, base))
    items = "\n".join(lines_html(conv, linker, steps))
    return (
        f'<article class="conv-card" data-user="{users}" data-channels="{channels}" data-state="{state}">\n'
        f'<h3 class="conv-head">{heading_html(conv, now, link=page_link(conv, base))}</h3>\n'
        f'<ol class="chat">\n{items}\n</ol>\n</article>'
    )


def day_key(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d")


def day_html(ts: float) -> str:
    return f'<h2 class="day">{time_html(ts, fmt="date")}</h2>'


def grouped(convs: Iterable[Conversation], now: float, linker: Linker, *, base: str = "") -> list[tuple[str, str]]:
    """`(key, html)` items, newest first: a day heading before each UTC day's conversations, then its cards."""
    out: list[tuple[str, str]] = []
    current = None
    for conv in convs:
        day = day_key(conv.start)
        if day != current:
            out.append((f"day-{day}", day_html(conv.start)))
            current = day
        out.append((f"c-{conv.key}", card_html(conv, now, linker, base=base)))
    return out
