/* hub115 虚拟滚动引擎与前缀连续窗口状态机（供列表视图 / 网格视图、单栏 / 双栏共享） */
(function () {
    "use strict";

    const SCROLL_PREF_KEY = "hub115_drv_scroll";
    const LIVE_LIMIT = 200;
    const LOCAL_LIMIT = 2000;
    const LOCAL_AUTO_CAP = 60000;
    const LIVE_AUTO_PAGES = 10;
    const LIVE_MIN_GAP_MS = 1200;
    const ROW_H_LIST = 38;

    function getScrollPref() {
        try {
            return localStorage.getItem(SCROLL_PREF_KEY) === "page" ? "page" : "scroll";
        } catch (_) {
            return "scroll";
        }
    }

    function setScrollPref(mode) {
        const m = mode === "page" ? "page" : "scroll";
        try { localStorage.setItem(SCROLL_PREF_KEY, m); } catch (_) {}
        return m;
    }

    function isScrollMode(viewMode) {
        return getScrollPref() === "scroll" && viewMode !== "columns";
    }

    // ============================================================ 窗口状态机
    function createWin() {
        return {
            initialized: false,
            nextOffset: 0,
            nextToken: "",
            hasMore: false,
            origin: "live", // "local" | "live"
            rev: "",
            state: "idle", // "idle" | "loading" | "cooldown" | "error" | "stale" | "paused"
            err: "",
            autoPages: 0,
            dirty: false,
            seq: 0,
            lastFetchAt: 0,
            treeOversized: false,
            revRestarts: 0,
            filling: false,
        };
    }

    function cloneWin(w) {
        const base = createWin();
        if (!w || typeof w !== "object") return base;
        return Object.assign(base, {
            initialized: !!w.initialized,
            nextOffset: Number(w.nextOffset || 0),
            nextToken: String(w.nextToken || ""),
            hasMore: !!w.hasMore,
            origin: w.origin === "local" ? "local" : "live",
            rev: String(w.rev || ""),
            state: w.state === "loading" ? "idle" : String(w.state || "idle"),
            err: String(w.err || ""),
            autoPages: Number(w.autoPages || 0),
            dirty: !!w.dirty,
            seq: Number(w.seq || 0),
            lastFetchAt: Number(w.lastFetchAt || 0),
            treeOversized: !!w.treeOversized,
            revRestarts: Number(w.revRestarts || 0),
            filling: false,
        });
    }

    function detectOrigin(srcKind, data) {
        if (data && data.filter_source) {
            return (data.filter_source === "tree" || data.filter_source === "scan") ? "local" : "live";
        }
        if (srcKind === "mount") return "local";
        if (data && (data.sqlite_index || data.tree_cached)) return "local";
        return "live";
    }

    function initWinFromFirst(win, srcKind, data, reqLimit, opts) {
        opts = opts || {};
        const items = Array.isArray(data && data.items) ? data.items : [];
        const origin = detectOrigin(srcKind, data);
        const total = Number((srcKind === "gd" ? (data && data.total) : (data && data.count)) || 0);
        win.initialized = true;
        win.origin = origin;
        win.rev = String((data && data.cache_rev) || "");
        win.state = "idle";
        win.err = "";
        win.autoPages = 0;
        win.dirty = false;
        win.lastFetchAt = Date.now();
        win.treeOversized = Boolean(data && data.tree_oversized);
        if (!opts.keepRestarts) win.revRestarts = 0;
        win.filling = false;

        if (srcKind === "gd") {
            win.nextToken = String((data && data.next_page_token) || "");
            win.nextOffset = items.length;
            win.hasMore = Boolean(win.nextToken);
        } else if (data && typeof data.next_offset === "number" && typeof data.has_more === "boolean") {
            win.nextToken = "";
            win.nextOffset = Math.max(0, Number(data.next_offset));
            win.hasMore = Boolean(data.has_more);
        } else {
            win.nextToken = "";
            // 115 live 必须按请求 limit 推进（后端会过滤无效条目），local 按真实返回条数推进
            const step = origin === "local" ? items.length : Math.max(items.length, Number(reqLimit || LIVE_LIMIT));
            win.nextOffset = step;
            win.hasMore = items.length > 0 && win.nextOffset < total;
        }
        return win;
    }

    function planNext(win, srcKind) {
        if (!win || !win.hasMore) return null;
        const isLocal = win.origin === "local";
        const lim = isLocal ? LOCAL_LIMIT : LIVE_LIMIT;
        if (srcKind === "gd") {
            if (!win.nextToken) return null;
            return {
                pageToken: win.nextToken,
                offset: win.nextOffset,
                limit: lim,
                localOnly: isLocal,
            };
        }
        if (srcKind === "mount") {
            return {
                pageToken: "",
                offset: win.nextOffset,
                limit: LOCAL_LIMIT,
                localOnly: false,
            };
        }
        return {
            pageToken: "",
            offset: win.nextOffset,
            limit: lim,
            localOnly: isLocal,
        };
    }

    function acceptChunk(win, itemsArr, seenIds, srcKind, data, reqLimit) {
        if (data && data.scanning) {
            win.state = "loading";
            win.hasMore = true;
            return { action: "scanning", added: 0 };
        }
        const newOrigin = detectOrigin(srcKind, data);
        if (win.origin === "live" && newOrigin === "local") {
            // 115 筛选浏览中途绝不自动从 live 切到 tree，避免总数和排序跳变
            if (data && data.filter && (srcKind === "115" || srcKind === "p115")) {
                win.state = "stale";
                return { action: "stale", added: 0 };
            }
            return { action: "switch", added: 0 };
        }
        const newRev = String((data && data.cache_rev) || "");
        if (win.origin === "local" && win.rev && newRev && newRev !== win.rev) {
            win.revRestarts = (win.revRestarts || 0) + 1;
            if (win.revRestarts > 2) {
                win.state = "stale";
                return { action: "stale", added: 0 };
            }
            return { action: "restart", added: 0 };
        }
        if (newRev && !win.rev) win.rev = newRev;

        const batch = Array.isArray(data && data.items) ? data.items : [];
        let added = 0;
        for (let i = 0; i < batch.length; i++) {
            const it = batch[i];
            if (!it || !it.id) continue;
            if (seenIds && seenIds.has(it.id)) continue;
            if (seenIds) seenIds.add(it.id);
            itemsArr.push(it);
            added++;
        }

        win.lastFetchAt = Date.now();
        win.state = "idle";
        win.err = "";
        if (data && data.tree_oversized !== undefined) {
            win.treeOversized = Boolean(data.tree_oversized);
        }

        if (srcKind === "gd") {
            const prevTok = win.nextToken;
            const nxt = String((data && data.next_page_token) || "");
            win.nextToken = nxt;
            win.nextOffset = itemsArr.length;
            // GD 筛选可能出现单页 0 匹配但仍有下一页 token，hasMore 只依赖新 token 非空且推进
            win.hasMore = Boolean(nxt) && nxt !== prevTok;
        } else if (data && typeof data.next_offset === "number" && typeof data.has_more === "boolean") {
            const nxtOff = Math.max(win.nextOffset, Number(data.next_offset));
            const advanced = nxtOff > win.nextOffset;
            win.nextOffset = nxtOff;
            win.hasMore = Boolean(data.has_more) && advanced;
        } else {
            const total = Number((data && data.count) || 0);
            const step = win.origin === "local" ? batch.length : Math.max(batch.length, Number(reqLimit || LIVE_LIMIT));
            win.nextOffset += step;
            win.hasMore = batch.length > 0 && win.nextOffset < total;
        }
        return { action: win.hasMore ? "append" : "done", added };
    }

    // ============================================================ 虚拟滚动渲染器
    function parseSingleNode(html, isTable) {
        const box = document.createElement(isTable ? "tbody" : "div");
        box.innerHTML = html;
        return box.firstElementChild;
    }

    function visibleTableCols(tbodyEl, fallback) {
        const tbl = tbodyEl && tbodyEl.closest ? tbodyEl.closest("table") : null;
        if (!tbl) return Math.max(1, Number(fallback || 6));
        const ths = tbl.querySelectorAll("thead tr th");
        if (!ths.length) return Math.max(1, Number(fallback || 6));
        let cnt = 0;
        for (let i = 0; i < ths.length; i++) {
            try {
                if (getComputedStyle(ths[i]).display !== "none") cnt++;
            } catch (_) {
                cnt++;
            }
        }
        return cnt > 0 ? cnt : Math.max(1, Number(fallback || 6));
    }

    function createVList(opts) {
        const scrollEl = opts.scrollEl;
        const bodyEl = opts.bodyEl;
        const isTable = opts.kind === "table";
        const cols = Math.max(1, Number(opts.cols || 7));
        const overscan = Math.max(2, Number(opts.overscan != null ? opts.overscan : 10));
        const renderLine = opts.renderLine;
        const applyState = opts.applyState || null;
        const onNearEnd = opts.onNearEnd || null;
        const onPaint = opts.onPaint || null;
        const onScrollTop = opts.onScrollTop || null;

        let lines = [];
        let offsets = new Float64Array(1);
        let totalHeight = 0;
        let lastRange = { start: 0, end: 0 };
        let mounted = new Map(); // key -> { el, html, line, idx }
        let rafId = 0;
        let destroyed = false;

        function makeSpacer() {
            if (isTable) {
                const tr = document.createElement("tr");
                tr.className = "vs-spacer";
                tr.setAttribute("aria-hidden", "true");
                const td = document.createElement("td");
                // 单列占位即可撑起整行高度，避免在隐藏列（如 115 隐藏秒传列、垂直双栏隐藏类型列）时因 colspan 过大凭空撑出右侧幽灵列
                td.colSpan = 1;
                td.style.padding = "0";
                td.style.border = "0";
                td.style.height = "0px";
                tr.appendChild(td);
                return tr;
            }
            const div = document.createElement("div");
            div.className = "vs-spacer";
            div.setAttribute("aria-hidden", "true");
            div.style.height = "0px";
            return div;
        }

        function setSpacerHeight(el, h) {
            const px = Math.max(0, Math.round(h)) + "px";
            if (isTable) {
                const td = el.firstElementChild;
                if (td && td.style.height !== px) td.style.height = px;
                el.style.display = h > 0 ? "" : "none";
            } else {
                if (el.style.height !== px) el.style.height = px;
                el.style.display = h > 0 ? "" : "none";
            }
        }

        const topSpacer = makeSpacer();
        const botSpacer = makeSpacer();

        function rebuildOffsets() {
            const n = lines.length;
            offsets = new Float64Array(n + 1);
            let acc = 0;
            for (let i = 0; i < n; i++) {
                offsets[i] = acc;
                acc += Math.max(1, Number(lines[i].h || ROW_H_LIST));
            }
            offsets[n] = acc;
            totalHeight = acc;
        }

        // 二分查找首条 bottom > y 的行序号
        function findIndexAt(y) {
            const n = lines.length;
            if (!n || y <= 0) return 0;
            if (y >= totalHeight) return n - 1;
            let lo = 0, hi = n - 1;
            while (lo < hi) {
                const mid = (lo + hi) >> 1;
                if (offsets[mid + 1] <= y) lo = mid + 1;
                else hi = mid;
            }
            return lo;
        }

        function refresh() {
            if (destroyed || !scrollEl || !bodyEl) return;
            const n = lines.length;
            if (!n) {
                mounted.clear();
                bodyEl.innerHTML = "";
                lastRange = { start: 0, end: 0 };
                if (onPaint) onPaint({ start: 0, end: 0, total: 0 });
                return;
            }

            const st = Math.max(0, scrollEl.scrollTop || 0);
            const vh = Math.max(240, scrollEl.clientHeight || 600);
            const firstVis = findIndexAt(st);
            const lastVis = findIndexAt(st + vh);
            const start = Math.max(0, firstVis - overscan);
            const end = Math.min(n, lastVis + overscan + 1);

            const topH = offsets[start];
            const botH = Math.max(0, totalHeight - offsets[end]);
            setSpacerHeight(topSpacer, topH);
            setSpacerHeight(botSpacer, botH);

            const nextMounted = new Map();
            const wantedNodes = [topSpacer];

            for (let i = start; i < end; i++) {
                const line = lines[i];
                const key = String(line.key);
                const html = renderLine(line, i);
                const prev = mounted.get(key);
                let el;
                if (prev && prev.html === html && prev.el) {
                    el = prev.el;
                } else {
                    el = parseSingleNode(html, isTable);
                    if (!el) continue;
                    el.dataset.vkey = key;
                }
                if (applyState) applyState(el, line, i);
                nextMounted.set(key, { el, html, line, idx: i });
                wantedNodes.push(el);
            }
            wantedNodes.push(botSpacer);

            // 最小化 DOM 变更：仅移除不再显示的节点并按序对齐插入，保持已有图片/输入节点不被重插闪屏
            const wantedSet = new Set(wantedNodes);
            let cur = bodyEl.firstElementChild;
            while (cur) {
                const nxt = cur.nextElementSibling;
                if (!wantedSet.has(cur)) bodyEl.removeChild(cur);
                cur = nxt;
            }
            let cursor = bodyEl.firstElementChild;
            for (let i = 0; i < wantedNodes.length; i++) {
                const target = wantedNodes[i];
                if (cursor === target) {
                    cursor = cursor.nextElementSibling;
                } else {
                    bodyEl.insertBefore(target, cursor);
                }
            }

            mounted = nextMounted;
            lastRange = { start, end };
            if (onPaint) onPaint({ start, end, total: n });
        }

        function refreshStateOnly() {
            if (destroyed || !applyState) return;
            for (const ent of mounted.values()) {
                applyState(ent.el, ent.line, ent.idx);
            }
        }

        function setLines(newLines) {
            lines = Array.isArray(newLines) ? newLines : [];
            rebuildOffsets();
            refresh();
        }

        function getAnchor() {
            if (!lines.length || !scrollEl) return null;
            const st = Math.max(0, scrollEl.scrollTop || 0);
            const idx = findIndexAt(st);
            const line = lines[idx];
            if (!line) return null;
            return {
                key: String(line.key),
                index: idx,
                dy: st - offsets[idx],
            };
        }

        function restoreAnchor(anchor) {
            if (!anchor || !lines.length || !scrollEl) return;
            let idx = -1;
            if (anchor.key) {
                for (let i = 0; i < lines.length; i++) {
                    if (String(lines[i].key) === anchor.key) {
                        idx = i;
                        break;
                    }
                }
            }
            if (idx < 0) {
                idx = Math.max(0, Math.min(lines.length - 1, Number(anchor.index || 0)));
            }
            const nextTop = Math.max(0, offsets[idx] + Number(anchor.dy || 0));
            scrollEl.scrollTop = nextTop;
            refresh();
        }

        function scrollToIndex(idx, align, headerOffsetOverride) {
            if (!lines.length || !scrollEl) return;
            const i = Math.max(0, Math.min(lines.length - 1, Number(idx || 0)));
            const top = offsets[i];
            const bot = offsets[i + 1];
            const st = scrollEl.scrollTop || 0;
            const vh = scrollEl.clientHeight || 500;
            const headerOffset = headerOffsetOverride != null ? Number(headerOffsetOverride) : (isTable ? 38 : 0);
            if (align === "top") {
                scrollEl.scrollTop = Math.max(0, top);
            } else if (align === "center") {
                scrollEl.scrollTop = Math.max(0, top - Math.max(0, (vh - (bot - top)) / 2));
            } else {
                // nearest
                if (top < st) scrollEl.scrollTop = Math.max(0, top);
                else if (bot > st + vh - headerOffset) scrollEl.scrollTop = Math.max(0, bot - vh + headerOffset);
            }
            refresh();
        }

        function getLineTop(idx) {
            if (idx < 0 || idx >= lines.length) return 0;
            return offsets[idx];
        }

        function getLineHeight(idx) {
            if (idx < 0 || idx >= lines.length) return 0;
            return offsets[idx + 1] - offsets[idx];
        }

        function getTotalHeight() {
            return totalHeight;
        }

        function getLines() {
            return lines;
        }

        function getRange() {
            return lastRange;
        }

        function getMountedNode(key) {
            const ent = mounted.get(String(key));
            return ent ? ent.el : null;
        }

        function clearNodes() {
            mounted.clear();
        }

        function onScroll() {
            if (destroyed) return;
            if (rafId) return;
            rafId = requestAnimationFrame(() => {
                rafId = 0;
                if (destroyed) return;
                refresh();
                const st = scrollEl.scrollTop || 0;
                if (onScrollTop) onScrollTop(st);
                if (onNearEnd) {
                    const rem = scrollEl.scrollHeight - st - scrollEl.clientHeight;
                    if (rem <= Math.max(360, scrollEl.clientHeight)) {
                        onNearEnd();
                    }
                }
            });
        }

        if (scrollEl) {
            scrollEl.addEventListener("scroll", onScroll, { passive: true });
        }

        function destroy() {
            if (destroyed) return;
            destroyed = true;
            if (rafId) {
                cancelAnimationFrame(rafId);
                rafId = 0;
            }
            if (scrollEl) scrollEl.removeEventListener("scroll", onScroll);
            mounted.clear();
            lines = [];
            offsets = new Float64Array(1);
            totalHeight = 0;
        }

        return {
            setLines,
            refresh,
            refreshStateOnly,
            getAnchor,
            restoreAnchor,
            scrollToIndex,
            getLineTop,
            getLineHeight,
            getTotalHeight,
            getLines,
            getRange,
            getMountedNode,
            clearNodes,
            destroy,
        };
    }

    // ============================================================ 表头自由拖拽列宽（默认满宽均衡，拒绝右侧留白）
    function createColResizer(opts) {
        const tableEl = opts.tableEl;
        const wrapEl = opts.wrapEl;
        const storageKey = opts.storageKey || "hub115_drv_cols_v2";
        const defaults = Object.assign({ chk: 38, name: 0, rapid: 58, size: 108, type: 96, time: 132, act: 44 }, opts.defaults || {});
        const minW = Object.assign({ name: 80, rapid: 44, size: 56, type: 48, time: 72 }, opts.minWidths || {});
        const maxW = Object.assign({ name: 2400, rapid: 320, size: 800, type: 800, time: 800 }, opts.maxWidths || {});
        const onResetNotice = opts.onResetNotice || null;

        if (!tableEl) return null;

        let saved = {};
        try {
            const raw = localStorage.getItem(storageKey);
            const parsed = raw ? JSON.parse(raw) : null;
            if (parsed && typeof parsed === "object") saved = parsed;
        } catch (_) { saved = {}; }

        let lastSuppressClickAt = 0;

        function persist() {
            try { localStorage.setItem(storageKey, JSON.stringify(saved)); } catch (_) {}
        }

        function thsAll() {
            return Array.from(tableEl.querySelectorAll("thead tr th[data-col]"));
        }

        function isVisibleTh(th) {
            try { return getComputedStyle(th).display !== "none"; } catch (_) { return true; }
        }

        function currentFixedWidth(col) {
            const v = Number(saved[col] || 0);
            if (v > 0) return v;
            return Number(defaults[col] || 100);
        }

        function applyWidths() {
            if (!tableEl.isConnected) return;
            const ths = thsAll();
            let nonNameSum = 0;
            let nameTh = null;
            let actTh = null;
            for (let i = 0; i < ths.length; i++) {
                const th = ths[i];
                const col = th.dataset.col;
                if (!isVisibleTh(th)) {
                    th.style.width = "";
                    continue;
                }
                if (col === "name") {
                    nameTh = th;
                    continue;
                }
                if (col === "act") {
                    actTh = th;
                    continue;
                }
                const w = Math.round(currentFixedWidth(col));
                th.style.width = w + "px";
                nonNameSum += w;
            }
            const wrapW = (wrapEl && wrapEl.clientWidth) ? wrapEl.clientWidth : 0;
            const actMin = Math.round(Number(defaults.act || 44));
            const manualName = Number(saved.name || 0);

            if (manualName > 0 && nameTh) {
                // 用户手动拖定了名称列宽：完全按用户设定像素显示（可自由拉窄也可无限拉宽）
                const needTotal = nonNameSum + manualName + actMin;
                nameTh.style.width = Math.round(manualName) + "px";
                if (wrapW > 0 && needTotal > wrapW) {
                    tableEl.style.width = Math.round(needTotal) + "px";
                    if (actTh) actTh.style.width = actMin + "px";
                } else {
                    tableEl.style.width = "100%";
                    if (actTh) actTh.style.width = "auto";
                }
            } else {
                // 默认未手动固定名称列：名称列弹性吃满全部剩余宽度，右侧属性列稳贴右缘，零右侧留白
                const minNeed = nonNameSum + Number(minW.name || 80) + actMin;
                if (wrapW > 0 && minNeed > wrapW) {
                    tableEl.style.width = Math.round(minNeed) + "px";
                    if (nameTh) nameTh.style.width = Math.round(Number(minW.name || 80)) + "px";
                } else {
                    tableEl.style.width = "100%";
                    if (nameTh) nameTh.style.width = "auto";
                }
                if (actTh) actTh.style.width = actMin + "px";
            }
        }

        function mountHandles() {
            const ths = thsAll();
            for (let i = 0; i < ths.length; i++) {
                const th = ths[i];
                const col = th.dataset.col;
                if (!col || col === "chk" || col === "act") continue;
                if (th.querySelector(".col-resizer")) continue;
                th.classList.add("has-resizer");
                const handle = document.createElement("span");
                handle.className = "col-resizer";
                handle.dataset.rcol = col;
                handle.title = col === "name"
                    ? "左右自由拖动调整名称列宽 · 双击恢复默认满宽"
                    : "左右自由拖动调整该列宽度 · 双击恢复默认宽度";
                th.appendChild(handle);
            }
        }

        mountHandles();

        tableEl.addEventListener("click", (ev) => {
            if (ev.target && ev.target.closest(".col-resizer")) {
                ev.stopPropagation();
                ev.preventDefault();
                return;
            }
            if ((Date.now() - lastSuppressClickAt) < 260) {
                ev.stopPropagation();
                ev.preventDefault();
            }
        }, true);

        tableEl.addEventListener("dblclick", (ev) => {
            const h = ev.target && ev.target.closest(".col-resizer");
            if (!h) return;
            ev.stopPropagation();
            ev.preventDefault();
            const col = h.dataset.rcol;
            if (!col) return;
            if (col === "name") {
                saved = {};
            } else {
                delete saved[col];
            }
            persist();
            applyWidths();
            if (onResetNotice) {
                onResetNotice(col === "name" ? "已恢复全部默认满宽列布局" : "该列已恢复默认宽度");
            }
        });

        tableEl.addEventListener("pointerdown", (ev) => {
            if (ev.button !== 0) return;
            const h = ev.target && ev.target.closest(".col-resizer");
            if (!h) return;
            ev.stopPropagation();
            ev.preventDefault();
            const col = h.dataset.rcol;
            const th = h.closest("th");
            if (!col || !th) return;

            const startX = ev.clientX;
            const startW = Math.round(th.getBoundingClientRect().width) || currentFixedWidth(col);
            const lo = Number(minW[col] || 48);
            const hi = Number(maxW[col] || 2400);
            let moved = false;

            h.classList.add("dragging");
            document.body.classList.add("col-resizing");

            const onMove = (me) => {
                const dx = me.clientX - startX;
                if (Math.abs(dx) >= 2) moved = true;
                saved[col] = Math.max(lo, Math.min(hi, Math.round(startW + dx)));
                applyWidths();
            };

            const onUp = () => {
                window.removeEventListener("pointermove", onMove);
                window.removeEventListener("pointerup", onUp);
                window.removeEventListener("pointercancel", onUp);
                h.classList.remove("dragging");
                document.body.classList.remove("col-resizing");
                if (moved) {
                    lastSuppressClickAt = Date.now();
                    persist();
                }
            };

            window.addEventListener("pointermove", onMove);
            window.addEventListener("pointerup", onUp);
            window.addEventListener("pointercancel", onUp);
        });

        if (typeof ResizeObserver === "function" && wrapEl) {
            const ro = new ResizeObserver(() => applyWidths());
            ro.observe(wrapEl);
        }

        applyWidths();

        return {
            autoFitName: () => applyWidths(),
            refresh: () => applyWidths(),
            resetAll: () => {
                saved = {};
                persist();
                applyWidths();
            },
        };
    }

    window.HubScroll = {
        SCROLL_PREF_KEY,
        LIVE_LIMIT,
        LOCAL_LIMIT,
        LOCAL_AUTO_CAP,
        LIVE_AUTO_PAGES,
        LIVE_MIN_GAP_MS,
        ROW_H_LIST,
        getScrollPref,
        setScrollPref,
        isScrollMode,
        createWin,
        cloneWin,
        detectOrigin,
        initWinFromFirst,
        planNext,
        acceptChunk,
        visibleTableCols,
        createColResizer,
        createVList,
    };
})();
