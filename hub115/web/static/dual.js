/* hub115 云盘双栏对比视图（垂直左右 / 水平上下 · 共享标签池角色互换 · 实时目录对比 · 导航锁 · 跨栏协同） */
(function () {
    "use strict";
    const H = window.Hub;
    const DWrap = window.HubDrive;
    if (!H || !DWrap || !DWrap.dual) return;
    const B = DWrap.dual;
    const { $, $$, esc, ic, toast, fmtBytes, fmtNum, fmtShortTs, renderPager, parseGoPage } = H;

    const STORAGE_KEY = "hub115_drv_dual_v1";
    const SUB_MODES = ["mode-recycle", "mode-offline", "mode-share", "mode-received"];
    const MIN_RATIO = 0.2;
    const MAX_RATIO = 0.8;

    function loadPref() {
        try {
            const raw = JSON.parse(localStorage.getItem(STORAGE_KEY) || "null");
            if (!raw || typeof raw !== "object") return {};
            return raw;
        } catch (_) {
            return {};
        }
    }

    const saved = loadPref();
    const DS = {
        layout: ["single", "v", "h"].includes(saved.layout) ? saved.layout : "single",
        eff: "single",
        ratio: {
            v: clampRatio(saved.ratio && saved.ratio.v),
            h: clampRatio(saved.ratio && saved.ratio.h),
        },
        mainSlot: saved.mainSlot === "b" ? "b" : "a",
        navLock: !!saved.navLock,
        navPaused: false,
        navAnchorDepth: -1,
        diff: !!saved.diff,
        diffOnly: !!saved.diffOnly,
        ignoreCase: !!saved.ignoreCase,
        mru: [],
        suspended: false,
        narrowWarned: false,
        reqSeq: 0,
        abortCtrl: null,
        loading: false,
        errMsg: "",
        expSeq: 0,
        searchAutoTimer: null,
        searchAutoPending: false,
        searchAutoTriggered: false,
        searchBaseSnap: null,
        searchComposing: false,
        mountServerFiltered: false,
        filterPollTimer: null,
        dirtyPollTimer: null,
        dropTimer: 0,
        copyFollowTimer: 0,
        pendingCopyTarget: null, // { prov, cid, until }
        lastMainNav: null,       // { tabId, prov, cid, path }
        navReentry: false,
        activating: false,
        lastActiveTabId: 0,
        lastBoundDualId: 0,
        lastDiff: null,          // { mainMap, dualMap, stats, mainOnlyIds, mainChgIds }
        booted: false,
    };

    function clampRatio(v) {
        const n = Number(v);
        if (!Number.isFinite(n)) return 0.5;
        return Math.max(MIN_RATIO, Math.min(MAX_RATIO, n));
    }

    function dualIsFilterOn(v) {
        return !!(B.isFilterOn && B.isFilterOn(v));
    }

    function dualIsVirtual(v) {
        return !!(B.isVirtualList && B.isVirtualList(v));
    }

    function dualFilterKey(v) {
        return B.filterKeyOf ? B.filterKeyOf(v) : "";
    }

    function dualFilterBlockedRoot(v) {
        return !!(B.isFilterBlockedRoot && B.isFilterBlockedRoot(v));
    }

    function cancelDualFilterPoll() {
        if (DS.filterPollTimer) {
            clearTimeout(DS.filterPollTimer);
            DS.filterPollTimer = null;
        }
    }

    function clearDualFilterState(view) {
        cancelDualFilterPoll();
        if (!view) return;
        view.fileFilter = null;
        view.filterBaseSnap = null;
        view.filterMeta = null;
        view.filterLiveDirty = false;
    }

    function renderDualFilterUi(view) {
        const pill = $("#dpFilterPill");
        const pillTxt = $("#dpFilterPillTxt");
        const btn = $("#dpFilterBtn");
        const blocked = dualFilterBlockedRoot(view);
        const on = dualIsFilterOn(view);
        if (pill) {
            pill.hidden = !on;
            if (on && pillTxt) {
                pillTxt.textContent = view.fileFilter.label;
                pill.title = `当前筛选：${view.fileFilter.label}（点击 × 清除）`;
            }
        }
        if (btn) {
            btn.classList.toggle("on", on);
            btn.classList.toggle("is-disabled", blocked);
            btn.disabled = blocked;
            btn.title = blocked
                ? "115 根目录不支持全盘递归筛选，请先进入子目录"
                : (on ? `文件筛选：${view.fileFilter.label}` : "文件筛选");
        }
    }

    function dualFilterPollKey(v) {
        if (!v) return "";
        const s = v.src || { kind: "115" };
        return `${B.provKeyOf(s)}:${B.folderIdOfView(v)}:${v.order || "file_name"}:${v.asc !== false ? 1 : 0}:${dualFilterKey(v)}`;
    }

    function captureDualFilterBaseSnap(view) {
        if (!view || view.filterBaseSnap) return;
        // M5：仅在当前目录已完成加载时记录基线，避免加载中把旧目录错存为当前目录基线
        if (DS.loading || !view.fetchedAt) return;
        const wrap = $("#dpTblWrap");
        view.filterBaseSnap = {
            provKey: B.provKeyOf(view.src || { kind: "115" }),
            cid: B.folderIdOfView(view),
            order: view.order || "file_name",
            asc: view.asc !== false,
            page: Math.max(1, Number(view.page || 1)),
            items: Array.isArray(view.items) ? view.items.slice() : [],
            total: Number(view.total || 0),
            path: Array.isArray(view.path) ? view.path.map((n) => ({ cid: n.cid, name: n.name })) : [],
            scope: view.scope || null,
            fromCache: !!view.fromCache,
            treeCached: !!view.treeCached,
            treeOversized: !!view.treeOversized,
            sqliteIndex: !!view.sqliteIndex,
            cacheRev: view.cacheRev || "",
            cachePolicy: view.cachePolicy || null,
            cacheExpiresAt: Number(view.cacheExpiresAt || 0),
            expanded: view.expanded instanceof Set ? new Set(view.expanded) : new Set(),
            expKids: view.expKids instanceof Map ? new Map(view.expKids) : new Map(),
            expKey: view.expKey || "",
            flatMode: !!view.flatMode,
            scrollTop: wrap ? wrap.scrollTop : 0,
            win: window.HubScroll ? window.HubScroll.cloneWin(view.win) : null,
            dirty: false,
        };
    }

    function applyDualFilter(spec) {
        const view = getDualView();
        if (!view) return;
        if (!spec || (!spec.type && !spec.suffix)) {
            clearDualFilter();
            return;
        }
        if (dualFilterBlockedRoot(view)) {
            toast("115 根目录不支持全盘递归筛选，请先进入子目录", "info");
            return;
        }
        cancelDualFilterPoll();
        cancelDualSearchAutoTimer();
        if (view.searchMode) {
            view.searchMode = false;
            view.searchQ = "";
            DS.searchAutoTriggered = false;
            if (DS.searchBaseSnap && !view.filterBaseSnap) {
                view.filterBaseSnap = Object.assign({
                    provKey: B.provKeyOf(view.src || { kind: "115" }),
                    cid: B.folderIdOfView(view),
                    order: view.order || "file_name",
                    asc: view.asc !== false,
                    dirty: false,
                    scrollTop: 0,
                }, DS.searchBaseSnap);
            }
            DS.searchBaseSnap = null;
            view.localFilter = "";
            const dpSearch = $("#dpSearchInp");
            const dpClr = $("#dpSearchClr");
            if (dpSearch) dpSearch.value = "";
            if (dpClr) dpClr.style.display = "none";
        }
        if (!view.filterBaseSnap) captureDualFilterBaseSnap(view);
        view.expanded = new Set();
        view.expKids = new Map();
        view.flatMode = false;
        view.fileFilter = B.cloneFileFilter ? B.cloneFileFilter(spec) : spec;
        view.filterMeta = null;
        view.page = 1;
        if (view.src && view.src.kind === "gd") {
            view.src.pageToken = "";
            view.src.tokenStack = [];
            view.src.nextPageToken = "";
        }
        view.selected = new Set();
        renderDualFilterUi(view);
        fetchDualPage({ force: false });
    }

    function clearDualFilter() {
        const view = getDualView();
        if (!view || !dualIsFilterOn(view)) return;
        cancelDualFilterPoll();
        // M4：先作废并中止在途筛选请求，避免在途报错抹掉刚恢复的目录
        DS.reqSeq++;
        DS.loading = false;
        DS.errMsg = "";
        if (DS.abortCtrl) { try { DS.abortCtrl.abort(); } catch (_) {} DS.abortCtrl = null; }
        abortDualAppend();
        view.fileFilter = null;
        view.filterMeta = null;
        view.selected = new Set();
        renderDualFilterUi(view);
        const snap = view.filterBaseSnap;
        const curProv = B.provKeyOf(view.src || { kind: "115" });
        const curCid = B.folderIdOfView(view);
        const curOrd = view.order || "file_name";
        const curAsc = view.asc !== false;
        // M2/M3：与主栏统一 provKey/cid/order/asc 字段，跨焦点切换后仍可 0-API 恢复并保留排序一致
        if (snap && !snap.dirty && !view.filterLiveDirty && snap.provKey === curProv && snap.cid === curCid && snap.order === curOrd && snap.asc === curAsc) {
            view.page = snap.page;
            view.items = snap.items.slice();
            view.total = snap.total;
            view.path = snap.path.map((n) => ({ cid: n.cid, name: n.name }));
            view.scope = snap.scope;
            view.fromCache = snap.fromCache;
            view.treeCached = snap.treeCached;
            view.treeOversized = !!snap.treeOversized;
            view.sqliteIndex = snap.sqliteIndex;
            view.cacheRev = snap.cacheRev;
            view.cachePolicy = snap.cachePolicy;
            view.cacheExpiresAt = snap.cacheExpiresAt;
            view.expanded = new Set(snap.expanded);
            view.expKids = new Map(snap.expKids);
            view.expKey = snap.expKey;
            view.flatMode = snap.flatMode;
            if (snap.win && window.HubScroll) view.win = window.HubScroll.cloneWin(snap.win);
            const savedTop = Number(snap.scrollTop || 0);
            view.filterBaseSnap = null;
            view.filterLiveDirty = false;
            renderDualAll();
            recomputeAndApplyDiff();
            const wrap = $("#dpTblWrap");
            if (wrap) {
                wrap.scrollTop = savedTop;
                if (DS.vlist) DS.vlist.refresh();
                requestAnimationFrame(syncDualFloatNav);
            }
            return;
        }
        view.filterBaseSnap = null;
        view.filterLiveDirty = false;
        view.page = 1;
        if (view.src && view.src.kind === "gd") {
            view.src.pageToken = "";
            view.src.tokenStack = [];
            view.src.nextPageToken = "";
        }
        fetchDualPage({ force: false });
    }

    function savePref() {
        try {
            localStorage.setItem(STORAGE_KEY, JSON.stringify({
                layout: DS.layout,
                ratio: DS.ratio,
                mainSlot: DS.mainSlot,
                navLock: DS.navLock,
                diff: DS.diff,
                diffOnly: DS.diffOnly,
                ignoreCase: DS.ignoreCase,
            }));
        } catch (_) {}
    }

    function isDualPref() { return DS.layout === "v" || DS.layout === "h"; }
    function isDualEffective() { return !DS.suspended && (DS.eff === "v" || DS.eff === "h"); }

    function dualBadge() {
        if (!isDualEffective()) return "";
        if (DS.eff === "v") return DS.mainSlot === "a" ? "右" : "左";
        return DS.mainSlot === "a" ? "下" : "上";
    }

    function pushMru(tabId) {
        const id = Number(tabId || 0);
        if (!id) return;
        DS.mru = [id, ...DS.mru.filter((x) => x !== id)].slice(0, 12);
    }

    function isDriveVisible() {
        const pg = $("#page-drive");
        return !!(pg && pg.classList.contains("active"));
    }

    function isSubViewOpen() {
        const sh = $("#drvShell");
        if (!sh) return false;
        return SUB_MODES.some((c) => sh.classList.contains(c)) || B.isAnySubPaneActive();
    }

    function getDualView() {
        const st = B.state();
        if (!st.dualTabId || st.dualTabId === st.activeTabId) return null;
        return B.getTabView(st.dualTabId);
    }

    function rootLabelOf(view) {
        const s = (view && view.src) || { kind: "115" };
        const C = window.HubClouds;
        if (s.kind === "gd") {
            if (s.folderId === "__shared_with_me__") return "与我共享";
            if (s.folderId === "__starred__") return "已加星标";
            const drv = C ? C.getDrive(s.driveId) : null;
            return (drv && drv.name) || "Google Drive";
        }
        if (s.kind === "p115") {
            const pa = C && C.getP115Account ? C.getP115Account(s.p115Id) : null;
            return (pa && pa.name) || `115 #${s.p115Id}`;
        }
        if (s.kind === "mount") {
            const mo = C && C.getMount ? C.getMount(s.mountId) : null;
            return (mo && mo.name) || "根目录 /";
        }
        return "全部文件";
    }

    // ============================================================ 布局测量与自适应
    function measureTopOffset() {
        if (B.measureViewport) {
            B.measureViewport();
            return;
        }
        const panes = $("#drvPanes");
        if (!panes || !isDualEffective()) return;
        const rect = panes.getBoundingClientRect();
        if (rect.top > 0) {
            panes.style.setProperty("--dp-top", `${Math.ceil(rect.top + (window.scrollY || 0) + 18)}px`);
        }
    }

    function isDualScroll(view) {
        return Boolean(window.HubScroll && window.HubScroll.isScrollMode((view && view.viewMode) || "list"));
    }

    function ensureDualWin(view) {
        if (!view) return null;
        if (!view.win) view.win = window.HubScroll ? window.HubScroll.createWin() : { nextOffset: 0, nextToken: "", hasMore: false, origin: "live", rev: "", state: "idle", err: "", autoPages: 0, dirty: false, seq: 0, lastFetchAt: 0, treeOversized: false, revRestarts: 0, filling: false };
        return view.win;
    }

    function abortDualAppend() {
        DS.appendSeq = (DS.appendSeq || 0) + 1;
        if (DS.appendAbort) {
            try { DS.appendAbort.abort(); } catch (_) {}
            DS.appendAbort = null;
        }
        const v = getDualView();
        if (v && v.win) v.win.filling = false;
    }

    function syncDualFloatNav() {
        const nav = $("#dpFloatNav");
        const topBtn = $("#dpTopBtn");
        const botBtn = $("#dpBotBtn");
        if (!nav || !topBtn || !botBtn) return;
        const wrap = $("#dpTblWrap");
        if (!isDualEffective() || !wrap) {
            nav.hidden = true;
            return;
        }
        const canScroll = wrap.scrollHeight > wrap.clientHeight + 48;
        nav.hidden = !canScroll;
        if (canScroll) {
            topBtn.disabled = wrap.scrollTop <= 8;
            botBtn.disabled = (wrap.scrollHeight - wrap.scrollTop - wrap.clientHeight) <= 8;
        }
    }

    function destroyDualVList() {
        if (DS.vlist) {
            DS.vlist.destroy();
            DS.vlist = null;
        }
    }

    function scheduleDualDiffThrottled() {
        if (!DS.diff) return;
        if (DS.diffThrottleTimer) return;
        DS.diffThrottleTimer = setTimeout(() => {
            DS.diffThrottleTimer = null;
            recomputeAndApplyDiff();
        }, 300);
    }

    async function startDualLocalFill(dualId, opts) {
        opts = opts || {};
        if (!window.HubScroll || !isDualEffective()) return;
        const view = getDualView();
        if (!view || !isDualScroll(view) || B.state().dualTabId !== dualId) return;
        const w = ensureDualWin(view);
        if (w.origin !== "local" || !w.hasMore || w.filling) return;
        const cap = Number(opts.cap || window.HubScroll.LOCAL_AUTO_CAP);
        if (!opts.manual && view.items.length >= cap) return;

        const dirSeq = DS.reqSeq;
        const vKey = dualViewKey(view);
        const aSeq = ++DS.appendSeq;
        if (DS.appendAbort) { try { DS.appendAbort.abort(); } catch (_) {} }
        const ctrl = new AbortController();
        DS.appendAbort = ctrl;
        w.filling = true;
        w.state = "loading";
        renderDualPager();

        const seen = new Set(view.items.map((x) => x && x.id).filter(Boolean));
        const s = view.src || { kind: "115" };
        try {
            while (w.hasMore && view.items.length < cap) {
                if (!isDualEffective() || dirSeq !== DS.reqSeq || aSeq !== DS.appendSeq || B.state().dualTabId !== dualId || dualViewKey(view) !== vKey || !isDualScroll(view)) return;
                if (document.hidden && !opts.ignoreHidden) {
                    w.state = "idle";
                    renderDualPager();
                    return;
                }
                const plan = window.HubScroll.planNext(w, s.kind);
                if (!plan) { w.hasMore = false; break; }
                const url = B.buildListUrl(view, { offset: plan.offset, pageToken: plan.pageToken, limit: plan.limit, localOnly: plan.localOnly });
                const resp = await fetch(url, { credentials: "same-origin", signal: ctrl.signal });
                if (dirSeq !== DS.reqSeq || aSeq !== DS.appendSeq || B.state().dualTabId !== dualId) return;
                const data = await resp.json().catch(() => ({}));
                if (resp.status === 409 && data && data.local_miss) {
                    // M3：保留 hasMore，避免差异对比把未加载完的目录误判为完整
                    w.state = "stale";
                    w.err = "本地缓存已更新，请重新加载";
                    renderDualTable();
                    renderDualPager();
                    return;
                }
                if (!resp.ok || data.ok === false) {
                    w.state = "error";
                    w.err = data.error || ("HTTP " + resp.status);
                    renderDualTable();
                    renderDualPager();
                    return;
                }
                view.total = Number((s.kind === "gd" ? data.total : data.count) || Math.max(view.total, view.items.length));
                const acc = window.HubScroll.acceptChunk(w, view.items, seen, s.kind, data, plan.limit);
                if (acc.action === "scanning") {
                    if (dualIsFilterOn(view)) {
                        view.filterMeta = {
                            recursive: data.recursive !== false,
                            source: String(data.filter_source || "scan"),
                            partial: !!data.partial,
                            partialReason: String(data.partial_reason || ""),
                            scanning: true,
                            scan: data.scan || { dirs: 0, entries: 0 },
                        };
                    }
                    renderDualBanner();
                    renderDualTable();
                    renderDualPager();
                    const snapPoll = dualFilterPollKey(view);
                    cancelDualFilterPoll();
                    DS.filterPollTimer = setTimeout(() => {
                        DS.filterPollTimer = null;
                        const v2 = getDualView();
                        if (v2 && dualFilterPollKey(v2) === snapPoll && dualIsFilterOn(v2)) {
                            startDualLocalFill(B.state().dualTabId, { manual: true });
                        }
                    }, 1000);
                    return;
                }
                if (acc.action === "restart" || acc.action === "stale") {
                    w.state = "stale";
                    w.err = "目录内容已变更，请重新加载";
                    renderDualTable();
                    renderDualPager();
                    return;
                }
                renderDualTable();
                renderDualPager();
                scheduleDualDiffThrottled();
                if (acc.action === "done" || !w.hasMore) break;
                await new Promise((resolve) => requestAnimationFrame(resolve));
            }
            if (dirSeq === DS.reqSeq && aSeq === DS.appendSeq && B.state().dualTabId === dualId) {
                w.state = "idle";
                renderDualTable();
                renderDualPager();
                recomputeAndApplyDiff();
            }
        } catch (err) {
            if (err && err.name === "AbortError") return;
            if (dirSeq !== DS.reqSeq || aSeq !== DS.appendSeq) return;
            w.state = "error";
            w.err = (err && err.message) || "加载失败";
            renderDualTable();
            renderDualPager();
        } finally {
            w.filling = false;
            if (DS.appendAbort === ctrl) DS.appendAbort = null;
        }
    }

    async function appendDualNextPage(opts) {
        opts = opts || {};
        const manual = !!opts.manual;
        if (!window.HubScroll || !isDualEffective()) return;
        const st = B.state();
        const dualId = st.dualTabId;
        const view = getDualView();
        if (!view || !isDualScroll(view)) return;
        const w = ensureDualWin(view);
        if (!w.hasMore || w.state === "loading" || w.filling || DS.loading) return;
        // S4：失败、冷却、过期或软停状态绝不随滚动自动重试
        if (!manual && (w.state === "error" || w.state === "cooldown" || w.state === "stale" || w.state === "paused")) {
            return;
        }
        const s = view.src || { kind: "115" };
        const is115 = s.kind === "115" || s.kind === "p115";

        if (w.origin === "local") {
            return startDualLocalFill(dualId, { manual: true, cap: view.items.length + window.HubScroll.LOCAL_LIMIT * 4 });
        }
        if (is115 && st.cooldownUntil > Date.now()) {
            w.state = "cooldown";
            w.err = "115 接口冷却中";
            renderDualTable();
            renderDualPager();
            return;
        }
        if (!manual) {
            if (view.localFilter) return;
            if (!(DS.userGestureUntil > Date.now())) return;
            DS.userGestureUntil = 0;
            if (w.autoPages >= window.HubScroll.LIVE_AUTO_PAGES) {
                w.state = "paused";
                renderDualTable();
                renderDualPager();
                return;
            }
            if ((Date.now() - (w.lastFetchAt || 0)) < window.HubScroll.LIVE_MIN_GAP_MS) return;
        } else {
            w.autoPages = 0;
        }
        if (is115 && window._hub115LiveBusy) return;

        const plan = window.HubScroll.planNext(w, s.kind);
        if (!plan) { w.hasMore = false; renderDualPager(); return; }

        const dirSeq = DS.reqSeq;
        const aSeq = ++DS.appendSeq;
        if (DS.appendAbort) { try { DS.appendAbort.abort(); } catch (_) {} }
        const ctrl = new AbortController();
        DS.appendAbort = ctrl;
        if (is115) window._hub115LiveBusy = true;
        w.lastFetchAt = Date.now();
        w.state = "loading";
        renderDualTable();
        renderDualPager();

        try {
            const url = B.buildListUrl(view, { offset: plan.offset, pageToken: plan.pageToken, limit: plan.limit, localOnly: false });
            const resp = await fetch(url, { credentials: "same-origin", signal: ctrl.signal });
            if (dirSeq !== DS.reqSeq || aSeq !== DS.appendSeq || B.state().dualTabId !== dualId) return;
            const data = await resp.json().catch(() => ({}));
            if (data && Number(data.cooldown || 0) > 0) B.setCooldown(Number(data.cooldown));
            if (!resp.ok || data.ok === false) {
                w.state = (resp.status === 429 || (data && data.cooldown > 0)) ? "cooldown" : "error";
                w.err = data.error || ("HTTP " + resp.status);
                renderDualTable();
                renderDualPager();
                return;
            }
            if (s.kind === "gd") {
                s.nextPageToken = data.next_page_token || "";
                view.total = Number(data.total || Math.max(view.total, view.items.length));
            } else {
                view.total = Number(data.count || Math.max(view.total, view.items.length));
            }
            const seen = new Set(view.items.map((x) => x && x.id).filter(Boolean));
            const acc = window.HubScroll.acceptChunk(w, view.items, seen, s.kind, data, plan.limit);
            if (!manual) w.autoPages = (w.autoPages || 0) + 1;
            if (dualIsFilterOn(view) && data.filter_source) {
                view.filterMeta = {
                    recursive: data.recursive !== false,
                    source: String(data.filter_source || ""),
                    partial: !!data.partial,
                    partialReason: String(data.partial_reason || ""),
                    scanning: !!data.scanning,
                    scan: data.scan || { dirs: 0, entries: 0 },
                };
            }
            if (acc.action === "scanning") {
                renderDualBanner();
                renderDualTable();
                renderDualPager();
                const snapPoll = dualFilterPollKey(view);
                cancelDualFilterPoll();
                DS.filterPollTimer = setTimeout(() => {
                    DS.filterPollTimer = null;
                    const v2 = getDualView();
                    if (v2 && dualFilterPollKey(v2) === snapPoll && dualIsFilterOn(v2)) {
                        appendDualNextPage({ manual: true });
                    }
                }, 1000);
                return;
            }
            if (acc.action === "switch") {
                fetchDualPage({ silent: true });
                return;
            }
            if (acc.action === "stale" || acc.action === "restart") {
                w.state = "stale";
                w.err = "目录索引已更新，请点击重新加载";
                renderDualBanner();
                renderDualTable();
                renderDualPager();
                return;
            }
            renderDualBanner();
            renderDualTable();
            renderDualPager();
            scheduleDualDiffThrottled();
        } catch (err) {
            if (err && err.name === "AbortError") return;
            if (dirSeq !== DS.reqSeq || aSeq !== DS.appendSeq) return;
            w.state = "error";
            w.err = (err && err.message) || "加载失败";
            renderDualTable();
            renderDualPager();
        } finally {
            if (is115) window._hub115LiveBusy = false;
            if (DS.appendAbort === ctrl) DS.appendAbort = null;
        }
    }

    function computeEffectiveLayout() {
        if (!isDualPref() || DS.suspended) return "single";
        const vw = window.innerWidth || 1280;
        const vh = window.innerHeight || 800;
        if (vw <= 760 || vh < 600) {
            if (!DS.narrowWarned && isDriveVisible()) {
                DS.narrowWarned = true;
                toast("窗口过窄或过矮，双栏已临时收起为单栏", "info");
            }
            return "single";
        }
        DS.narrowWarned = false;
        if (DS.layout === "v") {
            const mainEl = $(".drive-main");
            const w = mainEl ? mainEl.clientWidth : vw;
            if (w > 0 && w < 880) return "h";
        }
        return DS.layout;
    }

    function applyRatioCss() {
        const panes = $("#drvPanes");
        if (!panes || !isDualEffective()) return;
        const r = DS.eff === "h" ? DS.ratio.h : DS.ratio.v;
        panes.style.setProperty("--dp-a", `${(r * 100).toFixed(2)}%`);
    }

    function syncMainUpBtn() {
        const b = $("#dpMainUpBtn");
        if (!b) return;
        const st = B.state();
        const s = st.src || { kind: "115" };
        const atRoot = !(st.path && st.path.length) || (s.kind === "gd" && (s.folderId === "root" || s.folderId === "__shared_with_me__" || s.folderId === "__starred__"));
        b.disabled = atRoot;
    }

    function updateLayoutControls() {
        syncMainUpBtn();
        const dualOn = isDualEffective();
        $$("#dpLayoutSeg .dp-seg-btn").forEach((btn) => {
            const m = btn.dataset.dplay;
            btn.classList.toggle("on", (dualOn ? DS.layout : "single") === m);
            btn.disabled = DS.suspended;
        });
        const swapBtn = $("#dpSwapBtn");
        const lockBtn = $("#dpLockBtn");
        const diffBtn = $("#dpDiffBtn");
        const dualGrp = $("#dpDualGrp");
        const dualSep = $("#dpDualSep");
        if (dualGrp) dualGrp.hidden = !dualOn;
        if (dualSep) dualSep.hidden = !dualOn;
        if (swapBtn) {
            swapBtn.hidden = !dualOn;
            swapBtn.disabled = DS.suspended;
        }
        if (lockBtn) {
            lockBtn.hidden = !dualOn;
            lockBtn.disabled = DS.suspended;
            lockBtn.classList.toggle("on", DS.navLock && !DS.navPaused);
            lockBtn.classList.toggle("paused", DS.navLock && DS.navPaused);
            if (!DS.navLock) {
                lockBtn.dataset.tipTitle = "导航锁";
                lockBtn.dataset.tipDesc = "双栏同步进入或返回同名子文件夹";
                lockBtn.dataset.tipNote = "点击开启导航锁";
            } else if (DS.navPaused) {
                lockBtn.dataset.tipTitle = "导航锁（已暂停）";
                lockBtn.dataset.tipDesc = "对侧未找到同名子目录，已暂挂同步";
                lockBtn.dataset.tipNote = "返回对应层级后将自动恢复，点击关闭";
            } else {
                lockBtn.dataset.tipTitle = "导航锁（已开启）";
                lockBtn.dataset.tipDesc = "正在同步两栏的同名子目录导航";
                lockBtn.dataset.tipNote = "再次点击关闭导航锁";
            }
        }
        if (diffBtn) {
            diffBtn.hidden = !dualOn;
            diffBtn.disabled = DS.suspended;
            diffBtn.classList.toggle("on", DS.diff);
            diffBtn.dataset.tipTitle = DS.diff ? "目录差异对比（已开启）" : "目录差异对比";
            diffBtn.dataset.tipDesc = DS.diff ? "正在按文件名与大小实时高亮两栏目录差异" : "按文件名与大小实时高亮两栏独有、变更与相同项";
            diffBtn.dataset.tipNote = DS.diff ? "再次点击关闭目录对比" : "";
        }
        if (B.syncViewChrome) B.syncViewChrome();
    }

    function dualSlotOf() { return DS.mainSlot === "a" ? "b" : "a"; }

    function ensureDualTabBound() {
        const st = B.state();
        const tabs = B.getTabs();
        const mSlot = DS.mainSlot;
        const dSlot = dualSlotOf();
        pushMru(st.activeTabId);

        // 确保当前活动标签归属主栏槽位
        const actTab = tabs.find((t) => t.id === st.activeTabId);
        if (actTab && actTab.pane !== mSlot) B.setTabPane(actTab.id, mSlot);

        // 1) 若已绑定的 dualTabId 仍在且属于对侧槽位 -> 直接使用
        const curDual = tabs.find((t) => t.id === st.dualTabId && t.id !== st.activeTabId);
        if (curDual) {
            if (curDual.pane !== dSlot) B.setTabPane(curDual.id, dSlot);
            return curDual.id;
        }
        // 2) 优先挑对侧槽位已有的标签
        const inDualSlot = tabs.find((t) => t.id !== st.activeTabId && t.pane === dSlot);
        if (inDualSlot) {
            B.setDualTab(inDualSlot.id);
            return inDualSlot.id;
        }
        // 3) 其次从 MRU / 其他标签中挑一个移到对侧槽位
        let pick = 0;
        for (const id of DS.mru) {
            if (id !== st.activeTabId && tabs.some((t) => t.id === id)) { pick = id; break; }
        }
        if (!pick) {
            const other = tabs.find((t) => t.id !== st.activeTabId);
            if (other) pick = other.id;
        }
        if (pick) {
            B.setTabPane(pick, dSlot);
            B.setDualTab(pick);
            return pick;
        }
        // 4) 仅 1 个标签页时在后台克隆当前视图到对侧槽位（零网络请求）
        const cloned = B.cloneView();
        cloned.selected = new Set();
        cloned.focusFid = "";
        cloned.lastAnchorFid = "";
        cloned.scrollTop = 0;
        const newId = B.addBackgroundTab(cloned, dSlot);
        if (newId) {
            B.setDualTab(newId);
            return newId;
        }
        return 0;
    }

    function syncInspectorDock(effLayout) {
        const ins = $("#drvInspector");
        const shell = $("#drvShell");
        const mainPane = $("#drvPaneMain");
        const pager = $("#drvPager");
        if (!ins || !shell || !mainPane) return;
        // 仅垂直双栏（左右分屏，高而窄）内嵌至活动面板底部；水平双栏（上下分屏，宽而矮）与单栏均停靠在最右侧列
        if (effLayout === "v") {
            if (ins.parentElement !== mainPane) {
                mainPane.insertBefore(ins, pager || null);
            }
        } else if (ins.parentElement !== shell) {
            shell.appendChild(ins);
        }
    }

    function applyLayout({ fetchIfNeeded = true } = {}) {
        const prevEff = DS.eff;
        DS.eff = computeEffectiveLayout();
        const dualOn = isDualEffective();
        const shell = $("#drvShell");
        const panes = $("#drvPanes");
        const split = $("#dpSplit");
        const dualPane = $("#drvPaneDual");

        if (dualOn) {
            const boundId = ensureDualTabBound();
            if (!boundId) {
                DS.layout = "single";
                DS.eff = "single";
                savePref();
            }
        }

        const nowOn = isDualEffective();
        if (shell) {
            shell.classList.toggle("dual-on", nowOn);
            shell.classList.toggle("dual-v", nowOn && DS.eff === "v");
            shell.classList.toggle("dual-h", nowOn && DS.eff === "h");
            shell.classList.toggle("dp-diff-only", nowOn && DS.diff && DS.diffOnly);
        }
        if (panes) {
            panes.classList.toggle("main-b", nowOn && DS.mainSlot === "b");
        }
        if (split) split.hidden = !nowOn;
        if (dualPane) dualPane.hidden = !nowOn;
        const mainTb = $("#dpMainTabBar");
        if (mainTb) mainTb.hidden = !nowOn;
        const barTitle = $("#dpBarTitle");
        if (barTitle) barTitle.hidden = !nowOn;
        syncInspectorDock(nowOn ? DS.eff : "single");

        updateLayoutControls();
        B.renderTabs();

        if (!nowOn) {
            clearMainDiffMarkers();
            const dbar = $("#dpDiffBar");
            if (dbar) dbar.hidden = true;
            B.renderActionState();
            return;
        }

        applyRatioCss();
        requestAnimationFrame(measureTopOffset);

        const view = getDualView();
        renderPaneTabStrips();
        renderDualAll();
        if (fetchIfNeeded && view) {
            const needReload = !!view._pendingReload;
            const needForce = !!view._pendingForce;
            const stale = needReload || !view.items.length || !view.fetchedAt || (Date.now() - view.fetchedAt) > 30000;
            if (stale || prevEff === "single") {
                if (stale) {
                    view._pendingReload = false;
                    view._pendingForce = false;
                    fetchDualPage({ silent: view.items.length > 0, force: needForce, skipMem: needReload });
                }
            }
        }
        recomputeAndApplyDiff();
        B.renderActionState();
    }

    function setLayout(nextLayout) {
        if (DS.suspended) return;
        const target = (nextLayout === DS.layout && nextLayout !== "single") ? "single" : nextLayout;
        DS.layout = ["single", "v", "h"].includes(target) ? target : "single";
        if (DS.layout === "single") {
            DS.navPaused = false;
            DS.navAnchorDepth = -1;
        }
        savePref();
        applyLayout({ fetchIfNeeded: true });
    }

    function swapPositions() {
        if (!isDualEffective()) return;
        DS.mainSlot = DS.mainSlot === "a" ? "b" : "a";
        // 物理互换时，保持两套独立标签组跟各自面板走（同步交换所有标签的 a/b 标记）
        B.getTabs().forEach((t) => B.setTabPane(t.id, t.pane === "b" ? "a" : "b"));
        savePref();
        const panes = $("#drvPanes");
        if (panes) panes.classList.toggle("main-b", DS.mainSlot === "b");
        B.renderTabs();
        renderPaneTabStrips();
        recomputeAndApplyDiff();
        if (B.rerenderMainTable) B.rerenderMainTable();
    }

    function cloneViewShallow(v) {
        if (!v) return B.cloneView();
        return {
            ...v,
            src: B.cloneSrc(v.src || { kind: "115" }),
            path: Array.isArray(v.path) ? v.path.map((n) => ({ cid: n.cid, name: n.name })) : [],
            items: Array.isArray(v.items) ? v.items.slice() : [],
            selected: new Set(),
            focusFid: "",
            lastAnchorFid: "",
            scrollTop: 0,
            expanded: new Set(),
            expKids: new Map(),
            expKey: "",
            flatMode: false,
            fileFilter: B.cloneFileFilter ? B.cloneFileFilter(v.fileFilter) : null,
            filterBaseSnap: null,
            filterMeta: v.filterMeta ? Object.assign({}, v.filterMeta) : null,
            filterLiveDirty: false,
        };
    }

    function showTabInDual(tabId) {
        if (DS.suspended) return;
        const st = B.state();
        const tid = Number(tabId || 0);
        if (!tid) return;
        if (!isDualPref()) DS.layout = "v";
        const dSlot = dualSlotOf();
        if (tid === st.activeTabId) {
            const cloned = cloneViewShallow(B.cloneView());
            const newId = B.addBackgroundTab(cloned, dSlot);
            if (!newId) {
                toast("已达最大标签页上限，无法克隆到对侧栏", "info");
                return;
            }
            B.setDualTab(newId);
        } else {
            B.setTabPane(tid, dSlot);
            B.setDualTab(tid);
        }
        savePref();
        applyLayout({ fetchIfNeeded: true });
    }

    function addNewTabInDual() {
        if (!isDualEffective()) return;
        const curDual = getDualView();
        const cloned = cloneViewShallow(curDual || B.cloneView());
        const newId = B.addBackgroundTab(cloned, dualSlotOf());
        if (!newId) {
            toast(`最多同时打开 ${B.maxTabs || 20} 个目录标签页`, "info");
            return;
        }
        B.setDualTab(newId);
        renderPaneTabStrips();
        renderDualAll();
        recomputeAndApplyDiff();
    }

    function dupTabInDual(tabId) {
        const srcView = B.getTabView(tabId);
        if (!srcView) return;
        const cloned = cloneViewShallow(srcView);
        const newId = B.addBackgroundTab(cloned, dualSlotOf());
        if (!newId) {
            toast(`最多同时打开 ${B.maxTabs || 20} 个目录标签页`, "info");
            return;
        }
        B.setDualTab(newId);
        renderPaneTabStrips();
        renderDualAll();
        recomputeAndApplyDiff();
    }

    function dupTabToOtherPane(tabId) {
        const tabs = B.getTabs();
        const tab = tabs.find((t) => t.id === Number(tabId));
        if (!tab) return;
        const dstPane = tab.pane === "b" ? "a" : "b";
        const cloned = cloneViewShallow(tab.view);
        const newId = B.addBackgroundTab(cloned, dstPane);
        if (!newId) {
            toast(`最多同时打开 ${B.maxTabs || 20} 个目录标签页`, "info");
            return;
        }
        if (dstPane === dualSlotOf()) {
            B.setDualTab(newId);
            renderPaneTabStrips();
            renderDualAll();
            recomputeAndApplyDiff();
        } else {
            B.activate(newId);
        }
    }

    function moveTabToOtherPane(tabId) {
        if (!isDualEffective()) return;
        const st = B.state();
        const tabs = B.getTabs();
        const tab = tabs.find((t) => t.id === Number(tabId));
        if (!tab) return;
        const fromPane = tab.pane === "b" ? "b" : "a";
        const toPane = fromPane === "b" ? "a" : "b";
        const fromSibs = tabs.filter((t) => t.id !== tab.id && t.pane === fromPane);

        if (tab.id === st.activeTabId) {
            if (!fromSibs.length) {
                toast("主栏仅剩 1 个标签页，无法移走", "info");
                return;
            }
            B.setTabPane(tab.id, toPane);
            B.setDualTab(tab.id);
            B.activate(fromSibs[fromSibs.length - 1].id);
            renderPaneTabStrips();
            renderDualAll();
            recomputeAndApplyDiff();
            return;
        }
        B.setTabPane(tab.id, toPane);
        if (tab.id === st.dualTabId) {
            if (fromSibs.length) {
                B.setDualTab(fromSibs[fromSibs.length - 1].id);
            } else {
                // 对侧最后一个标签移回主栏 -> 切回单栏
                DS.layout = "single";
                savePref();
                B.activate(tab.id);
                applyLayout({ fetchIfNeeded: false });
                return;
            }
        }
        if (toPane === DS.mainSlot) {
            B.activate(tab.id);
        } else {
            B.setDualTab(tab.id);
        }
        renderPaneTabStrips();
        renderDualAll();
        recomputeAndApplyDiff();
    }

    // ============================================================ 副栏数据拉取与归一化
    function normalizeDualData(view, data) {
        const s = view.src || { kind: "115" };
        if (dualIsFilterOn(view)) {
            view.filterMeta = {
                recursive: data.recursive !== false,
                source: String(data.filter_source || ""),
                partial: !!data.partial,
                partialReason: String(data.partial_reason || ""),
                scanning: !!data.scanning,
                scan: data.scan || { dirs: 0, entries: 0 },
            };
        } else {
            view.filterMeta = null;
        }
        if (s.kind === "gd") {
            view.path = Array.isArray(data.path) ? data.path.map((n) => ({ cid: n.id || n.cid, name: n.name })) : (view.path || []);
            view.items = Array.isArray(data.items) ? data.items : [];
            view.total = Number(data.total != null ? data.total : (data.count != null ? data.count : view.items.length));
            s.nextPageToken = String(data.next_page_token || "");
            view.treeCached = !!data.tree_cached;
            view.sqliteIndex = false;
            view.cacheRev = String(data.cache_rev || "");
            view.cachePolicy = data.cache_policy || null;
            view.cacheExpiresAt = Number(data.cache_expires_at || 0);
            view.fromCache = !!data.from_cache;
            return;
        }
        if (s.kind === "mount") {
            const crumbs = Array.isArray(data.crumbs) ? data.crumbs : [];
            view.path = crumbs.filter((n) => String(n.id || "") !== "").map((n) => ({ cid: String(n.id), name: String(n.name || n.id) }));
            view.items = Array.isArray(data.items) ? data.items : [];
            view.total = Number(data.total != null ? data.total : (data.count != null ? data.count : view.items.length));
            view.treeCached = false;
            view.sqliteIndex = false;
            view.cacheRev = "";
            view.cachePolicy = null;
            view.cacheExpiresAt = 0;
            view.fromCache = false;
            return;
        }
        view.path = Array.isArray(data.path) ? data.path.map((n) => ({ cid: String(n.cid || n.id || ""), name: String(n.name || "") })).filter((n) => n.cid && n.cid !== "0") : (view.path || []);
        view.items = Array.isArray(data.items) ? data.items : [];
        view.total = Number(data.count != null ? data.count : (data.total != null ? data.total : view.items.length));
        view.scope = data.scope || null;
        view.treeCached = !!data.tree_cached;
        view.treeOversized = !!data.tree_oversized;
        view.sqliteIndex = !!data.sqlite_index;
        view.cacheRev = String(data.cache_rev || "");
        view.cachePolicy = data.cache_policy || null;
        view.cacheExpiresAt = Number(data.cache_expires_at || 0);
        view.fromCache = !!data.from_cache;
    }

    async function fetchDualPage(opts) {
        opts = opts || {};
        if (!isDualEffective()) return;
        const st = B.state();
        const dualId = st.dualTabId;
        const view = getDualView();
        if (!view) return;
        const force = !!opts.force;
        const silent = !!opts.silent;
        const skipMem = !!opts.skipMem;
        const fromWarmPoll = !!opts.fromWarmPoll;
        if (!fromWarmPoll) view.warmOrderDeferred = null;

        const seq = ++DS.reqSeq;
        DS.userGestureUntil = 0;
        cancelDualFilterPoll();
        if (DS.dirtyPollTimer) { clearTimeout(DS.dirtyPollTimer); DS.dirtyPollTimer = null; }
        abortDualAppend();
        if (DS.abortCtrl) { try { DS.abortCtrl.abort(); } catch (_) {} DS.abortCtrl = null; }
        const ctrl = new AbortController();
        DS.abortCtrl = ctrl;
        DS.loading = false;
        DS.errMsg = "";

        const s = view.src || { kind: "115" };
        const prov = B.provKeyOf(s);
        const fid = B.folderIdOfView(view);
        const lim = dualLimitOf(view);
        const scrollOn = isDualScroll(view);
        const prevRev = view.cacheRev || "";
        if (scrollOn || (force && dualIsFilterOn(view))) {
            view.page = 1;
            if (s.kind === "gd") { s.pageToken = ""; s.tokenStack = []; }
        }

        let hydrated = false;
        if (!force && !skipMem && !dualIsVirtual(view)) {
            const m = B.memGet(view, lim);
            if (m && Array.isArray(m.items)) {
                const nowSec = Math.floor(Date.now() / 1000);
                const fresh = !!(m.isPerm || (m.cacheExpiresAt > 0 && nowSec < m.cacheExpiresAt - 2) || (Date.now() - m.ts < 60000));
                view.path = (m.path || view.path || []).slice();
                view.items = m.items.slice();
                view.total = Number(m.total || m.items.length);
                view.scope = m.scope || null;
                view.fromCache = true;
                view.treeCached = !!m.treeCached;
                view.treeOversized = !!m.treeOversized;
                view.sqliteIndex = !!m.sqliteIndex;
                view.cacheRev = m.cacheRev || "";
                view.cachePolicy = m.cachePolicy || null;
                view.cacheExpiresAt = Number(m.cacheExpiresAt || 0);
                view.fetchedAt = m.ts;
                if (window.HubScroll) {
                    view.win = m.win ? window.HubScroll.cloneWin(m.win) : window.HubScroll.initWinFromFirst(ensureDualWin(view), s.kind, {
                        items: view.items, count: view.total, total: view.total,
                        tree_cached: view.treeCached, sqlite_index: view.sqliteIndex,
                        tree_oversized: view.treeOversized, cache_rev: view.cacheRev, next_page_token: "",
                    }, lim);
                }
                hydrated = true;
                renderDualAll();
                recomputeAndApplyDiff();
                if (fresh && !silent) {
                    if (scrollOn && view.win && view.win.origin === "local" && view.win.hasMore) startDualLocalFill(dualId);
                    return;
                }
            } else if (s.kind !== "mount" && !dualIsVirtual(view) && !view.localFilter && (s.kind === "gd" ? (!s.pageToken && view.order === "file_name" && view.asc !== false) : (view.page === 1 && view.order === "file_name" && view.asc !== false))) {
                const snap = B.readPermSnap(prov, fid);
                if (snap && Array.isArray(snap.items) && (!snap.expiresAt || Date.now() < snap.expiresAt)) {
                    view.path = (snap.path || view.path || []).slice();
                    view.items = snap.items.slice();
                    view.total = Number(snap.total || snap.items.length);
                    view.treeCached = !!snap.treeCached;
                    view.sqliteIndex = !!snap.sqliteIndex;
                    view.cachePolicy = snap.cachePolicy || null;
                    view.cacheExpiresAt = snap.expiresAt ? Math.floor(snap.expiresAt / 1000) : 0;
                    view.fromCache = true;
                    if (window.HubScroll) {
                        view.win = window.HubScroll.createWin();
                        window.HubScroll.initWinFromFirst(view.win, s.kind, {
                            items: view.items, count: view.total, total: view.total,
                            tree_cached: view.treeCached, sqlite_index: view.sqliteIndex,
                            cache_rev: view.cacheRev || "", next_page_token: "",
                        }, lim);
                    }
                    hydrated = true;
                    renderDualAll();
                    recomputeAndApplyDiff();
                }
            }
        }

        // 115 冷却中：若命中本地子树筛选或星标本地索引则允许 0-API 放行；否则拦截并在筛选态先清空旧列表防误删未筛选文件夹（M6）
        if ((s.kind === "115" || s.kind === "p115") && st.cooldownUntil > Date.now() && !view.starMode && !(dualIsFilterOn(view) && view.treeCached)) {
            const left = Math.max(1, Math.ceil((st.cooldownUntil - Date.now()) / 1000));
            DS.errMsg = `115 接口冷却中（剩 ${left}s），已暂停刷新`;
            if (dualIsFilterOn(view) && !hydrated && !silent) {
                view.items = [];
                view.total = 0;
                view.selected = new Set();
                renderDualAll();
                return;
            }
            renderDualBanner();
            renderDualPager();
            return;
        }

        DS.loading = true;
        if (!hydrated && !silent) renderDualSkeleton();
        renderDualBanner();
        renderDualPager();

        const reqFltKey = dualFilterKey(view);
        const url = B.buildListUrl(view, { force: opts.isScanPoll ? false : force, limit: lim });
        try {
            const resp = await fetch(url, { credentials: "same-origin", signal: ctrl.signal });
            if (seq !== DS.reqSeq || B.state().dualTabId !== dualId || reqFltKey !== dualFilterKey(view)) return;
            const data = await resp.json().catch(() => ({}));
            if (data && Number(data.cooldown || 0) > 0) B.setCooldown(Number(data.cooldown));
            if (resp.status === 409 && data && data.local_miss && s.kind === "gd" && s.pageToken) {
                s.pageToken = "";
                s.tokenStack = [];
                return fetchDualPage({ force: false, silent });
            }
            if (!resp.ok || data.ok === false) {
                throw new Error(data.error || data.message || `加载失败 (${resp.status})`);
            }
            // S5：静默校验且 rev 未变化时，保留副栏已加载全量 items 与 win，绝不截断回首批
            const nextRev = String(data.cache_rev || "");
            if (silent && !force && !view.starMode && prevRev && nextRev && prevRev === nextRev && view.items.length > 0) {
                view.fetchedAt = Date.now();
                DS.loading = false;
                DS.errMsg = "";
                renderDualPager();
                if (scrollOn && view.win && view.win.origin === "local" && view.win.hasMore && !view.win.filling) {
                    startDualLocalFill(dualId);
                }
                return;
            }
            // 首次预热完成且新排序与副栏当前行序不一致时，原地补全文件夹大小与元数据不跳序，由轻提示按需重排
            const freshDualItems = Array.isArray(data.items) ? data.items : [];
            if (
                fromWarmPoll
                && data.tree_cached
                && !view.treeCached
                && !dualIsFilterOn(view)
                && !view.starMode
                && (view.items || []).length > 0
                && B.itemsOrderMatches
                && !B.itemsOrderMatches(view.items, freshDualItems)
            ) {
                if (B.enrichItemsInPlace) B.enrichItemsInPlace(view.items, freshDualItems);
                if (DS.vlist) DS.vlist.clearNodes();
                view.treeCached = true;
                view.treeOversized = false;
                view.cacheRev = String(data.cache_rev || view.cacheRev || "");
                view.cacheExpiresAt = Number(data.cache_expires_at || 0);
                view.fromCache = true;
                view.fetchedAt = Date.now();
                if (B.dropPageMem) B.dropPageMem(prov, fid);
                const totD = Number(data.count != null ? data.count : (data.total != null ? data.total : view.items.length));
                if (scrollOn && view.win && view.items.length >= totD) {
                    view.win.hasMore = false;
                    view.win.origin = "local";
                    view.win.state = "idle";
                }
                view.warmOrderDeferred = { order: view.order || "file_name", asc: view.asc !== false };
                DS.loading = false;
                DS.errMsg = "";
                renderDualBanner();
                renderDualTable();
                renderDualPager();
                recomputeAndApplyDiff();
                return;
            }
            // M1：覆盖新数据前作废快照展示期间的在途追加
            abortDualAppend();
            normalizeDualData(view, data);
            if (window.HubScroll) {
                window.HubScroll.initWinFromFirst(ensureDualWin(view), s.kind, data, lim);
            }
            view.fetchedAt = Date.now();
            DS.loading = false;
            DS.errMsg = "";
            if (s.kind !== "mount" && !dualIsVirtual(view) && !view.localFilter && (s.kind !== "gd" || !s.pageToken)) {
                const isPerm = !!(view.sqliteIndex || (view.cachePolicy && view.cachePolicy.is_permanent));
                B.memPut(view, {
                    ts: view.fetchedAt,
                    isPerm,
                    path: view.path,
                    total: view.total,
                    items: view.items.slice(),
                    scope: view.scope,
                    treeCached: view.treeCached,
                    treeOversized: view.treeOversized,
                    sqliteIndex: view.sqliteIndex,
                    cacheRev: view.cacheRev,
                    cachePolicy: view.cachePolicy,
                    cacheExpiresAt: view.cacheExpiresAt,
                    win: window.HubScroll ? window.HubScroll.cloneWin(view.win) : null,
                }, lim);
            }
            B.persistTabs();
            B.renderTabs();
            renderPaneTabStrips();
            renderDualAll();
            recomputeAndApplyDiff();
            if (!dualIsVirtual(view) && (data.tree_dirty || data.tree_reconciling || data.tree_warming) && (opts.dirtyTry || 0) < 8) {
                const snapDirty = `${prov}:${fid}`;
                const nextFromWarm = !!(data.tree_warming && !data.tree_dirty && !data.tree_reconciling);
                DS.dirtyPollTimer = setTimeout(() => {
                    DS.dirtyPollTimer = null;
                    const v2 = getDualView();
                    if (!v2 || !isDualEffective() || document.hidden) return;
                    const s2 = v2.src || { kind: "115" };
                    if (`${B.provKeyOf(s2)}:${B.folderIdOfView(v2)}` === snapDirty) {
                        fetchDualPage({ silent: true, skipMem: true, dirtyTry: (opts.dirtyTry || 0) + 1, fromWarmPoll: nextFromWarm });
                    }
                }, 2200);
            }
            if (s.kind === "mount" && dualIsFilterOn(view) && data.scanning) {
                const snapPoll = dualFilterPollKey(view);
                DS.filterPollTimer = setTimeout(() => {
                    DS.filterPollTimer = null;
                    const v2 = getDualView();
                    if (v2 && dualFilterPollKey(v2) === snapPoll && dualIsFilterOn(v2)) {
                        fetchDualPage({ silent: true, isScanPoll: true });
                    }
                }, 1000);
                return;
            }
            if (scrollOn && !data.scanning && view.win && view.win.origin === "local" && view.win.hasMore) {
                startDualLocalFill(dualId);
            }
        } catch (err) {
            if (err && err.name === "AbortError") return;
            if (seq !== DS.reqSeq) return;
            DS.loading = false;
            DS.errMsg = (err && err.message) || "加载对侧目录失败";
            // 换目录 / 换账号加载失败：旧条目已不属于当前位置，清空以免误操作（静默刷新失败则保留）
            if (!hydrated && !silent) {
                view.items = [];
                view.total = 0;
                view.fetchedAt = 0;
                view.selected = new Set();
            }
            renderDualAll();
        } finally {
            if (seq === DS.reqSeq && DS.loading) {
                DS.loading = false;
                renderDualPager();
            }
        }
    }

    // ============================================================ 副栏与主栏各自独立标签条渲染
    function buildPaneTabHtml(t, activeId, roleAttr) {
        const meta = B.tabDisplayMeta(t.view);
        const on = t.id === activeId;
        const tabProvCls = meta.isGd ? "gd" : (meta.isP115Ex ? "p115-ex" : (meta.isMt ? `mt-${esc(meta.mtKind || "local")}` : ""));
        return `<div class="drv-tab ${on ? "on" : ""}" data-dptab="${t.id}" data-dprole="${roleAttr}" title="${esc(meta.tooltip)}" role="tab" aria-selected="${on ? "true" : "false"}">
            <span class="drv-tab-prov ${tabProvCls}">${esc(meta.provTag)}</span>
            <span class="drv-tab-lbl">${esc(meta.title)}</span>
            <button class="drv-tab-x" type="button" data-dptabx="${t.id}" title="关闭此标签">${ic("x")}</button>
        </div>`;
    }

    function renderPaneTabStrips() {
        if (!isDualEffective()) return;
        const st = B.state();
        const tabs = B.getTabs();
        const mSlot = DS.mainSlot;
        const dSlot = dualSlotOf();
        const mainTabs = tabs.filter((t) => t.pane === mSlot);
        const dualTabs = tabs.filter((t) => t.pane === dSlot);

        const mBox = $("#dpMainTabs");
        if (mBox) mBox.innerHTML = mainTabs.map((t) => buildPaneTabHtml(t, st.activeTabId, "main")).join("");
        const dBox = $("#dpDualTabs");
        if (dBox) dBox.innerHTML = dualTabs.map((t) => buildPaneTabHtml(t, st.dualTabId, "dual")).join("");

        const maxT = B.maxTabs || 20;
        const mAdd = $("#dpMainTabAddBtn");
        if (mAdd) mAdd.disabled = tabs.length >= maxT;
        const dAdd = $("#dpDualTabAddBtn");
        if (dAdd) dAdd.disabled = tabs.length >= maxT;

        const titleEl = $("#dpBarTitle");
        if (titleEl) {
            const modeLbl = DS.eff === "h" ? "水平双栏" : "垂直双栏";
            const aSide = DS.eff === "h" ? "上" : "左";
            const bSide = DS.eff === "h" ? "下" : "右";
            const aCnt = tabs.filter((t) => t.pane === "a").length;
            const bCnt = tabs.filter((t) => t.pane === "b").length;
            titleEl.innerHTML = `<b>${modeLbl}</b><span>${aSide}面板 ${aCnt} 个标签 · ${bSide}面板 ${bCnt} 个标签</span>`;
        }
    }

    function cancelDualSearchAutoTimer() {
        if (DS.searchAutoTimer) {
            clearTimeout(DS.searchAutoTimer);
            DS.searchAutoTimer = null;
        }
        DS.searchAutoPending = false;
    }

    function dualViewKey(view) {
        if (!view) return "";
        const s = view.src || { kind: "115" };
        return `${B.provKeyOf(s)}:${view.starMode ? "star" : B.folderIdOfView(view)}:${dualFilterKey(view)}`;
    }

    function captureDualSearchBaseSnap(view) {
        if (!view || DS.searchBaseSnap) return;
        DS.searchBaseSnap = {
            key: dualViewKey(view),
            page: Math.max(1, Number(view.page || 1)),
            items: Array.isArray(view.items) ? view.items.slice() : [],
            total: Number(view.total || 0),
            path: Array.isArray(view.path) ? view.path.map((n) => ({ cid: n.cid, name: n.name })) : [],
            scope: view.scope || null,
            fromCache: !!view.fromCache,
            treeCached: !!view.treeCached,
            sqliteIndex: !!view.sqliteIndex,
            cacheRev: view.cacheRev || "",
            cachePolicy: view.cachePolicy || null,
            cacheExpiresAt: Number(view.cacheExpiresAt || 0),
            expanded: view.expanded instanceof Set ? new Set(view.expanded) : new Set(),
            expKids: view.expKids instanceof Map ? new Map(view.expKids) : new Map(),
            expKey: view.expKey || "",
            flatMode: !!view.flatMode,
        };
    }

    function restoreDualSearchBaseSnap(view, nextFilter) {
        if (!view || !DS.searchBaseSnap || DS.searchBaseSnap.key !== dualViewKey(view)) {
            DS.searchBaseSnap = null;
            return false;
        }
        const s = DS.searchBaseSnap;
        view.page = s.page;
        view.items = s.items.slice();
        view.total = s.total;
        view.path = s.path.map((n) => ({ cid: n.cid, name: n.name }));
        view.scope = s.scope;
        view.fromCache = s.fromCache;
        view.treeCached = s.treeCached;
        view.sqliteIndex = s.sqliteIndex;
        view.cacheRev = s.cacheRev;
        view.cachePolicy = s.cachePolicy;
        view.cacheExpiresAt = s.cacheExpiresAt;
        view.expanded = new Set(s.expanded);
        view.expKids = new Map(s.expKids);
        view.expKey = s.expKey;
        view.flatMode = s.flatMode;
        view.localFilter = nextFilter || "";
        if (!nextFilter) DS.searchBaseSnap = null;
        return true;
    }

    function dualMatchName(name, kw) {
        if (!kw) return true;
        const low = String(name || "").toLowerCase();
        const toks = kw.split(/\s+/).filter(Boolean);
        return toks.length <= 1 ? low.includes(kw) : toks.every((t) => low.includes(t));
    }

    function dualBaseSnapHasHit(view, q) {
        const kw = String(q || "").trim().toLowerCase();
        if (!kw || !view || !DS.searchBaseSnap || DS.searchBaseSnap.key !== dualViewKey(view)) return false;
        const s = DS.searchBaseSnap;
        if ((s.items || []).some((it) => dualMatchName(it.name, kw))) return true;
        if (s.expKids instanceof Map) {
            for (const ch of s.expKids.values()) {
                if (ch && Array.isArray(ch.items) && ch.items.some((it) => dualMatchName(it.name, kw))) return true;
            }
        }
        return false;
    }

    function exitDualCloudSearch() {
        const view = getDualView();
        cancelDualSearchAutoTimer();
        DS.searchAutoTriggered = false;
        DS.mountServerFiltered = false;
        if (!view) return;
        view.searchMode = false;
        view.searchQ = "";
        view.localFilter = "";
        const dpSearch = $("#dpSearchInp");
        const dpClr = $("#dpSearchClr");
        if (dpSearch) dpSearch.value = "";
        if (dpClr) dpClr.style.display = "none";
        if (restoreDualSearchBaseSnap(view, "")) {
            renderDualAll();
            recomputeAndApplyDiff();
            return;
        }
        view.page = 1;
        fetchDualPage({ force: false });
    }

    function renderDualBanner() {
        const ban = $("#dpBanner");
        if (!ban) return;
        const view = getDualView();
        if (DS.errMsg) {
            ban.hidden = false;
            ban.textContent = DS.errMsg;
            return;
        }
        if (view && dualIsFilterOn(view)) {
            const fm = view.filterMeta || {};
            const s = view.src || { kind: "115" };
            const lbl = esc(view.fileFilter.label || "");
            let msg = "";
            if (fm.scanning) {
                msg = `正在扫描子目录…（已扫描 <b>${fmtNum((fm.scan && fm.scan.dirs) || 0)}</b> 个文件夹）`;
            } else if (fm.partial) {
                msg = `结果不完整：${esc(fm.partialReason || "已达扫描上限")}，请进入子目录后重试`;
            } else if (s.kind === "gd" && fm.source === "dir") {
                const fid = String(s.folderId || "root");
                const isVR = ["root", "__shared_with_me__", "__starred__"].includes(fid) || (!!s.sharedDriveId && fid === s.sharedDriveId);
                msg = isVR ? `筛选「<b>${lbl}</b>」：此位置仅支持筛选当前文件夹` : `筛选「<b>${lbl}</b>」：仅当前文件夹；索引就绪后自动扩展`;
            } else if (view.localFilter && view.win && view.win.hasMore && fm.source !== "tree" && fm.source !== "scan") {
                msg = `筛选「<b>${lbl}</b>」：仅过滤已加载项`;
            }
            if (msg) {
                ban.hidden = false;
                ban.innerHTML = `<span>${msg}</span> <button class="btn btn-ghost btn-xs" id="dpExitFilterBtn" type="button" style="margin-left:8px">清除筛选</button>`;
                const ex = $("#dpExitFilterBtn");
                if (ex) ex.onclick = clearDualFilter;
                return;
            }
        }
        if (view && view.searchMode && view.searchQ) {
            ban.hidden = false;
            const srcLbl = view.treeCached ? "子树缓存搜索" : "云端搜索";
            ban.innerHTML = `<span>${DS.searchAutoTriggered ? "自动" : ""}${srcLbl}：<b>${esc(view.searchQ)}</b>（共 ${fmtNum(view.total || 0)} 项）</span> <button class="btn btn-ghost btn-xs" id="dpExitSearchBtn" type="button" style="margin-left:8px">退出搜索</button>`;
            const ex = $("#dpExitSearchBtn");
            if (ex) ex.onclick = exitDualCloudSearch;
            return;
        }
        if (view && view.warmOrderDeferred) {
            const wd = view.warmOrderDeferred;
            const curOrd = view.order || "file_name";
            const curAsc = view.asc !== false;
            if (wd.order === curOrd && wd.asc === curAsc) {
                const isSz = curOrd === "file_size";
                const msg = isSz ? "目录大小已统计完成，当前保持原顺序" : "子树索引已就绪，当前保持原顺序";
                const btnTxt = isSz ? "按真实大小重排" : "立即重排";
                ban.hidden = false;
                ban.innerHTML = `<span>${msg}</span> <button class="btn btn-primary btn-xs" id="dpApplyWarmOrderBtn" type="button" style="margin-left:8px">${btnTxt}</button> <button class="btn btn-ghost btn-xs" id="dpDismissWarmOrderBtn" type="button" style="margin-left:4px">忽略</button>`;
                const ab = $("#dpApplyWarmOrderBtn");
                if (ab) ab.onclick = () => {
                    view.warmOrderDeferred = null;
                    view.cacheRev = "";
                    renderDualBanner();
                    fetchDualPage({ silent: true, skipMem: true });
                };
                const db = $("#dpDismissWarmOrderBtn");
                if (db) db.onclick = () => {
                    view.warmOrderDeferred = null;
                    renderDualBanner();
                };
                return;
            }
            view.warmOrderDeferred = null;
        }
        ban.hidden = true;
        ban.textContent = "";
    }

    function renderDualCrumb() {
        const box = $("#dpCrumb");
        const upBtn = $("#dpUpBtn");
        const view = getDualView();
        if (!box || !view) return;
        const s = view.src || { kind: "115" };
        if (view.starMode && (s.kind === "115" || s.kind === "p115")) {
            box.innerHTML = `<span class="drv-star-crumb">${ic("star_fill")}<span>星标文件</span><span class="drv-star-crumb-meta">共 ${fmtNum(view.total || 0)} 项</span></span>`;
            if (upBtn) upBtn.disabled = true;
            return;
        }
        const rootId = s.kind === "gd" ? "root" : (s.kind === "mount" ? "" : "0");
        const nodes = [{ cid: rootId, name: rootLabelOf(view) }, ...(view.path || [])];
        // 仅保留末尾若干段防溢出
        const trim = nodes.length > 4 ? [nodes[0], { cid: "", name: "…", ellipsis: true }, ...nodes.slice(-2)] : nodes;
        box.innerHTML = trim.map((n, i) => {
            const last = i === trim.length - 1;
            const sep = i > 0 ? '<span class="sep">/</span>' : "";
            if (n.ellipsis) return `${sep}<span class="sep">…</span>`;
            return `${sep}<button type="button" class="${last ? "cur" : ""}" data-dpcrumb="${esc(n.cid)}" title="${esc(n.name)}">${esc(n.name)}</button>`;
        }).join("");
        if (upBtn) {
            const atRoot = (view.path || []).length === 0 || (s.kind === "gd" && (s.folderId === "root" || s.folderId === "__shared_with_me__" || s.folderId === "__starred__"));
            upBtn.disabled = atRoot;
        }
    }

    function renderDualSortIcons() {
        const view = getDualView();
        if (!view) return;
        $$("#drvPaneDual .dp-sort-ic").forEach((sp) => {
            sp.textContent = sp.dataset.dpsi === (view.order || "file_name") ? (view.asc !== false ? "▲" : "▼") : "";
        });
    }

    function renderDualSkeleton() {
        destroyDualVList();
        if (window.HubViews && window.HubViews.destroyGridVirtual) window.HubViews.destroyGridVirtual($("#dpGridBody"));
        const tb = $("#dpTbody");
        if (!tb) return;
        const view = getDualView();
        const isGrid = !!(window.HubViews && view && view.viewMode === "grid");
        const gridWrap = $("#dpGridWrap");
        $("#dpTblWrap")?.classList.toggle("vm-grid", isGrid);
        if (gridWrap) gridWrap.hidden = !isGrid;
        if (isGrid) {
            // 网格模式下骨架必须写进网格容器，避免旧目录卡片在加载期间仍可点击
            tb.innerHTML = "";
            const bar = $("#dpGridBar");
            if (bar) bar.innerHTML = "";
            window.HubViews.renderGridSkeleton($("#dpGridBody"));
            return;
        }
        let html = "";
        for (let i = 0; i < 8; i++) {
            html += `<tr class="drv-skel">
                <td><span class="sk" style="width:14px"></span></td>
                <td><span class="sk" style="width:${46 + ((i * 17) % 36)}%"></span></td>
                <td class="num"><span class="sk" style="width:54px"></span></td>
                <td class="dp-col-type"><span class="sk" style="width:44px"></span></td>
                <td><span class="sk" style="width:86px"></span></td>
            </tr>`;
        }
        tb.innerHTML = html;
    }

    // ============================================================ 副栏树形展开与平面显示（与主栏结构完全同构）
    const EXP_MAX_DEPTH = 10;
    const EXP_INDENT = 18;

    function dualExpKeyOf(view) {
        const s = (view && view.src) || { kind: "115" };
        const prov = B.provKeyOf(s);
        const loc = s.kind === "gd"
            ? `${s.folderId || "root"}:${s.pageToken || ""}`
            : `${B.folderIdOfView(view)}:${view.page || 1}`;
        return `${prov}:${loc}${view && view.searchMode ? ":s:" + (view.searchQ || "") : ""}${dualIsFilterOn(view) ? ":f:" + dualFilterKey(view) : ""}`;
    }

    function ensureDualExpState(view) {
        if (!view) return;
        if (!(view.expanded instanceof Set)) view.expanded = new Set();
        if (!(view.expKids instanceof Map)) view.expKids = new Map();
        const k = dualExpKeyOf(view);
        if (view.expKey !== k) {
            if (view.expKey) {
                view.expanded = new Set();
                view.expKids = new Map();
                view.flatMode = false;
            }
            view.expKey = k;
        }
    }

    function dualAnnotateKids(parent, items) {
        const relNodes = [...((parent && Array.isArray(parent._relNodes)) ? parent._relNodes : []), { cid: parent.id, name: parent.name }];
        return (items || []).map((x) => Object.assign({}, x, {
            parent_id: x.parent_id || parent.id,
            _relNodes: relNodes,
        }));
    }

    function dualTreeRows(view) {
        if (!view) return [];
        ensureDualExpState(view);
        const kw = (!view.searchMode && view.localFilter) ? view.localFilter.trim().toLowerCase() : "";
        const rows = [];
        const onPath = new Set();
        const walk = (list, depth, out) => {
            let any = false;
            for (const it of list) {
                const open = !!(it.is_dir && view.expanded.has(it.id) && depth < EXP_MAX_DEPTH && !onPath.has(it.id));
                const sub = [];
                let subHit = false;
                if (open) {
                    onPath.add(it.id);
                    const ch = view.expKids.get(it.id);
                    if (!ch || (ch.loading && !(ch.items || []).length)) {
                        if (!kw) sub.push({ stub: "loading", depth: depth + 1, pid: it.id });
                    } else if (ch.error && !(ch.items || []).length) {
                        if (!kw) sub.push({ stub: "error", depth: depth + 1, pid: it.id, msg: ch.error });
                    } else {
                        const kids = ch.items || [];
                        subHit = walk(kids, depth + 1, sub);
                        if (!kw) {
                            if (!kids.length) sub.push({ stub: "empty", depth: depth + 1, pid: it.id });
                            else if (ch.hasMore) sub.push({ stub: "more", depth: depth + 1, pid: it.id, hasMore: true });
                            else if (Number(ch.count || 0) > kids.length) sub.push({ stub: "more", depth: depth + 1, pid: it.id, n: Number(ch.count) - kids.length });
                        }
                    }
                    onPath.delete(it.id);
                }
                const selfHit = dualMatchName(it.name, kw);
                if (selfHit || subHit) {
                    out.push({ it, depth, open });
                    for (const s of sub) out.push(s);
                    any = true;
                }
            }
            return any;
        };
        walk(view.items || [], 0, rows);
        return rows;
    }

    function dualFindItem(view, fid) {
        const s = String(fid || "");
        if (!view || !s) return null;
        const top = (view.items || []).find((x) => x.id === s);
        if (top) return top;
        if (view.expKids instanceof Map) {
            for (const v of view.expKids.values()) {
                if (v && Array.isArray(v.items)) {
                    const hit = v.items.find((x) => x.id === s);
                    if (hit) return hit;
                }
            }
        }
        return null;
    }

    async function fetchDualKidsRaw(view, pid, force) {
        const s = view.src || { kind: "115" };
        const ord = view.order || "file_name";
        const asc = view.asc !== false ? "1" : "0";
        if (s.kind === "mount") {
            const p = new URLSearchParams({ path: pid, offset: "0", limit: "200", o: ord, asc });
            const d = await H.api(`/api/mounts/${s.mountId}/list?${p.toString()}`);
            const items = d.items || [];
            return { items, count: Number(d.count || items.length), hasMore: false };
        }
        if (s.kind === "gd") {
            const gdOrd = ord === "file_size" ? "size" : (ord === "user_utime" ? "time" : "name");
            const p = new URLSearchParams({
                folder: pid, corpus: s.corpus || "my_drive", drive_id: s.sharedDriveId || "",
                limit: "200", order: gdOrd, asc,
            });
            if (force) p.set("refresh", "1");
            const d = await H.api(`/api/gd/${s.driveId}/list?${p.toString()}`);
            const items = d.items || [];
            return { items, count: Number(d.total || items.length), hasMore: !!d.next_page_token };
        }
        const base = s.kind === "p115" ? `/api/p115/${s.p115Id}` : "/api/drive";
        const p = new URLSearchParams({ cid: pid, offset: "0", limit: "200", o: ord, asc });
        if (force) p.set("force", "1");
        const d = await H.api(`${base}/list?${p.toString()}`);
        if (d.cooldown > 0) B.setCooldown(d.cooldown);
        const items = d.items || [];
        return { items, count: Number(d.count != null ? d.count : items.length), hasMore: items.length < Number(d.count || 0) };
    }

    async function loadDualKids(pid, { force = false, noRender = false } = {}) {
        const view = getDualView();
        if (!view) return false;
        ensureDualExpState(view);
        const parent = dualFindItem(view, pid);
        if (!parent || !parent.is_dir) return false;
        const seq = DS.expSeq;
        const expKeySnap = view.expKey;
        const prev = view.expKids.get(pid);
        view.expKids.set(pid, { items: (prev && prev.items) || [], count: (prev && prev.count) || 0, hasMore: false, loading: true, error: "", ts: (prev && prev.ts) || 0 });
        if (!noRender) renderDualTable();
        try {
            const res = await fetchDualKidsRaw(view, pid, force);
            if (seq !== DS.expSeq || view.expKey !== expKeySnap) return false;
            const ann = dualAnnotateKids(parent, res.items);
            view.expKids.set(pid, { items: ann, count: res.count, hasMore: !!res.hasMore, loading: false, error: "", ts: Date.now() });
            if (!noRender) {
                renderDualTable();
                recomputeAndApplyDiff();
            }
            return true;
        } catch (e) {
            if (seq !== DS.expSeq || view.expKey !== expKeySnap) return false;
            view.expKids.set(pid, { items: (prev && prev.items) || [], count: (prev && prev.count) || 0, hasMore: false, loading: false, error: (e && e.message) || "加载失败", ts: 0 });
            if (!noRender) renderDualTable();
            return false;
        }
    }

    function toggleDualExpand(fid) {
        const view = getDualView();
        if (!view) return;
        ensureDualExpState(view);
        const it = dualFindItem(view, fid);
        if (!it || !it.is_dir) return;
        if (view.expanded.has(fid)) {
            view.expanded.delete(fid);
            if (!view.expanded.size) view.flatMode = false;
        } else {
            view.expanded.add(fid);
            const ch = view.expKids.get(fid);
            if (!ch || ch.error || !ch.ts || (Date.now() - ch.ts) > 30000) {
                loadDualKids(fid);
            }
        }
        renderDualTable();
        recomputeAndApplyDiff();
    }

    function dualStubRowHtml(r) {
        const d = r.depth || 1;
        const st = `--d:${d};padding-left:${d * EXP_INDENT + 20}px`;
        let inner;
        if (r.stub === "loading") inner = `<span class="hint">加载中…</span>`;
        else if (r.stub === "error") inner = `<span style="color:var(--danger)">${esc(r.msg || "加载失败")}</span><button class="btn btn-ghost btn-xs" type="button" data-dpexpretry="${esc(r.pid)}">重试</button>`;
        else if (r.stub === "empty") inner = `<span class="hint">（空文件夹）</span>`;
        else inner = `<span class="hint">${r.hasMore ? "… 还有更多项未显示" : `… 还有 ${fmtNum(r.n || 0)} 项未显示`}</span><button class="btn btn-ghost btn-xs" type="button" data-dpexpenter="${esc(r.pid)}">进入查看全部</button>`;
        return `<tr class="drv-stub"><td class="dp-col-chk"></td><td colspan="5"><div class="drv-stub-cell" style="${st}">${inner}</div></td></tr>`;
    }

    function dualVisibleItems(view) {
        return dualTreeRows(view).filter((r) => r.it).map((r) => r.it);
    }

    function renderDualTable() {
        const tb = $("#dpTbody");
        const statEl = $("#dpHeadStat");
        const view = getDualView();
        if (!tb || !view) return;

        const tRows = dualTreeRows(view);
        const rows = tRows.filter((r) => r.it).map((r) => r.it);
        const chkAll = $("#dpChkAll");
        if (chkAll) {
            chkAll.checked = rows.length > 0 && view.selected instanceof Set && rows.every((it) => view.selected.has(it.id));
            chkAll.disabled = rows.length === 0;
        }
        if (statEl) {
            const dCnt = rows.filter((x) => x.is_dir).length;
            const fCnt = rows.length - dCnt;
            statEl.textContent = rows.length ? `${view.flatMode ? "已展开" : "本页"} ${dCnt} 个文件夹, ${fCnt} 个文件` : "";
        }

        const s = view.src || { kind: "115" };
        const is115Like = s.kind === "115" || s.kind === "p115";
        const diffMap = (DS.diff && DS.lastDiff && DS.lastDiff.dualMap) ? DS.lastDiff.dualMap : null;

        let emptyMsg = "";
        if (!rows.length) {
            if (DS.loading) emptyMsg = "加载中…";
            else if (DS.errMsg) emptyMsg = "加载失败：" + DS.errMsg;
            else if (dualIsFilterOn(view)) {
                const fm = view.filterMeta || {};
                const lbl = view.fileFilter.label || "";
                if (fm.scanning) emptyMsg = `正在扫描子目录…（已扫描 ${fmtNum((fm.scan && fm.scan.dirs) || 0)} 个文件夹）`;
                else if (view.localFilter) emptyMsg = `当前已加载的「${lbl}」结果中无匹配项`;
                else if (s.kind === "gd" && fm.source === "dir") emptyMsg = `当前文件夹中没有「${lbl}」文件`;
                else emptyMsg = `当前目录及子目录中没有「${lbl}」文件`;
            }
            else if (DS.searchAutoPending) emptyMsg = s.kind === "mount" ? "当前页无匹配项，正在自动搜索当前目录…" : (view.treeCached ? "当前页无匹配项，正在子树缓存内自动搜索…" : "当前页无匹配项，正在自动发起云端搜索…");
            else if (view.searchMode) emptyMsg = "未搜索到匹配的文件或文件夹";
            else emptyMsg = view.localFilter ? "当前页无匹配项" : "此目录为空";
        }

        const vmode = (window.HubViews && view.viewMode === "grid") ? "grid" : "list";
        const scrollOn = isDualScroll(view);
        const dpWrap = $("#dpTblWrap");
        const dpGridWrap = $("#dpGridWrap");
        if (dpWrap) dpWrap.classList.toggle("vm-grid", vmode === "grid");
        if (dpGridWrap) dpGridWrap.hidden = vmode !== "grid";

        const w = ensureDualWin(view);
        const dualTailSpec = () => {
            if (!scrollOn || !w) return null;
            if (w.state === "loading") return { key: "dtail:loading", html: `<div class="vs-tail-box"><span>${w.origin === "local" ? `正在本地加载（已载 ${fmtNum(view.items.length)} 项）…` : "正在加载更多…"}</span></div>` };
            if (w.state === "stale") return { key: "dtail:stale", html: `<div class="vs-tail-box"><span>${esc(w.err || "缓存已更新")}</span><button type="button" class="btn btn-ghost btn-xs" data-dpvstail="reload">重新加载</button></div>` };
            if (w.state === "cooldown") return { key: "dtail:cd", html: `<div class="vs-tail-box"><span>115 冷却中</span><button type="button" class="btn btn-ghost btn-xs" data-dpvstail="more">继续加载</button></div>` };
            if (w.state === "error") return { key: "dtail:err", html: `<div class="vs-tail-box"><span>加载失败</span><button type="button" class="btn btn-ghost btn-xs" data-dpvstail="more">重试</button></div>` };
            if (w.state === "paused" && w.hasMore) return { key: "dtail:paused", html: `<div class="vs-tail-box"><span>已加载 ${fmtNum(view.items.length)} 项</span><button type="button" class="btn btn-ghost btn-xs" data-dpvstail="more">继续加载</button></div>` };
            if (w.hasMore) return { key: "dtail:more", html: `<div class="vs-tail-box"><span>滚动加载更多</span><button type="button" class="btn btn-ghost btn-xs" data-dpvstail="more">加载更多</button></div>` };
            return null;
        };

        // 仅看差异模式：在虚拟行模型中过滤相同项，不依赖 CSS display:none 破坏虚拟高度
        const effRows = (DS.diff && DS.diffOnly && diffMap)
            ? tRows.filter((r) => {
                if (r.stub) return true;
                const df = diffMap.get(r.it.id);
                return !df || (df.cls !== "same" && df.cls !== "same-weak");
            })
            : tRows;

        if (vmode === "grid" && window.HubViews) {
            destroyDualVList();
            tb.innerHTML = "";
            window.HubViews.renderDriveGrid({
                wrapEl: dpGridWrap,
                scrollEl: dpWrap,
                barEl: $("#dpGridBar"),
                bodyEl: $("#dpGridBody"),
                tRows: effRows,
                emptyTxt: emptyMsg,
                selected: view.selected instanceof Set ? view.selected : new Set(),
                focusFid: "",
                getSelection: () => ({ selected: view.selected instanceof Set ? view.selected : new Set(), focusFid: "" }),
                size: view.gridSize || "md",
                isDualPane: true,
                is115Like,
                isGD: s.kind === "gd",
                isMount: s.kind === "mount",
                isMountRO: !!s.mountReadOnly,
                diffMap,
                sysFolderFn: (it) => (B.isSysRootFolder ? B.isSysRootFolder(it, view) : false),
                itemTypeLabel: B.itemTypeLabel,
                flatMode: !!view.flatMode,
                order: view.order || "file_name",
                asc: view.asc !== false,
                chkAllId: "dpGridChkAll",
                thumbFn: (it) => window.HubViews.thumbUrlOf(s, it),
                scrollMode: scrollOn,
                tailSpec: dualTailSpec(),
                onNearEnd: () => { if (isDualScroll(view) && w && w.hasMore) appendDualNextPage({ manual: false }); },
                onScrollTop: () => { syncDualFloatNav(); },
            });
            requestAnimationFrame(syncDualFloatNav);
            return;
        }

        // M9：进入副栏列表视图前先销毁副栏网格虚拟实例
        if (window.HubViews && window.HubViews.destroyGridVirtual) window.HubViews.destroyGridVirtual($("#dpGridBody"));

        const buildDualRowHtml = (r) => {
            if (r.stub) return dualStubRowHtml(r);
            const it = r.it;
            const depth = r.depth || 0;
            const sel = view.selected instanceof Set && view.selected.has(it.id);
            const isTop = is115Like && Number(it.is_top || 0) === 1;
            const starBtn = (is115Like && B.starBtnHtml) ? B.starBtnHtml(it, true, true) : "";
            const topTag = isTop ? '<span class="drv-tag top">↑</span>' : "";
            const df = diffMap ? diffMap.get(it.id) : null;
            const dfCls = df ? `dp-df-${df.cls}` : "";
            const dfBadge = df && df.badge ? `<span class="dp-df-tag ${df.cls}" title="${esc(df.tip || "")}">${esc(df.badge)}</span>` : "";
            let sizeHtml = "—";
            if (!it.is_dir) {
                sizeHtml = it.size > 0 ? esc(fmtBytes(it.size)) : "—";
            } else if (it.size_ready) {
                const pfx = it.size_partial ? "+" : "";
                sizeHtml = `<span class="drv-dir-sz">${esc(fmtBytes(it.size || 0))}${pfx}</span>`;
            }
            const expHtml = it.is_dir
                ? `<button type="button" class="drv-exp ${r.open ? "open" : ""}" data-dpexp="${esc(it.id)}" tabindex="-1" title="${r.open ? "收起" : "展开"}子项">${ic("chevron")}</button>`
                : `<span class="drv-exp sp"></span>`;
            return `<tr class="${sel ? "dp-sel" : ""} ${depth ? "drv-sub" : ""} ${dfCls}" data-dpfid="${esc(it.id)}" data-dpdepth="${depth}">
                <td class="dp-col-chk"><input type="checkbox" data-dpchk ${sel ? "checked" : ""}></td>
                <td class="dp-col-name">
                    <div class="dp-name-cell"${depth ? ` style="--d:${depth};padding-left:${depth * EXP_INDENT}px"` : ""}>
                        ${expHtml}${B.itemIcon(it, view)}
                        <span class="dp-name-txt ${it.is_dir ? "is-dir" : ""}" data-dpopen title="${esc(it.name)}">${esc(it.name)}</span>
                        ${starBtn}${topTag}${dfBadge}
                    </div>
                </td>
                <td class="dp-col-size num mono">${sizeHtml}</td>
                <td class="dp-col-type nowrap">${esc(B.itemTypeLabel(it))}</td>
                <td class="dp-col-time mono nowrap hint">${fmtShortTs(it.mtime)}</td>
                <td class="dp-col-act"><button class="drv-row-btn" type="button" data-dpmore title="操作菜单">${ic("more")}</button></td>
            </tr>`;
        };

        if (!rows.length && !effRows.length) {
            destroyDualVList();
            const cols = window.HubScroll ? window.HubScroll.visibleTableCols(tb, 5) : 5;
            // M7：GD 未建树首几页 0 匹配但仍有下一页 token 时，提供「继续加载下一页」按钮
            if (dualIsFilterOn(view) && w && w.hasMore && !(view.filterMeta && view.filterMeta.scanning) && !view.localFilter && !DS.loading && !DS.errMsg) {
                const lbl = esc(view.fileFilter.label || "");
                const loadingMore = w.state === "loading";
                tb.innerHTML = `<tr><td colspan="${cols}" class="empty" style="padding:36px 12px"><span>已检查的前几页中没有「${lbl}」文件，当前文件夹还有更多内容</span><button type="button" class="btn btn-primary btn-xs" data-dpvstail="more" style="margin-left:8px" ${loadingMore ? "disabled" : ""}>${loadingMore ? "加载中…" : "继续加载下一页"}</button></td></tr>`;
            } else {
                tb.innerHTML = `<tr><td colspan="${cols}" class="empty" style="padding:36px 12px">${esc(emptyMsg)}</td></tr>`;
            }
            return;
        }

        if (scrollOn && window.HubScroll && dpWrap) {
            if (DS.colResizer) DS.colResizer.autoFitName(rows);
            if (!DS.vlist) {
                DS.vlist = window.HubScroll.createVList({
                    scrollEl: dpWrap,
                    bodyEl: tb,
                    kind: "table",
                    cols: 6,
                    overscan: 10,
                    renderLine: (line) => {
                        if (line.type === "tail") {
                            const cols = window.HubScroll.visibleTableCols(tb, 5);
                            return `<tr class="vs-tail-tr"><td colspan="${cols}">${line.html}</td></tr>`;
                        }
                        return line.render(line.row);
                    },
                    onNearEnd: () => {
                        const v2 = getDualView();
                        if (v2 && isDualScroll(v2) && v2.win && v2.win.hasMore) appendDualNextPage({ manual: false });
                    },
                    onScrollTop: () => {
                        syncDualFloatNav();
                    },
                });
            }
            const h = window.HubScroll.ROW_H_LIST;
            const lines = [];
            for (let i = 0; i < effRows.length; i++) {
                const r = effRows[i];
                if (r.stub) lines.push({ key: `dstub:${r.pid}:${r.stub}:${i}`, h, type: "stub", row: r, render: buildDualRowHtml });
                else lines.push({ key: `ditem:${r.it.id}:${r.depth || 0}`, h, type: "item", row: r, render: buildDualRowHtml });
            }
            const tSpec = dualTailSpec();
            if (tSpec) lines.push({ key: tSpec.key, h, type: "tail", html: tSpec.html });
            DS.vlist.setLines(lines);
            requestAnimationFrame(syncDualFloatNav);
            return;
        }

        destroyDualVList();
        if (DS.colResizer) DS.colResizer.autoFitName(rows);
        tb.innerHTML = effRows.map(buildDualRowHtml).join("");
        requestAnimationFrame(syncDualFloatNav);
    }

    function dualLimitOf(view) {
        if (isDualScroll(view) && window.HubScroll) return window.HubScroll.LIVE_LIMIT;
        const n = Math.floor(Number(view && view.limit || 0));
        if (Number.isFinite(n) && n >= 1 && n <= 200) return n;
        const stLim = Math.floor(Number((B.state() && B.state().limit) || 100));
        return (Number.isFinite(stLim) && stLim >= 1 && stLim <= 200) ? stLim : 100;
    }

    function renderDualPager() {
        const pager = $("#dpPager");
        const pagesEl = $("#dpPages");
        const totEl = $("#dpTotalText");
        const tagEl = $("#dpCacheTag");
        const dpPs = $("#dpPageSize");
        const view = getDualView();
        if (!pagesEl || !view) return;
        const scrollOn = isDualScroll(view);
        if (pager) pager.classList.toggle("is-scroll", scrollOn);
        const pref = window.HubScroll ? window.HubScroll.getScrollPref() : "page";
        $$("#dpScrollSeg button[data-smode]").forEach((b) => { b.classList.toggle("on", b.dataset.smode === pref); });

        if (tagEl) {
            if (DS.loading) tagEl.textContent = "加载中…";
            else if (view.sqliteIndex) tagEl.textContent = "Emby 索引";
            else if (view.treeCached) tagEl.textContent = "子树缓存";
            else if (view.fromCache) tagEl.textContent = "缓存";
            else tagEl.textContent = "";
        }

        if (scrollOn) {
            const stEl = $("#dpScrollStatus");
            if (stEl) {
                const w = ensureDualWin(view);
                const loaded = (view.items || []).length;
                const tot = Math.max(loaded, Number(view.total || 0));
                const txt = (!w || (!w.hasMore && w.state !== "stale"))
                    ? `共 <b>${fmtNum(loaded)}</b> 项`
                    : `已加载 <b>${fmtNum(loaded)}</b>${tot > loaded ? ` / <b>${fmtNum(tot)}</b>` : ""} 项`;
                let hint = "";
                if (w && w.state === "loading") hint = `<span class="vs-st-hint">· 加载中…</span>`;
                else if (w && w.state === "stale") hint = `<button type="button" class="vs-st-btn" data-dpvstail="reload">重新加载</button>`;
                else if (w && w.state === "error") hint = `<button type="button" class="vs-st-btn" data-dpvstail="more">重试</button>`;
                else if (w && w.state === "paused" && w.hasMore) hint = `<button type="button" class="vs-st-btn" data-dpvstail="more">继续加载</button>`;
                else if (w && w.hasMore && w.origin === "live") hint = `<span class="vs-st-hint">，滚动加载更多</span>`;
                stEl.innerHTML = `<span>${txt}</span>${hint}`;
            }
            return;
        }

        const lim = dualLimitOf(view);
        if (dpPs && H.syncPageSizeSelect) H.syncPageSizeSelect(dpPs, lim, (n) => `每页 ${n} 条`);
        else if (dpPs) dpPs.value = String(lim);
        const s = view.src || { kind: "115" };

        if (s.kind === "gd") {
            const pNum = (s.tokenStack ? s.tokenStack.length : 0) + 1;
            const hasPrev = !!(s.tokenStack && s.tokenStack.length > 0);
            const hasNext = !!s.nextPageToken;
            pagesEl.innerHTML = `
                <button class="lk-pg-btn nav" type="button" data-dpgd="prev" ${hasPrev ? "" : "disabled"}>上一页</button>
                <button class="lk-pg-btn on" type="button" disabled>${pNum}</button>
                <button class="lk-pg-btn nav" type="button" data-dpgd="next" ${hasNext ? "" : "disabled"}>下一页</button>`;
            if (totEl) totEl.textContent = view.treeCached ? `共 ${fmtNum(view.total)} 项` : `本页 ${fmtNum(view.items.length)} 项`;
        } else {
            const tp = Math.max(1, Math.ceil(Number(view.total || 0) / lim));
            renderPager(pagesEl, view.page || 1, tp, "data-dpg", "dpGoInp", { disabled: DS.loading });
            if (totEl) totEl.textContent = `共 ${fmtNum(view.total || 0)} 项`;
        }
    }

    function renderDualAll() {
        const st = B.state();
        if (DS.lastBoundDualId && DS.lastBoundDualId !== st.dualTabId) {
            cancelDualSearchAutoTimer();
            DS.searchAutoTriggered = false;
            DS.searchBaseSnap = null;
            DS.mountServerFiltered = false;
        }
        DS.lastActiveTabId = st.activeTabId;
        DS.lastBoundDualId = st.dualTabId;
        const view = getDualView();
        if (!view) return;
        const sInp = $("#dpSearchInp");
        const sClr = $("#dpSearchClr");
        const dispQ = view.searchMode ? (view.searchQ || "") : (view.localFilter || "");
        if (sInp) {
            const sk = (view.src && view.src.kind) || "115";
            sInp.placeholder = sk === "mount" ? "搜索当前目录…" : (sk === "gd" ? "过滤当前页…" : "过滤当前页 · 无结果自动云搜…");
            if (!sInp.matches(":focus") && sInp.value !== dispQ) sInp.value = dispQ;
        }
        if (sClr) sClr.style.display = (sInp ? sInp.value : dispQ) ? "" : "none";
        renderDualCrumb();
        renderDualFilterUi(view);
        renderDualSortIcons();
        renderDualBanner();
        renderDualTable();
        renderDualPager();
    }

    // ============================================================ 副栏被动导航
    function dualEnterDir(it, { fromNavLock = false } = {}) {
        const view = getDualView();
        if (!view || !it || !it.is_dir) return;
        if (view.starMode) {
            view.starMode = false;
            view.starMeta = null;
            if (view.order === "star_time") { view.order = "file_name"; view.asc = true; }
        }
        const prevDepth = (view.path || []).length;
        const s = view.src || { kind: "115" };
        if (s.kind === "gd") {
            s.folderId = String(it.id);
            s.corpus = s.corpus === "shared_drive" ? "shared_drive" : "folder";
            s.pageToken = "";
            s.tokenStack = [];
            s.nextPageToken = "";
        } else if (s.kind === "p115") {
            s.p115Cid = String(it.id);
            view.cid = s.p115Cid;
            view.page = 1;
        } else if (s.kind === "mount") {
            s.mountPath = String(it.id);
            view.page = 1;
        } else {
            view.cid = String(it.id);
            view.page = 1;
        }
        const relNodes = Array.isArray(it._relNodes) ? it._relNodes.map((n) => ({ cid: String(n.cid), name: String(n.name || n.cid) })) : [];
        view.path = [...(view.path || []), ...relNodes, { cid: String(it.id), name: String(it.name || it.id) }];
        view.localFilter = "";
        view.searchMode = false;
        view.searchQ = "";
        clearDualFilterState(view);
        cancelDualSearchAutoTimer();
        DS.searchAutoTriggered = false;
        DS.searchBaseSnap = null;
        DS.mountServerFiltered = false;
        view.selected = new Set();
        view.expanded = new Set();
        view.expKids = new Map();
        view.expKey = "";
        view.flatMode = false;
        DS.expSeq++;
        view.scrollTop = 0;
        const wrap = $("#dpTblWrap");
        if (wrap) wrap.scrollTop = 0;
        fetchDualPage({ force: false });

        if (!fromNavLock && DS.navLock && !DS.navReentry) {
            syncMainFromDualEnter(String(it.name || ""), prevDepth);
        }
    }

    function dualNavigateCrumb(cid, { fromNavLock = false } = {}) {
        const view = getDualView();
        if (!view) return;
        const s = view.src || { kind: "115" };
        const prevLen = (view.path || []).length;
        const targetCid = String(cid || "");
        const rootId = s.kind === "gd" ? "root" : (s.kind === "mount" ? "" : "0");
        let newPath = [];
        if (targetCid !== rootId) {
            const idx = (view.path || []).findIndex((n) => String(n.cid) === targetCid);
            newPath = idx >= 0 ? view.path.slice(0, idx + 1) : [{ cid: targetCid, name: targetCid }];
        }
        const deltaBack = prevLen - newPath.length;
        if (s.kind === "gd") {
            s.folderId = targetCid || "root";
            if (s.folderId === "root") { s.corpus = "my_drive"; s.sharedDriveId = ""; }
            s.pageToken = "";
            s.tokenStack = [];
            s.nextPageToken = "";
        } else if (s.kind === "p115") {
            s.p115Cid = targetCid || "0";
            view.cid = s.p115Cid;
            view.page = 1;
        } else if (s.kind === "mount") {
            s.mountPath = targetCid;
            view.page = 1;
        } else {
            view.cid = targetCid || "0";
            view.page = 1;
        }
        view.path = newPath;
        view.localFilter = "";
        view.searchMode = false;
        view.searchQ = "";
        clearDualFilterState(view);
        cancelDualSearchAutoTimer();
        DS.searchAutoTriggered = false;
        DS.searchBaseSnap = null;
        DS.mountServerFiltered = false;
        view.selected = new Set();
        view.scrollTop = 0;
        const wrap = $("#dpTblWrap");
        if (wrap) wrap.scrollTop = 0;
        fetchDualPage({ force: false });

        if (!fromNavLock && DS.navLock && !DS.navReentry && deltaBack > 0) {
            syncMainFromDualUp(deltaBack, newPath.length);
        }
    }

    function dualGoUp(steps, { fromNavLock = false } = {}) {
        const view = getDualView();
        if (!view) return;
        const p = view.path || [];
        if (!p.length) return;
        const k = Math.max(1, Math.min(p.length, Number(steps || 1)));
        const s = view.src || { kind: "115" };
        const rootId = s.kind === "gd" ? "root" : (s.kind === "mount" ? "" : "0");
        const targetIdx = p.length - 1 - k;
        const targetCid = targetIdx >= 0 ? String(p[targetIdx].cid) : rootId;
        dualNavigateCrumb(targetCid, { fromNavLock });
    }

    // ============================================================ 零闪烁角色互换激活
    function activateDual(replayFn) {
        if (!isDualEffective()) return;
        const st = B.state();
        const dualId = st.dualTabId;
        if (!dualId || dualId === st.activeTabId) return;

        // 保存副栏当前滚动位置
        const dualView = B.getTabView(dualId);
        const dpWrap = $("#dpTblWrap");
        if (dualView && dpWrap) dualView.scrollTop = dpWrap.scrollTop;

        // 1. 翻转物理槽位，保证屏幕上两栏内容原地不动、仅焦点高亮换边
        DS.activating = true;
        try {
            DS.mainSlot = DS.mainSlot === "a" ? "b" : "a";
            const panes = $("#drvPanes");
            if (panes) panes.classList.toggle("main-b", DS.mainSlot === "b");

            // 2. 同步切换主栏到原副栏标签（切走时自动关闭原面板详情，不把对侧详情带过来）
            B.activate(dualId, { keepSel: true, silent: true });

            // 3. 清空失活原面板的勾选态（避免两栏同时亮着勾选框造成误操作困惑），同步渲染副栏并恢复滚动位置
            const newSt = B.state();
            DS.lastActiveTabId = newSt.activeTabId;
            DS.lastBoundDualId = newSt.dualTabId;
            const newDualView = getDualView();
            if (newDualView) {
                newDualView.selected = new Set();
                newDualView.focusFid = "";
                newDualView.lastAnchorFid = "";
            }
            renderPaneTabStrips();
            renderDualAll();
            if (dpWrap && newDualView) {
                dpWrap.scrollTop = Number(newDualView.scrollTop || 0);
                if (DS.vlist) DS.vlist.refresh();
                requestAnimationFrame(syncDualFloatNav);
                if (isDualScroll(newDualView) && newDualView.win && newDualView.win.origin === "local" && newDualView.win.hasMore && !newDualView.win.filling) {
                    startDualLocalFill(newSt.dualTabId);
                }
            }

            // 4. 更新状态与差异标记
            savePref();
            updateLayoutControls();
            recomputeAndApplyDiff();
            syncMainNavBaseline();
        } finally {
            DS.activating = false;
        }

        // 5. 同帧重放用户点击或右键事件到新主栏
        if (typeof replayFn === "function") {
            try { replayFn(); } catch (_) {}
        }
    }

    // ============================================================ 实时目录差异对比引擎
    function normKey(name) {
        const s = String(name || "").normalize("NFC");
        return DS.ignoreCase ? s.toLowerCase() : s;
    }

    function isViewComplete(view, limit) {
        if (!view) return false;
        if (dualIsVirtual(view) || view.localFilter) return false;
        if (isDualScroll(view)) {
            if (!view.win || !view.win.initialized) return false;
            if (view.win.hasMore) return false;
            if (view.win.state === "stale" || view.win.state === "error" || view.win.state === "cooldown") return false;
            return true;
        }
        const s = view.src || { kind: "115" };
        if (s.kind === "gd") {
            return !s.pageToken && !s.nextPageToken && !(s.tokenStack && s.tokenStack.length);
        }
        return (Number(view.page || 1) === 1) && (Array.isArray(view.items) && view.items.length >= Number(view.total || 0));
    }

    function comparePair(a, b) {
        if (!!a.is_dir !== !!b.is_dir) {
            return { cls: "chg", badge: "类型异", tip: "一侧为文件夹，另一侧为文件" };
        }
        if (a.is_dir) {
            if (a.size_ready && b.size_ready && Number(a.size || 0) !== Number(b.size || 0)) {
                return { cls: "chg", badge: "大小异", tip: `总大小不同（本侧 ${fmtBytes(a.size || 0)} vs 对侧 ${fmtBytes(b.size || 0)}）` };
            }
            return { cls: "same", badge: "", tip: "两侧均存在同名文件夹" };
        }
        const sa = String(a.sha1 || "").trim().toUpperCase();
        const sb = String(b.sha1 || "").trim().toUpperCase();
        if (sa && sb) {
            if (sa === sb) return { cls: "same", badge: "", tip: "SHA-1 完全一致" };
            return { cls: "chg", badge: "内容异", tip: "同名但 SHA-1 不同" };
        }
        if (Number(a.size || 0) !== Number(b.size || 0)) {
            return { cls: "chg", badge: "大小异", tip: `同名但大小不同（${fmtBytes(a.size || 0)} vs ${fmtBytes(b.size || 0)}）` };
        }
        return { cls: "same-weak", badge: "名同", tip: "名称与大小一致，但缺少 SHA-1 未校验内容" };
    }

    function clearMainDiffMarkers() {
        const tb = $("#drvTbody");
        if (tb) {
            tb.querySelectorAll("tr").forEach((tr) => {
                tr.classList.remove("dp-df-only", "dp-df-chg", "dp-df-same", "dp-df-same-weak", "dp-df-maybe");
                tr.querySelectorAll(".dp-df-tag").forEach((el) => el.remove());
            });
        }
        const gb = $("#drvGridBody");
        if (gb) {
            gb.querySelectorAll(".vg-card").forEach((card) => {
                card.classList.remove("dp-df-only", "dp-df-chg", "dp-df-same", "dp-df-same-weak", "dp-df-maybe");
                card.querySelectorAll(".dp-df-tag").forEach((el) => el.remove());
            });
        }
    }

    function diffItemKey(it) {
        const rel = Array.isArray(it._relNodes) && it._relNodes.length
            ? `${it._relNodes.map((n) => n.name).join("/")}/${it.name}`
            : it.name;
        return normKey(rel);
    }

    function applyMainDiffMarkers(mainMap, includeNested) {
        clearMainDiffMarkers();
        if (!mainMap) return;
        const tb = $("#drvTbody");
        if (tb) {
            const sel = includeNested ? 'tr[data-fid]' : 'tr[data-fid][data-depth="0"]';
            tb.querySelectorAll(sel).forEach((tr) => {
                const fid = tr.dataset.fid;
                const info = mainMap.get(fid);
                if (!info) return;
                tr.classList.add(`dp-df-${info.cls}`);
                if (info.badge) {
                    const cell = tr.querySelector(".drv-name-cell");
                    if (cell) {
                        const sp = document.createElement("span");
                        sp.className = `dp-df-tag ${info.cls}`;
                        sp.textContent = info.badge;
                        if (info.tip) sp.title = info.tip;
                        cell.appendChild(sp);
                    }
                }
            });
        }
        const gb = $("#drvGridBody");
        if (gb) {
            gb.querySelectorAll(".vg-card[data-fid]").forEach((card) => {
                const info = mainMap.get(card.dataset.fid);
                if (!info) return;
                card.classList.add(`dp-df-${info.cls}`);
                if (info.badge) {
                    let bBox = card.querySelector(".vg-badges");
                    if (!bBox) {
                        bBox = document.createElement("div");
                        bBox.className = "vg-badges";
                        card.appendChild(bBox);
                    }
                    const sp = document.createElement("span");
                    sp.className = `dp-df-tag ${info.cls}`;
                    sp.textContent = info.badge;
                    if (info.tip) sp.title = info.tip;
                    bBox.appendChild(sp);
                }
            });
        }
    }

    function scopeDesc(view, lim, complete) {
        const s = (view && view.src) || { kind: "115" };
        const n = (view && view.items) ? view.items.length : 0;
        const tot = Number((view && view.total) || n);
        if (complete) return `全部 ${fmtNum(n)} 项`;
        if (isDualScroll(view)) {
            return tot > n ? `已加载 ${fmtNum(n)} / ${fmtNum(tot)}` : `已加载 ${fmtNum(n)} 项`;
        }
        if (s.kind === "gd") {
            const pNum = (s.tokenStack ? s.tokenStack.length : 0) + 1;
            return `第 ${pNum} 页（已载 ${fmtNum(n)}）`;
        }
        const tp = Math.max(1, Math.ceil(tot / lim));
        return `第 ${view.page || 1}/${tp} 页（${fmtNum(n)}/${fmtNum(tot)}）`;
    }

    function recomputeAndApplyDiff() {
        // S1：重入防线，杜绝与 hubdrive:rows 事件互相触发导致栈溢出
        if (DS.diffRunning) return;
        DS.diffRunning = true;
        try {
            _recomputeAndApplyDiffInner();
        } finally {
            DS.diffRunning = false;
        }
    }

    function _recomputeAndApplyDiffInner() {
        const dbar = $("#dpDiffBar");
        if (!isDualEffective() || !DS.diff) {
            DS.lastDiff = null;
            if (B.setMainDiffMap) B.setMainDiffMap(null, false);
            clearMainDiffMarkers();
            if (dbar) dbar.hidden = true;
            const sh = $("#drvShell");
            if (sh) sh.classList.remove("dp-diff-only");
            if (isDualEffective()) renderDualTable();
            return;
        }

        const st = B.state();
        const dualView = getDualView();
        if (!dualView) return;

        if (dbar) dbar.hidden = false;
        const sh = $("#drvShell");
        if (sh) sh.classList.toggle("dp-diff-only", DS.diffOnly);

        if ((B.isVirtualList && B.isVirtualList(st)) || dualIsVirtual(dualView)) {
            DS.lastDiff = null;
            clearMainDiffMarkers();
            renderDualTable();
            if (dbar) {
                dbar.innerHTML = `<div class="dp-diff-stats"><span class="dp-diff-scope warn">当前处于搜索或文件筛选模式，目录对比已自动暂停</span></div>
                    <div class="dp-diff-acts"><button class="btn btn-ghost btn-xs" type="button" data-dpdiff="close">关闭对比</button></div>`;
            }
            return;
        }

        const mainLim = st.limit || 100;
        const dualLim = dualLimitOf(dualView);
        const anyFlat = !!(st.flatMode || dualView.flatMode || (dualView.expanded && dualView.expanded.size > 0));
        const mainItems = anyFlat ? B.visibleItems() : (st.items || []);
        const dualItems = anyFlat ? dualVisibleItems(dualView) : (dualView.items || []);
        const mainComplete = isViewComplete(st, mainLim);
        const dualComplete = isViewComplete(dualView, dualLim);

        const dualIdx = new Map();
        for (const it of dualItems) {
            const k = anyFlat ? diffItemKey(it) : normKey(it.name);
            if (!dualIdx.has(k)) dualIdx.set(k, it);
        }
        const mainIdx = new Map();
        for (const it of mainItems) {
            const k = anyFlat ? diffItemKey(it) : normKey(it.name);
            if (!mainIdx.has(k)) mainIdx.set(k, it);
        }

        const mainMap = new Map();
        const dualMap = new Map();
        const mainOnlyIds = [];
        const mainChgIds = [];
        let mOnly = 0, dOnly = 0, chg = 0, same = 0, maybe = 0;

        for (const it of mainItems) {
            const peer = dualIdx.get(anyFlat ? diffItemKey(it) : normKey(it.name));
            if (!peer) {
                if (dualComplete) {
                    mainMap.set(it.id, { cls: "only", badge: "独有", tip: "仅本栏存在，对侧完整目录无此项" });
                    mOnly++;
                    mainOnlyIds.push(it.id);
                } else {
                    mainMap.set(it.id, { cls: "maybe", badge: "未定", tip: "对侧当前已加载项中未找到，可能存在于对侧未加载页" });
                    maybe++;
                    mainOnlyIds.push(it.id);
                }
            } else {
                const res = comparePair(it, peer);
                mainMap.set(it.id, res);
                if (res.cls === "chg") { chg++; mainChgIds.push(it.id); }
                else same++;
            }
        }
        for (const it of dualItems) {
            const peer = mainIdx.get(anyFlat ? diffItemKey(it) : normKey(it.name));
            if (!peer) {
                if (mainComplete) {
                    dualMap.set(it.id, { cls: "only", badge: "独有", tip: "仅对侧存在，活动栏完整目录无此项" });
                    dOnly++;
                } else {
                    dualMap.set(it.id, { cls: "maybe", badge: "未定", tip: "活动栏当前已加载项中未找到，可能存在于未加载页" });
                    maybe++;
                }
            } else {
                dualMap.set(it.id, comparePair(it, peer));
            }
        }

        DS.lastDiff = { mainMap, dualMap, mainOnlyIds, mainChgIds };
        if (B.setMainDiffMap) B.setMainDiffMap(mainMap, anyFlat);
        if (!B.isScrollMode || !B.isScrollMode()) applyMainDiffMarkers(mainMap, anyFlat);
        renderDualTable();

        const isV = DS.eff === "v";
        const slotAName = isV ? "左" : "上";
        const slotBName = isV ? "右" : "下";
        const aOnly = DS.mainSlot === "a" ? mOnly : dOnly;
        const bOnly = DS.mainSlot === "a" ? dOnly : mOnly;
        // 修复 B1：使用各自正确的 mainLim / dualLim（而非未定义的 lim）
        const aScope = DS.mainSlot === "a" ? scopeDesc(st, mainLim, mainComplete) : scopeDesc(dualView, dualLim, dualComplete);
        const bScope = DS.mainSlot === "a" ? scopeDesc(dualView, dualLim, dualComplete) : scopeDesc(st, mainLim, mainComplete);
        const partialWarn = (!mainComplete || !dualComplete)
            ? ` <span class="dp-diff-scope warn">· 未完整加载，「未定」项可能位于其他页</span>`
            : "";

        if (dbar) {
            dbar.innerHTML = `
                <div class="dp-diff-stats">
                    <span class="dp-diff-pill only">${slotAName}独有 ${aOnly}</span>
                    <span class="dp-diff-pill only">${slotBName}独有 ${bOnly}</span>
                    <span class="dp-diff-pill chg">差异 ${chg}</span>
                    <span class="dp-diff-pill same">相同 ${same}</span>
                    ${maybe > 0 ? `<span class="dp-diff-pill maybe">未定 ${maybe}</span>` : ""}
                    <span class="dp-diff-scope">｜ ${slotAName} ${esc(aScope)} · ${slotBName} ${esc(bScope)}</span>${partialWarn}
                </div>
                <div class="dp-diff-acts">
                    <button class="btn btn-ghost btn-xs ${DS.diffOnly ? "on" : ""}" type="button" data-dpdiff="only" title="副栏隐藏相同项，主栏淡化相同项（防止 Ctrl+A 误选）">仅看差异</button>
                    <button class="btn btn-ghost btn-xs ${DS.ignoreCase ? "on" : ""}" type="button" data-dpdiff="case" title="比对文件名时忽略大小写">忽略大小写</button>
                    <button class="btn btn-ghost btn-xs" type="button" data-dpdiff="sel_only" ${mainOnlyIds.length ? "" : "disabled"} title="在当前活动栏勾选独有/未定项">选活动栏独有(${mainOnlyIds.length})</button>
                    <button class="btn btn-ghost btn-xs" type="button" data-dpdiff="sel_chg" ${mainChgIds.length ? "" : "disabled"} title="在当前活动栏勾选内容/大小差异项">选差异(${mainChgIds.length})</button>
                </div>`;
        }
    }

    // ============================================================ 双向导航锁
    function syncMainNavBaseline() {
        const st = B.state();
        DS.lastMainNav = {
            tabId: st.activeTabId,
            prov: B.provKeyOf(st.src),
            cid: B.folderIdOfView(st),
            path: (st.path || []).map((n) => ({ cid: String(n.cid), name: String(n.name || "") })),
        };
    }

    function pauseNavLock(name, anchorDepth) {
        DS.navPaused = true;
        DS.navAnchorDepth = anchorDepth;
        updateLayoutControls();
        toast(`对侧当前页未找到「${name}」，导航锁已暂停，返回对应层级后自动恢复`, "info");
    }

    function resumeNavLock() {
        DS.navPaused = false;
        DS.navAnchorDepth = -1;
        updateLayoutControls();
        toast("目录层级已对齐，导航锁自动恢复", "ok");
    }

    function handleMainNavChange() {
        const st = B.state();
        const cur = {
            tabId: st.activeTabId,
            prov: B.provKeyOf(st.src),
            cid: B.folderIdOfView(st),
            path: (st.path || []).map((n) => ({ cid: String(n.cid), name: String(n.name || "") })),
        };
        const prev = DS.lastMainNav;
        DS.lastMainNav = cur;

        if (!isDualEffective() || !DS.navLock || DS.navReentry || !prev) return;
        // 切换标签或切换存储源不属于目录导航
        if (cur.tabId !== prev.tabId || cur.prov !== prev.prov || cur.cid === prev.cid) return;

        const dualView = getDualView();
        if (!dualView) return;
        if (st.cooldownUntil > Date.now() && (dualView.src.kind === "115" || dualView.src.kind === "p115")) return;

        // 情形 1：向下进入一层子目录
        const isChildStep = cur.path.length === prev.path.length + 1
            && prev.path.every((n, i) => cur.path[i] && cur.path[i].cid === n.cid);
        if (isChildStep) {
            if (DS.navPaused || DS.loading) return;
            const childName = cur.path[cur.path.length - 1].name;
            const k = normKey(childName);
            const match = (dualView.items || []).find((x) => x.is_dir && normKey(x.name) === k);
            if (!match) {
                pauseNavLock(childName, prev.path.length);
                return;
            }
            DS.navReentry = true;
            try { dualEnterDir(match, { fromNavLock: true }); }
            finally { setTimeout(() => { DS.navReentry = false; }, 120); }
            return;
        }

        // 情形 2：向上返回 k 级
        const isUpStep = cur.path.length < prev.path.length
            && cur.path.every((n, i) => prev.path[i] && prev.path[i].cid === n.cid);
        if (isUpStep) {
            if (DS.navPaused) {
                if (cur.path.length <= DS.navAnchorDepth) {
                    const extraBack = DS.navAnchorDepth - cur.path.length;
                    resumeNavLock();
                    if (extraBack > 0) {
                        DS.navReentry = true;
                        try { dualGoUp(extraBack, { fromNavLock: true }); }
                        finally { setTimeout(() => { DS.navReentry = false; }, 120); }
                    }
                }
                return;
            }
            const k = prev.path.length - cur.path.length;
            if ((dualView.path || []).length >= k) {
                DS.navReentry = true;
                try { dualGoUp(k, { fromNavLock: true }); }
                finally { setTimeout(() => { DS.navReentry = false; }, 120); }
            }
            return;
        }

        // 任意跨级跳转：暂停导航锁，避免错位
        if (!DS.navPaused) {
            DS.navPaused = true;
            DS.navAnchorDepth = -1;
            updateLayoutControls();
        }
    }

    function syncMainFromDualEnter(childName, prevDualDepth) {
        const st = B.state();
        if (DS.navPaused) return;
        const k = normKey(childName);
        const match = (st.items || []).find((x) => x.is_dir && normKey(x.name) === k);
        if (!match) {
            pauseNavLock(childName, prevDualDepth);
            return;
        }
        DS.navReentry = true;
        try { B.enterDir(match.id); }
        finally { setTimeout(() => { DS.navReentry = false; syncMainNavBaseline(); }, 180); }
    }

    function syncMainFromDualUp(deltaBack, newDualDepth) {
        if (DS.navPaused) {
            if (DS.navAnchorDepth >= 0 && newDualDepth <= DS.navAnchorDepth) {
                const extra = DS.navAnchorDepth - newDualDepth;
                resumeNavLock();
                if (extra <= 0) return;
                deltaBack = extra;
            } else {
                return;
            }
        }
        const st = B.state();
        const p = st.path || [];
        if (p.length < deltaBack) return;
        const s = st.src || { kind: "115" };
        const rootId = s.kind === "gd" ? "root" : (s.kind === "mount" ? "" : "0");
        const targetIdx = p.length - 1 - deltaBack;
        const targetCid = targetIdx >= 0 ? String(p[targetIdx].cid) : rootId;
        DS.navReentry = true;
        try { B.enterDir(targetCid); }
        finally { setTimeout(() => { DS.navReentry = false; syncMainNavBaseline(); }, 180); }
    }

    // ============================================================ 跨栏操作（复制 / 移动 / GD 秒传 / 对侧打开）
    function canXfer(mode, ctx) {
        if (!isDualEffective()) return { ok: false, reason: "仅双栏模式可用" };
        const dualView = getDualView();
        if (!dualView) return { ok: false, reason: "对侧栏未就绪" };
        if (dualIsVirtual(dualView)) return { ok: false, reason: "对侧栏处于搜索或文件筛选结果，无法作为目标目录" };
        if (!ctx || !ctx.n) return { ok: false, reason: "请先在活动栏勾选或聚焦项目" };
        if (ctx.cooldown) return { ok: false, reason: "115 接口冷却中，请稍候" };

        const st = B.state();
        const srcKind = (st.src && st.src.kind) || "115";
        const dstKind = (dualView.src && dualView.src.kind) || "115";
        const srcProv = B.provKeyOf(st.src);
        const dstProv = B.provKeyOf(dualView.src);
        const srcCid = B.folderIdOfView(st);
        const dstCid = B.folderIdOfView(dualView);

        if (mode === "rapid") {
            if (srcKind !== "gd" || dstKind !== "115") {
                return { ok: false, reason: "仅支持从 Google Drive 秒传到 115 主账号" };
            }
            return { ok: true, dstCid, dstProv };
        }

        if (srcProv !== dstProv) {
            if (dstKind === "mount" && dualView.src && dualView.src.mountReadOnly) {
                return { ok: false, reason: "对侧挂载存储为只读模式，不可写入" };
            }
            if (mode === "move") {
                if (srcKind === "gd") return { ok: false, reason: "Google Drive 源暂不支持跨存储移动，请改用「复制到对侧目录」" };
                if (ctx.prov === "mount_ro") return { ok: false, reason: "当前挂载存储为只读模式，不可移动，请改用复制" };
                if (ctx.anyLocked) return { ok: false, reason: "所选项包含受保护的 Emby 映射根目录，不可移动" };
            }
            return { ok: true, dstCid, dstProv, dstSrc: dualView.src, cross: true };
        }
        if (srcKind === "gd") {
            if (mode === "move") return { ok: false, reason: "Google Drive 为只读源，不可移动" };
            return { ok: true, dstCid, dstProv, dstSrc: dualView.src, cross: true };
        }
        if (srcKind === "mount") {
            if (ctx.prov === "mount_ro" && mode === "move") return { ok: false, reason: "当前挂载存储为只读模式" };
            if (dualView.src && dualView.src.mountReadOnly) return { ok: false, reason: "对侧挂载存储为只读模式" };
        }
        if (mode === "copy" && (srcKind === "115" || srcKind === "p115") && !ctx.openReady) {
            return { ok: false, reason: "同账号 115 复制依赖 OpenAPI 授权，请先在账号设置中授权" };
        }
        if (mode === "move" && ctx.anyLocked) {
            return { ok: false, reason: "所选项包含受保护的 Emby 映射根目录，不可移动" };
        }
        if (srcCid === dstCid) {
            return { ok: false, reason: "两栏当前位于同一目录" };
        }

        // 防御：禁止复制或移动到选中文件夹自身或其任意子目录
        const dstAncSet = new Set((dualView.path || []).map((n) => String(n.cid)));
        dstAncSet.add(dstCid);
        for (const it of (ctx.dirs || [])) {
            if (srcKind === "mount") {
                const p = String(it.id || "");
                if (p && (dstCid === p || dstCid.startsWith(p + "/"))) {
                    return { ok: false, reason: `不能将「${it.name}」${mode === "copy" ? "复制" : "移动"}到自身或其子目录` };
                }
            } else if (dstAncSet.has(String(it.id))) {
                return { ok: false, reason: `不能将「${it.name}」${mode === "copy" ? "复制" : "移动"}到自身或其子目录` };
            }
        }
        return { ok: true, dstCid, dstProv, dstSrc: dualView.src, cross: srcKind === "mount" && mode === "copy" };
    }

    function runXfer(mode, ctx) {
        const chk = canXfer(mode, ctx);
        if (!chk.ok) {
            toast(chk.reason, "info");
            return;
        }
        const items = ctx.items || [];
        if (mode === "rapid") {
            B.openRapidModal(items, { dstCid: chk.dstCid });
            return;
        }
        if (!chk.cross && typeof B.directSameStorageOp === "function") {
            const dv = getDualView();
            B.directSameStorageOp(mode, items.map((x) => x.id), chk.dstCid, dv ? dv.scope : null, dv ? dv.path : []);
            return;
        }
        if (chk.cross && typeof B.directCrossStorageOp === "function") {
            const dt = getDualTarget();
            if (dt) {
                B.directCrossStorageOp(mode, items.map((x) => x.id), dt);
                return;
            }
        }
        B.openMoveModal(items.map((x) => x.id), mode, { dstCid: chk.dstCid, dstSrc: chk.dstSrc });
    }

    function openFolderInDual(it) {
        if (!it || !it.is_dir) return;
        const spec = B.newTabSpecFor(it);
        if (!spec) return;
        const st = B.state();
        if (!isDualPref()) DS.layout = "v";
        const v = B.cloneView();
        v.src = B.cloneSrc(spec.kind === "p115"
            ? { kind: "p115", p115Id: spec.p115Id, p115Cid: spec.p115Cid }
            : (spec.kind === "mount"
                ? { kind: "mount", mountId: spec.mountId, mountKind: spec.mountKind, mountPath: spec.mountPath, mountReadOnly: spec.mountReadOnly }
                : (spec.kind === "gd"
                    ? { kind: "gd", driveId: spec.driveId, corpus: spec.corpus, sharedDriveId: spec.sharedDriveId, folderId: spec.folderId }
                    : { kind: "115" })));
        v.cid = String(spec.cid || spec.p115Cid || "0");
        v.path = Array.isArray(spec.path) ? spec.path : [];
        v.page = 1;
        v.items = [];
        v.total = 0;
        v.selected = new Set();
        v.fetchedAt = 0;
        v.starMode = false;
        v.starMeta = null;
        if (v.order === "star_time") { v.order = "file_name"; v.asc = true; }
        v.searchMode = false;
        v.searchQ = "";
        v.localFilter = "";
        v.fileFilter = null;
        v.filterBaseSnap = null;
        v.filterMeta = null;
        v.filterLiveDirty = false;
        const tid = B.addBackgroundTab(v, dualSlotOf());
        if (!tid) {
            toast("已达最大标签页上限，无法在对侧栏打开", "info");
            return;
        }
        if (st.activeTabId === tid) return;
        B.setDualTab(tid);
        savePref();
        applyLayout({ fetchIfNeeded: true });
    }

    function registerDualActions() {
        B.registerAction({
            id: "xfer_copy",
            label: "复制到对侧目录…",
            icon: "copy",
            key: "Alt+C",
            group: "org",
            bar: false,
            more: true,
            provs: ["115", "p115", "mount", "mount_ro", "gd"],
            visible: (c) => {
                if (!isDualEffective()) return false;
                const dv = getDualView();
                if (c && c.prov === "gd" && dv && dv.src && dv.src.kind === "115") return false;
                return true;
            },
            enabled: (c) => canXfer("copy", c).ok,
            tip: (c) => { const r = canXfer("copy", c); return r.ok ? "打开复制弹窗并预置对侧存储与目录" : r.reason; },
            run: (c) => runXfer("copy", c),
        });
        B.registerAction({
            id: "xfer_move",
            label: "移动到对侧目录…",
            icon: "move",
            key: "Alt+M",
            group: "org",
            bar: false,
            more: true,
            provs: ["115", "p115", "mount"],
            visible: () => isDualEffective(),
            enabled: (c) => canXfer("move", c).ok,
            tip: (c) => { const r = canXfer("move", c); return r.ok ? "打开移动弹窗并预置对侧目录（保留受控校验）" : r.reason; },
            run: (c) => runXfer("move", c),
        });
        B.registerAction({
            id: "xfer_rapid",
            label: "秒传到对侧 115 目录…",
            icon: "zap",
            key: "Alt+C",
            group: "org",
            bar: false,
            more: true,
            provs: ["gd"],
            visible: () => {
                if (!isDualEffective()) return false;
                const dv = getDualView();
                return !!(dv && dv.src && dv.src.kind === "115");
            },
            enabled: (c) => canXfer("rapid", c).ok,
            tip: (c) => { const r = canXfer("rapid", c); return r.ok ? "预置对侧 115 主账号目录创建秒传任务" : r.reason; },
            run: (c) => runXfer("rapid", c),
        });
        B.registerAction({
            id: "open_other",
            label: "在对侧栏打开",
            icon: "pane_v",
            key: "",
            group: "nav",
            bar: false,
            more: true,
            provs: ["115", "p115", "gd", "mount", "mount_ro"],
            visible: (c) => isDualEffective() && c.n === 1 && c.dirs.length === 1,
            enabled: (c) => isDualEffective() && c.n === 1 && c.dirs.length === 1,
            run: (c) => openFolderInDual(c.dirs[0]),
        });
    }

    function buildMiniCtx() {
        const items = B.effectiveItems();
        const st = B.state();
        const kind = (st.src && st.src.kind) || "115";
        const prov = kind === "mount" ? (st.src.mountReadOnly ? "mount_ro" : "mount") : kind;
        return {
            prov,
            items,
            n: items.length,
            dirs: items.filter((x) => x.is_dir),
            anyLocked: items.some((x) => x.locked),
            cooldown: st.cooldownUntil > Date.now(),
            openReady: !!st.openReady,
        };
    }

    // ============================================================ 两栏联动刷新与子视图挂起/恢复
    function scheduleDualRefresh(delayMs) {
        if (DS.dropTimer) clearTimeout(DS.dropTimer);
        DS.dropTimer = setTimeout(() => {
            DS.dropTimer = 0;
            if (isDualEffective()) fetchDualPage({ silent: true, force: false });
        }, delayMs);
    }

    function handleDropEvent(detail) {
        if (!isDualEffective() || !detail) return;
        const dualView = getDualView();
        if (!dualView) return;
        const dpProv = B.provKeyOf(dualView.src);
        const dpCid = B.folderIdOfView(dualView);
        const evProv = String(detail.prov || "");
        const evFid = String(detail.folderId || "");
        if (evProv !== dpProv) return;
        if (evFid === "*" || evFid === dpCid) {
            scheduleDualRefresh(300);
            const pc = DS.pendingCopyTarget;
            if (pc && pc.until > Date.now() && pc.prov === dpProv && pc.cid === dpCid) {
                DS.pendingCopyTarget = null;
                if (DS.copyFollowTimer) clearTimeout(DS.copyFollowTimer);
                DS.copyFollowTimer = setTimeout(() => {
                    DS.copyFollowTimer = 0;
                    if (isDualEffective()) fetchDualPage({ silent: true, force: true });
                }, 5000);
            }
        }
    }

    function mirrorSameDirIfNeeded() {
        if (!isDualEffective()) return;
        const st = B.state();
        const dualView = getDualView();
        if (!dualView) return;
        const mProv = B.provKeyOf(st.src);
        const dProv = B.provKeyOf(dualView.src);
        const mCid = B.folderIdOfView(st);
        const dCid = B.folderIdOfView(dualView);
        if (mProv !== dProv || mCid !== dCid || (B.isVirtualList && B.isVirtualList(st)) || dualIsVirtual(dualView)) return;
        if (st.page === dualView.page && st.order === dualView.order && st.asc === dualView.asc) {
            dualView.items = (st.items || []).slice();
            dualView.total = Number(st.total || dualView.items.length);
            dualView.fetchedAt = st.fetchedAt || Date.now();
            renderDualAll();
            recomputeAndApplyDiff();
        } else {
            scheduleDualRefresh(300);
        }
    }

    function checkSuspendState() {
        const shouldSuspend = !isDriveVisible() || isSubViewOpen();
        if (shouldSuspend === DS.suspended) return;
        DS.suspended = shouldSuspend;
        if (DS.suspended) {
            if (DS.abortCtrl) { try { DS.abortCtrl.abort(); } catch (_) {} DS.abortCtrl = null; }
            if (DS.dropTimer) { clearTimeout(DS.dropTimer); DS.dropTimer = 0; }
            if (DS.copyFollowTimer) { clearTimeout(DS.copyFollowTimer); DS.copyFollowTimer = 0; }
            applyLayout({ fetchIfNeeded: false });
        } else {
            applyLayout({ fetchIfNeeded: true });
        }
    }

    // ============================================================ 分割条拖动与键盘微调
    function bindSplitter() {
        const split = $("#dpSplit");
        const panes = $("#drvPanes");
        if (!split || !panes) return;

        let dragging = false;
        split.addEventListener("pointerdown", (ev) => {
            if (ev.target.closest("button")) return;
            if (!isDualEffective()) return;
            ev.preventDefault();
            dragging = true;
            split.classList.add("dragging");
            if (split.setPointerCapture) {
                try { split.setPointerCapture(ev.pointerId); } catch (_) {}
            }
        });
        split.addEventListener("pointermove", (ev) => {
            if (!dragging || !isDualEffective()) return;
            const rect = panes.getBoundingClientRect();
            if (rect.width <= 0 || rect.height <= 0) return;
            const raw = DS.eff === "v"
                ? (ev.clientX - rect.left) / rect.width
                : (ev.clientY - rect.top) / rect.height;
            const clamped = clampRatio(raw);
            if (DS.eff === "v") DS.ratio.v = clamped;
            else DS.ratio.h = clamped;
            applyRatioCss();
        });
        const finishDrag = (ev) => {
            if (!dragging) return;
            dragging = false;
            split.classList.remove("dragging");
            if (split.releasePointerCapture && ev && ev.pointerId !== undefined) {
                try { split.releasePointerCapture(ev.pointerId); } catch (_) {}
            }
            savePref();
        };
        split.addEventListener("pointerup", finishDrag);
        split.addEventListener("pointercancel", finishDrag);
        split.addEventListener("dblclick", (ev) => {
            if (ev.target.closest("button")) return;
            if (!isDualEffective()) return;
            if (DS.eff === "v") DS.ratio.v = 0.5;
            else DS.ratio.h = 0.5;
            applyRatioCss();
            savePref();
        });
        split.addEventListener("keydown", (ev) => {
            if (!isDualEffective()) return;
            const step = 0.02;
            const isV = DS.eff === "v";
            if ((isV && ev.key === "ArrowLeft") || (!isV && ev.key === "ArrowUp")) {
                ev.preventDefault();
                if (isV) DS.ratio.v = clampRatio(DS.ratio.v - step);
                else DS.ratio.h = clampRatio(DS.ratio.h - step);
                applyRatioCss();
                savePref();
            } else if ((isV && ev.key === "ArrowRight") || (!isV && ev.key === "ArrowDown")) {
                ev.preventDefault();
                if (isV) DS.ratio.v = clampRatio(DS.ratio.v + step);
                else DS.ratio.h = clampRatio(DS.ratio.h + step);
                applyRatioCss();
                savePref();
            }
        });
    }

    // ============================================================ 事件绑定
    function bindEvents() {
        // 顶栏布局与协同按钮
        $("#dpLayoutSeg")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-dplay]");
            if (!b || b.disabled) return;
            setLayout(b.dataset.dplay);
        });
        $("#dpSwapBtn")?.addEventListener("click", swapPositions);
        $("#dpLockBtn")?.addEventListener("click", () => {
            if (!isDualEffective()) return;
            DS.navLock = !DS.navLock;
            DS.navPaused = false;
            DS.navAnchorDepth = -1;
            savePref();
            updateLayoutControls();
            toast(DS.navLock ? "已开启双栏导航锁（同步进入/返回同名文件夹）" : "已关闭双栏导航锁", "info");
        });
        $("#dpDiffBtn")?.addEventListener("click", () => {
            if (!isDualEffective()) return;
            DS.diff = !DS.diff;
            savePref();
            updateLayoutControls();
            recomputeAndApplyDiff();
        });

        // 对比汇总条按钮
        $("#dpDiffBar")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-dpdiff]");
            if (!b || b.disabled) return;
            const act = b.dataset.dpdiff;
            if (act === "only") {
                DS.diffOnly = !DS.diffOnly;
                savePref();
                recomputeAndApplyDiff();
            } else if (act === "case") {
                DS.ignoreCase = !DS.ignoreCase;
                savePref();
                recomputeAndApplyDiff();
            } else if (act === "sel_only" && DS.lastDiff) {
                B.selectFids(DS.lastDiff.mainOnlyIds);
            } else if (act === "sel_chg" && DS.lastDiff) {
                B.selectFids(DS.lastDiff.mainChgIds);
            } else if (act === "close") {
                DS.diff = false;
                savePref();
                updateLayoutControls();
                recomputeAndApplyDiff();
            }
        });

        // 主栏独立标签栏事件
        $("#dpMainTabs")?.addEventListener("click", (ev) => {
            const xBtn = ev.target.closest("button[data-dptabx]");
            if (xBtn) { ev.stopPropagation(); B.closeTab(Number(xBtn.dataset.dptabx)); return; }
            const tabEl = ev.target.closest("[data-dptab]");
            if (tabEl) B.activate(Number(tabEl.dataset.dptab));
        });
        $("#dpMainTabs")?.addEventListener("auxclick", (ev) => {
            if (ev.button !== 1) return;
            const tabEl = ev.target.closest("[data-dptab]");
            if (tabEl) { ev.preventDefault(); B.closeTab(Number(tabEl.dataset.dptab)); }
        });
        $("#dpMainTabs")?.addEventListener("contextmenu", (ev) => {
            const tabEl = ev.target.closest("[data-dptab]");
            if (!tabEl) return;
            ev.preventDefault();
            B.openTabCtxMenu(Number(tabEl.dataset.dptab), ev.clientX, ev.clientY);
        });
        $("#dpMainTabAddBtn")?.addEventListener("click", () => B.openNewTab(null, { pane: DS.mainSlot }));

        // 副栏独立标签栏事件（切换、新建、关闭均仅作用于副栏自身，不抢主栏焦点；点已选中标签则激活副栏）
        $("#dpDualTabs")?.addEventListener("click", (ev) => {
            const xBtn = ev.target.closest("button[data-dptabx]");
            if (xBtn) { ev.stopPropagation(); B.closeTab(Number(xBtn.dataset.dptabx)); return; }
            const tabEl = ev.target.closest("[data-dptab]");
            if (!tabEl) return;
            const tid = Number(tabEl.dataset.dptab || 0);
            if (!tid) return;
            if (tid === B.state().dualTabId) {
                activateDual();
                return;
            }
            // 切换副栏标签前中止在途请求并复位 loading，避免分页按钮永久禁用
            if (DS.abortCtrl) { try { DS.abortCtrl.abort(); } catch (_) {} DS.abortCtrl = null; }
            DS.reqSeq++;
            DS.loading = false;
            const oldDual = getDualView();
            const dpWrap = $("#dpTblWrap");
            if (oldDual && dpWrap) oldDual.scrollTop = dpWrap.scrollTop;
            B.setDualTab(tid);
            const v = getDualView();
            renderPaneTabStrips();
            renderDualAll();
            if (dpWrap && v) dpWrap.scrollTop = Number(v.scrollTop || 0);
            if (v && (!v.items.length || !v.fetchedAt || (Date.now() - v.fetchedAt) > 30000)) {
                fetchDualPage({ silent: v.items.length > 0 });
            } else {
                recomputeAndApplyDiff();
            }
        });
        $("#dpDualTabs")?.addEventListener("auxclick", (ev) => {
            if (ev.button !== 1) return;
            const tabEl = ev.target.closest("[data-dptab]");
            if (tabEl) { ev.preventDefault(); B.closeTab(Number(tabEl.dataset.dptab)); }
        });
        $("#dpDualTabs")?.addEventListener("contextmenu", (ev) => {
            const tabEl = ev.target.closest("[data-dptab]");
            if (!tabEl) return;
            ev.preventDefault();
            B.openTabCtxMenu(Number(tabEl.dataset.dptab), ev.clientX, ev.clientY);
        });
        $("#dpDualTabBar")?.addEventListener("click", (ev) => {
            if (ev.target.closest("[data-dptab], button")) return;
            activateDual();
        });
        $("#dpDualTabAddBtn")?.addEventListener("click", addNewTabInDual);

        $("#dpMainUpBtn")?.addEventListener("click", () => B.goParentDir());
        $("#dpUpBtn")?.addEventListener("click", () => dualGoUp(1));
        $("#dpScrollSeg")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-smode]");
            if (b && B.setScrollMode) B.setScrollMode(b.dataset.smode);
        });
        $("#dpTopBtn")?.addEventListener("click", () => {
            const wEl = $("#dpTblWrap");
            if (wEl) wEl.scrollTo({ top: 0, behavior: "smooth" });
        });
        $("#dpBotBtn")?.addEventListener("click", () => {
            const wEl = $("#dpTblWrap");
            if (wEl) wEl.scrollTo({ top: wEl.scrollHeight, behavior: "smooth" });
        });
        const _dpWrapEl = $("#dpTblWrap");
        if (_dpWrapEl) {
            let _dpNavRaf = 0;
            _dpWrapEl.addEventListener("scroll", () => {
                if (_dpNavRaf) return;
                _dpNavRaf = requestAnimationFrame(() => { _dpNavRaf = 0; syncDualFloatNav(); });
            }, { passive: true });
            const _markDpGesture = () => { DS.userGestureUntil = Date.now() + 1000; };
            _dpWrapEl.addEventListener("wheel", _markDpGesture, { passive: true });
            _dpWrapEl.addEventListener("touchmove", _markDpGesture, { passive: true });
            _dpWrapEl.addEventListener("pointerdown", (ev) => {
                if (_dpWrapEl.clientWidth > 0 && ev.offsetX >= _dpWrapEl.clientWidth - 20) DS.userGestureUntil = Date.now() + 1000;
            }, { passive: true });
        }
        const _handleDpTail = (ev) => {
            const tb = ev.target.closest("button[data-dpvstail]");
            if (!tb) return;
            ev.stopPropagation();
            if (tb.dataset.dpvstail === "reload") fetchDualPage({ silent: false, skipMem: true });
            else if (tb.dataset.dpvstail === "more") appendDualNextPage({ manual: true });
        };
        document.addEventListener("visibilitychange", () => {
            if (!document.hidden && isDualEffective()) {
                const v = getDualView();
                if (v && isDualScroll(v) && v.win && v.win.origin === "local" && v.win.hasMore && !v.win.filling && v.win.state === "idle") {
                    startDualLocalFill(B.state().dualTabId);
                }
            }
        });
        $("#dpTbody")?.addEventListener("click", _handleDpTail);
        $("#dpGridBody")?.addEventListener("click", _handleDpTail);
        $("#dpScrollStatus")?.addEventListener("click", _handleDpTail);
        document.addEventListener("hubdrive:scrollmode", () => {
            if (!isDualEffective()) return;
            abortDualAppend();
            destroyDualVList();
            fetchDualPage();
        });
        if (window.HubScroll && window.HubScroll.createColResizer) {
            DS.colResizer = window.HubScroll.createColResizer({
                tableEl: $("#dpTblWrap .dp-tbl"),
                wrapEl: $("#dpTblWrap"),
                storageKey: "hub115_drv_cols_dual_v1",
                defaults: { chk: 32, name: 0, size: 96, type: 84, time: 120, act: 38 },
                onResetNotice: (msg) => toast(msg, "info"),
            });
        }
        $("#dpRefreshBtn")?.addEventListener("click", () => {
            if (window.HubViews && window.HubViews.resetThumbs) window.HubViews.resetThumbs();
            fetchDualPage({ force: true });
        });
        $("#dpChkAll")?.addEventListener("change", (ev) => {
            const on = !!ev.target.checked;
            activateDual(() => {
                const mChk = $("#drvChkAll");
                if (mChk) {
                    mChk.checked = on;
                    mChk.dispatchEvent(new Event("change", { bubbles: true }));
                }
            });
        });
        $("#dpCrumb")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-dpcrumb]");
            if (!b || b.classList.contains("cur")) return;
            dualNavigateCrumb(b.dataset.dpcrumb);
        });
        const dpSearch = $("#dpSearchInp");
        const dpClr = $("#dpSearchClr");
        function runDualSearchInput() {
            if (DS.searchComposing) return;
            const view = getDualView();
            if (!view) return;
            cancelDualSearchAutoTimer();
            const s = view.src || { kind: "115" };
            const is115Like = s.kind === "115" || s.kind === "p115";
            const isMt = s.kind === "mount";
            const raw = dpSearch ? dpSearch.value : "";
            const q = raw.trim();
            if (dpClr) dpClr.style.display = raw ? "" : "none";

            if (!q) {
                if (view.searchMode) { exitDualCloudSearch(); return; }
                if (view.starMode) {
                    view.localFilter = "";
                    if (view.starServerFiltered) {
                        view.starServerFiltered = false;
                        view.page = 1;
                        fetchDualPage({ silent: true, skipMem: true });
                    } else {
                        renderDualBanner();
                        renderDualTable();
                        recomputeAndApplyDiff();
                    }
                    return;
                }
                if (isMt && DS.mountServerFiltered && !dualIsFilterOn(view)) {
                    view.localFilter = "";
                    DS.mountServerFiltered = false;
                    if (restoreDualSearchBaseSnap(view, "")) { renderDualAll(); recomputeAndApplyDiff(); }
                    else { view.page = 1; fetchDualPage({ force: false }); }
                    return;
                }
                view.localFilter = "";
                renderDualBanner();
                renderDualTable();
                recomputeAndApplyDiff();
                return;
            }

            if (dualIsFilterOn(view) || view.starMode) {
                view.localFilter = raw;
                if (view.starMode && (view.starServerFiltered || (view.win && view.win.hasMore) || Number(view.total || 0) > (view.items || []).length)) {
                    view.starServerFiltered = true;
                    view.page = 1;
                    fetchDualPage({ silent: true, skipMem: true });
                } else {
                    renderDualBanner();
                    renderDualTable();
                }
                return;
            }

            if (view.searchMode && is115Like) {
                if (DS.searchAutoTriggered && dualBaseSnapHasHit(view, q)) {
                    if (restoreDualSearchBaseSnap(view, raw)) {
                        view.searchMode = false;
                        view.searchQ = "";
                        DS.searchAutoTriggered = false;
                        renderDualAll();
                        recomputeAndApplyDiff();
                        return;
                    }
                }
                if (q === view.searchQ) return;
                const delay = (DS.searchBaseSnap && DS.searchBaseSnap.treeCached) || view.treeCached ? 260 : 480;
                const snapKey = dualViewKey(view);
                DS.searchAutoTimer = setTimeout(() => {
                    DS.searchAutoTimer = null;
                    const v2 = getDualView();
                    if (DS.searchComposing || !v2 || dualViewKey(v2) !== snapKey) return;
                    const curQ = dpSearch ? dpSearch.value.trim() : "";
                    if (!curQ || curQ !== q) return;
                    v2.searchQ = curQ;
                    v2.page = 1;
                    fetchDualPage({ force: false });
                }, delay);
                return;
            }

            view.localFilter = raw;
            const hits = dualVisibleItems(view).length;
            if (hits > 0) {
                renderDualTable();
                recomputeAndApplyDiff();
                if (isMt && DS.mountServerFiltered) {
                    const snapKey = dualViewKey(view);
                    DS.searchAutoTimer = setTimeout(() => {
                        DS.searchAutoTimer = null;
                        const v2 = getDualView();
                        if (!v2 || dualViewKey(v2) !== snapKey) return;
                        if ((dpSearch ? dpSearch.value.trim() : "") !== q) return;
                        v2.page = 1;
                        fetchDualPage({ force: false });
                    }, 320);
                }
                return;
            }

            if (is115Like) {
                const st = B.state();
                if (st.cooldownUntil > Date.now() && !view.treeCached) {
                    renderDualTable();
                    recomputeAndApplyDiff();
                    return;
                }
                DS.searchAutoPending = true;
                renderDualTable();
                recomputeAndApplyDiff();
                const delay = view.treeCached ? 260 : 480;
                const snapKey = dualViewKey(view);
                DS.searchAutoTimer = setTimeout(() => {
                    DS.searchAutoTimer = null;
                    DS.searchAutoPending = false;
                    const v2 = getDualView();
                    if (DS.searchComposing || !v2 || dualViewKey(v2) !== snapKey) return;
                    const curQ = dpSearch ? dpSearch.value.trim() : "";
                    if (!curQ || curQ !== q) return;
                    captureDualSearchBaseSnap(v2);
                    v2.searchMode = true;
                    DS.searchAutoTriggered = true;
                    v2.searchQ = curQ;
                    v2.page = 1;
                    fetchDualPage({ force: false });
                }, delay);
                return;
            }

            if (isMt && (Number(view.total || 0) > (view.items || []).length || Number(view.page || 1) > 1 || DS.mountServerFiltered)) {
                DS.searchAutoPending = true;
                renderDualTable();
                recomputeAndApplyDiff();
                const snapKey = dualViewKey(view);
                DS.searchAutoTimer = setTimeout(() => {
                    DS.searchAutoTimer = null;
                    DS.searchAutoPending = false;
                    const v2 = getDualView();
                    if (DS.searchComposing || !v2 || dualViewKey(v2) !== snapKey) return;
                    if ((dpSearch ? dpSearch.value.trim() : "") !== q) return;
                    captureDualSearchBaseSnap(v2);
                    DS.mountServerFiltered = true;
                    v2.page = 1;
                    fetchDualPage({ force: false });
                }, 320);
                return;
            }

            renderDualTable();
            recomputeAndApplyDiff();
        }
        dpSearch?.addEventListener("compositionstart", () => {
            DS.searchComposing = true;
            cancelDualSearchAutoTimer();
        });
        dpSearch?.addEventListener("compositionend", () => {
            DS.searchComposing = false;
            runDualSearchInput();
        });
        dpSearch?.addEventListener("input", runDualSearchInput);
        dpSearch?.addEventListener("keydown", (ev) => {
            if (ev.key !== "Enter") return;
            const view = getDualView();
            if (!view) return;
            cancelDualSearchAutoTimer();
            if (dualIsFilterOn(view) || view.starMode) {
                view.localFilter = dpSearch.value;
                if (view.starMode) {
                    view.starServerFiltered = !!dpSearch.value.trim();
                    view.page = 1;
                    fetchDualPage({ silent: true, skipMem: true });
                } else {
                    renderDualBanner();
                    renderDualTable();
                }
                return;
            }
            const s = view.src || { kind: "115" };
            const q = dpSearch.value.trim();
            if (s.kind === "115" || s.kind === "p115") {
                if (!q) { if (view.searchMode) exitDualCloudSearch(); return; }
                if (!view.searchMode) captureDualSearchBaseSnap(view);
                view.searchMode = true;
                DS.searchAutoTriggered = false;
                view.searchQ = q;
                view.page = 1;
                fetchDualPage({ force: false });
            } else if (s.kind === "mount") {
                if (!q) {
                    view.localFilter = "";
                    DS.mountServerFiltered = false;
                    if (restoreDualSearchBaseSnap(view, "")) { renderDualAll(); recomputeAndApplyDiff(); }
                    else { view.page = 1; fetchDualPage({ force: false }); }
                    return;
                }
                if (!DS.mountServerFiltered) captureDualSearchBaseSnap(view);
                view.localFilter = dpSearch.value;
                DS.mountServerFiltered = true;
                view.page = 1;
                fetchDualPage({ force: false });
            }
        });
        dpClr?.addEventListener("click", () => {
            const view = getDualView();
            if (!view) return;
            cancelDualSearchAutoTimer();
            if (view.searchMode) { exitDualCloudSearch(); return; }
            if (view.starMode) {
                view.localFilter = "";
                if (dpSearch) dpSearch.value = "";
                dpClr.style.display = "none";
                if (view.starServerFiltered) {
                    view.starServerFiltered = false;
                    view.page = 1;
                    fetchDualPage({ silent: true, skipMem: true });
                } else {
                    renderDualBanner();
                    renderDualTable();
                    recomputeAndApplyDiff();
                }
                return;
            }
            if (view.src && view.src.kind === "mount" && DS.mountServerFiltered) {
                view.localFilter = "";
                DS.mountServerFiltered = false;
                if (dpSearch) dpSearch.value = "";
                dpClr.style.display = "none";
                if (restoreDualSearchBaseSnap(view, "")) { renderDualAll(); recomputeAndApplyDiff(); }
                else { view.page = 1; fetchDualPage({ force: false }); }
                return;
            }
            view.localFilter = "";
            if (dpSearch) dpSearch.value = "";
            dpClr.style.display = "none";
            renderDualBanner();
            renderDualTable();
            recomputeAndApplyDiff();
        });
        $("#dpFilterBtn")?.addEventListener("click", (ev) => {
            ev.stopPropagation();
            const view = getDualView();
            if (!view) return;
            if (dualFilterBlockedRoot(view)) {
                toast("115 根目录不支持全盘递归筛选，请先进入子目录", "info");
                return;
            }
            if (B.openFilterPopover) {
                const s = view.src || { kind: "115" };
                B.openFilterPopover(ev.currentTarget, {
                    currentFilter: view.fileFilter,
                    hint: (s.kind === "gd" && !view.treeCached) ? "仅当前文件夹" : "当前目录及子目录",
                    onPick: applyDualFilter,
                });
            }
        });
        $("#dpFilterPillClr")?.addEventListener("click", (ev) => {
            ev.stopPropagation();
            if (B.closeFilterPop) B.closeFilterPop();
            clearDualFilter();
        });
        // 点击副栏栏头空白处：激活副栏
        $("#dpHead")?.addEventListener("click", (ev) => {
            if (ev.target.closest("button, select, input, nav")) return;
            activateDual();
        });

        // 副栏表头排序（原地排序，不激活）
        $$("#drvPaneDual th.dp-sort").forEach((th) => {
            th.addEventListener("click", () => {
                const view = getDualView();
                if (!view || view.searchMode) return;
                const o = th.dataset.dpsort;
                if (view.src && view.src.kind === "gd" && o === "file_type") return;
                if (view.order === o) view.asc = !(view.asc !== false);
                else { view.order = o; view.asc = o === "file_name"; }
                if (view.src && view.src.kind === "gd") {
                    view.src.pageToken = "";
                    view.src.tokenStack = [];
                } else {
                    view.page = 1;
                }
                fetchDualPage({ force: false });
            });
        });

        // 副栏表格交互：点 ▸ 原地展开/收起；点文件夹名被动进入；点其他位置/勾选框激活并重放
        $("#dpTbody")?.addEventListener("click", (ev) => {
            const view = getDualView();
            if (!view) return;
            const retryBtn = ev.target.closest("[data-dpexpretry]");
            if (retryBtn) { ev.stopPropagation(); loadDualKids(retryBtn.dataset.dpexpretry, { force: true }); return; }
            const enterBtn = ev.target.closest("[data-dpexpenter]");
            if (enterBtn) {
                ev.stopPropagation();
                const hit = dualFindItem(view, enterBtn.dataset.dpexpenter);
                if (hit) dualEnterDir(hit);
                return;
            }
            const starBtn = ev.target.closest("[data-dpstar]");
            if (starBtn) {
                ev.stopPropagation();
                if (ev.detail > 1) return;
                const itSt = dualFindItem(view, starBtn.dataset.dpstar);
                if (itSt && B.toggleStarForProvider) B.toggleStarForProvider(view.src, [itSt]);
                return;
            }
            const expBtn = ev.target.closest("[data-dpexp]");
            if (expBtn) { ev.stopPropagation(); toggleDualExpand(expBtn.dataset.dpexp); return; }
            if (ev.target.closest("tr.drv-stub")) return;
            const tr = ev.target.closest("tr[data-dpfid]");
            if (!tr) { activateDual(); return; }
            const fid = tr.dataset.dpfid;
            const it = dualFindItem(view, fid);
            if (!it) { activateDual(); return; }

            const moreBtn = ev.target.closest("[data-dpmore]");
            if (moreBtn) {
                ev.stopPropagation();
                const rect = moreBtn.getBoundingClientRect();
                activateDual(() => {
                    if (B.ensureRowRendered) B.ensureRowRendered(fid);
                    const mainTr = $(`#drvTbody tr[data-fid="${CSS.escape(fid)}"]`);
                    if (mainTr) {
                        mainTr.dispatchEvent(new MouseEvent("contextmenu", {
                            bubbles: true, cancelable: true,
                            clientX: Math.max(8, rect.left - 180), clientY: rect.bottom + 4, button: 2,
                        }));
                    }
                });
                return;
            }
            if (ev.target.closest("[data-dpopen]") && it.is_dir && !ev.ctrlKey && !ev.metaKey && !ev.shiftKey) {
                dualEnterDir(it);
                return;
            }
            const clickedChk = !!ev.target.closest("input[data-dpchk]");
            const evtInit = { bubbles: true, cancelable: true, ctrlKey: ev.ctrlKey, metaKey: ev.metaKey, shiftKey: ev.shiftKey, button: ev.button };
            activateDual(() => {
                if (B.ensureRowRendered) B.ensureRowRendered(fid);
                const mainTr = $(`#drvTbody tr[data-fid="${CSS.escape(fid)}"]`);
                if (!mainTr) return;
                if (clickedChk) {
                    const chk = mainTr.querySelector("input[data-drvchk]");
                    if (chk) chk.dispatchEvent(new MouseEvent("click", evtInit));
                } else {
                    mainTr.dispatchEvent(new MouseEvent("click", evtInit));
                }
            });
        });
        $("#dpTblWrap")?.addEventListener("click", (ev) => {
            if (ev.target.closest("tr[data-dpfid], .vg-card[data-dpfid], .vg-subbar, th, button, input")) return;
            activateDual();
        });
        $("#dpTblWrap")?.addEventListener("contextmenu", (ev) => {
            ev.preventDefault();
            const itemEl = ev.target.closest("[data-dpfid]");
            const fid = itemEl ? itemEl.dataset.dpfid : "";
            const cx = ev.clientX, cy = ev.clientY;
            activateDual(() => {
                if (fid && B.ensureRowRendered) B.ensureRowRendered(fid);
                const targetEl = fid
                    ? ($(`#drvTbody tr[data-fid="${CSS.escape(fid)}"]`) || $(`#drvGridBody .vg-card[data-fid="${CSS.escape(fid)}"]`))
                    : $("#drvTblWrap");
                if (targetEl) {
                    targetEl.dispatchEvent(new MouseEvent("contextmenu", { bubbles: true, cancelable: true, clientX: cx, clientY: cy, button: 2 }));
                }
            });
        });

        // 副栏网格视图交互（独立尺寸/排序、双击进入、点击激活并重放、快捷动作、Ctrl+滚轮）
        const dpGridWrap = $("#dpGridWrap");
        if (dpGridWrap) {
            dpGridWrap.addEventListener("change", (ev) => {
                if (ev.target && ev.target.hasAttribute("data-vgchkall")) {
                    const checked = !!ev.target.checked;
                    activateDual(() => {
                        const mainChk = $("#drvGridChkAll") || $("#drvChkAll");
                        if (mainChk) {
                            mainChk.checked = checked;
                            mainChk.dispatchEvent(new Event("change", { bubbles: true }));
                        }
                    });
                }
            });
            dpGridWrap.addEventListener("click", (ev) => {
                // 网格内点击在此处全部处理完，不再冒泡到 #dpTblWrap 触发二次激活并清空选择；
                // 同时手动收起原本依赖 document 冒泡关闭的菜单
                ev.stopPropagation();
                if (B.closeMenus) B.closeMenus();
                const view = getDualView();
                if (!view) return;
                const expRetry = ev.target.closest("[data-dpexpretry]");
                if (expRetry) { loadDualKids(expRetry.dataset.dpexpretry, { force: true }); return; }
                const szBtn = ev.target.closest("button[data-dpgsz]");
                if (szBtn && window.HubViews) {
                    view.gridSize = window.HubViews.normSize(szBtn.dataset.dpgsz);
                    B.persistTabs();
                    renderDualTable();
                    return;
                }
                const sortBtn = ev.target.closest("button[data-dpgsort]");
                if (sortBtn) {
                    const o = sortBtn.dataset.dpgsort;
                    const s = view.src || { kind: "115" };
                    if (s.kind === "gd" && o === "file_type") return;
                    if (view.order === o) view.asc = !view.asc;
                    else { view.order = o; view.asc = o === "file_name"; }
                    if (s.kind === "gd") { s.pageToken = ""; s.tokenStack = []; }
                    else view.page = 1;
                    fetchDualPage({ force: false });
                    return;
                }
                const expEnt = ev.target.closest("[data-dpexpenter]");
                if (expEnt) {
                    const hit = dualFindItem(view, expEnt.dataset.dpexpenter);
                    if (hit) dualEnterDir(hit);
                    return;
                }
                const starBtn = ev.target.closest("[data-dpstar]");
                if (starBtn) {
                    ev.stopPropagation();
                    if (ev.detail > 1) return;
                    const itSt = dualFindItem(view, starBtn.dataset.dpstar);
                    if (itSt && B.toggleStarForProvider) B.toggleStarForProvider(view.src, [itSt]);
                    return;
                }
                const card = ev.target.closest(".vg-card[data-dpfid]");
                if (!card) {
                    if (!ev.target.closest(".vg-subbar")) activateDual();
                    return;
                }
                const fid = card.dataset.dpfid;
                const moreBtn = ev.target.closest("[data-dpmore]");
                if (moreBtn) {
                    ev.stopPropagation();
                    const rect = moreBtn.getBoundingClientRect();
                    activateDual(() => {
                        if (B.ensureRowRendered) B.ensureRowRendered(fid);
                        const targetEl = $(`#drvGridBody .vg-card[data-fid="${CSS.escape(fid)}"]`) || $(`#drvTbody tr[data-fid="${CSS.escape(fid)}"]`);
                        if (targetEl) {
                            targetEl.dispatchEvent(new MouseEvent("contextmenu", {
                                bubbles: true, cancelable: true,
                                clientX: Math.max(8, rect.left - 160), clientY: rect.bottom + 4, button: 2,
                            }));
                        }
                    });
                    return;
                }
                const qBtn = ev.target.closest("button[data-dpqact]");
                if (qBtn) {
                    ev.stopPropagation();
                    const act = qBtn.dataset.dpqact;
                    activateDual(() => {
                        B.selectFids([fid]);
                        if (B.runActionById) B.runActionById(act);
                    });
                    return;
                }
                const clickedChk = !!ev.target.closest("input[data-dpchk]");
                // 点在复选框外圈 label 上时浏览器会再补发一次 input 点击，此处忽略首个事件避免重复激活
                if (!clickedChk && ev.target.closest(".vg-chk-wrap")) return;
                const evtInit = { bubbles: true, cancelable: true, ctrlKey: ev.ctrlKey, metaKey: ev.metaKey, shiftKey: ev.shiftKey, button: ev.button };
                activateDual(() => {
                    if (B.ensureRowRendered) B.ensureRowRendered(fid);
                    const targetEl = $(`#drvGridBody .vg-card[data-fid="${CSS.escape(fid)}"]`) || $(`#drvTbody tr[data-fid="${CSS.escape(fid)}"]`);
                    if (!targetEl) return;
                    if (clickedChk) {
                        const chk = targetEl.querySelector("input[data-drvchk]");
                        if (chk) chk.dispatchEvent(new MouseEvent("click", evtInit));
                    } else {
                        targetEl.dispatchEvent(new MouseEvent("click", evtInit));
                    }
                });
            });
            dpGridWrap.addEventListener("dblclick", (ev) => {
                if (ev.target.closest(".vg-hover-bar, .vg-chk-wrap, .vg-subbar")) return;
                if (ev.target.closest("[data-dpstar]")) { ev.stopPropagation(); return; }
                const card = ev.target.closest(".vg-card[data-dpfid]");
                const view = getDualView();
                if (!card || !view) return;
                const it = dualFindItem(view, card.dataset.dpfid);
                if (it && it.is_dir) dualEnterDir(it);
            });
            if (window.HubViews) {
                window.HubViews.bindWheelZoom(dpGridWrap, {
                    isEnabled: () => { const v = getDualView(); return !!v && v.viewMode === "grid"; },
                    getSize: () => { const v = getDualView(); return (v && v.gridSize) || "md"; },
                    setSize: (sz) => {
                        const v = getDualView();
                        if (!v) return;
                        v.gridSize = sz;
                        B.persistTabs();
                        dpGridWrap.dataset.vsize = sz;
                        if (!DS.loading) renderDualTable();
                    },
                });
            }
        }

        // 副栏分页
        $("#dpPages")?.addEventListener("click", (ev) => {
            const view = getDualView();
            if (!view) return;
            const gb = ev.target.closest("button[data-dpgd]");
            if (gb && !gb.disabled && view.src && view.src.kind === "gd") {
                if (gb.dataset.dpgd === "next" && view.src.nextPageToken) {
                    view.src.tokenStack.push(view.src.pageToken || "");
                    view.src.pageToken = view.src.nextPageToken;
                    fetchDualPage({ force: false });
                } else if (gb.dataset.dpgd === "prev" && view.src.tokenStack.length > 0) {
                    view.src.pageToken = view.src.tokenStack.pop() || "";
                    fetchDualPage({ force: false });
                }
                return;
            }
            const b = ev.target.closest("button[data-dpg]");
            if (!b || b.disabled) return;
            const p = Number(b.dataset.dpg || 1);
            if (p !== view.page) {
                view.page = p;
                fetchDualPage({ force: false });
            }
        });
        $("#dpPages")?.addEventListener("keydown", (ev) => {
            if (ev.key !== "Enter" || !ev.target || ev.target.id !== "dpGoInp") return;
            const view = getDualView();
            if (!view || (view.src && view.src.kind === "gd")) return;
            const tp = Math.max(1, Math.ceil(Number(view.total || 0) / dualLimitOf(view)));
            const p = parseGoPage ? parseGoPage(ev.target.value, tp) : 0;
            if (!p || p === view.page) return;
            view.page = p;
            fetchDualPage({ force: false });
        });
        const dpPs = $("#dpPageSize");
        if (dpPs && H.syncPageSizeSelect) H.syncPageSizeSelect(dpPs, dualLimitOf(getDualView()), (n) => `每页 ${n} 条`);
        dpPs?.addEventListener("change", async (ev) => {
            const view = getDualView();
            if (!view) return;
            const raw = ev.target.value;
            const curLim = dualLimitOf(view);
            let lim;
            if (raw === "custom") {
                lim = await H.promptPageSize({ title: "当前标签页每页条数", current: curLim, min: 1, max: 200, unit: "条" });
                if (!lim) {
                    if (H.syncPageSizeSelect) H.syncPageSizeSelect(dpPs, curLim, (n) => `每页 ${n} 条`);
                    return;
                }
            } else {
                lim = Math.floor(Number(raw || 100));
            }
            const nextLim = (Number.isFinite(lim) && lim >= 1 && lim <= 200) ? lim : 100;
            view.limit = nextLim;
            if (H.syncPageSizeSelect) H.syncPageSizeSelect(dpPs, nextLim, (n) => `每页 ${n} 条`);
            if (view.src && view.src.kind === "gd") {
                view.src.pageToken = "";
                view.src.tokenStack = [];
            } else {
                view.page = 1;
            }
            view.expKey = "";
            B.persistTabs();
            fetchDualPage({ silent: false });
        });

        // 监听 drive.js 发出的轻量事件
        document.addEventListener("hubdrive:view", () => {
            syncMainUpBtn();
            handleMainNavChange();
            mirrorSameDirIfNeeded();
        });
        document.addEventListener("hubdrive:rows", () => {
            if (isDualEffective() && DS.diff) recomputeAndApplyDiff();
        });
        document.addEventListener("hubdrive:tabs", (ev) => {
            const detail = (ev && ev.detail) || {};
            pushMru(detail.activeTabId);
            if (DS.activating) return;
            const prevAct = DS.lastActiveTabId;
            const prevDual = DS.lastBoundDualId;
            const st = B.state();
            DS.lastActiveTabId = st.activeTabId;
            if (!isDualEffective()) {
                DS.lastBoundDualId = st.dualTabId;
                return;
            }
            const tabs = B.getTabs();
            const actTab = tabs.find((t) => t.id === st.activeTabId);
            // P1-1 修复：若活动标签落在对侧槽位（例如 Alt+1..9 跨栏切换或源失效裁剪后落到对侧），先翻转物理槽位再校验对侧组
            if (actTab && actTab.pane !== DS.mainSlot) {
                DS.mainSlot = actTab.pane;
                const panes = $("#drvPanes");
                if (panes) panes.classList.toggle("main-b", DS.mainSlot === "b");
                if (prevAct && st.dualTabId === prevAct) {
                    const dv = getDualView();
                    if (dv) { dv.selected = new Set(); dv.focusFid = ""; dv.lastAnchorFid = ""; }
                }
                savePref();
                updateLayoutControls();
            }
            const dSlot = dualSlotOf();
            const dualAlive = st.dualTabId && st.dualTabId !== st.activeTabId && tabs.some((t) => t.id === st.dualTabId && t.pane === dSlot);
            if (!dualAlive) {
                // 仅从对侧面板自己的标签组挑选补位；若对侧面板标签全部关闭，平滑收起回单栏
                const dSlotTabs = tabs.filter((t) => t.id !== st.activeTabId && t.pane === dSlot);
                const pick = DS.mru.find((id) => dSlotTabs.some((t) => t.id === id))
                    || (dSlotTabs[dSlotTabs.length - 1] || {}).id || 0;
                if (pick) {
                    DS.lastBoundDualId = pick;
                    B.setDualTab(pick);
                    renderPaneTabStrips();
                    renderDualAll();
                    fetchDualPage({ silent: true });
                } else {
                    DS.lastBoundDualId = 0;
                    DS.layout = "single";
                    savePref();
                    applyLayout({ fetchIfNeeded: false });
                    toast("对侧面板标签已全部关闭，自动切回单栏", "info");
                    return;
                }
            } else if (st.dualTabId !== prevDual || (actTab && st.activeTabId !== prevAct)) {
                DS.lastBoundDualId = st.dualTabId;
                renderPaneTabStrips();
                renderDualAll();
                recomputeAndApplyDiff();
            } else {
                renderPaneTabStrips();
            }
        });
        document.addEventListener("hubdrive:drop", (ev) => handleDropEvent(ev && ev.detail));

        // 监听子视图切换（回收站 / 云下载 / 链接分享 / 最近接收）与页面离开
        const shell = $("#drvShell");
        const page = $("#page-drive");
        if (typeof MutationObserver === "function") {
            const mo = new MutationObserver(checkSuspendState);
            if (shell) mo.observe(shell, { attributes: true, attributeFilter: ["class"] });
            if (page) mo.observe(page, { attributes: true, attributeFilter: ["class"] });
        }

        // 响应式监测：主区宽度变化 & 视口大小变化
        let resizeRaf = 0;
        const onResize = () => {
            if (resizeRaf) return;
            resizeRaf = requestAnimationFrame(() => {
                resizeRaf = 0;
                if (isDualPref() && !DS.suspended) {
                    const nextEff = computeEffectiveLayout();
                    if (nextEff !== DS.eff) applyLayout({ fetchIfNeeded: false });
                    else measureTopOffset();
                }
            });
        };
        window.addEventListener("resize", onResize);
        const mainEl = $(".drive-main");
        if (typeof ResizeObserver === "function" && mainEl) {
            new ResizeObserver(onResize).observe(mainEl);
        }

        // 双栏快捷键（不与 drive.js 现有快捷键冲突）
        document.addEventListener("keydown", (ev) => {
            if (!B.isShortcutActive(ev) || DS.suspended) return;
            const mod = ev.ctrlKey || ev.metaKey;
            const k = ev.key;
            if (k === "Tab" && !mod && !ev.altKey && !ev.shiftKey && isDualEffective()) {
                const ae = document.activeElement;
                const safeFocus = !ae || ae === document.body || ae.tagName === "TR" || !!ae.closest("#drvTblWrap, #dpTblWrap");
                if (safeFocus) {
                    ev.preventDefault();
                    activateDual();
                    return;
                }
            }
            if (ev.altKey && !mod) {
                if (k === "v" || k === "V") { ev.preventDefault(); setLayout("v"); return; }
                if (k === "h" || k === "H") { ev.preventDefault(); setLayout("h"); return; }
                if (k === "s" || k === "S") { if (isDualEffective()) { ev.preventDefault(); swapPositions(); } return; }
                if (k === "l" || k === "L") {
                    if (isDualEffective()) { ev.preventDefault(); $("#dpLockBtn")?.click(); }
                    return;
                }
                if (k === "x" || k === "X") {
                    if (isDualEffective()) { ev.preventDefault(); $("#dpDiffBtn")?.click(); }
                    return;
                }
            }
        });

        bindSplitter();
        document.addEventListener("hubdrive:star", (ev) => {
            if (!isDualEffective()) return;
            const d = ev && ev.detail;
            const v = getDualView();
            if (!d || !v || B.provKeyOf(v.src || { kind: "115" }) !== d.prov) return;
            if (d.resync && v.starMode) {
                fetchDualPage({ silent: true, skipMem: true });
                return;
            }
            const idSet = new Set((d.ids || []).map(String));
            if (v.starMode && !d.star) {
                const beforeLen = (v.items || []).length;
                v.items = (v.items || []).filter((x) => !idSet.has(String(x.id)));
                const removed = Math.max(0, beforeLen - v.items.length);
                v.total = Math.max(0, Number(v.total || 0) - removed);
                if (v.selected instanceof Set) idSet.forEach((id) => v.selected.delete(id));
            }
            renderDualCrumb();
            renderDualTable();
        });
    }

    function init() {
        registerDualActions();
        bindEvents();
        if (H.hydrate) H.hydrate($("#drvTabsBar"));
        if (H.hydrate) H.hydrate($("#drvPaneDual"));
        syncMainNavBaseline();
        DS.suspended = !isDriveVisible() || isSubViewOpen();
        if (isDualPref() && !DS.suspended) {
            // 延后 300ms 启动副栏，优先保证主栏首屏渲染
            setTimeout(() => {
                DS.booted = true;
                checkSuspendState();
                if (!DS.suspended) applyLayout({ fetchIfNeeded: true });
            }, 300);
        } else {
            DS.booted = true;
            updateLayoutControls();
        }
    }

    function getDualTarget() {
        if (!isDualEffective()) return null;
        const view = getDualView();
        if (!view || dualIsVirtual(view)) return null;
        const s = view.src || { kind: "115" };
        const cid = B.folderIdOfView(view);
        const nodes = Array.isArray(view.path) ? view.path.slice() : [];
        let pathStr = "/";
        if (s.kind === "mount") {
            const mp = String(cid || "").replace(/^\/+/, "");
            pathStr = mp ? ("/" + mp) : "/";
        } else if (s.kind === "gd") {
            pathStr = nodes.length ? ("/" + nodes.map((n) => n.name).join("/")) : "/我的云端硬盘";
        } else {
            pathStr = nodes.length ? ("/" + nodes.map((n) => n.name).join("/")) : "/";
        }
        return {
            prov: B.provKeyOf(s),
            kind: s.kind,
            cid,
            src: B.cloneSrc(s),
            path: nodes,
            pathStr,
            label: rootLabelOf(view),
            readOnly: !!(s.kind === "mount" && s.mountReadOnly),
            scope: view.scope || null,
        };
    }

    window.HubDual = {
        isDual: isDualEffective,
        isDualPref,
        mainSlot: () => DS.mainSlot,
        dualBadge,
        getDualTarget,
        setLayout,
        swapPositions,
        showTabInDual,
        dupTabInDual,
        dupTabToOtherPane,
        moveTabToOtherPane,
        activateDual,
        refresh: () => fetchDualPage({ force: true }),
        refreshSilent: (opts) => {
            opts = opts || {};
            const v = getDualView();
            if (v) {
                v.filterLiveDirty = true;
                if (v.filterBaseSnap) v.filterBaseSnap.dirty = true;
                if (opts.skipMem) v.cacheRev = "";
            }
            // M10：筛选态下写后静默刷新不强传 force=true，避免 115 子树退回 live 或挂载丢弃快照重扫
            const useForce = opts.force !== undefined ? !!opts.force : !dualIsFilterOn(v);
            return fetchDualPage({ force: useForce, silent: true, skipMem: !!opts.skipMem });
        },
    };

    init();
})();
