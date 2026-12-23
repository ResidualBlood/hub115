/* hub115 115 云下载 & 链接分享（原生嵌入云盘左侧「回收站」下方，仅主账号） */
(function () {
    "use strict";
    const H = window.Hub;
    if (!H) return;
    const { $, $$, esc, ic, api, toast, confirmDlg, copyText, fmtBytes, fmtNum, fmtYmdHm } = H;

    const REFRESH_MS = 60000;
    const LAST_CID_KEY = "hub115_links_cid";
    const RECENT_KEY = "hub115_links_recent";
    const MAX_RECENT = 4;
    const SHARE_LIMIT = 50;

    const RESULT_META = {
        added: ["已提交", "b-green"],
        exists: ["已存在", "b-gray"],
        failed: ["失败", "b-red"],
        unknown: ["结果不明", "b-amber"],
    };

    const S = {
        mode: "", // "" | "offline" | "share"
        // 共享保存目标与最近使用目录
        target: null, // { cid, path, strm }
        recent: loadRecent(),
        dir: { cid: "0", path: [], items: [], count: 0, loading: false },

        // 云下载视图状态
        off: {
            page: 1,
            pageCount: 1,
            count: 0,
            quota: null,
            quotaTotal: null,
            tasks: [],
            statusFilter: "all", // all | downloading | failed | done
            filterText: "",
            loading: false,
            timer: 0,
            seq: 0,
            submitItems: [], // 弹窗提交后的逐条结果
        },

        // 链接分享视图状态
        sh: {
            page: 1,
            limit: SHARE_LIMIT,
            total: 0,
            items: [],
            statusFilter: "all", // all | ok | expired
            filterText: "",
            loading: false,
            seq: 0,
            // 接收分享弹窗状态
            recv: null, // { code, rc, title, own, crumbs, items, picked: Map, next, more, count, loaded, error, result, seq }
        },
    };

    const post = (sub, body) => api("/api/links/" + sub, { body: body || {} });
    const badge = ([text, cls]) => `<span class="badge ${cls}">${esc(text)}</span>`;

    function loadRecent() {
        try {
            const arr = JSON.parse(localStorage.getItem(RECENT_KEY) || "[]");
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
            localStorage.setItem(RECENT_KEY, JSON.stringify(S.recent));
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

    function renderPager(boxEl, curPage, totalPages, attrName) {
        if (!boxEl) return;
        const tp = Math.max(1, Number(totalPages || 1));
        const cp = Math.max(1, Math.min(tp, Number(curPage || 1)));
        const mk = (pg, lbl, cls, dis) =>
            `<button class="btn btn-ghost btn-xs ${cls || ""}" type="button" ${attrName}="${pg}" ${dis ? "disabled" : ""}>${esc(lbl)}</button>`;
        const out = [mk(cp - 1, "上一页", "", cp <= 1)];
        const start = Math.max(1, cp - 2);
        const end = Math.min(tp, cp + 2);
        if (start > 1) {
            out.push(mk(1, "1", cp === 1 ? "on" : "", false));
            if (start > 2) out.push('<span class="hint">…</span>');
        }
        for (let p = start; p <= end; p++) {
            out.push(mk(p, String(p), p === cp ? "on" : "", false));
        }
        if (end < tp) {
            if (end < tp - 1) out.push('<span class="hint">…</span>');
            out.push(mk(tp, String(tp), cp === tp ? "on" : "", false));
        }
        out.push(mk(cp + 1, "下一页", "", cp >= tp));
        boxEl.innerHTML = out.join("");
    }

    function stopPoll() {
        if (S.off.timer) {
            clearInterval(S.off.timer);
            S.off.timer = 0;
        }
    }

    // ---------------------------------------------------------------- 目标目录与最近使用胶囊
    function renderTargetUI() {
        const t = S.target;
        const shortName = t
            ? (String(t.path || "").split("/").filter(Boolean).pop() || t.path)
            : "请选择保存目录";
        const hintHtml = !t
            ? `<span class="hint">尚未选择 115 保存目录</span>`
            : `<span class="mono" title="${esc(t.path)}">${esc(t.path)}</span>` + (
                t.strm && t.strm.generates
                    ? `<span class="badge b-green">位于映射「${esc(t.strm.mapping)}」，入库后自动生成 STRM</span>`
                    : `<span class="badge b-gray">不在 Emby 映射内</span>`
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
            try { localStorage.setItem(LAST_CID_KEY, String(t.cid)); } catch (_) {}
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
                try { localStorage.setItem(RECENT_KEY, JSON.stringify(S.recent)); } catch (_) {}
                if (S.target && String(S.target.cid) === s) setTarget(null);
                else renderTargetUI();
            }
            return null;
        }
    }

    async function ensureTargetLoaded() {
        renderTargetUI();
        if (S.target) return;
        const last = localStorage.getItem(LAST_CID_KEY);
        if (last && /^\d+$/.test(last) && last !== "0") {
            await selectTargetCid(last, { silent: true });
        }
    }

    // ---------------------------------------------------------------- 目录选择子弹窗 (#lkDirModal)
    async function browseDir(cid, more) {
        const offset = more ? S.dir.items.length : 0;
        S.dir.loading = true;
        try {
            const r = await api(`/api/drive/dirs?cid=${encodeURIComponent(cid)}&offset=${offset}&limit=100`);
            S.dir = {
                cid: String(cid),
                path: (r.path || []).filter((n) => String(n.cid) !== "0"),
                items: [...(more ? S.dir.items : []), ...(r.items || [])],
                count: Number(r.count || 0),
                loading: false,
            };
        } catch (e) {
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
        const ok = await confirmDlg(
            title,
            `保存到 <b class="mono">${esc(t.path)}</b><br>共 <b>${count}</b> 项`
            + (t.strm && t.strm.generates ? `<br>位于映射「${esc(t.strm.mapping)}」，入库后将自动生成 STRM` : "<br><span class='hint'>该目录不在 Emby 映射内，不会生成 STRM</span>")
            + "<br><span class='hint'>只新增内容，不会改动或覆盖已有文件。</span>",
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

    function renderOfflineSkeleton() {
        const tb = $("#offTbody");
        if (!tb) return;
        let html = "";
        for (let i = 0; i < 7; i++) {
            html += `<tr class="drv-skel">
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
        const tasks = S.off.tasks || [];
        let cRun = 0, cFail = 0, cDone = 0;
        for (const t of tasks) {
            if (t.status === 2) cDone++;
            else if (t.status === -1) cFail++;
            else cRun++;
        }
        const setTxt = (id, v) => { const el = $(id); if (el) el.textContent = String(v); };
        setTxt("#offCntAll", tasks.length);
        setTxt("#offCntRun", cRun);
        setTxt("#offCntFail", cFail);
        setTxt("#offCntDone", cDone);

        $$("#offFilterPills .lk-pill").forEach((b) => {
            b.classList.toggle("on", b.dataset.offst === S.off.statusFilter);
        });

        const q = String(S.off.filterText || "").trim().toLowerCase();
        const filtered = tasks.map((t, idx) => ({ t, idx })).filter(({ t }) => {
            if (S.off.statusFilter === "downloading" && (t.status === 2 || t.status === -1)) return false;
            if (S.off.statusFilter === "failed" && t.status !== -1) return false;
            if (S.off.statusFilter === "done" && t.status !== 2) return false;
            if (q && !String(t.name || "").toLowerCase().includes(q)) return false;
            return true;
        });

        const tb = $("#offTbody");
        if (!tb) return;
        if (!filtered.length) {
            const msg = tasks.length
                ? "当前筛选条件下暂无任务"
                : "暂无云下载任务，点击左上角「添加云下载」开始离线下载";
            tb.innerHTML = `<tr><td colspan="5" class="empty" style="padding:36px 0">${esc(msg)}</td></tr>`;
        } else {
            tb.innerHTML = filtered.map(({ t, idx }) => {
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
                return `<tr>
                    <td><div class="rb-name-cell">${fileIconHtml(t.name, t.is_dir)}<span class="rb-name-txt" title="${esc(t.name)}">${esc(t.name)}</span></div></td>
                    <td class="nowrap mono hint">${t.add_time > 0 ? esc(fmtYmdHm(t.add_time)) : "—"}</td>
                    <td class="num mono">${t.size > 0 ? esc(fmtBytes(t.size)) : "—"}</td>
                    <td class="nowrap">${statusHtml}</td>
                    <td class="nowrap" style="text-align:right">
                        <div class="rb-row-acts">
                            ${canView ? `<button class="rb-row-btn" type="button" data-offact="view" data-idx="${idx}" title="在云盘中查看所在目录">查看</button>` : ""}
                            ${canCopy ? `<button class="rb-row-btn" type="button" data-offact="copy" data-idx="${idx}" title="复制下载链接">复制</button>` : ""}
                            <button class="rb-row-btn danger" type="button" data-offact="del" data-idx="${idx}" title="仅移除离线任务记录，保留网盘文件">移除</button>
                        </div>
                    </td>
                </tr>`;
            }).join("");
        }

        const totEl = $("#offTotalText");
        if (totEl) {
            totEl.textContent = `共 ${fmtNum(S.off.count)} 条记录 · 第 ${S.off.page} / ${S.off.pageCount} 页`;
        }
        renderPager($("#offPages"), S.off.page, S.off.pageCount, "data-offpg");
        updateQuotaBadge();
    }

    async function loadOfflineTasks({ silent = false } = {}) {
        const seq = ++S.off.seq;
        S.off.loading = true;
        if (!silent && !S.off.tasks.length) renderOfflineSkeleton();
        const ban = $("#offBanner");
        if (ban) ban.innerHTML = "";
        try {
            const r = await post("offline/list", { page: S.off.page });
            if (seq !== S.off.seq) return false;
            S.off.tasks = Array.isArray(r.tasks) ? r.tasks : [];
            S.off.count = Number(r.count != null ? r.count : S.off.tasks.length);
            S.off.pageCount = Math.max(1, Number(r.page_count || 1));
            S.off.quota = r.quota;
            S.off.quotaTotal = r.quota_total;
            S.off.loading = false;
            renderOfflineTable();
            return true;
        } catch (e) {
            if (seq !== S.off.seq) return false;
            S.off.loading = false;
            stopPoll();
            if (ban) {
                ban.innerHTML = `<div class="rb-banner warn"><div class="rb-banner-l">${ic("shield")}<span>读取云下载任务失败：${esc(e.message)}（已暂停自动刷新）</span></div></div>`;
            }
            renderOfflineTable();
            return false;
        }
    }

    async function refreshOffline() {
        stopPoll();
        const ok = await loadOfflineTasks();
        if (ok && S.mode === "offline") {
            stopPoll();
            S.off.timer = setInterval(() => {
                if (!document.hidden && S.mode === "offline") loadOfflineTasks({ silent: true });
            }, REFRESH_MS);
        }
    }

    async function removeOfflineTask(t) {
        if (!t || !t.info_hash) return;
        const ok = await confirmDlg(
            "移除任务记录",
            `确定移除「<b>${esc(t.name)}</b>」的离线任务记录吗？<br><span class="hint">仅移除记录，已下载到 115 网盘的文件不会被删除。</span>`,
            { ok: "移除" }
        );
        if (!ok) return;
        try {
            const r = await post("offline/delete", { info_hash: t.info_hash });
            toast(r.message, r.status === "removed" ? "ok" : "err");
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
        box.style.display = "";
        box.innerHTML = items.map((it, i) => {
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

    async function submitOfflineBatch(list, resubmit) {
        if (!list.length) return;
        const t = await confirmSave("添加云下载任务", list.length);
        if (!t) return;
        const btn = $("#offSubmitBtn");
        if (btn) btn.disabled = true;
        try {
            const results = await submitApi("offline/add", {
                cid: t.cid,
                path: t.path,
                urls: list.map((x) => x.url),
                resubmit: !!resubmit,
            });
            if (!results) return;
            results.forEach((res) => {
                if (list[res.url_index]) list[res.url_index].result = res;
            });
            renderOfflineSubmitRes();
            const okN = results.filter((r) => r.status === "added" || r.status === "exists").length;
            if (okN === results.length && !resubmit) {
                toast(`已提交 ${okN} 条云下载任务`, "ok");
                const ta = $("#offUrlInput");
                if (ta) ta.value = "";
            }
            loadOfflineTasks({ silent: true });
        } finally {
            if (btn) btn.disabled = false;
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
    function renderShareSkeleton() {
        const tb = $("#shTbody");
        if (!tb) return;
        let html = "";
        for (let i = 0; i < 7; i++) {
            html += `<tr class="drv-skel">
                <td><span class="sk" style="width:${46 + ((i * 19) % 34)}%"></span></td>
                <td><span class="sk" style="width:52px"></span></td>
                <td><span class="sk" style="width:56px"></span></td>
                <td><span class="sk" style="width:72px"></span></td>
                <td><span class="sk" style="width:110px"></span></td>
                <td class="num"><span class="sk" style="width:62px"></span></td>
                <td><span class="sk" style="width:116px"></span></td>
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
        const items = S.sh.items || [];
        let cOk = 0, cExp = 0;
        for (const it of items) {
            if (Number(it.state) === 1) cOk++;
            else cExp++;
        }
        const setTxt = (id, v) => { const el = $(id); if (el) el.textContent = String(v); };
        setTxt("#shCntAll", items.length);
        setTxt("#shCntOk", cOk);
        setTxt("#shCntExp", cExp);
        setTxt("#shCountText", `共 ${fmtNum(S.sh.total)} 条分享`);

        $$("#shFilterPills .lk-pill").forEach((b) => {
            b.classList.toggle("on", b.dataset.shst === S.sh.statusFilter);
        });

        const q = String(S.sh.filterText || "").trim().toLowerCase();
        const filtered = items.map((it, idx) => ({ it, idx })).filter(({ it }) => {
            if (S.sh.statusFilter === "ok" && Number(it.state) !== 1) return false;
            if (S.sh.statusFilter === "expired" && Number(it.state) === 1) return false;
            if (q && !String(it.title || "").toLowerCase().includes(q)) return false;
            return true;
        });

        const tb = $("#shTbody");
        if (!tb) return;
        if (!filtered.length) {
            const msg = items.length
                ? "当前筛选条件下暂无分享记录"
                : "暂无我的分享记录，可点击左上角「接收分享链接」转存他人分享";
            tb.innerHTML = `<tr><td colspan="7" class="empty" style="padding:36px 0">${esc(msg)}</td></tr>`;
        } else {
            tb.innerHTML = filtered.map(({ it, idx }) => {
                const isOk = Number(it.state) === 1;
                const recvTxt = it.receive_limit > 0
                    ? `${fmtNum(it.receive_count)}/${fmtNum(it.receive_limit)} 次`
                    : `${fmtNum(it.receive_count)} 次`;
                const expTxt = (Number(it.expire_time) < 0 || String(it.duration) === "-1")
                    ? "长期"
                    : fmtYmd(it.expire_time);
                const codeHint = it.receive_code ? `访问码：${it.receive_code}` : "无访问码";
                return `<tr>
                    <td><div class="rb-name-cell">${fileIconHtml(it.title, it.is_dir)}<span class="rb-name-txt" title="${esc(it.title)}（${esc(codeHint)}）">${esc(it.title || it.share_code)}</span></div></td>
                    <td class="nowrap">${shareStateHtml(it)}</td>
                    <td class="nowrap mono hint">${esc(recvTxt)}</td>
                    <td class="nowrap mono hint">${esc(expTxt)}</td>
                    <td class="nowrap mono hint">${it.create_time > 0 ? esc(fmtYmdHm(it.create_time)) : "—"}</td>
                    <td class="num mono">${it.size > 0 ? esc(fmtBytes(it.size)) : "—"}</td>
                    <td class="nowrap" style="text-align:right">
                        <div class="rb-row-acts">
                            <button class="rb-row-btn" type="button" data-shact="copy" data-idx="${idx}" title="复制完整分享链接（含提取码）">复制链接</button>
                            ${isOk ? `<button class="rb-row-btn danger" type="button" data-shact="cancel" data-idx="${idx}" title="取消分享（原文件保留）">取消分享</button>` : ""}
                        </div>
                    </td>
                </tr>`;
            }).join("");
        }

        const tp = Math.max(1, Math.ceil(S.sh.total / S.sh.limit));
        const totEl = $("#shTotalText");
        if (totEl) totEl.textContent = `共 ${fmtNum(S.sh.total)} 条分享 · 第 ${S.sh.page} / ${tp} 页`;
        renderPager($("#shPages"), S.sh.page, tp, "data-shpg");
    }

    async function loadMyShares({ silent = false } = {}) {
        const seq = ++S.sh.seq;
        S.sh.loading = true;
        if (!silent && !S.sh.items.length) renderShareSkeleton();
        const ban = $("#shBanner");
        if (ban) ban.innerHTML = "";
        try {
            const offset = (S.sh.page - 1) * S.sh.limit;
            const r = await post("share/my", { offset, limit: S.sh.limit });
            if (seq !== S.sh.seq) return false;
            S.sh.items = Array.isArray(r.items) ? r.items : [];
            S.sh.total = Number(r.count || 0);
            S.sh.loading = false;
            renderShareTable();
            return true;
        } catch (e) {
            if (seq !== S.sh.seq) return false;
            S.sh.loading = false;
            if (ban) {
                ban.innerHTML = `<div class="rb-banner warn"><div class="rb-banner-l">${ic("shield")}<span>读取我的分享列表失败：${esc(e.message)}</span></div></div>`;
            }
            renderShareTable();
            return false;
        }
    }

    async function cancelMyShare(it) {
        if (!it || !it.share_code) return;
        const ok = await confirmDlg(
            "取消分享链接",
            `确定取消「<b>${esc(it.title || it.share_code)}</b>」的分享吗？<br><span class="hint">取消后该分享链接将立即失效，云盘中的原文件不会被删除。</span>`,
            { ok: "取消分享" }
        );
        if (!ok) return;
        try {
            const r = await post("share/cancel", { share_code: it.share_code });
            toast(r.message, r.status === "cancelled" ? "ok" : "err");
        } catch (e) {
            toast(e.message, "err");
        }
        loadMyShares({ silent: true });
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
                ? "这是你自己账号创建的分享，无需转存"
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
                if (results[0].status === "added") toast(results[0].message, "ok");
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

    // ---------------------------------------------------------------- 模式切换与生命周期
    function open(mode, opts) {
        opts = opts || {};
        const nextMode = mode === "share" ? "share" : "offline";
        if (window.HubRecycle && typeof window.HubRecycle.close === "function") {
            window.HubRecycle.close();
        }
        stopPoll();
        S.mode = nextMode;

        const shell = $("#drvShell");
        if (shell) {
            shell.classList.toggle("mode-offline", nextMode === "offline");
            shell.classList.toggle("mode-share", nextMode === "share");
        }
        if (window.HubDrive && typeof window.HubDrive.highlightShortcut === "function") {
            window.HubDrive.highlightShortcut();
        }
        if (!opts.fromHash) {
            const h = nextMode === "share" ? "#drive/share" : "#drive/offline";
            if (location.hash !== h) history.replaceState(null, "", h);
        }

        if (nextMode === "offline") {
            refreshOffline();
        } else {
            loadMyShares();
        }
    }

    function close() {
        if (!S.mode) return;
        S.mode = "";
        stopPoll();
        const shell = $("#drvShell");
        if (shell) {
            shell.classList.remove("mode-offline", "mode-share");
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
        if (S.mode === "share") return loadMyShares();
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
            S.off.statusFilter = b.dataset.offst || "all";
            renderOfflineTable();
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
        $("#offTbody")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-offact]");
            if (!b) return;
            const t = S.off.tasks[Number(b.dataset.idx)];
            if (!t) return;
            const act = b.dataset.offact;
            if (act === "view" && t.wp_path_id) {
                if (window.HubDrive && window.HubDrive.openLocation) {
                    window.HubDrive.openLocation({ kind: "115", cid: t.wp_path_id });
                }
            } else if (act === "copy" && t.url) {
                copyText(t.url, "已复制下载链接");
            } else if (act === "del") {
                removeOfflineTask(t);
            }
        });
        $("#offPages")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-offpg]");
            if (!b || b.disabled) return;
            S.off.page = Math.max(1, Number(b.dataset.offpg || 1));
            refreshOffline();
        });

        // 链接分享视图
        $("#shRecvBtn")?.addEventListener("click", openShareRecvModal);
        $("#shRefreshBtn")?.addEventListener("click", () => loadMyShares());
        $("#shFilterPills")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-shst]");
            if (!b) return;
            S.sh.statusFilter = b.dataset.shst || "all";
            renderShareTable();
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
        $("#shTbody")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-shact]");
            if (!b) return;
            const it = S.sh.items[Number(b.dataset.idx)];
            if (!it) return;
            if (b.dataset.shact === "copy") {
                const txt = it.copy_url || it.share_url;
                if (txt) copyText(txt, it.receive_code ? "已复制分享链接（含提取码）" : "已复制分享链接");
            } else if (b.dataset.shact === "cancel") {
                cancelMyShare(it);
            }
        });
        $("#shPages")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-shpg]");
            if (!b || b.disabled) return;
            S.sh.page = Math.max(1, Number(b.dataset.shpg || 1));
            loadMyShares();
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
                if (window.HubDrive && window.HubDrive.openLocation) {
                    window.HubDrive.openLocation({ kind: "115", cid: S.target.cid });
                }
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
    }

    bindEvents();
    window.HubLinks = { open, close, isActive, activeMode, refresh, onLeave };
})();
