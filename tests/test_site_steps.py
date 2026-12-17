"""Tests for the site's tool steps and subagent transcripts: collapsible runs, nested subagents, the step endpoint."""

from __future__ import annotations

import html
import re
import unittest
from datetime import timedelta
from pathlib import Path

from bot.ai_help.chat_transcript import build_conversations, parse_session_file, render_single
from tests.test_site import ASK, START, SiteCase, Transcripts, footer, iso, sent
from web.convo_render import file_key, redact, step_detail_html
from web.index import TranscriptIndex

DATA = "dddddddddddd"
AUDIT2 = "eeeeeeeeeeee"
SECRET = "9f8e7d6c5b4a"  # A session id that must never show


def at(t: float) -> str:
    return iso(START + timedelta(seconds=t))


def write_thread(t: Transcripts) -> dict[str, Path]:
    """An `!ask` (with a note) that delegated a data lookup (with notes), which started an audit (no notes)."""
    ask = t.write("ask", ASK, START, {"question": "how many players?", "thread_id": ASK}, [
        {"t": 0.5, "kind": "agent_note", "agent": "orchestrator", "text": "Looking for notes, then counting."},
        {"t": 1.0, "kind": "tool_call", "agent": "orchestrator", "tool": "kb_search", "at": at(1.0),
         "arguments": {"query": "players"}, "duration_s": 0.4, "result": "nothing"},
        {"t": 2.0, "kind": "tool_call", "agent": "orchestrator", "tool": "delegate_task", "at": at(2.0),
         "arguments": {"agent": "data", "title": "count players", "prompt": "count them"},
         "duration_s": 0.1, "result": '{"task_id": "t1", "state": "running"}'},
        {"t": 9.0, "kind": "subagent_complete", "task_id": "t1", "agent": "data", "state": "completed",
         "summary": "42 players", "child_session_id": DATA, "at": at(9.0)},
        sent(10.0, "[AI] 42 players"),
    ], footer(START, 11))
    data_start = START + timedelta(seconds=2.5)
    data = t.write("data", DATA, data_start, {
        "question": f"count them (session {SECRET})", "parent_session_id": ASK, "task_id": "t1",
        "title": "header title",
    }, [
        {"t": 0.0, "kind": "agent_note", "agent": "data",
         "text": f"Checking the <live> roster for {SECRET}."},
        {"t": 0.5, "kind": "tool_call", "agent": "data", "tool": "game_query", "at": at(3.0),
         "arguments": {"query": "players", "note": f"for {SECRET}"}, "duration_s": 0.5,
         "result": '{"rows": 42, "session": "' + SECRET + '"}'},
        {"t": 1.9, "kind": "agent_note", "agent": "data",
         "text": "Double-checking the count logic and running a quick calculation."},
        {"t": 5.0, "kind": "tool_call", "agent": "data", "tool": "audit_code", "at": at(7.5),
         "arguments": {"question": "is the count right?"}, "duration_s": 3.0, "error": "audit failed"},
        {"t": 6.0, "kind": "tool_start", "agent": "data", "tool": "compute", "at": at(8.0),
         "arguments": {"script": "1+1"}},
    ], {"finished_at": at(8.5), "duration_s": 6.0, "outcome": "answered",
        "final_reply": f"There are 42 players ({SECRET})."})
    audit = t.write("audit", AUDIT2, START + timedelta(seconds=5.0), {
        "question": "is the count right?", "parent_session_id": DATA,
    }, [
        {"t": 0.5, "kind": "tool_call", "agent": "audit", "tool": "read_file", "at": at(5.5),
         "arguments": {"path": "bot/playerlist.py"}, "duration_s": 0.2, "result": "def f(): ..."},
    ], {"finished_at": at(6.0), "duration_s": 1.8, "outcome": "answered", "final_reply": "looks right"})
    return {"ask": ask, "data": data, "audit": audit}


