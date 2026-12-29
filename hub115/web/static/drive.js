/* hub115 多云文件浏览（115 主账号实时联动 + Google Drive 只读浏览与纯秒传触发） */
(function () {
    "use strict";
    const H = window.Hub;
    if (!H) return;
    const { $, $$, esc, ic, api, toast, confirmDlg, copyText, fmtBytes, fmtNum, fmtShortTs, go, openMasterModal } = H;

    const VID_EXTS = new Set([".mkv", ".mp4", ".avi", ".mov", ".wmv", ".flv", ".webm", ".ts", ".m2ts", ".iso", ".rmvb", ".m4v", ".mpg", ".mpeg"]);
    const SUB_EXTS = new Set([".srt", ".ass", ".ssa", ".vtt", ".sub", ".sup", ".idx"]);
    const IMG_EXTS = new Set([".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".svg", ".heic"]);
    const ARC_EXTS = new Set([".zip", ".rar", ".7z", ".tar", ".gz", ".xz", ".tgz"]);
    const AUD_EXTS = new Set([".flac", ".mp3", ".aac", ".wav", ".m4a", ".ogg", ".opus", ".ape", ".dsf", ".dff"]);
    const DOC_EXTS = new Set([".nfo", ".txt", ".pdf", ".md", ".doc", ".docx", ".xls", ".xlsx", ".json", ".xml"]);

    const D = {
        // 多云数据源抽象：kind="115" | "p115" | "gd" | "mount"
        src: {
            kind: "115",
            driveId: 0,
            p115Id: 0,
            p115Cid: "0",
            mountId: 0,
            mountKind: "",
            mountPath: "",
            mountReadOnly: false,
            corpus: "my_drive",       // my_drive | shared_drive | shared_with_me | starred | folder
            sharedDriveId: "",
            folderId: "root",
            pageToken: "",
            tokenStack: [],           // 游标分页栈，支持上一页/下一页
            nextPageToken: "",
            gdSharedDrives: [],
            gdSharedNext: "",
        },
        cid: "0",
        path: [],
        page: 1,
        limit: Number(localStorage.getItem("hub115_drv_limit") || 100),
        order: "file_name",
        asc: true,
        total: 0,
        items: [],
        scope: null,
        fromCache: false,
        treeCached: false,
        treeWarming: false,
        treeDirty: false,
        treeReconciling: false,
        treeOversized: false,
        sqliteIndex: false,
        cacheRev: "",
        cachePolicy: null,
        cacheExpiresAt: 0,
        expTimer: null,
        warmTimer: null,
        searchMode: false,
        searchQ: "",
        localFilter: "",
        fileFilter: null,         // null | { type: "video", suffix: "", label: "视频" }
        filterBaseSnap: null,
        filterMeta: null,         // { recursive, source, partial, partialReason, scanning, scan }
        filterPollTimer: null,
        filterLiveDirty: false,
        locateTargetFid: "",
        fetchingPage: false,
        searchAutoTimer: null,
        searchAutoPending: false,
        searchAutoTriggered: false,
        searchBaseSnap: null,
        searchComposing: false,
        mountServerFiltered: false,
        selected: new Set(),
        focusFid: "",
        lastAnchorFid: "",
        // 文件夹内联展开（类 Directory Opus 树形展开 / 平面显示）
        expanded: new Set(),      // 已展开的文件夹 id
        expKids: new Map(),       // 父 id -> { items, count, loading, error, ts }
        expKey: "",               // 展开状态所属目录键（切换目录自动清空）
        expSeq: 0,
        flatMode: false,
        flatBusy: false,
        flatTimer: null,
        fetchedAt: 0,
        shortcuts: null,
        p115Shortcuts: {},
        pins: [],
        cooldownUntil: 0,
        cdTimer: null,
        reqSeq: 0,
        abortCtrl: null,
        // 多目录标签页（最多 10 个，支持跨 115/GD 秒切对照洗版）
        tabs: [],
        activeTabId: 0,
        dualTabId: 0,
        nextTabId: 1,
        // 内部剪贴板（115 跨标签 Ctrl+C / Ctrl+X -> Ctrl+V）
        clip: null,
        // 统计详情与表内大小缓存（key 带 provider 前缀防 115/GD 串号）
        dirSizes: new Map(),
        insCache: new Map(),
        insOpen: false,
        insFid: "",
        insTimer: null,
        insSeq: 0,
        insAbort: null,
        // 115 写操作模态状态
        renItem: null,
        mkdirMode: "mkdir",
        mkdirFids: [],
        mvMode: "move",
        mvFids: [],
        mvItems: [],
        mvBlockedSet: new Set(),
        mvDst: null,
        mvCid: "0",
        mvPath: [],
        mvPathStr: "/",
        mvPage: 1,
        mvTotal: 0,
        mvScope: null,
        mvLoadSeq: 0,
        delFids: [],
        delMode: "delete",
        delDstCid: "",
        delPreview: null,
        delExpectText: "",
        // 115 星标虚拟视图状态（与搜索/筛选并列为第 3 种虚拟列表，支持主号与副号）
        starMode: false,
        starRev: 0,
        starMeta: null,
        starSavedOrder: null,
        starBusyFids: new Set(),
        // 连续滚动 & 虚拟列表状态
        win: window.HubScroll ? window.HubScroll.createWin() : { nextOffset: 0, nextToken: "", hasMore: false, origin: "live", rev: "", state: "idle", err: "", autoPages: 0, dirty: false, seq: 0, lastFetchAt: 0, treeOversized: false, revRestarts: 0, filling: false },
        appendAbort: null,
        idIndex: null,
        diffMap: null,
        diffIncludeNested: false,
        userGestureUntil: 0,
        vlist: null,
        colResizer: null,
        rowsEvtTimer: null,
        // 多视图状态（按标签页独立持久化：list | grid | columns，网格尺寸 sm | md | lg）
        viewMode: localStorage.getItem("hub115_drv_vmode") || "list",
        gridSize: localStorage.getItem("hub115_drv_gsize") || "md",
        colItemCache: new Map(),
        colDirCache: new Map(),  // 分栏子目录短期缓存（与主列表 PAGE_MEM 隔离，写操作 / 刷新时清空）
        colReloadTimer: null,
        colForce: false,
        viewState: "ok",         // ok | loading | error：非 ok 时不得用旧 items 渲染或全选
        lastErr: null,
        renderedVm: "",
        shownProv: "",           // 当前屏幕上条目所属的账号 / 存储
        mvFromCid: "0",
        mvSrcSpec: null,
        delFromCid: "0",
    };

    if (!Number.isFinite(D.limit) || D.limit < 1 || D.limit > 200) D.limit = 100;
    else D.limit = Math.floor(D.limit);
    if (window.HubViews) {
        D.viewMode = window.HubViews.normMode(D.viewMode, true);
        D.gridSize = window.HubViews.normSize(D.gridSize);
    }

    function isGD() { return D.src.kind === "gd"; }
    function isP115() { return D.src.kind === "p115"; }
    function isAny115() { return !isGD() && !isMount(); }
    function p115Base() { return isP115() ? `/api/p115/${D.src.p115Id}` : "/api/drive"; }
    function curShortcuts() { return isP115() ? (D.p115Shortcuts[D.src.p115Id] || null) : D.shortcuts; }
    function isMount() { return D.src.kind === "mount"; }
    function closeRecycleIfOpen() {
        if (window.HubRecycle && typeof window.HubRecycle.close === "function") {
            window.HubRecycle.close();
        }
        if (window.HubLinks && typeof window.HubLinks.close === "function") {
            window.HubLinks.close();
        }
    }
    function isAnySubPaneActive() {
        const rb = !!(window.HubRecycle && window.HubRecycle.isActive && window.HubRecycle.isActive());
        const lk = !!(window.HubLinks && window.HubLinks.isActive && window.HubLinks.isActive());
        return rb || lk;
    }
    function curP115Obj() {
        const C = window.HubClouds;
        return isP115() && C && C.getP115Account ? C.getP115Account(D.src.p115Id) : null;
    }
    function curMountObj() {
        const C = window.HubClouds;
        return isMount() && C ? C.getMount(D.src.mountId) : null;
    }
    function isMountRO() {
        if (!isMount()) return false;
        const m = curMountObj();
        return !!(D.src.mountReadOnly || (m && m.options && m.options.read_only));
    }
    function provKeyOf(src) {
        const s = src || { kind: "115" };
        if (s.kind === "gd") return `gd:${s.driveId}`;
        if (s.kind === "p115") return `p115:${s.p115Id}`;
        if (s.kind === "mount") {
            const C = window.HubClouds;
            const m = C ? C.getMount(s.mountId) : null;
            return `${(m && m.kind) || s.mountKind || "local"}:${s.mountId}`;
        }
        return "115";
    }
    function folderIdOfView(view) {
        const s = (view && view.src) || { kind: "115" };
        if (s.kind === "gd") return String(s.folderId || "root");
        if (s.kind === "p115") return String(s.p115Cid || (view && view.cid) || "0");
        if (s.kind === "mount") return String(s.mountPath || "");
        return String((view && view.cid) || "0");
    }
    function curProvKey() { return provKeyOf(D.src); }
    function dirSizeKey(id) { return `${curProvKey()}:${id}`; }
    function isMediaProbeable(it) {
        if (!it || it.is_dir || it.is_native_doc || it.is_shortcut) return false;
        const e = extOf(it);
        return VID_EXTS.has(e) || AUD_EXTS.has(e);
    }
    const FILTER_LABELS = {
        video: "视频",
        audio: "音频",
        image: "图片",
        doc: "文档",
        software: "软件",
        archive: "压缩包",
        book: "书籍",
    };

    function isFilterOn(v) {
        const f = v && v.fileFilter;
        return !!(f && (f.type || f.suffix));
    }

    function isVirtualList(v) {
        return !!(v && (v.searchMode || isFilterOn(v) || v.starMode));
    }

    function filterKeyOf(v) {
        if (!isFilterOn(v)) return "";
        const f = v.fileFilter;
        return f.type ? ("t:" + f.type) : ("x:" + f.suffix);
    }

    function cloneFileFilter(f) {
        if (!f || (!f.type && !f.suffix)) return null;
        return {
            type: String(f.type || ""),
            suffix: String(f.suffix || ""),
            label: String(f.label || (f.type ? (FILTER_LABELS[f.type] || f.type) : ("." + f.suffix))),
        };
    }

    function isFilterBlockedRoot(v) {
        const view = v || D;
        if (view && view.starMode) return false;
        const s = (view && view.src) || { kind: "115" };
        if (s.kind === "115") return String(view.cid || "0") === "0";
        if (s.kind === "p115") return String(s.p115Cid || view.cid || "0") === "0";
        return false;
    }

    function normalizeClientSuffix(raw) {
        let s = String(raw || "");
        try { s = s.normalize("NFKC"); } catch (_) {}
        s = s.trim();
        if (!s) return { ok: false, error: "请输入文件后缀名" };
        if (s.startsWith(".")) s = s.slice(1);
        s = s.toLowerCase();
        if (!/^[^\s./\\:*?"<>|,;\x00-\x1f]{1,20}$/.test(s)) {
            return { ok: false, error: "仅支持单个 1~20 位后缀名，不能包含点号、空格、逗号或特殊符号" };
        }
        return { ok: true, suffix: s };
    }

    function relNodesOf(it) {
        if (!it) return null;
        if (Array.isArray(it._relNodes)) return it._relNodes;
        if (Array.isArray(it.rel_nodes)) return it.rel_nodes;
        return null;
    }

    function hasKnownPath(it) {
        if (!it) return false;
        if (isMount()) return true;
        if (!isVirtualList(D)) return true;
        return relNodesOf(it) !== null;
    }

    function distinctParentsCount(items) {
        const set = new Set();
        (items || []).forEach((it) => {
            const p = parentCidOf(it);
            if (p !== undefined && p !== null) set.add(String(p));
        });
        return set.size;
    }

    function mediaRefOf(it) {
        const C = window.HubClouds;
        const drv = isGD() && C ? C.getDrive(D.src.driveId) : null;
        const pa = isP115() ? curP115Obj() : null;
        const mt = isMount() && C ? C.getMount(D.src.mountId) : null;
        return {
            provider: curProvKey(),
            fileId: it.id,
            name: it.name,
            path: isMount() ? ("/" + it.id) : (hasKnownPath(it) ? fullPathOf(it) : ""),
            size: Number(it.size || 0),
            label: isGD() ? (drv ? drv.name : "GD") : (isP115() ? (pa ? pa.name : "115") : (isMount() ? (mt ? mt.name : "挂载") : "115")),
        };
    }

    function extOf(it) {
        if (it.ext) return String(it.ext).toLowerCase();
        const nm = String(it.name || "");
        const idx = nm.lastIndexOf(".");
        return idx > 0 ? nm.slice(idx).toLowerCase() : "";
    }

    const SYS_ROOT_FOLDER_ICONS = {
        "手机相册": "folder_photo",
        "云下载": "folder_cloud",
        "最近接收": "folder_recv",
    };

    function isSysRootFolder(it, view) {
        if (!it || !it.is_dir) return false;
        const s = (view && view.src) || D.src;
        if (s.kind === "gd" || s.kind === "mount") return false;
        const fallbackCid = view ? folderIdOfView(view) : (D.cid || "0");
        const pid = String(it.parent_id !== undefined && it.parent_id !== "" ? it.parent_id : fallbackCid);
        return pid === "0" && Object.prototype.hasOwnProperty.call(SYS_ROOT_FOLDER_ICONS, String(it.name || ""));
    }

    function itemIcon(it, view) {
        if (it.is_dir) {
            if (isSysRootFolder(it, view)) {
                return `<span class="drv-ic dir">${ic(SYS_ROOT_FOLDER_ICONS[it.name])}</span>`;
            }
            return `<span class="drv-ic dir">${ic("folder")}</span>`;
        }
        const e = extOf(it);
        if (VID_EXTS.has(e)) return `<span class="drv-ic vid">${ic("film")}</span>`;
        if (SUB_EXTS.has(e)) return `<span class="drv-ic sub">${ic("subtitles")}</span>`;
        if (IMG_EXTS.has(e)) return `<span class="drv-ic img">${ic("image")}</span>`;
        if (ARC_EXTS.has(e)) return `<span class="drv-ic arc">${ic("archive")}</span>`;
        return `<span class="drv-ic oth">${ic("file")}</span>`;
    }

    function itemTypeLabel(it) {
        if (it.is_dir) return "文件夹";
        if (it.is_native_doc) return "Google 文档";
        if (it.is_shortcut) return "快捷方式";
        const e = extOf(it);
        const tag = e ? e.slice(1).toUpperCase() : "";
        if (VID_EXTS.has(e)) return tag ? `${tag} 视频` : "视频";
        if (SUB_EXTS.has(e)) return tag ? `${tag} 字幕` : "字幕";
        if (IMG_EXTS.has(e)) return tag ? `${tag} 图片` : "图片";
        if (ARC_EXTS.has(e)) return tag ? `${tag} 压缩包` : "压缩包";
        if (AUD_EXTS.has(e)) return tag ? `${tag} 音频` : "音频";
        if (DOC_EXTS.has(e)) return tag ? `${tag} 文档` : "文档";
        return tag ? `${tag} 文件` : "文件";
    }

    function fmtFullTs(ts) {
        ts = Number(ts || 0);
        if (!ts) return "—";
        const d = new Date(ts * 1000);
        if (isNaN(d.getTime())) return "—";
        const p = (n) => String(n).padStart(2, "0");
        return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
    }

    function fmtPlayLong(sec) {
        sec = Math.max(0, Math.round(Number(sec || 0)));
        if (!sec) return "";
        const h = Math.floor(sec / 3600);
        const m = Math.floor((sec % 3600) / 60);
        const s = sec % 60;
        const p = (n) => String(n).padStart(2, "0");
        return h > 0 ? `${h}:${p(m)}:${p(s)}` : `${m}:${p(s)}`;
    }

    function curPathPrefix() {
        if (!D.path || !D.path.length) return "/";
        return "/" + D.path.map((n) => n.name).join("/");
    }

    function fullPathOf(it) {
        if (isMount()) return "/" + String((it && it.id) || "").replace(/^\/+/, "");
        const p = curPathPrefix();
        const rn = relNodesOf(it);
        if (isVirtualList(D) && rn === null) return "";
        const rel = rn ? rn.map((n) => "/" + n.name).join("") : "";
        return (p === "/" ? "" : p) + rel + "/" + it.name;
    }

    // 条目完整路径节点（兼容展开子行与筛选 rel_nodes）
    function pathNodesOf(it) {
        const rn = relNodesOf(it) || [];
        return [...(D.path || []), ...rn.map((n) => ({ cid: String(n.cid || n.id || ""), name: String(n.name || "") })), { cid: it.id, name: it.name }];
    }

    // ============================================================ 文件筛选（共享 3×3 面板与后缀名弹窗）
    let _fltPopOwner = null; // { anchorEl, currentFilter, hint, onPick }
    let _suffixOnApply = null;

    function closeFilterPop() {
        const pop = $("#drvFilterPop");
        if (!pop || !pop.classList.contains("show")) return false;
        pop.classList.remove("show");
        if (_fltPopOwner && _fltPopOwner.anchorEl) {
            _fltPopOwner.anchorEl.setAttribute("aria-expanded", "false");
        }
        _fltPopOwner = null;
        return true;
    }

    function openFilterPopover(anchorEl, opts) {
        opts = opts || {};
        const pop = $("#drvFilterPop");
        if (!pop || !anchorEl) return;
        if (pop.classList.contains("show") && _fltPopOwner && _fltPopOwner.anchorEl === anchorEl) {
            closeFilterPop();
            return;
        }
        closeCtxMenu();
        closeMoreMenu();
        closeTabCtxMenu();
        if (window.HubViews && window.HubViews.closeViewPop) window.HubViews.closeViewPop();
        _fltPopOwner = {
            anchorEl,
            currentFilter: cloneFileFilter(opts.currentFilter),
            onPick: typeof opts.onPick === "function" ? opts.onPick : null,
        };
        const cur = _fltPopOwner.currentFilter;
        const hintEl = $("#drvFilterPopHint");
        if (hintEl) hintEl.textContent = String(opts.hint || "当前目录及子目录");
        $$("#drvFilterGrid button[data-ft]").forEach((b) => {
            const ft = b.dataset.ft;
            const active = ft === "all"
                ? !cur
                : (ft === "other" ? !!(cur && cur.suffix) : !!(cur && cur.type === ft));
            b.classList.toggle("on", active);
        });
        pop.classList.add("show");
        anchorEl.setAttribute("aria-expanded", "true");
        const r = anchorEl.getBoundingClientRect();
        const pw = pop.offsetWidth || 304;
        const ph = pop.offsetHeight || 168;
        const left = Math.min(window.innerWidth - pw - 8, Math.max(8, r.right - pw));
        const top = (r.bottom + 6 + ph <= window.innerHeight - 8)
            ? (r.bottom + 6)
            : Math.max(8, r.top - ph - 6);
        pop.style.left = left + "px";
        pop.style.top = top + "px";
    }

    function openSuffixModal(initSuffix, onApply) {
        _suffixOnApply = typeof onApply === "function" ? onApply : null;
        const inp = $("#drvSuffixInp");
        const errEl = $("#drvSuffixErr");
        if (inp) inp.value = String(initSuffix || "");
        if (errEl) { errEl.textContent = ""; errEl.hidden = true; }
        $("#drvSuffixModal").classList.add("show");
        setTimeout(() => { if (inp) { inp.focus(); inp.select(); } }, 40);
    }

    function submitSuffixModal() {
        const inp = $("#drvSuffixInp");
        const errEl = $("#drvSuffixErr");
        const res = normalizeClientSuffix(inp ? inp.value : "");
        if (!res.ok) {
            if (errEl) { errEl.textContent = res.error; errEl.hidden = false; }
            if (inp) inp.focus();
            return;
        }
        if (errEl) { errEl.textContent = ""; errEl.hidden = true; }
        $("#drvSuffixModal").classList.remove("show");
        const cb = _suffixOnApply;
        _suffixOnApply = null;
        if (cb) cb({ type: "", suffix: res.suffix, label: "." + res.suffix });
    }

    function cancelFilterPollTimer() {
        if (D.filterPollTimer) {
            clearTimeout(D.filterPollTimer);
            D.filterPollTimer = null;
        }
    }

    function clearMainFilterStateOnly() {
        cancelFilterPollTimer();
        D.fileFilter = null;
        D.filterBaseSnap = null;
        D.filterMeta = null;
        D.filterLiveDirty = false;
    }

    function renderMainFilterUi() {
        const pill = $("#drvFilterPill");
        const pillTxt = $("#drvFilterPillTxt");
        const btn = $("#drvFilterBtn");
        const blocked = isFilterBlockedRoot(D);
        const on = isFilterOn(D);
        if (pill) {
            pill.hidden = !on;
            if (on && pillTxt) {
                pillTxt.textContent = D.fileFilter.label;
                pill.title = `当前筛选：${D.fileFilter.label}（点击 × 清除）`;
            }
        }
        if (btn) {
            btn.classList.toggle("on", on);
            btn.classList.toggle("is-disabled", blocked);
            btn.disabled = blocked;
            btn.title = blocked
                ? "115 根目录不支持全盘递归筛选，请先进入子目录"
                : (on ? `文件筛选：${D.fileFilter.label} (Shift+F)` : "文件筛选 (Shift+F)");
        }
    }

    function captureFilterBaseSnap() {
        if (D.filterBaseSnap) return;
        // M5：仅在当前目录已完成加载时记录基线，避免加载中切筛选把上一目录条目错存为当前目录基线
        if (D.fetchingPage || D.viewState !== "ok" || D.shownProv !== curProvKey()) return;
        const wrap = $("#drvTblWrap");
        D.filterBaseSnap = {
            provKey: curProvKey(),
            cid: folderIdOfView(D),
            order: D.order || "file_name",
            asc: D.asc !== false,
            page: Math.max(1, Number(D.page || 1)),
            items: Array.isArray(D.items) ? D.items.slice() : [],
            total: Number(D.total || 0),
            path: Array.isArray(D.path) ? D.path.map((n) => ({ cid: n.cid, name: n.name })) : [],
            scope: D.scope || null,
            fromCache: !!D.fromCache,
            treeCached: !!D.treeCached,
            treeOversized: !!D.treeOversized,
            sqliteIndex: !!D.sqliteIndex,
            cacheRev: D.cacheRev || "",
            cachePolicy: D.cachePolicy || null,
            cacheExpiresAt: Number(D.cacheExpiresAt || 0),
            expanded: new Set(D.expanded),
            expKids: new Map(D.expKids),
            expKey: D.expKey || "",
            flatMode: !!D.flatMode,
            scrollTop: wrap ? wrap.scrollTop : 0,
            win: window.HubScroll ? window.HubScroll.cloneWin(D.win) : null,
            dirty: false,
        };
    }

    function restoreFilterBaseSnap() {
        const s = D.filterBaseSnap;
        if (!s || s.dirty || D.filterLiveDirty) {
            D.filterBaseSnap = null;
            return false;
        }
        // M2/M3：核对存储/目录/排序一致，防止排序改动后恢复旧序数据
        if (s.provKey !== curProvKey() || s.cid !== folderIdOfView(D) || s.order !== (D.order || "file_name") || s.asc !== (D.asc !== false)) {
            D.filterBaseSnap = null;
            return false;
        }
        // M4：恢复前先作废并中止在途筛选请求，防止在途错误抹掉刚恢复的目录
        D.reqSeq++;
        D.fetchingPage = false;
        if (D.abortCtrl) { try { D.abortCtrl.abort(); } catch (_) {} D.abortCtrl = null; }
        abortMainAppend();
        D.page = s.page;
        D.items = s.items.slice();
        D.total = s.total;
        D.path = s.path.map((n) => ({ cid: n.cid, name: n.name }));
        D.scope = s.scope;
        D.fromCache = s.fromCache;
        D.treeCached = s.treeCached;
        D.treeOversized = !!s.treeOversized;
        D.sqliteIndex = s.sqliteIndex;
        D.cacheRev = s.cacheRev;
        D.cachePolicy = s.cachePolicy;
        D.cacheExpiresAt = s.cacheExpiresAt;
        D.expanded = new Set(s.expanded);
        D.expKids = new Map(s.expKids);
        D.expKey = s.expKey;
        D.flatMode = s.flatMode;
        if (s.win && window.HubScroll) D.win = window.HubScroll.cloneWin(s.win);
        invalidateItemIndex();
        const savedTop = Number(s.scrollTop || 0);
        D.filterBaseSnap = null;
        D.filterLiveDirty = false;
        syncActiveTabMeta();
        renderAll();
        const wrap = $("#drvTblWrap");
        if (wrap) {
            wrap.scrollTop = savedTop;
            if (D.vlist) D.vlist.refresh();
            requestAnimationFrame(syncMainFloatNav);
        }
        return true;
    }

    function applyMainFilter(spec) {
        if (!spec || (!spec.type && !spec.suffix)) {
            clearMainFilter();
            return;
        }
        if (isFilterBlockedRoot(D)) {
            toast("115 根目录不支持全盘递归筛选，请先进入子目录", "info");
            return;
        }
        cancelFilterPollTimer();
        cancelSearchAutoTimer();
        if (D.searchMode) {
            D.searchMode = false;
            D.searchQ = "";
            D.searchAutoTriggered = false;
            if (D.searchBaseSnap && !D.filterBaseSnap) {
                D.filterBaseSnap = Object.assign({ dirty: false, scrollTop: 0 }, D.searchBaseSnap);
            }
            D.searchBaseSnap = null;
            D.localFilter = "";
            const sInp = $("#drvSearchInp");
            const sClr = $("#drvSearchClr");
            if (sInp) sInp.value = "";
            if (sClr) sClr.style.display = "none";
        }
        if (!D.filterBaseSnap) captureFilterBaseSnap();
        if (D.flatMode || D.expanded.size > 0) resetExpand();
        D.fileFilter = cloneFileFilter(spec);
        D.filterMeta = null;
        D.page = 1;
        if (isGD()) {
            D.src.pageToken = "";
            D.src.tokenStack = [];
            D.src.nextPageToken = "";
        }
        D.selected.clear();
        D.focusFid = "";
        D.lastAnchorFid = "";
        renderMainFilterUi();
        syncActiveTabMeta();
        fetchPage({ force: false });
    }

    function clearMainFilter() {
        if (!isFilterOn(D)) return;
        cancelFilterPollTimer();
        D.fileFilter = null;
        D.filterMeta = null;
        D.selected.clear();
        D.focusFid = "";
        D.lastAnchorFid = "";
        renderMainFilterUi();
        if (restoreFilterBaseSnap()) return;
        D.filterBaseSnap = null;
        D.filterLiveDirty = false;
        D.page = 1;
        if (isGD()) {
            D.src.pageToken = "";
            D.src.tokenStack = [];
            D.src.nextPageToken = "";
        }
        syncActiveTabMeta();
        fetchPage({ force: false });
    }

    function afterFilterWrite(opts) {
        opts = opts || {};
        D.filterLiveDirty = true;
        if (D.filterBaseSnap) D.filterBaseSnap.dirty = true;
        if (!isFilterOn(D)) return false;
        const src = D.filterMeta && D.filterMeta.source;
        if (src === "tree" || src === "scan") {
            // 本地子树/扫描快照直接重新拉取本地结果（0 云端 API）
            return false;
        }
        if (src !== "live") return false;
        if (Array.isArray(opts.removedIds) && opts.removedIds.length) {
            const rm = new Set(opts.removedIds.map((x) => String(x)));
            const before = D.items.length;
            D.items = D.items.filter((it) => !rm.has(String(it.id)));
            const diff = before - D.items.length;
            if (diff > 0) {
                D.total = Math.max(D.items.length, Number(D.total || 0) - diff);
                if (D.win) D.win.nextOffset = Math.max(0, Number(D.win.nextOffset || 0) - diff);
                invalidateItemIndex();
                renderTable();
                renderHeadStat();
                renderPager();
                renderActionState();
            }
            return true;
        }
        if (opts.renamedId && opts.newName) {
            const rid = String(opts.renamedId);
            const it = D.items.find((x) => String(x.id) === rid);
            if (!it) return true;
            if (D.fileFilter && D.fileFilter.suffix) {
                const idx = opts.newName.lastIndexOf(".");
                const newExt = idx > 0 ? opts.newName.slice(idx + 1).toLowerCase() : "";
                if (newExt !== D.fileFilter.suffix) {
                    D.items = D.items.filter((x) => String(x.id) !== rid);
                    D.total = Math.max(D.items.length, Number(D.total || 0) - 1);
                    if (D.win) D.win.nextOffset = Math.max(0, Number(D.win.nextOffset || 0) - 1);
                } else {
                    it.name = opts.newName;
                    it.ext = "." + newExt;
                }
                invalidateItemIndex();
                renderTable();
                renderHeadStat();
                renderPager();
                renderActionState();
                return true;
            }
            if (opts.extChanged) return false;
            it.name = opts.newName;
            invalidateItemIndex();
            renderTable();
            renderActionState();
            return true;
        }
        return false;
    }

    function locateItemParent(it) {
        if (!it) return;
        let pid = "";
        if (isMount()) {
            const rel = String(it.id || "").replace(/^\/+/, "");
            const idx = rel.lastIndexOf("/");
            pid = idx > 0 ? rel.slice(0, idx) : "";
        } else if (isGD()) {
            pid = String(it.parent_id || (Array.isArray(it.parents) && it.parents[0]) || "");
            if (!pid) { toast("无法确定该文件的父目录", "info"); return; }
        } else {
            pid = String(it.parent_id || "");
            if (!pid) { toast("无法确定该文件的父目录", "info"); return; }
        }
        D.locateTargetFid = String(it.id || "");
        enterDir(pid);
    }

    function updateHash() {
        let h = "#drive";
        if (isGD()) {
            h = `#drive/gd/${D.src.driveId}/${encodeURIComponent(D.src.folderId || "root")}`;
        } else if (D.starMode && !isMount()) {
            h = isP115() ? `#drive/star/p/${D.src.p115Id}` : "#drive/star";
        } else if (isP115()) {
            h = `#drive/p/${D.src.p115Id}/${encodeURIComponent(D.src.p115Cid || "0")}`;
        } else if (isMount()) {
            h = `#drive/m/${D.src.mountId}/${encodeURIComponent(D.src.mountPath || "")}`;
        } else {
            h = D.page > 1 ? `#drive/${D.cid}/${D.page}` : (D.cid !== "0" ? `#drive/${D.cid}` : "#drive");
        }
        if (location.hash !== h) history.replaceState(null, "", h);
        if (H.saveLastRoute) H.saveLastRoute(h.slice(1));
    }

    // ============================================================ 多云切换栏
    function renderCloudList() {
        const listEl = $("#drvCloudList");
        if (!listEl) return;
        const C = window.HubClouds;
        const drives = C ? C.getDrives() : [];
        const p115Accounts = C && C.getP115Accounts ? C.getP115Accounts() : [];
        const mounts = C && C.getMounts ? C.getMounts() : [];
        const s115 = D.shortcuts || {};
        const p115 = s115.profile || {};
        const on115 = !isGD() && !isP115() && !isMount();

        let html = `<div class="drv-cloud-item ${on115 ? "on" : ""}" data-clsrc="115">
            <div class="drv-cloud-ic p115-ic"><img src="/static/icon-115.svg?v=1" alt="115" class="p115-logo"></div>
            <div class="drv-cloud-meta">
                <div class="drv-cloud-name"><span class="cl-dot ${s115.configured ? "ok" : "err"}"></span><span>115 主账号</span></div>
                <div class="drv-cloud-sub"><span>${esc(p115.user_name || (s115.configured ? (p115.uid_masked || "已登录") : "未登录"))}</span></div>
            </div>
            <button class="drv-cloud-gear" type="button" data-clcfg="115" title="查看 115 主账号详情">${ic("settings")}</button>
        </div>`;

        for (const a of p115Accounts) {
            const on = isP115() && Number(D.src.p115Id) === Number(a.id);
            const dotCls = C ? C.statusDotCls(a.status) : "unk";
            const subTxt = a.user_name || a.uid_masked || (a.status === "error" ? "凭据异常" : "已连接");
            const tipParts = [a.name];
            if (a.user_name && a.user_name !== a.name) tipParts.push(a.user_name);
            if (a.vip_label) tipParts.push(a.vip_label);
            if (a.space_total > 0) tipParts.push(`剩 ${fmtBytes(a.space_remain)} / ${fmtBytes(a.space_total)}`);
            html += `<div class="drv-cloud-item ${on ? "on" : ""}" data-clsrc="p115" data-p115id="${a.id}" title="${esc(tipParts.join(" · "))}">
                <div class="drv-cloud-ic p115-ex-ic"><img src="/static/icon-115.svg?v=1" alt="115" class="p115-logo"></div>
                <div class="drv-cloud-meta">
                    <div class="drv-cloud-name"><span class="cl-dot ${dotCls}"></span><span>${esc(a.name)}</span></div>
                    <div class="drv-cloud-sub"><span class="cl-ptag p115-ex">115</span><span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(subTxt)}</span></div>
                </div>
                <button class="drv-cloud-gear" type="button" data-clcfg="p115" data-p115id="${a.id}" title="查看账号信息与设置">${ic("settings")}</button>
            </div>`;
        }

        for (const drv of drives) {
            const on = isGD() && Number(D.src.driveId) === Number(drv.id);
            const dotCls = C ? C.statusDotCls(drv.status) : "unk";
            const ptag = C ? C.gdBadgeHtml(drv) : "";
            html += `<div class="drv-cloud-item ${on ? "on" : ""}" data-clsrc="gd" data-clid="${drv.id}" title="${esc(drv.email || drv.name)}">
                <div class="drv-cloud-ic">${C ? C.GD_SVG : ic("cloud")}</div>
                <div class="drv-cloud-meta">
                    <div class="drv-cloud-name"><span class="cl-dot ${dotCls}"></span><span>${esc(drv.name)}</span></div>
                    <div class="drv-cloud-sub">${ptag}${drv.email ? `<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(drv.email)}</span>` : ""}</div>
                </div>
                <button class="drv-cloud-gear" type="button" data-clcfg="gd" data-clid="${drv.id}" title="配置云盘与代理">${ic("settings")}</button>
            </div>`;
        }
        if (mounts.length > 0) {
            html += `<div class="drv-sec-title drv-local-sec"><span>本地存储</span><span class="drv-sec-cnt">${mounts.length}</span></div>`;
            for (const m of mounts) {
                const on = isMount() && Number(D.src.mountId) === Number(m.id);
                const dotCls = C ? C.statusDotCls(m.status) : "unk";
                const bdg = C && C.mountBadgeHtml ? C.mountBadgeHtml(m) : "";
                const sum = C && C.mountSummary ? C.mountSummary(m) : "";
                const icHtml = C && C.mountIconHtml ? C.mountIconHtml(m) : ic("folder");
                html += `<div class="drv-cloud-item ${on ? "on" : ""}" data-clsrc="mount" data-mtid="${m.id}" title="${esc(sum || m.name)}">
                    <div class="drv-cloud-ic mt-${esc(m.kind)}">${icHtml}</div>
                    <div class="drv-cloud-meta">
                        <div class="drv-cloud-name"><span class="cl-dot ${dotCls}"></span><span>${esc(m.name)}</span></div>
                        <div class="drv-cloud-sub">${bdg}<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(sum)}</span></div>
                    </div>
                    <button class="drv-cloud-gear" type="button" data-clcfg="mount" data-mtid="${m.id}" title="配置挂载存储">${ic("settings")}</button>
                </div>`;
            }
        }
        listEl.innerHTML = html;
    }

    function syncSourceChrome() {
        const gd = isGD();
        const mt = isMount();
        $("#drvShell").classList.toggle("mode-gd", gd);
        $("#drvShell").classList.toggle("mode-mount", mt);
        $("#drv115Nav").style.display = (gd || mt) ? "none" : "";
        const isAny115Now = !gd && !mt;
        const stSc = $("#drvStarShortcut");
        if (stSc) stSc.style.display = isAny115Now ? "" : "none";
        const offSc = $("#drvOfflineShortcut");
        if (offSc) offSc.style.display = isAny115Now ? "" : "none";
        const shSc = $("#drvShareShortcut");
        if (shSc) shSc.style.display = isAny115Now ? "" : "none";
        const rcSc = $("#drvRecvShortcut");
        if (rcSc) rcSc.style.display = isAny115Now ? "" : "none";
        $("#drvGdNav").style.display = gd ? "" : "none";
        $("#drvGdRapidCurBtn").style.display = gd ? "" : "none";
        const gt = $("#drvGlobalTools");
        if (gt) gt.style.display = gd ? "" : "none";
        $("#drvSearchInp").placeholder = (isAny115Now && D.starMode)
            ? "搜索星标文件名…"
            : (mt ? "搜索当前目录文件名…" : (gd ? "过滤当前页文件名…" : "过滤当前页 · 无结果自动云搜…"));
        renderCloudList();
        renderTabs();
        renderActionState();
    }

    // 切换账号 / 存储后立即撤下旧来源的条目与选择，避免等待期间把旧条目的操作发往新账号
    function dropForeignRows() {
        if (!D.shownProv || D.shownProv === curProvKey()) return;
        D.shownProv = "";
        D.items = [];
        D.total = 0;
        invalidateItemIndex();
        D.selected.clear();
        D.focusFid = "";
        D.lastAnchorFid = "";
        renderSkeleton();
        renderActionState();
    }

    function enterStarView() {
        if (!isAny115()) return;
        closeRecycleIfOpen();
        closeFilterPop();
        cancelSearchAutoTimer();
        clearMainFilterStateOnly();
        if (D.flatMode || D.expanded.size > 0) resetExpand();
        if (D.insTimer) { clearTimeout(D.insTimer); D.insTimer = null; }
        if (D.insAbort) { try { D.insAbort.abort(); } catch (_) {} D.insAbort = null; }
        if (!D.starMode) {
            D.starSavedOrder = { order: D.order || "file_name", asc: D.asc !== false };
            D.order = "star_time";
            D.asc = false;
        }
        D.starMode = true;
        D.cid = "0";
        if (isP115()) D.src.p115Cid = "0";
        D.path = [];
        D.page = 1;
        D.searchMode = false;
        D.searchQ = "";
        D.localFilter = "";
        D.starServerFiltered = false;
        D.searchAutoTriggered = false;
        D.searchBaseSnap = null;
        const sInp = $("#drvSearchInp");
        const sClr = $("#drvSearchClr");
        if (sInp) sInp.value = "";
        if (sClr) sClr.style.display = "none";
        $("#drvShell").classList.remove("rail-open");
        syncSourceChrome();
        fetchPage();
    }

    function leaveStarView() {
        if (!D.starMode) return;
        D.starMode = false;
        D.starMeta = null;
        D.starServerFiltered = false;
        if (D.starSavedOrder) {
            D.order = D.starSavedOrder.order || "file_name";
            D.asc = D.starSavedOrder.asc !== false;
            D.starSavedOrder = null;
        } else if (D.order === "star_time") {
            D.order = "file_name";
            D.asc = true;
        }
    }

    async function switchSource(target) {
        const keepStar = !!(D.starMode && (!target || target.kind === "115" || target.kind === "p115") && !(target && (target.cid || target.p115Cid)));
        if (!keepStar) leaveStarView();
        closeRecycleIfOpen();
        cancelSearchAutoTimer();
        D.searchAutoTriggered = false;
        D.searchBaseSnap = null;
        D.mountServerFiltered = false;
        if (D.warmTimer) { clearTimeout(D.warmTimer); D.warmTimer = null; }
        D.colItemCache.clear();
        D.colDirCache.clear();
        // P1-6: 离开主账号视图前保存主号位置，切回时完整还原，避免把其他账号 cid 发往主号 API
        if (D.src.kind === "115") {
            D.masterSnap = {
                cid: String(D.cid || "0"),
                page: Math.max(1, Number(D.page || 1)),
                path: Array.isArray(D.path) ? D.path.slice() : [],
            };
        }
        if (!target || target.kind === "115") {
            const wasOther = D.src.kind !== "115";
            D.src.kind = "115";
            D.src.driveId = 0;
            D.src.p115Id = 0;
            D.src.p115Cid = "0";
            D.src.mountId = 0;
            D.src.mountKind = "";
            D.src.mountPath = "";
            D.src.mountReadOnly = false;
            if (target && target.cid !== undefined) {
                D.cid = String(target.cid || "0");
                D.page = 1;
                D.path = [];
            } else if (wasOther) {
                const ms = D.masterSnap || { cid: "0", page: 1, path: [] };
                D.cid = String(ms.cid || "0");
                D.page = Math.max(1, Number(ms.page || 1));
                D.path = Array.isArray(ms.path) ? ms.path.slice() : [];
            }
            D.searchMode = false;
            D.searchQ = "";
            D.localFilter = "";
            clearMainFilterStateOnly();
            $("#drvSearchInp").value = "";
            $("#drvSearchClr").style.display = "none";
            syncSourceChrome();
            dropForeignRows();
            await loadShortcuts().catch(() => {});
            await fetchPage();
            return;
        }
        if (target.kind === "p115") {
            const aid = Number(target.p115Id || 0);
            const C = window.HubClouds;
            const acc = C && C.getP115Account ? C.getP115Account(aid) : null;
            if (!acc) { toast("未找到该 115 账号配置", "err"); return; }
            D.src.kind = "p115";
            D.src.driveId = 0;
            D.src.p115Id = aid;
            D.src.p115Cid = String(target.p115Cid || "0");
            D.src.mountId = 0;
            D.src.mountKind = "";
            D.src.mountPath = "";
            D.src.mountReadOnly = false;
            D.cid = D.src.p115Cid;
            D.page = 1;
            D.searchMode = false;
            D.searchQ = "";
            D.localFilter = "";
            clearMainFilterStateOnly();
            $("#drvSearchInp").value = "";
            $("#drvSearchClr").style.display = "none";
            syncSourceChrome();
            dropForeignRows();
            await loadShortcuts().catch(() => {});
            await fetchPage();
            return;
        }
        if (target.kind === "mount") {
            const mid = Number(target.mountId || 0);
            const C = window.HubClouds;
            const m = C && C.getMount ? C.getMount(mid) : null;
            if (!m) { toast("未找到该挂载存储配置", "err"); return; }
            D.src.kind = "mount";
            D.src.driveId = 0;
            D.src.p115Id = 0;
            D.src.p115Cid = "0";
            D.src.mountId = mid;
            D.src.mountKind = m.kind || "local";
            D.src.mountPath = String(target.mountPath || "");
            D.src.mountReadOnly = !!(m.options && m.options.read_only);
            D.page = 1;
            D.searchMode = false;
            D.searchQ = "";
            D.localFilter = "";
            clearMainFilterStateOnly();
            $("#drvSearchInp").value = "";
            $("#drvSearchClr").style.display = "none";
            syncSourceChrome();
            await fetchPage();
            return;
        }
        const did = Number(target.driveId || 0);
        const C = window.HubClouds;
        const drv = C ? C.getDrive(did) : null;
        if (!drv) {
            toast("未找到该 Google Drive 配置", "err");
            return;
        }
        D.src.kind = "gd";
        D.src.driveId = did;
        D.src.p115Id = 0;
        D.src.p115Cid = "0";
        D.src.mountId = 0;
        D.src.mountKind = "";
        D.src.mountPath = "";
        D.src.mountReadOnly = false;
        D.src.corpus = target.corpus || drv.root_kind || "my_drive";
        D.src.sharedDriveId = target.sharedDriveId || (D.src.corpus === "shared_drive" ? (drv.root_id || "") : "");
        D.src.folderId = target.folderId || (drv.root_id || "root");
        D.src.pageToken = "";
        D.src.tokenStack = [];
        D.src.nextPageToken = "";
        D.src.gdSharedDrives = [];
        D.src.gdSharedNext = "";
        D.page = 1;
        D.searchMode = false;
        D.searchQ = "";
        D.localFilter = "";
        clearMainFilterStateOnly();
        $("#drvSearchInp").value = "";
        $("#drvSearchClr").style.display = "none";
        syncSourceChrome();
        renderGdRailHeader(drv);
        loadGdRoots(did, { refresh: false }).catch(() => {});
        await fetchPage();
    }

    function renderGdRailHeader(drv) {
        if (!drv) return;
        const C = window.HubClouds;
        $("#drvGdHead").innerHTML = `
            <div class="drv-gd-head-txt">
                <b title="${esc(drv.name)}">${esc(drv.name)}</b>
                <span title="${esc(drv.email || "")}">${esc(drv.email || "未测试获取邮箱")}</span>
            </div>
            <button class="drv-ins-mini-btn" type="button" id="drvGdCfgQuick" title="云盘与代理配置">${ic("settings")}</button>`;
        const qb = $("#drvGdCfgQuick");
        if (qb && C) qb.onclick = () => C.openGDriveModal(drv.id);

        const q = drv.quota || {};
        if (q.limit > 0) {
            const pct = Math.min(100, Math.round((q.used / q.limit) * 100));
            $("#drvGdSpacePct").textContent = pct + "%";
            $("#drvGdSpaceBar").style.width = pct + "%";
            $("#drvGdSpaceSub").textContent = `已用 ${fmtBytes(q.used)} / 共 ${fmtBytes(q.limit)}`;
            $("#drvGdSpaceBox").style.display = "";
        } else if (q.used > 0) {
            $("#drvGdSpacePct").textContent = "∞";
            $("#drvGdSpaceBar").style.width = "18%";
            $("#drvGdSpaceSub").textContent = `已用 ${fmtBytes(q.used)}（团队/不限配额）`;
            $("#drvGdSpaceBox").style.display = "";
        } else {
            $("#drvGdSpaceBox").style.display = "none";
        }
    }

    async function loadGdRoots(driveId, opts) {
        opts = opts || {};
        const pt = opts.pageToken || "";
        const rf = !!opts.refresh;
        const d = await api(`/api/gd/${driveId}/roots?page_token=${encodeURIComponent(pt)}${rf ? "&refresh=1" : ""}`);
        if (!isGD() || Number(D.src.driveId) !== Number(driveId)) return;
        const incoming = d.shared_drives || [];
        if (pt) D.src.gdSharedDrives = D.src.gdSharedDrives.concat(incoming);
        else D.src.gdSharedDrives = incoming;
        D.src.gdSharedNext = d.next_page_token || "";
        renderGdSharedList();
    }

    function renderGdSharedList() {
        const list = D.src.gdSharedDrives || [];
        $("#drvGdSharedCnt").textContent = String(list.length) + (D.src.gdSharedNext ? "+" : "");
        const el = $("#drvGdSharedList");
        if (!list.length) {
            el.innerHTML = `<div class="hint" style="padding:6px 10px">暂无共享云端硬盘</div>`;
            return;
        }
        el.innerHTML = list.map((sd) => {
            const on = D.src.corpus === "shared_drive" && D.src.sharedDriveId === sd.id;
            return `<button class="drv-nav-item ${on ? "on" : ""}" type="button" data-gdsd="${esc(sd.id)}" title="${esc(sd.name)}">
                <span class="drv-mdot"></span>
                <span class="drv-mlbl">${esc(sd.name)}</span>
            </button>`;
        }).join("") + (D.src.gdSharedNext
            ? `<button class="drv-nav-item" type="button" id="drvGdSharedMore" style="justify-content:center;color:var(--primary-2)">加载更多共享盘…</button>`
            : "");
        highlightGdSpaces();
    }

    function highlightGdSpaces() {
        $$("#drvGdSpaces button[data-gdspace]").forEach((b) => {
            b.classList.toggle("on", b.dataset.gdspace === D.src.corpus);
        });
        $$("#drvGdSharedList button[data-gdsd]").forEach((b) => {
            b.classList.toggle("on", D.src.corpus === "shared_drive" && b.dataset.gdsd === D.src.sharedDriveId);
        });
    }

    // ============================================================ 风控冷却倒计时
    function setCooldown(sec) {
        sec = Number(sec || 0);
        if (sec <= 0) {
            D.cooldownUntil = 0;
            if (D.cdTimer) { clearInterval(D.cdTimer); D.cdTimer = null; }
            $("#drvCooldownBanner").style.display = "none";
            return;
        }
        D.cooldownUntil = Date.now() + sec * 1000;
        const tick = () => {
            const rem = Math.ceil((D.cooldownUntil - Date.now()) / 1000);
            const el = $("#drvCooldownBanner");
            if (rem <= 0) { setCooldown(0); return; }
            el.style.display = "flex";
            el.innerHTML = `<span>115 触发风控冷却，请 <b>${rem}</b> 秒后再操作</span>`;
        };
        tick();
        if (!D.cdTimer) D.cdTimer = setInterval(tick, 1000);
    }

    // ============================================================ 115 快捷栏 & 账号浮窗
    async function loadShortcuts() {
        const px = isP115();
        const targetId = px ? D.src.p115Id : 0;
        const d = await api(px ? `/api/p115/${targetId}/shortcuts` : "/api/drive/shortcuts");
        if (px) {
            D.p115Shortcuts[targetId] = d;
            if (!isP115() || D.src.p115Id !== targetId) return;
        } else {
            D.shortcuts = d;
            if (isP115()) return;
        }
        const pf = d.profile || {};
        const displayNick = pf.user_name || (d.configured ? (d.provider_label || "115 网盘") : "尚未登录");
        $("#drvProvName").textContent = px ? ((curP115Obj() && curP115Obj().name) || displayNick) : displayNick;
        $("#drvProvSub").textContent = d.configured
            ? (px ? (`${pf.user_name ? pf.user_name + " · " : ""}${pf.uid_masked || d.uid_masked || "115"}`) : (`115 网盘 · ${pf.uid_masked || d.uid_masked || "主账号"}`))
            : (px ? "点击配置 115 账号凭据" : "点击扫码登录 115 主账号");
        const vm = $("#drvVipMini");
        if (vm) {
            if (pf.vip_level) {
                vm.textContent = pf.vip_level.replace(/^长期/, "").slice(0, 6) || "VIP";
                vm.style.display = "inline-flex";
            } else if (pf.vip_active) {
                vm.textContent = "VIP";
                vm.style.display = "inline-flex";
            } else {
                vm.style.display = "none";
            }
        }

        const maps = px ? [] : (d.mappings || []);
        const mtEl = $("#drvMapsToggle");
        const mlEl = $("#drvMapList");
        if (mtEl) mtEl.style.display = px ? "none" : "";
        if (mlEl) mlEl.style.display = px ? "none" : "";
        $("#drvMapCnt").textContent = String(maps.filter((m) => m.enabled).length);
        $("#drvMapList").innerHTML = maps.length
            ? maps.map((m) => `
                <button class="drv-nav-item ${m.cid && D.cid === m.cid ? "on" : ""}" type="button"
                    data-cid="${esc(m.cid || "")}" data-mname="${esc(m.name)}"
                    title="${esc(m.cloud_path || m.cid || "尚未解析 CID")}" ${m.cid ? "" : "disabled"}>
                    <span class="drv-mdot ${m.enabled ? "" : "off"}"></span>
                    <span class="drv-mlbl">${esc(m.label || m.name)}</span>
                </button>`).join("")
            : `<div class="hint" style="padding:8px 10px">暂无 Emby 映射</div>`;

        const sp = d.space || {};
        if (sp.total > 0) {
            const pct = Math.min(100, Math.round((sp.used / sp.total) * 100));
            $("#drvSpacePct").textContent = pct + "%";
            $("#drvSpaceBar").style.width = pct + "%";
            $("#drvSpaceSub").textContent = `余 ${fmtBytes(sp.remaining || Math.max(0, sp.total - sp.used))} / 共 ${fmtBytes(sp.total)}`;
            $("#drvSpaceBox").style.display = "";
        } else {
            $("#drvSpaceBox").style.display = "none";
        }
        highlightShortcut();
        renderCloudList();
        if ($("#drvAccPop").classList.contains("show")) {
            if (px) renderP115AccPop(targetId);
            else renderAccPop();
        }
        if (d.cooldown > 0) setCooldown(d.cooldown);
    }

    function renderAccPop() {
        const d = D.shortcuts || {};
        const pf = d.profile || {};
        const sp = d.space || {};
        const pct = sp.total > 0 ? Math.min(100, (sp.used / sp.total) * 100) : 0;
        const vipTxt = pf.vip_level || (pf.vip_active ? "VIP 会员" : "普通用户");
        const vipCls = (pf.vip_level || pf.vip_active) ? "" : "off";
        const expTxt = pf.vip_expire_text || (pf.vip_active ? "有效" : "未开通");
        const spLine = sp.total > 0
            ? `已用 ${fmtBytes(sp.used)} / 总 ${fmtBytes(sp.total)}（剩 ${fmtBytes(sp.remaining || Math.max(0, sp.total - sp.used))}）`
            : "点击右侧图标刷新网盘空间";

        $("#drvAccPop").innerHTML = `
            <div class="drv-acc-head">
                <span class="drv-acc-name" title="${esc(pf.user_name || "115 主账号")}">${esc(pf.user_name || "115 主账号")}</span>
                ${pf.uid_masked ? `<span class="drv-acc-uid">&lt;${esc(pf.uid_masked)}&gt;</span>` : ""}
                <span class="drv-acc-vip ${vipCls}">◆ ${esc(vipTxt)}</span>
            </div>
            <div>
                <div class="drv-acc-sp-row">
                    <span>${esc(spLine)}</span>
                    <button class="drv-ins-mini-btn" id="drvAccRefBtn" type="button" title="联网刷新账号、VIP 与空间">${ic("refresh")}</button>
                </div>
                <div class="drv-acc-sp-bar"><i style="width:${pct.toFixed(1)}%"></i></div>
            </div>
            <div class="drv-acc-exp">
                <span>VIP 有效期：<b>${esc(expTxt)}</b></span>
                <span class="badge ${pf.open_ready ? "b-green" : "b-amber"}">${pf.open_ready ? "OpenAPI 就绪" : "纯 Cookie"}</span>
            </div>
            <div class="drv-acc-acts">
                <button type="button" data-accact="relogin">${ic("key")}<span>扫码切换 / 重登主账号</span><span class="r">115</span></button>
                <button type="button" data-accact="auth">${ic("shield")}<span>配置续登母端 Cookie</span><span class="r">防掉线</span></button>
                <button type="button" data-accact="pool">${ic("server")}<span>前往账号与缓存管理</span><span class="r">→</span></button>
            </div>`;
    }

    function renderP115AccPop(aid) {
        const C = window.HubClouds;
        const a = C && C.getP115Account ? C.getP115Account(aid) : null;
        if (!a) return;
        const total = Number(a.space_total || 0);
        const remain = Number(a.space_remain || 0);
        const used = total > 0 ? Math.max(0, total - remain) : 0;
        const pct = total > 0 ? Math.min(100, (used / total) * 100) : 0;
        const vipTxt = a.vip_label || "普通用户 / 未刷新";
        const vipCls = a.vip_label ? "" : "off";
        const spLine = total > 0
            ? `已用 ${fmtBytes(used)} / 总 ${fmtBytes(total)}（剩 ${fmtBytes(remain)}）`
            : "点击右侧图标刷新网盘空间";
        const stBadge = a.status === "ok"
            ? `<span class="badge b-green">连接正常</span>`
            : (a.status === "error" ? `<span class="badge b-red">凭据异常</span>` : `<span class="badge b-gray">待校验</span>`);

        const pop = $("#drvAccPop");
        pop.dataset.mode = "p115";
        pop.dataset.p115id = String(aid);
        pop.innerHTML = `
            <div class="drv-acc-head">
                <span class="drv-acc-name" title="${esc(a.user_name || a.name)}">${esc(a.name)}${a.user_name && a.user_name !== a.name ? ` · ${esc(a.user_name)}` : ""}</span>
                ${a.uid_masked ? `<span class="drv-acc-uid">&lt;${esc(a.uid_masked)}&gt;</span>` : ""}
                <span class="drv-acc-vip ${vipCls}">◆ ${esc(vipTxt)}</span>
            </div>
            <div>
                <div class="drv-acc-sp-row">
                    <span>${esc(spLine)}</span>
                    <button class="drv-ins-mini-btn" id="drvP115AccRefBtn" type="button" data-p115ref="${aid}" title="联网刷新账号、VIP 与空间">${ic("refresh")}</button>
                </div>
                <div class="drv-acc-sp-bar"><i style="width:${pct.toFixed(1)}%"></i></div>
            </div>
            <div class="drv-acc-exp">
                <span>API 速率：<b>${esc(a.rate || 2)} 次/秒</b></span>
                ${stBadge}
            </div>
            <div class="drv-acc-acts">
                <button type="button" data-p115cfg="${aid}">${ic("settings")}<span>配置账号 / 更换凭据 / 移除</span><span class="r">115</span></button>
            </div>`;
    }

    function toggleP115AccPop(anchorEl, aid) {
        const pop = $("#drvAccPop");
        if (pop.classList.contains("show") && pop.dataset.mode === "p115" && Number(pop.dataset.p115id) === Number(aid)) {
            pop.classList.remove("show");
            return;
        }
        renderP115AccPop(aid);
        const r = anchorEl.getBoundingClientRect();
        pop.classList.add("show");
        const pw = pop.offsetWidth || 320, ph = pop.offsetHeight || 220;
        pop.style.left = Math.min(window.innerWidth - pw - 12, Math.max(12, r.left)) + "px";
        pop.style.top = Math.min(window.innerHeight - ph - 12, r.bottom + 8) + "px";
    }

    function toggleAccPop(anchorEl) {
        const pop = $("#drvAccPop");
        if (pop.classList.contains("show") && pop.dataset.mode !== "p115") {
            pop.classList.remove("show");
            return;
        }
        pop.dataset.mode = "master";
        pop.dataset.p115id = "";
        renderAccPop();
        const r = (anchorEl || $("#drvProvBtn")).getBoundingClientRect();
        pop.classList.add("show");
        const pw = pop.offsetWidth || 320, ph = pop.offsetHeight || 260;
        const left = Math.min(window.innerWidth - pw - 12, Math.max(12, r.left));
        const top = Math.min(window.innerHeight - ph - 12, r.bottom + 8);
        pop.style.left = left + "px";
        pop.style.top = top + "px";
    }

    function highlightShortcut() {
        const rbOn = !!(window.HubRecycle && window.HubRecycle.isActive && window.HubRecycle.isActive());
        const lkMode = (window.HubLinks && window.HubLinks.activeMode) ? window.HubLinks.activeMode() : "";
        const subOn = rbOn || !!lkMode;
        const rootBtn = $("#drvRootShortcut");
        if (rootBtn) rootBtn.classList.toggle("on", !subOn && !isGD() && !isMount() && D.cid === "0" && !D.searchMode && !D.starMode);
        const stBtn = $("#drvStarShortcut");
        if (stBtn) stBtn.classList.toggle("on", !subOn && !isGD() && !isMount() && !!D.starMode);
        const rbBtn = $("#drvRecycleShortcut");
        if (rbBtn) rbBtn.classList.toggle("on", rbOn);
        const offBtn = $("#drvOfflineShortcut");
        if (offBtn) offBtn.classList.toggle("on", lkMode === "offline");
        const shBtn = $("#drvShareShortcut");
        if (shBtn) shBtn.classList.toggle("on", lkMode === "share");
        const rcBtn = $("#drvRecvShortcut");
        if (rcBtn) rcBtn.classList.toggle("on", lkMode === "received");
        $$("#drvMapList .drv-nav-item").forEach((b) => {
            b.classList.toggle("on", !subOn && !isGD() && !isMount() && !D.searchMode && !D.starMode && !!b.dataset.cid && b.dataset.cid === D.cid);
        });
    }

    // ============================================================ 右侧悬浮详情与统计
    function closeInspector() {
        D.insOpen = false;
        D.insFid = "";
        if (D.insTimer) { clearTimeout(D.insTimer); D.insTimer = null; }
        if (D.insAbort) { try { D.insAbort.abort(); } catch (_) {} D.insAbort = null; }
        $("#drvInspector").classList.remove("show");
        $("#drvShell")?.classList.remove("ins-open");
        const ib = $("#drvInfoToggleBtn");
        if (ib) {
            ib.classList.remove("on");
            ib.dataset.tipTitle = "详情面板";
            ib.dataset.tipDesc = "展开右侧文件属性、媒体信息与目录缓存面板";
            ib.dataset.tipNote = "";
        }
    }

    function scheduleInspect(fid, opts) {
        opts = opts || {};
        if (D.insTimer) { clearTimeout(D.insTimer); D.insTimer = null; }
        if (!fid) return;
        const delay = opts.immediate ? 0 : 160;
        D.insTimer = setTimeout(() => {
            D.insTimer = null;
            fetchAndRenderInfo(fid, { force: !!opts.force, open: opts.open !== false });
        }, delay);
    }

    function updateRowSizeCell(fid, info) {
        if (!info || !info.is_dir || !info.size_ready && isGD()) return;
        D.dirSizes.set(dirSizeKey(fid), {
            size: Number(info.size || 0),
            file_count: Number(info.file_count || 0),
            folder_count: Number(info.folder_count || 0),
            partial: !!info.size_partial,
        });
        const tr = $(`#drvTbody tr[data-fid="${CSS.escape(fid)}"]`);
        if (tr) {
            const td = tr.querySelector(".drv-col-size");
            if (td) {
                const pfx = info.size_partial ? "+" : "";
                td.innerHTML = `<span class="drv-dir-sz" title="文件夹 ${fmtNum(info.folder_count)} · 文件 ${fmtNum(info.file_count)}">${esc(fmtBytes(info.size))}${pfx}</span>`;
            }
        }
        renderHeadStat();
    }

    async function fetchAndRenderInfo(fid, opts) {
        opts = opts || {};
        const item = findItem(fid) || null;
        D.insFid = fid;
        if (opts.open !== false) {
            D.insOpen = true;
            $("#drvInspector").classList.add("show");
            $("#drvShell")?.classList.add("ins-open");
            const ib = $("#drvInfoToggleBtn");
            if (ib) {
                ib.classList.add("on");
                ib.dataset.tipTitle = "详情面板（已展开）";
                ib.dataset.tipDesc = "点击收起右侧属性与详情面板，扩大文件列表区域";
                ib.dataset.tipNote = "";
            }
        }
        if (item) {
            $("#drvInsIcon").innerHTML = itemIcon(item);
            $("#drvInsTitle").textContent = item.name;
            $("#drvInsTitle").title = item.name;
        }

        const cacheKey = isGD() ? `gd:${D.src.driveId}:${fid}` : (isP115() ? `p115:${D.src.p115Id}:${fid}` : (isMount() ? `m:${D.src.mountId}:${fid}` : `115:${fid}`));
        const cached = !opts.force ? D.insCache.get(cacheKey) : null;
        if (cached && (Date.now() - cached.ts) < 120000) {
            if (isGD()) { renderGdInspector(cached.data, item); updateRowSizeCell(fid, cached.data); }
            else if (isMount()) { renderMountInspector(cached.data, item); if (cached.data && cached.data.size_ready) updateRowSizeCell(fid, cached.data); }
            else { renderInspectorData(cached.data, item); updateRowSizeCell(fid, cached.data); }
            return;
        }

        const seq = ++D.insSeq;
        if (D.insAbort) { try { D.insAbort.abort(); } catch (_) {} }
        const ctrl = new AbortController();
        D.insAbort = ctrl;

        $("#drvInsBody").innerHTML = `<div class="drv-ins-card"><div class="drv-ins-loading">正在获取详情…</div></div>`;
        try {
            const url = isGD()
                ? `/api/gd/${D.src.driveId}/info?id=${encodeURIComponent(fid)}${opts.force ? "&refresh=1" : ""}`
                : (isMount()
                    ? `/api/mounts/${D.src.mountId}/info?path=${encodeURIComponent(fid)}`
                    : `${p115Base()}/info?fid=${encodeURIComponent(fid)}${opts.force ? "&force=1" : ""}`);
            const r = await fetch(url, { credentials: "same-origin", signal: ctrl.signal });
            if (r.status === 401) { location.href = "/login"; return; }
            const data = await r.json().catch(() => ({}));
            if (seq !== D.insSeq) return;
            if (!r.ok || data.ok === false) {
                if (data.cooldown) setCooldown(data.cooldown);
                throw new Error(data.error || ("HTTP " + r.status));
            }
            const payload = (isGD() || isMount()) ? (data.item || data) : data;
            D.insCache.set(cacheKey, { ts: Date.now(), data: payload });
            if (D.insCache.size > 200) D.insCache.delete(D.insCache.keys().next().value);
            if (isGD()) { renderGdInspector(payload, item); updateRowSizeCell(fid, payload); }
            else if (isMount()) { renderMountInspector(payload, item); if (payload && payload.size_ready) updateRowSizeCell(fid, payload); }
            else { renderInspectorData(payload, item); updateRowSizeCell(fid, payload); }
        } catch (err) {
            if (err && err.name === "AbortError") return;
            if (seq !== D.insSeq) return;
            $("#drvInsBody").innerHTML = `<div class="drv-ins-card"><div class="drv-ins-loading" style="color:var(--danger)">${esc(err.message || "加载失败")}</div></div>`;
        }
    }

    function fmtTtlHuman(sec) {
        sec = Number(sec);
        if (sec === 0) return "永久 (0)";
        if (sec < 60) return `${sec} 秒`;
        if (sec % 86400 === 0) return `${sec / 86400} 天`;
        if (sec % 3600 === 0) return `${sec / 3600} 小时`;
        if (sec % 60 === 0) return `${sec / 60} 分钟`;
        return `${sec} 秒`;
    }

    function renderCachePolicyCard(folderId, policy) {
        if (!folderId || folderId === "0" || folderId === "__shared_with_me__" || folderId === "__starred__") return "";
        const p = policy || { effective_ttl: 900, is_permanent: false, source: "default", own_ttl: null, inherited_from: "", inherited_name: "", default_ttl: 900 };
        const eff = Number(p.effective_ttl || 0);
        const own = p.own_ttl !== null && p.own_ttl !== undefined ? Number(p.own_ttl) : null;
        const isPerm = !!p.is_permanent || (p.source !== "default" && eff === 0);
        const badgeCls = isPerm ? "b-green" : (p.source === "default" ? "b-gray" : "b-blue");
        const statusTxt = isPerm
            ? "永久缓存 (0)"
            : (p.source === "default" ? `默认 (${fmtTtlHuman(p.default_ttl || 900)})` : fmtTtlHuman(eff));
        const inhHtml = p.source === "inherited"
            ? `<div class="drv-cache-inh">继承自上级目录「<b>${esc(p.inherited_name || p.inherited_from)}</b>」</div>`
            : "";
        const inpVal = own !== null ? String(own) : (p.source === "default" ? "" : String(eff));
        return `<div class="drv-cache-card" data-cpfid="${esc(folderId)}">
            <div class="drv-cache-h">
                <span class="drv-cache-title">${ic("clock")}<span>缓存管理</span></span>
                <span class="badge ${badgeCls}">${esc(statusTxt)}</span>
            </div>
            ${inhHtml}
            <div class="drv-cache-row">
                <span class="k">设置</span>
                <input class="input mono drv-cache-inp" id="drvCacheTtlInp" type="number" min="0" max="31536000" value="${esc(inpVal)}" placeholder="0 = 永久">
                <span class="hint" style="font-size:11.5px;flex:none">秒</span>
                <button class="btn btn-primary btn-xs drv-cache-btn" id="drvCacheSaveBtn" type="button" title="保存自定义缓存时间（0 = 永久缓存）">${ic("check")}</button>
                <button class="btn btn-ghost btn-xs drv-cache-btn" id="drvCacheResetBtn" type="button" title="恢复系统默认缓存">${ic("refresh")}</button>
            </div>
            <div class="drv-cache-presets">
                <button type="button" data-cpset="0" class="${own === 0 ? "on" : ""}">永久 (0)</button>
                <button type="button" data-cpset="3600" class="${own === 3600 ? "on" : ""}">1 小时</button>
                <button type="button" data-cpset="86400" class="${own === 86400 ? "on" : ""}">1 天</button>
                <button type="button" data-cpset="604800" class="${own === 604800 ? "on" : ""}">7 天</button>
                <button type="button" data-cpset="" class="${own === null ? "on" : ""}">默认</button>
            </div>
            <div class="drv-cache-tip">设为 <b>0</b> 即永久缓存并落盘（重启不丢），仅手动刷新或面板写操作时失效；子目录自动继承。</div>
        </div>`;
    }

    async function saveFolderCachePolicy(folderId, rawVal) {
        const prov = curProvKey();
        const ttlSec = (rawVal === null || rawVal === undefined || String(rawVal).trim() === "") ? null : Number(rawVal);
        if (ttlSec !== null && (!Number.isFinite(ttlSec) || ttlSec < 0 || !Number.isInteger(ttlSec))) {
            toast("缓存时间请输入 >= 0 的整数秒（0 表示永久缓存）", "err");
            return;
        }
        const res = await api("/api/drive/cache-policy", {
            body: { provider: prov, folder_id: folderId, ttl_sec: ttlSec },
        });
        const pol = res.policy || null;
        const cacheKey = `${prov}:${folderId}`;
        const cached = D.insCache.get(cacheKey);
        if (cached && cached.data) {
            cached.data.cache_policy = pol;
            if (isGD()) renderGdInspector(cached.data, findItem(folderId) || null);
            else renderInspectorData(cached.data, findItem(folderId) || null);
        } else {
            D.insCache.delete(cacheKey);
            scheduleInspect(folderId, { immediate: true, open: true });
        }
        const curFid = isGD() ? D.src.folderId : D.cid;
        if (curFid === folderId || (D.path || []).some((n) => n.cid === folderId)) {
            D.cachePolicy = pol;
            renderPager();
            // 若当前打开的是刚设为永久(0)且尚未建树的大归档目录，静默回源触发建树落盘（绕过未建树的 PAGE_MEM 短路）
            if (ttlSec === 0 && !D.treeCached && !D.sqliteIndex && !D.treeWarming) {
                fetchPage(false, { silent: true });
            }
        }
        if (ttlSec === null) toast("已恢复该目录默认缓存策略", "ok");
        else if (ttlSec === 0) toast("已设为永久缓存并持久化落盘（仅手动刷新失效）", "ok");
        else toast(`已保存目录缓存时长：${fmtTtlHuman(ttlSec)}`, "ok");
    }

    function renderP115Inspector(info, listItem) {
        const it = Object.assign({}, listItem || {}, info || {});
        const isDir = !!it.is_dir;
        const name = it.name || (listItem && listItem.name) || "详情";
        const fid = String(it.id || it.fid || (listItem && listItem.id) || "");
        $("#drvInsIcon").innerHTML = itemIcon(it);
        $("#drvInsTitle").textContent = name;
        $("#drvInsTitle").title = name;
        const rows = [];
        rows.push(`<div class="drv-ins-row"><span class="k">账号</span><span class="v">${esc(it.account_name || (curP115Obj() && curP115Obj().name) || "115")} <span class="badge b-blue">115</span></span></div>`);
        rows.push(`<div class="drv-ins-row"><span class="k">类型</span><span class="v">${esc(itemTypeLabel(it))}</span></div>`);
        if (isDir) {
            if (it.size_ready || it.size > 0 || it.file_count !== undefined || it.folder_count !== undefined) {
                const sb = Number(it.size || 0);
                rows.push(`<div class="drv-ins-row"><span class="k">大小</span><span class="v"><b>${esc(fmtBytes(sb))}</b>${sb > 0 ? `<span class="v-sub">(${fmtNum(sb)} 字节)</span>` : ""}</span></div>`);
                if (it.file_count !== undefined || it.folder_count !== undefined) {
                    rows.push(`<div class="drv-ins-row"><span class="k">包含</span><span class="v">文件夹 <b>${fmtNum(it.folder_count || 0)}</b>，文件 <b>${fmtNum(it.file_count || 0)}</b></span></div>`);
                }
            }
        } else {
            const sb = Number(it.size || 0);
            rows.push(`<div class="drv-ins-row"><span class="k">大小</span><span class="v"><b>${esc(fmtBytes(sb))}</b>${sb > 0 ? `<span class="v-sub">(${fmtNum(sb)} 字节)</span>` : ""}</span></div>`);
        }
        if (fid) {
            rows.push(`<div class="drv-ins-row"><span class="k">${isDir ? "CID" : "FID"}</span><div class="v drv-ins-copy-row"><code title="${esc(fid)}">${esc(fid)}</code><button class="drv-ins-mini-btn" type="button" data-inscopy="${esc(fid)}" title="复制 ID">${ic("copy")}</button></div></div>`);
        }
        if (it.pickcode) {
            rows.push(`<div class="drv-ins-row"><span class="k">Pickcode</span><div class="v drv-ins-copy-row"><code>${esc(it.pickcode)}</code><button class="drv-ins-mini-btn" type="button" data-inscopy="${esc(it.pickcode)}" title="复制 Pickcode">${ic("copy")}</button></div></div>`);
        }
        if (it.sha1) {
            rows.push(`<div class="drv-ins-row"><span class="k">SHA-1</span><div class="v drv-ins-copy-row"><code title="${esc(it.sha1)}">${esc(it.sha1.slice(0, 14))}…${esc(it.sha1.slice(-6))}</code><button class="drv-ins-mini-btn" type="button" data-inscopy="${esc(it.sha1)}" title="复制完整 SHA-1">${ic("copy")}</button></div></div>`);
        }
        rows.push(`<div class="drv-ins-row"><span class="k">修改时间</span><span class="v mono">${esc(fmtFullTs(it.mtime))}</span></div>`);
        const actHtml = !isDir
            ? `<div style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap">
                <button class="btn btn-primary btn-sm" style="flex:1" type="button" id="drvInsP115DlBtn">${ic("download")}下载</button>
                ${isMediaProbeable(it) ? (() => {
                    const mi = window.HubMedia;
                    const miOk = !!(mi && mi.isAvailable());
                    const miTip = (!miOk && mi && mi.getStatus && mi.getStatus()) ? (mi.getStatus().hint || "系统尚未安装官方 mediainfo CLI") : "";
                    return `<button class="btn btn-ghost btn-sm" style="flex:1" type="button" id="drvInsP115MiBtn" ${miOk ? "" : "disabled"} ${miTip ? `title="${esc(miTip)}"` : ""}>${ic("film")}媒体信息</button>`;
                })() : ""}
            </div>`
            : "";
        $("#drvInsBody").innerHTML = `<div class="drv-ins-card">${rows.join("")}</div>${actHtml}`;
        const db = $("#drvInsP115DlBtn"); if (db) db.onclick = () => downloadItem(Object.assign({}, it, { id: fid }));
        const mb = $("#drvInsP115MiBtn"); if (mb) mb.onclick = () => probeMediaInfo(Object.assign({}, it, { id: fid }));
    }

    function renderMountInspector(info, listItem) {
        const it = info || listItem || {};
        $("#drvInsIcon").innerHTML = itemIcon(it);
        $("#drvInsTitle").textContent = it.name || "详情";
        $("#drvInsTitle").title = it.name || "";
        const rows = [];
        rows.push(`<div class="drv-ins-row"><span class="k">存储</span><span class="v">${esc(it.mount_name || "")} <span class="badge b-gray">${esc(String(it.mount_kind || "").toUpperCase())}</span></span></div>`);
        rows.push(`<div class="drv-ins-row"><span class="k">类型</span><span class="v">${esc(itemTypeLabel(it))}</span></div>`);
        if (it.is_dir) {
            if (it.size_ready) {
                const sb = Number(it.size || 0);
                const pfx = it.size_partial ? "+" : "";
                rows.push(`<div class="drv-ins-row"><span class="k">大小</span><span class="v"><b>${esc(fmtBytes(sb))}${pfx}</b>${sb > 0 ? `<span class="v-sub">(${fmtNum(sb)} 字节)</span>` : ""}</span></div>`);
                rows.push(`<div class="drv-ins-row"><span class="k">包含</span><span class="v">文件夹 <b>${fmtNum(it.folder_count || 0)}${pfx}</b>，文件 <b>${fmtNum(it.file_count || 0)}${pfx}</b></span></div>`);
            }
        } else {
            const sb = Number(it.size || 0);
            rows.push(`<div class="drv-ins-row"><span class="k">大小</span><span class="v"><b>${esc(fmtBytes(sb))}</b>${sb > 0 ? `<span class="v-sub">(${fmtNum(sb)} 字节)</span>` : ""}</span></div>`);
        }
        rows.push(`<div class="drv-ins-row"><span class="k">相对路径</span><div class="v drv-ins-copy-row"><code title="${esc(it.full_path || ("/" + it.id))}">${esc(it.full_path || ("/" + it.id))}</code><button class="drv-ins-mini-btn" type="button" data-inscopy="${esc(it.full_path || ("/" + it.id))}" title="复制路径">${ic("copy")}</button></div></div>`);
        rows.push(`<div class="drv-ins-row"><span class="k">修改时间</span><span class="v mono">${esc(fmtFullTs(it.mtime))}</span></div>`);
        if (it.quota && it.quota.total > 0) {
            rows.push(`<div class="drv-ins-row"><span class="k">卷空间</span><span class="v mono">可用 ${esc(fmtBytes(it.quota.free))} / ${esc(fmtBytes(it.quota.total))}</span></div>`);
        }
        const actHtml = !it.is_dir
            ? `<div style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap">
                <button class="btn btn-primary btn-sm" style="flex:1" type="button" id="drvInsMtDlBtn">${ic("download")}下载</button>
                ${isMediaProbeable(it) ? (() => {
                    const mi = window.HubMedia;
                    const miOk = !!(mi && mi.isAvailable());
                    const miTip = (!miOk && mi && mi.getStatus && mi.getStatus()) ? (mi.getStatus().hint || "系统尚未安装官方 mediainfo CLI") : "";
                    return `<button class="btn btn-ghost btn-sm" style="flex:1" type="button" id="drvInsMiBtn" ${miOk ? "" : "disabled"} ${miTip ? `title="${esc(miTip)}"` : ""}>${ic("film")}媒体信息</button>`;
                })() : ""}
            </div>`
            : "";
        $("#drvInsBody").innerHTML = `<div class="drv-ins-card">${rows.join("")}</div>${actHtml}`;
        const db = $("#drvInsMtDlBtn"); if (db) db.onclick = () => downloadItem(it);
        const mb = $("#drvInsMiBtn"); if (mb) mb.onclick = () => probeMediaInfo(it);
    }

    function renderGdInspector(info, listItem) {
        const it = info || listItem || {};
        $("#drvInsIcon").innerHTML = itemIcon(it);
        $("#drvInsTitle").textContent = it.name || "详情";
        $("#drvInsTitle").title = it.name || "";

        const rows = [];
        rows.push(`<div class="drv-ins-row"><span class="k">类型</span><span class="v">${esc(itemTypeLabel(it))}</span></div>`);
        if (it.is_dir) {
            if (it.size_ready) {
                const sb = Number(it.size || 0);
                const pfx = it.size_partial ? "+" : "";
                rows.push(`<div class="drv-ins-row"><span class="k">大小</span><span class="v"><b>${esc(fmtBytes(sb))}${pfx}</b>${sb > 0 ? `<span class="v-sub">(${fmtNum(sb)} 字节)</span>` : ""}</span></div>`);
                rows.push(`<div class="drv-ins-row"><span class="k">包含</span><span class="v">文件夹 <b>${fmtNum(it.folder_count || 0)}${pfx}</b>，文件 <b>${fmtNum(it.file_count || 0)}${pfx}</b></span></div>`);
            }
        } else {
            const sb = Number(it.size || 0);
            rows.push(`<div class="drv-ins-row"><span class="k">大小</span><span class="v"><b>${esc(fmtBytes(sb))}</b>${sb > 0 ? `<span class="v-sub">(${fmtNum(sb)} 字节)</span>` : ""}</span></div>`);
            rows.push(`<div class="drv-ins-row"><span class="k">115 纯秒传</span><span class="v">${it.can_rapid ? '<span class="badge b-green">✓ 支持秒传</span>' : `<span class="badge b-amber">${esc(it.no_rapid_reason || "不可秒传")}</span>`}</span></div>`);
        }
        rows.push(`<div class="drv-ins-row"><span class="k">修改时间</span><span class="v mono">${esc(fmtFullTs(it.mtime))}</span></div>`);
        rows.push(`<div class="drv-ins-row"><span class="k">GD ID</span><div class="v drv-ins-copy-row"><code title="${esc(it.id)}">${esc(String(it.id || "").slice(0, 22))}</code><button class="drv-ins-mini-btn" type="button" data-inscopy="${esc(it.id)}" title="复制 GD ID">${ic("copy")}</button></div></div>`);
        if (it.sha1) {
            rows.push(`<div class="drv-ins-row"><span class="k">SHA-1</span><div class="v drv-ins-copy-row"><code title="${esc(it.sha1)}">${esc(it.sha1.slice(0, 14))}…${esc(it.sha1.slice(-6))}</code><button class="drv-ins-mini-btn" type="button" data-inscopy="${esc(it.sha1)}" title="复制完整 SHA-1">${ic("copy")}</button></div></div>`);
        }
        if (it.mime) {
            rows.push(`<div class="drv-ins-row"><span class="k">MIME</span><span class="v mono" style="font-size:11px;word-break:break-all">${esc(it.mime)}</span></div>`);
        }
        const actionHtml = it.is_dir
            ? `<div style="margin-top:10px;display:flex;gap:8px">
                <button class="btn btn-primary btn-sm" style="flex:1" type="button" id="drvInsSyncBtn">${ic("refresh")}镜像同步</button>
                <button class="btn btn-ghost btn-sm" style="flex:1" type="button" id="drvInsRapidBtn">${ic("zap")}秒传复制</button>
            </div>`
            : `<div style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap">
                <button class="btn btn-primary btn-sm" style="flex:1" type="button" id="drvInsRapidBtn">${ic("zap")}秒传复制到 115</button>
                ${isMediaProbeable(it) ? `<button class="btn btn-ghost btn-sm" style="flex:1" type="button" id="drvInsMiBtn">${ic("film")}媒体信息</button>` : ""}
            </div>`;
        const cacheCardHtml = it.is_dir ? renderCachePolicyCard(it.id, it.cache_policy) : "";
        $("#drvInsBody").innerHTML = `<div class="drv-ins-card">${rows.join("")}</div>${actionHtml}${cacheCardHtml}`;
        const sb = $("#drvInsSyncBtn");
        if (sb) sb.onclick = () => triggerRapid([it], { defaultSyncMode: "sync", defaultDirMode: "contents" });
        const rb = $("#drvInsRapidBtn");
        if (rb) rb.onclick = () => triggerRapid([it], { defaultSyncMode: "copy" });
        const mb = $("#drvInsMiBtn");
        if (mb) mb.onclick = () => probeMediaInfo(it);
    }

    function renderInspectorData(info, listItem) {
        const isDir = !!info.is_dir;
        const name = info.name || (listItem && listItem.name) || "";
        const fakeIt = { is_dir: isDir, ext: isDir ? "" : ((listItem && listItem.ext) || (name.includes(".") ? "." + name.split(".").pop().toLowerCase() : "")) };
        $("#drvInsIcon").innerHTML = itemIcon(fakeIt);
        $("#drvInsTitle").textContent = name || "详情";
        $("#drvInsTitle").title = name;

        const sizeBytes = Number(info.size || 0);
        const sizeMain = sizeBytes > 0 ? fmtBytes(sizeBytes) : (info.size_text || "0 B");
        const sizeSub = sizeBytes > 0 ? `(${fmtNum(sizeBytes)} 字节)` : "";
        const paths = info.paths || [];
        const parentCid = info.parent_cid || (paths.length ? (paths[paths.length - 1].cid || paths[paths.length - 1].id || "0") : "0");
        const fullCopyPath = (paths.length ? "/" + paths.map((n) => n.name).join("/") : "") + (name ? "/" + name : "") || "/";
        const locStr = fullCopyPath;
        const playLong = !isDir && info.play_long ? fmtPlayLong(info.play_long) : "";

        const rows = [];
        rows.push(`<div class="drv-ins-row"><span class="k">类型</span><span class="v">${esc(itemTypeLabel(fakeIt))}</span></div>`);
        rows.push(`<div class="drv-ins-row"><span class="k">大小</span><span class="v"><b>${esc(sizeMain)}</b>${sizeSub ? `<span class="v-sub">${esc(sizeSub)}</span>` : ""}</span></div>`);
        if (isDir) rows.push(`<div class="drv-ins-row"><span class="k">包含</span><span class="v">文件夹 <b>${fmtNum(info.folder_count || 0)}</b>，文件 <b>${fmtNum(info.file_count || 0)}</b></span></div>`);
        if (playLong) rows.push(`<div class="drv-ins-row"><span class="k">视频时长</span><span class="v mono">${esc(playLong)}</span></div>`);
        rows.push(`<div class="drv-ins-row"><span class="k">创建时间</span><span class="v mono">${esc(fmtFullTs(info.ctime))}</span></div>`);
        rows.push(`<div class="drv-ins-row"><span class="k">修改时间</span><span class="v mono">${esc(fmtFullTs(info.mtime))}</span></div>`);
        if (info.open_time) rows.push(`<div class="drv-ins-row"><span class="k">上次打开</span><span class="v mono">${esc(fmtShortTs(info.open_time))}</span></div>`);
        rows.push(`<div class="drv-ins-row"><span class="k">${isDir ? "文件夹 ID" : "文件 ID"}</span><div class="v drv-ins-copy-row"><code>${esc(info.id)}</code><button class="drv-ins-mini-btn" type="button" data-inscopy="${esc(info.id)}" title="复制 ID">${ic("copy")}</button></div></div>`);
        if (!isDir && info.pickcode) rows.push(`<div class="drv-ins-row"><span class="k">Pickcode</span><div class="v drv-ins-copy-row"><code>${esc(info.pickcode)}</code><button class="drv-ins-mini-btn" type="button" data-inscopy="${esc(info.pickcode)}" title="复制 Pickcode">${ic("copy")}</button></div></div>`);
        if (!isDir && info.sha1) rows.push(`<div class="drv-ins-row"><span class="k">SHA-1</span><div class="v drv-ins-copy-row"><code title="${esc(info.sha1)}">${esc(info.sha1.slice(0, 14))}…${esc(info.sha1.slice(-6))}</code><button class="drv-ins-mini-btn" type="button" data-inscopy="${esc(info.sha1)}" title="复制完整 SHA-1">${ic("copy")}</button></div></div>`);
        rows.push(`<div class="drv-ins-row"><span class="k">位置</span><div class="v drv-ins-loc"><button class="drv-ins-loc-link" type="button" data-insgoto="${esc(parentCid)}" title="点击跳转到所在目录">${esc(locStr)}</button><button class="drv-ins-mini-btn" type="button" data-inscopy="${esc(fullCopyPath)}" title="复制完整路径">${ic("copy")}</button></div></div>`);

        const sc = info.scope || {};
        const embyHtml = isP115()
            ? ""
            : (sc.controlled
                ? `<div class="drv-ins-emby"><span>Emby 映射「<b>${esc(sc.label || sc.mapping)}</b>」</span><span class="badge b-green">STRM ${fmtNum(info.local_strm || 0)}</span></div>`
                : `<div class="drv-ins-emby off"><span>${sc.excluded ? "命中排除规则（不同步 STRM）" : "非 Emby 映射目录（不同步 STRM）"}</span></div>`);
        const cacheCardHtml = isDir ? renderCachePolicyCard(info.id, info.cache_policy) : "";
        const tidyBtnHtml = !isP115() && isDir && !info.locked && String(info.id) !== "0"
            ? `<div style="margin-top:10px;display:flex;flex-direction:column;gap:6px">
                <button class="btn btn-primary btn-sm btn-block" type="button" id="drvIns115TidyBtn">${ic("wand")}媒体智能整理此目录…</button>
                <button class="btn btn-ghost btn-sm btn-block" type="button" id="drvIns115ReidBtn">${ic("edit")}修正识别 / 重新整理…</button>
                <button class="btn btn-ghost btn-sm btn-block" type="button" id="drvIns115MergeBtn">${ic("merge")}合并入库 &amp; 自动洗版…</button>
               </div>`
            : "";
        const miBtnHtml = !isDir && isMediaProbeable({ is_dir: false, name, ext: fakeIt.ext })
            ? `<div style="margin-top:10px;display:flex;flex-direction:column;gap:6px">
                <button class="btn btn-ghost btn-sm btn-block" type="button" id="drvIns115MiBtn">${ic("film")}查看官方 MediaInfo 媒体信息</button>
                ${!isP115() && VID_EXTS.has(fakeIt.ext) ? `<button class="btn btn-ghost btn-sm btn-block" type="button" id="drvIns115ReidBtn">${ic("edit")}修正识别 / 重新整理…</button>` : ""}
               </div>`
            : "";
        $("#drvInsBody").innerHTML = `<div class="drv-ins-card">${rows.join("")}</div>${embyHtml}${tidyBtnHtml}${miBtnHtml}${cacheCardHtml}`;
        const tb115 = $("#drvIns115TidyBtn");
        if (tb115) tb115.onclick = () => {
            if (window.HubTidy) window.HubTidy.open({ cid: info.id, path: fullCopyPath });
        };
        const reid115 = $("#drvIns115ReidBtn");
        if (reid115) reid115.onclick = () => {
            if (window.HubReidentify) window.HubReidentify.open({ fid: info.id });
        };
        const mg115 = $("#drvIns115MergeBtn");
        if (mg115) mg115.onclick = () => {
            if (window.HubMerge) window.HubMerge.open({ cid: info.id, path: fullCopyPath });
        };
        const mb115 = $("#drvIns115MiBtn");
        if (mb115) mb115.onclick = () => probeMediaInfo(listItem || { id: info.id, name, is_dir: false, size: sizeBytes, ext: fakeIt.ext });
    }

    function renderMultiInspector() {
        const selItems = selectedEffectiveItems();
        if (selItems.length < 2) {
            if (selItems.length === 1) scheduleInspect(selItems[0].id, { immediate: true, open: true });
            else if (D.insOpen) closeInspector();
            return;
        }
        const dirs = selItems.filter((it) => it.is_dir);
        const files = selItems.filter((it) => !it.is_dir);
        let knownBytes = 0;
        files.forEach((f) => { knownBytes += Number(f.size || 0); });
        let unknownDirs = 0;
        dirs.forEach((d) => {
            const ds = d.size_ready ? { size: Number(d.size || 0) } : D.dirSizes.get(dirSizeKey(d.id));
            if (ds) knownBytes += ds.size;
            else unknownDirs++;
        });
        $("#drvInsIcon").innerHTML = `<span class="drv-ic vid">${ic("folders")}</span>`;
        $("#drvInsTitle").textContent = `已选中 ${selItems.length} 项`;
        $("#drvInsBody").innerHTML = `<div class="drv-ins-card">
            <div class="drv-ins-row"><span class="k">包含</span><span class="v">文件夹 <b>${dirs.length}</b>，文件 <b>${files.length}</b></span></div>
            <div class="drv-ins-row"><span class="k">已知大小</span><span class="v"><b>${esc(fmtBytes(knownBytes))}</b>${unknownDirs ? `<span class="v-sub">另有 ${unknownDirs} 个文件夹</span>` : ""}</span></div>
        </div>` + (isGD()
            ? `<div style="margin-top:10px;display:flex;gap:8px">
                ${dirs.length ? `<button class="btn btn-primary btn-sm" style="flex:1" type="button" id="drvInsSyncMulti">${ic("refresh")}镜像同步</button>` : ""}
                <button class="btn ${dirs.length ? "btn-ghost" : "btn-primary"} btn-sm" style="flex:1" type="button" id="drvInsRapidMulti">${ic("zap")}秒传复制</button>
            </div>`
            : "");
        const sm = $("#drvInsSyncMulti");
        if (sm) sm.onclick = () => triggerRapid(selItems, { defaultSyncMode: "sync" });
        const rb = $("#drvInsRapidMulti");
        if (rb) rb.onclick = () => triggerRapid(selItems, { defaultSyncMode: "copy" });
    }

    function renderHeadStat() {
        const el = $("#drvHeadStat");
        if (!el) return;
        const selList = selectedEffectiveItems();
        if (selList.length === 1) {
            const it = selList[0];
            if (it.is_dir) {
                const ds = it.size_ready
                    ? { size: Number(it.size || 0), file_count: Number(it.file_count || 0), folder_count: Number(it.folder_count || 0), partial: !!it.size_partial }
                    : D.dirSizes.get(dirSizeKey(it.id));
                if (ds) {
                    const pfx = ds.partial ? "+" : "";
                    el.innerHTML = `已选 1 项，含 <b>${fmtNum(ds.file_count)}${pfx}</b> 个文件，<b>${fmtNum(ds.folder_count)}${pfx}</b> 个文件夹，共 <b>${esc(fmtBytes(ds.size))}${pfx}</b>`;
                    return;
                }
                if (isMount() && String(D.src.mountKind || "").toLowerCase() !== "local") {
                    el.innerHTML = `已选 1 个文件夹`;
                    return;
                }
                el.innerHTML = `已选 1 个文件夹（统计中…）`;
                return;
            }
            el.innerHTML = `已选 1 个文件，共 <b>${esc(fmtBytes(it.size))}</b>`;
            return;
        }
        if (selList.length > 1) {
            const dn = selList.filter((x) => x.is_dir).length;
            el.innerHTML = `已选 <b>${selList.length}</b> 项（${dn} 文件夹，${selList.length - dn} 文件）`;
            return;
        }
        const rows = visibleItems();
        if (!rows.length) { el.textContent = ""; return; }
        const dn = rows.filter((x) => x.is_dir).length;
        el.textContent = hasExpandedRows()
            ? `展开显示 ${dn} 个文件夹，${rows.length - dn} 个文件`
            : `本页 ${dn} 个文件夹，${rows.length - dn} 个文件`;
    }

    // ============================================================ 目录 / 搜索统一拉取（115 & GD）
    const PERM_SNAP_KEY = "hub115_drv_perm_snap_v1";
    const PERM_SNAP_MAX = 20;
    const PAGE_MEM = new Map();  // 进程内存轻量目录视图 LRU（上限 40 且总条目 <= 60,000）
    const PAGE_MEM_MAX = 40;
    const PAGE_MEM_SINGLE_CAP = 20000;
    const PAGE_MEM_TOTAL_CAP = 60000;

    function isMainScroll() {
        return Boolean(window.HubScroll && window.HubScroll.isScrollMode(effectiveViewMode()) && !isAnySubPaneActive());
    }

    function effLimit(view) {
        const v = view || D;
        const vm = (v === D) ? effectiveViewMode() : (v.viewMode || "list");
        if (window.HubScroll && window.HubScroll.isScrollMode(vm)) return window.HubScroll.LIVE_LIMIT;
        return Number(v.limit || D.limit || 100);
    }

    function invalidateItemIndex() {
        D.idIndex = null;
    }

    function mainViewSig() {
        return `${curProvKey()}|${D.starMode ? "star" : folderIdOfView(D)}|${D.order}|${D.asc ? 1 : 0}|${D.searchMode ? D.searchQ : ""}|${filterKeyOf(D)}|${(isMount() || D.starMode) ? D.localFilter : ""}`;
    }

    // M9：挂载扫描轮询签名不含 localFilter，避免扫描期间在搜索框打字意外丢弃轮询
    function mainFilterPollSig() {
        return `${curProvKey()}|${D.starMode ? "star" : folderIdOfView(D)}|${D.order}|${D.asc ? 1 : 0}|${filterKeyOf(D)}`;
    }

    function abortMainAppend() {
        D.win.seq = (D.win.seq || 0) + 1;
        D.win.filling = false;
        if (D.appendAbort) {
            try { D.appendAbort.abort(); } catch (_) {}
            D.appendAbort = null;
        }
    }

    function markMainUserGesture() {
        D.userGestureUntil = Date.now() + 1000;
    }

    function clearMainUserGesture() {
        D.userGestureUntil = 0;
    }

    function takeMainUserGesture() {
        const ok = D.userGestureUntil > Date.now();
        D.userGestureUntil = 0;
        return ok;
    }

    function measureDriveViewport() {
        const shell = $("#drvShell");
        const panes = $("#drvPanes");
        if (!shell || !panes) return;
        const fixed = shell.classList.contains("vp-fixed") || shell.classList.contains("dual-on");
        if (!fixed) return;
        const rect = panes.getBoundingClientRect();
        const topAbs = rect.top + (window.scrollY || 0);
        if (topAbs <= 0) return;
        let padBottom = 16;
        const mainBox = $(".main");
        if (mainBox) {
            try { padBottom = Math.max(10, Math.ceil(parseFloat(getComputedStyle(mainBox).paddingBottom) || 16)); } catch (_) {}
        }
        panes.style.setProperty("--dp-top", `${Math.ceil(topAbs + padBottom + 6)}px`);
    }

    function syncMainFloatNav() {
        const nav = $("#drvFloatNav");
        const topBtn = $("#drvTopBtn");
        const botBtn = $("#drvBotBtn");
        if (!nav || !topBtn || !botBtn) return;
        const vm = effectiveViewMode();
        if (isAnySubPaneActive() || vm === "columns" || D.viewState !== "ok") {
            nav.hidden = true;
            return;
        }
        const wrap = $("#drvTblWrap");
        const shell = $("#drvShell");
        const innerScroll = !!(wrap && shell && (shell.classList.contains("vp-fixed") || shell.classList.contains("dual-on")));
        if (innerScroll) {
            const canScroll = wrap.scrollHeight > wrap.clientHeight + 48;
            nav.hidden = !canScroll;
            if (canScroll) {
                topBtn.disabled = wrap.scrollTop <= 8;
                botBtn.disabled = (wrap.scrollHeight - wrap.scrollTop - wrap.clientHeight) <= 8;
            }
        } else {
            const doc = document.documentElement;
            const sy = window.scrollY || doc.scrollTop || 0;
            const canScroll = doc.scrollHeight > window.innerHeight + 80;
            nav.hidden = !canScroll;
            if (canScroll) {
                topBtn.disabled = sy <= 16;
                botBtn.disabled = (doc.scrollHeight - sy - window.innerHeight) <= 16;
            }
        }
    }

    function syncViewportMode() {
        const shell = $("#drvShell");
        if (!shell) return;
        const isDualNow = !!(window.HubDual && window.HubDual.isDual && window.HubDual.isDual());
        const fixed = !isAnySubPaneActive() && (isMainScroll() || isDualNow);
        shell.classList.toggle("vp-fixed", fixed);
        if (fixed) requestAnimationFrame(() => { measureDriveViewport(); syncMainFloatNav(); });
        else requestAnimationFrame(syncMainFloatNav);
    }

    function pageMemKey(prov, folderId) {
        const lim = effLimit(D);
        const pg = isMainScroll() ? 1 : D.page;
        return `${prov}:${folderId || "0"}:${D.order}:${D.asc ? 1 : 0}:${pg}:${lim}`;
    }

    function pageMemKeyFor(view, limitOverride) {
        const v = view || D;
        const s = v.src || { kind: "115" };
        if (s.kind === "mount" || isVirtualList(v) || v.localFilter || (s.kind === "gd" && s.pageToken)) return "";
        const lim = Number(limitOverride || effLimit(v));
        const pg = (s.kind === "gd" || (window.HubScroll && window.HubScroll.isScrollMode(v.viewMode || "list"))) ? 1 : Math.max(1, Number(v.page || 1));
        return `${provKeyOf(s)}:${folderIdOfView(v) || "0"}:${v.order || "file_name"}:${v.asc !== false ? 1 : 0}:${pg}:${lim}`;
    }

    function putPageMem(k, val) {
        if (!k || !val || !Array.isArray(val.items) || val.items.length > PAGE_MEM_SINGLE_CAP) return;
        PAGE_MEM.delete(k);
        PAGE_MEM.set(k, val);
        let tot = 0;
        PAGE_MEM.forEach((v) => { tot += (v && Array.isArray(v.items)) ? v.items.length : 0; });
        while (PAGE_MEM.size > PAGE_MEM_MAX || (tot > PAGE_MEM_TOTAL_CAP && PAGE_MEM.size > 1)) {
            const firstK = PAGE_MEM.keys().next().value;
            const firstV = PAGE_MEM.get(firstK);
            tot -= (firstV && Array.isArray(firstV.items)) ? firstV.items.length : 0;
            PAGE_MEM.delete(firstK);
        }
    }

    function dropPageMem(prov, folderId) {
        const p = prov || curProvKey();
        const f = folderId === undefined ? (isGD() ? D.src.folderId : D.cid) : folderId;
        if (f === "*") {
            const pfx = `${p || "115"}:`;
            for (const k of Array.from(PAGE_MEM.keys())) {
                if (k.startsWith(pfx)) PAGE_MEM.delete(k);
            }
        } else {
            const pfx = `${p}:${f}:`;
            for (const k of Array.from(PAGE_MEM.keys())) {
                if (k.startsWith(pfx)) PAGE_MEM.delete(k);
            }
        }
        try {
            document.dispatchEvent(new CustomEvent("hubdrive:drop", { detail: { prov: p, folderId: String(f) } }));
        } catch (_) {}
    }

    function permSnapKeyFor(prov, folderId) {
        return `${prov}:${folderId || "0"}`;
    }

    function readPermSnapMap() {
        try {
            const raw = localStorage.getItem(PERM_SNAP_KEY);
            const obj = raw ? JSON.parse(raw) : null;
            return (obj && typeof obj === "object") ? obj : {};
        } catch (_) { return {}; }
    }

    function savePermSnap(prov, folderId, payload) {
        try {
            const map = readPermSnapMap();
            const k = permSnapKeyFor(prov, folderId);
            // 仅缓存轻量字段（最多 200 条），避免占用 localStorage 配额
            const lightItems = (payload.items || []).slice(0, 200).map((it) => ({
                id: it.id, parent_id: it.parent_id, name: it.name, is_dir: !!it.is_dir,
                size: it.size, mtime: it.mtime, ext: it.ext, pickcode: it.pickcode,
                sha1: it.sha1, ctrl: it.ctrl, locked: it.locked, lock_reason: it.lock_reason,
                is_top: Number(it.is_top || 0) === 1 ? 1 : 0,
                is_star: (it.is_star === 1 || it.is_star === 0) ? it.is_star : null,
                can_rapid: it.can_rapid, no_rapid_reason: it.no_rapid_reason,
                size_ready: !!it.size_ready, size_partial: !!it.size_partial,
                file_count: it.file_count, folder_count: it.folder_count,
                is_native_doc: !!it.is_native_doc, is_shortcut: !!it.is_shortcut,
            }));
            map[k] = {
                ts: Date.now(),
                expiresAt: Number(payload.expiresAt || 0),
                path: payload.path || [],
                total: Number(payload.total || 0),
                items: lightItems,
                scope: payload.scope || null,
                treeCached: !!payload.treeCached,
                sqliteIndex: !!payload.sqliteIndex,
                cachePolicy: payload.cachePolicy || null,
            };
            const ks = Object.keys(map);
            if (ks.length > PERM_SNAP_MAX) {
                ks.sort((a, b) => (map[a].ts || 0) - (map[b].ts || 0));
                for (let i = 0; i < ks.length - PERM_SNAP_MAX; i++) delete map[ks[i]];
            }
            localStorage.setItem(PERM_SNAP_KEY, JSON.stringify(map));
        } catch (_) {}
    }

    function dropPermSnap(prov, folderId) {
        dropPageMem(prov || curProvKey(), folderId || (isGD() ? D.src.folderId : D.cid));
        try {
            const map = readPermSnapMap();
            const k = permSnapKeyFor(prov || curProvKey(), folderId || (isGD() ? D.src.folderId : D.cid));
            if (k in map) {
                delete map[k];
                localStorage.setItem(PERM_SNAP_KEY, JSON.stringify(map));
            }
        } catch (_) {}
    }

    function gdOrderKey(ord) {
        const o = ord || D.order;
        if (o === "file_size") return "size";
        if (o === "user_utime") return "time";
        return "name";
    }

    function buildListUrl(view, opts) {
        opts = opts || {};
        const v = view || D;
        const s = v.src || { kind: "115" };
        const force = !!opts.force;
        const localOnly = !!opts.localOnly;
        const lim = Number(opts.limit || effLimit(v));
        const ord = v.order || "file_name";
        const asc = v.asc !== false;
        const page = Math.max(1, Number(v.page || 1));
        const flt = (!v.searchMode && isFilterOn(v)) ? v.fileFilter : null;
        const appendFilterParams = (params) => {
            if (!flt) return;
            if (flt.type) params.set("file_type", flt.type);
            else if (flt.suffix) params.set("suffix", flt.suffix);
        };
        if (s.kind === "gd") {
            const pt = opts.pageToken !== undefined ? String(opts.pageToken || "") : String(s.pageToken || "");
            const p = new URLSearchParams({
                folder: s.folderId || "root",
                corpus: s.corpus || "my_drive",
                drive_id: s.sharedDriveId || "",
                page_token: pt,
                limit: String(lim),
                order: gdOrderKey(ord),
                asc: asc ? "1" : "0",
            });
            appendFilterParams(p);
            if (force) p.set("refresh", "1");
            if (localOnly) p.set("local_only", "1");
            return `/api/gd/${s.driveId}/list?${p.toString()}`;
        }
        if (s.kind === "mount") {
            const off = opts.offset !== undefined ? Math.max(0, Number(opts.offset || 0)) : ((page - 1) * lim);
            const p = new URLSearchParams({
                path: s.mountPath || "",
                offset: String(off),
                limit: String(lim),
                o: ord,
                asc: asc ? "1" : "0",
            });
            appendFilterParams(p);
            if (v.localFilter && !flt) p.set("q", v.localFilter);
            if (force) p.set("refresh", "1");
            if (localOnly) p.set("local_only", "1");
            return `/api/mounts/${s.mountId}/list?${p.toString()}`;
        }
        const off = opts.offset !== undefined ? Math.max(0, Number(opts.offset || 0)) : ((page - 1) * lim);
        const base = s.kind === "p115" ? `/api/p115/${s.p115Id}` : "/api/drive";
        const c = s.kind === "p115" ? (s.p115Cid || v.cid || "0") : (v.cid || "0");
        const loQ = localOnly ? "&local_only=1" : "";
        if (v.starMode) {
            const p = new URLSearchParams({
                offset: String(off),
                limit: String(lim),
                o: ord,
                asc: asc ? "1" : "0",
            });
            if (isFilterOn(v)) {
                if (v.fileFilter.type) p.set("type", v.fileFilter.type);
                else if (v.fileFilter.suffix) p.set("suffix", v.fileFilter.suffix);
            }
            if (v.localFilter && String(v.localFilter).trim()) p.set("q", String(v.localFilter).trim());
            if (force) p.set("force", "1");
            if (localOnly) p.set("local_only", "1");
            return `${base}/starred?${p.toString()}`;
        }
        if (v.searchMode && v.searchQ) {
            return `${base}/search?cid=${encodeURIComponent(c)}&q=${encodeURIComponent(v.searchQ)}&offset=${off}&limit=${lim}${force ? "&force=1" : ""}${loQ}`;
        }
        const p = new URLSearchParams({
            cid: c,
            offset: String(off),
            limit: String(lim),
            o: ord,
            asc: asc ? "1" : "0",
        });
        appendFilterParams(p);
        if (force) p.set("force", "1");
        if (localOnly) p.set("local_only", "1");
        return `${base}/list?${p.toString()}`;
    }

    function emitRowsEventThrottled(count) {
        if (D.rowsEvtTimer) return;
        D.rowsEvtTimer = setTimeout(() => {
            D.rowsEvtTimer = null;
            try { document.dispatchEvent(new CustomEvent("hubdrive:rows", { detail: { count: D.items.length } })); } catch (_) {}
        }, 240);
    }

    function setMainWinState(st, errMsg) {
        D.win.state = st;
        D.win.err = errMsg || "";
        if (isMainScroll()) {
            renderTable();
            renderPager();
        }
    }

    function saveMainCacheSnapshot() {
        const curKeyId = isGD() ? (D.src.folderId || "root") : (isP115() ? (D.src.p115Cid || "0") : (isMount() ? (D.src.mountPath || "") : D.cid));
        const memK = (!isMount() && !isVirtualList(D) && !D.localFilter && (!isGD() || !D.src.pageToken)) ? pageMemKey(curProvKey(), curKeyId) : "";
        if (!memK || D.items.length > PAGE_MEM_SINGLE_CAP) return;
        const isPermOrSq = !!(D.sqliteIndex || (D.cachePolicy && D.cachePolicy.is_permanent));
        putPageMem(memK, {
            ts: D.fetchedAt || Date.now(),
            isPerm: isPermOrSq,
            path: D.path,
            total: D.total,
            items: D.items.slice(),
            scope: D.scope,
            treeCached: D.treeCached,
            treeOversized: D.treeOversized,
            sqliteIndex: D.sqliteIndex,
            cacheRev: D.cacheRev,
            starMode: !!D.starMode,
            starRev: Number(D.starRev || 0),
            starMeta: D.starMeta ? Object.assign({}, D.starMeta) : null,
            starSavedOrder: D.starSavedOrder ? Object.assign({}, D.starSavedOrder) : null,
            starServerFiltered: !!D.starServerFiltered,
            warmOrderDeferred: D.warmOrderDeferred ? Object.assign({}, D.warmOrderDeferred) : null,
            cachePolicy: D.cachePolicy,
            cacheExpiresAt: D.cacheExpiresAt,
            win: window.HubScroll ? window.HubScroll.cloneWin(D.win) : null,
        });
    }

    // 0-API 来源（Emby SQLite / 115 或 GD 内存子树快照 / 挂载盘）：目录树已就绪即自动 0-API 串行填满全目录（上限 60,000）
    async function startMainLocalFill(opts) {
        opts = opts || {};
        if (!window.HubScroll || !isMainScroll()) return;
        const w = D.win;
        if (w.origin !== "local" || !w.hasMore || w.filling) return;
        const cap = Number(opts.cap || window.HubScroll.LOCAL_AUTO_CAP);
        if (!opts.manual && D.items.length >= cap) return;

        const dirSeq = D.reqSeq;
        const sig = mainViewSig();
        const tabId = D.activeTabId;
        const seq = ++w.seq;
        if (D.appendAbort) { try { D.appendAbort.abort(); } catch (_) {} }
        const ctrl = new AbortController();
        D.appendAbort = ctrl;
        w.filling = true;
        w.state = "loading";
        renderPager();

        const seen = new Set(D.items.map((x) => x && x.id).filter(Boolean));
        try {
            while (w.hasMore && D.items.length < cap) {
                if (dirSeq !== D.reqSeq || seq !== w.seq || sig !== mainViewSig() || tabId !== D.activeTabId || !isMainScroll()) return;
                if (document.hidden && !opts.ignoreHidden) {
                    w.state = "idle";
                    renderPager();
                    return;
                }
                const plan = window.HubScroll.planNext(w, D.src.kind);
                if (!plan) { w.hasMore = false; break; }
                const url = buildListUrl(D, { offset: plan.offset, pageToken: plan.pageToken, limit: plan.limit, localOnly: plan.localOnly });
                const r = await fetch(url, { credentials: "same-origin", signal: ctrl.signal });
                if (dirSeq !== D.reqSeq || seq !== w.seq || sig !== mainViewSig() || tabId !== D.activeTabId) return;
                if (r.status === 401) { location.href = "/login"; return; }
                const data = await r.json().catch(() => ({}));
                if (r.status === 409 && data && data.local_miss) {
                    // M3：保留 hasMore，不伪装成已加载全部，避免差异对比误判“独有”
                    w.state = "stale";
                    w.err = "本地缓存已更新，请重新加载";
                    renderTable();
                    renderPager();
                    return;
                }
                if (!r.ok || data.ok === false) {
                    w.state = "error";
                    w.err = data.error || ("HTTP " + r.status);
                    renderTable();
                    renderPager();
                    return;
                }
                if (D.src.kind === "gd") {
                    D.total = Number(data.total || Math.max(D.total, D.items.length));
                } else {
                    D.total = Number(data.count || Math.max(D.total, D.items.length));
                }
                const res = window.HubScroll.acceptChunk(w, D.items, seen, D.src.kind, data, plan.limit);
                invalidateItemIndex();
                if (res.action === "scanning") {
                    if (isFilterOn(D)) {
                        D.filterMeta = {
                            recursive: data.recursive !== false,
                            source: String(data.filter_source || "scan"),
                            partial: !!data.partial,
                            partialReason: String(data.partial_reason || ""),
                            scanning: true,
                            scan: data.scan || { dirs: 0, entries: 0 },
                        };
                    }
                    renderBanners();
                    renderTable();
                    renderPager();
                    const snapPoll = mainFilterPollSig();
                    cancelFilterPollTimer();
                    D.filterPollTimer = setTimeout(() => {
                        D.filterPollTimer = null;
                        if (mainFilterPollSig() === snapPoll && isFilterOn(D)) {
                            startMainLocalFill({ manual: true });
                        }
                    }, 1000);
                    return;
                }
                if (res.action === "restart") {
                    w.filling = false;
                    rebuildMainFromLocal();
                    return;
                }
                if (res.action === "stale") {
                    w.state = "stale";
                    w.err = "目录内容已变更，请重新加载";
                    renderTable();
                    renderPager();
                    return;
                }
                renderTable();
                renderHeadStat();
                renderPager();
                emitRowsEventThrottled(D.items.length);
                if (D.locateTargetFid) {
                    const hitLoc = D.items.find((x) => String(x.id) === D.locateTargetFid);
                    if (hitLoc) {
                        D.locateTargetFid = "";
                        D.selected.clear();
                        D.selected.add(hitLoc.id);
                        D.focusFid = hitLoc.id;
                        D.lastAnchorFid = hitLoc.id;
                        syncRowSelectionUI();
                        renderActionState();
                        scrollMainToItemId(hitLoc.id);
                    }
                }
                if (res.action === "done" || !w.hasMore) break;
                // 让出一帧保证滚轮/点击零阻塞
                await new Promise((resolve) => requestAnimationFrame(resolve));
            }
            if (dirSeq === D.reqSeq && seq === w.seq && sig === mainViewSig()) {
                w.state = "idle";
                saveMainCacheSnapshot();
                renderTable();
                renderHeadStat();
                renderPager();
                if (D.locateTargetFid) {
                    D.locateTargetFid = "";
                    toast("已进入所在目录（未在目录中找到目标文件）", "info");
                }
                try { document.dispatchEvent(new CustomEvent("hubdrive:rows", { detail: { count: D.items.length } })); } catch (_) {}
            }
        } catch (err) {
            if (err && err.name === "AbortError") return;
            if (dirSeq !== D.reqSeq || seq !== w.seq) return;
            w.state = "error";
            w.err = (err && err.message) || "加载失败";
            renderTable();
            renderPager();
        } finally {
            if (seq === w.seq) {
                w.filling = false;
                if (D.appendAbort === ctrl) D.appendAbort = null;
            }
        }
    }

    // 建树完成或本地 cache_rev 变更时，从 0 完整重建并按锚点保住当前滚动位置（绝不跨来源混拼）
    async function rebuildMainFromLocal(opts) {
        opts = opts || {};
        if (!window.HubScroll || !isMainScroll()) return;
        const dirSeq = D.reqSeq;
        const sig = mainViewSig();
        const tabId = D.activeTabId;
        const anchor = opts.anchor || (D.vlist ? D.vlist.getAnchor() : null);
        const wrap = $("#drvTblWrap");
        const prevScrollTop = opts.scrollTop !== undefined ? opts.scrollTop : (wrap ? wrap.scrollTop : 0);
        const targetCount = Math.max(Number(opts.targetDepth || D.items.length), window.HubScroll.LOCAL_LIMIT);
        const prevRestarts = Number(D.win.revRestarts || 0);
        abortMainAppend();
        const seq = ++D.win.seq;
        const ctrl = new AbortController();
        D.appendAbort = ctrl;

        try {
            const url0 = buildListUrl(D, { offset: 0, pageToken: "", limit: window.HubScroll.LOCAL_LIMIT, localOnly: D.src.kind !== "mount" });
            const r0 = await fetch(url0, { credentials: "same-origin", signal: ctrl.signal });
            if (dirSeq !== D.reqSeq || seq !== D.win.seq || sig !== mainViewSig() || tabId !== D.activeTabId) return;
            const d0 = await r0.json().catch(() => ({}));
            if (r0.status === 409 && d0 && d0.local_miss) {
                setMainWinState("stale", "目录缓存已更新，请点击重新加载");
                return;
            }
            if (!r0.ok || d0.ok === false) return;

            const staged = Array.isArray(d0.items) ? d0.items.slice() : [];
            const seen = new Set(staged.map((x) => x && x.id).filter(Boolean));
            const tmpWin = window.HubScroll.createWin();
            tmpWin.revRestarts = prevRestarts;
            window.HubScroll.initWinFromFirst(tmpWin, D.src.kind, d0, window.HubScroll.LOCAL_LIMIT, { keepRestarts: true });
            let newTotal = Number((D.src.kind === "gd" ? d0.total : d0.count) || staged.length);

            while (tmpWin.hasMore && staged.length < Math.min(targetCount, window.HubScroll.LOCAL_AUTO_CAP)) {
                const plan = window.HubScroll.planNext(tmpWin, D.src.kind);
                if (!plan) break;
                const u = buildListUrl(D, { offset: plan.offset, pageToken: plan.pageToken, limit: plan.limit, localOnly: plan.localOnly });
                const rr = await fetch(u, { credentials: "same-origin", signal: ctrl.signal });
                if (dirSeq !== D.reqSeq || seq !== D.win.seq || sig !== mainViewSig() || tabId !== D.activeTabId) return;
                const dd = await rr.json().catch(() => ({}));
                if (!rr.ok || dd.ok === false) break;
                newTotal = Number((D.src.kind === "gd" ? dd.total : dd.count) || Math.max(newTotal, staged.length));
                const acc = window.HubScroll.acceptChunk(tmpWin, staged, seen, D.src.kind, dd, plan.limit);
                if (acc.action !== "append") break;
            }

            D.items = staged;
            D.total = newTotal;
            D.treeCached = !!d0.tree_cached;
            D.treeWarming = !!d0.tree_warming;
            D.treeReconciling = !!d0.tree_reconciling;
            D.treeDirty = !!d0.tree_dirty;
            D.treeOversized = !!d0.tree_oversized;
            D.sqliteIndex = !!d0.sqlite_index;
            D.cacheRev = String(d0.cache_rev || D.cacheRev || "");
            D.cacheExpiresAt = Number(d0.cache_expires_at || D.cacheExpiresAt || 0);
            D.fromCache = true;
            D.fetchedAt = Date.now();
            D.win = Object.assign(tmpWin, { seq: D.win.seq });
            if (isFilterOn(D) && d0.filter_source) {
                D.filterMeta = {
                    recursive: d0.recursive !== false,
                    source: String(d0.filter_source || ""),
                    partial: !!d0.partial,
                    partialReason: String(d0.partial_reason || ""),
                    scanning: !!d0.scanning,
                    scan: d0.scan || { dirs: 0, entries: 0 },
                };
            }
            invalidateItemIndex();
            pruneHiddenSelection();
            renderBanners();
            renderTable();
            if (anchor && D.vlist) D.vlist.restoreAnchor(anchor);
            else if (wrap) wrap.scrollTop = prevScrollTop;
            renderHeadStat();
            renderPager();
            renderActionState();
            saveMainCacheSnapshot();
            if (D.win.origin === "local" && D.win.hasMore) {
                startMainLocalFill();
            }
        } catch (err) {
            if (err && err.name === "AbortError") return;
        } finally {
            if (D.appendAbort === ctrl) D.appendAbort = null;
        }
    }

    // 115 / GD live 触底按需追加（硬守卫：手势令牌 + 单飞 + 全局 115 互斥 + 1.2s 间隔 + 10 页软停 + 429/错误绝不自动重试）
    async function appendMainNextPage(opts) {
        opts = opts || {};
        const manual = !!opts.manual;
        if (!window.HubScroll || !isMainScroll()) return;
        const w = D.win;
        if (!w.hasMore || w.state === "loading" || w.filling || D.viewState !== "ok") return;

        // S4：失败、冷却、过期或软停状态绝不随滚动自动重试，必须由用户主动点击按钮
        if (!manual && (w.state === "error" || w.state === "cooldown" || w.state === "stale" || w.state === "paused")) {
            return;
        }

        if (w.origin === "local") {
            return startMainLocalFill({ manual: true, cap: D.items.length + window.HubScroll.LOCAL_LIMIT * 4 });
        }

        const held115 = isAny115();
        if (held115 && D.cooldownUntil > Date.now()) {
            setMainWinState("cooldown", "115 接口冷却中，请稍候手动继续加载");
            return;
        }
        if (!manual) {
            if (D.localFilter) return;
            if (!takeMainUserGesture()) return;
            if (w.autoPages >= window.HubScroll.LIVE_AUTO_PAGES) {
                setMainWinState("paused", "");
                return;
            }
            if ((Date.now() - (w.lastFetchAt || 0)) < window.HubScroll.LIVE_MIN_GAP_MS) return;
        } else {
            w.autoPages = 0;
        }
        if (held115 && window._hub115LiveBusy) return;

        const plan = window.HubScroll.planNext(w, D.src.kind);
        if (!plan) { w.hasMore = false; renderPager(); return; }

        const dirSeq = D.reqSeq;
        const sig = mainViewSig();
        const tabId = D.activeTabId;
        const seq = ++w.seq;
        if (D.appendAbort) { try { D.appendAbort.abort(); } catch (_) {} }
        const ctrl = new AbortController();
        D.appendAbort = ctrl;
        if (held115) window._hub115LiveBusy = true;
        // S4：发起请求时立即记录时间戳，失败同样受 1.2s 间隔约束
        w.lastFetchAt = Date.now();
        setMainWinState("loading", "");

        try {
            const url = buildListUrl(D, { offset: plan.offset, pageToken: plan.pageToken, limit: plan.limit, localOnly: false });
            const r = await fetch(url, { credentials: "same-origin", signal: ctrl.signal });
            if (dirSeq !== D.reqSeq || seq !== w.seq || sig !== mainViewSig() || tabId !== D.activeTabId) return;
            if (r.status === 401) { location.href = "/login"; return; }
            const data = await r.json().catch(() => ({}));
            if (data && Number(data.cooldown || 0) > 0) setCooldown(Number(data.cooldown));
            if (!r.ok || data.ok === false) {
                if (r.status === 429 || (data && data.cooldown > 0)) {
                    setMainWinState("cooldown", data.error || "请求过于频繁，请冷却后点击继续加载");
                } else {
                    setMainWinState("error", data.error || ("HTTP " + r.status));
                }
                return;
            }
            if (D.src.kind === "gd") {
                D.src.nextPageToken = data.next_page_token || "";
                D.total = Number(data.total || Math.max(D.total, D.items.length));
            } else {
                const newCnt = Number(data.count || 0);
                if (newCnt > 0) D.total = newCnt;
            }
            const seen = new Set(D.items.map((x) => x && x.id).filter(Boolean));
            const res = window.HubScroll.acceptChunk(w, D.items, seen, D.src.kind, data, plan.limit);
            if (!manual) w.autoPages = (w.autoPages || 0) + 1;
            invalidateItemIndex();
            if (isFilterOn(D) && data.filter_source) {
                D.filterMeta = {
                    recursive: data.recursive !== false,
                    source: String(data.filter_source || ""),
                    partial: !!data.partial,
                    partialReason: String(data.partial_reason || ""),
                    scanning: !!data.scanning,
                    scan: data.scan || { dirs: 0, entries: 0 },
                };
            }
            if (res.action === "scanning") {
                renderBanners();
                renderTable();
                renderPager();
                const snapPoll = mainFilterPollSig();
                cancelFilterPollTimer();
                D.filterPollTimer = setTimeout(() => {
                    D.filterPollTimer = null;
                    if (mainFilterPollSig() === snapPoll && isFilterOn(D)) {
                        appendMainNextPage({ manual: true });
                    }
                }, 1000);
                return;
            }
            if (res.action === "switch" || res.action === "restart") {
                rebuildMainFromLocal();
                return;
            }
            if (res.action === "stale") {
                setMainWinState("stale", "目录索引已更新，请点击重新加载");
                return;
            }
            renderBanners();
            renderTable();
            renderHeadStat();
            renderPager();
            emitRowsEventThrottled(D.items.length);
        } catch (err) {
            if (err && err.name === "AbortError") return;
            if (dirSeq !== D.reqSeq || seq !== w.seq) return;
            setMainWinState("error", (err && err.message) || "加载下一页失败");
        } finally {
            // S3：按请求开始时记录的 held115 精准释放锁，切源后绝不卡死
            if (held115) window._hub115LiveBusy = false;
            if (D.appendAbort === ctrl) D.appendAbort = null;
        }
    }

    async function fetchPage(opts) {
        opts = opts || {};
        const force = !!opts.force;
        const keepSel = !!opts.keepSel;
        const skipMem = !!opts.skipMem;
        const seq = ++D.reqSeq;
        D.fetchingPage = true;
        clearMainUserGesture();
        abortMainAppend();
        D.warmOrderDeferred = null;
        if (D.abortCtrl) { try { D.abortCtrl.abort(); } catch (_) {} }
        const ctrl = new AbortController();
        D.abortCtrl = ctrl;

        const scrollOn = isMainScroll();
        const reqLim = effLimit(D);
        // M10：滚动模式无论是否 silent/keepSel，始终以第 1 页为起点校验/拉取
        if (scrollOn) {
            D.page = 1;
            if (isGD()) { D.src.pageToken = ""; D.src.tokenStack = []; }
        }

        const curKeyId = isGD() ? (D.src.folderId || "root") : (isP115() ? (D.src.p115Cid || "0") : (isMount() ? (D.src.mountPath || "") : D.cid));
        cancelFilterPollTimer();
        const canUsePermSnap = !isMount() && !force && !skipMem && !isVirtualList(D) && !D.localFilter
            && (isGD() ? (!D.src.pageToken && D.order === "file_name" && D.asc) : (D.page === 1 && D.order === "file_name" && D.asc));
        const memK = (!isMount() && !isVirtualList(D) && !D.localFilter && (!isGD() || !D.src.pageToken)) ? pageMemKey(curProvKey(), curKeyId) : "";
        if (force || skipMem) {
            if (force) dropPermSnap(curProvKey(), curKeyId);
            dropPageMem(curProvKey(), curKeyId);
        }

        let hydratedFromSnap = false;
        let skipNetwork = false;
        const prevRev = D.cacheRev || "";
        const prevCid = curKeyId;
        const wasDirty = !!D.win.dirty;
        const prevLoadedCount = D.items.length;
        const prevScrollAnchor = (scrollOn && opts.silent && D.vlist) ? D.vlist.getAnchor() : null;
        const prevWrapTop = (scrollOn && opts.silent && $("#drvTblWrap")) ? $("#drvTblWrap").scrollTop : 0;

        if (!force && !skipMem && memK && PAGE_MEM.has(memK)) {
            const m = PAGE_MEM.get(memK);
            const nowSec = Math.floor(Date.now() / 1000);
            const stillFresh = m && (m.isPerm || (m.cacheExpiresAt > 0 && nowSec < m.cacheExpiresAt - 2) || (Date.now() - m.ts < 60000));
            if (m && Array.isArray(m.items)) {
                D.path = m.path || D.path || [];
                D.items = m.items.slice();
                D.total = Number(m.total || m.items.length);
                D.scope = m.scope || null;
                D.fromCache = true;
                D.treeCached = !!m.treeCached;
                D.treeWarming = false;
                D.treeDirty = false;
                D.treeReconciling = false;
                D.treeOversized = !!m.treeOversized;
                D.sqliteIndex = !!m.sqliteIndex;
                D.cacheRev = m.cacheRev || "";
                D.cachePolicy = m.cachePolicy || null;
                D.cacheExpiresAt = Number(m.cacheExpiresAt || 0);
                if (m.win && window.HubScroll) {
                    D.win = window.HubScroll.cloneWin(m.win);
                } else if (window.HubScroll) {
                    window.HubScroll.initWinFromFirst(D.win, D.src.kind, {
                        items: D.items, count: D.total, total: D.total,
                        tree_cached: D.treeCached, sqlite_index: D.sqliteIndex,
                        tree_oversized: D.treeOversized, cache_rev: D.cacheRev,
                        next_page_token: "",
                    }, reqLim);
                }
                invalidateItemIndex();
                if (!keepSel) {
                    D.selected.clear();
                    D.focusFid = "";
                    D.lastAnchorFid = "";
                }
                hydratedFromSnap = true;
                const hasCompleteTree = !!(m.treeCached || m.sqliteIndex || m.treeOversized || (!isGD() && D.cid === "0") || (isGD() && (!D.src.folderId || D.src.folderId === "root")));
                skipNetwork = stillFresh && hasCompleteTree && !opts.silent;
                D.fetchedAt = m.ts;
                updateHash();
                syncActiveTabMeta();
                renderAll();
                if (skipNetwork) {
                    if (seq === D.reqSeq) D.fetchingPage = false;
                    syncExpandAfterFetch(false);
                    if (scrollOn && D.win.origin === "local" && D.win.hasMore) startMainLocalFill();
                    return;
                }
            }
        }
        if (!hydratedFromSnap && canUsePermSnap) {
            const snap = readPermSnapMap()[permSnapKeyFor(curProvKey(), curKeyId)];
            const snapValid = snap && Array.isArray(snap.items) && (!snap.expiresAt || Date.now() < snap.expiresAt);
            if (snapValid) {
                D.path = snap.path || D.path || [];
                D.items = snap.items.slice();
                D.total = Number(snap.total || snap.items.length);
                D.scope = snap.scope || null;
                D.fromCache = true;
                D.treeCached = !!snap.treeCached;
                D.treeWarming = false;
                D.treeDirty = false;
                D.treeReconciling = false;
                D.sqliteIndex = !!snap.sqliteIndex;
                D.cacheRev = snap.cacheRev || "";
                D.cachePolicy = snap.cachePolicy || null;
                D.cacheExpiresAt = snap.expiresAt ? Math.floor(snap.expiresAt / 1000) : 0;
                // M1：轻量快照分支必须重置 win，避免携带上一目录的游标或状态
                if (window.HubScroll) {
                    D.win = window.HubScroll.createWin();
                    window.HubScroll.initWinFromFirst(D.win, D.src.kind, {
                        items: D.items, count: D.total, total: D.total,
                        tree_cached: D.treeCached, sqlite_index: D.sqliteIndex,
                        cache_rev: D.cacheRev, next_page_token: "",
                    }, reqLim);
                }
                invalidateItemIndex();
                if (!keepSel) {
                    D.selected.clear();
                    D.focusFid = "";
                    D.lastAnchorFid = "";
                }
                hydratedFromSnap = true;
                renderAll();
            }
        }

        if (!hydratedFromSnap && !opts.silent && !keepSel) {
            D.selected.clear();
            D.focusFid = "";
            D.lastAnchorFid = "";
            renderActionState();
        }
        closeCtxMenu();
        closeMoreMenu();
        if (!hydratedFromSnap && !opts.silent && !keepSel) closeInspector();

        if (!isGD() && !isP115() && !isMount() && D.shortcuts && D.shortcuts.configured === false && !force) {
            if (seq === D.reqSeq) D.fetchingPage = false;
            renderUnconfigured115();
            return;
        }
        if (!hydratedFromSnap) dropForeignRows();
        let skelTimer = (hydratedFromSnap || opts.silent)
            ? null
            : setTimeout(() => {
                if (seq !== D.reqSeq) return;
                renderSkeleton();
                const ct = $("#drvCacheTag");
                if (ct) { ct.textContent = "加载中…"; ct.className = "drv-cache-tag"; }
            }, 220);

        const reqFilterSig = filterKeyOf(D);
        const url = buildListUrl(D, { force: opts.isScanPoll ? false : force, limit: reqLim });

        try {
            const r = await fetch(url, { credentials: "same-origin", signal: ctrl.signal });
            if (r.status === 401) { location.href = "/login"; return; }
            const data = await r.json().catch(() => ({}));
            if (seq !== D.reqSeq || reqFilterSig !== filterKeyOf(D)) return;
            // GD 分页模式 mem: 游标失效返 409 时自动回到第 1 页重拉
            if (r.status === 409 && data && data.local_miss && isGD() && D.src.pageToken) {
                D.src.pageToken = "";
                D.src.tokenStack = [];
                return fetchPage({ force: false, keepSel });
            }
            if (!r.ok || data.ok === false) {
                if (data.cooldown) setCooldown(data.cooldown);
                throw Object.assign(new Error(data.error || ("HTTP " + r.status)), { data, status: r.status });
            }
            if (skelTimer) clearTimeout(skelTimer);
            const nextRev = String(data.cache_rev || "");
            const nextStarRev = Number(data.star_rev || 0);
            const prevStarRev = Number(D.starRev || 0);
            const starRevSame = !nextStarRev || !prevStarRev || nextStarRev === prevStarRev;
            const expComplete = !D.expanded.size || Array.from(D.expanded).every((id) => D.expKids.has(id));
            const sameSilentRev = !!(opts.silent && !force && !wasDirty && !D.starMode && prevRev && nextRev && prevRev === nextRev && starRevSame && prevCid === curKeyId && D.items.length > 0 && D.viewState === "ok");

            // S5：静默校验 rev 未变化时，保留已加载的全量 D.items 与 D.win，绝不用首批 200 条截断！
            if (sameSilentRev && expComplete && !data.tree_warming && !data.tree_reconciling && !data.tree_dirty) {
                D.fetchedAt = Date.now();
                D.cacheExpiresAt = Number(data.cache_expires_at || D.cacheExpiresAt || 0);
                D.treeWarming = false;
                D.treeReconciling = false;
                D.treeDirty = false;
                renderPager();
                renderActionState();
                if (scrollOn && D.win.origin === "local" && D.win.hasMore && !D.win.filling) startMainLocalFill();
                return;
            }

            // M1：即将应用新的网络数据前，作废快照预展示期间可能发起的旧追加请求
            abortMainAppend();

            // S5：滚动模式下静默刷新（如写操作后）命中本地目录且已滚动超过首批，走暂存全深度重建，不截回 200 条
            const incomingIsLocal = (data && data.filter_source)
                ? (data.filter_source === "tree" || data.filter_source === "scan")
                : (isMount() || Boolean(data.sqlite_index || data.tree_cached));
            if (scrollOn && opts.silent && !data.scanning && !D.starMode && incomingIsLocal && prevCid === curKeyId && prevLoadedCount > reqLim) {
                D.treeCached = !!data.tree_cached;
                D.sqliteIndex = !!data.sqlite_index;
                D.cacheRev = nextRev;
                D.cachePolicy = data.cache_policy || D.cachePolicy;
                D.cacheExpiresAt = Number(data.cache_expires_at || 0);
                D.win.dirty = false;
                rebuildMainFromLocal({ anchor: prevScrollAnchor, scrollTop: prevWrapTop, targetDepth: prevLoadedCount });
                return;
            }

            if (isFilterOn(D)) {
                D.filterMeta = {
                    recursive: data.recursive !== false,
                    source: String(data.filter_source || ""),
                    partial: !!data.partial,
                    partialReason: String(data.partial_reason || ""),
                    scanning: !!data.scanning,
                    scan: data.scan || { dirs: 0, entries: 0 },
                };
            } else {
                D.filterMeta = null;
            }

            if (isGD()) {
                D.src.corpus = data.corpus_kind || D.src.corpus;
                D.src.sharedDriveId = data.shared_drive_id || D.src.sharedDriveId;
                D.src.folderId = data.folder_id || D.src.folderId;
                D.src.nextPageToken = data.next_page_token || "";
                D.path = (data.path || []).map((n) => ({ cid: n.id, name: n.name }));
                D.items = data.items || [];
                D.total = Number(data.total != null ? data.total : (data.count != null ? data.count : D.items.length));
                D.scope = null;
                D.fromCache = !!data.cached;
                D.treeCached = !!data.tree_cached;
                D.treeWarming = !!data.tree_warming;
                D.treeDirty = !!data.tree_dirty;
                D.treeReconciling = !!data.tree_reconciling;
                D.treeOversized = !!data.tree_oversized;
                D.sqliteIndex = false;
                D.cacheRev = nextRev;
                D.cachePolicy = data.cache_policy || null;
                D.cacheExpiresAt = Number(data.cache_expires_at || 0);
                highlightGdSpaces();
                scheduleWarmBackfill();
            } else if (isMount()) {
                D.src.mountPath = data.path || "";
                D.src.mountKind = data.mount_kind || D.src.mountKind;
                D.src.mountReadOnly = !!data.read_only;
                D.path = (data.crumbs || []).map((n) => ({ cid: n.id, name: n.name }));
                D.items = data.items || [];
                D.total = Number(data.count || D.items.length);
                D.scope = null;
                D.fromCache = false;
                D.treeCached = false;
                D.treeWarming = false;
                D.treeDirty = false;
                D.treeReconciling = false;
                D.treeOversized = false;
                D.sqliteIndex = false;
                D.cacheRev = "";
                D.cachePolicy = null;
                D.cacheExpiresAt = 0;
            } else {
                if (isP115()) {
                    D.src.p115Cid = String(data.cid || D.src.p115Cid || "0");
                    D.cid = D.src.p115Cid;
                }
                D.path = data.path || D.path || [];
                D.total = Number(data.count || 0);
                D.items = data.items || [];
                D.scope = data.scope || null;
                D.fromCache = !!data.from_cache;
                D.treeCached = !!data.tree_cached;
                D.treeWarming = !!data.tree_warming;
                D.treeDirty = !!data.tree_dirty;
                D.treeReconciling = !!data.tree_reconciling;
                D.treeOversized = !!data.tree_oversized;
                D.sqliteIndex = !!data.sqlite_index;
                D.cacheRev = nextRev;
                if (data.star_rev !== undefined) D.starRev = Number(data.star_rev || 0);
                D.starMeta = D.starMode ? {
                    fetchedAt: Number(data.fetched_at || 0),
                    stale: !!data.stale,
                    complete: data.complete !== false,
                    totalStarred: Number(data.total_starred || data.count || 0),
                } : null;
                D.cachePolicy = data.cache_policy || null;
                D.cacheExpiresAt = Number(data.cache_expires_at || 0);
                if (data.cooldown > 0) setCooldown(data.cooldown);
                highlightShortcut();
                scheduleWarmBackfill();
            }
            if (window.HubScroll) {
                window.HubScroll.initWinFromFirst(D.win, D.src.kind, data, reqLim);
            }
            invalidateItemIndex();
            D.fetchedAt = Date.now();
            const isPermOrSq = !!(D.sqliteIndex || (D.cachePolicy && D.cachePolicy.is_permanent));
            if (memK) saveMainCacheSnapshot();
            const longTtl = !!(D.cachePolicy && D.cachePolicy.source !== "default" && Number(D.cachePolicy.effective_ttl || 0) >= 3600);
            const readyToPersistSnap = (!D.treeWarming && !D.treeReconciling) || D.treeCached || D.sqliteIndex;
            if (readyToPersistSnap && (isPermOrSq || longTtl) && !isVirtualList(D) && (isGD() ? (!D.src.pageToken && D.order === "file_name" && D.asc) : (D.page === 1 && D.order === "file_name" && D.asc))) {
                savePermSnap(curProvKey(), isGD() ? (D.src.folderId || "root") : D.cid, {
                    path: D.path, total: D.total, items: D.items.slice(0, 200), scope: D.scope,
                    treeCached: D.treeCached, sqliteIndex: D.sqliteIndex, cacheRev: D.cacheRev, cachePolicy: D.cachePolicy,
                    expiresAt: (!isPermOrSq && D.cacheExpiresAt > 0) ? (D.cacheExpiresAt * 1000) : 0,
                });
            }
            updateHash();
            syncActiveTabMeta();
            pruneHiddenSelection();
            renderAll();
            if (D.locateTargetFid) {
                const wantFid = D.locateTargetFid;
                const hit = D.items.find((x) => String(x.id) === wantFid);
                if (hit) {
                    D.locateTargetFid = "";
                    D.selected.clear();
                    D.selected.add(hit.id);
                    D.focusFid = hit.id;
                    D.lastAnchorFid = hit.id;
                    syncRowSelectionUI();
                    renderActionState();
                    scrollMainToItemId(hit.id);
                } else if (!(scrollOn && !data.scanning && D.win.origin === "local" && D.win.hasMore)) {
                    D.locateTargetFid = "";
                    toast("已进入所在目录（目标文件不在当前页）", "info");
                }
            }
            if (isMount() && isFilterOn(D) && data.scanning) {
                const snapPoll = mainFilterPollSig();
                D.filterPollTimer = setTimeout(() => {
                    D.filterPollTimer = null;
                    if (mainFilterPollSig() === snapPoll && isFilterOn(D)) {
                        fetchPage({ silent: true, isScanPoll: true });
                    }
                }, 1000);
                return;
            }
            if (!opts.silent && !keepSel) {
                const wrap = $("#drvTblWrap");
                if (wrap) wrap.scrollTop = 0;
            } else if (prevScrollAnchor && D.vlist) {
                D.vlist.restoreAnchor(prevScrollAnchor);
            } else if (opts.silent && $("#drvTblWrap")) {
                $("#drvTblWrap").scrollTop = prevWrapTop;
            }
            syncExpandAfterFetch(force);
            // 滚动模式 + 0-API 目录树/索引/挂载：自动 0-API 加载全部
            if (scrollOn && !data.scanning && D.win.origin === "local" && D.win.hasMore) {
                startMainLocalFill();
            }
            if (D.insOpen) {
                if (D.selected.size > 1) renderMultiInspector();
                else if (D.insFid && D.insFid !== D.cid && D.insFid !== D.src.folderId && !findItem(D.insFid)) closeInspector();
            }
        } catch (err) {
            if (skelTimer) clearTimeout(skelTimer);
            if (err && err.name === "AbortError") return;
            if (seq !== D.reqSeq) return;
            if (!hydratedFromSnap) renderError(err.message || "加载失败", err.status, err.data);
        } finally {
            if (seq === D.reqSeq) D.fetchingPage = false;
        }
    }

    function itemsOrderMatches(curItems, freshItems) {
        if (!Array.isArray(curItems) || !Array.isArray(freshItems)) return true;
        const n = Math.min(curItems.length, freshItems.length);
        if (n === 0) return curItems.length === freshItems.length;
        for (let i = 0; i < n; i++) {
            if (String((curItems[i] && curItems[i].id) || "") !== String((freshItems[i] && freshItems[i].id) || "")) {
                return false;
            }
        }
        return true;
    }

    function enrichItemsInPlace(curItems, freshItems) {
        if (!Array.isArray(curItems) || !curItems.length || !Array.isArray(freshItems) || !freshItems.length) return false;
        const byId = new Map();
        for (const x of freshItems) {
            if (x && x.id) byId.set(String(x.id), x);
        }
        let changed = false;
        for (const it of curItems) {
            if (!it || !it.id) continue;
            const fresh = byId.get(String(it.id));
            if (!fresh) continue;
            if (it.is_dir && fresh.size_ready) {
                if (!it.size_ready || Number(it.size || 0) !== Number(fresh.size || 0) || Number(it.file_count || 0) !== Number(fresh.file_count || 0)) {
                    it.size = Number(fresh.size || 0);
                    it.file_count = Number(fresh.file_count || 0);
                    it.folder_count = Number(fresh.folder_count || 0);
                    it.size_ready = true;
                    it.size_partial = !!fresh.size_partial;
                    changed = true;
                }
            }
            if (fresh.mtime && !it.mtime) { it.mtime = fresh.mtime; changed = true; }
            if (fresh.is_top !== undefined && Number(it.is_top || 0) !== Number(fresh.is_top || 0)) {
                it.is_top = Number(fresh.is_top || 0);
                changed = true;
            }
            if (fresh.is_star !== undefined && fresh.is_star !== null && it.is_star !== fresh.is_star) {
                it.is_star = fresh.is_star;
                changed = true;
            }
        }
        return changed;
    }

    function scheduleWarmBackfill() {
        if (D.warmTimer) { clearTimeout(D.warmTimer); D.warmTimer = null; }
        if (isMount()) return;
        const needPoll = !!(D.treeWarming || D.treeReconciling || D.treeDirty);
        if (!needPoll) return;
        const wasWarming = !!D.treeWarming;
        const startRev = D.cacheRev || "";
        if (isGD()) {
            const snapDrive = D.src.driveId;
            const snapFolder = D.src.folderId;
            const snapTok = D.src.pageToken;
            const snapFltKey = filterKeyOf(D);
            const snapOrd = D.order;
            const snapAsc = D.asc;
            const onlyReconcilingGd = !wasWarming && (D.treeReconciling || D.treeDirty);
            let tries = 0;
            const pollOnce = async () => {
                tries++;
                if (!isGD() || D.src.driveId !== snapDrive || D.src.folderId !== snapFolder || D.src.pageToken !== snapTok || filterKeyOf(D) !== snapFltKey || D.order !== snapOrd || D.asc !== snapAsc) return;
                try {
                    const gdLim = isMainScroll() && window.HubScroll ? Math.min(window.HubScroll.LOCAL_LIMIT, Math.max(D.items.length, 200)) : D.limit;
                    const p = new URLSearchParams({
                        folder: snapFolder || "root",
                        corpus: D.src.corpus || "my_drive",
                        drive_id: D.src.sharedDriveId || "",
                        page_token: snapTok || "",
                        limit: String(gdLim),
                        order: gdOrderKey(),
                        asc: D.asc ? "1" : "0",
                    });
                    if (isFilterOn(D)) {
                        p.set("local_only", "1");
                        if (D.fileFilter.type) p.set("file_type", D.fileFilter.type);
                        else if (D.fileFilter.suffix) p.set("suffix", D.fileFilter.suffix);
                    }
                    const r = await fetch(`/api/gd/${snapDrive}/list?${p.toString()}`, { credentials: "same-origin" });
                    if (r.status === 409 && isFilterOn(D)) {
                        const maxTriesF = (D.cachePolicy && D.cachePolicy.is_permanent) ? 96 : 40;
                        if (tries < maxTriesF) D.warmTimer = setTimeout(pollOnce, 2000);
                        return;
                    }
                    if (!r.ok) return;
                    const data = await r.json().catch(() => ({}));
                    if (!isGD() || D.src.driveId !== snapDrive || D.src.folderId !== snapFolder || D.src.pageToken !== snapTok || filterKeyOf(D) !== snapFltKey || D.order !== snapOrd || D.asc !== snapAsc) return;
                    const stillBusy = !!(data.tree_warming || data.tree_reconciling || data.tree_dirty);
                    const revChanged = !!(data.cache_rev && data.cache_rev !== startRev);
                    if (data.tree_cached && (!stillBusy || revChanged)) {
                        const freshItems = Array.isArray(data.items) ? data.items : [];
                        if (wasWarming && !onlyReconcilingGd && !isFilterOn(D) && D.items.length > 0 && !itemsOrderMatches(D.items, freshItems)) {
                            enrichItemsInPlace(D.items, freshItems);
                            if (D.vlist) D.vlist.clearNodes();
                            D.treeCached = true;
                            D.treeWarming = !!data.tree_warming;
                            D.treeReconciling = !!data.tree_reconciling;
                            D.treeDirty = !!data.tree_dirty;
                            D.treeOversized = false;
                            D.fromCache = true;
                            D.cacheRev = String(data.cache_rev || D.cacheRev || "");
                            D.cacheExpiresAt = Number(data.cache_expires_at || 0);
                            D.fetchedAt = Date.now();
                            dropPageMem(curProvKey(), snapFolder || "root");
                            const totGd = Number(data.total != null ? data.total : freshItems.length);
                            if (isMainScroll() && D.win && D.items.length >= totGd) {
                                D.win.hasMore = false;
                                D.win.origin = "local";
                                D.win.state = "idle";
                            }
                            D.warmOrderDeferred = { prov: curProvKey(), cid: String(snapFolder || "root"), order: snapOrd, asc: snapAsc };
                            renderBanners();
                            renderTable();
                            renderHeadStat();
                            renderPager();
                            if (!stillBusy) {
                                if (D.expanded.size > 0) syncExpandAfterFetch(false);
                                return;
                            }
                        } else {
                            if (isFilterOn(D)) {
                                D.filterMeta = {
                                    recursive: true,
                                    source: "tree",
                                    partial: false,
                                    partialReason: "",
                                    scanning: false,
                                    scan: { dirs: 0, entries: 0 },
                                };
                            }
                            if (isMainScroll()) {
                                D.treeCached = true;
                                D.treeWarming = !!data.tree_warming;
                                D.treeReconciling = !!data.tree_reconciling;
                                D.treeDirty = !!data.tree_dirty;
                                D.treeOversized = false;
                                D.cacheRev = String(data.cache_rev || D.cacheRev || "");
                                D.cacheExpiresAt = Number(data.cache_expires_at || 0);
                                rebuildMainFromLocal();
                                renderBanners();
                                if (!stillBusy) {
                                    if (D.expanded.size > 0) syncExpandAfterFetch(false);
                                    return;
                                }
                            } else {
                                D.items = freshItems.length ? freshItems : D.items;
                                D.total = Number(data.total != null ? data.total : D.items.length);
                                D.treeCached = true;
                                D.treeWarming = !!data.tree_warming;
                                D.treeReconciling = !!data.tree_reconciling;
                                D.treeDirty = !!data.tree_dirty;
                                D.treeOversized = false;
                                D.fromCache = true;
                                D.cacheRev = String(data.cache_rev || D.cacheRev || "");
                                D.cacheExpiresAt = Number(data.cache_expires_at || 0);
                                D.fetchedAt = Date.now();
                                invalidateItemIndex();
                                if (!isVirtualList(D)) {
                                    const isPermNow = !!(D.cachePolicy && D.cachePolicy.is_permanent);
                                    const mk = pageMemKey(curProvKey(), snapFolder || "root");
                                    if (mk) saveMainCacheSnapshot();
                                    const longTtlNow = !!(D.cachePolicy && D.cachePolicy.source !== "default" && Number(D.cachePolicy.effective_ttl || 0) >= 3600);
                                    if ((isPermNow || longTtlNow) && !D.src.pageToken && D.order === "file_name" && D.asc) {
                                        savePermSnap(curProvKey(), snapFolder || "root", {
                                            path: D.path, total: D.total, items: D.items.slice(0, 200), scope: D.scope,
                                            treeCached: true, sqliteIndex: false, cacheRev: D.cacheRev, cachePolicy: D.cachePolicy,
                                            expiresAt: (!isPermNow && D.cacheExpiresAt > 0) ? (D.cacheExpiresAt * 1000) : 0,
                                        });
                                    }
                                }
                                renderBanners();
                                renderTable();
                                renderHeadStat();
                                renderPager();
                                if (!stillBusy) {
                                    if (D.expanded.size > 0) syncExpandAfterFetch(false);
                                    return;
                                }
                            }
                        }
                    }
                    const maxTries = (D.cachePolicy && D.cachePolicy.is_permanent) ? 96 : 40;
                    if (stillBusy && tries < maxTries) {
                        D.warmTimer = setTimeout(pollOnce, 2000);
                    } else {
                        D.items = data.items || D.items;
                        D.treeWarming = false;
                        D.treeReconciling = false;
                        D.treeDirty = false;
                        D.treeOversized = !!data.tree_oversized;
                        D.cacheRev = String(data.cache_rev || D.cacheRev || "");
                        renderBanners();
                        renderTable();
                        renderHeadStat();
                        renderPager();
                    }
                } catch (_) {}
            };
            D.warmTimer = setTimeout(pollOnce, 1600);
            return;
        }
        // 115 非根目录子文件夹后台子树预热 / 局部对账静默回填（筛选与搜索期间直接返回，避免 live 中途跳变）
        if (isVirtualList(D) || D.cid === "0") return;
        const snapCid = D.cid;
        const snapProv = curProvKey();
        const snapBase = p115Base();
        const snapPage = D.page;
        const snapOrd = D.order;
        const snapAsc = D.asc;
        const isPerm = !!(D.cachePolicy && D.cachePolicy.is_permanent);
        const onlyReconciling = !wasWarming && (D.treeReconciling || D.treeDirty);
        const maxTries = onlyReconciling ? 25 : (isPerm ? 96 : 16);
        const stepMs = onlyReconciling ? 2000 : (isPerm ? 2500 : 1800);
        let tries = 0;
        const poll115 = async () => {
            tries++;
            if (isGD() || isMount() || curProvKey() !== snapProv || D.searchMode || D.starMode || D.cid !== snapCid || D.page !== snapPage || D.order !== snapOrd || D.asc !== snapAsc) return;
            try {
                const pollLim = isMainScroll() && window.HubScroll ? Math.min(window.HubScroll.LOCAL_LIMIT, Math.max(D.items.length, 200)) : D.limit;
                const off = isMainScroll() ? 0 : ((Math.max(1, snapPage) - 1) * D.limit);
                const url = `${snapBase}/list?cid=${encodeURIComponent(snapCid)}&offset=${off}&limit=${pollLim}&o=${encodeURIComponent(snapOrd)}&asc=${snapAsc ? 1 : 0}`;
                const r = await fetch(url, { credentials: "same-origin" });
                if (!r.ok) return;
                const data = await r.json().catch(() => ({}));
                if (isGD() || isMount() || curProvKey() !== snapProv || D.searchMode || D.starMode || D.cid !== snapCid || D.page !== snapPage || D.order !== snapOrd || D.asc !== snapAsc) return;
                const stillBusy = !!(data.tree_warming || data.tree_reconciling || data.tree_dirty);
                const revChanged = !!(data.cache_rev && data.cache_rev !== startRev);
                if (data.tree_cached && (!stillBusy || revChanged)) {
                    const freshItems = Array.isArray(data.items) ? data.items : [];
                    // 首次预热完成且新排序会打乱当前屏幕行序（例如按大小排序时文件夹从 0 变为真实递归大小）：
                    // 原地补全文件夹大小与元数据，保持当前行序不跳动防误点，并弹出轻提示由用户按需一键重排。
                    if (wasWarming && !onlyReconciling && D.items.length > 0 && !itemsOrderMatches(D.items, freshItems)) {
                        enrichItemsInPlace(D.items, freshItems);
                        if (D.vlist) D.vlist.clearNodes();
                        D.treeCached = true;
                        D.treeWarming = !!data.tree_warming;
                        D.treeReconciling = !!data.tree_reconciling;
                        D.treeDirty = !!data.tree_dirty;
                        D.treeOversized = false;
                        D.fromCache = true;
                        D.cacheRev = String(data.cache_rev || D.cacheRev || "");
                        D.cacheExpiresAt = Number(data.cache_expires_at || 0);
                        D.fetchedAt = Date.now();
                        dropPageMem(curProvKey(), snapCid);
                        const totC = Number(data.count != null ? data.count : D.items.length);
                        if (isMainScroll() && D.win && D.items.length >= totC) {
                            D.win.hasMore = false;
                            D.win.origin = "local";
                            D.win.state = "idle";
                        }
                        D.warmOrderDeferred = { prov: snapProv, cid: snapCid, order: snapOrd, asc: snapAsc };
                        renderBanners();
                        renderTable();
                        renderHeadStat();
                        renderPager();
                        if (!stillBusy) {
                            if (D.expanded.size > 0) syncExpandAfterFetch(false);
                            return;
                        }
                    } else if (isMainScroll()) {
                        D.treeCached = true;
                        D.treeWarming = !!data.tree_warming;
                        D.treeReconciling = !!data.tree_reconciling;
                        D.treeDirty = !!data.tree_dirty;
                        D.treeOversized = false;
                        D.cacheRev = String(data.cache_rev || D.cacheRev || "");
                        D.cacheExpiresAt = Number(data.cache_expires_at || 0);
                        rebuildMainFromLocal();
                        if (!stillBusy) {
                            if (D.expanded.size > 0) syncExpandAfterFetch(false);
                            return;
                        }
                    } else {
                        D.items = freshItems.length ? freshItems : D.items;
                        D.total = Number(data.count || D.items.length);
                        D.treeCached = true;
                        D.treeWarming = !!data.tree_warming;
                        D.treeReconciling = !!data.tree_reconciling;
                        D.treeDirty = !!data.tree_dirty;
                        D.fromCache = true;
                        D.cacheRev = String(data.cache_rev || D.cacheRev || "");
                        D.cacheExpiresAt = Number(data.cache_expires_at || 0);
                        D.fetchedAt = Date.now();
                        invalidateItemIndex();
                        const isPermNow = !!(D.cachePolicy && D.cachePolicy.is_permanent);
                        const mk = pageMemKey(curProvKey(), snapCid);
                        if (mk) saveMainCacheSnapshot();
                        const longTtlNow = !!(D.cachePolicy && D.cachePolicy.source !== "default" && Number(D.cachePolicy.effective_ttl || 0) >= 3600);
                        if ((isPermNow || longTtlNow) && D.page === 1 && D.order === "file_name" && D.asc) {
                            savePermSnap(curProvKey(), snapCid, {
                                path: D.path, total: D.total, items: D.items.slice(0, 200), scope: D.scope,
                                treeCached: true, sqliteIndex: false, cacheRev: D.cacheRev, cachePolicy: D.cachePolicy,
                                expiresAt: (!isPermNow && D.cacheExpiresAt > 0) ? (D.cacheExpiresAt * 1000) : 0,
                            });
                        }
                        renderTable();
                        renderHeadStat();
                        renderPager();
                        if (!stillBusy) {
                            if (D.expanded.size > 0) syncExpandAfterFetch(false);
                            return;
                        }
                    }
                }
                if (stillBusy && tries < maxTries) {
                    D.warmTimer = setTimeout(poll115, stepMs);
                } else {
                    D.treeWarming = false;
                    D.treeReconciling = false;
                    D.treeDirty = false;
                    D.cacheRev = String(data.cache_rev || D.cacheRev || "");
                    renderPager();
                }
            } catch (_) {}
        };
        D.warmTimer = setTimeout(poll115, onlyReconciling ? 2200 : 1800);
    }

    function renderSkeleton() {
        // M2：骨架屏前先销毁列表与网格虚拟实例，避免 scroll 事件把旧目录行盖回骨架
        destroyMainVList();
        if (window.HubViews && window.HubViews.destroyGridVirtual) window.HubViews.destroyGridVirtual($("#drvGridBody"));
        const rows = [];
        for (let i = 0; i < 8; i++) {
            const w = 36 + ((i * 19) % 44);
            rows.push(`<tr class="drv-skel"><td></td><td><i style="width:${w}%"></i></td><td class="drv-col-rapid"></td><td><i style="width:65%"></i></td><td><i style="width:60%"></i></td><td><i style="width:75%"></i></td><td></td></tr>`);
        }
        const vm = effectiveViewMode();
        D.viewState = "loading";
        D.renderedVm = vm;
        syncMainViewChrome();
        $("#drvTbody").innerHTML = vm === "list" ? rows.join("") : "";
        if (vm === "grid" && window.HubViews) {
            const bar = $("#drvGridBar");
            if (bar) bar.innerHTML = "";
            window.HubViews.renderGridSkeleton($("#drvGridBody"));
        } else if (vm === "columns" && window.HubViews) {
            window.HubViews.syncColumnsRoot(buildColumnsBridge(), {
                key: colRootKey(),
                id: folderIdOfView(D),
                title: currentDirLabel(),
                items: [],
                loading: true,
                total: 0,
            });
        }
    }

    // 提示 / 错误内容只写入当前视图模式对应的容器，其余容器清空，避免写进隐藏表格或产生重复 ID
    function renderMainState(html) {
        destroyMainVList();
        if (window.HubViews && window.HubViews.destroyGridVirtual) window.HubViews.destroyGridVirtual($("#drvGridBody"));
        invalidateItemIndex();
        const vm = effectiveViewMode();
        const V = window.HubViews;
        const gb = $("#drvGridBody");
        const bar = $("#drvGridBar");
        D.renderedVm = vm;
        syncMainViewChrome();
        $("#drvTbody").innerHTML = "";
        if (gb) gb.innerHTML = "";
        if (bar) bar.innerHTML = "";
        if (vm === "grid" && gb) gb.innerHTML = `<div class="vg-empty">${html}</div>`;
        else if (vm === "columns" && V) V.renderColumnsMessage(html);
        else {
            const cols = window.HubScroll ? window.HubScroll.visibleTableCols($("#drvTbody"), 6) : 6;
            $("#drvTbody").innerHTML = `<tr><td colspan="${cols}" class="empty" style="padding:40px 16px">${html}</td></tr>`;
        }
    }

    // 按当前加载状态重绘主栏（切换视图模式 / 单双栏时使用）
    function rerenderMain() {
        if (D.viewState === "loading") renderSkeleton();
        else if (D.viewState === "error" && D.lastErr) renderError(D.lastErr.msg, D.lastErr.status, D.lastErr.data);
        else renderTable();
    }

    function renderUnconfigured115() {
        D.viewState = "error";
        D.lastErr = { msg: "尚未接入 115 主账号", status: 0, data: { unconfigured: true } };
        D.selected.clear();
        D.focusFid = "";
        D.items = [];
        D.total = 0;
        D.path = [];
        D.scope = null;
        renderCrumb();
        renderBanners();
        renderHeadStat();
        renderPager();
        renderMainState(`
            <div style="font-size:15px;font-weight:600;color:var(--text-1);margin-bottom:6px">尚未接入 115 主账号</div>
            <div style="margin-bottom:14px;color:var(--text-3);font-size:13px">支持 115 App 扫码或直接粘贴主账号 Cookie 接入，保存后将自动签发 OpenAPI 并载入云盘目录</div>
            <div style="display:flex;gap:8px;justify-content:center">
                <button class="btn btn-primary btn-sm" id="drvUnconfLoginBtn" type="button">${ic("key")}扫码 / Cookie 登录主账号</button>
                <button class="btn btn-ghost btn-sm" id="drvUnconfRefreshBtn" type="button">刷新状态</button>
            </div>`);
        const bL = $("#drvUnconfLoginBtn"); if (bL) bL.onclick = () => openMasterModal("work");
        const bR = $("#drvUnconfRefreshBtn"); if (bR) bR.onclick = () => refresh();
    }

    function renderError(msg, status, errData) {
        // 加载失败后旧目录内容不再可信：清空条目与选择，杜绝对上一目录的残留项误操作
        D.viewState = "error";
        D.lastErr = { msg, status, data: errData };
        D.items = [];
        D.total = 0;
        D.fetchedAt = 0;
        D.cacheRev = "";
        D.selected.clear();
        D.focusFid = "";
        D.lastAnchorFid = "";
        renderHeadStat();
        renderActionState();
        if (isP115()) {
            renderMainState(`
                <div style="margin-bottom:10px;color:var(--danger)">${esc(msg)}</div>
                <div style="display:flex;gap:8px;justify-content:center">
                    <button class="btn btn-primary btn-sm" id="drvErrP115CfgBtn" type="button">配置该 115 账号</button>
                    <button class="btn btn-ghost btn-sm" id="drvErrRetryBtn" type="button">重试</button>
                </div>`);
            const bp = $("#drvErrP115CfgBtn");
            if (bp && window.HubClouds && window.HubClouds.openP115Modal) bp.onclick = () => window.HubClouds.openP115Modal(D.src.p115Id);
            const br = $("#drvErrRetryBtn");
            if (br) br.onclick = () => fetchPage({ force: true });
            return;
        }
        if (isMount()) {
            renderMainState(`
                <div style="margin-bottom:10px;color:var(--danger)">${esc(msg)}</div>
                <div style="display:flex;gap:8px;justify-content:center">
                    <button class="btn btn-primary btn-sm" id="drvErrMtCfgBtn" type="button">检查挂载配置</button>
                    <button class="btn btn-ghost btn-sm" id="drvErrRetryBtn" type="button">重试</button>
                </div>`);
            const bc = $("#drvErrMtCfgBtn");
            if (bc && window.HubClouds) bc.onclick = () => window.HubClouds.openMountModal(D.src.mountKind, D.src.mountId);
            const br = $("#drvErrRetryBtn");
            if (br) br.onclick = () => fetchPage({ force: true });
            return;
        }
        if (isGD()) {
            renderMainState(`
                <div style="margin-bottom:10px;color:var(--danger)">${esc(msg)}</div>
                <div style="display:flex;gap:8px;justify-content:center">
                    <button class="btn btn-primary btn-sm" id="drvErrGdCfgBtn" type="button">检查代理与授权配置</button>
                    <button class="btn btn-ghost btn-sm" id="drvErrRetryBtn" type="button">重试</button>
                </div>`);
            const bc = $("#drvErrGdCfgBtn");
            if (bc && window.HubClouds) bc.onclick = () => window.HubClouds.openGDriveModal(D.src.driveId);
            const br = $("#drvErrRetryBtn");
            if (br) br.onclick = () => fetchPage({ force: true });
            return;
        }
        if (errData && errData.unconfigured) {
            renderUnconfigured115();
            return;
        }
        const needLogin = status === 424 || (errData && errData.need_master_login) || String(msg).includes("主账号") || String(msg).includes("cookie");
        renderMainState(`
            <div style="margin-bottom:10px;color:var(--danger)">${esc(msg)}</div>
            <div style="display:flex;gap:8px;justify-content:center">
                ${needLogin ? `<button class="btn btn-primary btn-sm" id="drvErrLoginBtn" type="button">扫码 / Cookie 登录主账号</button>` : ""}
                <button class="btn btn-ghost btn-sm" id="drvErrRetryBtn" type="button">重试</button>
                ${D.cid !== "0" ? `<button class="btn btn-ghost btn-sm" id="drvErrRootBtn" type="button">返回全部文件</button>` : ""}
            </div>`);
        const bL = $("#drvErrLoginBtn"); if (bL) bL.onclick = () => openMasterModal("work");
        const bR = $("#drvErrRetryBtn"); if (bR) bR.onclick = () => fetchPage({ force: true });
        const bH = $("#drvErrRootBtn"); if (bH) bH.onclick = () => enterDir("0");
    }

    function renderAll() {
        D.viewState = "ok";
        D.shownProv = curProvKey();
        renderTabs();
        renderCrumb();
        renderMainFilterUi();
        renderBanners();
        renderSortIcons();
        renderTable();
        renderHeadStat();
        renderPager();
        renderActionState();
    }

    function renderCrumb() {
        const el = $("#drvCrumb");
        if (D.starMode && isAny115()) {
            const sm = D.starMeta || {};
            const updTxt = sm.fetchedAt > 0 ? ` · 更新于 ${fmtShortTs(sm.fetchedAt)}` : "";
            const isStarOrd = D.order === "star_time";
            el.innerHTML = `<span class="drv-star-crumb">${ic("star_fill")}<span>星标文件</span><span class="drv-star-crumb-meta">共 ${fmtNum(D.total)} 项${esc(updTxt)}</span></span>`
                + `<button type="button" class="drv-star-sort-btn ${isStarOrd ? "on" : ""}" data-starsort="star_time" title="按星标时间排序">${isStarOrd ? (D.asc ? "星标时间 ↑" : "星标时间 ↓") : "按星标时间"}</button>`;
            const curBtn = $("#drvGdRapidCurBtn");
            if (curBtn) curBtn.style.display = "none";
            return;
        }
        const pa = isP115() ? curP115Obj() : null;
        const nodes = isGD()
            ? (D.path && D.path.length ? D.path : [{ cid: D.src.folderId || "root", name: "我的云端硬盘" }])
            : (isP115()
                ? [{ cid: "0", name: (pa && pa.name) || "115" }, ...(D.path || [])]
                : (isMount()
                    ? (D.path && D.path.length ? D.path : [{ cid: "", name: (curMountObj() && curMountObj().name) || "根目录" }])
                    : [{ cid: "0", name: "全部文件" }, ...(D.path || [])]));
        el.innerHTML = nodes.map((n, i) => {
            const isLast = i === nodes.length - 1;
            const sep = i > 0 ? '<span class="sep">/</span>' : "";
            return `${sep}<button type="button" class="${isLast ? "cur" : ""}" data-crumb="${esc(n.cid)}" title="${esc(n.name)}">${esc(n.name)}</button>`;
        }).join("");
        const curBtn = $("#drvGdRapidCurBtn");
        if (curBtn) {
            const canCur = isGD() && !["__shared_with_me__", "__starred__"].includes(D.src.folderId || "");
            curBtn.style.display = canCur ? "" : "none";
        }
    }

    function renderFilterNoticeBanner() {
        const qb = $("#drvSearchBanner");
        if (!qb) return false;
        if (!isFilterOn(D)) return false;
        const fm = D.filterMeta || {};
        const lbl = esc(D.fileFilter.label || "");
        let msg = "";
        let warn = false;
        if (fm.scanning) {
            const dirs = Number((fm.scan && fm.scan.dirs) || 0);
            msg = `正在扫描子目录…（已扫描 <b>${fmtNum(dirs)}</b> 个文件夹）`;
        } else if (fm.partial) {
            warn = true;
            msg = `结果不完整：${esc(fm.partialReason || "已达扫描上限")}，请进入子目录后重试`;
        } else if (isGD() && fm.source === "dir") {
            const fid = String(D.src.folderId || "root");
            const isVirtualOrRoot = ["root", "__shared_with_me__", "__starred__"].includes(fid) || (!!D.src.sharedDriveId && fid === D.src.sharedDriveId);
            msg = isVirtualOrRoot
                ? `文件筛选「<b>${lbl}</b>」：此位置仅支持筛选当前文件夹`
                : `文件筛选「<b>${lbl}</b>」：仅当前文件夹；子目录索引就绪后自动扩展`;
        } else if (D.localFilter && D.win && D.win.hasMore && fm.source !== "tree" && fm.source !== "scan") {
            msg = `文件筛选「<b>${lbl}</b>」：仅过滤已加载项（共已载 ${fmtNum(D.items.length)} 项）`;
        } else {
            return false;
        }
        qb.className = warn ? "drv-banner warn" : "drv-banner search";
        qb.innerHTML = `<span>${msg}</span><button class="btn btn-ghost btn-xs" id="drvExitFilterBtn" type="button">清除筛选</button>`;
        qb.style.display = "flex";
        const ex = $("#drvExitFilterBtn");
        if (ex) ex.onclick = clearMainFilter;
        return true;
    }

    function renderWarmOrderBanner() {
        const qb = $("#drvSearchBanner");
        if (!qb || !D.warmOrderDeferred) return false;
        const wd = D.warmOrderDeferred;
        if (wd.prov !== curProvKey() || wd.cid !== folderIdOfView(D) || wd.order !== D.order || wd.asc !== D.asc) {
            D.warmOrderDeferred = null;
            return false;
        }
        const isSz = D.order === "file_size";
        const msg = isSz
            ? "目录大小已统计完成，当前保持原顺序防误触"
            : "子树索引已就绪，当前保持原顺序防误触";
        const btnTxt = isSz ? "按真实大小重排" : "立即重排";
        qb.className = "drv-banner search";
        qb.innerHTML = `<span>${msg}</span><span style="display:inline-flex;gap:6px;align-items:center"><button class="btn btn-primary btn-xs" id="drvApplyWarmOrderBtn" type="button">${btnTxt}</button><button class="btn btn-ghost btn-xs" id="drvDismissWarmOrderBtn" type="button" title="忽略">忽略</button></span>`;
        qb.style.display = "flex";
        const applyBtn = $("#drvApplyWarmOrderBtn");
        if (applyBtn) applyBtn.onclick = () => {
            D.warmOrderDeferred = null;
            D.cacheRev = "";
            renderBanners();
            if (isMainScroll()) rebuildMainFromLocal();
            else fetchPage({ silent: true, skipMem: true });
        };
        const disBtn = $("#drvDismissWarmOrderBtn");
        if (disBtn) disBtn.onclick = () => {
            D.warmOrderDeferred = null;
            renderBanners();
        };
        return true;
    }

    function renderBanners() {
        const sb = $("#drvScopeBanner");
        const qb = $("#drvSearchBanner");
        if (D.starMode && isAny115()) {
            sb.style.display = "none";
            const sm = D.starMeta || {};
            if (sm.stale) {
                qb.className = "drv-banner warn";
                qb.innerHTML = `<span>星标列表暂未同步（展示上次缓存），请稍后刷新</span><button class="btn btn-ghost btn-xs" id="drvStarRetryBtn" type="button">立即刷新</button>`;
                qb.style.display = "flex";
                const rb = $("#drvStarRetryBtn");
                if (rb) rb.onclick = () => fetchPage({ force: true });
                return;
            }
            if (sm.complete === false) {
                qb.className = "drv-banner warn";
                qb.innerHTML = `<span>星标总数超过单次拉取上限（23,000 项），当前仅展示前 23,000 项</span>`;
                qb.style.display = "flex";
                return;
            }
            if (renderFilterNoticeBanner()) return;
            qb.style.display = "none";
            return;
        }
        if (isP115()) {
            sb.style.display = "none";
            if (renderFilterNoticeBanner()) return;
            if (D.searchMode && D.searchQ) {
                const where = D.path && D.path.length ? D.path[D.path.length - 1].name : "全部文件";
                const srcLbl = D.treeCached ? "子树缓存搜索" : "云端搜索";
                qb.className = "drv-banner search";
                qb.innerHTML = `<span>${D.searchAutoTriggered ? "自动" : ""}${srcLbl}：<b>${esc(D.searchQ)}</b>（范围：${esc(where)} · 共 ${fmtNum(D.total)} 项）</span>
                    <button class="btn btn-ghost btn-xs" id="drvExitSearchBtn" type="button">退出搜索</button>`;
                qb.style.display = "flex";
                const ex = $("#drvExitSearchBtn");
                if (ex) ex.onclick = exitCloudSearch;
            } else if (!renderWarmOrderBanner()) {
                qb.style.display = "none";
            }
            return;
        }
        if (isMount()) {
            const m = curMountObj();
            const sum = (window.HubClouds && window.HubClouds.mountSummary && m) ? window.HubClouds.mountSummary(m) : "";
            const roTxt = isMountRO() ? " · 只读挂载" : " · 支持上传 / 新建 / 改名 / 移动 / 删除 / MediaInfo";
            sb.innerHTML = `<span><b>${esc(String(D.src.mountKind || "").toUpperCase())} 挂载</b> · <code>${esc(sum || (m ? m.name : ""))}</code>${roTxt}</span>`;
            sb.style.display = "flex";
            if (!renderFilterNoticeBanner()) qb.style.display = "none";
            return;
        }
        if (isGD()) {
            const C = window.HubClouds;
            const drv = C ? C.getDrive(D.src.driveId) : null;
            const p = (drv && drv.proxy) || {};
            const pTxt = p.type === "direct" ? "直连" : `${String(p.type || "").toUpperCase()} ${p.host}:${p.port}`;
            sb.innerHTML = `<span><b>Google Drive 只读浏览</b> · 代理：<code>${esc(pTxt)}</code> · 右键或勾选文件夹可选「镜像同步到 115…」或「秒传复制到 115…」（均纯秒传 0 下载）</span>`;
            sb.style.display = "flex";
            if (!renderFilterNoticeBanner() && !renderWarmOrderBanner()) qb.style.display = "none";
            return;
        }
        if (D.scope && D.scope.controlled) {
            const baseWarn = D.scope.has_baseline ? "" : ' <span class="badge b-amber">尚未首次同步</span>';
            sb.innerHTML = `<span><b>Emby 实时联动中</b> · 映射「${esc(D.scope.label || D.scope.mapping)}」· 在此执行重命名 / 移动 / 删除将自动同步本地 STRM 并通知 Emby${baseWarn}</span>`;
            sb.style.display = "flex";
        } else if (D.scope && D.scope.excluded) {
            sb.innerHTML = `<span>当前目录命中排除规则（不同步本地 STRM）</span>`;
            sb.style.display = "flex";
        } else {
            sb.style.display = "none";
        }

        if (renderFilterNoticeBanner()) return;
        if (D.searchMode && D.searchQ) {
            const where = D.path && D.path.length ? D.path[D.path.length - 1].name : "全部文件";
            const srcLbl = D.treeCached ? "子树缓存搜索" : "云端搜索";
            qb.className = "drv-banner search";
            qb.innerHTML = `<span>${D.searchAutoTriggered ? "自动" : ""}${srcLbl}：<b>${esc(D.searchQ)}</b>（范围：${esc(where)} · 共 ${fmtNum(D.total)} 项）</span>
                <button class="btn btn-ghost btn-xs" id="drvExitSearchBtn" type="button">退出搜索</button>`;
            qb.style.display = "flex";
            const ex = $("#drvExitSearchBtn");
            if (ex) ex.onclick = exitCloudSearch;
        } else if (!renderWarmOrderBanner()) {
            qb.style.display = "none";
        }
    }

    function renderSortIcons() {
        $$(".drv-sort-ic").forEach((sp) => {
            sp.textContent = sp.dataset.si === D.order ? (D.asc ? "▲" : "▼") : "";
        });
    }

    // ============================================================ 文件夹内联展开 / 平面显示
    const EXP_MAX_DEPTH = 10;
    const EXP_INDENT = 18;

    function curExpKey() {
        const pgPart = isMainScroll() ? "scroll" : (isGD() ? (D.src.pageToken || "") : String(D.page));
        return curProvKey() + ":" + (isGD() ? (D.src.folderId || "root") : D.cid) + ":" + pgPart
            + (D.searchMode ? ":s:" + D.searchQ : "")
            + (isFilterOn(D) ? ":f:" + filterKeyOf(D) : "");
    }

    function resetExpand() {
        D.expanded = new Set();
        D.expKids = new Map();
        D.expSeq++;
        D.flatMode = false;
        D.flatBusy = false;
        if (D.flatTimer) { clearTimeout(D.flatTimer); D.flatTimer = null; }
    }

    function ensureExpKey() {
        const k = curExpKey();
        if (D.expKey !== k) {
            if (D.expKey) resetExpand();
            D.expKey = k;
        }
    }

    // 当前已知的全部条目（本页 + 已加载的展开子项，按 id 去重）
    function allKnownItems() {
        const colKids = effectiveViewMode() === "columns" ? Array.from(D.colItemCache.values()) : [];
        if (!D.expKids.size && !colKids.length) return D.items;
        const out = [];
        const seen = new Set();
        const pushList = (arr) => {
            for (const x of arr) {
                if (!x || !x.id || seen.has(x.id)) continue;
                seen.add(x.id);
                out.push(x);
            }
        };
        pushList(D.items);
        D.expKids.forEach((v) => { if (v && Array.isArray(v.items) && v.items.length) pushList(v.items); });
        pushList(colKids);
        return out;
    }

    function parentCidOf(it) {
        return String((it && (it._colParentCid || it.parent_id)) || D.cid || "0");
    }

    // 写操作的来源目录：所选项同属一个父目录（含分栏深层列 / 展开子行）时用该父目录，否则退回当前目录
    function fromCidOf(fids) {
        const pids = new Set((fids || []).map((f) => parentCidOf(findItem(f))));
        return pids.size === 1 ? Array.from(pids)[0] : String(D.cid || "0");
    }

    function ensureItemIndex() {
        if (D.idIndex) return D.idIndex;
        const m = new Map();
        for (let i = 0; i < D.items.length; i++) {
            const it = D.items[i];
            if (it && it.id) m.set(it.id, it);
        }
        D.expKids.forEach((v) => {
            if (!v || !Array.isArray(v.items)) return;
            for (let i = 0; i < v.items.length; i++) {
                const it = v.items[i];
                if (it && it.id && !m.has(it.id)) m.set(it.id, it);
            }
        });
        D.idIndex = m;
        return m;
    }

    function findItem(id) {
        const s = String(id || "");
        if (!s) return null;
        const hit = ensureItemIndex().get(s);
        if (hit) return hit;
        if (D.colItemCache && D.colItemCache.has(s)) return D.colItemCache.get(s);
        return null;
    }

    // 当前勾选集合按祖先去重（父目录已选时剔除其展开子孙，避免重复统计与重复任务）
    function selectedEffectiveItems() {
        if (!D.selected.size) return [];
        return allKnownItems().filter((it) => D.selected.has(it.id)
            && !(Array.isArray(it._relNodes) && it._relNodes.some((n) => D.selected.has(n.cid))));
    }

    // 原地同步行/网格卡片选中与焦点样式（虚拟滚动下仅更新当前视口内几十个节点，O(1) 毫秒完成）
    function syncRowSelectionUI() {
        const vm = effectiveViewMode();
        const vis = selectableItems();
        const selVisCnt = vis.reduce((n, it) => n + (D.selected.has(it.id) ? 1 : 0), 0);
        const allChecked = vis.length > 0 && selVisCnt === vis.length;

        if (vm === "list" && isMainScroll() && D.vlist) {
            D.vlist.refreshStateOnly();
        } else {
            const trs = $$("#drvTbody tr[data-fid]");
            for (const tr of trs) {
                const fid = tr.dataset.fid;
                const sel = D.selected.has(fid);
                const foc = D.focusFid === fid;
                tr.classList.toggle("sel", sel);
                tr.classList.toggle("focus", foc);
                const chk = tr.querySelector("input[data-drvchk]");
                if (chk && chk.checked !== sel) chk.checked = sel;
            }
        }
        const gridSynced = vm === "grid" && window.HubViews && window.HubViews.syncGridSelection
            && window.HubViews.syncGridSelection($("#drvGridBody"), D.selected, D.focusFid);
        if (!gridSynced) {
            const cards = $$("#drvGridBody .vg-card[data-fid]");
            for (const card of cards) {
                const fid = card.dataset.fid;
                const sel = D.selected.has(fid);
                const foc = D.focusFid === fid;
                card.classList.toggle("sel", sel);
                card.classList.toggle("focus", foc);
                const chk = card.querySelector("input[data-drvchk]");
                if (chk && chk.checked !== sel) chk.checked = sel;
            }
        }
        const chkAll = $("#drvChkAll");
        if (chkAll) chkAll.checked = allChecked;
        const gChkAll = $("#drvGridChkAll");
        if (gChkAll) gChkAll.checked = allChecked;
        const gStat = $("#drvGridBar .vg-stat");
        if (gStat && vm === "grid" && window.HubViews) {
            gStat.textContent = window.HubViews.gridStatText(vis, selVisCnt, D.flatMode);
        }
        if (window.HubViews) window.HubViews.syncColumnsSelection();
        if (isMainScroll()) renderMainScrollStatus();
    }

    function matchQueryName(name, kw) {
        if (!kw) return true;
        const low = String(name || "").toLowerCase();
        const toks = kw.split(/\s+/).filter(Boolean);
        return toks.length <= 1 ? low.includes(kw) : toks.every((t) => low.includes(t));
    }

    // 按展开状态把树拍平成表格行：{ it, depth, open } 或占位行 { stub, depth, pid }
    function treeRows() {
        ensureExpKey();
        const kw = (!D.searchMode && D.localFilter) ? D.localFilter.trim().toLowerCase() : "";
        const rows = [];
        const onPath = new Set();
        const walk = (list, depth, out) => {
            let any = false;
            for (const it of list) {
                const open = !!(it.is_dir && D.expanded.has(it.id) && depth < EXP_MAX_DEPTH && !onPath.has(it.id));
                const sub = [];
                let subHit = false;
                if (open) {
                    onPath.add(it.id);
                    const ch = D.expKids.get(it.id);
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
                const selfHit = matchQueryName(it.name, kw);
                if (selfHit || subHit) {
                    out.push({ it, depth, open });
                    for (const s of sub) out.push(s);
                    any = true;
                }
            }
            return any;
        };
        walk(D.items, 0, rows);
        return rows;
    }

    function visibleItems() {
        return treeRows().filter((r) => r.it).map((r) => r.it);
    }

    // 当前视图中用户真正看得见、可被全选 / 连选 / 键盘选中的条目（顺序与屏幕一致）。
    // 平面网格里只作分组标题的已展开文件夹不在其中，避免误选后整目录删除。
    function selectableItems() {
        if (D.viewState !== "ok") return [];
        const V = window.HubViews;
        const vm = effectiveViewMode();
        if (V && vm === "grid") return V.renderedGridItems(treeRows(), D.flatMode);
        if (V && vm === "columns") return V.activeColumnItems();
        return visibleItems();
    }

    function selectAllVisible() {
        if (effectiveViewMode() === "columns") D.selected.clear();
        const vis = selectableItems();
        vis.forEach((it) => D.selected.add(it.id));
        syncRowSelectionUI();
        renderActionState();
        if (isMainScroll() && D.win.hasMore && vis.length > 0) {
            toast(`已选 ${fmtNum(vis.length)} 项（仅已加载）`, "info");
        }
        if (D.insOpen && D.selected.size > 1) renderMultiInspector();
    }

    function hasExpandedRows() {
        return D.expanded.size > 0;
    }

    function annotateKids(parent, items) {
        const relNodes = [...((parent && Array.isArray(parent._relNodes)) ? parent._relNodes : []), { cid: parent.id, name: parent.name }];
        return (items || []).map((x) => Object.assign({}, x, {
            parent_id: x.parent_id || parent.id,
            _relNodes: relNodes,
        }));
    }

    async function fetchKidsRaw(pid, force) {
        if (isMount()) {
            const p = new URLSearchParams({ path: pid, offset: "0", limit: "200", o: D.order, asc: D.asc ? "1" : "0" });
            const d = await api(`/api/mounts/${D.src.mountId}/list?${p.toString()}`);
            const items = d.items || [];
            return { items, count: Number(d.count || items.length), hasMore: false };
        }
        if (isGD()) {
            const p = new URLSearchParams({
                folder: pid,
                corpus: D.src.corpus || "my_drive",
                drive_id: D.src.sharedDriveId || "",
                page_token: "",
                limit: "200",
                order: gdOrderKey(),
                asc: D.asc ? "1" : "0",
            });
            if (force) p.set("refresh", "1");
            const d = await api(`/api/gd/${D.src.driveId}/list?${p.toString()}`);
            const items = d.items || [];
            return { items, count: Number(d.total || items.length), hasMore: !!d.next_page_token };
        }
        const d = await api(`${p115Base()}/list?cid=${encodeURIComponent(pid)}&offset=0&limit=200&o=${encodeURIComponent(D.order)}&asc=${D.asc ? 1 : 0}${force ? "&force=1" : ""}`);
        const items = d.items || [];
        return { items, count: Number(d.count || items.length), hasMore: false };
    }

    async function loadKids(pid, opts) {
        opts = opts || {};
        const parent = findItem(pid);
        if (!parent || !parent.is_dir) return true;
        const seq = D.expSeq;
        const prev = D.expKids.get(pid);
        D.expKids.set(pid, Object.assign({}, prev || { items: [], count: 0, hasMore: false }, { loading: true, error: "" }));
        if (!prev && !opts.noRender) renderTable();
        let ok = true;
        try {
            const r = await fetchKidsRaw(pid, !!opts.force);
            if (seq !== D.expSeq) return true;
            const p2 = findItem(pid) || parent;
            D.expKids.set(pid, { items: annotateKids(p2, r.items), count: r.count, hasMore: !!r.hasMore, loading: false, error: "", ts: Date.now() });
        } catch (e) {
            ok = false;
            if (seq !== D.expSeq) return false;
            const old = D.expKids.get(pid) || {};
            D.expKids.set(pid, { items: old.items || [], count: old.count || 0, hasMore: !!old.hasMore, loading: false, error: (e && e.message) || "加载失败", ts: 0 });
            if (e && e.data && e.data.cooldown) setCooldown(e.data.cooldown);
        }
        if (opts.noRender) return ok;
        pruneHiddenSelection();
        renderTable();
        renderHeadStat();
        renderActionState();
        return ok;
    }

    function pruneHiddenSelection() {
        const V = window.HubViews;
        const vm = effectiveViewMode();
        const list = (V && vm === "grid")
            ? V.renderedGridItems(treeRows(), D.flatMode)
            : ((V && vm === "columns") ? D.items.concat(V.openColumnItems(true)) : visibleItems());
        const vis = new Set(list.map((x) => x.id));
        Array.from(D.selected).forEach((id) => { if (!vis.has(id)) D.selected.delete(id); });
        if (D.focusFid && !vis.has(D.focusFid)) D.focusFid = "";
        if (D.lastAnchorFid && !vis.has(D.lastAnchorFid)) D.lastAnchorFid = "";
    }

    function clearSelectionForFids(fids) {
        const rm = new Set((fids || []).map((x) => String(x || "")).filter(Boolean));
        if (!rm.size) return;
        rm.forEach((id) => D.selected.delete(id));
        if (D.focusFid && rm.has(D.focusFid)) D.focusFid = "";
        if (D.lastAnchorFid && rm.has(D.lastAnchorFid)) D.lastAnchorFid = "";
        if (D.insOpen && (D.selected.size < 2 || (D.insFid && rm.has(D.insFid)))) {
            if (D.selected.size > 1) renderMultiInspector();
            else closeInspector();
        }
        renderActionState();
    }

    function toggleExpand(fid, forceOpen) {
        const it = findItem(fid);
        if (!it || !it.is_dir) return;
        ensureExpKey();
        const willOpen = forceOpen === undefined ? !D.expanded.has(fid) : !!forceOpen;
        if (willOpen === D.expanded.has(fid)) return;
        if (willOpen) {
            D.expanded.add(fid);
            const ch = D.expKids.get(fid);
            // 已有缓存则先秒显，30s 内不重复回源（115 已建树目录回源也是 0 API）
            if (!ch || ch.error || !ch.ts || Date.now() - ch.ts > 30000) loadKids(fid);
        } else {
            D.expanded.delete(fid);
            pruneHiddenSelection();
        }
        renderTable();
        renderHeadStat();
        renderActionState();
    }

    // 写操作后同步清理相关源/祖先目录的本地快照、文件夹大小及已缓存的展开子项
    function dropSnapForFids(fids) {
        const cids = new Set([String(D.cid || "0")]);
        (fids || []).forEach((f) => {
            const it = findItem(f);
            if (!it) return;
            if (it.is_dir) cids.add(String(it.id));
            cids.add(parentCidOf(it));
            if (Array.isArray(it._relNodes)) it._relNodes.forEach((n) => { if (n && n.cid) cids.add(String(n.cid)); });
        });
        cids.forEach((c) => {
            dropPermSnap(curProvKey(), c);
            D.dirSizes.delete(dirSizeKey(c));
            D.expKids.delete(c);
        });
    }

    // 目录内容发生变化：清空分栏缓存，并合并触发一次深层栏静默重载
    function markColumnsStale(force) {
        D.colDirCache.clear();
        if (force) D.colForce = true;
        if (D.colReloadTimer) clearTimeout(D.colReloadTimer);
        D.colReloadTimer = setTimeout(async () => {
            D.colReloadTimer = null;
            try {
                if (window.HubViews && effectiveViewMode() === "columns") await window.HubViews.reloadColumns();
            } finally { D.colForce = false; }
        }, 80);
    }

    function dropLiveCaches() {
        D.insCache.clear();
        D.win.dirty = true;
        invalidateItemIndex();
        markColumnsStale();
    }

    // 主列表重新拉取后（写操作后刷新 / 强制刷新 / 排序切换）按由浅入深同步刷新已展开的子项
    async function syncExpandAfterFetch(force) {
        const k = curExpKey();
        if (D.expKey !== k) { if (D.expKey) resetExpand(); D.expKey = k; syncFlatBtn(); return; }
        if (!D.expanded.size) return;
        if (D.flatMode) { loadFlat({ force: !!force, expandAll: false }); return; }
        const seq = D.expSeq;
        const origExp = new Set(D.expanded);
        // 当前已命中子树缓存时绝不把 force 透传给展开子目录（避免反复打穿父树或重复触发子目录嫁接）
        const forceKids = !!force && !D.treeCached && D.expanded.size <= 8;
        // 逐层广度优先刷新，确保浅层父目录先回填再刷深层子目录
        const visited = new Set();
        let errCount = 0;
        let frontier = D.items.filter((it) => it.is_dir && D.expanded.has(it.id)).map((it) => it.id);
        while (frontier.length && seq === D.expSeq) {
            const batch = frontier.filter((id) => !visited.has(id));
            batch.forEach((id) => visited.add(id));
            if (!batch.length) break;
            const oks = await Promise.all(batch.map((id) => loadKids(id, { force: forceKids, noRender: true })));
            oks.forEach((ok) => { if (ok === false) errCount++; });
            if (seq !== D.expSeq) return;
            const next = [];
            batch.forEach((id) => {
                const ch = D.expKids.get(id);
                if (ch && Array.isArray(ch.items)) {
                    ch.items.forEach((x) => { if (x.is_dir && D.expanded.has(x.id) && !visited.has(x.id)) next.push(x.id); });
                }
            });
            frontier = next;
        }
        if (seq !== D.expSeq) return;
        // 只清除刷新前原本展开且已不存在于树中的孤立项，避免误删刷新期间用户刚展开的目录
        origExp.forEach((id) => { if (!visited.has(id)) D.expanded.delete(id); });
        pruneHiddenSelection();
        renderTable();
        renderHeadStat();
        renderActionState();
        if (errCount > 0) toast(`有 ${errCount} 个已展开的子文件夹刷新失败，可点行内“重试”`, "info");
    }

    function syncFlatBtn() {
        const b = $("#drvFlatBtn");
        if (!b) return;
        const unsupported = isVirtualList(D) || (!isGD() && !isMount() && D.cid === "0");
        b.classList.toggle("on", !!D.flatMode);
        b.classList.toggle("busy", !!D.flatBusy);
        b.classList.toggle("is-disabled", unsupported && !D.flatMode);
        b.setAttribute("aria-disabled", (unsupported && !D.flatMode) ? "true" : "false");
        if (unsupported && !D.flatMode) {
            b.dataset.tipTitle = "平面显示";
            b.dataset.tipDesc = "显示当前活动栏的子文件夹中的所有内容";
            b.dataset.tipNote = isFilterOn(D)
                ? "文件筛选模式下已平铺展示目标文件，无需平面显示"
                : "根目录与云端搜索模式下暂不可用，可点文件夹前 ▸ 逐级展开";
        } else if (D.flatMode) {
            b.dataset.tipTitle = "平面显示（已开启）";
            b.dataset.tipDesc = "已展开当前栏的子文件夹中的所有内容";
            b.dataset.tipNote = "再次点击退出平面显示并收起全部子文件夹";
        } else {
            b.dataset.tipTitle = "平面显示";
            b.dataset.tipDesc = "显示当前活动栏的子文件夹中的所有内容";
            b.dataset.tipNote = "点击一键展开，再次点击退出平面显示";
        }
        const cb = $("#drvCollapseAllBtn");
        if (cb) cb.style.display = (!D.flatMode && D.expanded.size > 0) ? "" : "none";
    }

    function collapseAll() {
        ensureExpKey();
        D.expSeq++;
        D.expanded = new Set();
        D.flatMode = false;
        D.flatBusy = false;
        if (D.flatTimer) { clearTimeout(D.flatTimer); D.flatTimer = null; }
        pruneHiddenSelection();
        const curTab = D.tabs.find((t) => t.id === D.activeTabId);
        if (curTab && curTab.view) {
            curTab.view.expanded = new Set(D.expanded);
            curTab.view.expKids = new Map(D.expKids);
            curTab.view.expKey = D.expKey;
            curTab.view.flatMode = D.flatMode;
        }
        renderTable();
        renderHeadStat();
        renderActionState();
    }

    function toggleFlat() {
        ensureExpKey();
        if (D.flatMode) { collapseAll(); return; }
        if (isVirtualList(D) || (!isGD() && !isMount() && D.cid === "0")) {
            toast(isFilterOn(D) ? "文件筛选模式下暂不支持平面显示" : "根目录与云端搜索结果不支持平面显示，可点文件夹前的 ▸ 逐级展开", "info");
            return;
        }
        if (!D.items.some((x) => x.is_dir)) {
            toast("当前目录没有可展开的子文件夹", "info");
            return;
        }
        D.flatMode = true;
        syncFlatBtn();
        loadFlat({ expandAll: true });
    }

    async function loadFlat(opts) {
        opts = opts || {};
        if (D.flatTimer) { clearTimeout(D.flatTimer); D.flatTimer = null; }
        if (opts.force) D.expKids.clear();
        if (isGD() || isMount()) { await loadFlatGd(opts); return; }
        const seq = D.expSeq;
        const cid = D.cid;
        const pageRoots = D.items.filter((x) => x.is_dir).map((x) => x.id).slice(0, 200);
        if (!pageRoots.length) {
            D.flatBusy = false;
            D.flatMode = false;
            syncFlatBtn();
            renderTable();
            return;
        }
        D.flatBusy = true;
        syncFlatBtn();
        const stop = (msg, kind) => {
            D.flatBusy = false;
            if (msg) { D.flatMode = false; toast(msg, kind || "info"); }
            syncFlatBtn();
            renderTable();
        };
        try {
            const p = new URLSearchParams({ cid, o: D.order, asc: D.asc ? "1" : "0", roots: pageRoots.join(",") });
            const d = await api(`${p115Base()}/flat?${p.toString()}`);
            if (seq !== D.expSeq || cid !== D.cid || !D.flatMode) return;
            if (!d.ready) {
                if (d.cooldown > 0) setCooldown(d.cooldown);
                const tries = Number(opts.tries || 0);
                if (d.tree_warming && tries < 60) {
                    if (!tries) toast("正在后台建立目录树，完成后自动平铺展开…", "info");
                    D.flatTimer = setTimeout(() => {
                        if (seq === D.expSeq && cid === D.cid && D.flatMode) loadFlat({ tries: tries + 1, expandAll: opts.expandAll });
                    }, 2000);
                    return;
                }
                const reasonMap = {
                    cooldown: "115 风控冷却中，请冷却结束后再试平面显示",
                    emby_container: "此目录为 Emby 映射汇总容器，请进入具体媒体库后再开启平面显示（或点 ▸ 逐个展开）",
                    oversized: "该目录文件数超过平面显示安全上限，请点文件夹前 ▸ 逐级展开",
                    busy: "后台目录树通道繁忙，请稍后再试平面显示（或点 ▸ 逐级展开）",
                };
                stop(d.tree_warming ? "目录树建立较慢，请稍后再试平面显示" : (reasonMap[d.reason] || "当前暂无法平面显示，请点 ▸ 逐级展开"));
                return;
            }
            applyFlat(d, opts);
            D.flatBusy = false;
            syncFlatBtn();
        } catch (e) {
            if (seq !== D.expSeq) return;
            stop((e && e.message) || "平面显示加载失败", "err");
        }
    }

    function applyFlat(d, opts) {
        opts = opts || {};
        const expandAll = opts.expandAll !== false || D.expanded.size === 0;
        const prevExp = new Set(D.expanded);
        const kids = d.children || {};
        const counts = d.counts || {};
        const newKids = new Map();
        const exp = new Set();
        const q = D.items.filter((x) => x.is_dir).map((x) => x);
        const now = Date.now();
        while (q.length) {
            const it = q.shift();
            const arr = kids[it.id];
            if (!Array.isArray(arr) || newKids.has(it.id)) continue;
            const ann = annotateKids(it, arr);
            newKids.set(it.id, { items: ann, count: Number(counts[it.id] != null ? counts[it.id] : ann.length), hasMore: false, loading: false, error: "", ts: now });
            if (expandAll || prevExp.has(it.id)) exp.add(it.id);
            ann.forEach((x) => { if (x.is_dir) q.push(x); });
        }
        D.expKids = newKids;
        D.expanded = exp;
        if (d.truncated) toast(`内容较多，平面显示仅展开前 ${fmtNum(d.total || 0)} 项，其余文件夹可点 ▸ 手动展开`, "info");
        pruneHiddenSelection();
        const curTab = D.tabs.find((t) => t.id === D.activeTabId);
        if (curTab && curTab.view) {
            curTab.view.expanded = new Set(D.expanded);
            curTab.view.expKids = new Map(D.expKids);
            curTab.view.expKey = D.expKey;
            curTab.view.flatMode = D.flatMode;
        }
        renderTable();
        renderHeadStat();
        renderActionState();
    }

    // GD 平面显示：客户端广度优先逐层展开（上限 80 个文件夹 / 3000 项，4 并发）
    async function loadFlatGd(opts) {
        opts = opts || {};
        const expandAll = opts.expandAll !== false || D.expanded.size === 0;
        const seq = D.expSeq;
        D.flatBusy = true;
        syncFlatBtn();
        const q = D.items.filter((x) => x.is_dir && (expandAll || D.expanded.has(x.id))).map((x) => x.id);
        let folders = 0;
        let total = 0;
        try {
            while (q.length && folders < 80 && total < 3000) {
                const batch = q.splice(0, 4);
                batch.forEach((id) => D.expanded.add(id));
                await Promise.all(batch.map((id) => loadKids(id, { force: !!opts.force, noRender: true })));
                if (seq !== D.expSeq || !D.flatMode) return;
                batch.forEach((id) => {
                    const ch = D.expKids.get(id);
                    if (ch && Array.isArray(ch.items)) {
                        folders++;
                        total += ch.items.length;
                        ch.items.forEach((x) => { if (x.is_dir && (expandAll || D.expanded.has(x.id))) q.push(x.id); });
                    }
                });
                renderTable();
            }
            if (q.length) toast("文件夹较多，平面显示仅展开部分层级，其余可点 ▸ 手动展开", "info");
        } finally {
            if (seq === D.expSeq) {
                D.flatBusy = false;
                syncFlatBtn();
                renderTable();
                renderHeadStat();
                renderActionState();
            }
        }
    }

    function stubRowHtml(r) {
        const d = r.depth || 1;
        const st = `--d:${d};padding-left:${d * EXP_INDENT + 22}px`;
        let inner;
        if (r.stub === "loading") inner = `<span class="hint">加载中…</span>`;
        else if (r.stub === "error") inner = `<span style="color:var(--danger)">${esc(r.msg || "加载失败")}</span><button class="btn btn-ghost btn-xs" type="button" data-drvexpretry="${esc(r.pid)}">重试</button>`;
        else if (r.stub === "empty") inner = `<span class="hint">（空文件夹）</span>`;
        else inner = `<span class="hint">${r.hasMore ? "… 还有更多项未显示" : `… 还有 ${fmtNum(r.n || 0)} 项未显示`}</span><button class="btn btn-ghost btn-xs" type="button" data-drvexpenter="${esc(r.pid)}">进入文件夹查看全部</button>`;
        return `<tr class="drv-stub"><td class="drv-col-chk"></td><td colspan="6"><div class="drv-stub-cell" style="${st}">${inner}</div></td></tr>`;
    }

    // ============================================================ 多视图状态、网格与分栏视图桥接
    function effectiveViewMode() {
        const isDualNow = !!(window.HubDual && window.HubDual.isDual && window.HubDual.isDual());
        const V = window.HubViews;
        const eff = V ? V.normMode(D.viewMode, !isDualNow) : "list";
        // 分栏视图下筛选或星标视图时临时按列表显示，不改用户偏好，退出后自动恢复
        if (eff === "columns" && (isFilterOn(D) || D.starMode)) return "list";
        return eff;
    }

    function currentDirLabel() {
        if (D.path && D.path.length) return D.path[D.path.length - 1].name || "当前目录";
        if (isGD()) return "Google Drive";
        if (isMount()) {
            const mt = curMountObj();
            return (mt && mt.name) || "挂载目录";
        }
        if (isP115()) {
            const pa = curP115Obj();
            return (pa && pa.name) || "全部文件";
        }
        return "全部文件";
    }

    function colRootKey() {
        return `${curProvKey()}:${folderIdOfView(D)}:${D.order}:${D.asc ? 1 : 0}:${D.searchMode ? D.searchQ : ""}:${filterKeyOf(D)}`;
    }

    function syncMainViewChrome() {
        const vm = effectiveViewMode();
        const wrap = $("#drvTblWrap");
        const gWrap = $("#drvGridWrap");
        const cWrap = $("#drvColsWrap");
        if (wrap) {
            wrap.classList.toggle("vm-grid", vm === "grid");
            wrap.classList.toggle("vm-columns", vm === "columns");
        }
        if (gWrap) gWrap.hidden = vm !== "grid";
        if (cWrap) cWrap.hidden = vm !== "columns";
        syncViewportMode();
        const isDualNow = !!(window.HubDual && window.HubDual.isDual && window.HubDual.isDual());
        if (window.HubViews && !isAnySubPaneActive()) {
            window.HubViews.syncViewBar({
                mode: vm,
                size: D.gridSize,
                canColumns: !isDualNow && !isFilterOn(D),
            });
        }
    }

    function setScrollMode(mode) {
        if (!window.HubScroll) return;
        const cur = window.HubScroll.getScrollPref();
        const next = window.HubScroll.setScrollPref(mode);
        if (cur === next) {
            syncViewportMode();
            renderPager();
            return;
        }
        abortMainAppend();
        if (next === "page") {
            // 从滚动切回分页：按首可见行换算对应页码
            let firstIdx = 0;
            if (D.vlist) {
                const anc = D.vlist.getAnchor();
                if (anc) firstIdx = Math.max(0, Number(anc.index || 0));
            }
            destroyMainVList();
            if (isGD()) {
                D.src.pageToken = "";
                D.src.tokenStack = [];
            } else {
                D.page = Math.max(1, Math.floor(firstIdx / Math.max(1, D.limit)) + 1);
            }
        } else {
            D.page = 1;
            if (isGD()) {
                D.src.pageToken = "";
                D.src.tokenStack = [];
            }
        }
        syncViewportMode();
        fetchPage();
        try { document.dispatchEvent(new CustomEvent("hubdrive:scrollmode", { detail: { mode: next } })); } catch (_) {}
    }

    function applyMainSort(o) {
        if (D.searchMode) return;
        if (isGD() && o === "file_type") return;
        if (D.order === o) D.asc = !D.asc;
        else { D.order = o; D.asc = o === "file_name"; }
        if (isGD()) { D.src.pageToken = ""; D.src.tokenStack = []; }
        else { D.page = 1; }
        fetchPage();
    }

    function setViewMode(mode) {
        if (window.HubRecycle && window.HubRecycle.isActive && window.HubRecycle.isActive()) {
            if (typeof window.HubRecycle.setViewMode === "function") window.HubRecycle.setViewMode(mode);
            return;
        }
        if (window.HubLinks && window.HubLinks.isActive && window.HubLinks.isActive()) {
            if (typeof window.HubLinks.setViewMode === "function") window.HubLinks.setViewMode(mode);
            return;
        }
        const V = window.HubViews;
        const isDualNow = !!(window.HubDual && window.HubDual.isDual && window.HubDual.isDual());
        // 先按用户请求的原始模式判断：双栏下不支持分栏，提示后保持当前视图不变
        const next = V ? V.normMode(mode, true) : "list";
        if (next === "columns" && isDualNow) {
            toast("分栏视图仅在单栏模式下可用", "info");
            return;
        }
        if (D.viewMode === next) {
            syncMainViewChrome();
            return;
        }
        const prevVm = D.viewMode;
        D.viewMode = next;
        try { localStorage.setItem("hub115_drv_vmode", next); } catch (_) {}
        if (next !== "list") destroyMainVList();
        if (next === "columns" && V) {
            D.colItemCache.clear();
            D.colDirCache.clear();
            V.resetColumns();
            syncActiveTabMeta();
            syncMainViewChrome();
            // 从滚动模式切入分栏视图时按单页模式重拉，避免把上万条直接交给分栏全量渲染
            if (window.HubScroll && window.HubScroll.getScrollPref() === "scroll" && D.items.length > D.limit) {
                fetchPage({ keepSel: true });
                return;
            }
        } else if (prevVm === "columns" && isMainScroll() && D.win.origin === "local" && D.win.hasMore) {
            startMainLocalFill();
        }
        syncActiveTabMeta();
        rerenderMain();
        renderActionState();
    }

    function setGridSize(sz) {
        if (window.HubRecycle && window.HubRecycle.isActive && window.HubRecycle.isActive()) {
            if (typeof window.HubRecycle.setGridSize === "function") window.HubRecycle.setGridSize(sz);
            return;
        }
        if (window.HubLinks && window.HubLinks.isActive && window.HubLinks.isActive()) {
            if (typeof window.HubLinks.setGridSize === "function") window.HubLinks.setGridSize(sz);
            return;
        }
        const V = window.HubViews;
        const next = V ? V.normSize(sz) : "md";
        if (D.gridSize === next) return;
        D.gridSize = next;
        try { localStorage.setItem("hub115_drv_gsize", next); } catch (_) {}
        syncActiveTabMeta();
        syncMainViewChrome();
        const gw = $("#drvGridWrap");
        if (gw) gw.dataset.vsize = next;
        if (effectiveViewMode() === "grid" && D.viewState === "ok") renderTable();
    }

    function buildColumnsBridge() {
        return {
            itemIcon: (it) => itemIcon(it),
            itemTypeLabel: (it) => itemTypeLabel(it),
            isMediaProbeable: (it) => isMediaProbeable(it),
            isSelected: (id) => D.selected.has(id),
            getFilter: () => (!D.searchMode ? D.localFilter : ""),
            matchName: (name, kw) => matchQueryName(name, kw),
            retryRoot: () => fetchPage({ force: true }),
            canWrite: () => isAny115() || (isMount() && !isMountRO()),
            fetchDir: async (dirItem, signal) => {
                const subSrc = cloneSrc(D.src);
                if (subSrc.kind === "gd") {
                    subSrc.folderId = dirItem.id;
                    subSrc.corpus = subSrc.corpus === "shared_drive" ? "shared_drive" : "folder";
                    subSrc.pageToken = "";
                    subSrc.tokenStack = [];
                } else if (subSrc.kind === "p115") {
                    subSrc.p115Cid = String(dirItem.id);
                } else if (subSrc.kind === "mount") {
                    subSrc.mountPath = String(dirItem.id);
                }
                const fakeView = {
                    src: subSrc,
                    cid: String(dirItem.id),
                    page: 1,
                    limit: 200,
                    order: D.order,
                    asc: D.asc,
                };
                // 分栏使用独立短期缓存，绝不写入主列表的 PAGE_MEM（两者数据结构不同，混用会污染面包屑与总数）
                const ck = `${curProvKey()}:${dirItem.id}:${D.order}:${D.asc ? 1 : 0}`;
                const force = D.colForce;
                let hit = force ? null : D.colDirCache.get(ck);
                if (!hit || Date.now() - hit.ts > 60000) {
                    try {
                        const data = await api(buildListUrl(fakeView, { limit: 200, force }), { signal });
                        const raw = Array.isArray(data.items) ? data.items : [];
                        hit = { ts: Date.now(), raw, total: Number(data.total ?? data.count ?? raw.length), hasMore: !!data.next_page_token };
                    } catch (e) {
                        if (e && e.data && e.data.cooldown) setCooldown(e.data.cooldown);
                        throw e;
                    }
                    D.colDirCache.delete(ck);
                    D.colDirCache.set(ck, hit);
                    if (D.colDirCache.size > 60) D.colDirCache.delete(D.colDirCache.keys().next().value);
                }
                // 记录每项的直属父目录与祖先链，供移动 / 删除 / 重命名 / 复制路径等操作取得正确来源
                const items = annotateKids(dirItem, hit.raw).map((x) => Object.assign(x, {
                    _colParentCid: String(dirItem.id),
                    _colAncestors: x._relNodes,
                }));
                items.forEach((x) => { if (x.id) D.colItemCache.set(String(x.id), x); });
                return { items, total: hit.total, hasMore: hit.hasMore };
            },
            fetchInfo: async (item, signal) => {
                const fid = item.id;
                const cacheKey = isGD() ? `gd:${D.src.driveId}:${fid}` : (isP115() ? `p115:${D.src.p115Id}:${fid}` : (isMount() ? `m:${D.src.mountId}:${fid}` : `115:${fid}`));
                const cached = D.insCache.get(cacheKey);
                if (cached && (Date.now() - cached.ts) < 120000) return cached.data;
                let url;
                if (isGD()) url = `/api/gd/${D.src.driveId}/info?id=${encodeURIComponent(fid)}`;
                else if (isMount()) url = `/api/mounts/${D.src.mountId}/info?path=${encodeURIComponent(fid)}`;
                else url = `${p115Base()}/info?fid=${encodeURIComponent(fid)}`;
                let data;
                try {
                    data = await api(url, { signal });
                } catch (e) {
                    if (e && e.data && e.data.cooldown) setCooldown(e.data.cooldown);
                    throw e;
                }
                // 与主详情面板 fetchAndRenderInfo 使用同一缓存键，写入结构必须一致
                const payload = (isGD() || isMount()) ? (data.item || data) : data;
                D.insCache.set(cacheKey, { ts: Date.now(), data: payload });
                if (D.insCache.size > 200) D.insCache.delete(D.insCache.keys().next().value);
                return payload;
            },
            // 分栏数据变化（加载完成 / 重载 / 截断）后重建条目缓存并剔除已消失的选择
            onColumnsChanged: () => {
                D.colItemCache = new Map(window.HubViews.openColumnItems().map((x) => [String(x.id), x]));
                pruneHiddenSelection();
                window.HubViews.syncColumnsSelection();
                renderActionState();
                if (D.insOpen && D.insFid && D.insFid !== D.cid && D.insFid !== D.src.folderId && !findItem(D.insFid)) closeInspector();
            },
            onSelect: (ci, item, opts) => {
                opts = opts || {};
                D.colItemCache.set(String(item.id), item);
                // 多选只在同一栏内有效：点到别的栏时先清空原选择
                const colItems = window.HubViews.activeColumnItems();
                const inCol = new Set(colItems.map((x) => x.id));
                if (Array.from(D.selected).some((id) => !inCol.has(id))) D.selected.clear();
                const from = colItems.findIndex((x) => x.id === (D.lastAnchorFid || D.focusFid));
                const to = colItems.findIndex((x) => x.id === item.id);
                if (opts.shiftKey && from >= 0 && to >= 0) {
                    D.selected.clear();
                    colItems.slice(Math.min(from, to), Math.max(from, to) + 1).forEach((x) => D.selected.add(x.id));
                } else {
                    if (opts.ctrlKey) {
                        if (!D.selected.size && D.focusFid && D.focusFid !== item.id && inCol.has(D.focusFid)) D.selected.add(D.focusFid);
                        if (D.selected.has(item.id)) D.selected.delete(item.id);
                        else D.selected.add(item.id);
                    } else {
                        D.selected.clear();
                    }
                    D.lastAnchorFid = item.id;
                }
                D.focusFid = item.id;
                window.HubViews.syncColumnsSelection();
                renderActionState();
                if (D.insOpen) {
                    if (D.selected.size > 1) renderMultiInspector();
                    else scheduleInspect(item.id, { open: true });
                }
            },
            enterDirItem: (dirItem, ancestors) => {
                if (!dirItem || !dirItem.is_dir) return;
                if (Array.isArray(ancestors) && ancestors.length) {
                    D.path = (D.path || []).concat(ancestors);
                }
                enterDir(dirItem.id);
            },
            openItemCtx: (item, x, y) => {
                D.colItemCache.set(String(item.id), item);
                openCtxMenu(item.id, x, y);
            },
            runPreviewAction: (act, item) => {
                D.colItemCache.set(String(item.id), item);
                D.selected.clear();
                D.focusFid = item.id;
                D.lastAnchorFid = item.id;
                syncRowSelectionUI();
                renderActionState();
                const a = actionById(act);
                const ctx = buildActionCtx();
                if (a && a.provs.includes(ctx.prov) && a.enabled(ctx)) a.run(ctx);
            },
        };
    }

    function destroyMainVList() {
        if (D.vlist) {
            D.vlist.destroy();
            D.vlist = null;
        }
    }

    function starBtnHtml(it, is115Like, isDualPane) {
        if (!is115Like || !it || !it.id) return "";
        const st = it.is_star;
        const on = Number(st) === 1;
        const unknown = (st === null || st === undefined);
        const busy = D.starBusyFids.has(String(it.id));
        const attr = isDualPane ? `data-dpstar="${esc(it.id)}"` : `data-drvstar="${esc(it.id)}"`;
        const tip = on ? "取消星标" : (unknown ? "星标状态未同步，点击添加星标" : "添加星标");
        return `<button type="button" class="drv-star-btn ${on ? "on" : ""} ${busy ? "busy" : ""}" ${attr} aria-pressed="${on ? "true" : "false"}" title="${tip}">${ic(on ? "star_fill" : "star")}</button>`;
    }

    function buildMainRowHtml(r, includeSelState) {
        if (r.stub) return stubRowHtml(r);
        const it = r.it;
        const depth = r.depth || 0;
        const sel = includeSelState && D.selected.has(it.id);
        const foc = includeSelState && D.focusFid === it.id;
        const is115Now = !isGD() && !isMount();
        const isTop = (is115Now && Number(it.is_top || 0) === 1);
        const starBtn = starBtnHtml(it, is115Now, false);
        const topTag = isTop ? '<span class="drv-tag top" title="已在 115 云端置顶">↑ 置顶</span>' : "";
        const embyTag = (is115Now && it.ctrl === "root") ? '<span class="drv-tag emby">EMBY 根</span>' : "";
        const lockTag = (is115Now && it.locked) ? `<span class="drv-tag lock" title="${esc(it.lock_reason)}">${ic("lock")}</span>` : "";
        const df = (D.diffMap && (D.diffIncludeNested || depth === 0)) ? D.diffMap.get(it.id) : null;
        const dfCls = df ? `dp-df-${df.cls}` : "";
        const dfTag = (df && df.badge) ? `<span class="dp-df-tag ${df.cls}" title="${esc(df.tip || "")}">${esc(df.badge)}</span>` : "";
        let rapidHtml = "";
        if (isGD()) {
            if (it.is_dir) rapidHtml = `<span class="hint">—</span>`;
            else if (it.can_rapid) rapidHtml = `<span class="gd-rp-ok" title="已提供 SHA-1，支持 115 秒传">✓</span>`;
            else rapidHtml = `<span class="gd-rp-no" title="${esc(it.no_rapid_reason || "不可秒传")}">—</span>`;
        }
        let sizeHtml = "—";
        if (!it.is_dir) {
            sizeHtml = it.size > 0 ? esc(fmtBytes(it.size)) : "—";
        } else if (it.size_ready) {
            const pfx = it.size_partial ? "+" : "";
            sizeHtml = `<span class="drv-dir-sz" title="文件夹 ${fmtNum(it.folder_count || 0)}${pfx} · 文件 ${fmtNum(it.file_count || 0)}${pfx}">${esc(fmtBytes(it.size || 0))}${pfx}</span>`;
        } else {
            const ds = D.dirSizes.get(dirSizeKey(it.id));
            if (ds) {
                const pfx = ds.partial ? "+" : "";
                sizeHtml = `<span class="drv-dir-sz" title="文件夹 ${fmtNum(ds.folder_count)}${pfx} · 文件 ${fmtNum(ds.file_count)}${pfx}">${esc(fmtBytes(ds.size))}${pfx}</span>`;
            }
        }
        const expHtml = it.is_dir
            ? `<button type="button" class="drv-exp ${r.open ? "open" : ""}" data-drvexp tabindex="-1" title="${r.open ? "收起" : "展开"}子项（→ / ←）">${ic("chevron")}</button>`
            : `<span class="drv-exp sp"></span>`;
        return `<tr class="${sel ? "sel" : ""} ${foc ? "focus" : ""} ${isTop ? "drv-top-row" : ""} ${depth ? "drv-sub" : ""} ${dfCls}" data-fid="${esc(it.id)}" data-depth="${depth}">
            <td class="drv-col-chk"><input type="checkbox" data-drvchk ${sel ? "checked" : ""}></td>
            <td class="drv-col-name">
                <div class="drv-name-cell"${depth ? ` style="--d:${depth};padding-left:${depth * EXP_INDENT}px"` : ""}>
                    ${expHtml}${itemIcon(it)}
                    <span class="drv-name-txt ${it.is_dir ? "is-dir" : ""}" data-drvopen title="${esc(it.name)}">${esc(it.name)}</span>
                    ${starBtn}${topTag}${embyTag}${lockTag}${dfTag}
                </div>
            </td>
            <td class="drv-col-rapid">${rapidHtml}</td>
            <td class="drv-col-size num mono">${sizeHtml}</td>
            <td class="drv-col-type nowrap">${esc(itemTypeLabel(it))}</td>
            <td class="drv-col-time mono nowrap hint">${fmtShortTs(it.mtime)}</td>
            <td class="drv-col-act"><button class="drv-row-btn" type="button" data-drvmore title="操作菜单">${ic("more")}</button></td>
        </tr>`;
    }

    function mainTailSpec() {
        const w = D.win;
        if (!isMainScroll() || !w) return null;
        if (w.state === "loading") {
            return { key: "tail:loading", html: `<div class="vs-tail-box"><span>${w.origin === "local" ? `正在本地加载（已载 ${fmtNum(D.items.length)}${D.total > 0 ? " / " + fmtNum(D.total) : ""} 项）…` : "正在加载更多…"}</span></div>` };
        }
        if (w.state === "stale") {
            return { key: "tail:stale", html: `<div class="vs-tail-box"><span>${esc(w.err || "目录缓存已变更")}</span><button type="button" class="btn btn-ghost btn-xs" data-vstail="reload">重新加载</button></div>` };
        }
        if (w.state === "cooldown") {
            const left = Math.max(0, Math.ceil((D.cooldownUntil - Date.now()) / 1000));
            return { key: "tail:cd", html: `<div class="vs-tail-box"><span>${left > 0 ? `115 接口冷却中（剩 ${left}s），冷却后可手动继续` : "冷却已结束"}</span><button type="button" class="btn btn-ghost btn-xs" data-vstail="more" ${left > 0 ? "disabled" : ""}>继续加载</button></div>` };
        }
        if (w.state === "error") {
            return { key: "tail:err", html: `<div class="vs-tail-box"><span>加载失败：${esc(w.err || "未知错误")}</span><button type="button" class="btn btn-ghost btn-xs" data-vstail="more">重试</button></div>` };
        }
        if (w.state === "paused" && w.hasMore) {
            return { key: "tail:paused", html: `<div class="vs-tail-box"><span>已自动加载 ${fmtNum(D.items.length)} 项（防风控暂停）</span><button type="button" class="btn btn-ghost btn-xs" data-vstail="more">继续加载</button></div>` };
        }
        if (D.localFilter && w.hasMore) {
            return { key: "tail:flt", html: `<div class="vs-tail-box"><span>仅过滤已加载的 ${fmtNum(D.items.length)} 项</span><button type="button" class="btn btn-ghost btn-xs" data-vstail="more">继续加载</button></div>` };
        }
        if (w.hasMore) {
            const hint = (w.treeOversized && w.origin === "live")
                ? " · 大目录可在右侧详情设「永久缓存」实现 0 API 全量滚动"
                : "";
            return { key: "tail:more", html: `<div class="vs-tail-box"><span>滚动到底部自动加载更多${hint}</span><button type="button" class="btn btn-ghost btn-xs" data-vstail="more">加载更多</button></div>` };
        }
        return null;
    }

    function ensureMainVList() {
        if (D.vlist || !window.HubScroll) return D.vlist;
        const wrap = $("#drvTblWrap");
        const tbody = $("#drvTbody");
        if (!wrap || !tbody) return null;
        D.vlist = window.HubScroll.createVList({
            scrollEl: wrap,
            bodyEl: tbody,
            kind: "table",
            cols: 7,
            overscan: 10,
            renderLine: (line) => {
                if (line.type === "tail") {
                    const cols = window.HubScroll.visibleTableCols(tbody, 6);
                    return `<tr class="vs-tail-tr"><td colspan="${cols}">${line.html}</td></tr>`;
                }
                return buildMainRowHtml(line.row, false);
            },
            applyState: (el, line) => {
                if (line.type !== "item") return;
                const fid = line.row.it.id;
                const sel = D.selected.has(fid);
                const foc = D.focusFid === fid;
                el.classList.toggle("sel", sel);
                el.classList.toggle("focus", foc);
                const chk = el.querySelector("input[data-drvchk]");
                if (chk && chk.checked !== sel) chk.checked = sel;
            },
            onNearEnd: () => {
                if (isMainScroll() && D.win.hasMore) appendMainNextPage({ manual: false });
            },
            onScrollTop: () => {
                syncMainFloatNav();
            },
        });
        return D.vlist;
    }

    function scrollMainToItemId(fid) {
        const vm = effectiveViewMode();
        if (vm === "grid" && window.HubViews && window.HubViews.scrollGridToFid) {
            window.HubViews.scrollGridToFid($("#drvGridBody"), fid);
            return;
        }
        if (vm === "list" && isMainScroll() && D.vlist) {
            const lines = D.vlist.getLines();
            const idx = lines.findIndex((ln) => ln.type === "item" && ln.row.it.id === fid);
            if (idx >= 0) D.vlist.scrollToIndex(idx, "nearest");
            return;
        }
        const el = vm === "grid"
            ? $(`#drvGridBody .vg-card[data-fid="${CSS.escape(fid)}"]`)
            : $(`#drvTbody tr[data-fid="${CSS.escape(fid)}"]`);
        if (el) el.scrollIntoView({ block: "nearest" });
    }

    function renderTable(opts) {
        opts = opts || {};
        const emitRows = opts.emitRows !== false;
        // S2：每次重绘表格前使 idIndex 失效，确保内联展开/平面显示新增子项立即可查
        invalidateItemIndex();
        // 加载中 / 出错时不得用旧条目渲染，仍按当前状态重绘
        if (D.viewState !== "ok") { rerenderMain(); return; }
        const vm = effectiveViewMode();
        D.renderedVm = vm;
        if (vm !== "list" && (D.selected.size || D.focusFid)) {
            const before = D.selected.size;
            pruneHiddenSelection();
            if (D.selected.size !== before) renderActionState();
        }
        const tRows = treeRows();
        const rows = tRows.filter((r) => r.it).map((r) => r.it);
        const tbody = $("#drvTbody");
        syncFlatBtn();
        syncMainViewChrome();
        $("#drvChkAll").checked = rows.length > 0 && rows.every((it) => D.selected.has(it.id));

        let emptyTxt = "";
        if (!rows.length) {
            if (isFilterOn(D)) {
                const fm = D.filterMeta || {};
                const lbl = D.fileFilter.label || "";
                if (fm.scanning) {
                    emptyTxt = `正在扫描子目录…（已扫描 ${fmtNum((fm.scan && fm.scan.dirs) || 0)} 个文件夹）`;
                } else if (D.localFilter) {
                    emptyTxt = `当前已加载的「${lbl}」结果中无匹配项`;
                } else if (isGD() && fm.source === "dir") {
                    emptyTxt = `当前文件夹中没有「${lbl}」文件`;
                } else {
                    emptyTxt = `当前目录及子目录中没有「${lbl}」文件`;
                }
            } else if (D.searchAutoPending) {
                emptyTxt = isMount()
                    ? "当前页无匹配项，正在自动搜索当前目录…"
                    : (D.treeCached ? "当前页无匹配项，正在子树缓存内自动搜索…" : "当前页无匹配项，正在自动发起云端搜索…");
            } else if (isGD()) {
                emptyTxt = D.localFilter ? "当前页无匹配项" : "此文件夹为空";
            } else if (isMount()) {
                emptyTxt = D.localFilter ? "当前目录无匹配项" : "此文件夹为空";
            } else {
                emptyTxt = D.searchMode
                    ? "未搜索到匹配的文件或文件夹"
                    : (D.localFilter ? "当前页无匹配项（可按回车手动发起云端搜索）" : "当前目录为空");
            }
        }

        if (vm === "grid" && window.HubViews) {
            destroyMainVList();
            tbody.innerHTML = "";
            window.HubViews.renderDriveGrid({
                wrapEl: $("#drvGridWrap"),
                scrollEl: $("#drvTblWrap"),
                barEl: $("#drvGridBar"),
                bodyEl: $("#drvGridBody"),
                tRows,
                emptyTxt,
                selected: D.selected,
                focusFid: D.focusFid,
                getSelection: () => ({ selected: D.selected, focusFid: D.focusFid }),
                size: D.gridSize,
                isDualPane: false,
                is115Like: isAny115(),
                isGD: isGD(),
                isMount: isMount(),
                isMountRO: isMountRO(),
                diffMap: D.diffMap,
                dirSizes: D.dirSizes,
                dirSizeKey,
                sysFolderFn: (it) => isSysRootFolder(it),
                itemTypeLabel,
                flatMode: D.flatMode,
                order: D.order,
                asc: D.asc,
                chkAllId: "drvGridChkAll",
                thumbFn: (it) => window.HubViews.thumbUrlOf(D.src, it),
                scrollMode: isMainScroll(),
                tailSpec: mainTailSpec(),
                onNearEnd: () => { if (isMainScroll() && D.win.hasMore) appendMainNextPage({ manual: false }); },
                onScrollTop: () => { syncMainFloatNav(); },
            });
            requestAnimationFrame(syncMainFloatNav);
            if (emitRows) { try { document.dispatchEvent(new CustomEvent("hubdrive:rows", { detail: { count: rows.length } })); } catch (_) {} }
            return;
        }

        // M9：进入列表或分栏视图前先销毁网格虚拟实例，避免双 scroll 监听器同时工作
        if (window.HubViews && window.HubViews.destroyGridVirtual) window.HubViews.destroyGridVirtual($("#drvGridBody"));

        if (vm === "columns" && window.HubViews) {
            destroyMainVList();
            tbody.innerHTML = "";
            window.HubViews.syncColumnsRoot(buildColumnsBridge(), {
                key: colRootKey(),
                id: folderIdOfView(D),
                title: currentDirLabel(),
                items: D.items,
                loading: false,
                focusFid: D.focusFid,
                total: D.total,
            });
            if (emitRows) { try { document.dispatchEvent(new CustomEvent("hubdrive:rows", { detail: { count: rows.length } })); } catch (_) {} }
            return;
        }

        if (!rows.length && !tRows.length) {
            destroyMainVList();
            const cols = window.HubScroll ? window.HubScroll.visibleTableCols(tbody, 6) : 6;
            // M7：GD 未建树首几页 0 匹配但仍有下一页 token 时，给出准确文案与「继续加载下一页」按钮
            if (isFilterOn(D) && D.win && D.win.hasMore && !(D.filterMeta && D.filterMeta.scanning) && !D.localFilter) {
                const lbl = esc(D.fileFilter.label || "");
                const loadingMore = D.win.state === "loading";
                tbody.innerHTML = `<tr><td colspan="${cols}" class="empty" style="padding:44px 16px"><span>已检查的前几页中没有「${lbl}」文件，当前文件夹还有更多内容</span><button type="button" class="btn btn-primary btn-xs" data-vstail="more" style="margin-left:10px" ${loadingMore ? "disabled" : ""}>${loadingMore ? "加载中…" : "继续加载下一页"}</button></td></tr>`;
            } else {
                tbody.innerHTML = `<tr><td colspan="${cols}" class="empty" style="padding:44px 16px">${esc(emptyTxt)}</td></tr>`;
            }
            if (emitRows) { try { document.dispatchEvent(new CustomEvent("hubdrive:rows", { detail: { count: 0 } })); } catch (_) {} }
            return;
        }

        if (isMainScroll() && window.HubScroll) {
            if (D.colResizer) D.colResizer.autoFitName(rows);
            const vl = ensureMainVList();
            if (vl) {
                const lines = [];
                const h = window.HubScroll.ROW_H_LIST;
                for (let i = 0; i < tRows.length; i++) {
                    const r = tRows[i];
                    if (r.stub) {
                        lines.push({ key: `stub:${r.pid}:${r.stub}:${i}`, h, type: "stub", row: r });
                    } else {
                        lines.push({ key: `item:${r.it.id}:${r.depth || 0}`, h, type: "item", row: r });
                    }
                }
                const tail = mainTailSpec();
                if (tail) lines.push({ key: tail.key, h, type: "tail", html: tail.html });
                vl.setLines(lines);
                requestAnimationFrame(syncMainFloatNav);
                if (emitRows) { try { document.dispatchEvent(new CustomEvent("hubdrive:rows", { detail: { count: rows.length } })); } catch (_) {} }
                return;
            }
        }

        destroyMainVList();
        if (D.colResizer) D.colResizer.autoFitName(rows);
        tbody.innerHTML = tRows.map((r) => buildMainRowHtml(r, true)).join("");
        requestAnimationFrame(syncMainFloatNav);
        if (emitRows) { try { document.dispatchEvent(new CustomEvent("hubdrive:rows", { detail: { count: rows.length } })); } catch (_) {} }
    }

    function fmtRemTtl(remSec) {
        remSec = Math.max(0, Math.floor(remSec));
        if (remSec <= 0) return "";
        if (remSec < 60) return `${remSec}s`;
        if (remSec < 3600) {
            const m = Math.floor(remSec / 60);
            const s = remSec % 60;
            return `${m}m${String(s).padStart(2, "0")}s`;
        }
        if (remSec < 86400) {
            const h = Math.floor(remSec / 3600);
            const m = Math.floor((remSec % 3600) / 60);
            return `${h}h${String(m).padStart(2, "0")}m`;
        }
        const d = Math.floor(remSec / 86400);
        const h = Math.floor((remSec % 86400) / 3600);
        return h > 0 ? `${d}天${h}h` : `${d}天`;
    }

    function stopExpTimer() {
        if (D.expTimer) { clearInterval(D.expTimer); D.expTimer = null; }
    }

    function renderCacheTagEl() {
        const tag = $("#drvCacheTag");
        if (!tag) return;
        if (isMount()) {
            stopExpTimer();
            tag.classList.remove("perm");
            const mk = String(D.src.mountKind || "local").toLowerCase();
            const lbl = mk === "local" ? "本地直读" : `${mk.toUpperCase()} 直读`;
            tag.textContent = isMountRO() ? `${lbl}（只读）` : lbl;
            tag.title = "直接读写挂载存储目录（列表短缓存 20s，写操作后自动刷新）";
            return;
        }
        const cp = D.cachePolicy;
        const isPerm = !!(cp && cp.is_permanent);
        tag.classList.toggle("perm", isPerm || D.sqliteIndex);

        const expAt = Number(D.cacheExpiresAt || 0);
        const remSec = (!isPerm && !D.sqliteIndex && expAt > 0) ? Math.floor(expAt - Date.now() / 1000) : 0;
        const expClock = expAt > 0 ? fmtFullTs(expAt) : "";
        let remSuffix = "";
        if (!isPerm && !D.sqliteIndex && expAt > 0) {
            remSuffix = remSec > 0 ? ` · 剩 ${fmtRemTtl(remSec)}` : " · 已到期";
        }

        if (D.sqliteIndex) {
            stopExpTimer();
            tag.textContent = "Emby 本地索引 · 0ms";
            tag.title = "直接读取 hub115.db 本地实时索引（0 次 115 API），点击右上角刷新可临时回源云端查看非媒体文件";
        } else if (D.treeCached) {
            if (D.treeWarming) {
                tag.textContent = isPerm ? "永久缓存 · 后台刷新中…" : "子树缓存 · 后台刷新中…";
                tag.title = "后台正在无中断重建目录树，期间继续使用已缓存数据，完成后自动无缝替换";
            } else if (D.treeReconciling || D.treeDirty) {
                tag.textContent = isPerm ? "永久缓存 · 增量同步中…" : `子树缓存 · 同步中…${remSuffix}`;
                tag.title = "正在后台对局部变动目录执行定点增量对账，不重扫整棵目录树";
            } else {
                tag.textContent = isPerm
                    ? "永久缓存 · 0ms"
                    : `子树内存缓存 · 0ms${remSuffix}`;
                tag.title = isPerm
                    ? "永久缓存并已落盘，写操作自动增量修补/局部对账，绝不隐式重扫整树"
                    : (expClock ? `过期时间：${expClock}（点击右上角刷新可立即回源）` : "");
            }
        } else if (D.treeWarming) {
            tag.textContent = isPerm ? "后台限速建树（永久缓存）…" : "后台缓存当前子目录…";
            tag.title = "";
        } else if (D.fromCache) {
            if (isGD() && D.treeOversized) {
                tag.textContent = `单页缓存（大盘超限未全量统计${remSuffix}）`;
                tag.title = "当前团队盘/目录超过默认快速建树上限；可在右侧属性面板设缓存为 0（永久缓存）开启 25 万项大盘完整建树并落盘";
            } else {
                tag.textContent = isPerm
                    ? "永久缓存命中"
                    : `缓存命中${remSuffix}`;
                tag.title = isPerm
                    ? "永久缓存，仅点击刷新时回源"
                    : (expClock ? `过期时间：${expClock}（点击右上角刷新可立即回源）` : "");
            }
        } else {
            tag.textContent = isPerm
                ? "云端直读（已设永久缓存）"
                : `云端直读${remSuffix}`;
            tag.title = expClock ? `本次已缓存，过期时间：${expClock}` : "";
        }

        if (!isPerm && !D.sqliteIndex && expAt > 0 && remSec > 0) {
            if (!D.expTimer) {
                D.expTimer = setInterval(() => {
                    if (document.hidden) return;
                    renderCacheTagEl();
                }, 1000);
            }
        } else {
            stopExpTimer();
        }
    }

    function renderMainScrollStatus() {
        const el = $("#drvScrollStatus");
        if (!el) return;
        const loaded = D.items.length;
        const tot = Math.max(loaded, Number(D.total || 0));
        let dirs = 0;
        for (let i = 0; i < D.items.length; i++) {
            if (D.items[i] && D.items[i].is_dir) dirs++;
        }
        const files = loaded - dirs;
        const detail = dirs && files ? `文件夹 ${fmtNum(dirs)} · 文件 ${fmtNum(files)}` : (dirs ? `文件夹 ${fmtNum(dirs)}` : (files ? `文件 ${fmtNum(files)}` : ""));
        const selPart = D.selected.size > 0 ? ` · 已选 <b>${fmtNum(D.selected.size)}</b>` : "";
        const w = D.win;
        let mainTxt = "";
        if (isFilterOn(D) && D.filterMeta && D.filterMeta.scanning) {
            mainTxt = `正在扫描子目录…（已扫描 <b>${fmtNum((D.filterMeta.scan && D.filterMeta.scan.dirs) || 0)}</b> 个文件夹）`;
        } else if (!w.hasMore && w.state !== "stale") {
            mainTxt = `共 <b>${fmtNum(loaded)}</b> 项${detail ? `（${detail}）` : ""}${selPart}`;
        } else if (isFilterOn(D)) {
            mainTxt = `共 <b>${fmtNum(loaded)}</b> 个（文件 ${fmtNum(files)} 个）${tot > loaded ? ` / 总计 <b>${fmtNum(tot)}</b>` : ""}${selPart}`;
        } else if (isGD() && w.origin === "live") {
            mainTxt = `已加载 <b>${fmtNum(loaded)}</b> 项${detail ? `（${detail}）` : ""}${selPart}`;
        } else {
            mainTxt = `已加载 <b>${fmtNum(loaded)}</b> / <b>${fmtNum(tot)}</b> 项${detail ? `（${detail}）` : ""}${selPart}`;
        }
        let tailHtml = "";
        if (w.state === "loading") {
            tailHtml = `<span class="vs-st-hint">${w.origin === "local" ? "· 0-API 全量加载中…" : "· 加载更多中…"}</span>`;
        } else if (w.state === "stale") {
            tailHtml = `<button type="button" class="vs-st-btn" data-vstail="reload">重新加载</button>`;
        } else if (w.state === "error") {
            tailHtml = `<button type="button" class="vs-st-btn" data-vstail="more">加载重试</button>`;
        } else if (w.state === "paused" && w.hasMore) {
            tailHtml = `<button type="button" class="vs-st-btn" data-vstail="more">继续加载</button>`;
        } else if (w.hasMore && w.origin === "live") {
            tailHtml = `<span class="vs-st-hint">，滚动加载更多</span>`;
        }
        el.innerHTML = `<span>${mainTxt}</span>${tailHtml}`;
    }

    function renderPager() {
        const pager = $("#drvPager");
        const scrollOn = isMainScroll();
        if (pager) pager.classList.toggle("is-scroll", scrollOn);
        const pref = window.HubScroll ? window.HubScroll.getScrollPref() : "page";
        $$("#drvScrollSeg button[data-smode]").forEach((b) => {
            b.classList.toggle("on", b.dataset.smode === pref);
            b.disabled = effectiveViewMode() === "columns";
        });
        const seg = $("#drvScrollSeg");
        if (seg) seg.hidden = effectiveViewMode() === "columns";
        renderCacheTagEl();
        if (scrollOn) {
            renderMainScrollStatus();
            return;
        }
        const drvPs = $("#drvPageSize");
        if (drvPs && H.syncPageSizeSelect) H.syncPageSizeSelect(drvPs, D.limit, (n) => `每页 ${n} 条`);
        else if (drvPs) drvPs.value = String(D.limit);
        if (isGD()) {
            const pNum = D.src.tokenStack.length + 1;
            $("#drvTotalText").textContent = D.treeCached
                ? `共 ${fmtNum(D.total)} 项 · 第 ${pNum} 页`
                : `本页 ${fmtNum(D.items.length)} 项 · 第 ${pNum} 页${D.src.nextPageToken ? "（还有更多）" : ""}`;
            const hasPrev = D.src.tokenStack.length > 0;
            const hasNext = !!D.src.nextPageToken;
            $("#drvPages").innerHTML = `
                <button class="lk-pg-btn nav" type="button" data-gdpg="prev" ${hasPrev ? "" : "disabled"}>上一页</button>
                <button class="lk-pg-btn on" type="button" disabled>${pNum}</button>
                <button class="lk-pg-btn nav" type="button" data-gdpg="next" ${hasNext ? "" : "disabled"}>下一页</button>`;
            return;
        }
        const totalPages = Math.max(1, Math.ceil(D.total / D.limit));
        $("#drvTotalText").textContent = `共 ${fmtNum(D.total)} 项`;
        if (H.renderPager) {
            H.renderPager($("#drvPages"), D.page, totalPages, "data-pg", "drvGoInp");
        }
    }

    // ============================================================ 多目录标签页（支持双栏独立标签组，最多 20 个）
    const TABS_KEY = "hub115_drv_tabs_v1";
    const MAX_TABS = 20;

    function curMainSlot() {
        return (window.HubDual && typeof window.HubDual.mainSlot === "function") ? window.HubDual.mainSlot() : "a";
    }

    function cloneSrc(src) {
        return {
            kind: src.kind || "115",
            driveId: Number(src.driveId || 0),
            p115Id: Number(src.p115Id || 0),
            p115Cid: String(src.p115Cid || "0"),
            mountId: Number(src.mountId || 0),
            mountKind: src.mountKind || "",
            mountPath: src.mountPath || "",
            mountReadOnly: !!src.mountReadOnly,
            corpus: src.corpus || "my_drive",
            sharedDriveId: src.sharedDriveId || "",
            folderId: src.folderId || "root",
            pageToken: src.pageToken || "",
            tokenStack: Array.isArray(src.tokenStack) ? src.tokenStack.slice() : [],
            nextPageToken: src.nextPageToken || "",
            gdSharedDrives: Array.isArray(src.gdSharedDrives) ? src.gdSharedDrives.slice() : [],
            gdSharedNext: src.gdSharedNext || "",
        };
    }

    function tabDisplayMeta(view) {
        const gd = view.src && view.src.kind === "gd";
        const px = view.src && view.src.kind === "p115";
        const mt = view.src && view.src.kind === "mount";
        const pathArr = Array.isArray(view.path) ? view.path : [];
        let leaf = "";
        if (pathArr.length) leaf = String(pathArr[pathArr.length - 1].name || "");
        const C = window.HubClouds;
        if (px) {
            const pa = C && C.getP115Account ? C.getP115Account(view.src.p115Id) : null;
            if (view.starMode) leaf = "星标文件";
            if (!leaf) leaf = (pa && pa.name) || "115";
            return { provTag: "115", isGd: false, isP115Ex: true, isMt: false, title: leaf, tooltip: `${pa ? pa.name : "115"} · ${leaf}` };
        }
        if (mt) {
            const mo = C && C.getMount ? C.getMount(view.src.mountId) : null;
            const mk = (mo && mo.kind) || view.src.mountKind || "local";
            const ptag = mk === "local" ? "本地" : mk.toUpperCase();
            if (!leaf) leaf = (mo && mo.name) || "挂载目录";
            return { provTag: ptag, isGd: false, isMt: true, mtKind: mk, title: leaf, tooltip: `${mo ? mo.name : ptag} · ${leaf}` };
        }
        if (!leaf) {
            if (gd) {
                const fid = (view.src && view.src.folderId) || "root";
                if (fid === "__shared_with_me__") leaf = "与我共享";
                else if (fid === "__starred__") leaf = "已加星标";
                else leaf = "我的云端硬盘";
            } else {
                leaf = view.starMode ? "星标文件" : (view.searchMode && view.searchQ ? `搜索:${view.searchQ}` : "全部文件");
            }
        }
        const drv = gd && C ? C.getDrive(view.src.driveId) : null;
        return {
            provTag: gd ? "GD" : "115",
            isGd: gd,
            title: leaf,
            tooltip: (gd ? (drv ? drv.name : "Google Drive") : "115 网盘") + " · " + leaf,
        };
    }

    function snapshotCurrentView() {
        const wrap = $("#drvTblWrap");
        return {
            src: cloneSrc(D.src),
            cid: D.cid,
            path: (D.path || []).map((n) => ({ cid: n.cid, name: n.name })),
            page: D.page,
            limit: D.limit,
            order: D.order,
            asc: D.asc,
            total: D.total,
            items: D.items.slice(),
            scope: D.scope,
            fromCache: D.fromCache,
            treeCached: D.treeCached,
            treeWarming: false,
            treeDirty: D.treeDirty,
            treeReconciling: false,
            treeOversized: D.treeOversized,
            sqliteIndex: D.sqliteIndex,
            cacheRev: D.cacheRev,
            starMode: !!D.starMode,
            starRev: Number(D.starRev || 0),
            starMeta: D.starMeta ? Object.assign({}, D.starMeta) : null,
            starSavedOrder: D.starSavedOrder ? Object.assign({}, D.starSavedOrder) : null,
            starServerFiltered: !!D.starServerFiltered,
            warmOrderDeferred: D.warmOrderDeferred ? Object.assign({}, D.warmOrderDeferred) : null,
            cachePolicy: D.cachePolicy,
            cacheExpiresAt: D.cacheExpiresAt,
            searchMode: D.searchMode,
            searchQ: D.searchQ,
            localFilter: D.localFilter,
            fileFilter: cloneFileFilter(D.fileFilter),
            filterBaseSnap: D.filterBaseSnap || null,
            filterMeta: D.filterMeta ? Object.assign({}, D.filterMeta) : null,
            filterLiveDirty: !!D.filterLiveDirty,
            selected: new Set(D.selected),
            focusFid: D.focusFid,
            lastAnchorFid: D.lastAnchorFid,
            scrollTop: wrap ? wrap.scrollTop : 0,
            fetchedAt: D.fetchedAt,
            expanded: new Set(D.expanded),
            expKids: new Map(D.expKids),
            expKey: D.expKey,
            flatMode: D.flatMode,
            viewMode: D.viewMode,
            gridSize: D.gridSize,
            win: window.HubScroll ? window.HubScroll.cloneWin(D.win) : null,
        };
    }

    function trimInactiveTabMemory() {
        let total = 0;
        for (const t of D.tabs) {
            if (t.id === D.activeTabId || t.id === D.dualTabId) continue;
            total += (t.view && Array.isArray(t.view.items)) ? t.view.items.length : 0;
        }
        if (total <= 120000) return;
        for (const t of D.tabs) {
            if (total <= 90000) break;
            if (t.id === D.activeTabId || t.id === D.dualTabId) continue;
            if (!t.view || !Array.isArray(t.view.items) || t.view.items.length <= 200) continue;
            // 仅裁剪 0-API local 标签，绝不裁剪 live 标签以免重复消耗 115 API
            if (t.view.win && t.view.win.origin === "local") {
                total -= (t.view.items.length - 200);
                t.view.items = t.view.items.slice(0, 200);
                t.view.win.nextOffset = 200;
                t.view.win.nextToken = t.view.src && t.view.src.kind === "gd" ? "mem:200" : "";
                t.view.win.hasMore = t.view.items.length < Number(t.view.total || 0);
            }
        }
    }

    function applyViewSnapshot(v) {
        abortMainAppend();
        D.src = cloneSrc(v.src || { kind: "115" });
        D.cid = String(v.cid || "0");
        D.path = Array.isArray(v.path) ? v.path.map((n) => ({ cid: n.cid, name: n.name })) : [];
        D.page = Math.max(1, Number(v.page || 1));
        const vLim = Math.floor(Number(v.limit || 0));
        if (Number.isFinite(vLim) && vLim >= 1 && vLim <= 200) D.limit = vLim;
        D.order = v.order || "file_name";
        D.asc = v.asc !== false;
        D.total = Number(v.total || 0);
        D.items = Array.isArray(v.items) ? v.items.slice() : [];
        D.scope = v.scope || null;
        D.fromCache = !!v.fromCache;
        D.treeCached = !!v.treeCached;
        D.treeWarming = false;
        D.treeDirty = !!v.treeDirty;
        D.treeReconciling = false;
        D.treeOversized = !!v.treeOversized;
        D.sqliteIndex = !!v.sqliteIndex;
        D.cacheRev = v.cacheRev || "";
        D.cachePolicy = v.cachePolicy || null;
        D.cacheExpiresAt = Number(v.cacheExpiresAt || 0);
        D.win = window.HubScroll ? window.HubScroll.cloneWin(v.win) : D.win;
        if (window.HubScroll && !v.win && D.items.length) {
            window.HubScroll.initWinFromFirst(D.win, D.src.kind, {
                items: D.items, count: D.total, total: D.total,
                tree_cached: D.treeCached, sqlite_index: D.sqliteIndex,
                tree_oversized: D.treeOversized, cache_rev: D.cacheRev,
                next_page_token: D.src.nextPageToken || "",
            }, effLimit(D));
        }
        invalidateItemIndex();
        D.starMode = !!v.starMode;
        D.starRev = Number(v.starRev || 0);
        D.starMeta = v.starMeta ? Object.assign({}, v.starMeta) : null;
        D.starSavedOrder = v.starSavedOrder ? Object.assign({}, v.starSavedOrder) : null;
        D.starServerFiltered = !!v.starServerFiltered;
        D.warmOrderDeferred = v.warmOrderDeferred ? Object.assign({}, v.warmOrderDeferred) : null;
        D.searchMode = !!v.searchMode;
        D.searchQ = v.searchQ || "";
        D.localFilter = v.localFilter || "";
        cancelFilterPollTimer();
        D.fileFilter = cloneFileFilter(v.fileFilter);
        D.filterBaseSnap = v.filterBaseSnap || null;
        D.filterMeta = v.filterMeta ? Object.assign({}, v.filterMeta) : null;
        D.filterLiveDirty = !!v.filterLiveDirty;
        cancelSearchAutoTimer();
        D.searchAutoTriggered = false;
        D.searchBaseSnap = null;
        D.mountServerFiltered = false;
        D.selected = new Set(v.selected || []);
        D.focusFid = v.focusFid || "";
        D.lastAnchorFid = v.lastAnchorFid || "";
        D.fetchedAt = Number(v.fetchedAt || 0);
        D.expSeq++;
        if (D.flatTimer) { clearTimeout(D.flatTimer); D.flatTimer = null; }
        D.flatBusy = false;
        D.expanded = v.expanded instanceof Set ? new Set(v.expanded) : new Set();
        D.expKids = v.expKids instanceof Map ? new Map(Array.from(v.expKids.entries()).filter(([, x]) => x && !x.loading)) : new Map();
        D.expKey = v.expKey || "";
        D.flatMode = !!v.flatMode && D.expanded.size > 0;
        if (window.HubViews) {
            if (v.viewMode) D.viewMode = window.HubViews.normMode(v.viewMode, true);
            if (v.gridSize) D.gridSize = window.HubViews.normSize(v.gridSize);
        }
        D.colItemCache.clear();
        D.colDirCache.clear();
        const sInp = $("#drvSearchInp");
        const sClr = $("#drvSearchClr");
        if (sInp) sInp.value = D.searchMode ? D.searchQ : D.localFilter;
        if (sClr) sClr.style.display = (sInp && sInp.value) ? "" : "none";
    }

    function persistTabs() {
        try {
            const payload = {
                active: D.activeTabId,
                dual: D.dualTabId || 0,
                tabs: D.tabs.map((t) => ({
                    id: t.id,
                    pane: t.pane === "b" ? "b" : "a",
                    src: {
                        kind: t.view.src.kind,
                        driveId: t.view.src.driveId,
                        p115Id: t.view.src.p115Id || 0,
                        p115Cid: t.view.src.p115Cid || "0",
                        mountId: t.view.src.mountId || 0,
                        mountKind: t.view.src.mountKind || "",
                        mountPath: t.view.src.mountPath || "",
                        corpus: t.view.src.corpus,
                        sharedDriveId: t.view.src.sharedDriveId,
                        folderId: t.view.src.folderId,
                    },
                    cid: t.view.cid,
                    starMode: !!t.view.starMode,
                    path: (t.view.path || []).slice(-6),
                    page: t.view.page,
                    limit: t.view.limit || D.limit,
                    order: t.view.order,
                    asc: t.view.asc,
                    viewMode: t.view.viewMode || D.viewMode,
                    gridSize: t.view.gridSize || D.gridSize,
                })),
            };
            localStorage.setItem(TABS_KEY, JSON.stringify(payload));
        } catch (_) {}
    }

    function ensureAtLeastOneTab() {
        if (!D.tabs.length) {
            const id = D.nextTabId++;
            D.tabs.push({ id, pane: curMainSlot(), view: snapshotCurrentView() });
            D.activeTabId = id;
        }
    }

    function syncActiveTabMeta() {
        ensureAtLeastOneTab();
        const tab = D.tabs.find((t) => t.id === D.activeTabId);
        if (tab) tab.view = snapshotCurrentView();
        persistTabs();
        renderTabs();
        try {
            document.dispatchEvent(new CustomEvent("hubdrive:view", {
                detail: {
                    tabId: D.activeTabId,
                    prov: curProvKey(),
                    cid: folderIdOfView(D),
                    pathLen: (D.path || []).length,
                },
            }));
        } catch (_) {}
    }

    function renderTabs() {
        const box = $("#drvTabs");
        if (!box) return;
        ensureAtLeastOneTab();
        const dualTag = (window.HubDual && typeof window.HubDual.dualBadge === "function") ? window.HubDual.dualBadge() : "";
        box.innerHTML = D.tabs.map((t) => {
            const view = t.id === D.activeTabId ? D : t.view;
            const meta = tabDisplayMeta(view);
            const active = t.id === D.activeTabId;
            const isDual = !!(dualTag && D.dualTabId && t.id === D.dualTabId && !active);
            const tabProvCls = meta.isGd ? "gd" : (meta.isP115Ex ? "p115-ex" : (meta.isMt ? `mt-${esc(meta.mtKind || "local")}` : ""));
            return `<div class="drv-tab ${active ? "on" : ""} ${isDual ? "dual" : ""}" data-tabid="${t.id}" title="${esc(meta.tooltip)}${isDual ? "（对侧栏）" : ""}" role="tab" aria-selected="${active ? "true" : "false"}">
                <span class="drv-tab-prov ${tabProvCls}">${esc(meta.provTag)}</span>
                <span class="drv-tab-lbl">${esc(meta.title)}</span>
                ${isDual ? `<span class="dp-tab-mark">${esc(dualTag)}</span>` : ""}
                <button class="drv-tab-x" type="button" data-tabclose="${t.id}" title="关闭标签 (Alt+W)">${ic("x")}</button>
            </div>`;
        }).join("");
        const addBtn = $("#drvTabAddBtn");
        if (addBtn) addBtn.disabled = D.tabs.length >= MAX_TABS;
        try {
            document.dispatchEvent(new CustomEvent("hubdrive:tabs", {
                detail: { count: D.tabs.length, activeTabId: D.activeTabId, dualTabId: D.dualTabId },
            }));
        } catch (_) {}
    }

    async function switchTab(tabId, opts) {
        opts = opts || {};
        const subWasActive = isAnySubPaneActive();
        if (subWasActive) closeRecycleIfOpen();
        const target = D.tabs.find((t) => t.id === Number(tabId));
        if (!target) return;
        if (target.id === D.activeTabId) {
            if (subWasActive) {
                highlightShortcut();
                syncMainViewChrome();
                updateHash();
            }
            return;
        }
        const prevActiveId = D.activeTabId;
        D.reqSeq++;
        if (D.abortCtrl) { try { D.abortCtrl.abort(); } catch (_) {} }
        stopExpTimer();
        if (D.warmTimer) { clearTimeout(D.warmTimer); D.warmTimer = null; }
        closeCtxMenu();
        closeMoreMenu();
        closeTabCtxMenu();
        if (!opts.keepInspector) closeInspector();

        if (D.src.kind === "115") {
            D.masterSnap = {
                cid: String(D.cid || "0"),
                page: Math.max(1, Number(D.page || 1)),
                path: Array.isArray(D.path) ? D.path.slice() : [],
            };
        }
        const cur = D.tabs.find((t) => t.id === D.activeTabId);
        if (cur) cur.view = snapshotCurrentView();
        trimInactiveTabMemory();
        const prevPane = cur ? (cur.pane === "b" ? "b" : "a") : curMainSlot();
        const nextPane = target.pane === "b" ? "b" : "a";
        const crossedPane = !!(window.HubDual && window.HubDual.isDual && window.HubDual.isDual() && nextPane !== prevPane);
        if ((target.id === D.dualTabId || crossedPane) && prevActiveId > 0) {
            D.dualTabId = prevActiveId;
        }
        D.activeTabId = target.id;
        applyViewSnapshot(target.view);

        if (isGD()) {
            const C = window.HubClouds;
            const drv = C ? C.getDrive(D.src.driveId) : null;
            if (drv) {
                renderGdRailHeader(drv);
                if (!D.src.gdSharedDrives.length) loadGdRoots(D.src.driveId, { refresh: false }).catch(() => {});
                else renderGdSharedList();
            } else {
                D.src.kind = "115";
                D.src.driveId = 0;
            }
        }
        syncSourceChrome();
        updateHash();
        renderAll();
        persistTabs();

        const wrap = $("#drvTblWrap");
        if (wrap) {
            wrap.scrollTop = Number(target.view.scrollTop || 0);
            if (D.vlist) D.vlist.refresh();
            requestAnimationFrame(syncMainFloatNav);
        }

        // 超过 30 秒或尚未拉取数据时，静默校验最新目录（优先命中服务端缓存，几乎 0 API）
        if (!D.items.length || !D.fetchedAt || (Date.now() - D.fetchedAt) > 30000) {
            fetchPage({ silent: !!opts.silent, keepSel: !!opts.keepSel });
        } else {
            if (isMainScroll() && D.win.origin === "local" && D.win.hasMore) startMainLocalFill();
            if (D.expanded.size > 0 && Array.from(D.expanded).some((id) => !D.expKids.has(id))) {
                syncExpandAfterFetch(false);
            }
        }
    }

    async function openNewTab(targetSpec, opts) {
        opts = opts || {};
        closeRecycleIfOpen();
        ensureAtLeastOneTab();
        if (D.tabs.length >= MAX_TABS) {
            toast(`最多同时打开 ${MAX_TABS} 个目录标签页`, "info");
            return;
        }
        if (D.src.kind === "115") {
            D.masterSnap = {
                cid: String(D.cid || "0"),
                page: Math.max(1, Number(D.page || 1)),
                path: Array.isArray(D.path) ? D.path.slice() : [],
            };
        }
        const cur = D.tabs.find((t) => t.id === D.activeTabId);
        if (cur) cur.view = snapshotCurrentView();
        trimInactiveTabMemory();

        const base = snapshotCurrentView();
        base.items = [];
        base.total = 0;
        base.selected = new Set();
        base.focusFid = "";
        base.lastAnchorFid = "";
        base.scrollTop = 0;
        base.fetchedAt = 0;
        base.searchMode = false;
        base.searchQ = "";
        base.localFilter = "";
        base.expanded = new Set();
        base.expKids = new Map();
        base.expKey = "";
        base.flatMode = false;
        base.starMode = false;
        base.starMeta = null;
        if (base.starSavedOrder) {
            base.order = base.starSavedOrder.order || "file_name";
            base.asc = base.starSavedOrder.asc !== false;
        } else if (base.order === "star_time") {
            base.order = "file_name";
            base.asc = true;
        }
        base.starSavedOrder = null;
        base.starServerFiltered = false;
        base.warmOrderDeferred = null;

        if (targetSpec) {
            if (targetSpec.kind === "p115") {
                base.src = cloneSrc({
                    kind: "p115",
                    p115Id: targetSpec.p115Id,
                    p115Cid: String(targetSpec.p115Cid || "0"),
                });
                base.cid = String(targetSpec.p115Cid || "0");
                base.page = 1;
                base.path = targetSpec.path || (targetSpec.name ? [{ cid: base.cid, name: targetSpec.name }] : []);
            } else if (targetSpec.kind === "mount") {
                base.src = cloneSrc({
                    kind: "mount",
                    mountId: targetSpec.mountId,
                    mountKind: targetSpec.mountKind || "",
                    mountPath: targetSpec.mountPath || "",
                    mountReadOnly: !!targetSpec.mountReadOnly,
                });
                base.path = targetSpec.path || (targetSpec.name ? [{ cid: targetSpec.mountPath || "", name: targetSpec.name }] : []);
            } else if (targetSpec.kind === "gd") {
                base.src = cloneSrc({
                    kind: "gd",
                    driveId: targetSpec.driveId,
                    corpus: targetSpec.corpus || "folder",
                    sharedDriveId: targetSpec.sharedDriveId || "",
                    folderId: targetSpec.folderId || "root",
                    gdSharedDrives: D.src.driveId === targetSpec.driveId ? D.src.gdSharedDrives : [],
                    gdSharedNext: D.src.driveId === targetSpec.driveId ? D.src.gdSharedNext : "",
                });
                base.path = targetSpec.path || (targetSpec.name ? [{ cid: targetSpec.folderId, name: targetSpec.name }] : []);
            } else if (targetSpec.kind === "115") {
                base.src = cloneSrc({ kind: "115" });
                base.cid = String(targetSpec.cid || "0");
                base.page = 1;
                base.path = targetSpec.path || (targetSpec.name ? [{ cid: base.cid, name: targetSpec.name }] : []);
            }
        }
        const id = D.nextTabId++;
        const pane = (opts && (opts.pane === "a" || opts.pane === "b")) ? opts.pane : curMainSlot();
        D.tabs.push({ id, pane, view: base });
        D.activeTabId = id;
        applyViewSnapshot(base);
        if (isGD()) {
            const C = window.HubClouds;
            const drv = C ? C.getDrive(D.src.driveId) : null;
            if (drv) {
                renderGdRailHeader(drv);
                if (!D.src.gdSharedDrives.length) loadGdRoots(D.src.driveId, { refresh: false }).catch(() => {});
                else renderGdSharedList();
            }
        }
        syncSourceChrome();
        persistTabs();
        await fetchPage();
    }

    function closeTab(tabId) {
        const idx = D.tabs.findIndex((t) => t.id === Number(tabId));
        if (idx < 0) return;
        const dualOn = !!(window.HubDual && window.HubDual.isDual && window.HubDual.isDual());
        const closing = D.tabs[idx];
        const myPane = closing.pane === "b" ? "b" : "a";
        if (dualOn) {
            const samePaneSibs = D.tabs.filter((t) => t.id !== closing.id && (t.pane === "b" ? "b" : "a") === myPane);
            if (!samePaneSibs.length) {
                // 该栏只剩最后一个标签：若另一栏还有标签，直接关闭本标签并自动退回单栏模式
                const otherTabs = D.tabs.filter((t) => t.id !== closing.id);
                if (!otherTabs.length) {
                    enterDir(isGD() ? "root" : "0");
                    return;
                }
                const wasActive = closing.id === D.activeTabId;
                D.tabs.splice(idx, 1);
                if (wasActive) {
                    const nextTab = D.tabs.find((t) => t.id === D.dualTabId) || D.tabs[0];
                    D.dualTabId = 0;
                    D.activeTabId = -1;
                    switchTab(nextTab.id);
                } else {
                    D.dualTabId = 0;
                    persistTabs();
                    renderTabs();
                }
                if (window.HubDual && typeof window.HubDual.setLayout === "function") {
                    window.HubDual.setLayout("single");
                }
                return;
            }
            if (closing.id === D.activeTabId) {
                D.tabs.splice(idx, 1);
                D.activeTabId = -1;
                switchTab(samePaneSibs[samePaneSibs.length - 1].id);
                return;
            }
        }
        if (D.tabs.length <= 1) {
            // 最后一个标签页关闭时回到当前盘根目录
            enterDir(isGD() ? "root" : "0");
            return;
        }
        const wasActive = closing.id === D.activeTabId;
        D.tabs.splice(idx, 1);
        if (wasActive) {
            const nextTab = D.tabs[Math.min(idx, D.tabs.length - 1)];
            D.activeTabId = -1;
            switchTab(nextTab.id);
        } else {
            persistTabs();
            renderTabs();
        }
    }

    function closeOtherTabs(keepId) {
        const target = D.tabs.find((t) => t.id === Number(keepId));
        if (!target) return;
        const dualPref = !!(window.HubDual && ((window.HubDual.isDualPref && window.HubDual.isDualPref()) || (window.HubDual.isDual && window.HubDual.isDual())));
        const myPane = target.pane === "b" ? "b" : "a";
        const kept = dualPref
            ? D.tabs.filter((t) => t.id === target.id || (t.pane === "b" ? "b" : "a") !== myPane)
            : [target];
        const stillHasActive = kept.some((t) => t.id === D.activeTabId);
        D.tabs = kept;
        if (!stillHasActive) {
            D.activeTabId = -1;
            switchTab(target.id);
        } else {
            persistTabs();
            renderTabs();
        }
    }

    function newTabSpecFor(it) {
        if (!it) return null;
        const pathNodes = pathNodesOf(it);
        if (isP115()) {
            return { kind: "p115", p115Id: D.src.p115Id, p115Cid: it.id, name: it.name, path: pathNodes };
        }
        if (isMount()) {
            return { kind: "mount", mountId: D.src.mountId, mountKind: D.src.mountKind, mountPath: it.id, mountReadOnly: isMountRO(), name: it.name, path: pathNodes };
        }
        if (isGD()) {
            return { kind: "gd", driveId: D.src.driveId, corpus: D.src.corpus === "shared_drive" ? "shared_drive" : "folder", sharedDriveId: D.src.sharedDriveId, folderId: it.id, name: it.name, path: pathNodes };
        }
        return { kind: "115", cid: it.id, name: it.name, path: pathNodes };
    }

    function restoreTabsFromStorage(skipPrune) {
        try {
            const raw = localStorage.getItem(TABS_KEY);
            if (!raw) return false;
            const parsed = JSON.parse(raw);
            if (!parsed || !Array.isArray(parsed.tabs) || !parsed.tabs.length) return false;
            const C = window.HubClouds;
            const doPrune = !skipPrune && (!C || !C.isLoaded || C.isLoaded());
            const valid = [];
            for (const t of parsed.tabs.slice(0, MAX_TABS)) {
                const s = t.src || { kind: "115" };
                if (doPrune) {
                    if (s.kind === "gd" && C && !C.getDrive(Number(s.driveId || 0))) continue;
                    if (s.kind === "p115" && C && C.getP115Account && !C.getP115Account(Number(s.p115Id || 0))) continue;
                    if (s.kind === "mount" && C && C.getMount && !C.getMount(Number(s.mountId || 0))) continue;
                }
                const v = snapshotCurrentView();
                v.src = cloneSrc(s);
                v.cid = String(t.cid || "0");
                v.starMode = !!t.starMode && (s.kind === "115" || s.kind === "p115");
                v.path = Array.isArray(t.path) ? t.path : [];
                v.page = Math.max(1, Number(t.page || 1));
                const tLim = Math.floor(Number(t.limit || 0));
                if (Number.isFinite(tLim) && tLim >= 1 && tLim <= 200) v.limit = tLim;
                v.order = t.order || "file_name";
                v.asc = t.asc !== false;
                if (window.HubViews) {
                    if (t.viewMode) v.viewMode = window.HubViews.normMode(t.viewMode, true);
                    if (t.gridSize) v.gridSize = window.HubViews.normSize(t.gridSize);
                }
                v.items = [];
                v.fetchedAt = 0;
                const tid = D.nextTabId++;
                valid.push({ id: tid, origId: t.id, pane: t.pane === "b" ? "b" : "a", view: v });
            }
            if (!valid.length) return false;
            D.tabs = valid.map(({ id, pane, view }) => ({ id, pane, view }));
            const act = valid.find((x) => x.origId === parsed.active) || valid[0];
            D.activeTabId = act.id;
            const dualMatch = parsed.dual ? valid.find((x) => x.origId === parsed.dual && x.id !== act.id) : null;
            D.dualTabId = dualMatch ? dualMatch.id : 0;
            applyViewSnapshot(act.view);
            return true;
        } catch (_) {
            return false;
        }
    }

    function pruneMissingSourceTabs() {
        const C = window.HubClouds;
        if (!C) return;
        const okGd = !C.isLoaded || C.isLoaded("gd");
        const okP115 = !C.isLoaded || C.isLoaded("p115");
        const okMount = !C.isLoaded || C.isLoaded("mount");
        const keep = [];
        let removedActive = false;
        for (const t of D.tabs) {
            const s = (t.view && t.view.src) || { kind: "115" };
            let missing = false;
            if (s.kind === "gd" && okGd && !C.getDrive(Number(s.driveId || 0))) missing = true;
            else if (s.kind === "p115" && okP115 && C.getP115Account && !C.getP115Account(Number(s.p115Id || 0))) missing = true;
            else if (s.kind === "mount" && okMount && C.getMount && !C.getMount(Number(s.mountId || 0))) missing = true;
            if (missing) {
                if (t.id === D.activeTabId) removedActive = true;
                continue;
            }
            keep.push(t);
        }
        if (keep.length === D.tabs.length) return;
        D.tabs = keep;
        if (!D.tabs.length) {
            ensureAtLeastOneTab();
            switchSource({ kind: "115" });
        } else if (removedActive) {
            D.activeTabId = -1;
            switchTab(D.tabs[0].id);
        } else {
            persistTabs();
            renderTabs();
        }
    }

    function closeTabCtxMenu() {
        const m = $("#drvTabCtxMenu");
        if (m) m.classList.remove("show");
    }

    function openTabCtxMenu(tabId, x, y) {
        const m = $("#drvTabCtxMenu");
        if (!m) return;
        closeCtxMenu();
        closeMoreMenu();
        const dualOn = !!(window.HubDual && window.HubDual.isDual && window.HubDual.isDual());
        const tab = D.tabs.find((t) => t.id === Number(tabId));
        const myPane = tab && tab.pane === "b" ? "b" : "a";
        const paneSibCnt = dualOn ? D.tabs.filter((t) => (t.pane === "b" ? "b" : "a") === myPane).length : D.tabs.length;
        m.dataset.tabid = String(tabId);
        m.innerHTML = dualOn
            ? `
            <button type="button" data-tabact="move_other_pane" ${paneSibCnt <= 1 && Number(tabId) === D.activeTabId ? "disabled" : ""}>${ic("swap")}<span class="ctx-lbl">移动到对侧面板</span></button>
            <button type="button" data-tabact="dup_other_pane" ${D.tabs.length >= MAX_TABS ? "disabled" : ""}>${ic("pane_v")}<span class="ctx-lbl">在对侧面板复制打开</span></button>
            <button type="button" data-tabact="dup" ${D.tabs.length >= MAX_TABS ? "disabled" : ""}>${ic("copy")}<span class="ctx-lbl">复制标签页</span></button>
            <button type="button" data-tabact="close_other" ${paneSibCnt <= 1 ? "disabled" : ""}>${ic("x")}<span class="ctx-lbl">关闭本栏其他标签</span></button>
            <button type="button" data-tabact="close" class="danger">${ic("trash")}<span class="ctx-lbl">关闭此标签</span><kbd>Alt+W</kbd></button>`
            : `
            <button type="button" data-tabact="show_dual">${ic("pane_v")}<span class="ctx-lbl">在对侧栏显示</span></button>
            <button type="button" data-tabact="dup" ${D.tabs.length >= MAX_TABS ? "disabled" : ""}>${ic("copy")}<span class="ctx-lbl">复制标签页</span></button>
            <button type="button" data-tabact="close_other" ${D.tabs.length <= 1 ? "disabled" : ""}>${ic("x")}<span class="ctx-lbl">关闭其他标签</span></button>
            <button type="button" data-tabact="close" class="danger">${ic("trash")}<span class="ctx-lbl">关闭此标签</span><kbd>Alt+W</kbd></button>`;
        m.classList.add("show");
        const mw = m.offsetWidth || 180, mh = m.offsetHeight || 120;
        m.style.left = Math.min(window.innerWidth - mw - 10, Math.max(8, x)) + "px";
        m.style.top = Math.min(window.innerHeight - mh - 10, Math.max(8, y)) + "px";
    }

    // ============================================================ 跨云快捷入口（SQLite drive_pins）
    async function loadPins() {
        try {
            const d = await api("/api/drive/pins");
            D.pins = d.pins || [];
            renderPins();
        } catch (_) {}
    }

    function isFolderPinned(folderId) {
        const prov = curProvKey();
        return D.pins.some((p) => p.provider === prov && String(p.folder_id) === String(folderId));
    }

    function renderPins() {
        const wrap = $("#drvPinsWrap");
        const list = $("#drvPinList");
        const cnt = $("#drvPinCnt");
        if (!wrap || !list) return;
        if (!D.pins.length) {
            wrap.style.display = "none";
            return;
        }
        wrap.style.display = "";
        if (cnt) cnt.textContent = String(D.pins.length);
        list.innerHTML = D.pins.map((p) => {
            const pv = String(p.provider || "");
            const gd = pv.startsWith("gd:");
            const px = pv.startsWith("p115:");
            const mk = ["local:", "smb:", "sftp:"].find((k) => pv.startsWith(k)) || "";
            const tagCls = gd ? "gd" : (px ? "p115-ex" : (mk ? "mt-" + mk.slice(0, -1) : ""));
            const tagTxt = gd ? "GD" : (px ? "115" : (mk === "local:" ? "本地" : (mk ? mk.slice(0, -1).toUpperCase() : "115")));
            return `<div class="drv-pin-item" data-pinid="${p.id}" title="${esc(p.name)}">
                <span class="pin-tag ${tagCls}">${tagTxt}</span>
                <span class="pin-nm">${esc(p.name)}</span>
                <button class="drv-pin-del" type="button" data-pindel="${p.id}" title="移除快捷入口">${ic("x")}</button>
            </div>`;
        }).join("");
    }

    async function togglePinFolder(it) {
        if (!it || !it.is_dir) return;
        const prov = curProvKey();
        const pinned = isFolderPinned(it.id);
        try {
            if (pinned) {
                const r = await api("/api/drive/pins", { body: { action: "remove", provider: prov, folder_id: it.id } });
                D.pins = r.pins || [];
                toast(`已移除快捷入口「${it.name}」`, "info");
            } else {
                const pathNodes = pathNodesOf(it);
                const r = await api("/api/drive/pins", {
                    body: {
                        action: "add",
                        provider: prov,
                        drive_id: isGD() ? D.src.driveId : 0,
                        corpus: isGD() ? (D.src.corpus || "folder") : "",
                        shared_drive_id: isGD() ? (D.src.sharedDriveId || "") : "",
                        folder_id: it.id,
                        name: it.name,
                        path: pathNodes,
                    },
                });
                D.pins = r.pins || [];
                toast(`已将「${it.name}」设为快捷入口`, "ok");
            }
            renderPins();
            renderActionState();
        } catch (e) { toast(e.message, "err"); }
    }

    async function jumpToPin(pin) {
        if (!pin) return;
        $("#drvShell").classList.remove("rail-open");
        if (String(pin.provider || "").startsWith("gd:")) {
            const did = Number(pin.drive_id || String(pin.provider).slice(3) || 0);
            await switchSource({
                kind: "gd",
                driveId: did,
                corpus: pin.corpus || "folder",
                sharedDriveId: pin.shared_drive_id || "",
                folderId: pin.folder_id,
            });
            return;
        }
        const pinProv = String(pin.provider || "");
        if (pinProv.includes(":")) {
            const [mk, midS] = pinProv.split(":", 2);
            if (mk === "p115" && /^\d+$/.test(midS)) {
                await switchSource({ kind: "p115", p115Id: Number(midS), p115Cid: String(pin.folder_id || "0") });
                return;
            }
            if (["local", "smb", "sftp"].includes(mk) && /^\d+$/.test(midS)) {
                await switchSource({ kind: "mount", mountId: Number(midS), mountPath: String(pin.folder_id || "") });
                return;
            }
        }
        if (isGD() || isP115() || isMount()) {
            D.cid = String(pin.folder_id || "0");
            D.page = 1;
            await switchSource({ kind: "115" });
        } else {
            enterDir(String(pin.folder_id || "0"));
        }
    }

    // ============================================================ 统一动作注册表（顶栏 / 右键菜单 / 更多 / 快捷键单一真相源）
    function effectiveItems() {
        if (D.selected.size > 0) return selectedEffectiveItems();
        if (D.focusFid) {
            const one = findItem(D.focusFid);
            return one ? [one] : [];
        }
        return [];
    }

    function buildActionCtx() {
        const items = effectiveItems();
        const files = items.filter((it) => !it.is_dir);
        const dirs = items.filter((it) => it.is_dir);
        const videos = files.filter((it) => isMediaProbeable(it));
        const cs = curShortcuts();
        const openReady = !!(cs && cs.profile && cs.profile.open_ready);
        const mi = window.HubMedia;
        const miSt = mi ? mi.getStatus() : null;
        const miReady = !!(mi && mi.isAvailable());
        const basketLen = mi ? mi.getBasket().length : 0;
        return {
            prov: isGD() ? "gd" : (isP115() ? "p115" : (isMount() ? (isMountRO() ? "mount_ro" : "mount") : "115")),
            items,
            n: items.length,
            files,
            dirs,
            videos,
            anyLocked: items.some((it) => it.locked),
            searchMode: D.searchMode,
            virtualList: isVirtualList(D),
            cooldown: D.cooldownUntil > Date.now(),
            openReady,
            miReady,
            miHint: miSt && !miSt.available ? (miSt.hint || "系统尚未安装官方 mediainfo CLI") : "",
            basketLen,
            canPaste: isAny115() && !isVirtualList(D) && !!(D.clip && D.clip.prov === curProvKey() && D.clip.fids.length),
        };
    }

    function sameParentAll(items) {
        if (!items.length) return false;
        const p0 = parentCidOf(items[0]);
        return items.every((it) => parentCidOf(it) === p0);
    }

    async function downloadItem(it) {
        if (!it || it.is_dir) return;
        if (isP115()) {
            toast(`正在获取 115 下载链接「${it.name}」…`, "info");
            try {
                const r = await api(`/api/p115/${D.src.p115Id}/download-link`, { body: { fid: it.id } });
                triggerBrowserDownload(r.url, r.name || it.name);
            } catch (e) { toast(e.message, "err"); }
            return;
        }
        if (isMount()) {
            toast(`正在准备下载「${it.name}」…`, "info");
            try {
                const r = await api(`/api/mounts/${D.src.mountId}/download-link`, { body: { path: it.id } });
                triggerBrowserDownload(r.url, r.name || it.name);
            } catch (e) { toast(e.message, "err"); }
            return;
        }
        if (isGD()) {
            if (it.is_native_doc) { toast("Google 在线文档无法直接下载二进制文件", "info"); return; }
            toast(`正在准备下载「${it.name}」…`, "info");
            try {
                const r = await api("/api/gd/download-link", { body: { drive_id: D.src.driveId, file_id: it.id } });
                triggerBrowserDownload(r.url, r.name || it.name);
            } catch (e) { toast(e.message, "err"); }
            return;
        }
        toast(`正在获取 115 下载链接「${it.name}」…`, "info");
        try {
            const r = await api("/api/drive/download-link", { body: { fid: it.id } });
            triggerBrowserDownload(r.url, r.name || it.name);
        } catch (e) { toast(e.message, "err"); }
    }

    function triggerBrowserDownload(url, filename) {
        const a = document.createElement("a");
        a.href = url;
        if (filename) a.setAttribute("download", filename);
        a.style.display = "none";
        document.body.appendChild(a);
        a.click();
        setTimeout(() => { try { document.body.removeChild(a); } catch (_) {} }, 1000);
    }

    function probeMediaInfo(it) {
        if (!it || !isMediaProbeable(it)) {
            toast("请选择单个视频或音频文件查看 MediaInfo", "info");
            return;
        }
        if (!window.HubMedia) return;
        window.HubMedia.openProbe(mediaRefOf(it));
    }

    function handleCompareAction(ctx) {
        if (!window.HubMedia) return;
        if (ctx.videos.length === 2) {
            window.HubMedia.openCompare(ctx.videos.map((v) => mediaRefOf(v)));
            return;
        }
        if (ctx.videos.length === 1) {
            const ref = mediaRefOf(ctx.videos[0]);
            const added = window.HubMedia.toggleBasket(ref);
            if (added && window.HubMedia.getBasket().length === 2) {
                window.HubMedia.openCompare();
            }
            return;
        }
        if (window.HubMedia.getBasket().length === 2) {
            window.HubMedia.openCompare();
            return;
        }
        toast("请选中 1 个视频加入对比篮，或勾选 2 个视频直接发起洗版对比", "info");
    }

    async function exportSha1List(items) {
        const files = (items || []).filter((it) => !it.is_dir && it.sha1);
        if (!files.length) {
            toast("所选项目中没有包含 SHA-1 的文件", "info");
            return;
        }
        const lines = files.map((f) => `${String(f.sha1).toUpperCase()}  ${Number(f.size || 0)}  ${f.name}`).join("\n");
        if (files.length <= 5) {
            const ok = await copyText(lines);
            toast(ok ? `已复制 ${files.length} 条 SHA-1 清单到剪贴板` : "复制失败", ok ? "ok" : "err");
            return;
        }
        const blob = new Blob([lines + "\n"], { type: "text/plain;charset=utf-8" });
        const u = URL.createObjectURL(blob);
        triggerBrowserDownload(u, `hub115_sha1_${files.length}.txt`);
        setTimeout(() => URL.revokeObjectURL(u), 3000);
        toast(`已导出 ${files.length} 条 SHA-1 清单`, "ok");
    }

    function copyToClip(op, items) {
        if (isGD() || isMount()) {
            if (isMount()) toast("挂载存储暂不支持剪贴板，请使用「移动」操作", "info");
            return;
        }
        const cs = curShortcuts();
        if (op === "copy" && !(cs && cs.profile && cs.profile.open_ready)) {
            toast("复制功能依赖 115 OpenAPI 授权，请先刷新账号信息", "info");
            return;
        }
        const list = (items || []).filter((it) => !it.locked);
        if (!list.length) { toast("没有可操作的未锁定项", "info"); return; }
        D.clip = {
            op,
            prov: curProvKey(),
            fids: list.map((it) => it.id),
            pids: list.map((it) => parentCidOf(it)),
            from_cid: fromCidOf(list.map((it) => it.id)),
            names: list.map((it) => it.name),
        };
        toast(op === "cut" ? `已剪切 ${list.length} 项，前往目标目录按 Ctrl+V 移动` : `已复制 ${list.length} 项，前往目标目录按 Ctrl+V 粘贴`, "ok");
        renderActionState();
    }

    async function pasteFromClip() {
        if (!D.clip || isGD() || isMount() || isVirtualList(D)) return;
        const cl = D.clip;
        if (cl.prov !== curProvKey()) { toast("剪贴板仅支持同一账号内粘贴", "info"); return; }
        if (!cl.fids.length) return;
        const base = p115Base();
        const pk = curProvKey();
        if (cl.op === "cut") {
            const allSame = Array.isArray(cl.pids) && cl.pids.length ? cl.pids.every((p) => p === String(D.cid)) : cl.from_cid === D.cid;
            if (allSame) { toast("目标目录与原目录相同", "info"); return; }
            try {
                if (!isP115() && !(D.scope && D.scope.controlled)) {
                    const pv = await api("/api/drive/preview", { body: { op: "move", fids: cl.fids, from_cid: cl.from_cid, dst_cid: D.cid } });
                    if (pv.blocked && pv.blocked.length) { toast(pv.blocked[0].reason || "包含受保护目录", "err"); return; }
                    if (Number((pv.local && pv.local.strm) || 0) > 0 || pv.need_typed) {
                        openMoveOutConfirm(cl.fids, D.cid, pv, cl.from_cid);
                        return;
                    }
                }
                const r = await api(`${base}/move`, { body: { fids: cl.fids, from_cid: cl.from_cid, dst_cid: D.cid } });
                dropPermSnap(pk, D.cid);
                dropPermSnap(pk, cl.from_cid);
                if (Array.isArray(cl.pids)) cl.pids.forEach((p) => { dropPermSnap(pk, p); D.dirSizes.delete(dirSizeKey(p)); D.expKids.delete(String(p)); });
                D.expKids.delete(String(D.cid));
                D.expKids.delete(String(cl.from_cid));
                D.dirSizes.delete(dirSizeKey(D.cid));
                D.clip = null;
                dropLiveCaches();
                if (r.local && r.local.state === "queued" && r.op_id) pollLocalOp(r.op_id);
                else toast(`已移动 ${((r.cloud && r.cloud.done) || []).length} 项到当前目录`, "ok");
                fetchPage();
            } catch (e) { toast(e.message, "err"); }
            return;
        }
        try {
            const r = await api(`${base}/copy`, { body: { fids: cl.fids, from_cid: cl.from_cid, dst_cid: D.cid } });
            const skipN = (r.cloud && r.cloud.skipped_conflicts && r.cloud.skipped_conflicts.length) || 0;
            const doneN = (r.cloud && r.cloud.done && r.cloud.done.length) || 0;
            if (skipN > 0) toast(`已跳过 ${skipN} 个同名冲突项`, "info");
            if (r.local && r.local.state === "queued" && r.op_id) pollLocalOp(r.op_id);
            else if (doneN > 0) toast(r.async_hint ? `云端复制已受理（${doneN} 项），稍后自动同步` : `已复制 ${doneN} 项到当前目录`, "ok");
            dropPermSnap(pk, D.cid);
            D.expKids.delete(String(D.cid));
            dropLiveCaches();
            fetchPage({ silent: true });
        } catch (e) { toast(e.message, "err"); }
    }

    // ============================================================ 浏览器直传队列（115 秒传优先 + 挂载存储流式直传）
    const UP = { items: [], seq: 0, running: false };

    function renderUploadPop() {
        const box = $("#drvUploadPop");
        if (!box) return;
        if (!UP.items.length) { box.style.display = "none"; return; }
        const activeN = UP.items.filter((x) => x.state === "queued" || x.state === "uploading" || x.state === "processing").length;
        const hTxt = activeN > 0 ? `正在上传 (${activeN} 项)` : `上传完成 (${UP.items.length} 项)`;
        box.style.display = "block";
        box.innerHTML = `<div class="drv-up-h">
            <span>${esc(hTxt)}</span>
            <div style="display:flex;gap:6px">
                <button class="btn btn-ghost btn-xs" type="button" id="drvUpClearBtn">清空</button>
            </div>
        </div>
        <div class="drv-up-list">${UP.items.slice(-20).reverse().map((x) => {
            let pct = x.size > 0 ? Math.min(100, Math.round((x.loaded / x.size) * 100)) : 0;
            if (x.state === "processing") pct = x.size > 0 ? Math.min(100, Math.round((Number(x.srvDone || 0) / x.size) * 100)) : 0;
            const stCls = x.state === "ok" ? "ok" : (x.state === "err" ? "err" : "");
            let stTxt;
            if (x.state === "ok") stTxt = x.via === "rapid" ? "秒传完成" : (x.skipped ? "已跳过" : "已完成");
            else if (x.state === "err") stTxt = x.err || "失败";
            else if (x.state === "queued") stTxt = "排队中";
            else if (x.state === "processing") stTxt = `${x.phase || "服务端处理中…"}${x.srvState === "uploading" ? ` ${pct}%` : ""}`;
            else stTxt = `${pct}%`;
            const canCancel = x.state === "uploading" || x.state === "queued" || x.state === "processing";
            return `<div class="drv-up-item">
                <div class="drv-up-top">
                    <span class="drv-up-nm" title="${esc(x.name)}">${esc(x.name)}</span>
                    <span class="drv-up-st ${stCls}">${esc(stTxt)}</span>
                    ${canCancel ? `<button class="icon-btn x" type="button" data-upcancel="${x.id}" title="取消" style="width:20px;height:20px">${ic("x")}</button>` : ""}
                </div>
                <div class="drv-up-bar"><i class="${stCls}" style="width:${x.state === "ok" ? 100 : pct}%"></i></div>
            </div>`;
        }).join("")}</div>`;
        const cb = $("#drvUpClearBtn");
        if (cb) cb.onclick = () => {
            UP.items = UP.items.filter((x) => x.state === "uploading" || x.state === "queued" || x.state === "processing");
            renderUploadPop();
        };
        box.onclick = (ev) => {
            const btn = ev.target.closest("button[data-upcancel]");
            if (!btn) return;
            const id = Number(btn.dataset.upcancel);
            const it = UP.items.find((x) => x.id === id);
            if (!it) return;
            if (it.state === "processing" && it.taskId) {
                // 字节已传完、服务端后台秒传/OSS 处理中：通知服务端取消
                api(`/api/drive/upload/tasks/${encodeURIComponent(it.taskId)}/cancel`, { body: {} })
                    .then(() => { it.phase = "正在取消…"; renderUploadPop(); })
                    .catch((e) => toast(e.message, "err"));
                return;
            }
            it.state = "err";
            it.err = "已取消";
            if (it.xhr) { try { it.xhr.abort(); } catch (_) {} }
            renderUploadPop();
        };
    }

    function afterUploadRefresh(tg) {
        markColumnsStale();
        if (tg.kind === "mount" && isMount() && Number(D.src.mountId) === Number(tg.mountId) && String(D.src.mountPath || "") === String(tg.path || "")) {
            fetchPage({ silent: true });
        } else if (tg.kind === "115" && !isGD() && !isMount() && String(D.cid) === String(tg.cid)) {
            dropPermSnap("115", tg.cid);
            fetchPage({ silent: true });
        }
    }

    function pollUploadTask(it) {
        if (!it.taskId || it.state !== "processing") return;
        api(`/api/drive/upload/tasks/${encodeURIComponent(it.taskId)}`)
            .then((d) => {
                const t = d.task || {};
                it.pollErr = 0;
                it.srvState = t.state || "";
                it.phase = t.phase || it.phase || "";
                it.srvDone = Number(t.bytes_done || 0);
                if (t.state === "done" || t.state === "skipped") {
                    it.state = "ok";
                    it.via = t.via || "";
                    it.skipped = t.state === "skipped";
                    it.loaded = it.size;
                    afterUploadRefresh(it.target);
                } else if (t.state === "failed" || t.state === "cancelled") {
                    it.state = "err";
                    it.err = t.state === "cancelled" ? "已取消" : (t.error || "失败");
                }
                renderUploadPop();
                if (it.state === "processing") setTimeout(() => pollUploadTask(it), 1500);
            })
            .catch((e) => {
                it.pollErr = Number(it.pollErr || 0) + 1;
                if (it.pollErr > 5) {
                    it.state = "err";
                    it.err = e.message || "查询上传进度失败";
                    renderUploadPop();
                } else {
                    setTimeout(() => pollUploadTask(it), 3000);
                }
            });
    }

    function openUploadPicker() {
        if (isGD() || isP115() || isMountRO()) {
            toast(isP115() ? "该 115 账号暂不支持网页直传" : "当前存储为只读模式，不可上传", "info");
            return;
        }
        let inp = $("#drvUploadInput");
        if (!inp) {
            inp = document.createElement("input");
            inp.type = "file";
            inp.id = "drvUploadInput";
            inp.multiple = true;
            inp.style.display = "none";
            document.body.appendChild(inp);
            inp.addEventListener("change", () => {
                if (inp.files && inp.files.length) enqueueUploads(inp.files);
                inp.value = "";
            });
        }
        inp.click();
    }

    function enqueueUploads(fileList) {
        if (isGD() || isMountRO()) {
            toast("当前存储为只读模式，不可上传", "info");
            return;
        }
        const target = isMount()
            ? { kind: "mount", mountId: D.src.mountId, path: D.src.mountPath || "" }
            : { kind: "115", cid: D.cid || "0" };
        const files = Array.from(fileList || []).filter((f) => f && f.name);
        if (!files.length) return;
        for (const f of files) {
            UP.items.push({ id: ++UP.seq, file: f, name: f.name, size: Number(f.size || 0), loaded: 0, state: "queued", via: "", skipped: false, err: "", xhr: null, target });
        }
        renderUploadPop();
        pumpUploads();
    }

    function pumpUploads() {
        if (UP.running) return;
        const next = UP.items.find((x) => x.state === "queued");
        if (!next) return;
        UP.running = true;
        next.state = "uploading";
        renderUploadPop();

        const tg = next.target;
        const url = tg.kind === "mount"
            ? `/api/mounts/${tg.mountId}/upload?path=${encodeURIComponent(tg.path)}&name=${encodeURIComponent(next.name)}&conflict=rename`
            : `/api/drive/upload?cid=${encodeURIComponent(tg.cid)}&name=${encodeURIComponent(next.name)}&conflict=rename`;

        const xhr = new XMLHttpRequest();
        next.xhr = xhr;
        xhr.open("POST", url, true);
        xhr.withCredentials = true;
        xhr.setRequestHeader("X-Hub115", "1");
        xhr.setRequestHeader("Content-Type", "application/octet-stream");
        xhr.upload.onprogress = (ev) => {
            if (ev.lengthComputable) {
                next.loaded = ev.loaded;
                renderUploadPop();
            }
        };
        xhr.onload = () => {
            next.xhr = null;
            let data = {};
            try { data = JSON.parse(xhr.responseText || "{}"); } catch (_) {}
            if (xhr.status >= 200 && xhr.status < 300 && data.ok !== false) {
                if (tg.kind === "115" && data.task && data.task.id) {
                    // 字节已传到服务端，秒传 / OSS 由后台任务完成：轮询进度，同时继续上传队列中的下一个文件
                    next.state = "processing";
                    next.taskId = data.task.id;
                    next.srvState = data.task.state || "queued";
                    next.phase = data.task.phase || "已接收，排队处理…";
                    next.srvDone = 0;
                    setTimeout(() => pollUploadTask(next), 800);
                } else {
                    next.state = "ok";
                    next.loaded = next.size;
                    next.via = data.via || "";
                    next.skipped = !!data.skipped;
                    afterUploadRefresh(tg);
                }
            } else {
                next.state = "err";
                next.err = data.error || `HTTP ${xhr.status}`;
            }
            UP.running = false;
            renderUploadPop();
            pumpUploads();
        };
        xhr.onerror = () => {
            next.xhr = null;
            if (next.state !== "err") { next.state = "err"; next.err = "网络错误"; }
            UP.running = false;
            renderUploadPop();
            pumpUploads();
        };
        xhr.onabort = () => {
            next.xhr = null;
            if (next.state !== "err") { next.state = "err"; next.err = "已取消"; }
            UP.running = false;
            renderUploadPop();
            pumpUploads();
        };
        xhr.send(next.file);
    }

    const ACTIONS = [
        {
            id: "open", label: "打开文件夹", icon: "folder", key: "Enter", group: "open", bar: false, provs: ["115", "p115", "gd", "mount", "mount_ro"],
            enabled: (c) => c.n === 1 && c.dirs.length === 1,
            run: (c) => enterDir(c.dirs[0].id),
        },
        {
            id: "toggle_expand", label: (c) => (c.dirs.length === 1 && D.expanded.has(c.dirs[0].id) ? "收起子内容" : "展开查看内容"), icon: "chevron", key: "→ / ←", group: "open", bar: false, provs: ["115", "p115", "gd", "mount", "mount_ro"],
            visible: () => effectiveViewMode() !== "columns",
            enabled: (c) => c.n === 1 && c.dirs.length === 1,
            run: (c) => toggleExpand(c.dirs[0].id),
        },
        {
            id: "open_tab", label: "新标签页打开", icon: "external", key: "Ctrl+单击", group: "open", bar: false, provs: ["115", "p115", "gd", "mount", "mount_ro"],
            enabled: (c) => c.n === 1 && c.dirs.length === 1,
            run: (c) => {
                const it = c.dirs[0];
                const pathNodes = pathNodesOf(it);
                if (isP115()) {
                    openNewTab({ kind: "p115", p115Id: D.src.p115Id, p115Cid: it.id, name: it.name, path: pathNodes });
                } else if (isMount()) {
                    openNewTab({ kind: "mount", mountId: D.src.mountId, mountKind: D.src.mountKind, mountPath: it.id, mountReadOnly: isMountRO(), name: it.name, path: pathNodes });
                } else if (isGD()) {
                    openNewTab({ kind: "gd", driveId: D.src.driveId, corpus: D.src.corpus === "shared_drive" ? "shared_drive" : "folder", sharedDriveId: D.src.sharedDriveId, folderId: it.id, name: it.name, path: pathNodes });
                } else {
                    openNewTab({ kind: "115", cid: it.id, name: it.name, path: pathNodes });
                }
            },
        },
        {
            id: "locate_parent", label: "定位所在目录", icon: "locate", key: "", group: "open", bar: false, provs: ["115", "p115", "gd", "mount", "mount_ro"],
            visible: (c) => c.n === 1 && c.virtualList,
            enabled: (c) => c.n === 1 && c.virtualList && (isMount() || Boolean(c.items[0].parent_id || (Array.isArray(c.items[0].parents) && c.items[0].parents[0]))),
            run: (c) => locateItemParent(c.items[0]),
        },
        {
            id: "mkdir", label: "新建文件夹", icon: "folder_plus", key: "Shift+N", group: "create", bar: true, primary: true, provs: ["115", "p115", "mount"],
            enabled: (c) => !c.virtualList && !c.cooldown,
            run: () => openMkdirModal("mkdir", []),
        },
        {
            id: "upload", label: "上传文件", icon: "upload", key: "", group: "create", bar: true, provs: ["115", "mount"],
            enabled: (c) => !c.virtualList && !c.cooldown,
            tip: (c) => (c.prov === "115" ? "上传到当前 115 目录（4.0 秒传优先 + OSS 兜底，支持直接拖拽文件到列表）" : "上传到当前挂载目录（支持直接拖拽文件到列表）"),
            run: () => openUploadPicker(),
        },
        {
            id: "sync", label: "镜像同步到 115", icon: "refresh", key: "", group: "gd_mig", bar: true, primary: true, provs: ["gd"],
            enabled: (c) => c.dirs.length > 0,
            run: (c) => triggerRapid(c.items, { defaultSyncMode: "sync", defaultDirMode: c.n === 1 && c.dirs.length === 1 ? "contents" : "keep_root" }),
        },
        {
            id: "rapid", label: "秒传复制到 115", icon: "zap", key: "", group: "gd_mig", bar: true, provs: ["gd"],
            enabled: (c) => c.n > 0,
            run: (c) => triggerRapid(c.items, { defaultSyncMode: "copy" }),
        },
        {
            id: "download",
            label: (c) => (c.n === 1 && c.files.length === 1 && !c.files[0].is_native_doc ? "下载" : "下载到本地"),
            icon: "download", key: "", group: "dl", bar: true, provs: ["115", "p115", "gd", "mount", "mount_ro"],
            enabled: (c) => c.n >= 1 && !c.cooldown,
            tip: (c) => (c.n === 1 && c.files.length === 1 && !c.files[0].is_native_doc
                ? "直接下载到浏览器（右键或「更多」可选下载到服务器本地存储）"
                : "将所选文件/文件夹后台下载到服务器本地存储"),
            run: (c) => {
                if (c.n === 1 && c.files.length === 1 && !c.files[0].is_native_doc) {
                    downloadItem(c.files[0]);
                } else {
                    openDownloadToLocalModal(c.items.map((x) => x.id));
                }
            },
        },
        {
            id: "download_local", label: "下载到本地存储…", icon: "folder", key: "", group: "dl", bar: false, more: true,
            provs: ["115", "p115", "gd"],
            enabled: (c) => c.n >= 1 && !c.cooldown,
            run: (c) => openDownloadToLocalModal(c.items.map((x) => x.id)),
        },
        {
            id: "move", label: "移动", icon: "move", key: "Ctrl+X", group: "org", bar: true, provs: ["115", "p115", "mount"],
            enabled: (c) => c.n >= 1 && !c.anyLocked && !c.cooldown,
            tip: () => {
                const dt = (window.HubDual && window.HubDual.isDual && window.HubDual.isDual() && window.HubDual.getDualTarget) ? window.HubDual.getDualTarget() : null;
                if (dt && dt.prov === curProvKey()) return "Directory Opus 模式：直接移动到对侧目录（无需弹窗）";
                if (dt) return "Directory Opus 模式：直接跨存储移动到对侧目录（复制校验后清理源）";
                return "移动到其他目录或存储";
            },
            run: (c) => runMoveOrCopy("move", c.items.map((x) => x.id)),
        },
        {
            id: "move_mkdir", label: "移入新建文件夹…", icon: "folder_plus", key: "", group: "org", bar: false, more: true, provs: ["115", "p115"],
            enabled: (c) => c.n >= 1 && !c.anyLocked && !c.virtualList && !c.cooldown && sameParentAll(c.items),
            run: (c) => openMkdirModal("move_mkdir", c.items.map((x) => x.id)),
        },
        {
            id: "copy", label: "复制", icon: "copy", key: "Ctrl+C", group: "org", bar: true, provs: ["115", "p115", "gd", "mount", "mount_ro"],
            enabled: (c) => c.n >= 1 && !c.cooldown,
            tip: () => {
                const dt = (window.HubDual && window.HubDual.isDual && window.HubDual.isDual() && window.HubDual.getDualTarget) ? window.HubDual.getDualTarget() : null;
                if (dt && dt.prov === curProvKey() && !isMount() && !isGD()) return "Directory Opus 模式：直接复制到对侧目录（无需弹窗）";
                if (dt) return "Directory Opus 模式：直接复制到对侧存储当前目录（自动走下载 / 秒传 / 上传，无需弹窗）";
                return "复制到当前网盘、其他网盘或本地存储";
            },
            run: (c) => runMoveOrCopy("copy", c.items.map((x) => x.id)),
        },
        {
            id: "move_pick", label: "移动/复制到其他位置…", icon: "folder", key: "", group: "org", bar: false, more: true, provs: ["115", "p115", "mount"],
            visible: () => !!(window.HubDual && window.HubDual.isDual && window.HubDual.isDual()),
            enabled: (c) => c.n >= 1 && !c.anyLocked && !c.cooldown,
            run: (c) => openMoveModal(c.items.map((x) => x.id), "move"),
        },
        {
            id: "rename", label: "重命名", icon: "edit", key: "F2", group: "org", bar: true, provs: ["115", "p115", "mount"],
            enabled: (c) => c.n === 1 && !c.anyLocked && !c.cooldown && !isSysRootFolder(c.items[0]),
            tip: (c) => (c.n === 1 && isSysRootFolder(c.items[0]) ? "系统内置目录（手机相册 / 云下载 / 最近接收）禁止重命名" : ""),
            run: (c) => openRenameModal(c.items[0].id),
        },
        {
            id: "star",
            label: (c) => (c.n >= 1 && c.items.every((x) => Number(x.is_star) === 1) ? "取消星标" : "星标"),
            icon: (c) => (c.n >= 1 && c.items.every((x) => Number(x.is_star) === 1) ? "star_fill" : "star"),
            key: "S", group: "org", bar: true, provs: ["115", "p115"],
            enabled: (c) => c.n >= 1 && !c.cooldown,
            run: (c) => toggleStarItems(c.items),
        },
        {
            id: "top",
            label: (c) => (c.n >= 1 && c.items.every((x) => Number(x.is_top || 0) === 1) ? "取消置顶" : "置顶"),
            icon: "up", key: "", group: "org", bar: true, provs: ["115", "p115"],
            enabled: (c) => c.n >= 1 && !c.cooldown,
            run: (c) => toggleTopItems(c.items),
        },
        {
            id: "delete", label: "删除", icon: "trash", key: "Delete", group: "org", bar: true, danger: true, provs: ["115", "p115", "mount"],
            enabled: (c) => c.n >= 1 && !c.anyLocked && !c.cooldown,
            run: (c) => openDeleteModal(c.items.map((x) => x.id)),
        },
        {
            id: "tidy", label: "媒体智能整理…", icon: "wand", key: "", group: "org", bar: false, more: true, provs: ["115"],
            enabled: (c) => !c.virtualList && !c.cooldown && c.n === 1 && c.dirs.length === 1 && !c.anyLocked,
            tip: (c) => (c.anyLocked ? "Emby 映射根目录受保护不可直接整理，请进入子目录" : "原地识别电影/剧集并目录内洗版（先预览再执行，支持回滚）"),
            run: (c) => {
                if (window.HubTidy) window.HubTidy.open({ cid: c.items[0].id, path: fullPathOf(c.items[0]) });
            },
        },
        {
            id: "reidentify", label: "修正识别 / 重新整理…", icon: "edit", key: "", group: "org", bar: false, more: true, provs: ["115"],
            enabled: (c) => !c.cooldown && c.n === 1 && !c.anyLocked && (c.dirs.length === 1 || (c.files.length === 1 && VID_EXTS.has(String(c.files[0].ext || "").toLowerCase()))),
            tip: (c) => (c.anyLocked ? "受保护的 Emby 映射根目录不可修正" : "针对错刮文件夹或单个视频：支持粘贴 TMDB/IMDb 链接或搜索点选，一键修正命名与分类归位"),
            run: (c) => {
                if (window.HubReidentify) window.HubReidentify.open({ fid: c.items[0].id });
            },
        },
        {
            id: "merge", label: "合并入库 & 洗版…", icon: "merge", key: "", group: "org", bar: false, more: true, provs: ["115"],
            enabled: (c) => !c.virtualList && !c.cooldown && c.n === 1 && c.dirs.length === 1 && !c.anyLocked,
            tip: (c) => (c.anyLocked ? "Emby 映射根目录受保护不可作为合并源目录" : "跳过重整理，将已整理目录跨库自动洗版合入 Emby 媒体库或指定 115 文件夹"),
            run: (c) => {
                if (window.HubMerge) window.HubMerge.open({ cid: c.items[0].id, path: fullPathOf(c.items[0]) });
            },
        },
        {
            id: "info", label: "详情", icon: "info", key: "I", group: "view", bar: true, provs: ["115", "p115", "gd", "mount", "mount_ro"],
            enabled: (c) => c.n === 1,
            run: (c) => {
                const it = c.items[0];
                D.focusFid = it.id;
                syncRowSelectionUI();
                scheduleInspect(it.id, { immediate: true, open: true });
            },
        },
        {
            id: "mediainfo", label: "媒体信息", icon: "film", key: "M", group: "view", bar: true, provs: ["115", "p115", "gd", "mount", "mount_ro"],
            enabled: (c) => c.n === 1 && c.videos.length === 1 && c.miReady && !c.cooldown,
            tip: (c) => (!c.miReady ? c.miHint : (c.videos.length !== 1 ? "请选择单个视频或音频文件查看官方 MediaInfo" : "使用官方 MediaInfo CLI 探测洗版参数 (M)")),
            run: (c) => probeMediaInfo(c.videos[0]),
        },
        {
            id: "compare", label: (c) => (c.videos.length === 2 ? "对比媒体信息" : `对比(${c.basketLen}/2)`), icon: "compare", key: "Shift+M", group: "view", bar: true, provs: ["115", "p115", "gd", "mount", "mount_ro"],
            enabled: (c) => c.miReady && (c.videos.length === 2 || c.videos.length === 1 || c.basketLen === 2),
            accent: (c) => c.basketLen > 0 || c.videos.length === 2,
            tip: (c) => (!c.miReady ? c.miHint : "勾选 2 个视频直接对比，或逐个加入对比篮跨标签/跨云盘洗版对比"),
            run: (c) => handleCompareAction(c),
        },
        {
            id: "pin", label: (c) => (c.dirs.length === 1 && isFolderPinned(c.dirs[0].id) ? "取消快捷入口" : "设为快捷入口"), icon: "pin", key: "", group: "fav", bar: false, more: true, provs: ["115", "p115", "gd", "mount", "mount_ro"],
            enabled: (c) => c.n === 1 && c.dirs.length === 1,
            run: (c) => togglePinFolder(c.dirs[0]),
        },
        {
            id: "cache_policy", label: "目录缓存策略…", icon: "clock", key: "", group: "fav", bar: false, provs: ["115", "p115", "gd"],
            enabled: (c) => c.n === 1 && c.dirs.length === 1,
            run: (c) => {
                const it = c.dirs[0];
                D.focusFid = it.id;
                scheduleInspect(it.id, { immediate: true, open: true });
            },
        },
        {
            id: "export_sha1", label: "导出 SHA-1 清单", icon: "list", key: "", group: "copyinfo", bar: false, more: true, provs: ["115", "p115", "gd"],
            enabled: (c) => c.files.some((f) => !!f.sha1),
            run: (c) => exportSha1List(c.files),
        },
    ];

    function actionById(id) { return ACTIONS.find((a) => a.id === id); }
    function labelOf(a, ctx) { return typeof a.label === "function" ? a.label(ctx) : a.label; }

    function renderActionState() {
        const bar = $("#drvActBar");
        if (!bar) return;
        const ctx = buildActionCtx();
        const prov = ctx.prov;
        const barActs = ACTIONS.filter((a) => a.bar && a.provs.includes(prov));

        let html = "";
        let lastGrp = "";
        const grpBucket = (g) => (g === "create" || g === "gd_mig" ? "lead" : (g === "dl" || g === "org" ? "mid" : "view"));
        for (const a of barActs) {
            const gb = grpBucket(a.group);
            if (lastGrp && gb !== lastGrp) html += `<span class="drv-ab-sep"></span>`;
            lastGrp = gb;
            const en = a.enabled(ctx);
            const cls = [
                "drv-ab-btn",
                a.primary ? "primary" : "",
                (typeof a.accent === "function" && a.accent(ctx)) ? "accent" : "",
                a.danger ? "danger" : "",
            ].filter(Boolean).join(" ");
            const tip = (typeof a.tip === "function" && a.tip(ctx)) || (a.key ? `${labelOf(a, ctx)} (${a.key})` : labelOf(a, ctx));
            html += `<button type="button" class="${cls}" data-abact="${a.id}" ${en ? "" : "disabled"} title="${esc(tip)}">${ic(typeof a.icon === "function" ? a.icon(ctx) : a.icon)}<span>${esc(labelOf(a, ctx))}</span></button>`;
        }
        html += `<span class="drv-ab-sep"></span><button type="button" class="drv-ab-btn" id="drvMoreBtn" title="更多操作">${ic("more")}<span>更多</span></button>`;

        // 右侧选中态 / 剪贴板提示
        let rightHtml = `<div class="drv-ab-sel">`;
        if (ctx.canPaste && D.clip) {
            rightHtml += `<button type="button" class="drv-ab-clip" id="drvClipPasteBtn" title="粘贴到当前目录 (Ctrl+V)">${D.clip.op === "cut" ? "待移动" : "待粘贴"} ${D.clip.fids.length} 项 · 粘贴</button>`;
        }
        if (D.selected.size > 0) {
            rightHtml += `<span>已勾选 <b>${D.selected.size}</b> 项</span><button type="button" class="btn btn-ghost btn-xs" id="drvSelClearBtn">取消</button>`;
        } else if (ctx.n === 1) {
            rightHtml += `<span>已选中 1 项</span>`;
        }
        rightHtml += `</div>`;
        bar.innerHTML = html + rightHtml;

        renderHeadStat();
    }

    function closeMoreMenu() {
        const m = $("#drvMoreMenu");
        if (m) m.classList.remove("show");
    }

    function openMoreMenu(anchorEl) {
        const m = $("#drvMoreMenu");
        if (!m) return;
        if (m.classList.contains("show")) { closeMoreMenu(); return; }
        closeCtxMenu();
        closeTabCtxMenu();
        const ctx = buildActionCtx();
        const list = ACTIONS.filter((a) => a.more && a.provs.includes(ctx.prov) && (typeof a.visible !== "function" || a.visible(ctx)));
        let html = list.map((a) => {
            const en = a.enabled(ctx);
            return `<button type="button" data-mact="${a.id}" ${en ? "" : "disabled"}>${ic(typeof a.icon === "function" ? a.icon(ctx) : a.icon)}<span class="ctx-lbl">${esc(labelOf(a, ctx))}</span>${a.key ? `<kbd>${esc(a.key)}</kbd>` : ""}</button>`;
        }).join("");
        if (ctx.canPaste) {
            html += `<hr><button type="button" data-mact="paste">${ic("copy")}<span class="ctx-lbl">粘贴剪贴板 (${D.clip.fids.length} 项)</span><kbd>Ctrl+V</kbd></button>`;
        }
        if (isGD()) {
            html += `<div class="drv-ctx-note">当前 Google Drive 为只读授权，写操作已隐藏</div>`;
        }
        m.innerHTML = html;
        m.classList.add("show");
        const r = anchorEl.getBoundingClientRect();
        const mw = m.offsetWidth || 220, mh = m.offsetHeight || 160;
        m.style.left = Math.min(window.innerWidth - mw - 10, Math.max(8, r.left)) + "px";
        m.style.top = Math.min(window.innerHeight - mh - 10, Math.max(8, r.bottom + 6)) + "px";
    }

    function enterDir(cid, page) {
        leaveStarView();
        closeRecycleIfOpen();
        closeFilterPop();
        cancelSearchAutoTimer();
        clearMainFilterStateOnly();
        D.searchAutoTriggered = false;
        D.searchBaseSnap = null;
        D.mountServerFiltered = false;
        // 双击进入目录时立即取消第 1 下单击触发的详情探测，避免在 PB 级大目录上白发 16s get_item_info！
        if (D.insTimer) { clearTimeout(D.insTimer); D.insTimer = null; }
        if (D.insAbort) { try { D.insAbort.abort(); } catch (_) {} D.insAbort = null; }
        if (isP115()) {
            D.src.p115Cid = String(cid || "0");
            D.cid = D.src.p115Cid;
            D.page = Math.max(1, Number(page || 1));
            D.searchMode = false;
            D.searchQ = "";
            D.localFilter = "";
            $("#drvSearchInp").value = "";
            $("#drvSearchClr").style.display = "none";
            $("#drvShell").classList.remove("rail-open");
            fetchPage();
            return;
        }
        if (isMount()) {
            D.src.mountPath = String(cid || "");
            D.page = 1;
            D.localFilter = "";
            $("#drvSearchInp").value = "";
            $("#drvSearchClr").style.display = "none";
            $("#drvShell").classList.remove("rail-open");
            fetchPage();
            return;
        }
        if (isGD()) {
            D.src.folderId = String(cid || "root");
            D.src.pageToken = "";
            D.src.tokenStack = [];
            D.src.nextPageToken = "";
            D.localFilter = "";
            $("#drvSearchInp").value = "";
            $("#drvSearchClr").style.display = "none";
            $("#drvShell").classList.remove("rail-open");
            fetchPage();
            return;
        }
        D.cid = String(cid || "0");
        D.page = Math.max(1, Number(page || 1));
        D.searchMode = false;
        D.searchQ = "";
        D.localFilter = "";
        $("#drvSearchInp").value = "";
        $("#drvSearchClr").style.display = "none";
        $("#drvShell").classList.remove("rail-open");
        fetchPage();
    }

    function goParentDir() {
        if (isP115()) {
            if (D.src.p115Cid === "0") return;
            const pCid = (D.path && D.path.length > 1) ? D.path[D.path.length - 2].cid : "0";
            enterDir(pCid);
            return;
        }
        if (isMount()) {
            if (D.path && D.path.length > 1) enterDir(D.path[D.path.length - 2].cid);
            return;
        }
        if (isGD()) {
            if (D.path && D.path.length > 1) enterDir(D.path[D.path.length - 2].cid);
            return;
        }
        if (D.searchMode) { exitCloudSearch(); return; }
        if (D.cid === "0") return;
        const pCid = (D.path && D.path.length > 1) ? D.path[D.path.length - 2].cid : "0";
        enterDir(pCid);
    }

    function cancelSearchAutoTimer() {
        if (D.searchAutoTimer) {
            clearTimeout(D.searchAutoTimer);
            D.searchAutoTimer = null;
        }
        D.searchAutoPending = false;
    }

    function captureSearchBaseSnap() {
        if (D.searchBaseSnap) return;
        D.searchBaseSnap = {
            provKey: curProvKey(),
            cid: isMount() ? String(D.src.mountPath || "") : String(D.cid || "0"),
            page: Math.max(1, Number(D.page || 1)),
            items: Array.isArray(D.items) ? D.items.slice() : [],
            total: Number(D.total || 0),
            path: Array.isArray(D.path) ? D.path.map((n) => ({ cid: n.cid, name: n.name })) : [],
            scope: D.scope || null,
            fromCache: !!D.fromCache,
            treeCached: !!D.treeCached,
            sqliteIndex: !!D.sqliteIndex,
            cacheRev: D.cacheRev || "",
            cachePolicy: D.cachePolicy || null,
            cacheExpiresAt: Number(D.cacheExpiresAt || 0),
            expanded: new Set(D.expanded),
            expKids: new Map(D.expKids),
            expKey: D.expKey || "",
            flatMode: !!D.flatMode,
            win: window.HubScroll ? window.HubScroll.cloneWin(D.win) : null,
        };
    }

    function baseSnapMatchesCurrent() {
        const s = D.searchBaseSnap;
        if (!s) return false;
        const curCid = isMount() ? String(D.src.mountPath || "") : String(D.cid || "0");
        return s.provKey === curProvKey() && s.cid === curCid;
    }

    function restoreSearchBaseSnap(nextFilter) {
        if (!baseSnapMatchesCurrent()) {
            D.searchBaseSnap = null;
            return false;
        }
        const s = D.searchBaseSnap;
        abortMainAppend();
        D.page = s.page;
        D.items = s.items.slice();
        D.total = s.total;
        D.path = s.path.map((n) => ({ cid: n.cid, name: n.name }));
        D.scope = s.scope;
        D.fromCache = s.fromCache;
        D.treeCached = s.treeCached;
        D.sqliteIndex = s.sqliteIndex;
        D.cacheRev = s.cacheRev;
        D.cachePolicy = s.cachePolicy;
        D.cacheExpiresAt = s.cacheExpiresAt;
        D.expanded = new Set(s.expanded);
        D.expKids = new Map(s.expKids);
        D.expKey = s.expKey;
        D.flatMode = s.flatMode;
        if (s.win && window.HubScroll) D.win = window.HubScroll.cloneWin(s.win);
        invalidateItemIndex();
        D.localFilter = nextFilter || "";
        if (!nextFilter) D.searchBaseSnap = null;
        return true;
    }

    function baseSnapHasHit(q) {
        const kw = String(q || "").trim().toLowerCase();
        if (!kw || !baseSnapMatchesCurrent()) return false;
        const s = D.searchBaseSnap;
        if ((s.items || []).some((it) => matchQueryName(it.name, kw))) return true;
        if (s.expKids instanceof Map) {
            for (const ch of s.expKids.values()) {
                if (ch && Array.isArray(ch.items) && ch.items.some((it) => matchQueryName(it.name, kw))) return true;
            }
        }
        return false;
    }

    function exitCloudSearch() {
        cancelSearchAutoTimer();
        D.searchMode = false;
        D.searchQ = "";
        D.searchAutoTriggered = false;
        D.localFilter = "";
        D.mountServerFiltered = false;
        $("#drvSearchInp").value = "";
        $("#drvSearchClr").style.display = "none";
        if (restoreSearchBaseSnap("")) {
            syncActiveTabMeta();
            renderAll();
            return;
        }
        D.page = 1;
        fetchPage();
    }

    function triggerRapid(items, extra) {
        if (!isGD() || !window.HubRapid) return;
        const C = window.HubClouds;
        const drv = C ? C.getDrive(D.src.driveId) : null;
        window.HubRapid.openCreateModal(Object.assign({
            driveId: D.src.driveId,
            driveName: drv ? drv.name : "Google Drive",
            items: items,
        }, extra || {}));
    }

    // ============================================================ 增强分组右键菜单（项目右键 + 空白处右键）
    function closeCtxMenu() { $("#drvCtxMenu").classList.remove("show"); }

    function openCtxMenu(fid, x, y) {
        const it = findItem(fid);
        if (!it) return;
        closeMoreMenu();
        closeTabCtxMenu();
        // 右键规则：已在勾选集合里则作用于整个多选集合；否则改为仅选中这一行
        if (!D.selected.has(fid)) {
            D.selected.clear();
            D.focusFid = fid;
            D.lastAnchorFid = fid;
            syncRowSelectionUI();
            renderActionState();
        }
        const ctx = buildActionCtx();
        const m = $("#drvCtxMenu");
        const btnHtml = (id) => {
            const a = actionById(id);
            if (!a || !a.provs.includes(ctx.prov)) return "";
            if (typeof a.visible === "function" && !a.visible(ctx)) return "";
            const en = a.enabled(ctx);
            const tip = (typeof a.tip === "function" && a.tip(ctx)) || "";
            return `<button type="button" data-act="${a.id}" class="${a.danger ? "danger" : ""}" ${en ? "" : "disabled"}${tip ? ` title="${esc(tip)}"` : ""}>${ic(typeof a.icon === "function" ? a.icon(ctx) : a.icon)}<span class="ctx-lbl">${esc(labelOf(a, ctx))}</span>${a.key ? `<kbd>${esc(a.key)}</kbd>` : ""}</button>`;
        };

        const groups = [];
        if (ctx.n === 1 && ctx.virtualList) {
            const locBtn = btnHtml("locate_parent");
            if (locBtn) groups.push([locBtn]);
        }
        if (ctx.n === 1 && ctx.dirs.length === 1) {
            groups.push([btnHtml("toggle_expand"), btnHtml("open"), btnHtml("open_tab")].filter(Boolean));
        }
        if (isGD()) {
            groups.push([btnHtml("sync"), btnHtml("rapid"), btnHtml("copy"), btnHtml("download"), btnHtml("download_local")].filter(Boolean));
        } else if (isMount()) {
            groups.push([btnHtml("download"), btnHtml("copy")].filter(Boolean));
            if (!isMountRO()) groups.push([btnHtml("move"), btnHtml("rename"), btnHtml("delete")].filter(Boolean));
        } else {
            groups.push([btnHtml("download"), btnHtml("download_local")].filter(Boolean));
            groups.push([btnHtml("move"), btnHtml("move_mkdir"), btnHtml("copy"), btnHtml("rename"), btnHtml("star"), btnHtml("top"), btnHtml("delete")].filter(Boolean));
            if (ctx.n === 1 && ctx.dirs.length === 1) {
                groups.push([btnHtml("tidy"), btnHtml("reidentify"), btnHtml("merge")].filter(Boolean));
            } else if (ctx.n === 1 && ctx.files.length === 1 && VID_EXTS.has(String(ctx.files[0].ext || "").toLowerCase())) {
                groups.push([btnHtml("reidentify")].filter(Boolean));
            }
        }
        groups.push([btnHtml("xfer_copy"), btnHtml("xfer_move"), btnHtml("xfer_rapid"), btnHtml("open_other")].filter(Boolean));
        groups.push([btnHtml("info"), btnHtml("mediainfo"), btnHtml("compare")].filter(Boolean));
        groups.push([btnHtml("pin"), btnHtml("cache_policy")].filter(Boolean));

        const copyGrp = [];
        if (ctx.n === 1) {
            const one = ctx.items[0];
            copyGrp.push(`<button type="button" data-act="copy_path">${ic("copy")}<span class="ctx-lbl">复制路径</span></button>`);
            copyGrp.push(`<button type="button" data-act="copy_cid">${ic("copy")}<span class="ctx-lbl">复制 ${isGD() ? "GD ID" : (one.is_dir ? "CID" : "FID")}</span></button>`);
            if (!isGD() && !one.is_dir && one.pickcode) {
                copyGrp.push(`<button type="button" data-act="copy_pc">${ic("copy")}<span class="ctx-lbl">复制 Pickcode</span></button>`);
            }
            if (!one.is_dir && one.sha1) {
                copyGrp.push(`<button type="button" data-act="copy_sha1">${ic("copy")}<span class="ctx-lbl">复制 SHA-1</span></button>`);
            }
        }
        if (ctx.files.some((f) => !!f.sha1)) copyGrp.push(btnHtml("export_sha1"));
        if (copyGrp.length) groups.push(copyGrp);

        m.dataset.mode = "item";
        m.dataset.fid = it.id;
        m.innerHTML = groups.filter((g) => g.length).map((g) => g.join("")).join("<hr>")
            + (isGD() ? `<div class="drv-ctx-note">Google Drive 只读授权</div>` : "");
        m.classList.add("show");
        const mw = m.offsetWidth || 225, mh = m.offsetHeight || 320;
        m.style.left = Math.min(window.innerWidth - mw - 10, Math.max(8, x)) + "px";
        m.style.top = Math.min(window.innerHeight - mh - 10, Math.max(8, y)) + "px";
    }

    function openEmptyCtxMenu(x, y) {
        closeMoreMenu();
        closeTabCtxMenu();
        const ctx = buildActionCtx();
        const m = $("#drvCtxMenu");
        m.dataset.mode = "empty";
        m.dataset.fid = "";
        const items = [];
        if (isP115() && !isVirtualList(D)) {
            items.push(`<button type="button" data-eact="mkdir">${ic("folder_plus")}<span class="ctx-lbl">新建文件夹</span><kbd>Shift+N</kbd></button>`);
        } else if (isMount() && !isMountRO() && !isVirtualList(D)) {
            items.push(`<button type="button" data-eact="mkdir">${ic("folder_plus")}<span class="ctx-lbl">新建文件夹</span><kbd>Shift+N</kbd></button>`);
            items.push(`<button type="button" data-eact="upload">${ic("upload")}<span class="ctx-lbl">上传文件到当前目录…</span></button>`);
        } else if (!isGD() && !isP115() && !isMount() && !isVirtualList(D)) {
            items.push(`<button type="button" data-eact="mkdir">${ic("folder_plus")}<span class="ctx-lbl">新建文件夹</span><kbd>Shift+N</kbd></button>`);
            items.push(`<button type="button" data-eact="upload">${ic("upload")}<span class="ctx-lbl">上传文件到当前目录…</span></button>`);
            if (D.cid && D.cid !== "0") {
                items.push(`<button type="button" data-eact="tidy_here">${ic("wand")}<span class="ctx-lbl">媒体智能整理当前目录…</span></button>`);
                items.push(`<button type="button" data-eact="merge_here">${ic("merge")}<span class="ctx-lbl">合并入库 &amp; 洗版当前目录…</span></button>`);
            }
        }
        if (ctx.canPaste) {
            items.push(`<button type="button" data-eact="paste">${ic("copy")}<span class="ctx-lbl">粘贴 (${D.clip.fids.length} 项)</span><kbd>Ctrl+V</kbd></button>`);
        }
        items.push(`<button type="button" data-eact="sel_all">${ic("check")}<span class="ctx-lbl">全选当前页</span><kbd>Ctrl+A</kbd></button>`);
        if (!isVirtualList(D) && (isGD() || isP115() || isMount() || D.cid !== "0")) {
            items.push(`<button type="button" data-eact="toggle_flat">${ic("list")}<span class="ctx-lbl">${D.flatMode ? "退出平面显示" : "平面显示（展开全部子文件夹）"}</span><kbd>Alt+F</kbd></button>`);
        }
        if (!D.flatMode && D.expanded.size > 0) {
            items.push(`<button type="button" data-eact="collapse_all">${ic("chevron")}<span class="ctx-lbl">收起全部已展开子文件夹</span></button>`);
        }
        items.push(`<button type="button" data-eact="new_tab">${ic("external")}<span class="ctx-lbl">在新标签页打开当前目录</span><kbd>Alt+T</kbd></button>`);
        items.push(`<button type="button" data-eact="refresh">${ic("refresh")}<span class="ctx-lbl">刷新当前目录</span></button>`);
        m.innerHTML = items.join("");
        m.classList.add("show");
        const mw = m.offsetWidth || 220, mh = m.offsetHeight || 180;
        m.style.left = Math.min(window.innerWidth - mw - 10, Math.max(8, x)) + "px";
        m.style.top = Math.min(window.innerHeight - mh - 10, Math.max(8, y)) + "px";
    }

    // ============================================================ 115 本地联动状态轮询 / 新建文件夹 / 重命名 / 移动与复制 / 删除
    function pollLocalOp(opId) {
        if (!opId) return;
        toast("云端操作完成，正在实时同步本地 STRM…", "info");
        let tries = 0;
        const step = async () => {
            tries++;
            try {
                const st = await api(`/api/drive/ops/${opId}`);
                if (st.local_state === "applied") {
                    const dt = st.local_detail || {};
                    const parts = [];
                    if (dt.create) parts.push(`新增 ${dt.create}`);
                    if (dt.move) parts.push(`移动/改名 ${dt.move}`);
                    if (dt.delete) parts.push(`删除 ${dt.delete}`);
                    if (dt.rewrite) parts.push(`改写 ${dt.rewrite}`);
                    if (dt.pulls) parts.push(`后台补拉 ${dt.pulls} 个目录`);
                    toast("本地 STRM 已实时同步" + (parts.length ? `（${parts.join(" / ")}）` : ""), "ok");
                    return;
                }
                if (st.local_state === "held") { toast("本地删除触发安全熔断暂缓，请到 STRM 同步页确认放行", "info"); return; }
                if (st.local_state === "needs_sync") { toast((st.local_detail && st.local_detail.message) || "该映射尚未首次同步，请先在 STRM 同步页同步一次", "info"); return; }
                if (st.local_state === "failed") { toast("云端已生效，但本地联动出现异常（将由夜间全量兜底）", "err"); return; }
            } catch (_) {}
            if (tries < 30) setTimeout(step, 1000);
        };
        setTimeout(step, 900);
    }

    function openMkdirModal(mode, fids) {
        D.mkdirMode = mode || "mkdir";
        D.mkdirFids = Array.isArray(fids) ? fids.slice() : [];
        const inp = $("#drvMkdirInput");
        inp.value = "";
        $("#drvMkdirTitle").textContent = D.mkdirMode === "move_mkdir" ? `移入新建文件夹（已选 ${D.mkdirFids.length} 项）` : "新建文件夹";
        $("#drvMkdirLabel").textContent = "新文件夹名称";
        $("#drvMkdirHint").textContent = isP115()
            ? "将在当前 115 账号目录中创建新文件夹（不影响其他 115 账号与 Emby 库）"
            : (isMount()
                ? "将在当前挂载目录中创建新文件夹"
                : ((D.scope && D.scope.controlled)
                    ? `将在 Emby 映射「${D.scope.label || D.scope.mapping}」当前目录中创建并实时同步本地目录`
                    : "将在当前 115 目录中创建新文件夹（自动拦截重名）"));
        $("#drvMkdirSubmit").innerHTML = ic("folder_plus") + (D.mkdirMode === "move_mkdir" ? "创建并移入" : "创建");
        $("#drvMkdirModal").classList.add("show");
        setTimeout(() => inp.focus(), 40);
    }

    async function submitMkdir() {
        if (D.mkdirBusy) return;
        const nm = $("#drvMkdirInput").value.trim();
        if (!nm) { toast("文件夹名称不能为空", "err"); return; }
        const btn = $("#drvMkdirSubmit");
        D.mkdirBusy = true;
        btn.disabled = true;
        const originCid = D.cid;
        const modeSnap = D.mkdirMode;
        const fidsSnap = D.mkdirFids.slice();
        const firstMvIt = (modeSnap === "move_mkdir" && fidsSnap.length) ? findItem(fidsSnap[0]) : null;
        const parentCid = firstMvIt ? parentCidOf(firstMvIt) : originCid;
        if (isP115()) {
            try {
                const r = await api(`/api/p115/${D.src.p115Id}/mkdir`, { body: { parent_cid: parentCid, name: nm } });
                dropPermSnap(curProvKey(), originCid);
                if (parentCid !== originCid) dropPermSnap(curProvKey(), parentCid);
                const newCid = r.cid;
                if (modeSnap === "move_mkdir" && fidsSnap.length && newCid) {
                    const mr = await api(`/api/p115/${D.src.p115Id}/move`, { body: { fids: fidsSnap, from_cid: parentCid, dst_cid: newCid } });
                    dropSnapForFids(fidsSnap);
                    clearSelectionForFids(fidsSnap);
                    $("#drvMkdirModal").classList.remove("show");
                    dropLiveCaches();
                    toast(`已创建「${nm}」并移入 ${((mr.cloud && mr.cloud.done) || []).length} 项`, "ok");
                    fetchPage({ silent: true });
                    return;
                }
                $("#drvMkdirModal").classList.remove("show");
                dropLiveCaches();
                toast(`已创建文件夹「${nm}」`, "ok");
                fetchPage({ silent: true });
            } catch (e) { toast(e.message, "err"); }
            finally { D.mkdirBusy = false; btn.disabled = false; }
            return;
        }
        if (isMount()) {
            const p = D.src.mountPath || "";
            try {
                await api(`/api/mounts/${D.src.mountId}/mkdir`, { body: { path: p, name: nm } });
                $("#drvMkdirModal").classList.remove("show");
                dropLiveCaches();
                toast(`已创建文件夹「${nm}」`, "ok");
                fetchPage({ silent: true });
            } catch (e) { toast(e.message, "err"); }
            finally { D.mkdirBusy = false; btn.disabled = false; }
            return;
        }
        try {
            const r = await api("/api/drive/mkdir", { body: { parent_cid: parentCid, name: nm } });
            dropPermSnap("115", originCid);
            if (parentCid !== originCid) dropPermSnap("115", parentCid);
            const newCid = r.cid;
            if (modeSnap === "move_mkdir" && fidsSnap.length && newCid) {
                try {
                    const mr = await api("/api/drive/move", { body: { fids: fidsSnap, from_cid: parentCid, dst_cid: newCid } });
                    dropSnapForFids(fidsSnap);
                    clearSelectionForFids(fidsSnap);
                    $("#drvMkdirModal").classList.remove("show");
                    dropLiveCaches();
                    if (mr.local && mr.local.state === "queued" && mr.op_id) pollLocalOp(mr.op_id);
                    else toast(`已创建「${nm}」并移入 ${((mr.cloud && mr.cloud.done) || []).length} 项`, "ok");
                    if (D.cid === originCid && !isGD()) fetchPage();
                    return;
                } catch (me) {
                    $("#drvMkdirModal").classList.remove("show");
                    dropLiveCaches();
                    toast(`文件夹「${nm}」已创建，但移入失败（当前残留空目录）：${me.message}`, "err");
                    if (D.cid === originCid && !isGD()) fetchPage();
                    return;
                }
            }
            $("#drvMkdirModal").classList.remove("show");
            dropLiveCaches();
            if (r.local && r.local.state === "queued" && r.op_id) pollLocalOp(r.op_id);
            else toast(`已创建文件夹「${nm}」`, "ok");
            if (D.cid === originCid && !isGD()) fetchPage();
        } catch (e) { toast(e.message, "err"); }
        finally { D.mkdirBusy = false; btn.disabled = false; }
    }

    function patchStarLocal(prov, fids, starVal, opts) {
        opts = opts || {};
        const idSet = new Set((fids || []).map((x) => String(x || "")).filter(Boolean));
        if (!idSet.size) return;
        const val = starVal === null ? null : (starVal ? 1 : 0);
        const patchArr = (arr) => {
            if (!Array.isArray(arr)) return;
            for (const it of arr) {
                if (it && idSet.has(String(it.id))) it.is_star = val;
            }
        };
        if (curProvKey() === prov) {
            patchArr(D.items);
            if (D.expKids instanceof Map) {
                D.expKids.forEach((v) => { if (v && Array.isArray(v.items)) patchArr(v.items); });
            }
            if (D.colDirCache instanceof Map) {
                D.colDirCache.forEach((v) => { if (v && Array.isArray(v.items)) patchArr(v.items); });
            }
            if (D.filterBaseSnap && Array.isArray(D.filterBaseSnap.items)) patchArr(D.filterBaseSnap.items);
            if (D.searchBaseSnap && Array.isArray(D.searchBaseSnap.items)) patchArr(D.searchBaseSnap.items);
        }
        // 更新 PAGE_MEM 中同账号页面
        const pfx = `${prov}:`;
        PAGE_MEM.forEach((entry, k) => {
            if (k.startsWith(pfx) && entry && Array.isArray(entry.items)) patchArr(entry.items);
        });
        // 更新持久化首屏快照
        try {
            const map = readPermSnapMap();
            let touched = false;
            for (const [k, v] of Object.entries(map)) {
                if (k.startsWith(pfx) && v && Array.isArray(v.items)) {
                    for (const it of v.items) {
                        if (it && idSet.has(String(it.id))) { it.is_star = val; touched = true; }
                    }
                }
            }
            if (touched) localStorage.setItem(PERM_SNAP_KEY, JSON.stringify(map));
        } catch (_) {}
        const dualActive = !!(window.HubDual && window.HubDual.isDual && window.HubDual.isDual());
        // 更新其他标签页快照（活跃双栏对侧标签由 hubdrive:star 监听统一移除与扣减计数，避免重复扣减）
        (D.tabs || []).forEach((t) => {
            if (!t || !t.view || provKeyOf(t.view.src || { kind: "115" }) !== prov) return;
            patchArr(t.view.items);
            if (t.view.starMode && val === 0 && t.id !== D.activeTabId && !(dualActive && t.id === D.dualTabId)) {
                const beforeLen = (t.view.items || []).length;
                t.view.items = (t.view.items || []).filter((x) => !idSet.has(String(x.id)));
                const removed = Math.max(0, beforeLen - t.view.items.length);
                t.view.total = Math.max(0, Number(t.view.total || 0) - removed);
                if (t.view.selected instanceof Set) idSet.forEach((id) => t.view.selected.delete(id));
            }
            if (t.view.expKids instanceof Map) {
                t.view.expKids.forEach((v) => { if (v && Array.isArray(v.items)) patchArr(v.items); });
            }
            if (t.view.filterBaseSnap && Array.isArray(t.view.filterBaseSnap.items)) patchArr(t.view.filterBaseSnap.items);
        });
        if (!opts.noDispatch) {
            try {
                document.dispatchEvent(new CustomEvent("hubdrive:star", {
                    detail: { prov, ids: Array.from(idSet), star: val === 1, resync: !!opts.resync },
                }));
            } catch (_) {}
        }
    }

    async function toggleStarForProvider(srcSpec, items) {
        if (!Array.isArray(items) || !items.length) return;
        const s = srcSpec || D.src || { kind: "115" };
        if (s.kind !== "115" && s.kind !== "p115") return;
        const fids = items.map((x) => String(x && x.id || "").trim()).filter(Boolean);
        if (!fids.length) return;
        if (fids.some((id) => D.starBusyFids.has(id))) return;

        const allStar = items.every((x) => Number(x.is_star) === 1);
        const wantStar = !allStar;
        const prov = provKeyOf(s);
        const apiBase = s.kind === "p115" ? `/api/p115/${s.p115Id}` : "/api/drive";

        // 乐观更新 + 保留回滚快照（含主栏与后台星标标签页）
        const prevMap = new Map(items.map((x) => [String(x.id), x.is_star === undefined ? null : x.is_star]));
        const originTabId = D.activeTabId;
        const inMainStarRemove = curProvKey() === prov && D.starMode && !wantStar;
        const prevMainItems = inMainStarRemove ? D.items.slice() : null;
        const prevMainTotal = inMainStarRemove ? D.total : 0;
        const prevBgStar = new Map();
        if (!wantStar) {
            (D.tabs || []).forEach((t) => {
                if (t && t.view && t.view.starMode && provKeyOf(t.view.src || { kind: "115" }) === prov && t.id !== D.activeTabId) {
                    prevBgStar.set(t.id, { items: (t.view.items || []).slice(), total: Number(t.view.total || 0) });
                }
            });
        }

        fids.forEach((id) => D.starBusyFids.add(id));
        patchStarLocal(prov, fids, wantStar);
        if (inMainStarRemove) {
            const rmSet = new Set(fids);
            const beforeLen = D.items.length;
            D.items = D.items.filter((x) => !rmSet.has(String(x.id)));
            const removed = Math.max(0, beforeLen - D.items.length);
            D.total = Math.max(0, Number(D.total || 0) - removed);
            fids.forEach((id) => D.selected.delete(id));
            invalidateItemIndex();
        }
        if (curProvKey() === prov) {
            renderTable();
            renderHeadStat();
            renderCrumb();
            renderActionState();
        }

        const markBgStarDirty = () => {
            (D.tabs || []).forEach((t) => {
                if (t && t.view && t.view.starMode && provKeyOf(t.view.src || { kind: "115" }) === prov && t.id !== D.activeTabId) {
                    t.view.fetchedAt = 0;
                }
            });
        };

        try {
            const r = await api(`${apiBase}/star`, { body: { fids, star: wantStar } });
            if (r && r.star_rev && curProvKey() === prov) D.starRev = Number(r.star_rev);
            const failed = Array.isArray(r && r.failed) ? r.failed.map(String) : [];
            if (failed.length) {
                for (const fid of failed) {
                    const orig = prevMap.get(fid);
                    patchStarLocal(prov, [fid], orig === null ? null : (Number(orig) === 1), { noDispatch: true });
                }
                if (!wantStar) {
                    markBgStarDirty();
                    try {
                        document.dispatchEvent(new CustomEvent("hubdrive:star", { detail: { prov, ids: failed, star: true, resync: true } }));
                    } catch (_) {}
                    if (curProvKey() === prov && D.starMode) {
                        fetchPage({ silent: true });
                    }
                } else {
                    try {
                        document.dispatchEvent(new CustomEvent("hubdrive:star", { detail: { prov, ids: failed, star: false } }));
                    } catch (_) {}
                }
                toast(`部分条目操作失败（${failed.length} 项）`, "warn");
            } else {
                const nm0 = items.length === 1 ? `「${items[0].name || ""}」` : `${fids.length} 项`;
                toast(wantStar ? `已星标 ${nm0}` : `已取消星标 ${nm0}`, "ok");
            }
        } catch (e) {
            // 失败自动回滚（仅当仍在同一星标视图时才恢复主列表，绝不覆盖用户已切走的新目录）
            prevMap.forEach((origVal, fid) => {
                patchStarLocal(prov, [fid], origVal === null ? null : (Number(origVal) === 1), { noDispatch: true });
            });
            if (inMainStarRemove && prevMainItems) {
                if (D.activeTabId === originTabId && curProvKey() === prov && D.starMode) {
                    D.items = prevMainItems;
                    D.total = prevMainTotal;
                    invalidateItemIndex();
                } else {
                    const origTab = (D.tabs || []).find((t) => t && t.id === originTabId);
                    if (origTab && origTab.view && origTab.view.starMode && provKeyOf(origTab.view.src || { kind: "115" }) === prov) {
                        origTab.view.items = prevMainItems;
                        origTab.view.total = prevMainTotal;
                        origTab.view.fetchedAt = 0;
                    }
                }
            }
            if (!wantStar) {
                prevBgStar.forEach((snap, tid) => {
                    const t = (D.tabs || []).find((x) => x && x.id === tid);
                    if (t && t.view && t.view.starMode && provKeyOf(t.view.src || { kind: "115" }) === prov && t.id !== D.activeTabId) {
                        t.view.items = snap.items;
                        t.view.total = snap.total;
                        t.view.fetchedAt = 0;
                    }
                });
            }
            try {
                const revertIds = wantStar ? fids.filter((id) => Number(prevMap.get(id)) !== 1) : fids;
                document.dispatchEvent(new CustomEvent("hubdrive:star", {
                    detail: { prov, ids: revertIds, star: !wantStar, resync: !wantStar },
                }));
            } catch (_) {}
            toast(e.message || "星标操作失败", "err");
        } finally {
            fids.forEach((id) => D.starBusyFids.delete(id));
            if (curProvKey() === prov) {
                renderTable();
                renderHeadStat();
                renderCrumb();
                renderActionState();
            }
        }
    }

    async function toggleStarItems(items) {
        return toggleStarForProvider(D.src, items);
    }

    async function toggleTopItems(items) {
        if (!Array.isArray(items) || !items.length || !isAny115()) return;
        const allTop = items.every((x) => Number(x.is_top || 0) === 1);
        const wantTop = !allTop;
        const byPid = new Map();
        for (const it of items) {
            const fid = String(it && it.id || "").trim();
            if (!fid) continue;
            const pid = parentCidOf(it);
            if (!byPid.has(pid)) byPid.set(pid, []);
            byPid.get(pid).push(fid);
        }
        if (!byPid.size) return;
        try {
            let totalDone = 0;
            for (const [pid, fids] of byPid.entries()) {
                await api(`${p115Base()}/top`, {
                    body: { fids, from_cid: pid, top: wantTop },
                });
                dropPermSnap(curProvKey(), pid);
                totalDone += fids.length;
            }
            toast(wantTop ? `已置顶 ${totalDone} 项` : `已取消置顶 ${totalDone} 项`, "ok");
            D.selected.clear();
            dropLiveCaches();
            await fetchPage({ force: D.cid === "0", silent: false });
        } catch (e) {
            toast(e.message, "err");
        }
    }

    function openRenameModal(fid) {
        const it = findItem(fid);
        if (!it || it.locked) return;
        if (isSysRootFolder(it)) {
            toast(`系统内置目录「${it.name}」禁止重命名`, "warn");
            return;
        }
        D.renItem = it;
        const inp = $("#drvRenInput");
        inp.value = it.name;
        $("#drvRenLabel").textContent = it.is_dir ? "文件夹新名称" : "文件新名称";
        $("#drvRenExtWarn").style.display = "none";
        $("#drvRenExtConfirm").checked = false;
        $("#drvRenOldExt").textContent = it.ext || "";
        const inEmby = !isP115() && !isMount() && ((it.ctrl === "in" || it.ctrl === "root") || !!(D.scope && D.scope.controlled));
        $("#drvRenScopeHint").textContent = isP115()
            ? "仅修改该 115 账号云端名称（不影响其他 115 账号与 Emby 库）"
            : (isMount()
                ? "仅修改当前挂载存储上的文件/文件夹名称"
                : (inEmby
                    ? (D.scope && D.scope.controlled
                        ? `属于 Emby 映射「${D.scope.label || D.scope.mapping}」，改名后将同步重命名本地 STRM 与 -mediainfo.json`
                        : "位于 Emby 受控目录内，改名后将同步重命名本地 STRM 与 -mediainfo.json")
                    : "非 Emby 映射目录，仅修改 115 云端名称"));
        $("#drvRenameModal").classList.add("show");
        setTimeout(() => {
            inp.focus();
            if (!it.is_dir && it.ext && it.name.toLowerCase().endsWith(it.ext.toLowerCase())) {
                inp.setSelectionRange(0, it.name.length - it.ext.length);
            } else { inp.select(); }
        }, 40);
    }

    function checkRenameExtChanged() {
        const it = D.renItem;
        if (!it || it.is_dir || !it.ext) return false;
        const nv = $("#drvRenInput").value.trim();
        const idx = nv.lastIndexOf(".");
        return (idx > 0 ? nv.slice(idx).toLowerCase() : "") !== it.ext.toLowerCase();
    }

    async function submitRename() {
        if (D.renBusy) return;
        const it = D.renItem;
        if (!it) return;
        const nv = $("#drvRenInput").value.trim();
        if (!nv) { toast("名称不能为空", "err"); return; }
        if (nv === it.name) { $("#drvRenameModal").classList.remove("show"); return; }
        const extChanged = checkRenameExtChanged();
        if (extChanged && !$("#drvRenExtConfirm").checked) {
            $("#drvRenExtWarn").style.display = "block";
            toast("检测到修改了文件扩展名，请勾选确认框后再提交", "info");
            return;
        }
        const btn = $("#drvRenSubmit");
        D.renBusy = true;
        btn.disabled = true;
        if (isP115()) {
            try {
                await api(`/api/p115/${D.src.p115Id}/rename`, { body: { fid: it.id, from_cid: parentCidOf(it), new_name: nv, allow_ext_change: extChanged } });
                dropPermSnap(curProvKey(), parentCidOf(it));
                dropSnapForFids([it.id]);
                $("#drvRenameModal").classList.remove("show");
                dropLiveCaches();
                toast("已重命名", "ok");
                if (!afterFilterWrite({ renamedId: it.id, newName: nv, extChanged })) fetchPage({ silent: true });
            } catch (e) { toast(e.message, "err"); }
            finally { D.renBusy = false; btn.disabled = false; }
            return;
        }
        if (isMount()) {
            try {
                await api(`/api/mounts/${D.src.mountId}/rename`, { body: { path: it.id, name: nv } });
                $("#drvRenameModal").classList.remove("show");
                dropLiveCaches();
                toast("已重命名", "ok");
                afterFilterWrite({});
                fetchPage({ silent: true });
            } catch (e) { toast(e.message, "err"); }
            finally { D.renBusy = false; btn.disabled = false; }
            return;
        }
        try {
            const r = await api("/api/drive/rename", { body: { fid: it.id, from_cid: parentCidOf(it), name: nv, allow_ext_change: extChanged } });
            dropSnapForFids([it.id]);
            $("#drvRenameModal").classList.remove("show");
            dropLiveCaches();
            if (r.local && r.local.state === "queued" && r.op_id) pollLocalOp(r.op_id);
            else toast("已重命名", "ok");
            if (!afterFilterWrite({ renamedId: it.id, newName: nv, extChanged })) fetchPage();
        } catch (e) { toast(e.message, "err"); }
        finally { D.renBusy = false; btn.disabled = false; }
    }

    function listMoveTargets() {
        const out = [];
        out.push({ key: "115", kind: "115", label: "115 主账号", tag: "115", readOnly: false });
        const C = window.HubClouds;
        if (C) {
            (C.getP115Accounts ? C.getP115Accounts() : []).forEach((a) => {
                if (!a || a.enabled === false) return;
                out.push({ key: `p115:${a.id}`, kind: "p115", p115Id: Number(a.id), label: a.name || `115 #${a.id}`, tag: "115", readOnly: false });
            });
            (C.getDrives ? C.getDrives() : []).forEach((g) => {
                if (!g || g.enabled === false) return;
                out.push({ key: `gd:${g.id}`, kind: "gd", driveId: Number(g.id), label: g.name || `GD #${g.id}`, tag: "GD", readOnly: false });
            });
            (C.getMounts ? C.getMounts() : []).forEach((m) => {
                if (!m || m.enabled === false) return;
                const kLbl = m.kind === "local" ? "本地" : String(m.kind || "挂载").toUpperCase();
                out.push({
                    key: `mount:${m.id}`, kind: "mount", mountId: Number(m.id), mountKind: m.kind || "local",
                    label: m.name || `存储 #${m.id}`, tag: m.read_only ? `${kLbl}·只读` : kLbl, readOnly: !!m.read_only,
                });
            });
        }
        return out;
    }

    function dstKeyOf(dst) {
        if (!dst || dst.kind === "115") return "115";
        if (dst.kind === "p115") return `p115:${Number(dst.p115Id || 0)}`;
        if (dst.kind === "gd") return `gd:${Number(dst.driveId || 0)}`;
        if (dst.kind === "mount") return `mount:${Number(dst.mountId || 0)}`;
        return "115";
    }

    function isMoveSameStorage() {
        return dstKeyOf(D.mvDst) === curProvKey();
    }

    function willUseCrossTransfer() {
        if (!isMoveSameStorage()) return true;
        if (D.mvDst && D.mvDst.kind === "mount" && D.mvMode === "copy") return true;
        if (D.mvDst && D.mvDst.kind === "gd") return true;
        return false;
    }

    function renderMoveTargetBar() {
        const box = $("#drvMoveTargets");
        if (!box) return;
        const curSrcK = curProvKey();
        const curDstK = dstKeyOf(D.mvDst);
        const list = listMoveTargets();
        box.innerHTML = list.map((t) => {
            const on = t.key === curDstK;
            const isCur = t.key === curSrcK;
            return `<button type="button" class="drv-mv-tpill ${on ? "on" : ""}" data-mvtarget="${esc(t.key)}" ${t.readOnly ? "disabled" : ""} title="${esc(t.readOnly ? "只读存储不可写入" : t.label)}">
                <span class="mv-ktag">${esc(t.tag)}</span><span>${esc(t.label)}</span>${isCur ? '<span class="hint">当前</span>' : ""}
            </button>`;
        }).join("");
    }

    function renderMoveQuickBar() {
        const dst = D.mvDst || { kind: "115" };
        let quick = [];
        if (dst.kind === "mount") {
            quick = [{ cid: "", label: `${dst.label || "存储"} 根目录 /` }];
        } else if (dst.kind === "p115") {
            quick = [{ cid: "0", label: `${dst.label || "115"} 根目录` }];
        } else if (dst.kind === "gd") {
            quick = [{ cid: "root", label: "我的云端硬盘", corpus: "my_drive", sdid: "" }];
        } else {
            quick = [{ cid: "0", label: "全部文件" }];
            if (D.shortcuts && D.shortcuts.mappings) {
                D.shortcuts.mappings.filter((m) => m.enabled && m.cid).slice(0, 12).forEach((m) => quick.push({ cid: m.cid, label: m.label || m.name }));
            }
        }
        $("#drvMoveQuick").innerHTML = quick.map((q) => `<button type="button" data-mvq="${esc(q.cid)}" data-mvcorpus="${esc(q.corpus || "")}" data-mvsdid="${esc(q.sdid || "")}">${esc(q.label)}</button>`).join("");
    }

    function selectMoveTarget(key, initialCid, opts) {
        opts = opts || {};
        const list = listMoveTargets();
        const found = list.find((t) => t.key === key && !t.readOnly)
            || list.find((t) => !t.readOnly)
            || { key: "115", kind: "115", label: "115 主账号" };
        D.mvDst = {
            kind: found.kind,
            p115Id: found.p115Id || 0,
            driveId: found.driveId || 0,
            mountId: found.mountId || 0,
            mountKind: found.mountKind || "",
            corpus: opts.corpus || "my_drive",
            sharedDriveId: opts.sharedDriveId || "",
            label: found.label || "",
        };
        if (initialCid !== undefined && initialCid !== null) {
            D.mvCid = String(initialCid);
        } else if (found.kind === "mount") {
            D.mvCid = (isMoveSameStorage() ? (D.src.mountPath || "") : "");
        } else if (found.kind === "gd") {
            D.mvCid = (isMoveSameStorage() ? (D.src.folderId || "root") : "root");
            if (isMoveSameStorage()) {
                D.mvDst.corpus = D.src.corpus || "my_drive";
                D.mvDst.sharedDriveId = D.src.sharedDriveId || "";
            }
        } else if (found.kind === "p115") {
            D.mvCid = (isMoveSameStorage() ? (D.src.p115Cid || "0") : "0");
        } else {
            D.mvCid = (isMoveSameStorage() ? (D.cid || "0") : "0");
        }
        D.mvPage = 1;
        D.mvPath = [];
        D.mvPathStr = "/";
        D.mvScope = null;
        renderMoveTargetBar();
        renderMoveQuickBar();
        syncMoveXferOptsUI();
        loadMoveDirs();
    }

    function syncMoveXferOptsUI() {
        const cross = willUseCrossTransfer();
        const xBox = $("#drvMoveXferOpts");
        if (xBox) xBox.style.display = cross ? "flex" : "none";
        const tmWrap = $("#drvMvTransModeWrap");
        const dstIs115 = D.mvDst && (D.mvDst.kind === "115" || D.mvDst.kind === "p115");
        if (tmWrap) tmWrap.style.display = (cross && dstIs115) ? "" : "none";
        const verb = D.mvMode === "copy" ? "复制" : "移动";
        $("#drvMoveSubmit").innerHTML = ic(D.mvMode === "copy" ? "copy" : "move")
            + (cross ? `后台${verb}到此处` : `${verb}到此处`);
    }

    function openDownloadToLocalModal(fids) {
        const list = listMoveTargets();
        const localTarget = list.find((t) => t.kind === "mount" && !t.readOnly);
        if (!localTarget) {
            toast("尚未添加可写的本地存储，请在左侧「本地存储 → + 添加」中添加服务器目录", "warn");
            return;
        }
        openMoveModal(fids, "copy", {
            dstKey: localTarget.key,
            dstCid: "",
            titlePrefix: "下载到本地存储",
        });
    }

    function openMoveModal(fids, mode, opts) {
        opts = opts || {};
        const items = allKnownItems().filter((it) => fids.includes(it.id));
        if (!items.length) return;
        D.mvMode = mode === "copy" ? "copy" : "move";
        if (D.mvMode === "move") {
            const locked = items.find((it) => it.locked);
            if (locked) { toast(locked.lock_reason || "所选目录受保护不可移动", "err"); return; }
        }
        D.mvItems = items.map((it) => ({
            id: String(it.id),
            fid: String(it.id),
            pickcode: String(it.pickcode || ""),
            name: String(it.name || ""),
            is_dir: !!it.is_dir,
            size: Number(it.size || 0),
            sha1: String(it.sha1 || ""),
            mtime: Number(it.mtime || 0),
            parent_id: parentCidOf(it),
        }));
        D.mvFids = D.mvItems.map((it) => it.id);
        D.mvFromCid = fromCidOf(D.mvFids);
        D.mvSrcSpec = buildCurrentSrcSpec(items);
        D.mvBlockedSet = new Set(D.mvItems.filter((it) => it.is_dir).map((it) => it.id));
        const verb = D.mvMode === "copy" ? "复制" : "移动";
        const dirSpread = distinctParentsCount(items);
        const spreadTxt = dirSpread > 1 ? `（来自 ${fmtNum(dirSpread)} 个文件夹）` : "";
        $("#drvMoveTitle").textContent = opts.titlePrefix === "下载到本地存储"
            ? (items.length === 1 ? `下载「${items[0].name}」到本地存储` : `下载已选 ${items.length} 项${spreadTxt}到本地存储`)
            : (items.length === 1 ? `${verb}「${items[0].name}」到…` : `${verb}已选 ${items.length} 项${spreadTxt}到…`);
        const cfEl = $("#drvMvConflict");
        if (cfEl) cfEl.value = "skip";
        const tmEl = $("#drvMvTransMode");
        if (tmEl) tmEl.value = "rapid_then_upload";

        let initKey = opts.dstKey || "";
        let initCid = opts.dstCid;
        let initExtra = {};
        if (!initKey && opts.dstSrc) {
            const ds = opts.dstSrc;
            if (ds.kind === "p115") initKey = `p115:${ds.p115Id}`;
            else if (ds.kind === "gd") {
                initKey = `gd:${ds.driveId}`;
                initExtra = { corpus: ds.corpus || "my_drive", sharedDriveId: ds.sharedDriveId || "" };
            } else if (ds.kind === "mount") initKey = `mount:${ds.mountId}`;
            else initKey = "115";
        }
        if (!initKey) {
            // 只读挂载或 GD 点复制时默认优先选中一个可写存储（如 115 主账号），否则默认当前存储
            if (isMountRO() || isGD()) initKey = "115";
            else initKey = curProvKey();
        }
        $("#drvMoveModal").classList.add("show");
        selectMoveTarget(initKey, initCid, initExtra);
    }

    async function loadMoveDirs() {
        const box = $("#drvMoveList");
        const seq = (D.mvLoadSeq = (D.mvLoadSeq || 0) + 1);
        const dst = D.mvDst || { kind: "115" };
        const sameProv = isMoveSameStorage();
        const cross = willUseCrossTransfer();
        box.innerHTML = `<div class="empty" style="padding:26px 0">正在加载目录…</div>`;
        $("#drvMoveSubmit").disabled = true;
        const off = (Math.max(1, D.mvPage) - 1) * 100;

        const applyCrossHintAndBtn = (dstPathText) => {
            D.mvPathStr = dstPathText || "/";
            const srcName = isMount() ? ((curMountObj() && curMountObj().name) || "本地存储")
                : (isGD() ? ((window.HubClouds && window.HubClouds.getDrive(D.src.driveId) && window.HubClouds.getDrive(D.src.driveId).name) || "Google Drive")
                    : (isP115() ? ((curP115Obj() && curP115Obj().name) || "115 副号") : "115 主账号"));
            const dstName = dst.label || dst.kind;
            if (D.mvMode === "move" && (isGD() || isMountRO())) {
                $("#drvMoveHint").textContent = "当前源存储为只读模式，不支持跨存储「移动」，请改用「复制」";
                $("#drvMoveSubmit").disabled = true;
                return;
            }
            if (D.mvMode === "move") {
                $("#drvMoveHint").textContent = `跨存储移动（${srcName} → ${dstName} ${D.mvPathStr}）：先后台完整复制到目标，全部校验一致后将源文件移入回收站/清理`;
            } else {
                const modeDesc = (dst.kind === "115" || dst.kind === "p115") ? "（支持 4.0 秒传优先 + 分片上传兜底，可在任务中心看进度）" : "（后台流式传输，支持断点续传，可在任务中心看进度）";
                $("#drvMoveHint").textContent = `跨存储复制（${srcName} → ${dstName} ${D.mvPathStr}）${modeDesc}`;
            }
            $("#drvMoveSubmit").disabled = false;
        };

        if (dst.kind === "p115") {
            try {
                const d = await api(`/api/p115/${dst.p115Id}/list?cid=${encodeURIComponent(D.mvCid || "0")}&offset=${off}&limit=100&dirs_only=1`);
                if (seq !== D.mvLoadSeq) return;
                D.mvPath = (d.path || []).map((n) => ({ cid: n.cid || n.id, name: n.name }));
                D.mvTotal = Number(d.count || 0);
                const nodes = [{ cid: "0", name: dst.label || "根目录" }, ...D.mvPath];
                $("#drvMoveCrumb").innerHTML = nodes.map((n, i) =>
                    `${i > 0 ? '<span class="sep">/</span>' : ""}<button type="button" class="${i === nodes.length - 1 ? "cur" : ""}" data-mvc="${esc(n.cid)}">${esc(n.name)}</button>`
                ).join("");
                const dirs = (d.items || []).filter((it) => it.is_dir);
                box.innerHTML = dirs.length
                    ? dirs.map((it) => {
                        const isSelf = sameProv && D.mvBlockedSet.has(it.id);
                        return `<div class="drv-mv-row ${isSelf ? "disabled" : ""}" data-mvdir="${esc(it.id)}"><span class="drv-ic dir">${ic("folder")}</span><span class="drv-name-txt">${esc(it.name)}</span>${isSelf ? '<span class="hint">不可移入自身</span>' : ""}</div>`;
                    }).join("")
                    : `<div class="empty" style="padding:26px 0">此目录下无子文件夹</div>`;
                const totalP = Math.max(1, Math.ceil(D.mvTotal / 100));
                const pg = $("#drvMovePager");
                if (totalP > 1) {
                    pg.style.display = "flex";
                    pg.innerHTML = `<span>第 ${D.mvPage}/${totalP} 页（共 ${fmtNum(D.mvTotal)} 个目录）</span>
                        <div style="display:flex;gap:6px">
                            <button class="btn btn-ghost btn-xs" type="button" data-mvpg="${D.mvPage - 1}" ${D.mvPage <= 1 ? "disabled" : ""}>上一页</button>
                            <button class="btn btn-ghost btn-xs" type="button" data-mvpg="${D.mvPage + 1}" ${D.mvPage >= totalP ? "disabled" : ""}>下一页</button>
                        </div>`;
                } else { pg.style.display = "none"; }
                const pStr = D.mvPath.length ? ("/" + D.mvPath.map((n) => n.name).join("/")) : "/";
                if (cross) {
                    applyCrossHintAndBtn(pStr);
                } else {
                    const sameDir = mvAllInDst();
                    const needOpen = D.mvMode === "copy" && !(D.shortcuts && D.shortcuts.open_ready);
                    $("#drvMoveHint").textContent = needOpen
                        ? "同账号复制需 OpenAPI 授权；也可在上方切换至其他网盘或本地存储进行跨存储复制"
                        : (sameDir ? "当前已在源目录，请选择其他目标目录或切换上方目标存储" : `在当前 115 账号内${D.mvMode === "copy" ? "复制" : "移动"}所选项目`);
                    $("#drvMoveSubmit").disabled = sameDir || needOpen;
                }
            } catch (e) {
                if (seq !== D.mvLoadSeq) return;
                box.innerHTML = `<div class="empty" style="padding:26px 0;color:var(--danger)">${esc(e.message)}</div>`;
            }
            return;
        }
        if (dst.kind === "mount") {
            try {
                const d = await api(`/api/mounts/${dst.mountId}/list?path=${encodeURIComponent(D.mvCid || "")}&dirs_only=1&limit=500`);
                if (seq !== D.mvLoadSeq) return;
                const crumbs = d.crumbs || [{ id: "", name: "根目录" }];
                D.mvPath = crumbs.slice(1).map((n) => ({ cid: n.id, name: n.name }));
                $("#drvMoveCrumb").innerHTML = crumbs.map((n, i) =>
                    `${i > 0 ? '<span class="sep">/</span>' : ""}<button type="button" class="${i === crumbs.length - 1 ? "cur" : ""}" data-mvc="${esc(n.id)}">${esc(n.name)}</button>`
                ).join("");
                const dirs = (d.items || []).filter((it) => it.is_dir);
                box.innerHTML = dirs.length
                    ? dirs.map((it) => {
                        const isSelf = sameProv && D.mvBlockedSet.has(it.id);
                        return `<div class="drv-mv-row ${isSelf ? "disabled" : ""}" data-mvdir="${esc(it.id)}"><span class="drv-ic dir">${ic("folder")}</span><span class="drv-name-txt">${esc(it.name)}</span>${isSelf ? `<span class="hint">不可${D.mvMode === "copy" ? "复制" : "移"}入自身</span>` : ""}</div>`;
                    }).join("")
                    : `<div class="empty" style="padding:26px 0">此目录下无子文件夹</div>`;
                $("#drvMovePager").style.display = "none";
                const pStr = D.mvCid ? ("/" + String(D.mvCid).replace(/^\/+/, "")) : "/";
                if (cross) {
                    applyCrossHintAndBtn(pStr);
                } else {
                    $("#drvMoveHint").textContent = "在当前本地/挂载存储内直接移动所选项目";
                    $("#drvMoveSubmit").disabled = false;
                }
            } catch (e) {
                if (seq !== D.mvLoadSeq) return;
                box.innerHTML = `<div class="empty" style="padding:26px 0;color:var(--danger)">${esc(e.message)}</div>`;
            }
            return;
        }
        if (dst.kind === "gd") {
            try {
                const p = new URLSearchParams({
                    folder: D.mvCid || "root",
                    corpus: dst.corpus || "my_drive",
                    drive_id: dst.sharedDriveId || "",
                    limit: "200",
                    order: "name",
                    asc: "1",
                });
                const d = await api(`/api/gd/${dst.driveId}/list?${p.toString()}`);
                if (seq !== D.mvLoadSeq) return;
                D.mvPath = (d.path || []).map((n) => ({ cid: n.id, name: n.name }));
                const nodes = D.mvPath.length ? D.mvPath : [{ cid: "root", name: "我的云端硬盘" }];
                $("#drvMoveCrumb").innerHTML = nodes.map((n, i) =>
                    `${i > 0 ? '<span class="sep">/</span>' : ""}<button type="button" class="${i === nodes.length - 1 ? "cur" : ""}" data-mvc="${esc(n.cid)}">${esc(n.name)}</button>`
                ).join("");
                const dirs = (d.items || []).filter((it) => it.is_dir);
                box.innerHTML = dirs.length
                    ? dirs.map((it) => {
                        const isSelf = sameProv && D.mvBlockedSet.has(it.id);
                        return `<div class="drv-mv-row ${isSelf ? "disabled" : ""}" data-mvdir="${esc(it.id)}"><span class="drv-ic dir">${ic("folder")}</span><span class="drv-name-txt">${esc(it.name)}</span>${isSelf ? '<span class="hint">不可复制入自身</span>' : ""}</div>`;
                    }).join("")
                    : `<div class="empty" style="padding:26px 0">此目录下无子文件夹</div>`;
                $("#drvMovePager").style.display = "none";
                const pStr = "/" + nodes.map((n) => n.name).join("/");
                applyCrossHintAndBtn(pStr);
            } catch (e) {
                if (seq !== D.mvLoadSeq) return;
                box.innerHTML = `<div class="empty" style="padding:26px 0;color:var(--danger)">${esc(e.message)}</div>`;
            }
            return;
        }
        // dst.kind === "115" (115 主账号)
        try {
            const d = await api(`/api/drive/dirs?cid=${encodeURIComponent(D.mvCid || "0")}&offset=${off}&limit=100`);
            if (seq !== D.mvLoadSeq) return;
            D.mvPath = d.path || [];
            D.mvTotal = Number(d.count || 0);
            D.mvScope = d.scope || null;

            const nodes = [{ cid: "0", name: "全部文件" }, ...D.mvPath];
            $("#drvMoveCrumb").innerHTML = nodes.map((n, i) => {
                const isLast = i === nodes.length - 1;
                return `${i > 0 ? '<span class="sep">/</span>' : ""}<button type="button" class="${isLast ? "cur" : ""}" data-mvc="${esc(n.cid)}">${esc(n.name)}</button>`;
            }).join("");

            const dirs = (d.items || []).filter((it) => it.is_dir);
            box.innerHTML = dirs.length
                ? dirs.map((it) => {
                    const isSelf = sameProv && D.mvBlockedSet.has(it.id);
                    return `<div class="drv-mv-row ${isSelf ? "disabled" : ""}" data-mvdir="${esc(it.id)}">
                        <span class="drv-ic dir">${ic("folder")}</span>
                        <span class="drv-name-txt">${esc(it.name)}</span>
                        ${it.ctrl === "root" ? '<span class="drv-tag emby">EMBY</span>' : ""}
                        ${isSelf ? `<span class="hint">不可${D.mvMode === "copy" ? "复制" : "移"}入自身</span>` : ""}
                    </div>`;
                }).join("")
                : `<div class="empty" style="padding:26px 0">此目录下无子文件夹</div>`;

            const totalP = Math.max(1, Math.ceil(D.mvTotal / 100));
            const pg = $("#drvMovePager");
            if (totalP > 1) {
                pg.style.display = "flex";
                pg.innerHTML = `<span>第 ${D.mvPage}/${totalP} 页（共 ${fmtNum(D.mvTotal)} 个目录）</span>
                    <div style="display:flex;gap:6px">
                        <button class="btn btn-ghost btn-xs" type="button" data-mvpg="${D.mvPage - 1}" ${D.mvPage <= 1 ? "disabled" : ""}>上一页</button>
                        <button class="btn btn-ghost btn-xs" type="button" data-mvpg="${D.mvPage + 1}" ${D.mvPage >= totalP ? "disabled" : ""}>下一页</button>
                    </div>`;
            } else { pg.style.display = "none"; }

            const pStr = D.mvPath.length ? ("/" + D.mvPath.map((n) => n.name).join("/")) : "/";
            if (cross) {
                applyCrossHintAndBtn(pStr);
                return;
            }

            const sameDir = mvAllInDst();
            const srcCtrl = !!(D.scope && D.scope.controlled)
                || D.mvFids.some((f) => { const x = findItem(f); return !!(x && (x.ctrl === "in" || x.ctrl === "root")); });
            const dstCtrl = !!(D.mvScope && D.mvScope.controlled);
            const needOpen = D.mvMode === "copy" && !(D.shortcuts && D.shortcuts.open_ready);
            let hint = "";
            if (needOpen) {
                hint = "同账号 115 复制需 OpenAPI 授权；你也可以在上方切换到本地存储或其他网盘进行跨存储复制";
            } else if (D.mvMode === "copy") {
                if (sameDir) hint = "当前已在源目录，请选择其他目标目录或切换上方目标存储";
                else if (dstCtrl) hint = `将复制到 Emby 映射「${D.mvScope.label || D.mvScope.mapping}」：自动跳过同名项，受控目录将排队补拉同步本地 STRM`;
                else hint = "通过 115 OpenAPI 复制到目标目录（自动跳过同名项，不影响本地 Emby 库）";
            } else {
                if (sameDir) hint = "当前已在源目录，请选择其他目标目录或切换上方目标存储";
                else if (srcCtrl && dstCtrl) hint = "将在受控 Emby 目录间迁移（零 API 同步本地 STRM 与 -mediainfo.json）";
                else if (!srcCtrl && dstCtrl) hint = `将移入 Emby 映射「${D.mvScope.label || D.mvScope.mapping}」：文件即时生成 STRM，目录自动后台补拉子树`;
                else if (srcCtrl && !dstCtrl) hint = "将移出 Emby 监控范围：本地对应 STRM 将被同步移除（点击确认前将预览影响量）";
                else hint = "仅移动 115 云端位置（同名文件夹自动递归合并，同名文件跳过防覆盖）";
            }
            $("#drvMoveHint").textContent = hint;
            $("#drvMoveSubmit").disabled = sameDir || needOpen;
        } catch (e) {
            if (seq !== D.mvLoadSeq) return;
            box.innerHTML = `<div class="empty" style="padding:26px 0;color:var(--danger)">${esc(e.message)}</div>`;
        }
    }

    // 所选条目是否全部已位于目标目录（兼容展开子行与搜索结果）
    function mvAllInDst() {
        if (!isMoveSameStorage() || D.searchMode) return false;
        const dst = String(D.mvCid);
        return D.mvFids.every((f) => parentCidOf(findItem(f)) === dst);
    }

    // 跨存储任务的来源目录；所选项全部来自同一个子目录（分栏深层列 / 展开子行）时使用该子目录
    function buildCurrentSrcSpec(items) {
        const relOf = (it) => (Array.isArray(it._relNodes) ? it._relNodes : []);
        const relKey = (it) => relOf(it).map((n) => n.cid).join("/");
        const list = Array.isArray(items) ? items : [];
        const rel = (list.length && list.every((it) => relKey(it) === relKey(list[0]))) ? relOf(list[0]) : [];
        const sub = rel.length ? String(rel[rel.length - 1].cid) : "";
        const names = [...(D.path || []), ...rel].map((n) => n.name);
        const p = names.length ? ("/" + names.join("/")) : "";
        if (isP115()) {
            return { kind: "p115", p115_id: Number(D.src.p115Id || 0), cid: sub || String(D.cid || "0"), path: p || "/" };
        }
        if (isMount()) {
            const mp = (sub || String(D.src.mountPath || "")).replace(/^\/+/, "");
            return { kind: "mount", mount_id: Number(D.src.mountId || 0), path: mp ? ("/" + mp) : "/", cid: mp };
        }
        if (isGD()) {
            return {
                kind: "gd", drive_id: Number(D.src.driveId || 0),
                cid: sub || String(D.src.folderId || "root"), path: p || "/我的云端硬盘",
                corpus: D.src.corpus || "my_drive", shared_drive_id: D.src.sharedDriveId || "",
            };
        }
        return { kind: "115", cid: sub || String(D.cid || "0"), path: p || "/" };
    }

    function buildMoveDstSpec() {
        const dst = D.mvDst || { kind: "115" };
        if (dst.kind === "p115") {
            return { kind: "p115", p115_id: Number(dst.p115Id || 0), cid: String(D.mvCid || "0"), path: D.mvPathStr || "/" };
        }
        if (dst.kind === "mount") {
            const mp = String(D.mvCid || "").replace(/^\/+/, "");
            return { kind: "mount", mount_id: Number(dst.mountId || 0), path: mp ? ("/" + mp) : "/", cid: mp };
        }
        if (dst.kind === "gd") {
            return {
                kind: "gd", drive_id: Number(dst.driveId || 0),
                cid: String(D.mvCid || "root"), path: D.mvPathStr || "/我的云端硬盘",
                corpus: dst.corpus || "my_drive", shared_drive_id: dst.sharedDriveId || "",
            };
        }
        return { kind: "115", cid: String(D.mvCid || "0"), path: D.mvPathStr || "/" };
    }

    async function submitCrossTransfer() {
        if (D.mvBusy || !D.mvItems || !D.mvItems.length) return;
        const dst = D.mvDst || { kind: "115" };
        if (D.mvMode === "move") {
            const ok = await confirmDlg(
                "确认跨存储移动",
                `将先完整复制 <b>${D.mvItems.length}</b> 项到 <b>${esc(dst.label || dst.kind)}</b> (<code>${esc(D.mvPathStr || "/")}</code>)，确认全部成功后再将源文件移入回收站/清理。确认开始？`,
                { ok: "开始移动", danger: true }
            );
            if (!ok) return;
        }
        const btn = $("#drvMoveSubmit");
        D.mvBusy = true;
        if (btn) btn.disabled = true;
        try {
            const conflict = ($("#drvMvConflict") && $("#drvMvConflict").value) || "skip";
            const transfer_mode = ($("#drvMvTransMode") && $("#drvMvTransMode").value) || "rapid_then_upload";
            const r = await api("/api/drive/transfer", {
                body: {
                    mode: D.mvMode,
                    src: D.mvSrcSpec || buildCurrentSrcSpec(),
                    dst: buildMoveDstSpec(),
                    items: D.mvItems,
                    conflict,
                    transfer_mode,
                },
            });
            $("#drvMoveModal").classList.remove("show");
            const jid = r.job_id || (r.job && r.job.id) || "";
            toast(`已创建跨存储${D.mvMode === "move" ? "移动" : "复制"}任务 #${jid}，可在「任务中心」查看实时进度`, "ok");
            if (window.HubRapid) {
                if (jid && typeof window.HubRapid.trackJob === "function") window.HubRapid.trackJob(jid);
                else if (typeof window.HubRapid.refreshBadge === "function") window.HubRapid.refreshBadge();
            }
        } catch (e) {
            toast(e.message, "err");
        } finally {
            D.mvBusy = false;
            if (btn) btn.disabled = false;
        }
    }

    async function executeMove(fids, dstCid, confirmLocal, confirmText, fromCid) {
        fromCid = String(fromCid || fromCidOf(fids));
        const r = await api("/api/drive/move", {
            body: { fids, from_cid: fromCid, dst_cid: dstCid, confirm_local: Number(confirmLocal || 0), confirm_text: String(confirmText || "") },
        });
        dropSnapForFids(fids);
        dropPermSnap("115", fromCid);
        dropPermSnap("115", dstCid);
        D.expKids.delete(String(dstCid));
        clearSelectionForFids(fids);
        $("#drvMoveModal").classList.remove("show");
        $("#drvDeleteModal").classList.remove("show");
        dropLiveCaches();
        D.dirSizes.delete(dirSizeKey(dstCid));
        const cl = r.cloud || {};
        const doneN = (cl.done && cl.done.length) || 0;
        const mergeN = (cl.merged_dirs && cl.merged_dirs.length) || 0;
        const mergeItemsN = Number(cl.merged_items || 0);
        const skipN = (cl.skipped_conflicts && cl.skipped_conflicts.length) || 0;
        const failN = (cl.failed && cl.failed.length) || 0;
        if (skipN > 0) toast(`另有 ${skipN} 个同名文件冲突已跳过（防覆盖）`, "info");
        if (r.local && r.local.state === "queued" && r.op_id) pollLocalOp(r.op_id);
        else if (doneN > 0 || mergeN > 0) {
            const parts = [];
            if (doneN > 0) parts.push(`移动 ${doneN} 项`);
            if (mergeN > 0) parts.push(`合并 ${mergeN} 个同名文件夹` + (mergeItemsN > 0 ? `（移入 ${mergeItemsN} 项）` : ""));
            toast(`已完成：${parts.join("，")}`, "ok");
        }
        if (mergeN > 0) invalidate([D.cid, fromCid, dstCid]);
        else if (!afterFilterWrite({ removedIds: cl.done || fids })) fetchPage({ silent: true });
        if (window.HubDual && window.HubDual.isDual && window.HubDual.isDual() && typeof window.HubDual.refreshSilent === "function") {
            window.HubDual.refreshSilent();
        }
    }

    function runMoveOrCopy(mode, fids) {
        if (!fids || !fids.length) return;
        const dualOn = !!(window.HubDual && window.HubDual.isDual && window.HubDual.isDual());
        const dt = (dualOn && typeof window.HubDual.getDualTarget === "function") ? window.HubDual.getDualTarget() : null;
        if (!dt) {
            openMoveModal(fids, mode);
            return;
        }
        const sameProv = dt.prov === curProvKey();
        // Directory Opus 风格：双栏同存储直接秒移/秒复；双栏不同存储直接走后台下载/秒传/上传（免目录弹窗）
        if (sameProv && (isAny115() || (isMount() && mode === "move"))) {
            directSameStorageOp(mode, fids, dt.cid, dt.scope, dt.path);
            return;
        }
        directCrossStorageOp(mode, fids, dt);
    }

    async function directCrossStorageOp(mode, fids, dt) {
        if (D.mvBusy || !fids || !fids.length || !dt) return;
        if (dt.readOnly) {
            toast("对侧存储为只读模式，不可写入", "err");
            return;
        }
        if (mode === "move") {
            if (isGD() || isMountRO()) {
                toast("当前源存储为只读模式，不支持移动，请改用「复制」", "err");
                return;
            }
        }
        const items = allKnownItems().filter((it) => fids.includes(it.id));
        if (!items.length) return;
        if (mode === "move") {
            const locked = items.find((it) => it.locked);
            if (locked) { toast(locked.lock_reason || "所选目录受保护不可移动", "err"); return; }
        }
        const ds = dt.src || { kind: "115" };
        let dstSpec;
        if (ds.kind === "p115") {
            dstSpec = { kind: "p115", p115_id: Number(ds.p115Id || 0), cid: String(dt.cid || "0"), path: dt.pathStr || "/" };
        } else if (ds.kind === "mount") {
            const mp = String(dt.cid || "").replace(/^\/+/, "");
            dstSpec = { kind: "mount", mount_id: Number(ds.mountId || 0), path: mp ? ("/" + mp) : "/", cid: mp };
        } else if (ds.kind === "gd") {
            dstSpec = {
                kind: "gd", drive_id: Number(ds.driveId || 0),
                cid: String(dt.cid || "root"), path: dt.pathStr || "/我的云端硬盘",
                corpus: ds.corpus || "my_drive", shared_drive_id: ds.sharedDriveId || "",
            };
        } else {
            dstSpec = { kind: "115", cid: String(dt.cid || "0"), path: dt.pathStr || "/" };
        }

        const dstLabel = dt.label || ds.kind;
        const dstPathText = dt.pathStr || "/";
        if (mode === "move") {
            const ok = await confirmDlg(
                "确认跨存储移动",
                `将先完整复制 <b>${items.length}</b> 项到对侧 <b>${esc(dstLabel)}</b> (<code>${esc(dstPathText)}</code>)，确认全部成功后再将源文件移入回收站/清理。确认开始？`,
                { ok: "开始移动", danger: true }
            );
            if (!ok) return;
        }

        const payloadItems = items.map((it) => ({
            id: String(it.id),
            fid: String(it.id),
            pickcode: String(it.pickcode || ""),
            name: String(it.name || ""),
            is_dir: !!it.is_dir,
            size: Number(it.size || 0),
            sha1: String(it.sha1 || ""),
            mtime: Number(it.mtime || 0),
        }));
        const verb = mode === "move" ? "移动" : ((ds.kind === "mount" && !isMount()) ? "下载" : ((ds.kind === "115" || ds.kind === "p115") ? "秒传/上传" : "复制"));
        D.mvBusy = true;
        try {
            const r = await api("/api/drive/transfer", {
                body: {
                    mode,
                    src: buildCurrentSrcSpec(items),
                    dst: dstSpec,
                    items: payloadItems,
                    conflict: "skip",
                    transfer_mode: "rapid_then_upload",
                },
            });
            const jid = r.job_id || (r.job && r.job.id) || "";
            toast(`已创建后台${verb}任务 #${jid} → ${dstLabel} (${dstPathText})，可在「任务中心」查看进度`, "ok");
            if (window.HubRapid) {
                if (jid && typeof window.HubRapid.trackJob === "function") window.HubRapid.trackJob(jid);
                else if (typeof window.HubRapid.refreshBadge === "function") window.HubRapid.refreshBadge();
            }
        } catch (e) {
            toast(e.message, "err");
        } finally {
            D.mvBusy = false;
        }
    }

    async function directSameStorageOp(mode, fids, dstCid, dstScope, dstPathNodes) {
        if (D.mvBusy || !fids || !fids.length) return;
        if (isAny115() && fids.length > 5000) {
            toast(`115 单次批量操作最多支持 5,000 项（当前已选 ${fmtNum(fids.length)} 项），请分批执行`, "err");
            return;
        }
        const fidSet = new Set(fids);
        const items = allKnownItems().filter((it) => fidSet.has(it.id));
        if (!items.length) return;
        const dstStr = String(dstCid != null ? dstCid : (isMount() ? "" : "0"));
        const fromCid = fromCidOf(fids);
        if (mode === "move") {
            const locked = items.find((it) => it.locked);
            if (locked) { toast(locked.lock_reason || "所选目录受保护不可移动", "err"); return; }
        }
        // 同目录检查
        if (!isVirtualList(D)) {
            const curLoc = isMount() ? String(D.src.mountPath || "") : String(D.cid || "0");
            const allIn = items.every((it) => String(it.parent_id || curLoc) === dstStr);
            if (allIn) {
                toast("两栏当前位于同一目录", "info");
                return;
            }
        }
        // 防移入/复制入自身或其子目录
        const ancSet = new Set((Array.isArray(dstPathNodes) ? dstPathNodes : []).map((n) => String(n.cid)));
        ancSet.add(dstStr);
        for (const it of items) {
            if (!it.is_dir) continue;
            if (isMount()) {
                const p = String(it.id || "");
                if (p && (dstStr === p || dstStr.startsWith(p + "/"))) {
                    toast(`不能将「${it.name}」${mode === "copy" ? "复制" : "移动"}到自身或其子目录`, "err");
                    return;
                }
            } else if (ancSet.has(String(it.id))) {
                toast(`不能将「${it.name}」${mode === "copy" ? "复制" : "移动"}到自身或其子目录`, "err");
                return;
            }
        }

        const refreshDualAfter = (delayed) => {
            if (window.HubDual && window.HubDual.isDual && window.HubDual.isDual() && typeof window.HubDual.refreshSilent === "function") {
                window.HubDual.refreshSilent();
                if (delayed) setTimeout(() => { try { window.HubDual.refreshSilent(); } catch (_) {} }, 2000);
            }
        };

        if (isP115()) {
            const cs = curShortcuts();
            if (mode === "copy" && !(cs && cs.profile && cs.profile.open_ready)) {
                toast("同账号 115 复制需 OpenAPI 授权，已打开目录选择器", "info");
                openMoveModal(fids, "copy", { dstCid: dstStr });
                return;
            }
            D.mvBusy = true;
            const pk = curProvKey();
            try {
                if (mode === "copy") {
                    const r = await api(`/api/p115/${D.src.p115Id}/copy`, { body: { fids, from_cid: fromCid, dst_cid: dstStr || "0" } });
                    dropLiveCaches();
                    D.dirSizes.delete(dirSizeKey(dstStr));
                    D.expKids.delete(dstStr);
                    dropPermSnap(pk, dstStr);
                    const skipN = (r.cloud && r.cloud.skipped_conflicts && r.cloud.skipped_conflicts.length) || 0;
                    const doneN = (r.cloud && r.cloud.done && r.cloud.done.length) || 0;
                    if (skipN > 0) toast(`对侧目录已有 ${skipN} 个同名项，已自动跳过`, "info");
                    else if (doneN > 0) toast(r.async_hint ? `已提交复制到对侧目录（${doneN} 项），稍后自动刷新` : `已复制到对侧目录（${doneN} 项）`, "ok");
                    refreshDualAfter(!!r.async_hint);
                    return;
                }
                const r = await api(`/api/p115/${D.src.p115Id}/move`, { body: { fids, from_cid: fromCid, dst_cid: dstStr || "0" } });
                dropSnapForFids(fids);
                dropPermSnap(pk, fromCid);
                dropPermSnap(pk, dstStr);
                D.expKids.delete(dstStr);
                D.dirSizes.delete(dirSizeKey(dstStr));
                clearSelectionForFids(fids);
                dropLiveCaches();
                const doneN = (r.cloud && r.cloud.done && r.cloud.done.length) || 0;
                toast(`已移动到对侧目录（${doneN} 项）`, "ok");
                if (!afterFilterWrite({ removedIds: (r.cloud && r.cloud.done) || fids })) fetchPage({ silent: true });
                refreshDualAfter(false);
            } catch (e) { toast(e.message, "err"); }
            finally { D.mvBusy = false; }
            return;
        }

        if (isMount()) {
            D.mvBusy = true;
            try {
                const r = await api(`/api/mounts/${D.src.mountId}/move`, { body: { paths: fids, dst_dir: dstStr } });
                dropPermSnap(curProvKey(), D.src.mountPath || "");
                dropPermSnap(curProvKey(), dstStr);
                clearSelectionForFids(fids);
                dropLiveCaches();
                toast(`已移动到对侧目录（${(r.done || []).length} 项）${(r.failed && r.failed.length) ? `，失败 ${r.failed.length} 项` : ""}`, (r.failed && r.failed.length) ? "err" : "ok");
                fetchPage({ silent: true });
                refreshDualAfter(false);
            } catch (e) { toast(e.message, "err"); }
            finally { D.mvBusy = false; }
            return;
        }

        // 115 主账号直移 / 直复
        if (mode === "copy" && !(D.shortcuts && D.shortcuts.open_ready)) {
            toast("同账号 115 复制需 OpenAPI 授权，已打开目录选择器", "info");
            openMoveModal(fids, "copy", { dstCid: dstStr });
            return;
        }
        D.mvBusy = true;
        try {
            if (mode === "copy") {
                const r = await api("/api/drive/copy", { body: { fids, from_cid: fromCid, dst_cid: dstStr } });
                dropLiveCaches();
                D.dirSizes.delete(dirSizeKey(dstStr));
                D.expKids.delete(dstStr);
                dropPermSnap("115", dstStr);
                const skipN = (r.cloud && r.cloud.skipped_conflicts && r.cloud.skipped_conflicts.length) || 0;
                const doneN = (r.cloud && r.cloud.done && r.cloud.done.length) || 0;
                if (skipN > 0) toast(`对侧目录已有 ${skipN} 个同名项，已自动跳过`, "info");
                if (r.local && r.local.state === "queued" && r.op_id) pollLocalOp(r.op_id);
                else if (doneN > 0) toast(r.async_hint ? `已提交复制到对侧目录（${doneN} 项），稍后自动刷新` : `已复制到对侧目录（${doneN} 项）`, "ok");
                refreshDualAfter(!!r.async_hint);
                return;
            }
            if (!(dstScope && dstScope.controlled)) {
                const pv = await api("/api/drive/preview", { body: { op: "move", fids, from_cid: fromCid, dst_cid: dstStr } });
                if (pv.blocked && pv.blocked.length) { toast(pv.blocked[0].reason || "包含受保护的 Emby 映射目录", "err"); return; }
                const strmCnt = Number((pv.local && pv.local.strm) || 0);
                if (strmCnt > 0 || pv.need_typed) {
                    openMoveOutConfirm(fids, dstStr, pv, fromCid);
                    return;
                }
            }
            await executeMove(fids, dstStr, 0, "", fromCid);
        } catch (e) { toast(e.message, "err"); }
        finally { D.mvBusy = false; }
    }

    async function submitMove() {
        if (willUseCrossTransfer()) {
            return submitCrossTransfer();
        }
        if (isP115()) {
            if (D.mvBusy || !D.mvFids.length || mvAllInDst()) return;
            D.mvBusy = true;
            $("#drvMoveSubmit").disabled = true;
            const pk = curProvKey();
            try {
                if (D.mvMode === "copy") {
                    const r = await api(`/api/p115/${D.src.p115Id}/copy`, { body: { fids: D.mvFids, from_cid: D.mvFromCid, dst_cid: D.mvCid || "0" } });
                    $("#drvMoveModal").classList.remove("show");
                    dropLiveCaches();
                    D.dirSizes.delete(dirSizeKey(D.mvCid));
                    D.expKids.delete(String(D.mvCid));
                    dropPermSnap(pk, D.mvCid);
                    const skipN = (r.cloud && r.cloud.skipped_conflicts && r.cloud.skipped_conflicts.length) || 0;
                    const doneN = (r.cloud && r.cloud.done && r.cloud.done.length) || 0;
                    if (skipN > 0) toast(`目标目录已有 ${skipN} 个同名项，已自动跳过`, "info");
                    else if (doneN > 0) toast(r.async_hint ? `云端已受理复制（${doneN} 项），稍后自动刷新` : `已复制 ${doneN} 项`, "ok");
                    return;
                }
                const r = await api(`/api/p115/${D.src.p115Id}/move`, { body: { fids: D.mvFids, from_cid: D.mvFromCid, dst_cid: D.mvCid || "0" } });
                dropSnapForFids(D.mvFids);
                dropPermSnap(pk, D.mvFromCid);
                dropPermSnap(pk, D.mvCid);
                D.expKids.delete(String(D.mvCid));
                D.dirSizes.delete(dirSizeKey(D.mvCid));
                clearSelectionForFids(D.mvFids);
                $("#drvMoveModal").classList.remove("show");
                dropLiveCaches();
                const doneN = (r.cloud && r.cloud.done && r.cloud.done.length) || 0;
                toast(`已移动 ${doneN} 项`, "ok");
                if (!afterFilterWrite({ removedIds: (r.cloud && r.cloud.done) || D.mvFids })) fetchPage({ silent: true });
            } catch (e) { toast(e.message, "err"); }
            finally { D.mvBusy = false; $("#drvMoveSubmit").disabled = false; }
            return;
        }
        if (isMount()) {
            if (D.mvBusy || !D.mvFids.length) return;
            D.mvBusy = true;
            $("#drvMoveSubmit").disabled = true;
            try {
                const r = await api(`/api/mounts/${D.src.mountId}/move`, { body: { paths: D.mvFids, dst_dir: D.mvCid || "" } });
                dropPermSnap(curProvKey(), D.src.mountPath || "");
                dropPermSnap(curProvKey(), D.mvCid || "");
                clearSelectionForFids(D.mvFids);
                $("#drvMoveModal").classList.remove("show");
                dropLiveCaches();
                toast(`已移动 ${(r.done || []).length} 项${(r.failed && r.failed.length) ? `（失败 ${r.failed.length} 项）` : ""}`, (r.failed && r.failed.length) ? "err" : "ok");
                fetchPage({ silent: true });
            } catch (e) { toast(e.message, "err"); }
            finally { D.mvBusy = false; $("#drvMoveSubmit").disabled = false; }
            return;
        }
        if (D.mvBusy || !D.mvFids.length || mvAllInDst()) return;
        const btn = $("#drvMoveSubmit");
        D.mvBusy = true;
        btn.disabled = true;
        try {
            if (D.mvMode === "copy") {
                const r = await api("/api/drive/copy", { body: { fids: D.mvFids, from_cid: D.mvFromCid, dst_cid: D.mvCid } });
                $("#drvMoveModal").classList.remove("show");
                dropLiveCaches();
                D.dirSizes.delete(dirSizeKey(D.mvCid));
                D.expKids.delete(String(D.mvCid));
                dropPermSnap("115", D.mvCid);
                const skipN = (r.cloud && r.cloud.skipped_conflicts && r.cloud.skipped_conflicts.length) || 0;
                const doneN = (r.cloud && r.cloud.done && r.cloud.done.length) || 0;
                if (skipN > 0) toast(`目标目录已有 ${skipN} 个同名项，已自动跳过`, "info");
                if (r.local && r.local.state === "queued" && r.op_id) pollLocalOp(r.op_id);
                else if (doneN > 0) toast(r.async_hint ? `云端已受理复制（${doneN} 项），大目录由 115 后台完成` : `已复制 ${doneN} 项`, "ok");
                return;
            }
            if (!(D.mvScope && D.mvScope.controlled)) {
                const pv = await api("/api/drive/preview", { body: { op: "move", fids: D.mvFids, from_cid: D.mvFromCid, dst_cid: D.mvCid } });
                if (pv.blocked && pv.blocked.length) { toast(pv.blocked[0].reason || "包含受保护的 Emby 映射目录", "err"); return; }
                const strmCnt = Number((pv.local && pv.local.strm) || 0);
                if (strmCnt > 0 || pv.need_typed) {
                    $("#drvMoveModal").classList.remove("show");
                    openMoveOutConfirm(D.mvFids, D.mvCid, pv, D.mvFromCid);
                    return;
                }
            }
            await executeMove(D.mvFids, D.mvCid, 0, "", D.mvFromCid);
        } catch (e) { toast(e.message, "err"); }
        finally { D.mvBusy = false; btn.disabled = false; }
    }

    function openMoveOutConfirm(fids, dstCid, pv, fromCid) {
        const items = allKnownItems().filter((it) => fids.includes(it.id));
        D.delFromCid = String(fromCid || fromCidOf(fids));
        D.delMode = "move_out"; D.delDstCid = dstCid; D.delFids = fids; D.delPreview = pv; D.delExpectText = "";
        $("#drvDelTypedBox").style.display = "none"; $("#drvDelTypedInput").value = "";
        $("#drvDelTitle").textContent = "确认移出 Emby 受控目录";
        $("#drvDelSubmit").innerHTML = ic("move") + "确认移出并同步移除本地 STRM";
        const label = items.length === 1 ? `<b>${esc(items[0].name)}</b>` : `已选的 <b>${fids.length}</b> 个项目`;
        $("#drvDelSummary").innerHTML = `确定将 ${label} 移出 Emby 受控目录？<br><span class="hint">云端文件不会被删除，仅移动到目标目录；本地对应 STRM 将同步清理。</span>`;
        const strmCnt = Number((pv.local && pv.local.strm) || 0);
        const byM = (pv.local && pv.local.by_mapping) || {};
        const detail = Object.keys(byM).map((k) => `${esc(k)} (${byM[k]})`).join("、");
        $("#drvDelImpact").innerHTML = `将同步移除本地 <b>${fmtNum(strmCnt)}</b> 个 STRM 文件${detail ? `（所属映射：${detail}）` : ""}，并精准通知 Emby。`;
        $("#drvDelImpact").style.display = "block";
        if (pv.need_typed) {
            D.delExpectText = items.length === 1 ? items[0].name : "DELETE";
            $("#drvDelTypedLabel").innerHTML = `影响本地 STRM 数量超过安全阈值，请手动输入 <code>${esc(D.delExpectText)}</code> 确认：`;
            $("#drvDelTypedBox").style.display = "block";
            $("#drvDelSubmit").disabled = true;
        } else { $("#drvDelSubmit").disabled = false; }
        $("#drvDeleteModal").classList.add("show");
    }

    // 删除确认中明确列出将被整目录删除的文件夹（最多 5 个 + 总数）
    function deletedDirsHtml(items) {
        const dirs = items.filter((it) => it.is_dir);
        if (!dirs.length) return "";
        const rows = dirs.slice(0, 5).map((it) => `<li>${ic("folder")}<span title="${esc(fullPathOf(it))}">${esc(it.name)}</span></li>`).join("");
        const rest = dirs.length > 5 ? `<div class="hint">…等共 ${fmtNum(dirs.length)} 个文件夹</div>` : "";
        return `<div class="drv-del-dirs"><b>包含 ${fmtNum(dirs.length)} 个文件夹，其中全部内容会一并删除：</b><ul>${rows}</ul>${rest}</div>`;
    }

    async function openDeleteModal(fids) {
        if (!fids || !fids.length) return;
        if (isAny115() && fids.length > 5000) {
            toast(`115 单次批量删除最多支持 5,000 项（当前已选 ${fmtNum(fids.length)} 项），请分批删除`, "err");
            return;
        }
        const fidSet = new Set(fids);
        const items = allKnownItems().filter((it) => fidSet.has(it.id));
        if (!items.length) return;
        D.delFromCid = fromCidOf(items.map((it) => it.id));
        const dirsHtml = deletedDirsHtml(items);
        const delSpread = distinctParentsCount(items);
        const delSpreadHtml = delSpread > 1 ? `（来自 <b>${fmtNum(delSpread)}</b> 个文件夹）` : "";
        const needMassConfirm = items.length > 500;
        if (isP115()) {
            D.delMode = "p115_delete"; D.delDstCid = ""; D.delFids = items.map((it) => it.id); D.delPreview = null; D.delExpectText = needMassConfirm ? "DELETE" : "";
            const label = items.length === 1 ? `<b>${esc(items[0].name)}</b>` : `已选的 <b>${fmtNum(items.length)}</b> 个项目${delSpreadHtml}`;
            $("#drvDelTitle").textContent = "确认删除";
            $("#drvDelSummary").innerHTML = `确定删除「${esc((curP115Obj() && curP115Obj().name) || "115")}」中的 ${label}？<br><span class="hint">文件将移入该账号的 115 回收站，不会影响其他 115 账号与 Emby 库。</span>${dirsHtml}`;
            $("#drvDelImpact").style.display = "none"; $("#drvDelTypedInput").value = "";
            if (needMassConfirm) {
                $("#drvDelTypedLabel").innerHTML = `一次删除超过 500 项，请手动输入 <code>DELETE</code> 确认：`;
                $("#drvDelTypedBox").style.display = "block";
                $("#drvDelSubmit").disabled = true;
            } else {
                $("#drvDelTypedBox").style.display = "none";
                $("#drvDelSubmit").disabled = false;
            }
            $("#drvDelSubmit").innerHTML = ic("trash") + "移入 115 回收站";
            $("#drvDeleteModal").classList.add("show");
            return;
        }
        if (isMount()) {
            D.delMode = "mount_delete"; D.delDstCid = ""; D.delFids = items.map((it) => it.id); D.delPreview = null; D.delExpectText = needMassConfirm ? "DELETE" : "";
            const label = items.length === 1 ? `<b>${esc(items[0].name)}</b>` : `已选的 <b>${fmtNum(items.length)}</b> 个项目${delSpreadHtml}`;
            $("#drvDelTitle").textContent = "确认删除";
            $("#drvDelSummary").innerHTML = `确定永久删除挂载存储中的 ${label}？<br><span class="hint" style="color:var(--warn)">注意：挂载存储上的删除将直接删除文件/文件夹，不经过 115 回收站。</span>${dirsHtml}`;
            $("#drvDelImpact").style.display = "none"; $("#drvDelTypedInput").value = "";
            if (needMassConfirm) {
                $("#drvDelTypedLabel").innerHTML = `一次永久删除超过 500 项且不可恢复，请手动输入 <code>DELETE</code> 确认：`;
                $("#drvDelTypedBox").style.display = "block";
                $("#drvDelSubmit").disabled = true;
            } else {
                $("#drvDelTypedBox").style.display = "none";
                $("#drvDelSubmit").disabled = false;
            }
            $("#drvDelSubmit").innerHTML = ic("trash") + "确认删除";
            $("#drvDeleteModal").classList.add("show");
            return;
        }
        D.delMode = "delete"; D.delDstCid = ""; D.delFids = items.map((it) => it.id); D.delPreview = null; D.delExpectText = "";
        $("#drvDelSummary").innerHTML = "正在计算本地 STRM 影响范围…";
        $("#drvDelImpact").style.display = "none"; $("#drvDelTypedBox").style.display = "none"; $("#drvDelTypedInput").value = "";
        $("#drvDelTitle").textContent = "确认删除";
        $("#drvDelSubmit").innerHTML = ic("trash") + "移入 115 回收站";
        $("#drvDelSubmit").disabled = true;
        $("#drvDeleteModal").classList.add("show");
        try {
            const pv = await api("/api/drive/preview", { body: { op: "delete", fids: D.delFids, from_cid: D.delFromCid } });
            D.delPreview = pv;
            if (pv.blocked && pv.blocked.length) {
                $("#drvDelSummary").innerHTML = `<span style="color:var(--danger)">以下受保护目录禁止删除：</span><br>` +
                    pv.blocked.map((b) => `• <b>${esc(b.name)}</b>：${esc(b.reason)}`).join("<br>");
                return;
            }
            const label = items.length === 1 ? `<b>${esc(items[0].name)}</b>` : `已选的 <b>${fmtNum(items.length)}</b> 个项目${delSpreadHtml}`;
            $("#drvDelSummary").innerHTML = `确定删除 ${label}？<br><span class="hint">文件将移入 115 回收站，可在 115 官方客户端恢复。</span>${dirsHtml}`;
            const strmCnt = Number((pv.local && pv.local.strm) || 0);
            if (strmCnt > 0) {
                const byM = (pv.local && pv.local.by_mapping) || {};
                const detail = Object.keys(byM).map((k) => `${esc(k)} (${byM[k]})`).join("、");
                $("#drvDelImpact").innerHTML = `将同步删除本地 <b>${fmtNum(strmCnt)}</b> 个 STRM 文件${detail ? `（所属映射：${detail}）` : ""}，并精准通知 Emby 移除。`;
                $("#drvDelImpact").style.display = "block";
            }
            if (pv.need_typed || needMassConfirm) {
                D.delExpectText = items.length === 1 ? items[0].name : "DELETE";
                const reasonTxt = pv.need_typed ? "影响本地 STRM 数量超过安全阈值" : `单次删除超过 500 项（共 ${fmtNum(items.length)} 项）`;
                $("#drvDelTypedLabel").innerHTML = `${reasonTxt}，请手动输入 <code>${esc(D.delExpectText)}</code> 确认：`;
                $("#drvDelTypedBox").style.display = "block";
                $("#drvDelSubmit").disabled = true;
            } else { $("#drvDelSubmit").disabled = false; }
        } catch (e) {
            $("#drvDelSummary").innerHTML = `<span style="color:var(--danger)">预检失败：${esc(e.message)}</span>`;
        }
    }

    async function submitDelete() {
        if (!D.delFids.length) return;
        const typed = $("#drvDelTypedInput").value.trim();
        if (D.delExpectText && typed !== D.delExpectText) { toast("确认文本不匹配", "err"); return; }
        const btn = $("#drvDelSubmit");
        btn.disabled = true;
        if (D.delMode === "p115_delete") {
            try {
                const r = await api(`/api/p115/${D.src.p115Id}/delete`, { body: { fids: D.delFids, from_cid: D.delFromCid } });
                dropSnapForFids(D.delFids);
                dropPermSnap(curProvKey(), D.delFromCid);
                D.delFids.forEach((f) => { D.dirSizes.delete(dirSizeKey(f)); });
                clearSelectionForFids(D.delFids);
                $("#drvDeleteModal").classList.remove("show");
                dropLiveCaches();
                toast(`已移入 115 回收站（${(r.cloud && r.cloud.done && r.cloud.done.length) || 0} 项）`, "ok");
                if (!afterFilterWrite({ removedIds: (r.cloud && r.cloud.done) || D.delFids })) fetchPage({ silent: true });
            } catch (e) { toast(e.message, "err"); }
            finally { btn.disabled = false; }
            return;
        }
        if (D.delMode === "mount_delete") {
            try {
                const r = await api(`/api/mounts/${D.src.mountId}/delete`, { body: { paths: D.delFids } });
                clearSelectionForFids(D.delFids);
                $("#drvDeleteModal").classList.remove("show");
                dropLiveCaches();
                toast(`已删除 ${(r.done || []).length} 项${(r.failed && r.failed.length) ? `（失败 ${r.failed.length} 项）` : ""}`, (r.failed && r.failed.length) ? "err" : "ok");
                afterFilterWrite({});
                fetchPage({ silent: true });
            } catch (e) { toast(e.message, "err"); }
            finally { btn.disabled = false; }
            return;
        }
        try {
            const confirmLocal = Number((D.delPreview && D.delPreview.local && D.delPreview.local.strm) || 0);
            if (D.delMode === "move_out") { await executeMove(D.delFids, D.delDstCid, confirmLocal, typed, D.delFromCid); return; }
            const r = await api("/api/drive/delete", { body: { fids: D.delFids, from_cid: D.delFromCid, confirm_local: confirmLocal, confirm_text: typed } });
            dropSnapForFids(D.delFids);
            dropPermSnap("115", D.delFromCid);
            clearSelectionForFids(D.delFids);
            $("#drvDeleteModal").classList.remove("show");
            dropLiveCaches();
            D.delFids.forEach((f) => { D.dirSizes.delete(dirSizeKey(f)); });
            if (r.local && r.local.state === "queued" && r.op_id) pollLocalOp(r.op_id);
            else toast(`已移入 115 回收站（${(r.cloud && r.cloud.done && r.cloud.done.length) || 0} 项）`, "ok");
            const failN = (r.cloud && r.cloud.failed && r.cloud.failed.length) || 0;
            if (!afterFilterWrite({ removedIds: (r.cloud && r.cloud.done) || D.delFids })) fetchPage({ silent: true });
        } catch (e) { toast(e.message, "err"); }
        finally { btn.disabled = false; }
    }

    // ============================================================ 键盘快捷键系统（仅在 #page-drive 活跃且无弹窗/输入焦点时触发）
    function isDriveShortcutActive(ev) {
        const pg = $("#page-drive");
        if (!pg || !pg.classList.contains("active")) return false;
        if (isAnySubPaneActive()) return false;
        if ($(".modal.show")) return false;
        if (ev.isComposing) return false;
        const t = ev.target;
        if (t) {
            if (t.isContentEditable) return false;
            if (t.tagName === "TEXTAREA" || t.tagName === "SELECT") return false;
            if (t.tagName === "INPUT") {
                const tp = String(t.type || "text").toLowerCase();
                if (!["checkbox", "radio", "button", "submit"].includes(tp)) return false;
            }
        }
        return true;
    }

    // vertical：网格视图按行跳到上 / 下一行；targetIdx：直接跳转到指定序号（Home/End/PageUp/PageDown）
    function moveFocusBy(delta, extend, vertical, targetIdx) {
        const rows = selectableItems();
        if (!rows.length) return;
        let idx = rows.findIndex((x) => x.id === D.focusFid);
        if (targetIdx !== undefined && targetIdx !== null) {
            idx = Math.max(0, Math.min(rows.length - 1, targetIdx));
        } else if (idx < 0) {
            idx = delta > 0 ? 0 : rows.length - 1;
        } else if (vertical) {
            idx = Math.max(0, window.HubViews.gridVerticalIndex($("#drvGridBody"), idx, delta));
        } else {
            // 到末行再按 ↓ 视为一次真实用户滚动手势，允许触发 live 触底加载
            if (delta > 0 && idx === rows.length - 1 && isMainScroll() && D.win.hasMore) {
                markMainUserGesture();
                appendMainNextPage({ manual: false });
            }
            idx = Math.max(0, Math.min(rows.length - 1, idx + delta));
        }
        const it = rows[idx];
        if (extend) {
            const aIdx = rows.findIndex((x) => x.id === (D.lastAnchorFid || D.focusFid));
            const from = aIdx >= 0 ? aIdx : idx;
            const [lo, hi] = from <= idx ? [from, idx] : [idx, from];
            D.selected.clear();
            for (let i = lo; i <= hi; i++) D.selected.add(rows[i].id);
            if (!D.lastAnchorFid) D.lastAnchorFid = rows[from].id;
            D.focusFid = it.id;
        } else {
            D.selected.clear();
            D.focusFid = it.id;
            D.lastAnchorFid = it.id;
        }
        syncRowSelectionUI();
        renderActionState();
        scrollMainToItemId(it.id);
    }

    function handleDriveKeydown(ev) {
        if (!isDriveShortcutActive(ev)) return;
        const mod = ev.ctrlKey || ev.metaKey;
        const k = ev.key;

        if (mod && ev.shiftKey && !ev.altKey) {
            if (k === "1" || k === "!" || ev.code === "Digit1") { ev.preventDefault(); setViewMode("list"); return; }
            if (k === "2" || k === "@" || ev.code === "Digit2") { ev.preventDefault(); setViewMode("grid"); return; }
            if (k === "3" || k === "#" || ev.code === "Digit3") { ev.preventDefault(); setViewMode("columns"); return; }
        }
        if (k === "?" || (k === "/" && ev.shiftKey)) {
            ev.preventDefault();
            $("#drvKeysModal").classList.add("show");
            return;
        }
        if (ev.altKey && !mod) {
            if (k === "t" || k === "T") { ev.preventDefault(); openNewTab(); return; }
            if (k === "w" || k === "W") { ev.preventDefault(); closeTab(D.activeTabId); return; }
            if (k === "f" || k === "F") { ev.preventDefault(); toggleFlat(); return; }
            if (k === "c" || k === "C") {
                const ctx = buildActionCtx();
                const a = actionById("copy");
                if (a && a.provs.includes(ctx.prov) && a.enabled(ctx)) { ev.preventDefault(); a.run(ctx); }
                return;
            }
            if (k === "m" || k === "M") {
                const ctx = buildActionCtx();
                const a = actionById("move");
                if (a && a.provs.includes(ctx.prov) && a.enabled(ctx)) { ev.preventDefault(); a.run(ctx); }
                return;
            }
            if (k === "ArrowUp") { ev.preventDefault(); goParentDir(); return; }
            if (/^[1-9]$/.test(k)) {
                const idx = Number(k) - 1;
                if (D.tabs[idx]) { ev.preventDefault(); switchTab(D.tabs[idx].id); }
                return;
            }
        }
        if (mod && !ev.altKey) {
            if (k === "1" || k === "2") {
                // PWA / 应用窗口模式下支持 Ctrl+1 复制、Ctrl+2 移动（普通浏览器标签页若拦截则推荐用 Alt+C / Alt+M 或 F5 / F6）
                const ctx = buildActionCtx();
                const a = actionById(k === "1" ? "copy" : "move");
                if (a && a.provs.includes(ctx.prov) && a.enabled(ctx)) { ev.preventDefault(); a.run(ctx); }
                return;
            }
            if (k === "a" || k === "A") {
                ev.preventDefault();
                selectAllVisible();
                return;
            }
            const selTxt = window.getSelection ? String(window.getSelection()) : "";
            if (!selTxt && (k === "c" || k === "C" || k === "x" || k === "X")) {
                const ctx = buildActionCtx();
                if (isAny115() && ctx.n > 0) {
                    ev.preventDefault();
                    copyToClip(k.toLowerCase() === "x" ? "cut" : "copy", ctx.items);
                }
                return;
            }
            if (!selTxt && (k === "v" || k === "V")) {
                if (D.clip && isAny115() && !isVirtualList(D)) {
                    ev.preventDefault();
                    pasteFromClip();
                }
                return;
            }
        }
        if (mod || ev.altKey) return;

        if (ev.shiftKey && (k === "F" || k === "f")) {
            ev.preventDefault();
            const fb = $("#drvFilterBtn");
            if (isFilterBlockedRoot(D)) {
                toast("115 根目录不支持全盘递归筛选，请先进入子目录", "info");
                return;
            }
            if (fb) {
                openFilterPopover(fb, {
                    currentFilter: D.fileFilter,
                    hint: (isGD() && !D.treeCached) ? "仅当前文件夹" : "当前目录及子目录",
                    onPick: applyMainFilter,
                });
            }
            return;
        }

        if (k === "Escape") {
            if (closeFilterPop()) return;
            closeCtxMenu(); closeMoreMenu(); closeTabCtxMenu();
            if (window.HubViews) window.HubViews.closeViewPop();
            if (D.selected.size > 0 || D.focusFid) {
                D.selected.clear(); D.focusFid = ""; closeInspector(); syncRowSelectionUI(); renderActionState();
            }
            return;
        }
        const vm = effectiveViewMode();
        if (vm === "columns" && window.HubViews && window.HubViews.handleColKeydown(ev)) return;
        if (vm === "grid") {
            if (k === "ArrowRight") { ev.preventDefault(); moveFocusBy(1, ev.shiftKey); return; }
            if (k === "ArrowLeft") { ev.preventDefault(); moveFocusBy(-1, ev.shiftKey); return; }
            if (k === "ArrowDown") {
                ev.preventDefault();
                moveFocusBy(1, ev.shiftKey, true);
                return;
            }
            if (k === "ArrowUp") {
                ev.preventDefault();
                moveFocusBy(-1, ev.shiftKey, true);
                return;
            }
        }
        if (k === "ArrowDown") { ev.preventDefault(); moveFocusBy(1, ev.shiftKey); return; }
        if (k === "ArrowUp") { ev.preventDefault(); moveFocusBy(-1, ev.shiftKey); return; }
        if (k === "Home") { ev.preventDefault(); moveFocusBy(0, ev.shiftKey, false, 0); return; }
        if (k === "End") {
            ev.preventDefault();
            const rowsE = selectableItems();
            if (rowsE.length) moveFocusBy(0, ev.shiftKey, false, rowsE.length - 1);
            return;
        }
        if (k === "PageDown" || k === "PageUp") {
            ev.preventDefault();
            if (k === "PageDown") markMainUserGesture();
            const wrap = $("#drvTblWrap");
            const step = Math.max(5, Math.floor(((wrap && wrap.clientHeight) || 480) / 38) - 2);
            moveFocusBy(k === "PageDown" ? step : -step, ev.shiftKey);
            return;
        }
        if ((k === "ArrowRight" || k === "ArrowLeft") && D.focusFid) {
            const fit = findItem(D.focusFid);
            if (fit) {
                ev.preventDefault();
                if (k === "ArrowRight") {
                    if (fit.is_dir) toggleExpand(fit.id, true);
                } else if (fit.is_dir && D.expanded.has(fit.id)) {
                    toggleExpand(fit.id, false);
                } else if (Array.isArray(fit._relNodes) && fit._relNodes.length) {
                    // 在子行上按 ← 跳回其父文件夹行
                    const pid = fit._relNodes[fit._relNodes.length - 1].cid;
                    D.selected.clear();
                    D.focusFid = pid;
                    D.lastAnchorFid = pid;
                    syncRowSelectionUI();
                    renderActionState();
                    const ptr = $(`#drvTbody tr[data-fid="${CSS.escape(pid)}"]`);
                    if (ptr) ptr.scrollIntoView({ block: "nearest" });
                }
            }
            return;
        }
        if (k === "Backspace") { ev.preventDefault(); goParentDir(); return; }

        const ctx = buildActionCtx();
        const runIf = (id) => {
            const a = actionById(id);
            if (a && a.provs.includes(ctx.prov) && a.enabled(ctx)) { ev.preventDefault(); a.run(ctx); }
        };
        if (k === "Enter") runIf("open");
        else if (k === "F2") runIf("rename");
        else if (k === "F5" && ctx.n > 0) runIf("copy");
        else if (k === "F6" && ctx.n > 0) runIf("move");
        else if (k === "Delete") runIf("delete");
        else if (k === "i" || k === "I") runIf("info");
        else if ((k === "s" || k === "S") && !ev.shiftKey) runIf("star");
        else if ((k === "m" || k === "M") && ev.shiftKey) runIf("compare");
        else if (k === "m" || k === "M") runIf("mediainfo");
        else if ((k === "n" || k === "N") && ev.shiftKey) runIf("mkdir");
    }

    // Directory Opus 风格悬停说明浮层（支持标题、快捷键徽标、描述与状态提示）
    function bindOpusTooltips() {
        let tipEl = $("#opusTooltip");
        if (!tipEl) {
            tipEl = document.createElement("div");
            tipEl.id = "opusTooltip";
            tipEl.className = "opus-tip";
            tipEl.setAttribute("role", "tooltip");
            document.body.appendChild(tipEl);
        }
        let timer = null;
        let curTarget = null;
        const hide = () => {
            if (timer) { clearTimeout(timer); timer = null; }
            curTarget = null;
            tipEl.classList.remove("show");
        };
        const renderAndPos = (el) => {
            const title = el.dataset.tipTitle || "";
            if (!title) { hide(); return; }
            const key = el.dataset.tipKey || "";
            const desc = el.dataset.tipDesc || "";
            const note = el.dataset.tipNote || "";
            let html = `<div class="opus-tip-h"><span>${esc(title)}</span>${key ? `<kbd class="opus-tip-k">${esc(key)}</kbd>` : ""}</div>`;
            if (desc) html += `<div class="opus-tip-d">${esc(desc)}</div>`;
            if (note) html += `<div class="opus-tip-n"><span class="opus-tip-ni">i</span><span>${esc(note)}</span></div>`;
            tipEl.innerHTML = html;
            tipEl.style.left = "-9999px";
            tipEl.style.top = "-9999px";
            tipEl.classList.add("show");
            const r = el.getBoundingClientRect();
            const tw = tipEl.offsetWidth || 220;
            const th = tipEl.offsetHeight || 60;
            let left = r.right - tw;
            if (left < 10) left = Math.max(10, r.left);
            if (left + tw > window.innerWidth - 10) left = Math.max(10, window.innerWidth - tw - 10);
            let top = r.bottom + 8;
            if (top + th > window.innerHeight - 10) top = Math.max(10, r.top - th - 8);
            tipEl.style.left = `${Math.round(left)}px`;
            tipEl.style.top = `${Math.round(top)}px`;
        };
        const host = $("#drvTabsBar");
        if (!host) return;
        host.addEventListener("pointerover", (ev) => {
            const btn = ev.target.closest("[data-tip-title]");
            if (!btn || btn === curTarget) return;
            if (timer) { clearTimeout(timer); timer = null; }
            curTarget = btn;
            timer = setTimeout(() => {
                timer = null;
                if (curTarget === btn && document.body.contains(btn)) renderAndPos(btn);
            }, 150);
        });
        host.addEventListener("pointerout", (ev) => {
            if (!curTarget) return;
            const rel = ev.relatedTarget;
            if (rel && curTarget.contains(rel)) return;
            hide();
        });
        host.addEventListener("pointerdown", hide);
        window.addEventListener("scroll", hide, true);
        window.addEventListener("blur", hide);
    }

    // ============================================================ 事件绑定
    function bindDrive() {
        bindOpusTooltips();
        $("#drvRailToggle").onclick = () => $("#drvShell").classList.toggle("rail-open");
        $("#drvAddCloudBtn").onclick = () => { if (window.HubClouds) window.HubClouds.openAddPicker(); };
        $("#drvKeysBtn").onclick = () => $("#drvKeysModal").classList.add("show");
        $("#drvScrollSeg")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-smode]");
            if (b && !b.disabled) setScrollMode(b.dataset.smode);
        });
        $("#drvTopBtn")?.addEventListener("click", () => {
            const wrap = $("#drvTblWrap");
            const shell = $("#drvShell");
            if (wrap && shell && (shell.classList.contains("vp-fixed") || shell.classList.contains("dual-on"))) {
                wrap.scrollTo({ top: 0, behavior: "smooth" });
            } else {
                window.scrollTo({ top: 0, behavior: "smooth" });
            }
        });
        $("#drvBotBtn")?.addEventListener("click", () => {
            const wrap = $("#drvTblWrap");
            const shell = $("#drvShell");
            if (wrap && shell && (shell.classList.contains("vp-fixed") || shell.classList.contains("dual-on"))) {
                wrap.scrollTo({ top: wrap.scrollHeight, behavior: "smooth" });
            } else {
                window.scrollTo({ top: document.documentElement.scrollHeight, behavior: "smooth" });
            }
        });
        const _mainWrap = $("#drvTblWrap");
        if (_mainWrap) {
            let _navRaf = 0;
            _mainWrap.addEventListener("scroll", () => {
                if (_navRaf) return;
                _navRaf = requestAnimationFrame(() => { _navRaf = 0; syncMainFloatNav(); });
            }, { passive: true });
            _mainWrap.addEventListener("wheel", markMainUserGesture, { passive: true });
            _mainWrap.addEventListener("touchmove", markMainUserGesture, { passive: true });
            _mainWrap.addEventListener("pointerdown", (ev) => {
                // 点击滚动条轨道/滑块拖动视为真实用户滚动手势
                if (_mainWrap.clientWidth > 0 && ev.offsetX >= _mainWrap.clientWidth - 20) markMainUserGesture();
            }, { passive: true });
        }
        window.addEventListener("scroll", () => {
            const pg = $("#page-drive");
            if (pg && pg.classList.contains("active")) syncMainFloatNav();
        }, { passive: true });
        const _handleMainTailClick = (ev) => {
            const tb = ev.target.closest("button[data-vstail]");
            if (!tb) return;
            ev.stopPropagation();
            if (tb.dataset.vstail === "reload") {
                dropPageMem(curProvKey(), folderIdOfView(D));
                fetchPage({ keepSel: true, skipMem: true });
            } else if (tb.dataset.vstail === "more") {
                appendMainNextPage({ manual: true });
            }
        };
        document.addEventListener("visibilitychange", () => {
            if (!document.hidden && isMainScroll() && D.win.origin === "local" && D.win.hasMore && !D.win.filling && D.win.state === "idle") {
                startMainLocalFill();
            }
        });
        $("#drvTbody")?.addEventListener("click", _handleMainTailClick);
        $("#drvGridBody")?.addEventListener("click", _handleMainTailClick);
        $("#drvScrollStatus")?.addEventListener("click", _handleMainTailClick);
        if (typeof ResizeObserver === "function") {
            const ro = new ResizeObserver(() => measureDriveViewport());
            ["#drvActRow", "#dpDiffBar", "#drvScopeBanner", "#drvSearchBanner", "#drvCooldownBanner"].forEach((sel) => {
                const el = $(sel);
                if (el) ro.observe(el);
            });
        }
        if (window.HubScroll && window.HubScroll.createColResizer) {
            D.colResizer = window.HubScroll.createColResizer({
                tableEl: $("#drvTblWrap .drv-tbl"),
                wrapEl: $("#drvTblWrap"),
                storageKey: "hub115_drv_cols_main_v1",
                defaults: { chk: 38, name: 0, rapid: 58, size: 108, type: 96, time: 132, act: 44 },
                onResetNotice: (msg) => toast(msg, "info"),
            });
        }
        window.addEventListener("resize", () => measureDriveViewport(), { passive: true });
        $("#drvViewGrp")?.addEventListener("click", (ev) => {
            const vb = ev.target.closest("button[data-vmode]");
            if (vb) {
                setViewMode(vb.dataset.vmode);
                return;
            }
            const ob = ev.target.closest("#drvViewOptsBtn");
            if (ob && window.HubViews) {
                if (window.HubRecycle && window.HubRecycle.isActive && window.HubRecycle.isActive()) {
                    window.HubViews.openViewOptsPopover(ob, {
                        owner: "recycle",
                        size: window.HubViews.getSpecialSize(),
                        canSort: false,
                        onSize: (s) => window.HubRecycle.setGridSize && window.HubRecycle.setGridSize(s),
                    });
                } else if (window.HubLinks && window.HubLinks.isActive && window.HubLinks.isActive()) {
                    window.HubViews.openViewOptsPopover(ob, {
                        owner: "links",
                        size: window.HubViews.getSpecialSize(),
                        canSort: false,
                        onSize: (s) => window.HubLinks.setGridSize && window.HubLinks.setGridSize(s),
                    });
                } else {
                    window.HubViews.openViewOptsPopover(ob, {
                        owner: "main",
                        size: D.gridSize,
                        canSort: !D.searchMode,
                        order: D.order,
                        asc: D.asc,
                        isGD: isGD(),
                        onSize: setGridSize,
                        onSort: applyMainSort,
                    });
                }
            }
        });
        if (window.HubViews) window.HubViews.bindColumnsEvents();
        $("#drvTabAddBtn").onclick = () => openNewTab();
        $("#drvGdRapidCurBtn").onclick = () => {
            if (!isGD()) return;
            const fid = D.src.folderId || "root";
            if (["__shared_with_me__", "__starred__"].includes(fid)) return;
            const curName = (D.path && D.path.length) ? D.path[D.path.length - 1].name : "当前目录";
            triggerRapid([{ id: fid, name: curName, is_dir: true }], { defaultSyncMode: "sync", defaultDirMode: "contents" });
        };

        // 多目录标签栏事件
        $("#drvTabs").addEventListener("click", (ev) => {
            const x = ev.target.closest("[data-tabclose]");
            if (x) { ev.stopPropagation(); closeTab(Number(x.dataset.tabclose)); return; }
            const t = ev.target.closest(".drv-tab[data-tabid]");
            if (t) switchTab(Number(t.dataset.tabid));
        });
        $("#drvTabs").addEventListener("auxclick", (ev) => {
            if (ev.button !== 1) return;
            const t = ev.target.closest(".drv-tab[data-tabid]");
            if (t) { ev.preventDefault(); closeTab(Number(t.dataset.tabid)); }
        });
        $("#drvTabs").addEventListener("contextmenu", (ev) => {
            const t = ev.target.closest(".drv-tab[data-tabid]");
            if (!t) return;
            ev.preventDefault();
            openTabCtxMenu(Number(t.dataset.tabid), ev.clientX, ev.clientY);
        });
        $("#drvTabCtxMenu").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-tabact]");
            if (!b || b.disabled) return;
            const tid = Number($("#drvTabCtxMenu").dataset.tabid || 0);
            closeTabCtxMenu();
            if (b.dataset.tabact === "show_dual") {
                if (window.HubDual && typeof window.HubDual.showTabInDual === "function") {
                    window.HubDual.showTabInDual(tid);
                }
            }
            else if (b.dataset.tabact === "move_other_pane") {
                if (window.HubDual && typeof window.HubDual.moveTabToOtherPane === "function") {
                    window.HubDual.moveTabToOtherPane(tid);
                }
            }
            else if (b.dataset.tabact === "dup_other_pane") {
                if (window.HubDual && typeof window.HubDual.dupTabToOtherPane === "function") {
                    window.HubDual.dupTabToOtherPane(tid);
                }
            }
            else if (b.dataset.tabact === "close") closeTab(tid);
            else if (b.dataset.tabact === "close_other") closeOtherTabs(tid);
            else if (b.dataset.tabact === "dup") {
                const tab = D.tabs.find((x) => x.id === tid);
                if (tab) {
                    const dualOn = !!(window.HubDual && window.HubDual.isDual && window.HubDual.isDual());
                    if (dualOn && (tab.pane === "b" ? "b" : "a") !== curMainSlot() && window.HubDual.dupTabInDual) {
                        window.HubDual.dupTabInDual(tid);
                        return;
                    }
                    const v = tab.id === D.activeTabId ? snapshotCurrentView() : tab.view;
                    const vk = (v.src && v.src.kind) || "115";
                    const pOpt = { pane: tab.pane === "b" ? "b" : "a" };
                    if (vk === "gd") openNewTab({ kind: "gd", driveId: v.src.driveId, corpus: v.src.corpus, sharedDriveId: v.src.sharedDriveId, folderId: v.src.folderId, path: v.path }, pOpt);
                    else if (vk === "p115") openNewTab({ kind: "p115", p115Id: v.src.p115Id, p115Cid: v.src.p115Cid || v.cid || "0", path: v.path }, pOpt);
                    else if (vk === "mount") openNewTab({ kind: "mount", mountId: v.src.mountId, mountKind: v.src.mountKind, mountPath: v.src.mountPath || "", mountReadOnly: !!v.src.mountReadOnly, path: v.path }, pOpt);
                    else openNewTab({ kind: "115", cid: v.cid, path: v.path }, pOpt);
                }
            }
        });

        // 顶部常驻操作栏委托
        $("#drvActBar").addEventListener("click", (ev) => {
            if (ev.target.closest("#drvSelClearBtn")) {
                D.selected.clear(); D.focusFid = ""; closeInspector(); renderTable(); renderActionState();
                return;
            }
            if (ev.target.closest("#drvClipPasteBtn")) { pasteFromClip(); return; }
            const moreB = ev.target.closest("#drvMoreBtn");
            if (moreB) { ev.stopPropagation(); openMoreMenu(moreB); return; }
            const b = ev.target.closest("button[data-abact]");
            if (!b || b.disabled) return;
            const a = actionById(b.dataset.abact);
            const ctx = buildActionCtx();
            if (a && a.enabled(ctx)) a.run(ctx);
        });

        $("#drvMoreMenu").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-mact]");
            if (!b || b.disabled) return;
            const id = b.dataset.mact;
            closeMoreMenu();
            if (id === "paste") { pasteFromClip(); return; }
            const a = actionById(id);
            const ctx = buildActionCtx();
            if (a && a.enabled(ctx)) a.run(ctx);
        });

        // 快捷入口侧栏点击与删除
        $("#drvPinList").addEventListener("click", async (ev) => {
            const del = ev.target.closest("[data-pindel]");
            if (del) {
                ev.stopPropagation();
                try {
                    const r = await api("/api/drive/pins", { body: { action: "remove", id: Number(del.dataset.pindel) } });
                    D.pins = r.pins || [];
                    renderPins();
                    toast("已移除快捷入口", "info");
                } catch (e) { toast(e.message, "err"); }
                return;
            }
            const item = ev.target.closest(".drv-pin-item[data-pinid]");
            if (!item) return;
            const pin = D.pins.find((p) => p.id === Number(item.dataset.pinid));
            if (pin) jumpToPin(pin);
        });

        // 多云列表点击与配置齿轮
        $("#drvCloudList").addEventListener("click", (ev) => {
            const gear = ev.target.closest("button[data-clcfg]");
            if (gear) {
                ev.stopPropagation();
                if (gear.dataset.clcfg === "115") toggleAccPop(gear);
                else if (gear.dataset.clcfg === "p115") {
                    toggleP115AccPop(gear, Number(gear.dataset.p115id));
                } else if (gear.dataset.clcfg === "mount" && window.HubClouds) {
                    const mo = window.HubClouds.getMount(Number(gear.dataset.mtid));
                    window.HubClouds.openMountModal(mo ? mo.kind : "local", Number(gear.dataset.mtid));
                } else if (window.HubClouds) window.HubClouds.openGDriveModal(Number(gear.dataset.clid));
                return;
            }
            const item = ev.target.closest(".drv-cloud-item");
            if (!item) return;
            if (item.dataset.clsrc === "115") switchSource({ kind: "115" });
            else if (item.dataset.clsrc === "p115") switchSource({ kind: "p115", p115Id: Number(item.dataset.p115id), p115Cid: "0" });
            else if (item.dataset.clsrc === "mount") switchSource({ kind: "mount", mountId: Number(item.dataset.mtid) });
            else switchSource({ kind: "gd", driveId: Number(item.dataset.clid) });
        });

        // 拖拽文件直接上传到当前 115 / 挂载目录
        const tblWrap = $("#drvTblWrap");
        if (tblWrap) {
            tblWrap.addEventListener("dragover", (ev) => {
                if (isGD() || isP115() || isMountRO()) return;
                if (!ev.dataTransfer || !Array.from(ev.dataTransfer.types || []).includes("Files")) return;
                ev.preventDefault();
                tblWrap.classList.add("drag-over");
            });
            tblWrap.addEventListener("dragleave", (ev) => {
                if (ev.target === tblWrap || !tblWrap.contains(ev.relatedTarget)) tblWrap.classList.remove("drag-over");
            });
            tblWrap.addEventListener("drop", (ev) => {
                tblWrap.classList.remove("drag-over");
                if (isGD() || isP115() || isMountRO()) return;
                if (!ev.dataTransfer || !ev.dataTransfer.files || !ev.dataTransfer.files.length) return;
                ev.preventDefault();
                enqueueUploads(ev.dataTransfer.files);
            });
        }

        // GD 导航事件
        $("#drvGdSpaces").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-gdspace]");
            if (!b) return;
            const sp = b.dataset.gdspace;
            D.src.corpus = sp;
            D.src.sharedDriveId = "";
            D.src.folderId = sp === "shared_with_me" ? "__shared_with_me__" : (sp === "starred" ? "__starred__" : "root");
            D.src.pageToken = ""; D.src.tokenStack = []; D.src.nextPageToken = "";
            highlightGdSpaces();
            fetchPage();
        });
        $("#drvGdSharedToggle").onclick = () => {
            const next = $("#drvGdSharedList").classList.contains("collapsed");
            $("#drvGdSharedToggle").classList.toggle("collapsed", !next);
            $("#drvGdSharedToggle").setAttribute("aria-expanded", next ? "true" : "false");
            $("#drvGdSharedList").classList.toggle("collapsed", !next);
        };
        $("#drvGdSharedList").addEventListener("click", (ev) => {
            if (ev.target.closest("#drvGdSharedMore")) {
                if (D.src.gdSharedNext) loadGdRoots(D.src.driveId, { pageToken: D.src.gdSharedNext }).catch((e) => toast(e.message, "err"));
                return;
            }
            const b = ev.target.closest("button[data-gdsd]");
            if (!b) return;
            const sdid = b.dataset.gdsd;
            D.src.corpus = "shared_drive";
            D.src.sharedDriveId = sdid;
            D.src.folderId = sdid;
            D.src.pageToken = ""; D.src.tokenStack = []; D.src.nextPageToken = "";
            highlightGdSpaces();
            fetchPage();
        });
        const jumpGdById = () => {
            const raw = $("#drvGdJumpInp").value.trim();
            if (!raw) return;
            D.src.corpus = "folder";
            D.src.sharedDriveId = "";
            D.src.folderId = raw;
            D.src.pageToken = ""; D.src.tokenStack = []; D.src.nextPageToken = "";
            fetchPage();
        };
        $("#drvGdJumpBtn").onclick = jumpGdById;
        $("#drvGdJumpInp").addEventListener("keydown", (ev) => { if (ev.key === "Enter") jumpGdById(); });

        // 115 账号浮窗与映射目录
        $("#drvProvBtn").onclick = (ev) => {
            ev.stopPropagation();
            if (isP115()) toggleP115AccPop($("#drvProvBtn"), D.src.p115Id);
            else toggleAccPop($("#drvProvBtn"));
        };
        $("#drvAccPop").addEventListener("click", async (ev) => {
            const pRef = ev.target.closest("[data-p115ref]");
            if (pRef) {
                const aid = Number(pRef.dataset.p115ref);
                pRef.innerHTML = ic("refresh", "spin");
                try {
                    const res = await api("/api/p115-accounts/test", { body: { id: aid } });
                    if (window.HubClouds) await window.HubClouds.loadDrives().catch(() => {});
                    renderCloudList();
                    renderP115AccPop(aid);
                    toast(res.ok ? "已刷新账号、VIP 与网盘空间" : ("刷新失败：" + (res.error || "")), res.ok ? "ok" : "err");
                } catch (e) {
                    toast(e.message, "err");
                    renderP115AccPop(aid);
                }
                return;
            }
            const pCfg = ev.target.closest("[data-p115cfg]");
            if (pCfg) {
                $("#drvAccPop").classList.remove("show");
                if (window.HubClouds && window.HubClouds.openP115Modal) {
                    window.HubClouds.openP115Modal(Number(pCfg.dataset.p115cfg));
                }
                return;
            }
            const refBtn = ev.target.closest("#drvAccRefBtn");
            if (refBtn) {
                refBtn.disabled = true;
                toast("正在刷新主账号、VIP 与网盘空间…", "info");
                try { await api("/api/master/verify", { body: {} }); await loadShortcuts(); toast("主账号信息与空间已刷新", "ok"); }
                catch (e) { toast(e.message, "err"); }
                finally { refBtn.disabled = false; }
                return;
            }
            const b = ev.target.closest("button[data-accact]");
            if (!b) return;
            $("#drvAccPop").classList.remove("show");
            if (b.dataset.accact === "relogin") openMasterModal("work");
            else if (b.dataset.accact === "auth") openMasterModal("auth");
            else if (b.dataset.accact === "pool") go("pool");
        });

        $("#drvRootShortcut").onclick = () => enterDir("0");
        const starShortcut = $("#drvStarShortcut");
        if (starShortcut) starShortcut.onclick = () => enterStarView();
        const rbShortcut = $("#drvRecycleShortcut");
        if (rbShortcut) {
            rbShortcut.onclick = () => {
                if (!isAny115()) return;
                $("#drvShell").classList.remove("rail-open");
                closeCtxMenu();
                closeMoreMenu();
                closeTabCtxMenu();
                closeInspector();
                const pa = isP115() ? curP115Obj() : null;
                const lbl = isP115() ? (pa ? pa.name : `115 #${D.src.p115Id}`) : "115 主账号";
                if (window.HubRecycle) {
                    window.HubRecycle.open({
                        kind: isP115() ? "p115" : "115",
                        p115Id: isP115() ? D.src.p115Id : 0,
                        label: lbl,
                    });
                }
            };
        }
        const open115SubPane = (mode) => {
            if (!isAny115()) return;
            $("#drvShell").classList.remove("rail-open");
            closeCtxMenu();
            closeMoreMenu();
            closeTabCtxMenu();
            closeInspector();
            const pa = isP115() ? curP115Obj() : null;
            const lbl = isP115() ? (pa ? pa.name : `115 #${D.src.p115Id}`) : "115 主账号";
            if (window.HubLinks && typeof window.HubLinks.open === "function") {
                window.HubLinks.open(mode, {
                    kind: isP115() ? "p115" : "115",
                    p115Id: isP115() ? D.src.p115Id : 0,
                    label: lbl,
                });
            }
        };
        const offShortcut = $("#drvOfflineShortcut");
        if (offShortcut) offShortcut.onclick = () => open115SubPane("offline");
        const shShortcut = $("#drvShareShortcut");
        if (shShortcut) shShortcut.onclick = () => open115SubPane("share");
        const rcShortcut = $("#drvRecvShortcut");
        if (rcShortcut) rcShortcut.onclick = () => open115SubPane("received");
        const syncMapsOpen = (open) => {
            $("#drvMapsToggle").classList.toggle("collapsed", !open);
            $("#drvMapsToggle").setAttribute("aria-expanded", open ? "true" : "false");
            $("#drvMapList").classList.toggle("collapsed", !open);
        };
        syncMapsOpen(localStorage.getItem("hub115_drv_maps_open") === "1");
        $("#drvMapsToggle").onclick = () => {
            const next = $("#drvMapList").classList.contains("collapsed");
            localStorage.setItem("hub115_drv_maps_open", next ? "1" : "0");
            syncMapsOpen(next);
        };
        $("#drvMapList").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-cid]");
            if (b && b.dataset.cid) enterDir(b.dataset.cid);
        });
        $("#drvCrumb").addEventListener("click", (ev) => {
            const stSort = ev.target.closest("button[data-starsort]");
            if (stSort && D.starMode) {
                if (D.order === "star_time") D.asc = !D.asc;
                else { D.order = "star_time"; D.asc = false; }
                D.page = 1;
                fetchPage();
                return;
            }
            const b = ev.target.closest("button[data-crumb]");
            if (b && !b.classList.contains("cur")) enterDir(b.dataset.crumb);
        });

        // 详情面板
        $("#drvInfoToggleBtn").onclick = () => {
            if (D.insOpen) { closeInspector(); return; }
            pruneHiddenSelection();
            renderActionState();
            const effSel = selectedEffectiveItems();
            if (effSel.length > 1) {
                D.insOpen = true; $("#drvInspector").classList.add("show"); $("#drvShell")?.classList.add("ins-open");
                const ib = $("#drvInfoToggleBtn");
                if (ib) {
                    ib.classList.add("on");
                    ib.dataset.tipTitle = "详情面板（已展开）";
                    ib.dataset.tipDesc = "点击收起右侧属性与详情面板，扩大文件列表区域";
                    ib.dataset.tipNote = "";
                }
                renderMultiInspector();
            } else {
                const curFallback = isGD()
                    ? (!["__shared_with_me__", "__starred__"].includes(D.src.folderId || "") ? (D.src.folderId || "root") : "")
                    : (D.cid !== "0" ? D.cid : "");
                const target = D.focusFid || (effSel.length === 1 ? effSel[0].id : curFallback);
                if (target) scheduleInspect(target, { immediate: true, open: true });
                else toast("单击或进入任意文件夹即可查看属性与缓存管理", "info");
            }
        };
        $("#drvInsClose").onclick = closeInspector;
        $("#drvInsRefresh").onclick = () => { if (D.insFid) scheduleInspect(D.insFid, { immediate: true, force: true, open: true }); };
        $("#drvInsBody").addEventListener("click", async (ev) => {
            const cp = ev.target.closest("[data-inscopy]");
            if (cp) { await copyText(cp.dataset.inscopy); toast("已复制到剪贴板", "ok"); return; }
            const gt = ev.target.closest("[data-insgoto]");
            if (gt) { enterDir(gt.dataset.insgoto); return; }
            const card = ev.target.closest(".drv-cache-card");
            if (card) {
                const fid = card.dataset.cpfid;
                const sv = ev.target.closest("#drvCacheSaveBtn");
                if (sv) {
                    const inp = $("#drvCacheTtlInp");
                    saveFolderCachePolicy(fid, inp ? inp.value : "").catch((e) => toast(e.message, "err"));
                    return;
                }
                const rs = ev.target.closest("#drvCacheResetBtn");
                if (rs) {
                    saveFolderCachePolicy(fid, null).catch((e) => toast(e.message, "err"));
                    return;
                }
                const pre = ev.target.closest("button[data-cpset]");
                if (pre) {
                    const v = pre.dataset.cpset;
                    saveFolderCachePolicy(fid, v === "" ? null : v).catch((e) => toast(e.message, "err"));
                }
            }
        });
        $("#drvInsBody").addEventListener("keydown", (ev) => {
            if (ev.key === "Enter" && ev.target && ev.target.id === "drvCacheTtlInp") {
                const card = ev.target.closest(".drv-cache-card");
                if (card) saveFolderCachePolicy(card.dataset.cpfid, ev.target.value).catch((e) => toast(e.message, "err"));
            }
        });

        $("#drvRefreshBtn").onclick = () => refresh();
        const flatBtn = $("#drvFlatBtn");
        if (flatBtn) flatBtn.onclick = () => toggleFlat();
        const collapseBtn = $("#drvCollapseAllBtn");
        if (collapseBtn) collapseBtn.onclick = () => collapseAll();

        // 搜索与过滤（当前页有匹配即刻显示；无匹配时自动防抖搜索，无需手动回车）
        const sInp = $("#drvSearchInp");
        const sClr = $("#drvSearchClr");
        function runSearchInput() {
            if (D.searchComposing) return;
            cancelSearchAutoTimer();
            const raw = sInp.value;
            const q = raw.trim();
            sClr.style.display = raw ? "" : "none";

            if (!q) {
                if (D.searchMode) {
                    exitCloudSearch();
                    return;
                }
                if (D.starMode) {
                    D.localFilter = "";
                    if (D.starServerFiltered) {
                        D.starServerFiltered = false;
                        D.page = 1;
                        fetchPage({ silent: true });
                    } else {
                        renderBanners();
                        renderTable();
                        renderHeadStat();
                    }
                    return;
                }
                if (isMount() && D.mountServerFiltered && !isFilterOn(D)) {
                    D.localFilter = "";
                    D.mountServerFiltered = false;
                    if (restoreSearchBaseSnap("")) {
                        syncActiveTabMeta();
                        renderAll();
                    } else {
                        D.page = 1;
                        fetchPage();
                    }
                    return;
                }
                D.localFilter = "";
                renderBanners();
                renderTable();
                renderHeadStat();
                return;
            }

            // 文件筛选模式或星标模式下搜索框仅做星标/已加载项过滤，绝不触发全盘自动云搜
            if (isFilterOn(D) || D.starMode) {
                D.localFilter = raw;
                if (D.starMode && (D.starServerFiltered || (D.win && D.win.hasMore) || Number(D.total || 0) > D.items.length)) {
                    D.starServerFiltered = true;
                    D.page = 1;
                    fetchPage({ silent: true });
                } else {
                    renderBanners();
                    renderTable();
                    renderHeadStat();
                }
                return;
            }

            if (D.searchMode && isAny115()) {
                // 自动触发的云搜在用户改回原页已有的词时，0-API 秒切回当前页过滤
                if (D.searchAutoTriggered && baseSnapHasHit(q)) {
                    if (restoreSearchBaseSnap(raw)) {
                        D.searchMode = false;
                        D.searchQ = "";
                        D.searchAutoTriggered = false;
                        syncActiveTabMeta();
                        renderAll();
                        return;
                    }
                }
                if (q === D.searchQ) return;
                const delay = (D.searchBaseSnap && D.searchBaseSnap.treeCached) || D.treeCached ? 260 : 480;
                const snapProv = curProvKey();
                const snapCid = String(D.cid || "0");
                D.searchAutoTimer = setTimeout(() => {
                    D.searchAutoTimer = null;
                    if (D.searchComposing || !isAny115()) return;
                    if (curProvKey() !== snapProv || String(D.cid || "0") !== snapCid) return;
                    const curQ = sInp.value.trim();
                    if (!curQ || curQ !== q) return;
                    D.searchQ = curQ;
                    D.page = 1;
                    fetchPage();
                }, delay);
                return;
            }

            // 普通浏览态：先在当前页（含展开项）零延迟过滤
            D.localFilter = raw;
            const hits = treeRows().filter((r) => r.it).length;
            if (hits > 0) {
                renderTable();
                renderHeadStat();
                if (isMount() && D.mountServerFiltered) {
                    const snapPath = String(D.src.mountPath || "");
                    D.searchAutoTimer = setTimeout(() => {
                        D.searchAutoTimer = null;
                        if (!isMount() || String(D.src.mountPath || "") !== snapPath) return;
                        if (sInp.value.trim() !== q) return;
                        D.page = 1;
                        fetchPage();
                    }, 320);
                }
                return;
            }

            // 当前页无命中 → 自动防抖兜底搜索
            if (isAny115()) {
                const inCooldown = D.cooldownUntil > Date.now();
                if (inCooldown && !D.treeCached) {
                    renderTable();
                    renderHeadStat();
                    return;
                }
                D.searchAutoPending = true;
                renderTable();
                renderHeadStat();
                const delay = D.treeCached ? 260 : 480;
                const snapProv = curProvKey();
                const snapCid = String(D.cid || "0");
                D.searchAutoTimer = setTimeout(() => {
                    D.searchAutoTimer = null;
                    D.searchAutoPending = false;
                    if (D.searchComposing || !isAny115()) return;
                    if (curProvKey() !== snapProv || String(D.cid || "0") !== snapCid) return;
                    const curQ = sInp.value.trim();
                    if (!curQ || curQ !== q) return;
                    captureSearchBaseSnap();
                    D.searchMode = true;
                    D.searchAutoTriggered = true;
                    D.searchQ = curQ;
                    D.page = 1;
                    fetchPage();
                }, delay);
                return;
            }

            if (isMount() && (D.total > D.items.length || D.page > 1 || D.mountServerFiltered)) {
                D.searchAutoPending = true;
                renderTable();
                renderHeadStat();
                const snapPath = String(D.src.mountPath || "");
                D.searchAutoTimer = setTimeout(() => {
                    D.searchAutoTimer = null;
                    D.searchAutoPending = false;
                    if (D.searchComposing || !isMount() || String(D.src.mountPath || "") !== snapPath) return;
                    if (sInp.value.trim() !== q) return;
                    captureSearchBaseSnap();
                    D.mountServerFiltered = true;
                    D.page = 1;
                    fetchPage();
                }, 320);
                return;
            }

            renderTable();
            renderHeadStat();
        }
        sInp.addEventListener("compositionstart", () => {
            D.searchComposing = true;
            cancelSearchAutoTimer();
        });
        sInp.addEventListener("compositionend", () => {
            D.searchComposing = false;
            runSearchInput();
        });
        sInp.addEventListener("input", runSearchInput);
        sInp.addEventListener("keydown", (ev) => {
            if (ev.key !== "Enter") return;
            cancelSearchAutoTimer();
            if (isFilterOn(D) || D.starMode) {
                D.localFilter = sInp.value;
                if (D.starMode) {
                    D.starServerFiltered = !!sInp.value.trim();
                    D.page = 1;
                    fetchPage({ silent: true });
                } else {
                    renderBanners();
                    renderTable();
                    renderHeadStat();
                }
                return;
            }
            const q = sInp.value.trim();
            if (isAny115()) {
                if (!q) { if (D.searchMode) exitCloudSearch(); return; }
                if (!D.searchMode) captureSearchBaseSnap();
                D.searchMode = true;
                D.searchAutoTriggered = false;
                D.searchQ = q;
                D.page = 1;
                fetchPage();
            } else if (isMount()) {
                if (!q) {
                    D.localFilter = "";
                    D.mountServerFiltered = false;
                    if (!restoreSearchBaseSnap("")) { D.page = 1; fetchPage(); } else { renderAll(); }
                    return;
                }
                if (!D.mountServerFiltered) captureSearchBaseSnap();
                D.localFilter = sInp.value;
                D.mountServerFiltered = true;
                D.page = 1;
                fetchPage();
            }
        });
        sClr.onclick = () => {
            cancelSearchAutoTimer();
            if (D.searchMode) { exitCloudSearch(); return; }
            if (D.starMode) {
                sInp.value = "";
                sClr.style.display = "none";
                D.localFilter = "";
                if (D.starServerFiltered) {
                    D.starServerFiltered = false;
                    D.page = 1;
                    fetchPage({ silent: true });
                } else {
                    renderBanners();
                    renderTable();
                    renderHeadStat();
                }
                return;
            }
            if (isMount() && D.mountServerFiltered) {
                sInp.value = "";
                sClr.style.display = "none";
                D.localFilter = "";
                D.mountServerFiltered = false;
                if (restoreSearchBaseSnap("")) { syncActiveTabMeta(); renderAll(); }
                else { D.page = 1; fetchPage(); }
                return;
            }
            sInp.value = "";
            sClr.style.display = "none";
            D.localFilter = "";
            renderBanners();
            renderTable();
            renderHeadStat();
        };

        // 排序
        $$("#page-drive th.drv-sort").forEach((th) => {
            th.addEventListener("click", () => {
                if (D.searchMode) return;
                const o = th.dataset.sort;
                if (isGD() && o === "file_type") return;
                if (D.order === o) D.asc = !D.asc;
                else { D.order = o; D.asc = o === "file_name"; }
                if (isGD()) { D.src.pageToken = ""; D.src.tokenStack = []; }
                else { D.page = 1; }
                fetchPage();
            });
        });

        // 全选
        $("#drvChkAll").addEventListener("change", (ev) => {
            const on = ev.target.checked;
            selectableItems().forEach((it) => { if (on) D.selected.add(it.id); else D.selected.delete(it.id); });
            syncRowSelectionUI();
            renderActionState();
            const isDualNow = !!(window.HubDual && window.HubDual.isDual && window.HubDual.isDual());
            if (D.selected.size > 1 && D.insOpen) renderMultiInspector();
            else if (D.selected.size === 1 && (!isDualNow || D.insOpen)) scheduleInspect(Array.from(D.selected)[0], { open: true });
            else if (D.selected.size === 0 && !D.focusFid) closeInspector();
        });

        // 表格委托（支持单击聚焦即亮操作栏、Ctrl/Shift 多选、Ctrl/中键新标签打开目录）
        const tbody = $("#drvTbody");
        tbody.addEventListener("click", (ev) => {
            const expRetry = ev.target.closest("[data-drvexpretry]");
            if (expRetry) { ev.stopPropagation(); loadKids(expRetry.dataset.drvexpretry); return; }
            const expEnter = ev.target.closest("[data-drvexpenter]");
            if (expEnter) { ev.stopPropagation(); enterDir(expEnter.dataset.drvexpenter); return; }
            const starBtn = ev.target.closest("[data-drvstar]");
            if (starBtn) {
                ev.stopPropagation();
                if (ev.detail > 1) return;
                const itSt = findItem(starBtn.dataset.drvstar);
                if (itSt) toggleStarItems([itSt]);
                return;
            }
            const expBtn = ev.target.closest("[data-drvexp]");
            if (expBtn) {
                ev.stopPropagation();
                const etr = expBtn.closest("tr[data-fid]");
                if (etr) toggleExpand(etr.dataset.fid);
                return;
            }
            const tr = ev.target.closest("tr[data-fid]");
            if (!tr) return;
            const fid = tr.dataset.fid;
            if (ev.target.hasAttribute("data-drvchk")) {
                const targetChecked = !!ev.target.checked;
                if (ev.shiftKey) {
                    const rows = selectableItems();
                    const aIdx = rows.findIndex((x) => x.id === (D.lastAnchorFid || D.focusFid));
                    const bIdx = rows.findIndex((x) => x.id === fid);
                    if (aIdx >= 0 && bIdx >= 0) {
                        const [lo, hi] = aIdx <= bIdx ? [aIdx, bIdx] : [bIdx, aIdx];
                        for (let i = lo; i <= hi; i++) {
                            if (targetChecked) D.selected.add(rows[i].id);
                            else D.selected.delete(rows[i].id);
                        }
                        D.focusFid = fid;
                        if (window.getSelection) { try { window.getSelection().removeAllRanges(); } catch (_) {} }
                        syncRowSelectionUI();
                        renderActionState();
                        const isDualNow = !!(window.HubDual && window.HubDual.isDual && window.HubDual.isDual());
                        if (D.selected.size === 1 && (!isDualNow || D.insOpen)) scheduleInspect(Array.from(D.selected)[0], { open: true });
                        else if (D.selected.size > 1 && D.insOpen) renderMultiInspector();
                        else if (D.selected.size === 0) closeInspector();
                        return;
                    }
                }
                if (targetChecked) D.selected.add(fid); else D.selected.delete(fid);
                D.lastAnchorFid = fid;
                D.focusFid = fid;
                syncRowSelectionUI();
                renderActionState();
                const isDualNow = !!(window.HubDual && window.HubDual.isDual && window.HubDual.isDual());
                if (D.selected.size === 1) {
                    const onlyId = Array.from(D.selected)[0];
                    D.focusFid = onlyId;
                    $$("#drvTbody tr.focus").forEach((x) => x.classList.toggle("focus", x.dataset.fid === onlyId));
                    if (!isDualNow || D.insOpen) scheduleInspect(onlyId, { open: true });
                } else if (D.selected.size > 1) {
                    if (D.insOpen) renderMultiInspector();
                } else { closeInspector(); }
                return;
            }
            const moreBtn = ev.target.closest("[data-drvmore]");
            if (moreBtn) {
                ev.stopPropagation();
                const r = moreBtn.getBoundingClientRect();
                openCtxMenu(fid, r.left - 180, r.bottom + 4);
                return;
            }
            const openEl = ev.target.closest("[data-drvopen]");
            if (openEl && openEl.classList.contains("is-dir")) {
                if (ev.ctrlKey || ev.metaKey) {
                    const it = findItem(fid);
                    const spec = newTabSpecFor(it);
                    if (spec) openNewTab(spec);
                    return;
                }
                enterDir(fid);
                return;
            }
            // Shift 范围选择
            if (ev.shiftKey) {
                const rows = selectableItems();
                const aIdx = rows.findIndex((x) => x.id === (D.lastAnchorFid || D.focusFid));
                const bIdx = rows.findIndex((x) => x.id === fid);
                if (aIdx >= 0 && bIdx >= 0) {
                    const [lo, hi] = aIdx <= bIdx ? [aIdx, bIdx] : [bIdx, aIdx];
                    for (let i = lo; i <= hi; i++) D.selected.add(rows[i].id);
                    D.focusFid = fid;
                    if (window.getSelection) { try { window.getSelection().removeAllRanges(); } catch (_) {} }
                    syncRowSelectionUI();
                    renderActionState();
                    if (D.selected.size > 1 && D.insOpen) renderMultiInspector();
                    return;
                }
            }
            // Ctrl/Cmd 切换单行勾选
            if (ev.ctrlKey || ev.metaKey) {
                if (D.selected.has(fid)) D.selected.delete(fid);
                else {
                    if (D.selected.size === 0 && D.focusFid && D.focusFid !== fid) D.selected.add(D.focusFid);
                    D.selected.add(fid);
                }
                D.focusFid = fid;
                D.lastAnchorFid = fid;
                syncRowSelectionUI();
                renderActionState();
                if (D.selected.size > 1 && D.insOpen) renderMultiInspector();
                return;
            }
            // 普通单击：聚焦该行并点亮顶栏对应按钮
            D.selected.clear();
            D.focusFid = fid;
            D.lastAnchorFid = fid;
            syncRowSelectionUI();
            renderActionState();
            const isDualNow = !!(window.HubDual && window.HubDual.isDual && window.HubDual.isDual());
            if (!isDualNow || D.insOpen) scheduleInspect(fid, { open: true });
        });
        tbody.addEventListener("auxclick", (ev) => {
            if (ev.button !== 1) return;
            if (ev.target.closest("[data-drvstar]")) return;
            const tr = ev.target.closest("tr[data-fid]");
            if (!tr) return;
            const it = findItem(tr.dataset.fid);
            if (it && it.is_dir) {
                ev.preventDefault();
                const spec = newTabSpecFor(it);
                if (spec) openNewTab(spec);
            }
        });
        tbody.addEventListener("dblclick", (ev) => {
            if (ev.target.closest("[data-drvexp], [data-drvstar]") || ev.target.closest("tr.drv-stub")) return;
            const tr = ev.target.closest("tr[data-fid]");
            if (!tr) return;
            const it = findItem(tr.dataset.fid);
            if (it && it.is_dir) enterDir(it.id);
        });
        $("#drvTblWrap").addEventListener("contextmenu", (ev) => {
            if (effectiveViewMode() === "columns") return;
            const itemEl = ev.target.closest("[data-fid]");
            ev.preventDefault();
            if (itemEl) openCtxMenu(itemEl.dataset.fid, ev.clientX, ev.clientY);
            else openEmptyCtxMenu(ev.clientX, ev.clientY);
        });

        // 网格视图事件委托（全选 / 排序 / 尺寸 / 单击聚焦 / Shift-Ctrl 多选 / 双击进目录 / 悬停快捷动作 / 框选 / Ctrl+滚轮缩放）
        const gridWrap = $("#drvGridWrap");
        if (gridWrap) {
            gridWrap.addEventListener("change", (ev) => {
                if (ev.target && ev.target.hasAttribute("data-vgchkall")) {
                    const on = !!ev.target.checked;
                    selectableItems().forEach((it) => { if (on) D.selected.add(it.id); else D.selected.delete(it.id); });
                    syncRowSelectionUI();
                    renderActionState();
                    const isDualNow = !!(window.HubDual && window.HubDual.isDual && window.HubDual.isDual());
                    if (D.selected.size > 1 && D.insOpen) renderMultiInspector();
                    else if (D.selected.size === 1 && (!isDualNow || D.insOpen)) scheduleInspect(Array.from(D.selected)[0], { open: true });
                    else if (D.selected.size === 0 && !D.focusFid) closeInspector();
                }
            });
            gridWrap.addEventListener("click", (ev) => {
                const szBtn = ev.target.closest("button[data-drvgsize]");
                if (szBtn) { setGridSize(szBtn.dataset.drvgsize); return; }
                const sortBtn = ev.target.closest("button[data-drvgsort]");
                if (sortBtn) { applyMainSort(sortBtn.dataset.drvgsort); return; }
                const expRetry = ev.target.closest("[data-drvexpretry]");
                if (expRetry) { loadKids(expRetry.dataset.drvexpretry); return; }
                const expEnt = ev.target.closest("[data-drvexpenter]");
                if (expEnt) { enterDir(expEnt.dataset.drvexpenter); return; }

                const starBtn = ev.target.closest("[data-drvstar]");
                if (starBtn) {
                    ev.stopPropagation();
                    if (ev.detail > 1) return;
                    const itSt = findItem(starBtn.dataset.drvstar);
                    if (itSt) toggleStarItems([itSt]);
                    return;
                }
                const card = ev.target.closest(".vg-card[data-fid]");
                if (!card) {
                    if (!ev.target.closest(".vg-subbar") && (D.selected.size > 0 || D.focusFid)) {
                        D.selected.clear();
                        D.focusFid = "";
                        syncRowSelectionUI();
                        renderActionState();
                    }
                    return;
                }
                const fid = card.dataset.fid;
                if (ev.target.hasAttribute("data-drvchk")) {
                    const targetChecked = !!ev.target.checked;
                    if (ev.shiftKey) {
                        const rows = selectableItems();
                        const aIdx = rows.findIndex((x) => x.id === (D.lastAnchorFid || D.focusFid));
                        const bIdx = rows.findIndex((x) => x.id === fid);
                        if (aIdx >= 0 && bIdx >= 0) {
                            const [lo, hi] = aIdx <= bIdx ? [aIdx, bIdx] : [bIdx, aIdx];
                            for (let i = lo; i <= hi; i++) {
                                if (targetChecked) D.selected.add(rows[i].id);
                                else D.selected.delete(rows[i].id);
                            }
                            D.focusFid = fid;
                            if (window.getSelection) { try { window.getSelection().removeAllRanges(); } catch (_) {} }
                            syncRowSelectionUI();
                            renderActionState();
                            return;
                        }
                    }
                    if (targetChecked) D.selected.add(fid); else D.selected.delete(fid);
                    D.lastAnchorFid = fid;
                    D.focusFid = fid;
                    syncRowSelectionUI();
                    renderActionState();
                    const isDualNow = !!(window.HubDual && window.HubDual.isDual && window.HubDual.isDual());
                    if (D.selected.size === 1 && (!isDualNow || D.insOpen)) scheduleInspect(Array.from(D.selected)[0], { open: true });
                    else if (D.selected.size > 1 && D.insOpen) renderMultiInspector();
                    else if (D.selected.size === 0) closeInspector();
                    return;
                }
                if (ev.target.closest(".vg-chk-wrap")) return;
                const moreBtn = ev.target.closest("[data-drvmore]");
                if (moreBtn) {
                    ev.stopPropagation();
                    const r = moreBtn.getBoundingClientRect();
                    openCtxMenu(fid, Math.max(8, r.left - 160), r.bottom + 4);
                    return;
                }
                const qBtn = ev.target.closest("button[data-drvqact]");
                if (qBtn) {
                    ev.stopPropagation();
                    if (!D.selected.has(fid)) {
                        D.selected.clear();
                        D.focusFid = fid;
                        D.lastAnchorFid = fid;
                        syncRowSelectionUI();
                        renderActionState();
                    }
                    const act = qBtn.dataset.drvqact;
                    const a = actionById(act);
                    const ctx = buildActionCtx();
                    if (a && a.provs.includes(ctx.prov) && a.enabled(ctx)) a.run(ctx);
                    return;
                }
                if (ev.shiftKey) {
                    const rows = selectableItems();
                    const aIdx = rows.findIndex((x) => x.id === (D.lastAnchorFid || D.focusFid));
                    const bIdx = rows.findIndex((x) => x.id === fid);
                    if (aIdx >= 0 && bIdx >= 0) {
                        const [lo, hi] = aIdx <= bIdx ? [aIdx, bIdx] : [bIdx, aIdx];
                        for (let i = lo; i <= hi; i++) D.selected.add(rows[i].id);
                        D.focusFid = fid;
                        if (window.getSelection) { try { window.getSelection().removeAllRanges(); } catch (_) {} }
                        syncRowSelectionUI();
                        renderActionState();
                        if (D.selected.size > 1 && D.insOpen) renderMultiInspector();
                        return;
                    }
                }
                if (ev.ctrlKey || ev.metaKey) {
                    if (D.selected.has(fid)) D.selected.delete(fid);
                    else {
                        if (D.selected.size === 0 && D.focusFid && D.focusFid !== fid) D.selected.add(D.focusFid);
                        D.selected.add(fid);
                    }
                    D.focusFid = fid;
                    D.lastAnchorFid = fid;
                    syncRowSelectionUI();
                    renderActionState();
                    if (D.selected.size > 1 && D.insOpen) renderMultiInspector();
                    return;
                }
                D.selected.clear();
                D.focusFid = fid;
                D.lastAnchorFid = fid;
                syncRowSelectionUI();
                renderActionState();
                const isDualNow = !!(window.HubDual && window.HubDual.isDual && window.HubDual.isDual());
                if (!isDualNow || D.insOpen) scheduleInspect(fid, { open: true });
            });
            gridWrap.addEventListener("dblclick", (ev) => {
                if (ev.target.closest(".vg-hover-bar, .vg-chk-wrap, .vg-subbar")) return;
                if (ev.target.closest("[data-drvstar]")) { ev.stopPropagation(); return; }
                const card = ev.target.closest(".vg-card[data-fid]");
                if (!card) return;
                const it = findItem(card.dataset.fid);
                if (it && it.is_dir) enterDir(it.id);
            });
            gridWrap.addEventListener("auxclick", (ev) => {
                if (ev.button !== 1) return;
                if (ev.target.closest("[data-drvstar]")) { ev.stopPropagation(); return; }
                const card = ev.target.closest(".vg-card[data-fid]");
                if (!card) return;
                const it = findItem(card.dataset.fid);
                if (it && it.is_dir) {
                    ev.preventDefault();
                    const spec = newTabSpecFor(it);
                    if (spec) openNewTab(spec);
                }
            });
            if (window.HubViews) {
                window.HubViews.bindWheelZoom(gridWrap, {
                    isEnabled: () => effectiveViewMode() === "grid",
                    getSize: () => D.gridSize,
                    setSize: setGridSize,
                });
                window.HubViews.bindMarquee(gridWrap, {
                    isEnabled: () => effectiveViewMode() === "grid",
                    cardSelector: ".vg-card[data-fid]",
                    idAttr: "data-fid",
                    getSelected: () => Array.from(D.selected),
                    onSelection: (nextSet) => {
                        D.selected = nextSet;
                        syncRowSelectionUI();
                        renderActionState();
                    },
                    onEnd: () => {
                        if (D.selected.size > 1 && D.insOpen) renderMultiInspector();
                    },
                });
            }
        }

        // 上下文菜单点击（项目菜单 + 空白处菜单）
        $("#drvCtxMenu").addEventListener("click", async (ev) => {
            const eb = ev.target.closest("button[data-eact]");
            if (eb && !eb.disabled) {
                const ea = eb.dataset.eact;
                closeCtxMenu();
                if (ea === "mkdir") openMkdirModal("mkdir", []);
                else if (ea === "upload") openUploadPicker();
                else if (ea === "tidy_here") {
                    const curP = (D.path && D.path.length) ? "/" + D.path.map((n) => n.name).join("/") : "";
                    if (window.HubTidy && D.cid && D.cid !== "0") window.HubTidy.open({ cid: D.cid, path: curP });
                }
                else if (ea === "merge_here") {
                    const curP = (D.path && D.path.length) ? "/" + D.path.map((n) => n.name).join("/") : "";
                    if (window.HubMerge && D.cid && D.cid !== "0") window.HubMerge.open({ cid: D.cid, path: curP });
                }
                else if (ea === "paste") pasteFromClip();
                else if (ea === "sel_all") selectAllVisible();
                else if (ea === "toggle_flat") toggleFlat();
                else if (ea === "collapse_all") collapseAll();
                else if (ea === "new_tab") openNewTab();
                else if (ea === "refresh") refresh();
                return;
            }
            const b = ev.target.closest("button[data-act]");
            if (!b || b.disabled) return;
            const fid = $("#drvCtxMenu").dataset.fid;
            const it = findItem(fid);
            const act = b.dataset.act;
            closeCtxMenu();
            const regAct = actionById(act);
            if (regAct) {
                const ctx = buildActionCtx();
                if (regAct.enabled(ctx)) regAct.run(ctx);
                return;
            }
            if (!it) return;
            if (act === "copy_cid") { await copyText(it.id); toast(`已复制 ID: ${it.id}`, "ok"); }
            else if (act === "copy_sha1" && it.sha1) { await copyText(it.sha1); toast("已复制 SHA-1", "ok"); }
            else if (act === "copy_path") {
                if (hasKnownPath(it)) {
                    await copyText(fullPathOf(it));
                    toast("已复制路径", "ok");
                } else {
                    try {
                        let pStr = "";
                        if (isGD()) {
                            const r = await api(`/api/gd/${D.src.driveId}/info?id=${encodeURIComponent(it.id)}`);
                            const nodes = (r.item && r.item.path) || [];
                            pStr = nodes.length ? ("/" + nodes.map((n) => n.name).join("/")) : ("/" + it.name);
                        } else {
                            const r = await api(`${p115Base()}/info?fid=${encodeURIComponent(it.id)}`);
                            const pNodes = r.paths || [];
                            pStr = "/" + [...pNodes.map((n) => n.name), r.name || it.name].filter(Boolean).join("/");
                        }
                        await copyText(pStr);
                        toast("已复制路径", "ok");
                    } catch (e) {
                        toast("获取完整路径失败：" + e.message, "err");
                    }
                }
            }
            else if (act === "copy_pc" && it.pickcode) { await copyText(it.pickcode); toast("已复制 Pickcode", "ok"); }
        });

        // 文件筛选入口（主栏按钮、胶囊清除、共享 3×3 面板与后缀名弹窗）
        $("#drvFilterBtn")?.addEventListener("click", (ev) => {
            ev.stopPropagation();
            if (isFilterBlockedRoot(D)) {
                toast("115 根目录不支持全盘递归筛选，请先进入子目录", "info");
                return;
            }
            openFilterPopover(ev.currentTarget, {
                currentFilter: D.fileFilter,
                hint: (isGD() && !D.treeCached) ? "仅当前文件夹" : "当前目录及子目录",
                onPick: applyMainFilter,
            });
        });
        $("#drvFilterPillClr")?.addEventListener("click", (ev) => {
            ev.stopPropagation();
            closeFilterPop();
            clearMainFilter();
        });
        $("#drvFilterGrid")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-ft]");
            if (!b) return;
            const owner = _fltPopOwner;
            closeFilterPop();
            if (!owner || !owner.onPick) return;
            const ft = b.dataset.ft;
            if (ft === "all") {
                owner.onPick(null);
            } else if (ft === "other") {
                openSuffixModal((owner.currentFilter && owner.currentFilter.suffix) || "", owner.onPick);
            } else if (FILTER_LABELS[ft]) {
                owner.onPick({ type: ft, suffix: "", label: FILTER_LABELS[ft] });
            }
        });
        $("#drvSuffixSubmit")?.addEventListener("click", submitSuffixModal);
        $("#drvSuffixInp")?.addEventListener("keydown", (ev) => {
            if (ev.key === "Enter") { ev.preventDefault(); submitSuffixModal(); }
        });
        $("#drvSuffixInp")?.addEventListener("input", () => {
            const errEl = $("#drvSuffixErr");
            if (errEl && !errEl.hidden) { errEl.textContent = ""; errEl.hidden = true; }
        });

        document.addEventListener("click", (ev) => {
            if (!ev.target.closest("#drvCtxMenu") && !ev.target.closest("[data-drvmore]")) closeCtxMenu();
            if (!ev.target.closest("#drvMoreMenu") && !ev.target.closest("#drvMoreBtn")) closeMoreMenu();
            if (!ev.target.closest("#drvTabCtxMenu")) closeTabCtxMenu();
            if (!ev.target.closest("#drvFilterPop") && !ev.target.closest("#drvFilterBtn") && !ev.target.closest("#dpFilterBtn")) closeFilterPop();
            if (!ev.target.closest("#drvAccPop") && !ev.target.closest("#drvProvBtn") && !ev.target.closest("[data-clcfg='115']") && !ev.target.closest("[data-clcfg='p115']")) {
                $("#drvAccPop").classList.remove("show");
            }
        });
        document.addEventListener("keydown", handleDriveKeydown);

        // 分页（兼容 115 页码与 GD 游标）
        $("#drvPages").addEventListener("click", (ev) => {
            const gb = ev.target.closest("button[data-gdpg]");
            if (gb && !gb.disabled) {
                if (gb.dataset.gdpg === "next" && D.src.nextPageToken) {
                    D.src.tokenStack.push(D.src.pageToken);
                    D.src.pageToken = D.src.nextPageToken;
                    fetchPage();
                } else if (gb.dataset.gdpg === "prev" && D.src.tokenStack.length > 0) {
                    D.src.pageToken = D.src.tokenStack.pop() || "";
                    fetchPage();
                }
                return;
            }
            const b = ev.target.closest("button[data-pg]");
            if (!b || b.disabled) return;
            const p = Number(b.dataset.pg || 1);
            if (p !== D.page) { D.page = p; fetchPage(); }
        });
        $("#drvPages").addEventListener("keydown", (ev) => {
            if (ev.key !== "Enter" || isGD() || !ev.target || ev.target.id !== "drvGoInp") return;
            const totalP = Math.max(1, Math.ceil(D.total / D.limit));
            const p = H.parseGoPage ? H.parseGoPage(ev.target.value, totalP) : 0;
            if (!p) return;
            if (p !== D.page) { D.page = p; fetchPage(); }
        });
        const drvPs = $("#drvPageSize");
        if (drvPs && H.syncPageSizeSelect) H.syncPageSizeSelect(drvPs, D.limit, (n) => `每页 ${n} 条`);
        drvPs?.addEventListener("change", async (ev) => {
            const raw = ev.target.value;
            let lim;
            if (raw === "custom") {
                lim = await H.promptPageSize({ title: "云盘文件每页条数", current: D.limit, min: 1, max: 200, unit: "条" });
                if (!lim) {
                    if (H.syncPageSizeSelect) H.syncPageSizeSelect(drvPs, D.limit, (n) => `每页 ${n} 条`);
                    return;
                }
            } else {
                lim = Math.floor(Number(raw || 100));
            }
            D.limit = (Number.isFinite(lim) && lim >= 1 && lim <= 200) ? lim : 100;
            if (H.syncPageSizeSelect) H.syncPageSizeSelect(drvPs, D.limit, (n) => `每页 ${n} 条`);
            localStorage.setItem("hub115_drv_limit", String(D.limit));
            if (isGD()) { D.src.pageToken = ""; D.src.tokenStack = []; }
            else { D.page = 1; }
            syncActiveTabMeta();
            fetchPage();
        });

        // 新建文件夹 / 重命名 / 移动与复制 / 删除模态框
        $("#drvMkdirInput").addEventListener("keydown", (ev) => { if (ev.key === "Enter") submitMkdir(); });
        $("#drvMkdirSubmit").onclick = submitMkdir;

        $("#drvRenInput").addEventListener("input", () => { $("#drvRenExtWarn").style.display = checkRenameExtChanged() ? "block" : "none"; });
        $("#drvRenInput").addEventListener("keydown", (ev) => { if (ev.key === "Enter") submitRename(); });
        $("#drvRenSubmit").onclick = submitRename;

        $("#drvMoveTargets")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-mvtarget]");
            if (b && !b.disabled) selectMoveTarget(b.dataset.mvtarget);
        });
        $("#drvMoveQuick").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-mvq]");
            if (b) {
                D.mvCid = b.dataset.mvq;
                if (D.mvDst && D.mvDst.kind === "gd") {
                    D.mvDst.corpus = b.dataset.mvcorpus || "my_drive";
                    D.mvDst.sharedDriveId = b.dataset.mvsdid || "";
                }
                D.mvPage = 1;
                loadMoveDirs();
            }
        });
        $("#drvMoveCrumb").addEventListener("click", (ev) => { const b = ev.target.closest("button[data-mvc]"); if (b && !b.classList.contains("cur")) { D.mvCid = b.dataset.mvc; D.mvPage = 1; loadMoveDirs(); } });
        $("#drvMoveList").addEventListener("click", (ev) => { const r = ev.target.closest(".drv-mv-row"); if (r && !r.classList.contains("disabled")) { D.mvCid = r.dataset.mvdir; D.mvPage = 1; loadMoveDirs(); } });
        $("#drvMovePager").addEventListener("click", (ev) => { const b = ev.target.closest("button[data-mvpg]"); if (b && !b.disabled) { D.mvPage = Math.max(1, Number(b.dataset.mvpg || 1)); loadMoveDirs(); } });
        $("#drvMoveSubmit").onclick = submitMove;

        $("#drvDelTypedInput").addEventListener("input", (ev) => {
            if (!D.delExpectText) return;
            $("#drvDelSubmit").disabled = ev.target.value.trim() !== D.delExpectText;
        });
        $("#drvDelSubmit").onclick = submitDelete;

        // 监听 MediaInfo 状态与对比篮变化，实时刷新顶部操作栏
        if (window.HubMedia) {
            window.HubMedia.setOnChange(() => renderActionState());
        }

        // 回调接线：云盘列表增删改时刷新侧栏
        if (window.HubClouds) {
            window.HubClouds.setCallbacks({
                onChanged: (deletedId) => {
                    renderCloudList();
                    if (isP115() && deletedId === `p115:${D.src.p115Id}`) {
                        switchSource({ kind: "115" });
                    } else if (isMount() && deletedId === `mount:${D.src.mountId}`) {
                        switchSource({ kind: "115" });
                    } else if (isGD() && deletedId && Number(deletedId) === Number(D.src.driveId)) {
                        switchSource({ kind: "115" });
                    } else if (isGD()) {
                        const drv = window.HubClouds.getDrive(D.src.driveId);
                        if (drv) renderGdRailHeader(drv);
                    }
                },
                onSelectDrive: (target) => switchSource(target),
            });
        }
    }

    let metaLoadedAt = 0;

    async function prewarm() {
        if (metaLoadedAt > 0) return;
        metaLoadedAt = Date.now();
        await Promise.all([
            window.HubClouds ? window.HubClouds.loadDrives().catch(() => {}) : Promise.resolve(),
            loadShortcuts().catch(() => {}),
            loadPins().catch(() => {}),
            window.HubMedia ? window.HubMedia.refreshStatus().catch(() => {}) : Promise.resolve(),
        ]);
    }

    async function load(sub) {
        const hasSub = Array.isArray(sub) && sub.length > 0;
        if (hasSub && (sub[0] === "offline" || sub[0] === "share" || sub[0] === "received")) {
            const lkMode = sub[0];
            if (!D.tabs.length) restoreTabsFromStorage(true);
            ensureAtLeastOneTab();
            if (window.HubClouds && (!window.HubClouds.isLoaded || !window.HubClouds.isLoaded("p115"))) {
                await window.HubClouds.loadDrives().catch(() => {});
            }
            if (sub[1] === "p" && sub[2] && /^\d+$/.test(sub[2])) {
                const pid = Number(sub[2]);
                const pa = window.HubClouds && window.HubClouds.getP115Account ? window.HubClouds.getP115Account(pid) : null;
                if (!pa) {
                    toast("未找到该 115 账号配置", "err");
                    await switchSource({ kind: "115" });
                    return;
                }
                if (D.src.kind === "115") {
                    D.masterSnap = {
                        cid: String(D.cid || "0"),
                        page: Math.max(1, Number(D.page || 1)),
                        path: Array.isArray(D.path) ? D.path.slice() : [],
                    };
                }
                D.src.kind = "p115";
                D.src.driveId = 0;
                D.src.p115Id = pid;
                D.src.p115Cid = "0";
                D.src.mountId = 0;
                D.cid = "0";
                D.page = 1;
                D.path = [];
                syncSourceChrome();
                loadShortcuts().catch(() => {});
                loadPins().catch(() => {});
                if (window.HubLinks && typeof window.HubLinks.open === "function") {
                    window.HubLinks.open(lkMode, { kind: "p115", p115Id: pid, label: pa.name, fromHash: true });
                }
            } else {
                const wasOther = D.src.kind !== "115";
                D.src.kind = "115";
                D.src.driveId = 0;
                D.src.p115Id = 0;
                D.src.p115Cid = "0";
                D.src.mountId = 0;
                if (wasOther) {
                    const ms = D.masterSnap || { cid: "0", page: 1, path: [] };
                    D.cid = String(ms.cid || "0");
                    D.page = Math.max(1, Number(ms.page || 1));
                    D.path = Array.isArray(ms.path) ? ms.path.slice() : [];
                }
                syncSourceChrome();
                Promise.all([
                    loadShortcuts().catch(() => {}),
                    loadPins().catch(() => {}),
                ]).then(() => renderCloudList());
                if (window.HubLinks && typeof window.HubLinks.open === "function") {
                    window.HubLinks.open(lkMode, { kind: "115", p115Id: 0, label: "115 主账号", fromHash: true });
                }
            }
            return;
        }
        if (hasSub && sub[0] === "rb") {
            if (!D.tabs.length) restoreTabsFromStorage(true);
            ensureAtLeastOneTab();
            if (window.HubClouds && (!window.HubClouds.isLoaded || !window.HubClouds.isLoaded("p115"))) {
                await window.HubClouds.loadDrives().catch(() => {});
            }
            if (sub[1] === "p" && sub[2] && /^\d+$/.test(sub[2])) {
                const pid = Number(sub[2]);
                const pa = window.HubClouds && window.HubClouds.getP115Account ? window.HubClouds.getP115Account(pid) : null;
                if (!pa) {
                    toast("未找到该 115 账号配置", "err");
                    await switchSource({ kind: "115" });
                    return;
                }
                if (D.src.kind === "115") {
                    D.masterSnap = {
                        cid: String(D.cid || "0"),
                        page: Math.max(1, Number(D.page || 1)),
                        path: Array.isArray(D.path) ? D.path.slice() : [],
                    };
                }
                D.src.kind = "p115";
                D.src.driveId = 0;
                D.src.p115Id = pid;
                D.src.p115Cid = "0";
                D.src.mountId = 0;
                D.cid = "0";
                D.page = 1;
                D.path = [];
                syncSourceChrome();
                loadShortcuts().catch(() => {});
                loadPins().catch(() => {});
                if (window.HubRecycle) {
                    window.HubRecycle.open({ kind: "p115", p115Id: pid, label: pa.name, fromHash: true });
                }
            } else {
                const wasOther = D.src.kind !== "115";
                D.src.kind = "115";
                D.src.driveId = 0;
                D.src.p115Id = 0;
                D.src.p115Cid = "0";
                D.src.mountId = 0;
                if (wasOther) {
                    const ms = D.masterSnap || { cid: "0", page: 1, path: [] };
                    D.cid = String(ms.cid || "0");
                    D.page = Math.max(1, Number(ms.page || 1));
                    D.path = Array.isArray(ms.path) ? ms.path.slice() : [];
                }
                syncSourceChrome();
                Promise.all([
                    loadShortcuts().catch(() => {}),
                    loadPins().catch(() => {}),
                ]).then(() => renderCloudList());
                if (window.HubRecycle) {
                    window.HubRecycle.open({ kind: "115", p115Id: 0, label: "115 主账号", fromHash: true });
                }
            }
            return;
        }

        closeRecycleIfOpen();
        const alreadyInited = D.tabs.length > 0 && (D.fetchedAt > 0 || D._pendingReload);

        // 1) 从其他侧栏页签切回「云盘文件」且无新子路径：0ms 秒出，绝不弹骨架屏也不阻塞等网络！
        if (!hasSub && alreadyInited) {
            if (D.starMode && (location.hash === "#drive" || location.hash === "#drive/")) {
                leaveStarView();
                D.cid = "0";
                if (isP115()) D.src.p115Cid = "0";
                D.path = [];
                D.page = 1;
                syncSourceChrome();
                highlightShortcut();
                renderTabs();
                renderActionState();
                fetchPage();
                return;
            }
            syncSourceChrome();
            highlightShortcut();
            renderTabs();
            renderActionState();
            const metaStale = (Date.now() - metaLoadedAt) > 60000;
            if (metaStale) {
                metaLoadedAt = Date.now();
                Promise.all([
                    window.HubClouds ? window.HubClouds.loadDrives().catch(() => {}) : Promise.resolve(),
                    loadShortcuts().catch(() => {}),
                    loadPins().catch(() => {}),
                    window.HubMedia ? window.HubMedia.refreshStatus().catch(() => {}) : Promise.resolve(),
                ]).then(() => { renderCloudList(); renderActionState(); });
            }
            const isPermOrSq = !!(D.sqliteIndex || (D.cachePolicy && D.cachePolicy.is_permanent));
            if (D._pendingReload) {
                const useForce = !!D._pendingForce;
                D._pendingReload = false;
                D._pendingForce = false;
                fetchPage({ silent: true, force: useForce });
            } else if (!isPermOrSq && (Date.now() - D.fetchedAt) > 60000) {
                fetchPage({ silent: true });
            }
            return;
        }

        // 2) 首次打开或关网页重开：先暂不剔除云端/副号/挂载标签，待 loadDrives() 完成后再裁剪已删除账号
        if (!D.tabs.length) {
            restoreTabsFromStorage(true);
        }
        if (hasSub && sub[0] === "star") {
            if (!D.tabs.length) restoreTabsFromStorage(true);
            ensureAtLeastOneTab();
            if (!D.starMode) {
                D.starSavedOrder = { order: D.order || "file_name", asc: D.asc !== false };
            }
            if (sub[1] === "p" && sub[2] && /^\d+$/.test(sub[2])) {
                if (window.HubClouds && (!window.HubClouds.isLoaded || !window.HubClouds.isLoaded("p115"))) {
                    await window.HubClouds.loadDrives().catch(() => {});
                }
                D.src.kind = "p115";
                D.src.p115Id = Number(sub[2]);
                D.src.p115Cid = "0";
            } else {
                D.src.kind = "115";
                D.src.p115Id = 0;
            }
            D.starMode = true;
            D.starServerFiltered = false;
            D.localFilter = "";
            D.cid = "0";
            D.path = [];
            D.order = "star_time";
            D.asc = false;
            D.page = 1;
        } else if (hasSub && sub[0] === "p" && sub[1] && /^\d+$/.test(sub[1])) {
            ensureAtLeastOneTab();
            leaveStarView();
            D.src.kind = "p115";
            D.src.p115Id = Number(sub[1]);
            D.src.p115Cid = sub[2] ? decodeURIComponent(sub[2]) : "0";
            D.cid = D.src.p115Cid;
            D.page = 1;
        } else if (hasSub && sub[0] === "m" && sub[1] && /^\d+$/.test(sub[1])) {
            ensureAtLeastOneTab();
            leaveStarView();
            D.src.kind = "mount";
            D.src.mountId = Number(sub[1]);
            D.src.mountPath = sub[2] ? decodeURIComponent(sub[2]) : "";
            D.page = 1;
        } else if (hasSub && sub[0] === "gd" && sub[1] && /^\d+$/.test(sub[1])) {
            ensureAtLeastOneTab();
            leaveStarView();
            const did = Number(sub[1]);
            const fid = sub[2] ? decodeURIComponent(sub[2]) : "root";
            D.src.kind = "gd";
            D.src.driveId = did;
            D.src.folderId = fid;
            D.src.corpus = fid && fid !== "root" ? "folder" : "my_drive";
            D.src.pageToken = "";
            D.src.tokenStack = [];
        } else if (hasSub && /^\d{1,20}$/.test(sub[0])) {
            ensureAtLeastOneTab();
            leaveStarView();
            D.src.kind = "115";
            D.cid = sub[0];
            D.page = (sub[1] && /^\d+$/.test(sub[1])) ? Math.max(1, Number(sub[1])) : 1;
        }
        ensureAtLeastOneTab();
        syncSourceChrome();

        metaLoadedAt = Date.now();
        const metaTask = Promise.all([
            window.HubClouds ? window.HubClouds.loadDrives().catch(() => {}) : Promise.resolve(),
            loadShortcuts().catch(() => {}),
            loadPins().catch(() => {}),
            window.HubMedia ? window.HubMedia.refreshStatus().catch(() => {}) : Promise.resolve(),
        ]).then(() => {
            pruneMissingSourceTabs();
            renderCloudList();
            if (isGD()) {
                const drv = window.HubClouds ? window.HubClouds.getDrive(D.src.driveId) : null;
                if (drv) {
                    renderGdRailHeader(drv);
                    loadGdRoots(D.src.driveId, { refresh: false }).catch(() => {});
                }
            }
            renderActionState();
        });

        await Promise.all([fetchPage(), metaTask]);
    }

    async function refresh() {
        if (window.HubRecycle && window.HubRecycle.isActive && window.HubRecycle.isActive()) {
            return window.HubRecycle.refresh();
        }
        if (window.HubLinks && window.HubLinks.isActive && window.HubLinks.isActive()) {
            return window.HubLinks.refresh();
        }
        D.insCache.clear();
        if (window.HubViews && window.HubViews.resetThumbs) window.HubViews.resetThumbs();
        dropPermSnap(curProvKey(), isGD() ? (D.src.folderId || "root") : D.cid);
        if (window.HubClouds) await window.HubClouds.loadDrives().catch(() => {});
        if (window.HubMedia) window.HubMedia.refreshStatus().catch(() => {});
        loadPins().catch(() => {});
        if (isGD()) {
            const drv = window.HubClouds ? window.HubClouds.getDrive(D.src.driveId) : null;
            if (drv) renderGdRailHeader(drv);
            loadGdRoots(D.src.driveId, { refresh: true }).catch(() => {});
        } else {
            await loadShortcuts().catch(() => {});
        }
        renderCloudList();
        D.colDirCache.clear();
        if (isFilterOn(D)) {
            D.page = 1;
            if (isGD()) {
                D.src.pageToken = "";
                D.src.tokenStack = [];
                D.src.nextPageToken = "";
            }
        }
        await fetchPage({ force: true });
        // 手动刷新同时重载全部深层栏；已命中子树缓存时不再逐栏强制回源
        markColumnsStale(!D.treeCached);
    }

    async function onMasterSaved(role) {
        const prevUid = D.shortcuts ? String(D.shortcuts.uid_masked || "") : "";
        D.insCache.clear();
        await loadShortcuts().catch(() => {});
        renderCloudList();
        if (role === "auth") return;
        const newUid = D.shortcuts ? String(D.shortcuts.uid_masked || "") : "";
        if (!isGD() && !isP115() && !isMount()) {
            const uidChanged = !!(prevUid && newUid && prevUid !== newUid);
            if (!D.items.length || uidChanged) {
                D.cid = "0";
                D.page = 1;
                await fetchPage({ force: uidChanged });
            } else {
                await fetchPage({ silent: true });
            }
        }
    }

    async function openLocation(opts) {
        opts = opts || {};
        closeRecycleIfOpen();
        const cid = String(opts.cid || "0");
        if (opts.kind === "p115" && Number(opts.p115Id || 0) > 0) {
            const aid = Number(opts.p115Id);
            if (isP115() && Number(D.src.p115Id) === aid) {
                enterDir(cid);
            } else {
                await switchSource({ kind: "p115", p115Id: aid, p115Cid: cid });
            }
            return;
        }
        if (isGD() || isP115() || isMount()) {
            await switchSource({ kind: "115", cid });
        } else {
            enterDir(cid);
        }
    }

    function invalidate(cids, prov, opts) {
        opts = opts || {};
        const targetProv = String(prov || "115");
        const isTargetMount = /^(local|smb|sftp|mount):/.test(targetProv);
        const normId = (v) => isTargetMount ? String(v == null ? "" : v).replace(/^\/+|\/+$/g, "") : String(v || "");
        D.insCache.clear();
        D.searchBaseSnap = null;
        const isAll = cids === "*";
        const cidSet = Array.isArray(cids)
            ? new Set(cids.map(normId).filter((c) => isTargetMount || !!c))
            : null;
        if (isAll) {
            dropPageMem(targetProv, "*");
        } else if (cidSet) {
            cidSet.forEach((c) => dropPageMem(targetProv, c));
        }
        // 清理匹配 provider 的非活跃标签页缓存，切回时自动重拉
        (D.tabs || []).forEach((t) => {
            if (!t || t.id === D.activeTabId || !t.view) return;
            if (provKeyOf(t.view.src || { kind: "115" }) !== targetProv) return;
            // M1：同账号写操作后同步标脏所有非活跃/对侧标签页的筛选基线，防止清除筛选恢复旧列表
            t.view.filterLiveDirty = true;
            if (t.view.filterBaseSnap) t.view.filterBaseSnap.dirty = true;
            const tabLoc = normId(folderIdOfView(t.view));
            const tabHit = isAll || (cidSet && (cidSet.has(tabLoc) || (t.view.path || []).some((n) => cidSet.has(normId(n.cid)))));
            if (t.view.expKids instanceof Map) {
                if (isAll) { t.view.expKids.clear(); }
                else if (cidSet) { cidSet.forEach((c) => t.view.expKids.delete(c)); }
            }
            if (tabHit) {
                t.view.fetchedAt = 0;
                t.view.cacheRev = "";
                t.view._pendingReload = true;
                t.view._pendingForce = !!(isTargetMount || opts.force);
            }
        });
        try {
            const map = readPermSnapMap();
            let changed = false;
            if (isAll) {
                for (const k of Object.keys(map)) {
                    if (k.startsWith(targetProv + ":")) { delete map[k]; changed = true; }
                }
            } else if (cidSet) {
                for (const c of cidSet) {
                    const k = permSnapKeyFor(targetProv, c);
                    if (k in map) { delete map[k]; changed = true; }
                }
            }
            if (changed) localStorage.setItem(PERM_SNAP_KEY, JSON.stringify(map));
        } catch (_) {}
        const driveVisible = !!($("#page-drive") && $("#page-drive").classList.contains("active"));
        const curMatches = curProvKey() === targetProv;
        if (curMatches) {
            markColumnsStale();
            const subOn = isAnySubPaneActive();
            if (isFilterOn(D)) {
                D.filterLiveDirty = true;
                if (D.filterBaseSnap) D.filterBaseSnap.dirty = true;
                if (D.filterMeta && D.filterMeta.source === "live") {
                    D.win.dirty = true;
                } else if (!subOn && driveVisible) {
                    D.cacheRev = "";
                    fetchPage({ silent: true, force: isMount() || !!opts.force });
                } else {
                    D.cacheRev = "";
                    D._pendingReload = true;
                    D._pendingForce = !!(isMount() || opts.force);
                }
                return;
            }
            const curLoc = normId(isMount() ? (D.src.mountPath || "") : (isGD() ? (D.src.folderId || "root") : D.cid));
            const hitCur = isAll || (!!cidSet && (cidSet.has(curLoc) || (D.path || []).some((n) => cidSet.has(normId(n.cid)))));
            if (hitCur && D.tabs.length) {
                D.expKids.clear();
                D.cacheRev = "";
                if (subOn || !driveVisible) {
                    D._pendingReload = true;
                    D._pendingForce = !!(isMount() || opts.force);
                } else {
                    // 115 绝不隐式发 force=1 触发整树重扫（后端已原地失效或排队局部对账）；本地挂载可直刷新鲜目录
                    fetchPage({ silent: true, force: isMount() || !!opts.force });
                }
                return;
            }
            // 未命中当前页本身，但命中已展开子文件夹或其后代时：仅清受影响子缓存并无 force 就地重载
            if (cidSet && D.expanded.size > 0) {
                let hitExp = false;
                D.expanded.forEach((eid) => {
                    if (cidSet.has(normId(eid))) { hitExp = true; D.expKids.delete(eid); return; }
                    const ch = D.expKids.get(eid);
                    if (ch && Array.isArray(ch.items) && ch.items.some((x) => cidSet.has(normId(x.id)) || (Array.isArray(x._relNodes) && x._relNodes.some((n) => cidSet.has(normId(n.cid)))))) {
                        hitExp = true;
                        D.expKids.delete(eid);
                    }
                });
                if (hitExp && !subOn) syncExpandAfterFetch(false);
            }
        }
    }

    function onTransferJobFinished(job) {
        if (!job || typeof job !== "object") return;
        const opts = job.options || {};
        const srcEp = opts.src_endpoint || job.src_endpoint || null;
        const dstEp = opts.dst_endpoint || job.dst_endpoint || null;
        const isMove = opts.move_delete_source === true || opts.drive_transfer_mode === "move" || opts.delete_source_after_copy === true;

        const epToTarget = (ep, fallbackCid) => {
            if (!ep) {
                return fallbackCid ? { prov: "115", cid: String(fallbackCid), isMount: false } : null;
            }
            const k = String(ep.kind || "").toLowerCase();
            if (k === "115") {
                const aid = Number(ep.account_id || 0);
                const cid = String(ep.id || ep.cid || fallbackCid || "0");
                const pKey = aid > 0 ? provKeyOf({ kind: "p115", p115Id: aid }) : provKeyOf({ kind: "115" });
                return { prov: pKey, cid, isMount: false };
            }
            if (k === "local" || k === "smb" || k === "sftp" || k === "mount") {
                const mid = Number(ep.mount_id || 0);
                if (!mid) return null;
                const raw = ep.id != null ? ep.id : (ep.path || ep.cid || "");
                const rp = String(raw).replace(/^\/+|\/+$/g, "");
                const pKey = provKeyOf({ kind: "mount", mountId: mid, mountKind: k === "mount" ? "local" : k });
                return { prov: pKey, cid: rp, isMount: true };
            }
            if (k === "gdrive" || k === "gd") {
                const did = Number(ep.drive_id || job.drive_id || 0);
                if (!did) return null;
                return { prov: provKeyOf({ kind: "gd", driveId: did }), cid: String(ep.id || ep.cid || ep.folder_id || "root"), isMount: false };
            }
            return null;
        };

        const targets = [];
        const dstT = epToTarget(dstEp, job.dst_cid);
        if (dstT) targets.push(dstT);
        if (isMove && job.state === "done") {
            const srcT = epToTarget(srcEp, "");
            if (srcT) targets.push(srcT);
            // 移动成功后清掉源列表里可能仍残留的已移走项勾选态
            const movedIds = (Array.isArray(opts.selected_items) ? opts.selected_items : [])
                .map((x) => String((x && (x.id || x.fid)) || ""))
                .filter(Boolean);
            if (movedIds.length) clearSelectionForFids(movedIds);
        }
        if (!targets.length) return;

        // 延后 400ms 待 RapidRunner 退出收尾完成 115 / 挂载缓存失效，再同步刷新主栏与双栏
        setTimeout(() => {
            for (const t of targets) {
                invalidate([t.cid], t.prov, { force: t.isMount });
            }
            if (window.HubDual && window.HubDual.isDual && window.HubDual.isDual() && window.HubDual.getDualTarget) {
                const dt = window.HubDual.getDualTarget();
                if (dt) {
                    const isDM = dt.kind === "mount";
                    const normD = (v) => isDM ? String(v == null ? "" : v).replace(/^\/+|\/+$/g, "") : String(v || "");
                    const dualLoc = normD(dt.cid);
                    const hitDual = targets.some((t) =>
                        t.prov === dt.prov
                        && (t.cid === dualLoc || (dt.path || []).some((n) => normD(n.cid) === t.cid))
                    );
                    if (hitDual && typeof window.HubDual.refreshSilent === "function") {
                        window.HubDual.refreshSilent({ force: isDM, skipMem: true });
                    }
                }
            }
        }, 400);
    }

    function registerAction(def) {
        if (!def || !def.id) return;
        const idx = ACTIONS.findIndex((a) => a.id === def.id);
        if (idx >= 0) ACTIONS[idx] = def;
        else ACTIONS.push(def);
    }

    function addBackgroundTab(view, pane) {
        ensureAtLeastOneTab();
        if (D.tabs.length >= MAX_TABS) return 0;
        const id = D.nextTabId++;
        const p = (pane === "a" || pane === "b") ? pane : (curMainSlot() === "a" ? "b" : "a");
        D.tabs.push({ id, pane: p, view });
        persistTabs();
        renderTabs();
        return id;
    }

    const dualBridge = {
        state: () => {
            const cs = curShortcuts();
            return {
                activeTabId: D.activeTabId,
                dualTabId: D.dualTabId,
                limit: D.limit,
                cooldownUntil: D.cooldownUntil,
                openReady: !!(cs && cs.profile && cs.profile.open_ready),
                src: cloneSrc(D.src),
                cid: D.cid,
                path: (D.path || []).map((n) => ({ cid: n.cid, name: n.name })),
                page: D.page,
                order: D.order,
                asc: D.asc,
                total: D.total,
                items: D.items.slice(),
                searchMode: D.searchMode,
                fileFilter: cloneFileFilter(D.fileFilter),
                localFilter: D.localFilter,
                flatMode: D.flatMode,
                fetchedAt: D.fetchedAt,
                viewMode: D.viewMode,
                gridSize: D.gridSize,
                win: window.HubScroll ? window.HubScroll.cloneWin(D.win) : null,
            };
        },
        isFilterOn,
        isVirtualList,
        isFilterBlockedRoot,
        filterKeyOf,
        cloneFileFilter,
        openFilterPopover,
        closeFilterPop,
        measureViewport: measureDriveViewport,
        syncViewportMode,
        isScrollMode: isMainScroll,
        setScrollMode,
        setMainDiffMap: (map, includeNested) => {
            D.diffMap = map || null;
            D.diffIncludeNested = !!includeNested;
            if (isMainScroll()) {
                if (D.vlist) D.vlist.clearNodes();
                // S1：仅重绘差异标记，绝不派发 hubdrive:rows 避免与 recomputeAndApplyDiff 无限递归
                renderTable({ emitRows: false });
            }
        },
        ensureRowRendered: (fid) => {
            if (fid) scrollMainToItemId(String(fid));
        },
        getTabs: () => D.tabs.map((t) => ({ id: t.id, pane: t.pane === "b" ? "b" : "a", view: t.id === D.activeTabId ? snapshotCurrentView() : t.view })),
        getTabView: (id) => {
            const t = D.tabs.find((x) => x.id === Number(id));
            if (!t) return null;
            return t.id === D.activeTabId ? snapshotCurrentView() : t.view;
        },
        setTabPane: (id, pane) => {
            const t = D.tabs.find((x) => x.id === Number(id));
            if (!t) return false;
            t.pane = pane === "b" ? "b" : "a";
            persistTabs();
            return true;
        },
        setDualTab: (id) => {
            D.dualTabId = Number(id || 0);
            persistTabs();
            renderTabs();
        },
        setLimit: (lim) => {
            const n = Math.floor(Number(lim || 100));
            D.limit = (Number.isFinite(n) && n >= 1 && n <= 200) ? n : 100;
            localStorage.setItem("hub115_drv_limit", String(D.limit));
            const drvPs = $("#drvPageSize");
            if (drvPs && H.syncPageSizeSelect) H.syncPageSizeSelect(drvPs, D.limit, (v) => `每页 ${v} 条`);
            if (isGD()) { D.src.pageToken = ""; D.src.tokenStack = []; }
            else { D.page = 1; }
            fetchPage();
            try { document.dispatchEvent(new CustomEvent("hubdrive:limit", { detail: { limit: D.limit } })); } catch (_) {}
        },
        addBackgroundTab,
        openNewTab,
        closeTab,
        openTabCtxMenu,
        maxTabs: MAX_TABS,
        cloneView: () => snapshotCurrentView(),
        cloneSrc,
        tabDisplayMeta,
        persistTabs,
        renderTabs,
        activate: (tabId, opts) => switchTab(tabId, opts),
        enterDir: (cid, page) => enterDir(cid, page),
        goParentDir: () => goParentDir(),
        provKeyOf,
        folderIdOfView,
        buildListUrl,
        itemsOrderMatches,
        enrichItemsInPlace,
        dropPageMem,
        memGet: (view, lim) => {
            const k = pageMemKeyFor(view, lim);
            return k ? (PAGE_MEM.get(k) || null) : null;
        },
        memPut: (view, payload, lim) => {
            const k = pageMemKeyFor(view, lim);
            if (k) putPageMem(k, payload);
        },
        readPermSnap: (prov, fid) => readPermSnapMap()[permSnapKeyFor(prov, fid)] || null,
        setCooldown,
        isShortcutActive: isDriveShortcutActive,
        openMoveModal,
        directSameStorageOp,
        directCrossStorageOp,
        openRapidModal: (items, extra) => openRapidForItems(items, extra),
        effectiveItems,
        visibleItems: () => visibleItems(),
        selectFids: (fids) => {
            // 只接受当前视图真正可见的条目：平面网格里折成分组标题的文件夹不得被批量选入
            const vis = new Set(selectableItems().map((x) => String(x.id)));
            const list = (fids || []).map(String).filter((id) => vis.has(id));
            D.selected = new Set(list);
            D.focusFid = list[0] || "";
            D.lastAnchorFid = D.focusFid;
            syncRowSelectionUI();
            renderActionState();
        },
        registerAction,
        renderActionState,
        itemIcon,
        itemTypeLabel,
        newTabSpecFor,
        isAnySubPaneActive,
        syncViewChrome: () => {
            syncMainViewChrome();
            // 单 / 双栏切换会改变有效视图模式（分栏仅单栏可用），需要把内容重绘到新的容器
            if (D.renderedVm && D.renderedVm !== effectiveViewMode()) { rerenderMain(); renderActionState(); }
        },
        closeMenus: () => { closeCtxMenu(); closeMoreMenu(); closeTabCtxMenu(); $("#drvAccPop")?.classList.remove("show"); },
        rerenderMainTable: renderTable,
        runActionById: (act) => {
            const a = actionById(act);
            const ctx = buildActionCtx();
            if (a && a.provs.includes(ctx.prov) && a.enabled(ctx)) a.run(ctx);
        },
        isSysRootFolder,
        starBtnHtml,
        toggleStarForProvider,
    };

    bindDrive();
    window.HubDrive = { load, refresh, switchSource, onMasterSaved, prewarm, invalidate, onTransferJobFinished, openLocation, itemIcon, highlightShortcut, closeInspector, dual: dualBridge };
    if (location.hash.startsWith("#drive")) {
        load(location.hash.slice(1).split("/").slice(1)).catch((e) => toast(e.message, "err"));
    }
})();
