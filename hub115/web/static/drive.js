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
        sqliteIndex: false,
        cachePolicy: null,
        cacheExpiresAt: 0,
        expTimer: null,
        warmTimer: null,
        searchMode: false,
        searchQ: "",
        localFilter: "",
        selected: new Set(),
        focusFid: "",
        shortcuts: null,
        cooldownUntil: 0,
        cdTimer: null,
        reqSeq: 0,
        abortCtrl: null,
        // 统计详情与表内大小缓存
        dirSizes: new Map(),
        insCache: new Map(),
        insOpen: false,
        insFid: "",
        insTimer: null,
        insSeq: 0,
        insAbort: null,
        // 115 写操作模态状态
        renItem: null,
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
        return (p === "/" ? "" : p) + "/" + it.name;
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
        $("#drvActSync").style.display = gd ? "" : "none";
        $("#drvActRapid").style.display = gd ? "" : "none";
        $("#drvActRename").style.display = gd ? "none" : "";
        $("#drvActMove").style.display = gd ? "none" : "";
        $("#drvActDelete").style.display = gd ? "none" : "";
        renderCloudList();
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
        D.dirSizes.set(fid, {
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
        const item = D.items.find((o) => o.id === fid) || null;
        D.insFid = fid;
        if (opts.open !== false) {
            D.insOpen = true;
            $("#drvInspector").classList.add("show");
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
            if (isGD()) renderGdInspector(cached.data, D.items.find((o) => o.id === folderId) || null);
            else renderInspectorData(cached.data, D.items.find((o) => o.id === folderId) || null);
        } else {
            D.insCache.delete(cacheKey);
            scheduleInspect(folderId, { immediate: true, open: true });
        }
        const curFid = isGD() ? D.src.folderId : D.cid;
        if (curFid === folderId || (D.path || []).some((n) => n.cid === folderId)) {
            D.cachePolicy = pol;
            renderPager();
            // 若当前打开的是刚设为永久(0)且尚未建树的大归档目录，立刻静默触发一次放宽限速建树与落盘
            if (ttlSec === 0 && !D.treeCached && !D.sqliteIndex && !D.treeWarming) {
                fetchPage();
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
            : `<div style="margin-top:10px">
                <button class="btn btn-primary btn-sm btn-block" type="button" id="drvInsRapidBtn">${ic("zap")}秒传复制到 115…</button>
            </div>`;
        const cacheCardHtml = it.is_dir ? renderCachePolicyCard(it.id, it.cache_policy) : "";
        $("#drvInsBody").innerHTML = `<div class="drv-ins-card">${rows.join("")}</div>${actionHtml}${cacheCardHtml}`;
        const sb = $("#drvInsSyncBtn");
        if (sb) sb.onclick = () => triggerRapid([it], { defaultSyncMode: "sync", defaultDirMode: "contents" });
        const rb = $("#drvInsRapidBtn");
        if (rb) rb.onclick = () => triggerRapid([it], { defaultSyncMode: "copy" });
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
        $("#drvInsBody").innerHTML = `<div class="drv-ins-card">${rows.join("")}</div>${embyHtml}${cacheCardHtml}`;
    }

    function renderMultiInspector() {
        const selItems = D.items.filter((it) => D.selected.has(it.id));
        if (selItems.length < 2) return;
        const dirs = selItems.filter((it) => it.is_dir);
        const files = selItems.filter((it) => !it.is_dir);
        let knownBytes = 0;
        files.forEach((f) => { knownBytes += Number(f.size || 0); });
        let unknownDirs = 0;
        dirs.forEach((d) => {
            const ds = d.size_ready ? { size: Number(d.size || 0) } : D.dirSizes.get(d.id);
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
        const selList = D.items.filter((it) => D.selected.has(it.id));
        if (selList.length === 1) {
            const it = selList[0];
            if (it.is_dir) {
                const ds = it.size_ready
                    ? { size: Number(it.size || 0), file_count: Number(it.file_count || 0), folder_count: Number(it.folder_count || 0), partial: !!it.size_partial }
                    : D.dirSizes.get(it.id);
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
        el.textContent = `本页 ${dn} 个文件夹，${rows.length - dn} 个文件`;
    }

    // ============================================================ 目录 / 搜索统一拉取（115 & GD）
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

        D.selected.clear();
        D.focusFid = "";
        renderFloatBar();
        closeCtxMenu();
        closeInspector();

        if (!isGD() && D.shortcuts && D.shortcuts.configured === false && !force) {
            renderUnconfigured115();
            return;
        }
        let skelTimer = setTimeout(() => { if (seq === D.reqSeq) renderSkeleton(); }, 150);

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
            clearTimeout(skelTimer);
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
                D.sqliteIndex = false;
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
                D.sqliteIndex = !!data.sqlite_index;
                D.cachePolicy = data.cache_policy || null;
                D.cacheExpiresAt = Number(data.cache_expires_at || 0);
                if (data.cooldown > 0) setCooldown(data.cooldown);
                highlightShortcut();
                scheduleWarmBackfill();
            }
            updateHash();
            renderAll();
        } catch (err) {
            clearTimeout(skelTimer);
            if (err && err.name === "AbortError") return;
            if (seq !== D.reqSeq) return;
            renderError(err.message || "加载失败", err.status, err.data);
        }
    }

    function scheduleWarmBackfill() {
        if (D.warmTimer) { clearTimeout(D.warmTimer); D.warmTimer = null; }
        if (!D.treeWarming) return;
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
                    if (data.tree_cached) {
                        D.items = data.items || D.items;
                        D.total = Number(data.total || D.items.length);
                        D.treeCached = true;
                        D.treeWarming = false;
                        D.fromCache = true;
                        D.cacheExpiresAt = Number(data.cache_expires_at || 0);
                        renderTable();
                        renderHeadStat();
                        renderPager();
                        return;
                    }
                    if (data.tree_warming && tries < 6) {
                        D.warmTimer = setTimeout(pollOnce, 1800);
                    } else {
                        D.treeWarming = false;
                        renderPager();
                    }
                } catch (_) {}
            };
            D.warmTimer = setTimeout(pollOnce, 1400);
            return;
        }
        // 115 非根目录子文件夹后台子树预热静默回填（不丢当前选中与滚动位置）
        if (D.searchMode || D.cid === "0") return;
        const snapCid = D.cid;
        const snapPage = D.page;
        const isPerm = !!(D.cachePolicy && D.cachePolicy.is_permanent);
        const maxTries = isPerm ? 45 : 8;
        const stepMs = isPerm ? 2500 : 1800;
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
                if (data.tree_cached) {
                    D.items = data.items || D.items;
                    D.total = Number(data.count || D.items.length);
                    D.treeCached = true;
                    D.treeWarming = false;
                    D.fromCache = true;
                    D.cacheExpiresAt = Number(data.cache_expires_at || 0);
                    renderTable();
                    renderHeadStat();
                    renderPager();
                    return;
                }
                if (data.tree_warming && tries < maxTries) {
                    D.warmTimer = setTimeout(poll115, stepMs);
                } else {
                    D.treeWarming = false;
                    renderPager();
                }
            } catch (_) {}
        };
        D.warmTimer = setTimeout(poll115, 1600);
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
        renderCrumb();
        renderBanners();
        renderSortIcons();
        renderTable();
        renderHeadStat();
        renderPager();
        renderFloatBar();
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

    function visibleItems() {
        const kw = (!D.searchMode && D.localFilter) ? D.localFilter.trim().toLowerCase() : "";
        if (!kw) return D.items;
        return D.items.filter((it) => String(it.name || "").toLowerCase().includes(kw));
    }

    function renderTable() {
        const rows = visibleItems();
        const tbody = $("#drvTbody");
        $("#drvChkAll").checked = rows.length > 0 && rows.every((it) => D.selected.has(it.id));
        if (!rows.length) {
            const emptyTxt = isGD()
                ? (D.localFilter ? "当前页无匹配项" : "此文件夹为空")
                : (D.searchMode ? "未搜索到匹配的文件或文件夹" : (D.localFilter ? "当前页无匹配项，按回车可发起 115 云端搜索" : "当前目录为空"));
            tbody.innerHTML = `<tr><td colspan="7" class="empty" style="padding:44px 16px">${esc(emptyTxt)}</td></tr>`;
            return;
        }
        tbody.innerHTML = rows.map((it) => {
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
                const ds = D.dirSizes.get(it.id);
                if (ds) {
                    const pfx = ds.partial ? "+" : "";
                    sizeHtml = `<span class="drv-dir-sz" title="文件夹 ${fmtNum(ds.folder_count)}${pfx} · 文件 ${fmtNum(ds.file_count)}${pfx}">${esc(fmtBytes(ds.size))}${pfx}</span>`;
                }
            }
            return `<tr class="${sel ? "sel" : ""} ${foc ? "focus" : ""}" data-fid="${esc(it.id)}">
                <td class="drv-col-chk"><input type="checkbox" data-drvchk ${sel ? "checked" : ""}></td>
                <td class="drv-col-name">
                    <div class="drv-name-cell">
                        ${itemIcon(it)}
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
            tag.textContent = isPerm
                ? "永久缓存 · 0ms"
                : `子树内存缓存 · 0ms${remSuffix}`;
            tag.title = isPerm
                ? "永久缓存并已落盘，仅点击刷新或面板写操作时更新"
                : (expClock ? `过期时间：${expClock}（点击右上角刷新可立即回源）` : "");
        } else if (D.treeWarming) {
            tag.textContent = isPerm ? "后台限速建树（永久缓存）…" : "后台缓存当前子目录…";
            tag.title = "";
        } else if (D.fromCache) {
            tag.textContent = isPerm
                ? "永久缓存命中"
                : `缓存命中${remSuffix}`;
            tag.title = isPerm
                ? "永久缓存，仅点击刷新时回源"
                : (expClock ? `过期时间：${expClock}（点击右上角刷新可立即回源）` : "");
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

    function renderFloatBar() {
        const bar = $("#drvFloatBar");
        const n = D.selected.size;
        $("#drvSelCount").textContent = String(n);
        bar.classList.toggle("show", n > 0);
        if (isGD()) {
            const selItems = D.items.filter((it) => D.selected.has(it.id));
            const hasDir = selItems.some((it) => it.is_dir);
            $("#drvActSync").style.display = hasDir ? "" : "none";
            $("#drvActSync").disabled = !hasDir;
            $("#drvActRapid").disabled = n === 0;
        } else {
            const selItems = D.items.filter((it) => D.selected.has(it.id));
            const anyLocked = selItems.some((it) => it.locked);
            $("#drvActRename").disabled = n !== 1 || anyLocked;
            $("#drvActMove").disabled = n === 0 || anyLocked;
            $("#drvActDelete").disabled = n === 0 || anyLocked;
        }
        renderHeadStat();
    }

    function enterDir(cid, page) {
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

    // ============================================================ 右键 / 行尾上下文菜单
    function closeCtxMenu() { $("#drvCtxMenu").classList.remove("show"); }

    function openCtxMenu(fid, x, y) {
        const it = D.items.find((o) => o.id === fid);
        if (!it) return;
        const m = $("#drvCtxMenu");
        if (isGD()) {
            m.innerHTML = `
                ${it.is_dir ? `<button type="button" data-act="open">${ic("folder")}打开文件夹</button>` : ""}
                ${it.is_dir ? `<button type="button" data-act="sync" style="color:var(--primary-2);font-weight:600">${ic("refresh")}镜像同步到 115…</button>` : ""}
                <button type="button" data-act="rapid" ${it.is_dir ? "" : 'style="color:var(--primary-2);font-weight:600"'}>${ic("zap")}秒传复制到 115…</button>
                <button type="button" data-act="info">${ic("info")}查看详情与 SHA-1</button>
                <hr>
                <button type="button" data-act="copy_cid">${ic("copy")}复制 GD ID</button>
                ${it.sha1 ? `<button type="button" data-act="copy_sha1">${ic("copy")}复制 SHA-1</button>` : ""}`;
        } else {
            const lockTip = it.locked ? ` title="${esc(it.lock_reason)}"` : "";
            const dis = it.locked ? "disabled" : "";
            m.innerHTML = `
                ${it.is_dir ? `<button type="button" data-act="open">${ic("folder")}打开文件夹</button>` : ""}
                <button type="button" data-act="info">${ic("info")}查看详情与统计</button>
                <button type="button" data-act="rename" ${dis}${lockTip}>${ic("edit")}重命名</button>
                <button type="button" data-act="move" ${dis}${lockTip}>${ic("move")}移动到…</button>
                <button type="button" data-act="delete" class="danger" ${dis}${lockTip}>${ic("trash")}删除</button>
                <hr>
                <button type="button" data-act="copy_cid">${ic("copy")}复制 ${it.is_dir ? "CID" : "FID"}</button>
                <button type="button" data-act="copy_path">${ic("copy")}复制路径</button>
                ${!it.is_dir && it.pickcode ? `<button type="button" data-act="copy_pc">${ic("copy")}复制 Pickcode</button>` : ""}`;
        }
        m.dataset.fid = it.id;
        m.classList.add("show");
        const mw = m.offsetWidth || 184, mh = m.offsetHeight || 220;
        m.style.left = Math.min(window.innerWidth - mw - 10, Math.max(8, x)) + "px";
        m.style.top = Math.min(window.innerHeight - mh - 10, Math.max(8, y)) + "px";
    }

    // ============================================================ 115 本地联动状态轮询 / 重命名 / 移动 / 删除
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

    function openRenameModal(fid) {
        const it = D.items.find((o) => o.id === fid);
        if (!it || it.locked) return;
        D.renItem = it;
        const inp = $("#drvRenInput");
        inp.value = it.name;
        $("#drvRenLabel").textContent = it.is_dir ? "文件夹新名称" : "文件新名称";
        $("#drvRenExtWarn").style.display = "none";
        $("#drvRenExtConfirm").checked = false;
        $("#drvRenOldExt").textContent = it.ext || "";
        $("#drvRenScopeHint").textContent = (D.scope && D.scope.controlled)
            ? `属于 Emby 映射「${D.scope.label || D.scope.mapping}」，改名后将同步重命名本地 STRM 与 -mediainfo.json`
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
        btn.disabled = true;
        try {
            const r = await api("/api/drive/rename", { body: { fid: it.id, from_cid: D.cid, name: nv, allow_ext_change: extChanged } });
            $("#drvRenameModal").classList.remove("show");
            D.insCache.clear();
            if (r.local && r.local.state === "queued" && r.op_id) pollLocalOp(r.op_id);
            else toast("已重命名", "ok");
            // 服务端已原地增量修补子树与磁盘快照，无需 force=1 触发大目录全量重拉
            fetchPage();
        } catch (e) { toast(e.message, "err"); }
        finally { btn.disabled = false; }
    }

    function openMoveModal(fids) {
        const items = D.items.filter((it) => fids.includes(it.id));
        if (!items.length) return;
        const locked = items.find((it) => it.locked);
        if (locked) { toast(locked.lock_reason || "所选目录受保护不可移动", "err"); return; }
        D.mvFids = items.map((it) => it.id);
        D.mvBlockedSet = new Set(items.filter((it) => it.is_dir).map((it) => it.id));
        D.mvCid = D.cid;
        D.mvPage = 1;
        $("#drvMoveTitle").textContent = items.length === 1 ? `移动「${items[0].name}」到…` : `移动已选 ${items.length} 项到…`;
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
                        ${isSelf ? '<span class="hint">不可移入自身</span>' : ""}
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

            const sameDir = !D.searchMode && D.mvCid === D.cid;
            const srcCtrl = !!(D.scope && D.scope.controlled);
            const dstCtrl = !!(D.mvScope && D.mvScope.controlled);
            let hint = "";
            if (sameDir) hint = "当前已在源目录，请选择其他目标目录";
            else if (srcCtrl && dstCtrl) hint = "将在受控 Emby 目录间迁移（零 API 同步本地 STRM 与 -mediainfo.json）";
            else if (!srcCtrl && dstCtrl) hint = `将移入 Emby 映射「${D.mvScope.label || D.mvScope.mapping}」：文件即时生成 STRM，目录自动后台补拉子树`;
            else if (srcCtrl && !dstCtrl) hint = "将移出 Emby 监控范围：本地对应 STRM 将被同步移除（点击确认前将预览影响量）";
            else hint = "仅移动 115 云端位置，不影响本地 Emby 媒体库";
            $("#drvMoveHint").textContent = hint;
            $("#drvMoveSubmit").disabled = sameDir;
        } catch (e) {
            box.innerHTML = `<div class="empty" style="padding:26px 0;color:var(--danger)">${esc(e.message)}</div>`;
        }
    }

    async function executeMove(fids, dstCid, confirmLocal, confirmText) {
        const r = await api("/api/drive/move", {
            body: { fids, from_cid: D.cid, dst_cid: dstCid, confirm_local: Number(confirmLocal || 0), confirm_text: String(confirmText || "") },
        });
        $("#drvMoveModal").classList.remove("show");
        $("#drvDeleteModal").classList.remove("show");
        D.insCache.clear();
        D.dirSizes.delete(D.cid);
        D.dirSizes.delete(dstCid);
        const skipN = (r.cloud && r.cloud.skipped_conflicts && r.cloud.skipped_conflicts.length) || 0;
        if (skipN > 0) toast(`已跳过 ${skipN} 个目标目录同名冲突项`, "info");
        if (r.local && r.local.state === "queued" && r.op_id) pollLocalOp(r.op_id);
        else if (r.cloud && r.cloud.done && r.cloud.done.length) toast(`已移动 ${r.cloud.done.length} 项`, "ok");
        const failN = (r.cloud && r.cloud.failed && r.cloud.failed.length) || 0;
        fetchPage(failN > 0 ? { force: true } : undefined);
    }

    async function submitMove() {
        if (!D.mvFids.length || (!D.searchMode && D.mvCid === D.cid)) return;
        const btn = $("#drvMoveSubmit");
        btn.disabled = true;
        try {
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
        finally { btn.disabled = false; }
    }

    function openMoveOutConfirm(fids, dstCid, pv) {
        const items = D.items.filter((it) => fids.includes(it.id));
        D.delMode = "move_out"; D.delDstCid = dstCid; D.delFids = fids; D.delPreview = pv; D.delExpectText = "";
        $("#drvDelTypedBox").style.display = "none"; $("#drvDelTypedInput").value = "";
        $("#drvDelTitle").textContent = "确认移出 Emby 受控目录";
        $("#drvDelSubmit").innerHTML = ic("move") + "确认移出并同步移除本地 STRM";
        const label = items.length === 1 ? `<b>${esc(items[0].name)}</b>` : `已选的 <b>${items.length}</b> 个项目`;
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
        const items = D.items.filter((it) => fids.includes(it.id));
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
            $("#drvDeleteModal").classList.remove("show");
            D.insCache.clear();
            D.delFids.forEach((f) => { D.dirSizes.delete(f); });
            D.dirSizes.delete(D.cid);
            if (r.local && r.local.state === "queued" && r.op_id) pollLocalOp(r.op_id);
            else toast(`已移入 115 回收站（${(r.cloud && r.cloud.done && r.cloud.done.length) || 0} 项）`, "ok");
            const failN = (r.cloud && r.cloud.failed && r.cloud.failed.length) || 0;
            fetchPage(failN > 0 ? { force: true } : undefined);
        } catch (e) { toast(e.message, "err"); }
        finally { btn.disabled = false; }
    }

    // ============================================================ 事件绑定
    function bindDrive() {
        $("#drvRailToggle").onclick = () => $("#drvShell").classList.toggle("rail-open");
        $("#drvAddCloudBtn").onclick = () => { if (window.HubClouds) window.HubClouds.openAddPicker(); };
        $("#drvRapidDrawerBtn").onclick = () => { if (window.HubRapid) window.HubRapid.openDrawer(); };
        $("#drvGdRapidCurBtn").onclick = () => {
            if (!isGD()) return;
            const fid = D.src.folderId || "root";
            if (["__shared_with_me__", "__starred__"].includes(fid)) return;
            const curName = (D.path && D.path.length) ? D.path[D.path.length - 1].name : "当前目录";
            triggerRapid([{ id: fid, name: curName, is_dir: true }], { defaultSyncMode: "sync", defaultDirMode: "contents" });
        };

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
            if (D.selected.size > 1) {
                D.insOpen = true; $("#drvInspector").classList.add("show"); $("#drvInfoToggleBtn").classList.add("on");
                renderMultiInspector();
            } else {
                const curFallback = isGD()
                    ? (!["__shared_with_me__", "__starred__"].includes(D.src.folderId || "") ? (D.src.folderId || "root") : "")
                    : (D.cid !== "0" ? D.cid : "");
                const target = D.focusFid || (D.selected.size === 1 ? Array.from(D.selected)[0] : curFallback);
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
            renderTable();
            renderFloatBar();
            if (D.selected.size > 1 && D.insOpen) renderMultiInspector();
            else if (D.selected.size === 1) scheduleInspect(Array.from(D.selected)[0], { open: true });
            else if (D.selected.size === 0 && !D.focusFid) closeInspector();
        });

        // 表格委托
        const tbody = $("#drvTbody");
        tbody.addEventListener("click", (ev) => {
            const tr = ev.target.closest("tr[data-fid]");
            if (!tr) return;
            const fid = tr.dataset.fid;
            if (ev.target.hasAttribute("data-drvchk")) {
                if (ev.target.checked) D.selected.add(fid); else D.selected.delete(fid);
                tr.classList.toggle("sel", ev.target.checked);
                renderFloatBar();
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
                openCtxMenu(fid, r.left - 140, r.bottom + 4);
                return;
            }
            const openEl = ev.target.closest("[data-drvopen]");
            if (openEl && openEl.classList.contains("is-dir")) { enterDir(fid); return; }
            D.focusFid = fid;
            $$("#drvTbody tr").forEach((x) => x.classList.toggle("focus", x.dataset.fid === fid));
            scheduleInspect(fid, { open: true });
        });
        tbody.addEventListener("dblclick", (ev) => {
            const tr = ev.target.closest("tr[data-fid]");
            if (!tr) return;
            const it = D.items.find((o) => o.id === tr.dataset.fid);
            if (it && it.is_dir) enterDir(it.id);
        });
        tbody.addEventListener("contextmenu", (ev) => {
            const tr = ev.target.closest("tr[data-fid]");
            if (!tr) return;
            ev.preventDefault();
            openCtxMenu(tr.dataset.fid, ev.clientX, ev.clientY);
        });

        // 上下文菜单点击
        $("#drvCtxMenu").addEventListener("click", async (ev) => {
            const b = ev.target.closest("button[data-act]");
            if (!b || b.disabled) return;
            const fid = $("#drvCtxMenu").dataset.fid;
            const it = D.items.find((o) => o.id === fid);
            closeCtxMenu();
            if (!it) return;
            const act = b.dataset.act;
            if (act === "open" && it.is_dir) enterDir(it.id);
            else if (act === "sync") triggerRapid([it], { defaultSyncMode: "sync", defaultDirMode: "contents" });
            else if (act === "rapid") triggerRapid([it], { defaultSyncMode: "copy" });
            else if (act === "info") {
                D.focusFid = it.id;
                $$("#drvTbody tr").forEach((x) => x.classList.toggle("focus", x.dataset.fid === it.id));
                scheduleInspect(it.id, { immediate: true, open: true });
            }
            else if (act === "rename") openRenameModal(it.id);
            else if (act === "move") openMoveModal([it.id]);
            else if (act === "delete") openDeleteModal([it.id]);
            else if (act === "copy_cid") { await copyText(it.id); toast(`已复制 ID: ${it.id}`, "ok"); }
            else if (act === "copy_sha1" && it.sha1) { await copyText(it.sha1); toast("已复制 SHA-1", "ok"); }
            else if (act === "copy_path") { await copyText(fullPathOf(it)); toast("已复制路径", "ok"); }
            else if (act === "copy_pc" && it.pickcode) { await copyText(it.pickcode); toast("已复制 Pickcode", "ok"); }
        });
        document.addEventListener("click", (ev) => {
            if (!ev.target.closest("#drvCtxMenu") && !ev.target.closest("[data-drvmore]")) closeCtxMenu();
            if (!ev.target.closest("#drvAccPop") && !ev.target.closest("#drvProvBtn") && !ev.target.closest("[data-clcfg='115']")) {
                $("#drvAccPop").classList.remove("show");
            }
        });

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

        // 浮动多选条
        $("#drvSelClear").onclick = () => { D.selected.clear(); D.focusFid = ""; closeInspector(); renderTable(); renderFloatBar(); };
        $("#drvActSync").onclick = () => {
            const selItems = D.items.filter((it) => D.selected.has(it.id));
            if (selItems.length) triggerRapid(selItems, { defaultSyncMode: "sync", defaultDirMode: selItems.length === 1 && selItems[0].is_dir ? "contents" : "keep_root" });
        };
        $("#drvActRapid").onclick = () => {
            const selItems = D.items.filter((it) => D.selected.has(it.id));
            if (selItems.length) triggerRapid(selItems, { defaultSyncMode: "copy" });
        };
        $("#drvActRename").onclick = () => { if (D.selected.size === 1) openRenameModal(Array.from(D.selected)[0]); };
        $("#drvActMove").onclick = () => openMoveModal(Array.from(D.selected));
        $("#drvActDelete").onclick = () => openDeleteModal(Array.from(D.selected));

        // 重命名 / 移动 / 删除模态框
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

    async function load(sub) {
        if (window.HubClouds) await window.HubClouds.loadDrives().catch(() => {});
        await loadShortcuts().catch(() => {});
        if (Array.isArray(sub) && sub[0] === "gd" && sub[1] && /^\d+$/.test(sub[1])) {
            const did = Number(sub[1]);
            const fid = sub[2] ? decodeURIComponent(sub[2]) : "";
            const drv = window.HubClouds ? window.HubClouds.getDrive(did) : null;
            if (drv) {
                await switchSource({ kind: "gd", driveId: did, folderId: fid || drv.root_id || "root", corpus: fid && fid !== "root" ? "folder" : (drv.root_kind || "my_drive") });
                return;
            }
        }
        if (Array.isArray(sub) && sub.length && /^\d{1,20}$/.test(sub[0])) {
            D.src.kind = "115";
            D.cid = sub[0];
            if (sub[1] && /^\d+$/.test(sub[1])) D.page = Math.max(1, Number(sub[1]));
        }
        syncSourceChrome();
        await fetchPage();
    }

    async function refresh() {
        D.insCache.clear();
        if (window.HubClouds) await window.HubClouds.loadDrives().catch(() => {});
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
            if (!D.items.length || (prevUid && newUid && prevUid !== newUid)) {
                D.cid = "0";
                D.page = 1;
            }
            await fetchPage({ force: true });
        }
    }

    bindDrive();
    window.HubDrive = { load, refresh, switchSource, onMasterSaved };
    if (location.hash.startsWith("#drive")) {
        load(location.hash.slice(1).split("/").slice(1)).catch((e) => toast(e.message, "err"));
    }
})();
