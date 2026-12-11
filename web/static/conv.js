// Shared by the conversation pages (/s/, /h/) and the memories page (/m/).
// Without it they still work, in UTC. With it:
// - every <time> shows the viewer's own time zone (UTC on hover),
// - the !aisessions page groups conversations by the viewer's own days,
//   and gets its filters (user, channel, text, hide bot steps),
// - a conversation page links back to the last !aisessions page opened.
// The live scripts call window.rfConv.refresh() after they change the page.
(function () {
    var MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    var DAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];

    function pad(n) {
        return n < 10 ? "0" + n : "" + n;
    }

    function format(d, fmt) {
        var hm = pad(d.getHours()) + ":" + pad(d.getMinutes());
        if (fmt === "time") {
            return hm + ":" + pad(d.getSeconds());
        }
        if (fmt === "short") {
            return hm;
        }
        if (fmt === "day") {
            return MONTHS[d.getMonth()] + " " + d.getDate() + " " + hm;
        }
        return DAYS[d.getDay()] + ", " + MONTHS[d.getMonth()] + " " + d.getDate();
    }

    function dayKey(d) {
        return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate());
    }

    function zoneName() {
        try {
            return Intl.DateTimeFormat().resolvedOptions().timeZone || "your time zone";
        } catch (e) {
            return "your time zone";
        }
    }

    function localize(root) {
        var times = (root || document).querySelectorAll("time[datetime]:not([data-local])");
        for (var i = 0; i < times.length; i++) {
            var t = times[i];
            var d = new Date(t.getAttribute("datetime"));
            if (isNaN(d.getTime())) {
                continue;
            }
            t.textContent = format(d, t.getAttribute("data-fmt") || "time");
            t.setAttribute("data-local", "1");
        }
    }

    var note = document.getElementById("time-note");
    if (note) {
        note.textContent = "Times shown in " + zoneName() + " (hover for UTC).";
    }

    // The !aisessions page

    var items = document.getElementById("h-items");
    var filters = document.getElementById("filters");
    var fUser = document.getElementById("f-user");
    var fChannel = document.getElementById("f-channel");
    var fText = document.getElementById("f-text");
    var fTools = document.getElementById("f-tools");

    function load(key) {
        try {
            return window.localStorage.getItem(key);
        } catch (e) {
            return null;
        }
    }

    function save(key, value) {
        try {
            window.localStorage.setItem(key, value);
        } catch (e) {
            // Private mode: the setting lasts until the page closes.
        }
    }

    function setOptions(select, values) {
        if (!select) {
            return;
        }
        var current = select.value;
        while (select.options.length > 1) {
            select.remove(1);
        }
        values.sort();
        for (var i = 0; i < values.length; i++) {
            var o = document.createElement("option");
            o.value = values[i];
            o.textContent = select === fChannel ? "#" + values[i] : values[i];
            select.appendChild(o);
        }
        select.value = values.indexOf(current) >= 0 ? current : "";
        select.parentNode.hidden = values.length < 2;
    }

    function cards() {
        return items ? items.querySelectorAll(".conv-card") : [];
    }

    function updateOptions() {
        var users = {};
        var channels = {};
        var list = cards();
        for (var i = 0; i < list.length; i++) {
            var u = list[i].getAttribute("data-user");
            if (u) {
                users[u] = true;
            }
            var cs = (list[i].getAttribute("data-channels") || "").split(" ");
            for (var j = 0; j < cs.length; j++) {
                if (cs[j]) {
                    channels[cs[j]] = true;
                }
            }
        }
        setOptions(fUser, Object.keys(users));
        setOptions(fChannel, Object.keys(channels));
    }

    function applyFilters() {
        if (!items) {
            return;
        }
        var user = fUser ? fUser.value : "";
        var channel = fChannel ? fChannel.value : "";
        var text = fText ? fText.value.trim().toLowerCase() : "";
        var list = cards();
        for (var i = 0; i < list.length; i++) {
            var c = list[i];
            var show = (!user || c.getAttribute("data-user") === user) &&
                (!channel || (" " + c.getAttribute("data-channels") + " ").indexOf(" " + channel + " ") >= 0) &&
                (!text || c.textContent.toLowerCase().indexOf(text) >= 0);
            c.parentNode.hidden = !show;
        }
        regroup();
    }

    // Day headings by the viewer's own days, before the first shown card of each.
    function regroup() {
        if (!items) {
            return;
        }
        var old = items.querySelectorAll(".local-day");
        for (var i = 0; i < old.length; i++) {
            old[i].parentNode.removeChild(old[i]);
        }
        var serverDays = items.querySelectorAll(".h-item > h2.day");
        for (i = 0; i < serverDays.length; i++) {
            serverDays[i].parentNode.hidden = true;
        }
        var last = null;
        var list = cards();
        for (i = 0; i < list.length; i++) {
            var wrap = list[i].parentNode;
            if (wrap.hidden) {
                continue;
            }
            var t = list[i].querySelector(".conv-when time");
            var d = t ? new Date(t.getAttribute("datetime")) : null;
            if (!d || isNaN(d.getTime())) {
                continue;
            }
            var key = dayKey(d);
            if (key !== last) {
                var h = document.createElement("h2");
                h.className = "day local-day";
                h.textContent = format(d, "date");
                wrap.parentNode.insertBefore(h, wrap);
                last = key;
            }
        }
    }

    function setTools(hide) {
        document.body.classList.toggle("hide-tools", hide);
    }

    // Back to the conversation list: an !aisessions page remembers itself, and a
    // conversation page links back to the last one this browser opened. Kept in
    // the browser, never in a link, so a shared conversation link names no list.
    var LIST_KEY = "rf.lastList";
    var back = document.getElementById("back-list");
    if (items && /^\/h\/[0-9a-f]{16}$/.test(window.location.pathname)) {
        save(LIST_KEY, window.location.pathname);
    } else if (back) {
        var list = load(LIST_KEY);
        if (list && /^\/h\/[0-9a-f]{16}$/.test(list)) {
            back.href = list;
            back.hidden = false;
        }
    }

    if (fTools) {
        fTools.checked = load("rf.hideTools") === "1";
        setTools(fTools.checked);
        fTools.addEventListener("change", function () {
            setTools(fTools.checked);
            save("rf.hideTools", fTools.checked ? "1" : "0");
        });
    }
    if (filters && items) {
        filters.hidden = false;
        [fUser, fChannel].forEach(function (el) {
            if (el) {
                el.addEventListener("change", applyFilters);
            }
        });
        if (fText) {
            fText.addEventListener("input", applyFilters);
        }
    }

    // Tool runs, steps and subagents open and close (<details data-k>). Which are
    // open is kept here, so a live redraw puts them back. A step loads its
    // arguments and result from data-src the first time it opens.

    var opened = {};
    var bodies = {};

    function loadStep(d) {
        var src = d.getAttribute("data-src");
        var body = d.querySelector(":scope > .step-body");
        if (!src || !body || body.getAttribute("data-loaded")) {
            return;
        }
        body.setAttribute("data-loaded", "1");
        if (bodies[src] !== undefined) {
            body.innerHTML = bodies[src];
            return;
        }
        body.textContent = "Loading…";
        var xhr = new XMLHttpRequest();
        xhr.open("GET", src);
        xhr.onload = function () {
            if (xhr.status === 200) {
                // A running step's result isn't final: don't keep it.
                if (!d.closest(".step-running")) {
                    bodies[src] = xhr.responseText;
                }
                body.innerHTML = xhr.responseText;
            } else {
                body.removeAttribute("data-loaded");
                body.textContent = xhr.status === 429 ? "Rate limited — try again in a minute." : "Failed to load step details.";
            }
        };
        xhr.onerror = function () {
            body.removeAttribute("data-loaded");
            body.textContent = "Failed to load step details.";
        };
        xhr.send();
    }

    document.addEventListener("toggle", function (event) {
        var d = event.target;
        if (!d || d.tagName !== "DETAILS") {
            return;
        }
        var key = d.getAttribute("data-k");
        if (key) {
            if (d.open) {
                opened[key] = true;
            } else {
                delete opened[key];
            }
        }
        if (d.open) {
            loadStep(d);
        }
    }, true);

    function restoreOpen(root) {
        var all = (root || document).querySelectorAll("details[data-k]");
        for (var i = 0; i < all.length; i++) {
            if (opened[all[i].getAttribute("data-k")] && !all[i].open) {
                all[i].open = true;
            }
        }
    }

    function refresh(root) {
        restoreOpen(root);
        localize(root);
        if (items) {
            updateOptions();
            applyFilters();
        }
    }

    window.rfConv = { refresh: refresh, localize: localize };
    refresh(document);
})();
