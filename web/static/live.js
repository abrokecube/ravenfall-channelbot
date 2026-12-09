// Live updates for a conversation page. The page works without this script;
// it only follows the conversation while it runs, or while a follow-up can
// still continue it (a follow-up's turn shows up on the same page). The server sends HTML it has
// already escaped (the same Markdown subset as the !aisessions paste).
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
        } else if (state === "unknown") {
            setBadge("unknown", "[live?]");
        } else {
            setBadge("live", "[live]");
        }
    }

    function setTitle(text) {
        if (!text) {
            return;
        }
        title.textContent = text;
        barTitle.textContent = text;
        barTitle.title = text;
        document.title = text;
    }

    function replaceLines(from, items, mark) {
        var follow = nearBottom();
        while (lines.children.length > from) {
            lines.removeChild(lines.lastElementChild);
        }
        for (var i = 0; i < items.length; i++) {
            var li = document.createElement("li");
            li.innerHTML = items[i];
            if (mark) {
                li.className = "fresh";
            }
            lines.appendChild(li);
        }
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
        // A reconnect: only the lines that differ are redrawn.
        var from = 0;
        while (from < lines.children.length && from < d.lines.length &&
            lines.children[from].innerHTML === d.lines[from]) {
            from++;
        }
        replaceLines(from, d.lines.slice(from), from < d.lines.length);
        setStatus(d);
    });
    on("heading", function (d) {
        setTitle(d.title);
        heading.innerHTML = d.heading;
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
