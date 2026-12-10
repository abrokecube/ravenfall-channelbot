// The !ask document pages (/d/<doc_id>). The server sends escaped TeX, Mermaid
// source and chart JSON; this draws them with the vendored KaTeX, Mermaid and
// Chart.js (each loaded only when the page uses it), keeps widget frames as
// tall as their content, and adds the copy buttons. Without it the page still
// reads: the sources show as text.
(function () {
    "use strict";

    var doc = document.getElementById("doc");
    if (!doc) {
        return;
    }
    var darkQuery = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

    function isDark() {
        return !!(darkQuery && darkQuery.matches);
    }

    // A CSS variable as a color the libraries understand (light-dark() resolved).
    function cssColor(name) {
        var probe = document.createElement("span");
        probe.style.display = "none";
        probe.style.color = "var(" + name + ")";
        doc.appendChild(probe);
        var color = getComputedStyle(probe).color;
        probe.remove();
        return color;
    }

    function withAlpha(color, alpha) {
        var m = /rgba?\(([^)]+)\)/.exec(color);
        if (!m) {
            return color;
        }
        var parts = m[1].split(/[\s,\/]+/).filter(Boolean);
        return "rgba(" + parts[0] + ", " + parts[1] + ", " + parts[2] + ", " + alpha + ")";
    }

    function errorNote(before, text) {
        var p = document.createElement("p");
        p.className = "render-error";
        p.textContent = text;
        before.parentNode.insertBefore(p, before);
    }

    // Math

    function drawMath() {
        if (!window.katex) {
            return;
        }
        var nodes = doc.querySelectorAll(".math-inline, .math-display, .math-block");
        for (var i = 0; i < nodes.length; i++) {
            var el = nodes[i];
            var tex = el.textContent;
            try {
                window.katex.render(tex, el, {
                    displayMode: !el.classList.contains("math-inline"),
                    throwOnError: false,
                    trust: false,
                    strict: "ignore",
                    maxExpand: 500,
                });
                el.classList.add("drawn");
            } catch (e) {
                el.textContent = tex;
            }
        }
    }

    // Mermaid

    var diagrams = [];
    var diagramCount = 0;

    function setupMermaid() {
        if (!window.mermaid) {
            return;
        }
        var nodes = doc.querySelectorAll("pre.mermaid");
        for (var i = 0; i < nodes.length; i++) {
            diagrams.push({ el: nodes[i], source: nodes[i].textContent });
        }
        drawMermaid();
    }

    function drawMermaid() {
        if (!window.mermaid || !diagrams.length) {
            return;
        }
        window.mermaid.initialize({
            startOnLoad: false,
            securityLevel: "strict",
            theme: isDark() ? "dark" : "default",
            fontFamily: getComputedStyle(document.body).fontFamily,
        });
        diagrams.forEach(function (d) {
            diagramCount += 1;
            var id = "rf-mermaid-" + diagramCount;
            window.mermaid.render(id, d.source).then(function (out) {
                d.el.innerHTML = out.svg;
                d.el.classList.add("drawn");
                if (out.bindFunctions) {
                    out.bindFunctions(d.el);
                }
                if (d.note) {
                    d.note.remove();
                    d.note = null;
                }
            }).catch(function (e) {
                var stray = document.getElementById("d" + id);
                if (stray) {
                    stray.remove();
                }
                d.el.textContent = d.source;
                d.el.classList.remove("drawn");
                if (!d.note) {
                    errorNote(d.el.parentNode, "Diagram failed to render: " + ((e && e.message) || e));
                    d.note = d.el.parentNode.previousSibling;
                }
            });
        });
    }

    // Charts

    var charts = [];

    function chartConfig(spec) {
        var palette = [1, 2, 3, 4, 5, 6].map(function (n) { return cssColor("--chart-" + n); });
        var text = cssColor("--text");
        var muted = cssColor("--muted");
        var line = cssColor("--line");
        var bg = cssColor("--bg");
        var round = spec.type === "pie" || spec.type === "doughnut";
        var datasets = spec.datasets.map(function (ds, i) {
            var color = ds.color || palette[i % palette.length];
            var out = { label: ds.label, data: ds.data };
            if (round) {
                out.backgroundColor = spec.labels.map(function (_, j) {
                    return palette[j % palette.length];
                });
                out.borderColor = bg;
                out.borderWidth = 2;
            } else if (spec.type === "line") {
                out.borderColor = color;
                out.backgroundColor = withAlpha(color, 0.2);
                out.pointRadius = spec.labels.length > 60 ? 0 : 2;
                out.tension = 0.2;
                out.fill = !!spec.stacked;
            } else if (spec.type === "radar") {
                out.borderColor = color;
                out.backgroundColor = withAlpha(color, 0.2);
                out.pointBackgroundColor = color;
            } else {
                out.borderColor = color;
                out.backgroundColor = spec.type === "scatter" ? color : withAlpha(color, 0.75);
            }
            return out;
        });
        var options = {
            responsive: true,
            maintainAspectRatio: false,
            animation: false,
            color: text,
            plugins: {
                title: { display: !!spec.title, text: spec.title, color: text },
                legend: { display: round || datasets.length > 1, labels: { color: text } },
            },
        };
        function axis(title, stacked) {
            return {
                stacked: !!stacked,
                title: { display: !!title, text: title, color: muted },
                ticks: { color: muted },
                grid: { color: line },
                border: { color: line },
            };
        }
        if (spec.type === "radar") {
            options.scales = {
                r: {
                    grid: { color: line },
                    angleLines: { color: line },
                    pointLabels: { color: text },
                    ticks: { color: muted, backdropColor: "transparent" },
                },
            };
        } else if (!round) {
            options.scales = { x: axis(spec.x_label, spec.stacked), y: axis(spec.y_label, spec.stacked) };
            if (spec.type === "scatter") {
                options.scales.x.type = "linear";
            }
        }
        return {
            type: spec.type,
            data: { labels: spec.type === "scatter" ? undefined : spec.labels, datasets: datasets },
            options: options,
        };
    }

    function drawCharts() {
        if (!window.Chart) {
            return;
        }
        window.Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
        charts.forEach(function (c) { c.chart.destroy(); });
        var fresh = !charts.length;
        if (fresh) {
            var wraps = doc.querySelectorAll(".chart-wrap");
            for (var i = 0; i < wraps.length; i++) {
                var script = wraps[i].querySelector("script.chart-spec");
                var canvas = wraps[i].querySelector("canvas");
                if (!script || !canvas) {
                    continue;
                }
                try {
                    charts.push({ canvas: canvas, spec: JSON.parse(script.textContent), chart: null });
                } catch (e) {
                    errorNote(wraps[i], "Chart data could not be loaded.");
                }
            }
        }
        charts.forEach(function (c) {
            try {
                c.chart = new window.Chart(c.canvas, chartConfig(c.spec));
            } catch (e) {
                c.chart = { destroy: function () {} };
                if (fresh) {
                    errorNote(c.canvas.parentNode, "Chart failed to render: " + ((e && e.message) || e));
                }
            }
        });
    }

    // Widget frames: grow and shrink with the widget's content.

    window.addEventListener("message", function (e) {
        var data = e.data;
        if (!data || data.type !== "rf-widget-resize" || typeof data.height !== "number" || !isFinite(data.height)) {
            return;
        }
        var frames = doc.querySelectorAll("iframe.widget-frame");
        for (var i = 0; i < frames.length; i++) {
            if (frames[i].contentWindow !== e.source) {
                continue;
            }
            var height = Math.max(80, Math.min(2400, Math.ceil(data.height)));
            var current = parseFloat(frames[i].style.height) || 0;
            if (Math.abs(height - current) >= 2) {
                frames[i].style.height = height + "px";
            }
            return;
        }
    });

    // Copy buttons

    function copyButton(label, getText) {
        var button = document.createElement("button");
        button.type = "button";
        button.className = "button";
        button.textContent = label;
        var timer = null;
        button.addEventListener("click", function () {
            navigator.clipboard.writeText(getText()).then(function () {
                button.textContent = "[copied!]";
            }, function () {
                button.textContent = "[failed]";
            }).then(function () {
                clearTimeout(timer);
                timer = setTimeout(function () { button.textContent = label; }, 1500);
            });
        });
        return button;
    }

    function addCopyButtons() {
        if (!navigator.clipboard || !window.isSecureContext) {
            return;
        }
        var link = document.getElementById("copy-link");
        if (link) {
            var copyLink = copyButton("[copy url]", function () {
                return location.origin + location.pathname;
            });
            copyLink.id = "copy-link";
            link.replaceWith(copyLink);
        }
        var blocks = doc.querySelectorAll(".code-wrap");
        for (var i = 0; i < blocks.length; i++) {
            (function (wrap) {
                var code = wrap.querySelector("code");
                if (!code) {
                    return;
                }
                var button = copyButton("[copy code]", function () { return code.textContent; });
                button.classList.add("copy-code");
                wrap.appendChild(button);
            })(blocks[i]);
        }
    }

    addCopyButtons();
    drawMath();
    setupMermaid();
    drawCharts();
    if (darkQuery && darkQuery.addEventListener) {
        darkQuery.addEventListener("change", function () {
            drawMermaid();
            drawCharts();
        });
    }
})();
