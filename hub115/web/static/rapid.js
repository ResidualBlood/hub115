/* hub115 GD -> 115 纯秒传弹窗与持久化任务抽屉模块（原生 JS，零依赖） */
(function () {
    "use strict";
    const H = window.Hub;
    if (!H) return;
    const { $, $$, esc, ic, api, toast, confirmDlg, fmtBytes, fmtNum, fmtShortTs } = H;

    const ACTIVE_STATES = new Set(["queued", "scanning", "running", "waiting_sync", "cancelling"]);
    const STATE_META = {
        queued: { lbl: "排队中", cls: "b-gray" },
        scanning: { lbl: "扫描目录", cls: "b-blue" },
        running: { lbl: "秒传中", cls: "b-blue" },
        waiting_sync: { lbl: "等待全量同步", cls: "b-amber" },
        paused: { lbl: "已暂停", cls: "b-amber" },
        cancelling: { lbl: "终止中…", cls: "b-amber" },
        cancelled: { lbl: "已终止", cls: "b-gray" },
        done: { lbl: "已完成", cls: "b-green" },
        failed: { lbl: "失败", cls: "b-red" },
    };
    const ITEM_STATE_ZH = {
        pending: ["待处理", "b-gray"],
        ok: ["成功", "b-green"],
        exists: ["已存在", "b-cyan"],
        miss: ["未命中", "b-amber"],
        need_upload: ["待实体上传", "b-blue"],
        uploading: ["实体上传中", "b-blue"],
        quota_deferred: ["配额延后", "b-amber"],
        too_large: ["超单日上限", "b-red"],
        no_sha1: ["无 SHA-1", "b-gray"],
        filtered: ["已过滤", "b-gray"],
        skipped: ["已跳过", "b-gray"],
        conflict: ["同名冲突", "b-amber"],
        uncertain: ["对账中", "b-blue"],
        failed: ["失败", "b-red"],
    };

    function fmtCountdown(targetTs) {
        const rem = Math.max(0, Math.floor(Number(targetTs || 0) - Date.now() / 1000));
        if (!rem) return "即将恢复";
        const h = Math.floor(rem / 3600);
        const m = Math.floor((rem % 3600) / 60);
        const s = rem % 60;
        const p = (n) => String(n).padStart(2, "0");
        return h > 0 ? `${p(h)}:${p(m)}:${p(s)}` : `${p(m)}:${p(s)}`;
    }

    const R = {
        // 创建弹窗状态
        srcDriveId: 0,
        srcDriveName: "",
        srcItems: [],
        dstCid: "0",
        dstPath: [],
        dstPage: 1,
        dstTotal: 0,
        dstScope: null,
        shortcuts: null,
        // 抽屉状态
        drawerOpen: false,
        jobs: [],
        activeCount: 0,
        pollTimer: null,
        // 明细展开状态
        detailJobId: null,
        detailState: "all",
        detailQ: "",
        detailPage: 1,
        detailTotal: 0,
        detailItems: [],
        detailSeq: 0,
        detailAbort: null,
        detailUserBusy: false,
        detailLastSig: "",
        // 跨存储任务完成追踪（自动刷新网盘双栏）
        jobStates: new Map(),
        trackedJobs: new Set(),
    };

    // ============================================================ 创建秒传任务弹窗
    async function openCreateModal(opts) {
        opts = opts || {};
        const items = opts.items || [];
        if (!items.length || !opts.driveId) {
            toast("请先选择至少一个 Google Drive 文件或文件夹", "info");
            return;
        }
        R.srcDriveId = Number(opts.driveId);
        R.srcDriveName = String(opts.driveName || "Google Drive");
        R.srcItems = items;
        R.dstCid = (opts.dstCid !== undefined && opts.dstCid !== null && String(opts.dstCid) !== "")
            ? String(opts.dstCid)
            : (localStorage.getItem("hub115_rapid_last_dst") || "0");
        R.dstPage = 1;

        const dirsN = items.filter((x) => x.is_dir).length;
        const filesN = items.length - dirsN;
        const titleSub = items.length === 1
            ? `「${items[0].name}」`
            : `${items.length} 项（${dirsN ? dirsN + " 文件夹" : ""}${dirsN && filesN ? "、" : ""}${filesN ? filesN + " 文件" : ""}）`;
        $("#rpCreateTitle").textContent = `秒传到 115 · ${titleSub}`;

        const defs = (window.HubClouds && window.HubClouds.getRapidDefaults()) || { concurrency: 4, conflict: "replace", clean_empty_dirs: true };
        const hasDirs = dirsN > 0;
        $("#rpDirModeField").style.display = hasDirs ? "" : "none";
        const defaultDm = opts.defaultDirMode || (hasDirs && items.length === 1 ? "contents" : "keep_root");
        const defaultSm = opts.defaultSyncMode || (hasDirs ? "sync" : "copy");
        R.titleSub = titleSub;
        setTransMode(opts.defaultTransMode || "rapid_only");
        setDirMode(hasDirs ? defaultDm : "keep_root");
        setSyncMode(defaultSm);
        $("#rpOptClean").checked = defs.clean_empty_dirs !== false;
        $("#rpOptConflict").value = defs.conflict || "replace";
        $("#rpOptFilter").value = "all";
        setConcurrency(Number(defs.concurrency || 4));
        renderPathPreview();

        // 拉取 115 Emby 快捷目录
        try {
            R.shortcuts = await api("/api/drive/shortcuts");
        } catch (_) {
            R.shortcuts = null;
        }
        const quick = [{ cid: "0", label: "115 根目录" }];
        if (R.shortcuts && R.shortcuts.mappings) {
            R.shortcuts.mappings.filter((m) => m.enabled && m.cid).slice(0, 12).forEach((m) => {
                quick.push({ cid: m.cid, label: m.label || m.name });
            });
        }
        $("#rpDstQuick").innerHTML = quick.map((q) =>
            `<button type="button" data-rpdq="${esc(q.cid)}">${esc(q.label)}</button>`
        ).join("");

        $("#rpCreateModal").classList.add("show");
        loadDstDirs();
    }

    function setConcurrency(val) {
        const v = Math.max(1, Math.min(5, Number(val || 4)));
        $("#rpOptConc").dataset.val = String(v);
        $$("#rpOptConc button").forEach((b) => b.classList.toggle("on", Number(b.dataset.c) === v));
    }

    function setTransMode(mode) {
        const m = mode === "rapid_then_upload" ? "rapid_then_upload" : "rapid_only";
        const seg = $("#rpOptTransMode");
        if (seg) {
            seg.dataset.val = m;
            $$("#rpOptTransMode button").forEach((b) => b.classList.toggle("on", b.dataset.tm === m));
        }
        const note = $("#rpModeNote");
        if (note) {
            if (m === "rapid_then_upload") {
                note.innerHTML = `${ic("upload")}<span><b>秒传优先 + 实体上传兜底</b>：先走 115 4.0 秒传，未命中自动流式下载 GD 直传 115 OSS（受 <b>24h 750 GB 配额硬熔断</b>保护，超限自动挂起续传）。</span>`;
            } else {
                note.innerHTML = `${ic("zap")}<span><b>纯秒传模式</b>：仅调用 115 4.0 秒传与极小 Range 校验，未命中直接跳过，<b>绝不下载或上传实体文件</b>。</span>`;
            }
        }
        renderPathPreview();
    }

    function setSyncMode(mode) {
        const m = mode === "sync" ? "sync" : "copy";
        $("#rpOptSyncMode").dataset.val = m;
        $$("#rpOptSyncMode button").forEach((b) => b.classList.toggle("on", b.dataset.sm === m));
        if (R.titleSub) {
            $("#rpCreateTitle").textContent = (m === "sync" ? "镜像同步到 115 · " : "同步复制到 115 · ") + R.titleSub;
        }
        const sub = $("#rpCreateSubmit");
        if (sub) {
            const tm = ($("#rpOptTransMode") && $("#rpOptTransMode").dataset.val) || "rapid_only";
            const lbl = m === "sync"
                ? (tm === "rapid_then_upload" ? "开始镜像备份" : "开始镜像同步")
                : (tm === "rapid_then_upload" ? "开始秒传+上传" : "开始秒传复制");
            sub.innerHTML = ic(m === "sync" ? "refresh" : "zap") + lbl;
        }
        renderPathPreview();
    }

    function setDirMode(mode) {
        const m = ["contents", "keep_root", "flatten"].includes(mode) ? mode : "keep_root";
        $("#rpOptDirMode").dataset.val = m;
        $$("#rpOptDirMode button").forEach((b) => b.classList.toggle("on", b.dataset.dm === m));
        renderPathPreview();
    }

    function renderPathPreview() {
        const el = $("#rpPathPreview");
        if (!el) return;
        const basePath = (R.dstPath && R.dstPath.length)
            ? ("/" + R.dstPath.map((n) => n.name).join("/"))
            : "/";
        const basePrefix = basePath === "/" ? "/" : (basePath + "/");
        const dm = $("#rpOptDirMode").dataset.val || "keep_root";
        const sm = $("#rpOptSyncMode").dataset.val || "copy";
        const items = R.srcItems || [];
        const dirs = items.filter((x) => x.is_dir);
        const files = items.filter((x) => !x.is_dir);

        let pathHtml = "";
        let desc = "";
        if (!dirs.length) {
            const sample = files[0] ? files[0].name : "示例文件.mkv";
            pathHtml = `<span>${esc(basePrefix)}</span><span class="rp-pv-hl">${esc(sample)}</span>`;
            desc = files.length > 1
                ? `已选 ${files.length} 个文件将直接秒传到当前目标目录下`
                : "文件将直接秒传到当前目标目录下";
        } else if (dm === "contents") {
            const d0 = dirs[0].name;
            pathHtml = `<span>${esc(basePrefix)}</span><span class="rp-pv-hl">&lt;子目录&gt;/&lt;文件&gt;</span>`;
            desc = dirs.length === 1
                ? `对齐模式：直接把「${d0}」里的全部子目录和文件同步进当前目标目录，不会多建一层 ${d0} 目录`
                : `对齐模式：合并所选 ${dirs.length} 个文件夹的内部子项直接同步到当前目标目录`;
        } else if (dm === "keep_root") {
            const d0 = dirs[0].name;
            pathHtml = `<span>${esc(basePrefix)}</span><b>${esc(d0)}/</b><span class="rp-pv-hl">&lt;子目录&gt;/&lt;文件&gt;</span>`;
            desc = dirs.length === 1
                ? `含外层目录：会在目标目录下保留「${d0}」这一层父目录`
                : `含外层目录：会在目标目录下分别保留所选的 ${dirs.length} 个父目录`;
        } else {
            pathHtml = `<span>${esc(basePrefix)}</span><span class="rp-pv-hl">&lt;全部文件&gt;</span>`;
            desc = "展平模式：忽略所有子目录层级，所有文件直接平铺到当前目标目录";
        }

        let syncNote = "";
        let blockSubmit = false;
        if (sm === "sync") {
            if (R.dstCid === "0") {
                blockSubmit = true;
                syncNote = `<div class="rp-preview-warn err">⚠ 安全拦截：禁止对 115 网盘根目录执行「镜像同步」，请先点进具体的目标子目录（如 #Hot）。</div>`;
            } else {
                const scopeStr = (dm === "keep_root" && dirs.length)
                    ? `${basePrefix}${dirs[0].name}${dirs.length > 1 ? ` 等 ${dirs.length} 个子目录` : ""}`
                    : basePath;
                const flt = $("#rpOptFilter") ? $("#rpOptFilter").value : "all";
                const embyZero = (R.dstScope && R.dstScope.controlled && flt === "media")
                    ? " · 已启用 <b>Emby 0-API 本地索引对比</b>"
                    : "";
                syncNote = `<div class="rp-preview-warn">⚡ <b>镜像同步 (rclone sync)</b>：同 SHA-1 改名/移动自动批量复用，完成后批量清理 <code>${esc(scopeStr)}</code> 内谷歌已删除的多余文件与空目录（遇到任何报错或空源将自动熔断不删除）${embyZero}。</div>`;
            }
        }
        el.innerHTML = `<div class="rp-preview-lbl"><span>实际落盘路径预览</span><span class="mono">${esc(basePath)}</span></div>
            <div class="rp-preview-path">${pathHtml}</div>
            <div class="rp-preview-desc">${esc(desc)}</div>${syncNote}`;
        const sub = $("#rpCreateSubmit");
        if (sub && R.dstScope !== undefined) sub.disabled = blockSubmit;
    }

    async function loadDstDirs() {
        const box = $("#rpDstList");
        box.innerHTML = `<div class="empty" style="padding:24px 0">正在加载 115 目录…</div>`;
        const off = (Math.max(1, R.dstPage) - 1) * 100;
        try {
            const d = await api(`/api/drive/dirs?cid=${encodeURIComponent(R.dstCid)}&offset=${off}&limit=100`);
            R.dstPath = d.path || [];
            R.dstTotal = Number(d.count || 0);
            R.dstScope = d.scope || null;

            const nodes = [{ cid: "0", name: "115 根目录" }, ...R.dstPath];
            $("#rpDstCrumb").innerHTML = nodes.map((n, i) => {
                const isLast = i === nodes.length - 1;
                return `${i > 0 ? '<span class="sep">/</span>' : ""}<button type="button" class="${isLast ? "cur" : ""}" data-rpdc="${esc(n.cid)}">${esc(n.name)}</button>`;
            }).join("");

            const dirs = (d.items || []).filter((it) => it.is_dir);
            box.innerHTML = dirs.length
                ? dirs.map((it) => `<div class="drv-mv-row" data-rpddir="${esc(it.id)}">
                    <span class="drv-ic dir">${ic("folder")}</span>
                    <span class="drv-name-txt">${esc(it.name)}</span>
                    ${it.ctrl === "root" ? '<span class="drv-tag emby">EMBY</span>' : ""}
                </div>`).join("")
                : `<div class="empty" style="padding:22px 0">此目录下无子文件夹</div>`;

            const totalP = Math.max(1, Math.ceil(R.dstTotal / 100));
            const pg = $("#rpDstPager");
            if (totalP > 1) {
                pg.style.display = "flex";
                pg.innerHTML = `<span>第 ${R.dstPage}/${totalP} 页（共 ${fmtNum(R.dstTotal)} 个目录）</span>
                    <div style="display:flex;gap:6px">
                        <button class="btn btn-ghost btn-xs" type="button" data-rpdpg="${R.dstPage - 1}" ${R.dstPage <= 1 ? "disabled" : ""}>上一页</button>
                        <button class="btn btn-ghost btn-xs" type="button" data-rpdpg="${R.dstPage + 1}" ${R.dstPage >= totalP ? "disabled" : ""}>下一页</button>
                    </div>`;
            } else {
                pg.style.display = "none";
            }

            const hint = $("#rpDstScopeHint");
            if (R.dstScope && R.dstScope.controlled) {
                hint.className = "rp-scope-hint emby";
                hint.innerHTML = `✓ 目标位于 Emby 映射「<b>${esc(R.dstScope.label || R.dstScope.mapping)}</b>」：秒传命中后 10–40 秒内自动生成本地 STRM 并通知 Emby 刷新`;
            } else {
                hint.className = "rp-scope-hint";
                hint.textContent = "目标为普通 115 目录（非 Emby 映射，不生成本地 STRM）";
            }
            $("#rpCreateSubmit").disabled = false;
            renderPathPreview();
        } catch (e) {
            if (R.dstCid !== "0") {
                R.dstCid = "0";
                loadDstDirs();
                return;
            }
            box.innerHTML = `<div class="empty" style="padding:24px 0;color:var(--danger)">${esc(e.message)}</div>`;
            $("#rpCreateSubmit").disabled = true;
        }
    }

    async function submitCreateJob() {
        const btn = $("#rpCreateSubmit");
        btn.disabled = true;
        try {
            const conc = Number($("#rpOptConc").dataset.val || 4);
            const dirMode = $("#rpOptDirMode").dataset.val || "keep_root";
            const syncMode = $("#rpOptSyncMode").dataset.val || "copy";
            const transMode = ($("#rpOptTransMode") && $("#rpOptTransMode").dataset.val) || "rapid_only";
            const res = await api("/api/rapid/jobs", {
                body: {
                    drive_id: R.srcDriveId,
                    ids: R.srcItems.map((x) => x.id),
                    dst_cid: R.dstCid,
                    options: {
                        transfer_mode: transMode,
                        sync_mode: syncMode,
                        dir_mode: dirMode,
                        preserve_structure: dirMode !== "flatten",
                        clean_empty_dirs: $("#rpOptClean").checked,
                        conflict: $("#rpOptConflict").value,
                        file_filter: $("#rpOptFilter").value,
                        concurrency: conc,
                    },
                },
            });
            localStorage.setItem("hub115_rapid_last_dst", R.dstCid);
            $("#rpCreateModal").classList.remove("show");
            const modeTxt = transMode === "rapid_then_upload" ? "秒传+实体上传兜底" : "纯秒传";
            toast(`已创建任务 #${res.job_id}（${conc} 线程 · ${modeTxt}）`, "ok");
            if (res && res.job_id) R.trackedJobs.add(Number(res.job_id));
            openDrawer();
        } catch (e) {
            toast(e.message, "err");
        } finally {
            btn.disabled = false;
        }
    }

    // ============================================================ 右侧持久化任务抽屉
    function trackJob(jobId) {
        const jid = Number(jobId || 0);
        if (jid > 0) R.trackedJobs.add(jid);
        pollJobs().catch(() => {});
        ensurePolling();
    }

    function ensurePolling() {
        const onTasksPage = location.hash.startsWith("#tasks");
        const onDrivePage = location.hash.startsWith("#drive");
        const hasPending = R.activeCount > 0 || R.trackedJobs.size > 0;
        const need = (R.drawerOpen || hasPending) && !onTasksPage;
        const ms = (R.drawerOpen || (onDrivePage && hasPending)) ? 2000 : 5000;
        if (need && (!R.pollTimer || R.pollMs !== ms)) {
            if (R.pollTimer) clearInterval(R.pollTimer);
            R.pollMs = ms;
            R.pollTimer = setInterval(() => {
                if (document.hidden || location.hash.startsWith("#tasks")) return;
                pollJobs().catch(() => {});
            }, ms);
        } else if (!need && R.pollTimer) {
            clearInterval(R.pollTimer);
            R.pollTimer = null;
            R.pollMs = 0;
        }
    }

    function ingestJobs(nextJobs, activeCount) {
        const list = Array.isArray(nextJobs) ? nextJobs : [];
        const finished = [];
        for (const j of list) {
            const jid = Number(j.id || 0);
            if (!jid) continue;
            const prevSt = R.jobStates.get(jid);
            const wasActive = (prevSt && ACTIVE_STATES.has(prevSt)) || R.trackedJobs.has(jid);
            const nowInactive = !ACTIVE_STATES.has(j.state);
            if (wasActive && nowInactive) {
                R.trackedJobs.delete(jid);
                if (j.state === "done" || Number(j.n_ok || 0) > 0 || Number(j.n_uploaded || 0) > 0) {
                    finished.push(j);
                }
            }
            R.jobStates.set(jid, j.state);
        }
        R.jobs = list;
        if (activeCount !== undefined && activeCount !== null) {
            R.activeCount = Number(activeCount || 0);
        } else {
            R.activeCount = list.filter((x) => ACTIVE_STATES.has(x.state)).length;
        }
        if (finished.length && window.HubDrive && typeof window.HubDrive.onTransferJobFinished === "function") {
            finished.forEach((fj) => {
                try { window.HubDrive.onTransferJobFinished(fj); } catch (_) {}
            });
        }
    }

    async function pollJobs() {
        const d = await api("/api/rapid/jobs?limit=40");
        ingestJobs(d.jobs || [], d.active_count);
        const badge = $("#tasksNavBadge");
        if (badge && !location.hash.startsWith("#tasks")) {
            badge.textContent = String(R.activeCount);
            badge.style.display = R.activeCount > 0 ? "" : "none";
        }
        if (R.drawerOpen) {
            // 明细已展开且状态未变时就地刷新；若任务状态切换（如 scanning -> running/done）且未在输入框打字，重绘卡片确保徽章/进度条/按钮立即同步
            const hasDetailDom = !!(R.detailJobId && $("#rpDetailBox") && $("#rpDetList"));
            const openJ = R.detailJobId ? R.jobs.find((x) => Number(x.id) === Number(R.detailJobId)) : null;
            const stateChanged = !!(openJ && R.detailLastState && openJ.state !== R.detailLastState);
            const typingInDet = !!(document.activeElement && document.activeElement.id === "rpDetSearch");
            if (openJ) R.detailLastState = openJ.state;
            if (!hasDetailDom || (stateChanged && !typingInDet)) {
                renderDrawerJobs();
            } else {
                updateDrawerSummaryInPlace();
            }
            if (R.detailJobId && !R.detailUserBusy) {
                const j = openJ;
                if (j) {
                    const sig = `${j.state}:${j.n_total}:${j.n_done}`;
                    if (ACTIVE_STATES.has(j.state) || sig !== R.detailLastSig) {
                        R.detailLastSig = sig;
                        loadJobItems({ inPlace: true, silent: true }).catch(() => {});
                    }
                }
            }
        }
        ensurePolling();
    }

    function updateDrawerSummaryInPlace() {
        for (const j of R.jobs) {
            const stEl = $(`[data-rpjstat="${j.id}"]`);
            if (!stEl) continue;
            const opts = j.options || {};
            const dstKind = (opts.dst_endpoint && opts.dst_endpoint.kind) || "115";
            const dstIs115 = dstKind === "115";
            const nUp = Number(j.n_uploaded || 0);
            const nRapid = Math.max(0, Number(j.n_ok || 0) - nUp);
            const nUploading = Number(j.n_uploading || 0);
            const nNeedUp = Number(j.n_need_upload || 0);
            const nQdef = Number(j.n_quota_deferred || 0);
            const okLead = dstIs115
                ? `<span class="st-ok">秒传 <b>${fmtNum(nRapid)}</b></span>`
                : `<span class="st-ok">完成 <b>${fmtNum(Number(j.n_ok || 0))}</b></span>`;
            stEl.innerHTML = okLead
                + (dstIs115 && nUp ? `<span class="st-up">实体上传 <b>${fmtNum(nUp)}</b> (${(Number(j.bytes_uploaded || 0) / 1e9).toFixed(2)} GB)</span>` : "")
                + (j.n_exists ? `<span class="st-ex">已存在 <b>${fmtNum(j.n_exists)}</b></span>` : "")
                + (nUploading ? `<span class="st-up">${dstIs115 ? "正在上传" : "传输中"} <b>${fmtNum(nUploading)}</b></span>` : "")
                + (nNeedUp ? `<span style="color:var(--primary-2)">${dstIs115 ? "待上传" : "待传输"} <b>${fmtNum(nNeedUp)}</b></span>` : "")
                + (nQdef ? `<span class="st-ms">配额延后 <b>${fmtNum(nQdef)}</b></span>` : "")
                + (j.n_miss ? `<span class="st-ms">未命中 <b>${fmtNum(j.n_miss)}</b></span>` : "")
                + (j.n_conflict ? `<span class="st-cf">冲突 <b>${fmtNum(j.n_conflict)}</b></span>` : "")
                + ((j.n_no_sha1 + j.n_filtered) ? `<span class="st-sk">跳过 <b>${fmtNum(j.n_no_sha1 + j.n_filtered)}</b></span>` : "")
                + (j.n_failed ? `<span class="st-er">失败 <b>${fmtNum(j.n_failed)}</b></span>` : "")
                + `<span class="mono hint" style="margin-left:auto">${fmtNum(j.n_done)}/${fmtNum(j.n_total)}${j.bytes_ok ? ` · ${fmtBytes(j.bytes_ok)}` : ""}</span>`;
        }
    }

    function openDrawer() {
        R.drawerOpen = true;
        $("#rpDrawerMask").classList.add("show");
        $("#rpDrawer").classList.add("show");
        pollJobs().catch((e) => toast(e.message, "err"));
        ensurePolling();
    }

    function closeDrawer() {
        R.drawerOpen = false;
        $("#rpDrawerMask").classList.remove("show");
        $("#rpDrawer").classList.remove("show");
        ensurePolling();
    }

    function openDrawerForJob(jobId) {
        R.detailJobId = Number(jobId || 0) || null;
        R.detailState = "all";
        R.detailQ = "";
        R.detailPage = 1;
        R.detailLastSig = "";
        openDrawer();
        if (R.detailJobId) {
            loadJobItems().catch(() => {});
        }
    }

    function renderJobCard(j) {
        let sm = STATE_META[j.state] || { lbl: j.state, cls: "b-gray" };
        const isQuotaWait = j.state === "queued" && j.wait_reason === "quota" && Number(j.cooldown_until || 0) > 0;
        if (isQuotaWait) {
            sm = { lbl: `等待配额 ${fmtCountdown(j.cooldown_until)}`, cls: "b-amber" };
        } else if (j.state === "queued" && String(j.wait_reason || "").startsWith("risk")) {
            sm = { lbl: `风控冷却 ${fmtCountdown(j.cooldown_until)}`, cls: "b-amber" };
        }
        const isActive = ACTIVE_STATES.has(j.state);
        const tot = Math.max(1, Number(j.n_total || 0));
        const pct = (n) => ((Number(n || 0) / tot) * 100).toFixed(2);
        const opts = j.options || {};
        const srcKind = (opts.src_endpoint && opts.src_endpoint.kind) || "gdrive";
        const dstKind = (opts.dst_endpoint && opts.dst_endpoint.kind) || "115";
        const dstIs115 = dstKind === "115";
        const isMove = opts.move_delete_source === true || opts.drive_transfer_mode === "move" || opts.delete_source_after_copy === true;
        const isSync = opts.sync_mode === "sync";
        const isUploadMode = opts.transfer_mode === "rapid_then_upload";
        if (j.state === "running") {
            if (!dstIs115) {
                sm = { lbl: ["local", "smb", "sftp"].includes(dstKind) ? "下载/传输中" : "传输中", cls: "b-blue" };
            } else if (srcKind !== "gdrive") {
                sm = { lbl: isUploadMode ? "传输中" : "秒传中", cls: "b-blue" };
            }
        }
        const confLbl = opts.conflict === "skip" ? "跳过" : (opts.conflict === "rename" ? "改名" : "覆盖");
        const concLbl = `${opts.concurrency || 4} 线程`;
        const maps = j.target_mappings_list || [];
        const ss = j.sync_stats || {};
        if (j.state === "done" && ss.scan_incomplete) sm = { lbl: "扫描不全", cls: "b-amber" };
        const nUploaded = Number(j.n_uploaded || 0);
        const nUploading = Number(j.n_uploading || 0);
        const nNeedUp = Number(j.n_need_upload || 0);
        const nQuotaDef = Number(j.n_quota_deferred || 0);
        const nUncertain = Number(j.n_uncertain || 0);
        const nRetryFail = Number(j.n_failed || 0) + nUncertain;
        const nDeferred = (nUploading + nNeedUp + nQuotaDef) || Number(j.n_deferred || 0);
        const bytesUp = Number(j.bytes_uploaded || 0);
        const hasSyncBar = isSync && (ss.moved || ss.renamed || ss.pruned_files || ss.pruned_dirs || ss.prune_held);
        const syncBarHtml = hasSyncBar
            ? `<div class="rp-sync-bar">
                ${ss.moved ? `<span>批量移动复用 <b>${fmtNum(ss.moved)}</b></span>` : ""}
                ${ss.renamed ? `<span>批量改名复用 <b>${fmtNum(ss.renamed)}</b></span>` : ""}
                ${(ss.pruned_files || ss.pruned_dirs) ? `<span>镜像清理 <b>${fmtNum(ss.pruned_files || 0)}</b> 文件 / <b>${fmtNum(ss.pruned_dirs || 0)}</b> 目录</span>` : ""}
                ${ss.prune_held ? `<span class="warn-t">⚠ ${esc(ss.prune_held)}</span>` : ""}
            </div>`
            : "";

        const nRapidOk = dstIs115 ? Math.max(0, Number(j.n_ok || 0) - nUploaded) : Number(j.n_ok || 0);
        const segBar = j.n_total > 0
            ? `<div class="rp-segbar" title="${dstIs115 ? `秒传 ${nRapidOk} · 实体上传 ${nUploaded}` : `完成 ${nRapidOk}`} · 已存在 ${j.n_exists} · 延后 ${nDeferred} · 未命中 ${j.n_miss} · 失败 ${j.n_failed}">
                <i class="s-ok" style="width:${pct(nRapidOk)}%"></i>
                <i class="s-up" style="width:${pct(dstIs115 ? nUploaded : 0)}%"></i>
                <i class="s-ex" style="width:${pct(j.n_exists)}%"></i>
                <i class="s-df" style="width:${pct(nDeferred)}%"></i>
                <i class="s-ms" style="width:${pct(j.n_miss)}%"></i>
                <i class="s-cf" style="width:${pct(j.n_conflict)}%"></i>
                <i class="s-sk" style="width:${pct(j.n_no_sha1 + j.n_filtered)}%"></i>
                <i class="s-er" style="width:${pct(j.n_failed)}%"></i>
            </div>`
            : `<div class="rp-segbar"><i class="s-scan" style="width:${j.state === "scanning" ? "35%" : (j.state === "done" ? "100%" : "0%")}"></i></div>`;

        const acts = [];
        if (isActive && j.state !== "cancelling") {
            acts.push(`<button class="btn btn-ghost btn-xs" type="button" data-rpact="pause" data-jid="${j.id}">暂停</button>`);
            acts.push(`<button class="btn btn-soft-danger btn-xs" type="button" data-rpact="cancel" data-jid="${j.id}">终止</button>`);
        } else if (j.state === "paused" || j.state === "failed") {
            acts.push(`<button class="btn btn-primary btn-xs" type="button" data-rpact="resume" data-jid="${j.id}">继续</button>`);
            if (j.state === "paused") {
                acts.push(`<button class="btn btn-soft-danger btn-xs" type="button" data-rpact="cancel" data-jid="${j.id}">终止</button>`);
            }
        }
        if (!isActive && nRetryFail > 0) {
            acts.push(`<button class="btn btn-primary btn-xs" type="button" data-rpact="retry_failed" data-jid="${j.id}">重试失败/待核对 (${nRetryFail})</button>`);
        }
        if (!isActive && j.n_miss > 0) {
            acts.push(`<button class="btn btn-ghost btn-xs" type="button" data-rpact="retry_miss" data-jid="${j.id}" title="115 秒传库会动态扩容，过一段时间再试可能命中">重试未命中 (${j.n_miss})</button>`);
        }
        acts.push(`<button class="btn btn-ghost btn-xs" type="button" data-rpact="detail" data-jid="${j.id}">${R.detailJobId === j.id ? "收起明细" : "明细"}</button>`);
        if (j.n_total > 0) {
            acts.push(`<a class="btn btn-ghost btn-xs" href="/api/rapid/jobs/${j.id}/export.csv" download>CSV</a>`);
        }
        if (!isActive) {
            acts.push(`<button class="btn btn-ghost btn-xs" type="button" data-rpact="delete" data-jid="${j.id}" title="删除任务记录">${ic("trash")}</button>`);
        }

        const isDet = Number(R.detailJobId) === Number(j.id);
        const modeBadge = dstIs115
            ? (isUploadMode ? `<span class="badge b-blue">秒传+上传</span>` : `<span class="badge b-gray">纯秒传</span>`)
            : (["local", "smb", "sftp"].includes(dstKind) ? `<span class="badge b-blue">下载/直传</span>` : `<span class="badge b-blue">流式传输</span>`);
        const opBadge = isMove
            ? `<span class="badge b-amber">移动 move</span>`
            : (isSync ? `<span class="badge b-cyan">镜像 sync</span>` : `<span class="badge b-gray">增量 copy</span>`);
        return `<div class="rp-card ${isActive ? "active" : ""}" data-rpcard="${j.id}">
            <div class="rp-card-h">
                <div class="rp-card-title">
                    <span class="mono hint">#${j.id}</span>
                    <b>${esc(j.drive_name || "源存储")}</b>
                    <span class="hint">→</span>
                    <span class="rp-dst" title="${esc(j.dst_path || j.dst_cid)}">${esc(j.dst_path || j.dst_cid)}</span>
                </div>
                <span class="badge ${sm.cls}">${esc(sm.lbl)}</span>
            </div>
            <div class="rp-meta-row">
                ${modeBadge}
                ${opBadge}
                <span>${esc(concLbl)} · 同名${esc(confLbl)}</span>
                ${maps.length ? `<span class="badge b-green">Emby: ${esc(maps.join(","))}</span>` : ""}
                <span class="mono hint" style="margin-left:auto">${fmtShortTs(j.created_at)}</span>
            </div>
            ${segBar}
            <div class="rp-stats" data-rpjstat="${j.id}">
                ${dstIs115 ? `<span class="st-ok">秒传 <b>${fmtNum(nRapidOk)}</b></span>` : `<span class="st-ok">完成 <b>${fmtNum(nRapidOk)}</b></span>`}
                ${dstIs115 && nUploaded ? `<span class="st-up">实体上传 <b>${fmtNum(nUploaded)}</b> (${(bytesUp / 1e9).toFixed(2)} GB)</span>` : ""}
                ${j.n_exists ? `<span class="st-ex">已存在 <b>${fmtNum(j.n_exists)}</b></span>` : ""}
                ${nUploading ? `<span class="st-up">${dstIs115 ? "正在上传" : "传输中"} <b>${fmtNum(nUploading)}</b></span>` : ""}
                ${nNeedUp ? `<span style="color:var(--primary-2)">${dstIs115 ? "待上传" : "待传输"} <b>${fmtNum(nNeedUp)}</b></span>` : ""}
                ${nQuotaDef ? `<span class="st-ms">配额延后 <b>${fmtNum(nQuotaDef)}</b></span>` : ""}
                ${!nUploading && !nNeedUp && !nQuotaDef && nDeferred ? `<span class="st-ms">待传/延后 <b>${fmtNum(nDeferred)}</b></span>` : ""}
                ${j.n_miss ? `<span class="st-ms">未命中 <b>${fmtNum(j.n_miss)}</b></span>` : ""}
                ${j.n_conflict ? `<span class="st-cf">冲突 <b>${fmtNum(j.n_conflict)}</b></span>` : ""}
                ${(j.n_no_sha1 + j.n_filtered) ? `<span class="st-sk">跳过 <b>${fmtNum(j.n_no_sha1 + j.n_filtered)}</b></span>` : ""}
                ${nUncertain ? `<span class="st-ms">待核对 <b>${fmtNum(nUncertain)}</b></span>` : ""}
                ${j.n_failed ? `<span class="st-er">失败 <b>${fmtNum(j.n_failed)}</b></span>` : ""}
                <span class="mono hint" style="margin-left:auto">${fmtNum(j.n_done)}/${fmtNum(j.n_total)}${j.bytes_ok ? ` · ${fmtBytes(j.bytes_ok)}` : ""}</span>
            </div>
            ${syncBarHtml}
            ${j.current_name && isActive ? `<div class="rp-cur mono" title="${esc(j.current_name)}">当前：${esc(j.current_name)}</div>` : ""}
            ${j.error ? `<div class="rp-err">${esc(j.error)}</div>` : ""}
            <div class="rp-acts">${acts.join("")}</div>
            ${isDet ? `<div class="rp-detail" id="rpDetailBox"></div>` : ""}
        </div>`;
    }

    function renderDrawerJobs() {
        const body = $("#rpDrawerBody");
        if (!R.jobs.length) {
            body.innerHTML = `<div class="empty" style="padding:48px 16px">
                <div style="margin-bottom:6px">暂无跨云秒传任务</div>
                <div class="hint">在「云盘文件」切换到 Google Drive，勾选文件或文件夹点击「秒传到 115…」即可开始</div>
            </div>`;
            return;
        }
        body.innerHTML = R.jobs.map(renderJobCard).join("");
        if (R.detailJobId) renderJobDetailBox();
    }

    async function loadJobItems(opts) {
        opts = opts || {};
        if (!R.detailJobId) return;
        if (!opts.silent) {
            R.detailUserBusy = true;
            if (R.detailAbort) { try { R.detailAbort.abort(); } catch (_) {} }
            const lst = $("#rpDetList");
            if (lst) lst.style.opacity = "0.55";
        }
        const ctrl = new AbortController();
        if (!opts.silent) R.detailAbort = ctrl;
        const seq = ++R.detailSeq;
        const targetJid = R.detailJobId;
        const off = (Math.max(1, R.detailPage) - 1) * 50;
        try {
            const r = await fetch(
                `/api/rapid/jobs/${targetJid}/items?state=${encodeURIComponent(R.detailState)}&q=${encodeURIComponent(R.detailQ)}&offset=${off}&limit=50`,
                { credentials: "same-origin", signal: ctrl.signal }
            );
            if (r.status === 401) { location.href = "/login"; return; }
            const d = await r.json().catch(() => ({}));
            if (seq !== R.detailSeq || Number(R.detailJobId) !== Number(targetJid)) return;
            R.detailTotal = Number(d.total || 0);
            R.detailItems = d.items || [];
            renderJobDetailBox(!!opts.inPlace);
        } catch (err) {
            if (err && err.name === "AbortError") return;
        } finally {
            const lst = $("#rpDetList");
            if (lst) lst.style.opacity = "";
            if (!opts.silent && seq === R.detailSeq) R.detailUserBusy = false;
        }
    }

    function renderJobDetailListHtml() {
        return R.detailItems.length
            ? R.detailItems.map((it) => {
                const [lbl, cls] = ITEM_STATE_ZH[it.state] || [it.state, "b-gray"];
                const viaTag = it.state === "ok"
                    ? (it.via === "upload" ? `<span class="badge b-blue" style="font-size:10px">实体上传</span>` : `<span class="badge b-green" style="font-size:10px">秒传</span>`)
                    : "";
                const upProg = (it.state === "uploading" && Number(it.size || 0) > 0)
                    ? ` · ${fmtBytes(it.bytes_sent || 0)}/${fmtBytes(it.size)} (${Math.min(100, Math.round((Number(it.bytes_sent || 0) / Number(it.size)) * 100))}%)`
                    : "";
                const defTxt = (it.state === "quota_deferred" && Number(it.defer_until || 0) > 0)
                    ? ` · 预计 ${fmtCountdown(it.defer_until)} 恢复`
                    : "";
                return `<div class="rp-det-row">
                    <div class="rp-det-main">
                        <div class="rp-det-name" title="${esc((it.rel_dir ? it.rel_dir + "/" : "") + it.name)}">
                            ${it.rel_dir ? `<span class="hint">${esc(it.rel_dir)}/</span>` : ""}${esc(it.name)}
                        </div>
                        <div class="rp-det-sub">
                            <span class="mono">${fmtBytes(it.size)}${esc(upProg)}</span>
                            ${defTxt ? `<span style="color:var(--warn)">${esc(defTxt)}</span>` : ""}
                            ${it.reason ? `<span>· ${esc(it.reason)}</span>` : ""}
                        </div>
                    </div>
                    <div style="display:flex;align-items:center;gap:4px">${viaTag}<span class="badge ${cls}">${esc(lbl)}</span></div>
                </div>`;
            }).join("")
            : `<div class="empty" style="padding:18px 0">无匹配明细</div>`;
    }

    function renderJobDetailBox(inPlace) {
        const box = $("#rpDetailBox");
        if (!box) return;
        const totalP = Math.max(1, Math.ceil(R.detailTotal / 50));
        if (inPlace && $("#rpDetList")) {
            $("#rpDetList").innerHTML = renderJobDetailListHtml();
            const pg = $("#rpDetPager");
            if (pg) {
                pg.innerHTML = `<span class="hint">共 ${fmtNum(R.detailTotal)} 条 · 第 ${R.detailPage}/${totalP} 页</span>
                    <div style="display:flex;gap:6px">
                        <button class="btn btn-ghost btn-xs" type="button" data-rpdpage="${R.detailPage - 1}" ${R.detailPage <= 1 ? "disabled" : ""}>上一页</button>
                        <button class="btn btn-ghost btn-xs" type="button" data-rpdpage="${R.detailPage + 1}" ${R.detailPage >= totalP ? "disabled" : ""}>下一页</button>
                    </div>`;
            }
            return;
        }
        const filters = [
            ["all", "全部"], ["uploading", "正在上传"], ["need_upload", "待上传"], ["quota_deferred", "配额延后"],
            ["ok", "成功"], ["exists", "已存在"], ["miss", "未命中"], ["failed", "失败"],
        ];
        box.innerHTML = `
            <div class="rp-det-bar">
                <div class="rp-det-pills">
                    ${filters.map(([k, l]) => `<button type="button" class="${R.detailState === k ? "on" : ""}" data-rpdf="${k}">${l}</button>`).join("")}
                </div>
                <input class="input rp-det-q" id="rpDetSearch" value="${esc(R.detailQ)}" placeholder="筛选文件名或原因…">
            </div>
            <div class="rp-det-list" id="rpDetList">${renderJobDetailListHtml()}</div>
            <div class="rp-det-pager" id="rpDetPager">
                <span class="hint">共 ${fmtNum(R.detailTotal)} 条 · 第 ${R.detailPage}/${totalP} 页</span>
                <div style="display:flex;gap:6px">
                    <button class="btn btn-ghost btn-xs" type="button" data-rpdpage="${R.detailPage - 1}" ${R.detailPage <= 1 ? "disabled" : ""}>上一页</button>
                    <button class="btn btn-ghost btn-xs" type="button" data-rpdpage="${R.detailPage + 1}" ${R.detailPage >= totalP ? "disabled" : ""}>下一页</button>
                </div>
            </div>`;
        const sq = $("#rpDetSearch");
        if (sq) {
            let t = null;
            sq.oninput = () => {
                R.detailQ = sq.value;
                R.detailPage = 1;
                if (t) clearTimeout(t);
                t = setTimeout(() => loadJobItems({ inPlace: true }).catch(() => {}), 260);
            };
        }
    }

    async function handleJobAction(act, jid) {
        if (act === "detail") {
            if (Number(R.detailJobId) === Number(jid)) {
                R.detailJobId = null;
                R.detailItems = [];
                renderDrawerJobs();
            } else {
                R.detailJobId = Number(jid);
                R.detailState = "all";
                R.detailQ = "";
                R.detailPage = 1;
                R.detailTotal = 0;
                R.detailItems = [];
                renderDrawerJobs();
                await loadJobItems().catch((e) => toast(e.message, "err"));
            }
            return;
        }
        if (act === "delete") {
            const ok = await confirmDlg("删除任务记录", `确定删除任务 #${jid} 的历史记录及明细？<br><span class="hint">不会影响 115 或 Google Drive 上的任何文件。</span>`, { ok: "删除", danger: true });
            if (!ok) return;
            await api(`/api/rapid/jobs/${jid}`, { method: "DELETE" });
            if (Number(R.detailJobId) === Number(jid)) R.detailJobId = null;
            toast(`已删除任务 #${jid}`, "ok");
            await pollJobs();
            return;
        }
        if (act === "cancel") {
            const ok = await confirmDlg("终止任务", `确定终止任务 #${jid}？已命中的文件会保留，活跃 OSS 分片会话和新建空目录将被自动清理。`, { ok: "终止", danger: true });
            if (!ok) return;
        }
        const res = await api(`/api/rapid/jobs/${jid}/${act}`, { body: {} });
        if (act === "retry_failed" || act === "retry_miss") {
            toast(res.requeued > 0 ? `已重新入队 ${res.requeued} 个文件` : "没有可重试的文件", res.requeued > 0 ? "ok" : "info");
        } else {
            const msgMap = { pause: "已发送暂停指令", resume: "任务已重新加入队列", cancel: "已发送终止指令" };
            toast(msgMap[act] || "操作已提交", "ok");
        }
        await pollJobs();
    }

    function bindRapid() {
        $("#rpDrawerClose").onclick = closeDrawer;
        $("#rpDrawerMask").onclick = closeDrawer;
        document.addEventListener("keydown", (ev) => { if (ev.key === "Escape" && R.drawerOpen) closeDrawer(); });
        $("#rpDrawerRefresh").onclick = () => pollJobs().then(() => toast("已刷新", "ok")).catch((e) => toast(e.message, "err"));
        const fb = $("#rpDrawerFullBtn");
        if (fb) fb.onclick = () => {
            const jid = R.detailJobId;
            closeDrawer();
            if (window.Hub && typeof window.Hub.go === "function") {
                window.Hub.go(jid ? ("tasks/" + jid) : "tasks");
            }
        };

        // 秒传创建弹窗事件
        $("#rpDstQuick").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-rpdq]");
            if (!b) return;
            R.dstCid = b.dataset.rpdq; R.dstPage = 1; loadDstDirs();
        });
        $("#rpDstCrumb").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-rpdc]");
            if (!b || b.classList.contains("cur")) return;
            R.dstCid = b.dataset.rpdc; R.dstPage = 1; loadDstDirs();
        });
        $("#rpDstList").addEventListener("click", (ev) => {
            const row = ev.target.closest("[data-rpddir]");
            if (!row) return;
            R.dstCid = row.dataset.rpddir; R.dstPage = 1; loadDstDirs();
        });
        $("#rpDstPager").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-rpdpg]");
            if (!b || b.disabled) return;
            R.dstPage = Math.max(1, Number(b.dataset.rpdpg || 1)); loadDstDirs();
        });
        const tmSeg = $("#rpOptTransMode");
        if (tmSeg) {
            tmSeg.addEventListener("click", (ev) => {
                const b = ev.target.closest("button[data-tm]");
                if (b) { setTransMode(b.dataset.tm); setSyncMode($("#rpOptSyncMode").dataset.val); }
            });
        }
        $("#rpOptSyncMode").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-sm]");
            if (b) setSyncMode(b.dataset.sm);
        });
        $("#rpOptFilter").addEventListener("change", renderPathPreview);
        $("#rpOptDirMode").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-dm]");
            if (b) setDirMode(b.dataset.dm);
        });
        $("#rpOptConc").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-c]");
            if (b) setConcurrency(Number(b.dataset.c));
        });
        $("#rpCreateSubmit").onclick = submitCreateJob;

        // 抽屉内事件委托
        $("#rpDrawerBody").addEventListener("click", (ev) => {
            const actBtn = ev.target.closest("button[data-rpact]");
            if (actBtn) {
                handleJobAction(actBtn.dataset.rpact, Number(actBtn.dataset.jid)).catch((e) => toast(e.message, "err"));
                return;
            }
            const flt = ev.target.closest("button[data-rpdf]");
            if (flt) {
                R.detailState = flt.dataset.rpdf;
                R.detailPage = 1;
                // 0ms 即时切换高亮，原地刷新列表不销毁搜索框和按钮
                $$("button[data-rpdf]", $("#rpDetailBox") || document).forEach((b) => b.classList.toggle("on", b === flt));
                loadJobItems({ inPlace: true }).catch((e) => toast(e.message, "err"));
                return;
            }
            const pg = ev.target.closest("button[data-rpdpage]");
            if (pg && !pg.disabled) {
                R.detailPage = Math.max(1, Number(pg.dataset.rpdpage || 1));
                loadJobItems({ inPlace: true }).catch((e) => toast(e.message, "err"));
            }
        });

        // 从任务中心切回云盘页时立刻补拉一次任务状态，防止切换间隙完成的任务漏刷
        window.addEventListener("hashchange", () => {
            if (!location.hash.startsWith("#tasks")) {
                if (R.trackedJobs.size > 0 || R.activeCount > 0 || location.hash.startsWith("#drive")) {
                    pollJobs().catch(() => {});
                }
            }
            ensurePolling();
        });

        // 初始轻查一次活跃任务以显示顶栏徽标
        setTimeout(() => { pollJobs().catch(() => {}); }, 600);
    }

    bindRapid();

    window.HubRapid = {
        openCreateModal,
        openDrawer,
        openDrawerForJob,
        closeDrawer,
        pollJobs,
        syncJobs: ingestJobs,
        trackJob,
        refreshBadge: () => pollJobs().catch(() => {}),
    };
})();
