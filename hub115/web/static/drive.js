/* hub115 多云文件浏览（115 主账号实时联动 + Google Drive 只读浏览与纯秒传触发） */
(function () {
    "use strict";
    const H = window.Hub;
    if (!H) return;
    const { $, $$, esc, ic, api, toast, copyText, fmtBytes, fmtNum, fmtShortTs, go, openMasterModal } = H;

    const VID_EXTS = new Set([".mkv", ".mp4", ".avi", ".mov", ".wmv", ".flv", ".webm", ".ts", ".m2ts", ".iso", ".rmvb", ".m4v", ".mpg", ".mpeg"]);
    const SUB_EXTS = new Set([".srt", ".ass", ".ssa", ".vtt", ".sub", ".sup", ".idx"]);
    const IMG_EXTS = new Set([".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".svg", ".heic"]);
    const ARC_EXTS = new Set([".zip", ".rar", ".7z", ".tar", ".gz", ".xz", ".tgz"]);
    const AUD_EXTS = new Set([".flac", ".mp3", ".aac", ".wav", ".m4a", ".ogg", ".opus", ".ape", ".dsf", ".dff"]);
    const DOC_EXTS = new Set([".nfo", ".txt", ".pdf", ".md", ".doc", ".docx", ".xls", ".xlsx", ".json", ".xml"]);

    const D = {
        // 多云数据源抽象：kind="115" | "gd"
        src: {
            kind: "115",
            driveId: 0,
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
        pins: [],
        cooldownUntil: 0,
        cdTimer: null,
        reqSeq: 0,
        abortCtrl: null,
        // 多目录标签页（最多 10 个，支持跨 115/GD 秒切对照洗版）
        tabs: [],
        activeTabId: 0,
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
        mvBlockedSet: new Set(),
        mvCid: "0",
        mvPath: [],
        mvPage: 1,
        mvTotal: 0,
        mvScope: null,
        delFids: [],
        delMode: "delete",
        delDstCid: "",
        delPreview: null,
        delExpectText: "",
    };

    if (![50, 100, 200].includes(D.limit)) D.limit = 100;

    function isGD() { return D.src.kind === "gd"; }
    function curProvKey() { return isGD() ? `gd:${D.src.driveId}` : "115"; }
    function dirSizeKey(id) { return `${curProvKey()}:${id}`; }
    function isMediaProbeable(it) {
        if (!it || it.is_dir || it.is_native_doc || it.is_shortcut) return false;
        const e = extOf(it);
        return VID_EXTS.has(e) || AUD_EXTS.has(e);
    }
    function mediaRefOf(it) {
        const C = window.HubClouds;
        const drv = isGD() && C ? C.getDrive(D.src.driveId) : null;
        return {
            provider: curProvKey(),
            fileId: it.id,
            name: it.name,
            path: fullPathOf(it),
            size: Number(it.size || 0),
            label: isGD() ? (drv ? drv.name : "GD") : "115",
        };
    }

    function extOf(it) {
        if (it.ext) return String(it.ext).toLowerCase();
        const nm = String(it.name || "");
        const idx = nm.lastIndexOf(".");
        return idx > 0 ? nm.slice(idx).toLowerCase() : "";
    }

    function itemIcon(it) {
        if (it.is_dir) return `<span class="drv-ic dir">${ic("folder")}</span>`;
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
        const p = curPathPrefix();
        const rel = (it && Array.isArray(it._relNodes)) ? it._relNodes.map((n) => "/" + n.name).join("") : "";
        return (p === "/" ? "" : p) + rel + "/" + it.name;
    }

    // 条目完整路径节点（兼容展开出来的子孙行）
    function pathNodesOf(it) {
        return [...(D.path || []), ...((it && Array.isArray(it._relNodes)) ? it._relNodes : []), { cid: it.id, name: it.name }];
    }

    function updateHash() {
        let h = "#drive";
        if (isGD()) {
            h = `#drive/gd/${D.src.driveId}/${encodeURIComponent(D.src.folderId || "root")}`;
        } else {
            h = D.page > 1 ? `#drive/${D.cid}/${D.page}` : (D.cid !== "0" ? `#drive/${D.cid}` : "#drive");
        }
        if (location.hash !== h) history.replaceState(null, "", h);
    }

    // ============================================================ 多云切换栏
    function renderCloudList() {
        const listEl = $("#drvCloudList");
        if (!listEl) return;
        const C = window.HubClouds;
        const drives = C ? C.getDrives() : [];
        const s115 = D.shortcuts || {};
        const p115 = s115.profile || {};
        const on115 = !isGD();

        let html = `<div class="drv-cloud-item ${on115 ? "on" : ""}" data-clsrc="115">
            <div class="drv-cloud-ic p115-ic"><img src="/static/icon-115.svg?v=1" alt="115" class="p115-logo"></div>
            <div class="drv-cloud-meta">
                <div class="drv-cloud-name"><span class="cl-dot ${s115.configured ? "ok" : "err"}"></span><span>115 主账号</span></div>
                <div class="drv-cloud-sub"><span>${esc(p115.user_name || (s115.configured ? (p115.uid_masked || "已登录") : "未登录"))}</span></div>
            </div>
            <button class="drv-cloud-gear" type="button" data-clcfg="115" title="查看 115 主账号详情">${ic("settings")}</button>
        </div>`;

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
        listEl.innerHTML = html;
    }

    function syncSourceChrome() {
        const gd = isGD();
        $("#drvShell").classList.toggle("mode-gd", gd);
        $("#drv115Nav").style.display = gd ? "none" : "";
        $("#drvGdNav").style.display = gd ? "" : "none";
        $("#drvCloudSearchBtn").style.display = gd ? "none" : "";
        $("#drvGdRapidCurBtn").style.display = gd ? "" : "none";
        $("#drvJumpBox").style.display = gd ? "none" : "";
        $("#drvSearchInp").placeholder = gd ? "过滤当前页文件名…" : "过滤当前页 · 回车云端搜索…";
        renderCloudList();
        renderTabs();
        renderActionState();
    }

    async function switchSource(target) {
        if (!target || target.kind === "115") {
            D.src.kind = "115";
            D.src.driveId = 0;
            D.searchMode = false;
            D.searchQ = "";
            D.localFilter = "";
            $("#drvSearchInp").value = "";
            $("#drvSearchClr").style.display = "none";
            syncSourceChrome();
            await loadShortcuts().catch(() => {});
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
        const d = await api("/api/drive/shortcuts");
        D.shortcuts = d;
        const pf = d.profile || {};
        const displayNick = pf.user_name || (d.configured ? (d.provider_label || "115 网盘") : "尚未登录");
        $("#drvProvName").textContent = displayNick;
        $("#drvProvSub").textContent = d.configured
            ? (`115 网盘 · ${pf.uid_masked || d.uid_masked || "主账号"}`)
            : "点击扫码登录 115 主账号";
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

        const maps = d.mappings || [];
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
        if ($("#drvAccPop").classList.contains("show")) renderAccPop();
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

    function toggleAccPop(anchorEl) {
        const pop = $("#drvAccPop");
        if (pop.classList.contains("show")) {
            pop.classList.remove("show");
            return;
        }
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
        const rootBtn = $("#drvRootShortcut");
        if (rootBtn) rootBtn.classList.toggle("on", !isGD() && D.cid === "0" && !D.searchMode);
        $$("#drvMapList .drv-nav-item").forEach((b) => {
            b.classList.toggle("on", !isGD() && !D.searchMode && !!b.dataset.cid && b.dataset.cid === D.cid);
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
        $("#drvInfoToggleBtn").classList.remove("on");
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
            $("#drvInfoToggleBtn").classList.add("on");
        }
        if (item) {
            $("#drvInsIcon").innerHTML = itemIcon(item);
            $("#drvInsTitle").textContent = item.name;
            $("#drvInsTitle").title = item.name;
        }

        const cacheKey = isGD() ? `gd:${D.src.driveId}:${fid}` : `115:${fid}`;
        const cached = !opts.force ? D.insCache.get(cacheKey) : null;
        if (cached && (Date.now() - cached.ts) < 120000) {
            if (isGD()) { renderGdInspector(cached.data, item); updateRowSizeCell(fid, cached.data); }
            else { renderInspectorData(cached.data, item); updateRowSizeCell(fid, cached.data); }
            return;
        }

        const seq = ++D.insSeq;
        if (D.insAbort) { try { D.insAbort.abort(); } catch (_) {} }
        const ctrl = new AbortController();
        D.insAbort = ctrl;

        $("#drvInsBody").innerHTML = `<div class="drv-ins-card"><div class="drv-ins-loading">正在获取云端详情…</div></div>`;
        try {
            const url = isGD()
                ? `/api/gd/${D.src.driveId}/info?id=${encodeURIComponent(fid)}${opts.force ? "&refresh=1" : ""}`
                : `/api/drive/info?fid=${encodeURIComponent(fid)}${opts.force ? "&force=1" : ""}`;
            const r = await fetch(url, { credentials: "same-origin", signal: ctrl.signal });
            if (r.status === 401) { location.href = "/login"; return; }
            const data = await r.json().catch(() => ({}));
            if (seq !== D.insSeq) return;
            if (!r.ok || data.ok === false) {
                if (data.cooldown) setCooldown(data.cooldown);
                throw new Error(data.error || ("HTTP " + r.status));
            }
            const payload = isGD() ? (data.item || data) : data;
            D.insCache.set(cacheKey, { ts: Date.now(), data: payload });
            if (D.insCache.size > 200) D.insCache.delete(D.insCache.keys().next().value);
            if (isGD()) { renderGdInspector(payload, item); updateRowSizeCell(fid, payload); }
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
        const prov = isGD() ? `gd:${D.src.driveId}` : "115";
        const ttlSec = (rawVal === null || rawVal === undefined || String(rawVal).trim() === "") ? null : Number(rawVal);
        if (ttlSec !== null && (!Number.isFinite(ttlSec) || ttlSec < 0 || !Number.isInteger(ttlSec))) {
            toast("缓存时间请输入 >= 0 的整数秒（0 表示永久缓存）", "err");
            return;
        }
        const res = await api("/api/drive/cache-policy", {
            body: { provider: prov, folder_id: folderId, ttl_sec: ttlSec },
        });
        const pol = res.policy || null;
        const cacheKey = isGD() ? `gd:${D.src.driveId}:${folderId}` : `115:${folderId}`;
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
        const locStr = paths.length ? ("根目录 / " + paths.map((n) => n.name).join(" / ")) : "根目录";
        const parentCid = info.parent_cid || (paths.length ? paths[paths.length - 1].cid : "0");
        const fullCopyPath = (paths.length ? "/" + paths.map((n) => n.name).join("/") : "") + "/" + name;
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
        const embyHtml = sc.controlled
            ? `<div class="drv-ins-emby"><span>Emby 映射「<b>${esc(sc.label || sc.mapping)}</b>」</span><span class="badge b-green">STRM ${fmtNum(info.local_strm || 0)}</span></div>`
            : `<div class="drv-ins-emby off"><span>${sc.excluded ? "命中排除规则（不同步 STRM）" : "非 Emby 映射目录（不同步 STRM）"}</span></div>`;
        const cacheCardHtml = isDir ? renderCachePolicyCard(info.id, info.cache_policy) : "";
        const tidyBtnHtml = isDir && !info.locked && String(info.id) !== "0"
            ? `<div style="margin-top:10px;display:flex;flex-direction:column;gap:6px">
                <button class="btn btn-primary btn-sm btn-block" type="button" id="drvIns115TidyBtn">${ic("wand")}媒体智能整理此目录…</button>
                <button class="btn btn-ghost btn-sm btn-block" type="button" id="drvIns115ReidBtn">${ic("edit")}修正识别 / 重新整理…</button>
                <button class="btn btn-ghost btn-sm btn-block" type="button" id="drvIns115MergeBtn">${ic("merge")}合并入库 &amp; 自动洗版…</button>
               </div>`
            : "";
        const miBtnHtml = !isDir && isMediaProbeable({ is_dir: false, name, ext: fakeIt.ext })
            ? `<div style="margin-top:10px;display:flex;flex-direction:column;gap:6px">
                <button class="btn btn-ghost btn-sm btn-block" type="button" id="drvIns115MiBtn">${ic("film")}查看官方 MediaInfo 媒体信息</button>
                ${VID_EXTS.has(fakeIt.ext) ? `<button class="btn btn-ghost btn-sm btn-block" type="button" id="drvIns115ReidBtn">${ic("edit")}修正识别 / 重新整理…</button>` : ""}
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
    const PAGE_MEM = new Map();  // 进程内存轻量目录视图 LRU（上限 40，切回近期浏览过的目录 0ms 无闪烁）
    const PAGE_MEM_MAX = 40;

    function pageMemKey(prov, folderId) {
        return `${prov}:${folderId || "0"}:${D.order}:${D.asc ? 1 : 0}:${D.page}:${D.limit}`;
    }

    function putPageMem(k, val) {
        PAGE_MEM.delete(k);
        PAGE_MEM.set(k, val);
        while (PAGE_MEM.size > PAGE_MEM_MAX) PAGE_MEM.delete(PAGE_MEM.keys().next().value);
    }

    function dropPageMem(prov, folderId) {
        if (folderId === "*") {
            const pfx = `${prov || "115"}:`;
            for (const k of Array.from(PAGE_MEM.keys())) {
                if (k.startsWith(pfx)) PAGE_MEM.delete(k);
            }
            return;
        }
        const pfx = `${prov || curProvKey()}:${folderId || (isGD() ? D.src.folderId : D.cid)}:`;
        for (const k of Array.from(PAGE_MEM.keys())) {
            if (k.startsWith(pfx)) PAGE_MEM.delete(k);
        }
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

    function gdOrderKey() {
        if (D.order === "file_size") return "size";
        if (D.order === "user_utime") return "time";
        return "name";
    }

    async function fetchPage(opts) {
        opts = opts || {};
        const force = !!opts.force;
        const seq = ++D.reqSeq;
        if (D.abortCtrl) { try { D.abortCtrl.abort(); } catch (_) {} }
        const ctrl = new AbortController();
        D.abortCtrl = ctrl;

        const curKeyId = isGD() ? (D.src.folderId || "root") : D.cid;
        const canUsePermSnap = !force && !D.searchMode && !D.localFilter
            && (isGD() ? (!D.src.pageToken && D.order === "file_name" && D.asc) : (D.page === 1 && D.order === "file_name" && D.asc));
        const memK = (!D.searchMode && !D.localFilter && (!isGD() || !D.src.pageToken)) ? pageMemKey(curProvKey(), curKeyId) : "";
        if (force) {
            dropPermSnap(curProvKey(), curKeyId);
            dropPageMem(curProvKey(), curKeyId);
        }

        let hydratedFromSnap = false;
        let skipNetwork = false;
        const prevRev = D.cacheRev || "";
        const prevCid = curKeyId;
        if (!force && memK && PAGE_MEM.has(memK)) {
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
                D.selected.clear();
                D.focusFid = "";
                D.lastAnchorFid = "";
                hydratedFromSnap = true;
                // 非根目录若仅命中半成品单页缓存（无 treeCached / sqliteIndex 且未超限），仍静默回源一次以拉起/获取完整子树与文件夹大小
                const hasCompleteTree = !!(m.treeCached || m.sqliteIndex || m.treeOversized || (!isGD() && D.cid === "0") || (isGD() && (!D.src.folderId || D.src.folderId === "root")));
                skipNetwork = stillFresh && hasCompleteTree && !opts.silent;
                D.fetchedAt = m.ts;
                updateHash();
                syncActiveTabMeta();
                renderAll();
                if (skipNetwork) { syncExpandAfterFetch(false); return; }
            }
        }
        if (!hydratedFromSnap && canUsePermSnap) {
            const snap = readPermSnapMap()[permSnapKeyFor(curProvKey(), curKeyId)];
            const snapValid = snap && Array.isArray(snap.items) && (!snap.expiresAt || Date.now() < snap.expiresAt);
            if (snapValid) {
                D.path = snap.path || D.path || [];
                D.items = snap.items;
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
                D.selected.clear();
                D.focusFid = "";
                D.lastAnchorFid = "";
                hydratedFromSnap = true;
                renderAll();
            }
        }

        if (!hydratedFromSnap && !opts.silent) {
            D.selected.clear();
            D.focusFid = "";
            D.lastAnchorFid = "";
            renderActionState();
        }
        closeCtxMenu();
        closeMoreMenu();
        if (!hydratedFromSnap && !opts.silent) closeInspector();

        if (!isGD() && D.shortcuts && D.shortcuts.configured === false && !force) {
            renderUnconfigured115();
            return;
        }
        let skelTimer = (hydratedFromSnap || opts.silent)
            ? null
            : setTimeout(() => {
                if (seq !== D.reqSeq) return;
                renderSkeleton();
                const ct = $("#drvCacheTag");
                if (ct) { ct.textContent = "加载中…"; ct.className = "drv-cache-tag"; }
            }, 220);

        let url;
        if (isGD()) {
            const p = new URLSearchParams({
                folder: D.src.folderId || "root",
                corpus: D.src.corpus || "my_drive",
                drive_id: D.src.sharedDriveId || "",
                page_token: D.src.pageToken || "",
                limit: String(D.limit),
                order: gdOrderKey(),
                asc: D.asc ? "1" : "0",
            });
            if (force) p.set("refresh", "1");
            url = `/api/gd/${D.src.driveId}/list?${p.toString()}`;
        } else {
            const off = (Math.max(1, D.page) - 1) * D.limit;
            if (D.searchMode && D.searchQ) {
                url = `/api/drive/search?cid=${encodeURIComponent(D.cid)}&q=${encodeURIComponent(D.searchQ)}&offset=${off}&limit=${D.limit}${force ? "&force=1" : ""}`;
            } else {
                url = `/api/drive/list?cid=${encodeURIComponent(D.cid)}&offset=${off}&limit=${D.limit}&o=${encodeURIComponent(D.order)}&asc=${D.asc ? 1 : 0}${force ? "&force=1" : ""}`;
            }
        }

        try {
            const r = await fetch(url, { credentials: "same-origin", signal: ctrl.signal });
            if (r.status === 401) { location.href = "/login"; return; }
            const data = await r.json().catch(() => ({}));
            if (seq !== D.reqSeq) return;
            if (!r.ok || data.ok === false) {
                if (data.cooldown) setCooldown(data.cooldown);
                throw Object.assign(new Error(data.error || ("HTTP " + r.status)), { data, status: r.status });
            }
            if (skelTimer) clearTimeout(skelTimer);
            const nextRev = String(data.cache_rev || "");
            const sameSilentRev = !!(opts.silent && !force && prevRev && nextRev && prevRev === nextRev && prevCid === curKeyId && D.items.length > 0);
            if (isGD()) {
                D.src.corpus = data.corpus_kind || D.src.corpus;
                D.src.sharedDriveId = data.shared_drive_id || D.src.sharedDriveId;
                D.src.folderId = data.folder_id || D.src.folderId;
                D.src.nextPageToken = data.next_page_token || "";
                D.path = (data.path || []).map((n) => ({ cid: n.id, name: n.name }));
                D.items = data.items || [];
                D.total = Number(data.total || D.items.length);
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
            } else {
                D.path = data.path || D.path || [];
                D.total = Number(data.count || 0);
                D.items = data.items || [];
                D.scope = data.scope || null;
                D.fromCache = !!data.from_cache;
                D.treeCached = !!data.tree_cached;
                D.treeWarming = !!data.tree_warming;
                D.treeDirty = !!data.tree_dirty;
                D.treeReconciling = !!data.tree_reconciling;
                D.sqliteIndex = !!data.sqlite_index;
                D.cacheRev = nextRev;
                D.cachePolicy = data.cache_policy || null;
                D.cacheExpiresAt = Number(data.cache_expires_at || 0);
                if (data.cooldown > 0) setCooldown(data.cooldown);
                highlightShortcut();
                scheduleWarmBackfill();
            }
            D.fetchedAt = Date.now();
            const isPermOrSq = !!(D.sqliteIndex || (D.cachePolicy && D.cachePolicy.is_permanent));
            if (memK) {
                putPageMem(memK, {
                    ts: D.fetchedAt,
                    isPerm: isPermOrSq,
                    path: D.path,
                    total: D.total,
                    items: D.items.slice(),
                    scope: D.scope,
                    treeCached: D.treeCached,
                    treeOversized: D.treeOversized,
                    sqliteIndex: D.sqliteIndex,
                    cacheRev: D.cacheRev,
                    cachePolicy: D.cachePolicy,
                    cacheExpiresAt: D.cacheExpiresAt,
                });
            }
            // 永久缓存 / Emby 本地索引 / 长效缓存 (>=1h) 目录首屏写入浏览器轻量快照（若正在后台建树则等建树完成回填时再写入，避免把无大小半成品冻进本地）
            const longTtl = !!(D.cachePolicy && D.cachePolicy.source !== "default" && Number(D.cachePolicy.effective_ttl || 0) >= 3600);
            const readyToPersistSnap = (!D.treeWarming && !D.treeReconciling) || D.treeCached || D.sqliteIndex;
            if (readyToPersistSnap && (isPermOrSq || longTtl) && !D.searchMode && (isGD() ? (!D.src.pageToken && D.order === "file_name" && D.asc) : (D.page === 1 && D.order === "file_name" && D.asc))) {
                savePermSnap(curProvKey(), isGD() ? (D.src.folderId || "root") : D.cid, {
                    path: D.path, total: D.total, items: D.items, scope: D.scope,
                    treeCached: D.treeCached, sqliteIndex: D.sqliteIndex, cacheRev: D.cacheRev, cachePolicy: D.cachePolicy,
                    expiresAt: (!isPermOrSq && D.cacheExpiresAt > 0) ? (D.cacheExpiresAt * 1000) : 0,
                });
            }
            updateHash();
            syncActiveTabMeta();
            pruneHiddenSelection();
            const expComplete = !D.expanded.size || Array.from(D.expanded).every((id) => D.expKids.has(id));
            if (sameSilentRev && expComplete && !D.treeWarming && !D.treeReconciling && !D.treeDirty) {
                renderPager();
                renderActionState();
            } else {
                renderAll();
                syncExpandAfterFetch(force);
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
        }
    }

    function scheduleWarmBackfill() {
        if (D.warmTimer) { clearTimeout(D.warmTimer); D.warmTimer = null; }
        const needPoll = !!(D.treeWarming || D.treeReconciling || D.treeDirty);
        if (!needPoll) return;
        const startRev = D.cacheRev || "";
        if (isGD()) {
            const snapDrive = D.src.driveId;
            const snapFolder = D.src.folderId;
            const snapTok = D.src.pageToken;
            let tries = 0;
            const pollOnce = async () => {
                tries++;
                if (!isGD() || D.src.driveId !== snapDrive || D.src.folderId !== snapFolder || D.src.pageToken !== snapTok) return;
                try {
                    const p = new URLSearchParams({
                        folder: snapFolder || "root",
                        corpus: D.src.corpus || "my_drive",
                        drive_id: D.src.sharedDriveId || "",
                        page_token: snapTok || "",
                        limit: String(D.limit),
                        order: gdOrderKey(),
                        asc: D.asc ? "1" : "0",
                    });
                    const r = await fetch(`/api/gd/${snapDrive}/list?${p.toString()}`, { credentials: "same-origin" });
                    if (!r.ok) return;
                    const data = await r.json().catch(() => ({}));
                    if (!isGD() || D.src.driveId !== snapDrive || D.src.folderId !== snapFolder || D.src.pageToken !== snapTok) return;
                    const stillBusy = !!(data.tree_warming || data.tree_reconciling || data.tree_dirty);
                    const revChanged = !!(data.cache_rev && data.cache_rev !== startRev);
                    if (data.tree_cached && (!stillBusy || revChanged)) {
                        D.items = data.items || D.items;
                        D.total = Number(data.total || D.items.length);
                        D.treeCached = true;
                        D.treeWarming = !!data.tree_warming;
                        D.treeReconciling = !!data.tree_reconciling;
                        D.treeDirty = !!data.tree_dirty;
                        D.treeOversized = false;
                        D.fromCache = true;
                        D.cacheRev = String(data.cache_rev || D.cacheRev || "");
                        D.cacheExpiresAt = Number(data.cache_expires_at || 0);
                        D.fetchedAt = Date.now();
                        const isPermNow = !!(D.cachePolicy && D.cachePolicy.is_permanent);
                        const mk = pageMemKey(curProvKey(), snapFolder || "root");
                        if (mk) {
                            putPageMem(mk, {
                                ts: D.fetchedAt, isPerm: isPermNow, path: D.path, total: D.total,
                                items: D.items.slice(), scope: D.scope, treeCached: true, treeOversized: false,
                                sqliteIndex: false, cacheRev: D.cacheRev, cachePolicy: D.cachePolicy, cacheExpiresAt: D.cacheExpiresAt,
                            });
                        }
                        const longTtlNow = !!(D.cachePolicy && D.cachePolicy.source !== "default" && Number(D.cachePolicy.effective_ttl || 0) >= 3600);
                        if ((isPermNow || longTtlNow) && !D.src.pageToken && D.order === "file_name" && D.asc) {
                            savePermSnap(curProvKey(), snapFolder || "root", {
                                path: D.path, total: D.total, items: D.items, scope: D.scope,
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
                        renderTable();
                        renderHeadStat();
                        renderPager();
                    }
                } catch (_) {}
            };
            D.warmTimer = setTimeout(pollOnce, 1600);
            return;
        }
        // 115 非根目录子文件夹后台子树预热 / 局部对账静默回填（不丢当前选中与滚动位置）
        if (D.searchMode || D.cid === "0") return;
        const snapCid = D.cid;
        const snapPage = D.page;
        const isPerm = !!(D.cachePolicy && D.cachePolicy.is_permanent);
        const onlyReconciling = !D.treeWarming && (D.treeReconciling || D.treeDirty);
        const maxTries = onlyReconciling ? 25 : (isPerm ? 96 : 16);
        const stepMs = onlyReconciling ? 2000 : (isPerm ? 2500 : 1800);
        let tries = 0;
        const poll115 = async () => {
            tries++;
            if (isGD() || D.searchMode || D.cid !== snapCid || D.page !== snapPage) return;
            try {
                const off = (Math.max(1, snapPage) - 1) * D.limit;
                const url = `/api/drive/list?cid=${encodeURIComponent(snapCid)}&offset=${off}&limit=${D.limit}&o=${encodeURIComponent(D.order)}&asc=${D.asc ? 1 : 0}`;
                const r = await fetch(url, { credentials: "same-origin" });
                if (!r.ok) return;
                const data = await r.json().catch(() => ({}));
                if (isGD() || D.searchMode || D.cid !== snapCid || D.page !== snapPage) return;
                const stillBusy = !!(data.tree_warming || data.tree_reconciling || data.tree_dirty);
                const revChanged = !!(data.cache_rev && data.cache_rev !== startRev);
                if (data.tree_cached && (!stillBusy || revChanged)) {
                    D.items = data.items || D.items;
                    D.total = Number(data.count || D.items.length);
                    D.treeCached = true;
                    D.treeWarming = !!data.tree_warming;
                    D.treeReconciling = !!data.tree_reconciling;
                    D.treeDirty = !!data.tree_dirty;
                    D.fromCache = true;
                    D.cacheRev = String(data.cache_rev || D.cacheRev || "");
                    D.cacheExpiresAt = Number(data.cache_expires_at || 0);
                    D.fetchedAt = Date.now();
                    // 后台建树 / 对账完成后立即覆写正确的 PAGE_MEM 与 localStorage 永久快照
                    const isPermNow = !!(D.cachePolicy && D.cachePolicy.is_permanent);
                    const mk = pageMemKey(curProvKey(), snapCid);
                    if (mk) {
                        putPageMem(mk, {
                            ts: D.fetchedAt, isPerm: isPermNow, path: D.path, total: D.total,
                            items: D.items.slice(), scope: D.scope, treeCached: true, treeOversized: false,
                            sqliteIndex: false, cacheRev: D.cacheRev, cachePolicy: D.cachePolicy, cacheExpiresAt: D.cacheExpiresAt,
                        });
                    }
                    const longTtlNow = !!(D.cachePolicy && D.cachePolicy.source !== "default" && Number(D.cachePolicy.effective_ttl || 0) >= 3600);
                    if ((isPermNow || longTtlNow) && D.page === 1 && D.order === "file_name" && D.asc) {
                        savePermSnap(curProvKey(), snapCid, {
                            path: D.path, total: D.total, items: D.items, scope: D.scope,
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
        const rows = [];
        for (let i = 0; i < 8; i++) {
            const w = 36 + ((i * 19) % 44);
            rows.push(`<tr class="drv-skel"><td></td><td><i style="width:${w}%"></i></td><td class="drv-col-rapid"></td><td><i style="width:65%"></i></td><td><i style="width:60%"></i></td><td><i style="width:75%"></i></td><td></td></tr>`);
        }
        $("#drvTbody").innerHTML = rows.join("");
    }

    function renderUnconfigured115() {
        D.items = [];
        D.total = 0;
        D.path = [];
        D.scope = null;
        renderCrumb();
        renderBanners();
        renderHeadStat();
        renderPager();
        $("#drvTbody").innerHTML = `<tr><td colspan="7" class="empty" style="padding:48px 16px">
            <div style="font-size:15px;font-weight:600;color:var(--text-1);margin-bottom:6px">尚未接入 115 主账号</div>
            <div style="margin-bottom:14px;color:var(--text-3);font-size:13px">支持 115 App 扫码或直接粘贴主账号 Cookie 接入，保存后将自动签发 OpenAPI 并载入云盘目录</div>
            <div style="display:flex;gap:8px;justify-content:center">
                <button class="btn btn-primary btn-sm" id="drvUnconfLoginBtn" type="button">${ic("key")}扫码 / Cookie 登录主账号</button>
                <button class="btn btn-ghost btn-sm" id="drvUnconfRefreshBtn" type="button">刷新状态</button>
            </div>
        </td></tr>`;
        const bL = $("#drvUnconfLoginBtn"); if (bL) bL.onclick = () => openMasterModal("work");
        const bR = $("#drvUnconfRefreshBtn"); if (bR) bR.onclick = () => refresh();
    }

    function renderError(msg, status, errData) {
        if (isGD()) {
            $("#drvTbody").innerHTML = `<tr><td colspan="7" class="empty" style="padding:40px 16px">
                <div style="margin-bottom:10px;color:var(--danger)">${esc(msg)}</div>
                <div style="display:flex;gap:8px;justify-content:center">
                    <button class="btn btn-primary btn-sm" id="drvErrGdCfgBtn" type="button">检查代理与授权配置</button>
                    <button class="btn btn-ghost btn-sm" id="drvErrRetryBtn" type="button">重试</button>
                </div>
            </td></tr>`;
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
        $("#drvTbody").innerHTML = `<tr><td colspan="7" class="empty" style="padding:40px 16px">
            <div style="margin-bottom:10px;color:var(--danger)">${esc(msg)}</div>
            <div style="display:flex;gap:8px;justify-content:center">
                ${needLogin ? `<button class="btn btn-primary btn-sm" id="drvErrLoginBtn" type="button">扫码 / Cookie 登录主账号</button>` : ""}
                <button class="btn btn-ghost btn-sm" id="drvErrRetryBtn" type="button">重试</button>
                ${D.cid !== "0" ? `<button class="btn btn-ghost btn-sm" id="drvErrRootBtn" type="button">返回全部文件</button>` : ""}
            </div>
        </td></tr>`;
        const bL = $("#drvErrLoginBtn"); if (bL) bL.onclick = () => openMasterModal("work");
        const bR = $("#drvErrRetryBtn"); if (bR) bR.onclick = () => fetchPage({ force: true });
        const bH = $("#drvErrRootBtn"); if (bH) bH.onclick = () => enterDir("0");
    }

    function renderAll() {
        renderTabs();
        renderCrumb();
        renderBanners();
        renderSortIcons();
        renderTable();
        renderHeadStat();
        renderPager();
        renderActionState();
    }

    function renderCrumb() {
        const el = $("#drvCrumb");
        const nodes = isGD()
            ? (D.path && D.path.length ? D.path : [{ cid: D.src.folderId || "root", name: "我的云端硬盘" }])
            : [{ cid: "0", name: "全部文件" }, ...(D.path || [])];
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

    function renderBanners() {
        const sb = $("#drvScopeBanner");
        if (isGD()) {
            const C = window.HubClouds;
            const drv = C ? C.getDrive(D.src.driveId) : null;
            const p = (drv && drv.proxy) || {};
            const pTxt = p.type === "direct" ? "直连" : `${String(p.type || "").toUpperCase()} ${p.host}:${p.port}`;
            sb.innerHTML = `<span><b>Google Drive 只读浏览</b> · 代理：<code>${esc(pTxt)}</code> · 右键或勾选文件夹可选「镜像同步到 115…」或「秒传复制到 115…」（均纯秒传 0 下载）</span>`;
            sb.style.display = "flex";
            $("#drvSearchBanner").style.display = "none";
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

        const qb = $("#drvSearchBanner");
        if (D.searchMode && D.searchQ) {
            const where = D.path && D.path.length ? D.path[D.path.length - 1].name : "全部文件";
            qb.innerHTML = `<span>云端搜索：<b>${esc(D.searchQ)}</b>（范围：${esc(where)} · 共 ${fmtNum(D.total)} 项）</span>
                <button class="btn btn-ghost btn-xs" id="drvExitSearchBtn" type="button">退出搜索</button>`;
            qb.style.display = "flex";
            const ex = $("#drvExitSearchBtn");
            if (ex) ex.onclick = exitCloudSearch;
        } else {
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
        return curProvKey() + ":" + (isGD() ? (D.src.folderId || "root") + ":" + (D.src.pageToken || "") : D.cid + ":" + D.page)
            + (D.searchMode ? ":s:" + D.searchQ : "");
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
        if (!D.expKids.size) return D.items;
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
        return out;
    }

    function findItem(id) {
        const s = String(id || "");
        if (!s) return null;
        const top = D.items.find((o) => o.id === s);
        if (top) return top;
        for (const v of D.expKids.values()) {
            if (!v || !Array.isArray(v.items)) continue;
            const hit = v.items.find((o) => o.id === s);
            if (hit) return hit;
        }
        return null;
    }

    // 当前勾选集合按祖先去重（父目录已选时剔除其展开子孙，避免重复统计与重复任务）
    function selectedEffectiveItems() {
        if (!D.selected.size) return [];
        return allKnownItems().filter((it) => D.selected.has(it.id)
            && !(Array.isArray(it._relNodes) && it._relNodes.some((n) => D.selected.has(n.cid))));
    }

    // 原地同步行选中/焦点样式与勾选框，避免几千行展开时单击/方向键触发整表 innerHTML 重建
    function syncRowSelectionUI() {
        const trs = $$("#drvTbody tr[data-fid]");
        let allChecked = trs.length > 0;
        for (const tr of trs) {
            const fid = tr.dataset.fid;
            const sel = D.selected.has(fid);
            const foc = D.focusFid === fid;
            tr.classList.toggle("sel", sel);
            tr.classList.toggle("focus", foc);
            const chk = tr.querySelector("input[data-drvchk]");
            if (chk && chk.checked !== sel) chk.checked = sel;
            if (!sel) allChecked = false;
        }
        const chkAll = $("#drvChkAll");
        if (chkAll) chkAll.checked = allChecked;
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
                const selfHit = !kw || String(it.name || "").toLowerCase().includes(kw);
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
        const d = await api(`/api/drive/list?cid=${encodeURIComponent(pid)}&offset=0&limit=200&o=${encodeURIComponent(D.order)}&asc=${D.asc ? 1 : 0}${force ? "&force=1" : ""}`);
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
        const vis = new Set(visibleItems().map((x) => x.id));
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
            if (it.parent_id) cids.add(String(it.parent_id));
            if (Array.isArray(it._relNodes)) it._relNodes.forEach((n) => { if (n && n.cid) cids.add(String(n.cid)); });
        });
        cids.forEach((c) => {
            dropPermSnap("115", c);
            D.dirSizes.delete(dirSizeKey(c));
            D.expKids.delete(c);
        });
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
        const unsupported = D.searchMode || (!isGD() && D.cid === "0");
        b.classList.toggle("on", !!D.flatMode);
        b.classList.toggle("busy", !!D.flatBusy);
        b.disabled = unsupported && !D.flatMode;
        b.title = unsupported
            ? "平面显示：根目录与云端搜索结果不支持（可点文件夹前 ▸ 逐级展开）"
            : (D.flatMode ? "退出平面显示（收起全部子文件夹，Alt+F）" : "平面显示：一次展开当前目录下所有子文件夹的内容 (Alt+F)");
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
        renderTable();
        renderHeadStat();
        renderActionState();
    }

    function toggleFlat() {
        ensureExpKey();
        if (D.flatMode) { collapseAll(); return; }
        if (D.searchMode || (!isGD() && D.cid === "0")) {
            toast("根目录与云端搜索结果不支持平面显示，可点文件夹前的 ▸ 逐级展开", "info");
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
        if (isGD()) { await loadFlatGd(opts); return; }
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
            const d = await api(`/api/drive/flat?${p.toString()}`);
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

    function renderTable() {
        const tRows = treeRows();
        const rows = tRows.filter((r) => r.it).map((r) => r.it);
        const tbody = $("#drvTbody");
        syncFlatBtn();
        $("#drvChkAll").checked = rows.length > 0 && rows.every((it) => D.selected.has(it.id));
        if (!rows.length) {
            const emptyTxt = isGD()
                ? (D.localFilter ? "当前页无匹配项" : "此文件夹为空")
                : (D.searchMode ? "未搜索到匹配的文件或文件夹" : (D.localFilter ? "当前页无匹配项，按回车可发起 115 云端搜索" : "当前目录为空"));
            tbody.innerHTML = `<tr><td colspan="7" class="empty" style="padding:44px 16px">${esc(emptyTxt)}</td></tr>`;
            return;
        }
        tbody.innerHTML = tRows.map((r) => {
            if (r.stub) return stubRowHtml(r);
            const it = r.it;
            const depth = r.depth || 0;
            const sel = D.selected.has(it.id);
            const foc = D.focusFid === it.id;
            const embyTag = !isGD() && it.ctrl === "root" ? '<span class="drv-tag emby">EMBY 根</span>' : "";
            const lockTag = !isGD() && it.locked ? `<span class="drv-tag lock" title="${esc(it.lock_reason)}">${ic("lock")}</span>` : "";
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
            return `<tr class="${sel ? "sel" : ""} ${foc ? "focus" : ""} ${depth ? "drv-sub" : ""}" data-fid="${esc(it.id)}" data-depth="${depth}">
                <td class="drv-col-chk"><input type="checkbox" data-drvchk ${sel ? "checked" : ""}></td>
                <td class="drv-col-name">
                    <div class="drv-name-cell"${depth ? ` style="--d:${depth};padding-left:${depth * EXP_INDENT}px"` : ""}>
                        ${expHtml}${itemIcon(it)}
                        <span class="drv-name-txt ${it.is_dir ? "is-dir" : ""}" data-drvopen title="${esc(it.name)}">${esc(it.name)}</span>
                        ${embyTag}${lockTag}
                    </div>
                </td>
                <td class="drv-col-rapid">${rapidHtml}</td>
                <td class="drv-col-size num mono">${sizeHtml}</td>
                <td class="drv-col-type nowrap">${esc(itemTypeLabel(it))}</td>
                <td class="drv-col-time mono nowrap hint">${fmtShortTs(it.mtime)}</td>
                <td class="drv-col-act"><button class="drv-row-btn" type="button" data-drvmore title="操作菜单">${ic("more")}</button></td>
            </tr>`;
        }).join("");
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

    function renderPager() {
        $("#drvPageSize").value = String(D.limit);
        renderCacheTagEl();
        if (isGD()) {
            const pNum = D.src.tokenStack.length + 1;
            $("#drvTotalText").textContent = D.treeCached
                ? `共 ${fmtNum(D.total)} 项 · 第 ${pNum} 页`
                : `本页 ${fmtNum(D.items.length)} 项 · 第 ${pNum} 页${D.src.nextPageToken ? "（还有更多）" : ""}`;
            const hasPrev = D.src.tokenStack.length > 0;
            const hasNext = !!D.src.nextPageToken;
            $("#drvPages").innerHTML = `
                <button type="button" data-gdpg="prev" ${hasPrev ? "" : "disabled"}>‹ 上一页</button>
                <button type="button" class="on" disabled>第 ${pNum} 页</button>
                <button type="button" data-gdpg="next" ${hasNext ? "" : "disabled"}>下一页 ›</button>`;
            return;
        }
        const totalPages = Math.max(1, Math.ceil(D.total / D.limit));
        $("#drvTotalText").textContent = `共 ${fmtNum(D.total)} 项`;
        $("#drvJumpInp").max = String(totalPages);
        $("#drvJumpInp").value = "";

        const btns = [];
        const addBtn = (p, lbl, disabled, on) => {
            btns.push(`<button type="button" data-pg="${p}" ${disabled ? "disabled" : ""} class="${on ? "on" : ""}">${lbl}</button>`);
        };
        addBtn(D.page - 1, "‹", D.page <= 1, false);
        const pageSet = new Set([1, totalPages, D.page - 1, D.page, D.page + 1]);
        const sorted = Array.from(pageSet).filter((p) => p >= 1 && p <= totalPages).sort((a, b) => a - b);
        let prev = 0;
        for (const p of sorted) {
            if (prev && p - prev > 1) btns.push('<span class="dots">…</span>');
            addBtn(p, String(p), false, p === D.page);
            prev = p;
        }
        addBtn(D.page + 1, "›", D.page >= totalPages, false);
        $("#drvPages").innerHTML = btns.join("");
    }

    // ============================================================ 多目录标签页（最多 10 个，支持跨 115/GD 秒切对比）
    const TABS_KEY = "hub115_drv_tabs_v1";
    const MAX_TABS = 10;

    function cloneSrc(src) {
        return {
            kind: src.kind || "115",
            driveId: Number(src.driveId || 0),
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
        const pathArr = Array.isArray(view.path) ? view.path : [];
        let leaf = "";
        if (pathArr.length) leaf = String(pathArr[pathArr.length - 1].name || "");
        if (!leaf) {
            if (gd) {
                const fid = (view.src && view.src.folderId) || "root";
                if (fid === "__shared_with_me__") leaf = "与我共享";
                else if (fid === "__starred__") leaf = "已加星标";
                else leaf = "我的云端硬盘";
            } else {
                leaf = view.searchMode && view.searchQ ? `搜索:${view.searchQ}` : "全部文件";
            }
        }
        const C = window.HubClouds;
        const drv = gd && C ? C.getDrive(view.src.driveId) : null;
        return {
            provTag: gd ? "GD" : "115",
            isGd: gd,
            title: leaf,
            tooltip: (gd ? (drv ? drv.name : "Google Drive") : "115 网盘") + " · " + leaf,
        };
    }

    function snapshotCurrentView() {
        const wrap = $(".drv-tbl-wrap");
        return {
            src: cloneSrc(D.src),
            cid: D.cid,
            path: (D.path || []).map((n) => ({ cid: n.cid, name: n.name })),
            page: D.page,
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
            cachePolicy: D.cachePolicy,
            cacheExpiresAt: D.cacheExpiresAt,
            searchMode: D.searchMode,
            searchQ: D.searchQ,
            localFilter: D.localFilter,
            selected: new Set(D.selected),
            focusFid: D.focusFid,
            lastAnchorFid: D.lastAnchorFid,
            scrollTop: wrap ? wrap.scrollTop : 0,
            fetchedAt: D.fetchedAt,
            expanded: new Set(D.expanded),
            expKids: new Map(D.expKids),
            expKey: D.expKey,
            flatMode: D.flatMode,
        };
    }

    function applyViewSnapshot(v) {
        D.src = cloneSrc(v.src || { kind: "115" });
        D.cid = String(v.cid || "0");
        D.path = Array.isArray(v.path) ? v.path.map((n) => ({ cid: n.cid, name: n.name })) : [];
        D.page = Math.max(1, Number(v.page || 1));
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
        D.searchMode = !!v.searchMode;
        D.searchQ = v.searchQ || "";
        D.localFilter = v.localFilter || "";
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
        const sInp = $("#drvSearchInp");
        const sClr = $("#drvSearchClr");
        if (sInp) sInp.value = D.searchMode ? D.searchQ : D.localFilter;
        if (sClr) sClr.style.display = (sInp && sInp.value) ? "" : "none";
    }

    function persistTabs() {
        try {
            const payload = {
                active: D.activeTabId,
                tabs: D.tabs.map((t) => ({
                    id: t.id,
                    src: {
                        kind: t.view.src.kind,
                        driveId: t.view.src.driveId,
                        corpus: t.view.src.corpus,
                        sharedDriveId: t.view.src.sharedDriveId,
                        folderId: t.view.src.folderId,
                    },
                    cid: t.view.cid,
                    path: (t.view.path || []).slice(-6),
                    page: t.view.page,
                    order: t.view.order,
                    asc: t.view.asc,
                })),
            };
            localStorage.setItem(TABS_KEY, JSON.stringify(payload));
        } catch (_) {}
    }

    function ensureAtLeastOneTab() {
        if (!D.tabs.length) {
            const id = D.nextTabId++;
            D.tabs.push({ id, view: snapshotCurrentView() });
            D.activeTabId = id;
        }
    }

    function syncActiveTabMeta() {
        ensureAtLeastOneTab();
        const tab = D.tabs.find((t) => t.id === D.activeTabId);
        if (tab) tab.view = snapshotCurrentView();
        persistTabs();
        renderTabs();
    }

    function renderTabs() {
        const box = $("#drvTabs");
        if (!box) return;
        ensureAtLeastOneTab();
        box.innerHTML = D.tabs.map((t) => {
            const view = t.id === D.activeTabId ? D : t.view;
            const meta = tabDisplayMeta(view);
            const active = t.id === D.activeTabId;
            return `<div class="drv-tab ${active ? "on" : ""}" data-tabid="${t.id}" title="${esc(meta.tooltip)}" role="tab" aria-selected="${active ? "true" : "false"}">
                <span class="drv-tab-prov ${meta.isGd ? "gd" : ""}">${esc(meta.provTag)}</span>
                <span class="drv-tab-lbl">${esc(meta.title)}</span>
                <button class="drv-tab-x" type="button" data-tabclose="${t.id}" title="关闭标签 (Alt+W)">${ic("x")}</button>
            </div>`;
        }).join("");
        const addBtn = $("#drvTabAddBtn");
        if (addBtn) addBtn.disabled = D.tabs.length >= MAX_TABS;
    }

    async function switchTab(tabId) {
        const target = D.tabs.find((t) => t.id === Number(tabId));
        if (!target || target.id === D.activeTabId) return;
        D.reqSeq++;
        if (D.abortCtrl) { try { D.abortCtrl.abort(); } catch (_) {} }
        stopExpTimer();
        if (D.warmTimer) { clearTimeout(D.warmTimer); D.warmTimer = null; }
        closeCtxMenu();
        closeMoreMenu();
        closeTabCtxMenu();
        closeInspector();

        const cur = D.tabs.find((t) => t.id === D.activeTabId);
        if (cur) cur.view = snapshotCurrentView();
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

        const wrap = $(".drv-tbl-wrap");
        if (wrap) wrap.scrollTop = Number(target.view.scrollTop || 0);

        // 超过 30 秒或尚未拉取数据时，静默校验最新目录（优先命中服务端缓存，几乎 0 API）
        if (!D.items.length || !D.fetchedAt || (Date.now() - D.fetchedAt) > 30000) {
            fetchPage();
        } else if (D.expanded.size > 0 && Array.from(D.expanded).some((id) => !D.expKids.has(id))) {
            syncExpandAfterFetch(false);
        }
    }

    async function openNewTab(targetSpec) {
        ensureAtLeastOneTab();
        if (D.tabs.length >= MAX_TABS) {
            toast(`最多同时打开 ${MAX_TABS} 个目录标签页`, "info");
            return;
        }
        const cur = D.tabs.find((t) => t.id === D.activeTabId);
        if (cur) cur.view = snapshotCurrentView();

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

        if (targetSpec) {
            if (targetSpec.kind === "gd") {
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
        D.tabs.push({ id, view: base });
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
        if (D.tabs.length <= 1) {
            // 最后一个标签页关闭时回到当前盘根目录
            enterDir(isGD() ? "root" : "0");
            return;
        }
        const wasActive = D.tabs[idx].id === D.activeTabId;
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
        if (target.id !== D.activeTabId) {
            D.tabs = [target];
            D.activeTabId = -1;
            switchTab(target.id);
        } else {
            D.tabs = [target];
            persistTabs();
            renderTabs();
        }
    }

    function restoreTabsFromStorage() {
        try {
            const raw = localStorage.getItem(TABS_KEY);
            if (!raw) return false;
            const parsed = JSON.parse(raw);
            if (!parsed || !Array.isArray(parsed.tabs) || !parsed.tabs.length) return false;
            const C = window.HubClouds;
            const valid = [];
            for (const t of parsed.tabs.slice(0, MAX_TABS)) {
                const s = t.src || { kind: "115" };
                if (s.kind === "gd" && C && !C.getDrive(Number(s.driveId || 0))) continue;
                const v = snapshotCurrentView();
                v.src = cloneSrc(s);
                v.cid = String(t.cid || "0");
                v.path = Array.isArray(t.path) ? t.path : [];
                v.page = Math.max(1, Number(t.page || 1));
                v.order = t.order || "file_name";
                v.asc = t.asc !== false;
                v.items = [];
                v.fetchedAt = 0;
                const tid = D.nextTabId++;
                valid.push({ id: tid, origId: t.id, view: v });
            }
            if (!valid.length) return false;
            D.tabs = valid.map(({ id, view }) => ({ id, view }));
            const act = valid.find((x) => x.origId === parsed.active) || valid[0];
            D.activeTabId = act.id;
            applyViewSnapshot(act.view);
            return true;
        } catch (_) {
            return false;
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
        m.dataset.tabid = String(tabId);
        m.innerHTML = `
            <button type="button" data-tabact="dup">${ic("copy")}<span class="ctx-lbl">复制标签页</span></button>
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
            const gd = String(p.provider || "").startsWith("gd:");
            return `<div class="drv-pin-item" data-pinid="${p.id}" title="${esc(p.name)}">
                <span class="pin-tag ${gd ? "gd" : ""}">${gd ? "GD" : "115"}</span>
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
        if (isGD()) {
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
        const openReady = !!(D.shortcuts && D.shortcuts.profile && D.shortcuts.profile.open_ready);
        const mi = window.HubMedia;
        const miSt = mi ? mi.getStatus() : null;
        const miReady = !!(mi && mi.isAvailable());
        const basketLen = mi ? mi.getBasket().length : 0;
        return {
            prov: isGD() ? "gd" : "115",
            items,
            n: items.length,
            files,
            dirs,
            videos,
            anyLocked: items.some((it) => it.locked),
            searchMode: D.searchMode,
            cooldown: D.cooldownUntil > Date.now(),
            openReady,
            miReady,
            miHint: miSt && !miSt.available ? (miSt.hint || "系统尚未安装官方 mediainfo CLI") : "",
            basketLen,
            canPaste: !isGD() && !D.searchMode && !!(D.clip && D.clip.prov === "115" && D.clip.fids.length),
        };
    }

    function sameParentAll(items) {
        if (!items.length) return false;
        const p0 = String(items[0].parent_id || D.cid || "0");
        return items.every((it) => String(it.parent_id || D.cid || "0") === p0);
    }

    async function downloadItem(it) {
        if (!it || it.is_dir) return;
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
        if (isGD()) return;
        if (op === "copy" && !(D.shortcuts && D.shortcuts.profile && D.shortcuts.profile.open_ready)) {
            toast("复制功能依赖 115 OpenAPI 授权，请先在「账号与缓存」刷新 OpenAPI", "info");
            return;
        }
        const list = (items || []).filter((it) => !it.locked);
        if (!list.length) { toast("没有可操作的未锁定项", "info"); return; }
        D.clip = {
            op,
            prov: "115",
            fids: list.map((it) => it.id),
            pids: list.map((it) => String(it.parent_id || D.cid)),
            from_cid: D.cid,
            names: list.map((it) => it.name),
        };
        toast(op === "cut" ? `已剪切 ${list.length} 项，前往目标目录按 Ctrl+V 移动` : `已复制 ${list.length} 项，前往目标目录按 Ctrl+V 粘贴`, "ok");
        renderActionState();
    }

    async function pasteFromClip() {
        if (!D.clip || isGD() || D.searchMode) return;
        const cl = D.clip;
        if (!cl.fids.length) return;
        if (cl.op === "cut") {
            const allSame = Array.isArray(cl.pids) && cl.pids.length ? cl.pids.every((p) => p === String(D.cid)) : cl.from_cid === D.cid;
            if (allSame) { toast("目标目录与原目录相同", "info"); return; }
            try {
                if (!(D.scope && D.scope.controlled)) {
                    const pv = await api("/api/drive/preview", { body: { op: "move", fids: cl.fids, from_cid: cl.from_cid, dst_cid: D.cid } });
                    if (pv.blocked && pv.blocked.length) { toast(pv.blocked[0].reason || "包含受保护目录", "err"); return; }
                    if (Number((pv.local && pv.local.strm) || 0) > 0 || pv.need_typed) {
                        openMoveOutConfirm(cl.fids, D.cid, pv);
                        return;
                    }
                }
                const r = await api("/api/drive/move", { body: { fids: cl.fids, from_cid: cl.from_cid, dst_cid: D.cid } });
                dropPermSnap("115", D.cid);
                dropPermSnap("115", cl.from_cid);
                if (Array.isArray(cl.pids)) cl.pids.forEach((p) => { dropPermSnap("115", p); D.dirSizes.delete(dirSizeKey(p)); D.expKids.delete(String(p)); });
                D.expKids.delete(String(D.cid));
                D.expKids.delete(String(cl.from_cid));
                D.dirSizes.delete(dirSizeKey(D.cid));
                D.clip = null;
                D.insCache.clear();
                if (r.local && r.local.state === "queued" && r.op_id) pollLocalOp(r.op_id);
                else toast(`已移动 ${((r.cloud && r.cloud.done) || []).length} 项到当前目录`, "ok");
                fetchPage();
            } catch (e) { toast(e.message, "err"); }
            return;
        }
        try {
            const r = await api("/api/drive/copy", { body: { fids: cl.fids, from_cid: cl.from_cid, dst_cid: D.cid } });
            const skipN = (r.cloud && r.cloud.skipped_conflicts && r.cloud.skipped_conflicts.length) || 0;
            const doneN = (r.cloud && r.cloud.done && r.cloud.done.length) || 0;
            if (skipN > 0) toast(`已跳过 ${skipN} 个同名冲突项`, "info");
            if (r.local && r.local.state === "queued" && r.op_id) pollLocalOp(r.op_id);
            else if (doneN > 0) toast(r.async_hint ? `云端复制已受理（${doneN} 项），稍后自动同步` : `已复制 ${doneN} 项到当前目录`, "ok");
            dropPermSnap("115", D.cid);
            D.expKids.delete(String(D.cid));
            fetchPage({ silent: true });
        } catch (e) { toast(e.message, "err"); }
    }

    const ACTIONS = [
        {
            id: "open", label: "打开文件夹", icon: "folder", key: "Enter", group: "open", bar: false, provs: ["115", "gd"],
            enabled: (c) => c.n === 1 && c.dirs.length === 1,
            run: (c) => enterDir(c.dirs[0].id),
        },
        {
            id: "toggle_expand", label: (c) => (c.dirs.length === 1 && D.expanded.has(c.dirs[0].id) ? "收起子内容" : "展开查看内容"), icon: "chevron", key: "→ / ←", group: "open", bar: false, provs: ["115", "gd"],
            enabled: (c) => c.n === 1 && c.dirs.length === 1,
            run: (c) => toggleExpand(c.dirs[0].id),
        },
        {
            id: "open_tab", label: "新标签页打开", icon: "external", key: "Ctrl+单击", group: "open", bar: false, provs: ["115", "gd"],
            enabled: (c) => c.n === 1 && c.dirs.length === 1,
            run: (c) => {
                const it = c.dirs[0];
                const pathNodes = pathNodesOf(it);
                if (isGD()) {
                    openNewTab({ kind: "gd", driveId: D.src.driveId, corpus: D.src.corpus === "shared_drive" ? "shared_drive" : "folder", sharedDriveId: D.src.sharedDriveId, folderId: it.id, name: it.name, path: pathNodes });
                } else {
                    openNewTab({ kind: "115", cid: it.id, name: it.name, path: pathNodes });
                }
            },
        },
        {
            id: "mkdir", label: "新建文件夹", icon: "folder_plus", key: "Shift+N", group: "create", bar: true, primary: true, provs: ["115"],
            enabled: (c) => !c.searchMode && !c.cooldown,
            run: () => openMkdirModal("mkdir", []),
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
            id: "download", label: "下载", icon: "download", key: "", group: "dl", bar: true, provs: ["115", "gd"],
            enabled: (c) => c.n === 1 && c.files.length === 1 && !c.files[0].is_native_doc && !c.cooldown,
            run: (c) => downloadItem(c.files[0]),
        },
        {
            id: "move", label: "移动", icon: "move", key: "Ctrl+X", group: "org", bar: true, provs: ["115"],
            enabled: (c) => c.n >= 1 && !c.anyLocked && !c.cooldown,
            run: (c) => openMoveModal(c.items.map((x) => x.id), "move"),
        },
        {
            id: "move_mkdir", label: "移入新建文件夹…", icon: "folder_plus", key: "", group: "org", bar: false, more: true, provs: ["115"],
            enabled: (c) => c.n >= 1 && !c.anyLocked && !c.searchMode && !c.cooldown && sameParentAll(c.items),
            run: (c) => openMkdirModal("move_mkdir", c.items.map((x) => x.id)),
        },
        {
            id: "copy", label: "复制", icon: "copy", key: "Ctrl+C", group: "org", bar: true, provs: ["115"],
            enabled: (c) => c.n >= 1 && c.openReady && !c.cooldown,
            tip: (c) => (!c.openReady ? "复制依赖 115 OpenAPI 授权，请先在「账号与缓存」刷新 OpenAPI" : ""),
            run: (c) => openMoveModal(c.items.map((x) => x.id), "copy"),
        },
        {
            id: "rename", label: "重命名", icon: "edit", key: "F2", group: "org", bar: true, provs: ["115"],
            enabled: (c) => c.n === 1 && !c.anyLocked && !c.cooldown,
            run: (c) => openRenameModal(c.items[0].id),
        },
        {
            id: "delete", label: "删除", icon: "trash", key: "Delete", group: "org", bar: true, danger: true, provs: ["115"],
            enabled: (c) => c.n >= 1 && !c.anyLocked && !c.cooldown,
            run: (c) => openDeleteModal(c.items.map((x) => x.id)),
        },
        {
            id: "tidy", label: "媒体智能整理…", icon: "wand", key: "", group: "org", bar: false, more: true, provs: ["115"],
            enabled: (c) => !c.searchMode && !c.cooldown && c.n === 1 && c.dirs.length === 1 && !c.anyLocked,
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
            enabled: (c) => !c.searchMode && !c.cooldown && c.n === 1 && c.dirs.length === 1 && !c.anyLocked,
            tip: (c) => (c.anyLocked ? "Emby 映射根目录受保护不可作为合并源目录" : "跳过重整理，将已整理目录跨库自动洗版合入 Emby 媒体库或指定 115 文件夹"),
            run: (c) => {
                if (window.HubMerge) window.HubMerge.open({ cid: c.items[0].id, path: fullPathOf(c.items[0]) });
            },
        },
        {
            id: "info", label: "详情", icon: "info", key: "I", group: "view", bar: true, provs: ["115", "gd"],
            enabled: (c) => c.n === 1,
            run: (c) => {
                const it = c.items[0];
                D.focusFid = it.id;
                $$("#drvTbody tr").forEach((x) => x.classList.toggle("focus", x.dataset.fid === it.id));
                scheduleInspect(it.id, { immediate: true, open: true });
            },
        },
        {
            id: "mediainfo", label: "媒体信息", icon: "film", key: "M", group: "view", bar: true, provs: ["115", "gd"],
            enabled: (c) => c.n === 1 && c.videos.length === 1 && c.miReady && !c.cooldown,
            tip: (c) => (!c.miReady ? c.miHint : (c.videos.length !== 1 ? "请选择单个视频或音频文件查看官方 MediaInfo" : "使用官方 MediaInfo CLI 探测洗版参数 (M)")),
            run: (c) => probeMediaInfo(c.videos[0]),
        },
        {
            id: "compare", label: (c) => (c.videos.length === 2 ? "对比媒体信息" : `对比(${c.basketLen}/2)`), icon: "compare", key: "Shift+M", group: "view", bar: true, provs: ["115", "gd"],
            enabled: (c) => c.miReady && (c.videos.length === 2 || c.videos.length === 1 || c.basketLen === 2),
            accent: (c) => c.basketLen > 0 || c.videos.length === 2,
            tip: (c) => (!c.miReady ? c.miHint : "勾选 2 个视频直接对比，或逐个加入对比篮跨标签/跨云盘洗版对比"),
            run: (c) => handleCompareAction(c),
        },
        {
            id: "pin", label: (c) => (c.dirs.length === 1 && isFolderPinned(c.dirs[0].id) ? "取消快捷入口" : "设为快捷入口"), icon: "pin", key: "", group: "fav", bar: false, more: true, provs: ["115", "gd"],
            enabled: (c) => c.n === 1 && c.dirs.length === 1,
            run: (c) => togglePinFolder(c.dirs[0]),
        },
        {
            id: "cache_policy", label: "目录缓存策略…", icon: "clock", key: "", group: "fav", bar: false, provs: ["115", "gd"],
            enabled: (c) => c.n === 1 && c.dirs.length === 1,
            run: (c) => {
                const it = c.dirs[0];
                D.focusFid = it.id;
                scheduleInspect(it.id, { immediate: true, open: true });
            },
        },
        {
            id: "export_sha1", label: "导出 SHA-1 清单", icon: "list", key: "", group: "copyinfo", bar: false, more: true, provs: ["115", "gd"],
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
            html += `<button type="button" class="${cls}" data-abact="${a.id}" ${en ? "" : "disabled"} title="${esc(tip)}">${ic(a.icon)}<span>${esc(labelOf(a, ctx))}</span></button>`;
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
        const list = ACTIONS.filter((a) => a.more && a.provs.includes(ctx.prov));
        let html = list.map((a) => {
            const en = a.enabled(ctx);
            return `<button type="button" data-mact="${a.id}" ${en ? "" : "disabled"}>${ic(a.icon)}<span class="ctx-lbl">${esc(labelOf(a, ctx))}</span>${a.key ? `<kbd>${esc(a.key)}</kbd>` : ""}</button>`;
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
        // 双击进入目录时立即取消第 1 下单击触发的详情探测，避免在 PB 级大目录上白发 16s get_item_info！
        if (D.insTimer) { clearTimeout(D.insTimer); D.insTimer = null; }
        if (D.insAbort) { try { D.insAbort.abort(); } catch (_) {} D.insAbort = null; }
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
        if (isGD()) {
            if (D.path && D.path.length > 1) enterDir(D.path[D.path.length - 2].cid);
            return;
        }
        if (D.searchMode) { exitCloudSearch(); return; }
        if (D.cid === "0") return;
        const pCid = (D.path && D.path.length > 1) ? D.path[D.path.length - 2].cid : "0";
        enterDir(pCid);
    }

    function exitCloudSearch() {
        D.searchMode = false;
        D.searchQ = "";
        D.localFilter = "";
        D.page = 1;
        $("#drvSearchInp").value = "";
        $("#drvSearchClr").style.display = "none";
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
            const en = a.enabled(ctx);
            const tip = (typeof a.tip === "function" && a.tip(ctx)) || "";
            return `<button type="button" data-act="${a.id}" class="${a.danger ? "danger" : ""}" ${en ? "" : "disabled"}${tip ? ` title="${esc(tip)}"` : ""}>${ic(a.icon)}<span class="ctx-lbl">${esc(labelOf(a, ctx))}</span>${a.key ? `<kbd>${esc(a.key)}</kbd>` : ""}</button>`;
        };

        const groups = [];
        if (ctx.n === 1 && ctx.dirs.length === 1) {
            groups.push([btnHtml("toggle_expand"), btnHtml("open"), btnHtml("open_tab")].filter(Boolean));
        }
        if (isGD()) {
            groups.push([btnHtml("sync"), btnHtml("rapid"), btnHtml("download")].filter(Boolean));
        } else {
            groups.push([btnHtml("download")].filter(Boolean));
            groups.push([btnHtml("move"), btnHtml("move_mkdir"), btnHtml("copy"), btnHtml("rename"), btnHtml("delete")].filter(Boolean));
            if (ctx.n === 1 && ctx.dirs.length === 1) {
                groups.push([btnHtml("tidy"), btnHtml("reidentify"), btnHtml("merge")].filter(Boolean));
            } else if (ctx.n === 1 && ctx.files.length === 1 && VID_EXTS.has(String(ctx.files[0].ext || "").toLowerCase())) {
                groups.push([btnHtml("reidentify")].filter(Boolean));
            }
        }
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
        if (!isGD() && !D.searchMode) {
            items.push(`<button type="button" data-eact="mkdir">${ic("folder_plus")}<span class="ctx-lbl">新建文件夹</span><kbd>Shift+N</kbd></button>`);
            if (D.cid && D.cid !== "0") {
                items.push(`<button type="button" data-eact="tidy_here">${ic("wand")}<span class="ctx-lbl">媒体智能整理当前目录…</span></button>`);
                items.push(`<button type="button" data-eact="merge_here">${ic("merge")}<span class="ctx-lbl">合并入库 &amp; 洗版当前目录…</span></button>`);
            }
        }
        if (ctx.canPaste) {
            items.push(`<button type="button" data-eact="paste">${ic("copy")}<span class="ctx-lbl">粘贴 (${D.clip.fids.length} 项)</span><kbd>Ctrl+V</kbd></button>`);
        }
        items.push(`<button type="button" data-eact="sel_all">${ic("check")}<span class="ctx-lbl">全选当前页</span><kbd>Ctrl+A</kbd></button>`);
        if (!D.searchMode && (isGD() || D.cid !== "0")) {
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
        $("#drvMkdirHint").textContent = (D.scope && D.scope.controlled)
            ? `将在 Emby 映射「${D.scope.label || D.scope.mapping}」当前目录中创建并实时同步本地目录`
            : "将在当前 115 目录中创建新文件夹（自动拦截重名）";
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
        const parentCid = (firstMvIt && firstMvIt.parent_id) ? String(firstMvIt.parent_id) : originCid;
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
                    D.insCache.clear();
                    if (mr.local && mr.local.state === "queued" && mr.op_id) pollLocalOp(mr.op_id);
                    else toast(`已创建「${nm}」并移入 ${((mr.cloud && mr.cloud.done) || []).length} 项`, "ok");
                    if (D.cid === originCid && !isGD()) fetchPage();
                    return;
                } catch (me) {
                    $("#drvMkdirModal").classList.remove("show");
                    toast(`文件夹「${nm}」已创建，但移入失败（当前残留空目录）：${me.message}`, "err");
                    if (D.cid === originCid && !isGD()) fetchPage();
                    return;
                }
            }
            $("#drvMkdirModal").classList.remove("show");
            D.insCache.clear();
            if (r.local && r.local.state === "queued" && r.op_id) pollLocalOp(r.op_id);
            else toast(`已创建文件夹「${nm}」`, "ok");
            if (D.cid === originCid && !isGD()) fetchPage();
        } catch (e) { toast(e.message, "err"); }
        finally { D.mkdirBusy = false; btn.disabled = false; }
    }

    function openRenameModal(fid) {
        const it = findItem(fid);
        if (!it || it.locked) return;
        D.renItem = it;
        const inp = $("#drvRenInput");
        inp.value = it.name;
        $("#drvRenLabel").textContent = it.is_dir ? "文件夹新名称" : "文件新名称";
        $("#drvRenExtWarn").style.display = "none";
        $("#drvRenExtConfirm").checked = false;
        $("#drvRenOldExt").textContent = it.ext || "";
        const inEmby = (it.ctrl === "in" || it.ctrl === "root") || !!(D.scope && D.scope.controlled);
        $("#drvRenScopeHint").textContent = inEmby
            ? (D.scope && D.scope.controlled
                ? `属于 Emby 映射「${D.scope.label || D.scope.mapping}」，改名后将同步重命名本地 STRM 与 -mediainfo.json`
                : "位于 Emby 受控目录内，改名后将同步重命名本地 STRM 与 -mediainfo.json")
            : "非 Emby 映射目录，仅修改 115 云端名称";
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
        try {
            const r = await api("/api/drive/rename", { body: { fid: it.id, from_cid: String(it.parent_id || D.cid), name: nv, allow_ext_change: extChanged } });
            dropSnapForFids([it.id]);
            $("#drvRenameModal").classList.remove("show");
            D.insCache.clear();
            if (r.local && r.local.state === "queued" && r.op_id) pollLocalOp(r.op_id);
            else toast("已重命名", "ok");
            fetchPage();
        } catch (e) { toast(e.message, "err"); }
        finally { D.renBusy = false; btn.disabled = false; }
    }

    function openMoveModal(fids, mode) {
        const items = allKnownItems().filter((it) => fids.includes(it.id));
        if (!items.length) return;
        D.mvMode = mode === "copy" ? "copy" : "move";
        if (D.mvMode === "move") {
            const locked = items.find((it) => it.locked);
            if (locked) { toast(locked.lock_reason || "所选目录受保护不可移动", "err"); return; }
        }
        D.mvFids = items.map((it) => it.id);
        D.mvBlockedSet = new Set(items.filter((it) => it.is_dir).map((it) => it.id));
        D.mvCid = D.cid;
        D.mvPage = 1;
        const verb = D.mvMode === "copy" ? "复制" : "移动";
        $("#drvMoveTitle").textContent = items.length === 1 ? `${verb}「${items[0].name}」到…` : `${verb}已选 ${items.length} 项到…`;
        $("#drvMoveSubmit").innerHTML = ic(D.mvMode === "copy" ? "copy" : "move") + (D.mvMode === "copy" ? "复制到此处" : "移动到此处");
        const quick = [{ cid: "0", label: "全部文件" }];
        if (D.shortcuts && D.shortcuts.mappings) {
            D.shortcuts.mappings.filter((m) => m.enabled && m.cid).slice(0, 12).forEach((m) => quick.push({ cid: m.cid, label: m.label || m.name }));
        }
        $("#drvMoveQuick").innerHTML = quick.map((q) => `<button type="button" data-mvq="${esc(q.cid)}">${esc(q.label)}</button>`).join("");
        $("#drvMoveModal").classList.add("show");
        loadMoveDirs();
    }

    async function loadMoveDirs() {
        const box = $("#drvMoveList");
        box.innerHTML = `<div class="empty" style="padding:26px 0">正在加载目录…</div>`;
        const off = (Math.max(1, D.mvPage) - 1) * 100;
        try {
            const d = await api(`/api/drive/dirs?cid=${encodeURIComponent(D.mvCid)}&offset=${off}&limit=100`);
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
                    const isSelf = D.mvBlockedSet.has(it.id);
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

            const sameDir = mvAllInDst();
            const srcCtrl = !!(D.scope && D.scope.controlled)
                || D.mvFids.some((f) => { const x = findItem(f); return !!(x && (x.ctrl === "in" || x.ctrl === "root")); });
            const dstCtrl = !!(D.mvScope && D.mvScope.controlled);
            let hint = "";
            if (D.mvMode === "copy") {
                if (sameDir) hint = "当前已在源目录，请选择其他目标目录";
                else if (dstCtrl) hint = `将复制到 Emby 映射「${D.mvScope.label || D.mvScope.mapping}」：自动跳过同名项，受控目录将排队补拉同步本地 STRM`;
                else hint = "通过 115 OpenAPI 复制到目标目录（自动跳过同名项，不影响本地 Emby 库）";
            } else {
                if (sameDir) hint = "当前已在源目录，请选择其他目标目录";
                else if (srcCtrl && dstCtrl) hint = "将在受控 Emby 目录间迁移（零 API 同步本地 STRM 与 -mediainfo.json）";
                else if (!srcCtrl && dstCtrl) hint = `将移入 Emby 映射「${D.mvScope.label || D.mvScope.mapping}」：文件即时生成 STRM，目录自动后台补拉子树`;
                else if (srcCtrl && !dstCtrl) hint = "将移出 Emby 监控范围：本地对应 STRM 将被同步移除（点击确认前将预览影响量）";
                else hint = "仅移动 115 云端位置（同名文件夹自动递归合并，同名文件跳过防覆盖）";
            }
            $("#drvMoveHint").textContent = hint;
            $("#drvMoveSubmit").disabled = sameDir;
        } catch (e) {
            box.innerHTML = `<div class="empty" style="padding:26px 0;color:var(--danger)">${esc(e.message)}</div>`;
        }
    }

    // 所选条目是否全部已位于目标目录（兼容展开子行与搜索结果）
    function mvAllInDst() {
        if (D.searchMode) return false;
        const dst = String(D.mvCid);
        return D.mvFids.every((f) => {
            const it = findItem(f);
            return String((it && it.parent_id) || D.cid) === dst;
        });
    }

    async function executeMove(fids, dstCid, confirmLocal, confirmText) {
        const r = await api("/api/drive/move", {
            body: { fids, from_cid: D.cid, dst_cid: dstCid, confirm_local: Number(confirmLocal || 0), confirm_text: String(confirmText || "") },
        });
        dropSnapForFids(fids);
        dropPermSnap("115", dstCid);
        D.expKids.delete(String(dstCid));
        clearSelectionForFids(fids);
        $("#drvMoveModal").classList.remove("show");
        $("#drvDeleteModal").classList.remove("show");
        D.insCache.clear();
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
        if (mergeN > 0) invalidate([D.cid, dstCid]);
        else fetchPage({ silent: true });
    }

    async function submitMove() {
        if (D.mvBusy || !D.mvFids.length || mvAllInDst()) return;
        const btn = $("#drvMoveSubmit");
        D.mvBusy = true;
        btn.disabled = true;
        try {
            if (D.mvMode === "copy") {
                const r = await api("/api/drive/copy", { body: { fids: D.mvFids, from_cid: D.cid, dst_cid: D.mvCid } });
                $("#drvMoveModal").classList.remove("show");
                D.insCache.clear();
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
                const pv = await api("/api/drive/preview", { body: { op: "move", fids: D.mvFids, from_cid: D.cid, dst_cid: D.mvCid } });
                if (pv.blocked && pv.blocked.length) { toast(pv.blocked[0].reason || "包含受保护的 Emby 映射目录", "err"); return; }
                const strmCnt = Number((pv.local && pv.local.strm) || 0);
                if (strmCnt > 0 || pv.need_typed) {
                    $("#drvMoveModal").classList.remove("show");
                    openMoveOutConfirm(D.mvFids, D.mvCid, pv);
                    return;
                }
            }
            await executeMove(D.mvFids, D.mvCid, 0, "");
        } catch (e) { toast(e.message, "err"); }
        finally { D.mvBusy = false; btn.disabled = false; }
    }

    function openMoveOutConfirm(fids, dstCid, pv) {
        const items = allKnownItems().filter((it) => fids.includes(it.id));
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

    async function openDeleteModal(fids) {
        const items = allKnownItems().filter((it) => fids.includes(it.id));
        if (!items.length) return;
        D.delMode = "delete"; D.delDstCid = ""; D.delFids = items.map((it) => it.id); D.delPreview = null; D.delExpectText = "";
        $("#drvDelSummary").innerHTML = "正在计算本地 STRM 影响范围…";
        $("#drvDelImpact").style.display = "none"; $("#drvDelTypedBox").style.display = "none"; $("#drvDelTypedInput").value = "";
        $("#drvDelTitle").textContent = "确认删除";
        $("#drvDelSubmit").innerHTML = ic("trash") + "移入 115 回收站";
        $("#drvDelSubmit").disabled = true;
        $("#drvDeleteModal").classList.add("show");
        try {
            const pv = await api("/api/drive/preview", { body: { op: "delete", fids: D.delFids, from_cid: D.cid } });
            D.delPreview = pv;
            if (pv.blocked && pv.blocked.length) {
                $("#drvDelSummary").innerHTML = `<span style="color:var(--danger)">以下受保护目录禁止删除：</span><br>` +
                    pv.blocked.map((b) => `• <b>${esc(b.name)}</b>：${esc(b.reason)}`).join("<br>");
                return;
            }
            const label = items.length === 1 ? `<b>${esc(items[0].name)}</b>` : `已选的 <b>${items.length}</b> 个项目`;
            $("#drvDelSummary").innerHTML = `确定删除 ${label}？<br><span class="hint">文件将移入 115 回收站，可在 115 官方客户端恢复。</span>`;
            const strmCnt = Number((pv.local && pv.local.strm) || 0);
            if (strmCnt > 0) {
                const byM = (pv.local && pv.local.by_mapping) || {};
                const detail = Object.keys(byM).map((k) => `${esc(k)} (${byM[k]})`).join("、");
                $("#drvDelImpact").innerHTML = `将同步删除本地 <b>${fmtNum(strmCnt)}</b> 个 STRM 文件${detail ? `（所属映射：${detail}）` : ""}，并精准通知 Emby 移除。`;
                $("#drvDelImpact").style.display = "block";
            }
            if (pv.need_typed) {
                D.delExpectText = items.length === 1 ? items[0].name : "DELETE";
                $("#drvDelTypedLabel").innerHTML = `影响本地 STRM 数量超过安全阈值，请手动输入 <code>${esc(D.delExpectText)}</code> 确认：`;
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
        try {
            const confirmLocal = Number((D.delPreview && D.delPreview.local && D.delPreview.local.strm) || 0);
            if (D.delMode === "move_out") { await executeMove(D.delFids, D.delDstCid, confirmLocal, typed); return; }
            const r = await api("/api/drive/delete", { body: { fids: D.delFids, from_cid: D.cid, confirm_local: confirmLocal, confirm_text: typed } });
            dropSnapForFids(D.delFids);
            clearSelectionForFids(D.delFids);
            $("#drvDeleteModal").classList.remove("show");
            D.insCache.clear();
            D.delFids.forEach((f) => { D.dirSizes.delete(dirSizeKey(f)); });
            if (r.local && r.local.state === "queued" && r.op_id) pollLocalOp(r.op_id);
            else toast(`已移入 115 回收站（${(r.cloud && r.cloud.done && r.cloud.done.length) || 0} 项）`, "ok");
            const failN = (r.cloud && r.cloud.failed && r.cloud.failed.length) || 0;
            fetchPage({ silent: true });
        } catch (e) { toast(e.message, "err"); }
        finally { btn.disabled = false; }
    }

    // ============================================================ 键盘快捷键系统（仅在 #page-drive 活跃且无弹窗/输入焦点时触发）
    function isDriveShortcutActive(ev) {
        const pg = $("#page-drive");
        if (!pg || !pg.classList.contains("active")) return false;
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

    function moveFocusBy(delta) {
        const rows = visibleItems();
        if (!rows.length) return;
        let idx = rows.findIndex((x) => x.id === D.focusFid);
        if (idx < 0) idx = delta > 0 ? 0 : rows.length - 1;
        else idx = Math.max(0, Math.min(rows.length - 1, idx + delta));
        const it = rows[idx];
        D.selected.clear();
        D.focusFid = it.id;
        D.lastAnchorFid = it.id;
        syncRowSelectionUI();
        renderActionState();
        const tr = $(`#drvTbody tr[data-fid="${CSS.escape(it.id)}"]`);
        if (tr) tr.scrollIntoView({ block: "nearest" });
    }

    function handleDriveKeydown(ev) {
        if (!isDriveShortcutActive(ev)) return;
        const mod = ev.ctrlKey || ev.metaKey;
        const k = ev.key;

        if (k === "?" || (k === "/" && ev.shiftKey)) {
            ev.preventDefault();
            $("#drvKeysModal").classList.add("show");
            return;
        }
        if (ev.altKey && !mod) {
            if (k === "t" || k === "T") { ev.preventDefault(); openNewTab(); return; }
            if (k === "w" || k === "W") { ev.preventDefault(); closeTab(D.activeTabId); return; }
            if (k === "f" || k === "F") { ev.preventDefault(); toggleFlat(); return; }
            if (k === "ArrowUp") { ev.preventDefault(); goParentDir(); return; }
            if (/^[1-9]$/.test(k)) {
                const idx = Number(k) - 1;
                if (D.tabs[idx]) { ev.preventDefault(); switchTab(D.tabs[idx].id); }
                return;
            }
        }
        if (mod && !ev.altKey) {
            if (k === "a" || k === "A") {
                ev.preventDefault();
                visibleItems().forEach((it) => D.selected.add(it.id));
                syncRowSelectionUI();
                renderActionState();
                return;
            }
            const selTxt = window.getSelection ? String(window.getSelection()) : "";
            if (!selTxt && (k === "c" || k === "C" || k === "x" || k === "X")) {
                const ctx = buildActionCtx();
                if (!isGD() && ctx.n > 0) {
                    ev.preventDefault();
                    copyToClip(k.toLowerCase() === "x" ? "cut" : "copy", ctx.items);
                }
                return;
            }
            if (!selTxt && (k === "v" || k === "V")) {
                if (D.clip && !isGD() && !D.searchMode) {
                    ev.preventDefault();
                    pasteFromClip();
                }
                return;
            }
        }
        if (mod || ev.altKey) return;

        if (k === "Escape") {
            closeCtxMenu(); closeMoreMenu(); closeTabCtxMenu();
            if (D.selected.size > 0 || D.focusFid) {
                D.selected.clear(); D.focusFid = ""; closeInspector(); syncRowSelectionUI(); renderActionState();
            }
            return;
        }
        if (k === "ArrowDown") { ev.preventDefault(); moveFocusBy(1); return; }
        if (k === "ArrowUp") { ev.preventDefault(); moveFocusBy(-1); return; }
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
        else if (k === "Delete") runIf("delete");
        else if (k === "i" || k === "I") runIf("info");
        else if ((k === "m" || k === "M") && ev.shiftKey) runIf("compare");
        else if (k === "m" || k === "M") runIf("mediainfo");
        else if ((k === "n" || k === "N") && ev.shiftKey) runIf("mkdir");
    }

    // ============================================================ 事件绑定
    function bindDrive() {
        $("#drvRailToggle").onclick = () => $("#drvShell").classList.toggle("rail-open");
        $("#drvAddCloudBtn").onclick = () => { if (window.HubClouds) window.HubClouds.openAddPicker(); };
        $("#drvRapidDrawerBtn").onclick = () => { if (window.HubRapid) window.HubRapid.openDrawer(); };
        $("#drvKeysBtn").onclick = () => $("#drvKeysModal").classList.add("show");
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
            if (b.dataset.tabact === "close") closeTab(tid);
            else if (b.dataset.tabact === "close_other") closeOtherTabs(tid);
            else if (b.dataset.tabact === "dup") {
                const tab = D.tabs.find((x) => x.id === tid);
                if (tab) {
                    const v = tab.id === D.activeTabId ? snapshotCurrentView() : tab.view;
                    openNewTab(v.src.kind === "gd"
                        ? { kind: "gd", driveId: v.src.driveId, corpus: v.src.corpus, sharedDriveId: v.src.sharedDriveId, folderId: v.src.folderId, path: v.path }
                        : { kind: "115", cid: v.cid, path: v.path });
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
                else if (window.HubClouds) window.HubClouds.openGDriveModal(Number(gear.dataset.clid));
                return;
            }
            const item = ev.target.closest(".drv-cloud-item");
            if (!item) return;
            if (item.dataset.clsrc === "115") switchSource({ kind: "115" });
            else switchSource({ kind: "gd", driveId: Number(item.dataset.clid) });
        });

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
        $("#drvProvBtn").onclick = (ev) => { ev.stopPropagation(); toggleAccPop($("#drvProvBtn")); };
        $("#drvAccPop").addEventListener("click", async (ev) => {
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
                D.insOpen = true; $("#drvInspector").classList.add("show"); $("#drvShell")?.classList.add("ins-open"); $("#drvInfoToggleBtn").classList.add("on");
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

        // 搜索与过滤
        const sInp = $("#drvSearchInp");
        const sClr = $("#drvSearchClr");
        sInp.addEventListener("input", () => {
            const v = sInp.value;
            sClr.style.display = v ? "" : "none";
            if (!D.searchMode) { D.localFilter = v; renderTable(); renderHeadStat(); }
        });
        sInp.addEventListener("keydown", (ev) => {
            if (ev.key === "Enter" && !isGD()) {
                const q = sInp.value.trim();
                if (!q) { if (D.searchMode) exitCloudSearch(); return; }
                D.searchMode = true; D.searchQ = q; D.page = 1; fetchPage();
            }
        });
        sClr.onclick = () => {
            if (D.searchMode) exitCloudSearch();
            else { sInp.value = ""; sClr.style.display = "none"; D.localFilter = ""; renderTable(); renderHeadStat(); }
        };
        $("#drvCloudSearchBtn").onclick = () => {
            if (isGD()) return;
            const q = sInp.value.trim();
            if (!q) { toast("请先在搜索框输入关键词", "info"); sInp.focus(); return; }
            D.searchMode = true; D.searchQ = q; D.page = 1; fetchPage();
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
            visibleItems().forEach((it) => { if (on) D.selected.add(it.id); else D.selected.delete(it.id); });
            syncRowSelectionUI();
            renderActionState();
            if (D.selected.size > 1 && D.insOpen) renderMultiInspector();
            else if (D.selected.size === 1) scheduleInspect(Array.from(D.selected)[0], { open: true });
            else if (D.selected.size === 0 && !D.focusFid) closeInspector();
        });

        // 表格委托（支持单击聚焦即亮操作栏、Ctrl/Shift 多选、Ctrl/中键新标签打开目录）
        const tbody = $("#drvTbody");
        tbody.addEventListener("click", (ev) => {
            const expRetry = ev.target.closest("[data-drvexpretry]");
            if (expRetry) { ev.stopPropagation(); loadKids(expRetry.dataset.drvexpretry); return; }
            const expEnter = ev.target.closest("[data-drvexpenter]");
            if (expEnter) { ev.stopPropagation(); enterDir(expEnter.dataset.drvexpenter); return; }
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
                if (ev.target.checked) D.selected.add(fid); else D.selected.delete(fid);
                D.lastAnchorFid = fid;
                tr.classList.toggle("sel", ev.target.checked);
                renderActionState();
                if (D.selected.size === 1) {
                    const onlyId = Array.from(D.selected)[0];
                    D.focusFid = onlyId;
                    $$("#drvTbody tr.focus").forEach((x) => x.classList.toggle("focus", x.dataset.fid === onlyId));
                    scheduleInspect(onlyId, { open: true });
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
                    if (it) {
                        const pathNodes = pathNodesOf(it);
                        if (isGD()) openNewTab({ kind: "gd", driveId: D.src.driveId, corpus: D.src.corpus === "shared_drive" ? "shared_drive" : "folder", sharedDriveId: D.src.sharedDriveId, folderId: it.id, name: it.name, path: pathNodes });
                        else openNewTab({ kind: "115", cid: it.id, name: it.name, path: pathNodes });
                    }
                    return;
                }
                enterDir(fid);
                return;
            }
            // Shift 范围选择
            if (ev.shiftKey) {
                const rows = visibleItems();
                const aIdx = rows.findIndex((x) => x.id === (D.lastAnchorFid || D.focusFid));
                const bIdx = rows.findIndex((x) => x.id === fid);
                if (aIdx >= 0 && bIdx >= 0) {
                    const [lo, hi] = aIdx <= bIdx ? [aIdx, bIdx] : [bIdx, aIdx];
                    for (let i = lo; i <= hi; i++) D.selected.add(rows[i].id);
                    D.focusFid = fid;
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
            scheduleInspect(fid, { open: true });
        });
        tbody.addEventListener("auxclick", (ev) => {
            if (ev.button !== 1) return;
            const tr = ev.target.closest("tr[data-fid]");
            if (!tr) return;
            const it = findItem(tr.dataset.fid);
            if (it && it.is_dir) {
                ev.preventDefault();
                const pathNodes = pathNodesOf(it);
                if (isGD()) openNewTab({ kind: "gd", driveId: D.src.driveId, corpus: D.src.corpus === "shared_drive" ? "shared_drive" : "folder", sharedDriveId: D.src.sharedDriveId, folderId: it.id, name: it.name, path: pathNodes });
                else openNewTab({ kind: "115", cid: it.id, name: it.name, path: pathNodes });
            }
        });
        tbody.addEventListener("dblclick", (ev) => {
            if (ev.target.closest("[data-drvexp]") || ev.target.closest("tr.drv-stub")) return;
            const tr = ev.target.closest("tr[data-fid]");
            if (!tr) return;
            const it = findItem(tr.dataset.fid);
            if (it && it.is_dir) enterDir(it.id);
        });
        $(".drv-tbl-wrap").addEventListener("contextmenu", (ev) => {
            const tr = ev.target.closest("tr[data-fid]");
            ev.preventDefault();
            if (tr) openCtxMenu(tr.dataset.fid, ev.clientX, ev.clientY);
            else openEmptyCtxMenu(ev.clientX, ev.clientY);
        });

        // 上下文菜单点击（项目菜单 + 空白处菜单）
        $("#drvCtxMenu").addEventListener("click", async (ev) => {
            const eb = ev.target.closest("button[data-eact]");
            if (eb && !eb.disabled) {
                const ea = eb.dataset.eact;
                closeCtxMenu();
                if (ea === "mkdir") openMkdirModal("mkdir", []);
                else if (ea === "tidy_here") {
                    const curP = (D.path && D.path.length) ? "/" + D.path.map((n) => n.name).join("/") : "";
                    if (window.HubTidy && D.cid && D.cid !== "0") window.HubTidy.open({ cid: D.cid, path: curP });
                }
                else if (ea === "merge_here") {
                    const curP = (D.path && D.path.length) ? "/" + D.path.map((n) => n.name).join("/") : "";
                    if (window.HubMerge && D.cid && D.cid !== "0") window.HubMerge.open({ cid: D.cid, path: curP });
                }
                else if (ea === "paste") pasteFromClip();
                else if (ea === "sel_all") { visibleItems().forEach((it) => D.selected.add(it.id)); syncRowSelectionUI(); renderActionState(); }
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
            else if (act === "copy_path") { await copyText(fullPathOf(it)); toast("已复制路径", "ok"); }
            else if (act === "copy_pc" && it.pickcode) { await copyText(it.pickcode); toast("已复制 Pickcode", "ok"); }
        });

        document.addEventListener("click", (ev) => {
            if (!ev.target.closest("#drvCtxMenu") && !ev.target.closest("[data-drvmore]")) closeCtxMenu();
            if (!ev.target.closest("#drvMoreMenu") && !ev.target.closest("#drvMoreBtn")) closeMoreMenu();
            if (!ev.target.closest("#drvTabCtxMenu")) closeTabCtxMenu();
            if (!ev.target.closest("#drvAccPop") && !ev.target.closest("#drvProvBtn") && !ev.target.closest("[data-clcfg='115']")) {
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
        $("#drvPageSize").addEventListener("change", (ev) => {
            D.limit = Number(ev.target.value || 100);
            localStorage.setItem("hub115_drv_limit", String(D.limit));
            if (isGD()) { D.src.pageToken = ""; D.src.tokenStack = []; }
            else { D.page = 1; }
            fetchPage();
        });
        $("#drvJumpInp").addEventListener("keydown", (ev) => {
            if (ev.key !== "Enter" || isGD()) return;
            const totalP = Math.max(1, Math.ceil(D.total / D.limit));
            const p = Math.max(1, Math.min(totalP, Number(ev.target.value || 1)));
            if (p !== D.page) { D.page = p; fetchPage(); }
        });

        // 新建文件夹 / 重命名 / 移动与复制 / 删除模态框
        $("#drvMkdirInput").addEventListener("keydown", (ev) => { if (ev.key === "Enter") submitMkdir(); });
        $("#drvMkdirSubmit").onclick = submitMkdir;

        $("#drvRenInput").addEventListener("input", () => { $("#drvRenExtWarn").style.display = checkRenameExtChanged() ? "block" : "none"; });
        $("#drvRenInput").addEventListener("keydown", (ev) => { if (ev.key === "Enter") submitRename(); });
        $("#drvRenSubmit").onclick = submitRename;

        $("#drvMoveQuick").addEventListener("click", (ev) => { const b = ev.target.closest("button[data-mvq]"); if (b) { D.mvCid = b.dataset.mvq; D.mvPage = 1; loadMoveDirs(); } });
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
                    if (isGD() && deletedId && Number(deletedId) === Number(D.src.driveId)) {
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
        const alreadyInited = D.tabs.length > 0 && D.fetchedAt > 0;

        // 1) 从其他侧栏页签切回「云盘文件」且无新子路径：0ms 秒出，绝不弹骨架屏也不阻塞等网络！
        if (!hasSub && alreadyInited) {
            syncSourceChrome();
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
            if (!isPermOrSq && (Date.now() - D.fetchedAt) > 60000) {
                fetchPage({ silent: true });
            }
            return;
        }

        // 2) 首次打开或关网页重开：立即同步恢复上次标签位置，并把 fetchPage() 与元信息全并行发出（3 RTT -> 1 RTT）！
        if (!D.tabs.length) {
            restoreTabsFromStorage();
        }
        if (hasSub && sub[0] === "gd" && sub[1] && /^\d+$/.test(sub[1])) {
            ensureAtLeastOneTab();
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
        D.insCache.clear();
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
        await fetchPage({ force: true });
    }

    async function onMasterSaved(role) {
        const prevUid = D.shortcuts ? String(D.shortcuts.uid_masked || "") : "";
        D.insCache.clear();
        await loadShortcuts().catch(() => {});
        renderCloudList();
        if (role === "auth") return;
        const newUid = D.shortcuts ? String(D.shortcuts.uid_masked || "") : "";
        if (!isGD()) {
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

    function invalidate(cids) {
        D.insCache.clear();
        const isAll = cids === "*";
        const cidSet = Array.isArray(cids) ? new Set(cids.map((c) => String(c || "")).filter(Boolean)) : null;
        if (isAll) {
            dropPageMem("115", "*");
        } else if (cidSet) {
            cidSet.forEach((c) => dropPageMem("115", c));
        }
        // 清理非活跃 115 标签页缓存中的展开子项，切回时自动重拉（不干扰 GD 标签页）
        (D.tabs || []).forEach((t) => {
            if (!t || t.id === D.activeTabId || !t.view || (t.view.src && t.view.src.kind === "gd")) return;
            if (t.view.expKids instanceof Map) {
                if (isAll) { t.view.expKids.clear(); t.view.fetchedAt = 0; }
                else if (cidSet) {
                    cidSet.forEach((c) => t.view.expKids.delete(c));
                    if (cidSet.has(String(t.view.cid || "")) || (t.view.path || []).some((n) => cidSet.has(String(n.cid)))) {
                        t.view.fetchedAt = 0;
                    }
                }
            }
        });
        try {
            const map = readPermSnapMap();
            let changed = false;
            if (isAll) {
                for (const k of Object.keys(map)) {
                    if (k.startsWith("115:")) { delete map[k]; changed = true; }
                }
            } else if (cidSet) {
                for (const c of cidSet) {
                    const k = permSnapKeyFor("115", c);
                    if (k in map) { delete map[k]; changed = true; }
                }
            }
            if (changed) localStorage.setItem(PERM_SNAP_KEY, JSON.stringify(map));
        } catch (_) {}
        if (!isGD()) {
            const hitCur = isAll || (!!cidSet && (cidSet.has(String(D.cid)) || (D.path || []).some((n) => cidSet.has(String(n.cid)))));
            if (hitCur && D.tabs.length) {
                D.expKids.clear();
                D.cacheRev = "";
                // 绝不隐式发 force=1 触发后端整树重扫：后端已原地修补或排队局部对账，前端静默回源即可
                fetchPage({ silent: true });
                return;
            }
            // 未命中当前页本身，但命中已展开子文件夹或其后代时：仅清受影响子缓存并无 force 就地重载
            if (cidSet && D.expanded.size > 0) {
                let hitExp = false;
                D.expanded.forEach((eid) => {
                    if (cidSet.has(eid)) { hitExp = true; D.expKids.delete(eid); return; }
                    const ch = D.expKids.get(eid);
                    if (ch && Array.isArray(ch.items) && ch.items.some((x) => cidSet.has(x.id) || (Array.isArray(x._relNodes) && x._relNodes.some((n) => cidSet.has(String(n.cid)))))) {
                        hitExp = true;
                        D.expKids.delete(eid);
                    }
                });
                if (hitExp) syncExpandAfterFetch(false);
            }
        }
    }

    bindDrive();
    window.HubDrive = { load, refresh, switchSource, onMasterSaved, prewarm, invalidate };
    if (location.hash.startsWith("#drive")) {
        load(location.hash.slice(1).split("/").slice(1)).catch((e) => toast(e.message, "err"));
    }
})();
