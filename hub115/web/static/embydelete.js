/* hub115 Emby 删片联动：设置卡片（生成接收地址、待确认与最近记录） */
(function () {
    "use strict";
    const H = window.Hub;
    if (!H) return;
    const { $, esc, api, toast, confirmDlg, copyText, fmtShortTs } = H;

    const STATES = {
        held: ["待确认", "b-amber"], queued: ["排队中", "b-gray"], running: ["核对结果中", "b-blue"],
        done: ["已移入回收站", "b-green"], skipped: ["未删除", "b-gray"], dismissed: ["已忽略", "b-gray"],
    };
    const LOCAL = { queued: "本地联动排队中", applying: "本地联动中", applied: "本地已联动", needs_sync: "本地待全量同步", held: "本地联动被熔断暂停", failed: "本地联动失败" };
    let view = { records: [] };

    function row(r) {
        const [label, cls] = STATES[r.state] || [r.state, "b-gray"];
        const list = r.files.map((f) => esc(f.name) + (r.state !== "done" && f.status === "deleted" ? "（已删）" : "")).join("\n");
        const names = r.file_count > 5 ? `<details><summary>共 ${r.file_count} 个文件</summary>${list}</details>` : list;
        const notes = [r.reason, LOCAL[r.local_state] || r.local_state].filter(Boolean).join("；");
        const acts = r.state === "held"
            ? `<div style="margin-top:6px"><button class="btn btn-soft-danger btn-xs" type="button" data-edact="confirm" data-id="${r.id}">确认删除</button> <button class="btn btn-ghost btn-xs" type="button" data-edact="dismiss" data-id="${r.id}">忽略</button></div>` : "";
        return `<div class="log-row"><span class="t">${esc(fmtShortTs(r.at))}</span><span class="badge ${cls}">${esc(label)}</span>
            <div class="m"><b>${esc(r.title || r.rel)}</b>（${esc(r.type)} · ${esc(r.mapping)}）${names ? `\n${names}` : ""}${notes ? `\n${esc(notes)}` : ""}${acts}</div></div>`;
    }

    async function loadSettingsCard() {
        const box = $("#edList");
        if (!box) return;
        try { view = await api("/api/emby-delete"); }
        catch (e) { box.innerHTML = `<div class="hint">记录读取失败：${esc(e.message)}</div>`; return; }
        const held = view.records.filter((r) => r.state === "held").length;
        $("#edSummary").textContent = `待确认 ${held} 条 · 24 小时内自动删除 ${view.used_today} 个文件`
            + (view.rejected ? ` · 因积压过多拒收过 ${view.rejected} 个事件` : "");
        $("#edDismissAll").style.display = held > 1 ? "" : "none";
        box.innerHTML = view.records.map(row).join("") || `<div class="hint">暂无记录</div>`;
    }

    async function decide(ids, action) {
        const files = view.records.filter((r) => ids.includes(r.id)).reduce((n, r) => n + r.todo, 0);
        const text = action === "confirm" ? `将把 <b>${files}</b> 个文件移入 115 回收站（执行前仍会逐个核对）。` : `忽略 ${ids.length} 条记录，115 文件保持不动。`;
        if (!(await confirmDlg(action === "confirm" ? "确认删除" : "忽略", text, { ok: "确定", danger: action === "confirm" }))) return;
        try { await api("/api/emby-delete/decide", { body: { ids, action } }); toast("已提交", "ok"); }
        catch (e) { toast(e.message, "err"); }
        loadSettingsCard();
    }

    function hookUrl() {
        const token = $('[data-k="emby_delete.token"]').value.trim();
        $("#edUrl").value = token ? `${location.origin}/api/emby/webhook?token=${token}` : "";
    }

    $("#edGenBtn").onclick = () => {
        const bytes = crypto.getRandomValues(new Uint8Array(24));
        $('[data-k="emby_delete.token"]').value = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
        hookUrl();
        toast("已生成，请复制地址后保存；保存后不再显示", "ok");
    };
    $('[data-k="emby_delete.token"]').addEventListener("input", hookUrl);
    $("#edCopyBtn").onclick = async () => {
        const url = $("#edUrl").value;
        if (!url) { toast("令牌保存后不再显示，如需地址请重新生成", "err"); return; }
        toast((await copyText(url, $("#edUrl"))) ? "已复制" : "复制失败，请手动选择", "ok");
    };
    $("#edRefreshBtn").onclick = loadSettingsCard;
    $("#edDismissAll").onclick = () => decide(view.records.filter((r) => r.state === "held").map((r) => r.id), "dismiss");
    $("#edList").addEventListener("click", (ev) => {
        const b = ev.target.closest("[data-edact]");
        if (b) decide([Number(b.dataset.id)], b.dataset.edact);
    });

    window.HubEmbyDelete = { loadSettingsCard };
})();
