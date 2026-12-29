/* hub115 系统任务中心（全屏监控：GD 实时下载 + 115 分片上传 + 秒传/备份任务队列 + 跨任务明细筛选） */
(function () {
    "use strict";
    const H = window.Hub;
    if (!H) return;
    const { $, $$, esc, ic, api, toast, confirmDlg, fmtBytes, fmtNum, fmtShortTs, go } = H;

    const ACTIVE_JOB_STATES = new Set(["queued", "scanning", "running", "waiting_sync", "cancelling"]);

    const JOB_STATE_META = {
        queued: { lbl: "排队中", cls: "b-gray" },
        scanning: { lbl: "扫描目录…", cls: "b-blue" },
        running: { lbl: "执行中", cls: "b-blue" },
        waiting_sync: { lbl: "等待全量同步", cls: "b-amber" },
        paused: { lbl: "已暂停", cls: "b-amber" },
        cancelling: { lbl: "终止中…", cls: "b-amber" },
        done: { lbl: "已完成", cls: "b-green" },
        cancelled: { lbl: "已终止", cls: "b-gray" },
        failed: { lbl: "失败", cls: "b-red" },
    };

    const ITEM_STATE_META = {
        pending: ["等待中", "b-gray"],
        ok: ["成功", "b-green"],
        exists: ["已存在", "b-cyan"],
        need_upload: ["待实体上传", "b-blue"],
        uploading: ["实体上传中", "b-blue"],
        quota_deferred: ["配额延后", "b-amber"],
        too_large: ["超出日限", "b-red"],
        miss: ["秒传未命中", "b-amber"],
        conflict: ["同名冲突", "b-amber"],
        no_sha1: ["无 SHA1", "b-gray"],
        filtered: ["已过滤", "b-gray"],
        skipped: ["已跳过", "b-gray"],
        uncertain: ["待对账", "b-amber"],
        failed: ["失败", "b-red"],
    };

    const PHASE_ZH = {
        init: "初始化",
        verifying: "校验断点",
        transferring: "分片传输中",
        completing: "合并提交中",
        active: "分片传输中",
    };

    const GD_MINI_SVG = `<svg class="spd-ic" viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M8.6 3.5h6.8l6.3 11H14.9L8.6 3.5Z" fill="#fbbc04"/><path d="M2.3 14.5 8.6 3.5l3.4 5.9-6.3 11-3.4-5.9Z" fill="#34a853"/><path d="M5.7 20.4h12.6l3.4-5.9H9.1l-3.4 5.9Z" fill="#4285f4"/></svg>`;
    const P115_MINI_IMG = `<img class="spd-ic" src="/static/icon-115.svg?v=1" alt="115">`;
    const LOCAL_MINI_SVG = `<svg class="spd-ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><line x1="3" y1="14" x2="21" y2="14"/><circle cx="7" cy="17" r="1" fill="currentColor"/></svg>`;

    function kindIcon(kind) {
        if (kind === "115") return P115_MINI_IMG;
        if (kind === "local" || kind === "smb" || kind === "sftp") return LOCAL_MINI_SVG;
        return GD_MINI_SVG;
    }

    function kindLabel(kind) {
        if (kind === "115") return "115";
        if (kind === "local") return "本机";
        if (kind === "smb") return "SMB";
        if (kind === "sftp") return "SFTP";
        return "Google Drive";
    }

    function renderRatePill(kind, bps, opts) {
        const v = Number(bps || 0);
        const buffered = !!(opts && opts.buffered);
        const dir = (opts && opts.dir) || (kind === "115" ? "up" : "dl");
        const arr = dir === "up" ? "↑" : "↓";
        const cls = kind === "115" ? "p115" : ((kind === "local" || kind === "smb" || kind === "sftp") ? "local" : "gd");
        const kLbl = kindLabel(kind);
        if (dir === "dl" && v <= 0 && buffered) {
            return `<span class="spd-pill ${cls}" title="${kLbl} 已提前拉满内存分片缓冲，等待目标端写入">${kindIcon(kind)}<b>缓冲满</b></span>`;
        }
        const idle = v <= 0 ? " idle" : "";
        return `<span class="spd-pill ${cls}${idle}" title="${kLbl} 实时${dir === "up" ? "写入/上传" : "读取/下载"}速度">${kindIcon(kind)}<span class="spd-arr">${arr}</span><b>${esc(fmtRate(v))}</b></span>`;
    }

    const T = {
        active: false,
        tab: "upload",          // jobs | download | upload | queue | history
        autoTabDone: false,
        paused: false,
        intervalMs: 2000,
        pollTimer: null,
        searchTimer: null,
        q: "",
        filterJobId: 0,
        filterState: "all",

        overview: null,         // { live_summary, transfers, jobs, counts, quota, limits }
        ovInFlight: false,
        itemsData: { total: 0, offset: 0, limit: 60, items: [] },
        itemsPage: 1,
        itemsSeq: 0,
        itemsAbort: null,
        itemsUserBusy: false,

        // 任务卡展开的内联明细状态
        openJobId: 0,
        jobDetailState: "all",
        jobDetailQ: "",
        jobDetailPage: 1,
        jobDetailTotal: 0,
        jobDetailItems: [],
        jobDetailSeq: 0,
        jobDetailAbort: null,
        jobDetailUserBusy: false,
        jobDetailCache: new Map(), // jid -> { sig, full: boolean, items: [], pages: Map(key -> { total, items, ts }) }
    };

    function fmtRate(bps) {
        const v = Number(bps || 0);
        if (v <= 0) return "0 MB/s";
        if (v >= 1048576) return (v / 1048576).toFixed(1) + " MB/s";
        if (v >= 1024) return (v / 1024).toFixed(0) + " KB/s";
        return v + " B/s";
    }

    function fmtEta(sec) {
        const s = Math.max(0, Math.round(Number(sec || 0)));
        if (!s) return "计算中…";
        if (s >= 3600) return `${Math.floor(s / 3600)}h${Math.floor((s % 3600) / 60)}m`;
        if (s >= 60) return `${Math.floor(s / 60)}m${s % 60}s`;
        return `${s}s`;
    }

    function fmtCountdown(targetTs) {
        const rem = Math.max(0, Math.floor(Number(targetTs || 0) - Date.now() / 1000));
        if (!rem) return "即将释放";
        const h = Math.floor(rem / 3600);
        const m = Math.floor((rem % 3600) / 60);
        const s = rem % 60;
        const p = (n) => String(n).padStart(2, "0");
        return h > 0 ? `${p(h)}:${p(m)}:${p(s)}` : `${p(m)}:${p(s)}`;
    }

    function updateNavBadge(ov) {
        if (!ov) return;
        const c = ov.counts || {};
        const nActive = Number(c.jobs_active || 0);
        const nTotal = Number(c.jobs_total || 0);
        const badge = $("#tasksNavBadge");
        if (badge) {
            const n = Number(c.up_active || 0) || nActive;
            if (n > 0) {
                badge.textContent = String(n);
                badge.style.display = "";
            } else {
                badge.style.display = "none";
            }
        }
    }

    // ============================================================ 数据加载与轮询
    async function load(sub) {
        T.active = true;
        T.itemsUserBusy = false;
        T.jobDetailUserBusy = false;
        if (Array.isArray(sub) && sub.length) {
            if (["jobs", "download", "upload", "queue", "history"].includes(sub[0])) {
                T.tab = sub[0];
                T.autoTabDone = true;
            } else if (/^\d+$/.test(sub[0])) {
                T.tab = "jobs";
                T.openJobId = Number(sub[0]);
                T.jobDetailPage = 1;
                T.autoTabDone = true;
            }
            if (sub[1] && /^\d+$/.test(sub[1])) {
                T.openJobId = Number(sub[1]);
                T.jobDetailPage = 1;
            }
        }
        // 0ms 秒出：若有上次缓存立即先渲染，否则展示轻量加载态避免干等白屏
        if (T.overview) {
            renderHeaderRates();
            renderKpiCards();
            renderTidyStrip(T.overview.tidy);
            syncFilterBar();
            renderBody();
        } else {
            const box = $("#tkContent");
            if (box) box.innerHTML = `<div class="tk-empty"><div class="tk-empty-t">正在加载任务数据…</div></div>`;
        }
        try {
            await refreshAll({ firstLoad: true });
        } finally {
            restartTimer();
        }
    }

    function onLeave() {
        T.active = false;
        T.itemsUserBusy = false;
        T.jobDetailUserBusy = false;
        if (T.itemsAbort) { try { T.itemsAbort.abort(); } catch (_) {} T.itemsAbort = null; }
        if (T.jobDetailAbort) { try { T.jobDetailAbort.abort(); } catch (_) {} T.jobDetailAbort = null; }
        stopTimer();
    }

    function stopTimer() {
        if (T.pollTimer) { clearTimeout(T.pollTimer); T.pollTimer = null; }
    }

    function restartTimer() {
        stopTimer();
        if (!T.active || T.paused) return;
        // 无任何活跃任务或上传流时自动降频到 15s，避免空闲状态每 2s 跨洲轮询挤占代理连接池
        const c = (T.overview && T.overview.counts) || {};
        const hasLive = Number(c.jobs_active || 0) > 0 || Number(c.up_active || 0) > 0;
        const delayMs = hasLive ? T.intervalMs : Math.max(T.intervalMs, 15000);
        T.pollTimer = setTimeout(async () => {
            T.pollTimer = null;
            if (!T.active || T.paused) return;
            if (!document.hidden) {
                try { await refreshAll({ silent: true }); } catch (_) {}
            }
            restartTimer();
        }, delayMs);
    }

    async function refreshAll(opts) {
        opts = opts || {};
        if (opts.silent && T.ovInFlight) return;
        T.ovInFlight = true;
        try {
            const ov = await api("/api/tasks/overview?limit=40");
            if (!T.active) return;
            T.overview = ov;
            updateNavBadge(ov);
            if (window.HubRapid && typeof window.HubRapid.syncJobs === "function" && Array.isArray(ov.jobs)) {
                window.HubRapid.syncJobs(ov.jobs, Number((ov.counts && ov.counts.jobs_active) || 0));
            }

            // 首次进入且未指定 tab 时：有活跃传输优先看「115 上传」，有任务但无实传则看「任务队列」
            if (opts.firstLoad && !T.autoTabDone) {
                const c = ov.counts || {};
                if (Number(c.up_active || 0) > 0) T.tab = "upload";
                else if (Number(c.jobs_total || 0) > 0) T.tab = "jobs";
                else T.tab = "upload";
                T.autoTabDone = true;
            }

            renderHeaderRates();
            renderKpiCards();
            renderTidyStrip(ov.tidy);
            syncFilterBar();

            if (T.tab === "queue" || T.tab === "history") {
                if (!opts.silent || !T.itemsUserBusy) {
                    await loadCrossItems({ silent: opts.silent });
                }
            } else if (T.tab === "jobs") {
                const typingInDet = document.activeElement && document.activeElement.id === "tkJdSearch";
                if (!opts.silent || (!typingInDet && !T.openJobId)) {
                    renderBody();
                } else if (T.openJobId) {
                    updateOpenJobHeaderInPlace();
                }
                if (T.openJobId && (!opts.silent || !T.jobDetailUserBusy)) {
                    const oj = (ov.jobs || []).find((x) => Number(x.id) === Number(T.openJobId));
                    const ojSig = oj ? `${oj.state}:${oj.n_done}:${oj.n_total}:${oj.n_uploaded}:${oj.n_uploading}` : "";
                    const cached = T.jobDetailCache.get(Number(T.openJobId));
                    // 任务处于终态且本地已缓存当前签名数据时，静默轮询跳过重复拉取！
                    const skipStatic = !!(opts.silent && oj && !ACTIVE_JOB_STATES.has(oj.state) && cached && cached.sig === ojSig);
                    if (!skipStatic) {
                        await loadJobInlineItems({ inPlace: true, silent: !!opts.silent });
                    }
                }
            } else {
                renderBody();
            }
        } finally {
            T.ovInFlight = false;
        }
    }

    function renderTidyStrip(tidyOv) {
        const box = $("#tkTidyBox");
        if (!box) return;
        const act = tidyOv && tidyOv.active;
        const recent = (tidyOv && tidyOv.recent) || [];
        if (!act && !recent.length) {
            box.style.display = "none";
            box.innerHTML = "";
            return;
        }
        const KIND_MAP = { preview: "预览规划", apply: "正式整理", undo_cloud: "云端回滚", undo_writeback: "撤销沉淀", metadb_import: "在线导入库", metadb_adopt: "识别离线库", metadb_verify: "离线库体检" };
        const MERGE_KIND_MAP = { preview: "合并预览", apply: "合并入库", undo_cloud: "云端回滚", undo_writeback: "撤销沉淀" };
        const cur = act || recent[0];
        const isMerge = !!(cur && cur.options && cur.options.task_mode === "merge");
        const isAct = !!act;
        const badgeCls = isAct ? "b-blue" : (cur.state === "done" ? "b-green" : (cur.state === "failed" ? "b-red" : "b-amber"));
        const titleTxt = isMerge ? "115 合并入库 & 跨库洗版" : "115 媒体智能整理";
        const kindTxt = (isMerge ? MERGE_KIND_MAP[cur.kind] : KIND_MAP[cur.kind]) || cur.kind;
        box.style.display = "";
        box.innerHTML = `<div class="tk-tidy-card">
            <span class="h-ic violet">${ic(isMerge ? "merge" : "wand")}</span>
            <div class="tk-tidy-info">
                <div class="tk-tidy-t">
                    <b>${titleTxt}</b>
                    <span class="badge ${badgeCls}">${isAct ? "运行中" : esc(cur.state)}</span>
                    <span class="badge b-gray">#${cur.id} · ${esc(kindTxt)}</span>
                </div>
                <div class="hint mono">${esc(cur.scan_path || (cur.progress && cur.progress.msg) || "点击查看详情与历史记录")}</div>
            </div>
            <button class="btn btn-ghost btn-sm" type="button" id="tkOpenTidyBtn">${isMerge ? "查看合并详情 / 历史" : "查看整理详情 / 历史"}</button>
        </div>`;
        const b = $("#tkOpenTidyBtn");
        if (b) b.onclick = () => {
            if (isMerge && window.HubMerge && typeof window.HubMerge.openHistory === "function") {
                window.HubMerge.openHistory(cur.id);
            } else if (window.HubTidy) {
                window.HubTidy.openHistory(cur.id);
            }
        };
    }

    function updateJobDetailTabsInPlace(j) {
        const box = $("#tkJobDetailBox");
        if (!box || !j) return;
        const nRapidOk = Math.max(0, Number(j.n_ok || 0) - Number(j.n_uploaded || 0));
        const nFailTot = Number(j.n_failed || 0) + Number(j.n_uncertain || 0);
        const tabCounts = {
            all: ["全部", Number(j.n_total || 0)],
            uploading: ["正在上传", Number(j.n_uploading || 0)],
            need_upload: ["待实体上传", Number(j.n_need_upload || 0)],
            quota_deferred: ["配额延后", Number(j.n_quota_deferred || 0)],
            rapid_ok: ["秒传成功", nRapidOk],
            uploaded_ok: ["实体上传完成", Number(j.n_uploaded || 0)],
            exists: ["已存在", Number(j.n_exists || 0)],
            miss: ["未命中", Number(j.n_miss || 0)],
            failed: ["失败", nFailTot],
        };
        $$("[data-tkjdst]", box).forEach((btn) => {
            const k = btn.dataset.tkjdst;
            const meta = tabCounts[k];
            if (!meta) return;
            const [lbl, cnt] = meta;
            const html = cnt > 0 ? `${lbl} <span class="mono" style="opacity:.78">${fmtNum(cnt)}</span>` : lbl;
            if (btn.innerHTML !== html) btn.innerHTML = html;
        });
    }

    function jobDurationInfo(j, isActive) {
        const st = Number(j.started_at || j.created_at || 0);
        const fi = Number(j.finished_at || 0);
        if (!st) return { text: "", tip: "" };
        const end = isActive ? Math.floor(Date.now() / 1000) : fi;
        if (end < st) return { text: "", tip: "" };
        const sec = Math.max(0, end - st);
        const h = Math.floor(sec / 3600);
        const m = Math.floor((sec % 3600) / 60);
        const s = sec % 60;
        const txt = h > 0 ? `${h}h${m}m` : (m > 0 ? `${m}m${s}s` : `${s}s`);
        const tip = `${fmtShortTs(st)} 开始` + (fi ? ` · ${fmtShortTs(fi)} 结束` : " · 进行中");
        return { text: `${isActive ? "已运行" : "耗时"} ${txt}`, tip };
    }

    function jobKinds(j) {
        const opts = (j && j.options) || {};
        const sk = String((j && j.src_kind) || (opts.src_endpoint && opts.src_endpoint.kind) || "gdrive").toLowerCase();
        const dk = String((j && j.dst_kind) || (opts.dst_endpoint && opts.dst_endpoint.kind) || "115").toLowerCase();
        const isDstLocal = dk === "local" || dk === "smb" || dk === "sftp";
        const isSrcLocal = sk === "local" || sk === "smb" || sk === "sftp";
        return { sk, dk, isDstLocal, isSrcLocal };
    }

    function jobTransferBadgesHtml(j) {
        const opts = (j && j.options) || {};
        const { dk, isDstLocal, isSrcLocal } = jobKinds(j);
        let modeBadge;
        if (dk === "115") {
            modeBadge = opts.transfer_mode === "rapid_then_upload"
                ? `<span class="badge b-blue">秒传+上传兜底</span>`
                : `<span class="badge b-gray">仅纯秒传</span>`;
        } else if (isDstLocal) {
            if (isSrcLocal) modeBadge = `<span class="badge b-blue">本地复制</span>`;
            else if (dk === "local") modeBadge = `<span class="badge b-cyan">下载到本地</span>`;
            else modeBadge = `<span class="badge b-cyan">下载到 ${esc(dk.toUpperCase())}</span>`;
        } else {
            modeBadge = isSrcLocal
                ? `<span class="badge b-blue">流式上传</span>`
                : `<span class="badge b-blue">跨盘直传</span>`;
        }
        const syncBadge = opts.move_delete_source
            ? `<span class="badge b-amber">跨盘移动</span>`
            : (opts.sync_mode === "sync"
                ? `<span class="badge b-cyan">镜像 sync</span>`
                : `<span class="badge b-gray">增量 copy</span>`);
        return modeBadge + syncBadge;
    }

    function jobStatsHtml(j) {
        const { dk, isDstLocal, isSrcLocal } = jobKinds(j);
        const nUp = Number(j.n_uploaded || 0);
        const nRapid = Math.max(0, Number(j.n_ok || 0) - nUp);
        const nUploading = Number(j.n_uploading || 0);
        const nNeedUp = Number(j.n_need_upload || 0);
        const nQdef = Number(j.n_quota_deferred || 0);
        const nUncertain = Number(j.n_uncertain || 0);
        const bytesUp = Number(j.bytes_uploaded || 0) || (nUp > 0 && nRapid === 0 ? Number(j.bytes_ok || 0) : 0);
        const doneVerb = isDstLocal ? (isSrcLocal ? "复制完成" : "下载完成") : (dk === "115" ? "实体上传完成" : "上传完成");
        const actVerb = isDstLocal ? (isSrcLocal ? "复制中" : "下载中") : "正在上传";
        const waitVerb = isDstLocal ? (isSrcLocal ? "待复制" : "待下载") : "待上传";
        return (dk === "115" ? `<span class="st-ok">秒传 <b>${fmtNum(nRapid)}</b></span>` : "")
            + (nUp ? `<span class="st-up">${doneVerb} <b>${fmtNum(nUp)}</b> (${(bytesUp / 1e9).toFixed(2)} GB)</span>` : "")
            + (j.n_exists ? `<span class="st-ex">已存在 <b>${fmtNum(j.n_exists)}</b></span>` : "")
            + (nUploading ? `<span class="st-up">${actVerb} <b>${fmtNum(nUploading)}</b></span>` : "")
            + (nNeedUp ? `<span style="color:var(--primary-2)">${waitVerb} <b>${fmtNum(nNeedUp)}</b></span>` : "")
            + (nQdef ? `<span class="st-ms">配额延后 <b>${fmtNum(nQdef)}</b></span>` : "")
            + (j.n_miss ? `<span class="st-ms">未命中 <b>${fmtNum(j.n_miss)}</b></span>` : "")
            + (j.n_conflict ? `<span class="st-cf">冲突 <b>${fmtNum(j.n_conflict)}</b></span>` : "")
            + ((j.n_no_sha1 + j.n_filtered) ? `<span class="st-sk">跳过 <b>${fmtNum(j.n_no_sha1 + j.n_filtered)}</b></span>` : "")
            + (nUncertain ? `<span class="st-ms">待核对 <b>${fmtNum(nUncertain)}</b></span>` : "")
            + (j.n_failed ? `<span class="st-er">失败 <b>${fmtNum(j.n_failed)}</b></span>` : "")
            + `<span class="mono hint" style="margin-left:auto">${fmtNum(j.n_done)}/${fmtNum(j.n_total)}${j.bytes_ok ? ` · ${fmtBytes(j.bytes_ok)}` : ""}</span>`;
    }

    function jobStateBadge(j) {
        let sm = JOB_STATE_META[j.state] || { lbl: j.state, cls: "b-gray" };
        if (j.state === "queued" && j.wait_reason === "quota" && Number(j.cooldown_until || 0) > 0) {
            sm = { lbl: `等待配额 ${fmtCountdown(j.cooldown_until)}`, cls: "b-amber" };
        } else if (j.state === "queued" && String(j.wait_reason || "").startsWith("risk")) {
            sm = { lbl: `风控冷却 ${fmtCountdown(j.cooldown_until)}`, cls: "b-amber" };
        }
        const ss = j.sync_stats || {};
        if (j.state === "done" && ss.scan_incomplete) sm = { lbl: "扫描不全", cls: "b-amber" };
        return sm;
    }

    function jobSegBarInner(j) {
        const nUploaded = Number(j.n_uploaded || 0);
        const nRapidOk = Math.max(0, Number(j.n_ok || 0) - nUploaded);
        const nUploading = Number(j.n_uploading || 0);
        const nNeedUp = Number(j.n_need_upload || 0);
        const nQuotaDef = Number(j.n_quota_deferred || 0);
        const nUncertain = Number(j.n_uncertain || 0);
        const nRetryableFail = Number(j.n_failed || 0) + nUncertain;
        const nDefTotal = nUploading + nNeedUp + nQuotaDef || Number(j.n_deferred || 0);
        if (Number(j.n_total || 0) > 0) {
            const tot = Math.max(1, Number(j.n_total || 0));
            const pct = (n) => ((Number(n || 0) / tot) * 100).toFixed(2);
            return {
                title: `秒传 ${nRapidOk} · 实体上传 ${nUploaded} · 已存在 ${j.n_exists} · 上传中/待传 ${nUploading + nNeedUp} · 配额延后 ${nQuotaDef} · 未命中 ${j.n_miss} · 失败 ${nRetryableFail}`,
                html: `<i class="s-ok" style="width:${pct(nRapidOk)}%"></i>`
                    + `<i class="s-up" style="width:${pct(nUploaded)}%"></i>`
                    + `<i class="s-ex" style="width:${pct(j.n_exists)}%"></i>`
                    + `<i class="s-df" style="width:${pct(nDefTotal)}%"></i>`
                    + `<i class="s-ms" style="width:${pct(j.n_miss)}%"></i>`
                    + `<i class="s-cf" style="width:${pct(j.n_conflict)}%"></i>`
                    + `<i class="s-sk" style="width:${pct(Number(j.n_no_sha1 || 0) + Number(j.n_filtered || 0))}%"></i>`
                    + `<i class="s-er" style="width:${pct(nRetryableFail)}%"></i>`,
            };
        }
        return {
            title: "",
            html: `<i class="s-scan" style="width:${j.state === "scanning" ? "35%" : (j.state === "done" ? "100%" : "0%")}"></i>`,
        };
    }

    function jobSyncBarInner(j) {
        const opts = j.options || {};
        const isSync = opts.sync_mode === "sync";
        const ss = j.sync_stats || {};
        const has = isSync && (ss.moved || ss.renamed || ss.pruned_files || ss.pruned_dirs || ss.prune_held);
        if (!has) return "";
        return (ss.moved ? `<span>批量移动复用 <b>${fmtNum(ss.moved)}</b></span>` : "")
            + (ss.renamed ? `<span>批量改名复用 <b>${fmtNum(ss.renamed)}</b></span>` : "")
            + ((ss.pruned_files || ss.pruned_dirs) ? `<span>镜像清理 <b>${fmtNum(ss.pruned_files || 0)}</b> 文件 / <b>${fmtNum(ss.pruned_dirs || 0)}</b> 目录</span>` : "")
            + (ss.prune_held ? `<span class="warn-t">⚠ ${esc(ss.prune_held)}</span>` : "");
    }

    function jobActsHtml(j) {
        const isActive = ACTIVE_JOB_STATES.has(j.state);
        const nRetryableFail = Number(j.n_failed || 0) + Number(j.n_uncertain || 0);
        const isDet = Number(T.openJobId) === Number(j.id);
        const acts = [];
        if (isActive && j.state !== "cancelling") {
            acts.push(`<button class="btn btn-ghost btn-xs" type="button" data-tkact="pause" data-jid="${j.id}">暂停</button>`);
            acts.push(`<button class="btn btn-soft-danger btn-xs" type="button" data-tkact="cancel" data-jid="${j.id}">终止</button>`);
        } else if (j.state === "paused" || j.state === "failed") {
            acts.push(`<button class="btn btn-primary btn-xs" type="button" data-tkact="resume" data-jid="${j.id}">继续</button>`);
            if (j.state === "paused") acts.push(`<button class="btn btn-soft-danger btn-xs" type="button" data-tkact="cancel" data-jid="${j.id}">终止</button>`);
        }
        if (!isActive && nRetryableFail > 0) acts.push(`<button class="btn btn-primary btn-xs" type="button" data-tkact="retry_failed" data-jid="${j.id}">重试失败/待核对 (${nRetryableFail})</button>`);
        if (!isActive && Number(j.n_miss || 0) > 0) acts.push(`<button class="btn btn-ghost btn-xs" type="button" data-tkact="retry_miss" data-jid="${j.id}">重试未命中 (${j.n_miss})</button>`);
        acts.push(`<button class="btn ${isDet ? "btn-primary" : "btn-ghost"} btn-xs" type="button" data-tkact="detail" data-jid="${j.id}">${isDet ? "收起明细" : "展开明细"}</button>`);
        if (Number(j.n_total || 0) > 0) acts.push(`<a class="btn btn-ghost btn-xs" href="/api/rapid/jobs/${j.id}/export.csv" download>导出 CSV</a>`);
        if (!isActive) acts.push(`<button class="btn btn-ghost btn-xs" type="button" data-tkact="delete" data-jid="${j.id}" title="删除任务记录">${ic("trash")}</button>`);
        const sig = `${j.state}:${nRetryableFail}:${j.n_miss || 0}:${j.n_total || 0}:${isDet ? 1 : 0}`;
        return { html: acts.join(""), sig };
    }

    function updateOpenJobHeaderInPlace() {
        // 静默轮询且明细已展开时，就地同步所有任务卡的状态徽章、耗时、分段进度条、计数、实时速率、镜像清理栏与按钮，避免整块重绘吞掉点击或丢失焦点
        const ov = T.overview || {};
        const jobs = ov.jobs || [];
        const transfersByJob = new Map();
        for (const tr of (ov.transfers || [])) {
            const jid = Number(tr.job_id || 0);
            const cur = transfersByJob.get(jid) || { dl: 0, up: 0, cnt: 0 };
            cur.dl += Number(tr.dl_bps || 0);
            cur.up += Number(tr.up_bps || 0);
            cur.cnt += 1;
            transfersByJob.set(jid, cur);
        }

        for (const j of jobs) {
            const cardEl = $(`[data-tkjcard="${j.id}"]`);
            if (!cardEl) continue;
            const isActive = ACTIVE_JOB_STATES.has(j.state);
            cardEl.classList.toggle("active", isActive);

            const sm = jobStateBadge(j);
            const badgeEl = $(`[data-tkjbadge="${j.id}"]`);
            if (badgeEl) {
                badgeEl.className = `badge ${sm.cls}`;
                badgeEl.textContent = sm.lbl;
            }

            const durEl = $(`[data-tkjdur="${j.id}"]`);
            if (durEl) {
                const dInfo = jobDurationInfo(j, isActive);
                durEl.textContent = dInfo.text;
                durEl.title = dInfo.tip;
                durEl.style.display = dInfo.text ? "" : "none";
            }

            const barEl = $(`[data-tkjbar="${j.id}"]`);
            if (barEl) {
                const seg = jobSegBarInner(j);
                barEl.title = seg.title;
                if (Number(j.n_total || 0) > 0 && $(".s-ok", barEl)) {
                    const tot = Math.max(1, Number(j.n_total || 0));
                    const pct = (n) => ((Number(n || 0) / tot) * 100).toFixed(2) + "%";
                    const nUp = Number(j.n_uploaded || 0);
                    const nRapid = Math.max(0, Number(j.n_ok || 0) - nUp);
                    const nDefTotal = Number(j.n_uploading || 0) + Number(j.n_need_upload || 0) + Number(j.n_quota_deferred || 0) || Number(j.n_deferred || 0);
                    const setW = (sel, v) => { const el = $(sel, barEl); if (el) el.style.width = pct(v); };
                    setW(".s-ok", nRapid);
                    setW(".s-up", nUp);
                    setW(".s-ex", j.n_exists);
                    setW(".s-df", nDefTotal);
                    setW(".s-ms", j.n_miss);
                    setW(".s-cf", j.n_conflict);
                    setW(".s-sk", Number(j.n_no_sha1 || 0) + Number(j.n_filtered || 0));
                    setW(".s-er", Number(j.n_failed || 0) + Number(j.n_uncertain || 0));
                } else {
                    // 从 scanning (n_total=0) 切到 running/done (n_total>0) 时重建分段条 DOM
                    barEl.innerHTML = seg.html;
                }
            }

            const statEl = $(`[data-tkjstat="${j.id}"]`);
            if (statEl) {
                statEl.innerHTML = jobStatsHtml(j);
            }

            const syncEl = $(`[data-tkjsync="${j.id}"]`);
            if (syncEl) {
                const sHtml = jobSyncBarInner(j);
                syncEl.innerHTML = sHtml;
                syncEl.style.display = sHtml ? "" : "none";
            }

            const errEl = $(`[data-tkjerr="${j.id}"]`);
            if (errEl) {
                errEl.textContent = j.error || "";
                errEl.style.display = j.error ? "" : "none";
            }

            const actsEl = $(`[data-tkjacts="${j.id}"]`);
            if (actsEl) {
                const aObj = jobActsHtml(j);
                if (actsEl.dataset.actsig !== aObj.sig) {
                    actsEl.dataset.actsig = aObj.sig;
                    actsEl.innerHTML = aObj.html;
                }
            }

            const rateEl = $(`[data-tkjrate="${j.id}"]`);
            if (rateEl) {
                const lr = transfersByJob.get(Number(j.id));
                rateEl.innerHTML = (lr && (lr.dl > 0 || lr.up > 0 || lr.cnt > 0))
                    ? `<span class="spd-group">${renderRatePill(j.src_kind || "gdrive", lr.dl, { dir: "dl" })}${renderRatePill(j.dst_kind || "115", lr.up, { dir: "up" })}<span class="hint mono" style="font-size:11px">(${lr.cnt} 文件)</span></span>`
                    : "";
            }
        }

        const openJ = jobs.find((x) => Number(x.id) === Number(T.openJobId));
        if (openJ) updateJobDetailTabsInPlace(openJ);
    }

    async function loadCrossItems(opts) {
        opts = opts || {};
        if (!opts.silent) {
            T.itemsUserBusy = true;
            if (T.itemsAbort) { try { T.itemsAbort.abort(); } catch (_) {} }
            const tbl = $(".tk-tbl-wrap");
            if (tbl) tbl.classList.add("tk-loading");
        }
        const ctrl = new AbortController();
        if (!opts.silent) T.itemsAbort = ctrl;
        const seq = ++T.itemsSeq;
        const off = (Math.max(1, T.itemsPage) - 1) * 60;
        const p = new URLSearchParams({
            tab: T.tab,
            job_id: String(T.filterJobId || 0),
            state: T.filterState || "all",
            q: T.q || "",
            offset: String(off),
            limit: "60",
        });
        try {
            const r = await fetch("/api/tasks/items?" + p.toString(), { credentials: "same-origin", signal: ctrl.signal });
            if (r.status === 401) { location.href = "/login"; return; }
            const d = await r.json().catch(() => ({}));
            if (!T.active || seq !== T.itemsSeq) return;
            T.itemsData = d;
            renderBody();
        } catch (err) {
            if (err && err.name === "AbortError") return;
            if (!opts.silent) toast(err.message || "加载明细失败", "err");
        } finally {
            if (!opts.silent && seq === T.itemsSeq) T.itemsUserBusy = false;
        }
    }

    function matchDetailItemState(it, st) {
        if (!st || st === "all") return true;
        if (st === "rapid_ok") return it.state === "ok" && String(it.via || "") !== "upload";
        if (st === "uploaded_ok") return it.state === "ok" && String(it.via || "") === "upload";
        if (st === "failed") return ["failed", "too_large", "uncertain"].includes(it.state);
        if (st === "deferred") return ["uploading", "need_upload", "quota_deferred"].includes(it.state);
        if (st === "filtered") return ["filtered", "skipped"].includes(it.state);
        return it.state === st;
    }

    function applyLocalJobDetailSlice(fullItems, inPlace) {
        const st = T.jobDetailState || "all";
        const kw = (T.jobDetailQ || "").trim().toLowerCase();
        const filtered = fullItems.filter((it) => {
            if (!matchDetailItemState(it, st)) return false;
            if (!kw) return true;
            return String(it.name || "").toLowerCase().includes(kw) ||
                String(it.rel_dir || "").toLowerCase().includes(kw) ||
                String(it.reason || "").toLowerCase().includes(kw);
        });
        T.jobDetailTotal = filtered.length;
        const totalPages = Math.max(1, Math.ceil(filtered.length / 50));
        if (T.jobDetailPage > totalPages) T.jobDetailPage = totalPages;
        const start = (Math.max(1, T.jobDetailPage) - 1) * 50;
        T.jobDetailItems = filtered.slice(start, start + 50);
        renderJobInlineDetail(!!inPlace);
    }

    async function loadJobInlineItems(opts) {
        opts = opts || {};
        if (!T.openJobId) return;
        const jid = Number(T.openJobId);
        const oj = ((T.overview && T.overview.jobs) || []).find((x) => Number(x.id) === jid);
        const ojSig = oj ? `${oj.state}:${oj.n_done}:${oj.n_total}:${oj.n_uploaded}:${oj.n_uploading}` : "";
        const isTerminal = !!(oj && !ACTIVE_JOB_STATES.has(oj.state));
        const totalEst = oj ? Number(oj.n_total || 0) : 0;
        const canCacheFull = totalEst > 0 && totalEst <= 2000;

        // 1) 命中本地全量缓存：0ms 纯本地瞬切（全部状态标签、翻页、关键词搜索均 0 网络请求！）
        let ent = T.jobDetailCache.get(jid);
        if (ent && ent.full && ent.sig === ojSig && !opts.force) {
            applyLocalJobDetailSlice(ent.items, !!opts.inPlace);
            return;
        }
        // 2) 若有旧缓存快照，先 0ms 乐观回显（stale-while-revalidate），再在后台刷新
        const pageKey = `${T.jobDetailState || "all"}|${T.jobDetailPage}|${T.jobDetailQ || ""}`;
        if (!opts.silent && ent) {
            if (ent.full) {
                applyLocalJobDetailSlice(ent.items, !!opts.inPlace);
            } else {
                const hitPg = ent.pages && ent.pages.get(pageKey);
                if (hitPg) {
                    T.jobDetailTotal = hitPg.total;
                    T.jobDetailItems = hitPg.items;
                    renderJobInlineDetail(!!opts.inPlace);
                    if (isTerminal && ent.sig === ojSig && !opts.force) return;
                }
            }
        }

        if (!opts.silent) {
            T.jobDetailUserBusy = true;
            if (T.jobDetailAbort) { try { T.jobDetailAbort.abort(); } catch (_) {} }
            const listEl = $("#tkJobDetailList");
            if (listEl && !(ent && ent.full)) listEl.style.opacity = "0.55";
        }
        const ctrl = new AbortController();
        if (!opts.silent) T.jobDetailAbort = ctrl;
        const seq = ++T.jobDetailSeq;
        const fetchFull = canCacheFull;
        const off = fetchFull ? 0 : (Math.max(1, T.jobDetailPage) - 1) * 50;
        const p = new URLSearchParams(
            fetchFull
                ? { state: "all", q: "", offset: "0", limit: "2000" }
                : { state: T.jobDetailState || "all", q: T.jobDetailQ || "", offset: String(off), limit: "50" }
        );
        try {
            const r = await fetch(`/api/rapid/jobs/${jid}/items?${p.toString()}`, { credentials: "same-origin", signal: ctrl.signal });
            if (r.status === 401) { location.href = "/login"; return; }
            const d = await r.json().catch(() => ({}));
            if (!T.active || seq !== T.jobDetailSeq || Number(T.openJobId) !== jid) return;
            const items = d.items || [];
            if (fetchFull && Number(d.total || items.length) <= 2000) {
                T.jobDetailCache.set(jid, { sig: ojSig, full: true, items, pages: new Map() });
                applyLocalJobDetailSlice(items, !!opts.inPlace);
            } else {
                if (!ent || ent.sig !== ojSig || ent.full) {
                    ent = { sig: ojSig, full: false, items: [], pages: new Map() };
                    T.jobDetailCache.set(jid, ent);
                }
                ent.pages.set(pageKey, { total: Number(d.total || 0), items, ts: Date.now() });
                T.jobDetailTotal = Number(d.total || 0);
                T.jobDetailItems = items;
                renderJobInlineDetail(!!opts.inPlace);
            }
        } catch (err) {
            if (err && err.name === "AbortError") return;
        } finally {
            const listEl = $("#tkJobDetailList");
            if (listEl) listEl.style.opacity = "";
            if (!opts.silent && seq === T.jobDetailSeq) T.jobDetailUserBusy = false;
        }
    }

    // ============================================================ 顶部速率 + 5 张 KPI 卡片
    function renderHeaderRates() {
        const ov = T.overview || {};
        const c = ov.counts || {};
        const dlBps = Number(c.total_dl_bps || 0);
        const upBps = Number(c.total_up_bps || 0);
        const pill = $("#tkLiveRates");
        if (!pill) return;
        if (dlBps > 0 || upBps > 0 || Number(c.up_active || 0) > 0) {
            const tr0 = (ov.transfers && ov.transfers[0]) || {};
            const sk = tr0.src_kind || "gdrive";
            const dk = tr0.dst_kind || "115";
            pill.style.display = "inline-flex";
            pill.innerHTML = `${renderRatePill(sk, dlBps, { dir: "dl" })}${renderRatePill(dk, upBps, { dir: "up" })}`;
        } else {
            pill.style.display = "none";
        }
        const pb = $("#tkPausePollBtn");
        if (pb) {
            pb.innerHTML = T.paused ? `${ic("play")}恢复刷新` : `${ic("pause")}暂停`;
            pb.classList.toggle("on", T.paused);
        }
    }

    function renderKpiCards() {
        const ov = T.overview || {};
        const c = ov.counts || {};
        const q = ov.quota || {};
        const jobsSub = c.jobs_active > 0
            ? `${c.jobs_active} 运行中 · 共 ${c.jobs_total} 个`
            : (c.jobs_total > 0 ? `空闲 · 历史 ${c.jobs_total} 个` : "空闲");
        const dlSub = c.total_dl_bps > 0
            ? `↓ ${fmtRate(c.total_dl_bps)}`
            : (c.dl_active > 0 ? "读取缓冲中…" : "空闲");
        const upSub = c.total_up_bps > 0
            ? `↑ ${fmtRate(c.total_up_bps)} · ${c.active_lanes || c.up_active} 通道`
            : (c.up_active > 0 ? "分片准备中…" : "空闲");
        const qParts = [];
        if (c.uploading > 0) qParts.push(`上传中 ${c.uploading}`);
        if (c.need_upload > 0) qParts.push(`待传 ${c.need_upload}`);
        if (c.quota_deferred > 0) qParts.push(`配额延后 ${c.quota_deferred}`);
        const queueSub = qParts.length ? qParts.join(" · ") : `24h 剩 ${((Number(q.remaining_bytes || 0)) / 1e9).toFixed(0)} GB`;
        const histSub = c.failed > 0
            ? `秒传 ${fmtNum(c.done_rapid)} · 实传 ${fmtNum(c.done_uploaded)} · 失败 ${c.failed}`
            : `秒传 ${fmtNum(c.done_rapid)} · 实传 ${fmtNum(c.done_uploaded)}`;

        const tr0 = (ov.transfers && ov.transfers[0]) || {};
        const sk0 = tr0.src_kind || "gdrive";
        const dk0 = tr0.dst_kind || "115";
        const cards = [
            { id: "jobs", cls: "c-jobs", iconHtml: ic("zap"), title: "备份 / 同步任务", val: c.jobs_active > 0 ? c.jobs_active : c.jobs_total, sub: jobsSub },
            { id: "download", cls: "c-dl", iconHtml: kindIcon(sk0), title: "源端读取 / 下载", val: c.dl_active || 0, sub: dlSub, live: c.total_dl_bps > 0 },
            { id: "upload", cls: "c-up", iconHtml: kindIcon(dk0), title: "目标写入 / 上传", val: c.up_active || 0, sub: upSub, live: c.total_up_bps > 0 },
            { id: "queue", cls: "c-q", iconHtml: ic("clock"), title: "待上传 / 配额延后", val: c.queue_total || 0, sub: queueSub },
            { id: "history", cls: "c-hist", iconHtml: ic("checkc"), title: "已完成 / 异常", val: c.done_ok || 0, sub: histSub, warn: c.failed > 0 },
        ];

        $("#tkKpiGrid").innerHTML = cards.map((k) => `
            <button type="button" class="tk-kpi ${k.cls} ${T.tab === k.id ? "on" : ""}" data-tktab="${k.id}">
                <div class="tk-kpi-h">${k.iconHtml}<span>${esc(k.title)}</span></div>
                <div class="tk-kpi-v mono">${fmtNum(k.val)}</div>
                <div class="tk-kpi-sub ${k.live ? "live" : ""} ${k.warn ? "warn" : ""}">${esc(k.sub)}</div>
            </button>`).join("");
    }

    function syncFilterBar() {
        const jobs = (T.overview && T.overview.jobs) || [];
        const jSel = $("#tkFilterJob");
        if (jSel) {
            const cur = String(T.filterJobId || 0);
            const opts = ['<option value="0">所有任务</option>'].concat(
                jobs.map((j) => `<option value="${j.id}">#${j.id} ${esc(j.drive_name || "GD")} → ${esc(j.dst_path || j.dst_cid)}</option>`)
            );
            const nextHtml = opts.join("");
            if (jSel.dataset.sig !== nextHtml) {
                jSel.innerHTML = nextHtml;
                jSel.dataset.sig = nextHtml;
            }
            jSel.value = cur;
        }
        const sSel = $("#tkFilterState");
        if (sSel) {
            let stateOpts;
            if (T.tab === "queue") {
                stateOpts = [
                    ["all", "全部待传/延后"],
                    ["uploading", "实体上传中"],
                    ["need_upload", "待实体上传"],
                    ["quota_deferred", "24h 配额延后"],
                ];
            } else if (T.tab === "history") {
                stateOpts = [
                    ["all", "全部历史明细"],
                    ["rapid_ok", "秒传成功"],
                    ["uploaded_ok", "实体上传完成"],
                    ["failed", "失败 / 异常"],
                    ["miss", "秒传未命中"],
                    ["conflict", "同名冲突"],
                ];
            } else if (T.tab === "jobs") {
                stateOpts = [
                    ["all", "所有任务状态"],
                    ["active", "进行中 / 排队"],
                    ["paused", "已暂停"],
                    ["done", "已完成"],
                    ["failed", "失败 / 已终止"],
                ];
            } else {
                stateOpts = [["all", "全部活动流"]];
            }
            const html = stateOpts.map(([v, l]) => `<option value="${v}">${l}</option>`).join("");
            if (sSel.dataset.tab !== T.tab) {
                sSel.innerHTML = html;
                sSel.dataset.tab = T.tab;
                T.filterState = "all";
            }
            sSel.value = T.filterState;
            sSel.style.display = (T.tab === "download" || T.tab === "upload") ? "none" : "";
        }
    }

    // ============================================================ 主视图分发渲染
    function renderBody() {
        const box = $("#tkContent");
        if (!box) return;
        if (T.tab === "download" || T.tab === "upload") {
            renderLiveStreamsTable(box);
        } else if (T.tab === "jobs") {
            renderJobsView(box);
        } else {
            renderCrossItemsTable(box);
        }
    }

    function renderLiveStreamsTable(box) {
        const ov = T.overview || {};
        const lim = ov.limits || {};
        const kw = (T.q || "").trim().toLowerCase();
        const jidF = Number(T.filterJobId || 0);
        let list = (ov.transfers || []).slice();
        if (T.tab === "download") {
            list = list.filter((t) => t.dl_active || Number(t.dl_bps || 0) > 0 || Number(t.dl_bytes || 0) < Number(t.size || 0));
        }
        if (jidF > 0) list = list.filter((t) => Number(t.job_id) === jidF);
        if (kw) {
            list = list.filter((t) =>
                String(t.name || "").toLowerCase().includes(kw) ||
                String(t.rel_dir || "").toLowerCase().includes(kw) ||
                String(t.dst_path || "").toLowerCase().includes(kw)
            );
        }
        list.sort((a, b) =>
            (Number(a.job_id || 0) - Number(b.job_id || 0)) ||
            (Number(a.created_at || 0) - Number(b.created_at || 0)) ||
            (Number(a.item_id || 0) - Number(b.item_id || 0))
        );

        const capTip = `<div class="tk-stream-bar">
            <span>当前并发限制：同时上传 <b>${lim.max_files || 5}/10</b> 文件 · 单文件顺序单通道 · 分片 <b>${lim.part_size_mb || 32} MiB</b> · 115 上传连接 ≤ <b>${lim.max_threads || 10}</b> · 限速 <b>${Number(lim.bwlimit_mbps || 0) > 0 ? lim.bwlimit_mbps + " MB/s" : "不限"}</b></span>
            <button class="btn btn-ghost btn-xs" type="button" id="tkGoLimitsBtn">${ic("settings")}调整并发/分片（热生效）</button>
        </div>`;

        if (!list.length) {
            const isDl = T.tab === "download";
            box.innerHTML = `${capTip}<div class="tk-empty">
                <div class="tk-empty-ic">${ic(isDl ? "download" : "upload")}</div>
                <div class="tk-empty-t">${isDl ? "无活跃源端读取 / 下载流" : "无活跃目标写入 / 上传任务"}</div>
                <div class="tk-empty-s">${isDl ? "当跨存储下载、复制或非秒传实体传输进行时，实时读取进度与速率会显示在此处。" : "秒传命中的文件会瞬间完成不占带宽；流式写入本地存储或分片上传的文件会实时显示在此处。"}</div>
            </div>`;
            const gb = $("#tkGoLimitsBtn");
            if (gb) gb.onclick = () => go("backup");
            return;
        }

        const jobById = new Map((ov.jobs || []).map((j) => [Number(j.id), j]));
        const rows = list.map((t) => {
            const sz = Math.max(1, Number(t.size || 0));
            const upB = Math.min(sz, Math.max(0, Number(t.up_bytes ?? t.bytes_done ?? 0)));
            const dlB = Math.min(sz, Math.max(upB, Number(t.dl_bytes ?? upB)));
            const upPct = Math.min(100, Number(t.up_pct ?? ((upB / sz) * 100)));
            const dlPct = Math.min(100, Math.max(upPct, Number(t.dl_pct ?? ((dlB / sz) * 100))));
            const dlBps = Number(t.dl_bps || 0);
            const upBps = Number(t.up_bps ?? t.speed_bps ?? 0);
            const ph = PHASE_ZH[t.phase] || "传输中";
            const partsStr = t.total_parts ? `${t.done_parts || 0}/${t.total_parts} 片` : "";
            const fullPath = (t.rel_dir ? t.rel_dir + "/" : "") + (t.name || "");
            const jObj = jobById.get(Number(t.job_id));
            const jSt = jObj ? jObj.state : "running";
            const isCancelling = jSt === "cancelling";
            const isPaused = jSt === "paused";
            const actBtns = [];
            if (isPaused) {
                actBtns.push(`<button class="btn btn-primary btn-xs" type="button" data-tkact="resume" data-jid="${t.job_id}">继续</button>`);
                actBtns.push(`<button class="btn btn-soft-danger btn-xs" type="button" data-tkact="cancel" data-jid="${t.job_id}">终止</button>`);
            } else if (!isCancelling) {
                actBtns.push(`<button class="btn btn-ghost btn-xs" type="button" data-tkact="pause" data-jid="${t.job_id}">暂停</button>`);
                actBtns.push(`<button class="btn btn-soft-danger btn-xs" type="button" data-tkact="cancel" data-jid="${t.job_id}">终止</button>`);
            } else {
                actBtns.push(`<span class="badge b-amber">终止中…</span>`);
            }
            actBtns.push(`<button class="btn btn-ghost btn-xs" type="button" data-tkopenjob="${t.job_id}">明细</button>`);
            return `<tr>
                <td class="tk-col-file">
                    <div class="tk-fn" title="${esc(fullPath)}">${esc(t.name || "-")}</div>
                    <div class="tk-sub mono" title="${esc(t.rel_dir || "")}">
                        <span>${esc(t.rel_dir || "/")}</span>
                        <span class="badge b-blue" style="font-size:10px;padding:1px 6px">${esc(ph)}</span>
                        <span class="badge b-gray" style="font-size:10px;padding:1px 6px">${Number(t.lanes || 1)} 通道</span>
                    </div>
                </td>
                <td class="tk-col-prog">
                    <div class="tk-dual-bar" title="浅蓝底条：源端读取 (${dlPct.toFixed(1)}%) · 亮条：目标写入 (${upPct.toFixed(1)}%)">
                        <i class="b-dl" style="width:${dlPct.toFixed(1)}%"></i>
                        <i class="b-up" style="width:${upPct.toFixed(1)}%"></i>
                    </div>
                    <div class="tk-prog-meta mono">
                        <span class="spd-group">${renderRatePill(t.src_kind || "gdrive", dlBps, { dir: "dl", buffered: !!t.dl_buffered })}${renderRatePill(t.dst_kind || "115", upBps, { dir: "up" })}</span>
                        <span class="hint">${fmtBytes(upB)} / ${fmtBytes(sz)} (${upPct.toFixed(1)}%)</span>
                        ${partsStr ? `<span class="hint">${esc(partsStr)}</span>` : ""}
                    </div>
                </td>
                <td class="num mono nowrap">${fmtBytes(sz)}</td>
                <td class="tk-col-src">
                    <div class="tk-src-j"><span class="mono hint">#${t.job_id}</span> <b>${esc(t.drive_name || "GD")}</b></div>
                    <div class="tk-sub mono" title="${esc(t.dst_path || "")}">→ ${esc(t.dst_path || "/")}</div>
                </td>
                <td class="mono nowrap">
                    <span class="badge ${t.phase === "verifying" ? "b-cyan" : "b-green"}">${esc(t.phase === "verifying" ? "校验断点…" : (t.phase === "completing" ? "合并中…" : fmtEta(t.eta_sec)))}</span>
                </td>
                <td class="nowrap">
                    <div style="display:inline-flex;gap:5px;align-items:center">${actBtns.join("")}</div>
                </td>
            </tr>`;
        }).join("");

        box.innerHTML = `${capTip}<div class="tbl-wrap tk-tbl-wrap">
            <table class="tbl tk-tbl">
                <thead>
                    <tr>
                        <th>文件与路径</th>
                        <th>双轨进度与实时速率（浅蓝源端读取 · 亮条目标写入）</th>
                        <th class="num">大小</th>
                        <th>来源与目标</th>
                        <th>预计剩余</th>
                        <th>操作</th>
                    </tr>
                </thead>
                <tbody>${rows}</tbody>
            </table>
        </div>`;

        const gb = $("#tkGoLimitsBtn");
        if (gb) gb.onclick = () => go("backup");
    }

    // ============================================================ 任务队列卡（完整保留彩色分段进度条 + 秒传/实传内联明细）
    function renderJobsView(box) {
        const ov = T.overview || {};
        const kw = (T.q || "").trim().toLowerCase();
        const jidF = Number(T.filterJobId || 0);
        const stF = T.filterState || "all";
        const transfersByJob = new Map();
        for (const tr of (ov.transfers || [])) {
            const jid = Number(tr.job_id || 0);
            const cur = transfersByJob.get(jid) || { dl: 0, up: 0, cnt: 0 };
            cur.dl += Number(tr.dl_bps || 0);
            cur.up += Number(tr.up_bps || 0);
            cur.cnt += 1;
            transfersByJob.set(jid, cur);
        }

        let jobs = (ov.jobs || []).slice();
        if (jidF > 0) jobs = jobs.filter((j) => Number(j.id) === jidF);
        if (stF === "active") jobs = jobs.filter((j) => ACTIVE_JOB_STATES.has(j.state));
        else if (stF === "paused") jobs = jobs.filter((j) => j.state === "paused");
        else if (stF === "done") jobs = jobs.filter((j) => j.state === "done");
        else if (stF === "failed") jobs = jobs.filter((j) => j.state === "failed" || j.state === "cancelled");
        if (kw) {
            jobs = jobs.filter((j) =>
                String(j.drive_name || "").toLowerCase().includes(kw) ||
                String(j.dst_path || "").toLowerCase().includes(kw) ||
                String(j.current_name || "").toLowerCase().includes(kw) ||
                String("#" + j.id).includes(kw)
            );
        }

        if (!jobs.length) {
            box.innerHTML = `<div class="tk-empty">
                <div class="tk-empty-ic">${ic("zap")}</div>
                <div class="tk-empty-t">暂无匹配的备份 / 秒传任务</div>
                <div class="tk-empty-s">前往「备份计划」创建定时备份，或在「云盘文件」选择 Google Drive 文件发起跨云秒传。</div>
            </div>`;
            return;
        }

        box.innerHTML = `<div class="tk-jobs-list">${jobs.map((j) => renderOneJobCard(j, transfersByJob.get(Number(j.id)))).join("")}</div>`;
        if (T.openJobId) renderJobInlineDetail(false);
    }

    function renderOneJobCard(j, liveRate) {
        const sm = jobStateBadge(j);
        const isActive = ACTIVE_JOB_STATES.has(j.state);
        const opts = j.options || {};
        const isSync = opts.sync_mode === "sync";
        const isUploadMode = opts.transfer_mode === "rapid_then_upload";
        const confLbl = opts.conflict === "skip" ? "跳过" : (opts.conflict === "rename" ? "改名" : "覆盖");
        const maps = j.target_mappings_list || [];
        const nUploaded = Number(j.n_uploaded || 0);
        const nRapidOk = Math.max(0, Number(j.n_ok || 0) - nUploaded);
        const bytesUp = Number(j.bytes_uploaded || 0) || (nUploaded > 0 && nRapidOk === 0 ? Number(j.bytes_ok || 0) : 0);
        const nUploading = Number(j.n_uploading || 0);
        const nNeedUp = Number(j.n_need_upload || 0);
        const nQuotaDef = Number(j.n_quota_deferred || 0);
        const nUncertain = Number(j.n_uncertain || 0);

        const seg = jobSegBarInner(j);
        const segBar = `<div class="rp-segbar" data-tkjbar="${j.id}"${seg.title ? ` title="${esc(seg.title)}"` : ""}>${seg.html}</div>`;

        const liveHtml = `<span data-tkjrate="${j.id}">${liveRate && (liveRate.dl > 0 || liveRate.up > 0 || liveRate.cnt > 0)
            ? `<span class="spd-group">
                ${renderRatePill(j.src_kind || "gdrive", liveRate.dl, { dir: "dl" })}
                ${renderRatePill(j.dst_kind || "115", liveRate.up, { dir: "up" })}
                <span class="hint mono" style="font-size:11px">(${liveRate.cnt} 文件)</span>
               </span>`
            : ""}</span>`;

        const syncInner = jobSyncBarInner(j);
        const syncBarHtml = `<div class="rp-sync-bar" data-tkjsync="${j.id}"${syncInner ? "" : ' style="display:none"'}>${syncInner}</div>`;
        const aObj = jobActsHtml(j);
        const isDet = Number(T.openJobId) === Number(j.id);
        const dInfo = jobDurationInfo(j, isActive);

        return `<div class="card rp-card tk-job-card ${isActive ? "active" : ""}" data-tkjcard="${j.id}">
            <div class="rp-card-h">
                <div class="rp-card-title">
                    <span class="mono hint">#${j.id}</span>
                    <b>${esc(j.drive_name || "Google Drive")}</b>
                    <span class="hint">→</span>
                    <span class="rp-dst" title="${esc(j.dst_path || j.dst_cid)}">${esc(j.dst_path || j.dst_cid)}</span>
                    ${jobTransferBadgesHtml(j)}
                    <span class="hint" style="font-size:11.5px">${opts.concurrency || 4} 线程 · 同名${esc(confLbl)}</span>
                    ${maps.length ? `<span class="badge b-green">Emby: ${esc(maps.join(","))}</span>` : ""}
                </div>
                <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
                    ${liveHtml}
                    <span class="badge ${sm.cls}" data-tkjbadge="${j.id}">${esc(sm.lbl)}</span>
                    <span class="mono hint" style="font-size:11.5px${dInfo.text ? "" : ";display:none"}" data-tkjdur="${j.id}" title="${esc(dInfo.tip)}">${esc(dInfo.text)}</span>
                    <span class="mono hint" style="font-size:11.5px">${fmtShortTs(j.started_at || j.created_at)}</span>
                </div>
            </div>
            ${segBar}
            <div class="rp-stats" data-tkjstat="${j.id}">${jobStatsHtml(j)}</div>
            ${syncBarHtml}
            <div class="rp-err" data-tkjerr="${j.id}"${j.error ? "" : ' style="display:none"'}>${esc(j.error || "")}</div>
            <div class="rp-acts" data-tkjacts="${j.id}" data-actsig="${esc(aObj.sig)}">${aObj.html}</div>
            ${isDet ? `<div class="rp-detail tk-inline-detail" id="tkJobDetailBox"></div>` : ""}
        </div>`;
    }

    function renderJobInlineDetail(inPlace) {
        const box = $("#tkJobDetailBox");
        if (!box) return;
        const transfersMap = new Map();
        for (const tr of ((T.overview && T.overview.transfers) || [])) {
            transfersMap.set(Number(tr.item_id), tr);
        }
        const rowsHtml = T.jobDetailItems.length
            ? T.jobDetailItems.map((it) => {
                const [lbl, cls] = ITEM_STATE_META[it.state] || [it.state, "b-gray"];
                const viaTag = it.state === "ok"
                    ? (it.via === "upload" ? `<span class="badge b-blue" style="font-size:10px">实体上传</span>` : `<span class="badge b-green" style="font-size:10px">秒传</span>`)
                    : "";
                const lv = transfersMap.get(Number(it.id));
                let liveSub = "";
                if (lv) {
                    const sz = Math.max(1, Number(lv.size || it.size || 0));
                    const upB = Number(lv.up_bytes ?? lv.bytes_done ?? 0);
                    const upPct = Math.min(100, Number(lv.up_pct ?? ((upB / sz) * 100)));
                    liveSub = `${renderRatePill(lv.src_kind || "gdrive", lv.dl_bps, { dir: "dl", buffered: !!lv.dl_buffered })} ${renderRatePill(lv.dst_kind || "115", lv.up_bps, { dir: "up" })} · ${fmtBytes(upB)}/${fmtBytes(sz)} (${upPct.toFixed(1)}%)`;
                } else if (it.state === "uploading" && Number(it.size || 0) > 0) {
                    const p = Math.min(100, Math.round((Number(it.bytes_sent || 0) / Number(it.size)) * 100));
                    liveSub = `${fmtBytes(it.bytes_sent || 0)}/${fmtBytes(it.size)} (${p}%)`;
                }
                const defTxt = (it.state === "quota_deferred" && Number(it.defer_until || 0) > 0)
                    ? ` · 约 ${fmtCountdown(it.defer_until)} 后自动续传`
                    : "";
                const fullP = (it.rel_dir ? it.rel_dir + "/" : "") + it.name;
                return `<div class="rp-it-row">
                    <div class="rp-it-main">
                        <div class="rp-it-name mono" title="${esc(fullP)}">${esc(fullP)}</div>
                        <div class="rp-it-sub">${fmtBytes(it.size)}${liveSub ? ` · ${liveSub}` : ""}${it.reason && !lv ? ` · ${esc(it.reason)}` : ""}${esc(defTxt)}</div>
                    </div>
                    <div style="display:flex;align-items:center;gap:4px;flex:none">
                        ${viaTag}
                        <span class="badge ${cls}">${esc(lbl)}</span>
                    </div>
                </div>`;
            }).join("")
            : `<div class="hint" style="text-align:center;padding:18px 0">当前筛选下无明细记录</div>`;

        const totalPages = Math.max(1, Math.ceil(T.jobDetailTotal / 50));
        const oj = ((T.overview && T.overview.jobs) || []).find((x) => Number(x.id) === Number(T.openJobId));
        if (inPlace) {
            const listEl = $("#tkJobDetailList");
            const pgEl = $("#tkJobDetailPg");
            if (listEl && pgEl) {
                updateJobDetailTabsInPlace(oj);
                listEl.innerHTML = rowsHtml;
                pgEl.innerHTML = `<span class="hint">共 ${fmtNum(T.jobDetailTotal)} 条 · 第 ${T.jobDetailPage}/${totalPages} 页</span>
                    <div style="display:flex;gap:6px">
                        <button class="btn btn-ghost btn-xs" type="button" id="tkJdPrev" ${T.jobDetailPage <= 1 ? "disabled" : ""}>上一页</button>
                        <button class="btn btn-ghost btn-xs" type="button" id="tkJdNext" ${T.jobDetailPage >= totalPages ? "disabled" : ""}>下一页</button>
                    </div>`;
                bindJobDetailPager(totalPages);
                return;
            }
        }
        const nRapidOk = oj ? Math.max(0, Number(oj.n_ok || 0) - Number(oj.n_uploaded || 0)) : 0;
        const nFailTot = oj ? (Number(oj.n_failed || 0) + Number(oj.n_uncertain || 0)) : 0;
        const cntOf = (n) => (oj && n > 0 ? ` <span class="mono" style="opacity:.78">${fmtNum(n)}</span>` : "");
        const tabs = [
            ["all", "全部", oj ? Number(oj.n_total || 0) : 0],
            ["uploading", "正在上传", oj ? Number(oj.n_uploading || 0) : 0],
            ["need_upload", "待实体上传", oj ? Number(oj.n_need_upload || 0) : 0],
            ["quota_deferred", "配额延后", oj ? Number(oj.n_quota_deferred || 0) : 0],
            ["rapid_ok", "秒传成功", nRapidOk],
            ["uploaded_ok", "实体上传完成", oj ? Number(oj.n_uploaded || 0) : 0],
            ["exists", "已存在", oj ? Number(oj.n_exists || 0) : 0],
            ["miss", "未命中", oj ? Number(oj.n_miss || 0) : 0],
            ["failed", "失败", nFailTot],
        ];
        box.innerHTML = `
            <div class="rp-det-tabs">
                ${tabs.map(([k, l, cnt]) => `<button type="button" class="${T.jobDetailState === k ? "on" : ""}" data-tkjdst="${k}">${l}${cntOf(cnt)}</button>`).join("")}
            </div>
            <div class="rp-det-search">
                <input class="input" id="tkJdSearch" placeholder="按文件名、目录或原因筛选…" value="${esc(T.jobDetailQ)}">
            </div>
            <div class="rp-det-list tk-det-list" id="tkJobDetailList">${rowsHtml}</div>
            <div class="rp-det-pg" id="tkJobDetailPg">
                <span class="hint">共 ${fmtNum(T.jobDetailTotal)} 条 · 第 ${T.jobDetailPage}/${totalPages} 页</span>
                <div style="display:flex;gap:6px">
                    <button class="btn btn-ghost btn-xs" type="button" id="tkJdPrev" ${T.jobDetailPage <= 1 ? "disabled" : ""}>上一页</button>
                    <button class="btn btn-ghost btn-xs" type="button" id="tkJdNext" ${T.jobDetailPage >= totalPages ? "disabled" : ""}>下一页</button>
                </div>
            </div>`;
        bindJobDetailEvents(totalPages);
    }

    function bindJobDetailPager(totalPages) {
        const bp = $("#tkJdPrev"), bn = $("#tkJdNext");
        if (bp) bp.onclick = () => { if (T.jobDetailPage > 1) { T.jobDetailPage--; loadJobInlineItems({ inPlace: true }).catch(() => {}); } };
        if (bn) bn.onclick = () => { if (T.jobDetailPage < totalPages) { T.jobDetailPage++; loadJobInlineItems({ inPlace: true }).catch(() => {}); } };
    }

    function bindJobDetailEvents(totalPages) {
        const box = $("#tkJobDetailBox");
        if (!box) return;
        $$("[data-tkjdst]", box).forEach((b) => {
            b.onclick = () => {
                // 0ms 乐观高亮切换，命中本地缓存直接 0ms 瞬切无网络等待
                T.jobDetailState = b.dataset.tkjdst;
                T.jobDetailPage = 1;
                $$("[data-tkjdst]", box).forEach((x) => x.classList.toggle("on", x === b));
                loadJobInlineItems({ inPlace: true }).catch(() => {});
            };
        });
        const si = $("#tkJdSearch");
        if (si) {
            let tm = null;
            si.oninput = () => {
                clearTimeout(tm);
                const ent = T.jobDetailCache.get(Number(T.openJobId));
                if (ent && ent.full) {
                    T.jobDetailQ = si.value.trim();
                    T.jobDetailPage = 1;
                    applyLocalJobDetailSlice(ent.items, true);
                    return;
                }
                tm = setTimeout(() => {
                    T.jobDetailQ = si.value.trim();
                    T.jobDetailPage = 1;
                    loadJobInlineItems({ inPlace: true }).catch(() => {});
                }, 220);
            };
        }
        bindJobDetailPager(totalPages);
    }

    // ============================================================ 跨任务文件明细表格（待传 / 历史）
    function renderCrossItemsTable(box) {
        const data = T.itemsData || { total: 0, items: [] };
        const items = data.items || [];
        const total = Number(data.total || 0);
        const totalPages = Math.max(1, Math.ceil(total / 60));
        const transfersMap = new Map();
        for (const tr of ((T.overview && T.overview.transfers) || [])) {
            transfersMap.set(Number(tr.item_id), tr);
        }

        if (!items.length) {
            box.innerHTML = `<div class="tk-empty">
                <div class="tk-empty-ic">${ic(T.tab === "queue" ? "clock" : "checkc")}</div>
                <div class="tk-empty-t">${T.tab === "queue" ? "当前没有待上传或配额延后的文件" : "暂无历史传输记录"}</div>
                <div class="tk-empty-s">可调整上方任务或状态筛选条件查看更多记录。</div>
            </div>`;
            return;
        }

        const jobById = new Map(((T.overview && T.overview.jobs) || []).map((j) => [Number(j.id), j]));
        const rows = items.map((it) => {
            const [lbl, cls] = ITEM_STATE_META[it.state] || [it.state, "b-gray"];
            const viaTag = it.state === "ok"
                ? (it.via === "upload" ? `<span class="badge b-blue">实体传输</span>` : `<span class="badge b-green">秒传</span>`)
                : (it.state === "uploading" ? `<span class="badge b-blue">实传中</span>` : `<span class="hint">-</span>`);
            const lv = transfersMap.get(Number(it.id));
            let detailLine = it.reason || "";
            if (lv) {
                const sz = Math.max(1, Number(lv.size || it.size || 0));
                const upB = Number(lv.up_bytes ?? lv.bytes_done ?? 0);
                const upPct = Math.min(100, Number(lv.up_pct ?? ((upB / sz) * 100)));
                detailLine = `<span class="spd-group">${renderRatePill(lv.src_kind || "gdrive", lv.dl_bps, { dir: "dl", buffered: !!lv.dl_buffered })}${renderRatePill(lv.dst_kind || "115", lv.up_bps, { dir: "up" })}</span> <span>${fmtBytes(upB)}/${fmtBytes(sz)} (${upPct.toFixed(1)}%)</span>`;
            } else {
                const defTxt = (it.state === "quota_deferred" && Number(it.defer_until || 0) > 0)
                    ? `（约 ${fmtCountdown(it.defer_until)} 后自动续传）`
                    : "";
                detailLine = esc((it.reason || "") + defTxt);
            }
            const fullP = (it.rel_dir ? it.rel_dir + "/" : "") + it.name;
            const jObj = jobById.get(Number(it.job_id));
            const jSt = jObj ? jObj.state : "";
            const isAct = ACTIVE_JOB_STATES.has(jSt);
            const rowActs = [];
            if (isAct && jSt !== "cancelling") {
                rowActs.push(`<button class="btn btn-ghost btn-xs" type="button" data-tkact="pause" data-jid="${it.job_id}">暂停</button>`);
                rowActs.push(`<button class="btn btn-soft-danger btn-xs" type="button" data-tkact="cancel" data-jid="${it.job_id}">终止</button>`);
            } else if (jSt === "paused") {
                rowActs.push(`<button class="btn btn-primary btn-xs" type="button" data-tkact="resume" data-jid="${it.job_id}">继续</button>`);
                rowActs.push(`<button class="btn btn-soft-danger btn-xs" type="button" data-tkact="cancel" data-jid="${it.job_id}">终止</button>`);
            } else if (!isAct && (it.state === "failed" || it.state === "uncertain")) {
                rowActs.push(`<button class="btn btn-primary btn-xs" type="button" data-tkact="retry_failed" data-jid="${it.job_id}">重试失败</button>`);
            } else if (!isAct && it.state === "miss") {
                rowActs.push(`<button class="btn btn-ghost btn-xs" type="button" data-tkact="retry_miss" data-jid="${it.job_id}">重试未命中</button>`);
            }
            rowActs.push(`<button class="btn btn-ghost btn-xs" type="button" data-tkopenjob="${it.job_id}">明细</button>`);
            return `<tr class="${it.state === "uploading" ? "tk-row-live" : ""}">
                <td class="tk-col-file">
                    <div class="tk-fn" title="${esc(fullP)}">${esc(it.name)}</div>
                    <div class="tk-sub mono" title="${esc(it.rel_dir || "/")}">${esc(it.rel_dir || "/")}</div>
                </td>
                <td class="num mono nowrap">${fmtBytes(it.size)}</td>
                <td class="tk-col-src">
                    <div class="tk-src-j"><button type="button" class="link-btn mono" data-tkopenjob="${it.job_id}">#${it.job_id}</button> <span>${esc(it.drive_name || "GD")}</span></div>
                    <div class="tk-sub mono" title="${esc(it.dst_path || "")}">→ ${esc(it.dst_path || "/")}</div>
                </td>
                <td class="nowrap">${viaTag}</td>
                <td class="tk-col-reason">
                    <span class="badge ${cls}">${esc(lbl)}</span>
                    ${detailLine ? `<div class="tk-sub mono" style="margin-top:3px">${detailLine}</div>` : ""}
                </td>
                <td class="mono hint nowrap">${fmtShortTs(it.updated_at)}</td>
                <td class="nowrap"><div style="display:inline-flex;gap:5px;align-items:center">${rowActs.join("")}</div></td>
            </tr>`;
        }).join("");

        box.innerHTML = `<div class="tbl-wrap tk-tbl-wrap">
            <table class="tbl tk-tbl">
                <thead>
                    <tr>
                        <th>文件与路径</th>
                        <th class="num">大小</th>
                        <th>来源任务</th>
                        <th>方式</th>
                        <th>状态与说明</th>
                        <th>更新时间</th>
                        <th>操作</th>
                    </tr>
                </thead>
                <tbody>${rows}</tbody>
            </table>
        </div>
        <div class="tk-pager">
            <span class="hint">共 ${fmtNum(total)} 条 · 第 ${T.itemsPage}/${totalPages} 页</span>
            <div style="display:flex;gap:6px">
                <button class="btn btn-ghost btn-xs" type="button" id="tkPgPrev" ${T.itemsPage <= 1 ? "disabled" : ""}>上一页</button>
                <button class="btn btn-ghost btn-xs" type="button" id="tkPgNext" ${T.itemsPage >= totalPages ? "disabled" : ""}>下一页</button>
            </div>
        </div>`;

        const bp = $("#tkPgPrev"), bn = $("#tkPgNext");
        if (bp) bp.onclick = () => { if (T.itemsPage > 1) { T.itemsPage--; loadCrossItems().catch(() => {}); } };
        if (bn) bn.onclick = () => { if (T.itemsPage < totalPages) { T.itemsPage++; loadCrossItems().catch(() => {}); } };
    }

    // ============================================================ 事件绑定
    function bindTasks() {
        const kpi = $("#tkKpiGrid");
        if (kpi) {
            kpi.addEventListener("click", (ev) => {
                const btn = ev.target.closest("[data-tktab]");
                if (!btn) return;
                const nt = btn.dataset.tktab;
                if (T.tab === nt) return;
                T.tab = nt;
                T.itemsPage = 1;
                T.filterState = "all";
                renderKpiCards();
                syncFilterBar();
                if (T.tab === "queue" || T.tab === "history") loadCrossItems().catch(() => {});
                else renderBody();
            });
        }

        const intSel = $("#tkIntervalSel");
        if (intSel) {
            intSel.onchange = () => {
                T.intervalMs = Math.max(1000, Number(intSel.value || 2000));
                restartTimer();
            };
        }
        const pauseBtn = $("#tkPausePollBtn");
        if (pauseBtn) {
            pauseBtn.onclick = () => {
                T.paused = !T.paused;
                renderHeaderRates();
                if (T.paused) stopTimer();
                else { refreshAll().catch(() => {}); restartTimer(); }
            };
        }
        const refBtn = $("#tkRefreshNowBtn");
        if (refBtn) {
            refBtn.onclick = () => refreshAll().catch((e) => toast(e.message, "err"));
        }

        const qInp = $("#tkSearchInp");
        if (qInp) {
            qInp.oninput = () => {
                clearTimeout(T.searchTimer);
                T.searchTimer = setTimeout(() => {
                    T.q = qInp.value.trim();
                    T.itemsPage = 1;
                    if (T.tab === "queue" || T.tab === "history") loadCrossItems().catch(() => {});
                    else renderBody();
                }, 200);
            };
        }
        const jSel = $("#tkFilterJob");
        if (jSel) {
            jSel.onchange = () => {
                T.filterJobId = Number(jSel.value || 0);
                T.itemsPage = 1;
                if (T.tab === "queue" || T.tab === "history") loadCrossItems().catch(() => {});
                else renderBody();
            };
        }
        const sSel = $("#tkFilterState");
        if (sSel) {
            sSel.onchange = () => {
                T.filterState = sSel.value || "all";
                T.itemsPage = 1;
                if (T.tab === "queue" || T.tab === "history") loadCrossItems().catch(() => {});
                else renderBody();
            };
        }

        const content = $("#tkContent");
        if (content) {
            content.addEventListener("click", async (ev) => {
                const oj = ev.target.closest("[data-tkopenjob]");
                if (oj) {
                    const jid = Number(oj.dataset.tkopenjob || 0);
                    if (jid > 0) {
                        T.tab = "jobs";
                        T.openJobId = jid;
                        T.jobDetailState = "all";
                        T.jobDetailQ = "";
                        T.jobDetailPage = 1;
                        renderKpiCards();
                        syncFilterBar();
                        renderBody();
                        loadJobInlineItems().catch(() => {});
                    }
                    return;
                }

                const actBtn = ev.target.closest("[data-tkact]");
                if (!actBtn) return;
                const act = actBtn.dataset.tkact;
                const jid = Number(actBtn.dataset.jid || 0);
                if (!jid) return;
                try {
                    if (act === "detail") {
                        if (T.openJobId === jid) {
                            T.openJobId = 0;
                            renderBody();
                        } else {
                            T.openJobId = jid;
                            T.jobDetailState = "all";
                            T.jobDetailQ = "";
                            T.jobDetailPage = 1;
                            renderBody();
                            await loadJobInlineItems();
                        }
                        return;
                    }
                    if (act === "cancel") {
                        const ok = await confirmDlg(`终止任务 #${jid}`, "确定终止该跨云传输任务？已入库的文件保留，正在上传的分片会话将自动清理。", { danger: true, ok: "终止任务" });
                        if (!ok) return;
                        await api(`/api/rapid/jobs/${jid}/cancel`, { body: {} });
                        toast(`已发送终止指令给任务 #${jid}`, "info");
                    } else if (act === "pause") {
                        await api(`/api/rapid/jobs/${jid}/pause`, { body: {} });
                        toast(`已暂停任务 #${jid}（分片断点已保留）`, "info");
                    } else if (act === "resume") {
                        await api(`/api/rapid/jobs/${jid}/resume`, { body: {} });
                        toast(`任务 #${jid} 已重新入队续跑`, "ok");
                    } else if (act === "retry_failed" || act === "retry_miss") {
                        const r = await api(`/api/rapid/jobs/${jid}/${act}`, { body: {} });
                        toast(`已重置 ${r.requeued || 0} 个文件并重新排队`, "ok");
                    } else if (act === "delete") {
                        const ok = await confirmDlg(`删除任务 #${jid}`, "仅删除任务历史记录与明细，不会删除 115 云端已成功的文件。", { danger: true, ok: "删除记录" });
                        if (!ok) return;
                        await api(`/api/rapid/jobs/${jid}`, { method: "DELETE" });
                        if (T.openJobId === jid) T.openJobId = 0;
                        toast(`已删除任务 #${jid}`, "ok");
                    }
                    await refreshAll();
                } catch (e) {
                    toast(e.message, "err");
                }
            });
        }
    }

    async function prewarm() {
        if (T.overview || T.ovInFlight) return;
        try {
            const ov = await api("/api/tasks/overview?limit=40");
            if (!T.overview) {
                T.overview = ov;
                updateNavBadge(ov);
            }
        } catch (_) {}
    }

    bindTasks();
    window.HubTasks = {
        load,
        onLeave,
        prewarm,
        refresh: () => refreshAll(),
        openJob: (jid) => go(`tasks/${jid}`),
        openTab: (tab) => go(`tasks/${tab}`),
    };
    // 兜底：若页面刷新时初始 hash 已指向 #tasks（app.js 先于本脚本执行），加载完毕立即触发首屏拉取
    if (location.hash.startsWith("#tasks")) {
        load(location.hash.slice(1).split("/").slice(1)).catch((e) => toast(e.message, "err"));
    }
})();