class Parsing(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = write_thread(Transcripts(Path(self.tmp.name)))

    def tearDown(self):
        self.tmp.cleanup()

    def test_subagent_steps_only_with_steps(self):
        plain_data = parse_session_file(self.paths["data"])
        self.assertEqual(plain_data.calls, [])
        self.assertEqual(plain_data.notes, [])
        data = parse_session_file(self.paths["data"], steps=True)
        self.assertEqual([c.tool for c in data.calls], ["game_query", "audit_code", "compute"])
        self.assertEqual([c.line for c in data.calls], [2, 4, 5])
        self.assertEqual(
            [(n.line, n.text) for n in data.notes],
            [
                (1, f"Checking the <live> roster for {SECRET}."),
                (3, "Double-checking the count logic and running a quick calculation."),
            ],
        )
        self.assertAlmostEqual(data.notes[0].at, (START + timedelta(seconds=2.5)).timestamp())
        self.assertAlmostEqual(data.notes[1].at, (START + timedelta(seconds=4.4)).timestamp())
        self.assertTrue(all(c.origin == DATA for c in data.calls))
        self.assertTrue(data.calls[1].failed)
        self.assertTrue(data.calls[2].running)
        self.assertEqual(data.task_id, "t1")
        ask = parse_session_file(self.paths["ask"], steps=True)
        self.assertEqual([(n.line, n.text) for n in ask.notes], [(1, "Looking for notes, then counting.")])
        self.assertEqual(parse_session_file(self.paths["ask"]).notes, [], "only with steps")
        self.assertEqual(ask.calls[1].task_id, "t1")
        self.assertEqual(ask.calls[1].duration, 0.1)

    def test_nested_subagents_join_the_thread(self):
        index = TranscriptIndex(self.tmp.name)
        index.refresh()
        self.assertEqual(len(index.files_for(ASK)), 3)
        self.assertEqual(index.thread_of_session(AUDIT2), ASK)
        self.assertFalse(index.known(AUDIT2))
        files = [parse_session_file(p, steps=True) for p in self.paths.values()]
        convs = build_conversations(files)
        self.assertEqual(len(convs), 1)
        self.assertEqual({f.session_id for f in convs[0].children}, {DATA, AUDIT2})
        tools = [line for line in convs[0].lines if line.role == "tools"]
        self.assertEqual([c.tool for c in tools[0].calls], ["kb_search", "delegate_task", "task_done"])
        # Main conversation lines and `!aisession` paste stay unchanged (no notes).
        _title, paste = render_single(convs[0], START.timestamp() + 60, live_links=False)
        self.assertNotIn("Checking the", paste)
        self.assertNotIn("Double-checking", paste)
        self.assertNotIn("Looking for notes", paste)

    def test_parent_follow_ups_show_in_the_subagent_tab(self):
        import json
        from web.convo_render import Linker, Steps, agent_tabs

        def task_message(t: float, text: str, **extra) -> dict:
            return {"t": t, "kind": "tool_call", "agent": "orchestrator", "tool": "task_message",
                    "arguments": {"task_id": "t1", "message": text}, "duration_s": 0.0,
                    "effects": [{"t": t, "kind": "subagent_message", "task_id": "t1", "agent": "data",
                                 "text": text}], **extra}

        lines = self.paths["ask"].read_text(encoding="utf-8").splitlines()
        lines[4:4] = [json.dumps(r) for r in (
            task_message(4.0, f"Count the bots too ({SECRET})."),
            task_message(4.1, "Refused one.", error="already finished"),
            task_message(8.8, "After it finished."),
        )]
        self.paths["ask"].write_text("\n".join(lines) + "\n", encoding="utf-8")
        ask = parse_session_file(self.paths["ask"], steps=True)
        self.assertEqual([(m.task_id, m.text) for m in ask.task_messages],
                         [("t1", f"Count the bots too ({SECRET})."), ("t1", "After it finished.")])
        conv = build_conversations([parse_session_file(p, steps=True) for p in self.paths.values()])[0]
        tab = next(a for a in agent_tabs(Steps(conv, f"/s/{ASK}", agent_base=""), Linker())
                   if a.key == "a-" + file_key(str(self.paths["data"])))
        text = [" ".join(re.sub(r"<[^>]+>", " ", html.unescape(line)).split()) for line in tab.lines]
        follow = [i for i, line in enumerate(text) if "follow-up" in line]
        self.assertEqual(len(follow), 1, text)
        self.assertIn("Count the bots too (…).", text[follow[0]])
        self.assertIn("game_query", text[follow[0] - 1], "after the steps before it")
        self.assertIn("Double-checking", text[follow[0] + 1], "before the next note")
        self.assertNotIn(SECRET, "".join(tab.lines))

    def test_subagent_without_a_task_id_gets_it_from_its_parents_spawn(self):
        import json
        from web.convo_render import Linker, Steps, agent_tabs

        data = self.paths["data"].read_text(encoding="utf-8").splitlines()
        header = json.loads(data[0])
        del header["task_id"]
        self.paths["data"].write_text("\n".join([json.dumps(header), *data[1:]]) + "\n", encoding="utf-8")
        lines = self.paths["ask"].read_text(encoding="utf-8").splitlines()
        delegate = json.loads(lines[3])
        self.assertEqual(delegate["tool"], "delegate_task")
        delegate["effects"] = [{"t": 2.0, "kind": "subagent_spawn", "task_id": "t1", "agent": "data",
                                "title": "count players", "child_session_id": DATA}]
        lines[3] = json.dumps(delegate)
        lines.insert(4, json.dumps({
            "t": 4.0, "kind": "tool_call", "agent": "orchestrator", "tool": "task_message",
            "arguments": {"task_id": "t1", "message": "Count the bots too."}, "duration_s": 0.0,
            "effects": [{"t": 4.0, "kind": "subagent_message", "task_id": "t1", "agent": "data",
                         "text": "Count the bots too."}],
        }))
        self.paths["ask"].write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertIsNone(parse_session_file(self.paths["data"]).task_id)
        conv = build_conversations([parse_session_file(p, steps=True) for p in self.paths.values()])[0]
        tab = next(a for a in agent_tabs(Steps(conv, f"/s/{ASK}", agent_base=""), Linker())
                   if a.key == "a-" + file_key(str(self.paths["data"])))
        self.assertIn("count players", tab.tab)
        self.assertEqual(sum("Count the bots too." in line for line in tab.lines), 1)

    def test_resumed_run_continues_the_subagent_tab(self):
        import json
        from web.convo_render import Linker, Steps, agent_tabs, lines_html

        lines = self.paths["ask"].read_text(encoding="utf-8").splitlines()
        message = "Now count the bots."
        lines[4:4] = [json.dumps({
            "t": 8.8, "kind": "tool_call", "agent": "orchestrator", "tool": "task_message",
            "arguments": {"task_id": "t1", "message": message}, "duration_s": 0.0,
            "effects": [{"t": 8.8, "kind": "subagent_message", "task_id": "t1", "agent": "data", "text": message}],
        })]
        self.paths["ask"].write_text("\n".join(lines) + "\n", encoding="utf-8")
        # The message resumed the finished task as a new run, which names the run it continues.
        rerun = Transcripts(Path(self.tmp.name)).write("data", "ffffffffffff", START + timedelta(seconds=8.8), {
            "question": message, "parent_session_id": ASK, "task_id": "t1", "follow_up": 1,
            "resumed_from": DATA,
        }, [
            {"t": 0.1, "kind": "tool_call", "agent": "data", "tool": "game_query", "at": at(8.9),
             "arguments": {"query": "bots"}, "duration_s": 0.1, "result": "3"},
        ], {"finished_at": at(9.5), "duration_s": 0.7, "outcome": "answered", "final_reply": "3 bots."})
        files = [parse_session_file(p, steps=True) for p in [*self.paths.values(), rerun]]
        self.assertEqual(files[-1].resumed_from, DATA)
        conv = build_conversations(files)[0]
        steps = Steps(conv, f"/s/{ASK}", agent_base="")
        tabs = agent_tabs(steps, Linker())
        data_key, rerun_key = "a-" + file_key(str(self.paths["data"])), "a-" + file_key(str(rerun))
        self.assertEqual([a.key for a in tabs], [data_key, "a-" + file_key(str(self.paths["audit"]))])
        tab = tabs[0]
        text = [" ".join(re.sub(r"<[^>]+>", " ", html.unescape(line)).split()) for line in tab.lines]
        follow = [i for i, line in enumerate(text) if "follow-up" in line]
        self.assertEqual(len(follow), 1, text)
        self.assertIn(message, text[follow[0]])
        self.assertIn(f'id="{rerun_key}"', tab.lines[follow[0]], "old links to the run land on its follow-up")
        self.assertIn("There are 42 players", text[follow[0] - 1])
        self.assertIn("3 bots.", text[-1])
        self.assertIn("1 follow-up", tab.head)
        self.assertIn("4 steps", tab.head)
        page = "".join(lines_html(conv, Linker(), steps))
        self.assertEqual(page.count('class="agent-link"'), 1, "one link for both runs")
        self.assertNotIn(f'"#{rerun_key}"', page)
        inline = "".join(lines_html(conv, Linker(), Steps(conv, None)))
        self.assertEqual(inline.count('<details class="child" data-k="c-'), 2, "the data lookup and its audit")
        self.assertIn("<summary>Follow-up</summary>", inline)

    def test_redact(self):
        self.assertEqual(redact(f"a {SECRET} b x{SECRET} {SECRET}0"), f"a … b x{SECRET} {SECRET}0")
        detail = step_detail_html({"kind": "tool_call", "arguments": {"id": SECRET}, "result": "<b>"})
        self.assertNotIn(SECRET, detail)
        self.assertIn("&lt;b&gt;", detail)


class Page(SiteCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.paths = write_thread(self.t)
        await self.refreshed()

    async def page(self) -> str:
        resp = await self.client.get("/s/" + ASK)
        self.assertEqual(resp.status, 200)
        return await resp.text()

    async def test_runs_steps_and_subagents(self):
        page = await self.page()
        self.assertIn('<details class="run"', page)
        self.assertIn("3 steps, 1 subagent", page)
        self.assertIn('<code class="tool-name">kb_search</code>', page)
        data_key = "a-" + file_key(str(self.paths["data"]))
        audit_key = "a-" + file_key(str(self.paths["audit"]))
        data_fkey = file_key(str(self.paths["data"]))
        audit_fkey = file_key(str(self.paths["audit"]))
        # A tab for each subagent, in the order they started, nested ones marked.
        strip = page.split('id="agent-tabs"')[1].split("</nav>")[0]
        self.assertNotIn("hidden", strip.split(">")[0])
        self.assertLess(strip.index('href="#a-main"'), strip.index(f'href="#{data_key}"'))
        self.assertLess(strip.index(f'href="#{data_key}"'), strip.index(f'href="#{audit_key}"'))
        self.assertIn('<span class="tab-kind">Live-data lookup</span> <span class="tab-title">count players</span>',
                      strip, "the parent's title wins")
        self.assertIn('tab-nested', strip.split(f'href="#{audit_key}"')[1])
        # The conversation links to the data lookup from the call that started it, and doesn't show its steps.
        main = page.split('id="a-main">')[1].split("</section>")[0]
        self.assertGreater(main.index(f'href="#{data_key}"'), main.index('<code class="tool-name">delegate_task</code>'))
        self.assertIn('<span class="child-kind">Live-data lookup</span> "count players"', main)
        self.assertNotIn("audit_code", main)
        # The orchestrator's note is a line of its own before its run.
        self.assertEqual(main.count('class="msg msg-note"'), 1)
        self.assertLess(main.index("Looking for notes, then counting."), main.index('<details class="run"'))
        ask_fkey = file_key(str(self.paths["ask"]))
        self.assertIn(f'data-k="r-{ask_fkey}-1"', main)
        # Subagent links sit under the run's summary, outside the collapse.
        self.assertGreater(main.index(f'href="#{data_key}"'), main.index("</details>", main.index('<details class="run"')))
        self.assertNotIn('<details class="child"', page)
        # The data lookup's panel: prompt, note 1 + 1-step group, note 2 + 2-step group (with audit link), answer.
        data = page.split(f'id="{data_key}">')[1].split("</section>")[0]
        self.assertIn('href="#a-main">← Conversation', data)
        self.assertIn("count them", data)
        self.assertEqual(data.count('class="msg msg-note"'), 2)
        self.assertEqual(data.count('<details class="run"'), 2)
        self.assertIn(f'data-k="r-{data_fkey}-1"', data)
        self.assertIn(f'data-k="r-{data_fkey}-3"', data)
        self.assertIn("Checking the &lt;live&gt; roster for ….", data)
        self.assertIn("Double-checking the count logic and running a quick calculation.", data)
        self.assertIn("· 1 step</span>", data)
        self.assertIn("· 2 steps, 1 subagent</span>", data)
        self.assertLess(data.index("Checking the &lt;live&gt; roster"), data.index('<code class="tool-name">game_query</code>'))
        self.assertLess(data.index('<code class="tool-name">game_query</code>'), data.index("Double-checking"))
        self.assertLess(data.index("Double-checking"), data.index('<code class="tool-name">audit_code</code>'))
        self.assertLess(data.index('<code class="tool-name">audit_code</code>'), data.index(f'href="#{audit_key}"'))
        audit_run = data.split("· 2 steps, 1 subagent")[1]
        self.assertGreater(audit_run.index(f'href="#{audit_key}"'), audit_run.index("</ol></details>"),
                           "the audit's link is outside the collapsed run")
        self.assertIn("There are 42 players", data)
        self.assertIn('<li class="step step-failed">', data)
        self.assertIn('<li class="step step-running">', data)
        self.assertNotIn("read_file", data)
        # Old/note-less subagent folds its steps into a single run too.
        audit = page.split(f'id="{audit_key}">')[1].split("</section>")[0]
        self.assertIn(f'href="#{data_key}">← Live-data lookup', audit)
        self.assertEqual(audit.count('<details class="run"'), 1)
        self.assertIn(f'data-k="r-{audit_fkey}-1"', audit)
        self.assertIn("· 1 step</span>", audit)
        self.assertIn('<code class="tool-name">read_file</code>', audit)
        self.assertIn("looks right", audit)
        self.assertNotIn("msg-note", audit)
        self.assertIn("tabs.js", page)
        # No session id but the thread's own, and no step's arguments or result in the page itself.
        self.assertNotIn(SECRET, page)
        self.assertNotIn(DATA, page)
        self.assertNotIn(AUDIT2, page)
        self.assertNotIn("def f()", page)
        self.assertNotIn("style=", page)
        srcs = re.findall(r'data-src="([^"]+)"', page)
        self.assertEqual(len(srcs), len(set(srcs)))
        self.assertIn(f"/s/{ASK}/step/{audit_fkey}/1", srcs)

    async def test_step_endpoint(self):
        key = file_key(str(self.paths["data"]))
        resp = await self.client.get(f"/s/{ASK}/step/{key}/2")
        self.assertEqual(resp.status, 200)
        text = await resp.text()
        self.assertIn('"rows": 42', text)
        self.assertIn("arguments", text)
        self.assertNotIn(SECRET, text)
        self.assertIn("max-age", resp.headers["Cache-Control"])
        failed = await (await self.client.get(f"/s/{ASK}/step/{key}/4")).text()
        self.assertIn("audit failed", failed)
        running = await self.client.get(f"/s/{ASK}/step/{key}/5")
        self.assertIn("Still running", await running.text())
        self.assertEqual(running.headers["Cache-Control"], "no-store")
        done = await (await self.client.get(f"/s/{ASK}/step/{file_key(str(self.paths['ask']))}/4")).text()
        self.assertIn("42 players", done)
        for path in (f"/s/{ASK}/step/{key}/0",          # the header
                     f"/s/{ASK}/step/{key}/1",          # agent_note, not a step
                     f"/s/{ASK}/step/{key}/3",          # agent_note, not a step
                     f"/s/{ASK}/step/{key}/6",          # the footer
                     f"/s/{ASK}/step/{key}/99",
                     f"/s/{ASK}/step/{key}/-1",
                     f"/s/{ASK}/step/{key}/1.0",
                     f"/s/{ASK}/step/0000000000/2",
                     # A key is a hash, and one in 110 has no letters to change
                     *([f"/s/{ASK}/step/{key.upper()}/2"] if key.upper() != key else []),
                     f"/s/ffffffffffff/step/{key}/2"):
            self.assertEqual((await self.client.get(path)).status, 404, path)

    async def test_other_threads_files_are_out_of_reach(self):
        other = "f0f0f0f0f0f0"
        path = self.t.write("ask", other, START, {"question": "q", "thread_id": other}, [
            {"t": 1.0, "kind": "tool_call", "agent": "orchestrator", "tool": "kb_search", "at": at(1.0),
             "arguments": {"query": "x"}, "duration_s": 0.1, "result": "other thread"},
        ], footer(START, 2))
        await self.refreshed()
        self.assertEqual((await self.client.get(f"/s/{ASK}/step/{file_key(str(path))}/1")).status, 404)
        self.assertEqual((await self.client.get(f"/s/{other}/step/{file_key(str(path))}/1")).status, 200)

    async def test_history_cards_link_steps_to_their_page(self):
        from web.convo_render import Linker, card_html
        files = [parse_session_file(p, steps=True) for p in self.paths.values()]
        conv = build_conversations(files)[0]
        card = card_html(conv, START.timestamp() + 60, Linker(), base="https://rf.example")
        self.assertIn(f'data-src="/s/{ASK}/step/', card)
        # A subagent links to its tab on the conversation's page.
        self.assertIn(f'href="https://rf.example/s/{ASK}#a-{file_key(str(self.paths["data"]))}"', card)
        self.assertNotIn('<details class="child"', card)
        self.assertNotIn("audit_code", card)
        self.assertNotIn(html.escape(SECRET), card)

    async def test_agent_diff_events(self):
        from web.conversations import View, diff_events
        from web.convo_render import AgentTab

        def view(*agents: AgentTab) -> View:
            return View(title="t", heading="h", lines=["a"], status="", live=True, known=True, found=True,
                        agents=list(agents))

        one = AgentTab("a-1", "live", "tab", "head", ["p", "s1"])
        grown = AgentTab("a-1", "live", "tab", "head", ["p", "s1", "s2"])
        done = AgentTab("a-1", "ok", "tab", "head2", ["p", "s1", "s2"])
        two = AgentTab("a-2", "live", "tab2", "head", ["q"])
        self.assertEqual(diff_events(view(one), view(one)), [])
        self.assertEqual(diff_events(view(one), view(grown)),
                         [("agent", {"key": "a-1", "state": "live", "tab": "tab", "head": "head",
                                     "from": 2, "html": ["s2"]})])
        self.assertEqual(diff_events(view(grown), view(done)),
                         [("agent", {"key": "a-1", "state": "ok", "tab": "tab", "head": "head2"})])
        self.assertEqual(diff_events(view(one), view(one, two)),
                         [("agent", {"key": "a-2", "state": "live", "tab": "tab2", "head": "head",
                                     "from": 0, "html": ["q"]})])
        self.assertEqual(diff_events(view(one, two), view(two)),
                         [("agents", {"agents": [two.as_dict()]})])

    async def test_live_subagent_steps_go_to_its_tab(self):
        self.live(asks=[{"session_id": ASK, "thread_id": ASK}])
        resp = await self.client.ws_connect(f"/s/{ASK}/events")
        state = await self.events(resp, "state")
        data_key = "a-" + file_key(str(self.paths["data"]))
        self.assertEqual([a["key"] for a in state[-1][1]["agents"]],
                         [data_key, "a-" + file_key(str(self.paths["audit"]))])
        # A second subagent starts: its tab comes as one `agent` event.
        path = self.t.write("research", "abababababab", START + timedelta(seconds=10), {
            "question": "check the code", "parent_session_id": ASK,
        }, [{"t": 0.5, "kind": "tool_start", "agent": "research", "tool": "read_file", "at": at(10.5),
             "arguments": {"path": "x.py"}}])
        got = await self.events(resp, "agent")
        event = got[-1][1]
        self.assertEqual(event["key"], "a-" + file_key(str(path)))
        self.assertEqual(event["from"], 0)
        self.assertEqual(event["state"], "live")
        self.assertIn("Code check", event["tab"])
        self.assertTrue(any("read_file" in h for h in event["html"]))
        self.assertNotIn("abababababab", str(got))

    async def test_growing_run_keeps_line_index_and_data_k(self):
        import json
        from web.conversations import _agent_events
        from web.convo_render import Linker, Steps, agent_tabs

        res_start = START + timedelta(seconds=10)
        path = self.t.write("research", "abababababab", res_start, {
            "question": "check the code", "parent_session_id": ASK,
        }, [
            {"t": 0.1, "kind": "agent_note", "agent": "researcher", "text": "Looking up the formula."},
            {"t": 0.5, "kind": "tool_start", "agent": "researcher", "tool": "compute", "arguments": {"script": "1+1"}},
        ])
        fkey = file_key(str(path))

        def render_tab():
            files = [parse_session_file(p, steps=True) for p in [*self.paths.values(), path]]
            conv = build_conversations(files)[0]
            steps = Steps(conv, f"/s/{ASK}", agent_base="")
            return next(a for a in agent_tabs(steps, Linker()) if a.key == f"a-{fkey}")

        before = render_tab()
        self.assertEqual(len(before.lines), 3, "prompt, note, running 1-step group")
        self.assertIn(f'data-k="r-{fkey}-1"', before.lines[2])
        self.assertIn("· 1 step</span>", before.lines[2])

        # The slow tool finishes and a second tool runs under the same note.
        with path.open("a", encoding="utf-8") as f:
            __ = f.write(json.dumps({
                "t": 1.0, "kind": "tool_call", "agent": "researcher", "tool": "compute",
                "arguments": {"script": "1+1"}, "duration_s": 0.5, "result": "2",
            }) + "\n")
            __ = f.write(json.dumps({
                "t": 1.5, "kind": "tool_call", "agent": "researcher", "tool": "read_file",
                "arguments": {"path": "x.py"}, "duration_s": 0.3, "result": "ok",
            }) + "\n")

        after = render_tab()
        self.assertEqual(len(after.lines), 3, "growing group stays the same <li>")
        self.assertIn(f'data-k="r-{fkey}-1"', after.lines[2])
        self.assertIn("· 2 steps</span>", after.lines[2])
        events = _agent_events([before], [after])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][1]["from"], 2)
        self.assertEqual(len(events[0][1]["html"]), 1)


