// Tabs on a conversation page (/s/): the conversation, then each subagent.
// Without this script every panel shows, one after another, and the strip's
// links jump to them. With it, one panel shows at a time; the URL's hash
// (#a-<key>) names it, so the back button and shared links work.
// live.js calls window.rfTabs.sync() after it adds or removes panels, and
// touched(key) when a panel changes, which marks a tab that isn't showing.
(function () {
    var main = document.getElementById("conversation");
    var strip = document.getElementById("agent-tabs");
    if (!main || !strip) {
        return;
    }
    var MAIN = "a-main";
    var active = null;

    function panel(key) {
        var p = key ? document.getElementById(key) : null;
        return p && p.classList.contains("agent-panel") ? p : null;
    }

    function tab(key) {
        return strip.querySelector('.agent-tab[data-key="' + key + '"]');
    }

    function fromHash() {
        var key = window.location.hash.slice(1);
        return panel(key) ? key : MAIN;
    }

    // Scrolls the strip sideways (never the page) so the tab shows.
    function reveal(t) {
        if (t.offsetLeft < strip.scrollLeft) {
            strip.scrollLeft = t.offsetLeft;
        } else if (t.offsetLeft + t.offsetWidth > strip.scrollLeft + strip.clientWidth) {
            strip.scrollLeft = t.offsetLeft + t.offsetWidth - strip.clientWidth;
        }
    }

    function show(key) {
        if (!panel(key)) {
            key = MAIN;
        }
        active = key;
        var panels = main.querySelectorAll(".agent-panel");
        for (var i = 0; i < panels.length; i++) {
            panels[i].hidden = panels[i].id !== key;
        }
        var tabs = strip.querySelectorAll(".agent-tab");
        for (i = 0; i < tabs.length; i++) {
            var on = tabs[i].getAttribute("data-key") === key;
            tabs[i].classList.toggle("active", on);
            if (on) {
                tabs[i].setAttribute("aria-current", "page");
                tabs[i].classList.remove("unseen");
                reveal(tabs[i]);
            } else {
                tabs[i].removeAttribute("aria-current");
            }
        }
    }

    // Brings the strip back on screen when the page is scrolled past it.
    function toStrip() {
        var top = strip.getBoundingClientRect().top;
        if (top < 0) {
            window.scrollTo(0, window.scrollY + top - 8);
        }
    }

    function go(key) {
        if (key !== active) {
            var url = key === MAIN ? window.location.pathname + window.location.search : "#" + key;
            window.history.pushState(null, "", url);
            show(key);
        }
        toStrip();
    }

    main.addEventListener("click", function (event) {
        if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey ||
            event.shiftKey || event.altKey) {
            return;
        }
        var a = event.target.closest ? event.target.closest("a[href^='#a-']") : null;
        if (!a) {
            return;
        }
        var key = a.getAttribute("href").slice(1);
        if (panel(key)) {
            event.preventDefault();
            go(key);
        }
    });

    window.addEventListener("popstate", function () {
        show(fromHash());
    });
    window.addEventListener("hashchange", function () {
        show(fromHash());
    });

    function sync() {
        strip.hidden = strip.querySelectorAll(".agent-tab").length < 2;
        show(panel(active) ? active : fromHash());
    }

    function touched(key) {
        if (key !== active) {
            var t = tab(key);
            if (t) {
                t.classList.add("unseen");
            }
        }
    }

    window.rfTabs = {
        sync: sync,
        touched: touched,
        active: function () { return active || MAIN; },
        MAIN: MAIN,
    };
    main.classList.add("tabbed");
    show(fromHash());
    if (active !== MAIN) {
        // The browser scrolled to the panel before the others were hidden.
        window.scrollTo(0, 0);
        toStrip();
    }
})();
