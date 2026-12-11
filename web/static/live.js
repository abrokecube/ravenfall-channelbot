// Live updates for a conversation page. The page works without this script;
// it only follows the conversation while it runs, or while a follow-up can
// still continue it (a follow-up's turn shows up on the same page). The server sends HTML it has
// already escaped: the heading, and each line's whole <li>.
(function () {
    var main = document.getElementById("conversation");
    if (!main || main.getAttribute("data-live") !== "1" || !window.EventSource) {
        return;
    }
    var title = document.getElementById("conv-title");
    var barTitle = document.getElementById("bar-title");
    var heading = document.getElementById("conv-heading");
    var lines = document.getElementById("conv-lines");
    var status = document.getElementById("live-status");
    var badge = document.getElementById("live-badge");
    var finished = false;
    // Each line's HTML as the server last sent it (conv.js changes the times in the
    // page's copy). Unknown until the first state, which redraws the lines quietly.
    var sources = null;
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

    function replaceLines(from, items, mark) {
        var follow = nearBottom();
        while (lines.children.length > from) {
            lines.removeChild(lines.lastElementChild);
        }
        sources = sources || [];
        sources.length = Math.min(sources.length, from);
        var holder = document.createElement("ol");
        for (var i = 0; i < items.length; i++) {
            holder.innerHTML = items[i];
            var li = holder.firstElementChild;
            if (!li) {
                continue;
            }
            if (mark) {
                li.classList.add("fresh");
            }
            lines.appendChild(li);
            sources.push(items[i]);
        }
        refresh();
        if (follow && mark && items.length) {
            window.scrollTo(0, document.documentElement.scrollHeight);
        }
    }

    var es = new EventSource(main.getAttribute("data-events"));

    function on(name, fn) {
        es.addEventListener(name, function (event) {
            fn(JSON.parse(event.data));
        });
    }

    on("state", function (d) {
        setTitle(d.title);
        heading.innerHTML = d.heading;
        refresh();
        // A reconnect: only the lines that differ are redrawn.
        var first = sources === null;
        var from = 0;
        while (!first && from < sources.length && from < d.lines.length && sources[from] === d.lines[from]) {
            from++;
        }
        replaceLines(from, d.lines.slice(from), !first && from < d.lines.length);
        setStatus(d);
    });
    on("heading", function (d) {
        setTitle(d.title);
        heading.innerHTML = d.heading;
        refresh();
    });
    on("lines", function (d) {
        replaceLines(d.from, d.html, true);
    });
    on("status", setStatus);
    on("done", function () {
        finished = true;
        es.close();
        setStatus({ live: false, known: true, status: "" });
    });
    on("gone", function () {
        finished = true;
        es.close();
        setBadge("offline", "[gone]");
    });
    es.onerror = function () {
        if (finished) {
            return;
        }
        if (es.readyState === EventSource.CLOSED) {
            setBadge("offline", "[offline]");
            status.textContent = "Live updates stopped. Reload the page to try again.";
            status.hidden = false;
        } else {
            setBadge("unknown", "[reconnecting]");
        }
    };
})();
