/* hub115 115 已整理目录合并入库 & 跨库自动洗版前端模块（原生 JS，零依赖） */
(function () {
    "use strict";
    const H = window.Hub;
    if (!H) return;
    const { $, $$, esc, ic, api, toast, confirmDlg, fmtBytes, fmtNum, go } = H;

    const ACTIVE_STATES = new Set(["queued", "running", "cancelling"]);
    const SERIES_CATS = ["ANI", "DOC", "SHOW", "CHN", "HKG", "TWN", "JPN", "KOR", "ENG", "OTS"];

    const KIND_ZH = {
        preview: "合并预览",
        apply: "合并入库",
        undo_cloud: "云端回滚",
        undo_writeback: "撤销沉淀",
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
        { k: "lock", lbl: "账号锁" },
        { k: "mkdir", lbl: "M0 建目录" },
        { k: "verify", lbl: "M1 实盘校验" },
        { k: "move", lbl: "M2 搬运" },
        { k: "delete", lbl: "M4 洗版删除" },
        { k: "rmdir", lbl: "M5 清空目录" },
        { k: "sink", lbl: "M6 沉淀" },
        { k: "linkage", lbl: "M7 STRM联动" },
        { k: "done", lbl: "完成" },
    ];

    const GROUP_META = {
        upgrade: ["跨库洗版升级", "b-amber"],
        new: ["全新入库", "b-green"],
        coexist: ["双版共存", "b-blue"],
        src_loser: ["源侧重复/淘汰", "b-gray"],
        skipped: ["非标准跳过", "b-gray"],
    };

    const MG = {
        cfg: null,
        cfgMeta: null,
        scanCid: "",
        scanPath: "",
        inspectInfo: null,
        tab: "start", // start | preview | exec

        // 单次弹窗工作态路由
        mode: "emby",
        customFolderCid: "",
        customFolderPath: "",
        movieTarget: "",
        movieCompare: [],
        concertTarget: "",
        concertCompare: [],
        seriesTargets: {},
        seriesDefault: "",
        seriesExtra: [],

        // 预览与执行状态
        previewJobId: 0,
        previewDetail: null,
        itemGroup: "all",
        itemQ: "",
        itemPage: 1,
        itemLimit: 50,
        itemTotal: 0,
        items: [],
        expanded: new Set(),
        searchTimer: null,

        execJobId: 0,
        execDetail: null,
        logOffset: 0,
        logLines: [],
        pollTimer: null,
        pollSeq: 0,
        histJobs: [],

        // 115 目录选择器状态
        pickerTarget: "", // "modal" | "settings"
        pickerCid: "0",
        pickerPath: [],
        pickerDirs: [],
    };

    function fmtTime(iso) {
        if (!iso) return "—";
        try {
            const d = new Date(iso);
            if (isNaN(d.getTime())) return String(iso);
            const p = (n) => String(n).padStart(2, "0");
            return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
        } catch (_) {
            return String(iso);
        }
    }

    function stateBadge(st) {
        const [lbl, cls] = STATE_META[st] || [st || "未知", "b-gray"];
        return `<span class="badge ${cls}">${esc(lbl)}</span>`;
    }

    function fmtMappingText(m, extraTag = "") {
        const lbl = String((m && m.label) || "").trim();
        const nm = String((m && m.name) || "").trim();
        const same = !lbl || lbl === nm;
        const tail = [same ? "" : nm, extraTag].filter(Boolean).join(" · ");
        return tail ? `${lbl || nm} (${tail})` : (lbl || nm);
    }

    function mappingLabel(name) {
        const list = (MG.cfg && MG.cfg.available_mappings) || [];
        const hit = list.find((m) => m.name === name);
        return hit ? fmtMappingText(hit) : (name || "未指定");
    }

    function isConcertMapping(m) {
        const nm = String((m && m.name) || "").toLowerCase();
        const cl = String((m && m.cloud) || "").toLowerCase();
        return nm.includes("concert") || cl.includes("concert");
    }

    function isAdultMapping(m) {
        const nm = String((m && m.name) || "").toLowerCase();
        return nm.startsWith("xxx") || nm.includes("jav") || nm.includes("adult");
    }

    function matchMappingFilter(m, filterGroup) {
        if (!filterGroup) return true;
        if (filterGroup === "concert") {
            return isConcertMapping(m) || (m.group === "others" && !isAdultMapping(m));
        }
        return m.group === filterGroup;
    }

    function mappingOptionsHtml(selectedVal, { allowEmpty = true, emptyLabel = "— 不处理 —", filterGroup = "" } = {}) {
        const all = (MG.cfg && MG.cfg.available_mappings) || [];
        const list = filterGroup ? all.filter((m) => matchMappingFilter(m, filterGroup)) : all;
        const used = list.length ? list : all;
        let html = allowEmpty ? `<option value="">${esc(emptyLabel)}</option>` : "";
        for (const m of used) {
            const sel = m.name === selectedVal ? " selected" : "";
            const base = m.has_baseline ? "" : " [未同步]";
            html += `<option value="${esc(m.name)}"${sel}>${esc(fmtMappingText(m))}${base}</option>`;
        }
        // 若选中的库不在分组过滤内（如自定义跨组），仍确保回显
        if (selectedVal && !used.some((m) => m.name === selectedVal)) {
            const hit = all.find((m) => m.name === selectedVal);
            if (hit) html += `<option value="${esc(hit.name)}" selected>${esc(fmtMappingText(hit))}</option>`;
        }
        return html;
    }

    function renderChipsHtml(containerEl, selectedList, {
        filterGroup = "",
        excludeNames = null,
        alwaysInclude = "",
        dataAttr = "data-mg-chip",
    } = {}) {
        if (!containerEl) return;
        const all = (MG.cfg && MG.cfg.available_mappings) || [];
        const selSet = new Set(selectedList || []);
        if (alwaysInclude) selSet.add(alwaysInclude);
        const exSet = excludeNames instanceof Set ? excludeNames : new Set(excludeNames || []);
        const showAll = containerEl.dataset.showAll === "1";

        const primary = [];
        const hidden = [];
        for (const m of all) {
            const isSel = selSet.has(m.name);
            const inGrp = matchMappingFilter(m, filterGroup);
            const isEx = exSet.has(m.name);
            if (isSel || (inGrp && !isEx)) primary.push(m);
            else hidden.push(m);
        }
        const visible = showAll ? [...primary, ...hidden] : (primary.length ? primary : hidden.slice(0, 6));
        const hiddenCount = showAll ? 0 : Math.max(0, all.length - visible.length);

        if (!all.length) {
            containerEl.innerHTML = `<span class="hint">当前无已启用的 Emby 媒体库</span>`;
            return;
        }
        const chipsHtml = visible.map((m) => {
            const on = selSet.has(m.name);
            const locked = alwaysInclude && m.name === alwaysInclude;
            const grpTag = filterGroup && !matchMappingFilter(m, filterGroup) ? m.group : "";
            const lbl = String(m.label || m.name);
            const same = !m.label || m.label === m.name;
            const meta = [same ? "" : m.name, grpTag].filter(Boolean).join(" · ");
            const subHtml = meta ? `<small class="mono muted"> (${esc(meta)})</small>` : "";
            return `<label class="mg-chip${on ? " on" : ""}${locked ? " locked" : ""}" title="${esc(m.cloud || m.name)}">
                <input type="checkbox" ${dataAttr}="${esc(m.name)}" ${on ? "checked" : ""} ${locked ? "disabled" : ""}>
                <span>${esc(lbl)}${subHtml}</span>
            </label>`;
        }).join("");

        let toggleHtml = "";
        if (hiddenCount > 0) {
            toggleHtml = `<button type="button" class="mg-chip-more" data-mg-more="1">+ 显示其他库 (${hiddenCount})</button>`;
        } else if (showAll && hidden.length > 0) {
            toggleHtml = `<button type="button" class="mg-chip-more" data-mg-more="0">收起其他库</button>`;
        }
        containerEl.innerHTML = chipsHtml + toggleHtml;
        const moreBtn = containerEl.querySelector("button[data-mg-more]");
        if (moreBtn) {
            moreBtn.addEventListener("click", () => {
                const curChecked = readCheckedChips(containerEl, dataAttr, alwaysInclude);
                containerEl.dataset.showAll = moreBtn.dataset.mgMore === "1" ? "1" : "0";
                renderChipsHtml(containerEl, curChecked, { filterGroup, excludeNames, alwaysInclude, dataAttr });
            });
        }
    }

    function readCheckedChips(containerEl, attrName, alwaysInclude = "") {
        const out = [];
        if (alwaysInclude) out.push(alwaysInclude);
        if (containerEl) {
            $$(`input[${attrName}]`, containerEl).forEach((inp) => {
                if (inp.checked) {
                    const v = inp.getAttribute(attrName);
                    if (v && !out.includes(v)) out.push(v);
                }
            });
        }
        return out;
    }

    // ============================================================ 配置加载与设置卡片
    async function loadConfig() {
        const r = await api("/api/tidy/merge/config");
        MG.cfg = r.config || {};
        MG.cfgMeta = r;
        return r;
    }

    async function loadSettingsCard() {
        const box = $("#setMergeSec");
        if (!box) return;
        try {
            const r = await loadConfig();
            renderSettingsCard(r.config || {});
        } catch (e) {
            const sum = $("#setMgSummary");
            if (sum) sum.textContent = "读取合并路由配置失败：" + e.message;
        }
    }

    function renderSettingsCard(cfg) {
        const sum = $("#setMgSummary");
        if (sum) {
            const mpCnt = (cfg.available_mappings || []).length;
            const badge = cfg.configured ? `<span class="badge b-green">已自定义</span>` : `<span class="badge b-blue">智能自动推导</span>`;
            sum.innerHTML = `${badge} <span>当前模式：<b>${cfg.mode === "emby" ? "Emby 媒体库（STRM + 局部刷新）" : "自定义 115 文件夹"}</b> · 已启用 Emby 映射 ${mpCnt} 个</span>`;
        }

        const modeSel = $("#setMgModeSel");
        if (modeSel) modeSel.value = cfg.default_mode || cfg.mode || "emby";
        if ($("#setMgMovieTarget")) $("#setMgMovieTarget").innerHTML = mappingOptionsHtml(cfg.movie_target_mapping, { emptyLabel: "— 不处理电影 —", filterGroup: "movies" });
        if ($("#setMgConcertTarget")) $("#setMgConcertTarget").innerHTML = mappingOptionsHtml(cfg.concert_target_mapping, { emptyLabel: "— 不处理演唱会 —", filterGroup: "concert" });
        if ($("#setMgSeriesDef")) $("#setMgSeriesDef").innerHTML = mappingOptionsHtml(cfg.series_default_mapping, { emptyLabel: "— 不使用默认库（按 10 分类） —", filterGroup: "series" });

        const assignedSeriesSet = new Set(Object.values(cfg.series_target_mappings || {}).filter(Boolean));
        renderChipsHtml($("#setMgMovieCmp"), cfg.movie_compare_mappings || [], {
            filterGroup: "movies",
            alwaysInclude: cfg.movie_target_mapping || "",
            dataAttr: "data-smg-mcmp",
        });
        renderChipsHtml($("#setMgConcertCmp"), cfg.concert_compare_mappings || [], {
            filterGroup: "concert",
            alwaysInclude: cfg.concert_target_mapping || "",
            dataAttr: "data-smg-ccmp",
        });
        renderChipsHtml($("#setMgSeriesExtra"), cfg.series_compare_extra_mappings || [], {
            filterGroup: "series",
            excludeNames: assignedSeriesSet,
            dataAttr: "data-smg-sextra",
        });

        const sGrid = $("#setMgSeriesGrid");
        if (sGrid) {
            const stMap = cfg.series_target_mappings || {};
            sGrid.innerHTML = SERIES_CATS.map((cat) => `
                <div class="mg-cat-row">
                    <span class="badge b-blue mono">${cat}</span>
                    <select class="input mg-cat-sel" data-smg-cat="${cat}">
                        ${mappingOptionsHtml(stMap[cat] || "", { emptyLabel: "— 未指定 —", filterGroup: "series" })}
                    </select>
                </div>
            `).join("");
        }

        if ($("#setMgFolderCid")) $("#setMgFolderCid").value = cfg.custom_folder_cid || "";
        if ($("#setMgFolderPath")) $("#setMgFolderPath").value = cfg.custom_folder_path || (cfg.custom_folder_cid ? `cid:${cfg.custom_folder_cid}` : "");
        if ($("#setMgCoexistSel")) $("#setMgCoexistSel").value = cfg.coexist_policy || "target";
        if ($("#setMgLoserSel")) $("#setMgLoserSel").value = cfg.source_loser_action || "trash";
        if ($("#setMgPruneSel")) $("#setMgPruneSel").value = cfg.emby_delete_prune_mode || "delayed";
        if ($("#setMgWashChk")) $("#setMgWashChk").checked = cfg.wash_versions !== false;
        if ($("#setMgHdr1080Chk")) $("#setMgHdr1080Chk").checked = !!cfg.hdr_wash_1080_web;
        if ($("#setMgCleanEmptyChk")) $("#setMgCleanEmptyChk").checked = cfg.clean_empty_source_dirs !== false;
        if ($("#setMgKeepCatChk")) {
            $("#setMgKeepCatChk").checked = !!cfg.keep_source_category_dirs;
            $("#setMgKeepCatChk").disabled = !($("#setMgCleanEmptyChk") && $("#setMgCleanEmptyChk").checked);
        }
        if ($("#setMgSinkChk")) $("#setMgSinkChk").checked = cfg.sink_metadb !== false;
    }

    async function saveSettingsCard() {
        const mvT = $("#setMgMovieTarget") ? $("#setMgMovieTarget").value : "";
        const ccT = $("#setMgConcertTarget") ? $("#setMgConcertTarget").value : "";
        const sTargets = {};
        $$("#setMgSeriesGrid select[data-smg-cat]").forEach((sel) => {
            if (sel.value) sTargets[sel.dataset.smgCat] = sel.value;
        });
        const body = {
            default_mode: $("#setMgModeSel") ? $("#setMgModeSel").value : "emby",
            movie_target_mapping: mvT,
            movie_compare_mappings: readCheckedChips($("#setMgMovieCmp"), "data-smg-mcmp", mvT),
            concert_target_mapping: ccT,
            concert_compare_mappings: readCheckedChips($("#setMgConcertCmp"), "data-smg-ccmp", ccT),
            series_target_mappings: sTargets,
            series_default_mapping: $("#setMgSeriesDef") ? $("#setMgSeriesDef").value : "",
            series_compare_extra_mappings: readCheckedChips($("#setMgSeriesExtra"), "data-smg-sextra"),
            custom_folder_cid: ($("#setMgFolderCid") ? $("#setMgFolderCid").value : "").trim(),
            custom_folder_path: ($("#setMgFolderPath") ? $("#setMgFolderPath").value : "").trim(),
            coexist_policy: $("#setMgCoexistSel") ? $("#setMgCoexistSel").value : "target",
            source_loser_action: $("#setMgLoserSel") ? $("#setMgLoserSel").value : "trash",
            emby_delete_prune_mode: $("#setMgPruneSel") ? $("#setMgPruneSel").value : "delayed",
            wash_versions: $("#setMgWashChk") ? $("#setMgWashChk").checked : true,
            hdr_wash_1080_web: $("#setMgHdr1080Chk") ? $("#setMgHdr1080Chk").checked : false,
            clean_empty_source_dirs: $("#setMgCleanEmptyChk") ? $("#setMgCleanEmptyChk").checked : true,
            keep_source_category_dirs: $("#setMgKeepCatChk") ? $("#setMgKeepCatChk").checked : false,
            sink_metadb: $("#setMgSinkChk") ? $("#setMgSinkChk").checked : true,
        };
        const btn = $("#setMgSaveBtn");
        if (btn) btn.disabled = true;
        try {
            const r = await api("/api/tidy/merge/config", { body });
            MG.cfg = r.config || MG.cfg;
            renderSettingsCard(MG.cfg);
            toast("合并入库默认路由已保存并热生效", "ok");
        } catch (e) {
            toast(e.message, "err");
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    // ============================================================ 弹窗入口与步骤切换
    function stopPoll() {
        MG.pollSeq += 1;
        if (MG.pollTimer) { clearTimeout(MG.pollTimer); MG.pollTimer = null; }
    }

    function resolvePreviewIdForExecJob(j) {
        if (!j) return 0;
        if (j.kind === "apply" && j.parent_id) return Number(j.parent_id);
        if (j.kind === "preview" && j.state === "done") return Number(j.id);
        return 0;
    }

    function syncPreviewFromExecJob(j, det) {
        if (!j) return;
        const linkedId = resolvePreviewIdForExecJob(j);
        if (linkedId > 0) {
            if (Number(MG.previewJobId) !== linkedId) {
                MG.previewJobId = linkedId;
                MG.previewDetail = (j.kind === "preview" && det) ? det : null;
            } else if (j.kind === "preview" && det) {
                MG.previewDetail = det;
            }
        } else {
            MG.previewJobId = 0;
            MG.previewDetail = null;
        }
        updateStepBarState();
    }

    function updateStepBarState() {
        const ej = MG.execDetail && MG.execDetail.job;
        const runningPrev = !!(ej && ej.kind === "preview" && ACTIVE_STATES.has(ej.state));
        const hasPrev = !runningPrev && !!(MG.previewJobId || resolvePreviewIdForExecJob(ej));
        const pBtn = $('#mgStepBar .bk-step[data-mgstep="preview"]');
        if (pBtn) pBtn.classList.toggle("disabled", !hasPrev);
    }

    function setTab(tab) {
        MG.tab = tab;
        $$("#mgStepBar .bk-step").forEach((b) => b.classList.toggle("on", b.dataset.mgstep === tab));
        $("#mgStepStart").style.display = tab === "start" ? "" : "none";
        $("#mgStepPreview").style.display = tab === "preview" ? "" : "none";
        $("#mgStepExec").style.display = tab === "exec" ? "" : "none";
        updateStepBarState();
        if (tab === "exec") loadHistory();
    }

    function syncModalModeUI() {
        $$("#mgModeSeg button").forEach((b) => b.classList.toggle("on", b.dataset.mgmode === MG.mode));
        $("#mgEmbyRouteBox").style.display = MG.mode === "emby" ? "" : "none";
        $("#mgFolderRouteBox").style.display = MG.mode === "folder" ? "" : "none";
        renderModalRouteSummary();
    }

    function renderModalRouteSummary() {
        const box = $("#mgEmbyRouteSummary");
        if (!box) return;
        const mvCmpExtra = (MG.movieCompare || []).filter((x) => x !== MG.movieTarget);
        const sCnt = Object.keys(MG.seriesTargets || {}).length;
        const sExt = (MG.seriesExtra || []).length;
        const parts = [];
        if (MG.movieTarget) {
            parts.push(`<div><b>电影入库：</b><span class="badge b-blue">${esc(MG.movieTarget)}</span>${mvCmpExtra.length ? ` <span class="hint">· 旧版洗删：${mvCmpExtra.map((x) => `<code>${esc(x)}</code>`).join("、")}（只删不写）</span>` : ""}</div>`);
        } else {
            parts.push(`<div><b>电影入库：</b><span class="hint">未指定（电影将跳过）</span></div>`);
        }
        if (MG.concertTarget) {
            parts.push(`<div><b>演唱会：</b><span class="badge b-blue">${esc(MG.concertTarget)}</span></div>`);
        }
        parts.push(`<div><b>剧集入库：</b>已配 <b>${sCnt}/10</b> 分类${MG.seriesDefault ? ` · 默认 <code>${esc(MG.seriesDefault)}</code>` : ""}${sExt ? ` · 额外洗删：${MG.seriesExtra.map((x) => `<code>${esc(x)}</code>`).join("、")}` : ""}</div>`);
        box.innerHTML = parts.join("");

        // 同步展开区里的控件（严格按分组过滤，避免电影/剧集/其他库混堆一屏）
        if ($("#mgOvMovieTarget")) $("#mgOvMovieTarget").innerHTML = mappingOptionsHtml(MG.movieTarget, { emptyLabel: "— 不处理 —", filterGroup: "movies" });
        if ($("#mgOvConcertTarget")) $("#mgOvConcertTarget").innerHTML = mappingOptionsHtml(MG.concertTarget, { emptyLabel: "— 不处理 —", filterGroup: "concert" });
        if ($("#mgOvSeriesDef")) $("#mgOvSeriesDef").innerHTML = mappingOptionsHtml(MG.seriesDefault, { emptyLabel: "— 不使用默认库 —", filterGroup: "series" });
        const assignedModalSeries = new Set(Object.values(MG.seriesTargets || {}).filter(Boolean));
        renderChipsHtml($("#mgOvMovieCmp"), MG.movieCompare, {
            filterGroup: "movies",
            alwaysInclude: MG.movieTarget,
            dataAttr: "data-mg-ov-mcmp",
        });
        renderChipsHtml($("#mgOvSeriesExtra"), MG.seriesExtra, {
            filterGroup: "series",
            excludeNames: assignedModalSeries,
            dataAttr: "data-mg-ov-sextra",
        });
        const sg = $("#mgOvSeriesGrid");
        if (sg) {
            sg.innerHTML = SERIES_CATS.map((cat) => `
                <div class="mg-cat-row">
                    <span class="badge b-blue mono">${cat}</span>
                    <select class="input mg-cat-sel" data-mg-ov-cat="${cat}">
                        ${mappingOptionsHtml((MG.seriesTargets || {})[cat] || "", { emptyLabel: "— 未指定 —", filterGroup: "series" })}
                    </select>
                </div>
            `).join("");
        }

        if ($("#mgFolderPathInp")) {
            $("#mgFolderPathInp").value = MG.customFolderPath || (MG.customFolderCid ? `cid:${MG.customFolderCid}` : "");
        }
    }

    function applyConfigToModal(cfg) {
        MG.mode = cfg.has_emby_mappings ? (cfg.default_mode || cfg.mode || "emby") : "folder";
        MG.movieTarget = cfg.movie_target_mapping || "";
        MG.movieCompare = Array.isArray(cfg.movie_compare_mappings) ? cfg.movie_compare_mappings.slice() : [];
        MG.concertTarget = cfg.concert_target_mapping || "";
        MG.concertCompare = Array.isArray(cfg.concert_compare_mappings) ? cfg.concert_compare_mappings.slice() : [];
        MG.seriesTargets = Object.assign({}, cfg.series_target_mappings || {});
        MG.seriesDefault = cfg.series_default_mapping || "";
        MG.seriesExtra = Array.isArray(cfg.series_compare_extra_mappings) ? cfg.series_compare_extra_mappings.slice() : [];
        MG.customFolderCid = cfg.custom_folder_cid || "";
        MG.customFolderPath = cfg.custom_folder_path || "";

        if ($("#mgOptWash")) $("#mgOptWash").checked = cfg.wash_versions !== false;
        if ($("#mgOptLoserSel")) $("#mgOptLoserSel").value = cfg.source_loser_action || "trash";
        if ($("#mgOptCoexistSel")) $("#mgOptCoexistSel").value = cfg.coexist_policy || "target";
        if ($("#mgOptCleanEmpty")) $("#mgOptCleanEmpty").checked = cfg.clean_empty_source_dirs !== false;
        if ($("#mgOptKeepCat")) {
            $("#mgOptKeepCat").checked = !!cfg.keep_source_category_dirs;
            $("#mgOptKeepCat").disabled = !($("#mgOptCleanEmpty") && $("#mgOptCleanEmpty").checked);
        }
        if ($("#mgOptSink")) {
            $("#mgOptSink").checked = cfg.sink_metadb !== false && !!(MG.cfgMeta && MG.cfgMeta.metadb_writable);
            $("#mgOptSink").disabled = !(MG.cfgMeta && MG.cfgMeta.metadb_writable);
        }
        const embyBtn = $('#mgModeSeg button[data-mgmode="emby"]');
        if (embyBtn) embyBtn.disabled = !cfg.has_emby_mappings;
        syncModalModeUI();
    }

    async function refreshInspect() {
        const msgBox = $("#mgScopeMsg");
        const btn = $("#mgStartPreviewBtn");
        if (!MG.scanCid) return;
        if (msgBox) {
            msgBox.className = "td-alert info";
            msgBox.textContent = "正在核验目录结构与防环护栏…";
        }
        try {
            const qs = new URLSearchParams({
                scan_cid: MG.scanCid,
                mode: MG.mode,
                custom_folder_cid: MG.mode === "folder" ? (MG.customFolderCid || "") : "",
            });
            const info = await api(`/api/tidy/merge/inspect?${qs.toString()}`);
            MG.inspectInfo = info;
            if (info.scan && info.scan.path) {
                MG.scanPath = info.scan.path;
                $("#mgSrcPath").textContent = MG.scanPath;
            }
            const det = info.detected || {};
            const detBadge = $("#mgEntryBadge");
            if (detBadge) detBadge.textContent = det.label || "已整理目录";

            // 单部作品覆盖区
            const sBox = $("#mgSingleOverride");
            if (sBox) {
                const isSingle = det.entry_kind === "single_work";
                sBox.style.display = isSingle ? "" : "none";
                if (isSingle && $("#mgSingleCat") && det.inferred_cat) {
                    $("#mgSingleCat").value = det.inferred_cat;
                }
            }

            const blockers = info.blockers || [];
            const warns = info.warnings || [];
            const batchHint = (det.custom_batch_dirs && det.custom_batch_dirs.length)
                ? `<div class="hint" style="margin-top:4px">检测到自定义批次子目录：<code>${det.custom_batch_dirs.map(esc).join("</code>、<code>")}</code>（预览时将自动穿透识别内部已整理分类与作品，未整理杂项安全跳过）。</div>`
                : "";
            if (blockers.length) {
                msgBox.className = "td-alert err";
                msgBox.innerHTML = blockers.map((b) => `<div>⛔ ${esc(b)}</div>`).join("");
                if (btn) btn.disabled = true;
            } else if (warns.length) {
                msgBox.className = "td-alert warn";
                msgBox.innerHTML = warns.map((w) => `<div>⚠ ${esc(w)}</div>`).join("") + batchHint;
                if (btn) btn.disabled = false;
            } else {
                msgBox.className = "td-alert ok";
                msgBox.innerHTML = `<div>✓ 预检通过：跳过重整理，直接按 <code>{tmdb-ID}</code> 与目录结构跨库合并洗版${MG.mode === "emby" ? "（合并后立即同步 STRM 并局部刷新 Emby）" : "（纯云端自定义目录合并，无 Emby 依赖）"}。</div>${batchHint}`;
                if (btn) btn.disabled = false;
            }
        } catch (e) {
            if (msgBox) {
                msgBox.className = "td-alert err";
                msgBox.textContent = "目录预检失败：" + e.message;
            }
            if (btn) btn.disabled = true;
        }
    }

    async function open({ cid, path } = {}) {
        MG.scanCid = String(cid || "").trim();
        MG.scanPath = String(path || "").trim();
        MG.previewJobId = 0;
        MG.previewDetail = null;
        MG.inspectInfo = null;
        $("#mgSrcPath").textContent = MG.scanPath || (MG.scanCid ? `cid:${MG.scanCid}` : "—");
        $("#mgSrcCid").textContent = MG.scanCid ? `CID ${MG.scanCid}` : "";
        $("#mergeModal").classList.add("show");
        setTab("start");

        try {
            const r = await loadConfig();
            const cfg = r.config || {};
            const badges = [];
            badges.push(r.emby_enabled ? `<span class="badge b-green">Emby 局部刷新已启用</span>` : `<span class="badge b-gray">未启用 Emby</span>`);
            if (r.life_enabled) badges.push(`<span class="badge b-blue">生活事件防洪协同</span>`);
            if (r.metadb_writable) badges.push(`<span class="badge b-gray">离线库可沉淀</span>`);
            $("#mgTopBadges").innerHTML = badges.join("");
            applyConfigToModal(cfg);

            if (r.active_job && ACTIVE_STATES.has(r.active_job.state)) {
                const isMergeAct = (r.active_job.options || {}).task_mode === "merge";
                if (isMergeAct) {
                    toast(`已有进行中的合并作业 #${r.active_job.id}，已为你切入实时进度`, "info");
                    watchJob(r.active_job.id, r.active_job.kind);
                    return;
                }
                toast(`当前后台正在运行整理/离线库作业 #${r.active_job.id}，请等待其完成后再发起合并`, "warn");
            }
            await refreshInspect();
        } catch (e) {
            toast(e.message, "err");
        }
    }

    function close() {
        stopPoll();
        $("#mergeModal").classList.remove("show");
    }

    // ============================================================ 预览与执行轮询
    async function startPreview() {
        if (!MG.scanCid) return;
        const btn = $("#mgStartPreviewBtn");
        if (btn) btn.disabled = true;
        try {
            const opts = {
                mode: MG.mode,
                movie_target_mapping: MG.movieTarget,
                movie_compare_mappings: MG.movieCompare,
                concert_target_mapping: MG.concertTarget,
                concert_compare_mappings: MG.concertCompare,
                series_target_mappings: MG.seriesTargets,
                series_default_mapping: MG.seriesDefault,
                series_compare_extra_mappings: MG.seriesExtra,
                custom_folder_cid: MG.mode === "folder" ? MG.customFolderCid : "",
                custom_folder_path: MG.mode === "folder" ? MG.customFolderPath : "",
                wash_versions: $("#mgOptWash") ? $("#mgOptWash").checked : true,
                source_loser_action: $("#mgOptLoserSel") ? $("#mgOptLoserSel").value : "trash",
                coexist_policy: $("#mgOptCoexistSel") ? $("#mgOptCoexistSel").value : "target",
                clean_empty_source_dirs: $("#mgOptCleanEmpty") ? $("#mgOptCleanEmpty").checked : true,
                keep_source_category_dirs: $("#mgOptKeepCat") ? $("#mgOptKeepCat").checked : false,
                sink_metadb: $("#mgOptSink") ? $("#mgOptSink").checked : false,
                single_kind: ($("#mgSingleOverride") && $("#mgSingleOverride").style.display !== "none" && $("#mgSingleKind")) ? $("#mgSingleKind").value : "",
                single_cat: ($("#mgSingleOverride") && $("#mgSingleOverride").style.display !== "none" && $("#mgSingleCat")) ? $("#mgSingleCat").value : "",
            };
            const r = await api("/api/tidy/merge/preview", { body: { scan_cid: MG.scanCid, options: opts } });
            MG.previewJobId = 0;
            MG.previewDetail = null;
            toast(`已发起只读合并预览作业 #${r.job_id}`, "info");
            watchJob(r.job_id, "preview");
        } catch (e) {
            toast(e.message, "err");
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    function watchJob(jobId, kind) {
        stopPoll();
        MG.execJobId = Number(jobId);
        MG.logOffset = 0;
        MG.logLines = [];
        if ($("#mgExecLog")) $("#mgExecLog").textContent = "";
        if ($("#mgLinkageBox")) $("#mgLinkageBox").style.display = "none";
        setTab("exec");
        pollJobLoop(kind);
    }

    async function pollJobLoop(expectedKind) {
        if (!MG.execJobId || !$("#mergeModal").classList.contains("show")) return;
        const seq = MG.pollSeq;
        const jid = MG.execJobId;
        try {
            const [det, logRes] = await Promise.all([
                api(`/api/tidy/jobs/${jid}`),
                api(`/api/tidy/jobs/${jid}/log?offset=${MG.logOffset}`),
            ]);
            if (seq !== MG.pollSeq || jid !== MG.execJobId || !$("#mergeModal").classList.contains("show")) return;
            MG.execDetail = det;
            if (logRes.text) {
                MG.logOffset = Number(logRes.next || MG.logOffset);
                MG.logLines.push(logRes.text);
                // 对已完成的大日志循环续读剩余分片（上限 16 段 ≈ 1MB），确保完整洗版/删除明细一屏可见
                let guard = 0;
                let moreLog = !logRes.eof && logRes.text.length > 0 && !ACTIVE_STATES.has((det.job || {}).state);
                while (moreLog && guard < 16) {
                    guard += 1;
                    const nxt = await api(`/api/tidy/jobs/${jid}/log?offset=${MG.logOffset}`);
                    if (seq !== MG.pollSeq || jid !== MG.execJobId || !$("#mergeModal").classList.contains("show")) return;
                    if (!nxt.text) break;
                    MG.logOffset = Number(nxt.next || MG.logOffset);
                    MG.logLines.push(nxt.text);
                    moreLog = !nxt.eof;
                }
                const pre = $("#mgExecLog");
                if (pre) {
                    const atBottom = (pre.scrollHeight - pre.scrollTop - pre.clientHeight) < 40;
                    pre.textContent = MG.logLines.join("");
                    if (atBottom) pre.scrollTop = pre.scrollHeight;
                }
            }
            renderExecCard(det);

            const j = det.job || {};
            const isAct = ACTIVE_STATES.has(j.state);
            const lk = det.linkage || null;
            const lkPending = lk && (lk.local_state === "queued" || lk.local_state === "applying");

            if (isAct || lkPending) {
                if (seq === MG.pollSeq && jid === MG.execJobId) {
                    MG.pollTimer = setTimeout(() => pollJobLoop(expectedKind), isAct ? 1200 : 1500);
                }
                return;
            }
            // 作业与联动均进入终态
            loadHistory();
            if (expectedKind === "preview" && j.kind === "preview" && j.state === "done") {
                toast("合并预览生成完成，请核对洗版与入库明细", "ok");
                openPreviewResult(j.id, det);
            } else if (expectedKind && (j.kind === "apply" || j.kind === "undo_cloud")) {
                if (j.state === "done") toast(`作业 #${j.id} 执行完成`, "ok");
                else if (j.state === "partial") toast(`作业 #${j.id} 部分完成，请查看日志`, "warn");
                else if (j.state === "failed") toast(`作业 #${j.id} 失败：${j.error || ""}`, "err");
                if (window.HubDrive && typeof window.HubDrive.invalidate === "function") {
                    try { window.HubDrive.invalidate("*"); } catch (_) {}
                } else if (window.HubDrive && typeof window.HubDrive.refresh === "function") {
                    try { window.HubDrive.refresh(); } catch (_) {}
                }
            }
        } catch (e) {
            if (seq === MG.pollSeq && jid === MG.execJobId && $("#mergeModal").classList.contains("show")) {
                MG.pollTimer = setTimeout(() => pollJobLoop(expectedKind), 2500);
            }
        }
    }

    function renderExecCard(det) {
        const j = det.job || {};
        syncPreviewFromExecJob(j, det);
        const card = $("#mgExecCard");
        if (!card) return;
        card.style.display = "";
        const isAct = ACTIVE_STATES.has(j.state);
        $("#mgExecTitle").innerHTML = `<b>作业 #${j.id}</b> · ${esc(KIND_ZH[j.kind] || j.kind)} ${stateBadge(j.state)}`;
        const prog = j.progress || {};
        const pMsg = prog.msg ? `${prog.msg}${prog.total ? ` (${prog.cur || 0}/${prog.total})` : ""}` : (j.error || j.scan_path || "");
        $("#mgExecSub").textContent = pMsg;
        $("#mgExecCancelBtn").style.display = isAct ? "" : "none";

        const phBox = $("#mgExecPhases");
        if (j.kind === "apply") {
            const curPh = j.phase || "";
            const idxCur = EXEC_PHASES.findIndex((p) => p.k === curPh);
            phBox.innerHTML = `<div class="td-phases">${EXEC_PHASES.map((p, idx) => {
                const cls = j.state === "done" ? "done" : (idx === idxCur ? "on" : (idxCur >= 0 && idx < idxCur ? "done" : ""));
                return `<span class="td-ph ${cls}">${esc(p.lbl)}</span>`;
            }).join("")}</div>`;
        } else {
            phBox.innerHTML = "";
        }

        // STRM & Emby 联动状态卡片
        const lkBox = $("#mgLinkageBox");
        const lk = det.linkage;
        const summ = j.summary || {};
        if (lkBox) {
            if (j.kind === "apply" && summ.mode === "emby" && (lk || summ.fs_ops_id)) {
                lkBox.style.display = "";
                const st = lk ? lk.local_state : "queued";
                const ld = (lk && lk.local_detail) || {};
                const stMap = {
                    queued: ["等待本地联动", "b-blue"],
                    applying: ["正在写入 STRM / 刷新 Emby…", "b-blue"],
                    applied: ["STRM 与 Emby 局部刷新已完成", "b-green"],
                    held: ["删除熔断保护已触发（请查看日志）", "b-amber"],
                    needs_sync: ["需先建立映射基线同步", "b-amber"],
                    failed: ["本地联动异常", "b-red"],
                };
                const [lbl, bcls] = stMap[st] || [st, "b-gray"];
                const statsHtml = st === "applied"
                    ? `<div class="td-res-strip">
                        <span>STRM 新增 <b>+${ld.create || 0}</b></span>
                        <span>改写 <b>${ld.rewrite || 0}</b></span>
                        <span>删除 <b>-${ld.delete || 0}</b></span>
                        ${ld.emby_sent !== undefined ? `<span>Emby 精准刷新 <b>${ld.emby_sent}</b> 条</span>` : ""}
                        ${ld.deferred_prune ? `<span>延迟清旧壳 <b>${ld.deferred_prune}</b> 个（5m 后静默清理，零全扫）</span>` : ""}
                        ${ld.life_advanced_id ? `<span>生活事件防洪推进至 <code>#${ld.life_advanced_id}</code></span>` : ""}
                       </div>`
                    : (ld.error ? `<div class="hint" style="color:var(--red);margin-top:4px">${esc(ld.error)}</div>` : "");
                lkBox.innerHTML = `<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
                    <b>STRM / Emby 实时联动</b>
                    <span class="badge ${bcls}">${esc(lbl)}</span>
                    ${lk && lk.mappings && lk.mappings.length ? `<span class="hint">受影响映射：${lk.mappings.map((m) => `<code>${esc(m)}</code>`).join(" ")}</span>` : ""}
                </div>${statsHtml}`;
            } else {
                lkBox.style.display = "none";
            }
        }
    }

    // ============================================================ Step 2 预览审阅
    async function openPreviewResult(jobId, preloadedDetail) {
        MG.previewJobId = Number(jobId);
        MG.itemGroup = "all";
        MG.itemQ = "";
        MG.itemPage = 1;
        MG.expanded.clear();
        if ($("#mgSearchInp")) $("#mgSearchInp").value = "";
        if ($("#mgWashReviewedChk")) $("#mgWashReviewedChk").checked = false;
        setTab("preview");

        const det = preloadedDetail || await api(`/api/tidy/jobs/${jobId}`);
        MG.previewDetail = det;
        renderPreviewHeader(det);
        await loadPreviewItems();
    }

    function renderPreviewHeader(det) {
        const j = det.job || {};
        const s = j.summary || {};
        const g = s.groups || {};
        const isEmby = s.mode === "emby";

        $("#mgPreviewMeta").innerHTML = `
            <div class="td-prev-title">
                <span class="td-prev-id">预览 #${j.id}</span>
                <span class="td-prev-path mono">${esc(s.scan_path || j.scan_path || "")}</span>
                <span class="badge ${isEmby ? "b-green" : "b-blue"}">${isEmby ? "Emby 媒体库模式" : "自定义 115 文件夹"}</span>
                ${(s.detected_wrappers && s.detected_wrappers.length) ? `<span class="badge b-blue" title="${esc(s.detected_wrappers.join(", "))}">穿透批次目录 ${s.detected_wrappers.length}</span>` : ""}
            </div>
            <div class="hint" style="margin-top:4px">共识别已整理作品 <b>${fmtNum(s.works_total || 0)}</b> 部（电影 ${s.media?.movie || 0} / 演唱会 ${s.media?.concert || 0} / 剧集 ${s.media?.tv || 0}）· 耗时 ${s.elapsed_sec || 0}s</div>
        `;

        const kpiCard = (grp, val, lbl, sub, colorCls) => {
            const isZero = typeof val === "number" && val === 0;
            const valTxt = typeof val === "number" ? fmtNum(val) : String(val);
            const active = grp && MG.itemGroup === grp ? " on" : "";
            const cls = `td-kpi${colorCls && !isZero ? " " + colorCls : ""}${grp ? "" : " static"}${active}`;
            const tag = grp ? "button" : "div";
            const attrs = grp ? ` type="button" data-mggrp="${grp}"` : "";
            return `<${tag} class="${cls}"${attrs}>
                <div class="td-kpi-v${isZero ? " zero" : ""}">${esc(valTxt)}</div>
                <div class="td-kpi-l">${esc(lbl)}</div>
                ${sub ? `<div class="td-kpi-sub">${esc(sub)}</div>` : ""}
            </${tag}>`;
        };
        $("#mgPreviewKpis").innerHTML = [
            kpiCard("new", Number(g.new || 0), "全新入库", "", "c-green"),
            kpiCard("upgrade", Number(g.upgrade || 0), "跨库洗版升级", Number(s.old_freed_bytes || 0) > 0 ? `释放 ${fmtBytes(s.old_freed_bytes)}` : "", "c-amber"),
            kpiCard("coexist", Number(g.coexist || 0), "双版共存 / 补集", "", "c-blue"),
            kpiCard("src_loser", Number(g.src_loser || 0), "源侧重复 / 淘汰", Number(s.src_freed_bytes || 0) > 0 ? `释放 ${fmtBytes(s.src_freed_bytes)}` : "", ""),
            kpiCard("skipped", Number(g.skipped || 0), "跳过非标准", "", ""),
            kpiCard("", isEmby ? `+${s.est_strm_add || 0} / -${s.est_strm_del || 0}` : Number(s.move_ops || 0), isEmby ? "预计 STRM" : "预计搬运文件", isEmby ? `涉及 ${(s.involved_mappings || []).length} 个映射` : "", ""),
        ].join("");

        const pills = [
            ["all", `全部 (${s.works_total || 0})`],
            ["upgrade", `跨库洗版升级 (${g.upgrade || 0})`],
            ["new", `全新入库 (${g.new || 0})`],
            ["coexist", `双版共存/补集 (${g.coexist || 0})`],
            ["src_loser", `源侧淘汰 (${g.src_loser || 0})`],
            ["skipped", `跳过非标准 (${g.skipped || 0})`],
        ];
        $("#mgGroupPills").innerHTML = pills.map(([k, lbl]) =>
            `<button type="button" class="td-cat-chip${MG.itemGroup === k ? " on" : ""}" data-mggrp="${k}">${esc(lbl)}</button>`
        ).join("");

        const oldDel = Number(s.old_del_ops || 0);
        const srcDel = Number(s.src_del_ops || 0);
        const totDel = oldDel + srcDel;
        const wBox = $("#mgWashConfirmBox");
        if (wBox) {
            wBox.style.display = totDel > 0 ? "" : "none";
            if (totDel > 0) {
                $("#mgWashConfirmTxt").innerHTML =
                    `我已核对洗版与清理明细：将删除旧库 <b>${oldDel}</b> 项（释放 ${esc(fmtBytes(s.old_freed_bytes || 0))}）+ 源侧 <b>${srcDel}</b> 项（释放 ${esc(fmtBytes(s.src_freed_bytes || 0))}），全部移入 115 回收站（云端回滚仅撤回移动，已删项需在 115 回收站找回）。`;
            }
        }

        const applyBtn = $("#mgApplyBtn");
        if (applyBtn) {
            applyBtn.disabled = !det.can_apply;
            applyBtn.title = det.can_apply ? "执行合并入库与自动洗版" : ((det.disabled_reasons && det.disabled_reasons.apply) || "当前不可执行");
        }
    }

    async function loadPreviewItems() {
        if (!MG.previewJobId) return;
        const offset = (MG.itemPage - 1) * MG.itemLimit;
        const qs = new URLSearchParams({
            group: MG.itemGroup,
            q: MG.itemQ,
            offset: String(offset),
            limit: String(MG.itemLimit),
        });
        const r = await api(`/api/tidy/merge/jobs/${MG.previewJobId}/items?${qs.toString()}`);
        MG.itemTotal = Number(r.total || 0);
        MG.items = r.items || [];
        renderPreviewItems();
    }

    function renderPreviewItems() {
        const box = $("#mgItemsList");
        if (!box) return;
        if (!MG.items.length) {
            box.innerHTML = `<div class="hint" style="padding:24px;text-align:center">当前筛选下没有匹配项</div>`;
        } else if (MG.itemGroup === "skipped") {
            box.innerHTML = MG.items.map((sk) => `
                <div class="td-unit">
                    <div class="td-unit-h" style="cursor:default">
                        <span class="badge b-gray">安全跳过</span>
                        <span class="td-unit-lbl mono" title="${esc(sk.path || sk.name)}">${esc(sk.name || "")}</span>
                        <span class="td-op-rsn" style="margin-left:auto">${esc(sk.reason || "")}</span>
                    </div>
                </div>
            `).join("");
        } else {
            box.innerHTML = MG.items.map((it) => {
                const exp = MG.expanded.has(it.idx);
                const [glbl, gcls] = GROUP_META[it.group] || [it.group, "b-gray"];
                const kindLbl = it.media_kind === "tv" ? `剧集/${it.series_cat}` : (it.media_kind === "concert" ? "演唱会" : "电影");
                const st = it.stats || {};
                let opsHtml = "";
                if (exp) {
                    const rows = [];
                    for (const m of (it.move_ops || [])) {
                        rows.push(`<div class="td-op-row">
                            <span class="badge b-green">${m.file_kind === "video" ? "迁入视频" : (m.file_kind === "subtitle" ? "迁入字幕" : "迁入花絮")}</span>
                            <span class="td-op-src mono">${esc(m.src_name)}</span>
                            <span class="hint">(${esc(fmtBytes(m.size || 0))})</span>
                            <span class="td-arrow">→</span>
                            <span class="td-op-dst mono">${esc(m.dst_display || m.dst_rel_dir)}</span>
                        </div>`);
                    }
                    for (const d of (it.old_delete_ops || [])) {
                        rows.push(`<div class="td-op-row del">
                            <span class="badge b-red">洗删旧库 · ${esc(d.mapping_label || d.mapping_name || "")}</span>
                            <span class="td-op-src mono">${esc(d.name)}</span>
                            <span class="hint">(${esc(fmtBytes(d.size || 0))})</span>
                            <span class="td-op-rsn">← 保留 <b>${esc(d.winner_name || "")}</b> · ${esc(d.reason || "")}</span>
                        </div>`);
                    }
                    for (const d of (it.src_delete_ops || [])) {
                        rows.push(`<div class="td-op-row del">
                            <span class="badge b-amber">源侧回收站</span>
                            <span class="td-op-src mono">${esc(d.name)}</span>
                            <span class="hint">(${esc(fmtBytes(d.size || 0))})</span>
                            <span class="td-op-rsn">← 已有 <b>${esc(d.winner_name || "")}</b> · ${esc(d.reason || "")}</span>
                        </div>`);
                    }
                    for (const d of (it.src_skip_losers || [])) {
                        rows.push(`<div class="td-op-row">
                            <span class="badge b-gray">源侧保留跳过</span>
                            <span class="td-op-src mono">${esc(d.name)}</span>
                            <span class="td-op-rsn">${esc(d.reason || "")}</span>
                        </div>`);
                    }
                    opsHtml = `<div class="td-ops-tbl">${rows.join("") || '<span class="hint">无文件操作</span>'}</div>`;
                }
                return `<div class="td-unit" data-mgidx="${it.idx}">
                    <div class="td-unit-h" data-mgtoggle="${it.idx}">
                        <span class="td-caret">${exp ? "▼" : "▶"}</span>
                        <span class="badge ${gcls}">${esc(glbl)}</span>
                        <span class="td-layer">${esc(kindLbl)}</span>
                        <span class="td-unit-lbl" title="${esc(it.folder_name)}">${esc(it.folder_name)}</span>
                        <span class="td-arrow">→</span>
                        <span class="td-dst-title mono" title="${esc(it.dst_work_path)}">${esc(it.dst_mapping_label || it.dst_work_path)}</span>
                        <div class="td-unit-meta">
                            ${st.move_videos ? `<span class="badge b-green">+${st.move_videos}视频</span>` : ""}
                            ${st.old_del_videos ? `<span class="badge b-red">旧删 ${st.old_del_videos} (${esc(fmtBytes(st.old_freed_bytes || 0))})</span>` : ""}
                            ${st.src_del_videos ? `<span class="badge b-amber">源删 ${st.src_del_videos}</span>` : ""}
                        </div>
                    </div>
                    ${opsHtml}
                </div>`;
            }).join("");
        }

        const totPages = Math.max(1, Math.ceil(MG.itemTotal / MG.itemLimit));
        $("#mgPager").innerHTML = `
            <span class="hint">共 ${fmtNum(MG.itemTotal)} 项 · 第 ${MG.itemPage}/${totPages} 页</span>
            <div style="margin-left:auto;display:flex;gap:6px">
                <button type="button" class="btn btn-ghost btn-xs" id="mgPgPrev" ${MG.itemPage <= 1 ? "disabled" : ""}>上一页</button>
                <button type="button" class="btn btn-ghost btn-xs" id="mgPgNext" ${MG.itemPage >= totPages ? "disabled" : ""}>下一页</button>
            </div>
        `;
    }

    async function triggerApply() {
        if (!MG.previewJobId || !MG.previewDetail) return;
        const j = MG.previewDetail.job || {};
        const s = j.summary || {};
        const totDel = Number(s.old_del_ops || 0) + Number(s.src_del_ops || 0);
        const reviewed = $("#mgWashReviewedChk") ? $("#mgWashReviewedChk").checked : false;
        if (totDel > 0 && !reviewed) {
            toast("请先勾选确认已核对洗版与清理删除明细", "warn");
            return;
        }
        const btn = $("#mgApplyBtn");
        if (btn) btn.disabled = true;
        try {
            const r = await api("/api/tidy/merge/apply", {
                body: {
                    preview_job_id: MG.previewJobId,
                    plan_sha256: j.plan_sha256 || "",
                    wash_reviewed: reviewed,
                    sink_metadb: $("#mgOptSink") ? $("#mgOptSink").checked : true,
                },
            });
            toast(`已启动合并入库作业 #${r.job_id}`, "info");
            watchJob(r.job_id, "apply");
        } catch (e) {
            toast(e.message, "err");
            if (btn) btn.disabled = false;
        }
    }

    // ============================================================ Step 3 历史记录
    async function loadHistory() {
        try {
            const r = await api("/api/tidy/jobs?task_mode=merge&limit=30");
            MG.histJobs = r.items || [];
            renderHistory();
        } catch (e) {
            const box = $("#mgHistList");
            if (box) box.innerHTML = `<div class="hint">加载合并历史失败：${esc(e.message)}</div>`;
        }
    }

    function renderHistory() {
        const box = $("#mgHistList");
        if (!box) return;
        if (!MG.histJobs.length) {
            box.innerHTML = `<div class="hint" style="padding:18px;text-align:center">暂无合并入库作业记录</div>`;
            return;
        }
        box.innerHTML = MG.histJobs.map((j) => {
            const s = j.summary || {};
            let sub = "";
            if (j.kind === "preview" && j.state === "done") {
                const g = s.groups || {};
                sub = `作品 ${s.works_total || 0}（新增 ${g.new || 0} / 洗版升级 ${g.upgrade || 0} / 共存 ${g.coexist || 0} / 源删 ${g.src_loser || 0}）`;
            } else if (j.kind === "apply") {
                const d = s.done || {};
                sub = `搬运 ${d.move || 0} / 旧库洗删 ${d.del_old || 0} / 源删 ${d.del_src || 0} / 清空目录 ${(d.old_empty_rm || 0) + (d.src_empty_rm || 0)}${j.undo_state === "cloud_undone" ? " · 已回滚" : ""}`;
            } else if (j.error) {
                sub = j.error;
            }
            const acts = [];
            if (j.kind === "preview" && j.state === "done") {
                acts.push(`<button type="button" class="btn btn-ghost btn-xs" data-mghact="preview" data-id="${j.id}">查看预览</button>`);
            }
            acts.push(`<button type="button" class="btn btn-ghost btn-xs" data-mghact="log" data-id="${j.id}">日志</button>`);
            if (j.kind === "preview" || j.kind === "apply") {
                acts.push(`<a class="btn btn-ghost btn-xs" href="/api/tidy/jobs/${j.id}/report?download=1" target="_blank">报告</a>`);
            }
            if (j.kind === "apply" && j.state === "interrupted") {
                acts.push(`<button type="button" class="btn btn-primary btn-xs" data-mghact="resume" data-id="${j.id}">断点续跑</button>`);
            }
            if (j.kind === "apply" && ["done", "partial", "interrupted"].includes(j.state) && j.undo_state !== "cloud_undone") {
                acts.push(`<button type="button" class="btn btn-soft-danger btn-xs" data-mghact="undo" data-id="${j.id}">回滚移动</button>`);
            }
            const wbCnt = Number(s.writebacks || 0) + Number(s.sink_sha1 || 0) + Number(s.sink_live_aliases || 0);
            if (j.kind === "apply" && wbCnt > 0 && j.wb_state !== "wb_undone" && j.run_id) {
                acts.push(`<button type="button" class="btn btn-ghost btn-xs" data-mghact="undo_wb" data-id="${j.id}">撤销沉淀</button>`);
            }
            if (!ACTIVE_STATES.has(j.state)) {
                acts.push(`<button type="button" class="btn btn-ghost btn-xs" data-mghact="del" data-id="${j.id}" title="删除记录">删除</button>`);
            }
            return `<div class="td-hist-row">
                <div class="td-hist-main">
                    <div class="td-hist-top">
                        <b>#${j.id}</b>
                        <span class="badge b-gray">${esc(KIND_ZH[j.kind] || j.kind)}</span>
                        ${stateBadge(j.state)}
                        <span class="td-hist-path mono" title="${esc(j.scan_path || "")}">${esc(j.scan_path || "")}</span>
                        <span class="hint">${esc(fmtTime(j.created_at))}</span>
                    </div>
                    ${sub ? `<div class="td-hist-sub">${esc(sub)}</div>` : ""}
                </div>
                <div class="td-hist-acts">${acts.join("")}</div>
            </div>`;
        }).join("");
    }

    // ============================================================ 轻量 115 目录选择器（供自定义文件夹模式使用）
    async function openFolderPicker(targetRole) {
        MG.pickerTarget = targetRole;
        MG.pickerCid = "0";
        MG.pickerPath = [{ cid: "0", name: "全部文件" }];
        $("#mgDirPickModal").classList.add("show");
        await loadPickerDir("0");
    }

    async function loadPickerDir(cid) {
        const listEl = $("#mgDpList");
        if (listEl) listEl.innerHTML = `<div class="hint" style="padding:16px">加载 115 目录中…</div>`;
        try {
            const r = await api(`/api/drive/list?cid=${encodeURIComponent(cid)}&offset=0&limit=200&dirs_only=1`);
            MG.pickerCid = String(r.cid || cid || "0");
            const pathNodes = Array.isArray(r.path) ? r.path : [];
            MG.pickerPath = [{ cid: "0", name: "全部文件" }, ...pathNodes.filter((n) => String(n.cid) !== "0")];
            MG.pickerDirs = (r.items || []).filter((x) => x.is_dir);
            renderPicker();
        } catch (e) {
            if (listEl) listEl.innerHTML = `<div class="hint" style="padding:16px;color:var(--red)">加载失败：${esc(e.message)}</div>`;
        }
    }

    function renderPicker() {
        const bc = $("#mgDpBread");
        if (bc) {
            bc.innerHTML = MG.pickerPath.map((n, i) =>
                `${i > 0 ? '<span class="hint">/</span>' : ""}<button type="button" class="btn btn-ghost btn-xs" data-mgdp-cid="${esc(n.cid)}">${esc(n.name)}</button>`
            ).join("");
        }
        const curFull = MG.pickerPath.length > 1
            ? "/" + MG.pickerPath.slice(1).map((n) => n.name).join("/")
            : "/";
        if ($("#mgDpCurPath")) $("#mgDpCurPath").textContent = curFull;
        if ($("#mgDpConfirmBtn")) $("#mgDpConfirmBtn").disabled = (MG.pickerCid === "0");

        const listEl = $("#mgDpList");
        if (!listEl) return;
        if (!MG.pickerDirs.length) {
            listEl.innerHTML = `<div class="hint" style="padding:18px;text-align:center">此目录下无子文件夹</div>`;
            return;
        }
        listEl.innerHTML = MG.pickerDirs.map((d) => `
            <button type="button" class="mg-dp-row" data-mgdp-cid="${esc(d.id)}">
                ${ic("folder")}
                <span class="mono">${esc(d.name)}</span>
            </button>
        `).join("");
    }

    function confirmFolderPicker() {
        if (!MG.pickerCid || MG.pickerCid === "0") {
            toast("不能选择 115 根目录，请进入具体子文件夹", "warn");
            return;
        }
        const curFull = "/" + MG.pickerPath.slice(1).map((n) => n.name).join("/");
        if (MG.pickerTarget === "settings") {
            if ($("#setMgFolderCid")) $("#setMgFolderCid").value = MG.pickerCid;
            if ($("#setMgFolderPath")) $("#setMgFolderPath").value = curFull;
        } else {
            MG.customFolderCid = MG.pickerCid;
            MG.customFolderPath = curFull;
            renderModalRouteSummary();
            refreshInspect();
        }
        $("#mgDirPickModal").classList.remove("show");
    }

    // ============================================================ 事件绑定
    function bind() {
        $("#mgCloseBtn")?.addEventListener("click", close);
        $("#mergeModal")?.addEventListener("click", (ev) => {
            if (ev.target.id === "mergeModal") close();
        });
        $("#mgOpenSettingsBtn")?.addEventListener("click", () => {
            close();
            if (typeof go === "function") go("settings");
            setTimeout(() => $("#setMergeSec")?.scrollIntoView({ behavior: "smooth", block: "start" }), 120);
        });

        $$("#mgStepBar .bk-step").forEach((b) => b.addEventListener("click", async () => {
            const st = b.dataset.mgstep;
            if (st === "preview") {
                const ej = MG.execDetail && MG.execDetail.job;
                if (ej && ej.kind === "preview" && ACTIVE_STATES.has(ej.state)) {
                    toast("合并预览计划仍在生成中，请等待完成后再查看", "info");
                    return;
                }
                const targetPrevId = Number(MG.previewJobId || resolvePreviewIdForExecJob(ej) || 0);
                if (!targetPrevId) {
                    toast("当前任务暂无可查看的预览记录，请先生成预览或从历史列表点选", "info");
                    return;
                }
                if (!MG.previewDetail || Number((MG.previewDetail.job || {}).id || 0) !== targetPrevId) {
                    await openPreviewResult(targetPrevId);
                    return;
                }
            }
            setTab(st);
            if (st === "start" && MG.scanCid && !MG.inspectInfo) {
                refreshInspect();
            }
        }));

        $$("#mgModeSeg button").forEach((b) => b.addEventListener("click", () => {
            if (b.disabled) return;
            MG.mode = b.dataset.mgmode;
            syncModalModeUI();
            refreshInspect();
        }));

        $("#mgFolderPickBtn")?.addEventListener("click", () => openFolderPicker("modal"));
        $("#setMgFolderPickBtn")?.addEventListener("click", () => openFolderPicker("settings"));
        $("#mgDpCloseBtn")?.addEventListener("click", () => $("#mgDirPickModal").classList.remove("show"));
        $("#mgDpCancelBtn")?.addEventListener("click", () => $("#mgDirPickModal").classList.remove("show"));
        $("#mgDpConfirmBtn")?.addEventListener("click", confirmFolderPicker);
        $("#mgDpBread")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-mgdp-cid]");
            if (b) loadPickerDir(b.dataset.mgdpCid);
        });
        $("#mgDpList")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-mgdp-cid]");
            if (b) loadPickerDir(b.dataset.mgdpCid);
        });

        // 弹窗单次覆盖联动
        $("#mgOvMovieTarget")?.addEventListener("change", () => {
            MG.movieTarget = $("#mgOvMovieTarget").value;
            if (MG.movieTarget && !MG.movieCompare.includes(MG.movieTarget)) MG.movieCompare.unshift(MG.movieTarget);
            renderModalRouteSummary();
            refreshInspect();
        });
        $("#mgOvMovieCmp")?.addEventListener("change", () => {
            MG.movieCompare = readCheckedChips($("#mgOvMovieCmp"), "data-mg-ov-mcmp", MG.movieTarget);
            renderModalRouteSummary();
            refreshInspect();
        });
        $("#mgOvConcertTarget")?.addEventListener("change", () => {
            MG.concertTarget = $("#mgOvConcertTarget").value;
            MG.concertCompare = MG.concertTarget ? [MG.concertTarget] : [];
            renderModalRouteSummary();
            refreshInspect();
        });
        $("#mgOvSeriesDef")?.addEventListener("change", () => {
            MG.seriesDefault = $("#mgOvSeriesDef").value;
            renderModalRouteSummary();
        });
        $("#mgOvSeriesExtra")?.addEventListener("change", () => {
            MG.seriesExtra = readCheckedChips($("#mgOvSeriesExtra"), "data-mg-ov-sextra");
            renderModalRouteSummary();
            refreshInspect();
        });
        $("#mgOvSeriesGrid")?.addEventListener("change", (ev) => {
            const sel = ev.target.closest("select[data-mg-ov-cat]");
            if (!sel) return;
            const cat = sel.dataset.mgOvCat;
            if (sel.value) MG.seriesTargets[cat] = sel.value;
            else delete MG.seriesTargets[cat];
            renderModalRouteSummary();
        });

        // Step 1 -> 2
        $("#mgOptCleanEmpty")?.addEventListener("change", () => {
            if ($("#mgOptKeepCat")) $("#mgOptKeepCat").disabled = !$("#mgOptCleanEmpty").checked;
        });
        $("#mgStartPreviewBtn")?.addEventListener("click", startPreview);

        // Step 2：筛选胶囊与顶部 KPI 卡片双向联动
        const switchGroup = (grp) => {
            MG.itemGroup = grp;
            MG.itemPage = 1;
            $$("#mgGroupPills .td-cat-chip").forEach((x) => x.classList.toggle("on", x.dataset.mggrp === grp));
            $$("#mgPreviewKpis .td-kpi[data-mggrp]").forEach((x) => x.classList.toggle("on", x.dataset.mggrp === grp));
            loadPreviewItems();
        };
        $("#mgGroupPills")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-mggrp]");
            if (b) switchGroup(b.dataset.mggrp);
        });
        $("#mgPreviewKpis")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-mggrp]");
            if (b) switchGroup(MG.itemGroup === b.dataset.mggrp ? "all" : b.dataset.mggrp);
        });
        $("#mgSearchInp")?.addEventListener("input", () => {
            clearTimeout(MG.searchTimer);
            MG.searchTimer = setTimeout(() => {
                MG.itemQ = ($("#mgSearchInp").value || "").trim();
                MG.itemPage = 1;
                loadPreviewItems();
            }, 220);
        });
        $("#mgItemsList")?.addEventListener("click", (ev) => {
            const h = ev.target.closest("[data-mgtoggle]");
            if (!h) return;
            const idx = Number(h.dataset.mgtoggle);
            if (MG.expanded.has(idx)) MG.expanded.delete(idx);
            else MG.expanded.add(idx);
            renderPreviewItems();
        });
        $("#mgPager")?.addEventListener("click", (ev) => {
            if (ev.target.id === "mgPgPrev" && MG.itemPage > 1) { MG.itemPage -= 1; loadPreviewItems(); }
            if (ev.target.id === "mgPgNext") { MG.itemPage += 1; loadPreviewItems(); }
        });
        $("#mgBackStartBtn")?.addEventListener("click", () => setTab("start"));
        $("#mgDownloadReportBtn")?.addEventListener("click", () => {
            if (!MG.previewJobId) return;
            window.open(`/api/tidy/jobs/${MG.previewJobId}/report?download=1`, "_blank");
        });
        $("#mgApplyBtn")?.addEventListener("click", triggerApply);

        // Step 3
        $("#mgExecCancelBtn")?.addEventListener("click", async () => {
            if (!MG.execJobId) return;
            try {
                await api(`/api/tidy/jobs/${MG.execJobId}/cancel`, { body: {} });
                toast("已发送安全取消指令", "info");
            } catch (e) { toast(e.message, "err"); }
        });
        $("#mgHistRefreshBtn")?.addEventListener("click", loadHistory);
        $("#mgHistList")?.addEventListener("click", async (ev) => {
            const b = ev.target.closest("button[data-mghact]");
            if (!b) return;
            const act = b.dataset.mghact;
            const id = Number(b.dataset.id);
            if (act === "preview") {
                openPreviewResult(id);
            } else if (act === "log") {
                MG.execDetail = null;
                MG.previewJobId = 0;
                MG.previewDetail = null;
                updateStepBarState();
                watchJob(id, "");
            } else if (act === "resume") {
                try {
                    const r = await api(`/api/tidy/merge/jobs/${id}/resume`, { body: {} });
                    toast(`已发起合并断点续跑 #${r.job_id}`, "info");
                    watchJob(r.job_id, "apply");
                } catch (e) { toast(e.message, "err"); }
            } else if (act === "undo") {
                const ok = await confirmDlg(
                    "云端逆向回滚移动？",
                    "将把本轮合并迁入目标库的文件逆向移回原目录并同步清理对应 STRM。<br><b style=\"color:var(--red)\">重要警告：本轮洗版删除的旧版本仍在 115 回收站中，无法随回滚自动归位！若执行回滚，新版本将被移回源目录，媒体库内将同时缺失新旧两个版本，需手动到 115 回收站恢复旧文件。</b>"
                );
                if (!ok) return;
                const word = window.prompt("请输入确认词「回滚」以执行云端逆向恢复：", "");
                if (!word || word.trim() !== "回滚") {
                    toast("确认词不匹配，已取消回滚", "info");
                    return;
                }
                try {
                    const r = await api(`/api/tidy/merge/jobs/${id}/undo-cloud`, { body: { confirm_text: "回滚" } });
                    toast(`已发起云端回滚作业 #${r.job_id}`, "info");
                    watchJob(r.job_id, "undo_cloud");
                } catch (e) { toast(e.message, "err"); }
            } else if (act === "undo_wb") {
                const ok = await confirmDlg("撤销本轮离线库沉淀？", "将按 run_id 精确回退本轮合并写入离线元数据库的作品/SHA-1 指纹沉淀（不影响 115 云端文件）。");
                if (!ok) return;
                try {
                    const r = await api(`/api/tidy/jobs/${id}/undo-writeback`, { body: {} });
                    toast(`已发起撤销离线库沉淀作业 #${r.job_id}`, "info");
                    watchJob(r.job_id, "undo_writeback");
                } catch (e) { toast(e.message, "err"); }
            } else if (act === "del") {
                const ok = await confirmDlg("删除历史记录？", `确定清理合并作业 #${id} 的历史记录与本地计划缓存？`);
                if (!ok) return;
                try {
                    await api(`/api/tidy/jobs/${id}?purge=1`, { method: "DELETE" });
                    toast("已删除历史记录", "ok");
                    loadHistory();
                } catch (e) { toast(e.message, "err"); }
            }
        });

        // 设置卡片联动
        $("#setMgCleanEmptyChk")?.addEventListener("change", () => {
            if ($("#setMgKeepCatChk")) $("#setMgKeepCatChk").disabled = !$("#setMgCleanEmptyChk").checked;
        });
        $("#setMgMovieTarget")?.addEventListener("change", () => {
            const mvT = $("#setMgMovieTarget").value;
            const cur = readCheckedChips($("#setMgMovieCmp"), "data-smg-mcmp", mvT);
            renderChipsHtml($("#setMgMovieCmp"), cur, { filterGroup: "movies", alwaysInclude: mvT, dataAttr: "data-smg-mcmp" });
        });
        $("#setMgConcertTarget")?.addEventListener("change", () => {
            const ccT = $("#setMgConcertTarget").value;
            const cur = readCheckedChips($("#setMgConcertCmp"), "data-smg-ccmp", ccT);
            renderChipsHtml($("#setMgConcertCmp"), cur, { filterGroup: "concert", alwaysInclude: ccT, dataAttr: "data-smg-ccmp" });
        });
        $("#setMgSaveBtn")?.addEventListener("click", saveSettingsCard);
        $("#setMgAutoBtn")?.addEventListener("click", () => {
            if (!MG.cfg || !MG.cfg.auto_derived) return;
            const ad = MG.cfg.auto_derived;
            const derived = Object.assign({}, MG.cfg, {
                default_mode: MG.cfg.has_emby_mappings ? "emby" : "folder",
                movie_target_mapping: ad.movie_target_mapping || "",
                movie_compare_mappings: ad.movie_compare_mappings || [],
                concert_target_mapping: ad.concert_target_mapping || "",
                concert_compare_mappings: ad.concert_compare_mappings || [],
                series_target_mappings: ad.series_target_mappings || {},
                series_default_mapping: ad.series_default_mapping || "",
                series_compare_extra_mappings: ad.series_compare_extra_mappings || [],
            });
            renderSettingsCard(derived);
            toast("已填充智能自动推导结果，点击「保存合并路由」生效", "info");
        });
    }

    async function openHistory(focusJobId) {
        $("#mergeModal").classList.add("show");
        MG.inspectInfo = null;
        try {
            const r = await loadConfig();
            const cfg = r.config || {};
            const badges = [];
            badges.push(r.emby_enabled ? `<span class="badge b-green">Emby 局部刷新已启用</span>` : `<span class="badge b-gray">未启用 Emby</span>`);
            if (r.life_enabled) badges.push(`<span class="badge b-blue">生活事件防洪协同</span>`);
            if (r.metadb_writable) badges.push(`<span class="badge b-gray">离线库可沉淀</span>`);
            if ($("#mgTopBadges")) $("#mgTopBadges").innerHTML = badges.join("");
            applyConfigToModal(cfg);

            if (focusJobId) {
                const det = await api(`/api/tidy/jobs/${focusJobId}`);
                const j = det.job || {};
                if (j.scan_cid) {
                    MG.scanCid = String(j.scan_cid);
                    MG.scanPath = String(j.scan_path || "");
                    if ($("#mgSrcPath")) $("#mgSrcPath").textContent = MG.scanPath || `cid:${MG.scanCid}`;
                    if ($("#mgSrcCid")) $("#mgSrcCid").textContent = `CID ${MG.scanCid}`;
                }
                if (j.kind === "preview" && j.state === "done") {
                    await openPreviewResult(j.id, det);
                    return;
                }
                if (j.kind === "apply" && j.parent_id) {
                    MG.previewJobId = Number(j.parent_id);
                    MG.previewDetail = null;
                }
                watchJob(Number(focusJobId), j.kind || "");
                return;
            }
        } catch (_) {}
        setTab("exec");
    }

    bind();
    window.HubMerge = { open, openHistory, close, loadSettingsCard };
})();
