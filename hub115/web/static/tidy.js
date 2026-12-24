/* hub115 115 网盘媒体智能整理 & 离线元数据库管理前端模块（原生 JS，零依赖） */
(function () {
    "use strict";
    const H = window.Hub;
    if (!H) return;
    const { $, $$, esc, ic, api, toast, confirmDlg, fmtBytes, fmtNum, go } = H;

    const ACTIVE_STATES = new Set(["queued", "running", "cancelling"]);

    const KIND_ZH = {
        preview: "预览规划",
        apply: "正式整理",
        undo_cloud: "云端回滚",
        undo_writeback: "撤销沉淀",
        metadb_import: "在线导入库",
        metadb_adopt: "识别离线库",
        metadb_verify: "离线库体检",
    };

    const STATE_META = {
        queued: ["排队中", "b-gray"],
        running: ["执行中", "b-blue"],
        cancelling: ["取消中…", "b-amber"],
        cancelled: ["已取消", "b-gray"],
        done: ["已完成", "b-green"],
        partial: ["部分完成", "b-amber"],
        failed: ["失败", "b-red"],
        interrupted: ["已中断", "b-amber"],
    };

    const EXEC_PHASES = [
        { k: "lock", lbl: "获取账号锁" },
        { k: "verify", lbl: "云端核验" },
        { k: "P0", lbl: "P0 建目录" },
        { k: "P1", lbl: "P1 前置改名" },
        { k: "P2", lbl: "P2 批量移动" },
        { k: "P3", lbl: "P3 后置改名" },
        { k: "P4", lbl: "P4 洗版/清理" },
        { k: "P6", lbl: "P6 清空目录" },
        { k: "done", lbl: "完成" },
    ];

    const TV_CATS = ["ANI", "DOC", "SHOW", "CHN", "HKG", "TWN", "JPN", "KOR", "ENG", "OTS"];

    const TD = {
        status: null,
        scanCid: "",
        scanPath: "",
        scopeInfo: null,
        tab: "start",              // start | preview | exec
        previewJobId: 0,
        previewDetail: null,
        unitCat: "all",
        unitQ: "",
        unitPage: 1,
        unitLimit: 50,
        unitTotal: 0,
        unitItems: [],
        unitExpanded: new Set(),
        unitSearchTimer: null,

        execJobId: 0,
        execDetail: null,
        execBoxHidden: false,
        execLogCollapsed: false,
        execLogTall: false,
        histCollapsed: false,
        logOffset: 0,
        logLines: [],
        pollTimer: null,
        pollSeq: 0,

        // 设置卡片导入任务轮询
        setPollTimer: null,
        setImportJobId: 0,
        candidates: null,
        histJobs: [],
        histFilter: "",
    };

    function fmtIsoShort(iso) {
        if (!iso) return "—";
        const s = String(iso).replace("T", " ").replace("Z", "");
        return s.length > 16 ? s.slice(5, 16) : s;
    }

    function fmtSpeed(bps) {
        const v = Number(bps || 0);
        if (v <= 0) return "";
        if (v >= 1048576) return (v / 1048576).toFixed(1) + " MB/s";
        if (v >= 1024) return (v / 1024).toFixed(0) + " KB/s";
        return v.toFixed(0) + " B/s";
    }

    function stateBadge(st) {
        const m = STATE_META[st] || [st || "未知", "b-gray"];
        return `<span class="badge ${m[1]}">${esc(m[0])}</span>`;
    }

    function stopModalPoll() {
        TD.pollSeq += 1;
        if (TD.pollTimer) {
            clearTimeout(TD.pollTimer);
            TD.pollTimer = null;
        }
    }

    function stopSettingsPoll() {
        if (TD.setPollTimer) {
            clearTimeout(TD.setPollTimer);
            TD.setPollTimer = null;
        }
    }

    // ============================================================ 就绪状态与顶部条
    async function refreshStatus() {
        try {
            TD.status = await api("/api/tidy/status");
        } catch (e) {
            TD.status = null;
        }
        renderModalStatusBar();
        return TD.status;
    }

    function renderModalStatusBar() {
        const bar = $("#tdReadyBar");
        if (!bar) return;
        const st = TD.status;
        if (!st) {
            bar.innerHTML = `<span class="badge b-gray">状态加载中…</span>`;
            return;
        }
        const mdb = st.metadb || {};
        let mdbBadge = `<span class="badge b-gray">离线库：纯在线模式</span>`;
        if (mdb.mode === "external" || mdb.mode === "managed") {
            if (mdb.ready) {
                const c = mdb.counts || {};
                const modeLbl = mdb.mode === "external" ? "自有库" : (mdb.origin === "created" ? "自建库" : "导入库");
                mdbBadge = `<span class="badge b-green" title="${esc(mdb.path_display || "")}">离线库(${modeLbl})：${fmtNum(c.master || 0)} 作品 · ${fmtNum(c.sha1 || 0)} 指纹</span>`;
            } else {
                mdbBadge = `<span class="badge b-red" title="${esc(mdb.error || "")}">离线库异常</span>`;
            }
        }
        const tmdbBadge = st.tmdb_ready
            ? `<span class="badge b-blue">TMDB 已就绪</span>`
            : `<span class="badge b-amber">TMDB 未配置</span>`;
        const zhLbl = st.zh_backend === "zhconv" ? "zhconv" : "内置 Unihan";
        const zhBadge = `<span class="badge b-gray" title="繁简转换后端">${esc(zhLbl)}</span>`;
        bar.innerHTML = `${mdbBadge}${tmdbBadge}${zhBadge}`;

        const guide = $("#tdNotReadyGuide");
        if (guide) {
            if (!st.ready) {
                guide.style.display = "";
                guide.innerHTML = `尚未配置 <b>TMDB API Key</b> 且未启用可用离线库。请先点右上角「整理设置」填写 TMDB Key，或一键新建/导入离线元数据库。`;
            } else if (!st.master_ready) {
                guide.style.display = "";
                guide.innerHTML = `115 主账号尚未登录，请先在「账号与缓存」登录主账号后再整理。`;
            } else {
                guide.style.display = "none";
            }
        }

        // 控制「四层沉淀」开关是否可勾选
        const sinkChk = $("#tdOptSink");
        const sinkHint = $("#tdOptSinkHint");
        if (sinkChk) {
            const canSink = !!(mdb.ready && mdb.writable);
            sinkChk.disabled = !canSink;
            if (!canSink) sinkChk.checked = false;
            if (sinkHint) {
                sinkHint.textContent = canSink
                    ? "整理成功后自动沉淀作品、SHA-1、双文件名与活别名，越整理越快"
                    : (mdb.mode === "off" ? "纯在线模式未启用离线库（可在设置一键新建空白库）" : "当前离线库只读或不可用");
            }
        }
    }

    // ============================================================ Tab 切换与打开入口
    function resolvePreviewIdForExecJob(job) {
        if (!job) return 0;
        if (job.kind === "apply" && job.parent_id) return Number(job.parent_id);
        if (job.kind === "preview" && job.state === "done") return Number(job.id);
        return 0;
    }

    function syncPreviewFromExecJob(job, det) {
        if (!job) return;
        const linkedId = resolvePreviewIdForExecJob(job);
        if (linkedId > 0) {
            if (Number(TD.previewJobId) !== linkedId) {
                TD.previewJobId = linkedId;
                TD.previewDetail = (job.kind === "preview" && det) ? det : null;
            } else if (job.kind === "preview" && det) {
                TD.previewDetail = det;
            }
        } else if (job.kind === "preview" && ACTIVE_STATES.has(job.state)) {
            TD.previewJobId = Number(job.id);
            TD.previewDetail = det || null;
        } else {
            TD.previewJobId = 0;
            TD.previewDetail = null;
        }
        updateStepBarState();
    }

    function isPreviewRunning() {
        const j = TD.previewDetail && TD.previewDetail.job;
        if (TD.previewJobId && j && Number(j.id) === Number(TD.previewJobId)) {
            return ACTIVE_STATES.has(j.state);
        }
        const ej = TD.execDetail && TD.execDetail.job;
        if (ej && ej.kind === "preview" && ACTIVE_STATES.has(ej.state)) return true;
        // 步骤 1 刚发起预览、尚未拉回 previewDetail 时
        return !!(TD.previewJobId && !j && TD.tab === "start" && $("#tdPreviewProgress") && $("#tdPreviewProgress").style.display !== "none");
    }

    function isPreviewReady() {
        if (!TD.previewJobId || isPreviewRunning()) return false;
        const j = TD.previewDetail && TD.previewDetail.job;
        if (j && Number(j.id) === Number(TD.previewJobId)) {
            return j.state === "done";
        }
        // 来自当前查看的 apply/done-preview 历史作业懒绑定：点击步骤 2 时自动按需拉取
        const ej = TD.execDetail && TD.execDetail.job;
        return !!(ej && resolvePreviewIdForExecJob(ej) === Number(TD.previewJobId));
    }

    function updateStepBarState() {
        const pBtn = $('#tdSteps .bk-step[data-tdtab="preview"]');
        if (pBtn) pBtn.classList.toggle("disabled", !isPreviewReady());
    }

    function setTab(tab) {
        TD.tab = tab;
        $$("#tdSteps .bk-step").forEach((el) => el.classList.toggle("on", el.dataset.tdtab === tab));
        $("#tdPaneStart").style.display = tab === "start" ? "" : "none";
        $("#tdPanePreview").style.display = tab === "preview" ? "" : "none";
        $("#tdPaneExec").style.display = tab === "exec" ? "" : "none";
        updateStepBarState();
        if (tab === "exec") {
            loadHistory();
        }
    }

    function fillDefaultOptionsFromStatus() {
        const defs = (TD.status && TD.status.defaults) || {};
        const mdb = (TD.status && TD.status.metadb) || {};
        $$('#tdOnlySeg button').forEach((b) => b.classList.toggle("on", b.dataset.v === "auto"));
        if ($("#tdOptWash")) $("#tdOptWash").checked = defs.wash_versions !== false;
        if ($("#tdOptKeepCn")) $("#tdOptKeepCn").checked = defs.strip_movie_chinese === false;
        if ($("#tdOptJunk")) $("#tdOptJunk").checked = !!defs.clean_junk;
        if ($("#tdOptL05")) $("#tdOptL05").checked = !!defs.use_name_size_l0;
        if ($("#tdOptNfo")) $("#tdOptNfo").checked = false;
        if ($("#tdOptSink")) $("#tdOptSink").checked = !!(mdb.ready && mdb.writable);
        if ($("#tdOptExclude")) $("#tdOptExclude").value = "";
        if ($("#tdOptIncUnm")) $("#tdOptIncUnm").checked = false;
        if ($("#tdOptIgnNeg")) $("#tdOptIgnNeg").checked = false;
    }

    async function open(target) {
        target = target || {};
        TD.scanCid = String(target.cid || "").trim();
        TD.scanPath = String(target.path || "").trim();
        TD.scopeInfo = null;
        TD.previewJobId = 0;
        TD.previewDetail = null;
        stopModalPoll();

        $("#tdSrcPath").textContent = TD.scanPath || (TD.scanCid ? `CID: ${TD.scanCid}` : "—");
        $("#tdSrcCid").textContent = TD.scanCid ? `CID ${TD.scanCid}` : "";
        $("#tdScopeBox").innerHTML = `<div class="hint">正在校验目录安全范围…</div>`;
        $("#tdPreviewProgress").style.display = "none";
        $("#tdStartBtn").disabled = true;

        setTab("start");
        $("#tidyModal").classList.add("show");

        await refreshStatus();
        fillDefaultOptionsFromStatus();

        // 若后台恰好有活动整理作业，提示并支持一键跳入监控
        const act = TD.status && TD.status.active_job;
        if (act && (act.kind === "preview" || act.kind === "apply" || act.kind === "undo_cloud")) {
            $("#tdActiveBanner").style.display = "";
            $("#tdActiveBanner").innerHTML = `当前有进行中的作业 <b>#${act.id}</b>（${esc(KIND_ZH[act.kind] || act.kind)} · ${esc(act.scan_path || "")}） <button class="btn btn-ghost btn-xs" type="button" id="tdJumpActiveBtn">查看进度</button>`;
            const jb = $("#tdJumpActiveBtn");
            if (jb) jb.onclick = () => attachRunningJob(act);
        } else {
            $("#tdActiveBanner").style.display = "none";
        }

        if (!TD.scanCid) {
            $("#tdScopeBox").innerHTML = `<div class="td-alert err">未指定待整理的 115 目录</div>`;
            return;
        }
        try {
            const sc = await api(`/api/tidy/scope?scan_cid=${encodeURIComponent(TD.scanCid)}`);
            TD.scopeInfo = sc;
            if (sc.scan && sc.scan.path) {
                TD.scanPath = sc.scan.path;
                $("#tdSrcPath").textContent = sc.scan.path;
            }
            const blocks = sc.blockers || [];
            const warns = sc.warnings || [];
            let html = "";
            if (blocks.length) {
                html += `<div class="td-alert err">${blocks.map((x) => esc(x)).join("<br>")}</div>`;
            }
            if (warns.length) {
                html += `<div class="td-alert warn">${warns.map((x) => esc(x)).join("<br>")}</div>`;
            }
            if (!blocks.length && !warns.length) {
                html = `<div class="td-alert ok">安全预检通过：将仅原地整理当前目录及其子目录内的文件（目录内相互洗版，不跨库对比）。</div>`;
            }
            $("#tdScopeBox").innerHTML = html;
            const canStart = !blocks.length && !!(TD.status && TD.status.ready && TD.status.master_ready) && !(act && ACTIVE_STATES.has(act.state));
            $("#tdStartBtn").disabled = !canStart;
        } catch (e) {
            $("#tdScopeBox").innerHTML = `<div class="td-alert err">预检失败：${esc(e.message)}</div>`;
        }
    }

    async function openHistory(focusJobId) {
        stopModalPoll();
        $("#tidyModal").classList.add("show");
        await refreshStatus();
        setTab("exec");
        if (focusJobId) {
            try {
                const det = await api(`/api/tidy/jobs/${focusJobId}`);
                const j = det.job;
                if (j && j.kind === "preview" && j.state === "done") {
                    await openPreviewResult(j.id);
                    return;
                }
                if (j) {
                    TD.execJobId = j.id;
                    TD.execDetail = det;
                    TD.execBoxHidden = false;
                    TD.execLogCollapsed = false;
                    TD.logOffset = 0;
                    TD.logLines = [];
                    syncPreviewFromExecJob(j, det);
                    renderExecDetail();
                    pollJob(j.id, "exec");
                }
            } catch (_) {}
        }
    }

    function attachRunningJob(job) {
        if (!job) return;
        if (job.kind === "preview") {
            TD.previewJobId = job.id;
            TD.previewDetail = null;
            setTab("start");
            $("#tdPreviewProgress").style.display = "";
            pollJob(job.id, "preview");
        } else {
            TD.execJobId = job.id;
            TD.execDetail = null;
            TD.logOffset = 0;
            TD.logLines = [];
            syncPreviewFromExecJob(job, null);
            setTab("exec");
            pollJob(job.id, "exec");
        }
    }

    // ============================================================ Tab 1: 发起预览
    function collectOptions() {
        const onlyBtn = $("#tdOnlySeg .on");
        const only = onlyBtn ? onlyBtn.dataset.v : "auto";
        const excl = ($("#tdOptExclude") ? $("#tdOptExclude").value : "").split("\n").map((s) => s.trim()).filter(Boolean);
        return {
            only,
            wash: !!($("#tdOptWash") && $("#tdOptWash").checked),
            keep_cn: !!($("#tdOptKeepCn") && $("#tdOptKeepCn").checked),
            clean_junk: !!($("#tdOptJunk") && $("#tdOptJunk").checked),
            match_name_size: !!($("#tdOptL05") && $("#tdOptL05").checked),
            read_nfo: !!($("#tdOptNfo") && $("#tdOptNfo").checked),
            sink: !!($("#tdOptSink") && !$("#tdOptSink").disabled && $("#tdOptSink").checked),
            exclude: excl,
            include_unmatched: !!($("#tdOptIncUnm") && $("#tdOptIncUnm").checked),
            ignore_neg_cache: !!($("#tdOptIgnNeg") && $("#tdOptIgnNeg").checked),
        };
    }

    async function startPreview() {
        if (!TD.scanCid) return;
        const btn = $("#tdStartBtn");
        btn.disabled = true;
        try {
            const res = await api("/api/tidy/preview", {
                body: { scan_cid: TD.scanCid, options: collectOptions() },
            });
            TD.previewJobId = res.job_id;
            TD.previewDetail = null;
            TD.logOffset = 0;
            TD.logLines = [];
            updateStepBarState();
            $("#tdPreviewProgress").style.display = "";
            $("#tdPrevProgTxt").textContent = "已入队，正在启动预览规划…";
            $("#tdPrevBarFill").style.width = "8%";
            $("#tdPrevLogTail").textContent = "";
            toast("已发起只读预览规划（不会改动任何云端文件）", "info");
            pollJob(res.job_id, "preview");
        } catch (e) {
            toast(e.message, "err");
            btn.disabled = false;
        }
    }

    // ============================================================ 轮询作业进度与日志
    async function pollJob(jobId, mode) {
        stopModalPoll();
        if (!$("#tidyModal").classList.contains("show")) return;
        const seq = TD.pollSeq;
        const targetId = Number(jobId);
        try {
            const [det, lg] = await Promise.all([
                api(`/api/tidy/jobs/${targetId}`),
                api(`/api/tidy/jobs/${targetId}/log?offset=${TD.logOffset}`).catch(() => null),
            ]);
            if (seq !== TD.pollSeq || !$("#tidyModal").classList.contains("show")) return;
            if (mode === "exec" && TD.execJobId && Number(TD.execJobId) !== targetId) return;
            if (lg && lg.text) {
                TD.logOffset = Number(lg.next || TD.logOffset);
                const newLines = lg.text.split("\n");
                for (const ln of newLines) {
                    if (ln !== "") TD.logLines.push(ln);
                }
                if (TD.logLines.length > 2500) TD.logLines = TD.logLines.slice(-2500);
            }
            const job = det.job;
            if (!job) return;

            if (mode === "preview") {
                TD.previewDetail = det;
                const p = job.progress || {};
                const ph = job.phase || p.phase || "";
                const cur = Number(p.cur || 0), tot = Number(p.total || 0);
                let pct = 12;
                if (ph === "tree") pct = 22;
                else if (ph === "resolve") pct = tot > 0 ? Math.min(92, 25 + Math.round((cur / tot) * 67)) : 45;
                else if (ph === "done") pct = 100;
                $("#tdPrevProgTxt").textContent = p.msg || `阶段：${ph || job.state}`;
                $("#tdPrevBarFill").style.width = pct + "%";
                const tailBox = $("#tdPrevLogTail");
                if (tailBox && TD.logLines.length) {
                    tailBox.textContent = TD.logLines.slice(-14).join("\n");
                    tailBox.scrollTop = tailBox.scrollHeight;
                }
                if (ACTIVE_STATES.has(job.state)) {
                    if (seq === TD.pollSeq) {
                        TD.pollTimer = setTimeout(() => pollJob(targetId, "preview"), 1000);
                    }
                    return;
                }
                $("#tdPreviewProgress").style.display = "none";
                $("#tdStartBtn").disabled = false;
                if (job.state === "done") {
                    toast("预览计划生成完成，请核对明细后再决定是否执行", "ok");
                    await openPreviewResult(job.id);
                } else if (job.state === "cancelled") {
                    toast("预览已取消", "info");
                } else {
                    toast(`预览失败：${job.error || "请查看日志"}`, "err");
                    TD.execJobId = job.id;
                    TD.execDetail = det;
                    setTab("exec");
                    renderExecDetail();
                }
                return;
            }

            // mode === "exec"
            TD.execDetail = det;
            syncPreviewFromExecJob(job, det);
            renderExecDetail();
            if (ACTIVE_STATES.has(job.state)) {
                if (seq === TD.pollSeq) {
                    TD.pollTimer = setTimeout(() => pollJob(targetId, "exec"), 1000);
                }
            } else {
                loadHistory();
                refreshStatus();
                if ((job.kind === "apply" || job.kind === "undo_cloud") && (job.state === "done" || job.state === "partial")) {
                    const summ = job.summary || {};
                    const tc = summ.touched_all ? "*" : (summ.touched_cids || [job.scan_cid]);
                    if (window.HubDrive && typeof window.HubDrive.invalidate === "function") {
                        window.HubDrive.invalidate(tc);
                    }
                    toast(`${KIND_ZH[job.kind] || "作业"}已完成，已自动刷新云盘目录缓存`, "ok");
                } else if (job.state === "failed") {
                    toast(`${KIND_ZH[job.kind] || "作业"}失败：${job.error || ""}`, "err");
                }
            }
        } catch (e) {
            if (seq === TD.pollSeq && $("#tidyModal").classList.contains("show")) {
                TD.pollTimer = setTimeout(() => pollJob(targetId, mode), 2500);
            }
        }
    }

    // ============================================================ Tab 2: 预览审阅
    async function openPreviewResult(jobId) {
        TD.previewJobId = Number(jobId);
        TD.unitCat = "all";
        TD.unitQ = "";
        TD.unitPage = 1;
        TD.unitExpanded.clear();
        if ($("#tdUnitSearch")) $("#tdUnitSearch").value = "";
        if ($("#tdWashConfirmChk")) $("#tdWashConfirmChk").checked = false;

        try {
            TD.previewDetail = await api(`/api/tidy/jobs/${jobId}`);
        } catch (e) {
            toast("读取预览结果失败：" + e.message, "err");
            return;
        }
        setTab("preview");
        renderPreviewHeader();
        await loadPreviewUnits();
    }

    function renderPreviewHeader() {
        const det = TD.previewDetail;
        const job = det && det.job;
        if (!job) return;
        const s = job.summary || {};
        const ops = s.ops || {};
        const washN = Number(s.wash_count || 0);
        const washBytes = Number(s.wash_bytes || 0);
        const seriesCats = s.series_cats || {};

        const cards = [
            { k: "all", lbl: "全部计划单元", v: fmtNum(s.total_ops || 0) + " 操作", cls: "" },
            { k: "movie", lbl: "电影", v: fmtNum(s.movies || 0) + " 部", cls: "c-blue" },
            { k: "concert", lbl: "演唱会", v: fmtNum(s.concerts || 0) + " 场", cls: "c-cyan" },
            { k: "tv", lbl: "剧集", v: fmtNum(s.series || 0) + " 部", cls: "c-violet" },
            { k: "wash", lbl: "目录内洗版淘汰", v: washN > 0 ? `${fmtNum(washN)} 项 · 省 ${fmtBytes(washBytes)}` : "0 项", cls: washN > 0 ? "c-amber" : "" },
            { k: "review", lbl: "待复核 (_review)", v: fmtNum(s.review || 0), cls: Number(s.review || 0) > 0 ? "c-amber" : "" },
            { k: "unmatched", lbl: "未匹配 (_unmatched)", v: fmtNum(s.unmatched || 0), cls: Number(s.unmatched || 0) > 0 ? "c-red" : "" },
        ];
        $("#tdPrevCards").innerHTML = cards.map((c) => `
            <button type="button" class="td-kpi ${c.cls} ${TD.unitCat === c.k ? "on" : ""}" data-tdcat="${c.k}">
                <span class="k">${esc(c.lbl)}</span>
                <b class="v">${esc(c.v)}</b>
            </button>
        `).join("");

        // 剧集 10 分类细分条
        const catPills = TV_CATS.filter((c) => Number(seriesCats[c] || 0) > 0).map((c) => {
            const key = `tv:${c.toLowerCase()}`;
            return `<button type="button" class="tg ${TD.unitCat === key ? "on" : ""}" data-tdcat="${key}">${c} <b>${seriesCats[c]}</b></button>`;
        });
        const catBar = $("#tdTvCatBar");
        if (catBar) {
            catBar.style.display = catPills.length ? "flex" : "none";
            catBar.innerHTML = `<span class="hint">剧集分类：</span>${catPills.join("")}`;
        }

        // 数据源命中条
        const src = s.source_stats || {};
        const parts = [];
        if (src.l0_sha1) parts.push(`L0 SHA-1 <b>${fmtNum(src.l0_sha1)}</b>`);
        if (src.l0_name_size || src.l0_size) parts.push(`L0.5 <b>${fmtNum((src.l0_name_size || 0) + (src.l0_size || 0))}</b>`);
        parts.push(`离线 L1 <b>${fmtNum(src.l1 || 0)}</b>`);
        if (src.l2_bridge) parts.push(`离线 L2 <b>${fmtNum(src.l2_bridge)}</b>`);
        parts.push(`TMDB API <b>${fmtNum(src.tmdb_api || 0)}</b>` + (src.tmdb_cache ? ` (缓存 ${fmtNum(src.tmdb_cache)})` : ""));
        if (src.douban_api) parts.push(`豆瓣 <b>${fmtNum(src.douban_api)}</b>`);
        if (s.skip_disc) parts.push(`原盘跳过 <b>${fmtNum(s.skip_disc)}</b>`);
        if (s.elapsed_sec) parts.push(`耗时 <b>${s.elapsed_sec}s</b>`);
        $("#tdSrcStats").innerHTML = `<b>预览 #${job.id}</b> <span class="sep">|</span> ` + parts.join(`<span class="sep">·</span>`) +
            ` <span class="sep">|</span> 目标：<code>${esc(s.scan_path || job.scan_path || "")}</code>（原地整理，移动 ${fmtNum(ops.move || 0)} / 删除 ${fmtNum(ops.delete || 0)}）`;

        // 删除确认强勾选（覆盖目录内洗版淘汰与杂项清理删除）
        const washBox = $("#tdWashConfirmWrap");
        const washDel = Number(s.wash_del_ops || s.wash_count || 0);
        const junkDel = Number(s.junk_del_ops || 0);
        const totalDel = washDel + junkDel;
        if (washBox) {
            if (totalDel > 0) {
                washBox.style.display = "";
                const partsDel = [];
                if (washDel > 0) partsDel.push(`<b>${fmtNum(washDel)}</b> 项洗版淘汰`);
                if (junkDel > 0) partsDel.push(`<b>${fmtNum(junkDel)}</b> 项杂项清理`);
                $("#tdWashConfirmText").innerHTML = `我已核对 ${partsDel.join("、")}删除文件（执行后直接删至 115 回收站，云端回滚无法自动恢复）`;
            } else {
                washBox.style.display = "none";
            }
        }

        const applyBtn = $("#tdApplyBtn");
        const disNote = $("#tdApplyDisNote");
        if (applyBtn) {
            const needChk = totalDel > 0 && !($("#tdWashConfirmChk") && $("#tdWashConfirmChk").checked);
            applyBtn.disabled = !det.can_apply || needChk;
        }
        if (disNote) {
            const rsn = det.disabled_reasons && det.disabled_reasons.apply;
            disNote.textContent = rsn ? rsn : "";
            disNote.style.display = rsn ? "" : "none";
        }
    }

    async function loadPreviewUnits() {
        if (!TD.previewJobId) return;
        const box = $("#tdUnitList");
        box.innerHTML = `<div class="empty" style="padding:26px 0">正在加载计划明细…</div>`;
        const off = (TD.unitPage - 1) * TD.unitLimit;
        try {
            const d = await api(`/api/tidy/jobs/${TD.previewJobId}/units?cat=${encodeURIComponent(TD.unitCat)}&q=${encodeURIComponent(TD.unitQ)}&offset=${off}&limit=${TD.unitLimit}`);
            TD.unitTotal = Number(d.total || 0);
            TD.unitItems = d.items || [];
            renderPreviewUnits();
        } catch (e) {
            box.innerHTML = `<div class="td-alert err">加载明细失败：${esc(e.message)}</div>`;
        }
    }

    function renderPreviewUnits() {
        const box = $("#tdUnitList");
        if (!TD.unitItems.length) {
            box.innerHTML = `<div class="empty" style="padding:28px 0">当前筛选条件下无变更单元</div>`;
            $("#tdUnitPager").innerHTML = "";
            return;
        }
        box.innerHTML = TD.unitItems.map((u) => {
            const ui = u.ui || {};
            const exp = TD.unitExpanded.has(u.idx);
            const cat = String(ui.category || "");
            let catBadge = `<span class="badge b-gray">${esc(cat || "其他")}</span>`;
            if (cat === "movie") catBadge = `<span class="badge b-blue">电影</span>`;
            else if (cat === "concert") catBadge = `<span class="badge b-cyan">演唱会</span>`;
            else if (cat.startsWith("tv:")) catBadge = `<span class="badge b-violet">剧集/${esc(cat.slice(3).toUpperCase())}</span>`;
            else if (cat === "review") catBadge = `<span class="badge b-amber">待复核</span>`;
            else if (cat === "unmatched") catBadge = `<span class="badge b-red">未匹配</span>`;
            else if (cat === "junk") catBadge = `<span class="badge b-gray">杂项</span>`;

            const risks = (ui.risks || []).length
                ? `<span class="badge ${(ui.fatal_risks || []).length ? "b-red" : "b-amber"}" title="${esc((ui.risks || []).join("; "))}">风险: ${esc((ui.risks || [])[0])}</span>`
                : "";
            const washTag = u.has_wash ? `<span class="badge b-amber">含洗版淘汰</span>` : "";
            const layerTag = u.source_layer ? `<span class="td-layer mono">${esc(u.source_layer)}</span>` : "";
            const targetTitle = ui.folder_name && ui.folder_name !== u.label
                ? `<span class="td-arrow">→</span><span class="td-dst-title">${esc(ui.folder_name)}</span>`
                : "";

            let opsHtml = "";
            if (exp) {
                opsHtml = `<div class="td-ops-tbl">` + (u.ops || []).map((o) => {
                    if (o.act === "delete") {
                        const win = o.wash_winner_name ? ` <span class="hint">← 保留 ${esc(o.wash_winner_name)}</span>` : "";
                        return `<div class="td-op-row del">
                            <span class="badge ${o.is_wash ? "b-amber" : "b-red"}">${o.is_wash ? "洗版淘汰" : "清理删除"}</span>
                            <span class="mono td-op-src" title="${esc(o.src_rel)}">${esc(o.src_rel)}</span>
                            <span class="mono hint">${fmtBytes(o.size)}</span>
                            <span class="td-op-rsn">${esc(o.reason)}${win}</span>
                        </div>`;
                    }
                    return `<div class="td-op-row">
                        <span class="badge b-blue">${o.act === "review" ? "复核" : (o.act === "park" ? "未匹配" : "整理")}</span>
                        <span class="mono td-op-src" title="${esc(o.src_rel)}">${esc(o.src_rel)}</span>
                        <span class="td-arrow">→</span>
                        <span class="mono td-op-dst" title="${esc(o.dst_rel)}">${esc(o.dst_rel)}</span>
                    </div>`;
                }).join("") + `</div>`;
            }

            return `<div class="td-unit ${exp ? "open" : ""}" data-tdu="${u.idx}">
                <div class="td-unit-h" data-tdu-toggle="${u.idx}">
                    <span class="td-caret">${exp ? "▾" : "▸"}</span>
                    ${catBadge}
                    <span class="td-unit-lbl" title="${esc(u.label)}">${esc(u.label)}</span>
                    ${targetTitle}
                    <span class="td-unit-meta">${washTag}${risks}${layerTag}<span class="hint mono">${u.op_count} 项</span></span>
                </div>
                ${opsHtml}
            </div>`;
        }).join("");

        const totalPages = Math.max(1, Math.ceil(TD.unitTotal / TD.unitLimit));
        $("#tdUnitPager").innerHTML = `
            <span class="hint">共 ${fmtNum(TD.unitTotal)} 个单元 · 第 ${TD.unitPage}/${totalPages} 页</span>
            <div style="margin-left:auto;display:flex;gap:6px">
                <button class="btn btn-ghost btn-xs" type="button" data-tdupg="${TD.unitPage - 1}" ${TD.unitPage <= 1 ? "disabled" : ""}>上一页</button>
                <button class="btn btn-ghost btn-xs" type="button" data-tdupg="${TD.unitPage + 1}" ${TD.unitPage >= totalPages ? "disabled" : ""}>下一页</button>
            </div>
        `;
    }

    async function confirmApplyPlan() {
        const det = TD.previewDetail;
        const job = det && det.job;
        if (!job) return;
        const s = job.summary || {};
        const washDel = Number(s.wash_del_ops || s.wash_count || 0);
        const junkDel = Number(s.junk_del_ops || 0);
        const totalDel = washDel + junkDel;
        const washReviewed = totalDel <= 0 || !!($("#tdWashConfirmChk") && $("#tdWashConfirmChk").checked);
        if (!washReviewed) {
            toast("请先勾选确认已核对删除文件明细", "err");
            return;
        }
        const ok = await confirmDlg(
            "确认正式执行 115 整理计划？",
            `将在 <code>${esc(s.scan_path || job.scan_path || "")}</code> 原地执行 <b>${fmtNum(s.total_ops || 0)}</b> 项云端操作` +
            (totalDel > 0 ? `（含 <b>${fmtNum(totalDel)}</b> 项删除至 115 回收站，不可通过回滚自动恢复）` : "") +
            `。移动/改名均写入 ops 日志支持一键无损回滚。`
        );
        if (!ok) return;
        $("#tdApplyBtn").disabled = true;
        try {
            const res = await api("/api/tidy/apply", {
                body: {
                    preview_job_id: job.id,
                    plan_sha256: job.plan_sha256 || "",
                    wash_reviewed: washReviewed,
                },
            });
            TD.execJobId = res.job_id;
            TD.execBoxHidden = false;
            TD.execLogCollapsed = false;
            TD.logOffset = 0;
            TD.logLines = [];
            setTab("exec");
            toast("已启动正式整理执行，正在实时输出进度…", "ok");
            pollJob(res.job_id, "exec");
        } catch (e) {
            toast(e.message, "err");
            renderPreviewHeader();
        }
    }

    // ============================================================ Tab 3: 执行监控与历史
    function applyExecPaneLayout() {
        const box = $("#tdExecLiveBox");
        const con = $("#tdExecLog");
        const toggleLogBtn = $("#tdExecToggleLogBtn");
        const expandLogBtn = $("#tdExecExpandLogBtn");
        const histList = $("#tdHistList");
        const histToggleBtn = $("#tdHistToggleBtn");
        const hasJob = !!(TD.execDetail && TD.execDetail.job);
        const boxVisible = hasJob && !TD.execBoxHidden;

        if (box) box.style.display = boxVisible ? "" : "none";
        if (con) {
            con.classList.toggle("collapsed", !!TD.execLogCollapsed);
            con.classList.toggle("tall", !TD.execLogCollapsed && !!TD.execLogTall);
        }
        if (toggleLogBtn) {
            toggleLogBtn.textContent = TD.execLogCollapsed ? "展开日志" : "收起日志";
        }
        if (expandLogBtn) {
            expandLogBtn.style.display = TD.execLogCollapsed ? "none" : "";
            expandLogBtn.textContent = TD.execLogTall ? "还原大小" : "放大日志";
        }
        if (histToggleBtn) {
            histToggleBtn.textContent = TD.histCollapsed ? "▸" : "▾";
        }
        if (histList) {
            histList.classList.toggle("collapsed", !!TD.histCollapsed);
            histList.classList.toggle("expanded", !TD.histCollapsed && (!boxVisible || !!TD.execLogCollapsed));
        }
    }

    function renderExecDetail() {
        const box = $("#tdExecLiveBox");
        const det = TD.execDetail;
        const job = det && det.job;
        if (!box) return;
        if (!job) {
            applyExecPaneLayout();
            return;
        }
        const isAct = ACTIVE_STATES.has(job.state);
        const ph = job.phase || "";
        const p = job.progress || {};
        const phIdx = EXEC_PHASES.findIndex((x) => x.k === ph);

        let stepsHtml = "";
        if (job.kind === "apply") {
            stepsHtml = `<div class="td-phases">` + EXEC_PHASES.map((ep, i) => {
                let cls = "";
                if (job.state === "done" || (phIdx > i)) cls = "done";
                else if (phIdx === i && isAct) cls = "on";
                return `<span class="td-ph ${cls}">${esc(ep.lbl)}</span>`;
            }).join("") + `</div>`;
        }

        const summ = job.summary || {};
        let resultLine = "";
        if (!isAct) {
            if (job.kind === "apply") {
                const dn = summ.done || {};
                resultLine = `<div class="td-res-strip">
                    <span>移动 <b>${fmtNum(dn.move || 0)}</b></span>
                    <span>待复核 <b>${fmtNum(dn.review || 0)}</b></span>
                    <span>未匹配 <b>${fmtNum(dn.park || 0)}</b></span>
                    <span>删除 <b>${fmtNum(dn.delete || 0)}</b></span>
                    <span>清目录 <b>${fmtNum(summ.empty_rm || 0)}</b></span>
                    <span>沉淀回写 <b>${fmtNum((summ.writebacks || 0) + (summ.sink_sha1 || 0))}</b></span>
                    ${Number(summ.errors || 0) > 0 ? `<span style="color:#f87171">失败 <b>${summ.errors}</b></span>` : ""}
                </div>`;
            } else if (job.kind === "undo_cloud") {
                resultLine = `<div class="td-res-strip">
                    <span>已恢复 <b>${fmtNum(summ.restored || 0)}</b></span>
                    <span>跳过 <b>${fmtNum(summ.skipped || 0)}</b></span>
                    <span>清理空目录 <b>${fmtNum(summ.dirs_removed || 0)}</b></span>
                    <span>已删不可恢复 <b>${fmtNum(summ.deleted_unrecoverable || 0)}</b></span>
                </div>`;
            }
            if (job.error) {
                resultLine += `<div class="td-alert err" style="margin-top:8px">${esc(job.error)}</div>`;
            }
        }

        $("#tdExecTitle").innerHTML = `作业 #${job.id} · ${esc(KIND_ZH[job.kind] || job.kind)} ${stateBadge(job.state)} <span class="hint mono">${esc(job.scan_path || "")}</span>`;
        $("#tdExecSub").textContent = isAct ? (p.msg || `阶段：${ph || "运行中"}`) : (summ.api_summary || "");
        $("#tdExecCancelBtn").style.display = isAct ? "" : "none";
        $("#tdExecPhases").innerHTML = stepsHtml + resultLine;

        const con = $("#tdExecLog");
        if (con) {
            con.textContent = TD.logLines.length ? TD.logLines.join("\n") : (isAct ? "等待子进程输出日志…" : "（无日志内容）");
            if (!TD.execLogCollapsed) con.scrollTop = con.scrollHeight;
        }
        applyExecPaneLayout();
    }

    async function loadHistory() {
        const box = $("#tdHistList");
        if (!box) return;
        try {
            const d = await api(`/api/tidy/jobs?task_mode=tidy&limit=50${TD.histFilter ? `&kind=${encodeURIComponent(TD.histFilter)}` : ""}`);
            TD.histJobs = d.items || [];
            renderHistory();
        } catch (e) {
            box.innerHTML = `<div class="td-alert err">加载历史失败：${esc(e.message)}</div>`;
        }
    }

    function renderHistory() {
        const box = $("#tdHistList");
        if (!box) return;
        const cntEl = $("#tdHistCount");
        if (cntEl) cntEl.textContent = TD.histJobs.length ? `(${TD.histJobs.length})` : "";
        if (!TD.histJobs.length) {
            box.innerHTML = `<div class="empty" style="padding:24px 0">暂无媒体整理记录</div>`;
            applyExecPaneLayout();
            return;
        }
        const curViewingId = (!TD.execBoxHidden && TD.execDetail && TD.execDetail.job) ? Number(TD.execDetail.job.id) : 0;
        box.innerHTML = TD.histJobs.map((j) => {
            const s = j.summary || {};
            const isViewing = curViewingId > 0 && Number(j.id) === curViewingId;
            let meta = "";
            if (j.kind === "preview") {
                meta = `电影 ${s.movies || 0} · 剧集 ${s.series || 0} · 洗版 ${s.wash_count || 0} · 操作 ${s.total_ops || 0}`;
            } else if (j.kind === "apply") {
                const dn = s.done || {};
                meta = `移动 ${dn.move || 0} · 删除 ${dn.delete || 0} · 沉淀 ${(s.writebacks || 0) + (s.sink_sha1 || 0)}` +
                    (j.undo_state ? ` · <span class="badge b-gray">${j.undo_state === "cloud_undone" ? "已云端回滚" : "部分回滚"}</span>` : "") +
                    (j.wb_state ? ` · <span class="badge b-gray">已撤销沉淀</span>` : "");
            } else if (j.kind === "metadb_import" || j.kind === "metadb_adopt") {
                meta = s.managed_file ? `已切库：${esc(s.managed_file)}` : esc(j.error || "");
            } else if (j.error) {
                meta = esc(j.error);
            }
            const btns = [];
            if (j.kind === "preview" && j.state === "done") {
                btns.push(`<button class="btn btn-primary btn-xs" type="button" data-tdh="open_preview" data-jid="${j.id}">审阅计划</button>`);
            }
            if (j.kind === "apply" && j.state === "interrupted") {
                btns.push(`<button class="btn btn-primary btn-xs" type="button" data-tdh="resume" data-jid="${j.id}">断点续跑</button>`);
            }
            if (j.kind === "apply" && ["done", "partial", "interrupted"].includes(j.state) && j.undo_state !== "cloud_undone") {
                btns.push(`<button class="btn btn-warn btn-xs" type="button" data-tdh="undo_cloud" data-jid="${j.id}">云端回滚</button>`);
            }
            if (j.kind === "apply" && j.run_id && j.wb_state !== "wb_undone" && ((s.writebacks || 0) + (s.sink_sha1 || 0) + (s.sink_live_aliases || 0)) > 0) {
                btns.push(`<button class="btn btn-ghost btn-xs" type="button" data-tdh="undo_wb" data-jid="${j.id}">撤销沉淀</button>`);
            }
            btns.push(`<button class="btn ${isViewing ? "btn-primary" : "btn-ghost"} btn-xs" type="button" data-tdh="log" data-jid="${j.id}">${isViewing ? "收起日志" : "日志"}</button>`);
            if (j.kind === "preview" || j.kind === "apply") {
                btns.push(`<a class="btn btn-ghost btn-xs" href="/api/tidy/jobs/${j.id}/report?download=1" target="_blank">报告</a>`);
            }
            if (!ACTIVE_STATES.has(j.state)) {
                btns.push(`<button class="btn btn-ghost btn-xs" type="button" data-tdh="del" data-jid="${j.id}" title="删除记录">${ic("trash")}</button>`);
            }
            return `<div class="td-hist-row${isViewing ? " on" : ""}">
                <div class="td-hist-main">
                    <div class="td-hist-top">
                        <span class="mono hint">#${j.id}</span>
                        <span class="badge b-gray">${esc(KIND_ZH[j.kind] || j.kind)}</span>
                        ${stateBadge(j.state)}
                        <span class="td-hist-path mono" title="${esc(j.scan_path || "")}">${esc(j.scan_path || "—")}</span>
                        <span class="hint mono" style="margin-left:auto">${esc(fmtIsoShort(j.created_at))}</span>
                    </div>
                    <div class="td-hist-sub">${meta}</div>
                </div>
                <div class="td-hist-acts">${btns.join("")}</div>
            </div>`;
        }).join("");
        applyExecPaneLayout();
    }

    async function handleHistoryAction(act, jid) {
        if (act === "open_preview") {
            await openPreviewResult(jid);
            return;
        }
        if (act === "log") {
            if (!TD.execBoxHidden && TD.execDetail && TD.execDetail.job && Number(TD.execDetail.job.id) === Number(jid)) {
                TD.execBoxHidden = true;
                applyExecPaneLayout();
                renderHistory();
                return;
            }
            TD.execJobId = jid;
            TD.execDetail = null;
            TD.execBoxHidden = false;
            TD.execLogCollapsed = false;
            TD.logOffset = 0;
            TD.logLines = [];
            const cachedJob = (TD.histJobs || []).find((x) => Number(x.id) === Number(jid));
            if (cachedJob) {
                syncPreviewFromExecJob(cachedJob, null);
            } else {
                TD.previewJobId = 0;
                TD.previewDetail = null;
                updateStepBarState();
            }
            await pollJob(jid, "exec");
            renderHistory();
            return;
        }
        if (act === "resume") {
            try {
                const res = await api(`/api/tidy/jobs/${jid}/resume`, { body: {} });
                TD.execJobId = res.job_id;
                TD.execBoxHidden = false;
                TD.execLogCollapsed = false;
                TD.logOffset = 0;
                TD.logLines = [];
                toast("已发起断点续跑", "ok");
                pollJob(res.job_id, "exec");
            } catch (e) { toast(e.message, "err"); }
            return;
        }
        if (act === "undo_cloud") {
            let det;
            try { det = await api(`/api/tidy/jobs/${jid}`); } catch (e) { toast(e.message, "err"); return; }
            const dn = (det.job && det.job.summary && det.job.summary.done) || {};
            const delN = Number(dn.delete || 0);
            const word = window.prompt(
                `确定要对作业 #${jid} 执行 115 云端无损逆向回滚吗？\n\n` +
                `• 将逆向还原所有文件移动、重命名与新建空目录。\n` +
                (delN > 0 ? `• ⚠ 注意：本次包含 ${delN} 个洗版淘汰/杂项删除文件（已进入 115 回收站），无法通过 API 自动恢复！\n\n` : "\n") +
                `请输入「回滚」确认继续：`
            );
            if (word === null) return;
            if (word.trim() !== "回滚") { toast("确认词不匹配，已取消回滚", "info"); return; }
            try {
                const res = await api(`/api/tidy/jobs/${jid}/undo-cloud`, { body: { confirm_text: "回滚" } });
                TD.execJobId = res.job_id;
                TD.execBoxHidden = false;
                TD.execLogCollapsed = false;
                TD.logOffset = 0;
                TD.logLines = [];
                toast("已发起 115 云端回滚", "ok");
                pollJob(res.job_id, "exec");
            } catch (e) { toast(e.message, "err"); }
            return;
        }
        if (act === "undo_wb") {
            const ok = await confirmDlg("撤销本轮离线库沉淀？", `将按 run_id 撤销作业 #${jid} 写入当前离线主库的全部作品记录、SHA-1 与活别名变更。`);
            if (!ok) return;
            try {
                const res = await api(`/api/tidy/jobs/${jid}/undo-writeback`, { body: {} });
                TD.execJobId = res.job_id;
                TD.execBoxHidden = false;
                TD.execLogCollapsed = false;
                TD.logOffset = 0;
                TD.logLines = [];
                toast("已发起离线库沉淀撤销", "ok");
                pollJob(res.job_id, "exec");
            } catch (e) { toast(e.message, "err"); }
            return;
        }
        if (act === "del") {
            const ok = await confirmDlg("删除作业记录？", `将删除作业 #${jid} 的记录及关联临时文件（若为已执行整理，删除后将无法再一键云端回滚）。`);
            if (!ok) return;
            try {
                await api(`/api/tidy/jobs/${jid}?purge=1`, { method: "DELETE" });
                toast("已删除记录", "ok");
                loadHistory();
            } catch (e) { toast(e.message, "err"); }
        }
    }

    // ============================================================ 系统设置：离线元数据库管理 & Overrides
    async function loadSettingsCard() {
        const card = $("#setTidyCard");
        if (!card) return;
        try {
            const [st, cand, ov] = await Promise.all([
                api("/api/tidy/status"),
                api("/api/tidy/metadb/candidates").catch(() => null),
                api("/api/tidy/overrides").catch(() => null),
            ]);
            TD.status = st;
            TD.candidates = cand;
            renderSettingsMetaDb(st, cand);
            if (ov && $("#setTidyOverridesTxt")) {
                $("#setTidyOverridesTxt").value = JSON.stringify(ov.rules || {}, null, 2);
                const oc = $("#setTidyOvCnt");
                if (oc) oc.textContent = `${ov.count || 0} 条`;
            }
            const act = st.active_job;
            if (act && ["metadb_import", "metadb_adopt", "metadb_verify"].includes(act.kind)) {
                TD.setImportJobId = act.id;
                pollSettingsImportJob(act.id);
            }
        } catch (_) {}
    }

    function syncMetaDbModeButtons() {
        const mdb = TD.mdbState || {};
        const mode = mdb.mode || "off";
        const ready = !!mdb.ready;
        const isExt = mode === "external";
        const isCreate = mode === "managed" && mdb.origin === "created";
        const isImport = mode === "managed" && mdb.origin !== "created";
        const isOff = mode === "off";

        // 卡片 ①：自有本地目录 / 离线库
        const extInp = $("#setTidyExtPath");
        const extBtn = $("#setTidyUseExtBtn");
        const extReload = $("#setTidyReloadExtBtn");
        const curExt = (extInp ? extInp.value : "").trim();
        const savedExt = String(mdb.external_path || "").trim();
        const extDirty = curExt !== savedExt;
        if (extBtn) {
            const busy = extBtn.dataset.busy === "1";
            if (isExt && ready && !extDirty) {
                extBtn.className = "btn btn-soft-ok btn-sm";
                extBtn.innerHTML = ic("check") + "<span>已启用</span>";
                extBtn.disabled = true;
            } else if (isExt && !ready) {
                extBtn.className = curExt ? "btn btn-primary btn-sm" : "btn btn-ghost btn-sm";
                extBtn.textContent = extDirty ? "校验并切换" : "重新校验";
                extBtn.disabled = busy || !curExt;
            } else if (isExt && extDirty) {
                extBtn.className = curExt ? "btn btn-primary btn-sm" : "btn btn-ghost btn-sm";
                extBtn.textContent = "校验并切换";
                extBtn.disabled = busy || !curExt;
            } else {
                extBtn.className = (extDirty && curExt) ? "btn btn-primary btn-sm" : "btn btn-ghost btn-sm";
                extBtn.textContent = "校验并启用";
                extBtn.disabled = busy;
            }
        }
        if (extReload) {
            const showReload = isExt && ready && !extDirty && !!savedExt;
            extReload.style.display = showReload ? "" : "none";
            if (extReload.dataset.busy !== "1") extReload.disabled = false;
        }

        // 卡片 ②：一键启用空白本机叠加层
        const createBtn = $("#setTidyCreateBlankBtn");
        if (createBtn) {
            const busy = createBtn.dataset.busy === "1";
            if (isCreate && ready) {
                createBtn.className = "btn btn-soft-ok btn-sm";
                createBtn.innerHTML = ic("check") + "<span>已启用</span>";
                createBtn.disabled = true;
            } else if (isCreate && !ready) {
                createBtn.className = "btn btn-primary btn-sm";
                createBtn.textContent = "重新初始化";
                createBtn.disabled = busy;
            } else {
                createBtn.className = "btn btn-ghost btn-sm";
                createBtn.textContent = "初始化本机层";
                createBtn.disabled = busy;
            }
        }

        // 卡片 ③：在线 URL 导入公开包（启用态仍保留升级/补导入口）
        const impInp = $("#setTidyImpUrl");
        const impBtn = $("#setTidyImportBtn");
        if (impBtn) {
            const busy = impBtn.dataset.busy === "1";
            const hasUrl = !!((impInp ? impInp.value : "").trim());
            impBtn.className = hasUrl ? "btn btn-primary btn-sm" : "btn btn-ghost btn-sm";
            impBtn.textContent = isImport ? "导入 / 更新公开包" : "开始在线导入";
            impBtn.disabled = busy;
        }

        // 卡片 ④：纯在线模式
        const offBtn = $("#setTidyUseOffBtn");
        if (offBtn) {
            const busy = offBtn.dataset.busy === "1";
            if (isOff) {
                offBtn.className = "btn btn-soft-ok btn-sm";
                offBtn.innerHTML = ic("check") + "<span>已启用</span>";
                offBtn.disabled = true;
            } else {
                offBtn.className = "btn btn-ghost btn-sm";
                offBtn.textContent = "切换为纯在线";
                offBtn.disabled = busy;
            }
        }
    }

    function renderSettingsMetaDb(st, cand) {
        const badge = $("#setTidyStatusBadge");
        const mdb = (st && st.metadb) || {};
        TD.mdbState = mdb;
        if (badge) {
            if (st && st.ready) {
                badge.className = "badge b-green";
                badge.textContent = mdb.ready ? `离线库就绪 (${mdb.schema || "v1.4"})` : "纯在线模式就绪";
            } else {
                badge.className = "badge b-amber";
                badge.textContent = "待配置 TMDB 或离线库";
            }
        }

        const sumEl = $("#setTidyMdbSummary");
        if (sumEl) {
            const c = mdb.counts || {};
            const zhTxt = st && st.zh_backend === "zhconv" ? "zhconv" : "内置 Unihan 字表（零依赖）";
            const ftsTxt = st && st.fts5_trigram ? `FTS5 trigram 可用 (SQLite ${esc(st.sqlite_version)})` : `⚠ SQLite ${esc(st && st.sqlite_version)} 不支持 trigram`;
            if (mdb.mode === "off") {
                sumEl.innerHTML = `当前模式：<b>纯在线模式（不使用离线库）</b> · ${ftsTxt} · 繁简：${zhTxt}`;
            } else if (mdb.ready) {
                const schemaBadge = mdb.schema_family === "v1"
                    ? '<span class="badge b-amber">v1 旧版只读</span>'
                    : `<span class="badge b-cyan">${esc(mdb.schema || "v2.0")}</span>`;
                const locTxt = (c.local_overrides || c.local_sha1)
                    ? ` · 本机覆盖 <b>${fmtNum(c.local_overrides || 0)}</b> / 本机指纹 <b>${fmtNum(c.local_sha1 || 0)}</b>`
                    : "";
                sumEl.innerHTML =
                    `当前模式：<b>${mdb.mode === "external" ? "自有本地库" : "托管离线库"}</b> ${schemaBadge} · ` +
                    `<code>${esc(mdb.path_display || "")}</code> (${fmtBytes(mdb.size || 0)}) · ` +
                    `作品 <b>${fmtNum(c.master || 0)}</b> / 指纹 <b>${fmtNum(c.sha1 || 0)}</b> / 活别名 <b>${fmtNum(c.live_aliases || 0)}</b>${locTxt} · ` +
                    `${mdb.writable ? '<span class="badge b-green">本机层可写</span>' : '<span class="badge b-amber">只读加速</span>'} · ${ftsTxt} · 繁简：${zhTxt}`;
            } else {
                sumEl.innerHTML = `<span style="color:#f87171">离线库未就绪：${esc(mdb.error || "请检查路径或重新创建/导入")}</span> · ${ftsTxt}`;
            }
            if ((mdb.warnings || []).length) {
                sumEl.innerHTML += `<div class="hint" style="margin-top:4px;color:#fbbf24">提示：${mdb.warnings.map((w) => esc(w)).join("；")}</div>`;
            }
        }

        // 高亮 4 张模式卡并渲染标题栏状态徽标
        $$("#setTidyMdbModes .td-mode-card").forEach((el) => {
            const m = el.dataset.mdbmode;
            let on = false;
            if (m === "off") on = mdb.mode === "off";
            else if (m === "external") on = mdb.mode === "external";
            else if (m === "create") on = mdb.mode === "managed" && mdb.origin === "created";
            else if (m === "import") on = mdb.mode === "managed" && mdb.origin !== "created";
            const err = on && m !== "off" && !mdb.ready;
            el.classList.toggle("on", on);
            el.classList.toggle("err", err);
            const tag = el.querySelector(".td-mc-tag");
            if (tag) {
                if (on && !err) {
                    tag.innerHTML = '<span class="badge b-green"><span class="dot"></span>当前已启用</span>';
                } else if (err) {
                    tag.innerHTML = `<span class="badge b-amber">${m === "external" ? "路径异常 · 需重新校验" : "未就绪 · 需重新处理"}</span>`;
                } else {
                    tag.innerHTML = "";
                }
            }
        });

        const extInp = $("#setTidyExtPath");
        if (extInp && !extInp.matches(":focus")) {
            extInp.value = mdb.external_path || "";
        }
        syncMetaDbModeButtons();

        // 托管版本列表 & inbox 投递列表
        const verBox = $("#setTidyManagedList");
        if (verBox && cand) {
            const mlist = cand.managed || [];
            if (!mlist.length) {
                verBox.innerHTML = `<div class="hint">暂无托管版本（可点击上方「一键新建空白库」或从 URL 在线导入）</div>`;
            } else {
                verBox.innerHTML = mlist.map((v) => {
                    const c = v.counts || {};
                    const roleLbl = v.role === "public_fp" ? "指纹包" : "元数据包";
                    const origLbl = v.origin === "inbox" ? `inbox · ${roleLbl}` : `在线导入 · ${roleLbl}`;
                    return `<div class="td-ver-row ${v.active ? "on" : ""}">
                        <span class="mono">${esc(v.file)}</span>
                        <span class="badge ${v.active ? "b-green" : "b-gray"}">${v.active ? "当前生效 · " + roleLbl : origLbl}</span>
                        <span class="hint mono">${fmtBytes(v.size)} · 作品 ${fmtNum(c.master || 0)} · 指纹 ${fmtNum(c.sha1 || 0)}</span>
                        <div style="margin-left:auto;display:flex;gap:6px">
                            ${v.active ? "" : `<button class="btn btn-ghost btn-xs" type="button" data-tdver="switch" data-file="${esc(v.file)}">切换启用</button>`}
                            ${v.active ? "" : `<button class="btn btn-soft-danger btn-xs" type="button" data-tdver="del" data-file="${esc(v.file)}">删除</button>`}
                        </div>
                    </div>`;
                }).join("");
            }
        }

        const inBox = $("#setTidyInboxList");
        if (inBox && cand) {
            const ilist = cand.inbox || [];
            const dirTxt = cand.inbox_dir ? `投递目录：<code>${esc(cand.inbox_dir)}</code>` : "";
            if (!ilist.length) {
                inBox.innerHTML = `<div class="hint">${dirTxt}（将 <code>*.sqlite</code> 拷入该目录后刷新即可一键校验并启用）</div>`;
            } else {
                inBox.innerHTML = `<div class="hint" style="margin-bottom:6px">${dirTxt}</div>` + ilist.map((f) => `
                    <div class="td-ver-row">
                        <span class="mono">${esc(f.name)}</span>
                        <span class="hint mono">${fmtBytes(f.size)}</span>
                        <button class="btn btn-primary btn-xs" style="margin-left:auto" type="button" data-tdinbox="${esc(f.name)}">校验并启用</button>
                    </div>
                `).join("");
            }
        }
    }

    async function pollSettingsImportJob(jobId) {
        stopSettingsPoll();
        const box = $("#setTidyImportProg");
        if (!box) return;
        box.style.display = "";
        try {
            const det = await api(`/api/tidy/jobs/${jobId}`);
            const j = det.job;
            if (!j) return;
            const p = j.progress || {};
            const cur = Number(p.cur || 0), tot = Number(p.total || 0);
            const pct = tot > 0 ? Math.min(100, Math.round((cur / tot) * 100)) : (j.state === "done" ? 100 : 35);
            const spd = fmtSpeed(p.speed);
            const szTxt = cur > 0 ? `${fmtBytes(cur)}${tot > 0 ? " / " + fmtBytes(tot) : ""}` : "";
            $("#setTidyImpTxt").textContent = `${p.msg || j.phase || j.state}${szTxt ? " · " + szTxt : ""}${spd ? " · " + spd : ""}`;
            $("#setTidyImpFill").style.width = pct + "%";

            if (ACTIVE_STATES.has(j.state)) {
                TD.setPollTimer = setTimeout(() => pollSettingsImportJob(jobId), 1000);
                return;
            }
            box.style.display = "none";
            TD.setImportJobId = 0;
            if (j.state === "done") {
                toast(`${KIND_ZH[j.kind] || "操作"}完成并已自动切换生效`, "ok");
            } else if (j.state === "cancelled") {
                toast("已取消导入", "info");
            } else {
                toast(`${KIND_ZH[j.kind] || "操作"}失败：${j.error || ""}`, "err");
            }
            loadSettingsCard();
        } catch (_) {
            TD.setPollTimer = setTimeout(() => pollSettingsImportJob(jobId), 2500);
        }
    }

    // ============================================================ 事件绑定
    function bindTidy() {
        // 弹窗 Tab 点击
        $$("#tdSteps .bk-step").forEach((el) => {
            el.addEventListener("click", async () => {
                const t = el.dataset.tdtab;
                if (t === "preview") {
                    if (!isPreviewReady()) {
                        toast(isPreviewRunning() ? "预览计划仍在生成中，请等待步骤 1 完成后再查看" : "当前任务暂无可审阅的预览计划，请先生成预览或从历史列表点选", "info");
                        return;
                    }
                    const targetId = Number(TD.previewJobId);
                    const loadedId = Number((TD.previewDetail && TD.previewDetail.job && TD.previewDetail.job.id) || 0);
                    if (loadedId !== targetId) {
                        await openPreviewResult(targetId);
                        return;
                    }
                }
                setTab(t);
            });
        });
        $("#tdOnlySeg")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-v]");
            if (!b) return;
            $$("#tdOnlySeg button").forEach((x) => x.classList.toggle("on", x === b));
        });
        $("#tdGotoSetBtn")?.addEventListener("click", () => {
            $("#tidyModal").classList.remove("show");
            stopModalPoll();
            go("settings/tidy");
        });
        $("#tdStartBtn")?.addEventListener("click", startPreview);
        $("#tdCancelPrevBtn")?.addEventListener("click", async () => {
            if (!TD.previewJobId) return;
            try { await api(`/api/tidy/jobs/${TD.previewJobId}/cancel`, { body: {} }); toast("已发送取消请求", "info"); } catch (e) { toast(e.message, "err"); }
        });
        $("#tdBackStartBtn")?.addEventListener("click", () => setTab("start"));
        $("#tdApplyBtn")?.addEventListener("click", confirmApplyPlan);
        $("#tdWashConfirmChk")?.addEventListener("change", renderPreviewHeader);

        // 预览筛选与单元展开
        $("#tdPrevCards")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-tdcat]");
            if (!b) return;
            TD.unitCat = b.dataset.tdcat;
            TD.unitPage = 1;
            renderPreviewHeader();
            loadPreviewUnits();
        });
        $("#tdTvCatBar")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-tdcat]");
            if (!b) return;
            TD.unitCat = b.dataset.tdcat;
            TD.unitPage = 1;
            renderPreviewHeader();
            loadPreviewUnits();
        });
        $("#tdUnitSearch")?.addEventListener("input", (ev) => {
            clearTimeout(TD.unitSearchTimer);
            TD.unitSearchTimer = setTimeout(() => {
                TD.unitQ = ev.target.value.trim();
                TD.unitPage = 1;
                loadPreviewUnits();
            }, 250);
        });
        $("#tdUnitList")?.addEventListener("click", (ev) => {
            const h = ev.target.closest("[data-tdu-toggle]");
            if (!h) return;
            const idx = Number(h.dataset.tduToggle);
            if (TD.unitExpanded.has(idx)) TD.unitExpanded.delete(idx);
            else TD.unitExpanded.add(idx);
            renderPreviewUnits();
        });
        $("#tdUnitPager")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-tdupg]");
            if (!b || b.disabled) return;
            TD.unitPage = Math.max(1, Number(b.dataset.tdupg || 1));
            loadPreviewUnits();
        });

        // 执行取消、面板收起展开 & 历史操作
        $("#tdExecCancelBtn")?.addEventListener("click", async () => {
            if (!TD.execJobId) return;
            try { await api(`/api/tidy/jobs/${TD.execJobId}/cancel`, { body: {} }); toast("将在当前批次完成后安全停止", "info"); } catch (e) { toast(e.message, "err"); }
        });
        $("#tdExecToggleLogBtn")?.addEventListener("click", () => {
            TD.execLogCollapsed = !TD.execLogCollapsed;
            applyExecPaneLayout();
            if (!TD.execLogCollapsed) {
                const con = $("#tdExecLog");
                if (con) con.scrollTop = con.scrollHeight;
            }
        });
        $("#tdExecExpandLogBtn")?.addEventListener("click", () => {
            TD.execLogCollapsed = false;
            TD.execLogTall = !TD.execLogTall;
            applyExecPaneLayout();
        });
        $("#tdExecCloseBoxBtn")?.addEventListener("click", () => {
            TD.execBoxHidden = true;
            TD.histCollapsed = false;
            applyExecPaneLayout();
            renderHistory();
        });
        $("#tdHistToggleBtn")?.addEventListener("click", () => {
            TD.histCollapsed = !TD.histCollapsed;
            applyExecPaneLayout();
        });
        $("#tdHistFilterSel")?.addEventListener("change", (ev) => {
            TD.histFilter = ev.target.value || "";
            loadHistory();
        });
        $("#tdHistRefreshBtn")?.addEventListener("click", loadHistory);
        $("#tdHistList")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-tdh]");
            if (!b) return;
            handleHistoryAction(b.dataset.tdh, Number(b.dataset.jid));
        });

        // 关闭弹窗时停轮询
        $("#tidyModal")?.addEventListener("click", (ev) => {
            if (ev.target.closest("[data-close]") || ev.target === $("#tidyModal")) {
                stopModalPoll();
            }
        });

        // ---------- 设置页按钮绑定 ----------
        $("#setTidyTestTmdbBtn")?.addEventListener("click", async () => {
            const btn = $("#setTidyTestTmdbBtn");
            btn.disabled = true;
            try {
                const r = await api("/api/tidy/test-tmdb", { body: {} });
                toast(`TMDB 连通正常（延迟 ${r.latency_ms} ms）`, "ok");
            } catch (e) { toast(e.message, "err"); }
            finally { btn.disabled = false; }
        });

        $("#setTidyExtPath")?.addEventListener("input", syncMetaDbModeButtons);
        $("#setTidyImpUrl")?.addEventListener("input", syncMetaDbModeButtons);

        $("#setTidyUseOffBtn")?.addEventListener("click", async () => {
            const btn = $("#setTidyUseOffBtn");
            btn.dataset.busy = "1";
            btn.disabled = true;
            try {
                await api("/api/tidy/metadb/switch", { body: { mode: "off" } });
                toast("已切换为纯在线模式（停用离线库）", "ok");
                await loadSettingsCard();
            } catch (e) { toast(e.message, "err"); }
            finally { delete btn.dataset.busy; syncMetaDbModeButtons(); }
        });

        $("#setTidyUseExtBtn")?.addEventListener("click", async () => {
            const p = ($("#setTidyExtPath") ? $("#setTidyExtPath").value : "").trim();
            if (!p) { toast("请输入本地离线库目录或文件的绝对路径", "err"); return; }
            const btn = $("#setTidyUseExtBtn");
            btn.dataset.busy = "1";
            btn.disabled = true;
            try {
                await api("/api/tidy/metadb/switch", { body: { mode: "external", external_path: p } });
                toast("自有本地离线库校验通过并已启用", "ok");
                await loadSettingsCard();
            } catch (e) { toast(e.message, "err"); }
            finally { delete btn.dataset.busy; syncMetaDbModeButtons(); }
        });

        $("#setTidyReloadExtBtn")?.addEventListener("click", async () => {
            const p = ($("#setTidyExtPath") ? $("#setTidyExtPath").value : "").trim()
                || String((TD.mdbState && TD.mdbState.external_path) || "").trim();
            if (!p) { toast("未找到当前本地目录路径", "err"); return; }
            const btn = $("#setTidyReloadExtBtn");
            btn.dataset.busy = "1";
            btn.disabled = true;
            try {
                await api("/api/tidy/metadb/switch", { body: { mode: "external", external_path: p } });
                toast("已重新校验并重载本地离线库", "ok");
                await loadSettingsCard();
            } catch (e) { toast(e.message, "err"); }
            finally { delete btn.dataset.busy; syncMetaDbModeButtons(); }
        });

        $("#setTidyCreateBlankBtn")?.addEventListener("click", async () => {
            const ok = await confirmDlg("初始化空白本机叠加层？", "将在数据目录初始化独立 ctmdb_local.sqlite（Schema v2.0）并启用纯本机沉淀模式。后续可随时在线导入公开元数据包或指纹包，本机沉淀数据永不受影响。");
            if (!ok) return;
            const btn = $("#setTidyCreateBlankBtn");
            btn.dataset.busy = "1";
            btn.disabled = true;
            try {
                const r = await api("/api/tidy/metadb/create", { body: {} });
                toast(`已初始化并启用本机叠加层：${r.file}`, "ok");
                await loadSettingsCard();
            } catch (e) { toast(e.message, "err"); }
            finally { delete btn.dataset.busy; syncMetaDbModeButtons(); }
        });

        $("#setTidyImportBtn")?.addEventListener("click", async () => {
            const url = ($("#setTidyImpUrl") ? $("#setTidyImpUrl").value : "").trim();
            if (!url) { toast("请填写远程公开包直链 URL（支持 .sqlite / .db / .gz / .zip / .xz）", "err"); return; }
            const sha = ($("#setTidyImpSha") ? $("#setTidyImpSha").value : "").trim();
            const useProxy = !!($("#setTidyImpProxy") && $("#setTidyImpProxy").checked);
            const btn = $("#setTidyImportBtn");
            btn.dataset.busy = "1";
            btn.disabled = true;
            try {
                const r = await api("/api/tidy/metadb/import", {
                    body: { url, sha256: sha, use_proxy: useProxy },
                });
                TD.setImportJobId = r.job_id;
                toast("已开始后台流式导入并审计公开数据集，请查看进度条", "info");
                pollSettingsImportJob(r.job_id);
            } catch (e) { toast(e.message, "err"); }
            finally { delete btn.dataset.busy; syncMetaDbModeButtons(); }
        });

        $("#setTidyImpCancelBtn")?.addEventListener("click", async () => {
            if (!TD.setImportJobId) return;
            try { await api(`/api/tidy/jobs/${TD.setImportJobId}/cancel`, { body: {} }); toast("已发送取消请求", "info"); } catch (e) { toast(e.message, "err"); }
        });

        $("#setTidyVerifyBtn")?.addEventListener("click", async () => {
            try {
                const r = await api("/api/tidy/metadb/verify", { body: {} });
                TD.setImportJobId = r.job_id;
                toast("已发起 PRAGMA quick_check 完整性体检", "info");
                pollSettingsImportJob(r.job_id);
            } catch (e) { toast(e.message, "err"); }
        });

        $("#setTidyManagedList")?.addEventListener("click", async (ev) => {
            const b = ev.target.closest("button[data-tdver]");
            if (!b) return;
            const act = b.dataset.tdver;
            const file = b.dataset.file;
            if (act === "switch") {
                try {
                    await api("/api/tidy/metadb/switch", { body: { mode: "managed", managed_file: file } });
                    toast(`已切换生效离线库为 ${file}`, "ok");
                    loadSettingsCard();
                } catch (e) { toast(e.message, "err"); }
            } else if (act === "del") {
                const ok = await confirmDlg("删除历史离线库？", `确定删除托管库文件 <code>${esc(file)}</code>？`);
                if (!ok) return;
                try {
                    await api("/api/tidy/metadb/delete-version", { body: { file } });
                    toast("已删除历史版本", "ok");
                    loadSettingsCard();
                } catch (e) { toast(e.message, "err"); }
            }
        });

        $("#setTidyInboxList")?.addEventListener("click", async (ev) => {
            const b = ev.target.closest("button[data-tdinbox]");
            if (!b) return;
            const name = b.dataset.tdinbox;
            try {
                const r = await api("/api/tidy/metadb/adopt", { body: { name } });
                TD.setImportJobId = r.job_id;
                toast(`已发起审计并启用 inbox/${name}`, "info");
                pollSettingsImportJob(r.job_id);
            } catch (e) { toast(e.message, "err"); }
        });

        $("#setTidyOverridesSaveBtn")?.addEventListener("click", async () => {
            const raw = ($("#setTidyOverridesTxt") ? $("#setTidyOverridesTxt").value : "").trim() || "{}";
            let obj;
            try { obj = JSON.parse(raw); } catch (e) { toast("JSON 语法错误：" + e.message, "err"); return; }
            try {
                const r = await api("/api/tidy/overrides", { body: { rules: obj } });
                toast(`已保存人工钉选规则（共 ${r.count} 条）`, "ok");
                if ($("#setTidyOvCnt")) $("#setTidyOvCnt").textContent = `${r.count} 条`;
            } catch (e) { toast(e.message, "err"); }
        });
    }

    bindTidy();
    window.HubTidy = { open, openHistory, loadSettingsCard, refreshStatus };
})();