WRITER_FAIL = "0f0f0f0f0f0f"


def write_writer_threads(t: Transcripts) -> dict[str, Path]:
    """An `!ask` whose chat writer rewrote its brief, and one whose writer failed and fell back."""
    brief = f"- 42 players online\n- <b>Session</b> {SECRET} saw it"
    ok = t.write("ask", ASK, START, {"question": "how many players?", "thread_id": ASK}, [
        {"t": 1.0, "kind": "tool_call", "agent": "orchestrator", "tool": "kb_search", "at": at(1.0),
         "arguments": {"query": "players"}, "duration_s": 0.4, "result": "nothing"},
        {"t": 4.0, "kind": "llm_usage", "agent": "writer", "model": "writer-model"},
        {"t": 4.0, "kind": "chat_writer", "model": "writer-model", "duration_s": 1.5, "brief_chars": len(brief),
         "reply_chars": 16, "fallback": False, "brief": brief},
        sent(5.0, "[AI] 42 players online."),
    ], footer(START, 6))
    failed = t.write("ask", WRITER_FAIL, START, {"question": "and now?", "thread_id": WRITER_FAIL}, [
        {"t": 3.0, "kind": "chat_writer", "model": "writer-model", "duration_s": 0.5, "brief_chars": 20,
         "fallback": True, "error": "ProviderError('boom')", "brief": "Some verified facts."},
        sent(4.0, "[AI] Some verified facts."),
    ], footer(START, 5))
    return {"ok": ok, "failed": failed}


