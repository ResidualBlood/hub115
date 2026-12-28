/* hub115 115 云下载 & 链接分享（主账号与全部已添加 115 账号同构，原生嵌入云盘左侧「回收站」下方） */
(function () {
    "use strict";
    const H = window.Hub;
    if (!H) return;
    const { $, $$, esc, ic, api, toast, confirmDlg, copyText, fmtBytes, fmtNum, fmtYmdHm, syncPageSizeSelect, promptPageSize, renderPager, parseGoPage } = H;

    const REFRESH_MS = 60000;
    const MAX_RECENT = 4;
    const OFF_BATCH_SIZE = 50;
    const OFF_PSIZE_KEY = "hub115_off_psize";
    const SH_PSIZE_KEY = "hub115_sh_psize";
    const RC_PSIZE_KEY = "hub115_rc_psize";

    function loadSavedSize(key, defVal) {
        const v = Number(localStorage.getItem(key) || defVal);
        return Number.isInteger(v) && v >= 1 && v <= 200 ? v : defVal;
    }

    const RESULT_META = {
        added: ["已提交", "b-green"],
        exists: ["已存在", "b-gray"],
        failed: ["失败", "b-red"],
        unknown: ["结果不明", "b-amber"],
    };

    const S = {
        mode: "",         // "" | "offline" | "share"
        kind: "115",      // "115" | "p115"
        p115Id: 0,
        accKey: "115",    // "115" | "p115:<id>"
        accLabel: "115 主账号",
        apiBase: "/api/links",
        dirsBase: "/api/drive/dirs",

        // 当前账号保存目标与最近使用目录
        target: null,
        recent: [],
        dir: { cid: "0", path: [], items: [], count: 0, loading: false, seq: 0 },

        // 云下载视图状态
        off: {
            page: 1,
            pageSize: loadSavedSize(OFF_PSIZE_KEY, 30),
            pageCount: 1,
            count: 0,
            counts: null, // { all, downloading, failed, done }
            quota: null,
            quotaTotal: null,
            tasks: [],
            selected: new Set(), // info_hash set
            statusFilter: "all",
            filterText: "",
            loading: false,
            timer: 0,
            seq: 0,
            loadedAt: 0,
            submitItems: [],
        },

        // 链接分享视图状态
        sh: {
            page: 1,
            limit: loadSavedSize(SH_PSIZE_KEY, 30),
            total: 0,
            counts: null, // { all, ok, expired }
            items: [],
            selected: new Set(), // share_code set
            statusFilter: "all",
            filterText: "",
            loading: false,
            seq: 0,
            loadedAt: 0,
            recv: null,
            detailCode: "",
            detailEditing: false,
            codeModalCodes: [],
        },

        // 最近接收视图状态
        rc: {
            page: 1,
            limit: loadSavedSize(RC_PSIZE_KEY, 20),
            total: 0,
            items: [],
            selected: new Set(), // record id set
            focusId: "",
            insOpen: false,
            insSeq: 0,
            insCache: new Map(), // fid -> info
            filterText: "",
            loading: false,
            seq: 0,
            loadedAt: 0,
        },

        accCache: new Map(), // accKey -> { off, sh, rc }
        lastCopiedText: "",
    };

    const LK_SNAP_TTL_MS = 10 * 60 * 1000;
    const LK_FRESH_MS = 90 * 1000;

    function snapKey(accKey, mode) {
        return `hub115_lk_snap_v1:${accKey}:${mode}`;
    }

    function saveLocalSnap(accKey, mode, data) {
        if (!data || !Array.isArray(data.items) || data.items.length > 100) return;
        try {
            localStorage.setItem(snapKey(accKey, mode), JSON.stringify({ ...data, ts: Date.now() }));
        } catch (_) {}
    }

    function loadLocalSnap(accKey, mode) {
        try {
            const raw = JSON.parse(localStorage.getItem(snapKey(accKey, mode)) || "null");
            if (!raw || !Array.isArray(raw.items)) return null;
            if ((Date.now() - Number(raw.ts || 0)) > LK_SNAP_TTL_MS) return null;
            return raw;
        } catch (_) {
            return null;
        }
    }

    function snapshotCurrentAcc() {
        if (!S.accKey) return;
        S.accCache.set(S.accKey, {
            off: {
                page: S.off.page, pageCount: S.off.pageCount, count: S.off.count,
                counts: S.off.counts, quota: S.off.quota, quotaTotal: S.off.quotaTotal,
                tasks: S.off.tasks, statusFilter: S.off.statusFilter, loadedAt: S.off.loadedAt,
            },
            sh: {
                page: S.sh.page, total: S.sh.total, counts: S.sh.counts,
                items: S.sh.items, statusFilter: S.sh.statusFilter, loadedAt: S.sh.loadedAt,
            },
            rc: {
                page: S.rc.page, total: S.rc.total, items: S.rc.items, loadedAt: S.rc.loadedAt,
            },
        });
    }

    const post = (sub, body) => api(`${S.apiBase}/${sub}`, { body: body || {} });
    const badge = ([text, cls]) => `<span class="badge ${cls}">${esc(text)}</span>`;

    function lastCidKey() {
        return S.kind === "p115" ? `hub115_links_cid_p115_${S.p115Id}` : "hub115_links_cid";
    }

    function recentKey() {
        return S.kind === "p115" ? `hub115_links_recent_p115_${S.p115Id}` : "hub115_links_recent";
    }

    function loadRecentForCurrent() {
        try {
            const arr = JSON.parse(localStorage.getItem(recentKey()) || "[]");
            if (!Array.isArray(arr)) return [];
            return arr
                .filter((x) => x && x.cid && x.name)
                .slice(0, MAX_RECENT)
                .map((x) => ({ cid: String(x.cid), name: String(x.name), path: String(x.path || "") }));
        } catch (_) {
            return [];
        }
    }

    function pushRecent(t) {
        if (!t || !t.cid || String(t.cid) === "0") return;
        const parts = String(t.path || "").split("/").filter(Boolean);
        const name = parts.length ? parts[parts.length - 1] : `目录 ${t.cid}`;
        const list = S.recent.filter((x) => String(x.cid) !== String(t.cid));
        list.unshift({ cid: String(t.cid), name, path: String(t.path || "") });
        S.recent = list.slice(0, MAX_RECENT);
        try {
            localStorage.setItem(recentKey(), JSON.stringify(S.recent));
        } catch (_) {}
    }

    function fmtYmd(ts) {
        const n = Number(ts || 0);
        if (!n || n <= 0) return "—";
        const d = new Date(n * 1000);
        const p = (v) => String(v).padStart(2, "0");
        return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
    }

    function fileIconHtml(name, isDir) {
        if (window.HubDrive && typeof window.HubDrive.itemIcon === "function") {
            return window.HubDrive.itemIcon({ name: name || "", is_dir: !!isDir });
        }
        return `<span class="drv-ic ${isDir ? "dir" : "other"}">${ic(isDir ? "folder" : "file")}</span>`;
    }

    function formatShareCopyText(it) {
        if (it && it.copy_text) return it.copy_text;
        const base = (it && it.share_url) || "";
        const rc = (it && it.receive_code) || "";
        const title = String((it && it.title) || "").trim();
        const lines = [];
        if (base) {
            const full = (rc && !base.includes("password=")) ? `${base}?password=${rc}` : base;
            lines.push(rc ? `${full}&#` : full);
        }
        if (title) lines.push(title);
        if (rc) lines.push(`访问码：${rc}`);
        return lines.join("\n") || (it && it.copy_url) || base;
    }

    function formatShareCommand(it) {
        if (!it || !it.share_code) return "—";
        return it.receive_code ? `/${it.share_code}-${it.receive_code}/` : `/${it.share_code}/`;
    }

    async function copyWithFeedback(text, title, { modal = false } = {}) {
        const val = String(text || "");
        if (!val) return;
        const ok = await copyText(val);
        S.lastCopiedText = val;
        if (modal) {
            const tEl = $("#lkCopyTitle");
            const sEl = $("#lkCopySub");
            const pEl = $("#lkCopyPre");
            if (tEl) tEl.textContent = ok ? (title || "复制成功") : "请手动复制以下内容";
            if (sEl) sEl.textContent = ok ? "以下内容已复制到剪贴板，可直接粘贴发送：" : "浏览器拦截了自动写入剪贴板，请直接全选复制下方内容：";
            if (pEl) pEl.textContent = val;
            $("#lkCopyModal")?.classList.add("show");
        }
        toast(ok ? (title || "已复制到剪贴板") : "自动复制受限，请手动复制", ok ? "ok" : "warn");
    }

    function stopPoll() {
        if (S.off.timer) {
            clearInterval(S.off.timer);
            S.off.timer = 0;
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

    function jumpToAccountDir(cid) {
        if (!cid || cid === "0") return;
        if (window.HubDrive && window.HubDrive.openLocation) {
            window.HubDrive.openLocation({
                kind: S.kind,
                p115Id: S.p115Id,
                cid: String(cid),
            });
        }
    }

    // ---------------------------------------------------------------- 目标目录与最近使用胶囊
    function renderTargetUI() {
        const t = S.target;
        const shortName = t
            ? (String(t.path || "").split("/").filter(Boolean).pop() || t.path)
            : "请选择保存目录";
        const hintHtml = !t
            ? `<span class="hint">尚未选择 ${esc(S.accLabel)} 的保存目录</span>`
            : `<span class="mono" title="${esc(t.path)}">${esc(t.path)}</span>` + (
                S.kind === "115"
                    ? (t.strm && t.strm.generates
                        ? `<span class="badge b-green">位于映射「${esc(t.strm.mapping)}」，入库后自动生成 STRM</span>`
                        : `<span class="badge b-gray">不在 Emby 映射内</span>`)
                    : `<span class="badge b-blue">${esc(S.accLabel)}</span>`
            );

        for (const [nameId, hintId, wrapId, chipsId] of [
            ["#offTargetName", "#offTargetHint", "#offRecentWrap", "#offRecentChips"],
            ["#shTargetName", "#shTargetHint", "#shRecentWrap", "#shRecentChips"],
        ]) {
            const nEl = $(nameId);
            if (nEl) {
                nEl.textContent = shortName;
                if (nEl.parentElement) nEl.parentElement.title = t ? t.path : "点击选择 115 保存目录";
            }
            const hEl = $(hintId);
            if (hEl) hEl.innerHTML = hintHtml;
            const wEl = $(wrapId);
            const cEl = $(chipsId);
            if (wEl && cEl) {
                if (S.recent.length) {
                    wEl.style.display = "";
                    cEl.innerHTML = S.recent.map((r) => {
                        const on = t && String(t.cid) === String(r.cid);
                        return `<button class="lk-recent-chip ${on ? "on" : ""}" type="button" data-lkrecent="${esc(r.cid)}" title="${esc(r.path || r.name)}">${ic("folder")}<span>${esc(r.name)}</span></button>`;
                    }).join("");
                } else {
                    wEl.style.display = "none";
                    cEl.innerHTML = "";
                }
            }
        }
    }

    function setTarget(t) {
        S.target = t || null;
        if (t && t.cid) {
            try { localStorage.setItem(lastCidKey(), String(t.cid)); } catch (_) {}
            pushRecent(t);
        }
        renderTargetUI();
    }

    async function selectTargetCid(cid, { silent = false } = {}) {
        const s = String(cid || "").trim();
        if (!s || s === "0") return null;
        try {
            const t = await post("target", { cid: s });
            setTarget(t);
            return t;
        } catch (e) {
            if (!silent) toast(e.message, "err");
            if (/不存在|已删除|移动|改名/.test(e.message)) {
                S.recent = S.recent.filter((x) => String(x.cid) !== s);
                try { localStorage.setItem(recentKey(), JSON.stringify(S.recent)); } catch (_) {}
                if (S.target && String(S.target.cid) === s) setTarget(null);
                else renderTargetUI();
            }
            return null;
        }
    }

    async function ensureTargetLoaded() {
        renderTargetUI();
        if (S.target) return;
        const last = localStorage.getItem(lastCidKey());
        if (last && /^\d+$/.test(last) && last !== "0") {
            await selectTargetCid(last, { silent: true });
        }
    }

    // ---------------------------------------------------------------- 目录选择子弹窗 (#lkDirModal)
    async function browseDir(cid, more) {
        const offset = more ? S.dir.items.length : 0;
        const seq = ++S.dir.seq;
        const reqAcc = S.accKey;
        S.dir.loading = true;
        try {
            const r = await api(`${S.dirsBase}?cid=${encodeURIComponent(cid)}&offset=${offset}&limit=100`);
            if (seq !== S.dir.seq || reqAcc !== S.accKey) return;
            S.dir = {
                cid: String(cid),
                path: (r.path || []).filter((n) => String(n.cid) !== "0"),
                items: [...(more ? S.dir.items : []), ...(r.items || [])],
                count: Number(r.count || 0),
                loading: false,
                seq,
            };
        } catch (e) {
            if (seq !== S.dir.seq || reqAcc !== S.accKey) return;
            S.dir.loading = false;
            toast(e.message, "err");
            return;
        }
        const nodes = [{ cid: "0", name: "根目录" }, ...S.dir.path];
        $("#lkDirCrumb").innerHTML = nodes.map((n, i) =>
            `${i ? '<span class="sep">/</span>' : ""}<button type="button" data-lkdir="${esc(n.cid)}">${esc(n.name)}</button>`
        ).join("");
        $("#lkDirs").innerHTML = S.dir.items.map((d) =>
            `<div class="drv-mv-row" data-lkdir="${esc(d.id)}">${ic("folder")}<span>${esc(d.name)}</span></div>`
        ).join("") || `<div class="empty" style="padding:20px 0">此目录下无子文件夹</div>`;
        $("#lkDirMore").style.display = S.dir.items.length < S.dir.count ? "" : "none";
        const isRoot = S.dir.cid === "0";
        $("#lkDirPick").disabled = isRoot;
        const curPath = isRoot ? "根目录（请先进入具体子目录）" : "/" + S.dir.path.map((n) => n.name).join("/");
        const curHint = $("#lkDirCurHint");
        if (curHint) {
            curHint.textContent = curPath;
            curHint.title = curPath;
        }
    }

    function openDirModal() {
        $("#lkDirModal").classList.add("show");
        browseDir(S.target && S.target.cid ? S.target.cid : "0", false);
    }

    // ---------------------------------------------------------------- 提交安全封装
    async function submitApi(sub, body) {
        try {
            const r = await post(sub, body);
            if (!Array.isArray(r.results)) throw new Error("响应异常");
            return r.results;
        } catch (e) {
            const known = !!e.data && e.data.submitted !== undefined;
            toast(known ? e.message : "没有收到提交结果，请查看任务列表或目标目录；面板重启前再次提交不会重发已提交的内容", "err");
            if (known && /移动|改名|删除|不存在/.test(e.message)) setTarget(null);
            return null;
        }
    }

    async function confirmSave(title, count) {
        const t = S.target;
        if (!t) {
            toast("请先选择保存目录", "warn");
            openDirModal();
            return null;
        }
        const strmLine = S.kind === "115"
            ? (t.strm && t.strm.generates ? `<br>位于映射「${esc(t.strm.mapping)}」，入库后将自动生成 STRM` : "<br><span class='hint'>该目录不在 Emby 映射内，不会生成 STRM</span>")
            : `<br>账号：<b>${esc(S.accLabel)}</b>`;
        const batchNote = (title === "添加云下载任务" && count > OFF_BATCH_SIZE)
            ? `（将自动分 <b>${Math.ceil(count / OFF_BATCH_SIZE)}</b> 批顺序提交，每批最多 ${OFF_BATCH_SIZE} 条）`
            : "";
        const ok = await confirmDlg(
            title,
            `保存到 <b class="mono">${esc(t.path)}</b><br>共 <b>${count}</b> 项${batchNote}${strmLine}<br><span class='hint'>只新增内容，不会改动或覆盖已有文件。</span>`,
            { ok: "确认提交" }
        );
        if (!ok) return null;
        if (S.target !== t) {
            toast("目标目录已变化，请重新提交", "warn");
            return null;
        }
        return t;
    }

    // ---------------------------------------------------------------- 视图 1：云下载 (#drvOfflinePane)
    function updateQuotaBadge() {
        const q = S.off.quota;
        const tot = S.off.quotaTotal;
        const txt = q == null ? "" : `本月配额：剩 ${fmtNum(q)}${tot == null ? "" : " / 总 " + fmtNum(tot)} 个`;
        const p = $("#offQuotaText");
        if (p) {
            p.textContent = txt;
            p.style.display = txt ? "" : "none";
        }
        const mq = $("#offModalQuota");
        if (mq) mq.textContent = txt;
    }

    function visibleOfflineEntries() {
        const tasks = S.off.tasks || [];
        const q = String(S.off.filterText || "").trim().toLowerCase();
        return tasks.map((t, idx) => ({ t, idx })).filter(({ t }) => {
            if (q && !String(t.name || "").toLowerCase().includes(q)) return false;
            return true;
        });
    }

    function renderOfflineBatchBar() {
        const tasks = S.off.tasks || [];
        const pageHashes = new Set(tasks.map((t) => t.info_hash).filter(Boolean));
        for (const h of Array.from(S.off.selected)) {
            if (!pageHashes.has(h)) S.off.selected.delete(h);
        }
        const vis = visibleOfflineEntries();
        const selCount = S.off.selected.size;
        const headNorm = $("#offHeadNormal");
        const batchBar = $("#offBatchBar");
        if (headNorm) headNorm.style.display = selCount > 0 ? "none" : "";
        if (batchBar) batchBar.style.display = selCount > 0 ? "" : "none";
        const cntEl = $("#offBatchCnt");
        if (cntEl) cntEl.textContent = `已选 ${selCount} 项`;
        const copyable = tasks.filter((t) => t.info_hash && S.off.selected.has(t.info_hash) && !!t.url).length;
        const copyBtn = $("#offBatchCopyBtn");
        if (copyBtn) copyBtn.style.display = copyable > 0 ? "" : "none";

        const chkAll = $("#offChkAll");
        if (chkAll) {
            const selectable = vis.filter(({ t }) => !!t.info_hash);
            const allOn = selectable.length > 0 && selectable.every(({ t }) => S.off.selected.has(t.info_hash));
            const someOn = selectable.some(({ t }) => S.off.selected.has(t.info_hash));
            chkAll.checked = allOn;
            chkAll.indeterminate = !allOn && someOn;
            chkAll.disabled = selectable.length === 0;
        }
    }

    // 网格模式下把骨架写进网格容器并清空表格；返回 true 表示已处理
    function renderGridSkeletonIfNeeded(modeKey, wrapSel, tb) {
        const V = window.HubViews;
        const wrap = $(wrapSel);
        syncLinksViewChrome(modeKey);
        if (!V || !wrap || V.getSpecialMode(modeKey) !== "grid") return false;
        tb.innerHTML = "";
        V.renderGridSkeleton(wrap);
        return true;
    }

    function renderOfflineSkeleton() {
        const tb = $("#offTbody");
        if (!tb || renderGridSkeletonIfNeeded("offline", "#offGridWrap", tb)) return;
        let html = "";
        for (let i = 0; i < 7; i++) {
            html += `<tr class="drv-skel">
                <td><span class="sk" style="width:16px"></span></td>
                <td><span class="sk" style="width:${48 + ((i * 17) % 36)}%"></span></td>
                <td><span class="sk" style="width:110px"></span></td>
                <td class="num"><span class="sk" style="width:66px"></span></td>
                <td><span class="sk" style="width:92px"></span></td>
                <td><span class="sk" style="width:110px"></span></td>
            </tr>`;
        }
        tb.innerHTML = html;
    }

    function renderOfflineTable() {
        const accB = $("#offAccBadge");
        if (accB) accB.textContent = S.accLabel;

        const tasks = S.off.tasks || [];
        const cs = S.off.counts;
        const setTxt = (id, v) => { const el = $(id); if (el) el.textContent = v == null ? "—" : fmtNum(v); };
        if (cs) {
            setTxt("#offCntAll", cs.all);
            setTxt("#offCntRun", cs.downloading);
            setTxt("#offCntFail", cs.failed);
            setTxt("#offCntDone", cs.done);
        } else {
            setTxt("#offCntAll", S.off.statusFilter === "all" ? S.off.count : null);
            setTxt("#offCntRun", S.off.statusFilter === "downloading" ? S.off.count : null);
            setTxt("#offCntFail", S.off.statusFilter === "failed" ? S.off.count : null);
            setTxt("#offCntDone", S.off.statusFilter === "done" ? S.off.count : null);
        }

        $$("#offFilterPills .lk-pill").forEach((b) => {
            b.classList.toggle("on", b.dataset.offst === S.off.statusFilter);
        });

        const filtered = visibleOfflineEntries();
        renderOfflineBatchBar();

        const tb = $("#offTbody");
        if (!tb) return;
        syncLinksViewChrome("offline");
        const emptyMsg = tasks.length
            ? "当前筛选条件下暂无任务"
            : "暂无云下载任务，点击左上角「添加云下载」开始离线下载";
        const V = window.HubViews;
        if (V && V.getSpecialMode("offline") === "grid") {
            tb.innerHTML = "";
            V.renderOfflineGrid($("#offGridWrap"), {
                entries: filtered,
                emptyMsg,
                selected: S.off.selected,
                size: V.getSpecialSize(),
                fmtTime: fmtYmdHm,
            });
        } else if (!filtered.length) {
            tb.innerHTML = `<tr><td colspan="6" class="empty" style="padding:36px 0">${esc(emptyMsg)}</td></tr>`;
        } else {
            tb.innerHTML = filtered.map(({ t, idx }) => {
                const checked = !!(t.info_hash && S.off.selected.has(t.info_hash));
                let statusHtml = "";
                if (t.status === 2) {
                    statusHtml = `<span class="off-status-ok">${ic("checkc")}<span>下载成功</span></span>`;
                } else if (t.status === -1) {
                    const rsn = t.reason || "115 未返回原因";
                    statusHtml = `<span class="off-status-fail" title="${esc(rsn)}">${ic("ban")}<span>下载失败</span></span>`;
                } else {
                    const pct = Math.max(0, Math.min(100, Math.floor(Number(t.percent || 0))));
                    const lbl = t.status === 0 && pct === 0 ? "分配中" : `${pct}%`;
                    statusHtml = `<div class="off-prog-wrap"><span class="off-prog-bar"><i style="width:${pct}%"></i></span><span class="off-prog-pct">${esc(lbl)}</span></div>`;
                }
                const canView = !!(t.wp_path_id && t.wp_path_id !== "0");
                const canCopy = !!t.url;
                return `<tr class="${checked ? "sel" : ""}">
                    <td class="drv-col-chk"><input type="checkbox" data-offchk="${esc(t.info_hash)}" ${checked ? "checked" : ""} ${t.info_hash ? "" : "disabled"}></td>
                    <td><div class="rb-name-cell">${fileIconHtml(t.name, t.is_dir)}<span class="rb-name-txt" title="${esc(t.name)}">${esc(t.name)}</span></div></td>
                    <td class="nowrap mono hint">${t.add_time > 0 ? esc(fmtYmdHm(t.add_time)) : "—"}</td>
                    <td class="num mono">${t.size > 0 ? esc(fmtBytes(t.size)) : "—"}</td>
                    <td class="nowrap">${statusHtml}</td>
                    <td class="nowrap" style="text-align:right">
                        <div class="rb-row-acts">
                            ${canView ? `<button class="rb-row-btn" type="button" data-offact="view" data-idx="${idx}" title="在云盘中查看所在目录">查看</button>` : ""}
                            ${canCopy ? `<button class="rb-row-btn" type="button" data-offact="copy" data-idx="${idx}" title="复制下载链接">复制</button>` : ""}
                            <button class="rb-row-btn danger" type="button" data-offact="del" data-idx="${idx}" title="仅删除离线任务记录，保留网盘文件">删除</button>
                        </div>
                    </td>
                </tr>`;
            }).join("");
        }

        const totEl = $("#offTotalText");
        if (totEl) {
            totEl.textContent = `共 ${fmtNum(S.off.count)} 个`;
        }
        syncPageSizeSelect($("#offPageSize"), S.off.pageSize, (n) => `每页 ${n} 个`);
        renderPager($("#offPages"), S.off.page, S.off.pageCount, "data-offpg", "offGoInp");
        updateQuotaBadge();
    }

    async function loadOfflineTasks({ silent = false, _retried = false } = {}) {
        const seq = ++S.off.seq;
        const reqAcc = S.accKey;
        S.off.loading = true;
        if (!silent && !S.off.tasks.length) renderOfflineSkeleton();
        const ban = $("#offBanner");
        if (ban) ban.innerHTML = "";
        try {
            const r = await post("offline/list", {
                page: S.off.page,
                page_size: S.off.pageSize,
                filter: S.off.statusFilter,
                with_counts: true,
            });
            if (seq !== S.off.seq || reqAcc !== S.accKey) return false;
            S.off.tasks = Array.isArray(r.tasks) ? r.tasks : [];
            S.off.count = Number(r.count != null ? r.count : S.off.tasks.length);
            S.off.counts = r.counts || null;
            S.off.pageCount = Math.max(1, Number(r.page_count || 1));
            S.off.quota = r.quota;
            S.off.quotaTotal = r.quota_total;
            if (!_retried && S.off.page > 1 && (S.off.page > S.off.pageCount || S.off.tasks.length === 0)) {
                S.off.page = Math.max(1, Math.min(S.off.page - 1, S.off.pageCount));
                return loadOfflineTasks({ silent: true, _retried: true });
            }
            S.off.loading = false;
            S.off.loadedAt = Date.now();
            snapshotCurrentAcc();
            renderOfflineTable();
            return true;
        } catch (e) {
            if (seq !== S.off.seq || reqAcc !== S.accKey) return false;
            S.off.loading = false;
            stopPoll();
            if (ban) {
                ban.innerHTML = `<div class="rb-banner warn"><div class="rb-banner-l">${ic("shield")}<span>读取云下载任务失败：${esc(e.message)}（已暂停自动刷新）</span></div></div>`;
            }
            renderOfflineTable();
            return false;
        }
    }

    async function refreshOffline({ silent = false } = {}) {
        stopPoll();
        const ok = await loadOfflineTasks({ silent });
        if (ok && S.mode === "offline") {
            stopPoll();
            S.off.timer = setInterval(() => {
                if (!document.hidden && S.mode === "offline") loadOfflineTasks({ silent: true });
            }, REFRESH_MS);
        }
    }

    async function removeOfflineTasks(list) {
        const hashes = list.map((t) => t && t.info_hash).filter(Boolean);
        if (!hashes.length) return;
        const bodyHtml = hashes.length === 1
            ? `确定删除「<b>${esc(list[0].name)}</b>」的离线任务记录吗？<br><span class="hint">仅删除记录，已下载到 115 网盘的文件不会被删除。</span>`
            : `确定批量删除选中的 <b>${hashes.length}</b> 条离线任务记录吗？<br><span class="hint">仅删除记录，已下载到 115 网盘的文件不会被删除。</span>`;
        const ok = await confirmDlg("删除任务记录", bodyHtml, { ok: "删除记录" });
        if (!ok) return;
        try {
            const r = await post("offline/delete", hashes.length === 1 ? { info_hash: hashes[0] } : { info_hashes: hashes });
            toast(r.message, r.status === "removed" ? "ok" : "err");
            if (r.status === "removed") {
                hashes.forEach((h) => S.off.selected.delete(h));
            }
        } catch (e) {
            toast(e.message, "err");
        }
        loadOfflineTasks({ silent: true });
    }

    // ---------------------------------------------------------------- 添加云下载弹窗 (#offAddModal)
    function renderOfflineSubmitRes() {
        const box = $("#offSubmitRes");
        if (!box) return;
        const items = S.off.submitItems || [];
        if (!items.length) {
            box.style.display = "none";
            box.innerHTML = "";
            return;
        }
        let nAdded = 0, nExists = 0, nFailed = 0, nUnk = 0, nPending = 0;
        items.forEach((it) => {
            const st = it.result ? it.result.status : "";
            if (!st) nPending++;
            else if (st === "added") nAdded++;
            else if (st === "exists") nExists++;
            else if (st === "failed") nFailed++;
            else nUnk++;
        });
        const parts = [`共 ${items.length} 条`];
        if (nAdded) parts.push(`已添加 ${nAdded}`);
        if (nExists) parts.push(`已存在 ${nExists}`);
        if (nFailed) parts.push(`失败 ${nFailed}`);
        if (nUnk) parts.push(`结果不明 ${nUnk}`);
        if (nPending) parts.push(`待提交 ${nPending}`);
        const sumBar = items.length > 1
            ? `<div class="lk-res-row" style="background:var(--panel-2);font-weight:600;position:sticky;top:0;z-index:1">
                <span class="hint">${esc(parts.join(" · "))}</span>
                ${nFailed > 1 && !S.off.submitting ? `<button class="btn btn-ghost btn-xs" type="button" data-offretry-failed="1">重试全部失败 (${nFailed})</button>` : ""}
            </div>`
            : "";
        box.style.display = "";
        box.innerHTML = sumBar + items.map((it, i) => {
            const res = it.result;
            const b = res ? badge(RESULT_META[res.status] || ["未知", "b-gray"]) : badge(["待提交", "b-gray"]);
            const msg = res ? esc(res.message || "") : "";
            const act = res && (res.status === "failed" ? "重试" : (res.status === "unknown" || res.repeat ? "已核对，重新提交" : ""));
            return `<div class="lk-res-row">
                <span class="lk-res-txt mono" title="${esc(it.text)}">${esc(it.text)}</span>
                <span style="display:inline-flex;align-items:center;gap:6px;flex:none">${b}<span class="hint">${msg}</span>${act ? `<button class="btn btn-ghost btn-xs" type="button" data-offretry="${i}">${esc(act)}</button>` : ""}</span>
            </div>`;
        }).join("");
    }

    async function openOfflineAddModal() {
        S.off.submitItems = [];
        renderOfflineSubmitRes();
        updateQuotaBadge();
        $("#offAddModal").classList.add("show");
        await ensureTargetLoaded();
        const ta = $("#offUrlInput");
        if (ta) setTimeout(() => ta.focus(), 60);
    }

    function isBatchFatalResult(res) {
        if (!res || res.status !== "failed") return false;
        const msg = String(res.message || "");
        return /触发风控|要求验证|配额已用完|空间不足|重新登录|已过期|未登录/.test(msg);
    }

    async function submitOfflineBatch(list, resubmit) {
        if (!list.length || S.off.submitting) return;
        const t = await confirmSave("添加云下载任务", list.length);
        if (!t) return;
        const btn = $("#offSubmitBtn");
        const origLabel = btn ? btn.textContent : "开始下载";
        S.off.submitting = true;
        list.forEach((it) => { it.result = null; });
        renderOfflineSubmitRes();
        if (btn) btn.disabled = true;
        const totalBatches = Math.ceil(list.length / OFF_BATCH_SIZE);
        let doneCount = 0;
        let abortedReason = "";
        try {
            for (let b = 0; b < totalBatches; b++) {
                const start = b * OFF_BATCH_SIZE;
                const chunk = list.slice(start, start + OFF_BATCH_SIZE);
                if (btn) {
                    btn.textContent = totalBatches > 1
                        ? `提交中 ${doneCount}/${list.length}（第 ${b + 1}/${totalBatches} 批）…`
                        : "提交中…";
                }
                const results = await submitApi("offline/add", {
                    cid: t.cid,
                    path: t.path,
                    urls: chunk.map((x) => x.url),
                    resubmit: !!resubmit,
                });
                if (!results) {
                    abortedReason = "前序批次提交异常，已停止后续批次";
                    for (let j = start; j < list.length; j++) {
                        if (!list[j].result || list[j].result.status === "failed") {
                            list[j].result = { status: "failed", message: abortedReason };
                        }
                    }
                    renderOfflineSubmitRes();
                    break;
                }
                results.forEach((res) => {
                    if (chunk[res.url_index]) chunk[res.url_index].result = res;
                });
                doneCount += chunk.length;
                renderOfflineSubmitRes();

                const fatal = results.find(isBatchFatalResult);
                if (fatal && b + 1 < totalBatches) {
                    abortedReason = `${fatal.message}，已停止剩余 ${list.length - doneCount} 条`;
                    for (let j = start + chunk.length; j < list.length; j++) {
                        list[j].result = { status: "failed", message: "命中风控/配额或空间限制，已暂停后续批次" };
                    }
                    renderOfflineSubmitRes();
                    toast(abortedReason, "err");
                    break;
                }
                if (b + 1 < totalBatches) {
                    await new Promise((r) => setTimeout(r, 350));
                }
            }
            const okN = list.filter((it) => it.result && (it.result.status === "added" || it.result.status === "exists")).length;
            if (okN === list.length && !resubmit) {
                toast(totalBatches > 1 ? `已分 ${totalBatches} 批提交完成，共 ${okN} 条云下载任务` : `已提交 ${okN} 条云下载任务`, "ok");
                const ta = $("#offUrlInput");
                if (ta) ta.value = "";
            } else if (!abortedReason && doneCount > 0 && okN < list.length) {
                toast(`提交完成：成功/已存在 ${okN} 条，其余 ${list.length - okN} 条请查看下方详情`, "warn");
            }
            loadOfflineTasks({ silent: true });
        } finally {
            S.off.submitting = false;
            if (btn) {
                btn.disabled = false;
                btn.textContent = origLabel;
            }
            renderOfflineSubmitRes();
        }
    }

    async function handleOfflineModalSubmit() {
        const raw = ($("#offUrlInput") ? $("#offUrlInput").value : "").trim();
        if (!raw) {
            toast("请输入至少一条下载链接", "warn");
            return;
        }
        try {
            const { items } = await post("parse", { text: raw });
            const offLinks = items.filter((x) => x.kind === "offline");
            const shareLinks = items.filter((x) => x.kind === "share");
            const invalid = items.filter((x) => x.kind === "invalid");
            if (!offLinks.length) {
                if (shareLinks.length) {
                    toast("检测到 115 分享链接，请前往「链接分享 → 接收分享链接」转存", "warn");
                } else {
                    toast((invalid[0] && invalid[0].reason) || "未识别到有效的 magnet / ed2k / http(s) 链接", "warn");
                }
                return;
            }
            if (shareLinks.length || invalid.length) {
                toast(`已识别 ${offLinks.length} 条云下载链接，跳过 ${shareLinks.length + invalid.length} 条非云下载行`, "info");
            }
            S.off.submitItems = offLinks;
            renderOfflineSubmitRes();
            await submitOfflineBatch(S.off.submitItems, false);
        } catch (e) {
            toast(e.message, "err");
        }
    }

    // ---------------------------------------------------------------- 视图 2：链接分享 (#drvSharePane)
    function visibleShareEntries() {
        const items = S.sh.items || [];
        const q = String(S.sh.filterText || "").trim().toLowerCase();
        return items.map((it, idx) => ({ it, idx })).filter(({ it }) => {
            if (q && !String(it.title || "").toLowerCase().includes(q)) return false;
            return true;
        });
    }

    function selectedShareItems() {
        return (S.sh.items || []).filter((it) => it.share_code && S.sh.selected.has(it.share_code));
    }

    function renderShareBatchBar() {
        const pageCodes = new Set((S.sh.items || []).map((it) => it.share_code).filter(Boolean));
        for (const sc of Array.from(S.sh.selected)) {
            if (!pageCodes.has(sc)) S.sh.selected.delete(sc);
        }
        const vis = visibleShareEntries();
        const selItems = selectedShareItems();
        const selCount = selItems.length;
        const headNorm = $("#shHeadNormal");
        const batchBar = $("#shBatchBar");
        if (headNorm) headNorm.style.display = selCount > 0 ? "none" : "";
        if (batchBar) batchBar.style.display = selCount > 0 ? "" : "none";
        const cntEl = $("#shBatchCnt");
        if (cntEl) cntEl.textContent = `已选 ${selCount} 项`;

        const activeItems = selItems.filter((it) => Number(it.state) === 1);
        const hasActive = activeItems.length > 0;
        const allSkipOn = hasActive && activeItems.every((it) => Number(it.skip_login_state) === 1);

        const codeBtn = $("#shBatchCodeBtn");
        if (codeBtn) codeBtn.disabled = !hasActive;
        const resetBtn = $("#shBatchResetBtn");
        if (resetBtn) resetBtn.disabled = !hasActive;
        const skipBtn = $("#shBatchSkipBtn");
        if (skipBtn) {
            skipBtn.disabled = !hasActive;
            skipBtn.textContent = allSkipOn ? "关闭免登录下载" : "开启免登录下载";
        }
        const cancelBtn = $("#shBatchCancelBtn");
        if (cancelBtn) cancelBtn.disabled = !hasActive;

        const chkAll = $("#shChkAll");
        if (chkAll) {
            const selectable = vis.filter(({ it }) => !!it.share_code);
            const allOn = selectable.length > 0 && selectable.every(({ it }) => S.sh.selected.has(it.share_code));
            const someOn = selectable.some(({ it }) => S.sh.selected.has(it.share_code));
            chkAll.checked = allOn;
            chkAll.indeterminate = !allOn && someOn;
            chkAll.disabled = selectable.length === 0;
        }
    }

    function renderShareSkeleton() {
        const tb = $("#shTbody");
        if (!tb || renderGridSkeletonIfNeeded("share", "#shGridWrap", tb)) return;
        let html = "";
        for (let i = 0; i < 7; i++) {
            html += `<tr class="drv-skel">
                <td><span class="sk" style="width:16px"></span></td>
                <td><span class="sk" style="width:${46 + ((i * 19) % 34)}%"></span></td>
                <td><span class="sk" style="width:52px"></span></td>
                <td><span class="sk" style="width:58px"></span></td>
                <td><span class="sk" style="width:56px"></span></td>
                <td><span class="sk" style="width:68px"></span></td>
                <td><span class="sk" style="width:106px"></span></td>
                <td class="num"><span class="sk" style="width:62px"></span></td>
                <td><span class="sk" style="width:128px"></span></td>
            </tr>`;
        }
        tb.innerHTML = html;
    }

    function shareStateHtml(it) {
        const st = Number(it.state);
        if (st === 1) return `<span class="sh-dot ok">正常</span>`;
        if (st === 7) return `<span class="sh-dot exp">已过期</span>`;
        if (st === 4) return `<span class="sh-dot cancel">已取消</span>`;
        if (st === 0 || st === 8) return `<span class="sh-dot audit">${esc(it.state_text || "审核中")}</span>`;
        return `<span class="sh-dot exp">${esc(it.state_text || "已失效")}</span>`;
    }

    function renderShareTable() {
        const accB = $("#shAccBadge");
        if (accB) accB.textContent = S.accLabel;

        const items = S.sh.items || [];
        const scs = S.sh.counts;
        const setTxt = (id, v) => { const el = $(id); if (el) el.textContent = v == null ? "—" : fmtNum(v); };
        if (scs) {
            setTxt("#shCntAll", scs.all);
            setTxt("#shCntOk", scs.ok);
            setTxt("#shCntExp", scs.expired);
        } else {
            setTxt("#shCntAll", S.sh.statusFilter === "all" ? S.sh.total : null);
            setTxt("#shCntOk", S.sh.statusFilter === "ok" ? S.sh.total : null);
            setTxt("#shCntExp", S.sh.statusFilter === "expired" ? S.sh.total : null);
        }
        const cntEl = $("#shCountText");
        if (cntEl) cntEl.textContent = `共 ${fmtNum(S.sh.total)} 条分享`;

        $$("#shFilterPills .lk-pill").forEach((b) => {
            b.classList.toggle("on", b.dataset.shst === S.sh.statusFilter);
        });

        const filtered = visibleShareEntries();
        renderShareBatchBar();

        const tb = $("#shTbody");
        if (!tb) return;
        syncLinksViewChrome("share");
        const emptyMsg = items.length
            ? "当前筛选条件下暂无分享记录"
            : "暂无我的分享记录，可点击左上角「接收分享链接」转存他人分享";
        const V = window.HubViews;
        if (V && V.getSpecialMode("share") === "grid") {
            tb.innerHTML = "";
            V.renderShareGrid($("#shGridWrap"), {
                entries: filtered,
                emptyMsg,
                selected: S.sh.selected,
                size: V.getSpecialSize(),
                shareStateHtml,
                fmtYmd,
            });
        } else if (!filtered.length) {
            tb.innerHTML = `<tr><td colspan="9" class="empty" style="padding:36px 0">${esc(emptyMsg)}</td></tr>`;
        } else {
            tb.innerHTML = filtered.map(({ it, idx }) => {
                const isOk = Number(it.state) === 1;
                const checked = !!(it.share_code && S.sh.selected.has(it.share_code));
                const skipOn = Number(it.skip_login_state) === 1;
                const skipHtml = skipOn
                    ? `<span class="sh-dot ok">已开启</span>`
                    : `<span class="sh-dot exp">未开启</span>`;
                const recvTxt = it.receive_limit > 0
                    ? `${fmtNum(it.receive_count)}/${fmtNum(it.receive_limit)} 次`
                    : `${fmtNum(it.receive_count)} 次`;
                const expTxt = (Number(it.expire_time) < 0 || String(it.duration) === "-1")
                    ? "长期"
                    : fmtYmd(it.expire_time);
                const codeHint = it.receive_code ? `访问码：${it.receive_code}` : "无访问码";
                return `<tr class="${checked ? "sel" : ""}">
                    <td class="drv-col-chk"><input type="checkbox" data-shchk="${esc(it.share_code)}" ${checked ? "checked" : ""} ${it.share_code ? "" : "disabled"}></td>
                    <td><div class="rb-name-cell">${fileIconHtml(it.title, it.is_dir)}<button class="sh-title-btn" type="button" data-shact="detail" data-idx="${idx}" title="点击查看分享详情 · ${esc(it.title)}（${esc(codeHint)}）">${esc(it.title || it.share_code)}</button></div></td>
                    <td class="nowrap">${shareStateHtml(it)}</td>
                    <td class="nowrap">${skipHtml}</td>
                    <td class="nowrap mono hint">${esc(recvTxt)}</td>
                    <td class="nowrap mono hint">${esc(expTxt)}</td>
                    <td class="nowrap mono hint">${it.create_time > 0 ? esc(fmtYmdHm(it.create_time)) : "—"}</td>
                    <td class="num mono">${it.size > 0 ? esc(fmtBytes(it.size)) : "—"}</td>
                    <td class="nowrap" style="text-align:right">
                        <div class="rb-row-acts">
                            <button class="rb-row-btn" type="button" data-shact="detail" data-idx="${idx}" title="查看与编辑分享详情">详情</button>
                            <button class="rb-row-btn" type="button" data-shact="copy" data-idx="${idx}" title="复制完整分享链接与访问码">复制</button>
                            ${isOk ? `<button class="rb-row-btn danger" type="button" data-shact="cancel" data-idx="${idx}" title="取消分享（原文件保留）">取消</button>` : ""}
                        </div>
                    </td>
                </tr>`;
            }).join("");
        }

        const tp = Math.max(1, Math.ceil(S.sh.total / S.sh.limit));
        const totEl = $("#shTotalText");
        if (totEl) totEl.textContent = `共 ${fmtNum(S.sh.total)} 条`;
        syncPageSizeSelect($("#shPageSize"), S.sh.limit, (n) => `每页 ${n} 条`);
        renderPager($("#shPages"), S.sh.page, tp, "data-shpg", "shGoInp");
    }

    async function loadMyShares({ silent = false, force = false, _retried = false } = {}) {
        const seq = ++S.sh.seq;
        const reqAcc = S.accKey;
        S.sh.loading = true;
        if (!silent && !S.sh.items.length) renderShareSkeleton();
        const ban = $("#shBanner");
        if (ban) ban.innerHTML = "";
        try {
            const offset = (S.sh.page - 1) * S.sh.limit;
            const r = await post("share/my", {
                offset,
                limit: S.sh.limit,
                filter: S.sh.statusFilter,
                with_counts: true,
                ...(force ? { force: true } : {}),
            });
            if (seq !== S.sh.seq || reqAcc !== S.accKey) return false;
            S.sh.items = Array.isArray(r.items) ? r.items : [];
            S.sh.total = Number(r.count || 0);
            S.sh.counts = r.counts || null;
            const tp = Math.max(1, Math.ceil(S.sh.total / S.sh.limit));
            if (!_retried && S.sh.page > 1 && (S.sh.page > tp || S.sh.items.length === 0)) {
                S.sh.page = Math.max(1, Math.min(S.sh.page - 1, tp));
                return loadMyShares({ silent: true, force, _retried: true });
            }
            S.sh.loading = false;
            S.sh.loadedAt = Date.now();
            snapshotCurrentAcc();
            if (S.sh.page === 1 && S.sh.statusFilter === "all") {
                saveLocalSnap(reqAcc, "share", {
                    limit: S.sh.limit, total: S.sh.total, counts: S.sh.counts, items: S.sh.items,
                });
            }
            renderShareTable();
            if (S.sh.detailCode && $("#shDetailModal") && $("#shDetailModal").classList.contains("show")) {
                renderShareDetailModal();
            }
            return true;
        } catch (e) {
            if (seq !== S.sh.seq || reqAcc !== S.accKey) return false;
            S.sh.loading = false;
            if (ban) {
                ban.innerHTML = `<div class="rb-banner warn"><div class="rb-banner-l">${ic("shield")}<span>读取我的分享列表失败：${esc(e.message)}</span></div></div>`;
            }
            renderShareTable();
            return false;
        }
    }

    async function runShareUpdate(codes, payload, { confirmTitle, confirmHtml, confirmOk } = {}) {
        const list = (Array.isArray(codes) ? codes : [codes]).filter(Boolean);
        if (!list.length) return null;
        if (confirmTitle) {
            const ok = await confirmDlg(confirmTitle, confirmHtml || "", { ok: confirmOk || "确定" });
            if (!ok) return null;
        }
        try {
            const body = { ...payload };
            if (list.length === 1) body.share_code = list[0];
            else body.share_codes = list;
            const r = await post("share/update", body);
            const okStat = r.status === "updated" || r.status === "cancelled";
            toast(r.message || (okStat ? "操作成功" : "操作失败"), okStat ? "ok" : "err");
            if (okStat && payload.action === "cancel") {
                list.forEach((sc) => S.sh.selected.delete(sc));
            }
            await loadMyShares({ silent: true, force: true });
            return r;
        } catch (e) {
            toast(e.message, "err");
            return null;
        }
    }

    // ---------------------------------------------------------------- 分享详情弹窗 (#shDetailModal)
    function getDetailShareItem() {
        if (!S.sh.detailCode) return null;
        return (S.sh.items || []).find((x) => x.share_code === S.sh.detailCode) || null;
    }

    function renderShareDetailModal() {
        const it = getDetailShareItem();
        if (!it) {
            $("#shDetailModal")?.classList.remove("show");
            return;
        }
        const isOk = Number(it.state) === 1;
        const setTxt = (id, v) => { const el = $(id); if (el) el.textContent = v; };
        setTxt("#shDetTitle", it.title || it.share_code);
        setTxt("#shDetSize", it.size > 0 ? fmtBytes(it.size) : "—");
        setTxt("#shDetUrl", it.share_url || `https://115cdn.com/s/${it.share_code}`);
        setTxt("#shDetCmd", formatShareCommand(it));
        const isPerm = Number(it.expire_time) < 0 || String(it.duration) === "-1";
        setTxt("#shDetExpire", isPerm ? "永久有效" : fmtYmd(it.expire_time));

        setTxt("#shDetRc", it.receive_code || "无（公开访问）");
        setTxt("#shDetAutoRenew", Number(it.auto_renewal) === 1 ? "开启" : "关闭");
        setTxt("#shDetAutoFill", Number(it.auto_fill_recvcode) === 1 ? "开启" : "关闭");
        setTxt("#shDetDuration", isPerm ? "长期" : `${it.duration} 天`);

        const recvTxt = it.receive_limit > 0
            ? `${fmtNum(it.receive_count)} 次（上限 ${fmtNum(it.receive_limit)} 次）`
            : `${fmtNum(it.receive_count)} 次`;
        setTxt("#shDetRecvCnt", recvTxt);
        setTxt("#shDetRecvUsers", `${fmtNum(it.receive_user_nums || 0)} 人`);

        const skipOn = Number(it.skip_login_state) === 1;
        setTxt("#shDetSkipState", skipOn ? "开启" : "关闭");
        const skipBtn = $("#shDetSkipToggleBtn");
        if (skipBtn) {
            skipBtn.textContent = skipOn ? "关闭免登录下载" : "开启免登录下载";
            skipBtn.disabled = !isOk;
        }

        const editBtn = $("#shDetEditToggle");
        if (editBtn) {
            editBtn.style.display = isOk ? "" : "none";
            editBtn.textContent = S.sh.detailEditing ? "收起" : "编辑";
        }
        const resetBtn = $("#shDetResetRecvBtn");
        if (resetBtn) resetBtn.style.display = isOk ? "" : "none";

        const viewBox = $("#shDetCfgView");
        const editBox = $("#shDetCfgEdit");
        if (viewBox) viewBox.style.display = S.sh.detailEditing ? "none" : "";
        if (editBox) editBox.style.display = S.sh.detailEditing ? "" : "none";
    }

    function openShareDetailModal(it) {
        if (!it || !it.share_code) return;
        S.sh.detailCode = it.share_code;
        S.sh.detailEditing = false;
        renderShareDetailModal();
        $("#shDetailModal")?.classList.add("show");
    }

    function fillDetailEditForm() {
        const it = getDetailShareItem();
        if (!it) return;
        if ($("#shDetEditRc")) $("#shDetEditRc").value = it.receive_code || "";
        if ($("#shDetEditRenew")) $("#shDetEditRenew").checked = Number(it.auto_renewal) === 1;
        if ($("#shDetEditFill")) $("#shDetEditFill").checked = Number(it.auto_fill_recvcode) === 1;
        const durSel = $("#shDetEditDur");
        if (durSel) {
            durSel.querySelectorAll('option[data-dyn="1"]').forEach((o) => o.remove());
            const v = (it.duration !== undefined && it.duration !== null && String(it.duration) !== "") ? String(it.duration) : "-1";
            if (!Array.from(durSel.options).some((o) => o.value === v)) {
                const opt = document.createElement("option");
                opt.value = v;
                opt.dataset.dyn = "1";
                opt.textContent = v === "-1" ? "长期" : `${v} 天（当前）`;
                durSel.appendChild(opt);
            }
            durSel.value = v;
        }
    }

    function randomCode4() {
        const chars = "abcdefghjkmnpqrstuvwxyz23456789";
        let out = "";
        if (window.crypto && typeof window.crypto.getRandomValues === "function") {
            const buf = new Uint32Array(4);
            window.crypto.getRandomValues(buf);
            for (let i = 0; i < 4; i++) out += chars[buf[i] % chars.length];
            return out;
        }
        for (let i = 0; i < 4; i++) out += chars[Math.floor(Math.random() * chars.length)];
        return out;
    }

    // ---------------------------------------------------------------- 变更访问码弹窗 (#shCodeModal)
    function openCodeModal(items) {
        const active = items.filter((it) => Number(it.state) === 1 && it.share_code);
        if (!active.length) {
            toast("请选择状态为「正常」的分享链接", "warn");
            return;
        }
        S.sh.codeModalCodes = active.map((it) => it.share_code);
        const sub = $("#shCodeSub");
        if (sub) {
            sub.textContent = active.length === 1
                ? `为「${active[0].title || active[0].share_code}」变更访问码`
                : `批量为已选的 ${active.length} 条正常分享变更访问码`;
        }
        const curRc = active.length === 1 ? (active[0].receive_code || "") : "";
        const inp = $("#shCodeValInp");
        if (inp) {
            inp.value = curRc;
            inp.disabled = false;
        }
        const rCustom = document.querySelector('input[name="shCodeMode"][value="custom"]');
        if (rCustom) rCustom.checked = true;
        $("#shCodeModal")?.classList.add("show");
        if (inp) setTimeout(() => inp.focus(), 60);
    }

    // ---------------------------------------------------------------- 接收 115 分享弹窗 (#shRecvModal)
    function chosenShareIds(st) {
        if (!st || !st.picked) return [];
        return [...st.picked]
            .filter(([, anc]) => !anc.some((a) => st.picked.has(a)))
            .map(([id]) => id);
    }

    function renderShareRecvModal() {
        const st = S.sh.recv;
        const errBox = $("#shErrBox");
        const brow = $("#shBrowser");
        const resBox = $("#shSubmitRes");
        const statEl = $("#shPickedStat");
        const subBtn = $("#shSubmitBtn");

        if (errBox) {
            if (st && st.error) {
                errBox.style.display = "";
                errBox.innerHTML = `<div class="rb-banner-l">${ic("shield")}<span>${esc(st.error)}</span></div>`;
            } else {
                errBox.style.display = "none";
                errBox.innerHTML = "";
            }
        }

        if (!st || !st.loaded) {
            if (brow) brow.style.display = "none";
            if (resBox) resBox.style.display = "none";
            if (statEl) statEl.textContent = "请先粘贴分享链接并点击「读取内容」";
            if (subBtn) subBtn.disabled = true;
            return;
        }

        if (brow) brow.style.display = "";
        const titleEl = $("#shTitleTxt");
        if (titleEl) titleEl.textContent = st.title || `分享 ${st.code}`;
        const ownEl = $("#shOwnBadge");
        if (ownEl) ownEl.style.display = st.own ? "" : "none";

        const nodes = [{ cid: "0", name: "根目录" }, ...st.crumbs];
        $("#shCrumb").innerHTML = nodes.map((n, i) =>
            `${i ? '<span class="sep">/</span>' : ""}<button type="button" data-shcid="${esc(n.cid)}">${esc(n.name)}</button>`
        ).join("");

        const covered = st.crumbs.some((n) => st.picked.has(n.cid));
        const rowsHtml = st.items.map((it, j) => {
            const checked = covered || st.picked.has(it.id);
            return `<div class="drv-mv-row sh-item-row">
                <input type="checkbox" data-shpick="${j}" ${checked ? "checked" : ""} ${covered || st.own ? "disabled" : ""}>
                <span class="sh-item-name ${it.is_dir ? "dir" : ""}" ${it.is_dir ? `data-shopen="${j}"` : ""} title="${esc(it.name)}">
                    ${ic(it.is_dir ? "folder" : "file")}<span>${esc(it.name)}</span>
                </span>
                <span class="sh-item-sz">${it.is_dir ? "" : esc(fmtBytes(it.size))}</span>
            </div>`;
        }).join("");
        $("#shFileList").innerHTML = rowsHtml || `<div class="empty" style="padding:20px 0">此目录为空</div>`;

        const selAll = $("#shSelAllChk");
        if (selAll) {
            const allChecked = st.items.length > 0 && (covered || st.items.every((it) => st.picked.has(it.id)));
            selAll.checked = allChecked;
            selAll.disabled = covered || st.own || !st.items.length;
        }

        const moreWrap = $("#shMoreWrap");
        const moreBtn = $("#shMoreBtn");
        if (moreWrap && moreBtn) {
            moreWrap.style.display = st.more ? "" : "none";
            moreBtn.textContent = `加载更多（已显示 ${st.items.length} / ${st.count}）`;
        }

        const ids = chosenShareIds(st);
        if (statEl) {
            statEl.textContent = st.own
                ? "这是当前账号自己创建的分享，无需转存"
                : (ids.length ? `已勾选 ${ids.length} 项待转存` : "请勾选要转存的文件或文件夹");
        }
        if (subBtn) subBtn.disabled = st.own || ids.length === 0;

        if (resBox) {
            if (st.result) {
                const r = st.result;
                const redo = r.status === "unknown" || r.repeat;
                const jump = (r.status === "added" || r.status === "exists") && S.target && S.target.cid;
                resBox.style.display = "";
                resBox.innerHTML = `<div class="lk-res-row">
                    <span>${badge(RESULT_META[r.status] || ["未知", "b-gray"])} <span class="hint">${esc(r.message || "")}</span></span>
                    <span style="display:inline-flex;gap:6px;flex:none">
                        ${jump ? `<button class="btn btn-ghost btn-xs" type="button" id="shJumpTargetBtn">查看目标目录</button>` : ""}
                        ${redo ? `<button class="btn btn-ghost btn-xs" type="button" id="shRedoBtn">已核对，重新提交</button>` : ""}
                    </span>
                </div>`;
            } else {
                resBox.style.display = "none";
                resBox.innerHTML = "";
            }
        }
    }

    async function loadShareDir(cid, more) {
        const st = S.sh.recv;
        if (!st || !st.code) return;
        const seq = ++st.seq;
        st.error = "";
        const btn = $("#shLoadBtn");
        if (btn) btn.disabled = true;
        try {
            const r = await post("share/list", {
                share_code: st.code,
                receive_code: st.rc,
                cid: String(cid || "0"),
                offset: more ? st.next : 0,
            });
            if (seq !== st.seq) return;
            if (!more) {
                const at = st.crumbs.findIndex((n) => n.cid === String(cid));
                if (String(cid) === "0") st.crumbs = [];
                else if (at >= 0) st.crumbs = st.crumbs.slice(0, at + 1);
                else st.crumbs.push({ cid: String(cid), name: (st.items.find((x) => x.id === String(cid)) || {}).name || String(cid) });
            }
            st.items = [...(more ? st.items : []), ...(r.items || [])];
            Object.assign(st, {
                loaded: true,
                title: r.title || "",
                own: !!r.own,
                next: Number(r.next_offset || st.items.length),
                more: !!r.has_more,
                count: Number(r.count || st.items.length),
                error: "",
            });
            // 首次读取根目录（非自有分享且未超单次转存上限）时自动默认全选，省去手动勾选步骤
            if (!more && String(cid || "0") === "0" && !st.own && st.picked.size === 0 && st.items.length > 0 && st.items.length <= 500) {
                st.items.forEach((it) => st.picked.set(it.id, []));
            }
        } catch (e) {
            if (seq !== st.seq) return;
            st.error = e.message;
        } finally {
            if (btn) btn.disabled = false;
            renderShareRecvModal();
        }
    }

    async function parseAndLoadShare() {
        const raw = ($("#shUrlInput") ? $("#shUrlInput").value : "").trim();
        const manualRc = ($("#shCodeInput") ? $("#shCodeInput").value : "").trim();
        if (!raw) {
            toast("请粘贴 115 分享链接", "warn");
            return;
        }
        try {
            const { items } = await post("parse", { text: raw });
            const sh = items.find((x) => x.kind === "share");
            if (!sh) {
                const off = items.find((x) => x.kind === "offline");
                toast(off ? "这是离线下载链接，请使用「云下载 → 添加云下载」" : "未识别到有效的 115 分享链接", "warn");
                return;
            }
            const rc = manualRc || sh.receive_code || "";
            if ($("#shCodeInput") && !manualRc && rc) $("#shCodeInput").value = rc;
            S.sh.recv = {
                code: sh.share_code,
                rc,
                title: "",
                own: false,
                crumbs: [],
                items: [],
                picked: new Map(),
                next: 0,
                more: false,
                count: 0,
                loaded: false,
                error: "",
                result: null,
                seq: 0,
            };
            await loadShareDir("0", false);
        } catch (e) {
            toast(e.message, "err");
        }
    }

    async function submitShareReceive(resubmit) {
        const st = S.sh.recv;
        if (!st || !st.loaded || st.own) return;
        const ids = chosenShareIds(st);
        if (!ids.length) {
            toast("请先勾选要转存的内容", "warn");
            return;
        }
        const t = await confirmSave("转存 115 分享内容", ids.length);
        if (!t) return;
        const btn = $("#shSubmitBtn");
        if (btn) btn.disabled = true;
        try {
            const results = await submitApi("share/receive", {
                cid: t.cid,
                path: t.path,
                share_code: st.code,
                receive_code: st.rc,
                ids,
                resubmit: !!resubmit,
            });
            if (results && results[0]) {
                st.result = results[0];
                if (results[0].status === "added") {
                    S.rc.loadedAt = 0;
                    toast(results[0].message, "ok");
                }
                renderShareRecvModal();
            }
        } finally {
            renderShareRecvModal();
        }
    }

    async function openShareRecvModal() {
        S.sh.recv = null;
        if ($("#shUrlInput")) $("#shUrlInput").value = "";
        if ($("#shCodeInput")) $("#shCodeInput").value = "";
        renderShareRecvModal();
        $("#shRecvModal").classList.add("show");
        await ensureTargetLoaded();
        const inp = $("#shUrlInput");
        if (inp) setTimeout(() => inp.focus(), 60);
    }

    // ---------------------------------------------------------------- 视图 3：最近接收 (#drvRecvPane)
    function visibleReceivedEntries() {
        const items = S.rc.items || [];
        const q = String(S.rc.filterText || "").trim().toLowerCase();
        return items.map((it, idx) => ({ it, idx })).filter(({ it }) => {
            if (q && !String(it.name || "").toLowerCase().includes(q) && !String(it.parent_name || "").toLowerCase().includes(q)) return false;
            return true;
        });
    }

    function renderReceivedBatchBar() {
        const pageIds = new Set((S.rc.items || []).map((it) => it.id).filter(Boolean));
        for (const id of Array.from(S.rc.selected)) {
            if (!pageIds.has(id)) S.rc.selected.delete(id);
        }
        const vis = visibleReceivedEntries();
        const selCount = S.rc.selected.size;
        const headNorm = $("#rcHeadNormal");
        const batchBar = $("#rcBatchBar");
        if (headNorm) headNorm.style.display = selCount > 0 ? "none" : "";
        if (batchBar) batchBar.style.display = selCount > 0 ? "" : "none";
        const delBtn = $("#rcBatchDelBtn");
        if (delBtn) delBtn.textContent = `删除选中项(${selCount})`;

        const chkAll = $("#rcChkAll");
        if (chkAll) {
            const selectable = vis.filter(({ it }) => !!it.id);
            const allOn = selectable.length > 0 && selectable.every(({ it }) => S.rc.selected.has(it.id));
            const someOn = selectable.some(({ it }) => S.rc.selected.has(it.id));
            chkAll.checked = allOn;
            chkAll.indeterminate = !allOn && someOn;
            chkAll.disabled = selectable.length === 0;
        }
    }

    function renderReceivedSkeleton() {
        const tb = $("#rcTbody");
        if (!tb || renderGridSkeletonIfNeeded("received", "#rcGridWrap", tb)) return;
        let html = "";
        for (let i = 0; i < 7; i++) {
            html += `<tr class="drv-skel">
                <td><span class="sk" style="width:16px"></span></td>
                <td><span class="sk" style="width:${48 + ((i * 17) % 34)}%"></span></td>
                <td><span class="sk" style="width:54px"></span></td>
                <td class="num"><span class="sk" style="width:66px"></span></td>
                <td><span class="sk" style="width:86px"></span></td>
                <td><span class="sk" style="width:92px"></span></td>
                <td><span class="sk" style="width:92px"></span></td>
            </tr>`;
        }
        tb.innerHTML = html;
    }

    function closeReceivedInspector() {
        if (!S.rc.insOpen) return;
        S.rc.insOpen = false;
        S.rc.insSeq++;
        $("#drvInspector")?.classList.remove("show");
        $("#drvShell")?.classList.remove("ins-open");
        $("#rcInfoToggleBtn")?.classList.remove("on");
    }

    function rcInfoBase() {
        return S.kind === "p115" ? `/api/p115/${S.p115Id}/info` : "/api/drive/info";
    }

    async function openReceivedInspector(it, { force = false } = {}) {
        if (!it) {
            closeReceivedInspector();
            return;
        }
        S.rc.focusId = it.id || "";
        S.rc.insOpen = true;
        const seq = ++S.rc.insSeq;
        const reqAcc = S.accKey;
        $("#drvInspector")?.classList.add("show");
        $("#drvShell")?.classList.add("ins-open");
        $("#rcInfoToggleBtn")?.classList.add("on");
        renderReceivedTable();

        const titleEl = $("#drvInsTitle");
        const iconEl = $("#drvInsIcon");
        const bodyEl = $("#drvInsBody");
        if (titleEl) {
            const kindLbl = it.is_dir ? "已选中 1 个文件夹" : (it.file_category === 2 ? "已选中 1 组接收文件" : "已选中 1 个文件");
            titleEl.textContent = kindLbl;
        }
        if (iconEl) {
            iconEl.innerHTML = it.file_category === 2 ? ic("folders") : ic(it.is_dir ? "folder" : "file");
        }

        const renderBody = (info, parentInfo, loading) => {
            if (!bodyEl || seq !== S.rc.insSeq) return;
            const heroCls = it.is_dir ? "dir" : (it.file_category === 2 ? "pack" : "");
            const heroIc = it.file_category === 2 ? ic("folders") : ic(it.is_dir ? "folder" : "file");
            const typeTxt = it.is_dir ? "文件夹" : (it.file_category === 2 ? "批量接收" : "文件");
            const sizeVal = (info && info.size > 0) ? info.size : it.size;
            const sizeTxt = sizeVal > 0 ? fmtBytes(sizeVal) : "—";
            const cntRow = (info && it.is_dir)
                ? `<div class="rc-ins-k">包含：</div><div class="rc-ins-v">文件夹 ${fmtNum(info.folder_count || 0)}，文件 ${fmtNum(info.file_count || 0)}</div>`
                : (loading && it.is_dir && it.file_id ? `<div class="rc-ins-k">包含：</div><div class="rc-ins-v hint">统计读取中…</div>` : "");
            const ctime = (info && info.ctime) || it.create_time;
            const mtime = (info && info.mtime) || it.create_time;
            const otime = (info && info.open_time) || 0;

            // 拼装完整可点击路径链（优先 info.paths，其次 parentInfo.paths + parent）
            let chain = [];
            if (info && Array.isArray(info.paths) && info.paths.length) {
                chain = info.paths.filter((n) => n && n.cid && String(n.cid) !== "0");
            } else if (parentInfo && Array.isArray(parentInfo.paths)) {
                chain = parentInfo.paths.filter((n) => n && n.cid && String(n.cid) !== "0");
                if (it.parent_id && it.parent_id !== "0" && !chain.some((n) => String(n.cid) === String(it.parent_id))) {
                    chain.push({ cid: it.parent_id, name: parentInfo.name || it.parent_name || it.parent_id });
                }
            } else if (it.parent_id && it.parent_id !== "0") {
                chain = [{ cid: it.parent_id, name: it.parent_name || `目录 ${it.parent_id}` }];
            }
            const pathHtml = `<div class="rc-ins-path"><button type="button" data-rcjump="0">根目录</button>` +
                chain.map((n) => `<span class="sep">/</span><button type="button" data-rcjump="${esc(n.cid)}">${esc(n.name)}</button>`).join("") +
                `</div>`;

            const targetCid = (it.is_dir && it.file_id && it.file_id !== "0") ? it.file_id : "";
            const parentCid = (it.parent_id && it.parent_id !== "0") ? it.parent_id : "";

            bodyEl.innerHTML = `
                <div class="rc-ins-hero">
                    <div class="rc-ins-hero-ic ${heroCls}">${heroIc}</div>
                    <div class="rc-ins-hero-name">${esc(it.name)}</div>
                </div>
                <div class="rc-ins-kv">
                    <div class="rc-ins-k">类型：</div><div class="rc-ins-v">${esc(typeTxt)}</div>
                    <div class="rc-ins-k">大小：</div><div class="rc-ins-v mono">${esc(sizeTxt)}</div>
                    ${cntRow}
                    <div class="rc-ins-k">接收日期：</div><div class="rc-ins-v mono">${it.create_time > 0 ? esc(fmtYmdHm(it.create_time)) : "—"}</div>
                    ${ctime ? `<div class="rc-ins-k">创建时间：</div><div class="rc-ins-v mono">${esc(fmtYmdHm(ctime))}</div>` : ""}
                    ${mtime ? `<div class="rc-ins-k">修改时间：</div><div class="rc-ins-v mono">${esc(fmtYmdHm(mtime))}</div>` : ""}
                    ${otime ? `<div class="rc-ins-k">上次打开：</div><div class="rc-ins-v mono">${esc(fmtYmdHm(otime))}</div>` : ""}
                    <div class="rc-ins-k">位置：</div><div class="rc-ins-v">${pathHtml}</div>
                </div>
                <div class="rc-ins-acts">
                    ${targetCid ? `<button class="btn btn-primary btn-xs" type="button" data-rcjump="${esc(targetCid)}">${ic("folder")}打开文件夹</button>` : ""}
                    ${parentCid ? `<button class="btn ${targetCid ? "btn-ghost" : "btn-primary"} btn-xs" type="button" data-rcjump="${esc(parentCid)}">${ic("folders")}打开所在目录</button>` : ""}
                </div>
            `;
        };

        const queryFid = (it.file_id && it.file_id !== "0") ? it.file_id : "";
        const queryPid = (!queryFid && it.parent_id && it.parent_id !== "0") ? it.parent_id : "";
        const cacheKey = `${S.accKey}:${queryFid || ("p:" + queryPid)}`;

        if (!force && (queryFid || queryPid) && S.rc.insCache.has(cacheKey)) {
            const cached = S.rc.insCache.get(cacheKey);
            renderBody(queryFid ? cached : null, queryPid ? cached : null, false);
            return;
        }
        renderBody(null, null, !!(queryFid || queryPid));
        if (!queryFid && !queryPid) return;
        try {
            const fidParam = queryFid || queryPid;
            const r = await api(`${rcInfoBase()}?fid=${encodeURIComponent(fidParam)}${force ? "&force=1" : ""}`);
            if (seq !== S.rc.insSeq || reqAcc !== S.accKey) return;
            const info = r && r.info ? r.info : r;
            S.rc.insCache.set(cacheKey, info);
            renderBody(queryFid ? info : null, queryPid ? info : null, false);
        } catch (_) {
            if (seq !== S.rc.insSeq || reqAcc !== S.accKey) return;
            renderBody(null, null, false);
        }
    }

    function renderReceivedTable() {
        const accB = $("#rcAccBadge");
        if (accB) accB.textContent = S.accLabel;
        const cEl = $("#rcCountText");
        if (cEl) cEl.textContent = `共 ${fmtNum(S.rc.total)} 条`;

        const filtered = visibleReceivedEntries();
        renderReceivedBatchBar();

        const tb = $("#rcTbody");
        if (!tb) return;
        syncLinksViewChrome("received");
        const emptyMsg = S.rc.items.length ? "当前过滤条件下无匹配记录" : "暂无最近接收记录";
        const V = window.HubViews;
        if (V && V.getSpecialMode("received") === "grid") {
            tb.innerHTML = "";
            V.renderReceivedGrid($("#rcGridWrap"), {
                entries: filtered,
                emptyMsg,
                selected: S.rc.selected,
                focusId: S.rc.focusId,
                insOpen: S.rc.insOpen,
                size: V.getSpecialSize(),
                fmtYmd,
            });
        } else if (!filtered.length) {
            tb.innerHTML = `<tr><td colspan="7" class="empty" style="padding:36px 0">${esc(emptyMsg)}</td></tr>`;
        } else {
            tb.innerHTML = filtered.map(({ it, idx }) => {
                const checked = !!(it.id && S.rc.selected.has(it.id));
                const focused = !!(S.rc.insOpen && it.id && S.rc.focusId === it.id);
                const iconHtml = it.file_category === 2
                    ? `<span class="drv-ic archive">${ic("folders")}</span>`
                    : fileIconHtml(it.name, it.is_dir);
                const stateHtml = Number(it.state) === 1
                    ? `<span class="off-status-ok">${ic("checkc")}<span>${esc(it.state_text || "正常")}</span></span>`
                    : `<span class="sh-dot exp">${esc(it.state_text || "已失效")}</span>`;
                const targetCid = (it.is_dir && it.file_id && it.file_id !== "0") ? it.file_id : (it.parent_id || "");
                const canJumpParent = !!(it.parent_id && it.parent_id !== "0");
                const locHtml = canJumpParent
                    ? `<button class="rb-origin-link" type="button" data-rcact="loc" data-idx="${idx}" title="打开所在目录：${esc(it.parent_name || it.parent_id)}">${esc(it.parent_name || "目录 " + it.parent_id)}</button>`
                    : `<span class="rb-origin-muted">${esc(it.parent_name || "—")}</span>`;
                const nameHtml = targetCid
                    ? `<button class="sh-title-btn" type="button" data-rcact="open" data-idx="${idx}" title="点击跳转至${it.is_dir ? "该文件夹" : "所在目录"} · ${esc(it.name)}">${esc(it.name)}</button>`
                    : `<span class="rb-name-txt" title="${esc(it.name)}">${esc(it.name)}</span>`;
                return `<tr class="${checked ? "sel" : ""} ${focused ? "focus" : ""}" data-rcrow="${idx}">
                    <td class="drv-col-chk"><input type="checkbox" data-rcchk="${esc(it.id)}" ${checked ? "checked" : ""} ${it.id ? "" : "disabled"}></td>
                    <td><div class="rb-name-cell">${iconHtml}${nameHtml}</div></td>
                    <td class="nowrap">${stateHtml}</td>
                    <td class="num mono">${it.size > 0 ? esc(fmtBytes(it.size)) : "—"}</td>
                    <td class="nowrap mono hint">${it.create_time > 0 ? esc(fmtYmd(it.create_time)) : "—"}</td>
                    <td class="nowrap">${locHtml}</td>
                    <td class="nowrap" style="text-align:right">
                        <div class="rb-row-acts">
                            <button class="rb-row-btn" type="button" data-rcact="info" data-idx="${idx}" title="在右侧属性栏查看详情">属性</button>
                            <button class="rb-row-btn danger" type="button" data-rcact="del" data-idx="${idx}" title="仅删除接收历史记录，保留网盘文件">删除</button>
                        </div>
                    </td>
                </tr>`;
            }).join("");
        }

        const tp = Math.max(1, Math.ceil(S.rc.total / S.rc.limit));
        const totEl = $("#rcTotalText");
        if (totEl) totEl.textContent = `共 ${fmtNum(S.rc.total)} 条`;
        syncPageSizeSelect($("#rcPageSize"), S.rc.limit, (n) => `每页 ${n} 条`);
        renderPager($("#rcPages"), S.rc.page, tp, "data-rcpg", "rcGoInp");
    }

    async function loadReceived({ silent = false, force = false, _retried = false } = {}) {
        const seq = ++S.rc.seq;
        const reqAcc = S.accKey;
        S.rc.loading = true;
        if (!silent && !S.rc.items.length) renderReceivedSkeleton();
        const ban = $("#rcBanner");
        if (ban) ban.innerHTML = "";
        try {
            const offset = (S.rc.page - 1) * S.rc.limit;
            const r = await post("received/list", { offset, limit: S.rc.limit, ...(force ? { force: true } : {}) });
            if (seq !== S.rc.seq || reqAcc !== S.accKey) return false;
            S.rc.items = Array.isArray(r.items) ? r.items : [];
            S.rc.total = Number(r.count || 0);
            const tp = Math.max(1, Math.ceil(S.rc.total / S.rc.limit));
            if (!_retried && S.rc.page > 1 && (S.rc.page > tp || S.rc.items.length === 0)) {
                S.rc.page = Math.max(1, Math.min(S.rc.page - 1, tp));
                return loadReceived({ silent: true, force, _retried: true });
            }
            S.rc.loading = false;
            S.rc.loadedAt = Date.now();
            snapshotCurrentAcc();
            if (S.rc.page === 1) {
                saveLocalSnap(reqAcc, "received", {
                    limit: S.rc.limit, total: S.rc.total, items: S.rc.items,
                });
            }
            renderReceivedTable();
            return true;
        } catch (e) {
            if (seq !== S.rc.seq || reqAcc !== S.accKey) return false;
            S.rc.loading = false;
            if (ban) {
                ban.innerHTML = `<div class="rb-banner warn"><div class="rb-banner-l">${ic("shield")}<span>读取最近接收记录失败：${esc(e.message)}</span></div></div>`;
            }
            renderReceivedTable();
            return false;
        }
    }

    async function removeReceivedItems(list) {
        const ids = list.map((it) => it && it.id).filter(Boolean);
        if (!ids.length) return;
        const bodyHtml = ids.length === 1
            ? `确定删除「<b>${esc(list[0].name)}</b>」的最近接收记录吗？<br><span class="hint">仅清理接收历史记录，不会删除云盘中的原文件。</span>`
            : `确定批量删除选中的 <b>${ids.length}</b> 条最近接收记录吗？<br><span class="hint">仅清理接收历史记录，不会删除云盘中的原文件。</span>`;
        const ok = await confirmDlg("删除接收记录", bodyHtml, { ok: "删除记录" });
        if (!ok) return;
        try {
            const r = await post("received/delete", ids.length === 1 ? { id: ids[0] } : { ids });
            toast(r.message, r.status === "removed" ? "ok" : "err");
            if (r.status === "removed") {
                ids.forEach((x) => S.rc.selected.delete(x));
            }
        } catch (e) {
            toast(e.message, "err");
        }
        loadReceived({ silent: true, force: true });
    }

    // ---------------------------------------------------------------- 模式切换与生命周期
    function open(mode, opts) {
        opts = opts || {};
        const nextMode = mode === "share" ? "share" : (mode === "received" ? "received" : "offline");
        const nextKind = opts.kind === "p115" ? "p115" : "115";
        const nextPid = nextKind === "p115" ? Number(opts.p115Id || 0) : 0;
        const nextAccKey = nextKind === "p115" ? `p115:${nextPid}` : "115";
        const nextLabel = resolveAccountLabel(nextKind, nextPid, opts.label);

        if (window.HubRecycle && typeof window.HubRecycle.close === "function") {
            window.HubRecycle.close();
        }
        if (window.HubDrive && typeof window.HubDrive.closeInspector === "function") {
            window.HubDrive.closeInspector();
        }
        if (nextMode !== "received") closeReceivedInspector();
        stopPoll();

        if (S.accKey !== nextAccKey) {
            snapshotCurrentAcc();
            ++S.off.seq;
            ++S.sh.seq;
            ++S.rc.seq;
            const nextDirSeq = (S.dir.seq || 0) + 1;
            S.kind = nextKind;
            S.p115Id = nextPid;
            S.accKey = nextAccKey;
            S.apiBase = nextKind === "p115" ? `/api/p115/${nextPid}/links` : "/api/links";
            S.dirsBase = nextKind === "p115" ? `/api/p115/${nextPid}/dirs` : "/api/drive/dirs";
            S.target = null;
            S.recent = loadRecentForCurrent();
            S.dir = { cid: "0", path: [], items: [], count: 0, loading: false, seq: nextDirSeq };
            const cached = S.accCache.get(nextAccKey);
            S.off.page = cached ? cached.off.page : 1;
            S.off.pageCount = cached ? cached.off.pageCount : 1;
            S.off.tasks = cached ? cached.off.tasks : [];
            S.off.count = cached ? cached.off.count : 0;
            S.off.counts = cached ? cached.off.counts : null;
            S.off.quota = cached ? cached.off.quota : null;
            S.off.quotaTotal = cached ? cached.off.quotaTotal : null;
            S.off.statusFilter = cached ? cached.off.statusFilter : "all";
            S.off.loadedAt = cached ? cached.off.loadedAt : 0;
            S.off.selected.clear();
            S.off.filterText = "";
            if ($("#offFilterInp")) $("#offFilterInp").value = "";
            if ($("#offFilterClr")) $("#offFilterClr").style.display = "none";
            S.sh.page = cached ? cached.sh.page : 1;
            S.sh.items = cached ? cached.sh.items : [];
            S.sh.total = cached ? cached.sh.total : 0;
            S.sh.counts = cached ? cached.sh.counts : null;
            S.sh.statusFilter = cached ? cached.sh.statusFilter : "all";
            S.sh.loadedAt = cached ? cached.sh.loadedAt : 0;
            S.sh.selected.clear();
            S.sh.filterText = "";
            if ($("#shFilterInp")) $("#shFilterInp").value = "";
            if ($("#shFilterClr")) $("#shFilterClr").style.display = "none";
            S.rc.page = cached ? cached.rc.page : 1;
            S.rc.items = cached ? cached.rc.items : [];
            S.rc.total = cached ? cached.rc.total : 0;
            S.rc.loadedAt = cached ? cached.rc.loadedAt : 0;
            S.rc.selected.clear();
            S.rc.focusId = "";
            S.rc.insCache.clear();
            closeReceivedInspector();
            S.rc.filterText = "";
            if ($("#rcFilterInp")) $("#rcFilterInp").value = "";
            if ($("#rcFilterClr")) $("#rcFilterClr").style.display = "none";
        } else if (!S.recent.length) {
            S.recent = loadRecentForCurrent();
        }
        S.accLabel = nextLabel;
        S.mode = nextMode;

        const shell = $("#drvShell");
        if (shell) {
            shell.classList.toggle("mode-offline", nextMode === "offline");
            shell.classList.toggle("mode-share", nextMode === "share");
            shell.classList.toggle("mode-received", nextMode === "received");
        }
        if (window.HubDrive && typeof window.HubDrive.highlightShortcut === "function") {
            window.HubDrive.highlightShortcut();
        }
        if (!opts.fromHash) {
            const h = nextKind === "p115"
                ? `#drive/${nextMode}/p/${nextPid}`
                : `#drive/${nextMode}`;
            if (location.hash !== h) history.replaceState(null, "", h);
            if (H.saveLastRoute) H.saveLastRoute(h.slice(1));
        }

        const now = Date.now();
        syncLinksViewChrome(nextMode);
        if (nextMode === "offline") {
            if (S.off.loadedAt > 0) renderOfflineTable();
            if (S.off.loadedAt > 0 && (now - S.off.loadedAt) < 15000) {
                stopPoll();
                S.off.timer = setInterval(() => {
                    if (!document.hidden && S.mode === "offline") loadOfflineTasks({ silent: true });
                }, REFRESH_MS);
            } else {
                refreshOffline({ silent: S.off.loadedAt > 0 });
            }
        } else if (nextMode === "share") {
            let hydratedSnap = false;
            if (!S.sh.loadedAt && S.sh.page === 1 && S.sh.statusFilter === "all") {
                const sn = loadLocalSnap(S.accKey, "share");
                if (sn && sn.limit === S.sh.limit) {
                    S.sh.items = sn.items;
                    S.sh.total = Number(sn.total || 0);
                    S.sh.counts = sn.counts || null;
                    hydratedSnap = true;
                }
            }
            if (S.sh.loadedAt > 0 || hydratedSnap) renderShareTable();
            if (S.sh.loadedAt > 0 && (now - S.sh.loadedAt) < LK_FRESH_MS) return;
            loadMyShares({ silent: S.sh.loadedAt > 0 || hydratedSnap });
        } else {
            let hydratedSnap = false;
            if (!S.rc.loadedAt && S.rc.page === 1) {
                const sn = loadLocalSnap(S.accKey, "received");
                if (sn && sn.limit === S.rc.limit) {
                    S.rc.items = sn.items;
                    S.rc.total = Number(sn.total || 0);
                    hydratedSnap = true;
                }
            }
            if (S.rc.loadedAt > 0 || hydratedSnap) renderReceivedTable();
            if (S.rc.loadedAt > 0 && (now - S.rc.loadedAt) < LK_FRESH_MS) return;
            loadReceived({ silent: S.rc.loadedAt > 0 || hydratedSnap });
        }
    }

    function syncLinksViewChrome(modeKey) {
        const k = modeKey || S.mode;
        if (!k) return;
        const V = window.HubViews;
        const mode = V ? V.getSpecialMode(k) : "list";
        const sz = V ? V.getSpecialSize() : "md";
        const idMap = { offline: "#offGridWrap", share: "#shGridWrap", received: "#rcGridWrap" };
        const gWrap = $(idMap[k]);
        const tblWrap = gWrap ? gWrap.parentElement : null;
        if (tblWrap) tblWrap.classList.toggle("vm-grid", mode === "grid");
        if (gWrap) gWrap.hidden = mode !== "grid";
        if (S.mode === k && V) {
            V.syncViewBar({ mode, size: sz, canColumns: false });
        }
    }

    function setViewMode(mode) {
        if (!S.mode || !window.HubViews) return;
        window.HubViews.setSpecialMode(S.mode, mode);
        rerenderCurrent();
    }

    // 按当前加载状态重绘：首次加载尚未返回时继续显示骨架，不误报为空列表
    function rerenderCurrent() {
        if (!S.mode) return;
        syncLinksViewChrome(S.mode);
        if (S.mode === "offline") {
            if (S.off.loading && !S.off.tasks.length) renderOfflineSkeleton();
            else renderOfflineTable();
        } else if (S.mode === "share") {
            if (S.sh.loading && !S.sh.items.length) renderShareSkeleton();
            else renderShareTable();
        } else if (S.mode === "received") {
            if (S.rc.loading && !S.rc.items.length) renderReceivedSkeleton();
            else renderReceivedTable();
        }
    }

    function setGridSize(sz) {
        if (!window.HubViews) return;
        window.HubViews.setSpecialSize(sz);
        rerenderCurrent();
    }

    function close() {
        if (!S.mode) return;
        closeReceivedInspector();
        S.mode = "";
        stopPoll();
        const shell = $("#drvShell");
        if (shell) {
            shell.classList.remove("mode-offline", "mode-share", "mode-received");
        }
        if (window.HubDrive && window.HubDrive.dual && window.HubDrive.dual.syncViewChrome) {
            window.HubDrive.dual.syncViewChrome();
        }
    }

    function isActive() {
        return !!S.mode;
    }

    function activeMode() {
        return S.mode;
    }

    function refresh() {
        if (S.mode === "offline") return refreshOffline();
        if (S.mode === "share") return loadMyShares({ force: true });
        if (S.mode === "received") return loadReceived({ force: true });
        return Promise.resolve();
    }

    function onLeave() {
        stopPoll();
    }

    // ---------------------------------------------------------------- 事件绑定
    function bindEvents() {
        // 云下载视图
        $("#offAddBtn")?.addEventListener("click", openOfflineAddModal);
        $("#offRefreshBtn")?.addEventListener("click", () => refreshOffline());
        $("#offFilterPills")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-offst]");
            if (!b) return;
            const next = b.dataset.offst || "all";
            if (next === S.off.statusFilter) return;
            S.off.statusFilter = next;
            S.off.page = 1;
            S.off.selected.clear();
            refreshOffline();
        });
        $("#offFilterInp")?.addEventListener("input", (ev) => {
            S.off.filterText = ev.target.value || "";
            const clr = $("#offFilterClr");
            if (clr) clr.style.display = S.off.filterText ? "" : "none";
            renderOfflineTable();
        });
        $("#offFilterClr")?.addEventListener("click", () => {
            S.off.filterText = "";
            if ($("#offFilterInp")) $("#offFilterInp").value = "";
            if ($("#offFilterClr")) $("#offFilterClr").style.display = "none";
            renderOfflineTable();
        });
        $("#offChkAll")?.addEventListener("change", (ev) => {
            const vis = visibleOfflineEntries();
            if (ev.target.checked) {
                vis.forEach(({ t }) => { if (t.info_hash) S.off.selected.add(t.info_hash); });
            } else {
                vis.forEach(({ t }) => { if (t.info_hash) S.off.selected.delete(t.info_hash); });
            }
            renderOfflineTable();
        });
        $("#offBatchClearBtn")?.addEventListener("click", () => {
            S.off.selected.clear();
            renderOfflineTable();
        });
        $("#offBatchDelBtn")?.addEventListener("click", () => {
            const sel = (S.off.tasks || []).filter((t) => t.info_hash && S.off.selected.has(t.info_hash));
            removeOfflineTasks(sel);
        });
        $("#offBatchCopyBtn")?.addEventListener("click", () => {
            const urls = (S.off.tasks || [])
                .filter((t) => t.info_hash && S.off.selected.has(t.info_hash) && t.url)
                .map((t) => t.url);
            if (urls.length) copyWithFeedback(urls.join("\n"), `已复制 ${urls.length} 条下载链接`, { modal: false });
        });
        $("#offTbody")?.addEventListener("change", (ev) => {
            const chk = ev.target.closest("input[data-offchk]");
            if (!chk) return;
            const h = chk.dataset.offchk;
            if (!h) return;
            if (chk.checked) S.off.selected.add(h);
            else S.off.selected.delete(h);
            renderOfflineTable();
        });
        $("#offTbody")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-offact]");
            if (!b) return;
            const t = S.off.tasks[Number(b.dataset.idx)];
            if (!t) return;
            const act = b.dataset.offact;
            if (act === "view" && t.wp_path_id) {
                jumpToAccountDir(t.wp_path_id);
            } else if (act === "copy" && t.url) {
                copyWithFeedback(t.url, "已复制下载链接", { modal: false });
            } else if (act === "del") {
                removeOfflineTasks([t]);
            }
        });
        $("#offPages")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-offpg]");
            if (!b || b.disabled) return;
            S.off.page = Math.max(1, Math.min(S.off.pageCount, Number(b.dataset.offpg || 1)));
            S.off.selected.clear();
            refreshOffline();
        });
        $("#offPages")?.addEventListener("keydown", (ev) => {
            if (ev.key !== "Enter" || !ev.target || ev.target.id !== "offGoInp") return;
            const pg = parseGoPage(ev.target.value, S.off.pageCount);
            if (!pg) return;
            S.off.page = pg;
            S.off.selected.clear();
            refreshOffline();
        });
        $("#offPageSize")?.addEventListener("change", async (ev) => {
            const sel = ev.target;
            let sz = Number(sel.value);
            if (sel.value === "custom") {
                const picked = await promptPageSize({ title: "自定义云下载每页显示数", current: S.off.pageSize, min: 1, max: 200, unit: "个" });
                if (!picked) {
                    syncPageSizeSelect(sel, S.off.pageSize, (n) => `每页 ${n} 个`);
                    return;
                }
                sz = picked;
            }
            if (!Number.isInteger(sz) || sz < 1 || sz > 200) {
                syncPageSizeSelect(sel, S.off.pageSize, (n) => `每页 ${n} 个`);
                return;
            }
            S.off.pageSize = sz;
            try { localStorage.setItem(OFF_PSIZE_KEY, String(sz)); } catch (_) {}
            syncPageSizeSelect(sel, sz, (n) => `每页 ${n} 个`);
            S.off.page = 1;
            S.off.selected.clear();
            refreshOffline();
        });

        // 链接分享视图
        $("#shRecvBtn")?.addEventListener("click", openShareRecvModal);
        $("#shRefreshBtn")?.addEventListener("click", () => loadMyShares({ force: true }));
        $("#shFilterPills")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-shst]");
            if (!b) return;
            const next = b.dataset.shst || "all";
            if (next === S.sh.statusFilter) return;
            S.sh.statusFilter = next;
            S.sh.page = 1;
            S.sh.selected.clear();
            loadMyShares();
        });
        $("#shFilterInp")?.addEventListener("input", (ev) => {
            S.sh.filterText = ev.target.value || "";
            const clr = $("#shFilterClr");
            if (clr) clr.style.display = S.sh.filterText ? "" : "none";
            renderShareTable();
        });
        $("#shFilterClr")?.addEventListener("click", () => {
            S.sh.filterText = "";
            if ($("#shFilterInp")) $("#shFilterInp").value = "";
            if ($("#shFilterClr")) $("#shFilterClr").style.display = "none";
            renderShareTable();
        });
        $("#shChkAll")?.addEventListener("change", (ev) => {
            const vis = visibleShareEntries();
            if (ev.target.checked) {
                vis.forEach(({ it }) => { if (it.share_code) S.sh.selected.add(it.share_code); });
            } else {
                vis.forEach(({ it }) => { if (it.share_code) S.sh.selected.delete(it.share_code); });
            }
            renderShareTable();
        });
        $("#shBatchClearBtn")?.addEventListener("click", () => {
            S.sh.selected.clear();
            renderShareTable();
        });
        $("#shBatchCopyBtn")?.addEventListener("click", () => {
            const items = selectedShareItems();
            if (!items.length) return;
            const text = items.map(formatShareCopyText).filter(Boolean).join("\n\n");
            if (text) {
                copyWithFeedback(text, items.length === 1 ? "复制分享链接成功" : `已复制 ${items.length} 条分享链接`, { modal: true });
            }
        });
        $("#shBatchCodeBtn")?.addEventListener("click", () => openCodeModal(selectedShareItems()));
        $("#shBatchResetBtn")?.addEventListener("click", () => {
            const active = selectedShareItems().filter((it) => Number(it.state) === 1);
            if (!active.length) return;
            runShareUpdate(active.map((it) => it.share_code), { reset_receive_user: 1 }, {
                confirmTitle: "重置接收次数",
                confirmHtml: `确定重置所选 <b>${active.length}</b> 条分享的已接收次数计数吗？`,
                confirmOk: "重置次数",
            });
        });
        $("#shBatchSkipBtn")?.addEventListener("click", () => {
            const active = selectedShareItems().filter((it) => Number(it.state) === 1);
            if (!active.length) return;
            const allOn = active.every((it) => Number(it.skip_login_state) === 1);
            const nextVal = allOn ? 0 : 1;
            runShareUpdate(active.map((it) => it.share_code), { skip_login: nextVal });
        });
        $("#shBatchCancelBtn")?.addEventListener("click", () => {
            const active = selectedShareItems().filter((it) => Number(it.state) === 1);
            if (!active.length) return;
            const html = active.length === 1
                ? `确定取消「<b>${esc(active[0].title || active[0].share_code)}</b>」的分享吗？<br><span class="hint">取消后链接立即失效，原文件保留。</span>`
                : `确定批量取消选中的 <b>${active.length}</b> 条分享吗？<br><span class="hint">取消后链接立即失效，云盘中的原文件不会被删除。</span>`;
            runShareUpdate(active.map((it) => it.share_code), { action: "cancel" }, {
                confirmTitle: "取消分享",
                confirmHtml: html,
                confirmOk: "取消分享",
            });
        });
        $("#shTbody")?.addEventListener("change", (ev) => {
            const chk = ev.target.closest("input[data-shchk]");
            if (!chk) return;
            const sc = chk.dataset.shchk;
            if (!sc) return;
            if (chk.checked) S.sh.selected.add(sc);
            else S.sh.selected.delete(sc);
            renderShareTable();
        });
        $("#shTbody")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-shact]");
            if (!b) return;
            const it = S.sh.items[Number(b.dataset.idx)];
            if (!it) return;
            const act = b.dataset.shact;
            if (act === "detail") {
                openShareDetailModal(it);
            } else if (act === "copy") {
                const txt = formatShareCopyText(it);
                if (txt) copyWithFeedback(txt, it.receive_code ? "复制分享链接成功" : "复制分享链接成功", { modal: true });
            } else if (act === "cancel") {
                runShareUpdate([it.share_code], { action: "cancel" }, {
                    confirmTitle: "取消分享链接",
                    confirmHtml: `确定取消「<b>${esc(it.title || it.share_code)}</b>」的分享吗？<br><span class="hint">取消后该分享链接将立即失效，云盘中的原文件不会被删除。</span>`,
                    confirmOk: "取消分享",
                });
            }
        });
        $("#shPages")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-shpg]");
            if (!b || b.disabled) return;
            const tp = Math.max(1, Math.ceil(S.sh.total / S.sh.limit));
            S.sh.page = Math.max(1, Math.min(tp, Number(b.dataset.shpg || 1)));
            S.sh.selected.clear();
            loadMyShares();
        });
        $("#shPages")?.addEventListener("keydown", (ev) => {
            if (ev.key !== "Enter" || !ev.target || ev.target.id !== "shGoInp") return;
            const tp = Math.max(1, Math.ceil(S.sh.total / S.sh.limit));
            const pg = parseGoPage(ev.target.value, tp);
            if (!pg) return;
            S.sh.page = pg;
            S.sh.selected.clear();
            loadMyShares();
        });
        $("#shPageSize")?.addEventListener("change", async (ev) => {
            const sel = ev.target;
            let sz = Number(sel.value);
            if (sel.value === "custom") {
                const picked = await promptPageSize({ title: "自定义链接分享每页显示数", current: S.sh.limit, min: 1, max: 200, unit: "条" });
                if (!picked) {
                    syncPageSizeSelect(sel, S.sh.limit, (n) => `每页 ${n} 条`);
                    return;
                }
                sz = picked;
            }
            if (!Number.isInteger(sz) || sz < 1 || sz > 200) {
                syncPageSizeSelect(sel, S.sh.limit, (n) => `每页 ${n} 条`);
                return;
            }
            S.sh.limit = sz;
            try { localStorage.setItem(SH_PSIZE_KEY, String(sz)); } catch (_) {}
            syncPageSizeSelect(sel, sz, (n) => `每页 ${n} 条`);
            S.sh.page = 1;
            S.sh.selected.clear();
            loadMyShares();
        });

        // 分享详情对话框 (#shDetailModal)
        $("#shDetCopyUrlBtn")?.addEventListener("click", () => {
            const it = getDetailShareItem();
            if (!it) return;
            copyWithFeedback(formatShareCopyText(it), "复制分享链接成功", { modal: true });
        });
        $("#shDetCopyCmdBtn")?.addEventListener("click", () => {
            const it = getDetailShareItem();
            if (!it) return;
            copyWithFeedback(formatShareCommand(it), "复制分享口令成功", { modal: true });
        });
        $("#lkCopyAgainBtn")?.addEventListener("click", async () => {
            if (!S.lastCopiedText) return;
            const ok = await copyText(S.lastCopiedText);
            toast(ok ? "已再次复制到剪贴板" : "自动复制受限，请手动选择复制", ok ? "ok" : "warn");
        });

        // 最近接收视图 (#drvRecvPane)
        $("#rcRefreshBtn")?.addEventListener("click", () => loadReceived({ force: true }));
        $("#rcInfoToggleBtn")?.addEventListener("click", () => {
            if (S.rc.insOpen) {
                closeReceivedInspector();
                renderReceivedTable();
                return;
            }
            const cur = (S.rc.items || []).find((x) => x.id === S.rc.focusId)
                || (S.rc.items || []).find((x) => S.rc.selected.has(x.id))
                || (S.rc.items || [])[0];
            if (cur) openReceivedInspector(cur);
            else toast("当前列表为空，暂无可查看的属性", "info");
        });
        $("#drvInsClose")?.addEventListener("click", () => {
            if (S.mode === "received") {
                closeReceivedInspector();
                renderReceivedTable();
            }
        });
        $("#drvInsRefresh")?.addEventListener("click", () => {
            if (S.mode === "received" && S.rc.insOpen) {
                const cur = (S.rc.items || []).find((x) => x.id === S.rc.focusId);
                if (cur) openReceivedInspector(cur, { force: true });
            }
        });
        $("#drvInsBody")?.addEventListener("click", (ev) => {
            if (S.mode !== "received") return;
            const b = ev.target.closest("button[data-rcjump]");
            if (!b) return;
            const cid = b.dataset.rcjump;
            closeReceivedInspector();
            if (cid === "0") {
                if (window.HubDrive && window.HubDrive.openLocation) {
                    window.HubDrive.openLocation({ kind: S.kind, p115Id: S.p115Id, cid: "0" });
                }
            } else if (cid) {
                jumpToAccountDir(cid);
            }
        });
        $("#rcFilterInp")?.addEventListener("input", (ev) => {
            S.rc.filterText = ev.target.value || "";
            const clr = $("#rcFilterClr");
            if (clr) clr.style.display = S.rc.filterText ? "" : "none";
            renderReceivedTable();
        });
        $("#rcFilterClr")?.addEventListener("click", () => {
            S.rc.filterText = "";
            if ($("#rcFilterInp")) $("#rcFilterInp").value = "";
            if ($("#rcFilterClr")) $("#rcFilterClr").style.display = "none";
            renderReceivedTable();
        });
        $("#rcChkAll")?.addEventListener("change", (ev) => {
            const vis = visibleReceivedEntries();
            if (ev.target.checked) {
                vis.forEach(({ it }) => { if (it.id) S.rc.selected.add(it.id); });
            } else {
                vis.forEach(({ it }) => { if (it.id) S.rc.selected.delete(it.id); });
            }
            renderReceivedTable();
        });
        $("#rcBatchClearBtn")?.addEventListener("click", () => {
            S.rc.selected.clear();
            renderReceivedTable();
        });
        $("#rcBatchDelBtn")?.addEventListener("click", () => {
            const sel = (S.rc.items || []).filter((it) => it.id && S.rc.selected.has(it.id));
            removeReceivedItems(sel);
        });
        $("#rcTbody")?.addEventListener("change", (ev) => {
            const chk = ev.target.closest("input[data-rcchk]");
            if (!chk) return;
            const id = chk.dataset.rcchk;
            if (!id) return;
            if (chk.checked) {
                S.rc.selected.add(id);
                if (S.rc.selected.size === 1) {
                    const hit = (S.rc.items || []).find((x) => x.id === id);
                    if (hit) openReceivedInspector(hit);
                    return;
                }
            } else {
                S.rc.selected.delete(id);
            }
            renderReceivedTable();
        });
        $("#rcTbody")?.addEventListener("click", (ev) => {
            if (ev.target.closest("input[type='checkbox']")) return;
            const b = ev.target.closest("button[data-rcact]");
            if (b) {
                const it = S.rc.items[Number(b.dataset.idx)];
                if (!it) return;
                const act = b.dataset.rcact;
                if (act === "loc" && it.parent_id) {
                    closeReceivedInspector();
                    jumpToAccountDir(it.parent_id);
                } else if (act === "open") {
                    const targetCid = (it.is_dir && it.file_id && it.file_id !== "0") ? it.file_id : (it.parent_id || "");
                    if (targetCid) {
                        closeReceivedInspector();
                        jumpToAccountDir(targetCid);
                    }
                } else if (act === "info") {
                    openReceivedInspector(it);
                } else if (act === "del") {
                    removeReceivedItems([it]);
                }
                return;
            }
            const tr = ev.target.closest("tr[data-rcrow]");
            if (tr) {
                const it = S.rc.items[Number(tr.dataset.rcrow)];
                if (it) openReceivedInspector(it);
            }
        });
        $("#rcPages")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-rcpg]");
            if (!b || b.disabled) return;
            const tp = Math.max(1, Math.ceil(S.rc.total / S.rc.limit));
            S.rc.page = Math.max(1, Math.min(tp, Number(b.dataset.rcpg || 1)));
            S.rc.selected.clear();
            loadReceived();
        });
        $("#rcPages")?.addEventListener("keydown", (ev) => {
            if (ev.key !== "Enter" || !ev.target || ev.target.id !== "rcGoInp") return;
            const tp = Math.max(1, Math.ceil(S.rc.total / S.rc.limit));
            const pg = parseGoPage(ev.target.value, tp);
            if (!pg) return;
            S.rc.page = pg;
            S.rc.selected.clear();
            loadReceived();
        });
        $("#rcPageSize")?.addEventListener("change", async (ev) => {
            const sel = ev.target;
            let sz = Number(sel.value);
            if (sel.value === "custom") {
                const picked = await promptPageSize({ title: "自定义最近接收每页显示数", current: S.rc.limit, min: 1, max: 200, unit: "条" });
                if (!picked) {
                    syncPageSizeSelect(sel, S.rc.limit, (n) => `每页 ${n} 条`);
                    return;
                }
                sz = picked;
            }
            if (!Number.isInteger(sz) || sz < 1 || sz > 200) {
                syncPageSizeSelect(sel, S.rc.limit, (n) => `每页 ${n} 条`);
                return;
            }
            S.rc.limit = sz;
            try { localStorage.setItem(RC_PSIZE_KEY, String(sz)); } catch (_) {}
            syncPageSizeSelect(sel, sz, (n) => `每页 ${n} 条`);
            S.rc.page = 1;
            S.rc.selected.clear();
            loadReceived();
        });
        $("#shDetEditToggle")?.addEventListener("click", () => {
            S.sh.detailEditing = !S.sh.detailEditing;
            if (S.sh.detailEditing) fillDetailEditForm();
            renderShareDetailModal();
        });
        $("#shDetEditCancelBtn")?.addEventListener("click", () => {
            S.sh.detailEditing = false;
            renderShareDetailModal();
        });
        $("#shDetRandRcBtn")?.addEventListener("click", () => {
            if ($("#shDetEditRc")) $("#shDetEditRc").value = randomCode4();
        });
        $("#shDetEditSaveBtn")?.addEventListener("click", async () => {
            const it = getDetailShareItem();
            if (!it) return;
            const rc = ($("#shDetEditRc") ? $("#shDetEditRc").value : "").trim();
            if (rc && !/^[0-9a-zA-Z]{4}$/.test(rc)) {
                toast("访问码须为 4 位字母或数字（留空表示取消访问码）", "warn");
                return;
            }
            const payload = {};
            const curRc = String(it.receive_code || "").trim();
            if (rc !== curRc) payload.receive_code = rc;
            const nextRenew = $("#shDetEditRenew") && $("#shDetEditRenew").checked ? 1 : 0;
            if (nextRenew !== (Number(it.auto_renewal) === 1 ? 1 : 0)) payload.auto_renewal = nextRenew;
            const nextFill = $("#shDetEditFill") && $("#shDetEditFill").checked ? 1 : 0;
            if (nextFill !== (Number(it.auto_fill_recvcode) === 1 ? 1 : 0)) payload.auto_fill_recvcode = nextFill;
            const durRaw = $("#shDetEditDur") ? $("#shDetEditDur").value : String(it.duration ?? "-1");
            const curDur = Number(it.duration !== undefined && it.duration !== null && String(it.duration) !== "" ? it.duration : -1);
            const nextDur = Number(durRaw);
            if (Number.isFinite(nextDur) && nextDur !== curDur) payload.share_duration = nextDur;
            if (!Object.keys(payload).length) {
                S.sh.detailEditing = false;
                renderShareDetailModal();
                toast("未修改任何分享设置", "info");
                return;
            }
            const btn = $("#shDetEditSaveBtn");
            if (btn) btn.disabled = true;
            try {
                const r = await runShareUpdate([it.share_code], payload);
                if (r && r.status === "updated") {
                    S.sh.detailEditing = false;
                    renderShareDetailModal();
                }
            } finally {
                if (btn) btn.disabled = false;
            }
        });
        $("#shDetResetRecvBtn")?.addEventListener("click", () => {
            const it = getDetailShareItem();
            if (!it) return;
            runShareUpdate([it.share_code], { reset_receive_user: 1 }, {
                confirmTitle: "重置接收次数",
                confirmHtml: `确定重置「<b>${esc(it.title || it.share_code)}</b>」的已接收次数吗？`,
                confirmOk: "重置次数",
            });
        });
        $("#shDetSkipToggleBtn")?.addEventListener("click", () => {
            const it = getDetailShareItem();
            if (!it) return;
            const nextVal = Number(it.skip_login_state) === 1 ? 0 : 1;
            runShareUpdate([it.share_code], { skip_login: nextVal });
        });

        // 变更访问码弹窗 (#shCodeModal)
        $$('input[name="shCodeMode"]').forEach((r) => {
            r.addEventListener("change", () => {
                const inp = $("#shCodeValInp");
                if (inp) inp.disabled = r.value !== "custom";
            });
        });
        $("#shCodeSaveBtn")?.addEventListener("click", async () => {
            const codes = S.sh.codeModalCodes || [];
            if (!codes.length) return;
            const modeEl = document.querySelector('input[name="shCodeMode"]:checked');
            const mode = modeEl ? modeEl.value : "custom";
            let rcVal = "";
            if (mode === "custom") {
                rcVal = ($("#shCodeValInp") ? $("#shCodeValInp").value : "").trim();
                if (!/^[0-9a-zA-Z]{4}$/.test(rcVal)) {
                    toast("请输入 4 位字母或数字作为访问码", "warn");
                    return;
                }
            } else if (mode === "random") {
                rcVal = "1";
            } else {
                rcVal = "";
            }
            const btn = $("#shCodeSaveBtn");
            if (btn) btn.disabled = true;
            try {
                const r = await runShareUpdate(codes, { receive_code: rcVal });
                if (r && r.status === "updated") {
                    $("#shCodeModal")?.classList.remove("show");
                }
            } finally {
                if (btn) btn.disabled = false;
            }
        });

        // 添加云下载弹窗
        $("#offPickDirBtn")?.addEventListener("click", openDirModal);
        $("#offSubmitBtn")?.addEventListener("click", handleOfflineModalSubmit);
        $("#offAddModal")?.addEventListener("click", (ev) => {
            const chip = ev.target.closest("button[data-lkrecent]");
            if (chip) {
                selectTargetCid(chip.dataset.lkrecent);
                return;
            }
            const rfa = ev.target.closest("button[data-offretry-failed]");
            if (rfa) {
                const failed = (S.off.submitItems || []).filter((it) => it.result && it.result.status === "failed");
                if (failed.length) submitOfflineBatch(failed, false);
                return;
            }
            const rb = ev.target.closest("button[data-offretry]");
            if (rb) {
                const it = S.off.submitItems[Number(rb.dataset.offretry)];
                if (it) submitOfflineBatch([it], it.result && it.result.status !== "failed");
            }
        });

        // 接收分享弹窗
        $("#shPickDirBtn")?.addEventListener("click", openDirModal);
        $("#shLoadBtn")?.addEventListener("click", parseAndLoadShare);
        $("#shUrlInput")?.addEventListener("keydown", (ev) => {
            if (ev.key === "Enter") { ev.preventDefault(); parseAndLoadShare(); }
        });
        $("#shCodeInput")?.addEventListener("input", (ev) => {
            if (S.sh.recv) S.sh.recv.rc = ev.target.value.trim();
        });
        $("#shCodeInput")?.addEventListener("keydown", (ev) => {
            if (ev.key === "Enter") { ev.preventDefault(); parseAndLoadShare(); }
        });
        $("#shSelAllChk")?.addEventListener("change", (ev) => {
            const st = S.sh.recv;
            if (!st || !st.loaded || st.own) return;
            const anc = st.crumbs.map((n) => n.cid);
            if (ev.target.checked) {
                st.items.forEach((it) => st.picked.set(it.id, anc));
            } else {
                st.items.forEach((it) => st.picked.delete(it.id));
            }
            renderShareRecvModal();
        });
        $("#shMoreBtn")?.addEventListener("click", () => {
            const st = S.sh.recv;
            if (!st) return;
            const cur = st.crumbs.length ? st.crumbs[st.crumbs.length - 1].cid : "0";
            loadShareDir(cur, true);
        });
        $("#shSubmitBtn")?.addEventListener("click", () => submitShareReceive(false));
        $("#shRecvModal")?.addEventListener("click", (ev) => {
            const chip = ev.target.closest("button[data-lkrecent]");
            if (chip) {
                selectTargetCid(chip.dataset.lkrecent);
                return;
            }
            const cBtn = ev.target.closest("button[data-shcid]");
            if (cBtn) {
                loadShareDir(cBtn.dataset.shcid, false);
                return;
            }
            const openEl = ev.target.closest("[data-shopen]");
            if (openEl && S.sh.recv) {
                const it = S.sh.recv.items[Number(openEl.dataset.shopen)];
                if (it && it.is_dir) loadShareDir(it.id, false);
                return;
            }
            if (ev.target.closest("#shRedoBtn")) {
                submitShareReceive(true);
                return;
            }
            if (ev.target.closest("#shJumpTargetBtn") && S.target && S.target.cid) {
                $("#shRecvModal").classList.remove("show");
                jumpToAccountDir(S.target.cid);
            }
        });
        $("#shFileList")?.addEventListener("change", (ev) => {
            const chk = ev.target.closest("input[data-shpick]");
            if (!chk || !S.sh.recv) return;
            const st = S.sh.recv;
            const it = st.items[Number(chk.dataset.shpick)];
            if (!it) return;
            if (chk.checked) st.picked.set(it.id, st.crumbs.map((n) => n.cid));
            else st.picked.delete(it.id);
            renderShareRecvModal();
        });

        // 目录选择子弹窗 (#lkDirModal)
        $("#lkDirModal")?.addEventListener("click", async (ev) => {
            const dEl = ev.target.closest("[data-lkdir]");
            if (dEl) {
                browseDir(dEl.dataset.lkdir, false);
                return;
            }
            if (ev.target.closest("#lkDirMore")) {
                browseDir(S.dir.cid, true);
                return;
            }
            if (ev.target.closest("#lkDirPick")) {
                if (S.dir.cid === "0") return;
                const t = await selectTargetCid(S.dir.cid);
                if (t) $("#lkDirModal").classList.remove("show");
            }
        });

        // 网格视图事件绑定（云下载 / 链接分享 / 最近接收）
        const offGrid = $("#offGridWrap");
        if (offGrid) {
            offGrid.addEventListener("change", (ev) => {
                const chk = ev.target.closest("input[data-offchk]");
                if (!chk || !chk.dataset.offchk) return;
                if (chk.checked) S.off.selected.add(chk.dataset.offchk);
                else S.off.selected.delete(chk.dataset.offchk);
                renderOfflineTable();
            });
            offGrid.addEventListener("click", (ev) => {
                const b = ev.target.closest("button[data-offact]");
                if (b) {
                    const t = S.off.tasks[Number(b.dataset.idx)];
                    if (!t) return;
                    const act = b.dataset.offact;
                    if (act === "view" && t.wp_path_id) jumpToAccountDir(t.wp_path_id);
                    else if (act === "copy" && t.url) copyWithFeedback(t.url, "已复制下载链接", { modal: false });
                    else if (act === "del") removeOfflineTasks([t]);
                    return;
                }
                if (ev.target.closest(".vg-chk-wrap, input")) return;
                const card = ev.target.closest(".vg-card[data-offhash]");
                const h = card && card.dataset.offhash;
                if (h) {
                    if (S.off.selected.has(h)) S.off.selected.delete(h);
                    else S.off.selected.add(h);
                    renderOfflineTable();
                }
            });
            if (window.HubViews) window.HubViews.bindWheelZoom(offGrid, { getSize: window.HubViews.getSpecialSize, setSize: setGridSize });
        }

        const shGrid = $("#shGridWrap");
        if (shGrid) {
            shGrid.addEventListener("change", (ev) => {
                const chk = ev.target.closest("input[data-shchk]");
                if (!chk || !chk.dataset.shchk) return;
                if (chk.checked) S.sh.selected.add(chk.dataset.shchk);
                else S.sh.selected.delete(chk.dataset.shchk);
                renderShareTable();
            });
            shGrid.addEventListener("click", (ev) => {
                const b = ev.target.closest("button[data-shact]");
                if (b) {
                    const it = S.sh.items[Number(b.dataset.idx)];
                    if (!it) return;
                    const act = b.dataset.shact;
                    if (act === "detail") {
                        openShareDetailModal(it);
                    } else if (act === "copy") {
                        const txt = formatShareCopyText(it);
                        if (txt) copyWithFeedback(txt, "复制分享链接成功", { modal: true });
                    } else if (act === "cancel") {
                        runShareUpdate([it.share_code], { action: "cancel" }, {
                            confirmTitle: "取消分享链接",
                            confirmHtml: `确定取消「<b>${esc(it.title || it.share_code)}</b>」的分享吗？<br><span class="hint">取消后该分享链接将立即失效，云盘中的原文件不会被删除。</span>`,
                            confirmOk: "取消分享",
                        });
                    }
                    return;
                }
                if (ev.target.closest(".vg-chk-wrap, input")) return;
                const card = ev.target.closest(".vg-card[data-shcode]");
                const sc = card && card.dataset.shcode;
                if (sc) {
                    if (S.sh.selected.has(sc)) S.sh.selected.delete(sc);
                    else S.sh.selected.add(sc);
                    renderShareTable();
                }
            });
            if (window.HubViews) window.HubViews.bindWheelZoom(shGrid, { getSize: window.HubViews.getSpecialSize, setSize: setGridSize });
        }

        const rcGrid = $("#rcGridWrap");
        if (rcGrid) {
            rcGrid.addEventListener("change", (ev) => {
                const chk = ev.target.closest("input[data-rcchk]");
                if (!chk || !chk.dataset.rcchk) return;
                if (chk.checked) S.rc.selected.add(chk.dataset.rcchk);
                else S.rc.selected.delete(chk.dataset.rcchk);
                renderReceivedTable();
            });
            rcGrid.addEventListener("click", (ev) => {
                const b = ev.target.closest("button[data-rcact]");
                if (b) {
                    const it = S.rc.items[Number(b.dataset.idx)];
                    if (!it) return;
                    const act = b.dataset.rcact;
                    if (act === "open") {
                        const tcid = (it.is_dir && it.file_id && it.file_id !== "0") ? it.file_id : (it.parent_id || "");
                        if (tcid) {
                            closeReceivedInspector();
                            jumpToAccountDir(tcid);
                        }
                    } else if (act === "loc") {
                        if (it.parent_id && it.parent_id !== "0") {
                            closeReceivedInspector();
                            jumpToAccountDir(it.parent_id);
                        }
                    } else if (act === "info") {
                        openReceivedInspector(it);
                    } else if (act === "del") {
                        removeReceivedItems([it]);
                    }
                    return;
                }
                if (ev.target.closest(".vg-chk-wrap, input")) return;
                const card = ev.target.closest(".vg-card[data-rcrow]");
                if (card) {
                    const it = S.rc.items[Number(card.dataset.rcrow)];
                    if (it) openReceivedInspector(it, { force: false });
                }
            });
            if (window.HubViews) window.HubViews.bindWheelZoom(rcGrid, { getSize: window.HubViews.getSpecialSize, setSize: setGridSize });
        }
    }

    bindEvents();
    window.HubLinks = { open, close, isActive, activeMode, refresh, onLeave, setViewMode, setGridSize };
})();
