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
        mounts: [],
        p115Accounts: [],
        caps: {},
        rapidDefaults: { concurrency: 4, max_concurrency: 5, conflict: "replace", clean_empty_dirs: true },
        editingId: null,     // null = 新增, number = 编辑 (GD)
        mtEditId: null,      // null = 新增, number = 编辑 (local/smb/sftp)
        mtKind: "local",
        mtSmbAuth: "password",
        mtSftpAuth: "password",
        mtLocalCur: "",
        p115EditId: null,    // null = 新增, number = 编辑 (额外 115 账号)
        p115LoginMode: "qr", // qr | cookie
        p115QrSid: "",
        p115QrReadySid: "",
        p115QrTimer: null,
        p115QrStartSeq: 0,
        p115QrErrs: 0,
        loadedKinds: { gd: false, mount: false, p115: false },
        credMode: "direct",  // direct | rclone | oauth
        proxyType: "http",   // direct | http | socks5
        oauthState: "",
        oauthTicket: "",
        oauthEmail: "",
        oauthQuota: null,
        onChanged: null,     // 回调：云盘/挂载列表变更后通知 drive.js
        onSelectDrive: null, // 回调：切换/打开云盘或挂载存储
    };

    const MOUNT_KIND_LABEL = { local: "本地文件夹", smb: "SMB", sftp: "SFTP" };

    function mountBadgeHtml(m) {
        if (!m) return "";
        const k = m.kind || "local";
        const ro = m.options && m.options.read_only;
        const lbl = k === "local" ? "本地" : k.toUpperCase();
        return `<span class="cl-ptag mt-${esc(k)}">${esc(lbl)}</span>${ro ? `<span class="cl-ptag mt-ro">只读</span>` : ""}`;
    }

    function mountIconHtml(m) {
        const k = (typeof m === "string" ? m : (m && m.kind)) || "local";
        if (k === "local") return `<svg viewBox="0 0 24 24" fill="currentColor" style="width:17px;height:17px"><path d="M3 6.5A2.5 2.5 0 0 1 5.5 4h3.9a2 2 0 0 1 1.4.58L12.2 6H18.5A2.5 2.5 0 0 1 21 8.5v9A2.5 2.5 0 0 1 18.5 20h-13A2.5 2.5 0 0 1 3 17.5v-11Z"/></svg>`;
        return `<span>${esc(k.toUpperCase())}</span>`;
    }

    function mountSummary(m) {
        if (!m) return "";
        if (m.kind === "local") return m.root_path || "/";
        if (m.kind === "smb") return `${m.host || ""}/${m.share || ""}${m.root_path && m.root_path !== "/" ? m.root_path : ""}`;
        return `${m.host || ""}:${m.port || 22}${m.root_path && m.root_path !== "/" ? m.root_path : ""}`;
    }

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
        let okGd = false, okMt = false, okPx = false;
        const [d, mRes, pRes] = await Promise.all([
            api("/api/clouds").then((r) => { okGd = true; return r; }),
            api("/api/mounts").then((r) => { okMt = true; return r; }).catch(() => null),
            api("/api/p115-accounts").then((r) => { okPx = true; return r; }).catch(() => null),
        ]);
        if (okGd && d) {
            C.drives = d.drives || [];
            if (d.rapid_defaults) C.rapidDefaults = d.rapid_defaults;
            C.loadedKinds.gd = true;
        }
        if (okMt && mRes) {
            C.mounts = mRes.mounts || [];
            C.caps = mRes.capabilities || {};
            C.loadedKinds.mount = true;
        }
        if (okPx && pRes) {
            C.p115Accounts = pRes.accounts || [];
            C.loadedKinds.p115 = true;
        }
        return C.drives;
    }

    function getDrive(id) {
        return C.drives.find((x) => Number(x.id) === Number(id)) || null;
    }

    function getMount(id) {
        return C.mounts.find((x) => Number(x.id) === Number(id)) || null;
    }

    function getP115Account(id) {
        return C.p115Accounts.find((x) => Number(x.id) === Number(id)) || null;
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

    // ============================================================ 本地 / SMB / SFTP 挂载配置弹窗
    function syncMountCapHint(kind) {
        const el = $("#mtCapHint");
        const cap = (C.caps && C.caps[kind]) || null;
        if (kind === "smb" && cap && !cap.available) {
            el.style.display = "block";
            el.innerHTML = `⚠ 当前环境未安装 <code>smbprotocol</code> 驱动库，保存后浏览 SMB 前请先执行：<code>${esc(cap.install_hint || "pip install smbprotocol")}</code>（或使用开启 <code>WITH_REMOTE_FS=1</code> 的镜像）。`;
        } else if (kind === "sftp" && cap && !cap.paramiko) {
            el.style.display = "block";
            el.innerHTML = cap.sftp_cli
                ? `当前未安装 <code>paramiko</code>，将自动回退使用系统 <code>sftp/ssh</code> 命令行（建议安装 <code>pip install paramiko</code> 获得连接池与最佳性能）。`
                : `⚠ 当前环境既无 <code>paramiko</code> 也无系统 <code>sftp</code> 命令，请先安装 <code>pip install paramiko</code>。`;
        } else {
            el.style.display = "none";
            el.innerHTML = "";
        }
    }

    function setMountSmbAuth(mode) {
        C.mtSmbAuth = mode === "guest" ? "guest" : "password";
        $$("#mtSmbAuthSeg button").forEach((b) => b.classList.toggle("on", b.dataset.ma === C.mtSmbAuth));
        $("#mtSmbAuthFields").style.display = C.mtSmbAuth === "guest" ? "none" : "";
    }

    function setMountSftpAuth(mode) {
        C.mtSftpAuth = ["password", "key", "password_key"].includes(mode) ? mode : "password";
        $$("#mtSftpAuthSeg button").forEach((b) => b.classList.toggle("on", b.dataset.sa === C.mtSftpAuth));
        $("#mtSftpPassWrap").style.display = C.mtSftpAuth !== "key" ? "" : "none";
        const useKey = C.mtSftpAuth === "key" || C.mtSftpAuth === "password_key";
        $("#mtSftpKeyWrap").style.display = useKey ? "" : "none";
        $("#mtSftpKeyPassWrap").style.display = useKey ? "" : "none";
    }

    function resetMountTestBox() {
        const el = $("#mtTestResult");
        el.style.display = "none";
        el.className = "gd-test-box";
        el.innerHTML = "";
    }

    function clearMountSecrets() {
        ["#mtSmbPass", "#mtSftpPass", "#mtSftpKey", "#mtSftpKeyPass"].forEach((sel) => {
            const el = $(sel);
            if (el) el.value = "";
        });
    }

    function openMountModal(kind, mountId) {
        const m = mountId ? getMount(mountId) : null;
        C.mtEditId = m ? Number(m.id) : null;
        C.mtKind = m ? m.kind : (["local", "smb", "sftp"].includes(kind) ? kind : "local");
        const kLabel = MOUNT_KIND_LABEL[C.mtKind] || C.mtKind;

        $("#mtCfgTitle").textContent = m ? `配置${kLabel} · ${m.name}` : `添加${kLabel}`;
        $("#mtCfgDeleteBtn").style.display = m ? "" : "none";
        $("#mtName").value = m ? m.name : "";
        $("#mtReadOnly").checked = !!(m && m.options && m.options.read_only);

        $("#mtPaneLocal").style.display = C.mtKind === "local" ? "" : "none";
        $("#mtPaneSmb").style.display = C.mtKind === "smb" ? "" : "none";
        $("#mtPaneSftp").style.display = C.mtKind === "sftp" ? "" : "none";
        $("#mtLocalPicker").style.display = "none";
        clearMountSecrets();
        resetMountTestBox();
        syncMountCapHint(C.mtKind);

        const auth = (m && m.auth) || {};
        const opts = (m && m.options) || {};
        if (C.mtKind === "local") {
            $("#mtLocalPath").value = m ? (m.root_path || "") : "";
        } else if (C.mtKind === "smb") {
            $("#mtSmbHost").value = m ? (m.host || "") : "";
            $("#mtSmbPort").value = m && m.port ? String(m.port) : "445";
            $("#mtSmbShare").value = m ? (m.share || "") : "";
            $("#mtSmbRoot").value = m ? (m.root_path || "/") : "/";
            $("#mtSmbDomain").value = opts.domain || "";
            $("#mtSmbUser").value = auth.user || "";
            $("#mtSmbPass").placeholder = auth.has_password ? "已加密保存（留空保持不变）" : "加密保存于 Vault";
            $("#mtSmbEncrypt").checked = !!opts.encrypt;
            setMountSmbAuth(auth.kind === "guest" ? "guest" : "password");
        } else if (C.mtKind === "sftp") {
            $("#mtSftpHost").value = m ? (m.host || "") : "";
            $("#mtSftpPort").value = m && m.port ? String(m.port) : "22";
            $("#mtSftpRoot").value = m ? (m.root_path || "/") : "/";
            $("#mtSftpUser").value = auth.user || "";
            $("#mtSftpPass").placeholder = auth.has_password ? "已加密保存（留空保持不变）" : "加密保存于 Vault";
            $("#mtSftpKey").placeholder = auth.has_key ? "已加密保存私钥（留空保持不变，粘贴新内容覆盖）" : "-----BEGIN OPENSSH PRIVATE KEY-----";
            $("#mtSftpKeyPass").placeholder = auth.has_passphrase ? "已加密保存口令（留空保持不变）" : "无口令留空";
            $("#mtSftpHostKeyPol").value = opts.host_key_policy || "accept_new";
            const hkFp = opts.host_key_fingerprint || "";
            $("#mtSftpHkInfo").innerHTML = hkFp
                ? `已信任的主机指纹：<code>${esc(hkFp)}</code>（指纹变化将拒绝连接）`
                : "首次连接成功后会记录服务器公钥，之后指纹不一致将拒绝连接。";
            $("#mtSftpResetHkRow").style.display = hkFp ? "" : "none";
            $("#mtSftpResetHk").checked = false;
            setMountSftpAuth(auth.kind || "password");
        }
        $("#mountCfgModal").classList.add("show");
    }

    function buildMountPayload() {
        const k = C.mtKind;
        const body = {
            kind: k,
            name: $("#mtName").value.trim(),
            options: { read_only: !!$("#mtReadOnly").checked },
        };
        if (C.mtEditId) body.id = C.mtEditId;
        if (k === "local") {
            body.root_path = $("#mtLocalPath").value.trim();
        } else if (k === "smb") {
            body.host = $("#mtSmbHost").value.trim();
            body.port = Number($("#mtSmbPort").value || 445);
            body.share = $("#mtSmbShare").value.trim();
            body.root_path = $("#mtSmbRoot").value.trim() || "/";
            body.options.domain = $("#mtSmbDomain").value.trim();
            body.options.encrypt = !!$("#mtSmbEncrypt").checked;
            if (C.mtSmbAuth === "guest") {
                body.auth = { kind: "guest" };
            } else {
                const auth = { kind: "password", user: $("#mtSmbUser").value.trim() };
                const pw = $("#mtSmbPass").value;
                if (pw !== "") auth.password = pw;
                body.auth = auth;
            }
        } else if (k === "sftp") {
            body.host = $("#mtSftpHost").value.trim();
            body.port = Number($("#mtSftpPort").value || 22);
            body.root_path = $("#mtSftpRoot").value.trim() || "/";
            body.options.host_key_policy = $("#mtSftpHostKeyPol").value || "accept_new";
            if ($("#mtSftpResetHk").checked) body.options.reset_host_key = true;
            const auth = { kind: C.mtSftpAuth, user: $("#mtSftpUser").value.trim() };
            const pw = $("#mtSftpPass").value;
            const pk = $("#mtSftpKey").value.trim();
            const pp = $("#mtSftpKeyPass").value;
            if (pw !== "") auth.password = pw;
            if (pk !== "") auth.private_key = pk;
            if (pp !== "") auth.passphrase = pp;
            body.auth = auth;
        }
        return body;
    }

    function renderMountTestResult(res) {
        const el = $("#mtTestResult");
        el.style.display = "block";
        if (res.ok) {
            const q = res.quota || {};
            const qTxt = q.total > 0 ? ` · 可用 ${fmtBytes(q.free)} / ${fmtBytes(q.total)}` : "";
            const cntRaw = res.item_count !== undefined ? res.item_count : res.entry_count;
            const cntTxt = cntRaw !== undefined ? ` · 当前 ${cntRaw} 项` : "";
            const st = res.stages || {};
            const msRaw = st.connect_ms !== undefined ? st.connect_ms : (st.access_ms !== undefined ? st.access_ms : res.latency_ms);
            const msTxt = msRaw !== undefined ? ` · ${Math.round(msRaw)}ms` : "";
            const bkTxt = res.backend ? `驱动: ${res.backend}` : "";
            const fpTxt = res.fingerprint ? ` · 主机指纹 ${res.fingerprint}` : "";
            el.className = "gd-test-box ok";
            el.innerHTML = `<div class="gd-test-h">✓ 连接正常${esc(cntTxt)}${esc(qTxt)}</div>
                <div class="gd-test-sub mono">${esc(bkTxt + msTxt + fpTxt)}</div>`;
        } else {
            el.className = "gd-test-box err";
            el.innerHTML = `<div class="gd-test-h">✕ 连接失败：${esc(res.error || "未知错误")}</div>
                ${res.backend ? `<div class="gd-test-sub mono">驱动: ${esc(res.backend)}</div>` : ""}`;
        }
    }

    async function testMount() {
        const btn = $("#mtCfgTestBtn");
        const old = btn.innerHTML;
        btn.disabled = true;
        btn.innerHTML = ic("refresh", "spin") + "测试中…";
        resetMountTestBox();
        try {
            const payload = buildMountPayload();
            if (!payload.name) payload.name = MOUNT_KIND_LABEL[C.mtKind] || C.mtKind;
            const res = await api("/api/mounts/test", { body: payload });
            renderMountTestResult(res);
            if (C.mtEditId) {
                await loadDrives().catch(() => {});
                if (C.onChanged) C.onChanged();
            }
        } catch (e) {
            renderMountTestResult({ ok: false, error: e.message });
        } finally {
            btn.disabled = false;
            btn.innerHTML = old;
        }
    }

    async function saveMount() {
        const payload = buildMountPayload();
        if (!payload.name) {
            toast("请填写存储显示名称", "err");
            $("#mtName").focus();
            return;
        }
        const btn = $("#mtCfgSaveBtn");
        btn.disabled = true;
        try {
            let res;
            if (C.mtEditId) {
                res = await api(`/api/mounts/${C.mtEditId}`, { method: "PATCH", body: payload });
                toast(`已保存「${res.mount.name}」`, "ok");
            } else {
                res = await api("/api/mounts", { body: payload });
                toast(`已添加「${res.mount.name}」`, "ok");
            }
            clearMountSecrets();
            $("#mountCfgModal").classList.remove("show");
            await loadDrives();
            if (C.onChanged) C.onChanged();
            if (!C.mtEditId && res.mount && C.onSelectDrive) {
                C.onSelectDrive({ kind: "mount", mountId: res.mount.id });
            }
        } catch (e) {
            toast(e.message, "err");
        } finally {
            btn.disabled = false;
        }
    }

    async function deleteMount(mountId) {
        const m = getMount(mountId);
        if (!m) return;
        const ok = await confirmDlg(
            `移除「${m.name}」`,
            `确认移除挂载存储「<b>${esc(m.name)}</b>」？<br><span class="hint">Vault 中加密保存的密码/私钥将立即销毁（不会删除源目录中的任何文件）。</span>`,
            true
        );
        if (!ok) return;
        const doDelete = async (force) => {
            const r = await fetch(`/api/mounts/${m.id}${force ? "?force=1" : ""}`, {
                method: "DELETE",
                credentials: "same-origin",
                headers: { "X-Hub115": "1" },
            });
            if (r.status === 401) { location.href = "/login"; throw new Error("会话已过期"); }
            const data = await r.json().catch(() => ({}));
            return { status: r.status, data };
        };
        try {
            let res = await doDelete(false);
            if (res.status === 409 && res.data && res.data.need_force) {
                const names = (res.data.rules || []).map((x) => `「${esc(x.name)}」`).join("、");
                const ok2 = await confirmDlg(
                    "存储仍被备份计划引用",
                    `以下备份计划仍在使用「<b>${esc(m.name)}</b>」：${names}<br><span class="hint">继续移除后，这些计划将无法运行，需要手动编辑或删除。确定仍要移除吗？</span>`,
                    true
                );
                if (!ok2) return;
                res = await doDelete(true);
            }
            if (res.status >= 400 || (res.data && res.data.ok === false)) {
                throw new Error((res.data && res.data.error) || `HTTP ${res.status}`);
            }
            $("#mountCfgModal").classList.remove("show");
            toast(`已移除「${m.name}」`, "ok");
            await loadDrives();
            if (C.onChanged) C.onChanged(`mount:${m.id}`);
        } catch (e) {
            toast(e.message, "err");
        }
    }

    // ============================================================ 多 115 账号独立挂载弹窗
    function stopP115Qr() {
        if (C.p115QrTimer) {
            clearInterval(C.p115QrTimer);
            C.p115QrTimer = null;
        }
    }

    function setP115LoginMode(mode) {
        C.p115LoginMode = mode === "cookie" ? "cookie" : "qr";
        $$("#p115LoginSeg button").forEach((b) => b.classList.toggle("on", b.dataset.pm === C.p115LoginMode));
        $("#p115PaneQr").style.display = C.p115LoginMode === "qr" ? "" : "none";
        $("#p115PaneCookie").style.display = C.p115LoginMode === "cookie" ? "" : "none";
    }

    function resetP115TestBox() {
        const el = $("#p115TestResult");
        if (!el) return;
        el.style.display = "none";
        el.className = "gd-test-box";
        el.innerHTML = "";
    }

    function clearP115Secrets() {
        stopP115Qr();
        C.p115QrStartSeq++;
        C.p115QrSid = "";
        C.p115QrReadySid = "";
        const ck = $("#p115Cookie");
        if (ck) ck.value = "";
        const box = $("#p115QrBox");
        if (box) box.style.display = "none";
        const img = $("#p115QrImg");
        if (img) img.removeAttribute("src");
        const st = $("#p115QrStatus");
        if (st) st.textContent = "";
    }

    function openP115Modal(accountId) {
        const a = accountId ? getP115Account(accountId) : null;
        C.p115EditId = a ? Number(a.id) : null;
        clearP115Secrets();
        resetP115TestBox();

        $("#p115CfgTitle").textContent = a ? `配置 115 账号 · ${a.name}` : "添加 115 账号";
        $("#p115CfgDeleteBtn").style.display = a ? "" : "none";
        $("#p115Name").value = a ? a.name : "";
        $("#p115Rate").value = a ? String(a.rate || 2.0) : "2.0";

        const hint = $("#p115EditHint");
        if (a) {
            hint.style.display = "block";
            const infoParts = [];
            if (a.user_name) infoParts.push(esc(a.user_name));
            if (a.uid_masked) infoParts.push(`UID ${esc(a.uid_masked)}`);
            if (a.vip_label) infoParts.push(`<span class="drv-acc-vip" style="display:inline-flex;vertical-align:middle">◆ ${esc(a.vip_label)}</span>`);
            if (a.space_total > 0) {
                const used = Math.max(0, Number(a.space_total) - Number(a.space_remain || 0));
                infoParts.push(`已用 ${fmtBytes(used)} / ${fmtBytes(a.space_total)}（剩 ${fmtBytes(a.space_remain)}）`);
            }
            hint.innerHTML = `已独立加密保存凭据${infoParts.length ? "（" + infoParts.join(" · ") + "）" : ""}。不重新扫码/不填新 Cookie 时保持原凭据不变。`;
        } else {
            hint.style.display = "none";
            hint.innerHTML = "";
        }
        $("#p115Cookie").placeholder = a ? "留空保持原 Cookie 不变；粘贴新 Cookie 可更新登录态" : "UID=...; CID=...; SEID=...; KID=...";
        setP115LoginMode("qr");
        $("#p115CfgModal").classList.add("show");
    }

    async function startP115Qr() {
        stopP115Qr();
        C.p115QrSid = "";
        C.p115QrReadySid = "";
        C.p115QrErrs = 0;
        const mySeq = ++C.p115QrStartSeq;
        const btn = $("#p115QrStartBtn");
        const stEl = $("#p115QrStatus");
        const box = $("#p115QrBox");
        btn.disabled = true;
        try {
            const appType = $("#p115QrApp").value || "wechatmini";
            const r = await api("/api/p115-accounts/qr/start", { body: { app: appType } });
            if (mySeq !== C.p115QrStartSeq || !$("#p115CfgModal").classList.contains("show")) return;
            const sid = r.session_id || "";
            if (!sid) throw new Error("未获取到二维码会话");
            C.p115QrSid = sid;
            $("#p115QrImg").src = "/api/p115-accounts/qr/image/" + encodeURIComponent(sid) + "?t=" + Date.now();
            box.style.display = "flex";
            stEl.textContent = "请使用 115 App 扫码登录（独立保存，不影响其他 115 账号）…";
            C.p115QrTimer = setInterval(async () => {
                if (C.p115QrSid !== sid || !$("#p115CfgModal").classList.contains("show")) { stopP115Qr(); return; }
                try {
                    const p = await api("/api/p115-accounts/qr/poll/" + encodeURIComponent(sid));
                    if (C.p115QrSid !== sid || !$("#p115CfgModal").classList.contains("show")) return;
                    C.p115QrErrs = 0;
                    if (p.status === "scanned") {
                        stEl.textContent = "已扫码，请在手机上点击确认登录…";
                    } else if (p.status === "confirmed") {
                        stopP115Qr();
                        C.p115QrReadySid = sid;
                        stEl.textContent = "✅ 已确认！请填写显示名称并点击底部「保存」完成挂载";
                    } else if (p.status === "expired" || p.status === "canceled" || p.status === "error") {
                        stopP115Qr();
                        stEl.textContent = "⚠ " + (p.message || "二维码已失效，请重新生成");
                    }
                } catch (e) {
                    if (C.p115QrSid !== sid) return;
                    C.p115QrErrs = (C.p115QrErrs || 0) + 1;
                    if (C.p115QrErrs >= 3) {
                        stopP115Qr();
                        stEl.textContent = "⚠ 轮询失败：" + e.message;
                    } else {
                        stEl.textContent = "网络波动，正在重试扫码状态…";
                    }
                }
            }, 2200);
        } catch (e) {
            if (mySeq === C.p115QrStartSeq) toast(e.message, "err");
        } finally {
            btn.disabled = false;
        }
    }

    function renderP115TestResult(res) {
        const el = $("#p115TestResult");
        el.style.display = "block";
        if (res.ok) {
            const p = res.profile || {};
            const parts = [];
            if (p.user_name) parts.push(p.user_name);
            if (p.uid) parts.push(`UID ${String(p.uid).length > 4 ? "****" + String(p.uid).slice(-4) : "****"}`);
            if (p.vip_label) parts.push(p.vip_label);
            if (p.space_total > 0) parts.push(`可用 ${fmtBytes(p.space_remain)} / ${fmtBytes(p.space_total)}`);
            const ms = res.stages && res.stages.verify_ms !== undefined ? `耗时 ${Math.round(res.stages.verify_ms)}ms` : "";
            const oa = p.open_ready ? " · OpenAPI 已就绪" : " · 仅 Cookie 端";
            el.className = "gd-test-box ok";
            el.innerHTML = `<div class="gd-test-h">✓ 连通正常${parts.length ? " · " + esc(parts.join(" · ")) : ""}</div>
                <div class="gd-test-sub mono">${esc(ms + oa)}</div>`;
        } else {
            el.className = "gd-test-box err";
            el.innerHTML = `<div class="gd-test-h">✕ 校验失败：${esc(res.error || "未知错误")}</div>`;
        }
    }

    async function testP115() {
        const rawCk = $("#p115Cookie").value.trim();
        if (C.p115QrReadySid && !rawCk) {
            const el = $("#p115TestResult");
            el.style.display = "block";
            el.className = "gd-test-box ok";
            el.innerHTML = `<div class="gd-test-h">✓ 已扫码确认，请直接点击「保存」（系统将自动校验并挂载，避免一次性扫码会话被提前消耗）</div>`;
            return;
        }
        if (!C.p115EditId && !rawCk) {
            toast("请先扫码确认或粘贴 115 Cookie", "info");
            return;
        }
        const btn = $("#p115CfgTestBtn");
        const old = btn.innerHTML;
        btn.disabled = true;
        btn.innerHTML = ic("refresh", "spin") + "校验中…";
        resetP115TestBox();
        try {
            const body = { rate: Number($("#p115Rate").value || 2.0) };
            if (rawCk) body.cookie = rawCk;
            else body.id = C.p115EditId;
            const res = await api("/api/p115-accounts/test", { body });
            renderP115TestResult(res);
            if (C.p115EditId && !rawCk) {
                await loadDrives().catch(() => {});
                if (C.onChanged) C.onChanged();
            }
        } catch (e) {
            renderP115TestResult({ ok: false, error: e.message });
        } finally {
            btn.disabled = false;
            btn.innerHTML = old;
        }
    }

    async function saveP115() {
        const name = $("#p115Name").value.trim();
        if (!name) {
            toast("请填写 115 账号显示名称", "err");
            $("#p115Name").focus();
            return;
        }
        const rawCk = $("#p115Cookie").value.trim();
        const qsid = C.p115QrReadySid || "";
        if (!C.p115EditId && !qsid && !rawCk) {
            toast("请先扫码确认登录或粘贴该账号的 Cookie", "err");
            return;
        }
        const body = {
            name,
            rate: Number($("#p115Rate").value || 2.0),
        };
        if (qsid) body.session_id = qsid;
        else if (rawCk) body.cookie = rawCk;

        const btn = $("#p115CfgSaveBtn");
        const old = btn.innerHTML;
        btn.disabled = true;
        btn.innerHTML = ic("refresh", "spin") + "验证并保存…";
        try {
            let res;
            if (C.p115EditId) {
                res = await api(`/api/p115-accounts/${C.p115EditId}`, { method: "PATCH", body });
                toast(`已保存「${res.account.name}」`, "ok");
            } else {
                res = await api("/api/p115-accounts", { body });
                toast(`已独立挂载 115 账号「${res.account.name}」（未影响主账号）`, "ok");
            }
            clearP115Secrets();
            $("#p115CfgModal").classList.remove("show");
            await loadDrives();
            if (C.onChanged) C.onChanged();
            if (!C.p115EditId && res.account && C.onSelectDrive) {
                C.onSelectDrive({ kind: "p115", p115Id: res.account.id, p115Cid: "0" });
            }
        } catch (e) {
            if (qsid) {
                C.p115QrReadySid = "";
                $("#p115QrStatus").textContent = "⚠ " + e.message + "（如需重试请重新生成二维码或粘贴 Cookie）";
            }
            toast(e.message, "err");
        } finally {
            btn.disabled = false;
            btn.innerHTML = old;
        }
    }

    async function deleteP115(accountId) {
        const a = getP115Account(accountId);
        if (!a) return;
        const ok = await confirmDlg(
            `移除「${a.name}」`,
            `确认移除挂载的 115 账号「<b>${esc(a.name)}</b>」？<br><span class="hint">Vault 中加密保存的该账号 Cookie 与本地独立令牌目录将立即销毁（不会影响其他 115 账号与云端文件）。</span>`,
            true
        );
        if (!ok) return;
        const doDelete = async (force) => {
            const r = await fetch(`/api/p115-accounts/${a.id}${force ? "?force=1" : ""}`, {
                method: "DELETE",
                credentials: "same-origin",
                headers: { "X-Hub115": "1" },
            });
            if (r.status === 401) { location.href = "/login"; throw new Error("会话已过期"); }
            const data = await r.json().catch(() => ({}));
            return { status: r.status, data };
        };
        try {
            let res = await doDelete(false);
            if (res.status === 409 && res.data && res.data.need_force) {
                const names = (res.data.rules || []).map((x) => `「${esc(x.name)}」`).join("、");
                const ok2 = await confirmDlg(
                    "账号仍被备份计划引用",
                    `以下备份计划仍在使用「<b>${esc(a.name)}</b>」：${names}<br><span class="hint">继续移除后，这些计划将无法运行，需要手动编辑或删除。确定仍要移除吗？</span>`,
                    true
                );
                if (!ok2) return;
                res = await doDelete(true);
            }
            if (res.status >= 400 || (res.data && res.data.ok === false)) {
                throw new Error((res.data && res.data.error) || `HTTP ${res.status}`);
            }
            $("#p115CfgModal").classList.remove("show");
            clearP115Secrets();
            toast(`已移除「${a.name}」`, "ok");
            await loadDrives();
            if (C.onChanged) C.onChanged(`p115:${a.id}`);
        } catch (e) {
            toast(e.message, "err");
        }
    }

    async function mtBrowseLocal(path) {
        try {
            const d = await api(`/api/local/list?path=${encodeURIComponent(path || "")}&dirs_only=1`);
            C.mtLocalCur = d.path || "";
            $("#mtLocalQuick").innerHTML = (d.quick_roots || []).map((q) =>
                `<button type="button" class="drv-mv-qbtn" data-lp="${esc(q.path)}">${esc(q.name)}</button>`
            ).join("");
            $("#mtLocalCrumb").innerHTML = (d.crumbs || []).map((c, i) =>
                `${i > 0 ? `<span class="sep">/</span>` : ""}<button type="button" data-lp="${esc(c.path)}">${esc(c.name)}</button>`
            ).join("");
            const rows = (d.items || []).map((it) =>
                `<button type="button" class="drv-mv-row" data-lp="${esc(it.path)}"><span class="drv-ic dir">${ic("folder")}</span><span class="drv-mv-nm">${esc(it.name)}</span></button>`
            ).join("");
            $("#mtLocalList").innerHTML = rows || `<div class="hint" style="padding:14px;text-align:center">无子目录</div>`;
            $("#mtLocalPicker").style.display = "block";
        } catch (e) {
            toast(e.message, "err");
        }
    }

    function bindClouds() {
        // 添加云存储/本地存储卡片选择（同时绑定两个分组网格）
        const onPickCard = (ev) => {
            const card = ev.target.closest("[data-provider]");
            if (!card || card.classList.contains("disabled")) return;
            const prov = card.dataset.provider;
            $("#clPickerModal").classList.remove("show");
            if (prov === "gdrive") openGDriveModal(null);
            else if (prov === "115") openP115Modal(null);
            else if (["local", "smb", "sftp"].includes(prov)) openMountModal(prov, null);
        };
        $("#clPickerGrid").addEventListener("click", onPickCard);
        const locGrid = $("#clPickerLocalGrid");
        if (locGrid) locGrid.addEventListener("click", onPickCard);

        // 挂载存储弹窗交互
        $("#mtSmbAuthSeg").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-ma]");
            if (b) setMountSmbAuth(b.dataset.ma);
        });
        $("#mtSftpAuthSeg").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-sa]");
            if (b) setMountSftpAuth(b.dataset.sa);
        });
        $("#mtLocalBrowseBtn").onclick = () => mtBrowseLocal($("#mtLocalPath").value.trim());
        $("#mtLocalPicker").addEventListener("click", (ev) => {
            const b = ev.target.closest("[data-lp]");
            if (b) mtBrowseLocal(b.dataset.lp);
        });
        $("#mtLocalPickClose").onclick = () => { $("#mtLocalPicker").style.display = "none"; };
        $("#mtLocalPickUse").onclick = () => {
            if (C.mtLocalCur) {
                $("#mtLocalPath").value = C.mtLocalCur;
                if (!$("#mtName").value.trim()) {
                    const segs = C.mtLocalCur.replace(/\\+/g, "/").replace(/\/+$/, "").split("/").filter(Boolean);
                    if (segs.length) $("#mtName").value = segs[segs.length - 1];
                }
            }
            $("#mtLocalPicker").style.display = "none";
        };
        $$("#mountCfgModal [data-close]").forEach((btn) => btn.addEventListener("click", clearMountSecrets));
        $("#mtCfgTestBtn").onclick = testMount;
        $("#mtCfgSaveBtn").onclick = saveMount;
        $("#mtCfgDeleteBtn").onclick = () => { if (C.mtEditId) deleteMount(C.mtEditId); };

        // 多 115 账号弹窗交互
        $("#p115LoginSeg").addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-pm]");
            if (b) setP115LoginMode(b.dataset.pm);
        });
        $("#p115QrStartBtn").onclick = startP115Qr;
        $$("#p115CfgModal [data-close]").forEach((btn) => btn.addEventListener("click", clearP115Secrets));
        const p115ModalEl = $("#p115CfgModal");
        if (p115ModalEl) {
            // 监听 Escape 或遮罩点击关闭时同步停止轮询并清空敏感输入
            const obs = new MutationObserver(() => {
                if (!p115ModalEl.classList.contains("show")) clearP115Secrets();
            });
            obs.observe(p115ModalEl, { attributes: true, attributeFilter: ["class"] });
        }
        $("#p115CfgTestBtn").onclick = testP115;
        $("#p115CfgSaveBtn").onclick = saveP115;
        $("#p115CfgDeleteBtn").onclick = () => { if (C.p115EditId) deleteP115(C.p115EditId); };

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
        getMounts: () => C.mounts,
        getMount,
        getP115Accounts: () => C.p115Accounts,
        getP115Account,
        isLoaded: (kind) => (kind ? !!C.loadedKinds[kind] : (C.loadedKinds.gd && C.loadedKinds.mount && C.loadedKinds.p115)),
        getCaps: () => C.caps,
        getRapidDefaults: () => C.rapidDefaults,
        gdBadgeHtml,
        mountBadgeHtml,
        mountIconHtml,
        mountSummary,
        statusDotCls,
        openAddPicker,
        openGDriveModal,
        openMountModal,
        openP115Modal,
        deleteGDrive,
        deleteMount,
        deleteP115,
        setCallbacks: (cbs) => {
            C.onChanged = cbs.onChanged || null;
            C.onSelectDrive = cbs.onSelectDrive || null;
        },
    };
})();
