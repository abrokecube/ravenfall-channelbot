// The live pages' WebSocket (/s/, /h/ and /p/ `.../events`): JSON messages
// `{type, data}`, answers to the server's pings, and reconnects with backoff.
//
//   var sock = rfSocket({
//       url: function () { return "/p/town/events"; },  // a path, read on each connect
//       onMessage: function (type, data) {},
//       onState: function (state, info) {},  // "open", "reconnecting", "ended", "failed"
//   });
//   sock.start(); sock.send({type: "range", range: 3600}); sock.stop();
//
// "ended" follows a `done` or `gone` message. "failed" is a refusal that
// reconnecting won't fix (info.code, info.reason): 4404 gone, 4429 too many
// connections. The server closes with 4000 to have the page reconnect for a
// fresh state.
//
// The server pings every 25 s. A connection that hears nothing for SILENT_MS
// (a NAT or tunnel that dropped it without closing it) is closed and opened
// again at once, rather than after the browser gives up on it minutes later.
(function () {
    "use strict";

    var RESYNC = 4000;
    var PERMANENT = { 1008: true, 1009: true, 4400: true, 4403: true, 4404: true, 4429: true };
    var FIRST_DELAY_MS = 1000;
    var MAX_DELAY_MS = 30000;
    // A connection that stays up this long resets the backoff.
    var STABLE_MS = 10000;
    // Nearly two missed pings, checked every WATCH_MS.
    var SILENT_MS = 45000;
    var WATCH_MS = 5000;

    function socketUrl(path) {
        var scheme = window.location.protocol === "https:" ? "wss:" : "ws:";
        return scheme + "//" + window.location.host + path;
    }

    window.rfSocket = function (opts) {
        var ws = null;
        var running = false;
        var ended = false;
        var attempts = 0;
        var retryTimer = null;
        var stableTimer = null;
        var watchTimer = null;
        var lastRecv = 0;

        function state(name, info) {
            if (opts.onState) {
                opts.onState(name, info || {});
            }
        }

        function send(message) {
            if (!ws || ws.readyState !== 1) {
                return false;
            }
            try {
                ws.send(JSON.stringify(message));
                return true;
            } catch (e) {
                return false;
            }
        }

        function backoff() {
            var base = Math.min(MAX_DELAY_MS, FIRST_DELAY_MS * Math.pow(2, attempts));
            attempts++;
            // Full jitter on the upper half, so a site restart doesn't bring every page back at once.
            return base / 2 + Math.random() * base / 2;
        }

        // `soon`: the server asked for a fresh start, so the first try goes at once
        // (a connection that keeps ending that way backs off like any other).
        function retry(info, soon) {
            clearTimeout(retryTimer);
            var delay = soon && attempts === 0 ? Math.random() * 250 : backoff();
            if (soon && attempts === 0) {
                attempts = 1;
            }
            retryTimer = setTimeout(open, delay);
            state("reconnecting", info);
        }

        function unwatch() {
            clearInterval(watchTimer);
            watchTimer = null;
        }

        // Closes a connection that has gone silent and opens another now. The old
        // socket's close event may never come, so it's let go of here.
        function watch(sock) {
            unwatch();
            watchTimer = setInterval(function () {
                if (ws !== sock || Date.now() - lastRecv <= SILENT_MS) {
                    return;
                }
                unwatch();
                ws = null;
                clearTimeout(stableTimer);
                try {
                    sock.close(4000);
                } catch (e) {
                    // Already closing
                }
                if (running) {
                    retry({ code: 1006, reason: "No answer" }, true);
                }
            }, WATCH_MS);
        }

        function open() {
            retryTimer = null;
            if (ws || !running) {
                return;
            }
            var sock;
            try {
                sock = new WebSocket(socketUrl(opts.url()));
            } catch (e) {
                retry({});
                return;
            }
            ws = sock;
            sock.onopen = function () {
                if (ws !== sock) {
                    return;
                }
                clearTimeout(stableTimer);
                stableTimer = setTimeout(function () { attempts = 0; }, STABLE_MS);
                lastRecv = Date.now();
                watch(sock);
                state("open");
            };
            sock.onmessage = function (event) {
                if (ws !== sock) {
                    return;
                }
                lastRecv = Date.now();
                var message;
                try {
                    message = JSON.parse(event.data);
                } catch (e) {
                    return;
                }
                if (!message || typeof message.type !== "string") {
                    return;
                }
                if (message.type === "ping") {
                    send({ type: "pong" });
                    return;
                }
                if (message.type === "done" || message.type === "gone") {
                    ended = true;
                }
                opts.onMessage(message.type, message.data || {});
            };
            sock.onclose = function (event) {
                if (ws !== sock) {
                    return;
                }
                ws = null;
                unwatch();
                clearTimeout(stableTimer);
                if (!running) {
                    return;
                }
                var info = { code: event.code, reason: event.reason || "" };
                if (ended) {
                    running = false;
                    state("ended", info);
                } else if (PERMANENT[event.code]) {
                    running = false;
                    state("failed", info);
                } else {
                    retry(info, event.code === RESYNC);
                }
            };
            // An error is always followed by a close.
            sock.onerror = function () {};
        }

        return {
            start: function () {
                if (running || ended) {
                    return;
                }
                running = true;
                open();
            },
            // Closes on purpose: no reconnect until start().
            stop: function () {
                running = false;
                clearTimeout(retryTimer);
                clearTimeout(stableTimer);
                unwatch();
                retryTimer = null;
                if (ws) {
                    var sock = ws;
                    ws = null;
                    try {
                        sock.close(1000);
                    } catch (e) {
                        // Already closing
                    }
                }
            },
            // Starts again from a whole state now (the page missed an update).
            restart: function () {
                this.stop();
                attempts = 0;
                this.start();
            },
            send: send,
            isOpen: function () { return !!ws && ws.readyState === 1; },
            isRunning: function () { return running; },
        };
    };
})();
