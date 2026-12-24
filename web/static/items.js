// The item reference at /items and /items/<slug> (web/items.py).
//
// The page's #it-data has the config: the packed item file's URL (`data`, see
// bot/itemref.py for its keys), the bot's towns, the town in the URL, the item
// to open (`item`, its slug), and the live socket's path (`events`), which
// sends each town's stock and answers viewer lookups.
//
// Stock and the viewer's characters come only from the socket; until they do,
// the page is a plain reference: no stock columns, no "can equip".
(function () {
    "use strict";

    const $ = id => document.getElementById(id);
    const CFG = JSON.parse($("it-data").textContent);
    const CATS = ["All", "Raw Materials", "Materials", "Armor", "Weapons", "Accessories", "Gems", "Pets", "Pet Eggs",
        "Boats", "Food", "Potions", "Cosmetics", "Scrolls", "Keepsakes", "Oddities", "Other"];
    const TIER_CATS = new Set(["Armor", "Weapons"]);
    // The gear sets the tiers view shows one at a time. A material number says both the set and
    // the tier: the metals are 1-28, then each class line has 8, in this order (RavenNest's
    // ItemLines). Event outfits' colors start at 1000. A line newer than this list is named
    // after its first tier.
    const METALS = 28, LINE_TIERS = 8, EVENT_COLORS = 1000;
    const LINES = ["Mage", "Healer", "Ranger", "Melee", "Tank", "Rogue", "Barbarian", "Samurai", "Paladin",
        "Dark Knight", "Witch Hunter", "Monk", "Beastmaster"];
    const setId = name => name.toLowerCase().replace(/ /g, "-");
    const COMBAT = ["Attack", "Defense", "Strength", "Health", "Magic", "Ranged", "Healing", "Slayer"];
    const PROFESSIONS = ["Crafting", "Alchemy", "Cooking", "Gathering", "Mining", "Woodcutting", "Fishing", "Farming",
        "Sailing", "Taming"];
    const TOWNS = (CFG.towns || []).slice();

    const fmt = n => Math.round(n).toLocaleString("en-US");
    const esc = s => String(s).replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
    const words = s => s.replace(/([a-z])([A-Z])/g, "$1 $2");
    const skill = s => s.toLowerCase();
    function dur(s) { return s >= 3600 ? (s / 3600).toFixed(s % 3600 ? 1 : 0) + " h" : s >= 60 ? Math.round(s / 60) + " min" : s + " s"; }
    function ago(s) { return s < 60 ? Math.max(0, Math.round(s)) + "s" : s < 3600 ? Math.round(s / 60) + " min" : Math.round(s / 3600) + " h"; }

    // ---- drawing: HTML strings patched into the page in place ----
    // A live update must not disturb what the reader is doing, so the elements
    // already there stay (with their focus, typed text and scroll) and only
    // what differs changes. Siblings that come and go carry a `data-k` key.
    const keyOf = n => n.nodeType === 1 ? n.getAttribute("data-k") : null;
    function morph(from, to) {
        if (from.nodeType !== 1) { if (from.nodeValue !== to.nodeValue) from.nodeValue = to.nodeValue; return; }
        for (const a of to.attributes) if (from.getAttribute(a.name) !== a.value) from.setAttribute(a.name, a.value);
        // `style` is only ever set from here (the CSP allows no style attributes in the HTML).
        for (const a of [...from.attributes]) if (a.name !== "style" && !to.hasAttribute(a.name)) from.removeAttribute(a.name);
        morphChildren(from, to);
    }
    function morphChildren(from, to) {
        const want = [...to.childNodes], wanted = new Set(want.map(keyOf)), keyed = new Map();
        for (const n of [...from.childNodes]) {
            const k = keyOf(n);
            if (k == null) continue;
            if (wanted.has(k)) keyed.set(k, n); else n.remove();
        }
        let at = from.firstChild;
        for (const w of want) {
            const k = keyOf(w);
            const m = k != null ? keyed.get(k) : at && keyOf(at) == null ? at : null;
            if (!m || m.nodeName !== w.nodeName) { from.insertBefore(w, at); continue; }
            // One row that moved down: take it out of the way rather than move all the others up past it.
            if (at && m === at.nextSibling) { from.appendChild(at); at = m; }
            if (m === at) at = at.nextSibling; else from.insertBefore(m, at);
            morph(m, w);
        }
        while (at) { const next = at.nextSibling; at.remove(); at = next; }
    }
    const drawn = new WeakMap();
    function draw(el, html, fresh) {
        if (fresh) el.innerHTML = html;
        else if (drawn.get(el) !== html) {
            const t = document.createElement("template"), focused = document.activeElement;
            t.innerHTML = html;
            morphChildren(el, t.content);
            // Moving an element drops its focus.
            if (focused && focused !== document.activeElement && el.contains(focused)) focused.focus({ preventScroll: true });
        }
        drawn.set(el, html);
    }
    const barHeight = () => document.querySelector(".top-bar").offsetHeight;
    // Runs `fn`, which redraws, and keeps the rows on screen where they were.
    function keepPlace(fn) {
        if (window.scrollY <= 0) { fn(); return; }
        const top = barHeight(), seen = [];
        for (const r of document.querySelectorAll("#view tbody tr, #view .tile")) {
            const b = r.getBoundingClientRect();
            if (b.top >= window.innerHeight) break;
            if (b.bottom > top) seen.push([r, b.top]);
        }
        fn();
        const moved = seen.filter(([r]) => r.isConnected).map(([r, t]) => r.getBoundingClientRect().top - t);
        const mid = [...moved].sort((a, b) => a - b)[moved.length >> 1];
        // Hold the topmost row that moved along with the rest (they can differ a little: a
        // lookup makes some rows taller). Rows that moved far apart were sorted anew: then
        // the page stays where it is.
        const along = moved.filter(d => Math.abs(d - mid) < 200);
        if (along.length * 2 >= moved.length && along[0]) window.scrollBy(0, along[0]);
    }
    // Back to the list's first row, if the page is scrolled past it.
    function toListTop() {
        const y = $("view").getBoundingClientRect().top + window.scrollY - barHeight();
        if (window.scrollY > y) window.scrollTo(0, y);
    }

    // Phones and small windows get three columns: item, stock, credits.
    const narrow = window.matchMedia("(max-width: 900px)");

    let ITEMS = [];
    const byName = new Map();
    const bySlug = new Map();
    // What a failed try gives (burned food) -> the item that was tried.
    const failedFrom = new Map();

    // ---- item data ----
    const STAT_LABEL = k => k.replace(/_BONUS$/, "").toLowerCase().replace(/_/g, " ");
    function stats(it) {
        if (!it.gs) return [];
        return it.gs.split(";").filter(Boolean).map(p => {
            const [k, v] = p.split(":");
            return { k, v: parseFloat(v), pct: v.endsWith("%") };
        });
    }
    const pctStr = s => `${s.v > 0 ? "+" : ""}${s.v}%`;
    const statStr = s => (s.pct ? `${pctStr(s)} ` : `${s.v} `) + STAT_LABEL(s.k);
    // The set an armor piece or weapon is in: "metal", a class line, or "other" (one-offs).
    const SET_NAMES = new Map([["metal", "Metal"], ...LINES.map(n => [setId(n), n]), ["other", "Other"]]);
    function setOf(it, raw) {
        if (it.mv < 1 || it.mv >= EVENT_COLORS || !it.slot) return "other";
        if (it.mv <= METALS) return "metal";
        const i = Math.floor((it.mv - METALS - 1) / LINE_TIERS);
        if (LINES[i]) return setId(LINES[i]);
        const first = raw.I.filter(o => o.mv > METALS + i * LINE_TIERS).sort((a, b) => a.mv - b.mv)[0];
        const name = words(raw.M[first.m]);
        SET_NAMES.set(setId(name), name);
        return setId(name);
    }
    function unpack(raw) {
        ITEMS = raw.I.map(o => ({ ...o, c: raw.C[o.c], t: o.t != null ? raw.T[o.t] : null, m: o.m != null ? raw.M[o.m] : null,
            mv: o.mv || 0, sb: !!o.sb }));
        for (const it of ITEMS) {
            it.key = it.n.toLowerCase();
            it.redeem = !it.sb && it.p > 0;
            it.st = stats(it);
            const mn = it.m ? words(it.m) : "";
            it.slot = mn && it.n.startsWith(mn + " ") ? it.n.slice(mn.length + 1) : null;
            it.set = TIER_CATS.has(it.c) ? setOf(it, raw) : null;
            it.req = it.rq ? { skill: it.rq[0], level: it.rq[1] } : null;
            it.main = it.st.filter(s => !s.pct).reduce((a, s) => a + s.v, 0);
            it.blob = it.key + " " + (it.gs || "").toLowerCase().replace(/_/g, " ") + " "
                + (it.ef || []).map(e => words(e[0]).toLowerCase()).join(" ")
                + (it.set && it.set !== "other" ? " " + SET_NAMES.get(it.set).toLowerCase() : "");
            byName.set(it.key, it);
            bySlug.set(it.u, it);
            if (it.fl) failedFrom.set(it.fl[0].toLowerCase(), it);
        }
        havePics = ITEMS.some(it => it.im);
        document.body.classList.toggle("pics", havePics);
    }
    // An item's picture (bot/itempictures.py) on its tile: the small one, or the window's. An
    // item without one gets the bare tile; with no pictures at all the page leaves no room.
    let havePics = false;
    const pic = (it, big) => !havePics ? "" : it && it.im
        ? `<img class="pic" src="/items/img/${esc(it.im)}-${big ? 256 : 80}.webp" alt="" ${big ? "" : `loading="lazy" `}decoding="async">`
        : `<span class="pic"></span>`;
    // Which slot an item fills on a character: melee weapons, bows and staves apart. Hoods,
    // hats and masks go where a helmet does; looks are worn over gear, so they fill none.
    function wearSlot(it) {
        if (!it.t || it.c === "Cosmetics") return null;
        if (/^(Hat|Mask|HeadCovering)$/.test(it.t)) return "Helmet";
        if (/Sword|Axe|Spear|Katana|Dagger/.test(it.t)) return "melee";
        return { TwoHandedBow: "bow", TwoHandedStaff: "staff" }[it.t]
            || (["Helmet", "Chest", "Leggings", "Gloves", "Boots", "Shield", "Ring", "Amulet"].includes(it.t) ? it.t : null);
    }

    // ---- stock: town -> {n: Map(item key -> count), coins, at (local ms)} ----
    const STOCK = new Map();
    const params = new URLSearchParams(location.search);
    let town = TOWNS.includes((params.get("town") || "").toLowerCase()) ? params.get("town").toLowerCase() : (TOWNS[0] || "");
    const stockKnown = () => STOCK.has(town);
    function stockIn(it, t) { const s = STOCK.get(t); return s ? s.n.get(it.key) || 0 : 0; }
    const stock = it => stockIn(it, town);

    // ---- who is viewing: from the lookup the socket answers ----
    // user: {login, credits (only with a signed link), chars: [{i, name, combat, town, lv: {Skill: n},
    //        worn: {slot: item key}, inv: {item key: count}}]}
    const who = { login: params.get("u") || "", key: params.get("k") || "", charIndex: +params.get("c") || 0,
        user: null, char: null, loading: false, error: "" };
    function canEquip(it) {
        if (!it.req) return true;
        if (!who.char) return null;
        return levelFor(it) >= it.req.level;
    }
    // The chosen character's level for what an item needs. Healing counts for magic gear.
    function levelFor(it) {
        const lv = who.char.lv, s = it.req.skill;
        return Math.max(lv[s] || 0, s === "Magic" ? lv.Healing || 0 : 0);
    }
    // The credits to check prices against: what the reader typed (kept for the tab, so a
    // reload doesn't lose it), else what the bot said for a signed !stock all link. A
    // fresh link's count replaces what was typed before it.
    const TYPED_KEY = "rf-items-credits";
    let typed = null;
    try { if (!who.key) typed = parseCredits(sessionStorage.getItem(TYPED_KEY) || ""); } catch (e) { /* no storage */ }
    function parseCredits(s) { const d = s.replace(/\D/g, "").slice(0, 12); return d ? +d : null; }
    function setCredits(n) {
        typed = n;
        try { n == null ? sessionStorage.removeItem(TYPED_KEY) : sessionStorage.setItem(TYPED_KEY, n); } catch (e) { /* no storage */ }
    }
    const credits = () => typed != null ? typed : who.user && who.user.credits != null ? who.user.credits : null;
    // Both places to type them (the viewer box and an item's buy box) show the same count.
    const creditsInput = `<label data-k="credits">credits <input type="text" class="cred" inputmode="numeric" placeholder="how many?" autocomplete="off" maxlength="15"></label>`;
    function fillCredits() {
        const n = credits();
        for (const i of document.querySelectorAll(".cred")) if (i !== document.activeElement) i.value = n != null ? fmt(n) : "";
    }
    function wornFor(it) { const s = wearSlot(it); return s && who.char && who.char.worn[s] ? byName.get(who.char.worn[s]) : null; }
    function owns(it) {
        if (!who.char) return 0;
        const worn = Object.values(who.char.worn).filter(k => k === it.key).length;
        return (who.char.inv[it.key] || 0) + worn;
    }
    const isWorn = it => !!who.char && Object.values(who.char.worn).includes(it.key);

    function renderViewer() {
        const v = $("viewer");
        if (!CFG.lookup) { v.hidden = true; return; }
        v.hidden = false;
        let facts = "";
        if (who.loading) facts = `<div class="facts muted">looking up ${esc(who.login)}'s characters…</div>`;
        else if (who.error) facts = `<div class="facts muted">${esc(who.error)}</div>`;
        else if (who.login && who.user && !who.char) facts = `<div class="facts muted">No Ravenfall characters for ${esc(who.login)}.</div>`;
        else if (who.char) {
            const c = who.char;
            const combat = COMBAT.map(s => `<span class="lv"><span class="sk sk-${s}">${skill(s)}</span>${c.lv[s] || 0}</span>`).join("");
            const prof = PROFESSIONS.filter(s => c.lv[s] != null)
                .map(s => `<span class="lv"><span class="sk">${skill(s)}</span>${c.lv[s]}</span>`).join("");
            const open = !narrow.matches || state.levels;
            facts = `<div class="facts">
                ${narrow.matches ? `<button type="button" class="more" id="levels" aria-expanded="${open}">${open ? "▾" : "▸"} levels</button>` : ""}
                ${open ? `<span class="lvs">${combat}</span>` : ""}</div>${open ? `<div class="facts muted"><span class="lvs">${prof}</span></div>` : ""}`;
        }
        const opts = who.user ? who.user.chars.map(c =>
            `<option value="${c.i}"${who.char === c ? " selected" : ""}>#${c.i} ${esc(c.name)} · combat ${c.combat}${c.town ? " · in " + esc(c.town) : ""}</option>`).join("") : "";
        draw(v, `<div class="row">
            <label>viewing as <input id="login" placeholder="twitch username" value="${esc(who.login)}" autocomplete="off" spellcheck="false" maxlength="25"></label>
            ${who.user && who.user.chars.length ? `<select id="char" data-k="char" aria-label="character">${opts}</select>` : ""}
            ${who.login ? `<button type="button" class="x" id="clear" data-k="clear">clear</button>` : ""}
            ${creditsInput}
        </div>${facts}`);
        // Drawing leaves what was typed or picked alone.
        const login = $("login");
        if (login !== document.activeElement) login.value = who.login;
        if ($("char") && who.char) $("char").value = who.char.i;
        fillCredits();
    }

    function lookUp(login) {
        login = login.trim().replace(/^@/, "").toLowerCase();
        if (login !== who.login) who.key = "";
        who.login = login; who.user = null; who.char = null; who.error = ""; who.loading = !!login;
        syncUrl();
        if (login && !sendLookup()) { who.loading = false; who.error = "Can't look up characters while disconnected."; }
        redrawViewer();
    }
    // Who is viewing changed: everything that compares with them, in place.
    function redrawViewer() { keepPlace(() => { renderViewer(); render(); }); refreshItem(); }
    function sendLookup() {
        return !!sock && sock.send({ type: "lookup", login: who.login, k: who.key || undefined });
    }
    function onViewer(d) {
        if (!d || (d.login || "") !== who.login) return;
        who.loading = false;
        who.error = d.error || "";
        who.user = d.error ? null : d;
        if (who.user) {
            who.user.chars = who.user.chars || [];
            who.char = who.user.chars.find(c => c.i === who.charIndex) || who.user.chars[0] || null;
            if (who.user.credits == null) who.key = "";
        }
        syncUrl(); redrawViewer();
    }

    // ---- list ----
    const ROWS_STEP = 250, TILES_STEP = 600;
    // The views: the list, the grid (every item's picture, the default), and the tiers (Armor
    // and Weapons: one gear set, a row a tier). The tiers came first, as `view=grid`, so they
    // keep that in links, and the grid is `tiles`. `browse` is the view of the two that work on
    // every tab, for tabs without tiers.
    const VIEW_PARAMS = { list: "list", grid: "tiles", tiers: "grid" }, DEFAULT_VIEW = "grid";
    const state = {
        cat: "All", q: "", inStock: params.has("stock") ? params.get("stock") === "1" : !!params.get("town"),
        redeemOnly: false, equipOnly: false, other: params.get("other") === "1", view: DEFAULT_VIEW, browse: DEFAULT_VIEW,
        set: (params.get("set") || "metal").toLowerCase(),
        sort: { k: "default", d: 1 }, showZero: {}, levels: false,
        // Rows drawn of each part of the list (in stock, and the group that isn't), and
        // the items each part had when last drawn, in order.
        limit: {}, had: {}, rows: {},
    };
    const catParam = (params.get("cat") || "").toLowerCase();
    for (const c of CATS) if (c.toLowerCase().replace(/ /g, "-") === catParam) state.cat = c;
    function setView(v) { state.view = v; if (v !== "tiers") state.browse = v; }
    for (const v in VIEW_PARAMS) if (params.get("view") === VIEW_PARAMS[v]) setView(v);
    const inStockOn = () => state.inStock && stockKnown();

    function visible(it) {
        if (!state.other && it.c === "Other" && !state.q) return false;
        if (state.redeemOnly && !it.redeem) return false;
        if (state.equipOnly && canEquip(it) === false) return false;
        if (state.q) {
            const ws = state.q.toLowerCase().split(/\s+/).filter(Boolean);
            if (!ws.every(w => it.blob.includes(w))) return false;
        }
        return true;
    }
    // The chance that a try at `it` fails at a level of its skill (RavenNest's CalculateSuccessRate).
    function failChance(it, level) {
        const [, min, max, fixed] = it.fl;
        return 1 - (fixed ? Math.max(min, max) : Math.min(max, min + 0.95 * (1 - Math.exp(-0.01 * (level - it.cr[1])))));
    }
    // The level from which it never fails, or null when there's none.
    function sureLevel(it) {
        const [, min, max, fixed] = it.fl;
        return fixed || max < 1 || max - min >= 0.95 ? null : it.cr[1] + Math.ceil(-100 * Math.log(1 - (max - min) / 0.95));
    }
    const burns = it => it.fl[0].startsWith("Burned ");
    const chanceStr = x => x <= 0 ? "never" : x < 0.01 ? "under 1%" : Math.round(x * 100) + "%";
    const MAKE_COMMANDS = { Cooking: "!cook", Alchemy: "!brew" };
    function reqHtml(it) {
        if (!it.req) return "";
        const ok = canEquip(it);
        return `<span class="req ${ok === false ? "no" : ok ? "yes" : ""}"><span class="sk sk-${it.req.skill}">${skill(it.req.skill)}</span><span class="lvl">${it.req.level}</span></span>`;
    }
    function sourceHtml(it) {
        if (it.req) return reqHtml(it);
        if (it.dr) return `<span class="src">${skill(it.dr[0])} ${it.dr[1]}</span>`;
        if (it.cr && it.cr[0]) return `<span class="src">${skill(it.cr[0])} ${it.cr[1]}</span>`;
        const tried = failedFrom.get(it.key);
        if (tried) return sourceHtml(tried);
        if (it.rd) return `<span class="src">${it.rd[0] ? "raid tier " + it.rd[0] : "raid drop"}</span>`;
        return "";
    }
    function effectStr(e) { return `<b>${e[2] ? "+" + Math.round(e[2] * 100) + "%" : ""}</b> ${words(e[0]).toLowerCase()}${e[1] ? " · " + dur(e[1]) : ""}`; }
    const deltaHtml = d => `<span class="${d > 0 ? "up" : d < 0 ? "down" : "muted"}">${d > 0 ? "▲+" : d < 0 ? "▼" : "="}${d || ""}</span>`;
    function summary(it) {
        if (it.st.length) {
            const worn = wornFor(it);
            const flat = it.st.filter(s => !s.pct), pct = it.st.filter(s => s.pct);
            const delta = worn && worn !== it ? it.main - worn.main : null;
            return flat.map(s => `<b>${s.v}</b> ${STAT_LABEL(s.k).replace("melee ", "")}`).join(" ")
                + (delta != null ? " " + deltaHtml(delta) : "")
                + (pct.length ? " · " + pct.map(statStr).join(", ") : "");
        }
        if (it.ef) return it.ef.map(effectStr).join(", ");
        if (it.d) return esc(it.d);
        if (it.ui) return "used in " + it.ui.slice(0, 3).map(esc).join(", ") + (it.ui.length > 3 ? "…" : "");
        return "";
    }
    function sortRows(rows) {
        const { k, d } = state.sort;
        const key = {
            default: it => [CATS.indexOf(it.c), it.req ? it.req.level : it.lv, it.key],
            name: it => it.key,
            req: it => it.req ? it.req.level : it.dr ? it.dr[1] : it.cr ? it.cr[1] : -1,
            stats: it => it.main, stock: it => stock(it), price: it => it.redeem ? it.p : -1, own: it => owns(it),
        }[k];
        const cmp = (x, y) => Array.isArray(x)
            ? (x[0] - y[0] || x[1] - y[1] || x[2].localeCompare(y[2]))
            : (x < y ? -1 : x > y ? 1 : 0);
        return rows.sort((a, b) => cmp(key(a), key(b)) * d || a.key.localeCompare(b.key));
    }
    // A phone row's second line: what matters of the columns it has no room for
    // (percentage bonuses, the category and the copy button are in the item window).
    function subHtml(it) {
        const parts = [sourceHtml(it)];
        if (it.st.length) {
            const worn = wornFor(it), d = worn && worn !== it ? it.main - worn.main : null;
            parts.push(it.st.filter(s => !s.pct).map(s => `${STAT_LABEL(s.k).replace("melee ", "")} ${s.v}`).join(" · ")
                + (d != null ? " " + deltaHtml(d) : ""));
        } else if (it.ef) parts.push(it.ef.map(effectStr).join(", "));
        if (it.sb) parts.push(`<span class="down">soulbound</span>`);
        const o = owns(it);
        if (o) parts.push(`<span class="own">have ${fmt(o)}</span>`);
        return parts.filter(Boolean).join(" · ");
    }
    function row(it) {
        const known = stockKnown(), s = stock(it), cr = credits(), small = narrow.matches;
        const cant = cr != null && it.redeem && it.p > cr;
        const cls = [known && !s ? "zero" : "", cant ? "cant" : "", canEquip(it) === false ? "noequip" : ""].filter(Boolean).join(" ");
        const name = `${pic(it)}<a href="${itemHref(it)}" data-open="${esc(it.key)}">${esc(it.n)}</a>${isWorn(it) ? `<span class="eq" title="worn">E</span>` : ""}`;
        const nums = (known ? `<td class="num stock">${s ? `<b class="${s < 5 ? "low" : ""}">${fmt(s)}</b>` : "0"}</td>` : "")
            + `<td class="num price">${it.redeem ? fmt(it.p) : "–"}</td>`;
        const open = `<tr data-k="${esc(it.key)}" data-open="${esc(it.key)}" class="${cls}">`;
        if (small) {
            const sub = subHtml(it);
            return `${open}<td class="name">${name}${sub ? `<div class="sub">${sub}</div>` : ""}</td>${nums}</tr>`;
        }
        const o = owns(it);
        return `${open}<td class="name">${name}${it.sb ? `<span class="ichip bad">soulbound</span>` : ""}${state.cat === "All" || state.q ? ` <span class="muted">· ${esc(it.c)}</span>` : ""}</td>
            <td class="c-req">${sourceHtml(it)}</td>
            <td class="stats">${summary(it)}</td>
            ${nums}${who.char ? `<td class="num own">${o ? fmt(o) : ""}</td>` : ""}
            <td class="c-copy">${it.redeem && (!known || s) ? `<button type="button" class="copy" data-copy="${esc(it.key)}" title="copy !credits buy ${esc(it.key)} 1">copy</button>` : ""}</td></tr>`;
    }
    // An item in the grid: its picture and stock. The rest is in the hover card, and in the
    // item window.
    function tile(it) {
        const s = stock(it), n = fmt(s);
        const cls = ["tile", stockKnown() && !s ? "zero" : "", canEquip(it) === false ? "noequip" : ""].filter(Boolean).join(" ");
        return `<a class="${cls}" href="${itemHref(it)}" data-k="${esc(it.key)}" data-open="${esc(it.key)}" aria-label="${esc(it.n)}${stockKnown() ? `, ${n} in stock` : ""}">`
            + (it.im ? pic(it) : `<span class="nopic">${esc(it.n)}</span>`)
            + (isWorn(it) ? `<span class="eq">E</span>` : "")
            + (stockKnown() ? `<span class="n${n.length > 9 ? " long" : ""}">${n}</span>` : "") + "</a>";
    }
    // The rows (or the grid's tiles) of one part of the list, up to its limit. Scrolling near
    // the row after them (`moreSeen`) adds the next ones.
    let tiled = false;
    const step = () => tiled ? TILES_STEP : ROWS_STEP;
    const groupHtml = (attrs, text, ncol) => tiled ? `<button type="button" class="group" ${attrs}>${text}</button>`
        : `<tr class="group" ${attrs}><td colspan="${ncol}">${text}</td></tr>`;
    function partHtml(part, rows, ncol) {
        const had = state.had[part];
        let limit = state.limit[part] || step();
        if (had) {
            // Items that came into the list must not push out rows already shown.
            const kept = Math.min(limit, rows.filter(it => had.has(it.key)).length);
            let i = 0;
            for (let n = 0; n < kept; i++) if (had.has(rows[i].key)) n++;
            limit = Math.max(limit, i);
        }
        state.limit[part] = limit;
        state.had[part] = new Set(rows.map(it => it.key));
        state.rows[part] = rows;
        return rows.slice(0, limit).map(tiled ? tile : row).join("") + (rows.length > limit
            ? groupHtml(`data-k="@more-${part}" data-more="${part}"`, "loading more…", ncol)
            : "");
    }
    // Adds a part's next rows before its "loading more" row. Only those are drawn: redrawing
    // the whole list takes long enough to be felt while scrolling.
    function addRows(more) {
        const part = more.dataset.more, rows = state.rows[part], from = state.limit[part];
        const to = state.limit[part] = from + step();
        more.insertAdjacentHTML("beforebegin", rows.slice(from, to).map(tiled ? tile : row).join(""));
        if (rows.length <= to) more.remove();
    }
    // The rows or tiles the filters leave, and after them those that aren't in stock, folded.
    function bodyHtml(set, ncol) {
        const inCat = it => state.q || state.cat === "All" || it.c === state.cat && (!set || it.set === set);
        const rows = ITEMS.filter(it => inCat(it) && visible(it));
        const none = text => tiled ? `<p data-k="@none" class="empty">${text}</p>`
            : `<tr data-k="@none"><td colspan="${ncol}" class="empty">${text}</td></tr>`;
        if (!inStockOn()) return partHtml("main", sortRows(rows), ncol) || none("No items match.");
        const zero = sortRows(rows.filter(it => stock(it) === 0));
        let body = partHtml("main", sortRows(rows.filter(it => stock(it) > 0)), ncol) || none("Nothing in stock matches.");
        const zk = state.q ? "_q" : state.cat, open = state.showZero[zk];
        if (zero.length) {
            body += groupHtml(`data-k="@zero" data-zero="${esc(zk)}"`, `${open ? "▾" : "▸"} not in stock here (${fmt(zero.length)})`, ncol);
            if (open) body += partHtml("zero", zero, ncol);
        }
        return body;
    }
    const tilesHtml = set => `<div class="tiles" data-k="tiles">${bodyHtml(set, 0)}</div>`;
    function listHtml(set) {
        const small = narrow.matches;
        const cols = [["name", "item", "c-name"]];
        if (!small) cols.push(["req", "needs", "c-req"], ["stats", "stats / effect", "c-stats"]);
        if (stockKnown()) cols.push(["stock", "stock", "num c-stock"]);
        cols.push(["price", "credits", "num c-price"]);
        if (who.char && !small) cols.push(["own", "have", "num c-own"]);
        const head = cols.map(([k, l, cls]) => `<th class="${cls}" data-k="${k}" data-sort="${k}">${l}${state.sort.k === k ? ` <span class="arrow">${state.sort.d > 0 ? "▲" : "▼"}</span>` : ""}</th>`).join("")
            + (small ? "" : `<th class="c-copy" data-k="copy"></th>`);
        const ncol = cols.length + (small ? 0 : 1);
        return `<table class="list ${small ? "small" : "wide"}" data-k="list"><thead><tr>${head}</tr></thead><tbody>${bodyHtml(set, ncol)}</tbody></table>`;
    }
    function tiersHtml() {
        const items = ITEMS.filter(it => it.c === state.cat && it.set === state.set && visible(it));
        // The columns are the pieces' own names (a mage's Robe, a samurai's Yoroi), in the
        // order they're worn; of two for the same place, the one more tiers have comes first.
        const cnt = new Map(), rank = new Map();
        const worn = ["Helmet", "Chest", "Leggings", "Gloves", "Boots", "Shield"];
        const weapons = ["Sword", "2H Sword", "Katana", "Dagger", "Axe", "2H Axe", "Spear", "Bow", "Staff"];
        for (const it of items) {
            cnt.set(it.slot, (cnt.get(it.slot) || 0) + 1);
            const i = state.cat === "Armor" ? worn.indexOf(wearSlot(it)) : weapons.indexOf(it.slot);
            rank.set(it.slot, i < 0 ? 99 : i);
        }
        const slots = [...cnt.keys()].sort((a, b) => rank.get(a) - rank.get(b) || cnt.get(b) - cnt.get(a) || a.localeCompare(b));
        const tiers = [...new Set(items.map(it => it.mv))].sort((a, b) => a - b);
        const cell = new Map(items.map(it => [it.mv + "|" + it.slot, it]));
        const cr = credits(), known = stockKnown();
        // The best per column: the highest tier the character can equip, can buy (in stock
        // here, and affordable when credits are known), that beats what's worn. Only a piece of
        // the same set is compared: class gear trades armor for other bonuses.
        const best = new Set();
        if (who.char) {
            for (const sl of slots) {
                for (const mv of [...tiers].reverse()) {
                    const it = cell.get(mv + "|" + sl);
                    if (it && (!known || stock(it) > 0) && it.redeem && canEquip(it) && (cr == null || it.p <= cr)) {
                        const w = wornFor(it);
                        if (!w || w.set !== it.set || it.main > w.main) best.add(it.key);
                        break;
                    }
                }
            }
        }
        const rows = tiers.map(mv => {
            const any = items.find(it => it.mv === mv);
            const tierReq = items.find(it => it.mv === mv && it.req);
            const tierOk = slots.some(sl => { const it = cell.get(mv + "|" + sl); return it && canEquip(it) !== false; });
            const tds = slots.map(sl => {
                const it = cell.get(mv + "|" + sl);
                if (!it) return `<td class="na" data-k="${esc(sl)}"></td>`;
                const s = stock(it);
                const cls = [known ? (s >= 10 ? "lots" : s ? "has" : "none") : "", cr != null && it.p > cr ? "cant" : "",
                    canEquip(it) === false ? "locked" : "", best.has(it.key) ? "best" : "", isWorn(it) ? "worn" : ""].join(" ");
                return `<td class="cell ${cls}" data-k="${esc(sl)}" data-open="${esc(it.key)}">`
                    + pic(it) + (known ? `<span class="s">${s ? fmt(s) + "x" : "·"}</span>` : "")
                    + `<span class="p">${it.redeem ? `${fmt(it.p)}<span class="u">credit${it.p === 1 ? "" : "s"}</span>` : "–"}</span></td>`;
            }).join("");
            return `<tr data-k="${mv}" class="${tierOk ? "" : "tier-no"}"><th class="tier" scope="row">${esc(words(any.m))} <span class="rl">${tierReq ? tierReq.req.level : ""}</span></th>${tds}</tr>`;
        }).join("");
        const colSk = sl => { const it = items.find(x => x.slot === sl && x.req); return it ? it.req.skill : null; };
        const head = slots.map(sl => { const k = colSk(sl); return `<th>${esc(sl)}${k ? `<span class="colsk sk-${k}">${skill(k)}</span>` : ""}</th>`; }).join("");
        const legend = (known ? `<span class="l1"></span>in stock<span class="l2"></span>10+` : "")
            + (who.char ? `<span class="l3"></span>above your level<span class="l5">E</span> worn<span class="l4"></span>best you can get` : "");
        if (!rows) return `<p class="empty" data-k="none">No tiers match.</p>`;
        // The header is a table of its own: it sticks to the page, which it couldn't from
        // inside the box that scrolls sideways. `tiersLayout` gives both the same columns.
        return `<div class="ghead" id="ghead" data-k="ghead"><table class="grid" data-slots="${slots.length}"><thead><tr><th class="tier">tier · level</th>${head}</tr></thead></table></div>
            <div class="gbody" id="gbody" data-k="gbody"><table class="grid" data-slots="${slots.length}"><tbody>${rows}</tbody></table></div>
            <div class="grid-legend" data-k="legend">${legend}</div>`;
    }
    function tiersLayout() {
        for (const t of document.querySelectorAll("#view .grid")) {
            const n = +t.dataset.slots;
            let [tier, cell] = narrow.matches ? [104, 84] : [160, 92];
            if (havePics) {
                // Room for the picture beside the numbers: less where the columns are many.
                const room = $("view").clientWidth - 2;
                const tight = narrow.matches || room < 140 + 124 * n;
                [tier, cell] = narrow.matches ? [104, 108] : tight ? [114, Math.floor((room - 114) / n)] : [140, 124];
                cell = Math.max(105, Math.min(124, cell));
                t.classList.toggle("tight", tight);
            }
            t.style.width = tier + cell * n + "px";
        }
        if ($("gbody")) $("ghead").scrollLeft = $("gbody").scrollLeft;
    }
    // The set picker over the tiers: each set with how many of its items the tab would count.
    function renderSets(shown) {
        const el = $("sets");
        el.hidden = !shown;
        if (!shown) return;
        const n = new Map();
        for (const it of ITEMS) {
            if (it.c !== state.cat) continue;
            n.set(it.set, (n.get(it.set) || 0) + (visible(it) && (!inStockOn() || stock(it) > 0) ? 1 : 0));
        }
        const sets = [...SET_NAMES.keys()].filter(s => n.has(s) && s !== "other").concat(n.has("other") ? ["other"] : []);
        if (!sets.includes(state.set)) state.set = sets[0];
        if (narrow.matches) {
            draw(el, `<label>set <select id="set" data-k="set">${sets.map(s =>
                `<option value="${esc(s)}">${esc(SET_NAMES.get(s))} (${fmt(n.get(s))})</option>`).join("")}</select></label>`);
            $("set").value = state.set;
        } else draw(el, sets.map(s =>
            `<button type="button" data-set="${esc(s)}" aria-pressed="${s === state.set}">${esc(SET_NAMES.get(s))} <span class="n">${fmt(n.get(s))}</span></button>`).join(""));
    }
    // What the list's headers sort by, for the grid, which has none. The button turns it around.
    function renderSort(shown) {
        const el = $("sort"), { k, d } = state.sort;
        el.hidden = !shown;
        if (!shown) return;
        const by = [["default", "level"], ["name", "name"], ["req", "needs"], ["stats", "stats"],
            ["stock", "stock", stockKnown()], ["price", "credits"], ["own", "have", !!who.char]]
            .filter(([id, , on]) => on !== false || id === k);
        draw(el, `<label>sort <select id="sort-by">${by.map(([id, l]) => `<option value="${id}">${l}</option>`).join("")}</select></label>
            <button type="button" id="sort-dir" title="turn the order around" aria-label="${d > 0 ? "lowest" : "highest"} first">${d > 0 ? "▲" : "▼"}</button>`);
        $("sort-by").value = k;
    }
    function renderTowns() {
        const el = $("towns");
        if (!TOWNS.length || !STOCK.size) { el.hidden = true; return; }
        el.hidden = false;
        const s = STOCK.get(town);
        draw(el, "stock in: " + TOWNS.map(t => `<a href="?town=${encodeURIComponent(t)}" data-town="${esc(t)}" class="${t === town ? "cur" : ""}">${esc(t)}</a>`).join(" · ")
            + (s && s.coins != null ? `<span class="stat"><b>${fmt(s.coins)}</b> coins</span>` : ""));
    }
    function renderTabs() {
        const cats = CATS.filter(c => c !== "Other" || state.other);
        if (!cats.includes(state.cat)) state.cat = "All";
        draw($("tabs"), (state.q ? [`<button type="button" aria-selected="true">search results</button>`] : cats.map(c => {
            const n = ITEMS.filter(it => (c === "All" || it.c === c) && visible(it) && (!inStockOn() || stock(it) > 0)).length;
            return `<button type="button" data-cat="${esc(c)}" aria-selected="${c === state.cat}">${c} <span class="n">${n}</span></button>`;
        })).join(""));
        const tiersOk = !state.q && TIER_CATS.has(state.cat);
        $("v-tiers").disabled = !tiersOk;
        $("v-tiers").title = tiersOk ? "" : "for armor and weapons";
        const view = state.view === "tiers" && !tiersOk ? state.browse : state.view;
        for (const v of ["list", "grid", "tiers"]) $("v-" + v).setAttribute("aria-pressed", view === v);
        $("instock").disabled = !stockKnown();
        $("instock-l").className = stockKnown() ? "" : "off";
        $("instock").checked = state.inStock && stockKnown();
        $("equip-only").disabled = !who.char;
        $("equip-l").className = who.char ? "" : "off";
        $("equip-l").title = who.char ? "" : "choose a character first";
        return view;
    }
    function render(fresh) {
        if (!ITEMS.length) return;
        if (fresh) { state.limit = {}; state.had = {}; state.rows = {}; }
        renderTowns();
        renderTicker();
        const view = renderTabs();
        renderSets(view === "tiers");
        // One-offs have no tiers: they're shown as on the other tabs.
        const tiers = view === "tiers" && state.set !== "other", set = view === "tiers" ? "other" : null;
        renderSort(!tiers);
        tiled = !tiers && (view === "tiers" ? state.browse : view) === "grid";
        draw($("view"), tiers ? tiersHtml() : tiled ? tilesHtml(set) : listHtml(set), fresh);
        if (tiers) tiersLayout();
        watchMore();
        refreshCard();
    }
    // Observed anew each time: one that's still near is reported again.
    function watchMore() {
        moreSeen.disconnect();
        for (const r of document.querySelectorAll("#view [data-more]")) moreSeen.observe(r);
    }
    const moreSeen = new IntersectionObserver(seen => {
        const near = seen.filter(e => e.isIntersecting && e.target.isConnected);
        if (!near.length) return;
        keepPlace(() => near.forEach(e => addRows(e.target)));
        watchMore();
    }, { rootMargin: "0px 0px 2000px" });
    // New numbers for the same list: drawn in place.
    const update = () => keepPlace(() => render());
    // Another list (tab, search, sort, filter): from its top.
    function relist() { render(true); toListTop(); }

    // ---- the hover card: an item's main facts, beside its tile or tier cell ----
    const card = $("card"), CARD_SPOTS = "#view .tile, #view .grid td.cell";
    let cardAt = null, cardT = 0;
    function cardHtml(it) {
        const facts = [], cr = credits(), s = stock(it);
        if (it.req) facts.push(["needs", reqHtml(it)]);
        const w = wornFor(it), mine = w && w !== it ? new Map(w.st.map(x => [x.k, x.v])) : null;
        const lines = it.st.map(x => `<b>${x.pct ? pctStr(x) : x.v}</b> ${STAT_LABEL(x.k)}`
            + (mine && !x.pct ? " " + deltaHtml(x.v - (mine.get(x.k) || 0)) : "")).concat((it.ef || []).map(effectStr));
        if (lines.length) facts.push(["stats", lines.join("<br>")]);
        if (stockKnown()) facts.push(["stock", s ? fmt(s) + "x" : "none"]);
        facts.push(["price", !it.redeem ? "not sold"
            : `<span class="${cr != null && it.p > cr ? "cant" : ""}"><span class="coin">${fmt(it.p)}</span> credit${it.p === 1 ? "" : "s"}</span>`]);
        return `<b class="name">${esc(it.n)}</b><dl>${facts.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("")}</dl>`;
    }
    function showCard(el) {
        clearTimeout(cardT);
        cardAt = el;
        draw(card, cardHtml(byName.get(el.dataset.open)));
        card.hidden = false;
        // To the right of it, or the left where there's no room, and always all on screen.
        const at = el.getBoundingClientRect(), w = card.offsetWidth, h = card.offsetHeight, room = document.documentElement.clientWidth;
        const x = at.right + 6 + w <= room - 4 ? at.right + 6 : Math.max(4, at.left - 6 - w);
        const y = Math.max(barHeight() + 4, Math.min(at.top, window.innerHeight - h - 8));
        card.style.left = x + window.scrollX + "px";
        card.style.top = y + window.scrollY + "px";
    }
    function hideCard() { clearTimeout(cardT); cardAt = null; card.hidden = true; }
    // After a redraw: the same card with the new numbers, if its item is still there.
    function refreshCard() {
        if (!cardAt) return;
        if (cardAt.isConnected && byName.has(cardAt.dataset.open)) showCard(cardAt); else hideCard();
    }

    // ---- the URL: /items or /items/<slug>, and the page's choices ----
    function query() {
        const p = new URLSearchParams();
        if (town && (STOCK.size || params.get("town"))) p.set("town", town);
        if (who.login) p.set("u", who.login);
        if (who.login && who.char) p.set("c", who.char.i);
        if (who.login && who.key) p.set("k", who.key);
        if (state.cat !== "All") p.set("cat", state.cat.toLowerCase().replace(/ /g, "-"));
        if (state.view !== DEFAULT_VIEW) p.set("view", VIEW_PARAMS[state.view]);
        if (state.view === "tiers" && TIER_CATS.has(state.cat) && state.set !== "metal") p.set("set", state.set);
        if (state.inStock !== !!p.get("town")) p.set("stock", state.inStock ? "1" : "0");
        if (state.other) p.set("other", "1");
        const s = p.toString();
        return s ? "?" + s : "";
    }
    const itemHref = (it, q = query()) => "/items/" + encodeURIComponent(it.u) + q;
    // How many entries items opened on this page have added to the browser's history
    // since the list: closing goes back over them, so Back never reopens an item.
    const depth = () => (history.state && history.state.depth) || 0;
    function syncUrl(push) {
        if (closing) return;
        const url = (cur ? "/items/" + encodeURIComponent(cur.u) : "/items") + query();
        if (url === location.pathname + location.search) return;
        try {
            if (push) history.pushState({ depth: depth() + 1 }, "", url); else history.replaceState(history.state, "", url);
        } catch (e) { /* a sandboxed preview */ }
    }

    // ---- the item window, over the list ----
    // Not a `<dialog>`: while one is open, Firefox for Android takes the back gesture for a
    // request to close it, and for one opened with `show()` then does nothing at all. And
    // `showModal()` makes all the page behind inert, which restyles every row (slow with all
    // of them shown). The page keeps its scrollbar, so nothing moves sideways. So the dimmed
    // layer, the focus and the scrolling are kept in hand here (see the events).
    const dlg = $("item"), itemBody = $("item-body");
    let cur = null;
    // "Used in" lists longer than this scroll on their own (not on phones: items.css).
    const USES_SHORT = 24;
    const MAX_LEVEL = 999;
    // Between closing an item and the browser having gone back to the list's entry.
    let closing = false, queued = null;
    // What had the focus before the window opened gets it back.
    let focusBefore = null;
    function showDialog() {
        if (!dlg.hidden) return;
        focusBefore = document.activeElement;
        dlg.hidden = false;
    }
    function hideDialog() {
        cur = null;
        document.title = "Item reference";
        if (dlg.hidden) return;
        const back = dlg.contains(document.activeElement) ? focusBefore : null;
        dlg.hidden = true;
        focusBefore = null;
        if (back && back.isConnected) back.focus({ preventScroll: true });
    }
    function openItem(key, push) {
        const it = byName.get(key);
        if (!it) return;
        if (closing) { queued = key; return; }
        const other = it !== cur;
        cur = it;
        hideCard();
        document.title = it.n + " · Item reference";
        syncUrl(push);
        drawItem(other);
        showDialog();
        if (other) { itemBody.scrollTop = 0; itemBody.focus({ preventScroll: true }); }
    }
    function closeItem() {
        const back = depth();
        hideDialog();
        if (back) { closing = true; history.go(-back); } else syncUrl();
    }
    function refreshItem() { if (cur) drawItem(); }
    // Draws the open item: from scratch when it's another one, else in place, which keeps
    // the amount to buy, the focus and the scroll.
    function drawItem(fresh) {
        const it = cur, known = stockKnown();
        const s = stock(it), o = owns(it), c = who.char, worn = wornFor(it), cr = credits();
        const chips = [`<span class="ichip">${it.c}</span>`];
        if (it.t) chips.push(`<span class="ichip">${esc(words(it.t).toLowerCase())}</span>`);
        if (it.m) chips.push(`<span class="ichip">${esc(words(it.m))}</span>`);
        if (it.set && it.set !== "metal" && it.set !== "other") chips.push(`<span class="ichip">${esc(SET_NAMES.get(it.set))} set</span>`);
        if (it.sb) chips.push(`<span class="ichip bad">soulbound</span>`);
        else if (it.redeem) chips.push(`<span class="ichip ok">redeemable</span>`);
        // Two columns where there's room: what the item is, and what it costs. Sections
        // come and go with the stock and the viewer, so each has a key.
        let left = "", right = "", wide = "";
        const sec = (k, html) => `<section data-k="${k}">${html}</section>`;

        if (it.req) {
            const have = c ? levelFor(it) : null;
            left += sec("equip", `<h3>to equip</h3><div>${reqHtml(it)} <span class="muted">${it.req.skill === "Magic" ? "magic or healing" : skill(it.req.skill)}${have != null ? ` · ${esc(c.name)} has ${have}${have < it.req.level ? `, ${it.req.level - have} short` : ""}` : ""}</span>
                ${it.en ? `<br><span class="muted">${it.en} enchantment slot${it.en > 1 ? "s" : ""}</span>` : ""}</div>`);
        } else if (it.en) {
            left += sec("equip", `<h3>enchantments</h3><div class="muted">${it.en} enchantment slot${it.en > 1 ? "s" : ""}</div>`);
        }
        if (it.st.length) {
            const ws = worn && worn !== it ? new Map(worn.st.map(x => [x.k, x])) : null;
            const keys = [...new Set([...it.st.map(x => x.k), ...(ws ? ws.keys() : [])])];
            const rowsH = keys.map(k => {
                const a = it.st.find(x => x.k === k), b = ws && ws.get(k);
                const pct = (a || b).pct, va = a ? a.v : 0, vb = b ? b.v : 0, d = +(va - vb).toFixed(1);
                return `<tr><td>${STAT_LABEL(k)}</td><td class="num">${a ? a.v + (pct ? "%" : "") : "–"}</td>${ws ? `<td class="num muted">${b ? b.v + (pct ? "%" : "") : "–"}</td>
                    <td class="num ${d > 0 ? "up" : d < 0 ? "down" : "muted"}">${d > 0 ? "+" : ""}${d}${pct ? "%" : ""}</td>` : ""}</tr>`;
            }).join("");
            left += sec("stats", `<h3><span>stats</span>${ws ? `<span>vs your ${esc(worn.n)}</span>` : ""}</h3>
                <table class="st"><thead><tr><th></th><th class="num">this</th>${ws ? `<th class="num">yours</th><th class="num">Δ</th>` : ""}</tr></thead><tbody>${rowsH}</tbody></table>`);
        }
        if (it.ef) {
            left += sec("effects", `<h3>effects</h3><ul class="plain">${it.ef.map(e => `<li><span>${e[2] ? "+" + Math.round(e[2] * 100) + "% " : ""}${words(e[0]).toLowerCase()}</span>
                <span class="muted">${e[1] ? dur(e[1]) : "instant"}${e[3] ? ` · at least ${e[3]}` : ""}</span></li>`).join("")}</ul>`);
        }

        const link = x => `<a href="${itemHref(x)}" data-open="${esc(x.key)}">${pic(x)}${esc(x.n)}</a>`;
        // Each way to get it: what and its main fact, and the lesser facts under them.
        const how = [];
        const way = (what, fact, under, facts) => how.push(`<li><div>${what}${under ? `<div class="muted">${under}</div>` : ""}</div>
            <div class="muted">${[fact, ...(facts || [])].filter(Boolean).map(f => `<div>${f}</div>`).join("")}</div></li>`);
        const short = (sk, lvl) => c && c.lv[sk] != null && c.lv[sk] < lvl;
        const needs = (sk, lvl) => `${skill(sk)} ${lvl}${c && c.lv[sk] != null ? (short(sk, lvl) ? ` <span class="down">✗</span>` : ` <span class="up">✓</span>`) : ""}`;
        const has = (sk, lvl) => short(sk, lvl) ? `${esc(c.name)} has ${c.lv[sk]}` : "";
        // Burned food comes from trying the real thing, so it shows that recipe.
        const tried = failedFrom.get(it.key), made = it.cr ? it : tried;
        if (made) {
            const [sk, lvl] = made.cr;
            if (made === tried) how.push(`<li class="tried">${link(tried)}<span class="muted">when it ${burns(tried) ? "burns" : "fails"}</span></li>`);
            way(sk ? needs(sk, lvl) : "crafted", MAKE_COMMANDS[sk] || "!craft", sk ? has(sk, lvl) : "");
        }
        if (it.dr) way(needs(it.dr[0], it.dr[1]), `${+(it.dr[2] * 100).toFixed(2)}% chance`, has(it.dr[0], it.dr[1]), [it.dr[3] ? `${dur(it.dr[3])} cooldown` : ""]);
        if (it.rd) way("raid and dungeon drop", `${+(it.rd[1] * 100).toFixed(2)}%`,
            [it.rd[0] ? `tier ${it.rd[0]}` : "", it.rd[4] ? `slayer ${it.rd[4]}` : "", it.rd[3] ? "seasonal" : ""].filter(Boolean).join(" · "));
        if (it.bp) way("vendor", `${fmt(it.bp)} coins`);
        if (how.length) left += sec("how", `<h3>how to get it</h3><ul class="plain ways">${how.join("")}</ul>`);
        if (made && made.fl) {
            const [sk, lvl] = made.cr, sure = sureLevel(made), lv = c ? c.lv[sk] : null, failed = byName.get(made.fl[0].toLowerCase());
            const at = made.fl[3] ? [lvl] : [lvl, lvl + 50, lvl + 100, lvl + 150].filter(l => l <= MAX_LEVEL && (sure == null || l < sure));
            left += sec("fail", `<h3><span>chance to ${burns(made) ? "burn" : "fail"}</span>${lv >= lvl ? `<span>${esc(c.name)}, ${skill(sk)} ${lv}: <b>${chanceStr(failChance(made, lv))}</b></span>` : ""}</h3>
                <ul class="plain">${made === it && failed ? `<li>${link(failed)}</li>` : ""}${at.map(l => `<li><span>${skill(sk)} ${l}</span><span class="muted">${chanceStr(failChance(made, l))}</span></li>`).join("")}
                ${sure != null && sure <= MAX_LEVEL ? `<li><span>${skill(sk)} ${sure} and up</span><span class="muted">never</span></li>` : ""}</ul>`);
        }
        if (made && made.cr[2].length) {
            const cols = [known ? "stock here" : "", c ? "you have" : ""].filter(Boolean).join(" · ");
            right += sec("recipe", `<h3><span>recipe</span><span>${cols}</span></h3><ul class="plain">${made.cr[2].map(([n, a]) => {
                const ing = byName.get(n.toLowerCase());
                const nums = [known && ing ? fmt(stock(ing)) : "", c && ing ? fmt(owns(ing)) : ""].filter(Boolean).join(" · ");
                return `<li>${ing ? `<a href="${itemHref(ing)}" data-open="${esc(ing.key)}">${pic(ing)}${a}× ${esc(n)}</a>` : `<span>${a}× ${esc(n)}</span>`}<span class="muted">${nums}</span></li>`;
            }).join("")}${made.mk ? `<li><span class="makes">${pic(made)}makes ${made.mk}× ${esc(made.n)}</span></li>` : ""}</ul>`);
        }
        if (it.ui) {
            const q = query();
            wide = sec("uses", `<h3><span>used in</span><span>${it.ui.length}</span></h3><ul class="plain cols">${it.ui.map(n => {
                const u = byName.get(n.toLowerCase());
                return `<li>${u ? `<a href="${itemHref(u, q)}" data-open="${esc(u.key)}">${pic(u)}<span>${esc(n)}${u.mk ? ` <span class="muted">(makes ${u.mk})</span>` : ""}</span></a>` : esc(n)}</li>`;
            }).join("")}</ul>`);
        }

        if (STOCK.size) {
            const mx = Math.max(1, ...TOWNS.map(t => stockIn(it, t)));
            right += sec("stock", `<h3><span>stock</span>${c ? `<span>${esc(c.name)} has ${fmt(o)}</span>` : ""}</h3><ul class="plain counts">${TOWNS.map(t => {
                const n = stockIn(it, t), there = STOCK.has(t);
                return `<li><a href="?town=${encodeURIComponent(t)}" data-town="${esc(t)}">${t === town ? "<b>" + esc(t) + "</b>" : esc(t)}</a><span class="bar" data-w="${Math.round(80 * n / mx)}"></span>${there ? `<span>${fmt(n)}</span>` : `<span class="muted">unknown</span>`}</li>`;
            }).join("")}</ul>`);
        } else if (c) {
            right += sec("have", `<h3><span>you have</span><span>${fmt(o)}</span></h3>`);
        }
        right += sec("value", `<h3>value</h3><div class="kv">
            <span class="k">credits</span><span>${it.redeem ? fmt(it.p) + " each" : it.sb ? "soulbound: can't be redeemed" : "no price: can't be redeemed"}</span>
            ${it.sp ? `<span class="k">vendor buys it for</span><span>${fmt(it.sp)} coins</span>` : ""}
            ${it.bp ? `<span class="k">vendor sells it for</span><span>${fmt(it.bp)} coins</span>` : ""}</div>`);
        if (it.redeem) {
            const where = known ? ` in ${esc(town)}` : "";
            const n = fresh ? 1 : amount(), tot = n * it.p;
            right += sec("buy", `<div class="buy"><div class="row">buy <input type="number" id="cnt" aria-label="amount" min="1" max="${Math.max(1, known ? s : 9999)}" value="1">${where}
                <span class="total${cr != null && tot > cr ? " cant" : ""}" id="total">= ${fmt(tot)} credits</span>
                <button type="button" class="big-copy" id="bcopy"${known && !s ? " disabled" : ""}>copy command</button></div><code id="cmd">!credits buy ${esc(it.key)} ${n}</code>
                ${known && !s ? `<div class="muted" data-k="none">None in stock here.</div>` : ""}
                <div class="row have" data-k="have">your ${creditsInput}${cr != null && tot > cr ? `<span class="down" data-k="short">${fmt(tot - cr)} short</span>` : ""}</div></div>`);
        }
        $("item-name").textContent = it.n;
        draw($("item-pic"), pic(it, true), fresh);
        draw($("item-chips"), chips.join(" "), fresh);
        draw($("item-main"), `${it.d ? `<div class="desc" data-k="desc">${esc(it.d)}</div>` : ""}
            <div data-k="cols" class="it-cols${left ? "" : " one"}">${left ? `<div data-k="left">${left}</div>` : ""}<div data-k="right">${right}</div></div>`, fresh);
        // Apart, so a new stock count or amount to buy leaves it alone: Leather has 474.
        draw($("item-uses"), wide, fresh);
        $("item-uses").className = it.ui && it.ui.length > USES_SHORT ? "long" : "";
        for (const b of itemBody.querySelectorAll(".bar")) b.style.width = b.dataset.w + "px";
        fillCredits();
    }
    const amount = () => Math.max(1, Math.floor(+($("cnt") || {}).value) || 1);
    let toastT;
    function copy(text) {
        try { navigator.clipboard.writeText(text).catch(() => {}); } catch (e) { /* no clipboard */ }
        $("toast").textContent = "copied: " + text;
        $("toast").classList.add("on");
        clearTimeout(toastT);
        toastT = setTimeout(() => $("toast").classList.remove("on"), 1600);
    }

    // ---- the live socket: stock and viewer lookups ----
    let sock = null, live = false;
    function renderTicker() {
        const s = STOCK.get(town), badge = $("it-badge");
        if (!CFG.events) { badge.hidden = true; return; }
        badge.hidden = false;
        badge.dataset.state = live && s ? "live" : live ? "unknown" : "offline";
        badge.textContent = s ? `stock in ${town} · updated ${ago((Date.now() - s.at) / 1000)} ago${s.partial ? " · not all counted yet" : ""}` : live ? "waiting for stock" : "offline";
    }
    function onStock(d) {
        if (!d || !d.town) return;
        if (!d.items) { STOCK.delete(d.town); stockChanged(d.town); return; }
        const n = new Map();
        for (const [k, v] of Object.entries(d.items)) n.set(k.toLowerCase(), v);
        STOCK.set(d.town, { n, coins: d.coins, at: Date.now() - (d.age || 0) * 1000, partial: !!d.partial });
        if (!TOWNS.includes(d.town)) TOWNS.push(d.town);
        if (!town) town = d.town;
        stockChanged(d.town);
    }
    // The table shows only the selected town; the open item shows every town.
    function stockChanged(t) {
        if (t === town) update(); else if (ITEMS.length) keepPlace(renderTowns);
        refreshItem();
    }
    function startSocket() {
        if (!CFG.events || !window.rfSocket) return;
        sock = window.rfSocket({
            url: () => CFG.events,
            onMessage: (type, d) => {
                if (type === "stock") onStock(d);
                else if (type === "viewer") onViewer(d);
            },
            onState: st => {
                live = st === "open";
                if (live && who.login && !who.user) { who.error = ""; who.loading = true; sendLookup(); renderViewer(); }
                renderTicker();
            },
        });
        sock.start();
        setInterval(renderTicker, 1000);
    }

    // ---- events ----
    // Names and levels start from the lowest, counts from the highest.
    function sortBy(k) { state.sort = { k, d: k === "name" || k === "default" ? 1 : -1 }; }
    document.addEventListener("click", e => {
        const t = e.target.closest("[data-town],[data-cat],[data-set],[data-sort],[data-zero],[data-copy],[data-open],#close,#bcopy,#clear,#levels,#sort-dir");
        if (!t || e.ctrlKey || e.metaKey || e.shiftKey || e.button) return;
        e.preventDefault();
        if (t.id === "clear") { lookUp(""); return; }
        if (t.id === "levels") { state.levels = !state.levels; renderViewer(); return; }
        if (t.id === "sort-dir") { state.sort = { k: state.sort.k, d: -state.sort.d }; relist(); return; }
        if (t.dataset.town) { town = t.dataset.town; syncUrl(); update(); refreshItem(); return; }
        if (t.dataset.cat) { state.cat = t.dataset.cat; relist(); syncUrl(); return; }
        if (t.dataset.set) { state.set = t.dataset.set; syncUrl(); relist(); return; }
        if (t.dataset.sort) {
            const k = t.dataset.sort;
            if (state.sort.k === k) state.sort = { k, d: -state.sort.d }; else sortBy(k);
            relist();
            return;
        }
        if (t.dataset.zero) { state.showZero[t.dataset.zero] = !state.showZero[t.dataset.zero]; update(); return; }
        if (t.dataset.copy) { copy(`!credits buy ${t.dataset.copy} 1`); return; }
        if (t.id === "close") { closeItem(); return; }
        if (t.id === "bcopy") { copy($("cmd").textContent); return; }
        if (t.dataset.open) openItem(t.dataset.open, true);
    });
    let loginT;
    document.addEventListener("input", e => {
        if (e.target.id === "cnt") refreshItem();
        if (e.target.classList.contains("cred")) { setCredits(parseCredits(e.target.value)); redrawViewer(); }
        if (e.target.id === "login") {
            clearTimeout(loginT);
            const v = e.target.value;
            loginT = setTimeout(() => {
                if (v.trim().toLowerCase() === who.login) return;
                lookUp(v);
            }, 700);
        }
    });
    document.addEventListener("change", e => {
        if (e.target.id === "char" && who.user) {
            who.char = who.user.chars.find(c => c.i === +e.target.value) || null;
            who.charIndex = who.char ? who.char.i : 0;
            syncUrl(); redrawViewer();
        }
        if (e.target.classList.contains("cred")) e.target.value = credits() != null ? fmt(credits()) : "";
        if (e.target.id === "sort-by") { sortBy(e.target.value); relist(); }
        if (e.target.id === "set") { state.set = e.target.value; syncUrl(); relist(); }
    });
    $("q").addEventListener("input", e => { state.q = e.target.value.trim(); relist(); });
    $("instock").addEventListener("change", e => { state.inStock = e.target.checked; syncUrl(); relist(); });
    $("redeem").addEventListener("change", e => { state.redeemOnly = e.target.checked; relist(); });
    $("equip-only").addEventListener("change", e => { state.equipOnly = e.target.checked; relist(); });
    $("other").addEventListener("change", e => { state.other = e.target.checked; syncUrl(); relist(); });
    for (const v of ["list", "grid", "tiers"]) $("v-" + v).addEventListener("click", () => { setView(v); syncUrl(); relist(); });
    window.addEventListener("resize", () => { tiersLayout(); refreshCard(); });
    // The hover card: after a moment, so a mouse passing over the grid doesn't flash cards;
    // once it's open, at once for the next item. Fingers get the item window instead.
    $("view").addEventListener("pointerover", e => {
        if (e.pointerType !== "mouse") return;
        const el = e.target.closest(CARD_SPOTS);
        if (el && el === cardAt) { clearTimeout(cardT); return; }
        clearTimeout(cardT);
        if (!el) { if (cardAt) cardT = setTimeout(hideCard, 80); return; }
        if (cardAt) showCard(el); else cardT = setTimeout(() => { if (el.isConnected && dlg.hidden) showCard(el); }, 150);
    });
    $("view").addEventListener("pointerleave", () => { clearTimeout(cardT); if (cardAt) cardT = setTimeout(hideCard, 80); });
    // Keyboard: the card of the tile that has the focus.
    $("view").addEventListener("focusin", e => {
        const el = e.target.closest(CARD_SPOTS);
        if (el && e.target.matches(":focus-visible")) showCard(el);
    });
    $("view").addEventListener("focusout", e => { if (cardAt && cardAt.contains(e.target)) hideCard(); });
    document.addEventListener("keydown", e => { if (e.key === "Escape" && cardAt) hideCard(); });
    narrow.addEventListener("change", () => { keepPlace(() => { renderViewer(); render(); }); });
    // The tiers' header follows its body sideways.
    document.addEventListener("scroll", e => { if (e.target.id === "gbody") { $("ghead").scrollLeft = e.target.scrollLeft; hideCard(); } }, true);
    // A click outside closes the window (one that started inside it, like selecting text,
    // doesn't land on this layer), and so does Esc.
    $("backdrop").addEventListener("click", closeItem);
    // What scrolling at `t` moves in the window: a long "used in" list, or all its text.
    const scroller = t => itemBody.contains(t)
        && [t.closest(".long ul"), itemBody].find(x => x && x.scrollHeight > x.clientHeight + 1);
    document.addEventListener("keydown", e => {
        if (dlg.hidden || e.isComposing) return;
        if (e.key === "Escape") { e.preventDefault(); closeItem(); return; }
        if (e.key === "Tab") {
            // Round and round inside the window.
            const all = [...dlg.querySelectorAll("a[href], button:not(:disabled), input")];
            const at = document.activeElement, end = e.shiftKey ? all[0] : all[all.length - 1];
            if (at === end || !dlg.contains(at) || (e.shiftKey && at === itemBody)) {
                e.preventDefault();
                (e.shiftKey ? all[all.length - 1] : all[0]).focus();
            }
            return;
        }
        // Keys that scroll move the window's text, never the page behind.
        if (!["PageUp", "PageDown", "Home", "End", "ArrowUp", "ArrowDown", " "].includes(e.key)) return;
        if (e.target.closest("input, button, a") && !e.key.startsWith("Page")) return;
        const down = ["PageDown", "End", "ArrowDown"].includes(e.key) || (e.key === " " && !e.shiftKey);
        const box = scroller(e.target);
        if (!box || (down ? box.scrollTop + box.clientHeight >= box.scrollHeight - 1 : box.scrollTop <= 0)) e.preventDefault();
    });
    document.addEventListener("focusin", e => { if (!dlg.hidden && !dlg.contains(e.target)) itemBody.focus({ preventScroll: true }); });
    for (const el of [dlg, $("backdrop")]) {
        // What scrolls in the window keeps it to itself (overscroll-behavior).
        const hold = e => {
            if (e.ctrlKey || (e.touches && e.touches.length > 1)) return; // zooming
            if (!scroller(e.target)) e.preventDefault();
        };
        el.addEventListener("wheel", hold, { passive: false });
        el.addEventListener("touchmove", hold, { passive: false });
    }
    $("backdrop").addEventListener("mousedown", e => { if (e.button === 1) e.preventDefault(); }); // scrolling by middle click
    window.addEventListener("popstate", () => {
        if (closing) {
            closing = false;
            syncUrl();
            const key = queued;
            queued = null;
            if (key) openItem(key, true);
            return;
        }
        const m = /^\/items\/([^/]+)$/.exec(location.pathname);
        const it = m ? bySlug.get(decodeURIComponent(m[1])) : null;
        if (it) openItem(it.key, false); else { hideDialog(); syncUrl(); }
    });

    // ---- start ----
    // Where the table headers stick: right below the top bar.
    new ResizeObserver(() => document.documentElement.style.setProperty("--bar", barHeight() + "px"))
        .observe(document.querySelector(".top-bar"));
    $("other").checked = state.other;
    // The list stays where it is when an item opens or closes.
    history.scrollRestoration = "manual";
    renderViewer();
    fetch(CFG.data, { credentials: "same-origin" })
        .then(r => { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
        .then(raw => {
            unpack(raw);
            render(true);
            // Unless it was closed while the items loaded.
            if (!dlg.hidden && bySlug.has(CFG.item)) openItem(bySlug.get(CFG.item).key, false);
            startSocket();
            if (who.login && CFG.lookup) { who.loading = true; renderViewer(); }
        })
        .catch(() => { $("view").innerHTML = `<p class="empty">Couldn't load the items. Reload to try again.</p>`; });
})();
