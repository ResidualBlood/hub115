/* hub115 单作品错刮修正与重新整理（支持 TMDB/IMDb 链接/ID/关键词搜索 + 一键纠偏归位与拆包） */
(function () {
    "use strict";
    const H = window.Hub;
    if (!H) return;
    const { $, $$, esc, ic, api, toast, fmtBytes, fmtNum } = H;

    const TV_CATS = ["ENG", "CHN", "HKG", "TWN", "JPN", "KOR", "ANI", "DOC", "SHOW", "OTS"];

    const R = {
        fid: "",
        info: null,
        candidates: [],
        selectedIdx: -1,
        targetKind: "movie",       // movie | concert | tv
        targetSeriesCat: "ENG",
        relocateMode: "batch",     // batch | inplace
        searchSeq: 0,
        busy: false,
    };

    function close() {
        const m = $("#reidModal");
        if (m) m.classList.remove("show");
    }

    function curCand() {
        return (R.selectedIdx >= 0 && R.selectedIdx < R.candidates.length) ? R.candidates[R.selectedIdx] : null;
    }

    function computeDestPath(cand) {
        if (!cand || !R.info) return "";
        const it = R.info.item || {};
        const br = R.info.batch_root;
        const ln = R.info.layout_names || { movie: "电影", concert: "演唱会", series: "剧集" };
        const useBatch = R.relocateMode === "batch" && br && br.cid;
        const folder = cand.folder_name || `${cand.title_best}${cand.year ? ` (${cand.year})` : ""} {tmdb-${cand.tmdb_id}}`;
        if (useBatch) {
            const rootP = String(br.path || "").replace(/\/+$/, "");
            if (R.targetKind === "movie") return `${rootP}/${ln.movie}/${folder}`;
            if (R.targetKind === "concert") return `${rootP}/${ln.concert}/${folder}`;
            return `${rootP}/${ln.series}/${R.targetSeriesCat || "OTS"}/${folder}`;
        }
        const parentP = String(it.parent_path || "").replace(/\/+$/, "");
        return `${parentP}/${folder}`;
    }

    function renderTargetSummary() {
        const box = $("#reidSrcBox");
        if (!box) return;
        const info = R.info;
        if (!info) {
            box.innerHTML = `<div class="hint">正在读取目录信息…</div>`;
            return;
        }
        const it = info.item || {};
        const sm = info.summary || {};
        const tags = [];
        tags.push(`<span class="badge b-blue">${it.is_dir ? "文件夹" : "单视频"}</span>`);
        if (info.scope && info.scope.controlled) {
            tags.push(`<span class="badge b-green">Emby 受控 · ${esc(info.scope.label || info.scope.mapping || "")}</span>`);
        } else if (info.batch_root) {
            tags.push(`<span class="badge b-blue">批次目录 · ${esc(info.batch_root.name)}</span>`);
        }
        if (sm.has_season_nested) {
            tags.push(`<span class="badge b-amber">含 S01/画质嵌套</span>`);
        }
        if (sm.bad_ep_prefix_count > 0) {
            tags.push(`<span class="badge b-amber">检测到 ${sm.bad_ep_prefix_count} 个 SxxExx 前缀</span>`);
        }

        const vids = sm.sample_videos || [];
        const vidHtml = vids.length
            ? `<div class="reid-vids">${vids.slice(0, 4).map((v) =>
                `<div class="reid-vid-row"><span class="mono" title="${esc(v.rel_path)}">${esc(v.rel_path)}</span><span class="hint mono">${esc(fmtBytes(v.size || 0))}</span></div>`
            ).join("")}${sm.video_count > 4 ? `<div class="hint" style="font-size:11px">… 等共 ${sm.video_count} 个视频，${sm.subtitle_count || 0} 个字幕${sm.extra_count ? `，${sm.extra_count} 个花絮` : ""}</div>` : ""}</div>`
            : `<div class="hint" style="margin-top:4px">未检测到视频文件</div>`;

        box.innerHTML = `
            <div class="reid-src-top">
                ${tags.join("")}
                <span class="reid-src-path mono" title="${esc(it.full_path || "")}">${esc(it.full_path || it.name || "")}</span>
            </div>
            ${vidHtml}
        `;
    }

    function renderCandidates() {
        const box = $("#reidCandList");
        if (!box) return;
        if (!R.candidates.length) {
            box.innerHTML = `<div class="empty" style="padding:26px 12px">未找到匹配作品，可尝试粘贴 TMDB / IMDb 链接或修改片名、清空年份后重搜</div>`;
            renderConfirmPanel();
            return;
        }
        box.innerHTML = R.candidates.map((c, idx) => {
            const on = idx === R.selectedIdx;
            const kindLbl = c.media_type === "tv"
                ? `剧集 · ${c.series_cat || "OTS"}`
                : (c.media_type === "concert" ? "演唱会" : "电影");
            const kindCls = c.media_type === "tv" ? "b-violet" : (c.media_type === "concert" ? "b-cyan" : "b-blue");
            const subTitle = [c.title_en, c.title_original].filter((x, i, a) => x && x !== c.title_best && a.indexOf(x) === i).join(" / ");
            const poster = c.poster_url
                ? `<img class="reid-poster" src="${esc(c.poster_url)}" alt="" loading="lazy">`
                : `<div class="reid-poster ph">${ic("film")}</div>`;
            const srcTag = c.source === "offline" ? "离线库" : "TMDB";
            return `<div class="reid-cand${on ? " on" : ""}" data-reididx="${idx}">
                ${poster}
                <div class="reid-cand-body">
                    <div class="reid-cand-h">
                        <span class="badge ${kindCls}">${esc(kindLbl)}</span>
                        <span class="reid-cand-t">${esc(c.title_best)}</span>
                        ${c.year ? `<span class="reid-cand-yr mono">${c.year}</span>` : ""}
                        <span class="td-layer mono" style="margin-left:auto">${srcTag}</span>
                    </div>
                    ${subTitle ? `<div class="reid-cand-sub">${esc(subTitle)}</div>` : ""}
                    <div class="reid-cand-meta">
                        <a class="reid-ext mono" href="${esc(c.tmdb_url)}" target="_blank" rel="noopener" data-reidlink>tmdb-${c.tmdb_id}</a>
                        ${c.imdb_id ? `<a class="reid-ext mono" href="${esc(c.imdb_url)}" target="_blank" rel="noopener" data-reidlink>${esc(c.imdb_id)}</a>` : ""}
                        ${c.rating > 0 ? `<span class="mono">★ ${c.rating}</span>` : ""}
                        ${c.votes > 0 ? `<span class="hint mono">${fmtNum(c.votes)} 票</span>` : ""}
                        ${(c.genres && c.genres.length) ? `<span class="hint">${esc(c.genres.slice(0, 3).join(" / "))}</span>` : ""}
                    </div>
                    ${c.overview ? `<div class="reid-cand-ov">${esc(c.overview)}</div>` : ""}
                </div>
            </div>`;
        }).join("");
        renderConfirmPanel();
    }

    function renderConfirmPanel() {
        const panel = $("#reidConfirmBox");
        const applyBtn = $("#reidApplyBtn");
        const cand = curCand();
        if (!panel) return;
        if (!cand) {
            panel.style.display = "none";
            if (applyBtn) applyBtn.disabled = true;
            return;
        }
        panel.style.display = "";
        if (applyBtn) applyBtn.disabled = R.busy;

        // 类型按钮与剧集分类下拉
        $$("#reidKindSeg button").forEach((b) => b.classList.toggle("on", b.dataset.rk === R.targetKind));
        const catWrap = $("#reidTvCatWrap");
        const catSel = $("#reidTvCatSel");
        if (catWrap) catWrap.style.display = R.targetKind === "tv" ? "inline-flex" : "none";
        if (catSel) catSel.value = R.targetSeriesCat || "OTS";

        // 归位选项（有批次根时显示“归位到批次分类 / 原地修正”，无批次根或 Emby 受控时仅原地修正）
        const relWrap = $("#reidRelocateWrap");
        const br = R.info && R.info.batch_root;
        if (relWrap) {
            if (br && br.cid) {
                relWrap.style.display = "";
                const batchLbl = $("#reidBatchOptLbl");
                if (batchLbl) batchLbl.textContent = `归位到批次目录（${br.name} 下对应分类，并清理空原目录）`;
                $$('input[name="reidReloc"]').forEach((r) => { r.checked = r.value === R.relocateMode; });
            } else {
                relWrap.style.display = "none";
            }
        }

        // 剥离误加 S01E00 前缀选项（仅在目标为电影/演唱会且检测到前缀时显示）
        const stripWrap = $("#reidStripEpWrap");
        const hasBadPfx = !!(R.info && R.info.summary && R.info.summary.bad_ep_prefix_count > 0);
        if (stripWrap) {
            stripWrap.style.display = (R.targetKind !== "tv" && hasBadPfx) ? "" : "none";
        }

        // 离线库沉淀选项
        const sinkWrap = $("#reidSinkWrap");
        if (sinkWrap) {
            sinkWrap.style.display = (R.info && R.info.metadb_writable) ? "" : "none";
        }

        // 最终目标路径实时预览
        const dstEl = $("#reidDstPreview");
        if (dstEl) {
            const dstP = computeDestPath(cand);
            const notes = [];
            const sm = (R.info && R.info.summary) || {};
            if (R.targetKind !== "tv" && sm.has_season_nested) notes.push("自动拆平 S01/画质子目录");
            if (R.targetKind !== "tv" && hasBadPfx && $("#reidStripEpChk") && $("#reidStripEpChk").checked) notes.push("剥离误加 SxxExx 前缀");
            if (R.targetKind === "tv") notes.push("按季/画质归入 Sxx/1080p 等子目录");
            if (R.info && R.info.scope && R.info.scope.controlled) notes.push("同步联动 Emby STRM 刷新");
            dstEl.innerHTML = `<div class="mono reid-dst-p">${esc(dstP)}</div>` +
                (notes.length ? `<div class="hint" style="margin-top:3px;font-size:11.5px">将执行：${esc(notes.join(" · "))}</div>` : "");
        }
    }

    function selectCandidate(idx) {
        if (idx < 0 || idx >= R.candidates.length) return;
        R.selectedIdx = idx;
        const c = R.candidates[idx];
        R.targetKind = c.media_type || "movie";
        R.targetSeriesCat = c.series_cat || "ENG";
        $$("#reidCandList .reid-cand").forEach((el) => el.classList.toggle("on", Number(el.dataset.reididx) === idx));
        renderConfirmPanel();
    }

    async function doSearch() {
        const q = ($("#reidQueryInp") ? $("#reidQueryInp").value : "").trim();
        if (!q) { toast("请输入片名、TMDB 链接/ID 或 IMDb 链接/ID", "info"); return; }
        const yr = ($("#reidYearInp") ? $("#reidYearInp").value : "").trim();
        const mtype = ($("#reidTypeSeg .on") && $("#reidTypeSeg .on").dataset.rt) || "auto";
        const seq = ++R.searchSeq;
        const box = $("#reidCandList");
        if (box) box.innerHTML = `<div class="empty" style="padding:26px 12px">正在检索离线库与 TMDB…</div>`;
        R.candidates = [];
        R.selectedIdx = -1;
        renderConfirmPanel();
        try {
            const res = await api("/api/tidy/reidentify/search", {
                body: { query: q, year: yr, media_type: mtype },
            });
            if (seq !== R.searchSeq) return;
            R.candidates = res.items || [];
            if (R.candidates.length === 1 || res.mode === "tmdb_url" || res.mode === "imdb_id") {
                R.selectedIdx = R.candidates.length > 0 ? 0 : -1;
                if (R.selectedIdx === 0) {
                    R.targetKind = R.candidates[0].media_type || "movie";
                    R.targetSeriesCat = R.candidates[0].series_cat || "ENG";
                }
            }
            renderCandidates();
            if (!R.candidates.length && res.tmdb_auth_failed) {
                toast("TMDB 鉴权失败，请检查整理设置中的 TMDB API Key", "err");
            }
        } catch (e) {
            if (seq !== R.searchSeq) return;
            if (box) box.innerHTML = `<div class="td-alert err">搜索失败：${esc(e.message)}</div>`;
        }
    }

    async function submitApply() {
        const cand = curCand();
        if (!cand || !R.fid || R.busy) return;
        R.busy = true;
        const btn = $("#reidApplyBtn");
        if (btn) { btn.disabled = true; btn.textContent = "正在修正整理…"; }
        try {
            const stripEp = !!($("#reidStripEpChk") && $("#reidStripEpChk").checked);
            const sink = !!($("#reidSinkChk") && $("#reidSinkChk").checked && R.info && R.info.metadb_writable);
            const res = await api("/api/tidy/reidentify/apply", {
                body: {
                    fid: R.fid,
                    target: {
                        tmdb_id: cand.tmdb_id,
                        media_type: R.targetKind,
                        series_cat: R.targetKind === "tv" ? R.targetSeriesCat : "",
                        title_best: cand.title_best,
                        year: cand.year,
                    },
                    relocate_mode: (R.info && R.info.batch_root) ? R.relocateMode : "inplace",
                    strip_ep_prefix: stripEp,
                    sink_metadb: sink,
                },
            });
            close();
            const parts = [];
            if (res.moved) parts.push(`移动 ${res.moved} 项`);
            if (res.renamed) parts.push(`改名 ${res.renamed} 项`);
            if (res.cleaned_dirs) parts.push(`清目录 ${res.cleaned_dirs}`);
            if (res.sink && res.sink.sha1) parts.push(`沉淀指纹 ${res.sink.sha1}`);
            toast(`已修正为「${res.folder_name}」` + (parts.length ? `（${parts.join(" · ")}）` : ""), "ok");
            if (res.skipped_conflicts > 0) {
                toast(`目标目录已有 ${res.skipped_conflicts} 个同名文件已跳过防覆盖`, "info");
            }
            if (window.HubDrive && typeof window.HubDrive.invalidate === "function") {
                window.HubDrive.invalidate(res.touched_cids && res.touched_cids.length ? res.touched_cids : "*");
            }
        } catch (e) {
            toast("修正失败：" + e.message, "err");
        } finally {
            R.busy = false;
            if (btn) { btn.disabled = !curCand(); btn.innerHTML = `${ic("check")}确认修正并整理`; }
        }
    }

    async function open(target) {
        target = target || {};
        const fid = String(target.fid || target.id || "").trim();
        if (!fid) return;
        R.fid = fid;
        R.info = null;
        R.candidates = [];
        R.selectedIdx = -1;
        R.relocateMode = "batch";
        R.searchSeq++;
        R.busy = false;

        if ($("#reidQueryInp")) $("#reidQueryInp").value = "";
        if ($("#reidYearInp")) $("#reidYearInp").value = "";
        if ($("#reidStripEpChk")) $("#reidStripEpChk").checked = true;
        if ($("#reidSinkChk")) $("#reidSinkChk").checked = true;
        if ($("#reidCandList")) $("#reidCandList").innerHTML = `<div class="empty" style="padding:26px 12px">正在解析内部文件名并搜索候选…</div>`;
        renderTargetSummary();
        renderConfirmPanel();
        $("#reidModal").classList.add("show");

        try {
            const info = await api(`/api/tidy/reidentify/inspect?fid=${encodeURIComponent(fid)}`);
            if (R.fid !== fid) return;
            R.info = info;
            R.relocateMode = (info.batch_root && info.batch_root.cid) ? "batch" : "inplace";
            renderTargetSummary();
            if ($("#reidQueryInp")) $("#reidQueryInp").value = info.suggested_query || "";
            if ($("#reidYearInp")) $("#reidYearInp").value = info.suggested_year ? String(info.suggested_year) : "";
            const st = info.suggested_type || "auto";
            $$("#reidTypeSeg button").forEach((b) => b.classList.toggle("on", b.dataset.rt === st));
            if (info.suggested_query) {
                await doSearch();
            } else if ($("#reidCandList")) {
                $("#reidCandList").innerHTML = `<div class="empty" style="padding:26px 12px">请输入片名，或直接粘贴 TMDB / IMDb 链接搜索</div>`;
            }
            setTimeout(() => { const inp = $("#reidQueryInp"); if (inp) { inp.focus(); inp.select(); } }, 40);
        } catch (e) {
            if ($("#reidSrcBox")) $("#reidSrcBox").innerHTML = `<div class="td-alert err">读取目标失败：${esc(e.message)}</div>`;
            if ($("#reidCandList")) $("#reidCandList").innerHTML = "";
        }
    }

    function bind() {
        const catSel = $("#reidTvCatSel");
        if (catSel && !catSel.options.length) {
            catSel.innerHTML = TV_CATS.map((c) => `<option value="${c}">${c}</option>`).join("");
        }
        $("#reidSearchBtn")?.addEventListener("click", doSearch);
        $("#reidQueryInp")?.addEventListener("keydown", (ev) => {
            if (ev.key === "Enter") { ev.preventDefault(); doSearch(); }
        });
        $("#reidYearInp")?.addEventListener("keydown", (ev) => {
            if (ev.key === "Enter") { ev.preventDefault(); doSearch(); }
        });
        // 粘贴 TMDB/IMDb 链接或 ID 时自动触发精确检索
        $("#reidQueryInp")?.addEventListener("paste", () => {
            setTimeout(() => {
                const v = ($("#reidQueryInp").value || "").trim();
                if (/themoviedb\.org\/|imdb\.com\/title\/tt\d+|^tt\d{6,10}$|^tmdb[\s:\-_#]*\d+$/i.test(v)) {
                    if ($("#reidYearInp")) $("#reidYearInp").value = "";
                    doSearch();
                }
            }, 30);
        });
        $("#reidTypeSeg")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-rt]");
            if (!b) return;
            $$("#reidTypeSeg button").forEach((x) => x.classList.toggle("on", x === b));
            if (($("#reidQueryInp") && $("#reidQueryInp").value.trim())) doSearch();
        });
        $("#reidCandList")?.addEventListener("click", (ev) => {
            if (ev.target.closest("[data-reidlink]")) return;
            const card = ev.target.closest(".reid-cand[data-reididx]");
            if (card) selectCandidate(Number(card.dataset.reididx));
        });
        $("#reidKindSeg")?.addEventListener("click", (ev) => {
            const b = ev.target.closest("button[data-rk]");
            if (!b) return;
            R.targetKind = b.dataset.rk;
            renderConfirmPanel();
        });
        $("#reidTvCatSel")?.addEventListener("change", () => {
            R.targetSeriesCat = $("#reidTvCatSel").value || "OTS";
            renderConfirmPanel();
        });
        $$('input[name="reidReloc"]').forEach((r) => {
            r.addEventListener("change", () => {
                if (r.checked) { R.relocateMode = r.value; renderConfirmPanel(); }
            });
        });
        $("#reidStripEpChk")?.addEventListener("change", renderConfirmPanel);
        $("#reidApplyBtn")?.addEventListener("click", submitApply);
    }

    bind();
    window.HubReidentify = { open, close };
})();
