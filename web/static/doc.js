// The !ask document pages (/d/<doc_id>). The server sends escaped TeX, Mermaid
// source and chart JSON; this draws them with the vendored KaTeX, Mermaid and
// Chart.js (each loaded only when the page uses it), keeps widget frames as
// tall as their content, and adds the copy buttons. It also highlights the
// section a `#k3fa` link points at, and marks the blocks that changed since this
// browser last opened the document (or, on a diff page, since the earlier
// revision). Without it the page still reads: the sources show as text.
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

    var MERMAID_MIN_SCALE = 0.78;
    var MERMAID_MAX_BREAKOUT = 1200;
    var MERMAID_MAX_INLINE_H = 620;
    var MERMAID_MAX_VH = 0.72;

    var diagrams = [];
    var diagramCount = 0;
    var mermaidRenderGen = 0;
    var mermaidResizeTimer = null;

    var modal = null;
    var modalStage = null;
    var modalCanvas = null;
    var modalZoomLabel = null;
    var activeModal = null;
    var modalHistory = false;
    var modalZoom = 1;
    var modalX = 0;
    var modalY = 0;

    function svgIntrinsicSize(svg) {
        var vb = svg.viewBox && svg.viewBox.baseVal;
        if (vb && vb.width > 0 && vb.height > 0) {
            return { w: vb.width, h: vb.height };
        }
        var rawW = svg.getAttribute("width") || "";
        var rawH = svg.getAttribute("height") || "";
        if (rawW && rawH && rawW.indexOf("%") === -1 && rawH.indexOf("%") === -1) {
            var attrW = parseFloat(rawW);
            var attrH = parseFloat(rawH);
            if (attrW > 0 && attrH > 0) {
                return { w: attrW, h: attrH };
            }
        }
        try {
            var box = svg.getBBox();
            if (box && box.width > 0 && box.height > 0) {
                return { w: box.width, h: box.height };
            }
        } catch (e) {
            // SVG is hidden (e.g. inside a closed <details>).
        }
        return null;
    }

    function resetMermaidWrap(d) {
        var wrap = d.wrap;
        wrap.style.width = "";
        wrap.style.marginLeft = "";
        wrap.classList.remove("is-scrollable", "is-scaled");
        d.el.classList.remove("sized");
        if (d.expandBtn) {
            d.expandBtn.remove();
            d.expandBtn = null;
        }
    }

    function sizeMermaid(d) {
        if (!d.svg || activeModal === d) {
            return;
        }
        if (!d.vbW || !d.vbH) {
            var measured = svgIntrinsicSize(d.svg);
            if (!measured) {
                return;
            }
            d.vbW = measured.w;
            d.vbH = measured.h;
        }
        var wrap = d.wrap;
        wrap.style.width = "";
        wrap.style.marginLeft = "";

        var colW = wrap.clientWidth || doc.clientWidth || 800;
        var canBreakout = wrap.parentElement === doc;
        var viewportW = Math.max(0, document.documentElement.clientWidth - 32);
        var maxBreakoutW = canBreakout ? Math.max(colW, Math.min(MERMAID_MAX_BREAKOUT, viewportW)) : colW;
        var maxInlineH = Math.max(260, Math.min(MERMAID_MAX_INLINE_H, Math.round(window.innerHeight * MERMAID_MAX_VH)));

        var availW = d.vbW > colW ? Math.min(d.vbW, maxBreakoutW) : colW;
        var fitW = availW / d.vbW;
        var fitH = d.vbH > maxInlineH ? (maxInlineH / d.vbH) : 1;
        var scale = Math.max(MERMAID_MIN_SCALE, Math.min(1, fitW, fitH));

        var renderW = Math.max(1, Math.round(d.vbW * scale));
        var renderH = Math.max(1, Math.round(d.vbH * scale));

        var effectiveW = colW;
        if (canBreakout && renderW > colW && maxBreakoutW > colW) {
            var targetW = renderW > maxBreakoutW ? maxBreakoutW : Math.min(maxBreakoutW, renderW);
            var offset = Math.floor((targetW - colW) / 2);
            wrap.style.width = targetW + "px";
            wrap.style.marginLeft = (-offset) + "px";
            effectiveW = targetW;
        }

        d.svg.removeAttribute("width");
        d.svg.removeAttribute("height");
        d.svg.style.maxWidth = "none";
        d.svg.style.width = renderW + "px";
        d.svg.style.height = renderH + "px";
        d.el.classList.add("sized");

        wrap.classList.toggle("is-scrollable", renderW > effectiveW + 2);
        wrap.classList.toggle("is-scaled", scale < 0.99);
    }

    function sizeAllMermaid() {
        for (var i = 0; i < diagrams.length; i++) {
            sizeMermaid(diagrams[i]);
        }
    }

    function scheduleMermaidResize() {
        clearTimeout(mermaidResizeTimer);
        mermaidResizeTimer = setTimeout(sizeAllMermaid, 60);
    }

    function applyModalTransform() {
        if (!activeModal || !activeModal.svg) {
            return;
        }
        var w = Math.max(1, Math.round(activeModal.vbW * modalZoom));
        var h = Math.max(1, Math.round(activeModal.vbH * modalZoom));
        activeModal.svg.style.width = w + "px";
        activeModal.svg.style.height = h + "px";
        modalCanvas.style.transform = "translate(" + Math.round(modalX) + "px, " + Math.round(modalY) + "px)";
        modalZoomLabel.textContent = Math.round(modalZoom * 100) + "%";
    }

    function centerModalAt(zoom) {
        if (!activeModal || !modalStage) {
            return;
        }
        var rect = modalStage.getBoundingClientRect();
        modalZoom = Math.max(0.2, Math.min(4, zoom));
        modalX = (rect.width - activeModal.vbW * modalZoom) / 2;
        modalY = (rect.height - activeModal.vbH * modalZoom) / 2;
        applyModalTransform();
    }

    function fitModal() {
        if (!activeModal || !modalStage) {
            return;
        }
        var rect = modalStage.getBoundingClientRect();
        var pad = 40;
        var availW = Math.max(60, rect.width - pad);
        var availH = Math.max(60, rect.height - pad);
        var fit = Math.min(availW / activeModal.vbW, availH / activeModal.vbH);
        centerModalAt(Math.min(1.5, fit));
    }

    function zoomModalTo(nextZoom, cx, cy) {
        if (!activeModal || !modalStage) {
            return;
        }
        var rect = modalStage.getBoundingClientRect();
        var fx = typeof cx === "number" ? cx : rect.width / 2;
        var fy = typeof cy === "number" ? cy : rect.height / 2;
        var clamped = Math.max(0.2, Math.min(4, nextZoom));
        var ratio = clamped / modalZoom;
        modalX = fx - (fx - modalX) * ratio;
        modalY = fy - (fy - modalY) * ratio;
        modalZoom = clamped;
        applyModalTransform();
    }

    function restoreModalDiagram() {
        if (!activeModal) {
            return;
        }
        var d = activeModal;
        activeModal = null;
        if (d.svg && d.svg.parentNode === modalCanvas) {
            d.svg.style.margin = "";
            d.el.appendChild(d.svg);
        }
        d.el.style.minHeight = "";
        sizeMermaid(d);
    }

    function closeMermaidModal() {
        if (modal && modal.open) {
            modal.close();
        } else {
            restoreModalDiagram();
        }
    }

    function modalButton(label, title, onClick) {
        var btn = document.createElement("button");
        btn.type = "button";
        btn.className = "button";
        btn.textContent = label;
        btn.title = title;
        btn.addEventListener("click", onClick);
        return btn;
    }

    function ensureMermaidModal() {
        if (modal || typeof HTMLDialogElement !== "function") {
            return modal;
        }
        modal = document.createElement("dialog");
        modal.className = "mermaid-modal";
        modal.setAttribute("aria-label", "Diagram viewer");

        var bar = document.createElement("div");
        bar.className = "mermaid-modal-bar";

        var info = document.createElement("div");
        info.className = "mermaid-modal-info";
        modalZoomLabel = document.createElement("span");
        modalZoomLabel.className = "muted";
        modalZoomLabel.textContent = "100%";
        var hint = document.createElement("span");
        hint.className = "muted mermaid-modal-hint";
        hint.textContent = "drag to pan · scroll to zoom";
        info.appendChild(modalZoomLabel);
        info.appendChild(hint);

        var controls = document.createElement("div");
        controls.className = "mermaid-modal-controls";
        controls.appendChild(modalButton("[-]", "Zoom out", function () { zoomModalTo(modalZoom / 1.25); }));
        controls.appendChild(modalButton("[100%]", "Actual size", function () { centerModalAt(1); }));
        controls.appendChild(modalButton("[fit]", "Fit to window", fitModal));
        controls.appendChild(modalButton("[+]", "Zoom in", function () { zoomModalTo(modalZoom * 1.25); }));
        controls.appendChild(modalButton("[close]", "Close (Esc)", closeMermaidModal));

        bar.appendChild(info);
        bar.appendChild(controls);

        modalStage = document.createElement("div");
        modalStage.className = "mermaid-modal-stage";
        modalCanvas = document.createElement("div");
        modalCanvas.className = "mermaid-modal-canvas";
        modalStage.appendChild(modalCanvas);

        modal.appendChild(bar);
        modal.appendChild(modalStage);
        document.body.appendChild(modal);

        modal.addEventListener("close", function () {
            restoreModalDiagram();
            // Closed by Esc or [close]: drop the history entry opening pushed.
            if (modalHistory) {
                modalHistory = false;
                if (history.state && history.state.mermaidModal) {
                    history.back();
                }
            }
        });
        // Back closes the viewer instead of leaving the page.
        window.addEventListener("popstate", function () {
            if (modalHistory) {
                modalHistory = false;
                if (modal.open) {
                    modal.close();
                }
            }
        });
        modal.addEventListener("keydown", function (e) {
            if (!activeModal) {
                return;
            }
            if (e.key === "+" || e.key === "=") {
                e.preventDefault();
                zoomModalTo(modalZoom * 1.25);
            } else if (e.key === "-" || e.key === "_") {
                e.preventDefault();
                zoomModalTo(modalZoom / 1.25);
            } else if (e.key === "0") {
                e.preventDefault();
                centerModalAt(1);
            } else if (e.key === "f" || e.key === "F") {
                e.preventDefault();
                fitModal();
            }
        });

        modalStage.addEventListener("wheel", function (e) {
            if (!activeModal) {
                return;
            }
            e.preventDefault();
            var rect = modalStage.getBoundingClientRect();
            var delta = e.deltaY * (e.deltaMode === 1 ? 20 : 1);
            var factor = Math.max(0.75, Math.min(1.33, Math.pow(1.0016, -delta)));
            zoomModalTo(modalZoom * factor, e.clientX - rect.left, e.clientY - rect.top);
        }, { passive: false });

        var pointers = {};
        var pointerOrder = [];
        var pinchDist = 0;
        var pinchMid = null;

        function pairMetrics() {
            var a = pointers[pointerOrder[0]];
            var b = pointers[pointerOrder[1]];
            return {
                dist: Math.hypot(b.x - a.x, b.y - a.y),
                mx: (a.x + b.x) / 2,
                my: (a.y + b.y) / 2,
            };
        }

        modalStage.addEventListener("pointerdown", function (e) {
            if (!activeModal || (e.pointerType === "mouse" && e.button !== 0)) {
                return;
            }
            if (modalStage.setPointerCapture) {
                modalStage.setPointerCapture(e.pointerId);
            }
            pointers[e.pointerId] = { x: e.clientX, y: e.clientY };
            if (pointerOrder.indexOf(e.pointerId) === -1) {
                pointerOrder.push(e.pointerId);
            }
            modalStage.classList.add("is-dragging");
            if (pointerOrder.length === 2) {
                var m = pairMetrics();
                pinchDist = m.dist;
                pinchMid = { x: m.mx, y: m.my };
            }
        });

        modalStage.addEventListener("pointermove", function (e) {
            if (!activeModal || !pointers[e.pointerId]) {
                return;
            }
            var prev = pointers[e.pointerId];
            var dx = e.clientX - prev.x;
            var dy = e.clientY - prev.y;
            pointers[e.pointerId] = { x: e.clientX, y: e.clientY };
            if (pointerOrder.length === 1) {
                modalX += dx;
                modalY += dy;
                applyModalTransform();
            } else if (pointerOrder.length >= 2) {
                var m = pairMetrics();
                var rect = modalStage.getBoundingClientRect();
                if (pinchMid) {
                    modalX += m.mx - pinchMid.x;
                    modalY += m.my - pinchMid.y;
                }
                if (pinchDist > 4 && m.dist > 4) {
                    zoomModalTo(modalZoom * (m.dist / pinchDist), m.mx - rect.left, m.my - rect.top);
                } else {
                    applyModalTransform();
                }
                pinchDist = m.dist;
                pinchMid = { x: m.mx, y: m.my };
            }
        });

        function releasePointer(e) {
            delete pointers[e.pointerId];
            var idx = pointerOrder.indexOf(e.pointerId);
            if (idx !== -1) {
                pointerOrder.splice(idx, 1);
            }
            if (pointerOrder.length < 2) {
                pinchDist = 0;
                pinchMid = null;
            }
            if (!pointerOrder.length) {
                modalStage.classList.remove("is-dragging");
            }
        }

        modalStage.addEventListener("pointerup", releasePointer);
        modalStage.addEventListener("pointercancel", releasePointer);
        modalStage.addEventListener("dblclick", function (e) {
            if (!activeModal) {
                return;
            }
            var rect = modalStage.getBoundingClientRect();
            if (Math.abs(modalZoom - 1) < 0.08) {
                fitModal();
            } else {
                zoomModalTo(1, e.clientX - rect.left, e.clientY - rect.top);
            }
        });

        return modal;
    }

    function openMermaidModal(d) {
        if (!d || !d.svg || !d.vbW || !d.vbH) {
            return;
        }
        var dialog = ensureMermaidModal();
        if (!dialog) {
            return;
        }
        if (activeModal) {
            restoreModalDiagram();
        }
        var h = d.el.getBoundingClientRect().height;
        if (h > 0) {
            d.el.style.minHeight = Math.ceil(h) + "px";
        }
        activeModal = d;
        d.svg.style.margin = "0";
        modalCanvas.appendChild(d.svg);
        if (!dialog.open) {
            dialog.showModal();
            if (!modalHistory) {
                try {
                    history.pushState({ mermaidModal: true }, "");
                    modalHistory = true;
                } catch (err) {
                    modalHistory = false;
                }
            }
        }
        fitModal();
    }

    function attachMermaidControls(d) {
        if (typeof HTMLDialogElement !== "function") {
            return;
        }
        if (!d.expandBtn) {
            var btn = document.createElement("button");
            btn.type = "button";
            btn.className = "button mermaid-expand";
            btn.textContent = "[expand]";
            btn.addEventListener("click", function () { openMermaidModal(d); });
            d.wrap.appendChild(btn);
            d.expandBtn = btn;
        }
        if (!d.clickBound) {
            d.clickBound = true;
            d.el.addEventListener("click", function (e) {
                if (!d.svg || !d.svg.contains(e.target) || e.target.closest("a")) {
                    return;
                }
                var sel = window.getSelection ? window.getSelection().toString() : "";
                if (sel) {
                    return;
                }
                openMermaidModal(d);
            });
        }
    }

    function setupMermaid() {
        if (!window.mermaid) {
            return;
        }
        var nodes = doc.querySelectorAll("pre.mermaid");
        for (var i = 0; i < nodes.length; i++) {
            diagrams.push({
                el: nodes[i],
                wrap: nodes[i].parentNode,
                source: nodes[i].textContent,
                svg: null,
                vbW: 0,
                vbH: 0,
                expandBtn: null,
                clickBound: false,
                note: null,
            });
        }
        if (!diagrams.length) {
            return;
        }
        window.addEventListener("resize", scheduleMermaidResize);
        doc.addEventListener("toggle", scheduleMermaidResize, true);
        if (window.ResizeObserver) {
            new ResizeObserver(scheduleMermaidResize).observe(doc);
        }
        drawMermaid();
    }

    function drawMermaid() {
        if (!window.mermaid || !diagrams.length) {
            return;
        }
        closeMermaidModal();
        mermaidRenderGen += 1;
        var gen = mermaidRenderGen;
        var bodyStyle = getComputedStyle(document.body);
        var bodyFontSize = parseFloat(bodyStyle.fontSize) || 14.4;
        var diagramFontPx = Math.max(12, Math.min(14, Math.round(bodyFontSize * 0.92)));
        window.mermaid.initialize({
            startOnLoad: false,
            securityLevel: "strict",
            theme: isDark() ? "dark" : "default",
            fontFamily: bodyStyle.fontFamily,
            fontSize: diagramFontPx,
            themeVariables: {
                fontFamily: bodyStyle.fontFamily,
                fontSize: diagramFontPx + "px",
            },
            flowchart: {
                useMaxWidth: true,
                nodeSpacing: 30,
                rankSpacing: 36,
                padding: 10,
                diagramPadding: 8,
                wrappingWidth: 180,
            },
            sequence: {
                useMaxWidth: true,
                actorMargin: 36,
                messageMargin: 28,
                boxMargin: 8,
            },
            state: {
                useMaxWidth: true,
                padding: 10,
            },
        });
        diagrams.forEach(function (d) {
            diagramCount += 1;
            var id = "rf-mermaid-" + diagramCount;
            window.mermaid.render(id, d.source).then(function (out) {
                if (gen !== mermaidRenderGen) {
                    return;
                }
                d.el.innerHTML = out.svg;
                d.el.classList.add("drawn");
                if (out.bindFunctions) {
                    out.bindFunctions(d.el);
                }
                if (d.note) {
                    d.note.remove();
                    d.note = null;
                }
                d.svg = d.el.querySelector("svg");
                d.vbW = 0;
                d.vbH = 0;
                if (d.svg) {
                    sizeMermaid(d);
                    attachMermaidControls(d);
                }
            }).catch(function (e) {
                if (gen !== mermaidRenderGen) {
                    return;
                }
                var stray = document.getElementById("d" + id);
                if (stray) {
                    stray.remove();
                }
                d.svg = null;
                d.vbW = 0;
                d.vbH = 0;
                resetMermaidWrap(d);
                d.el.textContent = d.source;
                d.el.classList.remove("drawn");
                if (!d.note) {
                    errorNote(d.wrap, "Diagram failed to render: " + ((e && e.message) || e));
                    d.note = d.wrap.previousSibling;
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

    // Sections: a `#k3fa` link points at a heading. Its section (up to the next
    // heading of the same or a higher level) is highlighted for a moment, and the
    // page keeps it in view while diagrams, math and charts change the layout.

    var ANCHOR_RE = /^[a-z][a-z0-9]{3}$/;
    var docId = doc.getAttribute("data-doc") || "";
    var rev = parseInt(doc.getAttribute("data-rev"), 10) || 0;
    var view = doc.getAttribute("data-view") || "latest";
    var banner = document.getElementById("doc-banner");
    var userScrolled = false;

    ["wheel", "touchmove", "mousedown", "keydown"].forEach(function (name) {
        window.addEventListener(name, function () { userScrolled = true; }, { passive: true, once: true });
    });

    function headingLevel(el) {
        var m = /^H([1-6])$/.exec(el.tagName);
        return m ? parseInt(m[1], 10) : 0;
    }

    function sectionOf(heading) {
        var level = headingLevel(heading);
        var out = [heading];
        for (var el = heading.nextElementSibling; el; el = el.nextElementSibling) {
            var l = headingLevel(el);
            if ((l && l <= level) || el.classList.contains("page-note")) {
                break;
            }
            out.push(el);
        }
        return out;
    }

    function openParents(el) {
        for (var p = el.parentElement; p && p !== doc; p = p.parentElement) {
            if (p.tagName === "DETAILS") {
                p.open = true;
            }
        }
    }

    function hashId() {
        try {
            return decodeURIComponent(location.hash.slice(1));
        } catch (e) {
            return "";
        }
    }

    function keepInView(el) {
        el.scrollIntoView({ block: "start" });
        if (!window.ResizeObserver) {
            return;
        }
        var until = Date.now() + 5000;
        var observer = new ResizeObserver(function () {
            if (userScrolled || Date.now() > until) {
                observer.disconnect();
                return;
            }
            el.scrollIntoView({ block: "start" });
        });
        observer.observe(doc);
        setTimeout(function () { observer.disconnect(); }, 5000);
    }

    var missingNote = null;

    function showMissing(id) {
        if (missingNote || !docId) {
            return;
        }
        missingNote = document.createElement("p");
        missingNote.className = "doc-banner";
        missingNote.appendChild(document.createTextNode(
            "That section isn't in this revision."));
        var link = document.createElement("a");
        link.href = "/d/" + docId + "/anchor/" + encodeURIComponent(id);
        link.textContent = "[find in history]";
        missingNote.appendChild(link);
        doc.insertBefore(missingNote, doc.firstChild);
    }

    function showTarget(settle) {
        var marked = doc.querySelectorAll(".section-target");
        for (var i = 0; i < marked.length; i++) {
            marked[i].classList.remove("section-target");
        }
        var id = hashId();
        if (!id) {
            return;
        }
        var el = document.getElementById(id);
        if (!el || !doc.contains(el)) {
            if (ANCHOR_RE.test(id) && view !== "diff") {
                showMissing(id);
            }
            return;
        }
        openParents(el);
        var parts = headingLevel(el) ? sectionOf(el) : [el];
        // Restart the highlight's animation when the same link is followed again.
        void doc.offsetWidth;
        parts.forEach(function (part) { part.classList.add("section-target"); });
        if (settle) {
            keepInView(el);
        } else {
            el.scrollIntoView({ block: "start" });
        }
    }

    window.addEventListener("hashchange", function () { showTarget(false); });

    // What changed. Every block has a `data-h` hash of its source. On the latest
    // revision, the hashes this browser saw last time (localStorage) mark what's
    // new or edited since; a diff page marks what its earlier revision lacked.

    var SEEN_PREFIX = "rfdoc:";
    var SEEN_INDEX = "rfdoc-index";
    var MAX_SEEN_DOCS = 100;

    function pageHashes() {
        var out = [];
        var seen = {};
        var blocks = doc.querySelectorAll("[data-h]");
        for (var i = 0; i < blocks.length; i++) {
            var h = blocks[i].getAttribute("data-h");
            if (h && !seen[h]) {
                seen[h] = true;
                out.push(h);
            }
        }
        return out;
    }

    function readSeen() {
        try {
            var data = JSON.parse(localStorage.getItem(SEEN_PREFIX + docId) || "null");
            return data && typeof data.rev === "number" && Array.isArray(data.h) ? data : null;
        } catch (e) {
            return null;
        }
    }

    function saveSeen(hashes) {
        try {
            var now = Date.now();
            localStorage.setItem(SEEN_PREFIX + docId, JSON.stringify({ rev: rev, h: hashes, t: now }));
            var index = [];
            try {
                index = JSON.parse(localStorage.getItem(SEEN_INDEX) || "[]");
            } catch (e) {
                index = [];
            }
            if (!Array.isArray(index)) {
                index = [];
            }
            index = index.filter(function (entry) { return Array.isArray(entry) && entry[0] !== docId; });
            index.push([docId, now]);
            while (index.length > MAX_SEEN_DOCS) {
                localStorage.removeItem(SEEN_PREFIX + index.shift()[0]);
            }
            localStorage.setItem(SEEN_INDEX, JSON.stringify(index));
        } catch (e) {
            // Private windows and blocked storage: nothing is remembered.
        }
    }

    // Marks the blocks whose hash isn't in `known`, innermost only: a list with
    // one edited item marks that item, not the whole list.
    function markChanged(known) {
        var blocks = doc.querySelectorAll("[data-h]");
        var changed = [];
        for (var i = 0; i < blocks.length; i++) {
            if (!known[blocks[i].getAttribute("data-h")]) {
                changed.push(blocks[i]);
            }
        }
        var outer = new Set();
        var all = new Set(changed);
        changed.forEach(function (el) {
            for (var p = el.parentElement; p && p !== doc; p = p.parentElement) {
                if (all.has(p)) {
                    outer.add(p);
                }
            }
        });
        var leaves = changed.filter(function (el) { return !outer.has(el); });
        leaves.forEach(function (el) { el.classList.add("doc-changed"); });
        changedBlocks = leaves;
        watchMarks();
        return leaves;
    }

    // The marks: one bar in the left gutter per run of changed blocks. A block
    // inside a closed `::: details` marks the details. They follow the layout as
    // diagrams, charts, widgets and details change it.

    var changedBlocks = [];
    var marks = null;
    var marksQueued = false;
    var MERGE_GAP_PX = 28;

    function layoutMarks() {
        marksQueued = false;
        if (!changedBlocks.length) {
            if (marks) {
                marks.textContent = "";
            }
            return;
        }
        if (!marks) {
            marks = document.createElement("div");
            marks.className = "change-marks";
            marks.setAttribute("aria-hidden", "true");
            doc.appendChild(marks);
        }
        var base = doc.getBoundingClientRect();
        var spans = [];
        changedBlocks.forEach(function (el) {
            var closed = el.parentElement ? el.parentElement.closest("details:not([open])") : null;
            var box = (closed && doc.contains(closed) ? closed : el).getBoundingClientRect();
            if (box.height > 0) {
                spans.push([box.top - base.top, box.bottom - base.top]);
            }
        });
        spans.sort(function (a, b) { return a[0] - b[0]; });
        var merged = [];
        spans.forEach(function (span) {
            var last = merged[merged.length - 1];
            if (last && span[0] - last[1] <= MERGE_GAP_PX) {
                last[1] = Math.max(last[1], span[1]);
            } else {
                merged.push([span[0], span[1]]);
            }
        });
        marks.textContent = "";
        merged.forEach(function (span) {
            var bar = document.createElement("div");
            bar.className = "change-mark";
            bar.style.top = span[0] + "px";
            bar.style.height = (span[1] - span[0]) + "px";
            marks.appendChild(bar);
        });
    }

    function queueMarks() {
        if (!marksQueued) {
            marksQueued = true;
            requestAnimationFrame(layoutMarks);
        }
    }

    var marksWatched = false;

    function watchMarks() {
        queueMarks();
        if (marksWatched) {
            return;
        }
        marksWatched = true;
        if (window.ResizeObserver) {
            new ResizeObserver(queueMarks).observe(doc);
        }
        window.addEventListener("resize", queueMarks);
        doc.addEventListener("toggle", queueMarks, true);
    }

    function clearMarks() {
        var marked = doc.querySelectorAll(".doc-changed");
        for (var i = 0; i < marked.length; i++) {
            marked[i].classList.remove("doc-changed", "doc-current");
        }
        changedBlocks = [];
        layoutMarks();
    }

    function bannerButton(label, onClick) {
        var button = document.createElement("button");
        button.type = "button";
        button.className = "button";
        button.textContent = label;
        button.addEventListener("click", onClick);
        return button;
    }

    // A banner with [next ↓] sticks below the fixed top bar while the page
    // scrolls. --bar-h is the top bar's height (it wraps on narrow screens) and
    // --doc-top how much of the window the two cover, for headings' scroll margin.
    var stuckWatched = false;

    function layoutStuck() {
        var bar = document.querySelector(".top-bar");
        var barH = bar ? bar.offsetHeight : 0;
        var bannerH = banner && !banner.hidden && banner.classList.contains("sticky") ? banner.offsetHeight : 0;
        var root = document.documentElement.style;
        root.setProperty("--bar-h", barH + "px");
        root.setProperty("--doc-top", (barH + bannerH + 16) + "px");
    }

    function stickBanner() {
        banner.classList.add("sticky");
        layoutStuck();
        if (stuckWatched) {
            return;
        }
        stuckWatched = true;
        if (window.ResizeObserver) {
            var observer = new ResizeObserver(layoutStuck);
            observer.observe(banner);
            var bar = document.querySelector(".top-bar");
            if (bar) {
                observer.observe(bar);
            }
        }
        window.addEventListener("resize", layoutStuck);
    }

    function addNextButton(changed) {
        stickBanner();
        var next = 0;
        return bannerButton("[next ↓]", function () {
            var current = doc.querySelector(".doc-current");
            if (current) {
                current.classList.remove("doc-current");
            }
            var el = changed[next % changed.length];
            next++;
            openParents(el);
            // Restart the flash when the same block comes round again.
            void el.offsetWidth;
            el.classList.add("doc-current");
            el.scrollIntoView({ block: "center", behavior: "smooth" });
        });
    }

    function plural(n, word) {
        return n + " " + word + (n === 1 ? "" : "s");
    }

    function showSinceLastVisit() {
        if (view !== "latest" || !docId || !banner) {
            return;
        }
        var hashes = pageHashes();
        var seen = readSeen();
        saveSeen(hashes);
        if (!seen || seen.rev === rev) {
            return;
        }
        var known = {};
        seen.h.forEach(function (h) { known[h] = true; });
        var changed = markChanged(known);
        var text = changed.length
            ? "Updated since your last visit (rev " + seen.rev + " → " + rev + "): "
                + plural(changed.length, "change") + " marked."
            : "Updated since your last visit (rev " + seen.rev + " → " + rev + "): content removed.";
        banner.textContent = text;
        if (changed.length) {
            banner.appendChild(addNextButton(changed));
        }
        if (seen.rev < rev) {
            var link = document.createElement("a");
            link.href = "/d/" + docId + "/diff/" + seen.rev + ".." + rev;
            link.textContent = "[changes]";
            banner.appendChild(link);
        }
        banner.appendChild(bannerButton("[dismiss]", function () {
            clearMarks();
            banner.hidden = true;
            layoutStuck();
        }));
        banner.hidden = false;
    }

    function showDiff() {
        var data = document.getElementById("doc-compare");
        if (view !== "diff" || !data || !banner) {
            return;
        }
        var known = {};
        try {
            JSON.parse(data.textContent).forEach(function (h) { known[h] = true; });
        } catch (e) {
            return;
        }
        var changed = markChanged(known);
        banner.appendChild(document.createTextNode(" " + plural(changed.length, "change") + "."));
        if (changed.length) {
            banner.appendChild(addNextButton(changed));
        }
    }

    addCopyButtons();
    showSinceLastVisit();
    showDiff();
    showTarget(true);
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
