"""Tests for the site's tool steps and subagent transcripts: collapsible runs, nested subagents, the step endpoint."""

from __future__ import annotations

import html
import re
import unittest
from datetime import timedelta
from pathlib import Path

from bot.ai_help.chat_transcript import build_conversations, parse_session_file
from tests.test_site import ASK, START, SiteCase, Transcripts, footer, iso, sent
from web.convo_render import file_key, redact, step_detail_html
from web.index import TranscriptIndex

DATA = "dddddddddddd"
AUDIT2 = "eeeeeeeeeeee"
SECRET = "9f8e7d6c5b4a"  # A session id that must never show


def at(t: float) -> str:
    return iso(START + timedelta(seconds=t))


def write_thread(t: Transcripts) -> dict[str, Path]:
    """An `!ask` that delegated a data lookup, which started an audit of its own."""
    ask = t.write("ask", ASK, START, {"question": "how many players?", "thread_id": ASK}, [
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
        {"t": 0.5, "kind": "tool_call", "agent": "data", "tool": "game_query", "at": at(3.0),
         "arguments": {"query": "players", "note": f"for {SECRET}"}, "duration_s": 0.5,
         "result": '{"rows": 42, "session": "' + SECRET + '"}'},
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
        self.assertEqual(parse_session_file(self.paths["data"]).calls, [])
        data = parse_session_file(self.paths["data"], steps=True)
        self.assertEqual([c.tool for c in data.calls], ["game_query", "audit_code", "compute"])
        self.assertEqual([c.line for c in data.calls], [1, 2, 3])
        self.assertTrue(all(c.origin == DATA for c in data.calls))
        self.assertTrue(data.calls[1].failed)
        self.assertTrue(data.calls[2].running)
        self.assertEqual(data.task_id, "t1")
        ask = parse_session_file(self.paths["ask"], steps=True)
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
        self.assertNotIn('<details class="child"', page)
        # The data lookup's panel: its prompt, steps, a link to the audit, its answer.
        data = page.split(f'id="{data_key}">')[1].split("</section>")[0]
        self.assertIn('href="#a-main">← Conversation', data)
        self.assertIn("count them", data)
        self.assertLess(data.index('<code class="tool-name">audit_code</code>'), data.index(f'href="#{audit_key}"'))
        self.assertIn("There are 42 players", data)
        self.assertIn("msg-step step-failed", data)
        self.assertIn("msg-step step-running", data)
        self.assertNotIn("read_file", data)
        audit = page.split(f'id="{audit_key}">')[1].split("</section>")[0]
        self.assertIn(f'href="#{data_key}">← Live-data lookup', audit)
        self.assertIn('<code class="tool-name">read_file</code>', audit)
        self.assertIn("looks right", audit)
        self.assertIn("tabs.js", page)
        # No session id but the thread's own, and no step's arguments or result in the page itself.
        self.assertNotIn(SECRET, page)
        self.assertNotIn(DATA, page)
        self.assertNotIn(AUDIT2, page)
        self.assertNotIn("def f()", page)
        self.assertNotIn("style=", page)
        srcs = re.findall(r'data-src="([^"]+)"', page)
        self.assertEqual(len(srcs), len(set(srcs)))
        self.assertIn(f"/s/{ASK}/step/{file_key(str(self.paths['audit']))}/1", srcs)

    async def test_step_endpoint(self):
        key = file_key(str(self.paths["data"]))
        resp = await self.client.get(f"/s/{ASK}/step/{key}/1")
        self.assertEqual(resp.status, 200)
        text = await resp.text()
        self.assertIn('"rows": 42', text)
        self.assertIn("arguments", text)
        self.assertNotIn(SECRET, text)
        self.assertIn("max-age", resp.headers["Cache-Control"])
        failed = await (await self.client.get(f"/s/{ASK}/step/{key}/2")).text()
        self.assertIn("audit failed", failed)
        running = await self.client.get(f"/s/{ASK}/step/{key}/3")
        self.assertIn("Still running", await running.text())
        self.assertEqual(running.headers["Cache-Control"], "no-store")
        done = await (await self.client.get(f"/s/{ASK}/step/{file_key(str(self.paths['ask']))}/3")).text()
        self.assertIn("42 players", done)
        for path in (f"/s/{ASK}/step/{key}/0",          # the header
                     f"/s/{ASK}/step/{key}/4",          # the footer
                     f"/s/{ASK}/step/{key}/99",
                     f"/s/{ASK}/step/{key}/-1",
                     f"/s/{ASK}/step/{key}/1.0",
                     f"/s/{ASK}/step/0000000000/1",
                     f"/s/{ASK}/step/{key.upper()}/1",
                     f"/s/ffffffffffff/step/{key}/1"):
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
