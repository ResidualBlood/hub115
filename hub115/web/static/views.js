/* hub115 云盘多视图共享引擎（列表 / 网格 / Finder 分栏视图 + 四大特殊视图网格渲染） */
(function () {
    "use strict";
    const H = window.Hub;
    if (!H) return;
    const { $, $$, esc, ic, fmtBytes, fmtNum, fmtShortTs } = H;

    const VID_EXTS = new Set([".mkv", ".mp4", ".avi", ".mov", ".wmv", ".flv", ".webm", ".ts", ".m2ts", ".iso", ".rmvb", ".m4v", ".mpg", ".mpeg"]);
    const SUB_EXTS = new Set([".srt", ".ass", ".ssa", ".vtt", ".sub", ".sup", ".idx"]);
    const IMG_EXTS = new Set([".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".svg", ".heic"]);
    const THUMB_EXTS = new Set([".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"]);
    const ARC_EXTS = new Set([".zip", ".rar", ".7z", ".tar", ".gz", ".xz", ".tgz"]);
    const AUD_EXTS = new Set([".flac", ".mp3", ".aac", ".wav", ".m4a", ".ogg", ".opus", ".ape", ".dsf", ".dff"]);
    const DOC_EXTS = new Set([".nfo", ".txt", ".pdf", ".md", ".doc", ".docx", ".xls", ".xlsx", ".json", ".xml"]);

    const MOUNT_THUMB_MAX_LOCAL = 12 * 1024 * 1024;
    const MOUNT_THUMB_MAX_REMOTE = 6 * 1024 * 1024;
    const THUMB_CONCURRENCY = 3;
    const THUMB_NODE_CACHE_MAX = 300;
    const THUMB_FAIL_TTL_MS = 5 * 60 * 1000;
    const THUMB_LOAD_TIMEOUT_MS = 20000;

    let _thumbGen = 0;
    let _thumbEpoch = 0;
    let _thumbActive = 0;
    const _thumbQueue = [];
    const _thumbNodeCache = new Map(); // url -> { img, isPoster }
    const _thumbFailCache = new Map(); // url -> expireMs
    const _thumbObservers = new WeakMap(); // bodyEl -> IntersectionObserver
    const _thumbActiveTasks = new Set(); // { stage, cancel }
    const _gridVStates = new WeakMap(); // bodyEl -> virtual grid state

    const GRID_SIZES = ["sm", "md", "lg"];
    const SIZE_LABELS = { sm: "小图标", md: "中图标", lg: "大图标" };
    const SP_SIZE_KEY = "hub115_spview_size";

    function normMode(m, allowColumns) {
        if (m === "grid") return "grid";
        if (m === "columns" && allowColumns !== false) return "columns";
        return "list";
    }

    function normSize(s) {
        return GRID_SIZES.includes(s) ? s : "md";
    }

    function extOfName(name, extHint) {
        if (extHint) {
            const s = String(extHint).toLowerCase();
            return s.startsWith(".") ? s : ("." + s);
        }
        const nm = String(name || "");
        const idx = nm.lastIndexOf(".");
        return idx > 0 ? nm.slice(idx).toLowerCase() : "";
    }

    // 115 官方风格日期：当年显示 MM-DD，往年显示 YYYY-MM-DD
    function fmtGridDate(ts) {
        ts = Number(ts || 0);
        if (!ts) return "—";
        const d = new Date(ts * 1000);
        if (isNaN(d.getTime())) return "—";
        const p = (n) => String(n).padStart(2, "0");
        const nowY = new Date().getFullYear();
        return d.getFullYear() === nowY
            ? `${p(d.getMonth() + 1)}-${p(d.getDate())}`
            : `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
    }

    function fmtDuration(sec) {
        sec = Math.max(0, Math.round(Number(sec || 0)));
        if (!sec) return "";
        const h = Math.floor(sec / 3600);
        const m = Math.floor((sec % 3600) / 60);
        const s = sec % 60;
        const p = (n) => String(n).padStart(2, "0");
        return h > 0 ? `${h}:${p(m)}:${p(s)}` : `${m}:${p(s)}`;
    }

    // ============================================================ 115 官方质感大号矢量图标
    const SYS_FOLDER_GLYPHS = {
        "手机相册": `<rect x="24" y="29" width="16" height="12" rx="2" fill="none" stroke="rgba(120,76,8,0.52)" stroke-width="2"/><circle cx="29" cy="33.5" r="1.4" fill="rgba(120,76,8,0.58)"/><path d="M25.5 39.5l4-4 3 3 2-2 4 3" fill="none" stroke="rgba(120,76,8,0.52)" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>`,
        "云下载": `<path d="M26 39h12.5a3.5 3.5 0 0 0 .4-7 5.2 5.2 0 0 0-10-1.2A3.6 3.6 0 0 0 26 39Z" fill="none" stroke="rgba(120,76,8,0.55)" stroke-width="2" stroke-linejoin="round"/><path d="M32 32.5v5.5m0 0-2-2m2 2 2-2" fill="none" stroke="rgba(120,76,8,0.58)" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>`,
        "最近接收": `<path d="M24.5 35.5h4.2l1.6 2.2h3.4l1.6-2.2h4.2" fill="none" stroke="rgba(120,76,8,0.55)" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/><path d="M26.5 29.5h11l2 6v4.5a1.5 1.5 0 0 1-1.5 1.5h-12a1.5 1.5 0 0 1-1.5-1.5v-4.5l2-6Z" fill="none" stroke="rgba(120,76,8,0.55)" stroke-width="2" stroke-linejoin="round"/>`,
    };

    function folderSvg(sysName, multi) {
        const glyph = multi
            ? `<rect x="23" y="29" width="12" height="9" rx="1.6" fill="none" stroke="rgba(120,76,8,0.5)" stroke-width="1.8"/><rect x="29" y="33" width="12" height="9" rx="1.6" fill="rgba(255,232,140,0.45)" stroke="rgba(120,76,8,0.56)" stroke-width="1.8"/>`
            : (sysName && SYS_FOLDER_GLYPHS[sysName] ? SYS_FOLDER_GLYPHS[sysName] : "");
        return `<svg class="vg-svg-dir" viewBox="0 0 64 56" aria-hidden="true">
            <path d="M6 12a5 5 0 0 1 5-5h12.6a4.5 4.5 0 0 1 3.4 1.6L30.4 12H53a5 5 0 0 1 5 5v3H6v-8Z" fill="#e5a922"/>
            <rect x="4" y="15" width="56" height="36" rx="5.5" fill="#fbca44"/>
            <path d="M4 20.5A5.5 5.5 0 0 1 9.5 15h45a5.5 5.5 0 0 1 5.5 5.5v2.5H4v-2.5Z" fill="#fde073" opacity=".55"/>
            ${glyph}
        </svg>`;
    }

    function fileSvg(ext, kindOverride) {
        const e = extOfName("", ext);
        let cls = "oth";
        let badge = e ? e.slice(1, 5).toUpperCase() : "FILE";
        let mark = `<line x1="18" y1="26" x2="36" y2="26" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" opacity=".5"/><line x1="18" y1="32" x2="31" y2="32" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" opacity=".35"/>`;
        if (kindOverride === "vid" || VID_EXTS.has(e)) {
            cls = "vid";
            mark = `<polygon points="23,22 36,29.5 23,37" fill="currentColor" opacity=".88"/>`;
        } else if (kindOverride === "sub" || SUB_EXTS.has(e)) {
            cls = "sub";
            mark = `<rect x="16" y="23" width="22" height="14" rx="2.5" fill="none" stroke="currentColor" stroke-width="2.2" opacity=".8"/><line x1="20" y1="32.5" x2="29" y2="32.5" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/><line x1="31.5" y1="32.5" x2="34" y2="32.5" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/>`;
        } else if (kindOverride === "img" || IMG_EXTS.has(e)) {
            cls = "img";
            mark = `<circle cx="22.5" cy="25.5" r="2.6" fill="currentColor" opacity=".85"/><path d="M16 36l6.5-6.5 4.8 4.8 3.2-3.2L38 36" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" opacity=".85"/>`;
        } else if (kindOverride === "arc" || ARC_EXTS.has(e)) {
            cls = "arc";
            mark = `<rect x="24" y="19" width="6" height="16" rx="1.5" fill="none" stroke="currentColor" stroke-width="2" opacity=".8"/><line x1="25" y1="23" x2="29" y2="23" stroke="currentColor" stroke-width="2"/><line x1="25" y1="27" x2="29" y2="27" stroke="currentColor" stroke-width="2"/><line x1="25" y1="31" x2="29" y2="31" stroke="currentColor" stroke-width="2"/>`;
        } else if (kindOverride === "aud" || AUD_EXTS.has(e)) {
            cls = "aud";
            mark = `<path d="M23 35V23.5l12-2.2V32.5" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/><circle cx="20.5" cy="35" r="2.8" fill="currentColor"/><circle cx="32.5" cy="32.8" r="2.8" fill="currentColor"/>`;
        } else if (kindOverride === "doc" || DOC_EXTS.has(e)) {
            cls = "doc";
        }
        return `<div class="vg-file-ic ${cls}">
            <svg class="vg-svg-file" viewBox="0 0 54 62" aria-hidden="true">
                <path d="M9 5h24l12 12v38a4 4 0 0 1-4 4H9a4 4 0 0 1-4-4V9a4 4 0 0 1 4-4Z" class="vg-file-body"/>
                <path d="M33 5v10a2 2 0 0 0 2 2h10L33 5Z" class="vg-file-fold"/>
                ${mark}
            </svg>
            <span class="vg-file-ext">${esc(badge)}</span>
        </div>`;
    }

    function bigIconHtml(it, opts) {
        opts = opts || {};
        if (opts.thumbUrl) {
            const fallback = it.is_dir
                ? folderSvg(opts.sysName, !!opts.multiDir)
                : fileSvg(extOfName(it.name, it.ext));
            return `<div class="vg-thumb-box">
                <img class="vg-thumb-img" src="${esc(opts.thumbUrl)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.style.display='none';this.nextElementSibling.style.display='flex'">
                <div class="vg-thumb-fb" style="display:none">${fallback}</div>
            </div>`;
        }
        const thAttr = opts.lazyThumb
            ? ` data-th="${esc(opts.lazyThumb)}" data-th-dir="${it.is_dir ? "1" : "0"}"`
            : "";
        if (it.is_dir || opts.multiDir) {
            return `<div class="vg-ic-stage"${thAttr}>${folderSvg(opts.sysName, !!opts.multiDir)}</div>`;
        }
        const dur = fmtDuration(it.play_long);
        return `<div class="vg-ic-stage"${thAttr}>${fileSvg(extOfName(it.name, it.ext))}${dur ? `<span class="vg-dur">${esc(dur)}</span>` : ""}</div>`;
    }

    // ============================================================ 网格海报与统一缩略图懒加载
    function thumbUrlOf(src, it) {
        if (!src || !it || !it.id) return "";
        const kind = String(src.kind || "115");
        if (kind === "115") {
            if (!it.is_dir || it.id === "0") return "";
            if (it.ctrl !== "in" && it.ctrl !== "root") return "";
            return `/api/drive/thumb?src=115&cid=${encodeURIComponent(it.id)}${_thumbGen ? `&g=${_thumbGen}` : ""}`;
        }
        if (kind === "gd") {
            if (it.is_dir || it.is_native_doc || it.is_shortcut) return "";
            const did = Number(src.driveId || 0);
            if (!did) return "";
            const mime = String(it.mime || "").toLowerCase();
            const ext = extOfName(it.name, it.ext);
            if (mime === "image/svg+xml" || ext === ".svg" || ext === ".heic") return "";
            // 条目带有 MIME 时严格以 MIME 为准（避免 .iso 等非媒体触发无意义的批量查询）；无 MIME 时回退扩展名
            const isMedia = mime
                ? (mime.startsWith("image/") || mime.startsWith("video/"))
                : (THUMB_EXTS.has(ext) || (VID_EXTS.has(ext) && ext !== ".iso"));
            if (!isMedia) return "";
            const mtime = Number(it.mtime || 0);
            const v = mtime > 0 ? `&v=${mtime}` : "";
            return `/api/drive/thumb?src=gd&drive=${did}&id=${encodeURIComponent(it.id)}${v}`;
        }
        if (kind === "mount") {
            if (it.is_dir) return "";
            const mid = Number(src.mountId || 0);
            if (!mid) return "";
            const ext = extOfName(it.name, it.ext);
            if (!THUMB_EXTS.has(ext)) return "";
            const sz = Number(it.size || 0);
            const mt = (window.HubClouds && window.HubClouds.getMount) ? window.HubClouds.getMount(mid) : null;
            const mk = String((mt && mt.kind) || src.mountKind || "local").toLowerCase();
            const cap = mk === "local" ? MOUNT_THUMB_MAX_LOCAL : MOUNT_THUMB_MAX_REMOTE;
            if (sz <= 0 || sz > cap) return "";
            const mtime = Number(it.mtime || 0);
            const v = (mtime > 0 && sz > 0) ? `&v=${mtime}-${sz}` : "";
            return `/api/drive/thumb?src=mount&mount=${mid}&path=${encodeURIComponent(it.id)}${v}`;
        }
        // p115 副账号与其余来源永不请求缩略图
        return "";
    }

    function _thumbCachePut(url, img, isPoster) {
        if (_thumbNodeCache.has(url)) _thumbNodeCache.delete(url);
        _thumbNodeCache.set(url, { img, isPoster });
        while (_thumbNodeCache.size > THUMB_NODE_CACHE_MAX) {
            const oldest = _thumbNodeCache.keys().next().value;
            _thumbNodeCache.delete(oldest);
        }
    }

    function _thumbApply(stage, cached, wrapEl) {
        if (!stage || !stage.isConnected) return;
        const oldImg = stage.querySelector(".vg-th-img");
        if (oldImg) oldImg.remove();
        const node = cached.img.isConnected ? cached.img.cloneNode(false) : cached.img;
        node.className = "vg-th-img" + (cached.isPoster ? " poster" : "");
        node.draggable = false;
        node.alt = "";
        stage.insertBefore(node, stage.firstChild);
        stage.classList.add("th-on");
        if (wrapEl && wrapEl.isConnected && !wrapEl.classList.contains("has-thumbs")) {
            wrapEl.classList.add("has-thumbs");
            const bodyEl = wrapEl.querySelector(".vg-body");
            if (bodyEl) _recalibrateVirtualGrid(bodyEl);
        }
    }

    function _thumbMarkFail(url) {
        _thumbFailCache.set(url, Date.now() + THUMB_FAIL_TTL_MS);
        if (_thumbFailCache.size > 1500) {
            const now = Date.now();
            for (const [k, exp] of _thumbFailCache) {
                if (exp <= now || _thumbFailCache.size > 1000) _thumbFailCache.delete(k);
                else break;
            }
        }
    }

    function _thumbIsFailed(url) {
        const exp = _thumbFailCache.get(url);
        if (!exp) return false;
        if (Date.now() >= exp) {
            _thumbFailCache.delete(url);
            return false;
        }
        return true;
    }

    function _thumbPump() {
        while (_thumbActive < THUMB_CONCURRENCY && _thumbQueue.length) {
            const task = _thumbQueue.shift();
            if (!task || !task.stage || !task.stage.isConnected) continue;
            if (task.stage.dataset.th !== task.url || task.stage.classList.contains("th-on")) continue;
            const hit = _thumbNodeCache.get(task.url);
            if (hit) {
                _thumbNodeCache.delete(task.url);
                _thumbNodeCache.set(task.url, hit);
                _thumbApply(task.stage, hit, task.wrapEl);
                continue;
            }
            if (_thumbIsFailed(task.url)) continue;

            _thumbActive++;
            const img = new Image();
            img.decoding = "async";
            img.draggable = false;
            img.alt = "";
            let finished = false;
            const taskEpoch = _thumbEpoch;
            const timer = setTimeout(() => finish(false), THUMB_LOAD_TIMEOUT_MS);
            const activeEntry = { stage: task.stage, cancel: () => finish(false, true) };

            const finish = (ok, cancelled) => {
                if (finished) return;
                finished = true;
                clearTimeout(timer);
                img.onload = null;
                img.onerror = null;
                if (!ok) {
                    try { img.src = ""; } catch (_) {}
                }
                _thumbActiveTasks.delete(activeEntry);
                _thumbActive = Math.max(0, _thumbActive - 1);

                if (ok && img.naturalWidth > 0 && img.naturalHeight > 0) {
                    const isPoster = !!(task.isDir && (img.naturalWidth / img.naturalHeight) < 0.8);
                    _thumbCachePut(task.url, img, isPoster);
                    if (task.stage.isConnected && task.stage.dataset.th === task.url) {
                        _thumbApply(task.stage, { img, isPoster }, task.wrapEl);
                    }
                } else if (!ok && !cancelled && taskEpoch === _thumbEpoch) {
                    // GD / 挂载遇 503 并发限流时允许 3 秒后重试一次；115 海报 204 为常态直接记入短时跳过表
                    const canRetry = !task.retried && !task.url.includes("src=115&");
                    if (canRetry && task.stage.isConnected) {
                        setTimeout(() => {
                            if (taskEpoch !== _thumbEpoch) return;
                            if (!task.stage.isConnected || task.stage.dataset.th !== task.url) return;
                            if (task.stage.classList.contains("th-on") || _thumbIsFailed(task.url)) return;
                            _thumbQueue.push({
                                stage: task.stage,
                                url: task.url,
                                isDir: task.isDir,
                                wrapEl: task.wrapEl,
                                retried: true,
                            });
                            _thumbPump();
                        }, 3000);
                    } else {
                        _thumbMarkFail(task.url);
                    }
                }
                _thumbPump();
            };

            _thumbActiveTasks.add(activeEntry);
            img.onload = () => finish(true, false);
            img.onerror = () => finish(false, false);
            img.src = task.url;
        }
    }

    function mountThumbs(bodyEl, wrapEl) {
        if (!bodyEl) return;
        const prevObs = _thumbObservers.get(bodyEl);
        if (prevObs) {
            try { prevObs.disconnect(); } catch (_) {}
            _thumbObservers.delete(bodyEl);
        }
        // 清理已离屏 / 已重绘的失效排队与在途任务，避免旧页积压阻塞新页
        for (let i = _thumbQueue.length - 1; i >= 0; i--) {
            if (!_thumbQueue[i].stage || !_thumbQueue[i].stage.isConnected) {
                _thumbQueue.splice(i, 1);
            }
        }
        for (const ent of Array.from(_thumbActiveTasks)) {
            if (!ent.stage || !ent.stage.isConnected) ent.cancel();
        }
        const stages = $$(".vg-ic-stage[data-th]", bodyEl);
        if (!stages.length) return;

        const enqueue = (stage) => {
            if (!stage || !stage.isConnected || stage.classList.contains("th-on")) return;
            const url = stage.dataset.th || "";
            if (!url || _thumbIsFailed(url)) return;
            const hit = _thumbNodeCache.get(url);
            if (hit) {
                _thumbNodeCache.delete(url);
                _thumbNodeCache.set(url, hit);
                _thumbApply(stage, hit, wrapEl);
                return;
            }
            if (stage.dataset.thQueued === "1") return;
            stage.dataset.thQueued = "1";
            _thumbQueue.push({
                stage,
                url,
                isDir: stage.dataset.thDir === "1",
                wrapEl,
                retried: false,
            });
            _thumbPump();
        };

        const toObserve = [];
        for (const st of stages) {
            if (st.classList.contains("th-on")) continue;
            const url = st.dataset.th || "";
            if (!url) continue;
            const hit = _thumbNodeCache.get(url);
            if (hit) {
                _thumbNodeCache.delete(url);
                _thumbNodeCache.set(url, hit);
                _thumbApply(st, hit, wrapEl);
                continue;
            }
            if (!_thumbIsFailed(url)) toObserve.push(st);
        }
        if (!toObserve.length) return;

        if (typeof IntersectionObserver !== "function") {
            toObserve.forEach(enqueue);
            return;
        }
        // 查找实际内层滚动容器作为观察 root，确保 rootMargin 预加载在内层滚动时也生效
        let scrollRoot = null;
        let curEl = bodyEl.parentElement;
        while (curEl && curEl !== document.body && curEl !== document.documentElement) {
            try {
                const oy = getComputedStyle(curEl).overflowY;
                if (oy === "auto" || oy === "scroll" || oy === "overlay") {
                    scrollRoot = curEl;
                    break;
                }
            } catch (_) { break; }
            curEl = curEl.parentElement;
        }
        const obs = new IntersectionObserver((entries) => {
            for (const entry of entries) {
                if (entry.isIntersecting) {
                    obs.unobserve(entry.target);
                    enqueue(entry.target);
                }
            }
        }, { root: scrollRoot, rootMargin: "300px" });
        _thumbObservers.set(bodyEl, obs);
        for (const st of toObserve) obs.observe(st);
    }

    function resetThumbs() {
        _thumbGen = Date.now();
        _thumbEpoch += 1;
        _thumbFailCache.clear();
        _thumbNodeCache.clear();
    }

    // ============================================================ 网格尺寸与排序配置
    function getSpecialMode(key) {
        try {
            return localStorage.getItem(`hub115_spview_${key}`) === "grid" ? "grid" : "list";
        } catch (_) { return "list"; }
    }

    function setSpecialMode(key, mode) {
        const m = mode === "grid" ? "grid" : "list";
        try { localStorage.setItem(`hub115_spview_${key}`, m); } catch (_) {}
        return m;
    }

    function getSpecialSize() {
        try { return normSize(localStorage.getItem(SP_SIZE_KEY) || "md"); } catch (_) { return "md"; }
    }

    function setSpecialSize(sz) {
        const s = normSize(sz);
        try { localStorage.setItem(SP_SIZE_KEY, s); } catch (_) {}
        return s;
    }

    function stepGridSize(cur, delta) {
        const idx = GRID_SIZES.indexOf(normSize(cur));
        const next = Math.max(0, Math.min(GRID_SIZES.length - 1, idx + (delta > 0 ? 1 : -1)));
        return GRID_SIZES[next];
    }

    // ============================================================ 顶栏视图按钮同步 & 下拉选项浮层
    function syncViewBar(opts) {
        opts = opts || {};
        const mode = normMode(opts.mode, opts.canColumns !== false);
        const grp = $("#drvViewGrp");
        if (!grp) return;
        $$("#drvViewGrp button[data-vmode]").forEach((b) => {
            const vm = b.dataset.vmode;
            b.classList.toggle("on", vm === mode);
            if (vm === "columns") {
                b.hidden = opts.canColumns === false;
            }
        });
        const optBtn = $("#drvViewOptsBtn");
        if (optBtn) {
            optBtn.hidden = mode !== "grid";
            const szLbl = SIZE_LABELS[normSize(opts.size)] || "中图标";
            optBtn.dataset.tipDesc = `当前：${szLbl} · 调整卡片尺寸或排序方式`;
        }
    }

    function closeViewPop() {
        const pop = $("#drvViewPop");
        if (pop) pop.classList.remove("show");
    }

    function openViewOptsPopover(anchorEl, opts) {
        const pop = $("#drvViewPop");
        if (!pop || !anchorEl) return;
        if (pop.classList.contains("show") && pop.dataset.owner === (opts.owner || "main")) {
            closeViewPop();
            return;
        }
        pop.dataset.owner = opts.owner || "main";
        const curSize = normSize(opts.size);
        const canSort = !!opts.canSort;
        const order = opts.order || "file_name";
        const asc = opts.asc !== false;
        const isGD = !!opts.isGD;

        let html = `<div class="vg-pop-sec">网格尺寸</div>
            <div class="vg-pop-sizes">
                ${GRID_SIZES.map((s) => `<button type="button" class="vg-pop-sz ${curSize === s ? "on" : ""}" data-vsz="${s}">${SIZE_LABELS[s].replace("图标", "")}</button>`).join("")}
            </div>`;
        if (canSort) {
            const sorts = [
                { k: "file_name", lbl: "名称" },
                { k: "file_size", lbl: "大小" },
                ...(isGD ? [] : [{ k: "file_type", lbl: "类型" }]),
                { k: "user_utime", lbl: "修改时间" },
            ];
            html += `<hr><div class="vg-pop-sec">排序方式</div>`;
            html += sorts.map((s) => {
                const on = order === s.k;
                const arrow = on ? (asc ? " ▲" : " ▼") : "";
                return `<button type="button" data-vsort="${s.k}" class="${on ? "on" : ""}"><span>${esc(s.lbl)}</span><span class="vg-pop-arr">${arrow}</span></button>`;
            }).join("");
        }
        pop.innerHTML = html;
        pop.style.left = "-9999px";
        pop.style.top = "-9999px";
        pop.classList.add("show");
        const r = anchorEl.getBoundingClientRect();
        const pw = pop.offsetWidth || 200;
        const ph = pop.offsetHeight || 180;
        let left = r.right - pw;
        if (left < 10) left = Math.max(10, r.left);
        if (left + pw > window.innerWidth - 10) left = Math.max(10, window.innerWidth - pw - 10);
        let top = r.bottom + 6;
        if (top + ph > window.innerHeight - 10) top = Math.max(10, r.top - ph - 6);
        pop.style.left = `${Math.round(left)}px`;
        pop.style.top = `${Math.round(top)}px`;

        pop.onclick = (ev) => {
            const sb = ev.target.closest("button[data-vsz]");
            if (sb) {
                if (typeof opts.onSize === "function") opts.onSize(sb.dataset.vsz);
                closeViewPop();
                return;
            }
            const ob = ev.target.closest("button[data-vsort]");
            if (ob) {
                if (typeof opts.onSort === "function") opts.onSort(ob.dataset.vsort);
                closeViewPop();
            }
        };
    }

    document.addEventListener("pointerdown", (ev) => {
        const pop = $("#drvViewPop");
        if (!pop || !pop.classList.contains("show")) return;
        if (pop.contains(ev.target) || ev.target.closest("#drvViewOptsBtn")) return;
        closeViewPop();
    });

    // ============================================================ 云盘主栏 / 副栏网格渲染
    // 把树形行排布为网格分组。平面显示下已展开的文件夹只作为分组标题，不产生卡片；
    // 渲染、全选、连选与键盘导航都必须以此结果为准，避免选中用户看不见的文件夹。
    function gridLayout(tRows, flatMode) {
        const itemRows = tRows.filter((r) => r.it);
        if (!flatMode || !tRows.some((r) => (r.depth || 0) > 0)) {
            const names = new Map(itemRows.filter((r) => r.open).map((r) => [r.it.id, r.it.name]));
            return {
                grouped: false,
                groups: [{
                    title: "",
                    cid: "",
                    items: itemRows.map((r) => r.it),
                    stubs: tRows.filter((r) => r.stub).map((r) => Object.assign({}, r, { title: names.get(r.pid) || "" })),
                }],
            };
        }
        const groups = [];
        const groupMap = new Map();
        const relOf = (it) => (Array.isArray(it._relNodes) ? it._relNodes : []);
        const getGroup = (nodes) => {
            const key = nodes.map((n) => n.cid).join("/") || "__root__";
            let g = groupMap.get(key);
            if (!g) {
                g = {
                    title: nodes.map((n) => n.name).join(" / ") || "当前目录",
                    cid: nodes.length ? nodes[nodes.length - 1].cid : "",
                    items: [],
                    stubs: [],
                };
                groupMap.set(key, g);
                groups.push(g);
            }
            return g;
        };
        const openNodes = new Map();
        for (const r of tRows) {
            if (r.stub) {
                const nodes = openNodes.get(r.pid);
                if (nodes) getGroup(nodes).stubs.push(r);
            } else if (r.it.is_dir && r.open) {
                openNodes.set(r.it.id, relOf(r.it).concat({ cid: r.it.id, name: r.it.name }));
            } else {
                getGroup(relOf(r.it)).items.push(r.it);
            }
        }
        return { grouped: true, groups };
    }

    // 网格中实际渲染成卡片的条目，顺序与屏幕上的卡片一致
    function renderedGridItems(tRows, flatMode) {
        return gridLayout(tRows, flatMode).groups.flatMap((g) => g.items);
    }

    function gridStatText(items, selCnt, flatMode) {
        if (selCnt > 0) return `已选 ${fmtNum(selCnt)} / ${fmtNum(items.length)} 项`;
        if (!items.length) return "空目录";
        const dCnt = items.filter((x) => x.is_dir).length;
        return `${flatMode ? "已展开" : "本页"} ${fmtNum(dCnt)} 文件夹, ${fmtNum(items.length - dCnt)} 文件`;
    }

    // 子目录加载中 / 失败重试 / 未显示完 / 空目录提示条
    function gridStubHtml(r, retryAttr, enterAttr) {
        const pfx = r.title ? `「${esc(r.title)}」` : "";
        if (r.stub === "loading") return `<div class="vg-stub"><span>${pfx}加载中…</span></div>`;
        if (r.stub === "empty") return `<div class="vg-stub"><span>${pfx}（空文件夹）</span></div>`;
        if (r.stub === "error") {
            return `<div class="vg-stub err"><span>${pfx}${esc(r.msg || "加载失败")}</span><button type="button" class="btn btn-ghost btn-xs" ${retryAttr}="${esc(r.pid)}">重试</button></div>`;
        }
        const left = r.hasMore ? "还有更多项未显示" : `还有 ${fmtNum(r.n || 0)} 项未显示`;
        return `<div class="vg-stub"><span>${pfx}… ${left}</span><button type="button" class="btn btn-ghost btn-xs" ${enterAttr}="${esc(r.pid)}">进入查看全部</button></div>`;
    }

    function renderGridSkeleton(el) {
        if (!el) return;
        el.innerHTML = `<div class="vg-grid vg-skel-grid" aria-busy="true">${'<div class="vg-skel"><i class="vg-skel-ic"></i><i class="vg-skel-ln"></i></div>'.repeat(12)}</div>`;
    }

    // Ctrl+滚轮缩放：180ms 节流，避免一次滚动连跳多档并反复重绘
    function bindWheelZoom(el, opts) {
        if (!el) return;
        let last = 0;
        el.addEventListener("wheel", (ev) => {
            if (!ev.ctrlKey || (opts.isEnabled && !opts.isEnabled())) return;
            ev.preventDefault();
            const now = Date.now();
            if (now - last < 180) return;
            const cur = normSize(opts.getSize());
            const next = stepGridSize(cur, ev.deltaY < 0 ? 1 : -1);
            if (next === cur) return;
            last = now;
            opts.setSize(next);
        }, { passive: false });
    }

    function _destroyVirtualGrid(bodyEl) {
        const st = bodyEl ? _gridVStates.get(bodyEl) : null;
        if (!st) return;
        if (st.vlist) st.vlist.destroy();
        if (st.ro) { try { st.ro.disconnect(); } catch (_) {} }
        if (st.thumbTimer) clearTimeout(st.thumbTimer);
        _gridVStates.delete(bodyEl);
    }

    function _gridMinWidth(sz) {
        return sz === "sm" ? 102 : (sz === "lg" ? 186 : 136);
    }

    function _estimateGridRowH(sz, hasThumbs) {
        if (hasThumbs) return sz === "sm" ? 188 : (sz === "lg" ? 316 : 246);
        return sz === "sm" ? 124 : (sz === "lg" ? 186 : 154);
    }

    function _calcGridCols(bodyEl, scrollEl, sz) {
        const minW = _gridMinWidth(sz);
        const w = Math.max(180, ((bodyEl && bodyEl.clientWidth) || (scrollEl && scrollEl.clientWidth) || 720) - 28);
        return Math.max(1, Math.floor((w + 10) / (minW + 10)));
    }

    function _recalibrateVirtualGrid(bodyEl) {
        const st = bodyEl ? _gridVStates.get(bodyEl) : null;
        if (!st || !st.vlist || !st.lastOpts) return;
        const anchor = st.vlist.getAnchor();
        const firstRow = bodyEl.querySelector(".vg-grid-vrow");
        const measured = firstRow ? Math.round(firstRow.getBoundingClientRect().height) : 0;
        const hasTh = !!(st.wrapEl && st.wrapEl.classList.contains("has-thumbs"));
        const nextH = measured > 60 ? measured : _estimateGridRowH(st.sz, hasTh);
        if (Math.abs(nextH - st.rowH) >= 4) {
            st.rowH = nextH;
            const lines = st.vlist.getLines().map((ln) => (ln.type === "row" ? Object.assign({}, ln, { h: nextH }) : ln));
            st.vlist.setLines(lines);
            if (anchor) st.vlist.restoreAnchor(anchor);
        }
    }

    function scrollGridToFid(bodyEl, fid) {
        const st = bodyEl ? _gridVStates.get(bodyEl) : null;
        if (st && st.vlist && st.fidToLine) {
            const loc = st.fidToLine.get(String(fid));
            if (loc) {
                const subH = (st.wrapEl && st.wrapEl.querySelector(".vg-subbar"))
                    ? Math.ceil(st.wrapEl.querySelector(".vg-subbar").getBoundingClientRect().height)
                    : 44;
                st.vlist.scrollToIndex(loc.lineIdx, "nearest", subH);
                return;
            }
        }
        const el = bodyEl ? bodyEl.querySelector(`.vg-card[data-fid="${CSS.escape(String(fid))}"]`) : null;
        if (el) el.scrollIntoView({ block: "nearest" });
    }

    function destroyGridVirtual(bodyEl) {
        _destroyVirtualGrid(bodyEl);
        const wrap = bodyEl ? bodyEl.closest(".vg-wrap") : null;
        if (wrap) wrap.classList.remove("vs-grid");
    }

    function syncGridSelection(bodyEl, selected, focusFid) {
        const st = bodyEl ? _gridVStates.get(bodyEl) : null;
        if (st && st.vlist && st.lastOpts) {
            st.lastOpts.selected = selected;
            st.lastOpts.focusFid = focusFid;
            st.vlist.refreshStateOnly();
            return true;
        }
        return false;
    }

    function renderDriveGrid(opts) {
        const {
            wrapEl, scrollEl, barEl, bodyEl, tRows, emptyTxt, selected, focusFid,
            size, isDualPane, is115Like, isGD, isMount, isMountRO,
            diffMap, dirSizes, dirSizeKey, sysFolderFn, itemTypeLabel,
            flatMode, order, asc, chkAllId, thumbFn,
            scrollMode, tailSpec, onNearEnd, onScrollTop,
        } = opts;
        if (!wrapEl || !bodyEl) return;
        const sz = normSize(size);
        wrapEl.dataset.vsize = sz;

        const layout = gridLayout(tRows, flatMode);
        const items = layout.groups.flatMap((g) => g.items);
        const selCnt = items.filter((it) => selected && selected.has(it.id)).length;
        const allChecked = items.length > 0 && selCnt === items.length;

        if (barEl) {
            const sortLabels = { file_name: "名称", file_size: "大小", file_type: "类型", user_utime: "修改时间" };
            const sortTxt = `${sortLabels[order] || "名称"} ${asc ? "▲" : "▼"}`;
            const statTxt = gridStatText(items, selCnt, flatMode);
            const szAttr = isDualPane ? "data-dpgsz" : "data-drvgsize";
            const sortAttr = isDualPane ? "data-dpgsort" : "data-drvgsort";
            barEl.innerHTML = `
                <label class="vg-selall"><input type="checkbox" id="${esc(chkAllId || "drvGridChkAll")}" data-vgchkall ${allChecked ? "checked" : ""} ${items.length ? "" : "disabled"}><span>全选</span></label>
                <span class="vg-stat">${esc(statTxt)}</span>
                <div class="vg-bar-r">
                    <div class="vg-sort-pills">
                        <button type="button" class="vg-sort-btn ${order === "file_name" ? "on" : ""}" ${sortAttr}="file_name">名称${order === "file_name" ? (asc ? " ▲" : " ▼") : ""}</button>
                        <button type="button" class="vg-sort-btn ${order === "file_size" ? "on" : ""}" ${sortAttr}="file_size">大小${order === "file_size" ? (asc ? " ▲" : " ▼") : ""}</button>
                        ${isGD ? "" : `<button type="button" class="vg-sort-btn ${order === "file_type" ? "on" : ""}" ${sortAttr}="file_type">类型${order === "file_type" ? (asc ? " ▲" : " ▼") : ""}</button>`}
                        <button type="button" class="vg-sort-btn ${order === "user_utime" ? "on" : ""}" ${sortAttr}="user_utime">时间${order === "user_utime" ? (asc ? " ▲" : " ▼") : ""}</button>
                    </div>
                    <span class="vg-sort-compact" title="排序方式">${esc(sortTxt)}</span>
                    <div class="vg-sz-seg" role="group" aria-label="网格大小">
                        <button type="button" class="vg-sz-btn ${sz === "sm" ? "on" : ""}" ${szAttr}="sm" title="小图标">小</button>
                        <button type="button" class="vg-sz-btn ${sz === "md" ? "on" : ""}" ${szAttr}="md" title="中图标">中</button>
                        <button type="button" class="vg-sz-btn ${sz === "lg" ? "on" : ""}" ${szAttr}="lg" title="大图标">大</button>
                    </div>
                </div>`;
        }

        if (!items.length && !layout.groups.some((g) => g.stubs.length)) {
            _destroyVirtualGrid(bodyEl);
            wrapEl.classList.remove("has-thumbs", "vs-grid");
            bodyEl.innerHTML = `<div class="vg-empty">${esc(emptyTxt || "当前目录为空")}</div>`;
            return;
        }

        const fidAttr = isDualPane ? "data-dpfid" : "data-fid";
        const chkAttr = isDualPane ? "data-dpchk" : "data-drvchk";
        const moreAttr = isDualPane ? "data-dpmore" : "data-drvmore";
        const selCls = isDualPane ? "dp-sel" : "sel";
        let hasThumbCandidate = false;

        const cardHtml = (it, withSelState) => {
            const isSel = !!(withSelState && selected && selected.has(it.id));
            const isFoc = !!(withSelState && !isDualPane && focusFid === it.id);
            const isTop = !!(is115Like && Number(it.is_top || 0) === 1);
            const isStar = !!(is115Like && Number(it.is_star) === 1);
            const starAttr = isDualPane ? `data-dpstar="${esc(it.id)}"` : `data-drvstar="${esc(it.id)}"`;
            const isEmby = !!(is115Like && it.ctrl === "root");
            const isLock = !!(is115Like && it.locked);
            const df = diffMap ? diffMap.get(it.id) : null;
            const dfCls = df ? `dp-df-${df.cls}` : "";
            const sysName = (it.is_dir && typeof sysFolderFn === "function" && sysFolderFn(it)) ? it.name : "";

            // 副标题：115 风格日期 + 文件大小
            const dateStr = fmtGridDate(it.mtime);
            let subTxt = dateStr;
            if (!it.is_dir && it.size > 0) {
                subTxt = `${fmtBytes(it.size)} · ${dateStr}`;
            } else if (it.is_dir) {
                let dsz = null;
                if (it.size_ready) dsz = { size: it.size || 0, partial: !!it.size_partial };
                else if (dirSizes && typeof dirSizeKey === "function") dsz = dirSizes.get(dirSizeKey(it.id));
                if (dsz && dsz.size > 0) subTxt = `${fmtBytes(dsz.size)}${dsz.partial ? "+" : ""} · ${dateStr}`;
            }

            const badges = [];
            if (isStar) badges.push(`<button type="button" class="vg-badge star" ${starAttr} title="取消星标" aria-pressed="true">${ic("star_fill")}</button>`);
            if (isTop) badges.push('<span class="vg-badge top" title="已在 115 云端置顶">↑</span>');
            if (isEmby) badges.push('<span class="vg-badge emby" title="Emby 映射根目录">EMBY</span>');
            if (isLock) badges.push(`<span class="vg-badge lock" title="${esc(it.lock_reason || "受保护")}">${ic("lock")}</span>`);
            if (isGD && !it.is_dir && it.can_rapid) badges.push('<span class="vg-badge rapid" title="支持 115 秒传">秒传</span>');
            if (df && df.badge) badges.push(`<span class="dp-df-tag ${df.cls}" title="${esc(df.tip || "")}">${esc(df.badge)}</span>`);

            const canDl = !it.is_native_doc;
            const canMv = is115Like || (isMount && !isMountRO);
            const canCp = !it.is_native_doc;
            const qactAttr = isDualPane ? "data-dpqact" : "data-drvqact";
            const starTip = isStar ? "取消星标" : (it.is_star == null ? "星标状态未同步，点击添加星标" : "星标");
            const hoverBar = `<div class="vg-hover-bar">
                ${is115Like ? `<button type="button" class="vg-qbtn star ${isStar ? "on" : ""}" ${starAttr} title="${starTip}" aria-pressed="${isStar ? "true" : "false"}">${ic(isStar ? "star_fill" : "star")}</button>` : ""}
                ${canDl ? `<button type="button" class="vg-qbtn" ${qactAttr}="download" title="下载">${ic("download")}</button>` : ""}
                ${canMv ? `<button type="button" class="vg-qbtn" ${qactAttr}="move" title="移动">${ic("move")}</button>` : ""}
                ${canCp ? `<button type="button" class="vg-qbtn" ${qactAttr}="copy" title="复制">${ic("copy")}</button>` : ""}
                <button type="button" class="vg-qbtn" ${moreAttr} title="更多操作">${ic("more")}</button>
            </div>`;

            const lazyThumb = typeof thumbFn === "function" ? (thumbFn(it) || "") : "";
            if (lazyThumb) hasThumbCandidate = true;
            const tipStr = `${it.name}\n${itemTypeLabel ? itemTypeLabel(it) : ""}${!it.is_dir && it.size > 0 ? " · " + fmtBytes(it.size) : ""} · ${fmtShortTs(it.mtime)}`;
            return `<div class="vg-card ${isSel ? selCls : ""} ${isFoc ? "focus" : ""} ${isTop ? "vg-top" : ""} ${dfCls}" ${fidAttr}="${esc(it.id)}" title="${esc(tipStr)}">
                <label class="vg-chk-wrap"><input type="checkbox" ${chkAttr} ${isSel ? "checked" : ""}></label>
                ${badges.length ? `<div class="vg-badges">${badges.join("")}</div>` : ""}
                ${bigIconHtml(it, { sysName, lazyThumb })}
                <div class="vg-name">${esc(it.name)}</div>
                <div class="vg-meta">${esc(subTxt)}</div>
                ${hoverBar}
            </div>`;
        };

        const openGrpAttr = isDualPane ? "data-dpexpenter" : "data-drvexpenter";
        const retryAttr = isDualPane ? "data-dpexpretry" : "data-drvexpretry";

        // 虚拟网格模式（滚动模式）：按行虚拟化，万级目录 4ms 重绘、追加不闪海报
        if (scrollMode && scrollEl && window.HubScroll) {
            wrapEl.classList.add("vs-grid");
            let st = _gridVStates.get(bodyEl);
            const cols = _calcGridCols(bodyEl, scrollEl, sz);
            bodyEl.style.setProperty("--vg-cols", String(cols));

            // 预扫描候选缩略图（不拼 HTML，仅判定 hasThumbCandidate）
            if (typeof thumbFn === "function") {
                for (let i = 0; i < items.length; i++) {
                    if (thumbFn(items[i])) { hasThumbCandidate = true; break; }
                }
            }
            const keep115Thumbs = !!(is115Like && hasThumbCandidate && wrapEl.classList.contains("has-thumbs"));
            wrapEl.classList.toggle("has-thumbs", Boolean((!is115Like && hasThumbCandidate) || keep115Thumbs));
            const hasTh = wrapEl.classList.contains("has-thumbs");

            if (!st) {
                st = {
                    wrapEl,
                    scrollEl,
                    sz,
                    cols,
                    rowH: _estimateGridRowH(sz, hasTh),
                    lastOpts: opts,
                    fidToLine: new Map(),
                    rowLines: [],
                    thumbTimer: null,
                    vlist: null,
                    ro: null,
                };
                st.vlist = window.HubScroll.createVList({
                    scrollEl,
                    bodyEl,
                    kind: "grid",
                    overscan: 4,
                    renderLine: (line) => {
                        if (line.type === "grp") {
                            const g = line.group;
                            return `<div class="vg-group-h"><span class="vg-group-ic">${ic("folder")}</span>${g.cid ? `<button type="button" class="vg-group-link" ${openGrpAttr}="${esc(g.cid)}" title="进入此子目录">${esc(g.title)}</button>` : `<span class="vg-group-lbl">${esc(g.title)}</span>`}<span class="vg-group-cnt">${fmtNum(g.items.length)} 项</span></div>`;
                        }
                        if (line.type === "stub") {
                            return `<div class="vg-vstub">${gridStubHtml(line.stub, retryAttr, openGrpAttr)}</div>`;
                        }
                        if (line.type === "tail") {
                            return `<div class="vg-vstub">${line.html}</div>`;
                        }
                        return `<div class="vg-grid-vrow">${line.items.map((it) => st.cardHtmlFn(it, false)).join("")}</div>`;
                    },
                    applyState: (el, line) => {
                        if (line.type !== "row") return;
                        const liveSel = typeof st.lastOpts.getSelection === "function"
                            ? st.lastOpts.getSelection()
                            : { selected: st.lastOpts.selected, focusFid: st.lastOpts.focusFid };
                        const curSel = liveSel && liveSel.selected;
                        const curFoc = liveSel ? liveSel.focusFid : "";
                        const cards = el.querySelectorAll(".vg-card");
                        for (let i = 0; i < cards.length; i++) {
                            const c = cards[i];
                            const fid = c.getAttribute(fidAttr);
                            const sel = !!(curSel && curSel.has(fid));
                            const foc = !isDualPane && curFoc === fid;
                            c.classList.toggle(selCls, sel);
                            c.classList.toggle("focus", foc);
                            const chk = c.querySelector(`input[${chkAttr}]`);
                            if (chk && chk.checked !== sel) chk.checked = sel;
                        }
                    },
                    onNearEnd: () => { if (typeof st.lastOpts.onNearEnd === "function") st.lastOpts.onNearEnd(); },
                    onScrollTop: (sTop) => { if (typeof st.lastOpts.onScrollTop === "function") st.lastOpts.onScrollTop(sTop); },
                    onPaint: () => {
                        // 先同步应用已缓存海报（零闪烁），滚动停顿 80ms 后再批量挂载可视区新图请求
                        if (st.hasThumbCandidate) {
                            const stages = $$(".vg-ic-stage[data-th]:not(.th-on)", bodyEl);
                            for (const sg of stages) {
                                const hit = _thumbNodeCache.get(sg.dataset.th || "");
                                if (hit) _thumbApply(sg, hit, wrapEl);
                            }
                            if (st.thumbTimer) clearTimeout(st.thumbTimer);
                            st.thumbTimer = setTimeout(() => {
                                st.thumbTimer = null;
                                mountThumbs(bodyEl, wrapEl);
                            }, 80);
                        }
                    },
                });
                if (typeof ResizeObserver === "function") {
                    st.ro = new ResizeObserver(() => {
                        if (!bodyEl.isConnected || wrapEl.hidden) return;
                        const nc = _calcGridCols(bodyEl, scrollEl, st.sz);
                        if (nc !== st.cols && st.lastOpts) {
                            // M11：按首可见条目的 fid 恢复位置（列数变化后行 key 必然变化，不能靠旧行号恢复）
                            let anchorFid = "";
                            const anc = st.vlist.getAnchor();
                            if (anc) {
                                const oldLines = st.vlist.getLines();
                                for (let i = Math.max(0, anc.index); i < oldLines.length; i++) {
                                    if (oldLines[i].type === "row" && oldLines[i].items && oldLines[i].items.length) {
                                        anchorFid = String(oldLines[i].items[0].id);
                                        break;
                                    }
                                }
                            }
                            renderDriveGrid(st.lastOpts);
                            if (anchorFid) {
                                const loc = st.fidToLine && st.fidToLine.get(anchorFid);
                                if (loc) st.vlist.scrollToIndex(loc.lineIdx, "top", 0);
                            }
                        }
                    });
                    st.ro.observe(bodyEl);
                }
                _gridVStates.set(bodyEl, st);
            }

            const szChanged = st.sz !== sz;
            st.sz = sz;
            st.cols = cols;
            st.lastOpts = opts;
            st.cardHtmlFn = cardHtml;
            st.hasThumbCandidate = hasThumbCandidate;
            if (szChanged) st.rowH = _estimateGridRowH(sz, hasTh);

            const lines = [];
            const fidToLine = new Map();
            const rowLines = [];
            let flatIdx = 0;
            for (let gi = 0; gi < layout.groups.length; gi++) {
                const g = layout.groups[gi];
                if (layout.grouped) {
                    lines.push({ key: `grp:${g.cid || gi}:${g.title}`, h: 42, type: "grp", group: g });
                }
                for (let i = 0; i < g.items.length; i += cols) {
                    const slice = g.items.slice(i, i + cols);
                    const lineIdx = lines.length;
                    const rowOrder = rowLines.length;
                    for (let ci = 0; ci < slice.length; ci++) {
                        fidToLine.set(String(slice[ci].id), { lineIdx, rowOrder, colIdx: ci, flatIdx });
                        flatIdx++;
                    }
                    const ln = {
                        key: `row:${sz}:${cols}:${slice.map((x) => x.id).join(",")}`,
                        h: st.rowH,
                        type: "row",
                        items: slice,
                    };
                    lines.push(ln);
                    rowLines.push(ln);
                }
                for (let si = 0; si < g.stubs.length; si++) {
                    const sb = g.stubs[si];
                    lines.push({ key: `stub:${sb.pid}:${sb.stub}:${si}`, h: 38, type: "stub", stub: sb });
                }
            }
            if (tailSpec) {
                lines.push({ key: tailSpec.key, h: 42, type: "tail", html: tailSpec.html });
            }
            st.fidToLine = fidToLine;
            st.rowLines = rowLines;
            st.vlist.setLines(lines);
            requestAnimationFrame(() => _recalibrateVirtualGrid(bodyEl));
            return;
        }

        // 分页模式：保持原传统网格渲染
        _destroyVirtualGrid(bodyEl);
        wrapEl.classList.remove("vs-grid");
        const groupBody = (g) => (g.items.length ? `<div class="vg-grid">${g.items.map((it) => cardHtml(it, true)).join("")}</div>` : "")
            + g.stubs.map((st) => gridStubHtml(st, retryAttr, openGrpAttr)).join("");
        if (layout.grouped) {
            bodyEl.innerHTML = layout.groups.map((g) => `
                <div class="vg-group">
                    <div class="vg-group-h">
                        <span class="vg-group-ic">${ic("folder")}</span>
                        ${g.cid ? `<button type="button" class="vg-group-link" ${openGrpAttr}="${esc(g.cid)}" title="进入此子目录">${esc(g.title)}</button>` : `<span class="vg-group-lbl">${esc(g.title)}</span>`}
                        <span class="vg-group-cnt">${fmtNum(g.items.length)} 项</span>
                    </div>
                    ${groupBody(g)}
                </div>`).join("");
        } else {
            bodyEl.innerHTML = groupBody(layout.groups[0]);
        }
        wrapEl.classList.toggle("has-thumbs", Boolean(!is115Like && hasThumbCandidate));
        if (hasThumbCandidate) {
            mountThumbs(bodyEl, wrapEl);
        }
    }

    // ↑/↓ 二维导航：虚拟网格直接按数据模型定位相邻行同列，分页网格按屏幕位置定位
    function gridVerticalIndex(bodyEl, curIdx, dir) {
        const st = bodyEl ? _gridVStates.get(bodyEl) : null;
        if (st && st.rowLines && st.rowLines.length) {
            let acc = 0;
            let curRow = -1, curCol = 0;
            for (let r = 0; r < st.rowLines.length; r++) {
                const len = st.rowLines[r].items.length;
                if (curIdx >= acc && curIdx < acc + len) {
                    curRow = r;
                    curCol = curIdx - acc;
                    break;
                }
                acc += len;
            }
            if (curRow < 0) return curIdx;
            const nextRow = Math.max(0, Math.min(st.rowLines.length - 1, curRow + (dir > 0 ? 1 : -1)));
            let nextBase = 0;
            for (let r = 0; r < nextRow; r++) nextBase += st.rowLines[r].items.length;
            return nextBase + Math.min(curCol, st.rowLines[nextRow].items.length - 1);
        }
        const rects = bodyEl ? $$(".vg-card", bodyEl).map((c) => c.getBoundingClientRect()) : [];
        const cur = rects[curIdx];
        if (!cur) return -1;
        const cx = cur.left + cur.width / 2;
        let rowTop = null;
        let best = curIdx;
        let bestDx = Infinity;
        for (let i = curIdx + dir; i >= 0 && i < rects.length; i += dir) {
            const rc = rects[i];
            if (Math.abs(rc.top - cur.top) < 12) continue;
            if (rowTop === null) rowTop = rc.top;
            else if (Math.abs(rc.top - rowTop) >= 12) break;
            const dx = Math.abs(rc.left + rc.width / 2 - cx);
            if (dx < bestDx) { bestDx = dx; best = i; }
        }
        return best;
    }

    // ============================================================ 网格空白处拖曳框选
    function bindMarquee(wrapEl, opts) {
        if (!wrapEl || wrapEl.dataset.marqueeBound === "1") return;
        wrapEl.dataset.marqueeBound = "1";
        let box = null;
        let active = false;
        let moved = false;
        let startX = 0;
        let startY = 0;
        let startScrollY = 0;
        let baseSel = new Set();
        let additive = false;

        const scrollHostOf = () => {
            const bodyEl = wrapEl.querySelector(".vg-body");
            const st = bodyEl ? _gridVStates.get(bodyEl) : null;
            return (st && st.scrollEl) ? st.scrollEl : wrapEl.closest("#drvTblWrap, #dpTblWrap");
        };

        const onMove = (ev) => {
            if (!active) return;
            const scEl = scrollHostOf();
            const curScrollY = scEl ? scEl.scrollTop : 0;
            const anchorY = startY - (curScrollY - startScrollY);
            const dx = ev.clientX - startX;
            const dy = ev.clientY - anchorY;
            if (!moved && Math.hypot(dx, dy) < 6) return;
            if (!moved) {
                moved = true;
                box = document.createElement("div");
                box.className = "vg-marquee";
                document.body.appendChild(box);
                document.body.classList.add("vg-selecting");
            }
            const left = Math.min(startX, ev.clientX);
            const top = Math.min(anchorY, ev.clientY);
            const width = Math.abs(dx);
            const height = Math.abs(dy);
            box.style.left = `${left}px`;
            box.style.top = `${top}px`;
            box.style.width = `${width}px`;
            box.style.height = `${height}px`;

            const right = left + width;
            const bottom = top + height;
            const hit = new Set(additive ? baseSel : []);
            const bodyEl = wrapEl.querySelector(".vg-body");
            const vst = bodyEl ? _gridVStates.get(bodyEl) : null;
            if (vst && vst.vlist && scEl && bodyEl) {
                // 虚拟网格：按内容坐标系精准计算命中（扣除 .vg-body 14px 上下内边距），滚出视口的卡片也能稳定框选
                const bodyRect = bodyEl.getBoundingClientRect();
                const padTop = 14;
                const contentTop = top - bodyRect.top - padTop;
                const contentBot = bottom - bodyRect.top - padTop;
                const padX = 14;
                const innerW = Math.max(1, bodyRect.width - padX * 2);
                const cols = Math.max(1, vst.cols || 1);
                const cellW = (innerW - (cols - 1) * 10) / cols;
                const lines = vst.vlist.getLines();
                for (let li = 0; li < lines.length; li++) {
                    const ln = lines[li];
                    if (ln.type !== "row") continue;
                    const y0 = vst.vlist.getLineTop(li);
                    const y1 = y0 + Math.max(1, vst.vlist.getLineHeight(li) - 10);
                    if (y1 < contentTop || y0 > contentBot) continue;
                    for (let ci = 0; ci < ln.items.length; ci++) {
                        const x0 = bodyRect.left + padX + ci * (cellW + 10);
                        const x1 = x0 + cellW;
                        if (x1 >= left && x0 <= right) {
                            hit.add(String(ln.items[ci].id));
                        }
                    }
                }
            } else {
                const cards = $$(opts.cardSelector || ".vg-card", wrapEl);
                for (const c of cards) {
                    const r = c.getBoundingClientRect();
                    if (r.right >= left && r.left <= right && r.bottom >= top && r.top <= bottom) {
                        const id = c.getAttribute(opts.idAttr || "data-fid");
                        if (id) hit.add(id);
                    }
                }
            }
            if (typeof opts.onSelection === "function") opts.onSelection(hit, false);
        };

        // 拖拽松手后浏览器会补发一次 click，必须拦下，否则空白处单击逻辑会清空刚框选的结果
        const swallowNextClick = () => {
            let timer = 0;
            const stop = (ce) => { ce.stopPropagation(); ce.preventDefault(); off(); };
            const off = () => { clearTimeout(timer); window.removeEventListener("click", stop, true); };
            timer = setTimeout(off, 120);
            window.addEventListener("click", stop, true);
        };

        const onUp = (ev) => {
            if (!active) return;
            active = false;
            window.removeEventListener("pointermove", onMove);
            window.removeEventListener("pointerup", onUp);
            window.removeEventListener("pointercancel", onUp);
            if (box) { box.remove(); box = null; }
            document.body.classList.remove("vg-selecting");
            if (moved && ev && ev.type === "pointerup") swallowNextClick();
            if (moved && typeof opts.onEnd === "function") opts.onEnd();
            moved = false;
        };

        wrapEl.addEventListener("pointerdown", (ev) => {
            if (ev.button !== 0) return;
            if (typeof opts.isEnabled === "function" && !opts.isEnabled()) return;
            if (ev.target.closest(".vg-card, .vg-subbar, button, input, select, a")) return;
            // 忽略点击在右侧滚动条上
            const wr = wrapEl.getBoundingClientRect();
            if (ev.clientX > wr.right - 14) return;
            active = true;
            moved = false;
            startX = ev.clientX;
            startY = ev.clientY;
            const scEl = scrollHostOf();
            startScrollY = scEl ? scEl.scrollTop : 0;
            additive = !!(ev.ctrlKey || ev.metaKey);
            baseSel = new Set((typeof opts.getSelected === "function" ? opts.getSelected() : []) || []);
            window.addEventListener("pointermove", onMove);
            window.addEventListener("pointerup", onUp);
            window.addEventListener("pointercancel", onUp);
        });
    }

    // ============================================================ 第三视图：Finder 风格多级分栏视图 (Miller Columns)
    const COL = {
        rootKey: "",
        cols: [],          // [{ key, id, title, items, loading, error, selectedId, page, total }]
        activeCol: 0,
        preview: null,     // { colIdx, item, info, loading, error }
        reloadSeq: 0,
        previewSeq: 0,
        aborts: new Map(),
        previewAbort: null,
        navTimer: 0,       // ↑/↓ 连续移动时延迟加载子目录 / 预览的定时器
        bridge: null,
    };
    const COL_NAV_DELAY = 140;

    function clearNavTimer() {
        if (COL.navTimer) { clearTimeout(COL.navTimer); COL.navTimer = 0; }
    }

    // 丢弃 ci 之后的分栏与预览，并中止它们尚未完成的请求
    function truncateAfter(ci) {
        clearNavTimer();
        Array.from(COL.aborts.keys()).forEach((i) => {
            if (i <= ci) return;
            try { COL.aborts.get(i).abort(); } catch (_) {}
            COL.aborts.delete(i);
        });
        if (COL.previewAbort) { try { COL.previewAbort.abort(); } catch (_) {} COL.previewAbort = null; }
        COL.previewSeq++;
        COL.preview = null;
        COL.cols = COL.cols.slice(0, ci + 1);
        COL.activeCol = Math.max(0, Math.min(COL.activeCol, COL.cols.length - 1));
    }

    function resetColumns() {
        truncateAfter(-1);
        COL.reloadSeq++;
        COL.rootKey = "";
    }

    // 某栏数据更新后校正其后的展开链：选中项仍在则同步最新名称，已消失则截断
    function refreshChain(ci) {
        const col = COL.cols[ci];
        if (!col || !col.selectedId) return;
        const hit = col.items.find((x) => x.id === col.selectedId);
        if (!hit) {
            col.selectedId = "";
            truncateAfter(ci);
            return;
        }
        const next = COL.cols[ci + 1];
        if (next && next.id === hit.id) { next.dirItem = hit; next.title = hit.name; }
        if (COL.preview && COL.preview.colIdx === ci && COL.preview.item.id === hit.id) COL.preview.item = hit;
    }

    function colFilterKw() {
        const br = COL.bridge;
        return (br && br.getFilter) ? String(br.getFilter() || "").trim().toLowerCase() : "";
    }

    // 某栏当前实际显示的条目（第 0 栏受本地筛选影响）
    function colVisibleItems(ci) {
        const col = COL.cols[ci];
        if (!col) return [];
        const kw = ci === 0 ? colFilterKw() : "";
        return kw ? col.items.filter((x) => COL.bridge.matchName(x.name, kw)) : col.items;
    }

    function activeColumnItems() {
        const col = COL.cols[COL.activeCol];
        return (!col || col.loading || col.error) ? [] : colVisibleItems(COL.activeCol).slice();
    }

    // 全部已打开分栏的条目；visibleOnly 时剔除被本地筛选隐藏的项
    function openColumnItems(visibleOnly) {
        return COL.cols.flatMap((c, ci) => (visibleOnly ? colVisibleItems(ci) : c.items));
    }

    function notifyColumnsChanged() {
        if (COL.bridge && COL.bridge.onColumnsChanged) COL.bridge.onColumnsChanged();
    }

    // 主目录加载失败 / 未配置等提示：清空全部分栏，避免对旧内容误操作
    function renderColumnsMessage(html) {
        resetColumns();
        const strip = $("#drvColsStrip");
        if (strip) strip.innerHTML = `<div class="vc-state vc-msg">${html}</div>`;
    }

    function syncColumnsRoot(bridge, rootInfo) {
        COL.bridge = bridge;
        const rk = String(rootInfo.key || "");
        const items = Array.isArray(rootInfo.items) ? rootInfo.items.slice() : [];
        if (COL.rootKey !== rk || !COL.cols.length) {
            resetColumns();
            COL.rootKey = rk;
            COL.cols = [{
                id: rootInfo.id || "0",
                title: rootInfo.title || "当前目录",
                items,
                loading: !!rootInfo.loading,
                selectedId: "",
                total: Number(rootInfo.total || items.length),
            }];
            const hit = rootInfo.focusFid ? items.find((x) => x.id === rootInfo.focusFid) : null;
            if (hit) {
                COL.cols[0].selectedId = hit.id;
                if (!hit.is_dir) { loadColPreview(0, hit); return; }
            }
        } else if (rootInfo.loading) {
            // 同一目录重新拉取：保留旧内容与展开链，等新数据到达后原地替换
            COL.cols[0].loading = true;
        } else {
            // 原地刷新第 0 栏数据，尽量保留后续展开链
            const c0 = COL.cols[0];
            c0.title = rootInfo.title || c0.title;
            c0.items = items;
            c0.loading = false;
            c0.error = rootInfo.error || "";
            c0.total = Number(rootInfo.total || items.length);
            refreshChain(0);
        }
        renderColumnsDom();
    }

    async function openChildColumn(colIdx, dirItem) {
        if (!COL.bridge || !dirItem || !dirItem.is_dir) return;
        truncateAfter(colIdx);
        COL.cols[colIdx].selectedId = dirItem.id;
        COL.activeCol = colIdx;
        COL.cols.push({
            id: dirItem.id,
            title: dirItem.name,
            dirItem,
            items: [],
            loading: true,
            error: "",
            selectedId: "",
            total: 0,
        });
        renderColumnsDom();
        scrollColsToEnd();
        if (await loadColumnData(colIdx + 1)) scrollColsToEnd();
    }

    // 拉取某一深层栏的数据；目标栏在等待期间被替换或截断时丢弃结果
    async function loadColumnData(ci) {
        const target = COL.cols[ci];
        if (!COL.bridge || !target || !target.dirItem) return false;
        const prev = COL.aborts.get(ci);
        if (prev) { try { prev.abort(); } catch (_) {} }
        const ac = new AbortController();
        COL.aborts.set(ci, ac);
        const isStale = () => COL.cols[ci] !== target || COL.aborts.get(ci) !== ac;
        try {
            const res = await COL.bridge.fetchDir(target.dirItem, ac.signal);
            if (isStale()) return false;
            target.items = Array.isArray(res.items) ? res.items : [];
            target.total = Number(res.total != null ? res.total : target.items.length);
            target.hasMore = !!res.hasMore;
            target.error = "";
            refreshChain(ci);
        } catch (e) {
            if (isStale()) return false;
            target.items = [];
            target.total = 0;
            target.hasMore = false;
            target.selectedId = "";
            target.error = (e && e.message) ? e.message : "加载失败";
            truncateAfter(ci);
        }
        target.loading = false;
        COL.aborts.delete(ci);
        renderColumnsDom();
        notifyColumnsChanged();
        return true;
    }

    // 写操作或手动刷新后，由浅入深静默重拉全部深层栏
    async function reloadColumns() {
        const my = ++COL.reloadSeq;
        for (let ci = 1; ci < COL.cols.length; ci++) {
            await loadColumnData(ci);
            if (my !== COL.reloadSeq) return;
        }
    }

    async function loadColPreview(colIdx, item) {
        if (!COL.bridge || !item) return;
        truncateAfter(colIdx);
        COL.cols[colIdx].selectedId = item.id;
        COL.activeCol = colIdx;

        const ac = new AbortController();
        COL.previewAbort = ac;
        const mySeq = ++COL.previewSeq;
        COL.preview = { colIdx, item, info: null, loading: true, error: "" };
        renderColumnsDom();
        scrollColsToEnd();

        try {
            const info = await COL.bridge.fetchInfo(item, ac.signal);
            if (mySeq !== COL.previewSeq || !COL.preview || COL.preview.item.id !== item.id) return;
            COL.preview.info = info || null;
            COL.preview.loading = false;
            renderColumnsDom();
        } catch (e) {
            if (e && e.name === "AbortError") return;
            if (mySeq !== COL.previewSeq || !COL.preview) return;
            COL.preview.loading = false;
            COL.preview.error = (e && e.message) || "";
            renderColumnsDom();
        }
    }

    function scrollColsToEnd() {
        const wrap = $("#drvColsWrap");
        if (!wrap) return;
        requestAnimationFrame(() => {
            wrap.scrollTo({ left: wrap.scrollWidth, behavior: "smooth" });
        });
    }

    function renderColumnsDom() {
        const strip = $("#drvColsStrip");
        if (!strip || !COL.bridge) return;
        const br = COL.bridge;
        const kw = colFilterKw();
        const wrap = $("#drvColsWrap");
        const keepLeft = wrap ? wrap.scrollLeft : 0;
        const keepTop = new Map($$("[data-vckey]", strip).map((el) => [el.dataset.vckey, el.scrollTop]));

        const colHtml = (col, ci) => {
            const list = colVisibleItems(ci);
            const isAct = ci === COL.activeCol;
            let body = "";
            if (col.loading && !col.items.length) {
                body = `<div class="vc-state">加载中…</div>`;
            } else if (col.error) {
                body = `<div class="vc-state err">${esc(col.error)}<button type="button" class="btn btn-ghost btn-xs" data-vcretry="${ci}">重试</button></div>`;
            } else if (!list.length) {
                body = `<div class="vc-state">${ci === 0 && kw ? "无匹配项" : "空文件夹"}</div>`;
            } else {
                body = list.map((it) => {
                    const isSel = col.selectedId === it.id;
                    const isMulti = br.isSelected && br.isSelected(it.id);
                    const isTop = Number(it.is_top || 0) === 1;
                    const hdDual = window.HubDrive && window.HubDrive.dual;
                    const stC = hdDual && hdDual.state ? hdDual.state() : null;
                    const is115Col = !!(stC && stC.src && (stC.src.kind === "115" || stC.src.kind === "p115"));
                    const starHtml = (is115Col && hdDual && hdDual.starBtnHtml)
                        ? hdDual.starBtnHtml(it, true, false)
                        : "";
                    const arrow = it.is_dir ? `<span class="vc-arr">${ic("chevron")}</span>` : `<span class="vc-sz">${it.size > 0 ? esc(fmtBytes(it.size)) : ""}</span>`;
                    return `<div class="vc-row ${isSel ? "on" : ""} ${isMulti ? "msel" : ""}" data-vccol="${ci}" data-vcfid="${esc(it.id)}" title="${esc(it.name)}">
                        ${br.itemIcon(it)}
                        <span class="vc-name">${esc(it.name)}</span>
                        ${starHtml}${isTop ? '<span class="drv-tag top">↑</span>' : ""}
                        ${arrow}
                    </div>`;
                }).join("");
                if (col.hasMore || col.total > col.items.length) {
                    const cntTxt = ci === 0
                        ? `本页 ${fmtNum(col.items.length)} 项，共 ${fmtNum(col.total)} 项`
                        : `已显示前 ${fmtNum(col.items.length)}${col.total > col.items.length ? ` / ${fmtNum(col.total)}` : ""} 项`;
                    body += `<div class="vc-more">${cntTxt}${ci > 0 && col.dirItem ? `<button type="button" class="btn btn-ghost btn-xs" data-vcenter="${ci}">进入查看全部</button>` : ""}</div>`;
                }
            }
            const headBtn = ci > 0 && col.dirItem
                ? `<button type="button" class="vc-head-go" data-vcenter="${ci}" title="将此目录设为当前根目录">进入</button>`
                : "";
            return `<div class="vc-col ${isAct ? "active" : ""}" data-vccolidx="${ci}">
                <div class="vc-col-h">
                    <span class="vc-col-title" title="${esc(col.title)}">${esc(col.title)}</span>
                    <span class="vc-col-cnt">${col.loading ? "…" : fmtNum(list.length)}</span>
                    ${headBtn}
                </div>
                <div class="vc-col-body" data-vckey="${esc(`${ci}:${col.id}`)}">${body}</div>
            </div>`;
        };

        let previewHtml = "";
        if (COL.preview && COL.preview.item) {
            const p = COL.preview;
            const it = p.item;
            const info = p.info || {};
            const typeLbl = br.itemTypeLabel ? br.itemTypeLabel(it) : "";
            const sha1 = info.sha1 || it.sha1 || "";
            const pc = info.pickcode || it.pickcode || "";
            const dur = fmtDuration(info.play_long || it.play_long);
            const canDl = !it.is_native_doc;
            const canMedia = br.isMediaProbeable && br.isMediaProbeable(it);
            const canWrite = br.canWrite ? br.canWrite() : false;
            const metaRows = [
                ["类型", typeLbl || "文件"],
                ["大小", it.size > 0 ? fmtBytes(it.size) : "—"],
                ...(dur ? [["时长", dur]] : []),
                ["修改时间", fmtShortTs(info.mtime || it.mtime)],
                ...(pc ? [["Pickcode", pc]] : []),
                ...(sha1 ? [["SHA-1", sha1.slice(0, 12) + "…"]] : []),
            ];
            previewHtml = `<div class="vc-col vc-preview-col">
                <div class="vc-col-h"><span class="vc-col-title">文件预览</span></div>
                <div class="vc-preview-body" data-vckey="${esc(`pv:${it.id}`)}">
                    <div class="vc-pv-icon">${bigIconHtml(it)}</div>
                    <div class="vc-pv-name" title="${esc(it.name)}">${esc(it.name)}</div>
                    <div class="vc-pv-sub">${esc(typeLbl)}${it.size > 0 ? " · " + esc(fmtBytes(it.size)) : ""}</div>
                    <div class="vc-pv-acts">
                        ${canDl ? `<button type="button" class="btn btn-primary btn-xs" data-vcpvact="download">${ic("download")}下载</button>` : ""}
                        ${canMedia ? `<button type="button" class="btn btn-ghost btn-xs" data-vcpvact="mediainfo">${ic("film")}媒体信息</button>` : ""}
                        ${canWrite ? `<button type="button" class="btn btn-ghost btn-xs" data-vcpvact="move">${ic("move")}移动</button>` : ""}
                        <button type="button" class="btn btn-ghost btn-xs" data-vcpvact="copy">${ic("copy")}复制</button>
                        ${canWrite ? `<button type="button" class="btn btn-ghost btn-xs" data-vcpvact="rename">${ic("edit")}重命名</button>` : ""}
                        ${canWrite ? `<button type="button" class="btn btn-soft-danger btn-xs" data-vcpvact="delete">${ic("trash")}删除</button>` : ""}
                    </div>
                    <div class="vc-pv-meta">
                        ${metaRows.map(([k, v]) => `<div class="vc-pv-row"><span>${esc(k)}</span><b class="mono">${esc(v)}</b></div>`).join("")}
                        ${p.loading ? '<div class="hint" style="margin-top:6px">正在读取扩展属性…</div>' : ""}
                    </div>
                </div>
            </div>`;
        }

        strip.innerHTML = COL.cols.map(colHtml).join("") + previewHtml;
        // 重建后恢复各栏纵向与整体横向滚动位置
        $$("[data-vckey]", strip).forEach((el) => {
            const top = keepTop.get(el.dataset.vckey);
            if (top) el.scrollTop = top;
        });
        if (wrap && wrap.scrollLeft !== keepLeft) wrap.scrollLeft = keepLeft;
    }

    // 原地同步多选高亮，不重建分栏
    function syncColumnsSelection() {
        const br = COL.bridge;
        if (!br || !br.isSelected) return;
        $$("#drvColsStrip .vc-row[data-vcfid]").forEach((el) => {
            el.classList.toggle("msel", !!br.isSelected(el.dataset.vcfid));
        });
    }

    function loadColTarget(ci, it) {
        if (it.is_dir) openChildColumn(ci, it);
        else loadColPreview(ci, it);
    }

    function selectColRow(ci, fid, opts) {
        opts = opts || {};
        const col = COL.cols[ci];
        if (!col) return;
        const it = col.items.find((x) => x.id === fid);
        if (!it) return;
        const multi = !!(opts.ctrlKey || opts.shiftKey);
        const next = COL.cols[ci + 1];
        // 目标已展开 / 已预览时不重复请求；重复点击也不重建 DOM，保证双击能正常触发
        const already = !multi && !opts.noLoad && col.selectedId === it.id && (it.is_dir
            ? !!(next && next.id === it.id && !next.error)
            : !!(COL.preview && COL.preview.colIdx === ci && COL.preview.item.id === it.id));
        const dirty = COL.activeCol !== ci || (it.is_dir && (COL.cols.length > ci + 2 || !!(next && next.selectedId)));
        col.selectedId = it.id;
        COL.activeCol = ci;
        if (already) {
            clearNavTimer();
            if (dirty) {
                if (it.is_dir) { truncateAfter(ci + 1); next.selectedId = ""; }
                renderColumnsDom();
            }
        } else {
            truncateAfter(ci);
            if (multi || opts.defer || opts.noLoad) renderColumnsDom();
        }
        if (COL.bridge && COL.bridge.onSelect) COL.bridge.onSelect(ci, it, opts);
        if (already || multi || opts.noLoad) return;
        if (opts.defer) {
            COL.navTimer = setTimeout(() => {
                COL.navTimer = 0;
                if (COL.cols[ci] === col && col.selectedId === it.id) loadColTarget(ci, it);
            }, COL_NAV_DELAY);
        } else {
            loadColTarget(ci, it);
        }
    }

    function handleColKeydown(ev) {
        const k = ev.key;
        const isArrow = ["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"].includes(k);
        if (!isArrow && k !== "Enter") return false;
        // 方向键在分栏视图中一律由本函数消费，不得落入列表模式的展开 / 收起逻辑
        const ci = COL.activeCol;
        const col = COL.cols[ci];
        if (!col || ev.altKey || ev.ctrlKey || ev.metaKey) return isArrow;
        const list = colVisibleItems(ci);

        if (k === "ArrowDown" || k === "ArrowUp") {
            if (!list.length) return true;
            ev.preventDefault();
            let idx = list.findIndex((x) => x.id === col.selectedId);
            if (idx < 0) idx = k === "ArrowDown" ? 0 : list.length - 1;
            else idx = Math.max(0, Math.min(list.length - 1, idx + (k === "ArrowDown" ? 1 : -1)));
            selectColRow(ci, list[idx].id, { defer: true });
            const el = $(`#drvColsStrip .vc-row[data-vccol="${ci}"][data-vcfid="${CSS.escape(list[idx].id)}"]`);
            if (el) el.scrollIntoView({ block: "nearest", inline: "nearest" });
            return true;
        }
        if (k === "ArrowRight") {
            ev.preventDefault();
            const next = COL.cols[ci + 1];
            const cur = col.items.find((x) => x.id === col.selectedId);
            if (next && !next.loading && next.items.length) selectColRow(ci + 1, next.items[0].id, { defer: true });
            else if (!next && cur && cur.is_dir) openChildColumn(ci, cur);
            return true;
        }
        if (k === "ArrowLeft") {
            ev.preventDefault();
            if (ci > 0) {
                // 返回父栏：收起更深的栏，并立即把焦点同步到父栏选中的文件夹，保证 F2 / Delete 作用于高亮项
                const parent = COL.cols[ci - 1];
                const cur = parent.items.find((x) => x.id === parent.selectedId);
                truncateAfter(ci);
                col.selectedId = "";
                COL.activeCol = ci - 1;
                if (cur && COL.bridge && COL.bridge.onSelect) COL.bridge.onSelect(ci - 1, cur, {});
                renderColumnsDom();
            }
            return true;
        }
        if (k === "Enter") {
            const curIt = list.find((x) => x.id === col.selectedId);
            if (curIt && curIt.is_dir && COL.bridge && COL.bridge.enterDirItem) {
                ev.preventDefault();
                COL.bridge.enterDirItem(curIt, buildColAncestors(ci));
                return true;
            }
        }
        return false;
    }

    function buildColAncestors(ci) {
        const out = [];
        for (let i = 1; i <= ci; i++) {
            const c = COL.cols[i];
            if (c && c.dirItem) out.push({ cid: c.dirItem.id, name: c.dirItem.name });
        }
        return out;
    }

    function bindColumnsEvents() {
        const strip = $("#drvColsStrip");
        if (!strip || strip.dataset.vcBound === "1") return;
        strip.dataset.vcBound = "1";
        strip.addEventListener("click", (ev) => {
            const retry = ev.target.closest("button[data-vcretry]");
            if (retry) {
                const ci = Number(retry.dataset.vcretry);
                const c = COL.cols[ci];
                if (c && c.dirItem && ci > 0) openChildColumn(ci - 1, c.dirItem);
                else if (ci === 0 && COL.bridge && COL.bridge.retryRoot) COL.bridge.retryRoot();
                return;
            }
            const ent = ev.target.closest("button[data-vcenter]");
            if (ent) {
                const ci = Number(ent.dataset.vcenter);
                const c = COL.cols[ci];
                if (c && c.dirItem && COL.bridge && COL.bridge.enterDirItem) {
                    COL.bridge.enterDirItem(c.dirItem, buildColAncestors(ci - 1));
                }
                return;
            }
            const pvAct = ev.target.closest("button[data-vcpvact]");
            if (pvAct && COL.preview && COL.preview.item && COL.bridge && COL.bridge.runPreviewAction) {
                COL.bridge.runPreviewAction(pvAct.dataset.vcpvact, COL.preview.item);
                return;
            }
            const stBtn = ev.target.closest("[data-drvstar]");
            if (stBtn) {
                ev.stopPropagation();
                if (ev.detail > 1) return;
                const r0 = stBtn.closest(".vc-row[data-vcfid]");
                const col0 = r0 && COL.cols[Number(r0.dataset.vccol)];
                const it0 = col0 && col0.items.find((x) => x.id === stBtn.dataset.drvstar);
                const hdDual = window.HubDrive && window.HubDrive.dual;
                if (it0 && hdDual && hdDual.toggleStarForProvider) {
                    const stC = hdDual.state ? hdDual.state() : null;
                    hdDual.toggleStarForProvider(stC && stC.src, [it0]);
                }
                return;
            }
            const row = ev.target.closest(".vc-row[data-vcfid]");
            if (!row) return;
            const ci = Number(row.dataset.vccol);
            const fid = row.dataset.vcfid;
            selectColRow(ci, fid, { ctrlKey: ev.ctrlKey || ev.metaKey, shiftKey: ev.shiftKey });
        });
        strip.addEventListener("dblclick", (ev) => {
            if (ev.target.closest("[data-drvstar]")) { ev.stopPropagation(); return; }
            const row = ev.target.closest(".vc-row[data-vcfid]");
            if (!row) return;
            const ci = Number(row.dataset.vccol);
            const col = COL.cols[ci];
            const it = col && col.items.find((x) => x.id === row.dataset.vcfid);
            if (it && it.is_dir && COL.bridge && COL.bridge.enterDirItem) {
                COL.bridge.enterDirItem(it, buildColAncestors(ci));
            }
        });
        strip.addEventListener("contextmenu", (ev) => {
            if (ev.target.closest("[data-drvstar]")) { ev.stopPropagation(); return; }
            const row = ev.target.closest(".vc-row[data-vcfid]");
            if (!row) return;
            ev.preventDefault();
            const ci = Number(row.dataset.vccol);
            const col = COL.cols[ci];
            const it = col && col.items.find((x) => x.id === row.dataset.vcfid);
            if (!it || !COL.bridge) return;
            ev.stopPropagation();
            // 右键已多选的条目时保留多选，否则先把高亮与焦点移到该条目（不触发加载）
            if (!COL.bridge.isSelected(it.id)) selectColRow(ci, it.id, { noLoad: true });
            COL.bridge.openItemCtx(it, ev.clientX, ev.clientY);
        });
    }

    // ============================================================ 四大特殊视图网格渲染器
    function renderRecycleGrid(wrapEl, opts) {
        if (!wrapEl) return;
        const { rows, emptyMsg, selected, canWrite, size, fmtTime } = opts;
        wrapEl.dataset.vsize = normSize(size);
        if (!rows.length) {
            wrapEl.innerHTML = `<div class="vg-empty">${esc(emptyMsg || "回收站是空的")}</div>`;
            return;
        }
        const disAttr = canWrite ? "" : "disabled";
        wrapEl.innerHTML = `<div class="vg-grid sp-grid">${rows.map((it) => {
            const id = String(it.id || "");
            const checked = selected.has(id);
            const cid = String(it.cid || "");
            const originLabel = it.parent_name || (cid === "0" ? "根目录" : (cid ? `目录 ${cid}` : "—"));
            const sizeTxt = it.is_dir ? "" : fmtBytes(it.size);
            const timeTxt = fmtTime ? fmtTime(it.dtime) : fmtGridDate(it.dtime);
            const thumb = (!it.is_dir && it.thumb) ? String(it.thumb) : "";
            return `<div class="vg-card sp-card ${checked ? "sel" : ""}" data-rbid="${esc(id)}" title="${esc(it.name || "")}">
                <label class="vg-chk-wrap"><input type="checkbox" data-rbchk ${checked ? "checked" : ""}></label>
                ${bigIconHtml(it, { thumbUrl: thumb })}
                <div class="vg-name">${esc(it.name || "")}</div>
                <div class="vg-meta">${esc(sizeTxt ? `${sizeTxt} · ${timeTxt}` : timeTxt)}</div>
                <div class="sp-origin">${cid
                    ? `<button class="rb-origin-link sp-origin-btn" type="button" data-rborigin="${esc(cid)}" title="跳转到原位置：${esc(originLabel)}">${ic("folder")}<span>${esc(originLabel)}</span></button>`
                    : `<span class="rb-origin-muted">${esc(originLabel)}</span>`}</div>
                <div class="vg-hover-bar sp-hover-bar">
                    <button type="button" class="vg-qbtn" data-rbact="revert" data-rbid="${esc(id)}" ${disAttr} title="还原">${ic("restore")}</button>
                    <button type="button" class="vg-qbtn danger" data-rbact="delete" data-rbid="${esc(id)}" ${disAttr} title="彻底删除">${ic("trash")}</button>
                </div>
            </div>`;
        }).join("")}</div>`;
    }

    function renderOfflineGrid(wrapEl, opts) {
        if (!wrapEl) return;
        const { entries, emptyMsg, selected, size, fmtTime } = opts;
        wrapEl.dataset.vsize = normSize(size);
        if (!entries.length) {
            wrapEl.innerHTML = `<div class="vg-empty">${esc(emptyMsg || "暂无云下载任务")}</div>`;
            return;
        }
        wrapEl.innerHTML = `<div class="vg-grid sp-grid sp-grid-wide">${entries.map(({ t, idx }) => {
            const checked = !!(t.info_hash && selected.has(t.info_hash));
            let statusHtml = "";
            if (t.status === 2) {
                statusHtml = `<span class="off-status-ok">${ic("checkc")}<span>下载成功</span></span>`;
            } else if (t.status === -1) {
                statusHtml = `<span class="off-status-fail" title="${esc(t.reason || "下载失败")}">${ic("ban")}<span>下载失败</span></span>`;
            } else {
                const pct = Math.max(0, Math.min(100, Math.floor(Number(t.percent || 0))));
                const lbl = t.status === 0 && pct === 0 ? "分配中" : `${pct}%`;
                statusHtml = `<div class="off-prog-wrap"><span class="off-prog-bar"><i style="width:${pct}%"></i></span><span class="off-prog-pct">${esc(lbl)}</span></div>`;
            }
            const canView = !!(t.wp_path_id && t.wp_path_id !== "0");
            const canCopy = !!t.url;
            const metaParts = [];
            if (t.size > 0) metaParts.push(fmtBytes(t.size));
            if (t.add_time > 0) metaParts.push(fmtTime ? fmtTime(t.add_time) : fmtGridDate(t.add_time));
            return `<div class="vg-card sp-card sp-off-card ${checked ? "sel" : ""}" data-offhash="${esc(t.info_hash || "")}" title="${esc(t.name || "")}">
                <label class="vg-chk-wrap"><input type="checkbox" data-offchk="${esc(t.info_hash || "")}" ${checked ? "checked" : ""} ${t.info_hash ? "" : "disabled"}></label>
                ${bigIconHtml({ is_dir: !!t.is_dir, name: t.name })}
                <div class="vg-name">${esc(t.name || "")}</div>
                <div class="vg-meta">${esc(metaParts.join(" · ") || "—")}</div>
                <div class="sp-status-row">${statusHtml}</div>
                <div class="vg-hover-bar sp-hover-bar">
                    ${canView ? `<button type="button" class="vg-qbtn" data-offact="view" data-idx="${idx}" title="在云盘中查看">${ic("folder")}</button>` : ""}
                    ${canCopy ? `<button type="button" class="vg-qbtn" data-offact="copy" data-idx="${idx}" title="复制下载链接">${ic("copy")}</button>` : ""}
                    <button type="button" class="vg-qbtn danger" data-offact="del" data-idx="${idx}" title="删除任务记录">${ic("trash")}</button>
                </div>
            </div>`;
        }).join("")}</div>`;
    }

    function renderShareGrid(wrapEl, opts) {
        if (!wrapEl) return;
        const { entries, emptyMsg, selected, size, shareStateHtml, fmtYmd } = opts;
        wrapEl.dataset.vsize = normSize(size);
        if (!entries.length) {
            wrapEl.innerHTML = `<div class="vg-empty">${esc(emptyMsg || "暂无我的分享记录")}</div>`;
            return;
        }
        wrapEl.innerHTML = `<div class="vg-grid sp-grid sp-grid-wide">${entries.map(({ it, idx }) => {
            const isOk = Number(it.state) === 1;
            const checked = !!(it.share_code && selected.has(it.share_code));
            const recvTxt = it.receive_limit > 0
                ? `${fmtNum(it.receive_count)}/${fmtNum(it.receive_limit)} 次`
                : `${fmtNum(it.receive_count)} 次`;
            const expTxt = (Number(it.expire_time) < 0 || String(it.duration) === "-1")
                ? "长期"
                : (fmtYmd ? fmtYmd(it.expire_time) : fmtGridDate(it.expire_time));
            const skipOn = Number(it.skip_login_state) === 1;
            return `<div class="vg-card sp-card sp-sh-card ${checked ? "sel" : ""}" data-shcode="${esc(it.share_code || "")}" title="${esc(it.title || it.share_code || "")}">
                <label class="vg-chk-wrap"><input type="checkbox" data-shchk="${esc(it.share_code || "")}" ${checked ? "checked" : ""} ${it.share_code ? "" : "disabled"}></label>
                <div class="vg-badges">${skipOn ? '<span class="vg-badge emby" title="已开启免登录下载">免登</span>' : ""}</div>
                ${bigIconHtml({ is_dir: !!it.is_dir, name: it.title || "" })}
                <button class="vg-name vg-name-btn" type="button" data-shact="detail" data-idx="${idx}">${esc(it.title || it.share_code || "")}</button>
                <div class="vg-meta">${esc(it.size > 0 ? `${fmtBytes(it.size)} · ${recvTxt}` : recvTxt)}</div>
                <div class="sp-status-row">${shareStateHtml ? shareStateHtml(it) : ""}<span class="hint mono" style="font-size:11px">${esc(expTxt)}</span></div>
                <div class="vg-hover-bar sp-hover-bar">
                    <button type="button" class="vg-qbtn" data-shact="detail" data-idx="${idx}" title="查看分享详情">${ic("info")}</button>
                    <button type="button" class="vg-qbtn" data-shact="copy" data-idx="${idx}" title="复制分享链接与访问码">${ic("copy")}</button>
                    ${isOk ? `<button type="button" class="vg-qbtn danger" data-shact="cancel" data-idx="${idx}" title="取消分享">${ic("trash")}</button>` : ""}
                </div>
            </div>`;
        }).join("")}</div>`;
    }

    function renderReceivedGrid(wrapEl, opts) {
        if (!wrapEl) return;
        const { entries, emptyMsg, selected, focusId, insOpen, size, fmtYmd } = opts;
        wrapEl.dataset.vsize = normSize(size);
        if (!entries.length) {
            wrapEl.innerHTML = `<div class="vg-empty">${esc(emptyMsg || "暂无最近接收记录")}</div>`;
            return;
        }
        wrapEl.innerHTML = `<div class="vg-grid sp-grid sp-grid-wide">${entries.map(({ it, idx }) => {
            const checked = !!(it.id && selected.has(it.id));
            const focused = !!(insOpen && it.id && focusId === it.id);
            const ok = Number(it.state) === 1;
            const dateTxt = it.create_time > 0 ? (fmtYmd ? fmtYmd(it.create_time) : fmtGridDate(it.create_time)) : "—";
            const meta = it.size > 0 ? `${fmtBytes(it.size)} · ${dateTxt}` : dateTxt;
            const canJumpParent = !!(it.parent_id && it.parent_id !== "0");
            const targetCid = (it.is_dir && it.file_id && it.file_id !== "0") ? it.file_id : (it.parent_id || "");
            return `<div class="vg-card sp-card sp-rc-card ${checked ? "sel" : ""} ${focused ? "focus" : ""}" data-rcrow="${idx}" data-rcid="${esc(it.id || "")}" title="${esc(it.name || "")}">
                <label class="vg-chk-wrap"><input type="checkbox" data-rcchk="${esc(it.id || "")}" ${checked ? "checked" : ""} ${it.id ? "" : "disabled"}></label>
                <div class="vg-badges">${ok ? "" : '<span class="vg-badge lock">失效</span>'}</div>
                ${bigIconHtml({ is_dir: !!it.is_dir, name: it.name || "" }, { multiDir: it.file_category === 2 })}
                ${targetCid
                    ? `<button class="vg-name vg-name-btn" type="button" data-rcact="open" data-idx="${idx}">${esc(it.name || "")}</button>`
                    : `<div class="vg-name">${esc(it.name || "")}</div>`}
                <div class="vg-meta">${esc(meta)}</div>
                <div class="sp-origin">${canJumpParent
                    ? `<button class="rb-origin-link sp-origin-btn" type="button" data-rcact="loc" data-idx="${idx}" title="打开所在目录：${esc(it.parent_name || it.parent_id)}">${ic("folder")}<span>${esc(it.parent_name || "目录 " + it.parent_id)}</span></button>`
                    : `<span class="rb-origin-muted">${esc(it.parent_name || "—")}</span>`}</div>
                <div class="vg-hover-bar sp-hover-bar">
                    <button type="button" class="vg-qbtn" data-rcact="info" data-idx="${idx}" title="右侧属性详情">${ic("info")}</button>
                    <button type="button" class="vg-qbtn danger" data-rcact="del" data-idx="${idx}" title="删除历史记录">${ic("trash")}</button>
                </div>
            </div>`;
        }).join("")}</div>`;
    }

    window.HubViews = {
        GRID_SIZES,
        SIZE_LABELS,
        normMode,
        normSize,
        stepGridSize,
        fmtGridDate,
        bigIconHtml,
        thumbUrlOf,
        mountThumbs,
        resetThumbs,
        getSpecialMode,
        setSpecialMode,
        getSpecialSize,
        setSpecialSize,
        syncViewBar,
        openViewOptsPopover,
        closeViewPop,
        renderDriveGrid,
        renderedGridItems,
        gridStatText,
        renderGridSkeleton,
        gridVerticalIndex,
        scrollGridToFid,
        destroyGridVirtual,
        syncGridSelection,
        bindWheelZoom,
        bindMarquee,
        syncColumnsRoot,
        resetColumns,
        reloadColumns,
        renderColumnsMessage,
        syncColumnsSelection,
        activeColumnItems,
        openColumnItems,
        handleColKeydown,
        bindColumnsEvents,
        renderRecycleGrid,
        renderOfflineGrid,
        renderShareGrid,
        renderReceivedGrid,
    };
})();
