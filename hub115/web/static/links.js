/* hub115 添加链接：115 离线下载与分享转存（只在打开本页时发请求） */
(function () {
    "use strict";
    const H = window.Hub;
    if (!H) return;
    const { $, esc, ic, api, toast, confirmDlg, fmtBytes } = H;

    const REFRESH_MS = 60000, LAST = "hub115_links_cid";
    const RESULT = { added: ["已提交", "b-green"], exists: ["已存在", "b-gray"], failed: ["失败", "b-red"], unknown: ["结果不明", "b-amber"] };
    const TASK = { "-1": ["下载失败", "b-red"], 0: ["分配中", "b-gray"], 1: ["下载中", "b-blue"], 2: ["已完成", "b-green"] };
    const L = { target: null, links: [], shares: [], invalid: [], dir: { cid: "0", path: [], items: [], count: 0 }, page: 1, timer: 0 };
    const post = (sub, body) => api("/api/links/" + sub, { body: body || {} });
    const badge = ([text, cls]) => `<span class="badge ${cls}">${esc(text)}</span>`;
    const btn = (attr, text, off) => `<button class="btn btn-ghost btn-xs" type="button" ${attr} ${off ? "disabled" : ""}>${esc(text)}</button>`;
    const crumbs = (nodes, key) => [{ cid: "0", name: "根目录" }, ...nodes].map((n, i) =>
        `${i ? '<span class="sep">/</span>' : ""}<button type="button" data-${key}="${esc(n.cid)}">${esc(n.name)}</button>`).join("");

    // 重复提交由后端按「链接 + 目录」拦住；这里只发请求、照原样显示结果
    async function submit(sub, body) {
        try {
            const r = await post(sub, body);
            if (!Array.isArray(r.results)) throw new Error("响应异常");
            return r.results;
        } catch (e) {
            const known = !!e.data && e.data.submitted !== undefined;
            toast(known ? e.message : "没有收到提交结果，请查看任务列表或目标目录；面板重启前再次提交不会重发已提交的内容", "err");
            if (known && /移动|改名|删除/.test(e.message)) setTarget(null);
            return null;
        }
    }

    // ------------------------------------------------ 目标目录
    async function browse(cid, more) {
        const offset = more ? L.dir.items.length : 0;
        try {
            const r = await api(`/api/drive/dirs?cid=${encodeURIComponent(cid)}&offset=${offset}&limit=100`);
            L.dir = { cid, path: (r.path || []).filter((n) => String(n.cid) !== "0"), items: [...(more ? L.dir.items : []), ...(r.items || [])], count: Number(r.count || 0) };
        } catch (e) {
            return toast(e.message, "err");
        }
        $("#lkDirCrumb").innerHTML = crumbs(L.dir.path, "lkdir");
        $("#lkDirs").innerHTML = L.dir.items.map((d) => `<div class="drv-mv-row" data-lkdir="${esc(d.id)}">${ic("folder")} ${esc(d.name)}</div>`).join("")
            || `<div class="empty">此目录下无子文件夹</div>`;
        $("#lkDirMore").style.display = L.dir.items.length < L.dir.count ? "" : "none";
        $("#lkDirPick").disabled = L.dir.cid === "0";
    }

    function setTarget(t) {
        L.target = t;
        if (t) localStorage.setItem(LAST, t.cid);
        $("#lkTarget").innerHTML = !t ? "尚未选择目标目录"
            : `目标：<b class="mono">${esc(t.path)}</b><br>` + (t.strm.generates
                ? `位于映射「${esc(t.strm.mapping)}」，入库后由现有同步生成 STRM`
                : `<span class="badge b-amber">不在任何映射内，不会生成 STRM</span>`);
    }

    // 提交的目录就是确认框里显示的那个
    async function confirmSubmit(title, count) {
        const t = L.target;
        if (!t) { toast("请先选定目标目录", "warn"); return null; }
        const yes = await confirmDlg(title, `保存到 <b class="mono">${esc(t.path)}</b><br>共 ${count} 项${t.strm.generates ? "" : "<br>该目录不会生成 STRM"}`
            + "<br><span class='hint'>只新增内容；同名内容如何处理由 115 决定。</span>", { ok: "提交" });
        if (yes && L.target === t) return t;
        if (yes) toast("目标目录已变化，请重新提交", "warn");
        return null;
    }

    // ------------------------------------------------ 识别与提交
    async function parse() {
        try {
            const { items } = await post("parse", { text: $("#lkInput").value });
            L.links = items.filter((x) => x.kind === "offline");
            L.shares = items.filter((x) => x.kind === "share").map((x) => ({ code: x.share_code, rc: x.receive_code, crumbs: [], items: [], picked: new Map() }));
            L.invalid = items.filter((x) => x.kind === "invalid");
            render();
        } catch (e) {
            toast(e.message, "err");
        }
    }

    async function addOffline(list, resubmit) {
        const t = list.length && (await confirmSubmit("添加离线下载", list.length));
        if (!t) return;
        const results = await submit("offline/add", { cid: t.cid, path: t.path, urls: list.map((x) => x.url), resubmit: !!resubmit });
        if (!results) return;
        results.forEach((res) => { list[res.url_index].result = res; });
        render();
        loadTasks();
    }

    async function loadShare(s, cid, more) {
        const seq = (s.seq = (s.seq || 0) + 1);
        try {
            const r = await post("share/list", { share_code: s.code, receive_code: s.rc, cid, offset: more ? s.next : 0 });
            if (seq !== s.seq) return;
            if (!more) {
                const at = s.crumbs.findIndex((n) => n.cid === cid);
                if (cid === "0") s.crumbs = [];
                else if (at >= 0) s.crumbs = s.crumbs.slice(0, at + 1);
                else s.crumbs.push({ cid, name: (s.items.find((x) => x.id === cid) || {}).name || cid });
            }
            s.items = [...(more ? s.items : []), ...r.items];
            Object.assign(s, { loaded: true, title: r.title, own: r.own, next: r.next_offset, more: r.has_more, count: r.count, error: "" });
        } catch (e) {
            if (seq !== s.seq) return;
            s.error = e.message;
        }
        render();
    }

    // 已勾选目录里的子项不再单独提交
    const chosen = (s) => [...s.picked].filter(([, anc]) => !anc.some((a) => s.picked.has(a))).map(([id]) => id);

    async function receive(s, resubmit) {
        const ids = chosen(s);
        if (!ids.length) return toast("请勾选要转存的内容", "warn");
        const t = await confirmSubmit("转存分享内容", ids.length);
        if (!t) return;
        const results = await submit("share/receive", { cid: t.cid, path: t.path, share_code: s.code, receive_code: s.rc, ids, resubmit: !!resubmit });
        if (results) { s.result = results[0]; render(); }
    }

    function render() {
        const linkRows = L.links.map((x, i) => {
            const res = x.result;
            const again = res && (res.status === "failed" ? "重试" : res.status === "unknown" || res.repeat ? "已核对，重新提交" : "");
            return `<tr><td class="mono lk-wrap">${esc(x.text)}</td><td>${res ? badge(RESULT[res.status]) + " " + esc(res.message) : badge(["待提交", "b-gray"])}</td>
                <td>${again ? btn(`data-lkagain="${i}"`, again) : ""}</td></tr>`;
        }).join("");
        const offline = L.links.length ? `<div class="table-wrap"><table class="tbl"><tbody>${linkRows}</tbody></table></div>
            ${btn('data-lkadd="1"', `离线下载 ${L.links.length} 条`)}` : "";

        const shares = L.shares.map((s, i) => {
            const rows = s.items.map((it, j) => {
                const covered = s.crumbs.some((n) => s.picked.has(n.cid));
                return `<div class="drv-mv-row"><input type="checkbox" data-lkpick="${i}:${j}" ${covered || s.picked.has(it.id) ? "checked" : ""} ${covered ? "disabled" : ""}>
                    <span class="lk-wrap" ${it.is_dir ? `data-lkopen="${i}:${j}"` : ""}>${ic(it.is_dir ? "folder" : "file")} ${esc(it.name)}</span>
                    <span class="hint">${it.is_dir ? "" : esc(fmtBytes(it.size))}</span></div>`;
            }).join("");
            return `<div class="lk-share"><div class="input-group">
                <span class="mono lk-wrap">分享 ${esc(s.code)} ${esc(s.title || "")}</span>
                <input class="input lk-code" data-lkrc="${i}" value="${esc(s.rc)}" maxlength="4" placeholder="提取码">
                ${btn(`data-lksee="${i}"`, "查看内容")}</div>
                ${s.error ? `<p class="badge b-red lk-wrap">${esc(s.error)}</p>` : ""}
                ${s.own ? '<p class="badge b-amber">这是你自己账号的分享，文件已在网盘里，无需转存</p>' : ""}
                ${s.loaded ? `<nav class="drv-crumb drv-mv-crumb">${crumbs(s.crumbs, `lkshare="${i}" data-lkcid`)}</nav>
                    <div class="drv-mv-list">${rows || '<div class="empty">此目录为空</div>'}</div>
                    ${s.more ? btn(`data-lkmore="${i}"`, `加载更多（已显示 ${s.items.length} / ${s.count}）`) : ""}
                    ${btn(`data-lkrecv="${i}"`, `转存所选 ${chosen(s).length} 项`, s.own)}` : ""}
                ${s.result ? `<p>${badge(RESULT[s.result.status])} ${esc(s.result.message)}
                    ${s.result.status === "unknown" || s.result.repeat ? btn(`data-lkredo="${i}"`, "已核对，重新提交") : ""}</p>` : ""}</div>`;
        }).join("");

        const invalid = L.invalid.map((x) => `<div class="hint lk-wrap">第 ${x.line} 行未识别：${esc(x.reason)}</div>`).join("");
        $("#lkResult").innerHTML = offline + shares + invalid;
    }

    // ------------------------------------------------ 任务列表
    const stop = () => { clearInterval(L.timer); L.timer = 0; };

    async function loadTasks() {
        try {
            const r = await post("offline/list", { page: L.page });
            L.tasks = r.tasks;
            $("#lkQuota").textContent = r.quota == null ? "" : `剩余配额 ${r.quota}${r.quota_total == null ? "" : " / " + r.quota_total}`;
            $("#lkPage").innerHTML = `${btn('data-lkpage="-1"', "上一页", L.page <= 1)} 第 ${L.page} / ${esc(r.page_count)} 页 ${btn('data-lkpage="1"', "下一页", L.page >= r.page_count)}`;
            $("#lkTasks").innerHTML = r.tasks.map((t, i) => `<tr><td class="lk-wrap">${esc(t.name)}</td><td class="num">${esc(Math.floor(t.percent))}%</td>
                <td>${badge(TASK[t.status] || ["未知", "b-gray"])}</td><td class="lk-wrap">${t.status === -1 ? esc(t.reason || "115 未返回原因") : ""}</td>
                <td>${btn(`data-lkdel="${i}"`, "移除记录")}</td></tr>`).join("") || `<tr><td class="empty">暂无任务</td></tr>`;
        } catch (e) {
            stop(); // 出错（含风控）后停止自动刷新，手动刷新恢复
            $("#lkQuota").textContent = `读取任务失败：${e.message}（已停止自动刷新）`;
            return false;
        }
        return true;
    }

    async function refresh() {
        stop();
        if ((await loadTasks()) && $("#page-links").classList.contains("active")) {
            stop();
            L.timer = setInterval(() => { if (!document.hidden) loadTasks(); }, REFRESH_MS);
        }
    }

    async function removeTask(t) {
        if (!(await confirmDlg("移除任务记录", `移除「${esc(t.name)}」的任务记录？已下载的文件不会删除。`, { ok: "移除" }))) return;
        try {
            const r = await post("offline/delete", { info_hash: t.info_hash });
            toast(r.message, r.status === "removed" ? "ok" : "err");
        } catch (e) {
            toast(e.message, "err");
        }
        loadTasks();
    }

    $("#page-links").addEventListener("click", async (ev) => {
        const el = ev.target.closest("button, [data-lkdir], [data-lkopen], [data-lkpick]");
        if (!el) return;
        const d = el.dataset;
        const share = (v) => L.shares[Number(String(v).split(":")[0])];
        const item = (v) => share(v).items[Number(v.split(":")[1])];
        if (el.id === "lkParse") parse();
        else if (el.id === "lkRefresh") refresh();
        else if (d.lkdir) browse(d.lkdir);
        else if (el.id === "lkDirMore") browse(L.dir.cid, true);
        else if (el.id === "lkDirPick") {
            try { setTarget(await post("target", { cid: L.dir.cid })); } catch (e) { toast(e.message, "err"); }
        } else if (d.lkadd) addOffline(L.links);
        else if (d.lkagain) { const it = L.links[d.lkagain]; addOffline([it], it.result.status !== "failed"); }
        else if (d.lksee) loadShare(share(d.lksee), "0");
        else if (d.lkshare) loadShare(share(d.lkshare), d.lkcid);
        else if (d.lkopen) loadShare(share(d.lkopen), item(d.lkopen).id);
        else if (d.lkmore) { const s = share(d.lkmore); loadShare(s, s.crumbs.length ? s.crumbs[s.crumbs.length - 1].cid : "0", true); }
        else if (d.lkpick) {
            const s = share(d.lkpick), id = item(d.lkpick).id;
            if (el.checked) s.picked.set(id, s.crumbs.map((n) => n.cid)); else s.picked.delete(id);
            render();
        } else if (d.lkrecv) receive(share(d.lkrecv));
        else if (d.lkredo) receive(share(d.lkredo), true);
        else if (d.lkpage) { L.page += Number(d.lkpage); refresh(); }
        else if (d.lkdel) removeTask(L.tasks[d.lkdel]);
    });
    $("#page-links").addEventListener("input", (ev) => {
        const i = ev.target.dataset.lkrc;
        if (i !== undefined) L.shares[i].rc = ev.target.value.trim();
    });

    function load() {
        if (!L.dir.items.length) browse("0");
        const last = localStorage.getItem(LAST);
        if (last && !L.target) post("target", { cid: last }).then((t) => { if (!L.target) setTarget(t); }).catch((e) => toast(e.message, "err"));
        return refresh();
    }

    window.HubLinks = { load, onLeave: stop };
    // 刷新页面时初始 hash 已指向本页：app.js 先于本脚本执行，这里补一次加载
    if (location.hash === "#links") load();
})();
