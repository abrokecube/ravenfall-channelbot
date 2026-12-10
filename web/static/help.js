// The command list (/help): the sidebar's filter box, the sidebar entry of the
// section in view, and the sidebar as a drawer on narrow screens. Without it
// the page still reads in full and the sidebar is plain links; doc.js adds the
// copy buttons.
(function () {
    "use strict";

    var side = document.getElementById("help-side");
    var wrap = document.getElementById("help-filter-wrap");
    var input = document.getElementById("help-filter");
    var count = document.getElementById("help-count");
    var empty = document.getElementById("help-empty");
    var toggle = document.getElementById("side-toggle");
    if (!side || !wrap || !input) {
        return;
    }
    document.documentElement.classList.add("help-js");

    function all(root, selector) {
        return Array.prototype.slice.call(root.querySelectorAll(selector));
    }

    var commands = all(document, ".help-cmd");
    var sections = all(document, ".help-cat");
    var sideCats = all(side, ".side-cat");
    var total = commands.length;
    var narrowQuery = window.matchMedia ? window.matchMedia("(max-width: 1099.98px)") : null;

    function narrow() {
        return !!(narrowQuery && narrowQuery.matches);
    }

    // Sidebar links by target id: a command's, or a category's.
    var sideLinks = {};
    all(side, "a[href^='#']").forEach(function (a) {
        sideLinks[a.getAttribute("href").slice(1)] = a;
    });

    // The filter

    function plural(n) {
        return n + (n === 1 ? " command" : " commands");
    }

    function applyFilter() {
        var words = input.value.toLowerCase().split(/\s+/).filter(Boolean);
        var filtering = words.length > 0;
        var shown = {};
        var n = 0;
        commands.forEach(function (cmd) {
            var text = cmd.getAttribute("data-search") || "";
            var match = words.every(function (w) { return text.indexOf(w) !== -1; });
            cmd.hidden = !match;
            if (match) {
                shown[cmd.id] = true;
                n += 1;
            }
        });
        sections.forEach(function (section) {
            section.hidden = !section.querySelector(".help-cmd:not([hidden])");
            // Guides only get in the way of a search.
            var guide = section.querySelector(".help-guide");
            if (guide) {
                guide.hidden = filtering;
            }
        });
        sideCats.forEach(function (cat) {
            var matches = 0;
            all(cat, "li[data-cmd]").forEach(function (item) {
                var ok = !!shown[item.getAttribute("data-cmd")];
                item.hidden = !ok;
                matches += ok ? 1 : 0;
            });
            cat.hidden = matches === 0;
            var badge = cat.querySelector(".side-n");
            if (badge) {
                badge.textContent = String(matches);
            }
            var details = cat.querySelector("details");
            if (details && filtering) {
                details.open = true;
            }
        });
        count.textContent = filtering ? n + " of " + plural(total) : plural(total);
        empty.hidden = n > 0;
        if (filtering) {
            side.scrollTop = 0;
        }
    }

    wrap.hidden = false;
    input.addEventListener("input", applyFilter);
    input.addEventListener("keydown", function (e) {
        if (e.key === "Escape" && input.value) {
            e.stopPropagation();
            input.value = "";
            applyFilter();
        }
    });
    if (input.value) {
        applyFilter();
    }

    // The drawer (narrow screens)

    function setOpen(open) {
        side.classList.toggle("open", open);
        if (toggle) {
            toggle.setAttribute("aria-expanded", open ? "true" : "false");
        }
        if (open) {
            revealActive();
        }
    }

    function isOpen() {
        return side.classList.contains("open");
    }

    if (toggle) {
        toggle.hidden = false;
        toggle.addEventListener("click", function (e) {
            e.stopPropagation();
            setOpen(!isOpen());
        });
    }
    side.addEventListener("click", function (e) {
        var link = e.target.closest ? e.target.closest("a[href^='#']") : null;
        if (link && narrow()) {
            setOpen(false);
        }
    });
    document.addEventListener("click", function (e) {
        if (isOpen() && narrow() && !side.contains(e.target)) {
            setOpen(false);
        }
    });
    document.addEventListener("keydown", function (e) {
        if (e.key === "Escape" && isOpen()) {
            setOpen(false);
            if (toggle) {
                toggle.focus();
            }
            return;
        }
        var typing = /^(INPUT|TEXTAREA|SELECT)$/.test((document.activeElement || {}).tagName || "");
        if (e.key === "/" && !typing && !e.ctrlKey && !e.metaKey && !e.altKey) {
            e.preventDefault();
            if (narrow()) {
                setOpen(true);
            }
            input.focus();
        }
    });
    if (narrowQuery && narrowQuery.addEventListener) {
        narrowQuery.addEventListener("change", function () {
            setOpen(false);
        });
    }

    // The entry in view

    var current = [];
    var activeId = null;

    // Keeps the active entry inside the sidebar's scroll area without moving the page.
    function revealActive() {
        var link = current[0];
        if (!link || side.scrollHeight <= side.clientHeight) {
            return;
        }
        var box = side.getBoundingClientRect();
        var r = link.getBoundingClientRect();
        var top = box.top + wrap.offsetHeight + 8;
        if (r.top < top) {
            side.scrollTop -= top - r.top;
        } else if (r.bottom > box.bottom - 8) {
            side.scrollTop += r.bottom - box.bottom + 8;
        }
    }

    function setActive(id) {
        if (id === activeId) {
            return;
        }
        activeId = id;
        current.forEach(function (a) { a.removeAttribute("aria-current"); });
        current = [];
        var el = id ? document.getElementById(id) : null;
        if (!el) {
            return;
        }
        var section = el.classList.contains("help-cat") ? el : el.closest(".help-cat");
        var cmdLink = el.classList.contains("help-cmd") ? sideLinks[id] : null;
        var catLink = section ? sideLinks[section.id] : null;
        // A folded category shows only its own link.
        var details = cmdLink ? cmdLink.closest("details") : null;
        if (cmdLink && details && details.open) {
            current.push(cmdLink);
        }
        if (catLink) {
            current.push(catLink);
        }
        current.forEach(function (a) { a.setAttribute("aria-current", "true"); });
        revealActive();
    }

    if ("IntersectionObserver" in window) {
        // The entries crossing the top third of the screen, below the bar.
        var visible = new Set();
        var targets = commands.concat(sections);
        var order = new Map();
        all(document, ".help-cat, .help-cmd").forEach(function (el, i) { order.set(el, i); });
        var observer = new IntersectionObserver(function (entries) {
            entries.forEach(function (entry) {
                if (entry.isIntersecting) {
                    visible.add(entry.target);
                } else {
                    visible.delete(entry.target);
                }
            });
            // The topmost command in the band, or else the category around it.
            var best = null;
            var bestCat = null;
            visible.forEach(function (el) {
                if (el.hidden) {
                    return;
                }
                if (el.classList.contains("help-cmd")) {
                    if (!best || order.get(el) < order.get(best)) {
                        best = el;
                    }
                } else if (!bestCat || order.get(el) > order.get(bestCat)) {
                    bestCat = el;
                }
            });
            best = best || bestCat;
            if (best) {
                setActive(best.id);
            }
        }, { rootMargin: "-40px 0px -66% 0px" });
        targets.forEach(function (el) { observer.observe(el); });
    }
    if (location.hash) {
        setActive(decodeURIComponent(location.hash.slice(1)));
    }
    window.addEventListener("hashchange", function () {
        setActive(decodeURIComponent(location.hash.slice(1)));
    });
})();