class WriterParsing(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = write_writer_threads(Transcripts(Path(self.tmp.name)))

    def tearDown(self):
        self.tmp.cleanup()

    def test_writer_line_sits_between_the_tools_and_the_reply(self):
        conv = next(c for c in build_conversations([parse_session_file(self.paths["ok"], steps=True)])
                    if c.key == ASK)
        self.assertEqual([line.role for line in conv.lines], ["question", "tools", "writer", "bot"])
        writer = conv.lines[2]
        self.assertEqual(writer.calls[0].tool, "chat_writer")
        self.assertEqual(writer.calls[0].line, 3)
        self.assertFalse(writer.calls[0].failed)
        self.assertAlmostEqual(writer.at, START.timestamp() + 2.5)
        self.assertIn("(56 → 16 characters)", writer.text)
        # The tool run doesn't take the writer in, and the paste leaves it out.
        self.assertEqual([c.tool for c in conv.lines[1].calls], ["kb_search"])
        _title, paste = render_single(conv, START.timestamp() + 60, live_links=False)
        self.assertNotIn("chat writer", paste.lower())
        self.assertNotIn("Rewrote brief for chat", paste)
        self.assertIn("42 players online.", paste)

    def test_fallback_writer_is_failed(self):
        conv = build_conversations([parse_session_file(self.paths["failed"])])[0]
        self.assertEqual([line.role for line in conv.lines], ["question", "writer", "bot"])
        self.assertTrue(conv.lines[1].calls[0].failed)
        self.assertIn("failed", conv.lines[1].text)

    def test_writer_detail(self):
        from web.convo_render import read_step
        record = read_step(str(self.paths["ok"]), 3)
        self.assertIsNotNone(record)
        detail = step_detail_html(record)
        self.assertIn("model: writer-model", detail)
        self.assertIn("brief: 56 characters", detail)
        self.assertIn("reply: 16 characters", detail)
        self.assertIn("took: 1.5s", detail)
        self.assertIn("&lt;b&gt;Session&lt;/b&gt;", detail)
        self.assertIn("- 42 players online\n", detail, "the brief keeps its lines")
        self.assertNotIn(SECRET, detail)
        self.assertNotIn("Fell back", detail)
        self.assertIsNone(read_step(str(self.paths["ok"]), 2), "llm_usage isn't a step")
        failed = step_detail_html(read_step(str(self.paths["failed"]), 1))
        self.assertIn("Fell back", failed)
        self.assertIn("ProviderError('boom')", failed)
        self.assertIn('class="step-error"', failed)
        self.assertIn("Some verified facts.", failed)
        # Events from before the brief was kept.
        self.assertIn("No brief recorded.", step_detail_html({"kind": "chat_writer", "fallback": False}))


class WriterPage(SiteCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.paths = write_writer_threads(self.t)
        await self.refreshed()

    async def test_writer_step_is_collapsible(self):
        resp = await self.client.get("/s/" + ASK)
        self.assertEqual(resp.status, 200)
        page = await resp.text()
        main = page.split('id="a-main">')[1].split("</section>")[0]
        fkey = file_key(str(self.paths["ok"]))
        self.assertIn('<li class="msg msg-tools msg-writer">', main)
        self.assertIn(f'data-k="w-{fkey}-3" data-src="/s/{ASK}/step/{fkey}/3"', main)
        self.assertIn('<code class="tool-name">chat_writer</code> · 1.5s', main)
        self.assertLess(main.index('<details class="run"'), main.index("msg-writer"))
        self.assertLess(main.index("msg-writer"), main.index("42 players online."))
        self.assertNotIn("step-failed", main)
        # The brief only loads when the step opens.
        self.assertNotIn("- 42 players", page)
        self.assertNotIn(SECRET, page)
        self.assertNotIn("style=", page)
        step = await self.client.get(f"/s/{ASK}/step/{fkey}/3")
        self.assertEqual(step.status, 200)
        self.assertIn("max-age", step.headers["Cache-Control"])
        text = await step.text()
        self.assertIn("42 players online", text)
        self.assertNotIn(SECRET, text)

    async def test_fallback_writer_step_is_marked(self):
        page = await (await self.client.get("/s/" + WRITER_FAIL)).text()
        main = page.split('id="a-main">')[1].split("</section>")[0]
        self.assertIn('<span class="msg-body step-failed"><details class="step-details writer-step"', main)
        self.assertIn("Chat writer failed", main)

    async def test_history_card_shows_the_writer_step(self):
        from web.convo_render import Linker, card_html
        conv = next(c for c in build_conversations([parse_session_file(self.paths["ok"], steps=True)])
                    if c.key == ASK)
        card = card_html(conv, START.timestamp() + 60, Linker(), base="https://rf.example")
        self.assertIn(f'data-src="/s/{ASK}/step/{file_key(str(self.paths["ok"]))}/3"', card)
        self.assertIn("msg-writer", card)


def write_truncated_threads(t: Transcripts) -> dict[str, Path]:
    """An `!ask` with a truncated chat reply and a child research session with a routed truncation."""
    full_msg = f"Full break mechanics:\n- Line one\n- <b>Line</b> two ({SECRET})"
    sent_msg = "Full break mechanics: Line one…"
    ask = t.write("ask", ASK, START, {"question": "what happens on a break?", "thread_id": ASK}, [
        {"t": 2.0, "kind": "chat_truncated", "source": "park", "full_chars": len(full_msg),
         "sent_chars": len(sent_msg), "budget": 400, "full_text": full_msg, "sent_text": sent_msg},
        sent(2.1, "[AI] " + sent_msg),
    ], footer(START, 4))
    res = t.write("research", DATA, START + timedelta(seconds=1.0), {
        "question": "check code", "parent_session_id": ASK, "task_id": "t1",
    }, [
        {"t": 5.0, "kind": "chat_truncated", "source": "research", "full_chars": 900,
         "sent_chars": 450, "budget": 450, "full_text": "Full research answer here.",
         "sent_text": "Full research…", "parent_session_id": ASK},
        {"t": 5.1, "kind": "chat_sent", "text": "[AI] Full research…", "at": at(6.1),
         "parent_session_id": ASK},
    ], {"finished_at": at(6.5), "duration_s": 5.5, "outcome": "answered", "final_reply": "Full research answer here."})
    return {"ask": ask, "research": res}


class TruncatedParsing(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = write_truncated_threads(Transcripts(Path(self.tmp.name)))

    def tearDown(self):
        self.tmp.cleanup()

    def test_truncated_events_appear_in_conversation_and_route_from_children(self):
        files = [parse_session_file(p, steps=True) for p in self.paths.values()]
        convs = build_conversations(files)
        self.assertEqual(len(convs), 1)
        conv = convs[0]
        self.assertEqual(
            [line.role for line in conv.lines],
            ["question", "truncated", "bot", "truncated", "bot"],
        )
        first_trunc = conv.lines[1]
        self.assertEqual(first_trunc.calls[0].tool, "chat_truncated")
        self.assertEqual(first_trunc.calls[0].line, 1)
        self.assertEqual(first_trunc.calls[0].arguments["source"], "park")
        self.assertIn("Truncated in chat — full message saved", first_trunc.text)
        second_trunc = conv.lines[3]
        self.assertEqual(second_trunc.calls[0].origin, DATA)
        self.assertIn("(900 → 450 characters)", second_trunc.text)
        # BorkedBin paste leaves truncated backup steps out.
        _title, paste = render_single(conv, START.timestamp() + 60, live_links=False)
        self.assertNotIn("Truncated in chat", paste)
        self.assertIn("Full break mechanics: Line one…", paste)

    def test_truncated_detail_html_and_redaction(self):
        from web.convo_render import read_step
        record = read_step(str(self.paths["ask"]), 1)
        self.assertIsNotNone(record)
        detail = step_detail_html(record)
        self.assertIn("full message", detail)
        self.assertIn("Full break mechanics:\n- Line one\n", detail)
        self.assertIn("&lt;b&gt;Line&lt;/b&gt;", detail)
        self.assertNotIn(SECRET, detail)
        self.assertIn("source: park", detail)
        self.assertIn("budget: 400 UTF-16 units", detail)
        # Missing full_text degrades gracefully.
        self.assertIn("No full message recorded.", step_detail_html({"kind": "chat_truncated"}))


class TruncatedPage(SiteCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.paths = write_truncated_threads(self.t)
        await self.refreshed()

    async def test_truncated_backup_is_collapsible_and_not_hidden_with_tools(self):
        resp = await self.client.get("/s/" + ASK)
        self.assertEqual(resp.status, 200)
        page = await resp.text()
        main = page.split('id="a-main">')[1].split("</section>")[0]
        ask_key = file_key(str(self.paths["ask"]))
        res_key = file_key(str(self.paths["research"]))
        # Uses msg-truncated (NOT msg-tools) so hiding bot steps keeps the backup visible.
        self.assertIn('<li class="msg msg-truncated">', main)
        self.assertNotIn("msg-tools msg-truncated", main)
        self.assertIn(f'data-k="x-{ask_key}-1" data-src="/s/{ASK}/step/{ask_key}/1"', main)
        self.assertIn(f'data-k="x-{res_key}-1" data-src="/s/{ASK}/step/{res_key}/1"', main)
        self.assertIn('<code class="tool-name">chat_truncated</code> · park', main)
        self.assertNotIn(SECRET, page)
        step = await self.client.get(f"/s/{ASK}/step/{ask_key}/1")
        self.assertEqual(step.status, 200)
        body = await step.text()
        self.assertIn("Full break mechanics:", body)
        self.assertNotIn(SECRET, body)
        child_step = await self.client.get(f"/s/{ASK}/step/{res_key}/1")
        self.assertEqual(child_step.status, 200)
        self.assertIn("Full research answer here.", await child_step.text())

    async def test_history_card_shows_truncated_backup(self):
        from web.convo_render import Linker, card_html
        files = [parse_session_file(p, steps=True) for p in self.paths.values()]
        conv = build_conversations(files)[0]
        card = card_html(conv, START.timestamp() + 60, Linker(), base="https://rf.example")
        self.assertIn("msg-truncated", card)
        self.assertIn(f'data-src="/s/{ASK}/step/{file_key(str(self.paths["ask"]))}/1"', card)
