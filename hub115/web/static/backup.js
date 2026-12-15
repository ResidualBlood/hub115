/* hub115 备份计划页面（GD -> 115 秒传优先 + OSS 实体上传兜底 + 滚动 24h 800GB 熔断配额仪表盘） */
(function () {
    "use strict";
    const H = window.Hub;
    if (!H) return;
    const { $, $$, esc, ic, api, toast, confirmDlg, fmtBytes, fmtNum, fmtShortTs, go } = H;

    const B = {
        quota: null,
        limits: null,
        rules: [],
        transfers: [],
        liveSummary: null,
        activeJobs: [],
        drives: [],
        shortcuts: null,
        pollTimer: null,
        tickTimer: null,
        active: false,
        speedMap: new Map(), // item_id -> { ts, bytes, mbps }

        // 规则弹窗状态
        editRuleId: null,
        gdDriveId: 0,
        gdCorpus: "my_drive",
        gdSharedDriveId: "",
        gdFolderId: "root",
        gdPath: [{ id: "root", name: "我的云端硬盘" }],
        gdSpaces: [],
        dstCid: "0",
        dstPath: [],
        dstPage: 1,
        dstTotal: 0,
        dstScope: null,
        cronTimer: null,
    };

    function fmtDecGb(bytes) {
        return (Number(bytes || 0) / 1e9).toFixed(2) + " GB";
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

    function fmtNextTs(ts) {
        ts = Number(ts || 0);
        if (!ts) return "仅手动";
        const d = new Date(ts * 1000);
        if (isNaN(d.getTime())) return "—";
        const p = (n) => String(n).padStart(2, "0");
        return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
    }

    // ============================================================ 页面加载与轮询
    async function load() {
        B.active = true;
        const [qRes, rRes, tRes, cRes] = await Promise.all([
            api("/api/backup/quota"),
            api("/api/backup/rules"),
            api("/api/backup/transfers"),
            api("/api/clouds").catch(() => ({ drives: [] })),
        ]);
        if (!B.active) return;
        B.quota = qRes;
        B.limits = qRes.limits || B.limits;
        B.rules = rRes.rules || [];
        B.transfers = tRes.transfers || [];
        B.liveSummary = tRes.live_summary || null;
        B.activeJobs = tRes.active_jobs || [];
        B.drives = cRes.drives || [];

        renderQuota();
        renderLimitsBar();
        renderActiveTransfers();
        renderRules();
        startTimers();
    }

    async function pollLive() {
        if (document.hidden) return;
        try {
            const [tRes, rRes] = await Promise.all([
                api("/api/backup/transfers"),
                api("/api/backup/rules"),
            ]);
            B.transfers = tRes.transfers || [];
            B.liveSummary = tRes.live_summary || null;
            B.activeJobs = tRes.active_jobs || [];
            if (tRes.quota) {
                B.quota = Object.assign({}, B.quota || {}, tRes.quota);
            }
            B.rules = rRes.rules || [];
            renderQuota();
            renderActiveTransfers();
            renderRules();
        } catch (_) {}
    }

    function startTimers() {
        stopTimers();
        B.pollTimer = setInterval(pollLive, 2500);
        B.tickTimer = setInterval(() => {
            if (document.hidden) return;
            updateCountdownsInPlace();
        }, 1000);
    }

    function stopTimers() {
        if (B.pollTimer) { clearInterval(B.pollTimer); B.pollTimer = null; }
        if (B.tickTimer) { clearInterval(B.tickTimer); B.tickTimer = null; }
    }

    function onLeave() {
        B.active = false;
        stopTimers();
    }

    function updateCountdownsInPlace() {
        if (B.quota && Number(B.quota.next_release_at || 0) > 0) {
            const el = $("#bkQuotaRelease");
            if (el) {
                const relGb = (Number(B.quota.next_release_bytes || 0) / 1e9).toFixed(2);
                el.innerHTML = `最早配额释放：<b>${esc(fmtCountdown(B.quota.next_release_at))}</b> 后释放约 <b>${relGb} GB</b>`;
            }
        }
        $$("[data-bkcd]").forEach((sp) => {
            const ts = Number(sp.dataset.bkcd || 0);
            if (ts > 0) sp.textContent = "等待配额 " + fmtCountdown(ts);
        });
    }

    // ============================================================ 1. 24h 配额仪表盘渲染
    function renderQuota() {
        const q = B.quota;
        if (!q) return;
        const lim = Math.max(1, Number(q.limit_bytes || 750e9));
        const used = Math.max(0, Number(q.used_bytes || 0));
        const res = Math.max(0, Number(q.reserved_bytes || 0));
        const rem = Math.max(0, Number(q.remaining_bytes || 0));
        const usedPct = Math.min(100, (used / lim) * 100);
        const resPct = Math.min(100 - usedPct, (res / lim) * 100);
        const totPct = Math.min(100, Number(q.pct || (usedPct + resPct)));

        const pctEl = $("#bkQuotaPct");
        pctEl.textContent = totPct.toFixed(1) + "%";
        pctEl.className = "badge " + (totPct >= 95 ? "b-red" : totPct >= 80 ? "b-amber" : "b-green");

        const resSeg = res > 0 ? ` + 预占 <b style="color:var(--primary-2)">${fmtDecGb(res)}</b>` : "";
        $("#bkQuotaBig").innerHTML = `已用 <b>${fmtDecGb(used)}</b>${resSeg} / 上限 <b>${(lim / 1e9).toFixed(0)} GB</b>（剩余 <b>${fmtDecGb(rem)}</b>）`;

        const relEl = $("#bkQuotaRelease");
        if (Number(q.next_release_at || 0) > 0 && used > 0) {
            const relGb = (Number(q.next_release_bytes || 0) / 1e9).toFixed(2);
            relEl.innerHTML = `最早配额释放：<b>${esc(fmtCountdown(q.next_release_at))}</b> 后释放约 <b>${relGb} GB</b>`;
        } else {
            relEl.textContent = "秒传命中不消耗配额 · 115 超过 800 GB/24h 将封禁上传 5 天";
        }

        const bu = $("#bkBarUsed");
        const br = $("#bkBarRes");
        bu.style.width = usedPct.toFixed(2) + "%";
        bu.className = "bk-m-used" + (totPct >= 95 ? " crit" : totPct >= 80 ? " warn" : "");
        br.style.width = resPct.toFixed(2) + "%";

        const hrs = q.hourly_24 || [];
        const peak = hrs.reduce((m, h) => Math.max(m, Number(h.bytes || 0)), 0);
        $("#bkHourlyPeak").textContent = peak > 0 ? `峰值 ${fmtDecGb(peak)}/h` : "近 24 小时无实体上传消耗";
        const chart = $("#bkHourlyChart");
        if (!hrs.length) {
            chart.innerHTML = "";
            return;
        }
        const denom = Math.max(peak, 1e9);
        chart.innerHTML = hrs.map((h, idx) => {
            const b = Number(h.bytes || 0);
            const pctH = b > 0 ? Math.max(8, Math.round((b / denom) * 100)) : 2;
            const showLbl = idx % 4 === 0 || idx === hrs.length - 1;
            return `<div class="bk-hb" title="${esc(h.label)} · ${fmtDecGb(b)}">
                <div class="bk-hb-track"><i class="${b > 0 ? "on" : ""}" style="height:${pctH}%"></i></div>
                <span class="bk-hb-lbl">${showLbl ? esc(h.label.slice(0, 2)) : ""}</span>
            </div>`;
        }).join("");
    }

    // ============================================================ 2. 资源限制条
    function renderLimitsBar() {
        const l = B.limits;
        if (!l) return;
        const bwTxt = Number(l.bwlimit_mbps || 0) > 0 ? `${Number(l.bwlimit_mbps)} MB/s` : "不限";
        $("#bkLimitsSummary").innerHTML =
            `24h 上限 <b>${Number(l.daily_limit_gb || 750).toFixed(0)} GB</b> · ` +
            `同时上传文件 <b>${l.max_files}/5</b> · 单文件 <b>${l.lanes_per_file}</b> 通道 · ` +
            `115 上传连接 ≤ <b>${l.max_threads}</b> · 分片 <b>${l.part_size_mb} MiB</b> · 限速 <b>${esc(bwTxt)}</b>`;
    }

    // ============================================================ 3. 实时活跃实体传输区（双向：GD 图标下载 + 115 图标上传）
    const GD_MINI_SVG = `<svg class="spd-ic" viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M8.6 3.5h6.8l6.3 11H14.9L8.6 3.5Z" fill="#fbbc04"/><path d="M2.3 14.5 8.6 3.5l3.4 5.9-6.3 11-3.4-5.9Z" fill="#34a853"/><path d="M5.7 20.4h12.6l3.4-5.9H9.1l-3.4 5.9Z" fill="#4285f4"/></svg>`;
    const P115_MINI_IMG = `<img class="spd-ic" src="/static/icon-115.svg?v=1" alt="115">`;
    const PHASE_BADGE = {
        verifying: `<span class="badge b-cyan" style="font-size:10px;padding:1px 6px">校验断点</span>`,
        completing: `<span class="badge b-amber" style="font-size:10px;padding:1px 6px">合并提交</span>`,
        init: `<span class="badge b-gray" style="font-size:10px;padding:1px 6px">初始化</span>`,
    };

    function fmtRateBps(bps) {
        const v = Number(bps || 0);
        if (v <= 0) return "0 MB/s";
        if (v >= 1048576) return (v / 1048576).toFixed(1) + " MB/s";
        if (v >= 1024) return (v / 1024).toFixed(0) + " KB/s";
        return v + " B/s";
    }

    function renderRatePill(kind, bps, opts) {
        const v = Number(bps || 0);
        const buffered = !!(opts && opts.buffered);
        if (kind === "gd") {
            if (v <= 0 && buffered) {
                return `<span class="spd-pill gd" title="Google Drive 已提前拉满内存分片缓冲，等待 115 上传消费">${GD_MINI_SVG}<b>缓冲满</b></span>`;
            }
            const idle = v <= 0 ? " idle" : "";
            return `<span class="spd-pill gd${idle}" title="Google Drive 实时下载速度">${GD_MINI_SVG}<span class="spd-arr">↓</span><b>${esc(fmtRateBps(v))}</b></span>`;
        }
        const idle = v <= 0 ? " idle" : "";
        return `<span class="spd-pill p115${idle}" title="115 实时上传速度">${P115_MINI_IMG}<span class="spd-arr">↑</span><b>${esc(fmtRateBps(v))}</b></span>`;
    }

    function renderActiveTransfers() {
        const wrap = $("#bkActiveWrap");
        const list = B.transfers || [];
        if (!list.length) {
            wrap.style.display = "none";
            B.speedMap.clear();
            return;
        }
        wrap.style.display = "";
        $("#bkActiveCnt").textContent = String(list.length);
        const now = Date.now();
        let sumDlBps = 0;
        let sumUpBps = 0;

        const html = list.map((t) => {
            const id = Number(t.item_id);
            const sz = Math.max(1, Number(t.size || 0));
            const upDone = Math.min(sz, Math.max(0, Number(t.up_bytes ?? t.bytes_done ?? 0)));
            const dlDone = Math.min(sz, Math.max(upDone, Number(t.dl_bytes ?? upDone)));
            const upPct = Math.min(100, Number(t.up_pct ?? ((upDone / sz) * 100)));
            const dlPct = Math.min(100, Math.max(upPct, Number(t.dl_pct ?? ((dlDone / sz) * 100))));

            let upBps = Number(t.up_bps ?? 0);
            const dlBps = Number(t.dl_bps ?? 0);
            if (!t.live) {
                const prev = B.speedMap.get(id);
                let mbps = prev ? prev.mbps : 0;
                if (prev && now > prev.ts + 500) {
                    const dt = (now - prev.ts) / 1000;
                    const db = upDone - prev.bytes;
                    if (db >= 0) {
                        const inst = (db / 1048576) / dt;
                        mbps = prev.mbps > 0 ? (prev.mbps * 0.6 + inst * 0.4) : inst;
                    }
                    B.speedMap.set(id, { ts: now, bytes: upDone, mbps });
                } else if (!prev) {
                    B.speedMap.set(id, { ts: now, bytes: upDone, mbps: 0 });
                }
                if (mbps > 0.01) upBps = Math.round(mbps * 1048576);
            }
            sumDlBps += dlBps;
            sumUpBps += upBps;

            const etaSec = Number(t.eta_sec || 0) || (upBps > 4096 ? Math.round((sz - upDone) / upBps) : 0);
            const etaStr = t.phase === "verifying"
                ? "校验断点…"
                : (t.phase === "completing"
                    ? "合并中…"
                    : (etaSec > 0
                        ? (etaSec >= 3600 ? `${Math.floor(etaSec / 3600)}h${Math.floor((etaSec % 3600) / 60)}m` : (etaSec >= 60 ? `${Math.floor(etaSec / 60)}m${etaSec % 60}s` : `${etaSec}s`))
                        : "计算中…"));
            const partsStr = t.total_parts ? `${t.done_parts || 0}/${t.total_parts}片` : "";
            const phaseTag = PHASE_BADGE[t.phase] || "";
            const laneTag = t.lanes ? `<span class="badge b-gray" style="font-size:10px;padding:1px 5px">${t.lanes}通道</span>` : "";
            return `<div class="bk-tr-row">
                <div class="bk-tr-top">
                    <div class="bk-tr-name" title="${esc((t.rel_dir ? t.rel_dir + "/" : "") + t.name)}">
                        <span class="mono hint">#${t.job_id}</span>
                        <b>${esc(t.name)}</b>
                        ${phaseTag}
                        ${laneTag}
                    </div>
                    <div class="bk-tr-meta mono">
                        <span class="spd-group">${renderRatePill("gd", dlBps, { buffered: !!t.dl_buffered })}${renderRatePill("115", upBps)}</span>
                        <span>${fmtBytes(upDone)} / ${fmtBytes(sz)} (${upPct.toFixed(1)}%)</span>
                        ${partsStr ? `<span class="hint">${esc(partsStr)}</span>` : ""}
                        <span class="hint">${t.phase === "verifying" || t.phase === "completing" ? esc(etaStr) : "ETA " + esc(etaStr)}</span>
                        <button class="btn btn-ghost btn-xs" type="button" data-bkjob="${t.job_id}">详情</button>
                    </div>
                </div>
                <div class="tk-dual-bar" title="浅蓝：GD 下载缓冲 (${dlPct.toFixed(1)}%) · 亮条：115 上传 (${upPct.toFixed(1)}%)">
                    <i class="b-dl" style="width:${dlPct.toFixed(1)}%"></i>
                    <i class="b-up" style="width:${upPct.toFixed(1)}%"></i>
                </div>
            </div>`;
        }).join("");

        const sumEl = $("#bkActiveSpeed");
        const effDl = Number((B.liveSummary && B.liveSummary.total_dl_bps) || sumDlBps);
        const effUp = Number((B.liveSummary && B.liveSummary.total_up_bps) || sumUpBps);
        $("#bkActiveList").innerHTML = html;
        if (effDl > 0 || effUp > 0) {
            sumEl.innerHTML = `<span class="spd-group">${renderRatePill("gd", effDl)}${renderRatePill("115", effUp)}</span>`;
        } else {
            sumEl.textContent = "分片准备中…";
        }
    }

    // ============================================================ 4. 备份规则卡片区
    function renderRules() {
        const grid = $("#bkRulesGrid");
        if (!B.rules.length) {
            grid.innerHTML = `<div class="card bk-empty">
                <div style="font-size:15px;font-weight:600;margin-bottom:6px">暂无持久化备份计划</div>
                <div class="hint" style="margin-bottom:14px">支持配置 Google Drive → 115 自动定时镜像备份：优先走 115 4.0 秒传，未命中自动流式分片上传，并受滚动 24h 配额硬熔断保护绝不超 800 GB。</div>
                <button class="btn btn-primary btn-sm" type="button" id="bkEmptyAddBtn">${ic("plus")}创建第一条备份计划</button>
            </div>`;
            const eb = $("#bkEmptyAddBtn");
            if (eb) eb.onclick = () => openRuleModal(null);
            return;
        }

        grid.innerHTML = B.rules.map((r) => {
            const aj = r.active_job || null;
            const lr = r.last_result || {};
            let stBadge = `<span class="badge b-gray">空闲</span>`;
            if (!r.enabled) {
                stBadge = `<span class="badge b-gray">已停用</span>`;
            }
            if (aj) {
                if (aj.state === "queued" && aj.wait_reason === "quota" && Number(aj.cooldown_until || 0) > 0) {
                    stBadge = `<span class="badge b-amber" data-bkcd="${aj.cooldown_until}">等待配额 ${fmtCountdown(aj.cooldown_until)}</span>`;
                } else if (aj.state === "scanning") {
                    stBadge = `<span class="badge b-blue">扫描目录…</span>`;
                } else if (aj.state === "running") {
                    stBadge = `<span class="badge b-blue">传输中 ${fmtNum(aj.n_done)}/${fmtNum(aj.n_total)}</span>`;
                } else if (aj.state === "waiting_sync") {
                    stBadge = `<span class="badge b-amber">等待全量同步</span>`;
                } else if (aj.state === "cancelling") {
                    stBadge = `<span class="badge b-amber">终止中…</span>`;
                } else {
                    stBadge = `<span class="badge b-blue">排队中</span>`;
                }
            } else if (lr.state === "failed") {
                stBadge = `<span class="badge b-red">上次出错</span>`;
            } else if (lr.state === "done" && r.enabled) {
                stBadge = `<span class="badge b-green">正常</span>`;
            }

            const isUp = r.transfer_mode === "rapid_then_upload";
            const isSync = r.sync_mode === "sync";
            const schedTxt = r.schedule_kind === "cron"
                ? `Cron: ${r.cron}`
                : (r.schedule_kind === "interval" ? `每 ${r.interval_min} 分钟` : "手动触发");
            const confLbl = r.conflict === "skip" ? "跳过" : (r.conflict === "rename" ? "改名" : "覆盖");
            const srcDisplay = r.src_path || ((r.src && r.src[0] && (r.src[0].name || r.src[0].id)) || "根目录");

            let sumHtml = `<div class="bk-r-sum hint">尚未运行过</div>`;
            const refJob = aj || (lr.job_id ? lr : null);
            if (refJob) {
                const nRapid = Math.max(0, Number(refJob.n_ok || 0) - Number(refJob.n_uploaded || 0));
                const nUp = Number(refJob.n_uploaded || 0);
                const bUp = Number(refJob.bytes_uploaded || 0);
                const nEx = Number(refJob.n_exists || 0);
                const nUploading = Number(refJob.n_uploading || 0);
                const nNeedUp = Number(refJob.n_need_upload || 0);
                const nQdef = Number(refJob.n_quota_deferred || 0);
                const nDef = Number(refJob.n_deferred || 0);
                const nMs = Number(refJob.n_miss || 0);
                const nFl = Number(refJob.n_failed || 0);
                const held = (refJob.sync_stats && refJob.sync_stats.prune_held) || "";
                sumHtml = `<div class="bk-r-sum">
                    <span>秒传 <b>${fmtNum(nRapid)}</b></span>
                    ${nUp ? `<span>实体上传 <b style="color:var(--primary-2)">${fmtNum(nUp)}</b> (${(bUp / 1e9).toFixed(2)} GB)</span>` : ""}
                    <span>已存在 <b>${fmtNum(nEx)}</b></span>
                    ${nUploading ? `<span style="color:#34d399">正在上传 <b>${fmtNum(nUploading)}</b></span>` : ""}
                    ${nNeedUp ? `<span style="color:var(--primary-2)">待上传 <b>${fmtNum(nNeedUp)}</b></span>` : ""}
                    ${nQdef ? `<span style="color:var(--warn)">配额延后 <b>${fmtNum(nQdef)}</b></span>` : ""}
                    ${(!nUploading && !nNeedUp && !nQdef && nDef) ? `<span style="color:var(--warn)">待传/延后 <b>${fmtNum(nDef)}</b></span>` : ""}
                    ${nMs ? `<span>未命中 <b>${fmtNum(nMs)}</b></span>` : ""}
                    ${nFl ? `<span style="color:var(--danger)">失败 <b>${fmtNum(nFl)}</b></span>` : ""}
                    ${r.last_run_at ? `<span class="mono hint" style="margin-left:auto">上次 ${fmtShortTs(r.last_run_at)}</span>` : ""}
                </div>${held ? `<div class="bk-r-held">⚠ ${esc(held)}</div>` : ""}`;
            }

            const viewJid = (aj && aj.id) || r.last_job_id || 0;
            return `<div class="card bk-rule-card ${aj ? "active" : ""} ${r.enabled ? "" : "disabled"}" data-bkrid="${r.id}">
                <div class="bk-r-head">
                    <div class="bk-r-title">
                        <span class="bk-r-dot ${aj ? "run" : (r.enabled ? "on" : "off")}"></span>
                        <b title="${esc(r.name)}">${esc(r.name)}</b>
                        ${stBadge}
                    </div>
                    <label class="switch" title="${r.enabled ? "停用定时计划" : "启用定时计划"}">
                        <input type="checkbox" data-bktog="${r.id}" ${r.enabled ? "checked" : ""}>
                        <i></i>
                    </label>
                </div>

                <div class="bk-r-route">
                    <div class="bk-r-ep"><span class="bk-r-tag gd">GD</span><span class="mono" title="${esc((r.drive_name || "") + ":" + srcDisplay)}">${esc(r.drive_name || ("#" + r.drive_id))} : ${esc(srcDisplay)}</span></div>
                    <div class="bk-r-arrow">↓</div>
                    <div class="bk-r-ep"><span class="bk-r-tag p115">115</span><span class="mono" title="${esc(r.dst_path)}">${esc(r.dst_path)}</span>${r.emby_mapping ? `<span class="badge b-green" style="margin-left:auto">Emby: ${esc(r.emby_mapping)}</span>` : ""}</div>
                </div>

                <div class="bk-r-tags">
                    <span class="badge ${isUp ? "b-blue" : "b-gray"}">${isUp ? "秒传+实体兜底" : "仅纯秒传"}</span>
                    <span class="badge ${isSync ? "b-cyan" : "b-gray"}">${isSync ? "镜像 sync" : "增量 copy"}</span>
                    <span class="badge b-gray">同名${esc(confLbl)}</span>
                    <span class="badge b-gray">${esc(schedTxt)}</span>
                    ${r.enabled && r.next_run_at ? `<span class="hint mono" style="margin-left:auto">下次 ${fmtNextTs(r.next_run_at)}</span>` : ""}
                </div>

                ${sumHtml}

                <div class="bk-r-acts">
                    <button class="btn btn-primary btn-xs" type="button" data-bkact="run" data-rid="${r.id}" ${aj ? "disabled" : ""}>${ic("play")}立即同步</button>
                    <button class="btn btn-ghost btn-xs" type="button" data-bkact="edit" data-rid="${r.id}">${ic("settings")}设置</button>
                    ${viewJid ? `<button class="btn btn-ghost btn-xs" type="button" data-bkjob="${viewJid}">${ic("eye")}查看任务 #${viewJid}</button>` : ""}
                    <button class="btn btn-soft-danger btn-xs" type="button" style="margin-left:auto" data-bkact="delete" data-rid="${r.id}" ${aj ? "disabled" : ""}>${ic("trash")}移除</button>
                </div>
            </div>`;
        }).join("");
    }

    // ============================================================ 资源限制弹窗
    function openLimitsModal() {
        const l = B.limits || {};
        $("#bkLimDailyGb").value = Number(l.daily_limit_gb || 750);
        $("#bkLimSlackMin").value = Number(l.window_slack_min ?? 30);
        $("#bkLimMaxFiles").value = Number(l.max_files || 3);
        $("#bkLimLanes").value = Number(l.lanes_per_file || 2);
        $("#bkLimMaxThreads").value = Number(l.max_threads || 10);
        $("#bkLimBw").value = Number(l.bwlimit_mbps || 0);
        $("#bkLimPartMb").value = Number(l.part_size_mb || 16);
        $("#bkLimBufMb").value = Number(l.buffer_budget_mb || 256);
        $("#bkLimitsModal").classList.add("show");
    }

    async function saveLimits() {
        const btn = $("#bkLimitsSaveBtn");
        btn.disabled = true;
        try {
            const res = await api("/api/backup/limits", {
                method: "PUT",
                body: {
                    daily_limit_gb: Number($("#bkLimDailyGb").value),
                    window_slack_min: Number($("#bkLimSlackMin").value),
                    max_files: Number($("#bkLimMaxFiles").value),
                    lanes_per_file: Number($("#bkLimLanes").value),
                    max_threads: Number($("#bkLimMaxThreads").value),
                    bwlimit_mbps: Number($("#bkLimBw").value),
                    part_size_mb: Number($("#bkLimPartMb").value),
                    buffer_budget_mb: Number($("#bkLimBufMb").value),
                },
            });
            B.limits = res.limits;
            $("#bkLimitsModal").classList.remove("show");
            toast("备份资源限制已保存（运行中的上传任务 2 秒内自动热生效）", "ok");
            await load();
        } catch (e) {
            toast(e.message, "err");
        } finally {
            btn.disabled = false;
        }
    }

    // ============================================================ 手动校准弹窗
    function openAdjustModal() {
        $("#bkAdjGb").value = "";
        $("#bkAdjHours").value = "1";
        $("#bkAdjNote").value = "";
        const list = (B.quota && B.quota.recent_adjusts) || [];
        $("#bkAdjustList").innerHTML = list.length
            ? list.map((a) => `<div class="bk-adj-row">
                <span class="mono"><b>+${(Number(a.bytes || 0) / 1e9).toFixed(2)} GB</b> (${Number(a.hours_ago || 0)}h 前)</span>
                <span class="hint" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(a.note || "手动校准")} · ${fmtShortTs(a.created_at)}</span>
            </div>`).join("")
            : `<div class="hint" style="padding:8px 0">暂无手动校准记录</div>`;
        $("#bkAdjustModal").classList.add("show");
    }

    async function saveAdjust() {
        const gb = Number($("#bkAdjGb").value || 0);
        if (!(gb > 0)) { toast("请输入大于 0 的 GB 数值", "err"); return; }
        const btn = $("#bkAdjustSaveBtn");
        btn.disabled = true;
        try {
            const res = await api("/api/backup/quota/adjust", {
                body: {
                    gb,
                    hours_ago: Number($("#bkAdjHours").value || 0),
                    note: $("#bkAdjNote").value.trim(),
                },
            });
            B.quota = res;
            $("#bkAdjustModal").classList.remove("show");
            toast(`已记入 +${gb} GB 到 24h 上传配额`, "ok");
            renderQuota();
        } catch (e) {
            toast(e.message, "err");
        } finally {
            btn.disabled = false;
        }
    }

    // ============================================================ 新建 / 编辑备份规则弹窗
    function setSegVal(segId, attr, val) {
        const seg = $(segId);
        if (!seg) return;
        seg.dataset.val = val;
        $$(`${segId} button`).forEach((b) => b.classList.toggle("on", b.dataset[attr] === val));
        updateRuleSyncWarn();
    }

    function updateRuleSchedUi() {
        const sk = $("#bkRSchedKind").value;
        $("#bkRCronWrap").style.display = sk === "cron" ? "" : "none";
        $("#bkRIntWrap").style.display = sk === "interval" ? "" : "none";
        if (sk === "cron") previewRuleCron();
    }

    function previewRuleCron() {
        if (B.cronTimer) clearTimeout(B.cronTimer);
        const expr = $("#bkRCron").value.trim();
        const box = $("#bkRCronPreview");
        if (!expr) { box.textContent = ""; return; }
        B.cronTimer = setTimeout(async () => {
            try {
                const d = await api("/api/cron/preview?expr=" + encodeURIComponent(expr));
                if (d.ok) {
                    box.style.color = "var(--success)";
                    box.textContent = "接下来运行时间：" + (d.next_runs || []).slice(0, 3).join(" / ");
                } else {
                    box.style.color = "var(--danger)";
                    box.textContent = d.error || "Cron 表达式无效";
                }
            } catch (e) {
                box.style.color = "var(--danger)";
                box.textContent = e.message;
            }
        }, 260);
    }

    function updateRuleSyncWarn() {
        const w = $("#bkRSyncWarn");
        const sm = $("#bkRSyncMode").dataset.val;
        const tm = $("#bkRTransMode").dataset.val;
        const saveBtn = $("#bkRuleSaveBtn");
        if (sm === "sync" && B.dstCid === "0") {
            w.style.display = "";
            w.className = "rp-preview-warn err full";
            w.textContent = "⚠ 安全拦截：镜像同步 (sync) 禁止指向 115 网盘根目录，请先在右侧点进具体的目标子目录。";
            saveBtn.disabled = true;
            return;
        }
        saveBtn.disabled = false;
        if (sm === "sync") {
            w.style.display = "";
            w.className = "rp-preview-warn full";
            w.innerHTML = tm === "rapid_then_upload"
                ? "⚡ <b>严格镜像保护</b>：只要本轮存在配额延后/上传中/失败文件，将自动<b>暂缓删除 115 多余文件</b>，直到全部文件上传完成后再收敛清理。"
                : "⚡ <b>镜像同步 (rclone sync)</b>：将自动清理目标目录中源盘已删除的多余文件（若存在未命中/失败项将按保护机制处理）。";
        } else {
            w.style.display = "none";
        }
    }

    async function openRuleModal(rule) {
        if (!B.drives.length) {
            try {
                const cRes = await api("/api/clouds");
                B.drives = cRes.drives || [];
            } catch (_) {}
        }
        if (!B.drives.length) {
            toast("请先在「云盘文件」中添加至少一个 Google Drive 账号", "err");
            return;
        }
        B.editRuleId = rule ? Number(rule.id) : null;
        $("#bkRuleTitle").textContent = rule ? `编辑备份计划 · ${rule.name}` : "新建备份计划";
        $("#bkRName").value = rule ? rule.name : "";
        $("#bkREnabled").checked = rule ? !!rule.enabled : true;

        const drvSel = $("#bkRDrive");
        drvSel.innerHTML = B.drives.map((d) => `<option value="${d.id}">${esc(d.name)}${d.email ? " (" + esc(d.email) + ")" : ""}</option>`).join("");
        B.gdDriveId = rule ? Number(rule.drive_id) : Number(B.drives[0].id);
        drvSel.value = String(B.gdDriveId);

        setSegVal("#bkRTransMode", "tm", (rule && rule.transfer_mode) || "rapid_then_upload");
        setSegVal("#bkRSyncMode", "sm", (rule && rule.sync_mode) || "sync");
        setSegVal("#bkRDirMode", "dm", (rule && rule.dir_mode) || "contents");
        $("#bkRConflict").value = (rule && rule.conflict) || "replace";
        $("#bkRFilter").value = (rule && rule.filters && rule.filters.file_filter) || "all";
        $("#bkRSchedKind").value = (rule && rule.schedule_kind) || "manual";
        $("#bkRCron").value = (rule && rule.cron) || "0 3 * * *";
        $("#bkRInterval").value = Number((rule && rule.interval_min) || 360);
        $("#bkRConc").value = Number((rule && rule.options && rule.options.concurrency) || 4);
        $("#bkRClean").checked = rule && rule.options ? (rule.options.clean_empty_dirs !== false) : true;
        updateRuleSchedUi();

        // 115 快捷目录
        if (!B.shortcuts) {
            try { B.shortcuts = await api("/api/drive/shortcuts"); } catch (_) {}
        }
        const quick = [{ cid: "0", label: "115 根目录" }];
        if (B.shortcuts && B.shortcuts.mappings) {
            B.shortcuts.mappings.filter((m) => m.enabled && m.cid).slice(0, 10).forEach((m) => {
                quick.push({ cid: m.cid, label: m.label || m.name });
            });
        }
        $("#bkRDstQuick").innerHTML = quick.map((q) => `<button type="button" data-bkdq="${esc(q.cid)}">${esc(q.label)}</button>`).join("");

        B.dstCid = (rule && rule.dst_cid) ? String(rule.dst_cid) : "0";
        B.dstPage = 1;

        $("#bkRuleModal").classList.add("show");
        const initSrcId = (rule && rule.src && rule.src[0] && rule.src[0].id) ? String(rule.src[0].id) : "";
        await Promise.all([
            loadRuleGdSpaces(initSrcId),
            loadRuleDstDirs(),
        ]);
    }

    async function loadRuleGdSpaces(initialFolderId) {
        const spSel = $("#bkRGdSpace");
        spSel.innerHTML = `<option value="my_drive|root">加载空间…</option>`;
        try {
            const d = await api(`/api/gd/${B.gdDriveId}/roots`);
            const opts = [{ val: "my_drive|root|", lbl: "我的云端硬盘" }];
            (d.shared_drives || []).forEach((sd) => {
                opts.push({ val: `shared_drive|${sd.id}|${sd.id}`, lbl: `共享盘: ${sd.name}` });
            });
            B.gdSpaces = opts;
            spSel.innerHTML = opts.map((o) => `<option value="${esc(o.val)}">${esc(o.lbl)}</option>`).join("");
            if (initialFolderId && initialFolderId !== "root") {
                const matchSd = (d.shared_drives || []).find((sd) => sd.id === initialFolderId);
                if (matchSd) {
                    B.gdCorpus = "shared_drive";
                    B.gdSharedDriveId = matchSd.id;
                    B.gdFolderId = matchSd.id;
                    spSel.value = `shared_drive|${matchSd.id}|${matchSd.id}`;
                } else {
                    B.gdCorpus = "folder";
                    B.gdSharedDriveId = "";
                    B.gdFolderId = initialFolderId;
                }
            } else {
                B.gdCorpus = "my_drive";
                B.gdSharedDriveId = "";
                B.gdFolderId = "root";
            }
            await loadRuleGdDir();
        } catch (e) {
            $("#bkRGdList").innerHTML = `<div class="empty" style="padding:20px 0;color:var(--danger)">${esc(e.message)}</div>`;
        }
    }

    async function loadRuleGdDir() {
        const box = $("#bkRGdList");
        box.innerHTML = `<div class="empty" style="padding:20px 0">正在加载 GD 目录…</div>`;
        try {
            const p = new URLSearchParams({
                folder: B.gdFolderId || "root",
                corpus: B.gdCorpus || "my_drive",
                drive_id: B.gdSharedDriveId || "",
                limit: "200",
                order: "name",
                asc: "1",
            });
            const d = await api(`/api/gd/${B.gdDriveId}/list?${p.toString()}`);
            B.gdCorpus = d.corpus_kind || B.gdCorpus;
            B.gdSharedDriveId = d.shared_drive_id || B.gdSharedDriveId;
            B.gdFolderId = d.folder_id || B.gdFolderId;
            B.gdPath = d.path && d.path.length ? d.path : [{ id: B.gdFolderId, name: B.gdFolderId }];

            $("#bkRGdCrumb").innerHTML = B.gdPath.map((n, i) => {
                const isLast = i === B.gdPath.length - 1;
                return `${i > 0 ? '<span class="sep">/</span>' : ""}<button type="button" class="${isLast ? "cur" : ""}" data-bkgdc="${esc(n.id)}">${esc(n.name)}</button>`;
            }).join("");

            const dirs = (d.items || []).filter((it) => it.is_dir);
            box.innerHTML = dirs.length
                ? dirs.map((it) => `<div class="drv-mv-row" data-bkgddir="${esc(it.id)}">
                    <span class="drv-ic dir">${ic("folder")}</span>
                    <span class="drv-name-txt">${esc(it.name)}</span>
                </div>`).join("")
                : `<div class="empty" style="padding:18px 0">此目录下无子文件夹</div>`;

            const fullPath = "/" + B.gdPath.map((n) => n.name).join("/");
            $("#bkRGdSelBox").innerHTML = `已选源目录：<b class="mono">${esc(fullPath)}</b>`;
            if (!B.editRuleId && !$("#bkRName").value.trim() && B.gdPath.length) {
                $("#bkRName").placeholder = "例如：" + B.gdPath[B.gdPath.length - 1].name;
            }
        } catch (e) {
            box.innerHTML = `<div class="empty" style="padding:20px 0;color:var(--danger)">${esc(e.message)}</div>`;
        }
    }

    async function loadRuleDstDirs() {
        const box = $("#bkRDstList");
        box.innerHTML = `<div class="empty" style="padding:20px 0">正在加载 115 目录…</div>`;
        const off = (Math.max(1, B.dstPage) - 1) * 100;
        try {
            const d = await api(`/api/drive/dirs?cid=${encodeURIComponent(B.dstCid)}&offset=${off}&limit=100`);
            B.dstPath = d.path || [];
            B.dstTotal = Number(d.count || 0);
            B.dstScope = d.scope || null;

            const nodes = [{ cid: "0", name: "115 根目录" }, ...B.dstPath];
            $("#bkRDstCrumb").innerHTML = nodes.map((n, i) => {
                const isLast = i === nodes.length - 1;
                return `${i > 0 ? '<span class="sep">/</span>' : ""}<button type="button" class="${isLast ? "cur" : ""}" data-bkdc="${esc(n.cid)}">${esc(n.name)}</button>`;
            }).join("");

            const dirs = (d.items || []).filter((it) => it.is_dir);
            box.innerHTML = dirs.length
                ? dirs.map((it) => `<div class="drv-mv-row" data-bkddir="${esc(it.id)}">
                    <span class="drv-ic dir">${ic("folder")}</span>
                    <span class="drv-name-txt">${esc(it.name)}</span>
                    ${it.ctrl === "root" ? '<span class="drv-tag emby">EMBY</span>' : ""}
                </div>`).join("")
                : `<div class="empty" style="padding:18px 0">此目录下无子文件夹</div>`;

            const totalP = Math.max(1, Math.ceil(B.dstTotal / 100));
            const pg = $("#bkRDstPager");
            if (totalP > 1) {
                pg.style.display = "flex";
                pg.innerHTML = `<span>${B.dstPage}/${totalP} 页</span>
                    <div style="display:flex;gap:6px">
                        <button class="btn btn-ghost btn-xs" type="button" data-bkdpg="${B.dstPage - 1}" ${B.dstPage <= 1 ? "disabled" : ""}>上页</button>
                        <button class="btn btn-ghost btn-xs" type="button" data-bkdpg="${B.dstPage + 1}" ${B.dstPage >= totalP ? "disabled" : ""}>下页</button>
                    </div>`;
            } else {
                pg.style.display = "none";
            }

            const hint = $("#bkRDstScopeHint");
            if (B.dstScope && B.dstScope.controlled) {
                hint.className = "rp-scope-hint emby";
                hint.innerHTML = `✓ Emby 映射「<b>${esc(B.dstScope.label || B.dstScope.mapping)}</b>」：完成后自动联动本地 STRM`;
            } else {
                hint.className = "rp-scope-hint";
                hint.textContent = "普通 115 目录（非 Emby 映射）";
            }
            updateRuleSyncWarn();
        } catch (e) {
            box.innerHTML = `<div class="empty" style="padding:20px 0;color:var(--danger)">${esc(e.message)}</div>`;
        }
    }

    async function saveRule() {
        const name = $("#bkRName").value.trim() || (B.gdPath.length ? B.gdPath[B.gdPath.length - 1].name : "");
        if (!name) { toast("请填写备份计划名称", "err"); return; }
        const drv = B.drives.find((x) => Number(x.id) === Number(B.gdDriveId));
        const srcFullPath = "/" + B.gdPath.map((n) => n.name).join("/");
        const dstFullPath = B.dstPath.length ? ("/" + B.dstPath.map((n) => n.name).join("/")) : "/根目录";
        const body = {
            name,
            enabled: $("#bkREnabled").checked,
            drive_id: B.gdDriveId,
            drive_name: drv ? drv.name : "",
            src: [{ id: B.gdFolderId, name: B.gdPath.length ? B.gdPath[B.gdPath.length - 1].name : B.gdFolderId, is_dir: true }],
            src_path: srcFullPath,
            dst_cid: B.dstCid,
            dst_path: dstFullPath,
            transfer_mode: $("#bkRTransMode").dataset.val || "rapid_then_upload",
            sync_mode: $("#bkRSyncMode").dataset.val || "sync",
            dir_mode: $("#bkRDirMode").dataset.val || "contents",
            conflict: $("#bkRConflict").value,
            filters: { file_filter: $("#bkRFilter").value },
            schedule_kind: $("#bkRSchedKind").value,
            cron: $("#bkRCron").value.trim(),
            interval_min: Number($("#bkRInterval").value || 360),
            options: {
                clean_empty_dirs: $("#bkRClean").checked,
                concurrency: Number($("#bkRConc").value || 4),
            },
        };
        const btn = $("#bkRuleSaveBtn");
        btn.disabled = true;
        try {
            if (B.editRuleId) {
                await api(`/api/backup/rules/${B.editRuleId}`, { method: "PATCH", body });
                toast("备份计划已更新", "ok");
            } else {
                await api("/api/backup/rules", { body });
                toast("备份计划已创建", "ok");
            }
            $("#bkRuleModal").classList.remove("show");
            await load();
        } catch (e) {
            toast(e.message, "err");
        } finally {
            btn.disabled = false;
        }
    }

    // ============================================================ 事件绑定
    function bindBackup() {
        $("#bkAddRuleBtn").onclick = () => openRuleModal(null);
        $("#bkEditLimitsBtn").onclick = openLimitsModal;
        $("#bkLimitsSaveBtn").onclick = saveLimits;
        $("#bkAdjustBtn").onclick = openAdjustModal;
        $("#bkAdjustSaveBtn").onclick = saveAdjust;
        $("#bkOpenDrawerBtn").onclick = () => { go("tasks"); };

        $("#bkGcBtn").onclick = async () => {
            const btn = $("#bkGcBtn");
            btn.disabled = true;
            try {
                const res = await api("/api/backup/gc", { body: {} });
                toast(`清理完成：中止 ${res.aborted_oss_sessions || 0} 个孤儿 OSS 会话，回收 ${res.released_stale_reservations || 0} 条失效预占`, "ok");
                await load();
            } catch (e) {
                toast(e.message, "err");
            } finally {
                btn.disabled = false;
            }
        };

        // 规则卡片列表事件委托
        $("#bkRulesGrid").addEventListener("click", async (ev) => {
            const jb = ev.target.closest("button[data-bkjob]");
            if (jb) {
                go("tasks/" + Number(jb.dataset.bkjob));
                return;
            }
            const ab = ev.target.closest("button[data-bkact]");
            if (!ab || ab.disabled) return;
            const rid = Number(ab.dataset.rid);
            const act = ab.dataset.bkact;
            const rule = B.rules.find((x) => Number(x.id) === rid);
            if (act === "edit" && rule) {
                openRuleModal(rule);
                return;
            }
            if (act === "run") {
                ab.disabled = true;
                try {
                    const res = await api(`/api/backup/rules/${rid}/run`, { body: {} });
                    toast(`已启动备份任务 #${res.job_id}`, "ok");
                    if (window.HubRapid) window.HubRapid.pollJobs().catch(() => {});
                    await pollLive();
                } catch (e) {
                    toast(e.message, "err");
                    ab.disabled = false;
                }
                return;
            }
            if (act === "delete" && rule) {
                const ok = await confirmDlg("移除备份计划", `确定移除备份计划「<b>${esc(rule.name)}</b>」？<br><span class="hint">不会删除 115 或 Google Drive 上的任何云端文件。</span>`, { ok: "移除", danger: true });
                if (!ok) return;
                try {
                    await api(`/api/backup/rules/${rid}`, { method: "DELETE" });
                    toast("已移除备份计划", "ok");
                    await load();
                } catch (e) {
                    toast(e.message, "err");
                }
            }
        });

        $("#bkRulesGrid").addEventListener("change", async (ev) => {
            const cb = ev.target.closest("input[data-bktog]");
            if (!cb) return;
            const rid = Number(cb.dataset.bktog);
            try {
                await api(`/api/backup/rules/${rid}/toggle`, { body: { enabled: cb.checked } });
                toast(cb.checked ? "已启用定时备份" : "已停用定时备份", "ok");
                await pollLive();
            } catch (e) {
                cb.checked = !cb.checked;
                toast(e.message, "err");
            }
        });

        $("#bkActiveList").addEventListener("click", (ev) => {
            const jb = ev.target.closest("button[data-bkjob]");
            if (jb) go("tasks/" + Number(jb.dataset.bkjob));
        });

        // 规则弹窗内选择器事件
        $("#bkRDrive").addEventListener("change", () => {
            B.gdDriveId = Number($("#bkRDrive").value || 0);
            loadRuleGdSpaces("");
        });
        $("#bkRGdSpace").addEventListener("change", () => {
            const [ck, fid, sdid] = String($("#bkRGdSpace").value || "my_drive|root|").split("|");
            B.gdCorpus = ck || "my_drive";
            B.gdFolderId = fid || "root";
            B.gdSharedDriveId = sdid || "";
            loadRuleGdDir();
        });
        $("#bkRGdCrumb").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-bkgdc]");
            if (!b || b.classList.contains("cur")) return;
            B.gdFolderId = b.dataset.bkgdc;
            loadRuleGdDir();
        });
        $("#bkRGdList").addEventListener("click", (ev) => {
            const row = ev.target.closest("[data-bkgddir]");
            if (!row) return;
            B.gdFolderId = row.dataset.bkgddir;
            loadRuleGdDir();
        });

        $("#bkRDstQuick").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-bkdq]");
            if (!b) return;
            B.dstCid = b.dataset.bkdq; B.dstPage = 1; loadRuleDstDirs();
        });
        $("#bkRDstCrumb").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-bkdc]");
            if (!b || b.classList.contains("cur")) return;
            B.dstCid = b.dataset.bkdc; B.dstPage = 1; loadRuleDstDirs();
        });
        $("#bkRDstList").addEventListener("click", (ev) => {
            const row = ev.target.closest("[data-bkddir]");
            if (!row) return;
            B.dstCid = row.dataset.bkddir; B.dstPage = 1; loadRuleDstDirs();
        });
        $("#bkRDstPager").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-bkdpg]");
            if (!b || b.disabled) return;
            B.dstPage = Math.max(1, Number(b.dataset.bkdpg || 1)); loadRuleDstDirs();
        });

        $("#bkRTransMode").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-tm]");
            if (b) setSegVal("#bkRTransMode", "tm", b.dataset.tm);
        });
        $("#bkRSyncMode").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-sm]");
            if (b) setSegVal("#bkRSyncMode", "sm", b.dataset.sm);
        });
        $("#bkRDirMode").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-dm]");
            if (b) setSegVal("#bkRDirMode", "dm", b.dataset.dm);
        });
        $("#bkRSchedKind").addEventListener("change", updateRuleSchedUi);
        $("#bkRCron").addEventListener("input", previewRuleCron);
        $("#bkRuleSaveBtn").onclick = saveRule;
    }

    bindBackup();

    window.HubBackup = { load, onLeave };

    // P1-12: 直接刷新或访问 #backup 时 app.js 可能在 backup.js 加载前执行 go("backup")，此处主动补载
    if (location.hash === "#backup" || location.hash.startsWith("#backup/")) {
        load().catch((e) => toast(e.message, "err"));
    }
})();
