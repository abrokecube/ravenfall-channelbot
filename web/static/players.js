// The live player list (/p/<town>). The server renders the table with the
// default columns; this script adds sorting (click a header, shift-click for
// another key), filters, grouping, the column menu, pins (kept in this
// browser only) and the updates the bot sends every 10 seconds.
(function () {
    "use strict";

    var main = document.getElementById("pl");
    var dataEl = document.getElementById("pl-data");
    if (!main || !dataEl) {
        return;
    }
    var headEl = document.getElementById("pl-head");
    var rankEl = document.getElementById("pl-rank");
    var multEl = document.getElementById("pl-mult");
    var statusEl = document.getElementById("pl-status");
    var controlsEl = document.getElementById("pl-controls");
    var wrapEl = document.getElementById("pl-wrap");
    var emptyEl = document.getElementById("pl-empty");
    var countEl = document.getElementById("pl-count");
    var badgeEl = document.getElementById("pl-badge");
    var pauseBtn = document.getElementById("pl-pause");
    var linkBtn = document.getElementById("pl-link");

    var VIEW_KEY = "rf-players-view";
    var PINS_KEY = "rf-players-pins";
    var PRESETS_KEY = "rf-players-presets";
    var MAX_PRESETS = 30;
    var PRESET_NAME_MAX = 40;
    var STALE_S = 45;
    var HIDDEN_CLOSE_MS = 60000;
    var MAX_SORTS = 3;
    var FILTERS = ["island", "training", "status", "clan"];
    var FILTER_LABELS = { island: "Island", training: "Training", status: "Status", clan: "Clan" };
    var GROUPS = ["none", "training", "island", "clan"];
    // The graph ranges. Every payload has the first; the others come as
    // `history` events, fetched every minute or few while someone watches.
    var RANGES = [
        { s: 600, key: "10m", label: "10 min" },
        { s: 1800, key: "30m", label: "30 min" },
        { s: 3600, key: "1h", label: "1 hour" },
        { s: 10800, key: "3h", label: "3 hours" },
        { s: 21600, key: "6h", label: "6 hours" },
        { s: 43200, key: "12h", label: "12 hours" },
        { s: 86400, key: "24h", label: "24 hours" },
    ];
    var DEFAULT_RANGE = 600;

    function rangeOf(value) {
        for (var i = 0; i < RANGES.length; i++) {
            if (RANGES[i].key === value || RANGES[i].s === value) {
                return RANGES[i];
            }
        }
        return null;
    }

    var init;
    try {
        init = JSON.parse(dataEl.textContent || "{}");
    } catch (e) {
        init = {};
    }
    // Tenths of a percent as text, `47.2%` (web/playerdelta.py's permille_text).
    function permilleText(p) {
        var a = Math.abs(p);
        return (p < 0 ? "-" : "") + Math.floor(a / 10) + "." + (a % 10) + "%";
    }

    // The training cell from a row's `skills` and `train` (the indexes of the
    // skills it trains), like `Ranged 169 [+13] (99.4%), Health 821 (89.6%)`:
    // web/playerdelta.py's training_cell, which leaves the bot's cell out only
    // when this makes the same text. null when it can't.
    function trainingCell(names, levels, train) {
        var parts = [];
        for (var j = 0; j < train.length; j++) {
            var i = train[j];
            var s = levels[i];
            if (typeof i !== "number" || i < 0 || i >= names.length || !Array.isArray(s)) {
                return null;
            }
            parts.push(names[i] + " " + s[0] + (s[1] > s[0] ? " [+" + (s[1] - s[0]) + "]" : "")
                + " (" + permilleText(s[2]) + ")");
        }
        return parts.join(", ");
    }

    // The skill columns: the bot sends only each row's levels (`skills`, in
    // the order of the payload's `skills`, each [level, level with bonus,
    // progress into the level in tenths of a percent]), and these make the
    // columns, before NOTES, and their cells and sort keys (highest first, then
    // by progress), and the training cell when it was left out.
    function withSkills(p) {
        var names = p && Array.isArray(p.skills) ? p.skills : [];
        if (!names.length || p.skillsDone) {
            return p;
        }
        var made = [];
        names.forEach(function (name) {
            var id = String(name).toLowerCase();
            made.push({ id: id, label: String(name).toUpperCase(), right: true, "default": false,
                title: name + " level (without bonus)" });
            made.push({ id: id + "_b", label: String(name).toUpperCase() + "+", right: true, "default": false,
                title: name + " level with bonus (enchantments)" });
        });
        var cols = p.columns || [];
        var at = cols.length;
        for (var k = 0; k < cols.length; k++) {
            if (cols[k].id === "notes") {
                at = k;
                break;
            }
        }
        p.columns = cols.slice(0, at).concat(made, cols.slice(at));
        (p.rows || []).forEach(function (row) {
            var levels = Array.isArray(row.skills) ? row.skills : [];
            row.cells = row.cells || {};
            row.keys = row.keys || {};
            if (Array.isArray(row.train) && row.cells.training === undefined) {
                var training = trainingCell(names, levels, row.train);
                if (training !== null) {
                    row.cells.training = training;
                }
            }
            names.forEach(function (name, i) {
                var s = levels[i];
                if (!Array.isArray(s)) {
                    return;
                }
                var id = String(name).toLowerCase();
                row.cells[id] = String(s[0]);
                row.cells[id + "_b"] = String(s[1]);
                row.keys[id] = [-s[0], -s[2]];
                row.keys[id + "_b"] = [-s[1], -s[0], -s[2]];
            });
        });
        p.skillsDone = true;
        return p;
    }

    // What the site sends (see web/playerdelta.py). This page reads the slim
    // format of protocol `PROTO` (web/playerdelta.py's LATEST_PROTOCOL):
    // payloads without what the page works out itself, and deltas of only what
    // changed. Graphs may come packed on a grid.
    var PROTO = 4;
    // `state`: each player's state codes, drawn as the graphs' event strip.
    // coins, kills, rest and level: the bot's playerseries.PLAYER_KINDS.
    var SERIES_KINDS = ["exp", "dps", "hps", "state", "coins", "kills", "rest", "level"];
    // Row fields a delta sends as their changed keys.
    var ROW_DICTS = { cells: true, keys: true, groups: true, group_keys: true, filters: true };

    function shallow(o) {
        var out = {};
        if (o) {
            Object.keys(o).forEach(function (k) { out[k] = o[k]; });
        }
        return out;
    }

    // A graph's [t, v] points, sent as a list or packed (web/playerdelta.py's
    // pack_compact): one segment as {t, s, v}, several as {s, g: [[t, v], ...]},
    // each value null for a missing point or [value, count] for a run of one value.
    function unpack(x) {
        if (Array.isArray(x)) {
            return x;
        }
        if (!x || typeof x.s !== "number") {
            return [];
        }
        var segments = Array.isArray(x.g) ? x.g : [[x.t, x.v]];
        var out = [];
        for (var n = 0; n < segments.length; n++) {
            var seg = segments[n];
            if (!Array.isArray(seg) || typeof seg[0] !== "number" || !Array.isArray(seg[1])) {
                return [];
            }
            var i = 0;
            seg[1].forEach(function (v) {
                if (Array.isArray(v)) {
                    for (var k = 0; k < v[1]; k++) {
                        out.push([seg[0] + i * x.s, v[0]]);
                        i++;
                    }
                    return;
                }
                if (v !== null && v !== undefined) {
                    out.push([seg[0] + i * x.s, v]);
                }
                i++;
            });
        }
        return out;
    }

    function unpackSeries(series) {
        var out = {};
        SERIES_KINDS.forEach(function (k) { out[k] = unpack((series || {})[k]); });
        return out;
    }

    // The town's own graphs (`town`), by series name: every one it has.
    function unpackTown(town) {
        var out = {};
        Object.keys(town || {}).forEach(function (k) { out[k] = unpack(town[k]); });
        return out;
    }

    // A whole payload as sent, with its graphs as points.
    function decodePayload(p) {
        if (!p || !Array.isArray(p.rows)) {
            return p;
        }
        var out = shallow(p);
        out.rows = p.rows.map(function (r) {
            var row = shallow(r);
            row.series = unpackSeries(r.series);
            return row;
        });
        out.town_graphs = unpackTown(p.town_graphs);
        return out;
    }

    // A cell's number, for the sort keys `slim.num` names: `1,234`, `1.5` or
    // `8,808,108 exp/h`, 0 for an empty cell, null for other text
    // (web/playerdelta.py's NUM_CELL and cell_number).
    var NUM_CELL = /^(-?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+))(\.[0-9]+)?(?: [A-Za-z\/]+)?$/;

    function cellNumber(text) {
        if (text === "") {
            return 0;
        }
        var m = typeof text === "string" ? NUM_CELL.exec(text) : null;
        return m ? Number(m[1].replace(/,/g, "") + (m[2] || "")) : null;
    }

    // The payload the page shows, from the one as sent: each row with its sort
    // keys back (the slim format leaves out the ones the page can work out:
    // see `slim`), the skill columns and, on protocol 4, the training cell.
    function expand(w) {
        if (!w) {
            return null;
        }
        var p = shallow(w);
        var meta = w.slim || null;
        p.rows = (w.rows || []).map(function (r) {
            var row = shallow(r);
            row.cells = shallow(r.cells);
            row.keys = shallow(r.keys);
            if (meta) {
                var name = lower(r.name);
                // Protocol 4: number keys read from their cells, before the name goes on.
                (meta.num || []).forEach(function (id) {
                    var n = cellNumber(row.cells[id]);
                    if (n !== null) {
                        row.keys[id] = [n ? -n : 0];
                    }
                });
                (meta.ties || []).forEach(function (id) {
                    if (Array.isArray(row.keys[id])) {
                        row.keys[id] = row.keys[id].concat([name]);
                    }
                });
                (meta.names || []).forEach(function (id) { row.keys[id] = name; });
                var alias = meta.alias || {};
                Object.keys(alias).forEach(function (a) { row.keys[a] = row.keys[alias[a]]; });
            }
            return row;
        });
        return withSkills(p);
    }

    // The payload as sent (`wire`) and as shown. A delta applies to the first.
    var wire = decodePayload(init.payload || null);
    var payload = expand(wire);
    var receivedAt = Date.now() - (init.age || 0) * 1000;
    var state = init.state || { state: "waiting", reason: "" };
    // The graphs over the chosen range, when it isn't the payload's 10 minutes.
    var history = null;
    // The last range's history, for a partial graph while the new one loads.
    var lastHistory = null;
    // The numbers of the last payload and history: a delta names the one it
    // follows, and one that doesn't follow ours means we missed one. The page's
    // own payload has one too, so connecting doesn't send it again.
    var lastSeq = typeof init.seq === "number" && wire ? init.seq : null;
    var lastHistorySeq = null;
    // The same for the town's graphs' range: the same history when both
    // ranges are the same.
    var townHistory = null;
    var lastTownHistory = null;
    var lastTownHistorySeq = null;
    var sock = null;
    // The socket's state: "connecting", "open", "reconnecting" or "failed"
    // (refused for good: connInfo has the close code and reason).
    var conn = "connecting";
    var connInfo = {};
    var paused = false;
    var hiddenTimer = null;
    var pointerInTable = false;
    // A live update that moves rows waits while the pointer is over the table
    // (so the row under it stays put), for up to STRUCT_HOLD_MS; values and
    // graphs change in place meanwhile.
    var STRUCT_HOLD_MS = 30000;
    var structPending = false;
    var structSince = 0;

    // Storage (may be blocked: everything still works for this visit)

    function load(key) {
        try {
            var raw = window.localStorage.getItem(key);
            return raw ? JSON.parse(raw) : null;
        } catch (e) {
            return null;
        }
    }

    function save(key, value) {
        try {
            window.localStorage.setItem(key, JSON.stringify(value));
        } catch (e) {
            // Not saved
        }
    }

    var pins = (function () {
        var stored = load(PINS_KEY);
        return Array.isArray(stored) ? stored.filter(function (n) { return typeof n === "string"; }) : [];
    })();

    // The view: from the URL, else this browser's last choice

    function parseSorts(text) {
        return String(text || "").split(",").filter(Boolean).slice(0, MAX_SORTS).map(function (s) {
            return s.charAt(0) === "-" ? { id: s.slice(1), desc: true } : { id: s, desc: false };
        });
    }

    function sortsText(sorts) {
        return sorts.map(function (s) { return (s.desc ? "-" : "") + s.id; }).join(",");
    }

    var view = (function () {
        var params = new URLSearchParams(window.location.search);
        var prefs = load(VIEW_KEY) || {};
        var v = {
            sorts: params.has("sort") ? parseSorts(params.get("sort"))
                : (Array.isArray(prefs.sorts) ? prefs.sorts : []),
            group: params.get("group") || prefs.group || "none",
            cols: params.has("cols") ? params.get("cols").split(",").filter(Boolean)
                : (Array.isArray(prefs.cols) ? prefs.cols : null),
            // The A column (actions) is hidden; it always stays first.
            noA: params.has("a") ? params.get("a") === "0" : prefs.noA === true,
            q: params.get("q") || "",
            not: params.get("not") === "1",
            re: params.get("re") === "1",
            lvmin: params.get("lvmin") || "",
            lvmax: params.get("lvmax") || "",
            act: params.get("act") === "1",
            range: (rangeOf(params.get("range")) || rangeOf(prefs.range) || RANGES[0]).s,
            // The town's graphs have a range of their own.
            townRange: (rangeOf(params.get("trange")) || rangeOf(prefs.townRange) || RANGES[0]).s,
        };
        FILTERS.forEach(function (f) { v[f] = params.get(f) || ""; });
        if (GROUPS.indexOf(v.group) < 0) {
            v.group = "none";
        }
        return v;
    })();


    function syncUrl() {
        var params = new URLSearchParams();
        if (view.sorts.length) {
            params.set("sort", sortsText(view.sorts));
        }
        if (view.group !== "none") {
            params.set("group", view.group);
        }
        if (view.cols) {
            params.set("cols", view.cols.join(","));
        }
        if (view.noA) {
            params.set("a", "0");
        }
        if (view.q) {
            params.set("q", view.q);
            if (view.not) {
                params.set("not", "1");
            }
            if (view.re) {
                params.set("re", "1");
            }
        }
        FILTERS.forEach(function (f) {
            if (view[f]) {
                params.set(f, view[f]);
            }
        });
        if (view.lvmin) {
            params.set("lvmin", view.lvmin);
        }
        if (view.lvmax) {
            params.set("lvmax", view.lvmax);
        }
        if (view.act) {
            params.set("act", "1");
        }
        if (view.range !== DEFAULT_RANGE) {
            params.set("range", rangeOf(view.range).key);
        }
        if (view.townRange !== DEFAULT_RANGE) {
            params.set("trange", rangeOf(view.townRange).key);
        }
        var qs = params.toString().replace(/%2C/g, ",").replace(/%2A/g, "*");
        try {
            window.history.replaceState(null, "", window.location.pathname + (qs ? "?" + qs : ""));
        } catch (e) {
            // Not allowed here
        }
        syncTownLinks(qs);
        savePrefs();
    }

    // The links to the other towns (#pl-towns) carry this view with them.
    function syncTownLinks(qs) {
        var nav = document.getElementById("pl-towns");
        if (!nav) {
            return;
        }
        nav.querySelectorAll("a[href]").forEach(function (a) {
            a.href = a.getAttribute("href").split("?")[0] + (qs ? "?" + qs : "");
        });
    }

    function savePrefs() {
        save(VIEW_KEY, {
            sorts: view.sorts, group: view.group, cols: view.cols, noA: view.noA, range: view.range,
            townRange: view.townRange,
        });
    }

    // Presets: named views (filters, sorting, grouping, columns and the
    // table's graph range) kept in this browser, the same for every town.
    // Not the pins or the town graphs' range.

    var PRESET_FIELDS = ["sorts", "group", "cols", "noA", "q", "not", "re", "lvmin", "lvmax", "act", "range"]
        .concat(FILTERS);

    function defaultView() {
        var v = {
            sorts: [], group: "none", cols: null, noA: false, q: "", not: false, re: false,
            lvmin: "", lvmax: "", act: false, range: DEFAULT_RANGE,
        };
        FILTERS.forEach(function (f) { v[f] = ""; });
        return v;
    }

    function viewSnapshot() {
        var v = {};
        PRESET_FIELDS.forEach(function (k) {
            var x = view[k];
            v[k] = Array.isArray(x) ? JSON.parse(JSON.stringify(x)) : x;
        });
        return v;
    }

    // A stored view with anything missing or malformed at its default.
    function cleanView(raw) {
        var v = defaultView();
        if (!raw || typeof raw !== "object") {
            return v;
        }
        if (Array.isArray(raw.sorts)) {
            v.sorts = raw.sorts.filter(function (x) {
                return x && typeof x.id === "string";
            }).slice(0, MAX_SORTS).map(function (x) { return { id: x.id, desc: x.desc === true }; });
        }
        if (GROUPS.indexOf(raw.group) >= 0) {
            v.group = raw.group;
        }
        if (Array.isArray(raw.cols)) {
            v.cols = raw.cols.filter(function (x) { return typeof x === "string"; });
        }
        ["noA", "not", "re", "act"].forEach(function (k) { v[k] = raw[k] === true; });
        ["q", "lvmin", "lvmax"].concat(FILTERS).forEach(function (k) {
            if (typeof raw[k] === "string" || typeof raw[k] === "number") {
                v[k] = String(raw[k]);
            }
        });
        var r = rangeOf(raw.range);
        if (r) {
            v.range = r.s;
        }
        return v;
    }

    function sameView(a, b) {
        return JSON.stringify(cleanView(a)) === JSON.stringify(cleanView(b));
    }

    var presets = (function () {
        var stored = load(PRESETS_KEY);
        return (Array.isArray(stored) ? stored : []).filter(function (p) {
            return p && typeof p.name === "string" && p.name.trim();
        }).slice(0, MAX_PRESETS).map(function (p) {
            return { name: p.name.trim().slice(0, PRESET_NAME_MAX), view: cleanView(p.view) };
        });
    })();

    function savePresets() {
        save(PRESETS_KEY, presets);
    }

    function presetIndex(name) {
        var key = name.toLowerCase();
        for (var i = 0; i < presets.length; i++) {
            if (presets[i].name.toLowerCase() === key) {
                return i;
            }
        }
        return -1;
    }

    // Helpers

    function el(tag, className, text) {
        var node = document.createElement(tag);
        if (className) {
            node.className = className;
        }
        if (text !== undefined && text !== null) {
            node.textContent = text;
        }
        return node;
    }

    function cmp(a, b) {
        if (Array.isArray(a) && Array.isArray(b)) {
            for (var i = 0; i < Math.min(a.length, b.length); i++) {
                var c = cmp(a[i], b[i]);
                if (c) {
                    return c;
                }
            }
            return a.length - b.length;
        }
        if (typeof a === "number" && typeof b === "number") {
            return a - b;
        }
        a = a === undefined || a === null ? "" : String(a);
        b = b === undefined || b === null ? "" : String(b);
        return a < b ? -1 : a > b ? 1 : 0;
    }

    function lower(name) {
        return String(name || "").toLowerCase();
    }

    function columns() {
        return (payload && payload.columns) || [];
    }

    function column(id) {
        var cols = columns();
        for (var i = 0; i < cols.length; i++) {
            if (cols[i].id === id) {
                return cols[i];
            }
        }
        return null;
    }

    function defaultColIds() {
        return columns().filter(function (c) { return c.default && c.id !== "name"; })
            .map(function (c) { return c.id; });
    }

    // The columns shown after USER NAME. Without a choice, the defaults plus
    // the first sort's column, as the paste does.
    function shownColIds() {
        var ids;
        if (view.cols) {
            ids = view.cols.filter(function (id) { return id !== "name" && column(id); });
        } else {
            ids = defaultColIds();
            var first = view.sorts.length ? view.sorts[0].id : "";
            if (first && first !== "name" && ids.indexOf(first) < 0 && column(first)) {
                var order = columns().map(function (c) { return c.id; });
                ids.push(first);
                ids.sort(function (a, b) { return order.indexOf(a) - order.indexOf(b); });
            }
        }
        return ids;
    }

    function shownCols() {
        var name = column("name");
        return (name ? [name] : []).concat(shownColIds().map(column));
    }

    // The name filter as a RegExp, or null for no filter. With regex on, a
    // pattern that doesn't compile filters nothing, and the box says why.
    function nameMatcher() {
        var q = view.q.trim();
        var bad = "";
        var re = null;
        if (q && view.re) {
            try {
                re = new RegExp(q, "i");
            } catch (e) {
                bad = e.message || "Invalid regex";
            }
        } else if (q) {
            re = globMatcher(q);
        }
        if (inputs && inputs.q) {
            inputs.q.classList.toggle("pl-bad", !!bad);
            if (bad) {
                inputs.q.setAttribute("aria-invalid", "true");
                inputs.q.title = bad;
            } else {
                inputs.q.removeAttribute("aria-invalid");
                inputs.q.removeAttribute("title");
            }
        }
        return re;
    }

    function globMatcher(q) {
        var escaped = q.replace(/[.+^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*").replace(/\?/g, ".");
        try {
            return new RegExp(/[*?]/.test(q) ? "^" + escaped + "$" : escaped, "i");
        } catch (e) {
            return null;
        }
    }

    function matches(row, re) {
        if (re && re.test(row.name) === view.not) {
            return false;
        }
        var filters = row.filters || {};
        for (var i = 0; i < FILTERS.length; i++) {
            var f = FILTERS[i];
            if (view[f] && filters[f] !== view[f]) {
                return false;
            }
        }
        var min = parseInt(view.lvmin, 10);
        var max = parseInt(view.lvmax, 10);
        if (!isNaN(min) && row.level < min) {
            return false;
        }
        if (!isNaN(max) && row.level > max) {
            return false;
        }
        if (view.act && !row.notes) {
            return false;
        }
        return true;
    }

    function compareRows(a, b) {
        for (var i = 0; i < view.sorts.length; i++) {
            var s = view.sorts[i];
            var c = cmp((a.keys || {})[s.id], (b.keys || {})[s.id]);
            if (c) {
                return s.desc ? -c : c;
            }
        }
        return cmp(lower(a.name), lower(b.name));
    }

    // Rows by group, in the paste's group order.
    function grouped(rows) {
        if (view.group === "none") {
            return [{ name: "", rows: rows }];
        }
        var byName = {};
        var list = [];
        rows.forEach(function (r) {
            var g = (r.groups || {})[view.group] || "";
            if (!byName[g]) {
                byName[g] = { name: g, key: (r.group_keys || {})[view.group], rows: [] };
                list.push(byName[g]);
            }
            byName[g].rows.push(r);
        });
        list.sort(function (a, b) { return cmp(a.key, b.key); });
        return list;
    }

    function isPinned(name) {
        return pins.indexOf(lower(name)) >= 0;
    }

    function togglePin(name) {
        var n = lower(name);
        var at = pins.indexOf(n);
        if (at >= 0) {
            pins.splice(at, 1);
        } else {
            pins.push(n);
        }
        save(PINS_KEY, pins);
        render(true);
    }

    function plural(n, one, many) {
        return n + " " + (n === 1 ? one : many);
    }

    // What the page shows now: pinned rows (ignoring filters) and the rest by group.
    function layout() {
        var rows = (payload && payload.rows) || [];
        var byName = {};
        rows.forEach(function (r) { byName[lower(r.name)] = r; });
        var re = nameMatcher();
        var rest = rows.filter(function (r) { return !isPinned(r.name) && matches(r, re); });
        rest.sort(compareRows);
        return {
            all: rows,
            pinned: pins.map(function (n) { return { name: n, row: byName[n] || null }; }),
            groups: grouped(rest),
            shown: rest.length,
        };
    }

    // The table

    function sortIndex(id) {
        for (var i = 0; i < view.sorts.length; i++) {
            if (view.sorts[i].id === id) {
                return i;
            }
        }
        return -1;
    }

    function onSortClick(id, add) {
        var at = sortIndex(id);
        if (add) {
            if (at >= 0) {
                view.sorts[at].desc = !view.sorts[at].desc;
            } else if (view.sorts.length < MAX_SORTS) {
                view.sorts.push({ id: id, desc: false });
            }
        } else if (at === 0 && view.sorts.length === 1) {
            view.sorts[0].desc = !view.sorts[0].desc;
        } else {
            view.sorts = [{ id: id, desc: false }];
        }
        syncUrl();
        render(true);
    }

    // A header cell's label, title and sort state.
    function headText(col) {
        var at = sortIndex(col.id);
        var label = col.label;
        var r = graphRange();
        if (GRAPHS[col.id]) {
            label = label.replace("10min", rangeOf(r.seconds).key);
        }
        var sort = "";
        if (at >= 0) {
            sort = view.sorts[at].desc ? "descending" : "ascending";
            label += (view.sorts[at].desc ? " ▼" : " ▲") + (view.sorts.length > 1 ? String(at + 1) : "");
        }
        var full = col.title || col.label;
        if (GRAPHS[col.id]) {
            full += ", last " + rangeOf(r.seconds).label;
            if (r.loading) {
                full += " (loading; partial until then)";
            }
        }
        full += "\nClick to sort; shift-click to add a secondary sort";
        if (col.id !== "name") {
            full += "; drag to move";
        }
        return { label: label, title: full, sort: sort };
    }

    function headerCell(col, heads) {
        var th = el("th", (col.right ? "pl-r" : "") + (col.id === "name" ? " pl-name" : ""));
        var text = headText(col);
        if (text.sort) {
            th.setAttribute("aria-sort", text.sort);
        }
        var btn = el("button", "button", text.label);
        btn.type = "button";
        if (col.id !== "name") {
            th.setAttribute("data-col", col.id);
        }
        btn.title = text.title;
        btn.addEventListener("click", function (e) { onSortClick(col.id, e.shiftKey); });
        th.appendChild(btn);
        heads[col.id] = { th: th, btn: btn };
        return th;
    }

    // The header in place: the graphs' titles change as their history loads.
    function updateHeads(cols) {
        cols.forEach(function (col) {
            var h = dom.heads[col.id];
            if (!h) {
                return;
            }
            var text = headText(col);
            if (h.btn.textContent !== text.label) {
                h.btn.textContent = text.label;
            }
            if (h.btn.title !== text.title) {
                h.btn.title = text.title;
            }
            if ((h.th.getAttribute("aria-sort") || "") !== text.sort) {
                if (text.sort) {
                    h.th.setAttribute("aria-sort", text.sort);
                } else {
                    h.th.removeAttribute("aria-sort");
                }
            }
        });
    }

    // The graph columns, drawn as SVG (the payload without JavaScript has the
    // paste's braille; the slim payload this script gets leaves it out).
    var GRAPHS = {
        graph: { series: "exp", unit: "exp/h", kind: "exp" },
        dpsgraph: { series: "dps", unit: "DPS", kind: "dps" },
        hpsgraph: { series: "hps", unit: "HPS", kind: "hps" },
        coingraph: { series: "coins", unit: "coins/h", kind: "coins" },
        killgraph: { series: "kills", unit: "kills/min", kind: "kills" },
        restgraph: { series: "rest", unit: "h rested", kind: "rest" },
        // Total level is in the thousands and moves a few levels a day: drawn
        // from its lowest point (`fromMin`), not from 0, or a level up wouldn't show.
        levelgraph: { series: "level", unit: "total level", kind: "level", fromMin: true },
    };
    // Points further apart than this (or 2.5 steps) are a gap, not a line.
    var GRAPH_MAX_GAP = 45;
    // Seconds between the payload's own points (the bot's live graphs).
    var LIVE_STEP = 20;

    // The range the graphs show now: always the chosen one, over `base` (its
    // history; none for the payload's 10 minutes). Until that range's history is
    // here and current (`loading`), `base` is what we have: its stale history
    // or the previous range's, if any.
    // `town`: the town's graphs' range instead.
    function graphRange(town) {
        var seconds = town ? view.townRange : view.range;
        if (seconds === DEFAULT_RANGE) {
            return { seconds: DEFAULT_RANGE, gap: GRAPH_MAX_GAP, base: null };
        }
        var latest = town ? townHistory : history;
        var have = latest && latest.range === seconds ? latest : null;
        var base = have || (town ? lastTownHistory : lastHistory);
        var step = base ? base.step || 0 : 0;
        return {
            seconds: seconds,
            gap: Math.max(GRAPH_MAX_GAP, 2.5 * step),
            base: base,
            loading: !have || !!have.stale,
        };
    }

    // Points as seconds before `at` (version 2 has unix times).
    function relativeTo(source, points, at) {
        if (!source || source.v < 2) {
            return points;
        }
        return points.map(function (p) { return [p[0] - at, p[1]]; });
    }

    // A row's graph over the range `r`, as seconds before the graph's right
    // edge, with the player's state codes (`state`) and the town's multiplier
    // (`mult`) over the same range.
    function graphData(row, graph, r) {
        var out = seriesIn(row, graph.series, r);
        out.state = seriesIn(row, "state", r).points;
        out.mult = townSeries("mult", r).points;
        out.step = r.base && r.seconds !== DEFAULT_RANGE ? r.base.step || LIVE_STEP : LIVE_STEP;
        return out;
    }

    // One of a row's series over the range `r`, as seconds before the graph's right edge.
    // A longer range is its history with the payload's newer points after it,
    // so it moves on with every update between the history's refreshes.
    function seriesIn(row, kind, r) {
        var base = r.base;
        return joined((row.series || {})[kind] || [],
            base ? ((base.rows || {})[row.name] || {})[kind] || [] : [], r);
    }

    // One of the town's graphs (by series name) over the range `r`, like `seriesIn`.
    function townSeries(name, r) {
        var base = r.base;
        return joined(((payload && payload.town_graphs) || {})[name] || [],
            base ? (base.town_graphs || {})[name] || [] : [], r);
    }

    // The payload's points of a graph (`live`) joined to its history's (`old`)
    // over the range `r`, as seconds before the graph's right edge.
    function joined(live, old, r) {
        var at = payload ? serverTime(payload.at) : 0;
        var out = { seconds: r.seconds, gap: r.gap, end: at };
        if (r.seconds === DEFAULT_RANGE) {
            out.points = relativeTo(payload, live, at);
            return out;
        }
        var base = r.base;
        if (!payload || !(payload.v >= 2) || (base && !(base.v >= 2))) {
            // Seconds before each one's own time: nothing to join.
            if (r.loading || !base) {
                out.points = relativeTo(payload, live, at);
            } else {
                out.end = serverTime(base.at);
                out.points = relativeTo(base, old, out.end);
            }
            return out;
        }
        var points;
        if (r.loading) {
            // The older graph up to where the payload's points start.
            var cut = live.length ? live[0][0] : Infinity;
            points = old.filter(function (p) { return p[0] < cut; }).concat(live);
        } else {
            var last = old.length ? old[old.length - 1][0] : -Infinity;
            points = live.length && live[live.length - 1][0] > last
                ? old.concat(live.filter(function (p) { return p[0] > last; }))
                : old;
        }
        var edge = Math.max(at, base ? serverTime(base.at) : -Infinity);
        out.end = edge;
        var minT = -r.seconds - r.gap;
        out.points = [];
        points.forEach(function (p) {
            var t = p[0] - edge;
            if (t >= minT) {
                out.points.push([t, p[1]]);
            }
        });
        return out;
    }

    // A payload's `at` (Python's isoformat, maybe with microseconds) in unix seconds.
    function serverTime(at) {
        var ms = Date.parse(String(at || "").replace(/(\.\d{3})\d+/, "$1"));
        return isNaN(ms) ? Date.now() / 1000 : ms / 1000;
    }

    // Deltas (see web/playerdelta.py): each changed graph comes as
    // [cut, points]: drop ours from `cut` on (all when null) and add these.
    // Or (compact_change) as the points alone, cut at the first one's time, or
    // as a time alone: a point there with the value of our point before it.
    function mergeSeries(old, change, minT) {
        var points = old || [];
        var kept;
        if (typeof change === "number") {
            kept = points.filter(function (p) { return p[0] < change; });
            points = kept.length ? kept.concat([[change, kept[kept.length - 1][1]]]) : kept;
        } else if (change && (!Array.isArray(change) || Array.isArray(change[0]))) {
            var added = unpack(change);
            if (added.length) {
                points = points.filter(function (p) { return p[0] < added[0][0]; }).concat(added);
            }
        } else if (change) {
            var cut = change[0];
            points = (cut === null ? [] : points.filter(function (p) { return p[0] < cut; }))
                .concat(unpack(change[1]));
        }
        return points.filter(function (p) { return p[0] >= minT; });
    }

    // The town's graphs with a delta's `town_graphs_delta` applied: a graph that
    // ends up empty is gone.
    function mergeTown(old, changes, minT) {
        var out = {};
        var names = Object.keys(old || {});
        Object.keys(changes || {}).forEach(function (k) {
            if (names.indexOf(k) < 0) {
                names.push(k);
            }
        });
        names.forEach(function (k) {
            var points = mergeSeries((old || {})[k], (changes || {})[k], minT);
            if (points.length) {
                out[k] = points;
            }
        });
        return out;
    }

    // A slim delta: changed fields of changed rows, `order` when the players
    // changed, and the big fields that didn't change named in `same`.
    function applyDelta(w, d) {
        var before = {};
        (w.rows || []).forEach(function (r) { before[r.name] = r; });
        var patches = d.rows || {};
        var names = Array.isArray(d.order) ? d.order : (w.rows || []).map(function (r) { return r.name; });
        // The window the bot fills (web/playerdelta.py's live_window_start).
        var minT = Math.floor(serverTime(d.at)) - DEFAULT_RANGE - 30;
        var rows = names.map(function (name) {
            var prev = before[name];
            var patch = patches[name];
            var row = prev ? shallow(prev) : { name: name };
            if (patch) {
                Object.keys(patch).forEach(function (k) {
                    var v = patch[k];
                    if (k === "series_delta") {
                        return;
                    }
                    if (prev && ROW_DICTS[k] && v && typeof v === "object" && !Array.isArray(v)) {
                        var merged = shallow(prev[k]);
                        Object.keys(v).forEach(function (kk) { merged[kk] = v[kk]; });
                        row[k] = merged;
                    } else if (prev && k === "skills" && v && typeof v === "object" && !Array.isArray(v)) {
                        var list = (prev.skills || []).slice();
                        Object.keys(v).forEach(function (i) { list[Number(i)] = v[i]; });
                        row.skills = list;
                    } else {
                        row[k] = v;
                    }
                });
            }
            var had = prev ? prev.series || {} : {};
            var changes = (patch && patch.series_delta) || {};
            row.series = {};
            SERIES_KINDS.forEach(function (k) { row.series[k] = mergeSeries(had[k], changes[k], minT); });
            return row;
        });
        var out = {};
        Object.keys(d).forEach(function (k) {
            if (k !== "rows" && k !== "order" && k !== "same" && k !== "town_graphs_delta") {
                out[k] = d[k];
            }
        });
        (d.same || []).forEach(function (k) {
            if (k in w) {
                out[k] = w[k];
            }
        });
        out.rows = rows;
        out.town_graphs = mergeTown(w.town_graphs, d.town_graphs_delta, minT);
        return out;
    }

    // A delta in the older format: every row whole but its graphs.
    function mergePayload(old, d) {
        var before = {};
        (old.rows || []).forEach(function (r) { before[r.name] = r.series || {}; });
        var minT = Math.floor(serverTime(d.at)) - DEFAULT_RANGE - 30;
        var merged = shallow(d);
        merged.rows = (d.rows || []).map(function (r) {
            var had = before[r.name] || {};
            var changes = r.series_delta || {};
            var row = shallow(r);
            delete row.series_delta;
            row.series = {};
            SERIES_KINDS.forEach(function (k) { row.series[k] = mergeSeries(had[k], changes[k], minT); });
            return row;
        });
        return merged;
    }

    // A whole history as sent, with its graphs as points.
    function decodeHistory(h) {
        if (!h || !h.rows || typeof h.rows !== "object") {
            return h;
        }
        var out = shallow(h);
        out.rows = {};
        Object.keys(h.rows).forEach(function (name) { out.rows[name] = unpackSeries(h.rows[name]); });
        out.town_graphs = unpackTown(h.town_graphs);
        return out;
    }

    // A history delta: the slim one lists only the players whose graphs changed
    // and the ones `gone`; the older one lists every player.
    function mergeHistory(old, d) {
        var minT = Math.floor(serverTime(d.at)) - d.range - Math.max(30, d.step || 0);
        var changed = d.rows || {};
        var names;
        if (Array.isArray(d.gone)) {
            var gone = {};
            d.gone.forEach(function (n) { gone[n] = true; });
            names = Object.keys(old.rows || {}).filter(function (n) { return !gone[n]; });
            Object.keys(changed).forEach(function (n) {
                if (!(old.rows || {}).hasOwnProperty(n)) {
                    names.push(n);
                }
            });
        } else {
            names = Object.keys(changed);
        }
        var rows = {};
        names.forEach(function (name) {
            var had = (old.rows || {})[name] || {};
            var changes = changed[name] || {};
            rows[name] = {};
            SERIES_KINDS.forEach(function (k) {
                rows[name][k] = mergeSeries(had[k], changes[k], minT);
            });
        });
        var merged = shallow(d);
        delete merged.gone;
        delete merged.town_graphs_delta;
        merged.rows = rows;
        merged.town_graphs = mergeTown(old.town_graphs, d.town_graphs_delta, minT);
        return merged;
    }

    // A graph's viewBox: the graph itself is VIEW_H tall, and the player's
    // state strip (`statePaths`) is a line of its own STATE_GAP below it, to
    // VIEW_TOTAL. players.css's .pl-spark height is 1.15em * VIEW_TOTAL / VIEW_H.
    var VIEW_W = 600;
    var VIEW_H = 100;
    var STATE_GAP = 12;
    var STATE_STRIP_H = 7;  // viewBox units: about 1 px.
    var VIEW_TOTAL = VIEW_H + STATE_GAP + STATE_STRIP_H;

    // A value's height in a graph whose top is `scale`, in viewBox units.
    // Values over the top are clipped to it.
    function sparkY(v, scale) {
        return VIEW_H - 2 - Math.min(1, Math.max(0, v) / scale) * (VIEW_H - 8);
    }

    // A graph's top. Usually its peak, but a spike far above the rest (a lump
    // of EXP from a reward shows as one 30 s spike) would flatten everything
    // else, so when the peak is over SPIKE_RATIO times the 90th percentile the
    // top is SPIKE_HEADROOM times that percentile and the spike is clipped.
    // At most a tenth of the points can be over it, so a real step up stays
    // inside. Few points, or a percentile of 0 (idle but for the spike), keep
    // the peak: then the spike is all there is to see.
    var SPIKE_RATIO = 4;
    var SPIKE_HEADROOM = 1.5;
    var SPIKE_MIN_POINTS = 8;

    function sparkScale(points, peak) {
        var top = Math.max(peak, 1);
        if (points.length < SPIKE_MIN_POINTS) {
            return top;
        }
        var values = points.map(function (p) { return p[1]; }).sort(function (a, b) { return a - b; });
        var p90 = values[Math.floor(0.9 * (values.length - 1))];
        if (p90 <= 0 || peak <= SPIKE_RATIO * p90) {
            return top;
        }
        return Math.max(SPIKE_HEADROOM * p90, 1);
    }
    // Small values keep decimals (a DPS of 3.4 shouldn't read as 3): two below 10, one below 100.
    var numberFormats = [0, 1, 2].map(function (d) {
        return window.Intl ? new Intl.NumberFormat("en-US", { minimumFractionDigits: d, maximumFractionDigits: d }) : null;
    });

    function formatNumber(v) {
        var a = Math.abs(v);
        var digits = a === 0 || a >= 100 ? 0 : a >= 10 ? 1 : 2;
        var f = numberFormats[digits];
        return f ? f.format(v) : v.toFixed(digits);
    }

    // The player's state (where they are and what they do) under each graph,
    // from the `state` series: each code is activity * 1024 + island * 32 +
    // training, the highest in its step, decoded with the same tables as the
    // bot's recording rule (docs/prometheus/player-state-rules.yml; change them
    // together). Each point covers the step before it.
    var STATE_ACTIVITIES = ["", "Resting", "Sailing", "Arena", "Tower town", "Tower", "Ravebridge",
        "Break", "Gate", "Pirates", "Tower boss"];
    var STATE_ISLANDS = ["", "Home", "Away", "Ironhill", "Kyo", "Heim", "Atria", "Eldara", "Mangrove",
        "Ravebridge", "War", "Tower"];
    var STATE_SKILLS = ["", "Attack", "Defense", "Strength", "Health", "Woodcutting", "Fishing", "Mining",
        "Crafting", "Cooking", "Farming", "Slayer", "Magic", "Ranged", "Sailing", "Healing", "Gathering",
        "Alchemy", "Taming", "Melee", "All"];
    // The strip, under the graph, has few colors: each activity's group, ordered by how much it's
    // worth seeing (a narrow stretch folds into a neighbor of a group as high).
    // 0 is plain work on an island or in the tower (and its towns), which has
    // no color: moving between islands, the tower and its towns, and changing
    // skill, are ticks, shown on the hovered row only. Events (arena,
    // ravebridge, break, gate, pirates, a tower boss) also get a faint band behind the graph.
    var STATE_GROUP_NAMES = ["", "idle", "travel", "event"];
    var STATE_GROUP_OF = [0, 1, 2, 3, 0, 0, 3, 3, 3, 3, 3];
    var STATE_BAND_GROUP = 3;
    // Stretches and ticks closer than this many pixels are merged.
    var STATE_MIN_PX = 2;
    // A graph's width in pixels (measureSpans), for STATE_MIN_PX.
    var sparkPx = 180;

    function stateActivity(code) {
        return code >> 10;
    }

    function stateGroup(code) {
        return STATE_GROUP_OF[stateActivity(code)] || 0;
    }

    function stateIsland(code) {
        return STATE_ISLANDS[(code >> 5) & 31] || "";
    }

    // A tick between two states: plain work on both sides, somewhere else (an
    // island, the tower, a tower town) or on another skill.
    function stateTick(a, b) {
        return stateGroup(a) === 0 && stateGroup(b) === 0 && a !== b;
    }

    // The global multiplier's changes, from the town's `mult` graph (the
    // multiplier in each step, bot/playerseries.py TOWN_MULT): {x, v} of each
    // change between two joined points, `x` (viewBox units) where the step of
    // the new value starts, like a training tick, and `v` the multiplier it
    // changed to. A change within `gap` of the one before is part of it (the
    // multiplier climbs to 100x over a minute as viewers add to it), and
    // changes closer than `minW` are merged; either way `v` is the last value.
    function multTicks(pts, seconds, gap, minW) {
        var kept = [];
        var last = -Infinity;
        var open = null;  // The kept tick of the change going on.
        for (var i = 1; i < pts.length; i++) {
            var prev = pts[i - 1];
            if (pts[i][0] - prev[0] > gap || pts[i][1] === prev[1]) {
                continue;
            }
            var climbing = prev[0] - last <= gap;
            last = prev[0];
            if (climbing) {
                if (open) {
                    open.v = pts[i][1];
                }
                continue;
            }
            open = null;
            var tx = (prev[0] + seconds) / seconds * VIEW_W;
            if (tx <= 0 || tx > VIEW_W) {
                continue;
            }
            if (kept.length && tx - kept[kept.length - 1].x < minW) {
                open = kept[kept.length - 1];
                open.v = pts[i][1];
            } else {
                open = { x: tx, v: pts[i][1] };
                kept.push(open);
            }
        }
        return kept;
    }

    // "100x multiplier" at `t` (seconds before the graph's edge) from the
    // `mult` points over a graph of `seconds`, or "" with none there or no
    // change in the graph (a multiplier that never changes isn't worth a line
    // in the tooltip).
    function multAt(pts, t, seconds, step, gap) {
        if (!multTicks(pts, seconds, gap, 0).length) {
            return "";
        }
        for (var i = 0; i < pts.length; i++) {
            if (pts[i][0] >= t) {
                return pts[i][0] - t <= step ? formatNumber(pts[i][1]) + "x multiplier" : "";
            }
        }
        return "";
    }

    // The strip's stretches ({x0, x1, g}, in viewBox units, by group) and the
    // ticks' x of a graph's `state` points, with stretches and ticks under
    // STATE_MIN_PX merged: a narrow stretch folds into its touching neighbor of
    // the highest group if that's as high as its own, else it's widened (a short
    // gate stays in sight).
    function stateShapes(data) {
        var pts = data.state || [];
        var seconds = data.seconds;
        var x = function (t) { return Math.max(0, Math.min(VIEW_W, (t + seconds) / seconds * VIEW_W)); };
        var segs = [];
        var ticks = [];
        var i;
        for (i = 0; i < pts.length; i++) {
            var t = pts[i][0];
            var prev = i ? pts[i - 1] : null;
            var joined = prev && t - prev[0] <= data.gap;
            var x0 = x(joined ? prev[0] : t - data.step);
            var x1 = x(t);
            if (joined && x0 > 0 && stateTick(prev[1], pts[i][1])) {
                ticks.push(x0);
            }
            if (x1 <= x0) {
                continue;
            }
            var g = stateGroup(pts[i][1]);
            var last = segs[segs.length - 1];
            if (last && last.g === g && x0 - last.x1 < 0.01) {
                last.x1 = x1;
            } else {
                segs.push({ x0: x0, x1: x1, g: g });
            }
        }
        var minW = STATE_MIN_PX * VIEW_W / Math.max(1, sparkPx);
        var merged = true;
        while (merged) {
            merged = false;
            for (i = 0; i < segs.length; i++) {
                var sg = segs[i];
                if (sg.x1 - sg.x0 >= minW) {
                    continue;
                }
                var a = i > 0 && sg.x0 - segs[i - 1].x1 < 0.01 ? segs[i - 1] : null;
                var b = i + 1 < segs.length && segs[i + 1].x0 - sg.x1 < 0.01 ? segs[i + 1] : null;
                var into = a && (!b || a.g >= b.g) ? a : b;
                if (!into || into.g < sg.g) {
                    continue;
                }
                if (into === a) {
                    a.x1 = sg.x1;
                } else {
                    b.x0 = sg.x0;
                }
                segs.splice(i, 1);
                if (a && b && a.g === b.g) {
                    a.x1 = b.x1;
                    segs.splice(i, 1);
                }
                merged = true;
                break;
            }
        }
        segs.forEach(function (sg) {
            if (sg.x1 - sg.x0 < minW) {
                var mid = (sg.x0 + sg.x1) / 2;
                sg.x0 = Math.max(0, mid - minW / 2);
                sg.x1 = Math.min(VIEW_W, mid + minW / 2);
            }
        });
        var kept = [];
        ticks.forEach(function (tx) {
            if (!kept.length || tx - kept[kept.length - 1] >= minW) {
                kept.push(tx);
            }
        });
        return { segs: segs, ticks: kept, mult: multTicks(data.mult || [], seconds, data.gap, minW) };
    }

    // The strip's paths: a fill per group, the events' faint band, and the
    // ticks: the player's (`ticks`) and the multiplier's (`mult`).
    function statePaths(data) {
        var shapes = stateShapes(data);
        var out = { band: "", ticks: "", mult: "" };
        STATE_GROUP_NAMES.forEach(function (name) {
            if (name) {
                out[name] = "";
            }
        });
        var top = (VIEW_H + STATE_GAP).toFixed(1);
        shapes.segs.forEach(function (sg) {
            if (!sg.g) {
                return;
            }
            var x0 = sg.x0.toFixed(1);
            var x1 = sg.x1.toFixed(1);
            out[STATE_GROUP_NAMES[sg.g]] += "M" + x0 + " " + top + "H" + x1 + "V" + VIEW_TOTAL + "H" + x0 + "Z";
            if (sg.g === STATE_BAND_GROUP) {
                out.band += "M" + x0 + " 0H" + x1 + "V" + VIEW_H + "H" + x0 + "Z";
            }
        });
        shapes.ticks.forEach(function (tx) {
            out.ticks += "M" + tx.toFixed(1) + " 0V" + VIEW_H;
        });
        shapes.mult.forEach(function (m) {
            out.mult += "M" + m.x.toFixed(1) + " 0V" + VIEW_H;
        });
        return out;
    }

    // The state at `t` (seconds before the graph's edge) as the tooltip's text, or "".
    function stateAt(data, t) {
        var pts = data.state || [];
        for (var i = 0; i < pts.length; i++) {
            if (pts[i][0] < t) {
                continue;
            }
            var prev = i ? pts[i - 1] : null;
            var from = prev && pts[i][0] - prev[0] <= data.gap ? prev[0] : pts[i][0] - data.step;
            if (t < from) {
                return "";
            }
            var next = "";
            if (stateActivity(pts[i][1]) === 2) {
                for (var j = i + 1; j < pts.length && !next; j++) {
                    if (stateActivity(pts[j][1]) !== 2) {
                        next = stateIsland(pts[j][1]);
                    }
                }
            }
            return stateText(pts[i][1], next);
        }
        return "";
    }

    // "Eldara · Woodcutting", "Gate · Mangrove", "Sailing → Kyo".
    function stateText(code, next) {
        var activity = stateActivity(code);
        if (activity === 2) {
            return "Sailing" + (next ? " → " + next : "");
        }
        var parts = [];
        if (activity) {
            parts.push(STATE_ACTIVITIES[activity] || "");
        }
        var island = stateIsland(code);
        // Not "Tower boss · Tower".
        if (island && !(parts[0] && parts[0].indexOf(island) === 0)) {
            parts.push(island);
        }
        var skill = STATE_SKILLS[code & 31] || "";
        if (skill && stateGroup(code) === 0) {
            parts.push(skill);
        }
        return parts.join(" · ");
    }

    // An empty graph; `drawSpark` draws in it. No <title>: hovering shows the
    // page's own tooltip (see the time line), and aria-label has the text.
    // Behind the lines, the faint band of the player's events; over them, the
    // state strip and the ticks of the player's moves and the multiplier's
    // changes (`statePaths`).
    function sparkline(graph) {
        var svg = document.createElementNS(SVG_NS, "svg");
        svg.setAttribute("viewBox", "0 0 " + VIEW_W + " " + VIEW_TOTAL);
        svg.setAttribute("preserveAspectRatio", "none");
        svg.setAttribute("class", "pl-spark pl-spark-" + graph.kind);
        svg.setAttribute("role", "img");
        var band = document.createElementNS(SVG_NS, "path");
        band.setAttribute("class", "pl-st-band");
        svg.appendChild(band);
        var base = document.createElementNS(SVG_NS, "line");
        base.setAttribute("class", "pl-spark-base");
        base.setAttribute("x1", "0");
        base.setAttribute("x2", String(VIEW_W));
        base.setAttribute("y1", String(VIEW_H - 1));
        base.setAttribute("y2", String(VIEW_H - 1));
        svg.appendChild(base);
        // After the lines: caps over the clipped stretches of a spiky graph.
        var caps = document.createElementNS(SVG_NS, "path");
        caps.setAttribute("class", "pl-spark-clip");
        svg.appendChild(caps);
        svg.plCaps = caps;
        svg.plRuns = [];  // [area, line] of each run of points, before the caps.
        svg.plState = { band: band };
        STATE_GROUP_NAMES.concat(["ticks", "mult"]).forEach(function (name) {
            if (!name) {
                return;
            }
            var path = document.createElementNS(SVG_NS, "path");
            path.setAttribute("class", name === "ticks" ? "pl-st-tick"
                : name === "mult" ? "pl-st-tick pl-st-mult" : "pl-st pl-st-" + name);
            svg.appendChild(path);
            svg.plState[name] = path;
        });
        return svg;
    }

    // Draws `data` in a graph from `sparkline`, touching it only where it
    // changed: its title and label, and an area and line per run of points.
    function drawSpark(svg, data, graph) {
        var points = data.points;
        var seconds = data.seconds;
        var peak = 0;
        points.forEach(function (p) { peak = Math.max(peak, p[1]); });
        // What the graph's bottom stands for: 0, or for a `fromMin` graph one
        // under its lowest point, with its top one over the peak, so a flat line
        // sits in the middle and every step up shows.
        var floor = 0;
        var scale;
        if (graph.fromMin && points.length) {
            var lowest = Infinity;
            points.forEach(function (p) { lowest = Math.min(lowest, p[1]); });
            floor = lowest - 1;
            scale = peak + 1 - floor;
        } else {
            scale = sparkScale(points, peak);
        }
        // For the tooltip: what's drawn, in the graph's own time.
        svg.plSpark = { points: points, seconds: seconds, gap: data.gap, end: data.end, floor: floor,
            peak: peak, scale: scale, unit: graph.unit, state: data.state || [], mult: data.mult || [],
            step: data.step || LIVE_STEP };
        var latest = points.length ? points[points.length - 1][1] : 0;
        var label = points.length
            ? "Now " + formatNumber(latest) + " " + graph.unit + ", peak " + formatNumber(peak)
                + " (" + rangeOf(seconds).label + ")"
            : "No data";
        var lines = [];
        var clips = [];  // [left, right] of each stretch of clipped points.
        if (points.length && peak > 0) {
            var x = function (p) {
                return Math.max(0, Math.min(VIEW_W, (p[0] + seconds) / seconds * VIEW_W));
            };
            var y = function (p) { return sparkY(p[1] - floor, scale); };
            // Runs of points without gaps.
            var run = [];
            points.forEach(function (p, i) {
                if (i && p[0] - points[i - 1][0] > data.gap) {
                    lines.push(run);
                    run = [];
                }
                run.push(p);
            });
            lines.push(run);
            // A cap on each clipped stretch, so it reads as "goes higher".
            lines.forEach(function (r) {
                var from = null;
                r.forEach(function (p, i) {
                    if (p[1] - floor > scale) {
                        if (from === null) {
                            from = x(p);
                        }
                        if (i === r.length - 1 || !(r[i + 1][1] - floor > scale)) {
                            clips.push([from - 6, x(p) + 6]);
                            from = null;
                        }
                    }
                });
            });
            lines = lines.map(function (r) {
                if (r.length === 1) {
                    // A lone point: a short tick so it shows.
                    var px = x(r[0]);
                    var py = y(r[0]).toFixed(1);
                    return [(px - 3).toFixed(1) + "," + py, (px + 3).toFixed(1) + "," + py];
                }
                return r.map(function (p) { return x(p).toFixed(1) + "," + y(p).toFixed(1); });
            });
        }
        var clipPath = clips.map(function (c) {
            var top = sparkY(scale, scale).toFixed(1);
            return "M" + Math.max(0, c[0]).toFixed(1) + " " + top + "H" + Math.min(VIEW_W, c[1]).toFixed(1);
        }).join("");
        var st = statePaths(svg.plSpark);
        var sig = label + "\n" + lines.map(function (l) { return l.join(" "); }).join("\n") + "\n" + clipPath
            + "\n" + Object.keys(st).map(function (k) { return st[k]; }).join("\n");
        if (svg.plSig === sig) {
            return;
        }
        svg.plSig = sig;
        svg.setAttribute("aria-label", label);
        // After the base line: an area and a line per run, then the clip caps.
        var runs = svg.plRuns;
        var caps = svg.plCaps;
        lines.forEach(function (line, i) {
            var run = runs[i];
            if (!run) {
                var madeArea = document.createElementNS(SVG_NS, "polygon");
                madeArea.setAttribute("class", "pl-spark-area");
                svg.insertBefore(madeArea, caps);
                var madeLine = document.createElementNS(SVG_NS, "polyline");
                madeLine.setAttribute("class", "pl-spark-line");
                svg.insertBefore(madeLine, caps);
                run = runs[i] = [madeArea, madeLine];
            }
            var area = run[0];
            var stroke = run[1];
            var first = line[0].split(",")[0];
            var last = line[line.length - 1].split(",")[0];
            area.setAttribute("points", first + "," + VIEW_H + " " + line.join(" ") + " " + last + "," + VIEW_H);
            stroke.setAttribute("points", line.join(" "));
        });
        while (runs.length > lines.length) {
            var gone = runs.pop();
            svg.removeChild(gone[0]);
            svg.removeChild(gone[1]);
        }
        setPath(caps, clipPath);
        Object.keys(st).forEach(function (k) {
            if (svg.plState[k]) {
                setPath(svg.plState[k], st[k]);
            }
        });
    }

    // A path's `d`, or none (it draws nothing).
    function setPath(path, d) {
        if (d) {
            if (path.getAttribute("d") !== d) {
                path.setAttribute("d", d);
            }
        } else if (path.hasAttribute("d")) {
            path.removeAttribute("d");
        }
    }

    // A flat pushpin in the text color (the shape of Lucide's "pin", ISC license).
    // Outlined when unpinned, filled when pinned (see players.css).
    var SVG_NS = "http://www.w3.org/2000/svg";

    function pinIcon() {
        var svg = document.createElementNS(SVG_NS, "svg");
        svg.setAttribute("viewBox", "0 0 24 24");
        svg.setAttribute("aria-hidden", "true");
        svg.setAttribute("class", "pl-pin-icon");
        var line = document.createElementNS(SVG_NS, "path");
        line.setAttribute("d", "M12 17v5");
        var head = document.createElementNS(SVG_NS, "path");
        head.setAttribute("class", "pl-pin-head");
        head.setAttribute("d", "M5 17h14v-1.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V6h1a2 2 0 0 0 0-4H8"
            + "a2 2 0 0 0 0 4h1v4.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24Z");
        svg.appendChild(line);
        svg.appendChild(head);
        return svg;
    }

    function pinCell(name) {
        var td = el("td", "pl-pin");
        var pinned = isPinned(name);
        var btn = el("button", "button");
        btn.appendChild(pinIcon());
        btn.type = "button";
        btn.setAttribute("aria-pressed", pinned ? "true" : "false");
        btn.title = pinned ? "Unpin " + name : "Pin " + name + " to top";
        btn.setAttribute("aria-label", btn.title);
        btn.addEventListener("click", function () { togglePin(name); });
        td.appendChild(btn);
        return td;
    }

    // The table. The A, pin and USER NAME columns are a table of their own
    // beside the one that scrolls sideways (a sticky column shook while
    // scrolling), and the header row of each is in a strip that sticks to the
    // top of the window (sticky cells can't: the scrolling box would hold them).
    // `dom` keeps what a live update changes in place: each player's row
    // (`rows`, by lowercased name), the header cells, and `struct`, what the
    // table was built for (columns, groups, and which rows in what order).
    var FIXED_CELLS = 3;
    var dom = null;
    var scrollEl = null;
    var headScrollEl = null;
    var hoverIndex = null;
    var hoverName = null;
    var hoverPair = null;
    // The scrolling box's scrollLeft, kept by its scroll listener.
    var scrollLeftNow = 0;

    // What the table shows apart from the values: when it's the same, an update
    // changes the cells in place.
    function structureKey(lay, cols) {
        var parts = [cols.map(function (c) { return c.id; }).join(","), view.group, view.noA ? "noA" : "A"];
        parts.push(lay.pinned.map(function (p) { return p.name + (p.row ? "" : "!"); }).join(","));
        lay.groups.forEach(function (g) {
            parts.push(g.name + ":" + g.rows.map(function (r) { return lower(r.name); }).join(","));
        });
        return parts.join("|");
    }

    // Each shown row's data, in the table's order.
    function eachShown(lay, fn) {
        lay.pinned.forEach(function (pin) {
            if (pin.row) {
                fn(pin.row);
            }
        });
        lay.groups.forEach(function (g) { g.rows.forEach(fn); });
    }

    function buildTable(lay, cols, key) {
        var left = scrollEl ? scrollEl.scrollLeft : 0;
        var r = graphRange();
        // `byIndex`: each row's two halves by data-i. `spans`: each graph
        // column's left and width in the scrolling box (measureSpans). `lines`:
        // each graph column's time line. `lineFrac`: where the lines were drawn.
        var d = { struct: key, rows: {}, heads: {}, widths: {}, byIndex: {}, spans: {}, lines: {},
            lineFrac: null };
        var index = 0;
        // A hidden A column keeps its cells (display: none), out of the column count.
        var fixedTable = el("table", "pl-table pl-fixed-table" + (view.noA ? " pl-no-a" : ""));
        var fixedCount = FIXED_CELLS - (view.noA ? 1 : 0);
        var table = el("table", "pl-table");
        table.id = "pl-table";

        function pair(tag, className) {
            var f = el(tag, className || "");
            var s = el(tag, className || "");
            fixedTable.appendChild(f);
            table.appendChild(s);
            return [f, s];
        }

        // Adds a row to each table; `cells(i)` makes the i-th cell (A, pin, then cols).
        function addRow(bodies, className, name, cells) {
            var f = el("tr", className || "");
            var s = el("tr", className || "");
            var i = String(index++);
            f.setAttribute("data-i", i);
            s.setAttribute("data-i", i);
            f.setAttribute("data-name", name);
            s.setAttribute("data-name", name);
            for (var k = 0; k < cols.length + 2; k++) {
                (k < FIXED_CELLS ? f : s).appendChild(cells(k));
            }
            if (cols.length + 2 <= FIXED_CELLS) {
                s.appendChild(el("td"));
            }
            bodies[0].appendChild(f);
            bodies[1].appendChild(s);
            d.byIndex[i] = [f, s];
            return { f: f, s: s, i: i };
        }

        function dataRow(bodies, row, className) {
            var rec = { cells: {}, graphs: {}, a: null };
            var cellsOf = row.cells || {};
            var made = addRow(bodies, className, lower(row.name), function (k) {
                if (k === 0) {
                    rec.a = el("td", "pl-a", row.action || "");
                    if (row.notes) {
                        rec.a.title = row.notes;
                    }
                    return rec.a;
                }
                if (k === 1) {
                    return pinCell(row.name);
                }
                var col = cols[k - 2];
                var graph = GRAPHS[col.id];
                var td;
                if (graph) {
                    td = el("td", "pl-graph");
                    var svg = sparkline(graph);
                    drawSpark(svg, graphData(row, graph, r), graph);
                    var box = el("span", "pl-spark-box");
                    box.appendChild(svg);
                    td.appendChild(box);
                    rec.graphs[col.id] = svg;
                } else {
                    var text = cellsOf[col.id] || "";
                    td = el("td", (col.right ? "pl-r" : "") + (col.id === "name" ? " pl-name" : ""), text);
                    rec.cells[col.id] = td;
                    d.widths[col.id] = Math.max(d.widths[col.id] || 0, text.length);
                }
                td.setAttribute("data-col", col.id);
                return td;
            });
            rec.f = made.f;
            rec.s = made.s;
            rec.i = made.i;
            d.rows[lower(row.name)] = rec;
        }

        function goneRow(bodies, name) {
            addRow(bodies, "pl-pinned pl-gone", name, function (k) {
                if (k === 0) {
                    return el("td", "pl-a");
                }
                if (k === 1) {
                    return pinCell(name);
                }
                var i = k - 2;
                return el("td", cols[i].id === "name" ? "pl-name" : "", i === 0 ? name : i === 1 ? "not in town" : "");
            });
        }

        var heads = pair("thead");
        var hf = el("tr");
        var hs = el("tr");
        var a = el("th", "pl-a", "A");
        a.title = "x: not earning EXP, *: should sail, -: skill maxed";
        hf.appendChild(a);
        var p = el("th", "pl-pin");
        p.title = "Pinned players stay at the top (saved in this browser only)";
        hf.appendChild(p);
        cols.forEach(function (col, k) {
            (k + 2 < FIXED_CELLS ? hf : hs).appendChild(headerCell(col, d.heads));
        });
        if (cols.length + 2 <= FIXED_CELLS) {
            hs.appendChild(el("th"));
        }
        heads[0].appendChild(hf);
        heads[1].appendChild(hs);

        if (lay.pinned.length) {
            var pinBodies = pair("tbody", "pl-pins");
            lay.pinned.forEach(function (pin) {
                if (pin.row) {
                    dataRow(pinBodies, pin.row, "pl-pinned");
                } else {
                    goneRow(pinBodies, pin.name);
                }
            });
        }
        lay.groups.forEach(function (g) {
            var bodies = pair("tbody");
            if (g.name) {
                // The label sits on the fixed side and runs across the other.
                var f = el("tr", "pl-group");
                var label = el("td");
                label.colSpan = fixedCount;
                label.appendChild(el("div", "pl-group-label", g.name + " (" + g.rows.length + ")"));
                f.appendChild(label);
                var s = el("tr", "pl-group");
                var rest = el("td");
                rest.colSpan = Math.max(1, cols.length + 2 - FIXED_CELLS);
                s.appendChild(rest);
                bodies[0].appendChild(f);
                bodies[1].appendChild(s);
            }
            g.rows.forEach(function (row) { dataRow(bodies, row); });
        });

        // Mounted once; then one pass reads every size, and one writes them.
        var fixed = el("div", "pl-fixed");
        fixed.appendChild(fixedTable);
        var scroll = el("div", "pl-scroll");
        scroll.appendChild(table);
        // The time line: one per graph column over the whole table (every
        // graph in a column has the same left and width), and the dot.
        cols.forEach(function (col) {
            if (GRAPHS[col.id]) {
                var line = el("div", "pl-cursor-line");
                line.hidden = true;
                scroll.appendChild(line);
                d.lines[col.id] = line;
            }
        });
        if (dotEl) {
            dotEl.hidden = true;
            scroll.appendChild(dotEl);
        }
        var fixedHead = el("div", "pl-fixed");
        var scrollHead = el("div", "pl-scroll-head");
        var bar = el("div", "pl-headbar");
        bar.appendChild(fixedHead);
        bar.appendChild(scrollHead);
        var rows = el("div", "pl-rows");
        rows.appendChild(fixed);
        rows.appendChild(scroll);
        wrapEl.textContent = "";
        wrapEl.classList.add("pl-split");
        wrapEl.appendChild(bar);
        wrapEl.appendChild(rows);

        var fr = fixedTable.rows;
        var sr = table.rows;
        var n = Math.min(fr.length, sr.length);
        var heights = [];
        for (var i = 0; i < n; i++) {
            heights.push(Math.max(fr[i].getBoundingClientRect().height, sr[i].getBoundingClientRect().height));
        }
        var widthsOf = function (t) {
            return Array.prototype.filter.call(t.tHead.rows[0].cells, function (c) {
                return !(view.noA && c.classList.contains("pl-a"));
            }).map(function (c) {
                return c.getBoundingClientRect().width;
            });
        };
        var fixedWidths = widthsOf(fixedTable);
        var scrollWidths = widthsOf(table);

        for (i = 0; i < n; i++) {
            fr[i].style.height = heights[i] + "px";
            sr[i].style.height = heights[i] + "px";
        }
        fixedHead.appendChild(detachHead(fixedTable, fixedWidths));
        scrollHead.appendChild(detachHead(table, scrollWidths));

        dom = d;
        scrollEl = scroll;
        headScrollEl = scrollHead;
        if (left) {
            scroll.scrollLeft = left;
            scrollHead.scrollLeft = scroll.scrollLeft;
        }
        scrollLeftNow = scroll.scrollLeft;
        measureSpans();
        scroll.addEventListener("scroll", function () {
            scrollLeftNow = scroll.scrollLeft;
            scrollHead.scrollLeft = scrollLeftNow;
        }, { passive: true });
        // The strip doesn't scroll by itself; sideways wheels on it scroll the table.
        scrollHead.addEventListener("wheel", function (e) {
            if (e.deltaX) {
                scroll.scrollLeft += e.deltaX;
            }
        }, { passive: true });
        hoverIndex = null;
        hoverPair = null;
        if (drawn) {
            drawn.svg = null;  // The dot moved to the new table: draw it again.
        }
        var hovered = hoverName && d.rows[hoverName];
        if (hovered) {
            setHover(hovered.i, hoverName);
        }
    }

    // Fixes a table's columns at `widths` (the widths they had with the header
    // row in it) and moves the header row to a table of its own, at the same widths.
    function detachHead(table, widths) {
        var total = widths.reduce(function (x, y) { return x + y; }, 0);
        var headTable = el("table", table.className + " pl-head-table");
        [headTable, table].forEach(function (t) {
            var group = el("colgroup");
            widths.forEach(function (w) {
                var col = el("col");
                col.style.width = w + "px";
                group.appendChild(col);
            });
            t.insertBefore(group, t.firstChild);
            t.style.tableLayout = "fixed";
            t.style.width = total + "px";
        });
        headTable.appendChild(table.tHead);
        return headTable;
    }

    // A live update in place: the header's titles, each shown row's values and
    // graphs. False when a value no longer fits its column (the table is built again).
    function updateTable(lay, cols) {
        updateHeads(cols);
        var r = graphRange();
        var fits = true;
        eachShown(lay, function (row) {
            var rec = dom.rows[lower(row.name)];
            if (!rec) {
                return;
            }
            var action = row.action || "";
            if (rec.a.textContent !== action) {
                rec.a.textContent = action;
            }
            var notes = row.notes || "";
            if (rec.a.title !== notes) {
                rec.a.title = notes;
            }
            var cells = row.cells || {};
            cols.forEach(function (col) {
                var graph = GRAPHS[col.id];
                if (graph) {
                    var svg = rec.graphs[col.id];
                    if (svg) {
                        drawSpark(svg, graphData(row, graph, r), graph);
                    }
                    return;
                }
                var td = rec.cells[col.id];
                var text = cells[col.id] || "";
                if (td && td.textContent !== text) {
                    td.textContent = text;
                    // The font is monospaced: longer than any when the widths were set is too wide.
                    if (text.length > (dom.widths[col.id] || 0)) {
                        fits = false;
                    }
                }
            });
        });
        return fits;
    }

    // The row under the pointer, both halves.
    function setHover(index, name) {
        if (index === hoverIndex) {
            return;
        }
        if (hoverPair) {
            hoverPair[0].classList.remove("pl-hover");
            hoverPair[1].classList.remove("pl-hover");
        }
        hoverIndex = index;
        hoverName = index === null ? null : name || null;
        hoverPair = index !== null && dom ? dom.byIndex[index] || null : null;
        if (hoverPair) {
            hoverPair[0].classList.add("pl-hover");
            hoverPair[1].classList.add("pl-hover");
        }
    }

    // The sticky header sits below the fixed top bar. Its height is kept for
    // the tooltip, which stays below it (the bar slides away when .hidden).
    var topBar = document.querySelector(".top-bar");
    var barHeight = 0;
    var viewWidth = window.innerWidth;
    function measureTopBar() {
        if (topBar) {
            barHeight = topBar.offsetHeight;
            document.documentElement.style.setProperty("--pl-bar", barHeight + "px");
        }
    }
    measureTopBar();

    wrapEl.addEventListener("mouseover", function (e) {
        var tr = e.target.closest ? e.target.closest("tr[data-i]") : null;
        setHover(tr ? tr.getAttribute("data-i") : null, tr ? tr.getAttribute("data-name") : null);
    });
    wrapEl.addEventListener("mouseleave", function () { setHover(null); });

    // The time line: hovering a graph (or tapping one) draws a faint line at
    // that moment in every graph, and a tooltip with the hovered graph's value.
    // Every graph spans the same range and every graph in a column has the same
    // left and width, so one line per graph column over the whole table
    // (dom.lines, in the scrolling box) is that moment in all of its graphs;
    // moving it is a transform, which the browser does without layout or paint.
    // `cursor` names the graph by row and column, so a redraw or a rebuild
    // finds it again. Pointer events only note where the pointer is
    // (`pointerAt`); the next frame works out the rest.
    var cursor = null;
    var cursorFrame = 0;
    var cursorFull = false;
    var pointerAt = null;
    var layoutGen = 0;
    var tipEl = el("div", "pl-spark-tip");
    tipEl.hidden = true;
    tipEl.setAttribute("aria-hidden", "true");
    var tipName = el("span", "pl-tip-name");
    var tipValue = el("span", "pl-tip-value");
    var tipState = el("span", "pl-tip-state");
    var tipTime = el("span", "muted");
    tipEl.appendChild(tipName);
    tipEl.appendChild(tipValue);
    tipEl.appendChild(tipState);
    tipEl.appendChild(tipTime);
    document.body.appendChild(tipEl);
    var dotEl = el("span", "pl-spark-dot");
    dotEl.hidden = true;
    if (scrollEl) {
        scrollEl.appendChild(dotEl);  // A table built before this part of the script ran.
    }
    // What was drawn last, so a frame changes only what moved: the graph and
    // point the dot is at, the tooltip's size, where the tooltip is, and the
    // last formatted clock.
    var drawn = { svg: null, p: null, gen: -1, tipW: 0, tipH: 0, tipX: null, tipY: null,
        clockSec: null, clock: "" };
    var clockFormat = window.Intl ? new Intl.DateTimeFormat(undefined,
        { hour: "2-digit", minute: "2-digit", second: "2-digit" }) : null;
    var dayFormat = window.Intl ? new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric" }) : null;

    // Each graph column's left (in the scrolling box's content) and width,
    // from the first row: they're the same in every row (detachHead fixes them).
    function measureSpans() {
        if (!dom || !scrollEl) {
            return;
        }
        layoutGen = (layoutGen || 0) + 1;  // Also from a build before the cursor part ran.
        dom.spans = {};
        dom.lineFrac = null;
        var origin = scrollEl.getBoundingClientRect().left - scrollEl.scrollLeft;
        for (var name in dom.rows) {
            var graphs = dom.rows[name].graphs;
            var any = false;
            for (var col in graphs) {
                var r = graphs[col].getBoundingClientRect();
                dom.spans[col] = { left: r.left - origin, width: r.width };
                if (r.width > 0) {
                    sparkPx = r.width;
                }
                any = true;
            }
            if (any) {
                return;
            }
        }
    }

    // A row's graphs' top and height in the scrolling box, measured the first
    // time a cursor is on that row after a build or a resize.
    function rowSpan(rec, svg, boxTop) {
        if (rec.spanGen !== layoutGen) {
            var r = svg.getBoundingClientRect();
            rec.spanTop = r.top - boxTop;
            rec.spanH = r.height;
            rec.spanGen = layoutGen;
        }
        return rec;
    }

    // The graph at a pointer: its row's name, its column, and where across it.
    function cursorAt(at, box) {
        var target = at.target;
        var spark = target && target.closest ? target.closest(".pl-spark-box") : null;
        var td = spark && spark.closest("td[data-col]");
        var tr = spark && spark.closest("tr[data-name]");
        if (!td || !tr || !scrollEl || !scrollEl.contains(spark)) {
            return null;
        }
        var col = td.getAttribute("data-col");
        var span = dom && dom.spans[col];
        if (!span || !span.width) {
            return null;
        }
        var left = box.left - scrollLeftNow + span.left;
        return {
            name: tr.getAttribute("data-name"),
            col: col,
            frac: Math.max(0, Math.min(1, (at.x - left) / span.width)),
        };
    }

    // Draws the cursor on the next frame; `full` works out its point and text
    // again, otherwise (a scroll) only the tooltip moves.
    function requestCursor(full) {
        if (full) {
            cursorFull = true;
        }
        if (!cursorFrame) {
            cursorFrame = requestAnimationFrame(function () {
                cursorFrame = 0;
                var full = cursorFull;
                cursorFull = false;
                showCursor(!full);
            });
        }
    }

    // A pointer at `x` over `target` (null: it left), by touch or not.
    function pointTo(target, x, touch) {
        pointerAt = { target: target, x: x, touch: touch };
        requestCursor(true);
    }

    // Sets the cursor and draws it on the next frame.
    function setCursor(next, touch) {
        pointerAt = null;
        cursor = next ? { name: next.name, col: next.col, frac: next.frac, touch: !!touch } : null;
        requestCursor(true);
    }

    // The drawn point at time `t` (seconds before the right edge), or null in a gap.
    function sparkPointAt(data, t) {
        var pts = data.points;
        var lo = 0;
        var hi = pts.length;
        while (lo < hi) {
            var mid = (lo + hi) >> 1;
            if (pts[mid][0] < t) {
                lo = mid + 1;
            } else {
                hi = mid;
            }
        }
        var prev = pts[lo - 1];
        var next = pts[lo];
        if (prev && next && next[0] - prev[0] <= data.gap) {
            return t - prev[0] <= next[0] - t ? prev : next;
        }
        var near = null;
        [prev, next].forEach(function (p) {
            if (p && Math.abs(p[0] - t) <= data.gap / 2
                    && (!near || Math.abs(p[0] - t) < Math.abs(near[0] - t))) {
                near = p;
            }
        });
        return near;
    }

    // A moment's clock time, with the day when it isn't today. The last one
    // is kept: moving within a second formats nothing.
    function formatClock(unix) {
        var sec = Math.floor(unix);
        if (sec === drawn.clockSec) {
            return drawn.clock;
        }
        var d = new Date(sec * 1000);
        var clock = clockFormat ? clockFormat.format(d) : d.toLocaleTimeString();
        if (d.toDateString() !== new Date().toDateString()) {
            clock = (dayFormat ? dayFormat.format(d) : d.toDateString()) + " " + clock;
        }
        drawn.clockSec = sec;
        drawn.clock = clock;
        return clock;
    }

    function setText(node, text) {
        if (node.textContent !== text) {
            node.textContent = text;
            return true;
        }
        return false;
    }

    function setHidden(node, hidden) {
        if (node.hidden !== hidden) {
            node.hidden = hidden;
        }
    }

    function translate(node, x, y) {
        node.style.transform = "translate3d(" + x.toFixed(1) + "px," + y.toFixed(1) + "px,0)";
    }

    function hideLines() {
        if (dom) {
            for (var col in dom.lines) {
                setHidden(dom.lines[col], true);
            }
            dom.lineFrac = null;
        }
    }

    function hideCursor() {
        hideLines();
        setHidden(tipEl, true);
        setHidden(dotEl, true);
        drawn.svg = null;
        drawn.p = null;
        townLinesFromPlayers(null);
    }

    // The players' cursor's moment (unix seconds; null: none) as the line on
    // each town graph whose range has it. The town's own cursor wins.
    var playerWhen = null;
    function townLinesFromPlayers(when) {
        playerWhen = when;
        if (townPointer || !townCards || !townCards.length) {
            return;
        }
        // Every width read first, then every line moved.
        var xs = townCards.map(function (rec) {
            var d = rec.data;
            var frac = d && d.seconds && when !== null ? (when - d.end + d.seconds) / d.seconds : -1;
            return frac >= 0 && frac <= 1 ? frac * rec.svg.getBoundingClientRect().width : null;
        });
        townCards.forEach(function (rec, i) {
            setHidden(rec.cursor, xs[i] === null);
            if (xs[i] !== null) {
                rec.cursor.style.transform = "translateX(" + xs[i].toFixed(1) + "px)";
            }
        });
    }

    // Draws the cursor where `cursor` (or a pointer noted since) says, or hides
    // it. Reads the layout first, then writes; only a tooltip whose text changed
    // is measured after. `moveOnly`: the page scrolled, so only the tooltip moves.
    function showCursor(moveOnly) {
        if (!tipEl) {
            return;  // A render before this part of the script has run.
        }
        if (!cursor && !pointerAt) {
            hideCursor();
            return;
        }
        var box = scrollEl && dom ? scrollEl.getBoundingClientRect() : null;
        if (pointerAt) {
            var at = pointerAt;
            pointerAt = null;
            var next = box && cursorAt(at, box);
            if (next) {
                cursor = { name: next.name, col: next.col, frac: next.frac, touch: at.touch };
            } else if (at.touch || (cursor && !cursor.touch)) {
                cursor = null;  // A tap elsewhere, or a mouse off the graphs (not off a tapped one).
            }
            moveOnly = false;
        }
        var rec = cursor && box ? dom.rows[cursor.name] : null;
        var svg = rec && rec.graphs[cursor.col];
        var data = svg && svg.plSpark;
        var span = data && dom.spans[cursor.col];
        if (!span || !span.width) {
            cursor = null;
            hideCursor();
            return;
        }
        rowSpan(rec, svg, box.top);
        // The graph in the window.
        var gLeft = box.left - scrollLeftNow + span.left;
        var gTop = box.top + rec.spanTop;
        var gBottom = gTop + rec.spanH;

        var resized = false;
        if (!moveOnly || drawn.svg !== svg) {
            if (dom.lineFrac !== cursor.frac) {
                dom.lineFrac = cursor.frac;
                for (var col in dom.lines) {
                    var s = dom.spans[col];
                    var line = dom.lines[col];
                    if (s) {
                        translate(line, s.left + cursor.frac * s.width - 0.5, 0);
                        setHidden(line, false);
                    } else {
                        setHidden(line, true);
                    }
                }
            }

            var t = cursor.frac * data.seconds - data.seconds;
            var p = sparkPointAt(data, t);
            if (p !== drawn.p || svg !== drawn.svg || drawn.gen !== layoutGen) {
                drawn.p = p;
                drawn.svg = svg;
                drawn.gen = layoutGen;
                if (p) {
                    var x = Math.max(0, Math.min(1, (p[0] + data.seconds) / data.seconds));
                    var y = sparkY(p[1] - (data.floor || 0), data.scale) / VIEW_TOTAL;
                    translate(dotEl, span.left + x * span.width, rec.spanTop + y * rec.spanH);
                }
                setHidden(dotEl, !p);
            }

            var when = data.end + t;
            townLinesFromPlayers(when);
            var ago = Math.max(0, Date.now() / 1000 - when);
            resized = setText(tipName, cursor.name) || resized;
            resized = setText(tipValue, p ? formatNumber(p[1]) + " " + data.unit : "no data") || resized;
            var valueClass = p ? "pl-tip-value" : "pl-tip-value muted";
            if (tipValue.className !== valueClass) {
                tipValue.className = valueClass;
            }
            resized = setText(tipState, [stateAt(data, t), multAt(data.mult, t, data.seconds, data.step, data.gap)]
                .filter(Boolean).join(" · ")) || resized;
            resized = setText(tipTime, formatClock(when) + " (" + formatAge(ago) + " ago)") || resized;
        }

        // Hidden while its graph is scrolled out of sight.
        var tipX = gLeft + cursor.frac * span.width;
        var bar = topBar && !topBar.classList.contains("hidden") ? barHeight : 0;
        var gone = tipX < box.left || tipX > box.right || gBottom < bar || gTop > window.innerHeight;
        if (gone) {
            setHidden(tipEl, true);
            return;
        }
        if (tipEl.hidden) {
            tipEl.hidden = false;
            resized = true;
        }
        if (resized) {
            drawn.tipW = tipEl.offsetWidth;
            drawn.tipH = tipEl.offsetHeight;
        }
        // Above the graph at the line, inside the window; below it if there's no room.
        var w = drawn.tipW;
        var h = drawn.tipH;
        var left = Math.round(Math.max(8, Math.min(viewWidth - w - 8, tipX - w / 2)));
        var top = gTop - h - 6;
        if (top < bar + 4) {
            top = gBottom + 6;
        }
        top = Math.round(top);
        if (left !== drawn.tipX || top !== drawn.tipY || resized) {
            drawn.tipX = left;
            drawn.tipY = top;
            translate(tipEl, left, top);
        }
    }

    // Mouse and pen: hover. Touch: a tap on a graph, until a tap elsewhere.
    wrapEl.addEventListener("pointermove", function (e) {
        // Nothing to do off the graphs with no cursor up.
        if (e.pointerType !== "touch"
                && (cursor || pointerAt || (e.target.closest && e.target.closest(".pl-spark-box")))) {
            pointTo(e.target, e.clientX, false);
        }
    });
    wrapEl.addEventListener("pointerleave", function (e) {
        if (e.pointerType === "touch") {
            return;
        }
        if (cursor && !cursor.touch) {
            setCursor(null);
        } else if (pointerAt && !pointerAt.touch) {
            pointerAt = null;
        }
    });
    var tap = null;
    document.addEventListener("pointerdown", function (e) {
        if (e.pointerType === "touch") {
            tap = { x: e.clientX, y: e.clientY, id: e.pointerId };
        }
    }, true);
    document.addEventListener("pointerup", function (e) {
        if (e.pointerType !== "touch" || !tap || tap.id !== e.pointerId) {
            return;
        }
        var moved = Math.abs(e.clientX - tap.x) + Math.abs(e.clientY - tap.y);
        tap = null;
        if (moved > 10) {
            return;  // A scroll, not a tap.
        }
        if (cursor || (e.target.closest && e.target.closest(".pl-spark-box"))) {
            pointTo(e.target, e.clientX, true);
        }
    }, true);
    // Scrolling moves the graph under the fixed tooltip (the lines and the
    // dot scroll with the table).
    window.addEventListener("scroll", function () {
        if (cursor) {
            requestCursor(false);
        }
    }, { capture: true, passive: true });
    window.addEventListener("resize", function () {
        measureTopBar();
        viewWidth = window.innerWidth;
        measureSpans();
        if (cursor) {
            requestCursor(true);
        }
    });
    if (document.fonts && document.fonts.ready) {
        document.fonts.ready.then(function () {
            if (dom) {
                render(true);  // Builds the table again, which measures the columns again.
            }
        });
    }

    // The town's graphs, at the bottom of the page: its players, its EXP/hour,
    // where its players are and its EXP by skill, each over the chosen range
    // with the town's events (`events`, codes from the bot's
    // playerseries.TOWN_EVENTS: keep them the same) on a strip below. The EXP
    // graphs (`mult`) have a line at each change of the global multiplier.
    var TOWN_EVENTS = ["", "Ravebridge", "Pirates", "Tower boss", "Raid", "Break", "Dungeon", "Gate"];
    var TOWN_EVENT_CLASSES = ["", "ravebridge", "pirates", "towerboss", "raid", "break", "dungeon", "gate"];
    var TOWN_ISLANDS = ["Home", "Away", "Ironhill", "Kyo", "Heim", "Atria", "Eldara", "Mangrove",
        "Ravebridge", "War", "Tower", "Sailing", "Elsewhere"];
    // The skills by family: each family is one hue (players.css .pl-tl-*), its
    // skills steps of it, so 18 layers stay readable.
    var TOWN_SKILL_FAMILIES = [
        ["melee", ["attack", "defense", "strength", "health"]],
        ["magic", ["magic", "ranged", "healing"]],
        ["gather", ["woodcutting", "fishing", "mining", "farming", "gathering"]],
        ["make", ["crafting", "cooking", "alchemy"]],
        ["other", ["slayer", "sailing", "taming"]],
    ];
    var TOWN_VIEW_H = 100;
    var TOWN_STRIP_GAP = 8;
    var TOWN_STRIP_H = 8;
    var TOWN_VIEW_TOTAL = TOWN_VIEW_H + TOWN_STRIP_GAP + TOWN_STRIP_H;
    // The multiplier's lines closer than this (viewBox units) are merged.
    var TOWN_MULT_MIN = 2;
    // The multiplier's values closer than this many pixels: only the first is shown.
    var TOWN_MULT_LABEL_PX = 36;

    // Town numbers run to billions: compact from 100,000 up (1.07B).
    var compactFormat = window.Intl ? new Intl.NumberFormat("en-US",
        { notation: "compact", maximumFractionDigits: 2 }) : null;

    function formatTown(v) {
        return compactFormat && Math.abs(v) >= 100000 ? compactFormat.format(v) : formatNumber(v);
    }

    function capital(s) {
        return s.charAt(0).toUpperCase() + s.slice(1);
    }

    // Each card's layers: [series name, label, class], bottom first.
    var TOWN_CARDS = [
        { id: "players", title: "Players", unit: "players", layers: [["players", "Players", "pl-tl-one pl-tl-players"]] },
        { id: "exp", title: "Town EXP", unit: "exp/h", spiky: true, mult: true, layers: [["exp", "EXP/h", "pl-tl-one pl-tl-exp"]] },
        { id: "places", title: "Where players are", unit: "players", stacked: true,
            layers: TOWN_ISLANDS.map(function (name, i) {
                return ["place:" + name, name, "pl-tl pl-tl-place-" + i];
            }) },
        { id: "skills", title: "EXP by skill", unit: "exp/h", stacked: true, spiky: true, mult: true,
            layers: [].concat.apply([], TOWN_SKILL_FAMILIES.map(function (fam) {
                return fam[1].map(function (skill, i) {
                    return ["skill:" + skill, capital(skill), "pl-tl pl-tl-" + fam[0] + " pl-tl-step-" + i];
                });
            })) },
    ];

    var townEl = null;
    var townCards = [];
    var townTip = null;
    var townPointer = null;  // { card, frac, x, y } while the pointer is over a graph.

    function svgEl(tag, cls) {
        var node = document.createElementNS(SVG_NS, tag);
        if (cls) {
            node.setAttribute("class", cls);
        }
        return node;
    }

    function buildTown() {
        townEl = el("section", "pl-town");
        var top = el("div", "pl-town-top");
        top.appendChild(el("h2", "pl-town-heading", "Town"));
        var range = el("select");
        RANGES.forEach(function (r) {
            var o = el("option", "", r.label);
            o.value = String(r.s);
            range.appendChild(o);
        });
        range.value = String(view.townRange);
        range.addEventListener("change", function () {
            setTownRange(Number(range.value));
        });
        var rangeLabel = control("Graphs", range);
        rangeLabel.title = "Time range for town graphs";
        top.appendChild(rangeLabel);
        townEl.appendChild(top);
        var grid = el("div", "pl-town-grid");
        townEl.appendChild(grid);
        townCards = TOWN_CARDS.map(function (spec) {
            var card = el("div", "pl-town-card");
            var head = el("div", "pl-town-card-head");
            head.appendChild(el("span", "pl-town-title", spec.title));
            var now = el("span", "pl-town-now muted");
            head.appendChild(now);
            card.appendChild(head);
            var box = el("div", "pl-town-box");
            var svg = svgEl("svg", "pl-town-svg");
            svg.setAttribute("viewBox", "0 0 " + VIEW_W + " " + TOWN_VIEW_TOTAL);
            svg.setAttribute("preserveAspectRatio", "none");
            svg.setAttribute("role", "img");
            var base = svgEl("line", "pl-spark-base");
            base.setAttribute("x1", "0");
            base.setAttribute("x2", String(VIEW_W));
            base.setAttribute("y1", String(TOWN_VIEW_H - 1));
            base.setAttribute("y2", String(TOWN_VIEW_H - 1));
            svg.appendChild(base);
            var paths = {};
            spec.layers.forEach(function (layer) {
                var path = svgEl("path", layer[2]);
                svg.appendChild(path);
                paths[layer[0]] = path;
            });
            var lines = spec.stacked ? null : svgEl("path", "pl-spark-line");
            if (lines) {
                svg.appendChild(lines);
            }
            // After the layers: caps over the clipped stretches of a spiky graph.
            var caps = svgEl("path", "pl-spark-clip");
            svg.appendChild(caps);
            var mult = spec.mult ? svgEl("path", "pl-town-mult") : null;
            if (mult) {
                svg.appendChild(mult);
            }
            var events = {};
            TOWN_EVENT_CLASSES.forEach(function (name) {
                if (name) {
                    events[name] = svgEl("path", "pl-te pl-te-" + name);
                    svg.appendChild(events[name]);
                }
            });
            box.appendChild(svg);
            var line = el("div", "pl-town-cursor");
            line.hidden = true;
            box.appendChild(line);
            card.appendChild(box);
            // The multiplier's value beside each of its lines (`drawMultLabels`).
            var multLabels = spec.mult ? { box: box, els: [] } : null;
            var legend = null;
            if (spec.stacked) {
                legend = el("div", "pl-town-legend");
                card.appendChild(legend);
            }
            grid.appendChild(card);
            var rec = { spec: spec, svg: svg, paths: paths, lines: lines, caps: caps, mult: mult,
                multLabels: multLabels, events: events, now: now,
                legend: legend, legendKey: null, cursor: line, data: null, sig: null };
            svg.addEventListener("pointermove", function (e) { townHover(rec, e); });
            svg.addEventListener("pointerdown", function (e) { townHover(rec, e); });
            svg.addEventListener("pointerleave", function () {
                townPointer = null;
                showTownCursor();
            });
            return rec;
        });
        townTip = el("div", "pl-spark-tip pl-town-tip");
        townTip.hidden = true;
        document.body.appendChild(townTip);
        countEl.parentNode.insertBefore(townEl, countEl.nextSibling);
    }

    // A card's data over the range `r`: the times of all its layers' points
    // (`times`, seconds before the right edge) and each layer's value at
    // each (0 where it has none), the stack's top at each, and the events.
    // Shows the town's graphs over another range: its history is asked for on
    // the open socket (a reconnect asks with ?town_range=).
    function setTownRange(seconds) {
        view.townRange = seconds;
        lastTownHistorySeq = null;
        if (sock) {
            sock.send({ type: "range", range: seconds, graphs: "town" });
        }
        // Kept to draw part of the new range until its history comes.
        if (townHistory) {
            lastTownHistory = townHistory;
        }
        townHistory = null;
        syncUrl();
        renderTown();
    }

    function townData(spec, r) {
        var byLayer = spec.layers.map(function (layer) { return townSeries(layer[0], r); });
        var slots = {};
        byLayer.forEach(function (s) {
            s.points.forEach(function (p) { slots[p[0]] = true; });
        });
        var times = Object.keys(slots).map(Number).sort(function (a, b) { return a - b; });
        var index = {};
        times.forEach(function (t, i) { index[t] = i; });
        var values = byLayer.map(function (s) {
            var v = times.map(function () { return 0; });
            s.points.forEach(function (p) { v[index[p[0]]] = p[1]; });
            return v;
        });
        var has = byLayer.map(function (s) { return s.points.length > 0; });
        var totals = times.map(function (_, i) {
            var sum = 0;
            values.forEach(function (v) { sum += v[i]; });
            return sum;
        });
        var events = townSeries("events", r);
        return { times: times, values: values, has: has, totals: totals, seconds: r.seconds, gap: r.gap,
            end: (byLayer[0] || events).end, events: events.points,
            mult: spec.mult ? townSeries("mult", r).points : [],
            step: r.base && r.seconds !== DEFAULT_RANGE ? r.base.step || LIVE_STEP : LIVE_STEP };
    }

    // The town's graphs over the chosen range.
    function renderTown() {
        var town = payload && payload.town_graphs;
        var have = !!town && Object.keys(town).length > 0;
        if (!townEl) {
            if (!have) {
                return;
            }
            buildTown();
        }
        setHidden(townEl, !have);
        if (!have) {
            return;
        }
        var r = graphRange(true);
        townCards.forEach(function (rec) { drawTown(rec, townData(rec.spec, r)); });
        showTownCursor();
    }

    function drawTown(rec, data) {
        rec.data = data;
        var spec = rec.spec;
        var times = data.times;
        var totals = data.totals;
        var peak = 0;
        totals.forEach(function (v) { peak = Math.max(peak, v); });
        var scale = spec.spiky ? sparkScale(times.map(function (t, i) { return [t, totals[i]]; }), peak)
            : Math.max(peak, 1);
        data.scale = scale;
        var seconds = data.seconds;
        var x = function (t) { return Math.max(0, Math.min(VIEW_W, (t + seconds) / seconds * VIEW_W)); };
        var y = function (v) {
            return TOWN_VIEW_H - 1 - Math.min(1, Math.max(0, v) / scale) * (TOWN_VIEW_H - 6);
        };
        // Runs of times without gaps.
        var runs = [];
        var run = [];
        times.forEach(function (t, i) {
            if (i && t - times[i - 1] > data.gap) {
                runs.push(run);
                run = [];
            }
            run.push(i);
        });
        if (run.length) {
            runs.push(run);
        }
        // Each layer's band: from the layers below it to its own top.
        var below = times.map(function () { return 0; });
        var d = {};
        var line = "";
        spec.layers.forEach(function (layer, li) {
            var v = data.values[li];
            var top = times.map(function (_, i) { return below[i] + v[i]; });
            var parts = [];
            if (data.has[li]) {
                runs.forEach(function (idx) {
                    var up = idx.map(function (i) { return x(times[i]).toFixed(1) + " " + y(top[i]).toFixed(1); });
                    var down = idx.slice().reverse().map(function (i) {
                        return x(times[i]).toFixed(1) + " " + y(below[i]).toFixed(1);
                    });
                    if (idx.length === 1) {
                        var px = x(times[idx[0]]);
                        up = [(px - 3).toFixed(1) + " " + y(top[idx[0]]).toFixed(1),
                            (px + 3).toFixed(1) + " " + y(top[idx[0]]).toFixed(1)];
                        down = [(px + 3).toFixed(1) + " " + y(below[idx[0]]).toFixed(1),
                            (px - 3).toFixed(1) + " " + y(below[idx[0]]).toFixed(1)];
                    }
                    parts.push("M" + up.concat(down).join("L") + "Z");
                    if (!spec.stacked) {
                        line += "M" + up.join("L");
                    }
                });
            }
            d[layer[0]] = parts.join("");
            below = top;
        });
        // A cap on each stretch whose total is clipped, so it reads as "goes higher".
        var caps = "";
        var capY = y(scale).toFixed(1);
        runs.forEach(function (idx) {
            var from = null;
            idx.forEach(function (i, k) {
                if (totals[i] > scale) {
                    if (from === null) {
                        from = x(times[i]);
                    }
                    if (k === idx.length - 1 || !(totals[idx[k + 1]] > scale)) {
                        caps += "M" + Math.max(0, from - 6).toFixed(1) + " " + capY + "H"
                            + Math.min(VIEW_W, x(times[i]) + 6).toFixed(1);
                        from = null;
                    }
                }
            });
        });
        // The events: each point covers the step before it.
        var ev = {};
        var y0 = TOWN_VIEW_H + TOWN_STRIP_GAP;
        var step = data.step;
        var pts = data.events;
        pts.forEach(function (p, i) {
            var code = p[1];
            var name = TOWN_EVENT_CLASSES[code];
            if (!name) {
                return;
            }
            var from = i && p[0] - pts[i - 1][0] <= data.gap ? pts[i - 1][0] : p[0] - step;
            var x0 = x(from);
            var x1 = Math.max(x(p[0]), x0 + 1);
            ev[name] = (ev[name] || "") + "M" + x0.toFixed(1) + " " + y0 + "H" + x1.toFixed(1)
                + "V" + (y0 + TOWN_STRIP_H) + "H" + x0.toFixed(1) + "Z";
        });
        // The multiplier's changes: a line across the graph at each, with its new value.
        var multChanges = multTicks(data.mult, seconds, data.gap, TOWN_MULT_MIN);
        var mult = "";
        multChanges.forEach(function (m) {
            mult += "M" + m.x.toFixed(1) + " 0V" + TOWN_VIEW_H;
        });
        var latest = times.length ? totals[totals.length - 1] : null;
        var nowText = latest === null ? "No data" : formatTown(latest) + " " + spec.unit
            + ", peak " + formatTown(peak);
        var sig = nowText + JSON.stringify(d) + line + caps + JSON.stringify(multChanges) + JSON.stringify(ev);
        if (sig === rec.sig) {
            return;
        }
        rec.sig = sig;
        setText(rec.now, nowText);
        rec.svg.setAttribute("aria-label", spec.title + ": " + nowText);
        Object.keys(rec.paths).forEach(function (k) { setPath(rec.paths[k], d[k]); });
        if (rec.lines) {
            setPath(rec.lines, line);
        }
        setPath(rec.caps, caps);
        if (rec.mult) {
            setPath(rec.mult, mult);
            drawMultLabels(rec, multChanges);
        }
        Object.keys(rec.events).forEach(function (k) { setPath(rec.events[k], ev[k]); });
        if (rec.legend) {
            // The layers with anything to show, in stacking order, top first like the graph.
            var shown = spec.layers.filter(function (_, li) { return data.has[li]; }).reverse();
            var key = shown.map(function (l) { return l[0]; }).join(",");
            if (key !== rec.legendKey) {
                rec.legendKey = key;
                rec.legend.textContent = "";
                shown.forEach(function (layer) {
                    var item = el("span", "pl-town-key");
                    var sw = svgEl("svg", "pl-town-swatch");
                    sw.setAttribute("viewBox", "0 0 10 10");
                    var rect = svgEl("rect", layer[2]);
                    rect.setAttribute("width", "10");
                    rect.setAttribute("height", "10");
                    rect.setAttribute("rx", "2");
                    sw.appendChild(rect);
                    item.appendChild(sw);
                    item.appendChild(document.createTextNode(layer[1]));
                    rec.legend.appendChild(item);
                });
            }
        }
    }

    // A town card's multiplier values, each beside its line (left of it near
    // the right edge), leaving out one that would run into the one before.
    function drawMultLabels(rec, changes) {
        var labels = rec.multLabels;
        var width = rec.svg.getBoundingClientRect().width || VIEW_W;
        var shown = [];
        var lastPx = -Infinity;
        changes.forEach(function (m) {
            var px = m.x / VIEW_W * width;
            if (px - lastPx >= TOWN_MULT_LABEL_PX) {
                shown.push(m);
                lastPx = px;
            }
        });
        shown.forEach(function (m, i) {
            var label = labels.els[i];
            if (!label) {
                label = labels.els[i] = el("span", "pl-town-mult-label");
                labels.box.appendChild(label);
            }
            var frac = m.x / VIEW_W;
            setText(label, formatNumber(m.v) + "x");
            label.style.left = (frac * 100).toFixed(2) + "%";
            label.classList.toggle("is-left", frac > 0.9);
        });
        while (labels.els.length > shown.length) {
            labels.box.removeChild(labels.els.pop());
        }
    }

    function townHover(rec, e) {
        var box = rec.svg.getBoundingClientRect();
        if (!box.width) {
            return;
        }
        townPointer = { card: rec, frac: Math.max(0, Math.min(1, (e.clientX - box.left) / box.width)),
            x: e.clientX, y: e.clientY };
        showTownCursor();
    }

    // The index of the time nearest `t` in `times`, or -1 when none is within `gap`.
    function nearestTime(times, t, gap) {
        var best = -1;
        var dist = Infinity;
        for (var i = 0; i < times.length; i++) {
            var dd = Math.abs(times[i] - t);
            if (dd < dist) {
                dist = dd;
                best = i;
            }
        }
        return dist <= gap ? best : -1;
    }

    // The town's event at `t`: the point whose step covers it.
    function townEventAt(data, t) {
        var pts = data.events;
        for (var i = 0; i < pts.length; i++) {
            if (pts[i][0] >= t) {
                return pts[i][0] - t <= data.step ? TOWN_EVENTS[pts[i][1]] || "" : "";
            }
        }
        return "";
    }

    // The time line over the player graphs at the town cursor's moment (unix
    // seconds; null hides it), in each graph column whose range has it. The
    // players' own cursor wins: while it's on, this draws nothing.
    function townLinesAt(when) {
        if (!dom || !dom.lines || cursor) {
            return;
        }
        dom.lineFrac = null;  // So the players' cursor places the lines again.
        for (var col in dom.lines) {
            var line = dom.lines[col];
            var span = dom.spans && dom.spans[col];
            var data = null;
            if (when !== null && span && span.width) {
                for (var name in dom.rows) {
                    var svg = dom.rows[name].graphs[col];
                    if (svg && svg.plSpark && svg.plSpark.seconds) {
                        data = svg.plSpark;
                        break;
                    }
                }
            }
            var frac = data ? (when - data.end + data.seconds) / data.seconds : -1;
            if (frac >= 0 && frac <= 1) {
                translate(line, span.left + frac * span.width - 0.5, 0);
                setHidden(line, false);
            } else {
                setHidden(line, true);
            }
        }
    }

    // A line at the pointer's time across every card and the player graphs,
    // and the hovered card's values.
    function showTownCursor() {
        var p = townPointer;
        townCards.forEach(function (rec) {
            setHidden(rec.cursor, !p);
            if (p) {
                rec.cursor.style.transform = "translateX(" + (p.frac * rec.svg.getBoundingClientRect().width).toFixed(1) + "px)";
            }
        });
        townLinesAt(p && p.card.data ? p.card.data.end - p.card.data.seconds + p.frac * p.card.data.seconds : null);
        if (!p && playerWhen !== null) {
            townLinesFromPlayers(playerWhen);  // Back to the players' cursor, or kept through a redraw.
        }
        if (!p || !p.card.data) {
            setHidden(townTip, true);
            return;
        }
        var rec = p.card;
        var data = rec.data;
        var t = -data.seconds + p.frac * data.seconds;
        var i = nearestTime(data.times, t, data.gap);
        townTip.textContent = "";
        var head = el("span", "pl-tip-name", rec.spec.title);
        townTip.appendChild(head);
        if (i < 0) {
            townTip.appendChild(el("span", "muted", "No data"));
        } else {
            var layers = rec.spec.layers;
            if (rec.spec.stacked) {
                townTip.appendChild(el("span", "pl-tip-value",
                    formatTown(data.totals[i]) + " " + rec.spec.unit));
                // The layers there, biggest first.
                var here = [];
                layers.forEach(function (layer, li) {
                    if (data.values[li][i] > 0) {
                        here.push([layer, data.values[li][i]]);
                    }
                });
                here.sort(function (a, b) { return b[1] - a[1]; });
                here.forEach(function (h) {
                    var line = el("span", "pl-town-tip-row");
                    var sw = svgEl("svg", "pl-town-swatch");
                    sw.setAttribute("viewBox", "0 0 10 10");
                    var rect = svgEl("rect", h[0][2]);
                    rect.setAttribute("width", "10");
                    rect.setAttribute("height", "10");
                    rect.setAttribute("rx", "2");
                    sw.appendChild(rect);
                    line.appendChild(sw);
                    line.appendChild(document.createTextNode(h[0][1] + " " + formatTown(h[1])));
                    townTip.appendChild(line);
                });
            } else {
                townTip.appendChild(el("span", "pl-tip-value",
                    formatTown(data.values[0][i]) + " " + rec.spec.unit));
            }
            t = data.times[i];
        }
        var event = townEventAt(data, t);
        if (event) {
            townTip.appendChild(el("span", "pl-tip-state", event));
        }
        var multText = multAt(data.mult, t, data.seconds, data.step, data.gap);
        if (multText) {
            townTip.appendChild(el("span", "pl-tip-state", multText));
        }
        townTip.appendChild(el("span", "muted", formatClock(data.end + t)));
        setHidden(townTip, false);
        var w = townTip.offsetWidth;
        var h = townTip.offsetHeight;
        var tx = p.x + 14;
        if (tx + w > window.innerWidth - 4) {
            tx = p.x - 14 - w;
        }
        var ty = Math.max(4, Math.min(window.innerHeight - h - 4, p.y - h / 2));
        translate(townTip, Math.max(4, tx), ty);
    }

    var headKey = null;
    function renderHead() {
        var h = (payload && payload.header) || {};
        // The multiplier is a bar beside the rank (renderMult); the line is
        // only for a bot that doesn't send `header.mult`.
        var lines = [["Global multiplier", h.mult ? null : h.multiplier], ["Boosts", h.boosts],
            ["Current event", h.event], ["Tower", h.tower]];
        // A pirate raid or treasure hunt on the banana island (v0.9.8.4a), a line each.
        (Array.isArray(h.mangrove) ? h.mangrove : []).forEach(function (text) {
            lines.push(["Banana island", text]);
        });
        lines = lines.filter(function (pair) { return pair[1]; });
        var key = JSON.stringify(lines);
        if (key === headKey) {
            return;
        }
        headKey = key;
        headEl.textContent = "";
        lines.forEach(function (pair) {
            var line = el("div");
            line.appendChild(el("span", "muted", pair[0] + ":"));
            line.appendChild(document.createTextNode(" " + pair[1]));
            headEl.appendChild(line);
        });
    }

    // The rank bar (`header.rank`, see web/players.py's _rank_bar, which draws
    // the same for the page without JavaScript): the town's average combat
    // level on a linear scale, each gate and break rank as wide as its levels.
    var rankKey = null;
    function svgEl(tag, className, attrs) {
        var node = document.createElementNS(SVG_NS, tag);
        if (className) {
            node.setAttribute("class", className);
        }
        Object.keys(attrs || {}).forEach(function (k) { node.setAttribute(k, attrs[k]); });
        return node;
    }

    function renderRank() {
        if (!rankEl) {
            return;
        }
        var r = payload && payload.header && payload.header.rank;
        var key = r ? JSON.stringify(r) : "";
        if (key === rankKey) {
            return;
        }
        rankKey = key;
        rankEl.textContent = "";
        if (!r || !r.floors || !r.floors.length) {
            rankEl.hidden = true;
            return;
        }
        rankEl.hidden = false;
        var floors = r.floors;
        var top = r.max || 999;
        var level = Math.max(1, Math.min(top, r.level || 1));
        var names = floors.map(function (f) { return f[1]; });
        var current = names.indexOf(r.rank);
        var cap = names.indexOf(r.cap);
        if (cap < 0) {
            cap = names.length;
        }
        var text = r.text || ("Avg combat level " + level.toLocaleString("en-US"));
        rankEl.appendChild(el("div", "pl-rank-text", text));

        var bar = el("div", "pl-rank-bar");
        bar.setAttribute("role", "img");
        bar.setAttribute("aria-label", text);
        var labels = el("div", "pl-rank-floors");
        labels.setAttribute("aria-hidden", "true");
        var widths = [];
        floors.forEach(function (f, i) {
            var end = i + 1 < floors.length ? floors[i + 1][0] - 1 : top;
            widths.push(Math.max(1, (i + 1 < floors.length ? floors[i + 1][0] : top) - f[0]) + "fr");
            var state = i < current ? "past" : i === current ? "current" : "ahead";
            var seg = el("div", "pl-rank-seg is-" + state + (i > cap ? " is-capped" : ""), f[1]);
            seg.title = f[1] + "-rank: levels " + f[0].toLocaleString("en-US") + "–" + end.toLocaleString("en-US")
                + (i > cap ? " (above tower cap)" : "");
            bar.appendChild(seg);
            labels.appendChild(el("span", null, f[0].toLocaleString("en-US")));
        });
        bar.style.gridTemplateColumns = widths.join(" ");
        labels.style.gridTemplateColumns = widths.join(" ");

        var x = level - floors[0][0];
        var svg = svgEl("svg", "pl-rank-fill", {
            viewBox: "0 0 " + (top - floors[0][0]) + " 10", preserveAspectRatio: "none", "aria-hidden": "true",
        });
        svg.appendChild(svgEl("rect", "pl-rank-progress", { x: 0, y: 0, width: x, height: 10 }));
        svg.appendChild(svgEl("line", "pl-rank-marker", {
            x1: x, x2: x, y1: 0, y2: 10, "vector-effect": "non-scaling-stroke",
        }));
        bar.appendChild(svg);
        rankEl.appendChild(bar);
        rankEl.appendChild(labels);
    }

    // The global multiplier beside the rank bar (`header.mult`, see
    // web/players.py's _mult_bar): a green bar of the time it has left.
    var multKey = null;
    function renderMult() {
        if (!multEl) {
            return;
        }
        var m = payload && payload.header && payload.header.mult;
        var key = m ? JSON.stringify(m) : "";
        if (key === multKey) {
            return;
        }
        multKey = key;
        multEl.textContent = "";
        if (!m) {
            multEl.hidden = true;
            return;
        }
        multEl.hidden = false;
        var fill = Math.max(0, Math.min(1, Number(m.fill) || 0));
        var text = m.text || ("Global multiplier " + (m.multiplier || 1) + "x");
        multEl.appendChild(el("div", "pl-rank-text", text));
        var bar = el("div", "pl-mult-bar" + (fill > 0 ? " is-on" : ""));
        bar.setAttribute("role", "img");
        bar.setAttribute("aria-label", [text, m.event, m.left].filter(Boolean).join(", "));
        var svg = svgEl("svg", "pl-mult-fill", {
            viewBox: "0 0 1000 10", preserveAspectRatio: "none", "aria-hidden": "true",
        });
        svg.appendChild(svgEl("rect", "pl-mult-progress", { x: 0, y: 0, width: Math.round(fill * 1000), height: 10 }));
        bar.appendChild(svg);
        bar.appendChild(el("span", "pl-mult-left", m.left || ""));
        multEl.appendChild(bar);
        var of = el("div", "pl-rank-floors pl-mult-of");
        of.setAttribute("aria-hidden", "true");
        of.appendChild(el("span", "pl-mult-event", m.event || ""));
        of.appendChild(el("span", null, m.of || ""));
        multEl.appendChild(of);
    }

    // Whether a live update that moves rows waits (see STRUCT_HOLD_MS). A column
    // drag or the columns panel holds it until they're done.
    function holdStructure() {
        if (colDrag !== null || (colsPanel && !colsPanel.hidden)) {
            return true;
        }
        return pointerInTable && (!structPending || Date.now() - structSince < STRUCT_HOLD_MS);
    }

    // Shows the payload. `force` (the viewer changed the view) builds the table
    // again; a live update changes it in place when its rows and columns are
    // the same, and builds it again otherwise unless `holdStructure`.
    function render(force) {
        renderHead();
        renderRank();
        renderMult();
        renderTown();
        refreshFilterOptions();
        var cols = shownCols();
        if (!payload || !cols.length) {
            wrapEl.textContent = "";
            dom = null;
            scrollEl = null;
            structPending = false;
            countEl.textContent = "";
            emptyEl.hidden = true;
            return;
        }
        var lay = layout();
        var key = structureKey(lay, cols);
        var build = force || !dom;
        if (!build && key !== dom.struct) {
            if (holdStructure()) {
                if (!structPending) {
                    structPending = true;
                    structSince = Date.now();
                }
            } else {
                build = true;
            }
        } else if (!build) {
            structPending = false;
        }
        if (!build && !updateTable(lay, cols)) {
            build = true;
        }
        if (build) {
            structPending = false;
            buildTable(lay, cols, key);
        }

        emptyEl.hidden = lay.shown > 0 || lay.all.length === 0;
        var total = lay.all.length;
        var visiblePins = lay.pinned.filter(function (x) { return x.row; }).length;
        var visible = lay.shown + visiblePins;
        countEl.textContent = visible === total ? plural(total, "player", "players") + " total"
            : visible + "/" + total + " players shown";
        showCursor();
    }

    // The controls

    var inputs = {};
    var colsPanel;
    var colsBtn;
    var presetsPanel;
    var presetsBtn;

    function control(labelText, input) {
        var label = el("label");
        if (labelText) {
            label.appendChild(document.createTextNode(labelText + " "));
        }
        label.appendChild(input);
        return label;
    }

    function changed() {
        syncUrl();
        render(true);
    }

    function buildControls() {
        var q = el("input");
        q.type = "text";
        var namePlaceholder = function () {
            q.placeholder = view.re ? "name (regex)" : "name (* and ? wildcards)";
        };
        namePlaceholder();
        q.value = view.q;
        q.addEventListener("input", function () { view.q = q.value; changed(); });
        inputs.q = q;
        // The name and its "exclude" switch as one control: the switch only
        // turns the name filter around, not the others.
        var nameGroup = el("span", "pl-name-filter");
        nameGroup.appendChild(control("Name", q));

        var not = el("input");
        not.type = "checkbox";
        not.checked = view.not;
        not.addEventListener("change", function () { view.not = not.checked; changed(); });
        inputs.not = not;
        var notLabel = control("", not);
        notLabel.appendChild(document.createTextNode(" exclude"));
        notLabel.title = "Hide players matching the name filter";
        nameGroup.appendChild(notLabel);

        var reBox = el("input");
        reBox.type = "checkbox";
        reBox.checked = view.re;
        reBox.addEventListener("change", function () {
            view.re = reBox.checked;
            namePlaceholder();
            changed();
        });
        inputs.re = reBox;
        var reLabel = control("", reBox);
        reLabel.appendChild(document.createTextNode(" regex"));
        reLabel.title = "Match names with a regular expression (any part of the name, ignoring case)";
        nameGroup.appendChild(reLabel);
        controlsEl.appendChild(nameGroup);

        FILTERS.forEach(function (f) {
            var sel = el("select");
            sel.addEventListener("change", function () { view[f] = sel.value; changed(); });
            inputs[f] = sel;
            controlsEl.appendChild(control(FILTER_LABELS[f], sel));
        });

        var lvLabel = el("label");
        lvLabel.appendChild(document.createTextNode("Level "));
        ["lvmin", "lvmax"].forEach(function (k, i) {
            var n = el("input");
            n.type = "number";
            n.min = "0";
            n.placeholder = i ? "max" : "min";
            n.value = view[k];
            n.addEventListener("input", function () { view[k] = n.value; changed(); });
            inputs[k] = n;
            if (i) {
                lvLabel.appendChild(document.createTextNode(" – "));
            }
            lvLabel.appendChild(n);
        });
        controlsEl.appendChild(lvLabel);

        var act = el("input");
        act.type = "checkbox";
        act.checked = view.act;
        act.addEventListener("change", function () { view.act = act.checked; changed(); });
        inputs.act = act;
        var actLabel = control("", act);
        actLabel.appendChild(document.createTextNode(" needs action"));
        controlsEl.appendChild(actLabel);

        controlsEl.appendChild(el("span", "pl-sep"));

        var group = el("select");
        GROUPS.forEach(function (g) {
            var o = el("option", "", g);
            o.value = g;
            group.appendChild(o);
        });
        group.value = view.group;
        group.addEventListener("change", function () { view.group = group.value; changed(); });
        inputs.group = group;
        controlsEl.appendChild(control("Group", group));

        var range = el("select");
        RANGES.forEach(function (r) {
            var o = el("option", "", r.label);
            o.value = String(r.s);
            range.appendChild(o);
        });
        range.value = String(view.range);
        range.addEventListener("change", function () {
            setRange(Number(range.value));
            changed();
        });
        inputs.range = range;
        var rangeLabel = control("Graphs", range);
        rangeLabel.title = "Time range for EXP, DPS, and HPS graphs";
        controlsEl.appendChild(rangeLabel);

        var colsWrap = el("span", "pl-cols");
        colsBtn = el("button", "button", "[columns]");
        colsBtn.type = "button";
        colsBtn.setAttribute("aria-expanded", "false");
        colsPanel = el("div", "pl-cols-panel");
        colsPanel.hidden = true;
        colsBtn.addEventListener("click", function () { setPanel(colsPanel.hidden); });
        colsWrap.appendChild(colsBtn);
        colsWrap.appendChild(colsPanel);
        controlsEl.appendChild(colsWrap);

        var presetsWrap = el("span", "pl-cols pl-presets");
        presetsBtn = el("button", "button", "[presets]");
        presetsBtn.type = "button";
        presetsBtn.title = "Save or load table views";
        presetsBtn.setAttribute("aria-expanded", "false");
        presetsPanel = el("div", "pl-cols-panel pl-presets-panel");
        presetsPanel.hidden = true;
        presetsBtn.addEventListener("click", function () { setPresetsPanel(presetsPanel.hidden); });
        presetsWrap.appendChild(presetsBtn);
        presetsWrap.appendChild(presetsPanel);
        controlsEl.appendChild(presetsWrap);

        var reset = el("button", "button", "[reset]");
        reset.type = "button";
        reset.title = "Reset filters, sorting, grouping, and columns (keeps pins and graph range)";
        reset.addEventListener("click", function () {
            var v = defaultView();
            v.range = view.range;
            applyView(v);
        });
        controlsEl.appendChild(reset);
        inputs.namePlaceholder = namePlaceholder;

        if (pins.length) {
            controlsEl.appendChild(unpinAllButton());
        }

        document.addEventListener("click", function (e) {
            // The click's path as it was when it happened: the panel redraws on its
            // own clicks, so the clicked button may no longer be in it.
            var path = e.composedPath ? e.composedPath() : [e.target];
            if (!colsPanel.hidden && path.indexOf(colsWrap) < 0) {
                setPanel(false);
            }
            if (!presetsPanel.hidden && path.indexOf(presetsWrap) < 0) {
                setPresetsPanel(false);
            }
        });
        document.addEventListener("keydown", function (e) {
            if (e.key === "Escape" && !colsPanel.hidden) {
                setPanel(false);
                colsBtn.focus();
            }
            if (e.key === "Escape" && !presetsPanel.hidden) {
                setPresetsPanel(false);
                presetsBtn.focus();
            }
        });
        controlsEl.hidden = false;
    }

    function unpinAllButton() {
        var btn = el("button", "button", "[unpin all]");
        btn.type = "button";
        btn.id = "pl-unpin-all";
        btn.addEventListener("click", function () {
            pins = [];
            save(PINS_KEY, pins);
            render(true);
        });
        return btn;
    }

    function refreshPinButton() {
        var existing = document.getElementById("pl-unpin-all");
        if (pins.length && !existing && controlsEl.childNodes.length) {
            controlsEl.appendChild(unpinAllButton());
        } else if (!pins.length && existing) {
            existing.parentNode.removeChild(existing);
        }
    }

    function filterValues(f) {
        var seen = {};
        var list = [];
        var groupKey = { island: "island", training: "training", clan: "clan" }[f];
        ((payload && payload.rows) || []).forEach(function (r) {
            var v = (r.filters || {})[f];
            if (v && !seen[v]) {
                seen[v] = true;
                list.push({ value: v, key: groupKey ? (r.group_keys || {})[groupKey] : [v === "none" ? 1 : 0, v] });
            }
        });
        list.sort(function (a, b) { return cmp(a.key, b.key); });
        return list.map(function (x) { return x.value; });
    }

    function refreshFilterOptions() {
        if (!inputs.island) {
            return;
        }
        FILTERS.forEach(function (f) {
            var sel = inputs[f];
            if (document.activeElement === sel) {
                return;  // Rebuilding would close it.
            }
            var values = filterValues(f);
            if (view[f] && values.indexOf(view[f]) < 0) {
                values.push(view[f]);
            }
            var key = values.join("\u0000") + "\u0001" + view[f];
            if (sel.plKey === key) {
                return;
            }
            sel.plKey = key;
            sel.textContent = "";
            var any = el("option", "", "any");
            any.value = "";
            sel.appendChild(any);
            values.forEach(function (v) {
                var o = el("option", "", v);
                o.value = v;
                sel.appendChild(o);
            });
            sel.value = view[f];
        });
        refreshPinButton();
    }

    // The table's graph range: the site is asked for its graphs on the open
    // socket first, so they're on their way while the table is drawn; the
    // payload isn't sent again. A reconnect asks with ?range= instead.
    function setRange(seconds) {
        if (seconds === view.range) {
            return;
        }
        view.range = seconds;
        lastHistorySeq = null;
        if (sock) {
            sock.send({ type: "range", range: view.range });
        }
        // Kept to draw part of the new range until its history comes.
        if (history) {
            lastHistory = history;
        }
        history = null;
    }

    // Shows a whole view (a preset, or the defaults): the view, the controls
    // and the table.
    function applyView(v) {
        v = cleanView(v);
        PRESET_FIELDS.forEach(function (k) {
            if (k !== "range") {
                view[k] = v[k];
            }
        });
        setRange(v.range);
        inputs.q.value = view.q;
        inputs.not.checked = view.not;
        inputs.re.checked = view.re;
        inputs.namePlaceholder();
        inputs.lvmin.value = view.lvmin;
        inputs.lvmax.value = view.lvmax;
        inputs.act.checked = view.act;
        inputs.group.value = view.group;
        inputs.range.value = String(view.range);
        panelOrder = null;
        changed();
        refreshFilterOptions();
        if (!colsPanel.hidden) {
            buildColsPanel();
        }
        if (!presetsPanel.hidden) {
            buildPresetsPanel();
        }
    }

    function setPresetsPanel(open) {
        if (open) {
            buildPresetsPanel();
        }
        presetsPanel.hidden = !open;
        presetsBtn.setAttribute("aria-expanded", open ? "true" : "false");
    }

    // The presets panel: each saved view (the one showing now marked), then
    // a name box to save this view under.
    function buildPresetsPanel() {
        presetsPanel.textContent = "";
        var now = viewSnapshot();
        if (presets.length) {
            var ul = el("ul");
            presets.forEach(function (p, i) {
                var li = el("li");
                var current = sameView(p.view, now);
                var apply = el("button", "button pl-preset-name" + (current ? " pl-preset-on" : ""), p.name);
                apply.type = "button";
                apply.title = current ? "Active preset" : "Apply preset";
                apply.setAttribute("aria-pressed", current ? "true" : "false");
                apply.addEventListener("click", function () {
                    applyView(presets[i].view);
                    setPresetsPanel(false);
                    presetsBtn.focus();
                });
                li.appendChild(apply);
                var upd = el("button", "button", "[save]");
                upd.type = "button";
                upd.title = "Update " + p.name + " with current view";
                upd.disabled = current;
                upd.addEventListener("click", function () {
                    presets[i].view = viewSnapshot();
                    savePresets();
                    buildPresetsPanel();
                });
                li.appendChild(upd);
                var del = el("button", "button", "[x]");
                del.type = "button";
                del.title = "Delete " + p.name;
                del.setAttribute("aria-label", "Delete " + p.name);
                del.addEventListener("click", function () {
                    presets.splice(i, 1);
                    savePresets();
                    buildPresetsPanel();
                    presetsBtn.focus();
                });
                li.appendChild(del);
                ul.appendChild(li);
            });
            presetsPanel.appendChild(ul);
        } else {
            presetsPanel.appendChild(el("p", "pl-presets-note",
                "No presets saved yet. Configure the table and save it below."));
        }
        var full = presets.length >= MAX_PRESETS;
        var form = el("form", "pl-preset-new");
        var name = el("input");
        name.type = "text";
        name.maxLength = PRESET_NAME_MAX;
        name.placeholder = "preset name";
        name.setAttribute("aria-label", "Preset name");
        var add = el("button", "button", "[save view]");
        add.type = "submit";
        form.addEventListener("submit", function (e) {
            e.preventDefault();
            var text = name.value.trim().slice(0, PRESET_NAME_MAX);
            if (!text) {
                name.focus();
                return;
            }
            var at = presetIndex(text);
            if (at >= 0) {
                presets[at] = { name: text, view: viewSnapshot() };
            } else if (full) {
                return;
            } else {
                presets.push({ name: text, view: viewSnapshot() });
            }
            savePresets();
            buildPresetsPanel();
        });
        form.appendChild(name);
        form.appendChild(add);
        presetsPanel.appendChild(form);
        presetsPanel.appendChild(el("p", "pl-presets-note", full
            ? "Preset limit reached (" + MAX_PRESETS + "). Delete one or overwrite an existing preset."
            : "Saved in this browser across all towns. Reusing a name overwrites it."));
    }

    function setPanel(open) {
        if (open) {
            buildColsPanel();
        }
        colsPanel.hidden = !open;
        colsBtn.setAttribute("aria-expanded", open ? "true" : "false");
        if (open) {
            // Straight to the search with a mouse; a phone would pop its keyboard up.
            var search = colsPanel.querySelector(".pl-cols-search");
            if (search && window.matchMedia && window.matchMedia("(pointer: fine)").matches) {
                search.focus();
            }
        } else {
            colsQuery = "";
            applyPending();
        }
    }

    // The columns list's search: every word in a column's name, title or id,
    // ignoring case. It only hides rows; the list keeps its order.
    var colsQuery = "";

    function colMatches(text, query) {
        var hay = text.toLowerCase();
        return query.toLowerCase().split(/\s+/).filter(Boolean).every(function (w) {
            return hay.indexOf(w) >= 0;
        });
    }

    function filterColsList() {
        var any = false;
        Array.prototype.forEach.call(colsPanel.querySelectorAll("li"), function (li) {
            var hit = colMatches(li.plSearch || "", colsQuery);
            li.hidden = !hit;
            any = any || hit;
        });
        var none = colsPanel.querySelector(".pl-cols-none");
        if (none) {
            none.hidden = any;
        }
    }

    function colsSearchBox() {
        var search = el("input", "pl-cols-search");
        search.type = "search";
        search.placeholder = "search columns";
        search.setAttribute("aria-label", "Search columns");
        search.value = colsQuery;
        search.addEventListener("input", function () {
            colsQuery = search.value;
            filterColsList();
        });
        search.addEventListener("keydown", function (e) {
            if (e.key === "Escape" && search.value) {
                // The first Escape clears the search; the next closes the list.
                e.preventDefault();
                e.stopPropagation();
                search.value = "";
                colsQuery = "";
                filterColsList();
            } else if (e.key === "Enter") {
                // Turns the first match on or off.
                e.preventDefault();
                var first = colsPanel.querySelector("li:not([hidden]) input[type=checkbox]");
                if (first) {
                    first.click();
                }
            }
        });
        return search;
    }

    // The columns panel's list, every column but USER NAME. It keeps its order
    // while columns are hidden and shown, so a column doesn't jump around when
    // it's unchecked; the shown columns are in it in the table's order.
    var panelOrder = null;

    function sameIds(a, b) {
        return a.length === b.length && a.every(function (x, i) { return x === b[i]; });
    }

    function colsPanelOrder(shown) {
        var all = columns().filter(function (c) { return c.id !== "name"; }).map(function (c) { return c.id; });
        var keep = panelOrder && sameIds(panelOrder.slice().sort(), all.slice().sort())
            && sameIds(panelOrder.filter(function (x) { return shown.indexOf(x) >= 0; }), shown);
        if (!keep) {
            // Hidden columns in their usual places, the shown ones in the
            // slots the shown columns take, in the table's order.
            var next = 0;
            panelOrder = all.map(function (id) {
                return shown.indexOf(id) >= 0 ? shown[next++] : id;
            });
        }
        return panelOrder;
    }

    function buildColsPanel() {
        // Emptying the panel can clamp its scroll to the top; keep the place.
        var scrollTop = colsPanel.scrollTop;
        var searching = document.activeElement && document.activeElement.classList
            && document.activeElement.classList.contains("pl-cols-search");
        colsPanel.textContent = "";
        var shown = shownColIds();
        var order = colsPanelOrder(shown);
        var search = colsSearchBox();
        colsPanel.appendChild(search);
        var ul = el("ul");
        // A: it can be hidden, but it always stays first, so it has no data-col
        // (not draggable) and its arrows are off.
        var aItem = el("li");
        var aBox = el("input");
        aBox.type = "checkbox";
        aBox.checked = !view.noA;
        aBox.addEventListener("change", function () {
            view.noA = !aBox.checked;
            changed();
            buildColsPanel();
        });
        var aLabel = el("label");
        aLabel.title = "x: not earning EXP, *: should sail, -: skill maxed (always first)";
        aLabel.appendChild(aBox);
        aLabel.appendChild(document.createTextNode(" A"));
        var aHandle = el("span", "pl-drag-handle pl-drag-off", "≡");
        aHandle.setAttribute("aria-hidden", "true");
        aItem.appendChild(aHandle);
        aItem.appendChild(aLabel);
        ["↑", "↓"].forEach(function (t) {
            var b = el("button", "button", t);
            b.type = "button";
            b.disabled = true;
            b.title = "A always stays first";
            aItem.appendChild(b);
        });
        aItem.plSearch = "A actions " + aLabel.title;
        ul.appendChild(aItem);
        order.forEach(function (id) {
            var col = column(id);
            var li = el("li");
            li.setAttribute("data-col", id);
            li.plSearch = [col.label, col.title || "", id].join(" ");
            var box = el("input");
            box.type = "checkbox";
            box.checked = shown.indexOf(id) >= 0;
            box.addEventListener("change", function () {
                var now = shownColIds();
                view.cols = order.filter(function (x) {
                    return x === id ? box.checked : now.indexOf(x) >= 0;
                });
                changed();
                buildColsPanel();
            });
            // Touch drags only from the handle, so the rest of the list scrolls.
            var handle = el("span", "pl-drag-handle", "≡");
            handle.title = "Drag to move";
            handle.setAttribute("aria-hidden", "true");
            li.appendChild(handle);
            var label = el("label");
            label.appendChild(box);
            label.appendChild(document.createTextNode(" " + col.label));
            li.appendChild(label);
            [["↑", -1], ["↓", 1]].forEach(function (m) {
                var b = el("button", "button", m[0]);
                b.type = "button";
                b.title = "Move " + (m[1] < 0 ? "left" : "right");
                var at = shown.indexOf(id);
                b.disabled = at < 0 || (m[1] < 0 ? at === 0 : at >= shown.length - 1);
                b.addEventListener("click", function () {
                    // Past the next shown column; hidden ones keep their places.
                    var now = shownColIds();
                    var from = now.indexOf(id);
                    var other = now[from + m[1]];
                    if (from < 0 || other === undefined) {
                        return;
                    }
                    order.splice(order.indexOf(id), 1);
                    order.splice(order.indexOf(other) + (m[1] < 0 ? 0 : 1), 0, id);
                    view.cols = order.filter(function (x) { return now.indexOf(x) >= 0; });
                    changed();
                    buildColsPanel();
                    // Keep the keyboard on the moved column, or its other arrow at an end.
                    var moved = colsPanel.querySelector('li[data-col="' + id + '"]');
                    var buttons = moved ? moved.querySelectorAll("button") : [];
                    var again = buttons[m[1] < 0 ? 0 : 1];
                    var target = again && !again.disabled ? again : buttons[m[1] < 0 ? 1 : 0];
                    if (target) {
                        target.focus();
                    }
                });
                li.appendChild(b);
            });
            ul.appendChild(li);
        });
        colsPanel.appendChild(ul);
        var reset = el("button", "button", "[default columns]");
        reset.type = "button";
        reset.addEventListener("click", function () {
            view.cols = null;
            view.noA = false;
            panelOrder = null;
            changed();
            buildColsPanel();
        });
        colsPanel.appendChild(reset);
        var none = el("p", "pl-cols-none", "No columns match.");
        colsPanel.insertBefore(none, ul.nextSibling);
        filterColsList();
        colsPanel.scrollTop = scrollTop;
        if (searching) {
            search.focus();
        }
    }

    // Moves a column next to another, in the panel's order: shown columns
    // move in the table, hidden ones only in the list.
    function moveCol(id, target, after) {
        var shown = shownColIds();
        var order = colsPanelOrder(shown);
        if (id === target || order.indexOf(id) < 0 || order.indexOf(target) < 0) {
            return;
        }
        order.splice(order.indexOf(id), 1);
        order.splice(order.indexOf(target) + (after ? 1 : 0), 0, id);
        view.cols = order.filter(function (x) { return shown.indexOf(x) >= 0; });
        changed();
        if (!colsPanel.hidden) {
            buildColsPanel();
        }
    }

    // Dragging columns, in the header row and the columns list. Pointer events
    // rather than HTML drag and drop, which doesn't start on a <button> in
    // Firefox. The listeners sit on the containers, which outlive re-renders,
    // and the drag keeps column ids, not elements.
    var colDrag = null;

    function dragSort(container, selector, axis, scroller) {
        function itemAt(x, y) {
            var hit = document.elementFromPoint(x, y);
            var item = hit && hit.closest ? hit.closest(selector) : null;
            return item && container.contains(item) ? item : null;
        }

        function clearMarks() {
            Array.prototype.forEach.call(
                container.querySelectorAll(".pl-drop-before, .pl-drop-after, .pl-drag-src"),
                function (n) { n.classList.remove("pl-drop-before", "pl-drop-after", "pl-drag-src"); });
        }

        function finish(drop) {
            var d = colDrag;
            colDrag = null;
            document.removeEventListener("pointermove", onMove);
            document.removeEventListener("pointerup", onUp);
            document.removeEventListener("pointercancel", onCancel);
            document.removeEventListener("keydown", onKey);
            document.body.classList.remove("pl-col-dragging");
            clearMarks();
            if (d && d.active) {
                // The click that follows the drag isn't a sort or a checkbox toggle.
                var swallow = function (e) { e.stopPropagation(); e.preventDefault(); };
                window.addEventListener("click", swallow, true);
                setTimeout(function () { window.removeEventListener("click", swallow, true); }, 0);
                if (drop && d.target) {
                    moveCol(d.id, d.target, d.after);
                }
            }
            applyPending();
        }

        function onMove(e) {
            var d = colDrag;
            if (!d) {
                return;
            }
            if (!d.active) {
                if (Math.abs(e.clientX - d.x) + Math.abs(e.clientY - d.y) < 6) {
                    return;
                }
                d.active = true;
                document.body.classList.add("pl-col-dragging");
                var sel = window.getSelection && window.getSelection();
                if (sel) {
                    sel.removeAllRanges();
                }
            }
            e.preventDefault();
            var sc = scroller();
            if (sc) {
                var r = sc.getBoundingClientRect();
                var p = axis === "x" ? e.clientX : e.clientY;
                var lo = axis === "x" ? r.left : r.top;
                var hi = axis === "x" ? r.right : r.bottom;
                var step = p < lo + 30 ? -12 : (p > hi - 30 ? 12 : 0);
                if (axis === "x") {
                    sc.scrollLeft += step;
                } else {
                    sc.scrollTop += step;
                }
            }
            clearMarks();
            var src = container.querySelector(selector.replace("[data-col]", '[data-col="' + d.id + '"]'));
            if (src) {
                src.classList.add("pl-drag-src");
            }
            var item = itemAt(e.clientX, e.clientY);
            var id = item ? item.getAttribute("data-col") : null;
            if (!item || id === d.id) {
                d.target = null;
                return;
            }
            var box = item.getBoundingClientRect();
            d.after = axis === "x" ? e.clientX > box.left + box.width / 2
                : e.clientY > box.top + box.height / 2;
            d.target = id;
            item.classList.add(d.after ? "pl-drop-after" : "pl-drop-before");
        }

        function onUp() { finish(true); }
        function onCancel() { finish(false); }
        function onKey(e) {
            if (e.key === "Escape" && colDrag && colDrag.active) {
                e.preventDefault();
                finish(false);
            }
        }

        container.addEventListener("pointerdown", function (e) {
            // Touch scrolls, so it drags only from a list row's handle
            // (touch-action: none), and starts at once.
            if (colDrag || e.button !== 0 || !e.target.closest) {
                return;
            }
            var handle = e.target.closest(".pl-drag-handle");
            var touch = e.pointerType === "touch";
            if (touch && !handle) {
                return;
            }
            var item = e.target.closest(selector);
            if (!item || !container.contains(item) || e.target.closest("input")) {
                return;
            }
            colDrag = { id: item.getAttribute("data-col"), x: e.clientX, y: e.clientY,
                active: touch, target: null, after: false };
            if (touch) {
                e.preventDefault();
                document.body.classList.add("pl-col-dragging");
                item.classList.add("pl-drag-src");
                try {
                    handle.setPointerCapture(e.pointerId);
                } catch (err) {
                    // Capture is only a nicety; document listeners still hear it.
                }
            }
            document.addEventListener("pointermove", onMove);
            document.addEventListener("pointerup", onUp);
            document.addEventListener("pointercancel", onCancel);
            document.addEventListener("keydown", onKey);
        });
    }

    // Live updates

    function formatAge(s) {
        s = Math.max(0, Math.round(s));
        if (s < 60) {
            return s + "s";
        }
        if (s < 3600) {
            return Math.floor(s / 60) + "m " + (s % 60) + "s";
        }
        return Math.floor(s / 3600) + "h " + Math.floor((s % 3600) / 60) + "m";
    }

    function showStatus() {
        var age = payload && payload.at ? (Date.now() - receivedAt) / 1000 : null;
        var since = age === null ? "" : "Updated " + formatAge(age) + " ago.";
        var s = state.state;
        var text;
        var badge;
        if (paused) {
            s = "paused";
            badge = "[paused]";
            text = "Paused. " + since;
        } else if (conn === "failed") {
            s = "offline";
            badge = "[offline]";
            text = connInfo.code === 4429
                ? "Too many live pages open from your IP. Close a few tabs and reload."
                : connInfo.code === 4404
                    ? "This town's player list is no longer available. Reload to check again."
                    : "Live updates disconnected. Reload to reconnect.";
        } else if (conn === "reconnecting") {
            s = "unknown";
            badge = "[reconnecting]";
            text = "Connection lost — reconnecting…" + (since ? " " + since : "");
        } else if (s === "live") {
            if (age !== null && age > STALE_S) {
                s = "stale";
                badge = "[stale]";
                text = "No updates for " + formatAge(age) + ".";
            } else {
                badge = "[live]";
                text = since;
            }
        } else if (s === "offline") {
            badge = "[offline]";
            text = (state.reason || "Town is not responding.") + (since ? " " + since : "");
        } else if (s === "disconnected") {
            badge = "[bot offline]";
            text = (state.reason || "Bot is offline.") + (since ? " " + since : "");
        } else {
            badge = "[waiting]";
            text = "Loading players…";
        }
        if (structPending) {
            text += " Row order update waiting.";
        }
        statusEl.setAttribute("data-state", s);
        statusEl.textContent = text;
        badgeEl.setAttribute("data-state", s);
        badgeEl.textContent = badge;
    }

    // A row order held back while the pointer was over the table (or a column
    // drag or the columns panel was open), now that it isn't.
    function applyPending() {
        if (structPending && !holdStructure()) {
            render(false);
            showStatus();
        }
    }

    function receiveHistory(h) {
        if (!h || h.range !== view.range) {
            return;
        }
        history = h;
        render(false);
    }

    // The payload as sent changed: show it.
    function receive(age) {
        payload = expand(wire);
        receivedAt = Date.now() - (age || 0) * 1000;
        render(false);
        showStatus();
    }

    function parseSeq(d) {
        return typeof d.seq === "number" ? d.seq : null;
    }

    var handlers = {
        // A history goes to the table's graphs, the town's or both, by its range.
        history: function (d) {
            var h = decodeHistory(d.payload);
            if (!h) {
                return;
            }
            // An old history (nobody watched this range for a while): shown
            // as loading until the bot's next one comes as a delta.
            h.stale = !!d.stale;
            if (h.range === view.range) {
                lastHistorySeq = parseSeq(d);
                receiveHistory(h);
            }
            if (h.range === view.townRange) {
                lastTownHistorySeq = parseSeq(d);
                townHistory = h;
                renderTown();
            }
        },
        history_delta: function (d) {
            var p = d.payload;
            if (!p) {
                return;
            }
            var missed = false;
            var merged = null;
            // Each of ours it follows: null when it's already in ours, false when we missed one.
            function follow(h, seq) {
                if (seq !== null && d.seq <= seq) {
                    return null; // Already in the whole history we got
                }
                if (seq === null || d.base !== seq || !h || h.range !== p.range) {
                    missed = true;
                    return null;
                }
                if (!merged || merged.from !== h) {
                    merged = { from: h, to: mergeHistory(h, p) };
                }
                return merged.to;
            }
            var table = p.range === view.range ? follow(history, lastHistorySeq) : null;
            var town = p.range === view.townRange ? follow(townHistory, lastTownHistorySeq) : null;
            if (missed) {
                resync();
                return;
            }
            if (town) {
                lastTownHistorySeq = d.seq;
                townHistory = town;
                if (!table) {
                    renderTown();
                }
            }
            if (table) {
                lastHistorySeq = d.seq;
                receiveHistory(table);
            }
        },
        // The history we have (we passed its number when connecting) has gone
        // stale since: shown as loading until the bot's next one, which comes
        // as a delta.
        history_stale: function (d) {
            function mark(h, seq, range) {
                if (!h || h.range !== d.range || range !== d.range || seq !== d.seq) {
                    return false;
                }
                h.stale = true;
                return true;
            }
            var table = mark(history, lastHistorySeq, view.range);
            var town = mark(townHistory, lastTownHistorySeq, view.townRange);
            if (town && !table) {
                renderTown();
            }
            if (table) {
                receiveHistory(history);
            }
        },
        snapshot: function (d) {
            if (!d.payload) {
                return;
            }
            lastSeq = parseSeq(d);
            wire = decodePayload(d.payload);
            receive(d.age);
        },
        delta: function (d) {
            if (lastSeq !== null && d.seq <= lastSeq) {
                return; // Already in the whole payload we got
            }
            if (lastSeq === null || d.base !== lastSeq || !wire || !d.payload) {
                resync();
                return;
            }
            lastSeq = d.seq;
            wire = Array.isArray(d.payload.rows) ? mergePayload(wire, d.payload) : applyDelta(wire, d.payload);
            receive(d.age);
        },
        status: function (d) {
            state = d;
            showStatus();
        },
    };

    function connect() {
        if (paused || !window.WebSocket || !window.rfSocket) {
            return;
        }
        if (!sock) {
            sock = window.rfSocket({
                // The payload we have (`seq`) and our ranges' histories
                // (`range_seq`, `town_range_seq`) aren't sent again: the site
                // sends only what's newer, if anything.
                url: function () {
                    var params = ["proto=" + PROTO];
                    if (view.range !== DEFAULT_RANGE) {
                        params.push("range=" + view.range);
                        if (lastHistorySeq !== null && history && history.range === view.range) {
                            params.push("range_seq=" + lastHistorySeq);
                        }
                    }
                    if (view.townRange !== DEFAULT_RANGE) {
                        params.push("town_range=" + view.townRange);
                        if (lastTownHistorySeq !== null && townHistory && townHistory.range === view.townRange) {
                            params.push("town_range_seq=" + lastTownHistorySeq);
                        }
                    }
                    if (lastSeq !== null && wire) {
                        params.push("seq=" + lastSeq);
                    }
                    return main.getAttribute("data-events") + "?" + params.join("&");
                },
                onMessage: function (type, d) {
                    var fn = handlers[type];
                    if (!fn) {
                        return;
                    }
                    try {
                        fn(d);
                    } catch (err) {
                        // Ignore a bad message
                    }
                },
                onState: function (s, info) {
                    // A connection's payload and histories follow from ours (the
                    // numbers in the URL): nothing, a delta from ours, or whole.
                    conn = s;
                    connInfo = info;
                    showStatus();
                },
            });
        }
        if (!sock.isRunning()) {
            conn = "connecting";
            sock.start();
        }
    }

    function disconnect() {
        if (sock) {
            sock.stop();
        }
    }

    // We missed an update: a new connection starts with the whole payload and history.
    function resync() {
        if (sock && sock.isRunning()) {
            sock.restart();
        }
    }

    document.addEventListener("visibilitychange", function () {
        if (document.hidden) {
            clearTimeout(hiddenTimer);
            hiddenTimer = setTimeout(disconnect, HIDDEN_CLOSE_MS);
        } else {
            clearTimeout(hiddenTimer);
            hiddenTimer = null;
            // A refused page stays stopped until it's reloaded or resumed.
            if (conn !== "failed") {
                connect();
            }
        }
    });

    wrapEl.addEventListener("pointerenter", function (e) {
        if (e.pointerType === "mouse") {
            pointerInTable = true;
        }
    });
    wrapEl.addEventListener("pointerleave", function () {
        pointerInTable = false;
        applyPending();
    });

    // The bar's buttons

    pauseBtn.hidden = false;
    pauseBtn.addEventListener("click", function () {
        paused = !paused;
        pauseBtn.textContent = paused ? "[resume]" : "[pause]";
        if (paused) {
            disconnect();
        } else {
            connect();
        }
        showStatus();
    });

    function flash(btn, text) {
        var before = btn.textContent;
        btn.textContent = text;
        setTimeout(function () { btn.textContent = before; }, 1500);
    }

    function copy(text, btn) {
        if (!navigator.clipboard) {
            flash(btn, "[failed]");
            return;
        }
        navigator.clipboard.writeText(text).then(function () { flash(btn, "[copied!]"); },
            function () { flash(btn, "[failed]"); });
    }

    linkBtn.hidden = false;
    linkBtn.addEventListener("click", function () { copy(window.location.href, linkBtn); });

    // Start

    document.documentElement.classList.add("pl-js");
    syncTownLinks(window.location.search.slice(1));
    buildControls();
    dragSort(wrapEl, "th[data-col]", "x", function () { return scrollEl; });
    dragSort(colsPanel, "li[data-col]", "y", function () { return colsPanel; });
    render(true);
    showStatus();
    setInterval(showStatus, 1000);
    connect();
})();
