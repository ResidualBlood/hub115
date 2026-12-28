/* hub115 115 回收站与本地 6 位安全密码管理（原生 JS，主账号与已添加 115 账号同构） */
(function () {
    "use strict";
    const H = window.Hub;
    if (!H) return;
    const { $, $$, esc, ic, api, toast, confirmDlg, copyText, fmtBytes, fmtNum, fmtYmdHm, openMasterModal, syncPageSizeSelect, promptPageSize, renderPager: renderPagerBar, parseGoPage } = H;

    const RB_LIMIT_KEY = "hub115_rb_limit";
    const CLI_RESET_CMD = "python -m hub115 recycle-pin reset";
    const CLI_UNLOCK_CMD = "python -m hub115 recycle-pin unlock";

    function loadSavedLimit() {
        const v = Math.floor(Number(localStorage.getItem(RB_LIMIT_KEY) || 50));
        return (Number.isFinite(v) && v >= 1 && v <= 200) ? v : 50;
    }

    const RB = {
        active: false,
        kind: "115",       // "115" | "p115"
        p115Id: 0,
        key: "",           // "115" | "p115:<id>"
        base: "",          // "/api/drive" | "/api/p115/<id>"
        label: "115 主账号",
        offset: 0,
        limit: loadSavedLimit(),
        fetchedAt: 0,
        total: 0,
        items: [],
        selected: new Set(),
        filter: "",
        loading: false,
        viewState: "ok",   // ok | loading | error：非 ok 时不得渲染旧条目
        lastErr: null,
        seq: 0,
        abort: null,
        channel: "open",
        canWrite: true,
        cookieOnly: false,
        rbPass: false,
        pin: null,
        clearRefreshTimer: null,
    };

    // 6 格安全密码弹窗状态
    const PM = {
        open: false,
        session: 0,
        mode: "verify",    // "verify" | "setup" | "change" | "reset_only"
        submitting: false,
        resolve: null,
        onSubmit: null,
        lockTimer: null,
        lockRemain: 0,
    };

    function fmtMmSs(sec) {
        const s = Math.max(0, Math.ceil(Number(sec || 0)));
        const m = Math.floor(s / 60);
        const r = s % 60;
        return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
    }

    function isActive() {
        return !!RB.active;
    }

    function stopClearTimer() {
        if (RB.clearRefreshTimer) {
            clearTimeout(RB.clearRefreshTimer);
            RB.clearRefreshTimer = null;
        }
    }

    function resolveAccountLabel(kind, p115Id, explicitLabel) {
        if (explicitLabel) return String(explicitLabel);
        if (kind === "p115") {
            const C = window.HubClouds;
            const acc = C && C.getP115Account ? C.getP115Account(Number(p115Id || 0)) : null;
            return acc ? acc.name : `115 #${p115Id}`;
        }
        return "115 主账号";
    }

    function open(opts) {
        opts = opts || {};
        const nextKind = opts.kind === "p115" ? "p115" : "115";
        const nextPid = nextKind === "p115" ? Number(opts.p115Id || 0) : 0;
        const nextKey = nextKind === "p115" ? `p115:${nextPid}` : "115";
        const nextBase = nextKind === "p115" ? `/api/p115/${nextPid}` : "/api/drive";
        const nextLabel = resolveAccountLabel(nextKind, nextPid, opts.label);

        stopClearTimer();
        if (RB.key !== nextKey) {
            RB.seq++;
            if (RB.abort) { try { RB.abort.abort(); } catch (_) {} RB.abort = null; }
            RB.offset = 0;
            RB.total = 0;
            RB.items = [];
            RB.fetchedAt = 0;
            RB.selected.clear();
            RB.filter = "";
            RB.channel = "open";
            RB.canWrite = true;
            RB.cookieOnly = false;
            RB.rbPass = false;
            const fInp = $("#rbFilterInp");
            if (fInp) fInp.value = "";
            const fClr = $("#rbFilterClr");
            if (fClr) fClr.style.display = "none";
        }

        RB.active = true;
        if (window.HubLinks && typeof window.HubLinks.close === "function") {
            window.HubLinks.close();
        }
        RB.kind = nextKind;
        RB.p115Id = nextPid;
        RB.key = nextKey;
        RB.base = nextBase;
        RB.label = nextLabel;

        const shell = $("#drvShell");
        if (shell) shell.classList.add("mode-recycle");
        const ps = $("#rbPageSize");
        if (ps && syncPageSizeSelect) syncPageSizeSelect(ps, RB.limit, (n) => `每页 ${n} 条`);
        else if (ps) ps.value = String(RB.limit);

        if (window.HubDrive && typeof window.HubDrive.highlightShortcut === "function") {
            window.HubDrive.highlightShortcut();
        } else {
            const rbBtn = $("#drvRecycleShortcut");
            if (rbBtn) rbBtn.classList.add("on");
        }

        if (!opts.fromHash) {
            const h = nextKind === "p115" ? `#drive/rb/p/${nextPid}` : "#drive/rb";
            if (location.hash !== h) history.replaceState(null, "", h);
            if (H.saveLastRoute) H.saveLastRoute(h.slice(1));
        }

        renderHead();
        syncRecycleViewChrome();
        if (RB.viewState === "ok" && RB.fetchedAt > 0 && (Date.now() - RB.fetchedAt) < 60000) {
            renderBanners();
            renderTable();
            renderPager();
            return;
        }
        fetchList();
    }

    function syncRecycleViewChrome() {
        const V = window.HubViews;
        const mode = V ? V.getSpecialMode("recycle") : "list";
        const sz = V ? V.getSpecialSize() : "md";
        const gWrap = $("#rbGridWrap");
        const tblWrap = gWrap ? gWrap.parentElement : null;
        if (tblWrap) tblWrap.classList.toggle("vm-grid", mode === "grid");
        if (gWrap) gWrap.hidden = mode !== "grid";
        if (RB.active && V) {
            V.syncViewBar({ mode, size: sz, canColumns: false });
        }
    }

    function setViewMode(mode) {
        if (!window.HubViews) return;
        window.HubViews.setSpecialMode("recycle", mode);
        syncRecycleViewChrome();
        renderTable();
    }

    function setGridSize(sz) {
        if (!window.HubViews) return;
        window.HubViews.setSpecialSize(sz);
        syncRecycleViewChrome();
        if (RB.viewState === "ok") renderTable();
    }

    function isGridMode() {
        return !!(window.HubViews && window.HubViews.getSpecialMode("recycle") === "grid");
    }

    function close() {
        if (!RB.active) return;
        RB.active = false;
        RB.seq++;
        if (RB.abort) { try { RB.abort.abort(); } catch (_) {} RB.abort = null; }
        RB.loading = false;
        stopClearTimer();
        const shell = $("#drvShell");
        if (shell) shell.classList.remove("mode-recycle");
        const rbBtn = $("#drvRecycleShortcut");
        if (rbBtn) rbBtn.classList.remove("on");
        if (window.HubDrive && window.HubDrive.dual && window.HubDrive.dual.syncViewChrome) {
            window.HubDrive.dual.syncViewChrome();
        }
    }

    function visibleItems() {
        const q = String(RB.filter || "").trim().toLowerCase();
        if (!q) return RB.items;
        return RB.items.filter((it) => String(it.name || "").toLowerCase().includes(q));
    }

    function pruneSelectionToVisible() {
        const visIds = new Set(visibleItems().map((it) => String(it.id || "")));
        for (const id of Array.from(RB.selected)) {
            if (!visIds.has(id)) RB.selected.delete(id);
        }
    }

    function renderSkeleton() {
        const tb = $("#rbTbody");
        if (!tb) return;
        RB.viewState = "loading";
        syncRecycleViewChrome();
        const gWrap = $("#rbGridWrap");
        if (gWrap) gWrap.innerHTML = "";
        if (isGridMode()) {
            // 切换账号 / 翻页加载期间立刻移除旧卡片，防止对上一账号的条目误操作
            tb.innerHTML = "";
            window.HubViews.renderGridSkeleton(gWrap);
            return;
        }
        let html = "";
        for (let i = 0; i < 8; i++) {
            html += `<tr class="drv-skel">
                <td><span class="sk" style="width:16px"></span></td>
                <td><span class="sk" style="width:${46 + ((i * 19) % 38)}%"></span></td>
                <td><span class="sk" style="width:110px"></span></td>
                <td class="num"><span class="sk" style="width:60px"></span></td>
                <td><span class="sk" style="width:44px"></span></td>
                <td><span class="sk" style="width:108px"></span></td>
                <td><span class="sk" style="width:88px"></span></td>
            </tr>`;
        }
        tb.innerHTML = html;
    }

    function renderHead() {
        const cEl = $("#rbCountText");
        if (cEl) cEl.textContent = `共 ${fmtNum(RB.total)} 项`;
        const bEl = $("#rbAccBadge");
        if (bEl) bEl.textContent = RB.label;
        const tEl = $("#rbTotalText");
        if (tEl) tEl.textContent = `共 ${fmtNum(RB.total)} 项`;
        const chEl = $("#rbChanTag");
        if (chEl) {
            chEl.textContent = RB.channel === "cookie" ? "只读 Cookie 通道" : "OpenAPI 通道";
        }
        renderToolbarState();
    }

    function renderToolbarState() {
        const vis = visibleItems();
        const selCount = RB.selected.size;
        const allVisSelected = vis.length > 0 && vis.every((it) => RB.selected.has(String(it.id)));
        const someVisSelected = vis.some((it) => RB.selected.has(String(it.id)));

        const chkAll = $("#rbChkAll");
        if (chkAll) {
            chkAll.checked = allVisSelected;
            chkAll.indeterminate = !allVisSelected && someVisSelected;
            chkAll.disabled = vis.length === 0;
        }
        const selAllBtn = $("#rbSelAllBtn");
        if (selAllBtn) {
            selAllBtn.textContent = allVisSelected ? "取消全选" : "全选";
            selAllBtn.disabled = RB.loading || vis.length === 0;
        }
        const revBtn = $("#rbRevertBtn");
        if (revBtn) {
            revBtn.disabled = RB.loading || !RB.canWrite || selCount === 0;
            revBtn.innerHTML = `${ic("restore")}还原${selCount > 0 ? ` (${selCount})` : ""}`;
        }
        const delBtn = $("#rbDelBtn");
        if (delBtn) {
            delBtn.disabled = RB.loading || !RB.canWrite || selCount === 0;
            delBtn.innerHTML = `${ic("trash")}删除${selCount > 0 ? ` (${selCount})` : ""}`;
        }
        const clrBtn = $("#rbClearBtn");
        if (clrBtn) {
            clrBtn.disabled = RB.loading || !RB.canWrite || RB.total <= 0;
        }
    }

    function renderBanners() {
        const box = $("#rbBanners");
        if (!box) return;
        const parts = [];
        if (!RB.canWrite) {
            const msg = RB.kind === "115" && RB.cookieOnly
                ? "当前主账号已启用「仅 Cookie」模式，回收站仅支持浏览；如需还原、彻底删除或清空，请关闭仅 Cookie 并启用 OpenAPI 授权。"
                : "当前账号 OpenAPI 不可用，仅支持浏览；还原、彻底删除、清空需要重新验证账号以签发 OpenAPI 授权。";
            const actBtn = RB.kind === "p115"
                ? `<button class="btn btn-primary btn-xs" id="rbBannerAuthBtn" type="button">配置该 115 账号</button>`
                : `<button class="btn btn-primary btn-xs" id="rbBannerAuthBtn" type="button">打开主账号设置</button>`;
            parts.push(`<div class="rb-banner warn">
                <div class="rb-banner-l">${ic("shield")}<span>${esc(msg)}</span></div>
                ${actBtn}
            </div>`);
        }
        if (RB.rbPass) {
            parts.push(`<div class="rb-banner info">
                <div class="rb-banner-l">${ic("info")}<span>该账号设置了 115 官方回收站密码，但 115 OpenAPI 删除不校验官方密码，因此本工具启用了独立的 hub115 本地 6 位安全密码进行防误删保护。</span></div>
            </div>`);
        }
        if (RB.pin && RB.pin.needs_reset) {
            parts.push(`<div class="rb-banner warn">
                <div class="rb-banner-l">${ic("key")}<span>检测到本地加密主密钥已变更，回收站安全密码需通过 CLI 执行 <code>${esc(CLI_RESET_CMD)}</code> 重置后方可重新设置。</span></div>
                <button class="btn btn-ghost btn-xs" id="rbBannerCopyReset" type="button">${ic("copy")}复制命令</button>
            </div>`);
        }
        box.innerHTML = parts.join("");
        const authBtn = $("#rbBannerAuthBtn");
        if (authBtn) {
            authBtn.onclick = () => {
                if (RB.kind === "p115" && window.HubClouds && window.HubClouds.openP115Modal) {
                    window.HubClouds.openP115Modal(RB.p115Id);
                } else {
                    openMasterModal("work");
                }
            };
        }
        const cpReset = $("#rbBannerCopyReset");
        if (cpReset) {
            cpReset.onclick = async () => {
                const ok = await copyText(CLI_RESET_CMD);
                toast(ok ? "已复制重置命令" : "复制失败，请手动复制", ok ? "ok" : "err");
            };
        }
    }

    function iconHtmlOf(it) {
        if (window.HubDrive && typeof window.HubDrive.itemIcon === "function") {
            const fake = {
                is_dir: !!it.is_dir,
                name: it.name || "",
                ext: it.ext ? ("." + String(it.ext).replace(/^\./, "").toLowerCase()) : "",
            };
            return window.HubDrive.itemIcon(fake);
        }
        return it.is_dir
            ? `<span class="drv-ic dir">${ic("folder")}</span>`
            : `<span class="drv-ic oth">${ic("file")}</span>`;
    }

    function renderTable() {
        const tb = $("#rbTbody");
        if (!tb) return;
        if (RB.viewState === "loading") { renderSkeleton(); return; }
        if (RB.viewState === "error" && RB.lastErr) { renderError(RB.lastErr.msg, RB.lastErr.status, RB.lastErr.data); return; }
        syncRecycleViewChrome();
        const rows = visibleItems();
        const emptyMsg = RB.items.length > 0 && RB.filter
            ? "当前页没有匹配过滤条件的文件"
            : "回收站是空的";
        const V = window.HubViews;
        if (V && V.getSpecialMode("recycle") === "grid") {
            tb.innerHTML = "";
            V.renderRecycleGrid($("#rbGridWrap"), {
                rows,
                emptyMsg,
                selected: RB.selected,
                canWrite: RB.canWrite,
                size: V.getSpecialSize(),
                fmtTime: fmtYmdHm,
            });
            renderToolbarState();
            return;
        }
        if (!rows.length) {
            tb.innerHTML = `<tr><td colspan="7" class="empty" style="padding:46px 16px;color:var(--text-3)">${esc(emptyMsg)}</td></tr>`;
            renderToolbarState();
            return;
        }
        const disAttr = RB.canWrite ? "" : "disabled";
        tb.innerHTML = rows.map((it) => {
            const id = String(it.id || "");
            const checked = RB.selected.has(id);
            const cid = String(it.cid || "");
            const originLabel = it.parent_name || (cid === "0" ? "根目录" : (cid ? `目录 ${cid}` : "—"));
            const originCell = cid
                ? `<button class="rb-origin-link" type="button" data-rborigin="${esc(cid)}" title="跳转到原位置：${esc(originLabel)}">${esc(originLabel)}</button>`
                : `<span class="rb-origin-muted" title="${esc(originLabel)}">${esc(originLabel)}</span>`;
            const sizeTxt = it.is_dir ? "-" : fmtBytes(it.size);
            const typeTxt = it.is_dir ? "文件夹" : (it.ext ? String(it.ext).toLowerCase() : "文件");
            const timeTxt = fmtYmdHm(it.dtime);
            return `<tr data-rbid="${esc(id)}" class="${checked ? "sel" : ""}">
                <td class="drv-col-chk"><input type="checkbox" data-rbchk ${checked ? "checked" : ""}></td>
                <td>
                    <div class="rb-name-cell">
                        ${iconHtmlOf(it)}
                        <span class="rb-name-txt" title="${esc(it.name || "")}">${esc(it.name || "")}</span>
                    </div>
                </td>
                <td>${originCell}</td>
                <td class="num mono">${esc(sizeTxt)}</td>
                <td class="nowrap">${esc(typeTxt)}</td>
                <td class="nowrap mono">${esc(timeTxt)}</td>
                <td class="nowrap" style="text-align:right">
                    <div class="rb-row-acts">
                        <button class="rb-row-btn" type="button" data-rbact="revert" data-rbid="${esc(id)}" ${disAttr}>还原</button>
                        <button class="rb-row-btn danger" type="button" data-rbact="delete" data-rbid="${esc(id)}" ${disAttr}>彻底删除</button>
                    </div>
                </td>
            </tr>`;
        }).join("");
        renderToolbarState();
    }

    function renderPager() {
        const box = $("#rbPages");
        if (!box) return;
        const ps = $("#rbPageSize");
        if (ps && syncPageSizeSelect) syncPageSizeSelect(ps, RB.limit, (n) => `每页 ${n} 条`);
        else if (ps) ps.value = String(RB.limit);
        const curPage = Math.floor(RB.offset / RB.limit) + 1;
        const totalPages = Math.max(1, Math.ceil(RB.total / RB.limit));
        if (renderPagerBar) {
            renderPagerBar(box, curPage, totalPages, "data-rbpg", "rbGoInp", { disabled: RB.loading });
        }
    }

    function renderError(msg, status, errData) {
        const tb = $("#rbTbody");
        if (!tb) return;
        RB.viewState = "error";
        RB.lastErr = { msg, status, data: errData };
        RB.items = [];
        RB.fetchedAt = 0;
        RB.selected.clear();
        syncRecycleViewChrome();
        renderToolbarState();
        const needLogin = status === 424 || (errData && (errData.need_master_login || errData.need_login));
        let loginBtn = "";
        if (needLogin) {
            loginBtn = RB.kind === "p115"
                ? `<button class="btn btn-primary btn-sm" id="rbErrLoginBtn" type="button">重新配置该 115 账号</button>`
                : `<button class="btn btn-primary btn-sm" id="rbErrLoginBtn" type="button">重新登录 115 主账号</button>`;
        }
        const html = `
            <div style="margin-bottom:10px;color:var(--danger)">${esc(msg || "加载回收站失败")}</div>
            <div style="display:flex;gap:8px;justify-content:center;flex-wrap:wrap">
                ${loginBtn}
                <button class="btn btn-ghost btn-sm" id="rbErrRetryBtn" type="button">重试</button>
            </div>`;
        // 只写入当前可见的容器，另一个清空，避免重复 ID 与残留卡片
        const grid = isGridMode();
        const gWrap = $("#rbGridWrap");
        if (gWrap) gWrap.innerHTML = grid ? `<div class="vg-empty">${html}</div>` : "";
        tb.innerHTML = grid ? "" : `<tr><td colspan="7" class="empty" style="padding:40px 16px">${html}</td></tr>`;
        const lb = $("#rbErrLoginBtn");
        if (lb) {
            lb.onclick = () => {
                if (RB.kind === "p115" && window.HubClouds && window.HubClouds.openP115Modal) {
                    window.HubClouds.openP115Modal(RB.p115Id);
                } else {
                    openMasterModal("work");
                }
            };
        }
        const rb = $("#rbErrRetryBtn");
        if (rb) rb.onclick = () => fetchList();
    }

    async function fetchList(opts) {
        opts = opts || {};
        if (!RB.active) return;
        const seq = ++RB.seq;
        const snapKey = RB.key;
        const snapBase = RB.base;
        if (RB.abort) { try { RB.abort.abort(); } catch (_) {} }
        const ctrl = new AbortController();
        RB.abort = ctrl;
        RB.loading = true;
        renderToolbarState();
        if (!opts.silent) renderSkeleton();

        try {
            const url = `${snapBase}/recycle/list?offset=${encodeURIComponent(RB.offset)}&limit=${encodeURIComponent(RB.limit)}`;
            const data = await api(url, { signal: ctrl.signal });
            if (!RB.active || seq !== RB.seq || RB.key !== snapKey) return;

            const items = Array.isArray(data.items) ? data.items : [];
            const total = Math.max(0, Number(data.total || 0));

            // 删空当前页后自动退回有效尾页
            if (items.length === 0 && RB.offset > 0 && total > 0) {
                const newOff = Math.max(0, Math.floor((total - 1) / RB.limit) * RB.limit);
                if (newOff !== RB.offset) {
                    RB.offset = newOff;
                    RB.loading = false;
                    return fetchList(opts);
                }
            }

            RB.items = items;
            RB.total = total;
            RB.fetchedAt = Date.now();
            RB.channel = String(data.channel || "open");
            RB.canWrite = data.can_write !== false;
            RB.cookieOnly = !!data.cookie_only;
            RB.rbPass = !!data.rb_pass;
            if (data.pin) RB.pin = data.pin;

            const curIds = new Set(items.map((x) => String(x.id || "")));
            for (const sid of Array.from(RB.selected)) {
                if (!curIds.has(sid)) RB.selected.delete(sid);
            }

            RB.loading = false;
            RB.viewState = "ok";
            renderHead();
            renderBanners();
            renderTable();
            renderPager();
        } catch (err) {
            if (err && err.name === "AbortError") return;
            if (!RB.active || seq !== RB.seq || RB.key !== snapKey) return;
            RB.loading = false;
            renderHead();
            renderError(err ? err.message : "加载失败", err ? err.status : 0, err ? err.data : null);
        }
    }

    async function refresh() {
        stopClearTimer();
        return fetchList();
    }

    // ============================================================ 6 格安全密码弹窗
    function stopPinLockTimer() {
        if (PM.lockTimer) {
            clearInterval(PM.lockTimer);
            PM.lockTimer = null;
        }
        PM.lockRemain = 0;
    }

    function clearPinInputs() {
        $$("#rbPinRows .rb-pin-cell").forEach((inp) => { inp.value = ""; });
    }

    function setPinError(msg) {
        const el = $("#rbPinErr");
        if (!el) return;
        if (!msg) {
            el.style.display = "none";
            el.textContent = "";
        } else {
            el.style.display = "";
            el.textContent = msg;
        }
    }

    function setPinDisabled(disabled, lockCancel) {
        $$("#rbPinRows .rb-pin-cell").forEach((inp) => { inp.disabled = !!disabled; });
        const sb = $("#rbPinSubmitBtn");
        if (sb) sb.disabled = !!disabled;
        const cb = $("#rbPinCancelBtn");
        if (cb) cb.disabled = !!lockCancel;
        const xb = $("#rbPinCloseBtn");
        if (xb) xb.disabled = !!lockCancel;
    }

    function shakePinRows() {
        $$("#rbPinRows .rb-pin-row").forEach((row) => {
            row.classList.remove("shake");
            void row.offsetWidth;
            row.classList.add("shake");
        });
    }

    function readPinRow(rowIdx) {
        const row = $(`#rbPinRows .rb-pin-row[data-row="${rowIdx}"]`);
        if (!row) return "";
        return $$(".rb-pin-cell", row).map((inp) => inp.value || "").join("");
    }

    function focusPinCell(rowIdx, cellIdx) {
        const el = $(`#rbPinRows .rb-pin-row[data-row="${rowIdx}"] .rb-pin-cell[data-ci="${cellIdx}"]`);
        if (el && !el.disabled) {
            el.focus();
            el.select();
        }
    }

    function startPinLockCountdown(retrySec) {
        stopPinLockTimer();
        PM.lockRemain = Math.max(1, Math.ceil(Number(retrySec || 0)));
        setPinDisabled(true);
        const tick = () => {
            if (!PM.open) { stopPinLockTimer(); return; }
            if (PM.lockRemain <= 0) {
                stopPinLockTimer();
                setPinDisabled(false);
                setPinError("");
                focusPinCell(0, 0);
                return;
            }
            setPinError(`安全密码输错次数过多，已暂时锁定，请等待 ${fmtMmSs(PM.lockRemain)} 后重试（或在终端执行解锁/重置命令）`);
            PM.lockRemain--;
        };
        tick();
        PM.lockTimer = setInterval(tick, 1000);
    }

    function buildPinRowsHtml(rowsSpec) {
        return rowsSpec.map((spec, rIdx) => {
            let cells = "";
            for (let i = 0; i < 6; i++) {
                cells += `<input class="rb-pin-cell" type="password" inputmode="numeric" pattern="[0-9]*" maxlength="1" autocomplete="off" data-ci="${i}" aria-label="${esc(spec.label)} 第 ${i + 1} 位">`;
            }
            return `<div class="rb-pin-group">
                <label class="rb-pin-lbl">${esc(spec.label)}</label>
                <div class="rb-pin-row" data-row="${rIdx}">${cells}</div>
            </div>`;
        }).join("");
    }

    function bindPinCellEvents() {
        const rowsBox = $("#rbPinRows");
        if (!rowsBox) return;
        const rows = $$(".rb-pin-row", rowsBox);

        rows.forEach((row, rIdx) => {
            const cells = $$(".rb-pin-cell", row);
            cells.forEach((cell, cIdx) => {
                cell.addEventListener("input", () => {
                    const digits = String(cell.value || "").replace(/\D/g, "");
                    if (!digits) {
                        cell.value = "";
                        return;
                    }
                    if (digits.length > 1) {
                        // 兼容某些移动端自动填充多位数字
                        const take = digits.slice(0, 6);
                        for (let i = 0; i < 6; i++) cells[i].value = take[i] || "";
                        const nextEmpty = cells.findIndex((c) => !c.value);
                        if (nextEmpty >= 0) focusPinCell(rIdx, nextEmpty);
                        else if (PM.mode === "verify") triggerPinSubmit();
                        else if (rIdx + 1 < rows.length) focusPinCell(rIdx + 1, 0);
                        return;
                    }
                    cell.value = digits[0];
                    setPinError("");
                    if (cIdx < 5) {
                        focusPinCell(rIdx, cIdx + 1);
                    } else if (PM.mode === "verify") {
                        if (readPinRow(0).length === 6) triggerPinSubmit();
                    } else if (rIdx + 1 < rows.length) {
                        focusPinCell(rIdx + 1, 0);
                    }
                });

                cell.addEventListener("keydown", (ev) => {
                    if (ev.key === "Backspace") {
                        if (cell.value) {
                            cell.value = "";
                            ev.preventDefault();
                        } else if (cIdx > 0) {
                            ev.preventDefault();
                            cells[cIdx - 1].value = "";
                            focusPinCell(rIdx, cIdx - 1);
                        } else if (rIdx > 0) {
                            ev.preventDefault();
                            const prevCells = $$(".rb-pin-cell", rows[rIdx - 1]);
                            if (prevCells[5]) {
                                prevCells[5].value = "";
                                focusPinCell(rIdx - 1, 5);
                            }
                        }
                        return;
                    }
                    if (ev.key === "ArrowLeft") {
                        ev.preventDefault();
                        if (cIdx > 0) focusPinCell(rIdx, cIdx - 1);
                        return;
                    }
                    if (ev.key === "ArrowRight") {
                        ev.preventDefault();
                        if (cIdx < 5) focusPinCell(rIdx, cIdx + 1);
                        return;
                    }
                    if (ev.key === "Enter") {
                        ev.preventDefault();
                        triggerPinSubmit();
                    }
                });

                cell.addEventListener("paste", (ev) => {
                    const txt = (ev.clipboardData || window.clipboardData)?.getData("text") || "";
                    const digits = txt.replace(/\D/g, "").slice(0, 6);
                    if (!digits) return;
                    ev.preventDefault();
                    for (let i = 0; i < 6; i++) {
                        cells[i].value = digits[i] || "";
                    }
                    setPinError("");
                    if (digits.length === 6) {
                        if (PM.mode === "verify") triggerPinSubmit();
                        else if (rIdx + 1 < rows.length) focusPinCell(rIdx + 1, 0);
                        else focusPinCell(rIdx, 5);
                    } else {
                        focusPinCell(rIdx, Math.min(5, digits.length));
                    }
                });
            });
        });
    }

    function closePinModal(result) {
        stopPinLockTimer();
        clearPinInputs();
        PM.open = false;
        PM.submitting = false;
        PM.onSubmit = null;
        setPinDisabled(false, false);
        const m = $("#rbPinModal");
        if (m) m.classList.remove("show");
        const fn = PM.resolve;
        PM.resolve = null;
        if (typeof fn === "function") fn(result);
    }

    function cancelPinModal() {
        if (!PM.open || PM.submitting) return;
        closePinModal(null);
    }

    async function triggerPinSubmit() {
        if (!PM.open || PM.submitting || PM.lockRemain > 0) return;
        if (PM.mode === "reset_only") return;

        let values = null;
        if (PM.mode === "verify") {
            const p = readPinRow(0);
            if (!/^\d{6}$/.test(p)) {
                setPinError("请输入完整的 6 位数字安全密码");
                return;
            }
            values = { pin: p };
        } else if (PM.mode === "setup") {
            const p1 = readPinRow(0);
            const p2 = readPinRow(1);
            if (!/^\d{6}$/.test(p1) || !/^\d{6}$/.test(p2)) {
                setPinError("请在两行均输入完整的 6 位数字安全密码");
                return;
            }
            if (p1 !== p2) {
                setPinError("两次输入的 6 位安全密码不一致");
                shakePinRows();
                return;
            }
            values = { pin: p1, pin2: p2 };
        } else if (PM.mode === "change") {
            const oldP = readPinRow(0);
            const p1 = readPinRow(1);
            const p2 = readPinRow(2);
            if (!/^\d{6}$/.test(oldP) || !/^\d{6}$/.test(p1) || !/^\d{6}$/.test(p2)) {
                setPinError("请完整输入当前密码、新密码及确认密码（均为 6 位数字）");
                return;
            }
            if (p1 !== p2) {
                setPinError("两次输入的新 6 位安全密码不一致");
                shakePinRows();
                return;
            }
            values = { old_pin: oldP, pin: p1, pin2: p2 };
        }

        // 提交前立即清空 DOM 中的密码值，并锁定取消/关闭按钮防请求在途造成状态错乱
        const sess = PM.session;
        clearPinInputs();
        PM.submitting = true;
        setPinDisabled(true, true);
        setPinError("");

        try {
            const res = await PM.onSubmit(values);
            if (!PM.open || PM.session !== sess) return;
            closePinModal({ ok: true, data: res });
        } catch (err) {
            if (!PM.open || PM.session !== sess) return;
            PM.submitting = false;
            const code = (err && err.code) || "";
            const edata = (err && err.data) || {};

            if (code === "PIN_LOCKED") {
                setPinDisabled(true, false);
                startPinLockCountdown(edata.retry_after || 60);
                $("#rbPinCliBox").style.display = "";
                return;
            }
            if (code === "PIN_RESET_REQUIRED" || code === "PIN_STATE_CORRUPT") {
                setPinDisabled(true, false);
                setPinError(err.message || "安全密码状态异常，请先通过 CLI 重置安全密码");
                $("#rbPinCliBox").style.display = "";
                return;
            }
            if (code === "PIN_NOT_SET" || (err && err.status === 428)) {
                closePinModal({ ok: false, needSetup: true });
                return;
            }
            // 非密码本身的错误（如 115 风控冷却、OpenAPI 不可用、登录失效、超时或服务端异常）直接关闭弹窗并 toast；
            // 非幂等写操作失败后远端状态可能不确定，无条件刷新当前回收站列表
            const isPinErr = code.startsWith("PIN_");
            if (!isPinErr && PM.mode === "verify") {
                closePinModal({ ok: false, error: err });
                toast((err && err.message) || "操作失败", "err");
                if (RB.active) fetchList();
                return;
            }

            setPinDisabled(false, false);
            if (code === "PIN_INVALID") {
                const rem = edata.remaining_attempts;
                setPinError(rem !== undefined ? `安全密码错误，还剩 ${rem} 次尝试机会` : (err.message || "安全密码错误"));
            } else {
                setPinError((err && err.message) || "操作失败");
            }
            shakePinRows();
            focusPinCell(0, 0);
        }
    }

    function openPinModal(opts) {
        opts = opts || {};
        if (PM.open) cancelPinModal();

        return new Promise((resolve) => {
            PM.session++;
            PM.open = true;
            PM.mode = opts.mode || "verify";
            PM.submitting = false;
            PM.resolve = resolve;
            PM.onSubmit = opts.onSubmit || (async () => ({}));
            stopPinLockTimer();

            $("#rbPinTitle").textContent = opts.title || "安全验证";
            const subEl = $("#rbPinSub");
            if (subEl) {
                subEl.innerHTML = opts.subtitleHtml || "";
                subEl.style.display = opts.subtitleHtml ? "" : "none";
            }

            const rowsBox = $("#rbPinRows");
            const subBtn = $("#rbPinSubmitBtn");
            const forgotWrap = $("#rbPinForgotWrap");
            const cliBox = $("#rbPinCliBox");

            setPinError("");
            cliBox.style.display = "none";

            if (PM.mode === "reset_only") {
                rowsBox.innerHTML = "";
                subBtn.style.display = "none";
                forgotWrap.style.display = "";
                cliBox.style.display = "";
                setPinError("检测到本地加密主密钥变更，请先在终端执行下方重置命令，再重新设置 6 位本地安全密码。");
            } else if (PM.mode === "setup") {
                rowsBox.innerHTML = buildPinRowsHtml([
                    { label: "设置 6 位数字安全密码（禁止 000000 / 123456 等简单弱密码）" },
                    { label: "再次输入以确认" },
                ]);
                subBtn.style.display = "";
                subBtn.textContent = "保存安全密码";
                forgotWrap.style.display = "none";
                bindPinCellEvents();
            } else if (PM.mode === "change") {
                rowsBox.innerHTML = buildPinRowsHtml([
                    { label: "当前 6 位安全密码" },
                    { label: "新 6 位数字安全密码" },
                    { label: "确认新安全密码" },
                ]);
                subBtn.style.display = "";
                subBtn.textContent = "确认修改";
                forgotWrap.style.display = "";
                bindPinCellEvents();
            } else {
                rowsBox.innerHTML = buildPinRowsHtml([
                    { label: "请输入 6 位数字安全密码" },
                ]);
                subBtn.style.display = "";
                subBtn.textContent = opts.okText || "验证并执行";
                forgotWrap.style.display = "";
                bindPinCellEvents();
            }

            setPinDisabled(false);
            $("#rbPinModal").classList.add("show");

            if (opts.pinStatus && opts.pinStatus.locked && opts.pinStatus.retry_after > 0 && (PM.mode === "verify" || PM.mode === "change")) {
                startPinLockCountdown(opts.pinStatus.retry_after);
                cliBox.style.display = "";
            } else if (PM.mode !== "reset_only") {
                setTimeout(() => focusPinCell(0, 0), 40);
            }
        });
    }

    async function fetchPinStatus() {
        const res = await api("/api/recycle-pin/status");
        RB.pin = res.pin || null;
        return RB.pin;
    }

    async function openPinSettings() {
        let st = null;
        try {
            st = await fetchPinStatus();
        } catch (err) {
            toast(err.message || "读取安全密码状态失败", "err");
            return;
        }
        if (st && st.needs_reset) {
            await openPinModal({
                mode: "reset_only",
                title: "安全密码需要重置",
                subtitleHtml: "由于本地加密主密钥变更，原有哈希已无法校验，请先重置后再重新设置。",
            });
            return;
        }
        if (!st || !st.set) {
            const res = await openPinModal({
                mode: "setup",
                title: "设置回收站安全密码",
                subtitleHtml: "设置后，每次在本工具执行彻底删除或清空 115 回收站前均需输入该 6 位密码确认。",
                onSubmit: async ({ pin, pin2 }) => {
                    const r = await api("/api/recycle-pin/setup", { body: { pin, pin2 } });
                    if (r.pin) RB.pin = r.pin;
                    return r;
                },
            });
            if (res && res.ok) {
                toast("已设置 hub115 回收站本地安全密码", "ok");
                renderBanners();
                loadSettingsCard();
            }
            return;
        }
        const res = await openPinModal({
            mode: "change",
            title: "修改回收站安全密码",
            subtitleHtml: "修改 hub115 本地 6 位回收站安全密码（仅影响本工具二次验证）。",
            pinStatus: st,
            onSubmit: async ({ old_pin, pin, pin2 }) => {
                const r = await api("/api/recycle-pin/change", { body: { old_pin, pin, pin2 } });
                if (r.pin) RB.pin = r.pin;
                return r;
            },
        });
        if (res && res.ok) {
            toast("已修改 hub115 回收站本地安全密码", "ok");
            renderBanners();
            loadSettingsCard();
        }
    }

    /**
     * 执行需要安全密码的破坏性操作前：
     *   - 若未设置密码，先引导 setup（无需管理员密码）；
     *   - setup 完成后，始终再弹出 verify 让用户重新输入一次执行本次操作（强化记忆且仅保留单一验证路径）。
     */
    async function runWithPinVerify(opts) {
        let st = null;
        try {
            st = await fetchPinStatus();
        } catch (err) {
            toast(err.message || "无法获取安全密码状态", "err");
            return null;
        }
        if (st && st.needs_reset) {
            await openPinModal({
                mode: "reset_only",
                title: "安全密码需要重置",
                subtitleHtml: "本地加密主密钥已变更，请先通过 CLI 重置后再继续操作。",
            });
            return null;
        }
        if (!st || !st.set) {
            const setupRes = await openPinModal({
                mode: "setup",
                title: "首次设置回收站安全密码",
                subtitleHtml: "尚未设置 hub115 本地 6 位回收站安全密码，请先设置，随后再输入一次以确认本次操作。",
                onSubmit: async ({ pin, pin2 }) => {
                    const r = await api("/api/recycle-pin/setup", { body: { pin, pin2 } });
                    if (r.pin) RB.pin = r.pin;
                    return r;
                },
            });
            if (!setupRes || !setupRes.ok) return null;
            toast("已设置本地安全密码，请再输入一次以确认本次操作", "ok");
            renderBanners();
            loadSettingsCard();
            st = RB.pin;
        }

        const vRes = await openPinModal({
            mode: "verify",
            title: opts.title,
            subtitleHtml: opts.subtitleHtml,
            okText: opts.okText || "确认执行",
            pinStatus: st,
            onSubmit: async ({ pin }) => opts.execute(pin),
        });
        if (vRes && vRes.needSetup) {
            // 极端并发：弹窗打开期间密码在 CLI 被重置，平滑回到 setup -> verify 流程
            return runWithPinVerify(opts);
        }
        if (vRes && vRes.ok) return vRes.data;
        return null;
    }

    // ============================================================ 回收站业务动作
    async function doRevert(tids) {
        if (!RB.canWrite) { toast("当前账号 OpenAPI 不可用，无法执行还原", "err"); return; }
        const list = Array.from(new Set((tids || []).map((x) => String(x || "")).filter(Boolean)));
        if (!list.length) return;
        const snapBase = RB.base;
        const snapKey = RB.key;
        const snapLabel = RB.label;

        const hint = RB.kind === "115"
            ? '<br><span class="hint">注：若还原至 Emby 映射目录，本地 STRM 将由生活事件增量或下次全量同步自动补齐。</span>'
            : "";
        const ok = await confirmDlg(
            "还原文件",
            `将 <b>${esc(snapLabel)}</b> 回收站中选中的 <b>${list.length}</b> 项还原到原位置？${hint}`,
            { ok: "还原" }
        );
        if (!ok) return;

        try {
            const res = await api(`${snapBase}/recycle/revert`, { body: { tids: list } });
            const rev = Number(res.reverted || 0);
            const fail = Array.isArray(res.failed) ? res.failed.length : Number(res.failed || 0);
            if (fail > 0) {
                toast(`已还原 ${rev} 项，失败 ${fail} 项（若原目录也在回收站里，请先还原上级目录）`, "err");
            } else {
                toast(`已成功还原 ${rev} 项到原位置`, "ok");
            }
            const parents = Array.isArray(res.parents) && res.parents.length ? res.parents : ["0"];
            if (window.HubDrive && typeof window.HubDrive.invalidate === "function") {
                window.HubDrive.invalidate(parents, snapKey);
            }
            if (RB.active && RB.key === snapKey) {
                list.forEach((id) => RB.selected.delete(id));
                fetchList();
            }
        } catch (err) {
            toast(err.message || "还原失败", "err");
        }
    }

    async function doDelete(tids) {
        if (!RB.canWrite) { toast("当前账号 OpenAPI 不可用，无法执行彻底删除", "err"); return; }
        const list = Array.from(new Set((tids || []).map((x) => String(x || "")).filter(Boolean)));
        if (!list.length) return;
        const snapBase = RB.base;
        const snapKey = RB.key;
        const snapLabel = RB.label;

        const step1 = await confirmDlg(
            "彻底删除",
            `确认彻底删除 <b>${esc(snapLabel)}</b> 回收站中选中的 <b>${list.length}</b> 项？<br><span style="color:var(--danger)">删除后文件将永久消失且不可恢复。</span>`,
            { ok: "继续", danger: true }
        );
        if (!step1) return;

        const res = await runWithPinVerify({
            title: "彻底删除 · 安全验证",
            subtitleHtml: `即将从 <b>${esc(snapLabel)}</b> 永久删除 <b>${list.length}</b> 项（不可恢复）：`,
            okText: "确认彻底删除",
            execute: (pin) => api(`${snapBase}/recycle/delete`, { body: { tids: list, pin } }),
        });
        if (!res) return;

        const done = Number(res.deleted || 0);
        const fail = Array.isArray(res.failed) ? res.failed.length : Number(res.failed || 0);
        if (fail > 0) {
            toast(`已彻底删除 ${done} 项，失败 ${fail} 项：${res.error || ""}`, "err");
        } else {
            toast(`已彻底删除 ${done} 项`, "ok");
        }
        if (RB.active && RB.key === snapKey) {
            list.forEach((id) => RB.selected.delete(id));
            fetchList();
        }
    }

    async function doClearAll() {
        if (!RB.canWrite) { toast("当前账号 OpenAPI 不可用，无法清空回收站", "err"); return; }
        const snapBase = RB.base;
        const snapKey = RB.key;
        const snapLabel = RB.label;
        const snapTotal = RB.total;

        const step1 = await confirmDlg(
            "清空回收站",
            `确认要清空 <b>${esc(snapLabel)}</b> 回收站所有的文件（约 <b>${fmtNum(snapTotal)}</b> 项）吗？<br><span style="color:var(--danger)">文件将被彻底删除且不可恢复。</span>`,
            { ok: "继续", danger: true }
        );
        if (!step1) return;

        const res = await runWithPinVerify({
            title: "清空回收站 · 安全验证",
            subtitleHtml: `即将永久清空 <b>${esc(snapLabel)}</b> 的全部回收站文件（约 <b>${fmtNum(snapTotal)}</b> 项，不可恢复）：`,
            okText: "确认清空回收站",
            execute: (pin) => api(`${snapBase}/recycle/clear`, { body: { pin, confirm: "CLEAR_ALL" } }),
        });
        if (!res) return;

        toast(res.message || "已提交清空回收站请求，115 云端可能需要几秒到几分钟完成处理", "ok");
        if (RB.active && RB.key === snapKey) {
            RB.selected.clear();
            RB.offset = 0;
            fetchList();
            stopClearTimer();
            RB.clearRefreshTimer = setTimeout(() => {
                RB.clearRefreshTimer = null;
                if (RB.active && RB.key === snapKey) fetchList({ silent: true });
            }, 3000);
        }
    }

    // ============================================================ 系统设置：卡片 6
    async function loadSettingsCard() {
        const body = $("#setRbPinBody");
        const badge = $("#setRbPinBadge");
        if (!body || !badge) return;
        try {
            const st = await fetchPinStatus();
            let bCls = "b-gray";
            let bTxt = "未设置";
            if (st && st.needs_reset) {
                bCls = "b-amber";
                bTxt = "需 CLI 重置";
            } else if (st && st.locked) {
                bCls = "b-red";
                bTxt = `已锁定 (${fmtMmSs(st.retry_after)})`;
            } else if (st && st.set) {
                bCls = "b-green";
                bTxt = "已启用";
            }
            badge.className = `badge ${bCls}`;
            badge.textContent = bTxt;

            const btnLabel = (st && st.needs_reset)
                ? "查看 CLI 重置说明"
                : ((st && st.set) ? "修改 6 位安全密码" : "设置 6 位安全密码");
            const btnCls = (st && st.set && !st.needs_reset) ? "btn-ghost" : "btn-primary";
            const updTxt = (st && st.updated_at) ? `最近更新：${fmtYmdHm(st.updated_at)}` : "尚未设置";

            body.innerHTML = `
                <div class="rb-pin-note" style="margin-bottom:4px">
                    ${ic("shield")}
                    <span><b>此为 hub115 本地 6 位安全验证密码（与 115 官方回收站密码无关）</b>，用于调用 115 OpenAPI 彻底删除/清空回收站前的二次防误删保护，支持全部已接入 115 账号共用。</span>
                </div>
                <div class="rb-set-row">
                    <span class="hint">${esc(updTxt)}${st && st.set && !st.locked && !st.needs_reset ? ` · 剩余可尝试 ${st.remaining_attempts} 次` : ""}</span>
                    <div class="rb-set-actions">
                        <button class="btn ${btnCls} btn-sm" id="setRbPinActBtn" type="button">${ic("key")}${esc(btnLabel)}</button>
                    </div>
                </div>
                <div class="rb-pin-cli-box" style="margin-top:2px">
                    <div class="rb-pin-cli-t">忘记密码或主密钥变更时，在服务器终端离线重置（不影响 115 官方密码）：</div>
                    <div class="rb-pin-cli-cmd">
                        <code>${esc(CLI_RESET_CMD)}</code>
                        <button class="btn btn-ghost btn-xs" id="setRbPinCopyBtn" type="button">${ic("copy")}复制</button>
                    </div>
                    <div class="hint" style="margin-top:4px">输错锁定解除：<code>${esc(CLI_UNLOCK_CMD)}</code></div>
                </div>`;

            const actBtn = $("#setRbPinActBtn");
            if (actBtn) actBtn.onclick = () => openPinSettings();
            const cpBtn = $("#setRbPinCopyBtn");
            if (cpBtn) {
                cpBtn.onclick = async () => {
                    const ok = await copyText(CLI_RESET_CMD);
                    toast(ok ? "已复制 CLI 重置命令" : "复制失败，请手动复制", ok ? "ok" : "err");
                };
            }
        } catch (err) {
            badge.className = "badge b-red";
            badge.textContent = "读取失败";
            body.innerHTML = `<div class="hint" style="color:var(--danger)">${esc(err.message || "无法读取状态")}</div>`;
        }
    }

    // ============================================================ 事件绑定
    function bindRecycle() {
        const selAllBtn = $("#rbSelAllBtn");
        if (selAllBtn) {
            selAllBtn.onclick = () => {
                const vis = visibleItems();
                if (!vis.length) return;
                const allSel = vis.every((it) => RB.selected.has(String(it.id)));
                vis.forEach((it) => {
                    const id = String(it.id);
                    if (allSel) RB.selected.delete(id);
                    else RB.selected.add(id);
                });
                renderTable();
            };
        }
        const chkAll = $("#rbChkAll");
        if (chkAll) {
            chkAll.addEventListener("change", (ev) => {
                const on = !!ev.target.checked;
                visibleItems().forEach((it) => {
                    const id = String(it.id);
                    if (on) RB.selected.add(id);
                    else RB.selected.delete(id);
                });
                renderTable();
            });
        }
        const revBtn = $("#rbRevertBtn");
        if (revBtn) revBtn.onclick = () => { pruneSelectionToVisible(); doRevert(Array.from(RB.selected)); };
        const delBtn = $("#rbDelBtn");
        if (delBtn) delBtn.onclick = () => { pruneSelectionToVisible(); doDelete(Array.from(RB.selected)); };
        const clrBtn = $("#rbClearBtn");
        if (clrBtn) clrBtn.onclick = () => doClearAll();
        const refBtn = $("#rbRefreshBtn");
        if (refBtn) refBtn.onclick = () => refresh();
        const pinSetBtn = $("#rbPinSetBtn");
        if (pinSetBtn) pinSetBtn.onclick = () => openPinSettings();

        const fInp = $("#rbFilterInp");
        const fClr = $("#rbFilterClr");
        if (fInp) {
            fInp.addEventListener("input", () => {
                RB.filter = fInp.value || "";
                if (fClr) fClr.style.display = RB.filter ? "" : "none";
                pruneSelectionToVisible();
                renderTable();
            });
        }
        if (fClr) {
            fClr.onclick = () => {
                RB.filter = "";
                if (fInp) fInp.value = "";
                fClr.style.display = "none";
                pruneSelectionToVisible();
                renderTable();
            };
        }

        const tbody = $("#rbTbody");
        if (tbody) {
            tbody.addEventListener("click", (ev) => {
                const originBtn = ev.target.closest("button[data-rborigin]");
                if (originBtn) {
                    const cid = String(originBtn.dataset.rborigin || "0");
                    if (window.HubDrive && typeof window.HubDrive.openLocation === "function") {
                        window.HubDrive.openLocation({ kind: RB.kind, p115Id: RB.p115Id, cid });
                    }
                    return;
                }
                const actBtn = ev.target.closest("button[data-rbact]");
                if (actBtn && !actBtn.disabled) {
                    const id = String(actBtn.dataset.rbid || "");
                    if (!id) return;
                    if (actBtn.dataset.rbact === "revert") doRevert([id]);
                    else if (actBtn.dataset.rbact === "delete") doDelete([id]);
                    return;
                }
                const chk = ev.target.closest("input[data-rbchk]");
                if (chk) {
                    const tr = chk.closest("tr[data-rbid]");
                    if (!tr) return;
                    const id = String(tr.dataset.rbid || "");
                    if (chk.checked) RB.selected.add(id);
                    else RB.selected.delete(id);
                    tr.classList.toggle("sel", chk.checked);
                    renderToolbarState();
                }
            });
        }

        const rbGrid = $("#rbGridWrap");
        if (rbGrid) {
            rbGrid.addEventListener("click", (ev) => {
                const originBtn = ev.target.closest("button[data-rborigin]");
                if (originBtn) {
                    const cid = String(originBtn.dataset.rborigin || "0");
                    if (window.HubDrive && typeof window.HubDrive.openLocation === "function") {
                        window.HubDrive.openLocation({ kind: RB.kind, p115Id: RB.p115Id, cid });
                    }
                    return;
                }
                const actBtn = ev.target.closest("button[data-rbact]");
                if (actBtn && !actBtn.disabled) {
                    const id = String(actBtn.dataset.rbid || "");
                    if (!id) return;
                    if (actBtn.dataset.rbact === "revert") doRevert([id]);
                    else if (actBtn.dataset.rbact === "delete") doDelete([id]);
                    return;
                }
                const chk = ev.target.closest("input[data-rbchk]");
                if (chk) {
                    const card = chk.closest(".vg-card[data-rbid]");
                    if (!card) return;
                    const id = String(card.dataset.rbid || "");
                    if (chk.checked) RB.selected.add(id);
                    else RB.selected.delete(id);
                    card.classList.toggle("sel", chk.checked);
                    renderToolbarState();
                    return;
                }
                if (ev.target.closest(".vg-chk-wrap")) return;
                const card = ev.target.closest(".vg-card[data-rbid]");
                if (card) {
                    const id = String(card.dataset.rbid || "");
                    const on = !RB.selected.has(id);
                    if (on) RB.selected.add(id);
                    else RB.selected.delete(id);
                    card.classList.toggle("sel", on);
                    const c = card.querySelector("input[data-rbchk]");
                    if (c) c.checked = on;
                    renderToolbarState();
                }
            });
            if (window.HubViews) window.HubViews.bindWheelZoom(rbGrid, { getSize: window.HubViews.getSpecialSize, setSize: setGridSize });
        }

        const pagesEl = $("#rbPages");
        if (pagesEl) {
            pagesEl.addEventListener("click", (ev) => {
                const b = ev.target.closest("button[data-rbpg]");
                if (!b || b.disabled) return;
                const p = Math.max(1, Number(b.dataset.rbpg || 1));
                const nextOff = (p - 1) * RB.limit;
                if (nextOff !== RB.offset) {
                    RB.offset = nextOff;
                    RB.selected.clear();
                    fetchList();
                }
            });
            pagesEl.addEventListener("keydown", (ev) => {
                if (ev.key !== "Enter" || !ev.target || ev.target.id !== "rbGoInp") return;
                const totalP = Math.max(1, Math.ceil(RB.total / RB.limit));
                const p = parseGoPage ? parseGoPage(ev.target.value, totalP) : 0;
                if (!p) return;
                const nextOff = (p - 1) * RB.limit;
                if (nextOff !== RB.offset) {
                    RB.offset = nextOff;
                    RB.selected.clear();
                    fetchList();
                }
            });
        }

        const ps = $("#rbPageSize");
        if (ps) {
            if (syncPageSizeSelect) syncPageSizeSelect(ps, RB.limit, (n) => `每页 ${n} 条`);
            else ps.value = String(RB.limit);
            ps.addEventListener("change", async (ev) => {
                const raw = ev.target.value;
                let lim;
                if (raw === "custom") {
                    lim = await promptPageSize({ title: "回收站每页条数", current: RB.limit, min: 1, max: 200, unit: "条" });
                    if (!lim) {
                        if (syncPageSizeSelect) syncPageSizeSelect(ps, RB.limit, (n) => `每页 ${n} 条`);
                        return;
                    }
                } else {
                    lim = Math.floor(Number(raw || 50));
                }
                RB.limit = (Number.isFinite(lim) && lim >= 1 && lim <= 200) ? lim : 50;
                if (syncPageSizeSelect) syncPageSizeSelect(ps, RB.limit, (n) => `每页 ${n} 条`);
                localStorage.setItem(RB_LIMIT_KEY, String(RB.limit));
                RB.offset = 0;
                RB.selected.clear();
                fetchList();
            });
        }

        // 6 格安全密码弹窗事件
        const closeBtn = $("#rbPinCloseBtn");
        if (closeBtn) closeBtn.onclick = () => cancelPinModal();
        const cancelBtn = $("#rbPinCancelBtn");
        if (cancelBtn) cancelBtn.onclick = () => cancelPinModal();
        const submitBtn = $("#rbPinSubmitBtn");
        if (submitBtn) submitBtn.onclick = () => triggerPinSubmit();
        const forgotBtn = $("#rbPinForgotBtn");
        if (forgotBtn) {
            forgotBtn.onclick = () => {
                const box = $("#rbPinCliBox");
                if (box) box.style.display = box.style.display === "none" ? "" : "none";
            };
        }
        const cliCopy = $("#rbPinCliCopy");
        if (cliCopy) {
            cliCopy.onclick = async () => {
                const ok = await copyText(CLI_RESET_CMD);
                toast(ok ? "已复制重置命令" : "复制失败，请手动复制", ok ? "ok" : "err");
            };
        }
    }

    bindRecycle();
    window.HubRecycle = {
        open,
        close,
        refresh,
        isActive,
        setViewMode,
        setGridSize,
        openPinSettings,
        loadSettingsCard,
        cancelPinModal,
    };
})();
