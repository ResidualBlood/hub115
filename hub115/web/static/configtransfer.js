/* hub115 系统设置 -> 备份迁移（配置与云盘凭据跨机导出 / 四步预演导入向导 / 本机回滚快照） */
(function () {
    "use strict";
    const H = window.Hub;
    if (!H) return;
    const { $, $$, esc, ic, api, toast, confirmDlg, fmtBytes, fmtShortTs } = H;

    const ACT_ZH = {
        add: ["新增", "b-green"],
        update: ["更新", "b-blue"],
        keep: ["保留", "b-gray"],
        delete: ["删除", "b-red"],
        skip: ["跳过", "b-amber"],
    };

    const CT = {
        loaded: false,
        inventory: null,
        snapshots: [],
        exportMode: "encrypted", // "encrypted" | "redacted"
        // 导入向导状态
        fileObj: null,
        wizStep: 1,
        sessionId: "",
        inspectData: null,
        planData: null,
        selectedMods: new Set(),
        listStrategy: "merge",
        paramStrategy: "apply",
        pathRules: [], // [{from, to}]
        urlOverrides: {},
        pauseAutomation: true,
        allowUidMismatch: false,
        lastReport: null,
        busy: false,
    };

    function isNonLocalHttp() {
        try {
            if (location.protocol !== "http:") return false;
            const h = (location.hostname || "").toLowerCase();
            return h !== "localhost" && h !== "127.0.0.1" && h !== "::1";
        } catch (_) {
            return false;
        }
    }

    async function ctFetchJson(url, body, opts) {
        opts = opts || {};
        const headers = { "X-Hub115": "1" };
        if (body !== undefined) headers["Content-Type"] = "application/json";
        const r = await fetch(url, {
            method: opts.method || (body !== undefined ? "POST" : "GET"),
            credentials: "same-origin",
            headers,
            body: body !== undefined ? JSON.stringify(body) : undefined,
        });
        if (r.status === 401) {
            location.href = "/login";
            throw new Error("未登录或会话已过期");
        }
        const data = await r.json().catch(() => ({}));
        if (!r.ok || data.ok === false) {
            const err = new Error(data.error || `请求失败 (HTTP ${r.status})`);
            err.status = r.status;
            err.code = data.code || "";
            err.data = data;
            throw err;
        }
        return data;
    }

    function fileToBase64(file) {
        return new Promise((resolve, reject) => {
            const rd = new FileReader();
            rd.onload = () => {
                const res = String(rd.result || "");
                const idx = res.indexOf(",");
                resolve(idx >= 0 ? res.slice(idx + 1) : res);
            };
            rd.onerror = () => reject(new Error("读取本地文件失败"));
            rd.readAsDataURL(file);
        });
    }

    // ============================================================ 加载清单与快照
    async function load() {
        const httpWarn = $("#ctHttpWarn");
        if (httpWarn) httpWarn.style.display = isNonLocalHttp() ? "" : "none";
        try {
            const [inv, snaps] = await Promise.all([
                ctFetchJson("/api/config-transfer/inventory"),
                ctFetchJson("/api/config-transfer/snapshots"),
            ]);
            CT.inventory = inv;
            CT.snapshots = snaps.snapshots || [];
            CT.loaded = true;
            renderExportCard();
            renderSnapshotsCard();
        } catch (e) {
            toast("加载配置迁移状态失败：" + e.message, "err");
        }
    }

    function renderExportCard() {
        const inv = CT.inventory;
        if (!inv) return;
        const box = $("#ctExpMods");
        if (box) {
            const mods = inv.modules || [];
            box.innerHTML = mods.map((m) => `
                <label class="ct-mod-item" title="${esc(m.description)}">
                    <input type="checkbox" class="ct-exp-chk" value="${esc(m.key)}" ${m.default_export ? "checked" : ""}>
                    <div class="ct-mod-meta">
                        <div class="ct-mod-top">
                            <span class="ct-mod-lbl">${esc(m.label)}</span>
                            <span class="badge ${m.count > 0 ? "b-blue" : "b-gray"}">${m.count}</span>
                            ${m.sensitive ? '<span class="ct-sens-tag">含凭据</span>' : ""}
                        </div>
                        <div class="ct-mod-desc">${esc(m.description)}</div>
                    </div>
                </label>`).join("");
        }
        const warnEl = $("#ctExpDecryptWarn");
        const errs = inv.decrypt_errors || [];
        if (warnEl) {
            if (errs.length) {
                warnEl.style.display = "";
                warnEl.innerHTML = `<b>警告：检测到 ${errs.length} 项凭据无法用当前 vault.key 解密</b>，完整导出会被安全拦截以免生成残缺包：`
                    + errs.slice(0, 4).map((x) => `<code>${esc(x.scope)}:${esc(x.name)}</code>`).join("、");
            } else {
                warnEl.style.display = "none";
            }
        }
        const busyEl = $("#ctBusyBanner");
        const btasks = inv.blocking_tasks || [];
        if (busyEl) {
            if (btasks.length) {
                busyEl.style.display = "";
                busyEl.innerHTML = `<b>当前有 ${btasks.length} 个后台任务尚未空闲</b>（不影响导出；执行导入或恢复快照前需先停止）：`
                    + btasks.slice(0, 4).map((t) => esc(t.label)).join(" · ");
            } else {
                busyEl.style.display = "none";
            }
        }
        syncExportModeUI();
    }

    function syncExportModeUI() {
        const enc = CT.exportMode === "encrypted";
        $$("#ctExpModeSeg button").forEach((b) => b.classList.toggle("on", b.dataset.ctmode === CT.exportMode));
        const secBox = $("#ctExpSecretFields");
        if (secBox) secBox.style.display = enc ? "" : "none";
        const hint = $("#ctExpModeHint");
        if (hint) {
            hint.textContent = enc
                ? "加密完整迁移包 (.h115cfg)：含所选云盘与凭据，强制至少 10 位口令加密；请妥善保管口令，忘记后无法恢复。"
                : "脱敏 JSON：按白名单剔除全部 Cookie、API Key、Token、密码、URL 凭据与邮箱，仅用于排查对照，不可用于换机导入。";
        }
        const btn = $("#ctExpBtn");
        if (btn) btn.innerHTML = ic("download") + (enc ? "导出加密迁移包 (.h115cfg)" : "导出脱敏配置 (.json)");
    }

    async function doExport() {
        if (CT.busy) return;
        const mods = $$(".ct-exp-chk", $("#ctExpMods")).filter((c) => c.checked).map((c) => c.value);
        if (!mods.length) {
            toast("请至少勾选一个要导出的配置模块", "err");
            return;
        }
        const enc = CT.exportMode === "encrypted";
        const body = { modules: mods, redact: !enc };
        if (enc) {
            const p1 = ($("#ctExpPass1") && $("#ctExpPass1").value) || "";
            const p2 = ($("#ctExpPass2") && $("#ctExpPass2").value) || "";
            const adm = ($("#ctExpAdminPwd") && $("#ctExpAdminPwd").value) || "";
            if (p1.length < 10) {
                toast("加密口令长度至少需要 10 位", "err");
                return;
            }
            if (p1 !== p2) {
                toast("两次输入的加密口令不一致", "err");
                return;
            }
            if (!adm) {
                toast("导出加密迁移包需要输入当前面板管理员密码进行二次验证", "err");
                return;
            }
            body.passphrase = p1;
            body.admin_password = adm;
            body.include_open_token = !!($("#ctExpIncOt") && $("#ctExpIncOt").checked);
        }

        CT.busy = true;
        const btn = $("#ctExpBtn");
        if (btn) btn.disabled = true;
        try {
            const r = await fetch("/api/config-transfer/export", {
                method: "POST",
                credentials: "same-origin",
                headers: { "Content-Type": "application/json", "X-Hub115": "1" },
                body: JSON.stringify(body),
            });
            if (r.status === 401) { location.href = "/login"; return; }
            if (!r.ok) {
                const errD = await r.json().catch(() => ({}));
                throw new Error(errD.error || `导出失败 (HTTP ${r.status})`);
            }
            const cd = r.headers.get("Content-Disposition") || "";
            const m = /filename="?([^"]+)"?/i.exec(cd);
            const fname = (m && m[1]) || (enc ? "hub115-config.h115cfg" : "hub115-config-redacted.json");
            const blob = await r.blob();
            const url = URL.createObjectURL(blob);
            const a = document.createElement("a");
            a.href = url;
            a.download = fname;
            document.body.appendChild(a);
            a.click();
            a.remove();
            setTimeout(() => URL.revokeObjectURL(url), 4000);
            if ($("#ctExpPass1")) $("#ctExpPass1").value = "";
            if ($("#ctExpPass2")) $("#ctExpPass2").value = "";
            if ($("#ctExpAdminPwd")) $("#ctExpAdminPwd").value = "";
            toast(`已开始下载 ${fname}（${fmtBytes(blob.size)}）`, "ok");
        } catch (e) {
            toast(e.message, "err");
        } finally {
            CT.busy = false;
            if (btn) btn.disabled = false;
        }
    }

    // ============================================================ 回滚快照列表
    function renderSnapshotsCard() {
        const tbody = $("#ctSnapBody");
        if (!tbody) return;
        const list = CT.snapshots || [];
        if (!list.length) {
            tbody.innerHTML = `<tr><td colspan="5" class="hint" style="text-align:center;padding:18px 0">暂无本机回滚快照（每次执行配置导入前将自动生成并保留最近 10 份）</td></tr>`;
            return;
        }
        tbody.innerHTML = list.map((s) => `
            <tr>
                <td class="mono">${esc(s.created_at || s.id)}</td>
                <td>${esc(s.reason || "before_import")}</td>
                <td class="mono">v${esc(s.app_version || "-")}</td>
                <td class="mono">${fmtBytes(s.size_bytes || 0)}</td>
                <td style="text-align:right;white-space:nowrap">
                    <button type="button" class="btn btn-ghost btn-xs" data-ctsnap-act="restore" data-sid="${esc(s.id)}">回滚恢复</button>
                    <button type="button" class="btn btn-soft-danger btn-xs" data-ctsnap-act="delete" data-sid="${esc(s.id)}">删除</button>
                </td>
            </tr>`).join("");
    }

    async function handleSnapAction(act, sid) {
        if (act === "delete") {
            const ok = await confirmDlg("删除回滚快照", `确定删除本机快照 <code>${esc(sid)}</code>？删除后不可恢复。`, { ok: "删除", danger: true });
            if (!ok) return;
            await ctFetchJson("/api/config-transfer/snapshots/delete", { snapshot_id: sid });
            toast("已删除快照", "ok");
            await load();
            return;
        }
        if (act === "restore") {
            openSnapRestoreModal(sid);
        }
    }

    function openSnapRestoreModal(sid) {
        const modal = $("#ctSnapRestoreModal");
        if (!modal) return;
        modal.dataset.sid = sid;
        const lbl = $("#ctSnapRestoreId");
        if (lbl) lbl.textContent = sid;
        const inp = $("#ctSnapRestorePwd");
        if (inp) inp.value = "";
        modal.classList.add("show");
        if (inp) setTimeout(() => inp.focus(), 60);
    }

    async function submitSnapRestore() {
        const modal = $("#ctSnapRestoreModal");
        const sid = (modal && modal.dataset.sid) || "";
        const pwd = ($("#ctSnapRestorePwd") && $("#ctSnapRestorePwd").value) || "";
        if (!pwd) {
            toast("请输入当前面板管理员密码", "err");
            return;
        }
        const btn = $("#ctSnapRestoreOk");
        if (btn) btn.disabled = true;
        try {
            const rep = await ctFetchJson("/api/config-transfer/snapshots/restore", {
                snapshot_id: sid,
                admin_password: pwd,
            });
            modal.classList.remove("show");
            toast("快照回滚完成，已热重载配置", "ok");
            if (rep.web_auth_changed) {
                toast("登录密码已恢复为快照版本，请重新登录", "info");
                setTimeout(() => { location.href = "/login"; }, 1200);
                return;
            }
            await load();
            if (window.Hub && typeof window.Hub.go === "function") window.Hub.go("settings/transfer");
            if (window.HubDrive && typeof window.HubDrive.invalidate === "function") window.HubDrive.invalidate("*", "115");
        } catch (e) {
            const extra = (e.data && Array.isArray(e.data.blocking_tasks) && e.data.blocking_tasks.length)
                ? "：" + e.data.blocking_tasks.map((x) => x.label).slice(0, 3).join(" / ")
                : "";
            toast(e.message + extra, "err");
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    // ============================================================ 导入文件与四步向导
    function onFilePicked(file) {
        if (!file) return;
        if (file.size > 4 * 1024 * 1024) {
            toast("文件超过 4 MiB 安全上限", "err");
            return;
        }
        CT.fileObj = file;
        const lbl = $("#ctImpFileLbl");
        if (lbl) lbl.textContent = `${file.name}（${fmtBytes(file.size)}）`;
        const dz = $("#ctDropZone");
        if (dz) dz.classList.add("has-file");
    }

    async function doInspect() {
        if (CT.busy) return;
        if (!CT.fileObj) {
            toast("请先拖拽或选择要导入的 .h115cfg 迁移包", "err");
            return;
        }
        const pw = ($("#ctImpPass") && $("#ctImpPass").value) || "";
        if (!pw) {
            toast("请输入迁移包解密口令", "err");
            return;
        }
        CT.busy = true;
        const btn = $("#ctImpInspectBtn");
        if (btn) btn.disabled = true;
        try {
            const b64 = await fileToBase64(CT.fileObj);
            const res = await ctFetchJson("/api/config-transfer/inspect", {
                filename: CT.fileObj.name,
                file_b64: b64,
                passphrase: pw,
            });
            if ($("#ctImpPass")) $("#ctImpPass").value = "";
            CT.sessionId = res.session_id;
            CT.inspectData = res;
            CT.planData = res.default_plan || null;
            CT.lastReport = null;

            const invMods = (CT.inventory && CT.inventory.modules) || [];
            const defImportSet = new Set(invMods.filter((m) => m.default_import).map((m) => m.key));
            CT.selectedMods = new Set((res.manifest.modules || []).filter((k) => defImportSet.has(k)));
            CT.listStrategy = (res.local && res.local.recommended_strategy) || "merge";
            CT.paramStrategy = "apply";
            CT.pauseAutomation = true;
            CT.allowUidMismatch = false;
            CT.urlOverrides = {};
            // 根据发现的本地路径自动提取根前缀建议行
            const seenPre = new Set();
            CT.pathRules = [];
            for (const lp of (res.local_paths || [])) {
                const p = String(lp.path || "");
                const parts = p.replace(/\\/g, "/").split("/").filter(Boolean);
                const pre = p.startsWith("/") && parts.length ? ("/" + parts[0]) : (parts.length ? parts[0] : "");
                if (pre && !seenPre.has(pre)) {
                    seenPre.add(pre);
                    CT.pathRules.push({ from: pre, to: "" });
                }
            }
            if (!CT.pathRules.length) CT.pathRules.push({ from: "", to: "" });

            CT.wizStep = 1;
            openWizardModal();
        } catch (e) {
            toast(e.message, "err");
        } finally {
            CT.busy = false;
            if (btn) btn.disabled = false;
        }
    }

    function openWizardModal() {
        const modal = $("#ctWizModal");
        if (!modal) return;
        modal.classList.add("show");
        renderWizard();
    }

    function renderWizard() {
        const d = CT.inspectData;
        if (!d) return;
        $$("#ctWizSteps .bk-step").forEach((el) => {
            const st = Number(el.dataset.wstep || 0);
            el.classList.toggle("on", st === CT.wizStep);
            el.classList.toggle("done", st < CT.wizStep);
        });
        const body = $("#ctWizBody");
        const foot = $("#ctWizFoot");
        if (!body || !foot) return;

        if (CT.wizStep === 1) {
            const mf = d.manifest || {};
            const loc = d.local || {};
            const cnt = mf.counts || {};
            const uidWarn = mf.master_uid_masked && loc.master_uid_masked && mf.master_uid_masked !== loc.master_uid_masked;
            body.innerHTML = `
                <div class="ct-wiz-summary">
                    <div class="ct-kv"><span>来源文件</span><b class="mono">${esc(d.filename || "")}</b></div>
                    <div class="ct-kv"><span>来源版本</span><b class="mono">v${esc(mf.app_version || "-")} (Schema v${Number(mf.schema_version || 0)})</b></div>
                    <div class="ct-kv"><span>导出时间</span><b class="mono">${esc(mf.exported_at || "-")}</b></div>
                    <div class="ct-kv"><span>操作系统</span><b>${esc(mf.source_os || "-")} → 本机 ${esc(loc.os_family || "-")}</b></div>
                    <div class="ct-kv"><span>来源 115 主账号</span><b class="mono">${esc(mf.master_uid_masked || "未包含")}</b></div>
                    <div class="ct-kv"><span>本机 115 主账号</span><b class="mono">${esc(loc.master_uid_masked || "未配置")}</b></div>
                </div>
                ${uidWarn ? `<div class="td-alert warn" style="margin-top:10px">提示：迁移包主账号 (${esc(mf.master_uid_masked)}) 与本机 (${esc(loc.master_uid_masked)}) 不同。如果不勾选导入主账号凭据，依赖旧主账号 CID 的条目将被安全停用或跳过。</div>` : ""}
                <div class="ct-chips" style="margin-top:12px">
                    <span class="badge b-blue">映射 ${Number(cnt.mappings || 0)}</span>
                    <span class="badge b-blue">GD 云盘 ${Number(cnt.cloud_drives || 0)}</span>
                    <span class="badge b-blue">115 副号 ${Number(cnt.p115_accounts || 0)}</span>
                    <span class="badge b-blue">本地/SMB/SFTP 挂载 ${Number(cnt.storage_mounts || 0)}</span>
                    <span class="badge b-blue">备份规则 ${Number(cnt.backup_rules || 0)}</span>
                    <span class="badge b-blue">播放账号 ${Number(cnt.accounts || 0)}</span>
                    <span class="badge b-blue">Emby 用户 ${Number(cnt.emby_users || 0)}</span>
                    <span class="badge b-gray">快捷入口 ${Number(cnt.drive_pins || 0)} / 缓存策略 ${Number(cnt.dir_cache_policies || 0)}</span>
                </div>
                <div class="hint" style="margin-top:12px">
                    本机检测结果：${loc.is_fresh_machine ? "<b>空白新机</b>，默认推荐使用「覆盖还原」模式" : "<b>已有存量配置</b>，默认推荐使用「合并保留本机」模式"}。
                </div>`;
            foot.innerHTML = `
                <button type="button" class="btn btn-ghost" data-close>取消</button>
                <button type="button" class="btn btn-primary" id="ctWizNext1">下一步：配置选项</button>`;
            $("#ctWizNext1").onclick = () => { CT.wizStep = 2; renderWizard(); };
            return;
        }

        if (CT.wizStep === 2) {
            const avail = new Set((d.manifest && d.manifest.modules) || []);
            const invMods = ((CT.inventory && CT.inventory.modules) || []).filter((m) => avail.has(m.key));
            const revUrls = (CT.planData && CT.planData.review_urls) || [];
            const lpList = d.local_paths || [];
            body.innerHTML = `
                <div class="ct-sec-title">1. 选择要导入的模块</div>
                <div class="ct-mod-grid compact">
                    ${invMods.map((m) => `
                        <label class="ct-mod-item">
                            <input type="checkbox" class="ct-imp-mod" value="${esc(m.key)}" ${CT.selectedMods.has(m.key) ? "checked" : ""}>
                            <div class="ct-mod-meta">
                                <div class="ct-mod-top"><span class="ct-mod-lbl">${esc(m.label)}</span></div>
                                <div class="ct-mod-desc">${esc(m.description)}</div>
                            </div>
                        </label>`).join("")}
                </div>

                <div class="ct-sec-title" style="margin-top:14px">2. 冲突策略与安全选项</div>
                <div class="set-grid">
                    <div class="field">
                        <label>列表类数据（云盘、挂载、映射、规则等）</label>
                        <select class="input" id="ctWizListStrat">
                            <option value="merge" ${CT.listStrategy === "merge" ? "selected" : ""}>合并：保留本机已有，仅新增缺失项</option>
                            <option value="overwrite" ${CT.listStrategy === "overwrite" ? "selected" : ""}>覆盖：同项更新，删除本机多余项（适合新机）</option>
                        </select>
                    </div>
                    <div class="field">
                        <label>参数类设置（同步规则、整理、反代参数等）</label>
                        <select class="input" id="ctWizParamStrat">
                            <option value="apply" ${CT.paramStrategy === "apply" ? "selected" : ""}>采用迁移包参数（本机端口/db/log 仍保留）</option>
                            <option value="keep" ${CT.paramStrategy === "keep" ? "selected" : ""}>保留本机现有参数不变</option>
                        </select>
                    </div>
                    <label class="check full">
                        <input type="checkbox" id="ctWizPauseAuto" ${CT.pauseAutomation ? "checked" : ""}>
                        导入后默认暂停自动任务（定时同步、实时增量、备份规则、删片联动、元数据回传、TG 机器人命令），防止新旧双机并发冲突（推荐）
                    </label>
                </div>

                <div class="ct-sec-title" style="margin-top:14px">
                    <span>3. 本地路径前缀替换（可选；跨 Windows / Linux 必填）</span>
                    <button type="button" class="btn btn-ghost btn-xs" id="ctAddPathRuleBtn">+ 添加规则</button>
                </div>
                ${lpList.length ? `<div class="hint" style="margin-bottom:6px">包内发现 ${lpList.length} 处本机路径，如：<code>${esc(lpList[0].path)}</code></div>` : `<div class="hint" style="margin-bottom:6px">包内未发现本地磁盘路径。</div>`}
                <div id="ctPathRulesBox" class="ct-rules-box">
                    ${CT.pathRules.map((r, i) => `
                        <div class="ct-rule-row" data-pr="${i}">
                            <input class="input mono ct-pr-from" value="${esc(r.from)}" placeholder="旧机前缀，如 /mnt/strm">
                            <span class="hint">→</span>
                            <input class="input mono ct-pr-to" value="${esc(r.to)}" placeholder="新机前缀，如 /strm">
                            <button type="button" class="btn btn-ghost btn-xs ct-pr-del" data-pr="${i}">×</button>
                        </div>`).join("")}
                </div>

                ${revUrls.length ? `
                <div class="ct-sec-title" style="margin-top:14px">4. 核对服务地址（仅修改过的项才会覆盖，含密码代理已脱敏展示）</div>
                <div class="set-grid">
                    ${revUrls.map((u) => {
                        const shown = CT.urlOverrides[u.key] !== undefined ? CT.urlOverrides[u.key] : u.value;
                        return `<div class="field">
                            <label>${esc(u.label)}${u.has_auth ? ' <span class="ct-sens-tag">已含认证</span>' : ""}</label>
                            <input class="input mono ct-url-ov" data-ukey="${esc(u.key)}" data-orig="${esc(u.value)}" value="${esc(shown)}" placeholder="${esc(u.local_value || "")}">
                        </div>`;
                    }).join("")}
                </div>` : ""}`;

            $("#ctAddPathRuleBtn").onclick = () => {
                collectStep2Inputs();
                CT.pathRules.push({ from: "", to: "" });
                renderWizard();
            };
            $$(".ct-pr-del", body).forEach((b) => {
                b.onclick = () => {
                    collectStep2Inputs();
                    CT.pathRules.splice(Number(b.dataset.pr), 1);
                    if (!CT.pathRules.length) CT.pathRules.push({ from: "", to: "" });
                    renderWizard();
                };
            });
            foot.innerHTML = `
                <button type="button" class="btn btn-ghost" id="ctWizPrev2">上一步</button>
                <button type="button" class="btn btn-primary" id="ctWizPlanBtn">下一步：生成变更预演</button>`;
            $("#ctWizPrev2").onclick = () => { collectStep2Inputs(); CT.wizStep = 1; renderWizard(); };
            $("#ctWizPlanBtn").onclick = runPlanStep;
            return;
        }

        if (CT.wizStep === 3) {
            const p = CT.planData;
            if (!p) return;
            const sm = p.summary || {};
            const blocks = p.blocking_errors || [];
            const warns = p.warnings || [];
            const rowsHtml = [];
            for (const [mkey, acts] of Object.entries(p.actions_by_module || {})) {
                if (!acts || !acts.length) continue;
                const mMeta = ((CT.inventory && CT.inventory.modules) || []).find((x) => x.key === mkey);
                const mLbl = (mMeta && mMeta.label) || mkey;
                for (const a of acts) {
                    const [zh, cls] = ACT_ZH[a.action] || [a.action, "b-gray"];
                    rowsHtml.push(`
                        <tr class="${a.action === "delete" ? "ct-row-del" : ""}">
                            <td><span class="badge ${cls}">${zh}</span></td>
                            <td>${esc(mLbl)}</td>
                            <td class="mono">${esc(a.name || "")}</td>
                            <td class="hint">${esc(a.detail || "")}</td>
                        </tr>`);
                }
            }
            body.innerHTML = `
                <div class="ct-chips">
                    <span class="badge b-green">新增 ${sm.add || 0}</span>
                    <span class="badge b-blue">更新 ${sm.update || 0}</span>
                    <span class="badge b-gray">保留 ${sm.keep || 0}</span>
                    <span class="badge b-red">删除 ${sm.delete || 0}</span>
                    <span class="badge b-amber">跳过 ${sm.skip || 0}</span>
                </div>
                ${blocks.length ? `<div class="td-alert err" style="margin-top:10px"><b>阻断错误（必须先修正才能执行）：</b><br>${blocks.map(esc).join("<br>")}</div>` : ""}
                ${warns.length ? `<div class="td-alert warn" style="margin-top:10px">${warns.map(esc).join("<br>")}</div>` : ""}
                <div class="ct-plan-tbl-wrap" style="margin-top:12px">
                    <table class="tbl">
                        <thead><tr><th style="width:68px">动作</th><th style="width:140px">模块</th><th>条目</th><th>说明</th></tr></thead>
                        <tbody>${rowsHtml.length ? rowsHtml.join("") : '<tr><td colspan="4" class="hint" style="text-align:center">本次无任何变更</td></tr>'}</tbody>
                    </table>
                </div>
                ${p.can_apply ? `
                <div class="field" style="margin-top:14px">
                    <label>二次安全验证：请输入当前面板管理员密码确认执行导入（执行前自动留存本机回滚快照）</label>
                    <input class="input" type="password" id="ctWizAdminPwd" autocomplete="current-password" placeholder="输入当前管理员密码">
                </div>` : ""}`;
            foot.innerHTML = `
                <button type="button" class="btn btn-ghost" id="ctWizPrev3">返回修改选项</button>
                <button type="button" class="btn ${sm.delete > 0 ? "btn-danger" : "btn-primary"}" id="ctWizApplyBtn" ${p.can_apply ? "" : "disabled"}>确认执行导入</button>`;
            $("#ctWizPrev3").onclick = () => { CT.wizStep = 2; renderWizard(); };
            $("#ctWizApplyBtn").onclick = runApplyStep;
            return;
        }

        if (CT.wizStep === 4) {
            const rep = CT.lastReport || {};
            const sm = rep.summary || {};
            const rrs = rep.restart_reasons || [];
            const snap = rep.snapshot || {};
            const pa = rep.paused_automation || {};
            const pausedNames = [];
            if (pa.life) pausedNames.push("115 实时增量");
            if (pa.emby_delete) pausedNames.push("Emby 删片联动");
            if (pa.metadata_upload) pausedNames.push("元数据自动回传");
            if (pa.telegram_commands) pausedNames.push("Telegram 机器人命令");
            (pa.schedules || []).forEach((n) => pausedNames.push(`定时计划:${n}`));
            (pa.backup_rules || []).forEach((n) => pausedNames.push(`备份规则:${n}`));

            body.innerHTML = `
                <div class="td-alert ok"><b>配置导入成功并已热重载！</b> 已自动保存导入前本机回滚快照 <code>${esc(snap.id || "-")}</code>。</div>
                <div class="ct-chips" style="margin-top:12px">
                    <span class="badge b-green">新增 ${sm.add || 0}</span>
                    <span class="badge b-blue">更新 ${sm.update || 0}</span>
                    <span class="badge b-gray">保留 ${sm.keep || 0}</span>
                    <span class="badge b-red">删除 ${sm.delete || 0}</span>
                    <span class="badge b-amber">跳过 ${sm.skip || 0}</span>
                </div>
                ${rep.has_paused_automation ? `
                <div class="td-alert info" style="margin-top:12px">
                    <b>以下原已开启的自动任务已按安全策略默认暂停：</b>${pausedNames.map(esc).join("、")}
                    <div style="margin-top:8px">
                        <button type="button" class="btn btn-primary btn-sm" id="ctResumeAutoBtn">旧机已停用，一键恢复这些任务</button>
                    </div>
                </div>` : ""}
                ${rrs.length ? `
                <div class="td-alert warn" style="margin-top:12px">
                    <b>重启生效提示：</b><br>${rrs.map(esc).join("<br>")}
                </div>` : ""}
                ${rep.web_auth_changed ? `<div class="td-alert warn" style="margin-top:12px">面板管理员密码已同步为迁移包中的密码，关闭后请使用新密码重新登录。</div>` : ""}`;
            const rBtn = $("#ctResumeAutoBtn");
            if (rBtn) {
                rBtn.onclick = async () => {
                    rBtn.disabled = true;
                    try {
                        const r2 = await ctFetchJson("/api/config-transfer/resume-automation", { paused_automation: pa });
                        const tot = (r2.resumed_config || []).length + (r2.resumed_rules || []).length;
                        toast(`已恢复 ${tot} 项自动任务`, "ok");
                        rBtn.textContent = "已全部恢复";
                    } catch (e) {
                        toast(e.message, "err");
                        rBtn.disabled = false;
                    }
                };
            }
            foot.innerHTML = `<button type="button" class="btn btn-primary" id="ctWizDoneBtn">完成并刷新界面</button>`;
            $("#ctWizDoneBtn").onclick = () => {
                $("#ctWizModal").classList.remove("show");
                if (rep.web_auth_changed) {
                    location.href = "/login";
                } else {
                    load();
                    if (window.Hub && typeof window.Hub.go === "function") window.Hub.go("settings/transfer");
                    if (window.HubDrive && typeof window.HubDrive.invalidate === "function") window.HubDrive.invalidate("*", "115");
                }
            };
        }
    }

    function collectStep2Inputs() {
        const body = $("#ctWizBody");
        if (!body) return;
        const chks = $$(".ct-imp-mod", body);
        if (chks.length) CT.selectedMods = new Set(chks.filter((c) => c.checked).map((c) => c.value));
        const ls = $("#ctWizListStrat");
        if (ls) CT.listStrategy = ls.value;
        const ps = $("#ctWizParamStrat");
        if (ps) CT.paramStrategy = ps.value;
        const pa = $("#ctWizPauseAuto");
        if (pa) CT.pauseAutomation = !!pa.checked;
        const prRows = $$(".ct-rule-row", body);
        if (prRows.length) {
            CT.pathRules = prRows.map((row) => ({
                from: ($(".ct-pr-from", row) && $(".ct-pr-from", row).value.trim()) || "",
                to: ($(".ct-pr-to", row) && $(".ct-pr-to", row).value.trim()) || "",
            }));
        }
        CT.urlOverrides = {};
        $$(".ct-url-ov", body).forEach((inp) => {
            const k = inp.dataset.ukey;
            const orig = String(inp.dataset.orig || "").trim();
            const cur = inp.value.trim();
            if (k && cur !== orig) CT.urlOverrides[k] = cur;
        });
    }

    async function runPlanStep() {
        collectStep2Inputs();
        if (!CT.selectedMods.size) {
            toast("请至少勾选一个要导入的模块", "err");
            return;
        }
        const btn = $("#ctWizPlanBtn");
        if (btn) btn.disabled = true;
        try {
            const validRules = CT.pathRules.filter((r) => r.from && r.to);
            const res = await ctFetchJson("/api/config-transfer/plan", {
                session_id: CT.sessionId,
                modules: Array.from(CT.selectedMods),
                list_strategy: CT.listStrategy,
                param_strategy: CT.paramStrategy,
                path_rules: validRules,
                url_overrides: CT.urlOverrides,
                pause_automation: CT.pauseAutomation,
                allow_uid_mismatch: CT.allowUidMismatch,
            });
            CT.planData = res.plan;
            CT.wizStep = 3;
            renderWizard();
        } catch (e) {
            toast(e.message, "err");
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    async function runApplyStep() {
        const pwd = ($("#ctWizAdminPwd") && $("#ctWizAdminPwd").value) || "";
        if (!pwd) {
            toast("请输入当前面板管理员密码进行二次验证", "err");
            return;
        }
        const btn = $("#ctWizApplyBtn");
        if (btn) btn.disabled = true;
        try {
            const rep = await ctFetchJson("/api/config-transfer/apply", {
                session_id: CT.sessionId,
                plan_digest: CT.planData.plan_digest,
                admin_password: pwd,
            });
            CT.lastReport = rep;
            CT.wizStep = 4;
            renderWizard();
            if (!rep.web_auth_changed) load().catch(() => {});
        } catch (e) {
            const extra = (e.data && Array.isArray(e.data.blocking_tasks) && e.data.blocking_tasks.length)
                ? "：" + e.data.blocking_tasks.map((x) => x.label).slice(0, 3).join(" / ")
                : "";
            toast(e.message + extra, "err");
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    function bindEvents() {
        const seg = $("#ctExpModeSeg");
        if (seg) {
            seg.addEventListener("click", (ev) => {
                const b = ev.target.closest("button[data-ctmode]");
                if (!b) return;
                CT.exportMode = b.dataset.ctmode;
                syncExportModeUI();
            });
        }
        const expAll = $("#ctExpSelAll");
        if (expAll) expAll.onclick = () => $$(".ct-exp-chk", $("#ctExpMods")).forEach((c) => { c.checked = true; });
        const expDef = $("#ctExpSelDef");
        if (expDef) expDef.onclick = () => {
            const defSet = new Set(((CT.inventory && CT.inventory.modules) || []).filter((m) => m.default_export).map((m) => m.key));
            $$(".ct-exp-chk", $("#ctExpMods")).forEach((c) => { c.checked = defSet.has(c.value); });
        };
        const expBtn = $("#ctExpBtn");
        if (expBtn) expBtn.onclick = doExport;

        const fi = $("#ctImpFileInp");
        const dz = $("#ctDropZone");
        if (dz && fi) {
            dz.onclick = () => fi.click();
            fi.onchange = () => { if (fi.files && fi.files[0]) onFilePicked(fi.files[0]); };
            dz.addEventListener("dragover", (ev) => { ev.preventDefault(); dz.classList.add("drag"); });
            dz.addEventListener("dragleave", () => dz.classList.remove("drag"));
            dz.addEventListener("drop", (ev) => {
                ev.preventDefault();
                dz.classList.remove("drag");
                if (ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files[0]) {
                    onFilePicked(ev.dataTransfer.files[0]);
                }
            });
        }
        const inspBtn = $("#ctImpInspectBtn");
        if (inspBtn) inspBtn.onclick = doInspect;

        const snapBody = $("#ctSnapBody");
        if (snapBody) {
            snapBody.addEventListener("click", (ev) => {
                const b = ev.target.closest("button[data-ctsnap-act]");
                if (!b) return;
                handleSnapAction(b.dataset.ctsnapAct, b.dataset.sid).catch((e) => toast(e.message, "err"));
            });
        }
        const snapRef = $("#ctSnapRefBtn");
        if (snapRef) snapRef.onclick = () => load().then(() => toast("已刷新快照列表", "ok"));
        const snapOk = $("#ctSnapRestoreOk");
        if (snapOk) snapOk.onclick = submitSnapRestore;
    }

    bindEvents();
    window.HubConfigTransfer = { load };
    if (
        location.hash.startsWith("#settings/transfer")
        || (location.hash === "#settings" && localStorage.getItem("hub115_set_tab") === "transfer")
    ) {
        load();
    }
})();
