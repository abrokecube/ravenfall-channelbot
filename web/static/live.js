// Live updates for a conversation page. The page works without this script;
// it only follows the conversation while it runs, or while a follow-up can
// still continue it (a follow-up's turn shows up on the same page). The server sends HTML it has
// already escaped: the heading, and each line's whole <li>.
(function () {
    var main = document.getElementById("conversation");
    if (!main || main.getAttribute("data-live") !== "1" || !window.WebSocket || !window.rfSocket) {
        return;
    }
    var title = document.getElementById("conv-title");
    var barTitle = document.getElementById("bar-title");
    var heading = document.getElementById("conv-heading");
    var lines = document.getElementById("conv-lines");
    var status = document.getElementById("live-status");
    var badge = document.getElementById("live-badge");
    var strip = document.getElementById("agent-tabs");
    var MAIN = "a-main";
    var finished = false;
    // Each panel's lines' HTML as the server last sent it, by panel key (conv.js
    // changes the times in the page's copy). Unknown until the first state, which
    // redraws the lines quietly.
    var sources = {};
    var synced = false;
    // The tab title gets a mark when a run this page watched finishes, so a
    // background tab shows it. It clears once the tab is looked at.
    var baseTitle = document.title;
    var sawRun = false;
    var alerting = false;
    var alertTimer = null;

    function showTitle() {
        document.title = alerting ? "✅ Done · " + baseTitle : baseTitle;
    }

    function clearAlert() {
        if (alertTimer) {
            clearTimeout(alertTimer);
            alertTimer = null;
        }
        if (alerting) {
            alerting = false;
            showTitle();
        }
    }

    function raiseAlert() {
        alerting = true;
        showTitle();
        if (!document.hidden) {
            // Already looking: show it briefly.
            alertTimer = setTimeout(clearAlert, 5000);
        }
    }

    document.addEventListener("visibilitychange", function () {
        if (!document.hidden && alerting && !alertTimer) {
            alertTimer = setTimeout(clearAlert, 3000);
        }
    });

    function nearBottom() {
        var doc = document.documentElement;
        return window.innerHeight + window.scrollY >= doc.scrollHeight - 80;
    }

    function setBadge(state, text) {
        badge.setAttribute("data-state", state);
        badge.textContent = text;
    }

    function setStatus(data) {
        var state = data.waiting ? "waiting" : (!data.live ? "finished" : (data.known ? "live" : "unknown"));
        status.textContent = data.status || "";
        status.hidden = !data.status;
        status.setAttribute("data-state", state);
        if (state === "finished" || state === "waiting") {
            setBadge(state, "[finished]");
            if (sawRun) {
                sawRun = false;
                raiseAlert();
            }
        } else if (state === "unknown") {
            setBadge("unknown", "[live?]");
        } else {
            setBadge("live", "[live]");
        }
        if (state === "live" || state === "unknown") {
            sawRun = true;
            clearAlert();
        }
    }

    function setTitle(text) {
        if (!text) {
            return;
        }
        title.textContent = text;
        barTitle.textContent = text;
        barTitle.title = text;
        baseTitle = text;
        showTitle();
    }

    function refresh() {
        if (window.rfConv) {
            window.rfConv.refresh(main);
        }
    }

    function activeKey() {
        return window.rfTabs ? window.rfTabs.active() : MAIN;
    }

    // Replaces a panel's lines from `from` on. Only lines the panel didn't have
    // flash: a redrawn one (a running tool run that grew) would flash on every update.
    function replaceLines(list, key, from, items, mark) {
        var follow = key === activeKey() && nearBottom();
        var had = list.children.length;
        while (list.children.length > from) {
            list.removeChild(list.lastElementChild);
        }
        var src = sources[key] || (sources[key] = []);
        src.length = Math.min(src.length, from);
        var holder = document.createElement("ol");
        for (var i = 0; i < items.length; i++) {
            holder.innerHTML = items[i];
            var li = holder.firstElementChild;
            if (!li) {
                continue;
            }
            // A hidden panel's animation would wait and play when its tab opens.
            if (mark && list.children.length >= had && key === activeKey()) {
                li.classList.add("fresh");
            }
            list.appendChild(li);
            src.push(items[i]);
        }
        refresh();
        if (follow && mark && items.length) {
            window.scrollTo(0, document.documentElement.scrollHeight);
        }
    }

    // Where `lines` differs from what the panel shows: everything before the first state.
    function firstChange(key, items) {
        var src = sources[key];
        if (!synced || !src) {
            return 0;
        }
        var from = 0;
        while (from < src.length && from < items.length && src[from] === items[from]) {
            from++;
        }
        return from;
    }

    function tabOf(key) {
        return strip ? strip.querySelector('.agent-tab[data-key="' + key + '"]') : null;
    }

    // A subagent's panel and tab, made (hidden, at the end) if the page doesn't have them.
    // The same markup as web/conversations.py's agent_panel_html and tab_link_html.
    function ensureAgent(key) {
        var panel = document.getElementById(key);
        if (panel) {
            return panel;
        }
        panel = document.createElement("section");
        panel.className = "agent-panel";
        panel.id = key;
        panel.hidden = true;
        var head = document.createElement("h4");
        head.className = "agent-head";
        var list = document.createElement("ol");
        list.className = "chat agent-lines";
        panel.appendChild(head);
        panel.appendChild(list);
        var panels = main.querySelectorAll(".agent-panel");
        var last = panels[panels.length - 1];
        last.parentNode.insertBefore(panel, last.nextSibling);
        var tab = document.createElement("a");
        tab.className = "agent-tab";
        tab.href = "#" + key;
        tab.setAttribute("data-key", key);
        strip.appendChild(tab);
        sources[key] = [];
        return panel;
    }

    // One subagent's update: its tab, heading, and lines from `from` (when sent).
    function updateAgent(d, mark) {
        var created = !document.getElementById(d.key);
        var panel = ensureAgent(d.key);
        var tab = tabOf(d.key);
        tab.innerHTML = d.tab;
        tab.setAttribute("data-state", d.state);
        panel.firstElementChild.innerHTML = d.head;
        if (d.html) {
            replaceLines(panel.lastElementChild, d.key, d.from, d.html, mark);
        }
        if (mark && (created || d.html) && window.rfTabs) {
            window.rfTabs.touched(d.key);
        }
    }

    // Every subagent's tab, in order: drops the ones that went away and redraws what differs.
    function syncAgents(agents) {
        if (!strip) {
            return;
        }
        var keep = {};
        for (var i = 0; i < agents.length; i++) {
            keep[agents[i].key] = true;
        }
        var panels = main.querySelectorAll(".agent-panel");
        for (i = 0; i < panels.length; i++) {
            if (panels[i].id !== MAIN && !keep[panels[i].id]) {
                var gone = tabOf(panels[i].id);
                if (gone) {
                    gone.parentNode.removeChild(gone);
                }
                delete sources[panels[i].id];
                panels[i].parentNode.removeChild(panels[i]);
            }
        }
        var after = document.getElementById(MAIN);
        for (i = 0; i < agents.length; i++) {
            var a = agents[i];
            var from = firstChange(a.key, a.lines);
            var panel = ensureAgent(a.key);
            after.parentNode.insertBefore(panel, after.nextSibling);
            after = panel;
            strip.appendChild(tabOf(a.key));
            var changed = from < a.lines.length;
            updateAgent({
                key: a.key, state: a.state, tab: a.tab, head: a.head,
                from: from, html: changed || from < panel.lastElementChild.children.length ? a.lines.slice(from) : null,
            }, synced && changed);
        }
        if (window.rfTabs) {
            window.rfTabs.sync();
        }
    }

    var handlers = {};

    handlers.state = function (d) {
        setTitle(d.title);
        heading.innerHTML = d.heading;
        refresh();
        // A reconnect: only the lines that differ are redrawn.
        var from = firstChange(MAIN, d.lines);
        replaceLines(lines, MAIN, from, d.lines.slice(from), synced && from < d.lines.length);
        syncAgents(d.agents || []);
        synced = true;
        setStatus(d);
    };
    handlers.heading = function (d) {
        setTitle(d.title);
        heading.innerHTML = d.heading;
        refresh();
    };
    handlers.lines = function (d) {
        replaceLines(lines, MAIN, d.from, d.html, true);
    };
    handlers.agent = function (d) {
        if (!strip) {
            return;
        }
        var created = !document.getElementById(d.key);
        updateAgent(d, true);
        if (created && window.rfTabs) {
            window.rfTabs.sync();
        }
    };
    handlers.agents = function (d) {
        syncAgents(d.agents);
    };
    handlers.status = setStatus;
    handlers.done = function () {
        finished = true;
        setStatus({ live: false, known: true, status: "" });
    };
    handlers.gone = function () {
        finished = true;
        setBadge("offline", "[gone]");
    };

    function fail(info) {
        setBadge("offline", "[offline]");
        status.textContent = info.code === 4429
            ? "Too many live pages open from your IP. Close a few tabs and reload."
            : "Live updates disconnected. Reload to reconnect.";
        status.hidden = false;
    }

    var sock = window.rfSocket({
        url: function () { return main.getAttribute("data-events"); },
        onMessage: function (type, d) {
            var fn = handlers[type];
            if (fn) {
                fn(d);
            }
        },
        onState: function (state, info) {
            if (finished) {
                return;
            }
            if (state === "reconnecting") {
                setBadge("unknown", "[reconnecting]");
            } else if (state === "failed") {
                fail(info);
            }
        },
    });
    sock.start();
})();
