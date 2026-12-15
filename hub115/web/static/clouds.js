/* hub115 多云存储管理与 Google Drive 配置/代理/PKCE 授权模块（原生 JS，零依赖） */
(function () {
    "use strict";
    const H = window.Hub;
    if (!H) return;
    const { $, $$, esc, ic, api, toast, confirmDlg, copyText, fmtBytes, openMasterModal } = H;

    const GD_SVG = `<svg class="gd-logo" viewBox="0 0 24 24" fill="none" aria-hidden="true">
        <path d="M8.6 3.5h6.8l6.3 11H14.9L8.6 3.5Z" fill="#fbbc04"/>
        <path d="M2.3 14.5 8.6 3.5l3.4 5.9-6.3 11-3.4-5.9Z" fill="#34a853"/>
        <path d="M5.7 20.4h12.6l3.4-5.9H9.1l-3.4 5.9Z" fill="#4285f4"/>
    </svg>`;

    const C = {
        drives: [],
        rapidDefaults: { concurrency: 4, max_concurrency: 5, conflict: "replace", clean_empty_dirs: true },
        editingId: null,     // null = 新增, number = 编辑
        credMode: "direct",  // direct | rclone | oauth
        proxyType: "http",   // direct | http | socks5
        oauthState: "",
        oauthTicket: "",
        oauthEmail: "",
        oauthQuota: null,
        onChanged: null,     // 回调：云盘列表变更后通知 drive.js
        onSelectDrive: null, // 回调：切换/打开云盘
    };

    function gdBadgeHtml(drv) {
        const p = drv.proxy || {};
        if (p.type === "http") return `<span class="cl-ptag">HTTP :${esc(p.port)}</span>`;
        if (p.type === "socks5") return `<span class="cl-ptag">SOCKS5 :${esc(p.port)}</span>`;
        return `<span class="cl-ptag direct">直连</span>`;
    }

    function statusDotCls(st) {
        if (st === "ok") return "ok";
        if (st === "auth_expired" || st === "error") return "err";
        return "unk";
    }

    async function loadDrives() {
        const d = await api("/api/clouds");
        C.drives = d.drives || [];
        if (d.rapid_defaults) C.rapidDefaults = d.rapid_defaults;
        return C.drives;
    }

    function getDrive(id) {
        return C.drives.find((x) => Number(x.id) === Number(id)) || null;
    }

    // ============================================================ 添加云存储选择卡片弹窗
    function openAddPicker() {
        $("#clPickerModal").classList.add("show");
    }

    // ============================================================ Google Drive 配置弹窗
    function setCfgTab(tab) {
        $$("#gdCfgTabs button").forEach((b) => b.classList.toggle("on", b.dataset.tab === tab));
        $("#gdPaneCred").style.display = tab === "cred" ? "" : "none";
        $("#gdPaneProxy").style.display = tab === "proxy" ? "" : "none";
        $("#gdPaneSpace").style.display = tab === "space" ? "" : "none";
    }

    function setCredMode(mode) {
        C.credMode = mode;
        $$("#gdCredSeg button").forEach((b) => b.classList.toggle("on", b.dataset.cm === mode));
        $("#gdCredDirect").style.display = mode === "direct" ? "" : "none";
        $("#gdCredRclone").style.display = mode === "rclone" ? "" : "none";
        $("#gdCredOauth").style.display = mode === "oauth" ? "" : "none";
    }

    function setProxyType(pt) {
        if (pt === "https") return;
        C.proxyType = pt;
        $$("#gdProxySeg button").forEach((b) => b.classList.toggle("on", b.dataset.pt === pt));
        const showFields = pt !== "direct";
        $("#gdProxyFields").style.display = showFields ? "" : "none";
        if (showFields) {
            const hostInp = $("#gdProxyHost");
            const portInp = $("#gdProxyPort");
            const defPort = pt === "socks5" ? "7891" : "7890";
            portInp.placeholder = defPort;
            if (!hostInp.value.trim()) hostInp.value = "127.0.0.1";
            if (!portInp.value.trim()) portInp.value = defPort;
        }
    }

    function resetTestBox() {
        const el = $("#gdTestResult");
        el.style.display = "none";
        el.className = "gd-test-box";
        el.innerHTML = "";
    }

    function openGDriveModal(driveId) {
        const drv = driveId ? getDrive(driveId) : null;
        C.editingId = drv ? Number(drv.id) : null;
        C.oauthState = "";
        C.oauthTicket = "";
        C.oauthEmail = drv ? (drv.email || "") : "";
        C.oauthQuota = drv ? (drv.quota || null) : null;

        $("#gdCfgTitle").textContent = drv ? `配置 Google Drive · ${drv.name}` : "添加 Google Drive";
        $("#gdCfgDeleteBtn").style.display = drv ? "" : "none";

        $("#gdName").value = drv ? drv.name : "GoogleDrive";
        $("#gdClientId").value = "";
        $("#gdClientSecret").value = "";
        $("#gdRefreshToken").value = "";
        $("#gdRcloneText").value = "";
        $("#gdRcloneMsg").style.display = "none";
        $("#gdOauthCid").value = "";
        $("#gdOauthCsec").value = "";
        $("#gdOauthUrlWrap").style.display = "none";
        $("#gdOauthUrlOut").value = "";
        $("#gdOauthRedirect").value = "";
        $("#gdOauthDoneTip").style.display = "none";

        const editHint = $("#gdCredEditHint");
        if (drv && drv.auth && drv.auth.configured) {
            editHint.style.display = "block";
            editHint.innerHTML = `已加密保存 OAuth 凭据（Client ID: <code>${esc(drv.auth.client_id_masked || "***")}</code>${drv.email ? ` · ${esc(drv.email)}` : ""}）。留空表示保持原凭据不变。`;
        } else {
            editHint.style.display = "none";
        }

        const p = (drv && drv.proxy) || { type: "direct", host: "", port: 0, user: "", has_password: false };
        $("#gdProxyHost").value = drv ? (p.host || "") : "";
        $("#gdProxyPort").value = drv ? (p.port ? String(p.port) : "") : "";
        setProxyType(drv ? (p.type || "direct") : "direct");
        $("#gdProxyUser").value = drv ? (p.user || "") : "";
        $("#gdProxyPass").value = "";
        $("#gdProxyPass").placeholder = (drv && p.has_password) ? "已设置密码（留空保持不变）" : "留空表示无密码";
        $("#gdProxyClearWrap").style.display = (drv && p.has_auth) ? "" : "none";
        $("#gdProxyClearAuth").checked = false;

        $("#gdRootKind").value = drv ? (drv.root_kind || "my_drive") : "my_drive";
        $("#gdRootId").value = drv ? (drv.root_id || "root") : "root";
        $("#gdRate").value = drv ? String(drv.rate || 5) : "5";
        $("#gdRootIdWrap").style.display = ["shared_drive", "folder"].includes($("#gdRootKind").value) ? "" : "none";

        setCfgTab("cred");
        setCredMode("direct");
        resetTestBox();
        $("#gdCfgModal").classList.add("show");
    }

    function collectProxyPayload() {
        if (C.proxyType === "direct") return { type: "direct" };
        const host = $("#gdProxyHost").value.trim();
        const portRaw = $("#gdProxyPort").value.trim();
        // 用户主动清空主机与端口时自动视为直连，避免忘记切换回「直连」按钮而误报空主机
        if (!host && !portRaw) return { type: "direct" };
        const clear = !!$("#gdProxyClearAuth").checked;
        const payload = {
            type: C.proxyType,
            host,
            port: Number(portRaw || 0),
        };
        if (clear) {
            payload.clear_auth = true;
            payload.user = null;
            payload.password = null;
        } else {
            payload.user = $("#gdProxyUser").value;
            const pw = $("#gdProxyPass").value;
            if (pw !== "") payload.password = pw;
        }
        return payload;
    }

    function collectAuthPayload() {
        if (C.oauthTicket) {
            return { kind: "oauth", oauth_ticket: C.oauthTicket };
        }
        if (C.credMode === "rclone") {
            const raw = $("#gdRcloneText").value.trim();
            const cid = $("#gdClientId").value.trim();
            const csec = $("#gdClientSecret").value.trim();
            const rt = $("#gdRefreshToken").value.trim();
            const out = { kind: "oauth" };
            if (raw) out.rclone_conf = raw;
            if (cid) out.client_id = cid;
            if (csec) out.client_secret = csec;
            if (rt) out.refresh_token = rt;
            return out;
        }
        const out = { kind: "oauth" };
        const cid = $("#gdClientId").value.trim();
        const csec = $("#gdClientSecret").value.trim();
        const rt = $("#gdRefreshToken").value.trim();
        if (cid) out.client_id = cid;
        if (csec) out.client_secret = csec;
        if (rt) out.refresh_token = rt;
        return out;
    }

    function buildFormPayload() {
        const rk = $("#gdRootKind").value;
        const rid = ["shared_drive", "folder"].includes(rk) ? ($("#gdRootId").value.trim() || "root") : "root";
        const body = {
            name: $("#gdName").value.trim() || "GoogleDrive",
            proxy: collectProxyPayload(),
            root_kind: rk,
            root_id: rid,
            rate: Number($("#gdRate").value || 5),
        };
        if (C.editingId) body.id = C.editingId;
        const auth = collectAuthPayload();
        if (Object.keys(auth).length > 1) body.auth = auth;
        if (C.oauthEmail) body.email = C.oauthEmail;
        if (C.oauthQuota) body.quota = C.oauthQuota;
        return body;
    }

    function renderTestResult(res) {
        const el = $("#gdTestResult");
        el.style.display = "block";
        const st = res.stages || {};
        const timingParts = [];
        if (st.proxy_ms !== undefined) timingParts.push(`${C.proxyType === "direct" ? "直连" : "代理"} ${Math.round(st.proxy_ms)}ms`);
        if (st.tls_ms !== undefined) timingParts.push(`TLS ${Math.round(st.tls_ms)}ms`);
        if (st.oauth_ms !== undefined) timingParts.push(`OAuth ${Math.round(st.oauth_ms)}ms`);
        if (st.api_ms !== undefined) timingParts.push(`API ${Math.round(st.api_ms)}ms`);
        const timingStr = timingParts.join(" · ");

        if (res.ok) {
            const q = res.quota || {};
            const qTxt = q.limit > 0
                ? `已用 ${fmtBytes(q.used)} / ${fmtBytes(q.limit)}`
                : (q.used > 0 ? `已用 ${fmtBytes(q.used)}` : "无限/共享配额");
            el.className = "gd-test-box ok";
            el.innerHTML = `<div class="gd-test-h">✓ 连接正常 · <b>${esc(res.email || "已认证")}</b> · ${esc(qTxt)}</div>
                <div class="gd-test-sub mono">${esc(timingStr)}</div>`;
        } else {
            const stageZh = { config: "配置校验", proxy: "代理连接", tls: "TLS 握手", oauth: "OAuth 认证", api: "Drive API" };
            const sLbl = stageZh[res.error_stage] || res.error_stage || "连接";
            el.className = "gd-test-box err";
            el.innerHTML = `<div class="gd-test-h">✕ ${esc(sLbl)}失败：${esc(res.error || "未知错误")}</div>
                ${timingStr ? `<div class="gd-test-sub mono">${esc(timingStr)}</div>` : ""}`;
        }
    }

    async function runTestConnection() {
        const btn = $("#gdCfgTestBtn");
        btn.disabled = true;
        const oldHtml = btn.innerHTML;
        btn.innerHTML = ic("refresh", "spin") + "测试中…";
        resetTestBox();
        try {
            const res = await api("/api/clouds/test", { body: buildFormPayload() });
            renderTestResult(res);
            if (res.ok) {
                C.oauthEmail = res.email || C.oauthEmail;
                C.oauthQuota = res.quota || C.oauthQuota;
                if (C.editingId && C.onChanged) {
                    await loadDrives().catch(() => {});
                    C.onChanged();
                }
            }
        } catch (e) {
            renderTestResult({ ok: false, error_stage: "config", error: e.message });
        } finally {
            btn.disabled = false;
            btn.innerHTML = oldHtml;
        }
    }

    function clearSecretInputs() {
        ["#gdClientSecret", "#gdRefreshToken", "#gdRcloneText", "#gdOauthCsec", "#gdOauthRedirect", "#gdProxyPass"].forEach((s) => {
            const el = $(s);
            if (el) el.value = "";
        });
    }

    async function saveGDrive() {
        const btn = $("#gdCfgSaveBtn");
        const body = buildFormPayload();
        if (!C.editingId && (!body.auth || Object.keys(body.auth).length <= 1)) {
            toast("请填写 Google Drive OAuth 凭据（直接填写、粘贴 rclone.conf 或完成网页授权）", "err");
            setCfgTab("cred");
            return;
        }
        btn.disabled = true;
        try {
            let res;
            if (C.editingId) {
                res = await api(`/api/clouds/${C.editingId}`, { method: "PATCH", body });
                toast("Google Drive 配置已保存", "ok");
            } else {
                res = await api("/api/clouds/gdrive", { body });
                toast(`已添加 Google Drive「${res.drive.name}」`, "ok");
            }
            clearSecretInputs();
            C.oauthTicket = "";
            $("#gdCfgModal").classList.remove("show");
            await loadDrives();
            if (C.onChanged) C.onChanged();
            if (!C.editingId && res.drive && C.onSelectDrive) {
                C.onSelectDrive({ kind: "gd", driveId: res.drive.id });
            }
        } catch (e) {
            toast(e.message, "err");
        } finally {
            btn.disabled = false;
        }
    }

    async function deleteGDrive(driveId) {
        const drv = getDrive(driveId);
        if (!drv) return;
        const ok = await confirmDlg(
            `移除「${drv.name}」`,
            `确认移除 Google Drive「<b>${esc(drv.name)}</b>」？<br><span class="hint">Vault 中加密保存的 OAuth 凭据与代理密码将立即销毁（不会影响 Google Drive 云端文件）。</span>`,
            true
        );
        if (!ok) return;
        try {
            await api(`/api/clouds/${drv.id}`, { method: "DELETE" });
            $("#gdCfgModal").classList.remove("show");
            toast(`已移除「${drv.name}」`, "ok");
            await loadDrives();
            if (C.onChanged) C.onChanged(drv.id);
        } catch (e) {
            toast(e.message, "err");
        }
    }

    function bindClouds() {
        // 添加云存储卡片选择
        $("#clPickerGrid").addEventListener("click", (ev) => {
            const card = ev.target.closest("[data-provider]");
            if (!card || card.classList.contains("disabled")) return;
            const prov = card.dataset.provider;
            $("#clPickerModal").classList.remove("show");
            if (prov === "gdrive") openGDriveModal(null);
            else if (prov === "115") openMasterModal("work");
        });

        // 配置弹窗 Tab / 凭据模式 / 代理类型
        $("#gdCfgTabs").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-tab]");
            if (b) setCfgTab(b.dataset.tab);
        });
        $("#gdCredSeg").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-cm]");
            if (b) setCredMode(b.dataset.cm);
        });
        $("#gdProxySeg").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-pt]");
            if (!b || b.disabled) return;
            setProxyType(b.dataset.pt);
        });
        $("#gdRootKind").addEventListener("change", () => {
            $("#gdRootIdWrap").style.display = ["shared_drive", "folder"].includes($("#gdRootKind").value) ? "" : "none";
        });

        // 解析 rclone.conf（服务端安全暂存票据，不回传明文 secret / refresh_token）
        $("#gdRcloneParseBtn").onclick = async () => {
            const txt = $("#gdRcloneText").value.trim();
            if (!txt) { toast("请先粘贴 rclone.conf 内容", "info"); return; }
            try {
                const r = await api("/api/clouds/rclone/parse", { body: { text: txt } });
                const first = (r.items || [])[0];
                if (!first) { toast("未解析到有效段落", "err"); return; }
                if (!C.editingId && first.name) $("#gdName").value = first.name;
                if (first.root_kind) {
                    $("#gdRootKind").value = first.root_kind;
                    $("#gdRootId").value = first.root_id || "root";
                    $("#gdRootIdWrap").style.display = ["shared_drive", "folder"].includes(first.root_kind) ? "" : "none";
                }
                const msgEl = $("#gdRcloneMsg");
                msgEl.style.display = "block";
                if (first.oauth_ticket) {
                    C.oauthTicket = first.oauth_ticket;
                    $("#gdRcloneText").value = "";
                    msgEl.className = "gd-parse-msg ok";
                    msgEl.innerHTML = `✓ 已安全解析段落 <b>[${esc(first.name)}]</b>（Client ID: <code>${esc(first.client_id_masked || "***")}</code>），完整凭据已暂存于服务端安全会话；可切至「代理设置」测试连接或直接保存。`;
                } else if (first.warnings && first.warnings.length) {
                    msgEl.className = "gd-parse-msg warn";
                    msgEl.innerHTML = first.warnings.map((w) => `• ${esc(w)}`).join("<br>");
                }
            } catch (e) {
                toast(e.message, "err");
            }
        };
        $$("#gdCfgModal [data-close]").forEach((btn) => btn.addEventListener("click", clearSecretInputs));

        // 网页 OAuth PKCE 开始
        $("#gdOauthStartBtn").onclick = async () => {
            const cid = $("#gdOauthCid").value.trim() || $("#gdClientId").value.trim();
            const csec = $("#gdOauthCsec").value.trim() || $("#gdClientSecret").value.trim();
            if (!cid || !csec) {
                toast("请先填写您的 Google OAuth Client ID 与 Client Secret", "err");
                return;
            }
            try {
                const r = await api("/api/clouds/gdrive/oauth/start", { body: { client_id: cid, client_secret: csec } });
                C.oauthState = r.state;
                $("#gdOauthUrlOut").value = r.auth_url;
                $("#gdOauthOpenLink").href = r.auth_url;
                $("#gdOauthUrlWrap").style.display = "block";
                toast("已生成授权链接，请在浏览器打开并完成授权", "info");
            } catch (e) {
                toast(e.message, "err");
            }
        };
        $("#gdOauthCopyBtn").onclick = async () => {
            const ok = await copyText($("#gdOauthUrlOut").value, $("#gdOauthUrlOut"));
            toast(ok ? "已复制授权链接" : "复制失败，请手动选中复制", ok ? "ok" : "err");
        };
        $("#gdOauthFinishBtn").onclick = async () => {
            const redir = $("#gdOauthRedirect").value.trim();
            if (!C.oauthState) { toast("请先点击「生成授权链接」", "err"); return; }
            if (!redir) { toast("请粘贴浏览器回跳后的完整地址栏 URL", "err"); return; }
            const btn = $("#gdOauthFinishBtn");
            btn.disabled = true;
            try {
                const r = await api("/api/clouds/gdrive/oauth/finish", {
                    body: { state: C.oauthState, redirected_url: redir, proxy: collectProxyPayload() },
                });
                C.oauthTicket = r.oauth_ticket;
                C.oauthEmail = r.email || "";
                C.oauthQuota = r.quota || null;
                const tip = $("#gdOauthDoneTip");
                tip.style.display = "block";
                tip.innerHTML = `✓ 网页授权成功${r.email ? `（<b>${esc(r.email)}</b>）` : ""}！令牌已暂存于服务端安全会话，点击底部「保存」即可加密入库。`;
                toast("Google 授权成功，请点击保存完成添加", "ok");
            } catch (e) {
                toast(e.message, "err");
            } finally {
                btn.disabled = false;
            }
        };

        $("#gdCfgTestBtn").onclick = runTestConnection;
        $("#gdCfgSaveBtn").onclick = saveGDrive;
        $("#gdCfgDeleteBtn").onclick = () => { if (C.editingId) deleteGDrive(C.editingId); };
    }

    bindClouds();

    window.HubClouds = {
        GD_SVG,
        loadDrives,
        getDrives: () => C.drives,
        getDrive,
        getRapidDefaults: () => C.rapidDefaults,
        gdBadgeHtml,
        statusDotCls,
        openAddPicker,
        openGDriveModal,
        deleteGDrive,
        setCallbacks: (cbs) => {
            C.onChanged = cbs.onChanged || null;
            C.onSelectDrive = cbs.onSelectDrive || null;
        },
    };
})();
