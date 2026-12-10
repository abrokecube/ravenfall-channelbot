// The command list (/help): a filter box over the commands. Without it the page
// still reads in full; doc.js adds the copy buttons.
(function () {
    "use strict";

    var wrap = document.getElementById("help-filter-wrap");
    var input = document.getElementById("help-filter");
    var count = document.getElementById("help-count");
    var empty = document.getElementById("help-empty");
    if (!wrap || !input) {
        return;
    }
    var commands = Array.prototype.slice.call(document.querySelectorAll(".help-cmd"));
    var sections = Array.prototype.slice.call(document.querySelectorAll(".help-cat"));
    var tocRows = Array.prototype.slice.call(document.querySelectorAll(".help-toc li[data-cat]"));
    var total = commands.length;

    function plural(n) {
        return n + (n === 1 ? " command" : " commands");
    }

    function apply() {
        var words = input.value.toLowerCase().split(/\s+/).filter(Boolean);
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
        var filtering = words.length > 0;
        sections.forEach(function (section) {
            section.hidden = !section.querySelector(".help-cmd:not([hidden])");
            // Guides only get in the way of a search.
            var guide = section.querySelector(".help-guide");
            if (guide) {
                guide.hidden = filtering;
            }
        });
        tocRows.forEach(function (row) {
            var any = false;
            row.querySelectorAll(".toc-cmd").forEach(function (item) {
                var ok = !!shown[item.getAttribute("data-cmd")];
                item.hidden = !ok;
                any = any || ok;
            });
            row.hidden = !any;
        });
        count.textContent = filtering ? n + " of " + plural(total) : plural(total);
        empty.hidden = n > 0;
    }

    wrap.hidden = false;
    input.addEventListener("input", apply);
    input.addEventListener("keydown", function (e) {
        if (e.key === "Escape") {
            input.value = "";
            apply();
        }
    });
    document.addEventListener("keydown", function (e) {
        if (e.key === "/" && document.activeElement !== input && !e.ctrlKey && !e.metaKey && !e.altKey) {
            e.preventDefault();
            input.focus();
        }
    });
    if (input.value) {
        apply();
    }
})();
