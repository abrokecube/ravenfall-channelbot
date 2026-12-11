// Live updates for an !aisessions page (/h/<id>) while it follows new
// conversations (a day after the command). The server sends whole items (day
// headings and conversation cards) as HTML it has already escaped, only those
// that changed, plus the order of all of them.
(function () {
    var main = document.getElementById("history");
    if (!main || main.getAttribute("data-live") !== "1" || !window.WebSocket || !window.rfSocket) {
        return;
    }
    var items = document.getElementById("h-items");
    var summary = document.getElementById("h-summary");
    var status = document.getElementById("live-status");
    var badge = document.getElementById("live-badge");
    var empty = document.getElementById("h-empty");
    var finished = false;
    // Each item's HTML as the server sent it (the page changes the times in it).
    var sources = {};

    var existing = items.querySelectorAll(":scope > .h-item");
    for (var i = 0; i < existing.length; i++) {
        sources[existing[i].getAttribute("data-key")] = existing[i].innerHTML;
    }

    function setBadge(state, text) {
        badge.setAttribute("data-state", state);
        badge.textContent = text;
    }

    function setStatus(d) {
        if (d.summary !== undefined) {
            summary.innerHTML = d.summary;
        }
        var state = !d.live ? "finished" : (d.known ? "live" : "unknown");
        status.textContent = d.status || "";
        status.hidden = !d.status;
        status.setAttribute("data-state", state);
        setBadge(state, state === "finished" ? "[snapshot]" : (state === "live" ? "[live]" : "[live?]"));
    }

    function apply(order, html, fresh) {
        var byKey = {};
        var nodes = items.querySelectorAll(":scope > .h-item");
        for (var i = 0; i < nodes.length; i++) {
            byKey[nodes[i].getAttribute("data-key")] = nodes[i];
        }
        var keep = {};
        var prev = null;
        for (i = 0; i < order.length; i++) {
            var key = order[i];
            keep[key] = true;
            var node = byKey[key];
            var src = html[key];
            if (!node) {
                node = document.createElement("div");
                node.className = "h-item";
                node.setAttribute("data-key", key);
            }
            if (src !== undefined && sources[key] !== src) {
                sources[key] = src;
                node.innerHTML = src;
                if (fresh) {
                    node.classList.remove("fresh");
                    void node.offsetWidth;
                    node.classList.add("fresh");
                }
            }
            var want = prev ? prev.nextElementSibling : items.firstElementChild;
            // Skip the day headings conv.js adds.
            while (want && !want.classList.contains("h-item")) {
                want = want.nextElementSibling;
            }
            if (want !== node) {
                items.insertBefore(node, want);
            }
            prev = node;
        }
        for (var k in byKey) {
            if (!keep[k]) {
                items.removeChild(byKey[k]);
                delete sources[k];
            }
        }
        if (empty) {
            empty.hidden = order.length > 0;
        }
        if (window.rfConv) {
            window.rfConv.refresh(items);
        }
    }

    var handlers = {};

    handlers.state = function (d) {
        apply(d.order, d.html, false);
        setStatus(d);
    };
    handlers.items = function (d) {
        apply(d.order, d.html, true);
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
            ? "Too many live pages open from your address. Close some and reload this one."
            : "Live updates stopped. Reload the page to try again.";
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
