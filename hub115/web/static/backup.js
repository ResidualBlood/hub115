/* hub115 备份计划页面（任意多存储全向备份 + 4 步向导 + 完整文件筛选 + 滚动 24h 800GB 防封配额仪表盘） */
(function () {
    "use strict";
    const H = window.Hub;
    if (!H) return;
    const { $, $$, esc, ic, api, toast, confirmDlg, fmtBytes, fmtNum, fmtShortTs, go } = H;

    const KIND_META = {
        gdrive: { tag: "GD", label: "Google Drive", cls: "gd" },
        "115": { tag: "115", label: "115 主账号", cls: "p115" },
        local: { tag: "本机", label: "本机目录", cls: "local" },
        smb: { tag: "SMB", label: "SMB 共享", cls: "smb" },
        sftp: { tag: "SFTP", label: "SFTP 远程", cls: "sftp" },
    };

    function isMountEp(ep) {
        if (!ep) return false;
        return ep.kind === "smb" || ep.kind === "sftp" || (ep.kind === "local" && Number(ep.mount_id || 0) > 0);
    }

    function provSelectVal(ep) {
        if (ep && ep.kind === "local" && Number(ep.mount_id || 0) > 0) return "mount_local";
        return (ep && ep.kind) || "gdrive";
    }

    const B = {
        quota: null,
        limits: null,
        rules: [],
        transfers: [],
        liveSummary: null,
        activeJobs: [],
        drives: [],
        mounts: [],
        p115Accounts: [],
        shortcuts: null,
        pollTimer: null,
        pollInFlight: false,
        tickTimer: null,
        active: false,

        // 4 步向导状态
        editRuleId: null,
        wizStep: 1,
        srcEp: { kind: "gdrive", drive_id: 0, account_id: 0, account_name: "", drive_name: "Google Drive", id: "root", path: "", corpus: "my_drive", shared_drive_id: "" },
        dstEp: { kind: "115", drive_id: 0, account_id: 0, account_name: "115 主账号", drive_name: "115 主账号", id: "0", path: "", corpus: "", shared_drive_id: "" },
        cronTimer: null,

        // 统一目录选择器弹窗状态
        dpRole: "src", // src | dst
        dpKind: "gdrive",
        dpDriveId: 0,
        dpAccountId: 0,
        dpAccountName: "",
        dpMountId: 0,
        dpMountName: "",
        dpCorpus: "my_drive",
        dpSharedDriveId: "",
        dpCurId: "root",
        dpCurPath: "/",
        dpCrumbs: [],
        dpGdSpaces: [],
        dpPage: 1,
        dpTotal: 0,
        dpSeq: 0,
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

    // ============================================================ 页面加载与轮询（0ms 缓存秒出 + 后台静默更新）
    async function prewarm() {
        if (B.quota) return;
        try {
            const [qRes, rRes, tRes, cRes, mRes, pRes] = await Promise.all([
                api("/api/backup/quota"),
                api("/api/backup/rules"),
                api("/api/backup/transfers"),
                api("/api/clouds").catch(() => ({ drives: [] })),
                api("/api/mounts").catch(() => ({ mounts: [] })),
                api("/api/p115-accounts").catch(() => ({ accounts: [] })),
            ]);
            B.quota = qRes;
            B.limits = qRes.limits || B.limits;
            B.rules = rRes.rules || [];
            B.transfers = tRes.transfers || [];
            B.liveSummary = tRes.live_summary || null;
            B.activeJobs = tRes.active_jobs || [];
            B.drives = cRes.drives || [];
            B.mounts = mRes.mounts || [];
            B.p115Accounts = pRes.accounts || [];
        } catch (_) {}
    }

    async function load() {
        B.active = true;
        // 0ms 秒出：若已有内存缓存（或已被后台预热），先立即渲染，再后台静默拉新
        if (B.quota) {
            renderQuota();
            renderLimitsBar();
            renderActiveBadge();
            renderRules();
            startTimers();
        }
        const [qRes, rRes, tRes, cRes, mRes, pRes] = await Promise.all([
            api("/api/backup/quota"),
            api("/api/backup/rules"),
            api("/api/backup/transfers"),
            api("/api/clouds").catch(() => ({ drives: [] })),
            api("/api/mounts").catch(() => ({ mounts: [] })),
            api("/api/p115-accounts").catch(() => ({ accounts: [] })),
        ]);
        if (!B.active) return;
        B.quota = qRes;
        B.limits = qRes.limits || B.limits;
        B.rules = rRes.rules || [];
        B.transfers = tRes.transfers || [];
        B.liveSummary = tRes.live_summary || null;
        B.activeJobs = tRes.active_jobs || [];
        B.drives = cRes.drives || [];
        B.mounts = mRes.mounts || [];
        B.p115Accounts = pRes.accounts || [];

        renderQuota();
        renderLimitsBar();
        renderActiveBadge();
        renderRules();
        startTimers();
    }

    async function pollLive() {
        if (document.hidden || B.pollInFlight) return;
        B.pollInFlight = true;
        try {
            const [tRes, rRes] = await Promise.all([
                api("/api/backup/transfers"),
                api("/api/backup/rules"),
            ]);
            if (!B.active) return;
            B.transfers = tRes.transfers || [];
            B.liveSummary = tRes.live_summary || null;
            B.activeJobs = tRes.active_jobs || [];
            if (tRes.quota) B.quota = Object.assign({}, B.quota || {}, tRes.quota);
            B.rules = rRes.rules || [];
            renderQuota();
            renderActiveBadge();
            renderRules();
        } catch (_) {
        } finally {
            B.pollInFlight = false;
        }
    }

    function hasActiveBackup() {
        if (Array.isArray(B.activeJobs) && B.activeJobs.length > 0) return true;
        return (B.rules || []).some((r) => !!r.active_job);
    }

    function scheduleNextPoll(delayOverride) {
        if (B.pollTimer) { clearTimeout(B.pollTimer); B.pollTimer = null; }
        if (!B.active) return;
        const delay = typeof delayOverride === "number"
            ? delayOverride
            : (hasActiveBackup() ? 700 : 5000);
        B.pollTimer = setTimeout(async () => {
            B.pollTimer = null;
            if (!B.active) return;
            await pollLive();
            scheduleNextPoll();
        }, delay);
    }

    function startTimers() {
        stopTimers();
        scheduleNextPoll();
        B.tickTimer = setInterval(() => {
            if (document.hidden) return;
            updateCountdownsInPlace();
        }, 1000);
    }

    function stopTimers() {
        if (B.pollTimer) { clearTimeout(B.pollTimer); B.pollTimer = null; }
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
            if (ts > 0) sp.textContent = sp.dataset.bklbl + " " + fmtCountdown(ts);
        });
    }

    // ============================================================ 1. 24h 配额仪表盘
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
        if (!hrs.length) { chart.innerHTML = ""; return; }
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

    // ============================================================ 2. 资源限制条 & 任务中心角标
    function renderLimitsBar() {
        const l = B.limits;
        if (!l) return;
        const bwTxt = Number(l.bwlimit_mbps || 0) > 0 ? `${Number(l.bwlimit_mbps)} MB/s` : "不限";
        $("#bkLimitsSummary").innerHTML =
            `24h 上限 <b>${Number(l.daily_limit_gb || 750).toFixed(0)} GB</b> · ` +
            `同时上传 <b>${l.max_files}/10</b> 文件 · 顺序单通道 · ` +
            `OSS 连接 ≤ <b>${l.max_threads}</b> · 分片 <b>${l.part_size_mb} MiB</b> · 缓冲 <b>${l.buffer_budget_mb || 512} MiB</b> · 限速 <b>${esc(bwTxt)}</b>`;
    }

    function renderActiveBadge() {
        const el = $("#bkActiveMiniCnt");
        const navBadge = $("#tasksNavBadge");
        const n = (B.transfers || []).length || (B.activeJobs || []).length;
        if (el) {
            if (n > 0) { el.textContent = `(${n})`; el.style.display = ""; }
            else { el.style.display = "none"; }
        }
        if (navBadge) {
            if (n > 0) { navBadge.textContent = String(n); navBadge.style.display = ""; }
            else { navBadge.style.display = "none"; }
        }
    }

    // ============================================================ 3. 备份规则卡片区（多存储通用展示）
    function renderRules() {
        const grid = $("#bkRulesGrid");
        if (!B.rules.length) {
            grid.innerHTML = `<div class="card bk-empty">
                <div style="font-size:15px;font-weight:600;margin-bottom:6px">暂无持久化备份计划</div>
                <div class="hint" style="margin-bottom:14px">支持 Google Drive ↔ 115 ↔ 本机目录 全组合双向备份：目标为 115 自动优先 4.0 秒传 + 24h 800GB 防封硬熔断，配合完整文件筛选与定时调度。</div>
                <button class="btn btn-primary btn-sm" type="button" id="bkEmptyAddBtn">${ic("plus")}创建第一条备份计划</button>
            </div>`;
            const eb = $("#bkEmptyAddBtn");
            if (eb) eb.onclick = () => openRuleModal(null);
            return;
        }

        grid.innerHTML = B.rules.map((r) => {
            const aj = r.active_job || null;
            const lr = r.last_result || {};
            const sep = r.src_endpoint || { kind: "gdrive", drive_name: r.drive_name || "Google Drive", path: r.src_path || "/" };
            const dep = r.dst_endpoint || { kind: "115", drive_name: "115 主账号", path: r.dst_path || "/" };
            const smeta = KIND_META[sep.kind] || KIND_META.gdrive;
            const dmeta = KIND_META[dep.kind] || KIND_META["115"];

            let stBadge = `<span class="badge b-gray">空闲</span>`;
            if (!r.enabled) stBadge = `<span class="badge b-gray">已停用</span>`;
            if (aj) {
                if (aj.state === "queued" && ["quota", "risk", "risk_hold"].includes(aj.wait_reason) && Number(aj.cooldown_until || 0) > 0) {
                    const lbl = aj.wait_reason === "quota" ? "等待配额" : "风控冷却";
                    stBadge = `<span class="badge b-amber" data-bkcd="${aj.cooldown_until}" data-bklbl="${lbl}">${lbl} ${fmtCountdown(aj.cooldown_until)}</span>`;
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
            } else if (lr.state === "done" && lr.sync_stats && lr.sync_stats.scan_incomplete) {
                stBadge = `<span class="badge b-amber">上次扫描不全</span>`;
            } else if (lr.state === "done" && r.enabled) {
                stBadge = `<span class="badge b-green">正常</span>`;
            }

            const isTo115 = dep.kind === "115";
            const isUp = r.transfer_mode === "rapid_then_upload";
            const isSync = r.sync_mode === "sync";
            const schedTxt = r.schedule_kind === "cron"
                ? `Cron: ${r.cron}`
                : (r.schedule_kind === "interval" ? `每 ${r.interval_min} 分钟` : "手动触发");
            const confLbl = r.conflict === "skip" ? "跳过" : (r.conflict === "rename" ? "改名" : "覆盖");
            const srcDisplay = (sep.kind === "gdrive" || isMountEp(sep) || (sep.kind === "115" && Number(sep.account_id || 0) > 0))
                ? `${sep.mount_name || (sep.kind === "115" ? p115LabelOf(sep.account_id, sep.account_name || sep.drive_name) : sep.drive_name) || smeta.label} : ${sep.path || "/"}`
                : (sep.path || "/");
            const dstDisplay = (dep.kind === "gdrive" || isMountEp(dep) || (dep.kind === "115" && Number(dep.account_id || 0) > 0))
                ? `${dep.mount_name || (dep.kind === "115" ? p115LabelOf(dep.account_id, dep.account_name || dep.drive_name) : dep.drive_name) || dmeta.label} : ${dep.path || "/"}`
                : (dep.path || "/");
            const fltTags = (r.filter_tags || []).slice(0, 3);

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
                const nUnc = Number(refJob.n_uncertain || 0);
                const nMs = Number(refJob.n_miss || 0);
                const nFl = Number(refJob.n_failed || 0);
                const held = (refJob.sync_stats && refJob.sync_stats.prune_held) || "";
                sumHtml = `<div class="bk-r-sum">
                    ${isTo115 ? `<span>秒传 <b>${fmtNum(nRapid)}</b></span>` : ""}
                    ${nUp ? `<span>${isTo115 ? "实体上传" : "已传输"} <b style="color:var(--primary-2)">${fmtNum(nUp)}</b> (${(bUp / 1e9).toFixed(2)} GB)</span>` : ""}
                    <span>已存在 <b>${fmtNum(nEx)}</b></span>
                    ${nUploading ? `<span style="color:#34d399">正在上传 <b>${fmtNum(nUploading)}</b></span>` : ""}
                    ${nNeedUp ? `<span style="color:var(--primary-2)">待上传 <b>${fmtNum(nNeedUp)}</b></span>` : ""}
                    ${nQdef ? `<span style="color:var(--warn)">配额延后 <b>${fmtNum(nQdef)}</b></span>` : ""}
                    ${nUnc ? `<span style="color:var(--warn)">待核对 <b>${fmtNum(nUnc)}</b></span>` : ""}
                    ${nMs ? `<span>未命中 <b>${fmtNum(nMs)}</b></span>` : ""}
                    ${nFl ? `<span style="color:var(--danger)">失败 <b>${fmtNum(nFl)}</b></span>` : ""}
                    ${r.last_run_at ? (() => {
                        const st = Number(refJob.started_at || 0);
                        const fi = Number(refJob.finished_at || 0);
                        let durSec = Number(refJob.duration_sec || 0);
                        if (!durSec && st > 0) {
                            const end = aj ? Math.floor(Date.now() / 1000) : fi;
                            if (end >= st) durSec = end - st;
                        }
                        let durTxt = "";
                        if (st > 0 && (aj || fi >= st)) {
                            const h = Math.floor(durSec / 3600);
                            const m = Math.floor((durSec % 3600) / 60);
                            const s = durSec % 60;
                            durTxt = ` · ${aj ? "已运行" : "耗时"} ${h > 0 ? `${h}h${m}m` : (m > 0 ? `${m}m${s}s` : `${s}s`)}`;
                        }
                        return `<span class="mono hint" style="margin-left:auto">上次 ${fmtShortTs(r.last_run_at)}${esc(durTxt)}</span>`;
                    })() : ""}
                </div>${held ? `<div class="bk-r-held">⚠ ${esc(held)}</div>` : ""}`;
            }

            const viewJid = (aj && aj.id) || r.last_job_id || 0;
            const transBadge = isTo115
                ? `<span class="badge ${isUp ? "b-blue" : "b-gray"}">${isUp ? "秒传+实体兜底" : "仅纯秒传"}</span>`
                : `<span class="badge b-blue">流式直传</span>`;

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
                    <div class="bk-r-ep"><span class="bk-r-tag ${smeta.cls}">${esc(smeta.tag)}</span><span class="mono" title="${esc(srcDisplay)}">${esc(srcDisplay)}</span></div>
                    <div class="bk-r-arrow">↓</div>
                    <div class="bk-r-ep"><span class="bk-r-tag ${dmeta.cls}">${esc(dmeta.tag)}</span><span class="mono" title="${esc(dstDisplay)}">${esc(dstDisplay)}</span>${r.emby_mapping ? `<span class="badge b-green" style="margin-left:auto">Emby: ${esc(r.emby_mapping)}</span>` : ""}</div>
                </div>

                <div class="bk-r-tags">
                    ${transBadge}
                    <span class="badge ${isSync ? "b-cyan" : "b-gray"}">${isSync ? "镜像 sync" : "增量 copy"}</span>
                    <span class="badge b-gray">同名${esc(confLbl)}</span>
                    <span class="badge b-gray">${esc(schedTxt)}</span>
                    ${fltTags.map((t) => `<span class="badge b-amber">${esc(t)}</span>`).join("")}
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

    // ============================================================ 资源限制 & 手动校准弹窗
    function openLimitsModal() {
        const l = B.limits || {};
        $("#bkLimDailyGb").value = Number(l.daily_limit_gb || 750);
        $("#bkLimSlackMin").value = Number(l.window_slack_min ?? 30);
        $("#bkLimMaxFiles").value = Number(l.max_files || 5);
        $("#bkLimLanes").value = Number(l.lanes_per_file || 1);
        $("#bkLimMaxThreads").value = Number(l.max_threads || 10);
        $("#bkLimBw").value = Number(l.bwlimit_mbps || 0);
        $("#bkLimPartMb").value = Number(l.part_size_mb || 32);
        $("#bkLimBufMb").value = Number(l.buffer_budget_mb || 512);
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

    function openAdjustModal() {
        $("#bkAdjGb").value = "";
        $("#bkAdjHours").value = "1";
        $("#bkAdjNote").value = "";
        renderAdjustList();
        $("#bkAdjustModal").classList.add("show");
    }

    function renderAdjustList() {
        const box = $("#bkAdjustList");
        const list = (B.quota && B.quota.adjustments) || [];
        if (!list.length) {
            box.innerHTML = `<div class="hint" style="padding:10px 0;text-align:center">近 24 小时暂无手动校准记录</div>`;
            return;
        }
        box.innerHTML = list.map((a) => `<div class="bk-adj-row">
            <span class="mono"><b>+${(Number(a.bytes || 0) / 1e9).toFixed(2)} GB</b></span>
            <span class="hint">${esc(a.note || "外部客户端上传补录")}</span>
            <span class="mono hint">${fmtShortTs(a.minute_ts)}</span>
        </div>`).join("");
    }

    async function saveAdjust() {
        const gb = Number($("#bkAdjGb").value || 0);
        if (!(gb > 0)) { toast("请输入大于 0 的已上传 GB 数", "err"); return; }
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
            toast(`已记入 ${gb.toFixed(1)} GB 外部上传配额`, "ok");
            renderQuota();
        } catch (e) {
            toast(e.message, "err");
        } finally {
            btn.disabled = false;
        }
    }

    // ============================================================ 4 步向导：新建 / 编辑备份计划
    function setSegVal(sel, attr, val) {
        const el = $(sel);
        if (!el) return;
        el.dataset.val = val;
        $$(`button[data-${attr}]`, el).forEach((b) => b.classList.toggle("on", b.dataset[attr] === val));
    }

    function populateGdSelects() {
        const html = B.drives.length
            ? B.drives.map((d) => `<option value="${d.id}">${esc(d.name)}${d.email ? ` (${esc(d.email)})` : ""}</option>`).join("")
            : `<option value="0">尚未添加 Google Drive</option>`;
        $("#bkSrcGdSel").innerHTML = html;
        $("#bkDstGdSel").innerHTML = html;
    }

    function populate115Selects(extraIds) {
        const list = (B.p115Accounts || []).slice();
        const opts = [`<option value="0">115 主账号（大号）</option>`]
            .concat(list.map((a) => `<option value="${a.id}">${esc(a.name)}${a.uid_masked ? ` (${esc(a.uid_masked)})` : ""}${a.enabled === false ? " [停用]" : ""}</option>`));
        const seen = new Set([0, ...list.map((a) => Number(a.id))]);
        (extraIds || []).forEach((idRaw) => {
            const idn = Number(idRaw || 0);
            if (idn > 0 && !seen.has(idn)) {
                seen.add(idn);
                opts.push(`<option value="${idn}">已移除的 115 账号 (#${idn})</option>`);
            }
        });
        const html = opts.join("");
        const sEl = $("#bkSrc115Sel");
        const dEl = $("#bkDst115Sel");
        if (sEl) sEl.innerHTML = html;
        if (dEl) dEl.innerHTML = html;
    }

    function p115LabelOf(aid, fallback) {
        const idn = Number(aid || 0);
        if (idn <= 0) return "115 主账号";
        const a = (B.p115Accounts || []).find((x) => Number(x.id) === idn);
        return a ? a.name : (fallback || `115 #${idn}`);
    }

    function populateMountSelect(selId, kind, curMid, isDst) {
        const el = $(selId);
        if (!el) return;
        const list = (B.mounts || []).filter((m) => m.kind === kind && m.enabled !== false && (!isDst || !(m.options && m.options.read_only)));
        el.innerHTML = list.length
            ? list.map((m) => `<option value="${m.id}">${esc(m.name)}${m.options && m.options.read_only ? " (只读)" : ""}</option>`).join("")
            : `<option value="0">尚未挂载${kind === "local" ? "本地文件夹" : kind.toUpperCase()}${isDst ? " (或均为只读)" : ""}</option>`;
        if (list.length) {
            const match = list.find((m) => Number(m.id) === Number(curMid));
            el.value = String(match ? match.id : list[0].id);
        }
        return list;
    }

    function syncEndpointUI() {
        const s = B.srcEp;
        const d = B.dstEp;
        const sm = KIND_META[s.kind] || KIND_META.gdrive;
        const dm = KIND_META[d.kind] || KIND_META["115"];
        const sMt = isMountEp(s);
        const dMt = isMountEp(d);

        $("#bkSrcProv").value = provSelectVal(s);
        $("#bkSrcGdSel").style.display = s.kind === "gdrive" ? "" : "none";
        const s115Sel = $("#bkSrc115Sel");
        if (s115Sel) s115Sel.style.display = s.kind === "115" ? "" : "none";
        $("#bkSrcMountSel").style.display = sMt ? "" : "none";
        if (s.kind === "gdrive") {
            if (!s.drive_id && B.drives.length) {
                s.drive_id = Number(B.drives[0].id);
                s.drive_name = B.drives[0].name;
            }
            $("#bkSrcGdSel").value = String(s.drive_id || 0);
        } else if (s.kind === "115") {
            const said = Number(s.account_id || 0);
            s.account_id = said;
            s.account_name = p115LabelOf(said, s.account_name || s.drive_name);
            s.drive_name = s.account_name;
            if (s115Sel) s115Sel.value = String(said);
        } else if (sMt) {
            const listS = populateMountSelect("#bkSrcMountSel", s.kind, s.mount_id, false) || [];
            if (listS.length && !listS.some((x) => Number(x.id) === Number(s.mount_id))) {
                s.mount_id = Number(listS[0].id);
                s.mount_name = listS[0].name;
                s.drive_name = listS[0].name;
                s.id = "";
                s.path = "";
            }
        }
        const sTag = $("#bkSrcKindTag");
        const sP115Ex = s.kind === "115" && Number(s.account_id || 0) > 0;
        sTag.textContent = s.kind === "gdrive"
            ? (s.drive_name || "Google Drive")
            : (s.kind === "115" ? (s.account_name || "115 主账号") : (sMt ? (s.mount_name || s.drive_name || sm.label) : sm.label));
        sTag.className = "bk-ep-kind-tag " + (sP115Ex ? "p115-ex" : sm.cls);
        const sInp = $("#bkSrcPathInp");
        const sRawLocal = s.kind === "local" && !sMt;
        sInp.readOnly = !sRawLocal;
        sInp.value = s.path || "";
        sInp.placeholder = sRawLocal ? "输入本机路径（如 /mnt/downloads）或点右侧图标浏览…" : "点击右侧文件夹图标选择源目录…";

        $("#bkDstProv").value = provSelectVal(d);
        $("#bkDstGdSel").style.display = d.kind === "gdrive" ? "" : "none";
        const d115Sel = $("#bkDst115Sel");
        if (d115Sel) d115Sel.style.display = d.kind === "115" ? "" : "none";
        $("#bkDstMountSel").style.display = dMt ? "" : "none";
        if (d.kind === "gdrive") {
            if (!d.drive_id && B.drives.length) {
                d.drive_id = Number(B.drives[0].id);
                d.drive_name = B.drives[0].name;
            }
            $("#bkDstGdSel").value = String(d.drive_id || 0);
        } else if (d.kind === "115") {
            const daid = Number(d.account_id || 0);
            d.account_id = daid;
            d.account_name = p115LabelOf(daid, d.account_name || d.drive_name);
            d.drive_name = d.account_name;
            if (d115Sel) d115Sel.value = String(daid);
        } else if (dMt) {
            const listD = populateMountSelect("#bkDstMountSel", d.kind, d.mount_id, true) || [];
            if (listD.length && !listD.some((x) => Number(x.id) === Number(d.mount_id))) {
                d.mount_id = Number(listD[0].id);
                d.mount_name = listD[0].name;
                d.drive_name = listD[0].name;
                d.id = "";
                d.path = "";
            }
        }
        const dTag = $("#bkDstKindTag");
        const dP115Ex = d.kind === "115" && Number(d.account_id || 0) > 0;
        dTag.textContent = d.kind === "gdrive"
            ? (d.drive_name || "Google Drive")
            : (d.kind === "115" ? (d.account_name || "115 主账号") : (dMt ? (d.mount_name || d.drive_name || dm.label) : dm.label));
        dTag.className = "bk-ep-kind-tag " + (dP115Ex ? "p115-ex" : dm.cls);
        const dInp = $("#bkDstPathInp");
        const dRawLocal = d.kind === "local" && !dMt;
        dInp.readOnly = !dRawLocal;
        dInp.value = d.path || "";
        dInp.placeholder = dRawLocal ? "输入本机保存路径（如 /data/backup）或点右侧图标浏览…" : "点击右侧文件夹图标选择目标目录…";

        const is115To115 = s.kind === "115" && d.kind === "115" && Number(s.account_id || 0) !== Number(d.account_id || 0);
        $("#bkDstHint").textContent = d.kind === "115"
            ? (is115To115
                ? `跨 115 账号镜像同步（${s.account_name || "源账号"} → ${d.account_name || "目标账号"}）：自动走 115 4.0 秒传（0 下载 / 0 上传 / 0 配额），秒级完成！`
                : `目标为「${d.account_name || "115 主账号"}」：支持 4.0 秒传优先（0 配额）+ 阿里云 OSS 流式分片兜底（受 24h 750GB 防封护栏保护）。`)
            : (d.kind === "gdrive"
                ? "目标为 Google Drive：自动跳过同名同哈希/大小文件，其余走零落盘 Resumable 分片直传（支持团队盘）。"
                : (dMt
                    ? `目标为已挂载 ${dm.label}：通过 .hub115.part 临时文件原子校验写入并保留修改时间。`
                    : "目标为本机目录：流式下载至 .hub115.part 临时文件并校验整文件 SHA-1 后原子落盘，保留修改时间。"));

        // 路由预览条
        const sTxt = s.path ? ((s.kind === "gdrive" || isMountEp(s) || s.kind === "115") ? `${s.mount_name || s.account_name || s.drive_name || sm.tag}:${s.path}` : s.path) : "（未选择源目录）";
        const dTxt = d.path ? ((d.kind === "gdrive" || isMountEp(d) || d.kind === "115") ? `${d.mount_name || d.account_name || d.drive_name || dm.tag}:${d.path}` : d.path) : "（未选择目标目录）";
        $("#bkRoutePreview").innerHTML =
            `<span class="bk-r-tag ${sP115Ex ? "p115-ex" : sm.cls}">${esc(sm.tag)}</span><b class="mono">${esc(sTxt)}</b>` +
            `<span class="hint">──→</span>` +
            `<span class="bk-r-tag ${dP115Ex ? "p115-ex" : dm.cls}">${esc(dm.tag)}</span><b class="mono">${esc(dTxt)}</b>`;

        // 同步第 2 步显示（目标为 115 显示秒传/实传选项，其他目标显示流式直传说明）
        const isTo115 = d.kind === "115";
        $("#bkRTransModeWrap").style.display = isTo115 ? "" : "none";
        $("#bkRDirectNote").style.display = isTo115 ? "none" : "";
        if (!isTo115) {
            $("#bkRDirectNoteTxt").textContent = d.kind === "gdrive"
                ? `流式直传模式（${sm.label} → Google Drive）：自动跳过目标已存在文件，其余走 16/32 MiB Resumable 分片直传（零本地临时大盘）。`
                : `流式写入模式（${sm.label} → ${dm.label}）：自动跳过目标同大小/同 SHA-1 文件，其余原子写入并校验完整性。`;
        }
        updateRuleSyncWarn();
    }

    function setWizStep(step) {
        const s = Math.max(1, Math.min(4, Number(step || 1)));
        B.wizStep = s;
        $("#bkRuleTitle").textContent = `${B.editRuleId ? "编辑备份计划" : "添加新备份"} - 第 ${s} 步`;
        $$("#bkWizSteps .bk-step").forEach((btn) => {
            const n = Number(btn.dataset.step);
            btn.classList.toggle("on", n === s);
            btn.classList.toggle("done", n < s);
        });
        $$("#bkRuleModal [data-wizpane]").forEach((p) => {
            p.style.display = Number(p.dataset.wizpane) === s ? "" : "none";
        });
        $("#bkWizPrevBtn").style.display = s > 1 ? "" : "none";
        $("#bkWizNextBtn").style.display = s < 4 ? "" : "none";
        $("#bkRuleSaveBtn").style.display = (s === 4 || B.editRuleId) ? "" : "none";
    }

    function validateStep1() {
        // 同步本机手输路径
        if (B.srcEp.kind === "local" && !isMountEp(B.srcEp)) {
            const p = $("#bkSrcPathInp").value.trim();
            B.srcEp.id = p;
            B.srcEp.path = p;
        }
        if (B.dstEp.kind === "local" && !isMountEp(B.dstEp)) {
            const p = $("#bkDstPathInp").value.trim();
            B.dstEp.id = p;
            B.dstEp.path = p;
        }
        if (B.srcEp.kind === "gdrive" && !B.srcEp.drive_id) {
            toast("请先在「云盘文件」添加一个 Google Drive 账号，或切换其他源存储", "err");
            return false;
        }
        if (isMountEp(B.srcEp) && !Number(B.srcEp.mount_id || 0)) {
            toast("请先在「云盘文件」侧栏点击「+ 添加」挂载对应存储", "err");
            return false;
        }
        if (!B.srcEp.path) {
            toast("请先选择源目录路径", "err");
            return false;
        }
        if (B.dstEp.kind === "gdrive" && !B.dstEp.drive_id) {
            toast("请先选择一个目标 Google Drive 账号，或切换其他目标存储", "err");
            return false;
        }
        if (isMountEp(B.dstEp) && !Number(B.dstEp.mount_id || 0)) {
            toast("请选择一个可写的挂载存储作为备份目标", "err");
            return false;
        }
        if (!B.dstEp.path) {
            toast("请先选择目标保存目录路径", "err");
            return false;
        }
        if (!$("#bkRName").value.trim()) {
            const leaf = (B.srcEp.path.replace(/[\\/]+$/, "").split(/[\\/]/).pop() || B.srcEp.kind);
            const dTag = (KIND_META[B.dstEp.kind] || {}).tag || B.dstEp.kind;
            $("#bkRName").value = `${leaf} → ${dTag}`;
        }
        return true;
    }

    function updateRuleSyncWarn() {
        const sm = $("#bkRSyncMode").dataset.val;
        const tm = $("#bkRTransMode").dataset.val;
        const w = $("#bkRSyncWarn");
        if (!w) return;
        if (sm === "sync") {
            w.style.display = "block";
            if (B.dstEp.kind === "115" && tm === "rapid_then_upload") {
                w.innerHTML = "⚡ <b>严格镜像保护</b>：只要本轮存在配额延后/上传中/失败项，将自动<b>暂缓删除 115 多余文件</b>，直到全部上传完成后再收敛清理。";
            } else {
                w.innerHTML = "⚠ <b>镜像同步提示</b>：目标目录中源端不存在的多余文件与空目录将被清理；安全保护禁止直接对根目录执行 sync。";
            }
        } else {
            w.style.display = "none";
        }
    }

    function updateRuleSchedUi() {
        const sk = $("#bkRSchedKind").value;
        $("#bkRCronWrap").style.display = sk === "cron" ? "" : "none";
        $("#bkRIntWrap").style.display = sk === "interval" ? "" : "none";
        if (sk === "cron") previewRuleCron();
    }

    function previewRuleCron() {
        clearTimeout(B.cronTimer);
        const expr = $("#bkRCron").value.trim();
        const el = $("#bkRCronPreview");
        if (!expr) { el.textContent = ""; return; }
        B.cronTimer = setTimeout(async () => {
            try {
                const r = await api("/api/backup/cron/preview", { body: { cron: expr } });
                el.style.color = "var(--success)";
                el.textContent = "✓ 未来触发时间：" + (r.next_runs || []).join("  /  ");
            } catch (e) {
                el.style.color = "var(--danger)";
                el.textContent = "✕ " + e.message;
            }
        }, 280);
    }

    function collectFilterPayload() {
        return {
            preset: $("#bkRFltPreset").dataset.val || "all",
            skip_temp_files: $("#bkRFltSkipTmp").checked,
            min_size_mb: Number($("#bkRFltMinMb").value || 0),
            max_size_mb: Number($("#bkRFltMaxMb").value || 0),
            min_age_sec: Number($("#bkRFltMinAge").value || 0),
            include_exts: $("#bkRFltIncExt").value.trim(),
            exclude_exts: $("#bkRFltExcExt").value.trim(),
            exclude_dirs: $("#bkRFltExcDir").value.trim(),
            include_patterns: $("#bkRFltIncPat").value,
            exclude_patterns: $("#bkRFltExcPat").value,
        };
    }

    function fillFilterForm(f) {
        f = f || {};
        setSegVal("#bkRFltPreset", "fp", f.preset || f.file_filter || "all");
        $("#bkRFltSkipTmp").checked = f.skip_temp_files !== false;
        $("#bkRFltMinMb").value = Number(f.min_size_mb || 0);
        $("#bkRFltMaxMb").value = Number(f.max_size_mb || 0);
        $("#bkRFltMinAge").value = Number(f.min_age_sec || 0);
        $("#bkRFltIncExt").value = Array.isArray(f.include_exts) ? f.include_exts.join(", ") : (f.include_exts || "");
        $("#bkRFltExcExt").value = Array.isArray(f.exclude_exts) ? f.exclude_exts.join(", ") : (f.exclude_exts || "");
        $("#bkRFltExcDir").value = Array.isArray(f.exclude_dirs)
            ? f.exclude_dirs.join(", ")
            : (f.exclude_dirs !== undefined ? f.exclude_dirs : "@eaDir, #recycle, .deletedByTMM, .DS_Store");
        $("#bkRFltIncPat").value = Array.isArray(f.include_patterns) ? f.include_patterns.join("\n") : (f.include_patterns || "");
        $("#bkRFltExcPat").value = Array.isArray(f.exclude_patterns) ? f.exclude_patterns.join("\n") : (f.exclude_patterns || "");
        $("#bkRFltTestOut").style.display = "none";
    }

    async function runFilterTest() {
        const sample = $("#bkRFltTestPath").value.trim();
        if (!sample) { toast("请先输入一个测试文件名或相对路径", "info"); return; }
        const outEl = $("#bkRFltTestOut");
        try {
            const r = await api("/api/backup/filters/test", {
                body: {
                    filters: collectFilterPayload(),
                    sample_path: sample,
                    size_mb: Number($("#bkRFltTestMb").value || 0),
                },
            });
            const res = r.result || {};
            outEl.style.display = "block";
            outEl.className = "bk-flt-test-out " + (res.matched ? "ok" : "no");
            outEl.innerHTML = res.matched
                ? `✓ <b>放行传输</b>：${esc(res.reason)}`
                : `✕ <b>已拦截过滤</b>：${esc(res.reason)}`;
        } catch (e) {
            outEl.style.display = "block";
            outEl.className = "bk-flt-test-out no";
            outEl.textContent = "✕ 规则校验失败：" + e.message;
        }
    }

    async function openRuleModal(rule) {
        if (!B.drives.length) {
            try { B.drives = (await api("/api/clouds")).drives || []; } catch (_) {}
        }
        try { B.mounts = (await api("/api/mounts")).mounts || []; } catch (_) {}
        try { B.p115Accounts = (await api("/api/p115-accounts")).accounts || []; } catch (_) {}
        if (!B.shortcuts) {
            try { B.shortcuts = await api("/api/drive/shortcuts"); } catch (_) {}
        }
        const refP115Ids = [];
        if (rule) {
            if (rule.src_endpoint && rule.src_endpoint.kind === "115") refP115Ids.push(rule.src_endpoint.account_id);
            if (rule.dst_endpoint && rule.dst_endpoint.kind === "115") refP115Ids.push(rule.dst_endpoint.account_id);
        }
        populateGdSelects();
        populate115Selects(refP115Ids);

        B.editRuleId = rule ? Number(rule.id) : null;
        if (rule) {
            const sep = rule.src_endpoint || { kind: "gdrive", drive_id: rule.drive_id || 0, drive_name: rule.drive_name || "Google Drive", id: ((rule.src || [])[0] || {}).id || "root", path: rule.src_path || "/" };
            const dep = rule.dst_endpoint || { kind: "115", drive_id: 0, drive_name: "115 主账号", id: rule.dst_cid || "0", path: rule.dst_path || "/" };
            B.srcEp = Object.assign({ kind: "gdrive", drive_id: 0, account_id: 0, account_name: "", drive_name: "", id: "", path: "", corpus: "my_drive", shared_drive_id: "" }, sep);
            B.dstEp = Object.assign({ kind: "115", drive_id: 0, account_id: 0, account_name: "", drive_name: "", id: "", path: "", corpus: "", shared_drive_id: "" }, dep);
            $("#bkRName").value = rule.name || "";
            setSegVal("#bkRTransMode", "tm", rule.transfer_mode || "rapid_then_upload");
            setSegVal("#bkRSyncMode", "sm", rule.sync_mode || "sync");
            setSegVal("#bkRDirMode", "dm", rule.dir_mode || "contents");
            $("#bkRConflict").value = rule.conflict || "replace";
            $("#bkRSchedKind").value = rule.schedule_kind || "manual";
            $("#bkRCron").value = rule.cron || "0 3 * * *";
            $("#bkRInterval").value = Number(rule.interval_min || 360);
            $("#bkRConc").value = Number((rule.options && rule.options.concurrency) || 4);
            $("#bkREnabled").checked = rule.enabled !== false;
            $("#bkRClean").checked = !(rule.options && rule.options.clean_empty_dirs === false);
            $("#bkRSkipRunning").checked = !(rule.options && rule.options.skip_if_running === false);
            fillFilterForm(rule.filters || {});
        } else {
            const defGd = B.drives[0] || null;
            B.srcEp = defGd
                ? { kind: "gdrive", drive_id: Number(defGd.id), drive_name: defGd.name, id: "root", path: "", corpus: "my_drive", shared_drive_id: "" }
                : { kind: "local", drive_id: 0, drive_name: "本机目录", id: "", path: "", corpus: "", shared_drive_id: "" };
            B.dstEp = { kind: "115", drive_id: 0, drive_name: "115 主账号", id: "0", path: "", corpus: "", shared_drive_id: "" };
            $("#bkRName").value = "";
            setSegVal("#bkRTransMode", "tm", "rapid_then_upload");
            setSegVal("#bkRSyncMode", "sm", "copy");
            setSegVal("#bkRDirMode", "dm", "contents");
            $("#bkRConflict").value = "replace";
            $("#bkRSchedKind").value = "manual";
            $("#bkRCron").value = "0 3 * * *";
            $("#bkRInterval").value = 360;
            $("#bkRConc").value = 4;
            $("#bkREnabled").checked = true;
            $("#bkRClean").checked = true;
            $("#bkRSkipRunning").checked = true;
            fillFilterForm({});
        }

        syncEndpointUI();
        updateRuleSchedUi();
        setWizStep(1);
        $("#bkRuleModal").classList.add("show");
    }

    async function saveRule() {
        if (!validateStep1()) { setWizStep(1); return; }
        const name = $("#bkRName").value.trim();
        if (!name) { toast("请填写备份计划名称", "err"); setWizStep(1); return; }
        const body = {
            name,
            enabled: $("#bkREnabled").checked,
            src_endpoint: Object.assign({}, B.srcEp),
            dst_endpoint: Object.assign({}, B.dstEp),
            transfer_mode: B.dstEp.kind === "115" ? ($("#bkRTransMode").dataset.val || "rapid_then_upload") : "rapid_then_upload",
            sync_mode: $("#bkRSyncMode").dataset.val || "sync",
            dir_mode: $("#bkRDirMode").dataset.val || "contents",
            conflict: $("#bkRConflict").value,
            filters: collectFilterPayload(),
            schedule_kind: $("#bkRSchedKind").value,
            cron: $("#bkRCron").value.trim(),
            interval_min: Number($("#bkRInterval").value || 360),
            options: {
                clean_empty_dirs: $("#bkRClean").checked,
                concurrency: Number($("#bkRConc").value || 4),
                skip_if_running: $("#bkRSkipRunning").checked,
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

    // ============================================================ 统一多存储目录选择器弹窗（GD / 115 / 本机 / 挂载存储）
    async function openDirPicker(role) {
        const ep = role === "src" ? B.srcEp : B.dstEp;
        B.dpRole = role;
        B.dpKind = ep.kind;
        B.dpDriveId = Number(ep.drive_id || 0);
        B.dpAccountId = ep.kind === "115" ? Number(ep.account_id || 0) : 0;
        B.dpAccountName = ep.kind === "115" ? p115LabelOf(B.dpAccountId, ep.account_name || ep.drive_name) : "";
        B.dpMountId = isMountEp(ep) ? Number(ep.mount_id || 0) : 0;
        B.dpMountName = isMountEp(ep) ? (ep.mount_name || ep.drive_name || "") : "";
        B.dpCorpus = ep.corpus || "my_drive";
        B.dpSharedDriveId = ep.shared_drive_id || "";
        B.dpCurId = ep.id || (ep.kind === "115" ? "0" : (ep.kind === "gdrive" ? "root" : ""));
        B.dpCurPath = ep.path || (B.dpMountId > 0 ? "/" : "");
        B.dpPage = 1;

        if (B.dpKind === "gdrive" && !B.dpDriveId) {
            toast("请先添加一个 Google Drive 账号", "err");
            return;
        }
        if (isMountEp(ep) && !B.dpMountId) {
            toast("请先在「云盘文件」挂载对应存储", "err");
            return;
        }
        const roleZh = role === "src" ? "选择源目录" : "选择目标保存目录";
        const km = KIND_META[B.dpKind] || KIND_META.gdrive;
        const mObj = B.dpMountId > 0 ? B.mounts.find((x) => Number(x.id) === B.dpMountId) : null;
        const titleLbl = B.dpKind === "gdrive"
            ? (ep.drive_name || "Google Drive")
            : (B.dpKind === "115" ? (B.dpAccountName || "115 主账号") : (B.dpMountId > 0 ? (B.dpMountName || km.label) : km.label));
        $("#bkDpTitle").textContent = `${roleZh} · ${titleLbl}`;
        $("#bkDpGdSpace").style.display = B.dpKind === "gdrive" ? "" : "none";
        $("#bkDpMkdirBtn").style.display = (B.dpKind === "local" && B.dpMountId === 0) || (B.dpMountId > 0 && !(mObj && mObj.options && mObj.options.read_only)) ? "" : "none";
        $("#bkDpPager").style.display = "none";
        $("#bkDpQuick").innerHTML = "";
        $("#bkDpCrumb").innerHTML = "";
        $("#bkDpList").innerHTML = `<div class="empty" style="padding:26px 0">加载目录中…</div>`;
        $("#bkDirPickerModal").classList.add("show");

        if (B.dpKind === "gdrive") {
            await loadDpGdSpaces();
        } else if (B.dpKind === "115") {
            if (B.dpAccountId === 0) {
                if (!B.shortcuts) {
                    try { B.shortcuts = await api("/api/drive/shortcuts"); } catch (_) {}
                }
                renderDp115Quick();
            } else {
                $("#bkDpQuick").innerHTML = `<button type="button" data-dpq="0">${esc(B.dpAccountName || "115")} 根目录</button>`;
            }
            await loadDp115Dir();
        } else if (B.dpMountId > 0) {
            await loadDpMountDir(B.dpCurId);
        } else if (B.dpKind === "local") {
            await loadDpLocalDir(B.dpCurPath);
        }
    }

    async function loadDpGdSpaces() {
        const sel = $("#bkDpGdSpace");
        sel.innerHTML = `<option value="my_drive|root|">我的云端硬盘</option>`;
        try {
            const r = await api(`/api/gd/${B.dpDriveId}/roots`);
            const sds = r.shared_drives || [];
            const opts = [`<option value="my_drive|root|">我的云端硬盘</option>`];
            for (const sd of sds) {
                opts.push(`<option value="shared_drive|${esc(sd.id)}|${esc(sd.id)}">团队盘：${esc(sd.name)}</option>`);
            }
            sel.innerHTML = opts.join("");
            if (B.dpCorpus === "shared_drive" && B.dpSharedDriveId) {
                sel.value = `shared_drive|${B.dpSharedDriveId}|${B.dpSharedDriveId}`;
            }
        } catch (_) {}
        await loadDpGdDir();
    }

    async function loadDpGdDir() {
        const seq = ++B.dpSeq;
        const listEl = $("#bkDpList");
        listEl.innerHTML = `<div class="empty" style="padding:24px 0">加载 Google Drive 目录…</div>`;
        try {
            const p = new URLSearchParams({
                folder: B.dpCurId || "root",
                corpus: B.dpCorpus || "my_drive",
                drive_id: B.dpSharedDriveId || "",
                limit: "200",
                order: "name",
                asc: "1",
            });
            const d = await api(`/api/gd/${B.dpDriveId}/list?${p.toString()}`);
            if (seq !== B.dpSeq) return;
            B.dpCrumbs = (d.path && d.path.length)
                ? d.path.map((n) => ({ id: n.id, name: n.name }))
                : [{ id: B.dpCurId || "root", name: "我的云端硬盘" }];
            B.dpCurPath = "/" + B.dpCrumbs.map((n) => n.name).join("/");
            $("#bkDpCrumb").innerHTML = B.dpCrumbs.map((n, i) =>
                `${i > 0 ? '<span class="sep">/</span>' : ""}<button type="button" class="${i === B.dpCrumbs.length - 1 ? "cur" : ""}" data-dpnode="${esc(n.id)}">${esc(n.name)}</button>`
            ).join("");
            const dirs = (d.items || []).filter((x) => x.is_dir);
            listEl.innerHTML = dirs.length
                ? dirs.map((x) => `<div class="drv-mv-row" data-dpdir="${esc(x.id)}">${ic("folder")}<span>${esc(x.name)}</span></div>`).join("")
                : `<div class="empty" style="padding:24px 0">此目录下无子文件夹</div>`;
            $("#bkDpCurBar").textContent = "已选路径：" + B.dpCurPath;
        } catch (e) {
            if (seq !== B.dpSeq) return;
            listEl.innerHTML = `<div class="empty" style="padding:24px 0;color:var(--danger)">${esc(e.message)}</div>`;
        }
    }

    function renderDp115Quick() {
        const maps = ((B.shortcuts && B.shortcuts.mappings) || []).filter((m) => m.cid);
        $("#bkDpQuick").innerHTML = [`<button type="button" data-dpq="0">115 根目录</button>`]
            .concat(maps.slice(0, 6).map((m) => `<button type="button" data-dpq="${esc(m.cid)}">${esc(m.label || m.name)}</button>`))
            .join("");
    }

    async function loadDp115Dir() {
        const seq = ++B.dpSeq;
        const listEl = $("#bkDpList");
        const isEx = B.dpAccountId > 0;
        const accLbl = isEx ? (B.dpAccountName || `115 #${B.dpAccountId}`) : "115 根目录";
        listEl.innerHTML = `<div class="empty" style="padding:24px 0">加载 ${esc(accLbl)} 目录…</div>`;
        try {
            const off = (Math.max(1, B.dpPage) - 1) * 100;
            const url = isEx
                ? `/api/p115/${B.dpAccountId}/list?cid=${encodeURIComponent(B.dpCurId || "0")}&offset=${off}&limit=100&dirs_only=1`
                : `/api/drive/list?cid=${encodeURIComponent(B.dpCurId || "0")}&offset=${off}&limit=100&dirs_only=1`;
            const d = await api(url);
            if (seq !== B.dpSeq) return;
            B.dpTotal = Number(d.count || 0);
            const pathNodes = d.path || [];
            B.dpCrumbs = [{ id: "0", name: isEx ? `${accLbl} 根目录` : "115 根目录" }, ...pathNodes.map((n) => ({ id: n.cid || n.id, name: n.name }))];
            B.dpCurPath = pathNodes.length ? ("/" + pathNodes.map((n) => n.name).join("/")) : "/根目录";
            $("#bkDpCrumb").innerHTML = B.dpCrumbs.map((n, i) =>
                `${i > 0 ? '<span class="sep">/</span>' : ""}<button type="button" class="${i === B.dpCrumbs.length - 1 ? "cur" : ""}" data-dpnode="${esc(n.id)}">${esc(n.name)}</button>`
            ).join("");
            const dirs = (d.items || []).filter((x) => x.is_dir);
            listEl.innerHTML = dirs.length
                ? dirs.map((x) => `<div class="drv-mv-row" data-dpdir="${esc(x.id)}">${ic("folder")}<span>${esc(x.name)}</span></div>`).join("")
                : `<div class="empty" style="padding:24px 0">此目录下无子文件夹</div>`;
            const tp = Math.max(1, Math.ceil(B.dpTotal / 100));
            const pg = $("#bkDpPager");
            if (tp > 1) {
                pg.style.display = "flex";
                pg.innerHTML = `<span class="hint">第 ${B.dpPage}/${tp} 页</span>
                    <div style="display:flex;gap:6px">
                        <button class="btn btn-ghost btn-xs" type="button" data-dppg="${B.dpPage - 1}" ${B.dpPage <= 1 ? "disabled" : ""}>上一页</button>
                        <button class="btn btn-ghost btn-xs" type="button" data-dppg="${B.dpPage + 1}" ${B.dpPage >= tp ? "disabled" : ""}>下一页</button>
                    </div>`;
            } else {
                pg.style.display = "none";
            }
            $("#bkDpCurBar").textContent = "已选路径：" + B.dpCurPath;
        } catch (e) {
            if (seq !== B.dpSeq) return;
            listEl.innerHTML = `<div class="empty" style="padding:24px 0;color:var(--danger)">${esc(e.message)}</div>`;
        }
    }

    async function loadDpLocalDir(targetPath) {
        const seq = ++B.dpSeq;
        const listEl = $("#bkDpList");
        listEl.innerHTML = `<div class="empty" style="padding:24px 0">加载本机目录…</div>`;
        try {
            const d = await api(`/api/local/list?path=${encodeURIComponent(targetPath || "")}&dirs_only=1`);
            if (seq !== B.dpSeq) return;
            B.dpCurId = d.path;
            B.dpCurPath = d.path;
            $("#bkDpQuick").innerHTML = (d.quick_roots || [])
                .map((q) => `<button type="button" data-dpq="${esc(q.path)}">${esc(q.name)}</button>`)
                .join("");
            const crumbs = d.crumbs || [];
            $("#bkDpCrumb").innerHTML = crumbs.map((n, i) =>
                `${i > 0 ? '<span class="sep">/</span>' : ""}<button type="button" class="${i === crumbs.length - 1 ? "cur" : ""}" data-dpnode="${esc(n.path)}">${esc(n.name)}</button>`
            ).join("");
            const dirs = d.items || [];
            listEl.innerHTML = dirs.length
                ? dirs.map((x) => `<div class="drv-mv-row" data-dpdir="${esc(x.path)}">${ic("folder")}<span>${esc(x.name)}</span></div>`).join("")
                : `<div class="empty" style="padding:24px 0">此目录下无可见子文件夹（已自动隐藏系统与配置保护目录）</div>`;
            $("#bkDpCurBar").textContent = "已选本机路径：" + B.dpCurPath;
        } catch (e) {
            if (seq !== B.dpSeq) return;
            listEl.innerHTML = `<div class="empty" style="padding:24px 0;color:var(--danger)">${esc(e.message)}</div>`;
        }
    }

    async function loadDpMountDir(relPath) {
        const seq = ++B.dpSeq;
        const listEl = $("#bkDpList");
        listEl.innerHTML = `<div class="empty" style="padding:24px 0">加载挂载目录…</div>`;
        try {
            const d = await api(`/api/mounts/${B.dpMountId}/list?path=${encodeURIComponent(relPath || "")}&dirs_only=1&limit=500`);
            if (seq !== B.dpSeq) return;
            B.dpCurId = d.path || "";
            B.dpCurPath = B.dpCurId ? `/${B.dpCurId}` : "/";
            $("#bkDpQuick").innerHTML = `<button type="button" data-dpq="">根目录 /</button>`;
            const crumbs = d.crumbs || [{ id: "", name: B.dpMountName || "根目录" }];
            $("#bkDpCrumb").innerHTML = crumbs.map((n, i) =>
                `${i > 0 ? '<span class="sep">/</span>' : ""}<button type="button" class="${i === crumbs.length - 1 ? "cur" : ""}" data-dpnode="${esc(n.id)}">${esc(n.name)}</button>`
            ).join("");
            const dirs = (d.items || []).filter((x) => x.is_dir);
            listEl.innerHTML = dirs.length
                ? dirs.map((x) => `<div class="drv-mv-row" data-dpdir="${esc(x.id)}">${ic("folder")}<span>${esc(x.name)}</span></div>`).join("")
                : `<div class="empty" style="padding:24px 0">此目录下无子文件夹</div>`;
            $("#bkDpCurBar").textContent = `已选挂载路径：${B.dpMountName || ""} : ${B.dpCurPath}`;
        } catch (e) {
            if (seq !== B.dpSeq) return;
            listEl.innerHTML = `<div class="empty" style="padding:24px 0;color:var(--danger)">${esc(e.message)}</div>`;
        }
    }

    function confirmDirPicker() {
        const ep = B.dpRole === "src" ? B.srcEp : B.dstEp;
        ep.kind = B.dpKind;
        ep.id = B.dpCurId;
        ep.path = B.dpCurPath;
        if (B.dpKind === "gdrive") {
            ep.drive_id = B.dpDriveId;
            ep.mount_id = 0;
            ep.mount_name = "";
            const drv = B.drives.find((x) => Number(x.id) === Number(B.dpDriveId));
            ep.drive_name = drv ? drv.name : "Google Drive";
            ep.corpus = B.dpCorpus;
            ep.shared_drive_id = B.dpSharedDriveId;
        } else if (B.dpKind === "115") {
            ep.drive_id = 0;
            ep.mount_id = 0;
            ep.mount_name = "";
            ep.account_id = B.dpAccountId || 0;
            ep.account_name = p115LabelOf(ep.account_id, B.dpAccountName);
            ep.drive_name = ep.account_name;
            ep.corpus = "";
            ep.shared_drive_id = "";
        } else if (B.dpMountId > 0) {
            ep.drive_id = 0;
            ep.mount_id = B.dpMountId;
            ep.mount_name = B.dpMountName;
            ep.drive_name = B.dpMountName;
            ep.corpus = "";
            ep.shared_drive_id = "";
        } else {
            ep.drive_id = 0;
            ep.mount_id = 0;
            ep.mount_name = "";
            ep.drive_name = "本机目录";
            ep.corpus = "";
            ep.shared_drive_id = "";
        }
        $("#bkDirPickerModal").classList.remove("show");
        syncEndpointUI();
    }

    // ============================================================ 事件绑定
    function bindBackup() {
        $("#bkAddRuleBtn").onclick = () => openRuleModal(null);
        $("#bkEditLimitsBtn").onclick = openLimitsModal;
        $("#bkLimitsSaveBtn").onclick = saveLimits;
        $("#bkAdjustBtn").onclick = openAdjustModal;
        $("#bkAdjustSaveBtn").onclick = saveAdjust;
        $("#bkOpenDrawerBtn").onclick = () => go("tasks");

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

        // 规则卡片列表事件
        $("#bkRulesGrid").addEventListener("click", async (ev) => {
            const jb = ev.target.closest("button[data-bkjob]");
            if (jb) { go("tasks/" + Number(jb.dataset.bkjob)); return; }
            const ab = ev.target.closest("button[data-bkact]");
            if (!ab || ab.disabled) return;
            const rid = Number(ab.dataset.rid);
            const act = ab.dataset.bkact;
            const rule = B.rules.find((x) => Number(x.id) === rid);
            if (act === "edit" && rule) { openRuleModal(rule); return; }
            if (act === "run") {
                ab.disabled = true;
                try {
                    const res = await api(`/api/backup/rules/${rid}/run`, { body: {} });
                    toast(`已启动备份任务 #${res.job_id}`, "ok");
                    if (window.HubRapid) window.HubRapid.pollJobs().catch(() => {});
                    await pollLive();
                    scheduleNextPoll(350);
                } catch (e) {
                    toast(e.message, "err");
                    ab.disabled = false;
                }
                return;
            }
            if (act === "delete" && rule) {
                const ok = await confirmDlg("移除备份计划", `确定移除备份计划「<b>${esc(rule.name)}</b>」？<br><span class="hint">不会删除任何云端或本机文件。</span>`, { ok: "移除", danger: true });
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

        // 4 步向导导航
        $("#bkWizSteps").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-step]");
            if (!b) return;
            const tgt = Number(b.dataset.step);
            if (tgt > 1 && B.wizStep === 1 && !validateStep1()) return;
            setWizStep(tgt);
        });
        $("#bkWizPrevBtn").onclick = () => setWizStep(B.wizStep - 1);
        $("#bkWizNextBtn").onclick = () => {
            if (B.wizStep === 1 && !validateStep1()) return;
            setWizStep(B.wizStep + 1);
        };
        $("#bkRuleSaveBtn").onclick = saveRule;

        // 第 1 步：源/目标存储切换与浏览
        const handleProvChange = (role, selVal) => {
            const ep = role === "src" ? B.srcEp : B.dstEp;
            ep.path = "";
            ep.corpus = selVal === "gdrive" ? "my_drive" : "";
            ep.shared_drive_id = "";
            ep.mount_id = 0;
            ep.mount_name = "";
            ep.account_id = 0;
            ep.account_name = "";
            if (selVal === "gdrive") {
                ep.kind = "gdrive";
                const drv = B.drives[0] || null;
                ep.drive_id = drv ? Number(drv.id) : 0;
                ep.drive_name = drv ? drv.name : "Google Drive";
                ep.id = "root";
            } else if (selVal === "115") {
                ep.kind = "115";
                ep.drive_id = 0;
                ep.account_id = 0;
                ep.account_name = "115 主账号";
                ep.drive_name = "115 主账号";
                ep.id = "0";
            } else if (selVal === "mount_local" || selVal === "smb" || selVal === "sftp") {
                const mk = selVal === "mount_local" ? "local" : selVal;
                ep.kind = mk;
                ep.drive_id = 0;
                const list = (B.mounts || []).filter((m) => m.kind === mk && m.enabled !== false && (role !== "dst" || !(m.options && m.options.read_only)));
                if (list.length) {
                    ep.mount_id = Number(list[0].id);
                    ep.mount_name = list[0].name;
                    ep.drive_name = list[0].name;
                } else {
                    ep.drive_name = KIND_META[mk].label;
                }
                ep.id = "";
                ep.path = "/";
            } else {
                ep.kind = "local";
                ep.drive_id = 0;
                ep.drive_name = "本机目录";
                ep.id = "";
            }
            syncEndpointUI();
        };
        $("#bkSrcProv").onchange = () => handleProvChange("src", $("#bkSrcProv").value);
        $("#bkDstProv").onchange = () => handleProvChange("dst", $("#bkDstProv").value);
        const handleMountSel = (role, midVal) => {
            const ep = role === "src" ? B.srcEp : B.dstEp;
            const mid = Number(midVal || 0);
            const m = (B.mounts || []).find((x) => Number(x.id) === mid);
            ep.mount_id = mid;
            ep.mount_name = m ? m.name : "";
            ep.drive_name = m ? m.name : "";
            ep.id = "";
            ep.path = "/";
            syncEndpointUI();
        };
        $("#bkSrcMountSel").onchange = () => handleMountSel("src", $("#bkSrcMountSel").value);
        $("#bkDstMountSel").onchange = () => handleMountSel("dst", $("#bkDstMountSel").value);
        const handle115Sel = (role, aidVal) => {
            const ep = role === "src" ? B.srcEp : B.dstEp;
            const aid = Number(aidVal || 0);
            ep.account_id = aid;
            ep.account_name = p115LabelOf(aid, "");
            ep.drive_name = ep.account_name;
            ep.id = "0";
            ep.path = "";
            syncEndpointUI();
        };
        const s115SelEl = $("#bkSrc115Sel");
        const d115SelEl = $("#bkDst115Sel");
        if (s115SelEl) s115SelEl.onchange = () => handle115Sel("src", s115SelEl.value);
        if (d115SelEl) d115SelEl.onchange = () => handle115Sel("dst", d115SelEl.value);
        $("#bkSrcGdSel").onchange = () => {
            const did = Number($("#bkSrcGdSel").value || 0);
            const drv = B.drives.find((x) => Number(x.id) === did);
            B.srcEp.drive_id = did;
            B.srcEp.drive_name = drv ? drv.name : "Google Drive";
            B.srcEp.id = "root";
            B.srcEp.path = "";
            syncEndpointUI();
        };
        $("#bkDstGdSel").onchange = () => {
            const did = Number($("#bkDstGdSel").value || 0);
            const drv = B.drives.find((x) => Number(x.id) === did);
            B.dstEp.drive_id = did;
            B.dstEp.drive_name = drv ? drv.name : "Google Drive";
            B.dstEp.id = "root";
            B.dstEp.path = "";
            syncEndpointUI();
        };
        $("#bkSrcPathInp").addEventListener("click", () => { if (!(B.srcEp.kind === "local" && !isMountEp(B.srcEp))) openDirPicker("src"); });
        $("#bkDstPathInp").addEventListener("click", () => { if (!(B.dstEp.kind === "local" && !isMountEp(B.dstEp))) openDirPicker("dst"); });
        $("#bkSrcPathInp").addEventListener("input", () => {
            if (B.srcEp.kind === "local" && !isMountEp(B.srcEp)) { B.srcEp.id = B.srcEp.path = $("#bkSrcPathInp").value.trim(); syncEndpointUI(); }
        });
        $("#bkDstPathInp").addEventListener("input", () => {
            if (B.dstEp.kind === "local" && !isMountEp(B.dstEp)) { B.dstEp.id = B.dstEp.path = $("#bkDstPathInp").value.trim(); syncEndpointUI(); }
        });
        $("#bkSrcBrowseBtn").onclick = () => openDirPicker("src");
        $("#bkDstBrowseBtn").onclick = () => openDirPicker("dst");
        $("#bkSwapEpBtn").onclick = () => {
            const tmp = Object.assign({}, B.srcEp);
            B.srcEp = Object.assign({}, B.dstEp);
            B.dstEp = tmp;
            syncEndpointUI();
        };

        // 第 2、3、4 步控件事件
        $("#bkRTransMode").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-tm]");
            if (b) { setSegVal("#bkRTransMode", "tm", b.dataset.tm); updateRuleSyncWarn(); }
        });
        $("#bkRSyncMode").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-sm]");
            if (b) { setSegVal("#bkRSyncMode", "sm", b.dataset.sm); updateRuleSyncWarn(); }
        });
        $("#bkRDirMode").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-dm]");
            if (b) setSegVal("#bkRDirMode", "dm", b.dataset.dm);
        });
        $("#bkRSchedKind").addEventListener("change", updateRuleSchedUi);
        $("#bkRCron").addEventListener("input", previewRuleCron);

        $("#bkRFltPreset").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-fp]");
            if (b) setSegVal("#bkRFltPreset", "fp", b.dataset.fp);
        });
        $("#bkRFltTestBtn").onclick = runFilterTest;
        $("#bkRFltTestPath").addEventListener("keydown", (ev) => { if (ev.key === "Enter") runFilterTest(); });

        // 统一目录选择器弹窗事件
        $("#bkDpGdSpace").onchange = () => {
            const [ck, fid, sdid] = String($("#bkDpGdSpace").value || "my_drive|root|").split("|");
            B.dpCorpus = ck || "my_drive";
            B.dpCurId = fid || "root";
            B.dpSharedDriveId = sdid || "";
            loadDpGdDir();
        };
        $("#bkDpQuick").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-dpq]");
            if (!b) return;
            if (B.dpKind === "115") { B.dpCurId = b.dataset.dpq; B.dpPage = 1; loadDp115Dir(); }
            else if (B.dpMountId > 0) { loadDpMountDir(b.dataset.dpq); }
            else if (B.dpKind === "local") { loadDpLocalDir(b.dataset.dpq); }
        });
        $("#bkDpCrumb").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-dpnode]");
            if (!b || b.classList.contains("cur")) return;
            if (B.dpKind === "gdrive") { B.dpCurId = b.dataset.dpnode; loadDpGdDir(); }
            else if (B.dpKind === "115") { B.dpCurId = b.dataset.dpnode; B.dpPage = 1; loadDp115Dir(); }
            else if (B.dpMountId > 0) { loadDpMountDir(b.dataset.dpnode); }
            else if (B.dpKind === "local") { loadDpLocalDir(b.dataset.dpnode); }
        });
        $("#bkDpList").addEventListener("click", (ev) => {
            const row = ev.target.closest("[data-dpdir]");
            if (!row) return;
            if (B.dpKind === "gdrive") { B.dpCurId = row.dataset.dpdir; loadDpGdDir(); }
            else if (B.dpKind === "115") { B.dpCurId = row.dataset.dpdir; B.dpPage = 1; loadDp115Dir(); }
            else if (B.dpMountId > 0) { loadDpMountDir(row.dataset.dpdir); }
            else if (B.dpKind === "local") { loadDpLocalDir(row.dataset.dpdir); }
        });
        $("#bkDpPager").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-dppg]");
            if (!b || b.disabled) return;
            B.dpPage = Math.max(1, Number(b.dataset.dppg || 1));
            loadDp115Dir();
        });
        $("#bkDpMkdirBtn").onclick = async () => {
            if (B.dpMountId > 0) {
                const nm = window.prompt(`在 ${B.dpCurPath} 下新建文件夹：`, "");
                if (!nm || !nm.trim()) return;
                try {
                    const res = await api(`/api/mounts/${B.dpMountId}/mkdir`, { body: { path: B.dpCurId, name: nm.trim() } });
                    toast(`已创建目录 ${nm.trim()}`, "ok");
                    await loadDpMountDir(res.path || B.dpCurId);
                } catch (e) {
                    toast(e.message, "err");
                }
                return;
            }
            if (B.dpKind !== "local") return;
            const nm = window.prompt(`在 ${B.dpCurPath} 下新建文件夹：`, "");
            if (!nm || !nm.trim()) return;
            try {
                const res = await api("/api/local/mkdir", { body: { parent: B.dpCurPath, name: nm.trim() } });
                toast(`已创建目录 ${res.name}`, "ok");
                await loadDpLocalDir(res.path);
            } catch (e) {
                toast(e.message, "err");
            }
        };
        $("#bkDpConfirmBtn").onclick = confirmDirPicker;
    }

    bindBackup();

    window.HubBackup = { load, onLeave, prewarm };

    if (location.hash === "#backup" || location.hash.startsWith("#backup/")) {
        load().catch((e) => toast(e.message, "err"));
    }
})();
