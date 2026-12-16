/* hub115 官方 MediaInfo CLI 洗版探测与跨云双栏对比前端模块（原生 JS） */
(function () {
    "use strict";
    const H = window.Hub;
    if (!H) return;
    const { $, $$, esc, ic, api, toast, copyText, fmtBytes } = H;

    const M = {
        status: null,
        cur: null,          // 当前单文件弹窗的 probe 结果
        curTab: "text",     // text | full | json
        probeSeq: 0,
        cmpSeq: 0,
        reportCache: new Map(), // `${key}|${kind}` -> string（上限 30 条）
        basket: [],         // 最多 2 个对比槽: [{provider, fileId, name, path, size, label}]
        onChange: null,
    };

    function putReportCache(k, val) {
        M.reportCache.set(k, val);
        while (M.reportCache.size > 30) {
            M.reportCache.delete(M.reportCache.keys().next().value);
        }
    }

    function fmtBitrate(bps) {
        bps = Number(bps || 0);
        if (!bps || bps <= 0) return "—";
        if (bps >= 1e6) return (bps / 1e6).toFixed(2) + " Mb/s";
        if (bps >= 1e3) return Math.round(bps / 1e3) + " kb/s";
        return bps + " b/s";
    }

    function fmtStreamBytes(b) {
        b = Number(b || 0);
        if (!b) return "0 KB";
        if (b >= 1048576) return (b / 1048576).toFixed(2) + " MiB";
        return Math.max(1, Math.round(b / 1024)) + " KB";
    }

    function provBadge(prov, label) {
        if (prov === "115") return `<span class="badge b-blue">115</span>`;
        return `<span class="badge b-green">${esc(label || "GD")}</span>`;
    }

    async function refreshStatus() {
        try {
            const st = await api("/api/media/status");
            M.status = st;
            if (typeof M.onChange === "function") M.onChange();
            return st;
        } catch (_) {
            M.status = { available: false, enabled: true, version: "", hint: "状态获取失败", install: "" };
            return M.status;
        }
    }

    function getStatus() {
        return M.status;
    }

    function isAvailable() {
        return !!(M.status && M.status.available);
    }

    function getBasket() {
        return M.basket.slice();
    }

    function itemKeyOf(ref) {
        return `${ref.provider}|${ref.fileId}`;
    }

    function inBasket(ref) {
        if (!ref) return false;
        const k = itemKeyOf(ref);
        return M.basket.some((x) => itemKeyOf(x) === k);
    }

    function notifyBasket() {
        if (typeof M.onChange === "function") M.onChange();
        updateModalCompareBtn();
    }

    function toggleBasket(ref) {
        if (!ref || !ref.provider || !ref.fileId) return false;
        const k = itemKeyOf(ref);
        const idx = M.basket.findIndex((x) => itemKeyOf(x) === k);
        if (idx >= 0) {
            M.basket.splice(idx, 1);
            toast(`已移出洗版对比篮（${M.basket.length}/2）`, "info");
            notifyBasket();
            return false;
        }
        if (M.basket.length >= 2) {
            M.basket.shift();
        }
        M.basket.push({
            provider: ref.provider,
            fileId: ref.fileId,
            name: ref.name || ref.fileId,
            path: ref.path || ref.name || "",
            size: Number(ref.size || 0),
            label: ref.label || (ref.provider === "115" ? "115" : "GD"),
        });
        notifyBasket();
        if (M.basket.length === 2) {
            toast("对比篮已凑齐 2 个文件，可点击「对比(2/2)」查看洗版差异", "ok");
        } else {
            toast(`已加入洗版对比篮（${M.basket.length}/2），可切到其他标签或云盘再选第 2 个视频`, "ok");
        }
        return true;
    }

    function clearBasket() {
        M.basket = [];
        notifyBasket();
    }

    function updateModalCompareBtn() {
        const btn = $("#miAddCmpBtn");
        if (!btn || !M.cur) return;
        const ref = { provider: M.cur.provider, fileId: M.cur.file_id };
        const has = inBasket(ref);
        btn.innerHTML = ic("compare") + (has ? `已在对比篮 (${M.basket.length}/2)` : `加入对比 (${M.basket.length}/2)`);
        btn.classList.toggle("btn-primary", !has && M.basket.length === 1);
        btn.classList.toggle("btn-ghost", has || M.basket.length !== 1);
    }

    // ============================================================ 单文件洗版弹窗
    function renderBadgeTone(tone) {
        if (tone === "purple") return "mi-b-purple";
        if (tone === "amber") return "mi-b-amber";
        if (tone === "green") return "mi-b-green";
        if (tone === "cyan") return "mi-b-cyan";
        if (tone === "blue") return "mi-b-blue";
        return "mi-b-gray";
    }

    function renderSingleBody(data) {
        const sum = data.summary || {};
        const gen = sum.general || {};
        const vids = sum.videos || [];
        const auds = sum.audios || [];
        const subs = sum.texts || [];
        const meta = data.meta || {};
        const badges = sum.badges || [];

        const verWarn = meta.version_outdated
            ? `<div class="mi-warn"><span>此缓存由旧版 MediaInfo v${esc(meta.version)} 生成（当前系统为 v${esc(meta.current_version)}），可点击右上角「重新探测」刷新。</span></div>`
            : "";
        const truncWarn = meta.truncated
            ? `<div class="mi-warn"><span>该文件探测达到上游拉流上限（部分深层流信息可能未读完），结果仅供参考。</span></div>`
            : "";

        const badgesHtml = badges.length
            ? `<div class="mi-badges">${badges.map((b) => `<span class="mi-badge ${renderBadgeTone(b.tone)}">${esc(b.label)}</span>`).join("")}</div>`
            : "";

        const genHtml = `<div class="mi-gen-grid">
            <div class="mi-kv"><span>封装容器</span><b>${esc(gen.format || "—")}</b></div>
            <div class="mi-kv"><span>文件体积</span><b class="mono">${fmtBytes(gen.size || data.size)}</b></div>
            <div class="mi-kv"><span>影片时长</span><b class="mono">${esc(gen.duration_text || "—")}</b></div>
            <div class="mi-kv"><span>总码率</span><b class="mono">${fmtBitrate(gen.overall_bitrate)}</b></div>
            <div class="mi-kv"><span>章节数</span><b class="mono">${gen.chapters ? `${gen.chapters} 章` : "—"}</b></div>
            <div class="mi-kv"><span>来源云盘</span><b>${provBadge(data.provider)}</b></div>
        </div>`;

        const vidRows = vids.length
            ? vids.map((v, i) => `<tr>
                <td class="mono">#${esc(v.id || i + 1)}</td>
                <td><b>${esc(v.resolution_tag || v.resolution || "—")}</b>${v.resolution ? ` <span class="hint mono">(${esc(v.resolution)})</span>` : ""}</td>
                <td>${esc(v.codec_label || "—")}${v.bit_depth ? ` · ${v.bit_depth}bit` : ""}${v.profile ? ` <span class="hint">${esc(v.profile)}</span>` : ""}</td>
                <td>${(v.hdr && v.hdr.badges || []).map((hb) => `<span class="mi-chip ${hb.includes("Dolby") ? "purple" : (hb.includes("HDR") || hb.includes("HLG") ? "amber" : "")}">${esc(hb)}</span>`).join(" ")}${v.hdr && v.hdr.dv_compat ? ` <span class="hint">兼容 ${esc(v.hdr.dv_compat)}</span>` : ""}</td>
                <td class="mono">${v.fps ? `${v.fps} fps` : "—"}${v.fps_mode ? ` <span class="hint">${esc(v.fps_mode)}</span>` : ""}</td>
                <td class="mono">${fmtBitrate(v.bitrate)}</td>
            </tr>`).join("")
            : `<tr><td colspan="6" class="hint" style="text-align:center">无视频轨</td></tr>`;

        const audRows = auds.length
            ? auds.map((a, i) => `<tr>
                <td class="mono">#${esc(a.id || i + 1)}</td>
                <td>
                    <b>${esc(a.codec_label || "—")}</b>
                    ${a.is_atmos ? `<span class="mi-chip purple">Atmos</span>` : ""}
                    ${a.is_dtsx ? `<span class="mi-chip purple">DTS:X</span>` : ""}
                    ${a.is_lossless ? `<span class="mi-chip green">无损</span>` : ""}
                    ${a.default ? `<span class="mi-chip">默认</span>` : ""}
                </td>
                <td class="mono">${esc(a.channels_str || "—")}${a.channel_layout ? ` <span class="hint" title="${esc(a.channel_layout)}">${esc(a.channel_layout.slice(0, 22))}</span>` : ""}</td>
                <td class="mono">${fmtBitrate(a.bitrate)}</td>
                <td>${esc(a.language_label || a.language || "—")}</td>
                <td class="hint">${esc(a.title || "—")}</td>
            </tr>`).join("")
            : `<tr><td colspan="6" class="hint" style="text-align:center">无音频轨</td></tr>`;

        const subRows = subs.length
            ? subs.map((t, i) => `<tr class="${t.is_chinese ? "mi-row-zh" : ""}">
                <td class="mono">#${esc(t.id || i + 1)}</td>
                <td><b>${esc(t.codec_label || t.format || "—")}</b>${t.is_chinese ? ` <span class="mi-chip green">中字</span>` : ""}${t.default ? ` <span class="mi-chip">默认</span>` : ""}${t.forced ? ` <span class="mi-chip amber">强制</span>` : ""}</td>
                <td>${esc(t.language_label || t.language || "—")}${t.language ? ` <span class="hint mono">(${esc(t.language)})</span>` : ""}</td>
                <td class="hint">${esc(t.title || "—")}</td>
            </tr>`).join("")
            : `<tr><td colspan="4" class="hint" style="text-align:center">无内封字幕轨</td></tr>`;

        const footTxt = [
            meta.version ? `MediaInfo v${meta.version}` : "MediaInfo CLI",
            `拉流 ${fmtStreamBytes(meta.bytes_read)} / ${Number(meta.upstream_reqs || 0)} 次请求`,
            meta.elapsed_ms ? `用时 ${(Number(meta.elapsed_ms) / 1000).toFixed(2)}s` : "",
            meta.cached ? "来自跨云缓存 (0 流量)" : "实时探测",
        ].filter(Boolean).join(" · ");

        $("#miModalBody").innerHTML = `
            ${verWarn}${truncWarn}
            <div class="mi-path mono" title="${esc(data.path || data.name)}">${esc(data.path || data.name)}</div>
            ${badgesHtml}
            ${genHtml}
            <div class="mi-sec">
                <div class="mi-sec-h">视频轨道 (${vids.length})</div>
                <div class="mi-tbl-wrap"><table class="tbl mi-tbl">
                    <thead><tr><th>ID</th><th>分辨率</th><th>编码 / 位深</th><th>HDR / 杜比视界</th><th>帧率</th><th>视频码率</th></tr></thead>
                    <tbody>${vidRows}</tbody>
                </table></div>
            </div>
            <div class="mi-sec">
                <div class="mi-sec-h">音频轨道 (${auds.length})</div>
                <div class="mi-tbl-wrap"><table class="tbl mi-tbl">
                    <thead><tr><th>ID</th><th>音频编码</th><th>声道</th><th>码率</th><th>语言</th><th>标题</th></tr></thead>
                    <tbody>${audRows}</tbody>
                </table></div>
            </div>
            <div class="mi-sec">
                <div class="mi-sec-h">内封字幕 (${subs.length}${sum.zh_sub_count ? ` · 含 ${sum.zh_sub_count} 条中文` : ""})</div>
                <div class="mi-tbl-wrap"><table class="tbl mi-tbl">
                    <thead><tr><th>ID</th><th>格式</th><th>语言</th><th>标题</th></tr></thead>
                    <tbody>${subRows}</tbody>
                </table></div>
            </div>
            <div class="mi-sec">
                <div class="mi-rep-bar">
                    <div class="seg" id="miRepTabs">
                        <button type="button" class="on" data-mitab="text">官方标准报告</button>
                        <button type="button" data-mitab="full">--Full 完整报告</button>
                        <button type="button" data-mitab="json">原始 JSON</button>
                    </div>
                    <button class="btn btn-ghost btn-xs" id="miCopyRepBtn" type="button">${ic("copy")}复制报告</button>
                </div>
                <pre class="mi-pre mono" id="miRepPre">${esc(data.text || "")}</pre>
            </div>
            <div class="mi-foot mono">${esc(footTxt)}</div>
        `;
        M.curTab = "text";
        putReportCache(`${data.key}|text`, data.text || "");
        bindSingleReportEvents(data);
        updateModalCompareBtn();
    }

    function bindSingleReportEvents(data) {
        const tabs = $("#miRepTabs");
        if (tabs) {
            tabs.onclick = async (ev) => {
                const b = ev.target.closest("button[data-mitab]");
                if (!b) return;
                const kind = b.dataset.mitab;
                M.curTab = kind;
                $$("button[data-mitab]", tabs).forEach((x) => x.classList.toggle("on", x === b));
                const pre = $("#miRepPre");
                const ck = `${data.key}|${kind}`;
                if (M.reportCache.has(ck)) {
                    pre.textContent = M.reportCache.get(ck) || "";
                    return;
                }
                pre.textContent = "正在加载报告…";
                try {
                    const p = new URLSearchParams({ key: data.key, kind, name: data.path || data.name || "" });
                    const r = await api(`/api/media/report?${p.toString()}`);
                    let txt = r.content || "";
                    if (kind === "json") {
                        try { txt = JSON.stringify(JSON.parse(txt), null, 2); } catch (_) {}
                    }
                    putReportCache(ck, txt);
                    if (M.cur && M.cur.key === data.key && M.curTab === kind) pre.textContent = txt;
                } catch (e) {
                    pre.textContent = "加载失败：" + (e.message || e);
                }
            };
        }
        const cpBtn = $("#miCopyRepBtn");
        if (cpBtn) {
            cpBtn.onclick = async () => {
                const pre = $("#miRepPre");
                const txt = pre ? pre.textContent : "";
                if (!txt) return;
                const ok = await copyText(txt);
                toast(ok ? "已复制官方 MediaInfo 报告到剪贴板" : "复制失败，请手动选中复制", ok ? "ok" : "err");
            };
        }
    }

    async function openProbe(opts) {
        opts = opts || {};
        const prov = String(opts.provider || "").trim();
        const fid = String(opts.fileId || "").trim();
        const name = String(opts.name || fid);
        if (!prov || !fid) return;

        const seq = ++M.probeSeq;
        $("#miModalTitle").textContent = `媒体信息 · ${name}`;
        $("#miModalBody").innerHTML = `<div class="mi-loading">
            <div class="mi-spin"></div>
            <div><b>正在通过官方 MediaInfo CLI 探测头尾元数据…</b></div>
            <div class="hint">仅通过本机回环按需拉取头尾 Range 分片（通常 100 KB–2 MB / 1~3 秒），不下载整个视频</div>
        </div>`;
        $("#mediaModal").classList.add("show");
        M.cur = { provider: prov, file_id: fid, name, path: opts.path || name, size: Number(opts.size || 0), label: opts.label || "" };
        updateModalCompareBtn();

        try {
            const data = await api("/api/media/probe", {
                body: { provider: prov, file_id: fid, force: !!opts.force },
            });
            if (seq !== M.probeSeq) return;
            data.label = opts.label || (prov === "115" ? "115" : "GD");
            M.cur = data;
            if (opts.force) {
                M.reportCache.delete(`${data.key}|text`);
                M.reportCache.delete(`${data.key}|full`);
                M.reportCache.delete(`${data.key}|json`);
            }
            renderSingleBody(data);
        } catch (err) {
            if (seq !== M.probeSeq) return;
            const st = M.status || {};
            const instHtml = (!st.available && st.install)
                ? `<div class="mi-install-box"><div class="hint" style="margin-bottom:6px">安装官方 MediaArea 最新版 MediaInfo CLI 命令（Debian 12）：</div>
                   <pre class="mi-pre mono" style="max-height:90px">${esc(st.install)}</pre></div>`
                : "";
            $("#miModalBody").innerHTML = `<div class="mi-err-box">
                <div style="color:var(--danger);font-weight:600;margin-bottom:8px">探测失败：${esc(err.message || err)}</div>
                ${instHtml}
            </div>`;
        }
    }

    // ============================================================ 双文件跨云洗版对比
    function pickBetter(va, vb) {
        const a = Number(va || 0), b = Number(vb || 0);
        if (a === b || (a <= 0 && b <= 0)) return ["", ""];
        return a > b ? ["win", ""] : ["", "win"];
    }

    function renderCompareView(a, b) {
        const sa = a.summary || {}, sb = b.summary || {};
        const ga = sa.general || {}, gb = sb.general || {};
        const va = (sa.videos || [])[0] || {}, vb = (sb.videos || [])[0] || {};
        const audA = sa.audios || [], audB = sb.audios || [];
        const subA = sa.texts || [], subB = sb.texts || [];

        const [resA, resB] = pickBetter((va.width || 0) * (va.height || 0), (vb.width || 0) * (vb.height || 0));
        const [bitA, bitB] = pickBetter(va.bit_depth || 0, vb.bit_depth || 0);
        const [hdrA, hdrB] = pickBetter(va.hdr ? va.hdr.score : 0, vb.hdr ? vb.hdr.score : 0);
        const [obrA, obrB] = pickBetter(ga.overall_bitrate || 0, gb.overall_bitrate || 0);
        const [vbrA, vbrB] = pickBetter(va.bitrate || 0, vb.bitrate || 0);
        const [audWinA, audWinB] = pickBetter(sa.best_audio_score || 0, sb.best_audio_score || 0);
        const [zhWinA, zhWinB] = pickBetter(sa.zh_sub_count || 0, sb.zh_sub_count || 0);

        const row = (lbl, txtA, txtB, clsA, clsB) => `<tr>
            <td class="mi-cmp-k">${esc(lbl)}</td>
            <td class="mi-cmp-v ${clsA || ""}">${txtA}</td>
            <td class="mi-cmp-v ${clsB || ""}">${txtB}</td>
        </tr>`;

        const fmtVidCodec = (v) => esc([v.codec_label || "—", v.bit_depth ? `${v.bit_depth}-bit` : "", v.profile || ""].filter(Boolean).join(" · "));
        const fmtHdr = (v) => (v.hdr && v.hdr.badges && v.hdr.badges.length)
            ? v.hdr.badges.map((hb) => `<span class="mi-chip ${hb.includes("Dolby") ? "purple" : (hb.includes("HDR") || hb.includes("HLG") ? "amber" : "")}">${esc(hb)}</span>`).join(" ")
            : "—";
        const fmtAudOne = (x) => x
            ? `<b>${esc(x.codec_label)}</b> ${esc(x.channels_str || "")} ${x.bitrate ? `<span class="hint mono">${fmtBitrate(x.bitrate)}</span>` : ""} <span class="hint">${esc(x.language_label || "")}${x.title ? ` · ${esc(x.title)}` : ""}</span>`
            : `<span class="hint">—</span>`;
        const fmtSubOne = (x) => x
            ? `${x.is_chinese ? `<span class="mi-chip green">中字</span> ` : ""}<b>${esc(x.codec_label)}</b> <span class="hint">${esc(x.language_label || "")}${x.title ? ` · ${esc(x.title)}` : ""}</span>`
            : `<span class="hint">—</span>`;

        const maxAud = Math.max(audA.length, audB.length);
        let audRows = "";
        for (let i = 0; i < maxAud; i++) {
            audRows += row(`音轨 #${i + 1}`, fmtAudOne(audA[i]), fmtAudOne(audB[i]), audA[i] && audA[i].is_lossless ? "hi" : "", audB[i] && audB[i].is_lossless ? "hi" : "");
        }
        const maxSub = Math.max(subA.length, subB.length);
        let subRows = "";
        for (let i = 0; i < Math.min(maxSub, 12); i++) {
            subRows += row(`字幕 #${i + 1}`, fmtSubOne(subA[i]), fmtSubOne(subB[i]), subA[i] && subA[i].is_chinese ? "hi" : "", subB[i] && subB[i].is_chinese ? "hi" : "");
        }
        if (maxSub > 12) {
            subRows += row("更多字幕", `共 ${subA.length} 条（中字 ${sa.zh_sub_count || 0}）`, `共 ${subB.length} 条（中字 ${sb.zh_sub_count || 0}）`, "", "");
        }

        $("#miCmpBody").innerHTML = `
            <div class="mi-cmp-heads">
                <div class="mi-cmp-card">
                    <div class="mi-cmp-card-top">
                        ${provBadge(a.provider, a.label)}
                        <span class="hint mono">${fmtBytes(ga.size || a.size)}</span>
                        <button class="btn btn-ghost btn-xs" style="margin-left:auto" type="button" data-micmpopen="0">原版报告</button>
                    </div>
                    <div class="mi-cmp-fn mono" title="${esc(a.path || a.name)}">${esc(a.name)}</div>
                    <div class="mi-cmp-sub mono" title="${esc(a.path || "")}">${esc(a.path || "")}</div>
                </div>
                <div class="mi-cmp-card">
                    <div class="mi-cmp-card-top">
                        ${provBadge(b.provider, b.label)}
                        <span class="hint mono">${fmtBytes(gb.size || b.size)}</span>
                        <button class="btn btn-ghost btn-xs" style="margin-left:auto" type="button" data-micmpopen="1">原版报告</button>
                    </div>
                    <div class="mi-cmp-fn mono" title="${esc(b.path || b.name)}">${esc(b.name)}</div>
                    <div class="mi-cmp-sub mono" title="${esc(b.path || "")}">${esc(b.path || "")}</div>
                </div>
            </div>
            <div class="hint" style="margin:8px 0 10px">提示：绿色底纹仅按规格启发式标出相对占优项（高分辨率/高码率/杜比视界或HDR/无损音轨/内封中字），最终洗版请结合压制组与实际观感判断。</div>
            <div class="mi-tbl-wrap">
                <table class="tbl mi-tbl mi-cmp-tbl">
                    <thead><tr><th style="width:120px">对比维度</th><th>版本 A</th><th>版本 B</th></tr></thead>
                    <tbody>
                        ${row("分辨率 / 帧率", `<b>${esc(va.resolution_tag || "—")}</b> <span class="hint mono">${esc(va.resolution || "")}${va.fps ? ` · ${va.fps}fps` : ""}</span>`, `<b>${esc(vb.resolution_tag || "—")}</b> <span class="hint mono">${esc(vb.resolution || "")}${vb.fps ? ` · ${vb.fps}fps` : ""}</span>`, resA, resB)}
                        ${row("视频编码 / 位深", fmtVidCodec(va), fmtVidCodec(vb), bitA, bitB)}
                        ${row("HDR / 杜比视界", fmtHdr(va), fmtHdr(vb), hdrA, hdrB)}
                        ${row("总码率", `<b class="mono">${fmtBitrate(ga.overall_bitrate)}</b>`, `<b class="mono">${fmtBitrate(gb.overall_bitrate)}</b>`, obrA, obrB)}
                        ${row("视频码率", `<b class="mono">${fmtBitrate(va.bitrate)}</b>`, `<b class="mono">${fmtBitrate(vb.bitrate)}</b>`, vbrA, vbrB)}
                        ${row("封装 / 时长 / 体积", `${esc(ga.format || "—")} · ${esc(ga.duration_text || "—")} · <span class="mono">${fmtBytes(ga.size || a.size)}</span>`, `${esc(gb.format || "—")} · ${esc(gb.duration_text || "—")} · <span class="mono">${fmtBytes(gb.size || b.size)}</span>`, "", "")}
                        ${row("最佳音轨", `<b>${esc(sa.best_audio || "—")}</b>${sa.has_lossless_audio ? ' <span class="mi-chip green">无损</span>' : ""}${sa.has_atmos_audio ? ' <span class="mi-chip purple">Atmos/X</span>' : ""}`, `<b>${esc(sb.best_audio || "—")}</b>${sb.has_lossless_audio ? ' <span class="mi-chip green">无损</span>' : ""}${sb.has_atmos_audio ? ' <span class="mi-chip purple">Atmos/X</span>' : ""}`, audWinA, audWinB)}
                        ${row("中文字幕数", `<b>${sa.zh_sub_count || 0}</b> 条中文 / 共 ${sa.sub_count || 0} 条`, `<b>${sb.zh_sub_count || 0}</b> 条中文 / 共 ${sb.sub_count || 0} 条`, zhWinA, zhWinB)}
                        ${row("章节数", esc(ga.chapters ? `${ga.chapters} 章` : "—"), esc(gb.chapters ? `${gb.chapters} 章` : "—"), "", "")}
                        ${audRows}
                        ${subRows}
                    </tbody>
                </table>
            </div>
        `;
        $$("[data-micmpopen]", $("#miCmpBody")).forEach((btn) => {
            btn.onclick = () => {
                const target = btn.dataset.micmpopen === "0" ? a : b;
                $("#mediaCompareModal").classList.remove("show");
                M.cur = target;
                $("#miModalTitle").textContent = `媒体信息 · ${target.name}`;
                $("#mediaModal").classList.add("show");
                renderSingleBody(target);
            };
        });
    }

    async function openCompare(pair) {
        const list = Array.isArray(pair) && pair.length === 2 ? pair : M.basket;
        if (!list || list.length < 2) {
            toast("请先勾选 2 个视频文件，或将 2 个文件加入洗版对比篮", "info");
            return;
        }
        const cSeq = ++M.cmpSeq;
        const [ra, rb] = list;
        $("#miCmpBody").innerHTML = `<div class="mi-loading">
            <div class="mi-spin"></div>
            <div><b>正在并发探测 2 个视频的官方 MediaInfo…</b></div>
            <div class="hint mono">${esc(ra.name)}  vs  ${esc(rb.name)}</div>
        </div>`;
        $("#mediaCompareModal").classList.add("show");
        try {
            const [da, db] = await Promise.all([
                api("/api/media/probe", { body: { provider: ra.provider, file_id: ra.fileId } }),
                api("/api/media/probe", { body: { provider: rb.provider, file_id: rb.fileId } }),
            ]);
            if (cSeq !== M.cmpSeq) return;
            da.label = ra.label || (ra.provider === "115" ? "115" : "GD");
            db.label = rb.label || (rb.provider === "115" ? "115" : "GD");
            renderCompareView(da, db);
        } catch (err) {
            if (cSeq !== M.cmpSeq) return;
            $("#miCmpBody").innerHTML = `<div class="mi-err-box"><div style="color:var(--danger);font-weight:600">对比探测失败：${esc(err.message || err)}</div></div>`;
        }
    }

    function bindMediaModals() {
        const reBtn = $("#miReprobeBtn");
        if (reBtn) {
            reBtn.onclick = () => {
                if (!M.cur) return;
                openProbe({
                    provider: M.cur.provider,
                    fileId: M.cur.file_id,
                    name: M.cur.name,
                    path: M.cur.path,
                    size: M.cur.size,
                    label: M.cur.label,
                    force: true,
                });
            };
        }
        const addBtn = $("#miAddCmpBtn");
        if (addBtn) {
            addBtn.onclick = () => {
                if (!M.cur) return;
                toggleBasket({
                    provider: M.cur.provider,
                    fileId: M.cur.file_id,
                    name: M.cur.name,
                    path: M.cur.path,
                    size: M.cur.size,
                    label: M.cur.label,
                });
            };
        }
        const clrBtn = $("#miCmpClearBtn");
        if (clrBtn) {
            clrBtn.onclick = () => {
                clearBasket();
                $("#mediaCompareModal").classList.remove("show");
                toast("已清空洗版对比篮", "info");
            };
        }
    }

    bindMediaModals();
    window.HubMedia = {
        refreshStatus,
        getStatus,
        isAvailable,
        getBasket,
        inBasket,
        toggleBasket,
        clearBasket,
        openProbe,
        openCompare,
        setOnChange: (fn) => { M.onChange = fn; },
    };
})();
