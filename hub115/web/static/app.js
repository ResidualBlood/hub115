/* hub115 管理面板前端（原生 JS，零依赖） */
(function () {
    "use strict";

    // ============================================================ 工具
    const $ = (s, el) => (el || document).querySelector(s);
    const $$ = (s, el) => Array.from((el || document).querySelectorAll(s));
    const ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
    const esc = (s) => String(s === null || s === undefined ? "" : s).replace(/[&<>"']/g, (c) => ESC[c]);

    async function copyText(text, sourceEl) {
        const val = String(text ?? "");
        if (!val) return false;
        if (navigator.clipboard && window.isSecureContext) {
            try {
                await navigator.clipboard.writeText(val);
                return true;
            } catch (_) {}
        }
        // 非 HTTPS（如局域网 IP 访问）或权限受限时，使用选中 + execCommand 兜底
        try {
            if (sourceEl && typeof sourceEl.select === "function") {
                sourceEl.focus();
                sourceEl.select();
                if (typeof sourceEl.setSelectionRange === "function") {
                    sourceEl.setSelectionRange(0, val.length);
                }
                if (document.execCommand("copy")) return true;
            }
        } catch (_) {}
        try {
            const ta = document.createElement("textarea");
            ta.value = val;
            ta.setAttribute("readonly", "");
            ta.style.cssText = "position:fixed;top:-9999px;left:-9999px;opacity:0;font-size:16px";
            const host = (sourceEl && sourceEl.parentElement) || document.body;
            host.appendChild(ta);
            ta.focus();
            ta.select();
            ta.setSelectionRange(0, val.length);
            const ok = document.execCommand("copy");
            host.removeChild(ta);
            if (ok) return true;
        } catch (_) {}
        try {
            if (sourceEl && typeof sourceEl.select === "function") {
                sourceEl.focus();
                sourceEl.select();
            }
        } catch (_) {}
        return false;
    }

    const ICONS = {
        chevron: '<path d="m9 18 6-6-6-6"/>',
        grid: '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/>',
        folders: '<path d="M20 17a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2h-3.9a2 2 0 0 1-1.69-.9l-.81-1.2a2 2 0 0 0-1.67-.9H8a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2Z"/><path d="M2 8v11a2 2 0 0 0 2 2h14"/>',
        folder: '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/>',
        folder_photo: '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/><circle cx="9.2" cy="11.2" r="1.1"/><path d="m7.2 17 3-3 2.1 2.1 1.7-1.7 2.8 2.6"/>',
        folder_cloud: '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/><path d="M12 10.2v5.8"/><path d="m9.5 13.8 2.5 2.4 2.5-2.4"/>',
        folder_recv: '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/><path d="M7.5 13.8h2.5l1 1.7h2l1-1.7h2.5"/>',
        terminal: '<polyline points="4 17 10 11 4 5"/><line x1="12" x2="20" y1="19" y2="19"/>',
        file: '<path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z"/><path d="M14 2v4a2 2 0 0 0 2 2h4"/><path d="M16 13H8"/><path d="M16 17H8"/>',
        users: '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>',
        settings: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06A1.65 1.65 0 0 0 4.68 15a1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06A1.65 1.65 0 0 0 9 4.68a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06A1.65 1.65 0 0 0 19.4 9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>',
        moon: '<path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/>',
        sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>',
        logout: '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" x2="9" y1="12" y2="12"/>',
        merge: '<circle cx="18" cy="18" r="3"/><circle cx="6" cy="6" r="3"/><path d="M6 21V9a9 9 0 0 0 9 9"/><path d="M6 9v0"/>',
        menu: '<line x1="4" x2="20" y1="12" y2="12"/><line x1="4" x2="20" y1="6" y2="6"/><line x1="4" x2="20" y1="18" y2="18"/>',
        refresh: '<path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16"/><path d="M8 16H3v5"/>',
        zap: '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>',
        star: '<polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/>',
        star_fill: '<polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2" fill="currentColor"/>',
        clock: '<circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/>',
        history: '<path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M12 7v5l4 2"/>',
        eye: '<path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/>',
        play: '<polygon points="6 3 20 12 6 21 6 3"/>',
        pause: '<rect x="6" y="4" width="4" height="16" rx="1"/><rect x="14" y="4" width="4" height="16" rx="1"/>',
        list: '<line x1="8" x2="21" y1="6" y2="6"/><line x1="8" x2="21" y1="12" y2="12"/><line x1="8" x2="21" y1="18" y2="18"/><line x1="3" x2="3.01" y1="6" y2="6"/><line x1="3" x2="3.01" y1="12" y2="12"/><line x1="3" x2="3.01" y1="18" y2="18"/>',
        plus: '<path d="M5 12h14"/><path d="M12 5v14"/>',
        stop: '<rect x="6" y="6" width="12" height="12" rx="1"/>',
        trash: '<path d="M3 6h18"/><path d="M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6"/><path d="M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2v2"/>',
        trend: '<polyline points="22 7 13.5 15.5 8.5 10.5 2 17"/><polyline points="16 7 22 7 22 13"/>',
        check: '<path d="M20 6 9 17l-5-5"/>',
        link: '<path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/>',
        shield: '<path d="M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.24-2.72a1.17 1.17 0 0 1 1.52 0C14.51 3.81 17 5 19 5a1 1 0 0 1 1 1z"/>',
        tv: '<rect width="20" height="15" x="2" y="7" rx="2"/><polyline points="17 2 12 7 7 2"/>',
        key: '<circle cx="7.5" cy="15.5" r="5.5"/><path d="m21 2-9.6 9.6"/><path d="m15.5 7.5 3 3L22 7l-3-3"/>',
        server: '<rect width="20" height="8" x="2" y="2" rx="2"/><rect width="20" height="8" x="2" y="14" rx="2"/><line x1="6" x2="6.01" y1="6" y2="6"/><line x1="6" x2="6.01" y1="18" y2="18"/>',
        x: '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
        edit: '<path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4Z"/>',
        pane_single: '<rect x="3" y="4" width="18" height="16" rx="2"/><line x1="3" x2="21" y1="8.5" y2="8.5"/>',
        pane_v: '<rect x="3" y="4" width="18" height="16" rx="2"/><line x1="3" x2="21" y1="8.5" y2="8.5"/><line x1="12" x2="12" y1="8.5" y2="20"/>',
        pane_h: '<rect x="3" y="4" width="18" height="16" rx="2"/><line x1="3" x2="21" y1="8.5" y2="8.5"/><line x1="3" x2="21" y1="14.25" y2="14.25"/>',
        pane_info: '<rect x="3" y="4" width="18" height="16" rx="2"/><line x1="3" x2="21" y1="8.5" y2="8.5"/><line x1="14.5" x2="14.5" y1="8.5" y2="20"/><line x1="17" x2="18.6" y1="12" y2="12"/><line x1="17" x2="18.6" y1="15.5" y2="15.5"/>',
        flat_view: '<rect x="3" y="4" width="18" height="16" rx="2"/><line x1="3" x2="21" y1="8.5" y2="8.5"/><rect x="6" y="11" width="4.6" height="3" rx="0.6"/><rect x="13.4" y="11" width="4.6" height="3" rx="0.6"/><rect x="6" y="15.6" width="4.6" height="2" rx="0.5"/><rect x="13.4" y="15.6" width="4.6" height="2" rx="0.5"/>',
        collapse_all: '<line x1="5" x2="19" y1="5.5" y2="5.5"/><polyline points="7 14 12 9 17 14"/><polyline points="7 19 12 14 17 19"/>',
        view_list: '<line x1="8" x2="20" y1="6.5" y2="6.5"/><line x1="8" x2="20" y1="12" y2="12"/><line x1="8" x2="20" y1="17.5" y2="17.5"/><rect x="3.5" y="5.2" width="2.6" height="2.6" rx="0.6"/><rect x="3.5" y="10.7" width="2.6" height="2.6" rx="0.6"/><rect x="3.5" y="16.2" width="2.6" height="2.6" rx="0.6"/>',
        view_grid: '<rect x="3.5" y="3.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="3.5" width="7" height="7" rx="1.5"/><rect x="3.5" y="13.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="13.5" width="7" height="7" rx="1.5"/>',
        view_columns: '<rect x="3" y="4" width="18" height="16" rx="2"/><line x1="9" x2="9" y1="4" y2="20"/><line x1="15" x2="15" y1="4" y2="20"/>',
        chev_down: '<polyline points="6 9 12 15 18 9"/>',
        github: '<path d="M15 22v-4a4.8 4.8 0 0 0-1-3.5c3 0 6-2 6-5.5.08-1.25-.27-2.48-1-3.5.28-1.15.28-2.35 0-3.5 0 0-1 0-3 1.5-2.64-.5-5.36-.5-8 0C6 2 5 2 5 2c-.3 1.15-.3 2.35 0 3.5A5.403 5.403 0 0 0 4 9c0 3.5 3 5.5 6 5.5-.39.49-.68 1.05-.85 1.65-.17.6-.22 1.23-.15 1.85v4"/><path d="M9 18c-4.51 2-5-2-7-2"/>',
        swap: '<path d="m16 3 4 4-4 4"/><path d="M20 7H4"/><path d="m8 21-4-4 4-4"/><path d="M4 17h16"/>',
        hdd: '<line x1="22" x2="2" y1="12" y2="12"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/><line x1="6" x2="6.01" y1="16" y2="16"/>',
        inbox: '<polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/>',
        download: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" x2="12" y1="15" y2="3"/>',
        wand: '<path d="m21.64 3.64-1.28-1.28a1.21 1.21 0 0 0-1.72 0L2.36 18.64a1.21 1.21 0 0 0 0 1.72l1.28 1.28a1.2 1.2 0 0 0 1.72 0L21.64 5.36a1.2 1.2 0 0 0 0-1.72Z"/><path d="m14 7 3 3"/><path d="M5 6v4"/><path d="M19 14v4"/><path d="M10 2v2"/><path d="M7 8H3"/><path d="M21 16h-4"/><path d="M11 3H9"/>',
        database: '<ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M3 5v14a9 3 0 0 0 18 0V5"/><path d="M3 12a9 3 0 0 0 18 0"/>',
        upload: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" x2="12" y1="3" y2="15"/>',
        up: '<path d="m18 15-6-6-6 6"/>',
        camera: '<path d="M14.5 4h-5L7 7H4a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2h-3l-2.5-3z"/><circle cx="12" cy="13" r="3"/>',
        ban: '<circle cx="12" cy="12" r="10"/><path d="m4.9 4.9 14.2 14.2"/>',
        checkc: '<circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/>',
        cloud: '<path d="M17.5 19H9a7 7 0 1 1 6.71-9h1.79a4.5 4.5 0 1 1 0 9Z"/>',
        home: '<path d="m3 9 9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><polyline points="9 22 9 12 15 12 15 22"/>',
        search: '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
        film: '<rect width="18" height="18" x="3" y="3" rx="2"/><path d="M7 3v18M17 3v18M3 7.5h4M17 7.5h4M3 12h18M3 16.5h4M17 16.5h4"/>',
        subtitles: '<rect width="20" height="14" x="2" y="5" rx="2"/><path d="M7 15h4M15 15h2M7 11h2M13 11h4"/>',
        image: '<rect width="18" height="18" x="3" y="3" rx="2"/><circle cx="9" cy="9" r="2"/><path d="m21 15-3.086-3.086a2 2 0 0 0-2.828 0L6 21"/>',
        archive: '<rect width="20" height="5" x="2" y="3" rx="1"/><path d="M4 8v11a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8"/><path d="M10 12h4"/>',
        more: '<circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/><circle cx="5" cy="12" r="1"/>',
        move: '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/><path d="M12 10v6"/><path d="m15 13-3 3-3-3"/>',
        lock: '<rect width="18" height="11" x="3" y="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
        copy: '<rect width="14" height="14" x="8" y="8" rx="2"/><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/>',
        info: '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4"/><path d="M12 8h.01"/>',
        folder_plus: '<path d="M12 10v6"/><path d="M9 13h6"/><path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/>',
        pin: '<path d="M12 17v5"/><path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z"/>',
        compare: '<path d="M18 21V8a2 2 0 0 0-2-2h-5"/><path d="m14 3-3 3 3 3"/><path d="M6 3v13a2 2 0 0 0 2 2h5"/><path d="m10 21 3-3-3-3"/>',
        keyboard: '<rect width="20" height="16" x="2" y="4" rx="2"/><path d="M6 8h.01M10 8h.01M14 8h.01M18 8h.01M8 12h.01M12 12h.01M16 12h.01M7 16h10"/>',
        external: '<path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>',
        restore: '<path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/>',
        filter: '<polygon points="22 3 2 3 10 12.46 10 19 14 21 14 12.46 22 3"/>',
        audio: '<path d="M3 18v-6a9 9 0 0 1 18 0v6"/><path d="M21 19a2 2 0 0 1-2 2h-1a2 2 0 0 1-2-2v-3a2 2 0 0 1 2-2h3zM3 19a2 2 0 0 0 2 2h1a2 2 0 0 0 2-2v-3a2 2 0 0 0-2-2H3z"/>',
        software: '<path d="M21 8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16Z"/><path d="m3.3 7 8.7 5 8.7-5"/><path d="M12 22V12"/>',
        book: '<path d="M2 3h6a4 4 0 0 1 4 4v14a3 3 0 0 0-3-3H2z"/><path d="M22 3h-6a4 4 0 0 0-4 4v14a3 3 0 0 1 3-3h7z"/>',
        layers: '<polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/>',
        locate: '<circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3"/>',
    };
    const ic = (name, extra) => `<svg class="ic ${extra || ""}" viewBox="0 0 24 24">${ICONS[name] || ""}</svg>`;
    function hydrate(root) {
        $$("i[data-ic]", root).forEach((el) => {
            const sp = document.createElement("span");
            sp.innerHTML = ic(el.dataset.ic, el.className);
            el.replaceWith(sp.firstChild);
        });
    }

    const fmtNum = (n) => Number(n || 0).toLocaleString("zh-CN");
    function fmtBytes(b) {
        b = Number(b || 0);
        if (!b) return "0 B";
        const u = ["B", "KB", "MB", "GB", "TB", "PB"];
        let i = 0;
        while (b >= 1024 && i < u.length - 1) { b /= 1024; i++; }
        return (i >= 3 ? b.toFixed(2) : i >= 1 ? b.toFixed(1) : b) + " " + u[i];
    }
    function fmtIso(s) {
        if (!s) return "-";
        const d = typeof s === "number" && s > 0 && s < 1e11 ? new Date(s * 1000) : new Date(s);
        if (isNaN(d.getTime())) return String(s).replace("T", " ").replace("Z", "");
        const p = (n) => String(n).padStart(2, "0");
        return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
    }
    function fmtShortTs(ts) {
        if (!ts) return "-";
        const d = new Date(Number(ts) * 1000);
        if (isNaN(d.getTime())) return "-";
        const p = (n) => String(n).padStart(2, "0");
        return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
    }
    function fmtYmdHm(ts) {
        ts = Number(ts || 0);
        if (!ts) return "-";
        const d = new Date(ts * 1000);
        if (isNaN(d.getTime())) return "-";
        const p = (n) => String(n).padStart(2, "0");
        return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
    }
    function fmtDur(sec) {
        sec = Math.max(0, Math.round(Number(sec || 0)));
        if (sec < 60) return sec + "s";
        if (sec < 3600) return Math.floor(sec / 60) + "m" + (sec % 60) + "s";
        return Math.floor(sec / 3600) + "h" + Math.floor((sec % 3600) / 60) + "m";
    }
    function cleanMediaTitle(fn) {
        return String(fn || "").trim().replace(/\.(mkv|mp4|ts|m2ts|iso|avi|mov|wmv|flv|webm|rmvb|m4v)$/i, "");
    }

    async function api(url, opts) {
        opts = opts || {};
        const init = { method: opts.method || (opts.body !== undefined ? "POST" : "GET"), headers: {}, credentials: "same-origin" };
        if (init.method !== "GET") init.headers["X-Hub115"] = "1";
        if (opts.body !== undefined) {
            init.headers["Content-Type"] = "application/json";
            init.body = JSON.stringify(opts.body);
        }
        if (opts.signal) init.signal = opts.signal;
        const r = await fetch(url, init);
        if (r.status === 401) { location.href = "/login"; throw new Error("会话已过期"); }
        const data = await r.json().catch(() => ({}));
        if (!r.ok || data.ok === false) {
            const e = new Error(data.error || ("HTTP " + r.status));
            e.status = r.status;
            e.code = data.code || "";
            e.data = data;
            throw e;
        }
        return data;
    }

    function toast(msg, kind) {
        const box = $("#toasts");
        const el = document.createElement("div");
        el.className = "toast " + (kind || "info");
        el.innerHTML = ic(kind === "ok" ? "check" : kind === "err" ? "ban" : "zap") + `<span>${esc(msg)}</span>`;
        box.appendChild(el);
        setTimeout(() => { el.style.opacity = "0"; el.style.transition = "opacity .25s"; setTimeout(() => el.remove(), 260); }, 3400);
    }

    let cfDismiss = null;
    function confirmDlg(title, html, opt) {
        opt = opt || {};
        // 新确认框会覆盖旧内容：先把尚未应答的上一个按「取消」结束，避免其调用方永远挂起
        if (cfDismiss) cfDismiss();
        return new Promise((resolve) => {
            $("#cfTitle").textContent = title;
            $("#cfBody").innerHTML = html;
            const yes = $("#cfYes"), no = $("#cfNo"), m = $("#confirmModal");
            yes.textContent = opt.ok || "确定";
            no.textContent = opt.cancel || "取消";
            yes.className = "btn " + (opt.danger ? "btn-danger" : "btn-primary");
            const done = (v) => { m.classList.remove("show"); yes.onclick = no.onclick = null; cfDismiss = null; resolve(v); };
            cfDismiss = () => done(false);
            yes.onclick = () => done(true);
            no.onclick = () => done(false);
            m.classList.add("show");
        });
    }
    function closeModal(el) {
        const m = el.closest(".modal");
        if (!m) return;
        if (m.id === "masterModal") stopMasterQr();
        if (m.id === "accModal") stopAccQr();
        if (m.id === "rbPinModal" && window.HubRecycle && typeof window.HubRecycle.cancelPinModal === "function") {
            window.HubRecycle.cancelPinModal();
            return;
        }
        m.classList.remove("show");
    }

    // ============================================================ 全局状态
    const S = {
        page: "dashboard",
        dashRange: "24h",
        dash: null,
        uaMode: "play",
        ov: null,
        embyLibs: null,
        syncView: "maps",
        syncMode: localStorage.getItem("hub115_sync_mode") || "emby",
        libFilter: "all",
        openLibId: null,
        mapFilter: "all",
        selected: new Set(),
        task: null,
        taskHistory: [],
        conLive: true,
        autoScroll: true,
        conCount: 0,
        usersData: { users: [], pool_accounts: [] },
        invites: [],
        userTab: "users",
        poolTab: "accounts",
        poolData: null,
        proxyData: null,
        master: null,
        logKind: "all",
        logTimer: null,
        settings: null,
        setTab: localStorage.getItem("hub115_set_tab") || "play",
        schedDraft: [],
        life: null,
    };

    const readOnceOpts = () => {
        const o = { dry: false, adopt: false, force: false };
        $$("#runOpts input[data-opt]").forEach((el) => { o[el.dataset.opt] = el.checked; });
        return o;
    };

    const PAGES = {
        dashboard: { title: "控制台", load: () => loadDashboard() },
        sync: { title: "STRM 同步", load: () => loadSyncPage() },
        drive: { title: "云盘文件", load: (sub) => (window.HubDrive ? window.HubDrive.load(sub) : Promise.resolve()) },
        links: { title: "云盘文件", load: () => go("drive/offline") },
        backup: { title: "备份计划", load: () => (window.HubBackup ? window.HubBackup.load() : Promise.resolve()) },
        tasks: { title: "任务中心", load: (sub) => (window.HubTasks ? window.HubTasks.load(sub) : Promise.resolve()) },
        users: { title: "用户管理", load: () => loadUsersPage() },
        pool: { title: "账号与缓存", load: () => loadPoolPage() },
        logs: { title: "系统日志", load: (sub) => loadLogs(sub) },
        settings: { title: "系统设置", load: (sub) => loadSettings(sub) },
    };

    const pageLoadedAt = {};
    const LAST_ROUTE_KEY = "hub115_last_route";

    function saveLastRoute(raw) {
        const clean = String(raw || "").replace(/^#/, "").trim();
        const head = clean.split("/")[0] || "";
        if (!head || !PAGES[head]) return;
        try { localStorage.setItem(LAST_ROUTE_KEY, clean); } catch (_) {}
    }

    function go(rawPage, fromHash) {
        const parts = String(rawPage || "dashboard").split("/");
        let page = parts[0] || "dashboard";
        const sub = parts.slice(1);
        if (!PAGES[page]) { page = "dashboard"; }
        if (page === "links") {
            return go("drive/offline", fromHash);
        }
        if (S.page === "backup" && page !== "backup" && window.HubBackup && typeof window.HubBackup.onLeave === "function") {
            window.HubBackup.onLeave();
        }
        if (S.page === "tasks" && page !== "tasks" && window.HubTasks && typeof window.HubTasks.onLeave === "function") {
            window.HubTasks.onLeave();
        }
        if (page !== "drive" && window.HubLinks && typeof window.HubLinks.onLeave === "function") window.HubLinks.onLeave();
        S.page = page;
        const routeStr = sub.length ? [page, ...sub].join("/") : page;
        saveLastRoute(routeStr);
        if (!fromHash) {
            const targetHash = "#" + routeStr;
            if (location.hash !== targetHash) history.replaceState(null, "", targetHash);
        }
        $$(".nav li").forEach((li) => li.classList.toggle("active", li.dataset.page === page));
        $$(".page").forEach((p) => p.classList.toggle("active", p.id === "page-" + page));
        $("#pageTitle").textContent = PAGES[page].title;
        $("#dashRangeSeg").style.display = page === "dashboard" ? "" : "none";
        document.body.classList.remove("mobile-open");

        // 高频来回切侧栏（<8s 且非 drive/tasks/backup 自管轮询页）直接复用已渲染 DOM，消除跨洲重复等待
        const selfManaged = page === "drive" || page === "tasks" || page === "backup" || page === "links";
        const lastTs = pageLoadedAt[page] || 0;
        if (!selfManaged && !sub.length && lastTs > 0 && (Date.now() - lastTs) < 8000) {
            return;
        }
        pageLoadedAt[page] = Date.now();
        PAGES[page].load(sub).catch((e) => toast(e.message, "err"));
    }

    // ============================================================ 1. 控制台（NextEmby 风格）
    async function loadDashboard() {
        const d = await api("/api/dashboard/stats?range=" + encodeURIComponent(S.dashRange));
        S.dash = d;
        if (d.master) syncMasterUI(d.master);
        const pct = Math.max(0, Math.min(100, Number(d.source_pct || 0)));
        $("#srcPct").textContent = pct + "%";
        const circL = 301.6;
        const ring = $("#srcRing");
        ring.style.strokeDashoffset = (circL * (1 - pct / 100)).toFixed(1);
        ring.style.stroke = pct >= 50 ? "#f59e0b" : "#10b981";

        const mt = d.metrics || {};
        const tr = mt.transfer || { ok: 0, fail: 0, rate: 100 };
        const dr = mt.direct || { ok: 0, fail: 0, rate: 100 };
        const pr = mt.probe || { ok: 0, fail: 0, rate: 100 };
        $("#dashMetrics").innerHTML = [
            ["#60a5fa", "zap", "TRANSFER", tr],
            ["#10b981", "link", "DIRECT", dr],
            ["#a78bfa", "shield", "PROBE / HIT", pr],
        ].map(([col, icon, label, m]) => `
            <div class="stat-line">
                <span class="nm" style="color:${col}">${ic(icon)}<span style="color:var(--text-2)">${label}</span></span>
                <span class="nums">
                    <span class="ok">${fmtNum(m.ok)}<span class="lbl">SUC</span></span>
                    <span class="fl">${fmtNum(m.fail)}<span class="lbl">FAIL</span></span>
                    <span class="rt">${m.rate}%</span>
                </span>
            </div>`).join("");

        const sm = d.summary || {};
        const lf = d.life || {};
        let lfTxt = "未开启", lfCol = "var(--muted)";
        if (lf.enabled) {
            if (lf.status === "tripped" || lf.has_flags) { lfTxt = "需处理"; lfCol = "var(--danger)"; }
            else if (lf.paused) { lfTxt = "已暂停"; lfCol = "var(--warn)"; }
            else if (lf.needs_full) { lfTxt = "待全量对账"; lfCol = "var(--warn)"; }
            else if (lf.running) { lfTxt = "拉取中"; lfCol = "var(--primary-2)"; }
            else { lfTxt = `监控 ${lf.monitored_count || 0} 目录`; lfCol = "var(--success)"; }
        }
        $("#dashStrip").innerHTML = `
            <span>索引视频 <b>${fmtNum(sm.videos)}</b></span>
            <span>映射 <b>${sm.mappings || 0}</b></span>
            <span>小号在线 <b>${sm.acc_active || 0}/${sm.acc_total || 0}</b></span>
            <span>Emby 用户 <b>${sm.users || 0}</b></span>
            <span class="dash-life-link" id="dashLifeBadge" title="点击前往管理 115 实时增量">实时增量 <b style="color:${lfCol}">${esc(lfTxt)}</b></span>`;
        const dl = $("#dashLifeBadge");
        if (dl) dl.onclick = () => go("sync");

        const sy = d.sys || {};
        const cpu = Math.max(0, Math.min(100, Number(sy.cpu_pct || 0)));
        const memPct = Math.max(0, Math.min(100, Number(sy.mem_pct || 0)));
        const circS = 201.1;
        $("#cpuVal").textContent = Math.round(cpu) + "%";
        $("#cpuRing").style.strokeDashoffset = (circS * (1 - cpu / 100)).toFixed(1);
        $("#memVal").textContent = Math.round(sy.mem_used_mb || sy.proc_mb || 0);
        $("#memRing").style.strokeDashoffset = (circS * (1 - memPct / 100)).toFixed(1);
        $("#sysKv").innerHTML = `
            <div class="row"><span class="k" style="color:var(--success)">${ic("download")}DOWNLOAD</span><span class="v">${Number(sy.rx_mb_s || 0).toFixed(2)} MB/s</span></div>
            <div class="row"><span class="k" style="color:var(--primary-2)">${ic("up")}UPLOAD</span><span class="v">${Number(sy.tx_mb_s || 0).toFixed(2)} MB/s</span></div>
            <div class="row"><span class="k" style="color:var(--warn)">${ic("hdd")}DISK USED</span><span class="v">${Number(sy.disk_used_gb || 0).toFixed(1)} GB / ${Number(sy.disk_total_gb || 0).toFixed(0)} GB</span></div>`;

        $("#proxyStrip").innerHTML = d.proxy_standby
            ? `<span>反代 :${d.proxy_port} <b style="color:var(--muted)">按需待命</b></span><span class="hint">未配置 Emby 时零占用 · 填入 Emby 后自动启动</span>`
            : `<span>反代 :${d.proxy_port} ${d.proxy_online ? '<b style="color:var(--success)">运行中</b>' : '<b style="color:var(--danger)">未连接</b>'}</span>
               <span>在线播放 <b>${d.active_sessions || 0}</b> 路</span>
               <span>30m 直链缓存 <b>${d.cached_links || 0}</b> 条</span>`;

        renderDashChart(d.timeline || []);
        renderUaPanel();
    }

    function renderDashChart(pts) {
        const el = $("#dashChart");
        const W = Math.max(520, el.clientWidth || 760), H = 240;
        const pad = { l: 38, r: 48, t: 16, b: 28 };
        const pw = W - pad.l - pad.r, ph = H - pad.t - pad.b;
        const n = Math.max(2, pts.length);
        const maxP = Math.max(5, ...pts.map((p) => Number(p.plays || 0)));
        const maxM = Math.max(256, ...pts.map((p) => Number(p.mem_mb || 0))) * 1.25;
        const sx = (i) => pad.l + (pw * i) / (n - 1);
        const syP = (v) => pad.t + ph - (ph * v) / maxP;
        const syM = (v) => pad.t + ph - (ph * v) / maxM;

        const smoothPath = (arr) => {
            if (!arr.length) return "";
            let d = `M${arr[0][0].toFixed(1)},${arr[0][1].toFixed(1)}`;
            for (let i = 0; i < arr.length - 1; i++) {
                const [x0, y0] = arr[i], [x1, y1] = arr[i + 1];
                const cx = ((x0 + x1) / 2).toFixed(1);
                d += ` C${cx},${y0.toFixed(1)} ${cx},${y1.toFixed(1)} ${x1.toFixed(1)},${y1.toFixed(1)}`;
            }
            return d;
        };
        const pPts = pts.map((p, i) => [sx(i), syP(p.plays || 0)]);
        const mPts = pts.map((p, i) => [sx(i), syM(p.mem_mb || 0)]);
        const pLine = smoothPath(pPts);
        const pArea = pPts.length ? `${pLine} L${pPts[pPts.length - 1][0].toFixed(1)},${(pad.t + ph).toFixed(1)} L${pPts[0][0].toFixed(1)},${(pad.t + ph).toFixed(1)} Z` : "";
        const mLine = smoothPath(mPts);

        let grid = "";
        for (let i = 0; i <= 4; i++) {
            const y = pad.t + (ph * i) / 4;
            const vP = Math.round(maxP * (1 - i / 4));
            const vM = Math.round(maxM * (1 - i / 4));
            grid += `<line class="grid-l" x1="${pad.l}" x2="${W - pad.r}" y1="${y.toFixed(1)}" y2="${y.toFixed(1)}"/>`;
            grid += `<text x="${pad.l - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end">${vP}</text>`;
            grid += `<text x="${W - pad.r + 8}" y="${(y + 4).toFixed(1)}" text-anchor="start" style="fill:#60a5fa">${vM}</text>`;
        }
        const step = Math.max(1, Math.ceil(pts.length / 10));
        let xLbl = "";
        pts.forEach((p, i) => {
            if (i % step === 0 || i === pts.length - 1) {
                xLbl += `<text x="${sx(i).toFixed(1)}" y="${H - 6}" text-anchor="middle">${esc(p.label)}</text>`;
            }
        });

        el.innerHTML = `<svg viewBox="0 0 ${W} ${H}">
            <defs><linearGradient id="gPlay" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#10b981" stop-opacity=".35"/><stop offset="100%" stop-color="#10b981" stop-opacity="0"/></linearGradient></defs>
            <g class="axis">${grid}${xLbl}</g>
            ${pArea ? `<path d="${pArea}" fill="url(#gPlay)"/>` : ""}
            ${mLine ? `<path d="${mLine}" fill="none" stroke="#60a5fa" stroke-width="1.8" stroke-dasharray="4 4"/>` : ""}
            ${pLine ? `<path d="${pLine}" fill="none" stroke="#10b981" stroke-width="2.2"/>` : ""}
            <line id="cHover" y1="${pad.t}" y2="${pad.t + ph}" stroke="var(--border-strong)" stroke-dasharray="3 3" style="display:none"/>
        </svg><div class="chart-tip" id="cTip"></div>`;

        const svg = el.querySelector("svg"), hl = $("#cHover", el), tip = $("#cTip", el);
        svg.addEventListener("mousemove", (ev) => {
            if (!pts.length) return;
            const r = svg.getBoundingClientRect();
            const mx = ((ev.clientX - r.left) / r.width) * W;
            let idx = Math.round(((mx - pad.l) / pw) * (n - 1));
            idx = Math.max(0, Math.min(pts.length - 1, idx));
            const p = pts[idx], x = sx(idx);
            hl.setAttribute("x1", x); hl.setAttribute("x2", x); hl.style.display = "";
            tip.style.display = "block";
            tip.innerHTML = `<b>${esc(p.label)}</b><br>直链播放：<b>${p.plays}</b> 次<br>内存占用：${p.mem_mb} MB`;
            tip.style.left = Math.min(r.width - 150, Math.max(10, (x / W) * r.width + 12)) + "px";
            tip.style.top = "14px";
        });
        svg.addEventListener("mouseleave", () => { hl.style.display = "none"; tip.style.display = "none"; });
    }

    function renderUaPanel() {
        const d = S.dash;
        if (!d) return;
        const list = S.uaMode === "direct" ? (d.ua_direct || []) : (d.ua_play || []);
        const maxC = Math.max(1, ...list.map((x) => Number(x.count || 0)));
        $("#uaList").innerHTML = list.length
            ? list.map((x) => {
                const w = Math.max(3, Math.round((x.count / maxC) * 100));
                const sub = x.users ? `${x.count}/${x.users}${x.hint ? ` (${x.hint})` : ""}` : `${x.count} 次`;
                return `<div class="ua-item">
                    <div class="ua-bar-wrap">
                        <div class="ua-bar-track"><div class="ua-bar-fill ${x.banned ? "banned" : ""}" style="width:${w}%"></div></div>
                        <div class="ua-sub">${esc(sub)}</div>
                    </div>
                    <div class="ua-name" title="${esc(x.client)}">${esc(x.client)}</div>
                    <button class="ua-ban-btn ${x.banned ? "is-ban" : ""}" data-uaban="${esc(x.client)}" data-banid="${x.ban_id || ""}" title="${x.banned ? "点击解除封禁" : "封禁此 UA"}">${ic("ban")}</button>
                </div>`;
            }).join("")
            : `<div class="empty" style="padding:20px 0">当前时间窗暂无客户端播放数据</div>`;

        const bans = d.ua_bans || [];
        const box = $("#uaBanChips");
        if (bans.length) {
            box.style.display = "flex";
            box.innerHTML = `<span class="hint" style="line-height:26px">已封禁 UA：</span>` + bans.map((b) =>
                `<span class="ban-chip" title="${esc(b.reason || "禁止播放")}"><span>${esc(b.ua_pattern)}</span><button data-unban="${b.id}" title="移除封禁">${ic("x")}</button></span>`
            ).join("");
        } else {
            box.style.display = "none";
        }
    }

    // ============================================================ 2. STRM 同步（Emby 媒体库海报墙 + 全部目录）
    const GROUP_LABEL = { all: "全部", daily: "日常热区", movies: "电影", series: "剧集", others: "其他" };
    const groupLabel = (g) => GROUP_LABEL[g] || g;
    const libImgUrl = (lb) => `/api/emby/libraries/image/${encodeURIComponent(lb.image_id || lb.id)}?name=${encodeURIComponent(lb.name || "")}&ctype=${encodeURIComponent(lb.collection_type || "")}`;

    function fmtAgo(ts) {
        ts = Number(ts || 0);
        if (!ts) return "暂无";
        const diff = Math.max(0, Math.floor(Date.now() / 1000) - ts);
        if (diff < 60) return diff + " 秒前";
        if (diff < 3600) return Math.floor(diff / 60) + " 分钟前";
        if (diff < 86400) return Math.floor(diff / 3600) + " 小时前";
        return Math.floor(diff / 86400) + " 天前";
    }

    async function loadLifeStatus(limit) {
        const d = await api("/api/life/status?limit=" + (limit || 50));
        S.life = d;
        renderLifeCard();
        if ($("#lifeEventsModal").classList.contains("show")) renderLifeEventsTable();
        return d;
    }

    function renderLifeCard() {
        const d = S.life;
        if (!d) return;
        const cfg = d.config || {};
        const st = d.state || {};
        const pulls = d.pulls || {};
        const rv = d.runner || {};
        const flags = d.mapping_flags || {};
        const mon = d.monitored_mappings || [];

        const enChk = $("#lifeEnableChk");
        if (enChk) enChk.checked = !!cfg.enabled;
        const intSel = $("#lifeIntervalSel");
        if (intSel) {
            const v = String(cfg.interval || 60);
            if (!Array.from(intSel.options).some((o) => o.value === v)) {
                const opt = document.createElement("option");
                opt.value = v; opt.textContent = `每 ${v} 秒`;
                intSel.appendChild(opt);
            }
            intSel.value = v;
        }
        $$("#lifeChannelSeg button").forEach((b) => b.classList.toggle("on", b.dataset.v === (cfg.channel || "app")));

        let dotCls = "off", bCls = "b-gray", bTxt = "未开启";
        if (cfg.enabled) {
            if (rv.running) { dotCls = "run"; bCls = "b-blue"; bTxt = "拉取中"; }
            else if (st.status === "tripped") { dotCls = "err"; bCls = "b-red"; bTxt = "已熔断"; }
            else if (Number(st.paused || 0) === 1) { dotCls = "warn"; bCls = "b-amber"; bTxt = "已暂停"; }
            else if (st.status === "flood") { dotCls = "warn"; bCls = "b-amber"; bTxt = "洪峰待对账"; }
            else if (st.status === "backoff" || st.status === "error") { dotCls = "warn"; bCls = "b-amber"; bTxt = st.status === "error" ? "异常" : "退避中"; }
            else if (st.status === "yield") { dotCls = "warn"; bCls = "b-cyan"; bTxt = "让行中"; }
            else { dotCls = "ok"; bCls = "b-green"; bTxt = "监听中"; }
        }
        const dot = $("#lifeStatusDot"), badge = $("#lifeStatusBadge");
        if (dot) dot.className = "life-dot " + dotCls;
        if (badge) { badge.className = "badge " + bCls; badge.textContent = bTxt; }

        const pullCnt = Number(pulls.queued || 0) + Number(pulls.ready || 0);
        const deadCnt = Number(pulls.dead || 0);
        const pendNew = Number(d.pending_new || 0);
        const embyPend = Number(d.emby_pending || 0);
        const parts = [
            `<span>监控 <b>${mon.length}</b> 个 Emby 目录</span>`,
            `<span>上次检查 <b>${fmtAgo(st.last_poll_at)}</b></span>`,
            `<span>最新云端变动 <b>${fmtAgo(st.last_event_time)}</b></span>`,
            `<span>24h 同步 <b>${fmtNum(d.today_applied || 0)}</b> 条</span>`,
        ];
        if (pendNew > 0) parts.push(`<span style="color:var(--warn)">待应用 <b>${fmtNum(pendNew)}</b> 条</span>`);
        if (pullCnt > 0 || deadCnt > 0) {
            parts.push(`<span>待补拉 <b>${pullCnt}</b>${deadCnt ? ` (<span style="color:var(--danger)">失败 ${deadCnt}</span>)` : ""}</span>`);
        }
        if (embyPend > 0) parts.push(`<span>Emby 待刷新 <b>${embyPend}</b></span>`);
        $("#lifeMetaLine").innerHTML = parts.join('<span class="sep">·</span>');

        const warnBar = $("#lifeWarnBar");
        const heldNames = Object.keys(flags).filter((k) => flags[k] === "held");
        const rootNames = Object.keys(flags).filter((k) => flags[k] !== "held");
        const rows = [];
        let isDanger = false;

        if (st.status === "tripped") {
            isDanger = true;
            rows.push({
                msg: `<b>监听已熔断暂停</b>：${esc(st.last_error || "检测到异常根目录变动，已中止删除保护本地 STRM")}`,
                acts: `<button class="btn btn-warn btn-xs" id="lifeResumeAct" type="button">恢复监听</button>`,
            });
        }
        if (rootNames.length) {
            isDanger = true;
            rows.push({
                msg: `<b>根目录告警</b>：${rootNames.map((n) => `${esc(n)} (${esc(flags[n])})`).join("、")}`,
                acts: "",
            });
        }
        if (heldNames.length) {
            const why = d.held_reasons || {};
            const otherCnt = Math.max(0, mon.length - heldNames.length);
            const detail = heldNames.map((n) => `<b>${esc(n)}</b>（${esc(why[n] || "待删数量超过安全阈值")}）`).join("、");
            rows.push({
                msg: `<b>单目录删除保护</b>：${detail} 已暂停同步以保护本地 STRM${otherCnt ? `（其余 ${otherCnt} 个目录照常实时同步）` : ""}`,
                acts: `<button class="btn btn-warn btn-xs" id="lifeRetryHeldAct" type="button" title="按当前安全阈值重新拉取该目录并尝试解冻（仍超限会继续保护）">重新对账解冻</button>`
                    + `<button class="btn btn-soft-danger btn-xs" id="lifeReleaseHeldAct" type="button" title="确认云端删除无误，放行该目录的本地 STRM 删除并恢复同步">确认放行删除</button>`,
            });
        }
        if (Number(st.needs_full || 0) === 1 && cfg.enabled) {
            rows.push({
                msg: st.status === "flood"
                    ? "<b>单轮事件过多</b>：需执行一次全量拉取补齐本地缓存。"
                    : "<b>存在待补齐缓存缺口</b>：下次定时全量会自动补齐，也可现在手动执行。",
                acts: `<button class="btn btn-primary btn-xs" id="lifeFullSyncAct" type="button" title="对全部启用映射执行一次全量同步以补齐缓存与 STRM">立即全量对账</button>`,
            });
        }
        if ((st.status === "backoff" || st.status === "error") && st.last_error && cfg.enabled) {
            rows.push({
                msg: `<b>最近异常</b>：${esc(st.last_error)}`,
                acts: "",
            });
        }

        if (rows.length) {
            warnBar.className = "life-warn life-warn-rows" + (isDanger ? " danger" : "");
            warnBar.innerHTML = rows.map((r) => `<div class="lw-row"><div class="lw-msg">${r.msg}</div>${r.acts ? `<div class="lw-acts">${r.acts}</div>` : ""}</div>`).join("");
            warnBar.style.display = "flex";
            const rBtn = $("#lifeResumeAct");
            if (rBtn) rBtn.onclick = async () => {
                try { await api("/api/life/resume", { body: {} }); toast("已恢复实时增量监听", "ok"); loadLifeStatus(); }
                catch (e) { toast(e.message, "err"); }
            };
            const tBtn = $("#lifeRetryHeldAct");
            if (tBtn) tBtn.onclick = () => startRun(
                { scope: "mappings", mappings: heldNames, force_delete: false, label: `重新对账解冻 (${heldNames.join(",")})` },
                { apply: true, force_refresh: true }
            );
            const hBtn = $("#lifeReleaseHeldAct");
            if (hBtn) hBtn.onclick = () => startRun(
                { scope: "mappings", mappings: heldNames, force_delete: true, force_refresh: false, label: `放行删除 (${heldNames.join(",")})` },
                { apply: true, force_refresh: false }
            );
            const fBtn = $("#lifeFullSyncAct");
            if (fBtn) fBtn.onclick = () => startRun({ scope: "all", force_refresh: true }, { apply: true, force_refresh: true });
        } else {
            warnBar.style.display = "none";
        }
    }

    function renderLifeEventsTable() {
        const d = S.life || {};
        const evs = d.recent_events || [];
        const mon = d.monitored_mappings || [];
        $("#lifeEvScopeHint").textContent = `当前仅监控 ${mon.length} 个已启用 Emby 媒体目录（${mon.slice(0, 6).join("、")}${mon.length > 6 ? " 等" : ""}），其余 115 目录事件已彻底过滤`;
        if (!evs.length) {
            $("#lifeEvTable").innerHTML = `<div class="empty" style="padding:26px 0">暂无命中已启用 Emby 目录的 115 变动记录</div>`;
            return;
        }
        $("#lifeEvTable").innerHTML = `<table class="tbl">
            <thead><tr><th>时间</th><th>类型</th><th>动作</th><th>所属目录</th><th>文件名</th></tr></thead>
            <tbody>${evs.map((e) => `<tr>
                <td class="mono nowrap">${fmtShortTs(e.update_time || e.applied_at)}</td>
                <td class="nowrap"><span class="badge b-blue">${esc(e.type_label || ("#" + e.type))}</span></td>
                <td class="nowrap">${esc(e.action_label || e.action || "-")}</td>
                <td class="mono nowrap">${esc(e.mapping_ids || "-")}</td>
                <td class="ell" title="${esc(e.name || "")}">${esc(e.name || "-")}</td>
            </tr>`).join("")}</tbody>
        </table>`;
    }

    async function loadSyncPage(force) {
        const fq = force ? "?force=1" : "";
        const [ov, st, libs, lf] = await Promise.all([
            api("/api/overview" + fq),
            api("/api/tasks/status?limit=30"),
            api("/api/emby/libraries" + fq).catch(() => ({ ok: true, has_emby_api_key: false, libraries: [], unmatched_mappings: [] })),
            api("/api/life/status?limit=50").catch(() => null),
        ]);
        S.ov = ov;
        S.embyLibs = libs;
        if (lf) S.life = lf;
        if (ov.master) syncMasterUI(ov.master);
        showRunningVersion(ov.version);
        S.taskHistory = st.history || [];
        updateTask(st.current, true);
        renderLifeCard();
        renderSyncPage();
        if (S.openLibId && $("#libDetailModal").classList.contains("show")) {
            renderLibDetail(S.openLibId);
        }
    }

    function renderMapCardsHtml(list, opt) {
        const hideChk = opt && opt.hideCheck;
        const pol = (S.ov && S.ov.sync_policy) || {};
        const edAll = !!(pol.emby_delete && pol.emby_delete_scope === "all");
        return list.map((m) => {
            const db = m.db || {}, v = db.videos || {}, bs = v.by_state || {};
            const tot = Number(v.total || 0), synced = Number(bs.synced || 0);
            const pct = tot ? Math.round((synced / tot) * 100) : 0;
            const sel = !hideChk && S.selected.has(m.name);
            const edOn = (edAll && m.enabled) || !!m.emby_delete;
            return `<div class="map-card ${m.enabled ? "" : "off"} ${sel ? "sel" : ""}" data-name="${esc(m.name)}">
                <div class="map-head">
                    ${hideChk ? "" : `<input type="checkbox" data-sel ${sel ? "checked" : ""}>`}
                    <div class="map-title" title="${esc(m.display)}">${esc(m.display)}</div>
                    <span class="badge b-blue">${esc(groupLabel(m.effective_group))}</span>
                    ${edOn ? `<span class="badge b-amber" title="${edAll ? "全局删片联动已覆盖全部启用映射" : "已勾选 Emby 删片联动"}">删片联动</span>` : ""}
                    <label class="switch" style="margin-left:auto" title="启用/停用"><input type="checkbox" data-toggle ${m.enabled ? "checked" : ""}><span></span></label>
                </div>
                <div class="map-nums">
                    <span>视频 <b>${fmtNum(tot)}</b></span>
                    <span>SHA-1 <b>${pct}%</b></span>
                    <span>字幕 <b>${fmtNum((db.subtitles || {}).total || 0)}</b></span>
                </div>
                <div class="bar"><i style="width:${pct}%"></i></div>
                <div class="map-path" title="${esc(m.local_root)}">${esc(m.local_root)}</div>
                <div class="map-foot">
                    <button class="btn btn-primary btn-xs" data-run1="${esc(m.name)}" data-apply="1">${ic("play")}同步</button>
                    <button class="btn btn-ghost btn-xs" data-run1="${esc(m.name)}" data-apply="0">${ic("eye")}预览</button>
                    <div class="r">
                        <button class="btn btn-ghost btn-xs" data-edit="${esc(m.name)}">${ic("edit")}编辑</button>
                    </div>
                </div>
            </div>`;
        }).join("");
    }

    function renderLibWall() {
        const box = $("#libWallWrap");
        const data = S.embyLibs || { libraries: [], unmatched_mappings: [] };
        const libs = data.libraries || [];
        const unmatched = data.unmatched_mappings || [];
        const hubLibs = libs.filter((x) => x.kind === "hub115");
        const locLibs = libs.filter((x) => x.kind === "local");
        const sysLibs = libs.filter((x) => x.kind === "system");

        // 更新过滤分段器数字
        const fBtns = $$("#libFilterSeg button");
        if (fBtns.length === 3) {
            fBtns[0].textContent = `全部 (${libs.length})`;
            fBtns[1].textContent = `115 同步 (${hubLibs.length})`;
            fBtns[2].textContent = `本地直通 (${locLibs.length})`;
            fBtns.forEach((b) => b.classList.toggle("on", b.dataset.v === S.libFilter));
        }

        if (!libs.length) {
            box.innerHTML = `<div class="card empty">
                ${data.has_emby_api_key ? "未能从 Emby 拉取到媒体库，请确认 Emby 服务在线且 API Key 有效。" : "尚未配置 Emby API Key，无法自动同步 Emby 媒体库封面。"}
                <div style="margin-top:12px;display:flex;gap:8px;justify-content:center">
                    <button class="btn btn-primary btn-sm" id="libGotoSetBtn">前往系统设置</button>
                    <button class="btn btn-ghost btn-sm" id="libSwitchDirsBtn">切换到全部目录视图</button>
                </div>
            </div>`;
            const b1 = $("#libGotoSetBtn"); if (b1) b1.onclick = () => go("settings");
            const b2 = $("#libSwitchDirsBtn"); if (b2) b2.onclick = () => setSyncMode("dirs");
            return;
        }

        const renderHubCard = (lb) => {
            const st = lb.stats || {};
            const pct = Number(st.sha1_pct || 0);
            const allOff = lb.enabled_count === 0;
            const dirTxt = lb.enabled_count === lb.mapping_count
                ? `115 · ${lb.mapping_count} 目录`
                : `115 · ${lb.enabled_count}/${lb.mapping_count} 启用`;
            const shaPill = st.videos > 0
                ? `<span class="lib-pill ${pct >= 100 ? "sha-ok" : "sha-part"}">SHA-1 ${pct}%</span>`
                : "";
            const whole = wholeDirNote(lb);
            return `<div class="lib-card ${allOff ? "all-off" : ""}" data-libid="${esc(lb.id)}">
                <div class="lib-poster" data-libopen="${esc(lb.id)}" title="点击管理关联的 115 目录">
                    <img src="${libImgUrl(lb)}" loading="lazy" alt="${esc(lb.name)}">
                    <div class="lib-scrim"></div>
                    <div class="lib-top">
                        <span class="lib-pill p115">${lb.has_daily ? ic("zap") : ""}${esc(dirTxt)}</span>
                        <button class="lib-emby-btn" data-librefresh="${esc(lb.id)}" data-libname="${esc(lb.name)}" title="立即触发 Emby 扫描「${esc(lb.name)}」">${ic("refresh")}</button>
                    </div>
                    ${shaPill ? `<div class="lib-bot-r">${shaPill}</div>` : ""}
                </div>
                <div class="lib-body">
                    <div class="lib-head" data-libopen="${esc(lb.id)}">
                        <div class="lib-name" title="${esc(lb.name)}">${esc(lb.name)}</div>
                        <div class="lib-type">${esc(lb.type_label)}</div>
                    </div>
                    <div class="lib-meta">
                        <span><b>${fmtNum(st.videos || 0)}</b> 视频</span>
                        <span><b>${fmtBytes(st.bytes || 0)}</b></span>
                        ${st.subtitles ? `<span>字幕 <b>${fmtNum(st.subtitles)}</b></span>` : ""}
                    </div>
                    <div class="bar"><i style="width:${pct}%"></i></div>
                    <div class="lib-actions">
                        <button class="btn btn-primary btn-xs" data-libsync="${esc(lb.id)}" data-apply="1" ${allOff ? 'disabled title="该库下所有映射均已停用"' : `title="${whole}"`}>${ic("play")}同步</button>
                        <button class="btn btn-ghost btn-xs" data-libsync="${esc(lb.id)}" data-apply="0" ${allOff ? "disabled" : ""} title="${whole || "只读预览本库变动"}">${ic("eye")}预览</button>
                        <div class="r">
                            <button class="btn btn-ghost btn-xs" data-libopen="${esc(lb.id)}">${ic("folders")}${lb.mapping_count > 1 ? `目录 (${lb.mapping_count})` : "管理"}</button>
                        </div>
                    </div>
                </div>
            </div>`;
        };

        const renderLocalCard = (lb) => {
            const locStr = (lb.locations || []).join(" · ") || "本地目录";
            const isSys = lb.kind === "system";
            return `<div class="lib-card is-local" data-libid="${esc(lb.id)}">
                <div class="lib-poster" data-libopen="${esc(lb.id)}" title="${isSys ? "点击查看详情" : "点击查看本地目录详情"}">
                    <img src="${libImgUrl(lb)}" loading="lazy" alt="${esc(lb.name)}">
                    <div class="lib-scrim"></div>
                    <div class="lib-top">
                        <span class="lib-pill local">${isSys ? "系统库" : `${ic("hdd")}本地直通`}</span>
                        <button class="lib-emby-btn" data-librefresh="${esc(lb.id)}" data-libname="${esc(lb.name)}" title="立即触发 Emby 扫描「${esc(lb.name)}」">${ic("refresh")}</button>
                    </div>
                </div>
                <div class="lib-body">
                    <div class="lib-head" data-libopen="${esc(lb.id)}">
                        <div class="lib-name" title="${esc(lb.name)}">${esc(lb.name)}</div>
                        <div class="lib-type">${esc(lb.type_label)}</div>
                    </div>
                    <div class="lib-loc" title="${esc(locStr)}">${esc(isSys ? "Emby 内置库" : locStr)}</div>
                    <div class="lib-actions">
                        <button class="btn btn-ghost btn-xs" data-librefresh="${esc(lb.id)}" data-libname="${esc(lb.name)}">${ic("refresh")}扫描 Emby</button>
                        <div class="r">${isSys ? "" : '<span class="hint">直通播放 · 无需同步</span>'}</div>
                    </div>
                </div>
            </div>`;
        };

        let html = "";
        if (S.libFilter !== "local" && hubLibs.length) {
            html += `<div class="lib-sec-h"><span>115 网盘媒体库</span><span class="badge b-blue">${hubLibs.length}</span><span class="sub">点击海报管理子目录映射，或一键同步整库</span></div>`;
            html += `<div class="lib-grid">${hubLibs.map(renderHubCard).join("")}</div>`;
        }
        if (S.libFilter !== "hub115" && locLibs.length) {
            html += `<div class="lib-sec-h"><span>本地硬盘媒体库</span><span class="badge b-gray">${locLibs.length}</span><span class="sub">由反代直接回源本地盘，无需 STRM 同步</span></div>`;
            html += `<div class="lib-grid">${locLibs.map(renderLocalCard).join("")}</div>`;
        }
        if (S.libFilter !== "hub115" && S.libFilter !== "local" && sysLibs.length) {
            html += `<div class="lib-sec-h"><span>Emby 系统库</span><span class="badge b-gray">${sysLibs.length}</span><span class="sub">合集、播放列表等，不对应媒体目录</span></div>`;
            html += `<div class="lib-grid">${sysLibs.map(renderLocalCard).join("")}</div>`;
        }
        if (S.libFilter !== "local" && unmatched.length) {
            html += `<div class="lib-sec-h"><span>未关联 Emby 媒体库的映射</span><span class="badge b-amber">${unmatched.length}</span><span class="sub">本地目录尚未加入到任何 Emby 媒体库</span></div>`;
            html += `<div class="map-grid">${renderMapCardsHtml(unmatched, { hideCheck: true })}</div>`;
        }
        box.innerHTML = html || `<div class="card empty">当前筛选条件下暂无媒体库</div>`;
    }

    // 库只占某个映射的一部分时，同步/预览按钮提示实际范围
    function wholeDirNote(lb) {
        return (lb.mappings || []).some((m) => m.partial) ? "本库只占映射目录的一部分：会处理整个映射目录，不只本库" : "";
    }

    function openLibDetail(libId) {
        S.openLibId = libId;
        renderLibDetail(libId);
        $("#libDetailModal").classList.add("show");
    }

    function renderLibDetail(libId) {
        const libs = (S.embyLibs && S.embyLibs.libraries) || [];
        const lb = libs.find((x) => x.id === libId);
        if (!lb) { $("#libDetailModal").classList.remove("show"); return; }
        const is115 = lb.kind === "hub115";
        const isSys = lb.kind === "system";
        const whole = wholeDirNote(lb);
        const st = lb.stats || {};
        $("#ldModalTitle").textContent = `Emby 媒体库 · ${lb.name}`;
        $("#ldAddMapBtn").style.display = isSys ? "none" : "";
        $("#ldAddMapBtn").dataset.libid = lb.id;

        const locsHtml = (lb.locations || []).length
            ? `<div class="ld-locs">${lb.locations.map((p) => `<span class="ld-loc-chip">${esc(p)}</span>`).join("")}</div>`
            : "";

        let listHtml = "";
        if (is115) {
            listHtml = `<div class="ld-list">${(lb.mappings || []).map((m) => {
                const db = m.db || {}, v = db.videos || {}, bs = v.by_state || {};
                const tot = Number(v.total || 0), synced = Number(bs.synced || 0);
                const pct = tot ? Math.round((synced / tot) * 100) : 0;
                return `<div class="ld-row ${m.enabled ? "" : "off"}" data-name="${esc(m.name)}">
                    <label class="switch" title="启用/停用"><input type="checkbox" data-ldtoggle="${esc(m.name)}" ${m.enabled ? "checked" : ""}><span></span></label>
                    <div class="ld-row-main">
                        <div class="ld-row-top">
                            <b>${esc(m.display)}</b>
                            <span class="badge b-blue">${esc(groupLabel(m.effective_group))}</span>
                            ${m.display !== m.name ? `<span class="hint mono" style="font-size:11px">${esc(m.name)}</span>` : ""}
                        </div>
                        <div class="ld-row-path" title="${esc(m.cloud)} → ${esc(m.local_root)}">${esc(m.cloud)} → ${esc(m.local_root)}</div>
                        <div class="ld-row-stat">
                            <span>视频 <b>${fmtNum(tot)}</b> (${fmtBytes(v.bytes || 0)})</span>
                            <span>SHA-1 <b style="color:${pct >= 100 ? "var(--success)" : "var(--warn)"}">${pct}%</b></span>
                            <span>字幕 <b>${fmtNum((db.subtitles || {}).total || 0)}</b></span>
                        </div>
                        ${m.partial ? '<div class="hint">以上只统计本库目录；同步、强刷、预览仍处理整个映射目录</div>' : ""}
                    </div>
                    <div class="ld-row-acts">
                        <button class="btn btn-primary btn-xs" data-run1="${esc(m.name)}" data-apply="1" title="优先读本地缓存秒写 STRM（或遵循顶部强刷开关）${m.partial ? "；会处理整个映射目录" : ""}">${ic("play")}同步</button>
                        <button class="btn btn-ghost btn-xs" data-run1="${esc(m.name)}" data-apply="1" data-force="1" title="强制从 115 重新拉取${m.partial ? "整个映射目录" : "此目录"}并更新缓存">${ic("refresh")}强刷</button>
                        <button class="btn btn-ghost btn-xs" data-run1="${esc(m.name)}" data-apply="0" ${m.partial ? 'title="预览整个映射目录"' : ""}>${ic("eye")}预览</button>
                        <button class="btn btn-ghost btn-xs" data-edit="${esc(m.name)}">${ic("edit")}编辑</button>
                    </div>
                </div>`;
            }).join("")}</div>`;
        } else if (isSys) {
            listHtml = `<div class="card empty" style="padding:24px 16px">这是 Emby 的系统库（合集、播放列表等），不对应媒体目录，无需同步。</div>`;
        } else {
            listHtml = `<div class="card empty" style="padding:24px 16px">
                该媒体库位于本地硬盘，播放时由 <b>hub115-proxy</b> 直接零开销回源 Emby 播放，无需生成 115 STRM。<br>
                <span class="hint">如日后要将该媒体库改为 115 网盘同步，可点击左下角「添加子目录映射」。</span>
            </div>`;
        }

        $("#ldBody").innerHTML = `
            <div class="ld-hero">
                <img class="ld-thumb" src="${libImgUrl(lb)}" alt="${esc(lb.name)}">
                <div class="ld-hero-info">
                    <div class="ld-hero-title">
                        <b>${esc(lb.name)}</b>
                        <span class="badge ${is115 ? "b-blue" : "b-gray"}">${esc(lb.type_label)}</span>
                        ${is115 ? `<span class="badge ${st.sha1_pct >= 100 ? "b-green" : "b-amber"}">SHA-1 ${st.sha1_pct || 0}%</span>` : `<span class="badge b-gray">${isSys ? "系统库" : "本地直通"}</span>`}
                    </div>
                    <div class="hint">${is115 ? `关联 ${lb.mapping_count} 个 115 目录（启用 ${lb.enabled_count}）· 共 ${fmtNum(st.videos || 0)} 视频 (${fmtBytes(st.bytes || 0)})` : isSys ? "Emby 内置库" : `Emby 本地文件夹数：${(lb.locations || []).length}`}</div>
                    <div class="ld-hero-acts">
                        ${is115 ? `<button class="btn btn-primary btn-sm" data-libsync="${esc(lb.id)}" data-apply="1" data-force="0" ${!lb.enabled_count ? "disabled" : ""} title="${whole || "复用已缓存的目录树秒级落盘（新目录自动拉云端）"}">${ic("play")}缓存秒写 STRM</button>` : ""}
                        ${is115 ? `<button class="btn btn-ghost btn-sm" data-libsync="${esc(lb.id)}" data-apply="1" data-force="1" ${!lb.enabled_count ? "disabled" : ""} title="${whole || "只重拉本媒体库的 115 云端目录树并刷新缓存"}">${ic("refresh")}强刷本库云端</button>` : ""}
                        ${is115 ? `<button class="btn btn-ghost btn-sm" data-libsync="${esc(lb.id)}" data-apply="0" ${!lb.enabled_count ? "disabled" : ""} title="${whole}">${ic("eye")}预览</button>` : ""}
                        <button class="btn btn-ghost btn-sm" data-librefresh="${esc(lb.id)}" data-libname="${esc(lb.name)}">${ic("tv")}扫描 Emby</button>
                    </div>
                </div>
            </div>
            ${locsHtml}
            ${listHtml}`;
    }

    function setSyncMode(mode) {
        S.syncMode = mode === "dirs" ? "dirs" : "emby";
        localStorage.setItem("hub115_sync_mode", S.syncMode);
        renderSyncPage();
    }

    function renderSyncPage() {
        const ov = S.ov;
        if (!ov) return;
        const pol = ov.sync_policy || {};
        const tag = (name, on) => `<span>${name} <b style="color:${on ? "var(--success)" : "var(--muted)"}">${on ? "开" : "关"}</b></span>`;
        $("#syncPolicyBar").innerHTML = `<span class="hint">当前生效规则：</span>` +
            tag("外挂字幕", !!pol.subtitles) +
            tag("接管旧 STRM", !!pol.adopt) +
            tag("保留原 mtime", pol.preserve_mtime !== false) +
            tag("清理孤儿", pol.prune_orphan !== false) +
            tag("通知 Emby", !!pol.emby);

        const t = ov.totals || {};
        const libs = (S.embyLibs && S.embyLibs.libraries) || [];
        const hubCnt = libs.filter((x) => x.kind === "hub115").length;
        $("#syncTotals").textContent = libs.length
            ? `${libs.length} 个 Emby 媒体库（${hubCnt} 个 115 同步）· ${fmtNum(t.videos || 0)} 视频 (${fmtBytes(t.bytes || 0)})`
            : `启用 ${t.enabled || 0}/${t.mappings || 0} 映射 · 共 ${fmtNum(t.videos || 0)} 视频 (${fmtBytes(t.bytes || 0)})`;

        const isEmby = S.syncMode === "emby";
        $$("#syncModeSeg button").forEach((b) => b.classList.toggle("on", b.dataset.v === S.syncMode));
        $("#libFilterSeg").style.display = isEmby ? "" : "none";
        $("#mapGroupSeg").style.display = isEmby ? "none" : "";
        const selAllBtn = $("#mapSelectAllBtn");
        if (selAllBtn) selAllBtn.style.display = isEmby ? "none" : "";
        $("#libWallWrap").style.display = isEmby ? "" : "none";
        $("#allDirsWrap").style.display = isEmby ? "none" : "";

        if (isEmby) {
            renderLibWall();
        } else {
            const groups = [{ key: "all", label: "全部" }].concat(ov.groups || []);
            $("#mapGroupSeg").innerHTML = groups.map((g) => `<button class="${S.mapFilter === g.key ? "on" : ""}" data-filter="${esc(g.key)}">${esc(g.label)}</button>`).join("");
            const list = (ov.mappings || []).filter((m) => S.mapFilter === "all" || m.effective_group === S.mapFilter);
            $("#mapGrid").innerHTML = list.length ? renderMapCardsHtml(list) : `<div class="card empty" style="grid-column:1/-1">该分组下暂无映射</div>`;
            if (selAllBtn) {
                const allIn = list.length > 0 && list.every((m) => S.selected.has(m.name));
                selAllBtn.textContent = allIn ? "取消全选" : `全选本组 (${list.length})`;
                selAllBtn.disabled = !list.length;
            }
            updateBatchBar();
        }
        renderSyncHistory();
    }

    function updateBatchBar() {
        const n = S.selected.size;
        $("#batchBar").classList.toggle("show", n > 0);
        $("#batchCount").textContent = n;
        const selAllBtn = $("#mapSelectAllBtn");
        if (selAllBtn && S.ov) {
            const list = (S.ov.mappings || []).filter((m) => S.mapFilter === "all" || m.effective_group === S.mapFilter);
            const allIn = list.length > 0 && list.every((m) => S.selected.has(m.name));
            selAllBtn.textContent = allIn ? "取消全选" : `全选本组 (${list.length})`;
            selAllBtn.disabled = !list.length;
        }
    }

    function renderSyncHistory() {
        const list = S.taskHistory || [];
        $("#syncHistTable").innerHTML = list.length
            ? `<table class="tbl"><thead><tr><th>#</th><th>任务</th><th>状态</th><th class="num">耗时</th><th>时间</th><th>操作</th></tr></thead><tbody>${list.map((h) => {
                const st = h.status === "ok" ? '<span class="badge b-green">成功</span>' : h.status === "running" ? '<span class="badge b-blue">运行中</span>' : '<span class="badge b-red">' + esc(h.status) + "</span>";
                return `<tr><td class="mono">#${h.id}</td><td><b>${esc(h.label)}</b></td><td>${st}</td><td class="num">${fmtDur(h.duration)}</td><td class="nowrap hint">${fmtYmdHm(h.started_at)}</td><td><button class="btn btn-ghost btn-xs" data-viewlog="${h.id}">查看日志</button></td></tr>`;
            }).join("")}</tbody></table>`
            : `<table class="tbl"><tbody><tr><td class="empty">暂无历史同步记录</td></tr></tbody></table>`;
    }

    function setSyncView(v) {
        S.syncView = v;
        $$("#syncViewSeg button").forEach((x) => x.classList.toggle("on", x.dataset.v === v));
        $("#syncMapsPane").style.display = v === "maps" ? "" : "none";
        $("#syncConsolePane").style.display = v === "console" ? "" : "none";
        $("#syncHistoryPane").style.display = v === "history" ? "" : "none";
    }

    async function startRun(body, opt) {
        opt = opt || {};
        if (S.master && !S.master.configured) {
            const goLogin = await confirmDlg(
                "尚未登录 115 主账号",
                "同步 STRM 需要先登录 <b>115 主账号（大号冷库）</b> 以读取云端目录树。<br><br>是否现在打开网页扫码登录？（扫码后将自动签发 OpenAPI 令牌，无需命令行）",
                { ok: "立即扫码登录", cancel: "稍后" }
            );
            if (goLogin) openMasterModal("work");
            return;
        }
        let running = S.task && S.task.status === "running" ? S.task : null;
        if (!running) {
            try {
                const st = await api("/api/tasks/status?limit=1");
                if (st && st.current && st.current.status === "running") {
                    updateTask(st.current, true);
                    running = st.current;
                }
            } catch (e) {}
        }
        if (running) {
            const goCon = await confirmDlg(
                "已有同步任务运行中",
                `当前任务 <b>#${esc(running.id)} ${esc(running.label || "同步任务")}</b> 正在运行中，请等待其完成后再启动新的同步任务。`,
                { ok: "查看实时进度", cancel: "知道了" }
            );
            if (goCon) { go("sync"); setSyncView("console"); }
            return;
        }
        const o = readOnceOpts();
        const pol = (S.ov && S.ov.sync_policy) || {};
        const frDefault = ($("#forceRefreshChk") && $("#forceRefreshChk").checked) || false;
        // 字幕与通知 Emby 统一严格遵循「系统设置」；拉树模式默认遵循顶部「强制拉取云端」开关（未勾=缓存加速）
        const req = Object.assign({ subs: true, emby: true, adopt: o.adopt, force_delete: o.force, force_refresh: frDefault, apply: !o.dry }, body);
        if (opt.apply !== undefined) req.apply = opt.apply;
        if (opt.force_refresh !== undefined) req.force_refresh = opt.force_refresh;
        if (req.apply) {
            const warn = [];
            if (req.force_refresh) warn.push('<b style="color:var(--primary-2)">强制拉取云端</b>：重新拉取 115 目录树并刷新本地缓存');
            else warn.push('<b style="color:var(--success)">缓存加速</b>：优先复用本地目录树缓存，0 请求秒级写 STRM（未缓存的新目录自动拉云端）');
            if (req.adopt || pol.adopt) warn.push('<b style="color:var(--warn)">接管旧 STRM</b>：旧路径 STRM 将原地升级为最新 SHA-1（保留原 mtime，Emby 不重扫）');
            if (req.force_delete) warn.push('<b style="color:var(--danger)">突破熔断</b>：放行大批量删除');
            const scope = req.label ? req.label : req.scope === "all" ? "全部启用映射" : req.scope === "group" ? `分组「${groupLabel(req.group)}」` : `映射 ${req.mappings.join(", ")}`;
            if (req.scope === "all" || req.force_delete || (req.force_refresh && req.scope !== "group")) {
                if (!(await confirmDlg("确认落盘同步", `即将按系统设置规则同步 <b>${esc(scope)}</b>。<br><br>${warn.join("<br>")}`, { ok: "开始同步", danger: !!req.force_delete }))) return;
            }
        }
        try {
            const d = await api("/api/tasks/run", { body: req });
            toast(`任务 #${d.task.id} 已启动`, "ok");
            // 单次临时覆写启动后自动复位，防止下次误触发
            $$("#runOpts input[data-opt]").forEach((el) => { el.checked = false; });
            $("#runOpts").style.display = "none";
            S.conLive = true;
            if ($("#conHistBackBtn")) $("#conHistBackBtn").style.display = "none";
            if ($("#conLiveBtn")) $("#conLiveBtn").style.display = "none";
            updateTask(d.task);
            go("sync");
            setSyncView("console");
        } catch (e) { toast(e.message, "err"); }
    }

    async function stopTask() {
        if (!S.task) return;
        if (!(await confirmDlg("终止任务", `确定终止任务 #${S.task.id}？`, { ok: "终止", danger: true }))) return;
        try { await api("/api/tasks/stop", { body: {} }); toast("已发送终止信号", "info"); }
        catch (e) { toast(e.message, "err"); }
    }

    let prevTaskId = null;
    let conProgMapsOpen = false;

    function fmtEtaShort(sec) {
        const t = Math.max(0, Math.round(Number(sec || 0)));
        if (t < 60) return `${t}s`;
        const m = Math.floor(t / 60);
        const s = t % 60;
        if (m < 60) return `${m}m${s}s`;
        const h = Math.floor(m / 60);
        return `${h}h${m % 60}m`;
    }

    function calcProgPct(p) {
        const planned = Math.max(0, Number((p && p.planned) || 0));
        const done = Math.max(0, Number((p && p.done) || 0));
        if (planned > 0) return Math.min(100, Math.floor((done * 100) / planned));
        return (p && (p.state === "done" || p.state === "limit")) ? 100 : 0;
    }

    function renderConProgress(task) {
        const box = $("#conProg");
        if (!box) return;
        const p = (S.conLive && task && task.status === "running" && task.progress && typeof task.progress === "object")
            ? task.progress
            : null;
        if (!p) {
            box.hidden = true;
            return;
        }
        const planned = Math.max(0, Number(p.planned || 0));
        const done = Math.max(0, Number(p.done || 0));
        const need = Math.max(0, Number(p.need || 0));
        const limit = Math.max(0, Number(p.limit || 0));
        const droppedMaps = Number(p.dropped_maps || 0);
        const pct = calcProgPct(p);
        const phaseLbl = p.phase === "subtitles" ? "下载外挂字幕" : "下载元数据";
        const allDroppedWarn = droppedMaps > 0 && Number(p.ok || 0) === 0;

        box.hidden = false;
        box.classList.toggle("is-paused", p.state === "paused");
        box.classList.toggle("is-done", !allDroppedWarn && (p.state === "done" || p.state === "limit"));
        box.classList.toggle("is-warn", allDroppedWarn || p.state === "budget" || p.state === "stopped" || p.state === "failed");

        $("#conProgTitle").textContent = p.mapping ? `${phaseLbl} · ${p.mapping}` : phaseLbl;
        $("#conProgCnt").textContent = `${fmtNum(done)} / ${fmtNum(planned)}（${pct}%）`;
        const bar = $("#conProgBar");
        if (bar) bar.setAttribute("aria-valuenow", String(pct));
        const fill = $("#conProgFill");
        if (fill) fill.style.width = `${pct}%`;

        const okN = fmtNum(p.ok || 0);
        const failN = fmtNum(p.failed || 0);
        const keptN = Number(p.kept || 0);
        const bytesTxt = fmtBytes(p.bytes || 0);
        const statsEl = $("#conProgStats");
        if (statsEl) {
            if (p.state === "paused") {
                const sec = Math.max(1, Number(p.pause_left || 0));
                statsEl.textContent = `115 风控暂停，约 ${sec}s 后自动继续 · 成功 ${okN} · 未成功 ${failN} · 已下 ${bytesTxt} · 预计剩余 —`;
            } else if (p.state === "limit") {
                statsEl.textContent = `本次 ${fmtNum(done)}/${fmtNum(planned)} 已完成 · 成功 ${okN} · 未成功 ${failN} · ${bytesTxt}，其余下次继续`;
            } else if (p.state === "budget") {
                statsEl.textContent = `API 预算用尽，停在 ${fmtNum(done)}/${fmtNum(planned)} · 成功 ${okN} · 未成功 ${failN} · ${bytesTxt}`;
            } else if (p.state === "stopped" || p.state === "failed") {
                statsEl.textContent = `已停在 ${fmtNum(done)}/${fmtNum(planned)} · 成功 ${okN} · 未成功 ${failN} · ${bytesTxt}`;
            } else {
                const parts = [`成功 ${okN}`, `未成功 ${failN}`];
                if (keptN > 0) parts.push(`保留本地 ${fmtNum(keptN)}`);
                parts.push(bytesTxt);
                const fps = Number(p.fps || 0);
                const bps = Number(p.bps || 0);
                if (fps > 0) parts.push(`${fps.toFixed(1)} 个/秒` + (bps > 0 ? ` (${fmtBytes(bps)}/s)` : ""));
                const etaTxt = (p.eta != null && Number(p.eta) > 0) ? `剩余约 ${fmtEtaShort(p.eta)}` : "剩余 —";
                parts.push(etaTxt);
                statsEl.textContent = parts.join(" · ");
            }
        }

        const limEl = $("#conProgLimit");
        if (limEl) {
            if (limit > 0 && need > planned) {
                limEl.hidden = false;
                limEl.textContent = `本地共缺 ${fmtNum(need)} 个，本次上限 ${fmtNum(limit)} 个，其余 ${fmtNum(Math.max(0, need - planned))} 个下次继续`;
            } else {
                limEl.hidden = true;
            }
        }

        const fileEl = $("#conProgFile");
        if (fileEl) {
            const fname = String(p.file || "");
            fileEl.textContent = fname;
            fileEl.title = fname;
        }

        const mapsBtn = $("#conProgMapsBtn");
        const mapsEl = $("#conProgMaps");
        const mapsArr = Array.isArray(p.maps) ? p.maps : [];
        const mapsTotal = Math.max(mapsArr.length, Number(p.maps_total || 0));
        if (mapsBtn && mapsEl) {
            const showMaps = mapsTotal > 1;
            mapsBtn.hidden = !showMaps;
            mapsBtn.textContent = (conProgMapsOpen ? "▾ " : "▸ ") + `各映射进度 (${mapsTotal})`;
            mapsEl.hidden = !(showMaps && conProgMapsOpen);
            if (showMaps && conProgMapsOpen) {
                mapsEl.innerHTML = mapsArr.map((m) =>
                    `<div class="con-prog-map-row"><span class="con-prog-map-nm" title="${esc(m.name || "")}">${esc(m.name || "")}</span><span class="con-prog-map-st">${fmtNum(m.done || 0)}/${fmtNum(m.need || 0)} · 成 ${fmtNum(m.ok || 0)} / 未 ${fmtNum(m.failed || 0)}</span></div>`
                ).join("");
            }
        }
    }

    function updateTask(task, silent) {
        const running = task && task.status === "running";
        S.task = running ? task : null;
        $("#taskPill").classList.toggle("show", !!running);
        $("#syncNavDot").classList.toggle("show", !!running);
        $("#conStopBtn").style.display = running ? "" : "none";
        if (running) {
            let pillTxt = task.label || "同步中";
            const p = task.progress;
            if (p && typeof p === "object") {
                const pct = calcProgPct(p);
                const tag = p.phase === "subtitles" ? "字幕" : "元数据";
                pillTxt += p.state === "paused"
                    ? ` · ${tag}暂停 ${Math.max(1, Number(p.pause_left || 0))}s`
                    : ` · ${tag} ${pct}%`;
            }
            $("#taskPillText").textContent = pillTxt;
        }
        if (S.conLive) {
            if (task) {
                $("#conTitle").textContent = `#${task.id} ${task.label || "同步任务"}`;
                $("#conMeta").textContent = running ? "运行中…" : `状态: ${task.status} · 耗时 ${fmtDur(task.duration)}`;
            }
            if (task && task.id !== prevTaskId) {
                prevTaskId = task.id;
                conProgMapsOpen = false;
                $("#conBody").textContent = "";
                S.conCount = 0;
            }
        }
        renderConProgress(task);
        if (!silent && !running && prevTaskId) {
            loadSyncPage(true).catch(() => {});
        }
    }

    function appendConsole(lines) {
        if (!S.conLive || !lines || !lines.length) return;
        const box = $("#conBody");
        if (S.conCount === 0) box.textContent = "";
        const frag = document.createDocumentFragment();
        for (const it of lines) {
            const div = document.createElement("div");
            div.textContent = Array.isArray(it) ? it[1] : String(it);
            frag.appendChild(div);
            S.conCount++;
        }
        box.appendChild(frag);
        while (box.childNodes.length > 2500) box.removeChild(box.firstChild);
        if (S.autoScroll) box.scrollTop = box.scrollHeight;
    }

    let sse = null, sseSeq = 0;
    function connectSSE() {
        if (sse) { try { sse.close(); } catch (e) {} }
        sse = new EventSource("/api/tasks/stream?since=" + sseSeq);
        sse.onmessage = (ev) => {
            try {
                const d = JSON.parse(ev.data);
                if (d.seq) sseSeq = d.seq;
                if (d.task !== undefined) updateTask(d.task, false);
                if (d.lines && d.lines.length) appendConsole(d.lines);
            } catch (e) {}
        };
        sse.onerror = () => { try { sse.close(); } catch (e) {} setTimeout(connectSSE, 4000); };
    }

    async function viewLog(tid) {
        try {
            const r = await fetch("/api/tasks/log/" + encodeURIComponent(tid), { credentials: "same-origin" });
            if (!r.ok) throw new Error("日志不存在");
            S.conLive = false;
            renderConProgress(null);
            if ($("#conHistBackBtn")) $("#conHistBackBtn").style.display = "";
            $("#conLiveBtn").style.display = "";
            $("#conTitle").textContent = `历史任务 #${tid}`;
            $("#conMeta").textContent = "只读回看";
            $("#conBody").textContent = await r.text();
            setSyncView("console");
        } catch (e) { toast(e.message, "err"); }
    }

    // ============================================================ 3. 用户管理（NextEmby 风格）
    let avatarVer = Date.now(), avatarTargetUid = null, editUserId = null;
    let detailUid = null, detailTab = "history", detailOffset = 0, detailItems = [], detailTotal = 0;
    const avatarUrl = (uid) => `/api/users/avatar/${encodeURIComponent(uid)}?v=${avatarVer}`;

    async function loadUsersPage() {
        const [u, inv] = await Promise.all([api("/api/users"), api("/api/invites")]);
        S.usersData = u;
        S.invites = inv.invites || [];
        renderUsersTable();
        renderInvitesTable();
    }

    function renderUsersTable() {
        const all = S.usersData.users || [];
        const q = ($("#userSearch") ? $("#userSearch").value : "").trim().toLowerCase();
        const us = q ? all.filter((u) => (u.name || "").toLowerCase().includes(q) || (u.emby_user_id || "").toLowerCase().includes(q) || (u.note || "").toLowerCase().includes(q)) : all;
        const onlineN = S.usersData.online_count || all.filter((u) => u.online).length;
        const disabledN = all.filter((u) => !u.enabled).length;
        const expiredN = all.filter((u) => u.expires_at && Date.parse(u.expires_at) < Date.now()).length;
        const ownN = all.filter((u) => u.mode === "own").length;
        $("#usersMetaBar").innerHTML = `<span class="u-stat ok">在线: <b>${onlineN}/${all.length}</b></span>` +
            `<span class="u-stat ${disabledN ? "warn" : ""}">停用: <b>${disabledN}</b></span>` +
            `<span class="u-stat ${expiredN ? "warn" : ""}">到期: <b>${expiredN}</b></span>` +
            `<span class="u-stat">自备 115: <b>${ownN}</b></span>` +
            (!S.usersData.has_emby_api_key ? `<span class="hint" style="margin-left:auto">在「系统设置」填入 Emby API Key 即可同步用户与换头像</span>` : "");

        const M = { own: ["自备", "b-violet"], assigned: ["指定", "b-blue"], pool: ["池化", "b-cyan"], master: ["大号", "b-amber"], local: ["本地", "b-gray"], deny: ["禁止", "b-red"] };
        const maxPlays = Math.max(10, ...all.map((u) => Number(u.month_plays || 0)));
        $("#usersTable").innerHTML = us.length
            ? `<table class="tbl"><thead><tr><th>用户名</th><th>到期日期</th><th>网盘状态</th><th>活跃度</th><th class="num">24h 播放 / 秒传</th><th>操作</th></tr></thead><tbody>${us.map((u) => {
                const [mt, mc] = M[u.mode] || [u.mode, "b-gray"];
                let target = '<span class="hint">负载均衡池</span>';
                if (u.mode === "own") target = u.own_uid_masked ? `<span class="mono">${esc(u.own_uid_masked)}</span> <span class="badge ${u.own_state === "active" ? "b-green" : "b-red"}">${u.own_state === "active" ? "正常" : esc(u.own_state)}</span>` : '<span class="badge b-amber">待扫码</span>';
                else if (u.mode === "assigned") target = u.assigned_name ? `<b>${esc(u.assigned_name)}</b> <span class="mono hint">${esc(u.assigned_uid_masked || "")}</span>` : '<span class="badge b-red">未指定</span>';
                else if (u.mode === "pool") {
                    const ps = S.usersData.pool_accounts || [];
                    target = ps.length ? `<span>${esc(ps[0].name)}${ps.length > 1 ? ` 等 ${ps.length} 池` : ""}</span> <span class="badge b-green">正常</span>` : '<span class="badge b-amber">池为空</span>';
                } else if (u.mode === "local") target = '<span class="hint">本地直通</span>';
                else if (u.mode === "master") target = '<span class="badge b-amber">大号直连</span>';
                else if (u.mode === "deny") target = '<span class="badge b-red">已禁止</span>';

                const plays30 = Number(u.month_plays || 0);
                const pct = plays30 > 0 ? Math.max(8, Math.min(100, Math.round((plays30 / maxPlays) * 100))) : 0;
                const reg = (u.last_region || "").trim();
                const cli = (u.last_client || "").trim();
                const hasGeo = reg && reg !== "公网" && reg !== "未知位置";
                const locTxt = u.last_ip
                    ? (hasGeo ? `${reg}${cli ? ` · ${cli}` : ""}` : `${reg || "公网"}${cli ? ` ${cli}` : ""} · ${u.last_ip}`)
                    : "暂无记录";
                const locTip = u.last_ip ? `${reg || "公网"}${cli ? ` · ${cli}` : ""} · ${u.last_ip}（点击查看播放记录与 IP 分布）` : "查看播放记录与 IP";
                const expBad = u.expires_at && Date.parse(u.expires_at) < Date.now();
                const expTxt = u.expires_at ? `<span class="${expBad ? "badge b-red" : "nowrap"}">${fmtIso(u.expires_at).slice(0, 10)}</span>` : '<span class="hint">永不过期</span>';
                return `<tr${u.enabled ? "" : ' style="opacity:.52"'}>
                    <td><div class="u-cell">
                        <div class="u-av-wrap" data-pickavatar="${esc(u.emby_user_id)}" title="点击更换头像">
                            <img data-avatar-uid="${esc(u.emby_user_id)}" src="${avatarUrl(u.emby_user_id)}" alt="">
                            <div class="u-av-mask">${ic("camera")}</div>
                            ${u.online ? '<span class="u-dot"></span>' : ""}
                        </div>
                        <div style="min-width:0">
                            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                                <b>${esc(u.name)}</b><span class="badge ${mc}">${mt}</span>
                                ${u.online ? `<span class="badge b-green">${u.online_streams} 路在线</span>` : ""}
                            </div>
                            ${u.note ? `<div class="hint" style="font-size:11.5px">${esc(u.note)}</div>` : ""}
                        </div>
                    </div></td>
                    <td>${expTxt}</td>
                    <td>${target}</td>
                    <td><div class="u-act" data-userdetail="${esc(u.emby_user_id)}" title="${esc(locTip)}"><div class="u-bar"><i style="width:${pct}%"></i></div><div class="u-act-sub">${esc(locTxt)}</div></div></td>
                    <td class="num"><b>${fmtNum(u.today_plays || 0)}</b> / ${fmtNum(u.today_xfers || 0)}<div class="hint" style="font-size:11px">累计 ${fmtNum(u.total_plays || 0)}</div></td>
                    <td><div class="act-row">
                        <button class="btn btn-ghost btn-xs" data-userdetail="${esc(u.emby_user_id)}">${ic("history")}记录</button>
                        <button class="btn btn-ghost btn-xs" data-useredit="${esc(u.emby_user_id)}">编辑</button>
                        <button class="icon-btn" data-usertoggle="${esc(u.emby_user_id)}" data-enabled="${u.enabled ? "0" : "1"}" title="${u.enabled ? "停用" : "启用"}">${ic(u.enabled ? "ban" : "checkc")}</button>
                    </div></td>
                </tr>`;
            }).join("")}</tbody></table>`
            : `<table class="tbl"><tbody><tr><td class="empty">${q ? "无匹配用户" : "暂无用户，点击右上角「同步 Emby 用户」一键导入。"}</td></tr></tbody></table>`;
    }

    function renderInvitesTable() {
        const list = S.invites || [];
        $("#invitesTable").innerHTML = list.length
            ? `<table class="tbl"><thead><tr><th>前缀</th><th>限定账号</th><th class="num">已用 / 上限</th><th>过期时间</th><th>状态</th><th>备注</th><th>操作</th></tr></thead><tbody>${list.map((inv) => {
                const ex = inv.max_uses > 0 && inv.used >= inv.max_uses;
                const exp = inv.expires_at && Date.parse(inv.expires_at) < Date.now();
                const st = inv.revoked ? '<span class="badge b-gray">已撤销</span>' : ex ? '<span class="badge b-blue">已用尽</span>' : exp ? '<span class="badge b-amber">已过期</span>' : '<span class="badge b-green">有效</span>';
                return `<tr><td class="mono">${esc(inv.token_prefix)}</td><td>${esc(inv.bind_emby_name || "任意 Emby 用户")}</td><td class="num">${inv.used} / ${inv.max_uses || "∞"}</td><td class="nowrap">${inv.expires_at ? fmtIso(inv.expires_at) : "永不过期"}</td><td>${st}</td><td>${esc(inv.note || "")}</td><td>${!inv.revoked ? `<button class="btn btn-soft-danger btn-xs" data-invrevoke="${inv.id}">撤销</button>` : ""}</td></tr>`;
            }).join("")}</tbody></table>`
            : `<table class="tbl"><tbody><tr><td class="empty">尚未生成过邀请链接</td></tr></tbody></table>`;
    }

    function openAvatarPicker(uid) {
        avatarTargetUid = uid;
        const inp = $("#avatarFileInput");
        inp.value = "";
        inp.click();
    }
    async function handleAvatarSelected(file) {
        if (!file || !avatarTargetUid) return;
        const uid = avatarTargetUid;
        try {
            const dataUrl = await new Promise((resolve, reject) => {
                const r = new FileReader();
                r.onerror = () => reject(new Error("读取图片失败"));
                r.onload = () => {
                    const img = new Image();
                    img.onerror = () => reject(new Error("图片格式不支持"));
                    img.onload = () => {
                        const c = document.createElement("canvas"); c.width = c.height = 256;
                        const s = Math.min(img.width, img.height);
                        c.getContext("2d").drawImage(img, (img.width - s) / 2, (img.height - s) / 2, s, s, 0, 0, 256, 256);
                        resolve(c.toDataURL("image/jpeg", 0.9));
                    };
                    img.src = r.result;
                };
                r.readAsDataURL(file);
            });
            toast("正在同步头像到 Emby…", "info");
            const res = await api("/api/users/avatar", { body: { emby_user_id: uid, data_url: dataUrl } });
            avatarVer = res.ts || Date.now();
            $$(`img[data-avatar-uid="${CSS.escape(uid)}"]`).forEach((im) => { im.src = avatarUrl(uid); });
            if (editUserId === uid) $("#ufAvatarImg").src = avatarUrl(uid);
            if (detailUid === uid) $("#udAvatar").src = avatarUrl(uid);
            toast("头像已同步到 Emby", "ok");
        } catch (e) { toast(e.message, "err"); }
    }

    function openUserModal(uid) {
        editUserId = uid;
        const u = (S.usersData.users || []).find((x) => x.emby_user_id === uid);
        if (!u) return;
        $("#userModalTitle").textContent = `编辑用户 · ${u.name}`;
        $("#ufAvatarImg").src = avatarUrl(uid);
        $("#ufAvatarName").textContent = u.name;
        $("#ufAvatarUid").textContent = u.emby_user_id;
        $("#ufMode").value = u.mode;
        const ps = S.usersData.pool_accounts || [];
        $("#ufAcc").innerHTML = `<option value="">-- 选择小号 --</option>` + ps.map((a) => `<option value="${a.id}">${esc(a.name)} (${esc(a.uid_masked)})</option>`).join("");
        $("#ufAcc").value = u.assigned_account_id ? String(u.assigned_account_id) : "";
        $("#ufStreams").value = u.max_streams || 3;
        $("#ufDaily").value = u.daily_transfer_limit ?? 200;
        $("#ufExp").value = u.expires_at || "";
        $("#ufNote").value = u.note || "";
        $("#ufEnabled").checked = !!u.enabled;
        $("#ufTrans").checked = !!u.allow_transcode;
        $("#ufNewPwd").value = "";
        $("#ufAccField").style.display = u.mode === "assigned" ? "" : "none";
        $("#userModal").classList.add("show");
    }

    function genRandPwd(len) {
        const chars = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789";
        let s = "";
        for (let i = 0; i < (len || 10); i++) s += chars[Math.floor(Math.random() * chars.length)];
        return s;
    }

    function openCreateUserModal() {
        const us = S.usersData.users || [];
        const ps = S.usersData.pool_accounts || [];
        $("#cuName").value = "";
        $("#cuPwd").value = genRandPwd(10);
        $("#cuTpl").innerHTML = `<option value="">不继承（使用 Emby 默认权限）</option>` + us.map((u) => `<option value="${esc(u.emby_user_id)}">${esc(u.name)}</option>`).join("");
        $("#cuTpl").value = S.usersData.template_emby_user_id || "";
        const defMode = S.usersData.default_user_mode || "pool";
        $("#cuMode").value = ["pool", "assigned", "own", "local", "master"].includes(defMode) ? defMode : "pool";
        $("#cuAcc").innerHTML = `<option value="">-- 选择小号 --</option>` + ps.map((a) => `<option value="${a.id}">${esc(a.name)} (${esc(a.uid_masked)})</option>`).join("");
        if (ps.length === 1) $("#cuAcc").value = String(ps[0].id);
        $("#cuStreams").value = 3;
        $("#cuDaily").value = S.usersData.daily_transfer_limit ?? 200;
        $("#cuExp").value = "";
        $("#cuNote").value = "";
        $("#cuGenInv").checked = true;
        $("#cuAccField").style.display = $("#cuMode").value === "assigned" ? "" : "none";
        $("#cuInvWrap").style.display = $("#cuMode").value === "own" ? "" : "none";
        $("#cuResult").style.display = "none";
        $("#cuSubmitBtn").disabled = false;
        $("#createUserModal").classList.add("show");
    }

    async function openUserDetail(uid, reset) {
        detailUid = uid;
        if (reset !== false) {
            detailTab = "history"; detailOffset = 0; detailItems = [];
            $$("#udTabSeg button").forEach((x) => x.classList.toggle("on", x.dataset.v === "history"));
            $("#udHistoryPane").style.display = ""; $("#udIpsPane").style.display = "none";
        }
        try {
            const d = await api(`/api/users/detail?uid=${encodeURIComponent(uid)}&limit=20&offset=${detailOffset}`);
            const u = d.user || {};
            $("#udAvatar").src = avatarUrl(uid);
            $("#udTitle").textContent = `${u.name || uid}`;
            const M = { own: ["自备", "b-violet"], assigned: ["指定", "b-blue"], pool: ["池化", "b-cyan"], master: ["大号", "b-amber"], local: ["本地", "b-gray"], deny: ["禁止", "b-red"] };
            const [mt, mc] = M[u.mode] || [u.mode || "-", "b-gray"];
            $("#udBadge").innerHTML = `<span class="badge ${mc}">${mt}</span>`;
            const h = d.history || { total: 0, items: [], has_more: false };
            detailTotal = Number(h.total || 0);
            detailItems = detailOffset === 0 ? (h.items || []) : detailItems.concat(h.items || []);
            detailOffset = detailItems.length;
            const TIER = { PROBE: ["全域探测", "b-green"], HIT: ["直链命中", "b-cyan"], O2T: ["大号秒传", "b-blue"], R2T: ["中转秒传", "b-violet"], "O2R+R2T": ["两跳秒传", "b-violet"], MASTER: ["大号直连", "b-amber"], LOCAL: ["本地", "b-gray"] };
            $("#udHistoryList").innerHTML = detailItems.length
                ? detailItems.map((it) => {
                    const [tl, tc] = TIER[it.tier] || [it.tier || "-", "b-gray"];
                    const ok = Number(it.status) === 302 || Number(it.status) === 200;
                    return `<div class="hist-row">
                        <div style="min-width:0"><div class="hist-title" title="${esc(it.name || "")}">${esc(cleanMediaTitle(it.name || "-"))}</div>
                        <div class="hist-sub"><span class="badge ${ok ? tc : "b-red"}" style="padding:1px 6px;font-size:10.5px">${ok ? tl : `失败 ${it.status}`}</span><span>${esc(it.account_name || "-")}</span><span>${it.ms || 0}ms</span></div></div>
                        <div class="hist-time">${ic("clock")} ${fmtShortTs(it.ts)}</div>
                        <div class="hist-meta"><div>${esc(it.client_type || "其他")}</div><div class="hint" style="font-size:11px" title="${esc(it.ip || "")}">${esc(it.region || it.ip || "")}${it.region && it.ip ? ` <span class="mono" style="opacity:.72">${esc(it.ip)}</span>` : ""}</div></div>
                    </div>`;
                }).join("")
                : `<div class="empty" style="padding:26px 0">暂无播放记录</div>`;
            $("#udMoreWrap").hidden = !h.has_more;

            const ips = d.ip_stats || [];
            $("#udIpList").innerHTML = ips.length
                ? ips.map((x) => `<div class="ip-row"><span class="ip-reg">${esc(x.region)}</span><span class="ip-cli">${esc(x.client_type)}</span><span class="ip-addr">${esc(x.ip)}</span><span class="ip-time">${fmtShortTs(x.last_ts)}</span><span class="cnt-pill">${fmtNum(x.count)}次</span></div>`).join("")
                : `<div class="empty" style="padding:26px 0">暂无 IP 访问统计</div>`;
            $("#udSummary").textContent = `共 ${fmtNum(detailTotal)} 条播放记录 · ${ips.length} 条 IP 分布`;
            $("#userDetailModal").classList.add("show");
        } catch (e) { toast(e.message, "err"); }
    }

    // ============================================================ 4. 账号与缓存（大号冷库 + 小号池）
    let editAccId = null, accQrSid = null, accQrTimer = null, accQrOk = false;
    let masterRole = "work", masterQrSid = null, masterQrTimer = null, masterQrOk = false, masterSaving = false;
    function stopAccQr() { if (accQrTimer) { clearTimeout(accQrTimer); accQrTimer = null; } }
    function stopMasterQr() { if (masterQrTimer) { clearTimeout(masterQrTimer); masterQrTimer = null; } }

    function syncMasterUI(m) {
        if (!m) return;
        S.master = m;
        const needSetup = !m.configured;
        const bannerHtml = needSetup
            ? `<div class="sb-ic">${ic("key")}</div>
               <div class="sb-body">
                   <b>第一步：尚未登录 115 主账号（大号冷库）</b>
                   <span>大号仅用于同步云端目录树、生成 STRM 与扫描 MediaInfo（不承担播放流量）。扫码保存后自动签发 OpenAPI 令牌并拉起网关，全程免命令行。</span>
               </div>
               <div class="sb-acts">
                   <button class="btn btn-primary btn-sm" type="button" data-openmaster="work">${ic("key")}扫码登录主账号</button>
                   <button class="btn btn-ghost btn-sm" type="button" data-gotopool="1">前往账号与缓存</button>
               </div>`
            : "";
        ["#dashMasterBanner", "#syncMasterBanner"].forEach((sel) => {
            const el = $(sel);
            if (!el) return;
            el.innerHTML = bannerHtml;
            el.style.display = needSetup ? "flex" : "none";
        });
        renderMasterCard();
    }

    function renderMasterCard() {
        const box = $("#masterAccountCard");
        if (!box) return;
        const m = S.master;
        if (!m) { box.innerHTML = ""; return; }
        if (!m.configured) {
            box.innerHTML = `<div class="master-card unconfigured">
                <div class="master-l">
                    <div class="master-ic">${ic("key")}</div>
                    <div>
                        <div class="master-ttl">115 主账号（大号冷库） <span class="badge b-amber">未登录</span></div>
                        <div class="master-meta">
                            <span>用于目录树同步、STRM 生成与 MediaInfo 扫描（0 播放流量）</span>
                            <span class="hint">落盘路径: <code>${esc(m.cookie_path || "")}</code></span>
                        </div>
                    </div>
                </div>
                <div class="master-acts">
                    <button class="btn btn-primary btn-sm" type="button" data-openmaster="work">${ic("key")}扫码登录主账号</button>
                </div>
            </div>`;
            return;
        }
        const openBadge = m.open_ready
            ? '<span class="badge b-green">OpenAPI 已签发</span>'
            : '<span class="badge b-amber">OpenAPI 待签发</span>';
        const authBadge = m.auth_disabled
            ? '<span class="badge b-gray">续登母端已禁用</span>'
            : m.auth_configured
                ? `<span class="badge b-cyan">续登母端 · ${esc(m.auth_app || "已配置")}</span>`
                : '<span class="badge b-gray">未配续登母端</span>';
        const liveBadge = m.live_checked
            ? (m.live_ok ? '<span class="badge b-green">在线正常</span>' : `<span class="badge b-red" title="${esc(m.live_error || "")}">验活失败</span>`)
            : '<span class="badge b-blue">已配置</span>';
        const vipBadge = m.vip_level || m.vip_expire_text
            ? `<span class="badge ${m.vip_active ? "b-gold" : "b-gray"}">${esc(m.vip_level || "会员")}${m.vip_expire_text ? " · " + esc(m.vip_expire_text) : ""}</span>`
            : "";
        const nameTag = m.user_name ? `<span>昵称 <b>${esc(m.user_name)}</b></span>` : "";
        let spaceHtml = "";
        if (m.space_total > 0) {
            const rem = m.space_remain !== undefined ? m.space_remain : Math.max(0, m.space_total - m.space_used);
            const pct = Math.max(0, Math.min(100, (m.space_used * 100) / m.space_total));
            const lowCls = pct >= 90 ? " low" : "";
            spaceHtml = `<div class="master-space">
                <div class="master-space-row">
                    <span>已用 <b>${fmtBytes(m.space_used)}</b> <span class="hint">(${pct.toFixed(1)}%)</span></span>
                    <span class="sp-rem${lowCls}">剩余可用 <b>${fmtBytes(rem)}</b></span>
                    <span>总空间 <b>${fmtBytes(m.space_total)}</b></span>
                </div>
                <div class="master-space-bar"><i style="width:${pct.toFixed(2)}%"></i></div>
            </div>`;
        }
        box.innerHTML = `<div class="master-card">
            <div class="master-l">
                <div class="master-ic">${ic("shield")}</div>
                <div>
                    <div class="master-ttl">
                        115 主账号（大号冷库） ${liveBadge} ${vipBadge} ${openBadge} ${authBadge}
                    </div>
                    <div class="master-meta">
                        ${nameTag}
                        <span>UID <b class="mono">${esc(m.uid_masked || "****")}</b></span>
                        <span>设备端 <b>${esc(m.app || "-")}</b></span>
                        <span class="hint" title="${esc(m.cookie_path || "")}">Cookie 受保护 (0600)</span>
                    </div>
                </div>
            </div>
            <div class="master-acts">
                <button class="btn btn-ghost btn-xs" type="button" id="masterVerifyBtn">${ic("refresh")}验证 &amp; 刷空间</button>
                ${m.auth_disabled ? "" : `<button class="btn btn-ghost btn-xs" type="button" data-openmaster="auth">${m.auth_configured ? "更换续登母端" : "配置续登母端"}</button>`}
                <button class="btn btn-primary btn-xs" type="button" data-openmaster="work">${ic("key")}扫码重登 / 换号</button>
            </div>
            ${spaceHtml}
        </div>`;
    }

    function setMasterRole(role) {
        masterRole = role === "auth" ? "auth" : "work";
        stopMasterQr(); masterQrSid = null; masterQrOk = false;
        $$("#masterRoleSeg button").forEach((b) => b.classList.toggle("on", b.dataset.role === masterRole));
        $("#mfQrBox").style.display = "none";
        $("#mfCookie").value = "";
        const m = S.master || {};
        if (masterRole === "auth") {
            $("#masterModalTitle").textContent = "配置主账号双 Cookie 续登母端（可选）";
            $("#masterRoleHint").textContent = "母端绑定另一个闲置设备端（例如 qipad / 鸿蒙），工作端失效时自动无感重签。注意：必须使用同一个 115 大号扫码，且设备端绝不能与当前工作端（" + (m.app || "wechatmini") + "）相同！";
            $("#mfQrApp").value = (m.app === "qipad") ? "harmony" : "qipad";
            $("#mfPathHint").textContent = "保存后自动与主账号工作 Cookie 配合实现无人值守续登。";
        } else {
            $("#masterModalTitle").textContent = m.configured ? "更换 / 重登 115 主账号（大号冷库）" : "登录 115 主账号（大号冷库）";
            $("#masterRoleHint").textContent = "大号仅用于同步云端目录树、生成 STRM 与扫描 MediaInfo，不承担对外播放流量；保存后自动免扫码签发官方 OpenAPI 令牌，Docker 容器将自动拉起 MediaInfo 网关。";
            $("#mfQrApp").value = "wechatmini";
            $("#mfPathHint").textContent = m.cookie_path ? ("保存路径: " + m.cookie_path) : "";
        }
    }

    function openMasterModal(role) {
        setMasterRole(role || "work");
        $("#masterModal").classList.add("show");
    }

    let masterAutoProbed = false;
    async function loadPoolPage() {
        const [p, px] = await Promise.all([api("/api/pool/accounts"), api("/api/proxy/status")]);
        S.poolData = p;
        S.proxyData = px;
        if (p.master) syncMasterUI(p.master);
        renderPoolPage();
        if (p.master && p.master.configured && !p.master.profile_at && !masterAutoProbed) {
            masterAutoProbed = true;
            api("/api/master/verify", { body: {} }).then((r) => { if (r && r.master) syncMasterUI(r.master); }).catch(() => {});
        }
    }

    function renderPoolPage() {
        const accs = (S.poolData && S.poolData.accounts) || [];
        const px = S.proxyData || { sessions: [], cache: { links: [], negative: [] } };
        const sess = px.sessions || [];
        const links = (px.cache && px.cache.links) || [];
        const negs = (px.cache && px.cache.negative) || [];

        $("#sessCntTag").textContent = sess.length ? `(${sess.length})` : "";
        $("#cacheCntTag").textContent = links.length ? `(${links.length})` : "";
        $("#negCntTag").textContent = negs.length ? `(${negs.length})` : "";

        $("#poolWorkers").innerHTML = accs.length
            ? `<table class="tbl"><thead><tr><th>名称 / UID</th><th>角色</th><th>状态</th><th>秒存目录与配额</th><th>网盘空间</th><th class="num">缓存 / 并发</th><th>操作</th></tr></thead><tbody>${accs.map((a) => {
                const role = a.kind === "relay" ? '<span class="badge b-violet">中转护盾</span>' : '<span class="badge b-blue">播放小号</span>';
                const st = !a.enabled ? '<span class="badge b-gray">停用</span>' : a.state === "active" ? '<span class="badge b-green">健康</span>' : '<span class="badge b-red">' + esc(a.state) + "</span>";
                const sp = a.space_total > 0 ? `${fmtBytes(a.space_used)} / ${fmtBytes(a.space_total)}` : "-";
                return `<tr><td><b>${esc(a.name)}</b><div class="mono hint">${esc(a.uid_masked)}</div></td><td>${role}</td><td>${st}</td><td><code>${esc(a.cache_dir_path)}</code><div class="hint">配额 ${fmtBytes(a.cache_quota_bytes)}</div></td><td class="nowrap">${sp}</td><td class="num">${fmtNum(a.cached_files)} (${fmtBytes(a.cached_bytes)})<div class="hint">上限 ${a.max_concurrent} 路</div></td><td><div class="act-row"><button class="btn btn-ghost btn-xs" data-accscan="${a.id}">扫描目录</button><button class="btn btn-ghost btn-xs" data-accspace="${a.id}">刷新空间</button><button class="btn btn-ghost btn-xs" data-accedit="${a.id}">编辑</button></div></td></tr>`;
            }).join("")}</tbody></table>`
            : `<table class="tbl"><tbody><tr><td class="empty">暂无播放小号，点击右上角「添加小号 / 中转号」即可扫码或粘贴 Cookie 加密入库。</td></tr></tbody></table>`;

        $("#proxySessions").innerHTML = sess.length
            ? `<table class="tbl"><thead><tr><th>用户</th><th>小号</th><th>客户端</th><th>影片</th><th>IP</th><th>活跃</th><th>操作</th></tr></thead><tbody>${sess.map((s) =>
                `<tr><td><b>${esc(s.emby_user_name)}</b></td><td>${esc(s.account_name)}</td><td>${esc(s.client_type)}</td><td class="ell" title="${esc(s.file_name)}">${esc(cleanMediaTitle(s.file_name))}</td><td class="mono">${esc(s.ip)}</td><td>${s.idle_sec}s 前</td><td><button class="btn btn-soft-danger btn-xs" data-killsess="${esc(s.session_key)}">熔断</button></td></tr>`
            ).join("")}</tbody></table>`
            : `<table class="tbl"><tbody><tr><td class="empty">当前无活跃播放会话</td></tr></tbody></table>`;

        $("#proxyLinkCache").innerHTML = links.length
            ? `<table class="tbl"><thead><tr><th>小号</th><th>客户端</th><th>影片</th><th class="num">命中</th><th class="num">剩余</th><th>操作</th></tr></thead><tbody>${links.map((x) =>
                `<tr><td>${esc(x.account_name)}</td><td>${esc(x.client_type)}</td><td class="ell" title="${esc(x.file_name)}">${esc(cleanMediaTitle(x.file_name))}</td><td class="num">${x.hits}</td><td class="num">${Math.round(x.ttl_left / 60)}m</td><td><button class="btn btn-ghost btn-xs" data-delcache="${esc(x.account_key)}|${esc(x.pickcode)}|${esc(x.ua_fp)}">清除</button></td></tr>`
            ).join("")}</tbody></table>`
            : `<table class="tbl"><tbody><tr><td class="empty">直链缓存为空</td></tr></tbody></table>`;

        $("#proxyNegCache").innerHTML = negs.length
            ? `<table class="tbl"><thead><tr><th>SHA-1</th><th>影片</th><th>原因</th><th class="num">剩余</th><th>操作</th></tr></thead><tbody>${negs.map((x) =>
                `<tr><td class="mono">${esc(x.key.slice(0, 14))}…</td><td class="ell">${esc(x.file_name || "-")}</td><td>${esc(x.reason)}</td><td class="num">${Math.round(x.ttl_left / 60)}m</td><td><button class="btn btn-ghost btn-xs" data-delneg="${esc(x.key)}">解除</button></td></tr>`
            ).join("")}</tbody></table>`
            : `<table class="tbl"><tbody><tr><td class="empty">当前无防穿透锁定项</td></tr></tbody></table>`;
    }

    function openAccModal(accId) {
        stopAccQr(); accQrSid = null; accQrOk = false; editAccId = accId || null;
        const a = accId ? ((S.poolData && S.poolData.accounts) || []).find((x) => x.id === accId) : null;
        $("#accModalTitle").textContent = a ? `编辑账号 · ${a.name}` : "添加播放小号 / 中转号";
        $("#afKind").value = a ? a.kind : "pool";
        $("#afName").value = a ? a.name : "";
        $("#afDir").value = a ? a.cache_dir_path : ((S.poolData && S.poolData.default_cache_dir) || "/最近接收");
        $("#afQuota").value = a ? Math.max(1, Math.round(a.cache_quota_bytes / (1024 ** 3))) : ((S.poolData && S.poolData.default_cache_quota_gb) || 5120);
        $("#afConc").value = a ? a.max_concurrent : 5;
        $("#afWeight").value = a ? a.weight : 100;
        $("#afRate").value = a ? a.rate : 2.5;
        $("#afEnabled").checked = a ? !!a.enabled : true;
        $("#afCookie").value = "";
        $("#afQrBox").style.display = "none";
        $("#afDelBtn").style.display = a ? "" : "none";
        $("#accModal").classList.add("show");
    }

    // ============================================================ 5. 系统日志
    async function loadLogs(sub) {
        if (Array.isArray(sub) && sub[0]) {
            S.logKind = String(sub[0]);
        }
        $$("#logSeg button").forEach((x) => x.classList.toggle("on", x.dataset.v === S.logKind));
        const isEd = S.logKind === "emby_delete";
        const logCard = $("#logCard");
        const edPane = $("#logEdPane");
        const clrBtn = $("#logClearBtn");
        if (logCard) logCard.style.display = isEd ? "none" : "";
        if (edPane) edPane.style.display = isEd ? "" : "none";
        if (clrBtn) clrBtn.style.display = isEd ? "none" : "";
        const q = $("#logSearch").value.trim();
        if (isEd) {
            if (window.HubEmbyDelete && typeof window.HubEmbyDelete.loadLogPane === "function") {
                await window.HubEmbyDelete.loadLogPane({ query: q });
            }
            return;
        }
        const d = await api(`/api/logs?kind=${encodeURIComponent(S.logKind)}&q=${encodeURIComponent(q)}&limit=400`);
        const entries = d.entries || [];
        const TAG = { play: ["播放", "b-green"], mediainfo: ["MediaInfo", "b-cyan"], media: ["媒体探测", "b-amber"], sync: ["同步", "b-blue"], gateway: ["MediaInfo", "b-cyan"], web: ["面板", "b-violet"] };
        $("#logList").innerHTML = entries.length
            ? entries.map((e) => {
                const [lbl, cls] = TAG[e.kind] || [e.kind, "b-gray"];
                return `<div class="log-row ${e.error ? "err" : ""}"><span class="badge ${e.error ? "b-red" : cls}">${lbl}</span><span class="t">${esc(e.ts.slice(5))}</span><span class="m">${esc(e.msg)}</span></div>`;
            }).join("")
            : `<div class="empty">暂无匹配日志</div>`;
    }

    // ============================================================ 6. 系统设置（傻瓜式单列卡片）
    const getPath = (o, k) => k.split(".").reduce((a, p) => (a === null || a === undefined ? undefined : a[p]), o);
    function setPath(o, k, v) {
        const ps = k.split("."); let cur = o;
        ps.slice(0, -1).forEach((p) => { cur[p] = cur[p] || {}; cur = cur[p]; });
        cur[ps[ps.length - 1]] = v;
    }

    function applySettingsTab(tab, updateHash) {
        const valid = ["play", "sync", "tidy", "merge", "security", "transfer"];
        const t = valid.includes(tab) ? tab : "play";
        S.setTab = t;
        localStorage.setItem("hub115_set_tab", t);
        $$("#setTabSeg button[data-stab]").forEach((b) => b.classList.toggle("on", b.dataset.stab === t));
        $$("#settingsForm [data-stab-pane]").forEach((el) => {
            el.style.display = el.dataset.stabPane === t ? "" : "none";
        });
        if (t === "transfer" && window.HubConfigTransfer && typeof window.HubConfigTransfer.load === "function") {
            window.HubConfigTransfer.load();
        }
        if (updateHash && S.page === "settings") {
            const h = `#settings/${t}`;
            if (location.hash !== h) history.replaceState(null, "", h);
        }
    }

    function fillSettingsScope(st, rootEl) {
        const scope = rootEl || $("#settingsForm");
        if (!scope || !st) return;
        const tplSel = $("#setTplUser", scope);
        if (tplSel) {
            const embyUs = st.emby_users || [];
            tplSel.innerHTML = `<option value="">不指定（使用 Emby 默认权限）</option>` + embyUs.map((u) => `<option value="${esc(u.emby_user_id)}">${esc(u.name)}</option>`).join("");
        }
        $$("[data-k]", scope).forEach((el) => {
            const v = getPath(st, el.dataset.k);
            if (el.type === "checkbox") el.checked = !!v;
            else if (el.tagName === "SELECT") {
                const sv = v === null || v === undefined ? "" : String(v);
                if (sv !== "" && !Array.from(el.options).some((o) => o.value === sv)) {
                    const opt = document.createElement("option");
                    opt.value = sv; opt.textContent = `${sv}（当前值）`;
                    el.appendChild(opt);
                }
                el.value = sv;
            } else if (el.dataset.type === "list") el.value = (v || []).join(", ");
            else if (el.dataset.type === "lines") el.value = (v || []).join("\n");
            else el.value = v === null || v === undefined ? "" : v;
        });
        const pk = $('[data-k="proxy.emby_api_key"]', scope);
        if (pk) { pk.value = ""; pk.placeholder = (st.proxy && st.proxy.emby_api_key_set) || (st.emby && st.emby.api_key_set) ? "已配置（留空保持不变）" : "请填入 Emby API Key"; }
        const ek = $('[data-k="emby.api_key"]', scope);
        if (ek) { ek.value = ""; ek.placeholder = st.emby && st.emby.api_key_set ? "已配置（留空保持不变）" : "留空则复用上方 API Key"; }
        const tk = $('[data-k="tidy.tmdb_api_key"]', scope);
        if (tk) { tk.value = ""; tk.placeholder = st.tidy && st.tidy.tmdb_api_key_set ? "已配置（留空保持不变）" : "填入 TMDB v3 Key 或 v4 Bearer Token"; }
        const dk = $('[data-k="tidy.douban_api_key"]', scope);
        if (dk) { dk.value = ""; dk.placeholder = st.tidy && st.tidy.douban_api_key_set ? "已配置（留空保持不变）" : "可选：豆瓣 IMDb 反查 API Key"; }
        const wu = $('[data-k="webhook.url"]', scope);
        if (wu) { wu.value = ""; wu.placeholder = st.webhook && st.webhook.url_set ? `已配置 ${st.webhook.url_display || ""}（留空保持不变）` : "例如 https://example.com/hook"; }
        const wv = $('[data-k="webhook.header_value"]', scope);
        if (wv) { wv.value = ""; wv.placeholder = st.webhook && st.webhook.header_value_set ? "已配置（留空保持不变）" : "留空则不发送"; }
        const et = $('[data-k="emby_delete.token"]', scope);
        if (et) { et.value = ""; $("#edUrl").value = ""; et.placeholder = st.emby_delete && st.emby_delete.token_set ? "已配置（留空保持不变）" : "点击右侧生成"; }
        const tg = st.telegram || {};
        const tt = $('[data-k="telegram.bot_token"]', scope);
        if (tt) { tt.value = ""; tt.placeholder = tg.bot_token_set ? "已配置（留空保持不变）" : "123456:ABC..."; }
        const tgp = $('[data-k="telegram.proxy"]', scope);
        if (tgp) tgp.placeholder = tg.proxy_auth_set ? "已配置带认证代理（留空保持不变）" : "可选，如 socks5://127.0.0.1:7890";
        const tgb = $("#tgBotState", scope);
        if (tgb) tgb.textContent = tg.commands ? `机器人：${(tg.bot || {}).text || ""}` : "";
        const tgm = $("#tgMigrated", scope);
        if (tgm) {
            const moved = Object.entries(tg.migrated || {});
            tgm.style.display = moved.length ? "" : "none";
            tgm.textContent = moved.map(([a, b]) => `群 ${a} 已升级为超级群组，当前改投 ${b}，请更新发送目标`).join("；");
        }
        const tpx = $('[data-k="tidy.proxy"]', scope);
        if (tpx && st.tidy && st.tidy.proxy_auth_set) {
            tpx.value = "";
            tpx.placeholder = `已配置带认证代理 (${st.tidy.proxy_display || ""})，留空保持不变`;
        } else if (tpx) {
            tpx.placeholder = "可选，如 http://127.0.0.1:7890 或 socks5://127.0.0.1:7890";
        }
    }

    async function loadSettings(sub) {
        if (Array.isArray(sub) && sub[0]) applySettingsTab(sub[0], false);
        else applySettingsTab(S.setTab, false);
        const st = await api("/api/settings");
        S.settings = st;
        if (!S.ov) S.ov = await api("/api/overview").catch(() => null);
        fillSettingsScope(st, $("#settingsForm"));
        const envEl = $("#envSummary");
        if (envEl) envEl.textContent = `配置：${st.config_path || "config.json"}`;
        if (window.HubTidy && typeof window.HubTidy.loadSettingsCard === "function") {
            window.HubTidy.loadSettingsCard();
        }
        if (window.HubMerge && typeof window.HubMerge.loadSettingsCard === "function") {
            window.HubMerge.loadSettingsCard();
        }
        if (window.HubRecycle && typeof window.HubRecycle.loadSettingsCard === "function") {
            window.HubRecycle.loadSettingsCard();
        }
        if (window.HubEmbyDelete) window.HubEmbyDelete.loadSettingsCard(st, S.ov);
        S.schedDraft = JSON.parse(JSON.stringify((st.web && st.web.schedules) || []));
        renderSchedEditor();
    }

    async function saveSettings(triggerEl) {
        const card = (triggerEl && typeof triggerEl.closest === "function") ? triggerEl.closest(".card") : null;
        const scope = card || $("#settingsForm");
        const prevProxyPort = S.settings && S.settings.proxy ? Number(S.settings.proxy.port) : null;
        const prevGwPort = S.settings && S.settings.gateway ? Number(S.settings.gateway.port) : null;
        const patch = {};
        for (const el of $$("[data-k]", scope)) {
            const k = el.dataset.k;
            let v;
            if (el.type === "checkbox") v = el.checked;
            else if (el.type === "number" || el.dataset.type === "num") {
                if (el.value.trim() === "") continue;
                v = Number(el.value);
                if (!isFinite(v)) { toast(`字段 ${k} 须为数字`, "err"); return; }
            } else if (el.dataset.type === "list") v = el.value.split(/[,\n，]/).map((s) => s.trim()).filter(Boolean);
            else if (el.dataset.type === "lines") v = el.value.split("\n").map((s) => s.trim()).filter(Boolean);
            else v = el.value.trim();
            if ((k === "emby.api_key" || k === "proxy.emby_api_key" || k === "tidy.tmdb_api_key" || k === "tidy.douban_api_key") && !v) continue;
            if (k === "tidy.proxy" && !v && S.settings && S.settings.tidy && S.settings.tidy.proxy_auth_set) continue;
            if (k === "telegram.proxy" && !v && S.settings && S.settings.telegram && S.settings.telegram.proxy_auth_set) continue;
            setPath(patch, k, v);
        }
        if (patch.emby_delete && window.HubEmbyDelete && typeof window.HubEmbyDelete.collectPatch === "function") {
            Object.assign(patch.emby_delete, window.HubEmbyDelete.collectPatch());
        }
        try {
            await api("/api/settings", { body: patch });
            S.ov = null;
            const portChanged = (
                (patch.proxy && patch.proxy.port !== undefined && prevProxyPort !== null && Number(patch.proxy.port) !== prevProxyPort)
                || (patch.gateway && patch.gateway.port !== undefined && prevGwPort !== null && Number(patch.gateway.port) !== prevGwPort)
            );
            toast(portChanged ? "配置已保存（端口变更需重启对应服务生效）" : "本卡片配置已保存并热生效", "ok");
            // 仅刷新当前已保存卡片，不覆盖其他卡片/Tab 尚未保存的草稿
            const fresh = await api("/api/settings").catch(() => null);
            if (fresh) {
                S.settings = fresh;
                fillSettingsScope(fresh, scope);
            }
            if (patch.emby_delete && window.HubEmbyDelete) {
                const freshOv = await api("/api/overview").catch(() => null);
                if (freshOv) S.ov = freshOv;
                window.HubEmbyDelete.loadSettingsCard(fresh || S.settings, S.ov);
            }
        } catch (e) { toast("保存失败：" + e.message, "err"); }
    }

    function renderSchedEditor() {
        const ov = S.ov || { mappings: [], groups: [] };
        const box = $("#schedList");
        if (!S.schedDraft.length) {
            box.innerHTML = `<div class="hint" style="padding:8px 0">暂无定时计划。推荐：热区 <code>*/30 * * * *</code>，全库 <code>0 4 * * *</code>。</div>`;
            return;
        }
        box.innerHTML = S.schedDraft.map((s, i) => {
            const scope = (s.mappings || []).length ? "mappings" : (s.groups || []).length ? "groups" : "all";
            let chips = "";
            if (scope === "groups") chips = (ov.groups || []).map((g) => `<span class="tg ${(s.groups || []).includes(g.key) ? "on" : ""}" data-si="${i}" data-g="${esc(g.key)}">${esc(g.label)}</span>`).join("");
            if (scope === "mappings") chips = (ov.mappings || []).map((m) => `<span class="tg ${(s.mappings || []).includes(m.name) ? "on" : ""}" data-si="${i}" data-m="${esc(m.name)}">${esc(m.display)}</span>`).join("");
            return `<div class="sched-edit" data-i="${i}">
                <div class="row1">
                    <div class="field"><label>计划名</label><input class="input" data-sf="name" value="${esc(s.name)}"></div>
                    <div class="field"><label>Cron 表达式</label><input class="input mono" data-sf="cron" value="${esc(s.cron)}"></div>
                    <div class="field"><label>范围</label><select class="input" data-sf="scope"><option value="all" ${scope === "all" ? "selected" : ""}>全部启用映射</option><option value="groups" ${scope === "groups" ? "selected" : ""}>按分组</option><option value="mappings" ${scope === "mappings" ? "selected" : ""}>指定映射</option></select></div>
                    <button class="btn btn-soft-danger btn-sm" data-sdel="${i}">${ic("trash")}</button>
                </div>
                ${chips ? `<div class="row2">${chips}</div>` : ""}
                <div class="row3">
                    <label class="check"><input type="checkbox" data-sf="enabled" ${s.enabled !== false ? "checked" : ""}>启用</label>
                    <label class="check"><input type="checkbox" data-sf="subs" ${s.subs !== false ? "checked" : ""}>字幕</label>
                    <label class="check"><input type="checkbox" data-sf="emby" ${s.emby !== false ? "checked" : ""}>通知 Emby</label>
                </div>
            </div>`;
        }).join("");
    }

    // ============================================================ 映射编辑 & 目录浏览
    let editingName = null;
    const tri = (v) => v === true ? "true" : v === false ? "false" : "";
    const triV = (s) => s === "true" ? true : s === "false" ? false : null;

    function openMapModal(name, preset) {
        editingName = name || null;
        const m = name && S.ov ? S.ov.mappings.find((x) => x.name === name) : null;
        const p = preset || {};
        $("#mapModalTitle").textContent = m ? `编辑映射 · ${m.display}` : "新增映射";
        $("#mfName").value = m ? (m.display || m.name) : (p.name || p.label || "");
        $("#mfGroup").value = m ? m.group : (p.group || "");
        $("#mfCloud").value = m ? m.cloud : "";
        $("#mfLocal").value = m ? m.local_root : (p.local_root || "");
        $("#mfSubs").value = m ? tri(m.subtitles) : "";
        $("#mfMeta").value = m ? tri(m.metadata) : "";
        $("#mfMetaUp").checked = !!(m && m.metadata_upload);
        $("#mfAdopt").value = m ? tri(m.adopt_existing_strm) : "";
        $("#mfType").value = m ? String(m.files_type_filter || 0) : "0";
        $("#mfEnabled").checked = m ? m.enabled !== false : true;
        $("#mfEmbyDelete").checked = !!(m && m.emby_delete);
        const edHint = $("#mfEmbyDeleteHint");
        const edAllGlobal = !!(S.ov && S.ov.sync_policy && S.ov.sync_policy.emby_delete_scope === "all");
        if (edHint) edHint.textContent = edAllGlobal ? "（当前全局已设为「全部已启用映射」生效，无需逐库勾选）" : "";
        $("#mfDeleteBtn").style.display = m ? "" : "none";
        $("#mapModal").classList.add("show");
    }

    async function browseDir(path) {
        try {
            const d = await api("/api/fs/dirs?path=" + encodeURIComponent(path || "/"));
            $("#dirCur").value = d.path;
            let html = d.parent ? `<div data-dir="${esc(d.parent)}">${ic("up")}<span>..（上级）</span></div>` : "";
            html += (d.dirs || []).map((n) => `<div data-dir="${esc(d.path.replace(/\/$/, "") + "/" + n)}">${ic("folder")}<span>${esc(n)}</span></div>`).join("");
            $("#dirList").innerHTML = html || `<div class="hint" style="padding:12px">空目录</div>`;
            $("#dirModal").classList.add("show");
        } catch (e) { toast(e.message, "err"); }
    }

    // ============================================================ 事件绑定
    function bind() {
        $$(".nav li").forEach((li) => li.addEventListener("click", () => go(li.dataset.page)));

        document.addEventListener("click", (ev) => {
            const t = ev.target.closest("[data-saveset],[data-run],[data-run1],[data-libsync],[data-librefresh],[data-libopen],[data-viewlog],[data-edit],[data-filter],[data-close],[data-dir],[data-sdel],[data-killsess],[data-delcache],[data-delneg],[data-accscan],[data-accspace],[data-accedit],[data-useredit],[data-userdetail],[data-pickavatar],[data-usertoggle],[data-expq],[data-cuexpq],[data-invrevoke],[data-uaban],[data-unban],.tg");
            if (!t) return;
            if (t.hasAttribute("data-saveset")) saveSettings(t);
            else if (t.dataset.run === "all") startRun({ scope: "all" });
            else if (t.dataset.run === "group") startRun({ scope: "group", group: t.dataset.group }, { force_refresh: t.dataset.group === "daily" ? true : undefined });
            else if (t.dataset.run1) {
                $("#libDetailModal").classList.remove("show");
                const fr = t.dataset.force !== undefined ? t.dataset.force === "1" : undefined;
                startRun({ scope: "mappings", mappings: [t.dataset.run1] }, { apply: t.dataset.apply === "1", force_refresh: fr });
            } else if (t.dataset.libsync) {
                const lb = ((S.embyLibs && S.embyLibs.libraries) || []).find((x) => x.id === t.dataset.libsync);
                if (!lb || !(lb.enabled_mapping_names || []).length) { toast("该媒体库下没有启用中的 115 映射", "err"); return; }
                $("#libDetailModal").classList.remove("show");
                const fr = t.dataset.force !== undefined ? t.dataset.force === "1" : undefined;
                const lbl = `媒体库: ${lb.name}` + (lb.enabled_mapping_names.length > 1 ? ` (${lb.enabled_mapping_names.length})` : "");
                startRun({ scope: "mappings", mappings: lb.enabled_mapping_names, label: lbl }, { apply: t.dataset.apply === "1", force_refresh: fr });
            } else if (t.dataset.librefresh) {
                const iid = t.dataset.librefresh, nm = t.dataset.libname || "";
                api("/api/emby/libraries/refresh", { body: { item_id: iid } })
                    .then(() => toast(`已通知 Emby 扫描媒体库「${nm || iid}」`, "ok"))
                    .catch((e) => toast(e.message, "err"));
            } else if (t.dataset.libopen) openLibDetail(t.dataset.libopen);
            else if (t.dataset.viewlog) viewLog(t.dataset.viewlog);
            else if (t.dataset.edit) openMapModal(t.dataset.edit);
            else if (t.dataset.filter) { S.mapFilter = t.dataset.filter; renderSyncPage(); }
            else if (t.hasAttribute("data-close")) { stopAccQr(); closeModal(t); }
            else if (t.dataset.dir) browseDir(t.dataset.dir);
            else if (t.dataset.sdel !== undefined) { S.schedDraft.splice(Number(t.dataset.sdel), 1); renderSchedEditor(); }
            else if (t.dataset.killsess) api("/api/proxy/sessions/kill", { body: { session_key: t.dataset.killsess } }).then(() => { toast("已熔断会话", "ok"); loadPoolPage(); }).catch((e) => toast(e.message, "err"));
            else if (t.dataset.delcache) { const [ak, pc, ufp] = t.dataset.delcache.split("|"); api("/api/proxy/cache/clear", { body: { account_key: ak, pickcode: pc, ua_fp: ufp } }).then(() => { toast("已清理", "ok"); loadPoolPage(); }).catch((e) => toast(e.message, "err")); }
            else if (t.dataset.delneg) api("/api/proxy/negcache/clear", { body: { key: t.dataset.delneg } }).then(() => { toast("已解除锁定", "ok"); loadPoolPage(); }).catch((e) => toast(e.message, "err"));
            else if (t.dataset.accscan) { toast("正在扫描该小号秒存目录…", "info"); api("/api/pool/accounts/scan", { body: { id: Number(t.dataset.accscan) } }).then((r) => { toast(`导入 ${fmtNum(r.imported)} 个文件 (${fmtBytes(r.bytes)})`, "ok"); loadPoolPage(); }).catch((e) => toast(e.message, "err")); }
            else if (t.dataset.accspace) api("/api/pool/accounts/space", { body: { id: Number(t.dataset.accspace) } }).then(() => { toast("空间已刷新", "ok"); loadPoolPage(); }).catch((e) => toast(e.message, "err"));
            else if (t.dataset.accedit) openAccModal(Number(t.dataset.accedit));
            else if (t.dataset.useredit) openUserModal(t.dataset.useredit);
            else if (t.dataset.userdetail) openUserDetail(t.dataset.userdetail, true);
            else if (t.dataset.pickavatar) openAvatarPicker(t.dataset.pickavatar);
            else if (t.dataset.usertoggle) api("/api/users/toggle", { body: { emby_user_id: t.dataset.usertoggle, enabled: t.dataset.enabled === "1" } }).then(() => { toast(t.dataset.enabled === "1" ? "已启用" : "已停用", "ok"); loadUsersPage(); }).catch((e) => toast(e.message, "err"));
            else if (t.dataset.expq !== undefined) { const d = Number(t.dataset.expq || 0); $("#ufExp").value = d > 0 ? new Date(Date.now() + d * 86400000).toISOString().replace(/\.\d{3}Z$/, "Z") : ""; }
            else if (t.dataset.cuexpq !== undefined) { const d = Number(t.dataset.cuexpq || 0); $("#cuExp").value = d > 0 ? new Date(Date.now() + d * 86400000).toISOString().replace(/\.\d{3}Z$/, "Z") : ""; }
            else if (t.dataset.invrevoke) confirmDlg("撤销邀请", "确定撤销该邀请链接？", { ok: "撤销", danger: true }).then((ok) => { if (!ok) return; api("/api/invites/revoke", { body: { id: Number(t.dataset.invrevoke) } }).then(() => { toast("已撤销", "ok"); loadUsersPage(); }).catch((e) => toast(e.message, "err")); });
            else if (t.dataset.uaban) {
                const cl = t.dataset.uaban, bid = t.dataset.banid;
                if (bid) {
                    api("/api/ua-bans/delete", { body: { id: Number(bid) } }).then(() => { toast(`已解除封禁 ${cl}`, "ok"); loadDashboard(); }).catch((e) => toast(e.message, "err"));
                } else {
                    confirmDlg("封禁此 UA", `确定禁止客户端 <b>${esc(cl)}</b> 通过播放反代访问 115 媒体库？`, { ok: "封禁", danger: true }).then((ok) => {
                        if (!ok) return;
                        api("/api/ua-bans/add", { body: { ua_pattern: cl } }).then(() => { toast(`已封禁 ${cl}`, "ok"); loadDashboard(); }).catch((e) => toast(e.message, "err"));
                    });
                }
            } else if (t.dataset.unban) {
                api("/api/ua-bans/delete", { body: { id: Number(t.dataset.unban) } }).then(() => { toast("已移除封禁", "ok"); loadDashboard(); }).catch((e) => toast(e.message, "err"));
            } else if (t.classList.contains("tg")) {
                const s = S.schedDraft[Number(t.dataset.si)];
                const key = t.dataset.g !== undefined ? "groups" : "mappings";
                const val = t.dataset.g !== undefined ? t.dataset.g : t.dataset.m;
                s[key] = s[key] || [];
                const idx = s[key].indexOf(val);
                if (idx >= 0) s[key].splice(idx, 1); else s[key].push(val);
                t.classList.toggle("on", idx < 0);
            }
        });

        // 控制台时间窗 & UA 切换
        $("#dashRangeSeg").addEventListener("click", (ev) => {
            const b = ev.target.closest("button"); if (!b) return;
            S.dashRange = b.dataset.v;
            $$("#dashRangeSeg button").forEach((x) => x.classList.toggle("on", x === b));
            loadDashboard().catch((e) => toast(e.message, "err"));
        });
        $("#uaModeSeg").addEventListener("click", (ev) => {
            const b = ev.target.closest("button"); if (!b) return;
            S.uaMode = b.dataset.v;
            $$("#uaModeSeg button").forEach((x) => x.classList.toggle("on", x === b));
            renderUaPanel();
        });
        $("#addUaBanBtn").onclick = () => { $("#ubPattern").value = ""; $("#ubReason").value = ""; $("#uaBanModal").classList.add("show"); };
        $("#ubSaveBtn").onclick = async () => {
            const pat = $("#ubPattern").value.trim();
            if (!pat) { toast("请输入 UA 关键词", "err"); return; }
            try {
                await api("/api/ua-bans/add", { body: { ua_pattern: pat, reason: $("#ubReason").value.trim() } });
                $("#uaBanModal").classList.remove("show");
                toast(`已封禁 ${pat}`, "ok");
                loadDashboard();
            } catch (e) { toast(e.message, "err"); }
        };

        // STRM 同步（单一事实来源：默认遵循系统设置，临时选项默认收起）
        $("#toggleOnceOptsBtn").onclick = () => {
            const box = $("#runOpts");
            const open = box.style.display === "none";
            box.style.display = open ? "flex" : "none";
            $("#toggleOnceOptsBtn").textContent = open ? "收起临时选项 ▴" : "本次临时选项 ▾";
        };
        $("#gotoSyncSetBtn").onclick = () => go("settings");
        $("#syncViewSeg").addEventListener("click", (ev) => { const b = ev.target.closest("button"); if (b) setSyncView(b.dataset.v); });
        $("#syncModeSeg").addEventListener("click", (ev) => { const b = ev.target.closest("button"); if (b) setSyncMode(b.dataset.v); });
        $("#libFilterSeg").addEventListener("click", (ev) => {
            const b = ev.target.closest("button"); if (!b) return;
            S.libFilter = b.dataset.v;
            renderLibWall();
        });
        $("#ldBody").addEventListener("change", async (ev) => {
            const inp = ev.target;
            if (!inp.hasAttribute("data-ldtoggle")) return;
            const name = inp.dataset.ldtoggle;
            try { await api("/api/mappings/toggle", { body: { name, enabled: inp.checked } }); toast(`映射 ${name} 已${inp.checked ? "启用" : "停用"}`, "ok"); loadSyncPage(); }
            catch (e) { toast(e.message, "err"); inp.checked = !inp.checked; }
        });
        $("#ldAddMapBtn").onclick = () => {
            const lb = ((S.embyLibs && S.embyLibs.libraries) || []).find((x) => x.id === S.openLibId);
            const loc = lb && lb.locations && lb.locations[0] ? lb.locations[0] : "";
            const g = lb ? (lb.collection_type === "movies" ? "movies" : lb.collection_type === "tvshows" ? "series" : "others") : "";
            openMapModal(null, { local_root: loc, group: g });
        };
        $("#libWallWrap").addEventListener("change", async (ev) => {
            const card = ev.target.closest(".map-card"); if (!card) return;
            const name = card.dataset.name;
            if (ev.target.hasAttribute("data-toggle")) {
                try { await api("/api/mappings/toggle", { body: { name, enabled: ev.target.checked } }); toast(`映射 ${name} 已${ev.target.checked ? "启用" : "停用"}`, "ok"); loadSyncPage(); }
                catch (e) { toast(e.message, "err"); ev.target.checked = !ev.target.checked; }
            }
        });
        $("#mapGrid").addEventListener("change", async (ev) => {
            const card = ev.target.closest(".map-card"); if (!card) return;
            const name = card.dataset.name;
            if (ev.target.hasAttribute("data-sel")) {
                if (ev.target.checked) S.selected.add(name); else S.selected.delete(name);
                card.classList.toggle("sel", ev.target.checked);
                updateBatchBar();
            } else if (ev.target.hasAttribute("data-toggle")) {
                try { await api("/api/mappings/toggle", { body: { name, enabled: ev.target.checked } }); toast(`映射 ${name} 已${ev.target.checked ? "启用" : "停用"}`, "ok"); loadSyncPage(); }
                catch (e) { toast(e.message, "err"); ev.target.checked = !ev.target.checked; }
            }
        });
        $("#mapAddBtn").onclick = () => openMapModal(null);

        // 115 实时增量卡片控制
        const saveLifePatch = async (patch, msg) => {
            try {
                const d = await api("/api/life/settings", { body: patch });
                S.life = d;
                renderLifeCard();
                toast(msg, "ok");
            } catch (e) {
                toast(e.message, "err");
                loadLifeStatus().catch(() => {});
            }
        };
        $("#lifeEnableChk").addEventListener("change", (ev) => {
            const on = !!ev.target.checked;
            saveLifePatch({ enabled: on }, on ? "已开启 115 生活事件实时增量（仅监控已启用 Emby 目录）" : "已关闭 115 实时增量");
        });
        $("#lifeIntervalSel").addEventListener("change", (ev) => {
            saveLifePatch({ interval: Number(ev.target.value || 60) }, "轮询间隔已更新");
        });
        $("#lifeChannelSeg").addEventListener("click", (ev) => {
            const b = ev.target.closest("button"); if (!b) return;
            saveLifePatch({ channel: b.dataset.v }, `已切换至 ${b.textContent} 通道`);
        });
        $("#lifeRunBtn").onclick = async () => {
            try {
                await api("/api/life/run", { body: {} });
                toast("已触发一次实时增量检查", "ok");
                setTimeout(() => loadLifeStatus().catch(() => {}), 1500);
            } catch (e) { toast(e.message, "err"); }
        };
        $("#lifeEventsBtn").onclick = async () => {
            try { await loadLifeStatus(50); } catch (_) {}
            renderLifeEventsTable();
            $("#lifeEventsModal").classList.add("show");
        };
        $("#lifeEvRefreshBtn").onclick = () => loadLifeStatus(50).then(() => toast("已刷新", "ok")).catch((e) => toast(e.message, "err"));
        $("#lifeAnchorBtn").onclick = async () => {
            if (!(await confirmDlg("重新锚定游标", "将以当前云端最新事件重新锚定游标（历史差异交由下次全量对账补齐），不会重拉全库。确认继续？", { ok: "确认锚定" }))) return;
            try {
                const d = await api("/api/life/anchor", { body: { mode: "now" } });
                S.life = d;
                renderLifeCard();
                renderLifeEventsTable();
                toast("生活事件游标已重新锚定", "ok");
            } catch (e) { toast(e.message, "err"); }
        };
        $("#conStopBtn").onclick = stopTask;
        $("#conClearBtn").onclick = () => { $("#conBody").textContent = ""; S.conCount = 0; };
        $("#conScrollBtn").onclick = () => { S.autoScroll = !S.autoScroll; $("#conScrollBtn").textContent = "自动滚动: " + (S.autoScroll ? "开" : "关"); };
        $("#conProgMapsBtn")?.addEventListener("click", () => {
            conProgMapsOpen = !conProgMapsOpen;
            renderConProgress(S.task);
        });
        $("#conHistBackBtn")?.addEventListener("click", () => {
            S.conLive = true;
            $("#conHistBackBtn").style.display = "none";
            $("#conLiveBtn").style.display = "none";
            renderConProgress(S.task);
            setSyncView("history");
        });
        $("#conLiveBtn").onclick = () => {
            S.conLive = true;
            if ($("#conHistBackBtn")) $("#conHistBackBtn").style.display = "none";
            $("#conLiveBtn").style.display = "none";
            $("#conBody").textContent = "";
            S.conCount = 0;
            renderConProgress(S.task);
            loadSyncPage();
        };
        $("#taskPill").onclick = () => { go("sync"); setSyncView("console"); };
        $("#batchRunBtn").onclick = () => startRun({ scope: "mappings", mappings: Array.from(S.selected) }, { apply: true });
        $("#batchPreviewBtn").onclick = () => startRun({ scope: "mappings", mappings: Array.from(S.selected) }, { apply: false });
        $("#batchClearBtn").onclick = () => { S.selected.clear(); renderSyncPage(); };
        $("#mapSelectAllBtn")?.addEventListener("click", () => {
            const list = ((S.ov && S.ov.mappings) || []).filter((m) => S.mapFilter === "all" || m.effective_group === S.mapFilter);
            if (!list.length) return;
            const allIn = list.every((m) => S.selected.has(m.name));
            list.forEach((m) => { if (allIn) S.selected.delete(m.name); else S.selected.add(m.name); });
            renderSyncPage();
        });
        $("#batchEditBtn")?.addEventListener("click", () => {
            if (!S.selected.size) { toast("请先勾选要批量设置的映射", "info"); return; }
            $("#batchMapTitle").textContent = `批量设置映射（已选 ${S.selected.size} 个）`;
            ["#bmEmbyDelete", "#bmEnabled", "#bmMetaUp", "#bmSubs", "#bmMeta", "#bmAdopt"].forEach((sel) => {
                const el = $(sel);
                if (el) el.value = "";
            });
            $("#batchMapModal").classList.add("show");
        });
        $("#batchMapSaveBtn")?.addEventListener("click", async () => {
            const names = Array.from(S.selected);
            if (!names.length) return;
            const patch = {};
            const addBool = (sel, key) => {
                const v = $(sel) ? $(sel).value : "";
                if (v === "true") patch[key] = true;
                else if (v === "false") patch[key] = false;
            };
            const addTri = (sel, key) => {
                const v = $(sel) ? $(sel).value : "";
                if (v === "inherit") patch[key] = null;
                else if (v === "true") patch[key] = true;
                else if (v === "false") patch[key] = false;
            };
            addBool("#bmEmbyDelete", "emby_delete");
            addBool("#bmEnabled", "enabled");
            addBool("#bmMetaUp", "metadata_upload");
            addTri("#bmSubs", "subtitles");
            addTri("#bmMeta", "metadata");
            addTri("#bmAdopt", "adopt_existing_strm");
            if (!Object.keys(patch).length) { toast("请至少选择一项要修改的设置", "info"); return; }
            const btn = $("#batchMapSaveBtn");
            btn.disabled = true;
            try {
                const r = await api("/api/mappings/batch", { body: { names, patch } });
                $("#batchMapModal").classList.remove("show");
                toast(`已批量更新 ${r.updated || names.length} 个映射`, "ok");
                await loadSyncPage(true);
            } catch (e) { toast(e.message, "err"); }
            finally { btn.disabled = false; }
        });
        $("#mfBrowseBtn").onclick = () => browseDir($("#mfLocal").value.trim() || "/mnt");
        $("#dirGoBtn").onclick = () => browseDir($("#dirCur").value.trim() || "/");
        $("#dirPickBtn").onclick = () => { $("#mfLocal").value = $("#dirCur").value.trim(); $("#dirModal").classList.remove("show"); };
        $("#mfSaveBtn").onclick = async () => {
            const inputName = $("#mfName").value.trim();
            const m = {
                name: editingName || inputName,
                label: editingName && inputName !== editingName ? inputName : "",
                group: $("#mfGroup").value,
                cloud: $("#mfCloud").value.trim(), local_root: $("#mfLocal").value.trim(),
                subtitles: triV($("#mfSubs").value), metadata: triV($("#mfMeta").value), metadata_upload: $("#mfMetaUp").checked, adopt_existing_strm: triV($("#mfAdopt").value),
                files_type_filter: Number($("#mfType").value || 0), enabled: $("#mfEnabled").checked,
                emby_delete: $("#mfEmbyDelete").checked,
            };
            if (!inputName || !m.cloud || !m.local_root) { toast("名称、云端目录与本地目录不能为空", "err"); return; }
            try { await api("/api/mappings/save", { body: { original_name: editingName, mapping: m } }); $("#mapModal").classList.remove("show"); toast("映射已保存", "ok"); loadSyncPage(true); }
            catch (e) { toast(e.message, "err"); }
        };
        $("#mfDeleteBtn").onclick = async () => {
            if (!editingName || !(await confirmDlg("删除映射", `确定移除映射 <b>${esc(editingName)}</b>？`, { ok: "删除", danger: true }))) return;
            try { await api("/api/mappings/delete", { body: { name: editingName } }); $("#mapModal").classList.remove("show"); toast("映射已删除", "ok"); loadSyncPage(true); }
            catch (e) { toast(e.message, "err"); }
        };

        // 用户与邀请
        $("#userTabSeg").addEventListener("click", (ev) => {
            const b = ev.target.closest("button"); if (!b) return;
            S.userTab = b.dataset.v;
            $$("#userTabSeg button").forEach((x) => x.classList.toggle("on", x === b));
            $("#usersTabBody").style.display = S.userTab === "users" ? "" : "none";
            $("#invitesTabBody").style.display = S.userTab === "invites" ? "" : "none";
        });
        $("#userSearch").addEventListener("input", () => renderUsersTable());
        $("#syncEmbyUsersBtn").onclick = async () => {
            try { const r = await api("/api/users/sync-emby", { body: {} }); avatarVer = Date.now(); toast(`已同步 ${r.total} 位用户（新增 ${r.added}）`, "ok"); loadUsersPage(); }
            catch (e) { toast(e.message, "err"); }
        };
        $("#avatarFileInput").addEventListener("change", (ev) => { const f = ev.target.files && ev.target.files[0]; if (f) handleAvatarSelected(f); });
        $("#ufAvatarWrap").onclick = () => { if (editUserId) openAvatarPicker(editUserId); };
        $("#ufAvatarPickBtn").onclick = () => { if (editUserId) openAvatarPicker(editUserId); };
        $("#ufAvatarDelBtn").onclick = async () => {
            if (!editUserId || !(await confirmDlg("清除头像", "确定清除该用户的 Emby 自定义头像？", { ok: "清除", danger: true }))) return;
            try {
                const r = await api("/api/users/avatar/delete", { body: { emby_user_id: editUserId } });
                avatarVer = r.ts || Date.now();
                $("#ufAvatarImg").src = avatarUrl(editUserId);
                $$(`img[data-avatar-uid="${CSS.escape(editUserId)}"]`).forEach((im) => { im.src = avatarUrl(editUserId); });
                toast("已恢复默认头像", "ok");
            } catch (e) { toast(e.message, "err"); }
        };
        $("#ufOpenDetailBtn").onclick = () => { if (editUserId) { $("#userModal").classList.remove("show"); openUserDetail(editUserId, true); } };
        $("#ufRandPwdBtn").onclick = () => { $("#ufNewPwd").value = genRandPwd(10); };
        $("#ufResetPwdBtn").onclick = async () => {
            if (!editUserId) return;
            const pw = $("#ufNewPwd").value;
            const msg = pw ? "确定将该用户的 Emby 密码重置为当前输入的新密码？" : "当前密码为空，确定清空该用户的 Emby 密码（免密登录）？";
            if (!(await confirmDlg("重置 Emby 密码", msg, { ok: "确认重置", danger: !pw }))) return;
            try {
                await api("/api/users/password", { body: { emby_user_id: editUserId, password: pw } });
                toast(pw ? "Emby 密码已更新" : "Emby 密码已清空", "ok");
            } catch (e) { toast(e.message, "err"); }
        };
        $("#ufDelBtn").onclick = async () => {
            if (!editUserId) return;
            const u = (S.usersData.users || []).find((x) => x.emby_user_id === editUserId);
            const ok = await confirmDlg(
                "删除用户",
                `确定移除用户 <b>${esc((u && u.name) || editUserId)}</b> 的本地策略与播放记录？<br><br><label class="check"><input type="checkbox" id="cfDelEmby">同时从 Emby 服务器彻底删除该账号（不可恢复）</label>`,
                { ok: "确认删除", danger: true }
            );
            if (!ok) return;
            const delEmby = !!($("#cfDelEmby") && $("#cfDelEmby").checked);
            try {
                await api("/api/users/delete", { body: { emby_user_id: editUserId, delete_in_emby: delEmby } });
                $("#userModal").classList.remove("show");
                toast(delEmby ? "已同时从 hub115 与 Emby 删除用户" : "已移除本地用户记录", "ok");
                loadUsersPage();
            } catch (e) { toast(e.message, "err"); }
        };
        $("#addUserBtn").onclick = openCreateUserModal;
        $("#cuRandPwdBtn").onclick = () => { $("#cuPwd").value = genRandPwd(10); };
        $("#cuMode").onchange = () => {
            const v = $("#cuMode").value;
            $("#cuAccField").style.display = v === "assigned" ? "" : "none";
            $("#cuInvWrap").style.display = v === "own" ? "" : "none";
        };
        $("#cuSubmitBtn").onclick = async () => {
            const name = $("#cuName").value.trim();
            if (!name) { toast("请输入用户名", "err"); return; }
            const pw = $("#cuPwd").value;
            const mode = $("#cuMode").value;
            if (mode === "assigned" && !$("#cuAcc").value) { toast("请选择指定池小号", "err"); return; }
            $("#cuSubmitBtn").disabled = true;
            try {
                const r = await api("/api/users/create", {
                    body: {
                        name, password: pw, template_user_id: $("#cuTpl").value, mode,
                        assigned_account_id: mode === "assigned" ? Number($("#cuAcc").value || 0) : null,
                        max_streams: Number($("#cuStreams").value || 3), daily_transfer_limit: Number($("#cuDaily").value || 0),
                        expires_at: $("#cuExp").value.trim(), note: $("#cuNote").value.trim(),
                        gen_invite: mode === "own" && $("#cuGenInv").checked,
                    },
                });
                const base = r.external_emby_url || (location.protocol + "//" + location.hostname + ":" + (r.proxy_port || 8097));
                const lines = [`Emby 地址: ${base}`, `用户名: ${r.user.name}`, `密码: ${pw || "(空密码)"}`];
                if (r.user.inherited_from) lines.push(`继承模板: ${r.user.inherited_from}`);
                if (r.invite && r.invite.invite_path) {
                    const iurl = r.invite.invite_url && r.invite.invite_url.startsWith("http") ? r.invite.invite_url : (base.replace(/\/$/, "") + r.invite.invite_path);
                    lines.push(`自备 115 绑定链接: ${iurl}`);
                }
                $("#cuResultText").value = lines.join("\n");
                $("#cuResult").style.display = "";
                toast(`用户 ${r.user.name} 创建成功`, "ok");
                loadUsersPage();
            } catch (e) {
                toast(e.message, "err");
                $("#cuSubmitBtn").disabled = false;
            }
        };
        $("#cuCopyBtn").onclick = async () => {
            const el = $("#cuResultText");
            const ok = await copyText(el.value, el);
            toast(ok ? "已复制开号信息" : "当前 HTTP 环境受浏览器限制，已全选内容请按 Ctrl+C 复制", ok ? "ok" : "warn");
        };
        $("#ufMode").onchange = () => { $("#ufAccField").style.display = $("#ufMode").value === "assigned" ? "" : "none"; };
        $("#ufSaveBtn").onclick = async () => {
            if (!editUserId) return;
            try {
                await api("/api/users/save", {
                    body: {
                        emby_user_id: editUserId, mode: $("#ufMode").value,
                        assigned_account_id: $("#ufMode").value === "assigned" ? Number($("#ufAcc").value || 0) : null,
                        max_streams: Number($("#ufStreams").value || 3), daily_transfer_limit: Number($("#ufDaily").value || 0),
                        expires_at: $("#ufExp").value.trim(), note: $("#ufNote").value.trim(),
                        enabled: $("#ufEnabled").checked, allow_transcode: $("#ufTrans").checked,
                    },
                });
                $("#userModal").classList.remove("show");
                toast("用户设置已保存", "ok");
                loadUsersPage();
            } catch (e) { toast(e.message, "err"); }
        };
        $("#udTabSeg").addEventListener("click", (ev) => {
            const b = ev.target.closest("button"); if (!b) return;
            detailTab = b.dataset.v;
            $$("#udTabSeg button").forEach((x) => x.classList.toggle("on", x === b));
            $("#udHistoryPane").style.display = detailTab === "history" ? "" : "none";
            $("#udIpsPane").style.display = detailTab === "ips" ? "" : "none";
        });
        $("#udMoreBtn").onclick = () => { if (detailUid) openUserDetail(detailUid, false); };
        $("#udClearBtn").onclick = async () => {
            if (!detailUid || !(await confirmDlg("清空播放记录", "确定清空该用户的全部历史播放记录与 IP 统计？", { ok: "清空", danger: true }))) return;
            try { const r = await api("/api/users/history/clear", { body: { emby_user_id: detailUid } }); toast(`已清空 ${r.deleted || 0} 条记录`, "ok"); await openUserDetail(detailUid, true); loadUsersPage(); }
            catch (e) { toast(e.message, "err"); }
        };
        $("#createInviteBtn").onclick = () => {
            $("#ifUses").value = 1; $("#ifHours").value = 72; $("#ifNote").value = ""; $("#ifResult").style.display = "none";
            $("#ifBind").innerHTML = `<option value="">不限定（任意 Emby 用户）</option>` + (S.usersData.users || []).map((u) => `<option value="${esc(u.emby_user_id)}">${esc(u.name)}</option>`).join("");
            $("#invModal").classList.add("show");
        };
        $("#ifGenBtn").onclick = async () => {
            try {
                const r = await api("/api/invites/create", { body: { max_uses: Number($("#ifUses").value || 1), expires_hours: Number($("#ifHours").value || 0), bind_emby_user_id: $("#ifBind").value, note: $("#ifNote").value.trim() } });
                $("#ifUrlOut").value = r.invite_url.startsWith("http") ? r.invite_url : (location.protocol + "//" + location.hostname + ":" + (r.proxy_port || 8097) + r.invite_path);
                $("#ifResult").style.display = "";
                toast("邀请链接已生成", "ok");
                loadUsersPage();
            } catch (e) { toast(e.message, "err"); }
        };
        $("#ifCopyBtn").onclick = async () => {
            const el = $("#ifUrlOut");
            const ok = await copyText(el.value, el);
            toast(ok ? "已复制邀请链接" : "当前 HTTP 环境受浏览器限制，已全选内容请按 Ctrl+C 复制", ok ? "ok" : "warn");
        };

        // 主账号（大号冷库）扫码与保存
        document.addEventListener("click", async (ev) => {
            const om = ev.target.closest("[data-openmaster]");
            if (om) { openMasterModal(om.dataset.openmaster); return; }
            const gp = ev.target.closest("[data-gotopool]");
            if (gp) { go("pool"); return; }
            if (ev.target.closest("#masterVerifyBtn")) {
                const btn = $("#masterVerifyBtn");
                if (btn) btn.disabled = true;
                toast("正在联网校验主账号并刷新 OpenAPI / 网盘空间…", "info");
                try {
                    const r = await api("/api/master/verify", { body: {} });
                    if (r.master) syncMasterUI(r.master);
                    if (r.master && r.master.live_ok) toast(`主账号在线正常（${r.master.uid_masked}，OpenAPI: ${r.master.open_ready ? "已就绪" : "Cookie 模式"}）`, "ok");
                    else toast("主账号验活失败：" + ((r.master && r.master.live_error) || "Cookie 可能已过期，请扫码重登"), "err");
                } catch (e) { toast(e.message, "err"); }
                finally { if (btn) btn.disabled = false; }
            }
        });
        $("#masterRoleSeg").addEventListener("click", (ev) => {
            const b = ev.target.closest("button"); if (!b) return;
            setMasterRole(b.dataset.role);
        });
        async function saveMasterNow(fromAuto) {
            if (masterSaving) return;
            const rawCk = $("#mfCookie").value.trim();
            // 若用户手动点保存而轮询刚差半拍，先即刻补查一次状态
            if (!masterQrOk && !rawCk && masterQrSid) {
                try {
                    const p = await api("/api/master/qr/poll/" + encodeURIComponent(masterQrSid));
                    if (p.status === "confirmed") masterQrOk = true;
                    else if (p.status === "error") { toast(p.message || "扫码换取凭据失败，请重新扫码", "err"); return; }
                } catch (e) {}
            }
            if (!masterQrOk && !rawCk) {
                if (!fromAuto) toast("请先在手机 115 App 扫码并点击确认，或粘贴主账号 Cookie", "err");
                return;
            }
            const btn = $("#masterSaveBtn");
            const oldHtml = btn.innerHTML;
            masterSaving = true;
            btn.disabled = true;
            btn.textContent = "验证并保存中…";
            if (fromAuto) $("#mfQrState").textContent = "✅ 手机已确认！正在自动验证并签发 OpenAPI…";
            try {
                const r = await api("/api/master/save", {
                    body: { role: masterRole, cookie: rawCk, session_id: masterQrOk ? masterQrSid : "", login_app: $("#mfQrApp").value },
                });
                stopMasterQr(); masterQrSid = null; masterQrOk = false;
                $("#masterModal").classList.remove("show");
                if (r.master) syncMasterUI(r.master);
                toast(masterRole === "auth" ? "续登母 Cookie 已保存" : `主账号 (${(r.master && r.master.uid_masked) || ""}) 已保存并激活！`, "ok");
                if (S.page === "pool") loadPoolPage().catch(() => {});
                else if (S.page === "sync") loadSyncPage().catch(() => {});
                else if (S.page === "dashboard") loadDashboard().catch(() => {});
                else if (S.page === "drive" && window.HubDrive && typeof window.HubDrive.onMasterSaved === "function") {
                    window.HubDrive.onMasterSaved(masterRole).catch(() => {});
                }
                else if (S.page === "backup" && window.HubBackup && typeof window.HubBackup.load === "function") {
                    window.HubBackup.load().catch(() => {});
                }
                else if (S.page === "tasks" && window.HubTasks && typeof window.HubTasks.refresh === "function") {
                    window.HubTasks.refresh().catch(() => {});
                }
            } catch (e) {
                $("#mfQrState").textContent = "❌ 保存失败：" + e.message;
                toast(e.message, "err");
            } finally {
                masterSaving = false;
                btn.disabled = false;
                btn.innerHTML = oldHtml;
            }
        }
        $("#mfQrBtn").onclick = async () => {
            stopMasterQr(); masterQrOk = false;
            try {
                const r = await api("/api/master/qr/start", { body: { role: masterRole, app: $("#mfQrApp").value } });
                const sid = r.session_id;
                masterQrSid = sid;
                $("#mfQrImg").src = "/api/master/qr/image/" + encodeURIComponent(sid) + "?t=" + Date.now();
                $("#mfQrBox").style.display = "flex";
                $("#mfQrState").textContent = `请用 115 App 扫码确认（${r.app_label}）…`;
                const pollNext = async () => {
                    if (masterQrSid !== sid) return;
                    try {
                        const p = await api("/api/master/qr/poll/" + encodeURIComponent(sid));
                        if (masterQrSid !== sid) return;
                        if (p.status === "scanned") {
                            $("#mfQrState").textContent = "已扫码，请在手机点击确认登录…";
                        } else if (p.status === "confirmed") {
                            stopMasterQr(); masterQrOk = true;
                            saveMasterNow(true);
                            return;
                        } else if (p.status !== "waiting") {
                            stopMasterQr();
                            $("#mfQrState").textContent = p.message || "二维码已失效，请重新生成";
                            return;
                        }
                    } catch (e) {}
                    if (masterQrSid === sid && !masterQrOk) masterQrTimer = setTimeout(pollNext, 1200);
                };
                masterQrTimer = setTimeout(pollNext, 1000);
            } catch (e) { toast(e.message, "err"); }
        };
        $("#masterSaveBtn").onclick = () => saveMasterNow(false);

        // 账号与缓存
        $("#poolTabSeg").addEventListener("click", (ev) => {
            const b = ev.target.closest("button"); if (!b) return;
            S.poolTab = b.dataset.v;
            $$("#poolTabSeg button").forEach((x) => x.classList.toggle("on", x === b));
            $("#poolAccountsPane").style.display = S.poolTab === "accounts" ? "" : "none";
            $("#poolSessionsPane").style.display = S.poolTab === "sessions" ? "" : "none";
            $("#poolCachePane").style.display = S.poolTab === "cache" ? "" : "none";
            $("#poolNegPane").style.display = S.poolTab === "neg" ? "" : "none";
            $("#addAccBtn").style.display = S.poolTab === "accounts" ? "" : "none";
            $("#clearCacheAllBtn").style.display = S.poolTab === "cache" ? "" : "none";
            $("#clearNegAllBtn").style.display = S.poolTab === "neg" ? "" : "none";
        });
        $("#addAccBtn").onclick = () => openAccModal(null);
        $("#clearCacheAllBtn").onclick = () => api("/api/proxy/cache/clear", { body: {} }).then((r) => { toast(`已清空 ${r.removed || 0} 条缓存`, "ok"); loadPoolPage(); }).catch((e) => toast(e.message, "err"));
        $("#clearNegAllBtn").onclick = () => api("/api/proxy/negcache/clear", { body: {} }).then((r) => { toast(`已清空 ${r.removed || 0} 条锁定`, "ok"); loadPoolPage(); }).catch((e) => toast(e.message, "err"));
        $("#afQrBtn").onclick = async () => {
            stopAccQr(); accQrOk = false;
            try {
                const r = await api("/api/pool/qr/start", { body: { app: $("#afQrApp").value } });
                const sid = r.session_id;
                accQrSid = sid;
                $("#afQrImg").src = "/api/pool/qr/image/" + encodeURIComponent(sid) + "?t=" + Date.now();
                $("#afQrBox").style.display = "flex";
                $("#afQrState").textContent = `请用 115 App 扫码确认（${r.app_label}）`;
                const pollNext = async () => {
                    if (accQrSid !== sid) return;
                    try {
                        const p = await api("/api/pool/qr/poll/" + encodeURIComponent(sid));
                        if (accQrSid !== sid) return;
                        if (p.status === "scanned") $("#afQrState").textContent = "已扫码，请在手机点击确认…";
                        else if (p.status === "confirmed") { stopAccQr(); accQrOk = true; $("#afQrState").textContent = "✅ 已确认！点击右下角「保存」入库"; return; }
                        else if (p.status !== "waiting") { stopAccQr(); $("#afQrState").textContent = p.message || "二维码已失效，请重试"; return; }
                    } catch (e) {}
                    if (accQrSid === sid && !accQrOk) accQrTimer = setTimeout(pollNext, 1200);
                };
                accQrTimer = setTimeout(pollNext, 1000);
            } catch (e) { toast(e.message, "err"); }
        };
        $("#afSaveBtn").onclick = async () => {
            const body = {
                id: editAccId, kind: $("#afKind").value, name: $("#afName").value.trim(),
                cache_dir_path: $("#afDir").value.trim(), cache_quota_gb: Number($("#afQuota").value || 5120),
                max_concurrent: Number($("#afConc").value || 5), weight: Number($("#afWeight").value || 100),
                rate: Number($("#afRate").value || 2.5), enabled: $("#afEnabled").checked,
                cookie: $("#afCookie").value.trim(), session_id: accQrOk ? accQrSid : "",
            };
            try { await api("/api/pool/accounts/save", { body }); stopAccQr(); $("#accModal").classList.remove("show"); toast("账号已加密保存", "ok"); loadPoolPage(); }
            catch (e) { toast(e.message, "err"); }
        };
        $("#afDelBtn").onclick = async () => {
            if (!editAccId || !(await confirmDlg("删除账号", "确定删除该账号并销毁密文？", { ok: "删除", danger: true }))) return;
            try { await api("/api/pool/accounts/delete", { body: { id: editAccId } }); $("#accModal").classList.remove("show"); toast("已删除", "ok"); loadPoolPage(); }
            catch (e) { toast(e.message, "err"); }
        };

        // 系统日志
        $("#logSeg").addEventListener("click", (ev) => {
            const b = ev.target.closest("button"); if (!b) return;
            S.logKind = b.dataset.v;
            $$("#logSeg button").forEach((x) => x.classList.toggle("on", x === b));
            loadLogs().catch((e) => toast(e.message, "err"));
        });
        let lt = null;
        $("#logSearch").addEventListener("input", () => { clearTimeout(lt); lt = setTimeout(() => loadLogs().catch(() => {}), 300); });
        const syncLogAutoTimer = () => {
            if (S.logTimer) { clearInterval(S.logTimer); S.logTimer = null; }
            if ($("#logAuto") && $("#logAuto").checked) {
                S.logTimer = setInterval(() => { if (S.page === "logs" && !document.hidden) loadLogs().catch(() => {}); }, 3500);
            }
        };
        $("#logAuto").addEventListener("change", syncLogAutoTimer);
        syncLogAutoTimer();
        $("#logRefreshBtn").onclick = () => loadLogs().catch((e) => toast(e.message, "err"));
        $("#logClearBtn").onclick = async () => {
            if (!(await confirmDlg("清空日志", "确定清空全部系统日志文件？", { ok: "清空", danger: true }))) return;
            try { await api("/api/logs/clear", { body: {} }); toast("日志已清空", "ok"); loadLogs(); }
            catch (e) { toast(e.message, "err"); }
        };

        // 系统设置（Tab 切换 + 定时计划 + 密码 + 热重载反代）
        const setTabSeg = $("#setTabSeg");
        if (setTabSeg) {
            setTabSeg.addEventListener("click", (ev) => {
                const b = ev.target.closest("button[data-stab]");
                if (!b) return;
                applySettingsTab(b.dataset.stab, true);
            });
        }
        $("#schedAddBtn").onclick = () => { S.schedDraft.push({ name: `计划${S.schedDraft.length + 1}`, cron: "*/30 * * * *", mappings: [], groups: [], enabled: true, subs: true, emby: true }); renderSchedEditor(); };
        $("#webhookTestBtn").onclick = async () => {
            try { await api("/api/webhook/test", { body: {} }); toast("测试通知已发送", "ok"); }
            catch (e) { toast("发送失败：" + e.message, "err"); }
        };
        $("#telegramTestBtn").onclick = async () => {
            const box = $("#tgTestResult");
            let res;
            try { res = await api("/api/telegram/test", { body: {} }); toast("测试消息已发送", "ok"); }
            catch (e) { res = e.data || {}; toast("发送失败：" + e.message, "err"); }
            const rows = (res.results || []).map((r) => `${r.ok ? "✅" : "❌"} ${r.target}${r.ok ? "" : "：" + r.error}`);
            for (const [a, b] of Object.entries(res.migrated || {})) rows.push(`群 ${a} 已升级为超级群组 ${b}，请更新发送目标`);
            box.textContent = rows.join("\n");
            box.style.display = rows.length ? "" : "none";
        };
        $("#tgUseDirBtn").onclick = async () => {
            const cid = localStorage.getItem("hub115_links_cid");
            if (!cid) { toast("请先在云盘「云下载」或「链接分享」中选定一个保存目录", "warn"); return; }
            try {
                const t = await api("/api/links/target", { body: { cid } });
                $('[data-k="telegram.link_dir"]').value = t.cid;
                $("#tgDirPath").textContent = `${t.path}（保存后生效）`;
            } catch (e) { toast(e.message, "err"); }
        };
        $("#schedSaveBtn").onclick = async () => {
            try { await api("/api/schedules", { body: { schedules: S.schedDraft } }); toast("定时计划已保存", "ok"); loadSettings(); }
            catch (e) { toast(e.message, "err"); }
        };
        $("#schedList").addEventListener("input", (ev) => {
            const r = ev.target.closest(".sched-edit"), f = ev.target.dataset.sf;
            if (!r || !f) return;
            S.schedDraft[Number(r.dataset.i)][f] = ev.target.value;
        });
        $("#schedList").addEventListener("change", (ev) => {
            const r = ev.target.closest(".sched-edit"), f = ev.target.dataset.sf;
            if (!r || !f) return;
            const s = S.schedDraft[Number(r.dataset.i)];
            if (f === "scope") {
                if (ev.target.value === "all") { s.mappings = []; s.groups = []; }
                else if (ev.target.value === "groups") { s.mappings = []; s.groups = ["daily"]; }
                else { s.groups = []; s.mappings = S.ov && S.ov.mappings[0] ? [S.ov.mappings[0].name] : []; }
                renderSchedEditor();
            } else if (["enabled", "subs", "emby"].includes(f)) s[f] = ev.target.checked;
        });
        $("#pwdBtn").onclick = async () => {
            const o = $("#pwdOld").value, n = $("#pwdNew").value, n2 = $("#pwdNew2").value;
            if (n !== n2) { toast("两次新密码不一致", "err"); return; }
            if (n.length < 8) { toast("新密码至少 8 位", "err"); return; }
            try { await api("/api/auth/password", { body: { old: o, new: n } }); $("#pwdOld").value = $("#pwdNew").value = $("#pwdNew2").value = ""; toast("密码已修改", "ok"); }
            catch (e) { toast(e.message, "err"); }
        };

        // 顶部通用操作
        $("#refreshBtn").onclick = () => {
            const p = S.page;
            const act = p === "sync"
                ? loadSyncPage(true)
                : p === "drive" && window.HubDrive
                    ? window.HubDrive.refresh()
                    : p === "tasks" && window.HubTasks
                        ? window.HubTasks.refresh()
                        : PAGES[p].load();
            Promise.resolve(act).then(() => toast("已刷新", "ok")).catch((e) => toast(e.message, "err"));
        };
        $("#menuBtn").onclick = () => {
            if (window.innerWidth <= 860) document.body.classList.toggle("mobile-open");
            else document.body.classList.toggle("collapsed");
        };
        const setThemeIcon = () => {
            const dark = document.documentElement.getAttribute("data-theme") !== "light";
            $("#themeBtn").innerHTML = ic(dark ? "sun" : "moon") + `<span>${dark ? "浅色模式" : "深色模式"}</span>`;
        };
        setThemeIcon();
        $("#themeBtn").onclick = () => {
            const next = document.documentElement.getAttribute("data-theme") === "light" ? "dark" : "light";
            document.documentElement.setAttribute("data-theme", next);
            localStorage.setItem("hub115_theme", next);
            setThemeIcon();
        };
        $("#logoutBtn").onclick = async () => { try { localStorage.removeItem("hub115_drv_perm_snap_v1"); await api("/api/auth/logout", { body: {} }); } catch (e) {} location.href = "/login"; };
        window.addEventListener("hashchange", () => go(location.hash.slice(1) || "dashboard", true));
        window.addEventListener("resize", () => { if (S.page === "dashboard" && S.dash) renderDashChart(S.dash.timeline || []); });
        document.addEventListener("keydown", (ev) => {
            if (ev.key === "Escape") {
                $$(".modal.show").forEach((m) => {
                    if (m.id === "confirmModal") return;
                    if (m.id === "rbPinModal" && window.HubRecycle && typeof window.HubRecycle.cancelPinModal === "function") {
                        window.HubRecycle.cancelPinModal();
                        return;
                    }
                    m.classList.remove("show");
                });
            }
        });
    }

    async function heartbeat() {
        const el = $("#onlineText");
        try {
            const r = await fetch("/health", { cache: "no-store" });
            if (!r.ok) throw new Error();
            const d = await r.json().catch(() => null);
            if (d) {
                showRunningVersion(d.version);
                // 重启等待期间由重启流程自行比对进程标识，心跳不得覆盖基准值
                if (d.boot_id && !VUP.restarting) {
                    const swapped = !!VUP.bootId && VUP.bootId !== d.boot_id;
                    VUP.bootId = d.boot_id;
                    if (swapped) fetchVersionStatus("local");
                }
            }
            el.style.color = "var(--success)";
            el.innerHTML = '<span class="dot"></span>运行正常';
        } catch (e) {
            el.style.color = "var(--danger)";
            el.innerHTML = '<span class="dot" style="background:var(--danger)"></span>离线';
        }
    }
    setInterval(heartbeat, 20000);
    setInterval(() => {
        if (document.hidden) return;
        if (S.page === "dashboard") loadDashboard().catch(() => {});
        else if (S.page === "sync") loadLifeStatus(20).catch(() => {});
        else if (S.page === "pool") loadPoolPage().catch(() => {});
    }, 15000);

    function syncPageSizeSelect(sel, val, formatFn) {
        if (!sel) return;
        const n = Math.max(1, Math.min(200, Math.floor(Number(val) || 50)));
        const sVal = String(n);
        Array.from(sel.querySelectorAll('option[data-custom-ps="1"]')).forEach((o) => o.remove());
        const hasFixed = Array.from(sel.options).some((o) => o.value === sVal);
        if (!hasFixed) {
            const opt = document.createElement("option");
            opt.value = sVal;
            opt.dataset.customPs = "1";
            opt.textContent = typeof formatFn === "function" ? formatFn(n) : `每页 ${n} 条`;
            const customOpt = sel.querySelector('option[value="custom"]');
            if (customOpt) sel.insertBefore(opt, customOpt);
            else sel.appendChild(opt);
        }
        sel.value = sVal;
    }

    function promptPageSize(opts) {
        opts = opts || {};
        const minV = Math.max(1, Number(opts.min || 1));
        const maxV = Math.min(200, Math.max(minV, Number(opts.max || 200)));
        const cur = Math.max(minV, Math.min(maxV, Math.floor(Number(opts.current || 30))));
        const unit = opts.unit || "条";
        const modal = $("#pageSizeModal");
        const inp = $("#psModalInp");
        const okBtn = $("#psModalOk");
        const cancelBtn = $("#psModalCancel");
        const closeBtn = $("#psModalClose");
        if (!modal || !inp || !okBtn) {
            const raw = window.prompt(`请输入每页显示数量（${minV}～${maxV} ${unit}）：`, String(cur));
            if (raw === null) return Promise.resolve(null);
            const n = Math.floor(Number(String(raw).trim()));
            if (!Number.isFinite(n) || n < minV || n > maxV) {
                toast(`请输入 ${minV}～${maxV} 之间的整数`, "warn");
                return Promise.resolve(null);
            }
            return Promise.resolve(n);
        }
        $("#psModalTitle").textContent = opts.title || "自定义每页显示数量";
        $("#psModalHint").textContent = `请输入每页显示的${unit}数（范围 ${minV}～${maxV}）：`;
        inp.min = String(minV);
        inp.max = String(maxV);
        inp.value = String(cur);
        modal.classList.add("show");
        setTimeout(() => { inp.focus(); inp.select(); }, 40);
        return new Promise((resolve) => {
            const done = (v) => {
                modal.classList.remove("show");
                okBtn.onclick = null;
                if (cancelBtn) cancelBtn.onclick = null;
                if (closeBtn) closeBtn.onclick = null;
                inp.onkeydown = null;
                resolve(v);
            };
            const submit = () => {
                const raw = String(inp.value || "").trim();
                if (!/^\d+$/.test(raw)) {
                    toast(`请输入 ${minV}～${maxV} 之间的整数`, "warn");
                    inp.focus();
                    return;
                }
                const n = Number(raw);
                if (n < minV || n > maxV) {
                    toast(`每页数量须在 ${minV}～${maxV} 之间`, "warn");
                    inp.focus();
                    return;
                }
                done(n);
            };
            okBtn.onclick = submit;
            if (cancelBtn) cancelBtn.onclick = () => done(null);
            if (closeBtn) closeBtn.onclick = () => done(null);
            inp.onkeydown = (ev) => {
                if (ev.key === "Enter") { ev.preventDefault(); submit(); }
                else if (ev.key === "Escape") { ev.preventDefault(); done(null); }
            };
        });
    }

    function parseGoPage(val, maxPage) {
        const raw = String(val || "").trim();
        if (!/^\d+$/.test(raw)) return 0;
        const n = Number(raw);
        if (!Number.isSafeInteger(n) || n < 1) return 0;
        return Math.min(Math.max(1, Number(maxPage || 1)), n);
    }

    function renderPager(boxEl, curPage, totalPages, attrName, goId, opts) {
        if (!boxEl) return;
        opts = opts || {};
        const disAll = !!opts.disabled;
        const tp = Math.max(1, Number(totalPages || 1));
        const cp = Math.max(1, Math.min(tp, Number(curPage || 1)));
        const mk = (pg, lbl, cls, dis) =>
            `<button class="lk-pg-btn ${cls || ""}" type="button" ${attrName}="${pg}" ${(dis || disAll) ? "disabled" : ""}>${esc(lbl)}</button>`;
        const goHtml = tp >= 2
            ? `<input class="lk-pg-go" id="${esc(goId)}" type="number" min="1" max="${tp}" placeholder="GO" title="输入页码回车直达 (1-${tp})" ${disAll ? "disabled" : ""}>`
            : "";
        const out = [mk(cp - 1, "上一页", "nav", cp <= 1)];
        const start = Math.max(1, cp - 1);
        const end = Math.min(tp, cp <= 2 ? Math.min(tp, tp <= 3 ? tp - 1 : 3) : cp + 1);
        if (tp === 1) {
            out.push(mk(1, "1", "on", false));
        } else {
            if (start > 1) {
                out.push(mk(1, "1", cp === 1 ? "on" : "", false));
                if (start > 2) out.push('<span class="lk-pg-dots">…</span>');
            }
            for (let p = start; p <= Math.min(end, tp - 1); p++) {
                out.push(mk(p, String(p), p === cp ? "on" : "", false));
            }
            if (end < tp - 1) out.push('<span class="lk-pg-dots">…</span>');
            if (goHtml) out.push(goHtml);
            out.push(mk(tp, String(tp), cp === tp ? "on" : "", false));
        }
        out.push(mk(cp + 1, "下一页", "nav", cp >= tp));
        boxEl.innerHTML = out.join("");
    }

    // 暴露轻量公共桥接供独立模块（如 drive.js）复用，避免 app.js 继续膨胀
    window.Hub = {
        $, $$, esc, ic, hydrate, api, toast, confirmDlg, copyText,
        fmtBytes, fmtNum, fmtShortTs, fmtYmdHm, go, openMasterModal,
        syncPageSizeSelect, promptPageSize, renderPager, parseGoPage, saveLastRoute,
    };

    // ============================================================ 版本检测、在线更新、重启与版本回退
    const DOCKER_UPGRADE_CMD = "docker compose pull && docker compose up -d";
    const RESTART_WAIT_MS = 90000;
    const VUP = {
        open: false,
        checking: false,      // 正在检查 GitHub 最新版本
        inFlight: "",         // 互斥锁：update | rollback | restart，从点击入口一直持有到流程结束
        busyOp: false,        // 更新 / 回退请求已发出，等待后端完成
        restarting: false,
        rollbackOpen: false,
        data: null,
        bootId: "",           // 当前后端进程标识（来自 /health）
        statusSeq: 0,         // 状态请求序号，只有最新一次的响应可以落地
        pollSeq: 0,           // 轮询序号，递增即作废此前全部轮询
        pollTimer: null,
    };

    function showRunningVersion(ver) {
        const d = VUP.data;
        const el = $("#brandVerText");
        if (!el || !ver || (d && (d.pending_restart || d.has_update || d.interrupted_update))) return;
        el.textContent = "v" + ver;
    }

    function syncVerBadgeUI() {
        const btn = $("#brandVerBtn");
        const txt = $("#brandVerText");
        const dot = $("#brandVerDot");
        const d = VUP.data;
        if (!btn || !txt || !dot) return;
        const curTag = curVerTag();
        btn.classList.remove("has-upd", "need-restart");
        dot.style.display = "";
        if (d && d.interrupted_update) {
            txt.textContent = `${curTag} · 更新中断`;
            btn.classList.add("need-restart");
            btn.title = "上次更新中途中断，点击查看恢复方式";
        } else if (d && d.pending_restart) {
            txt.textContent = `${curTag} · 待重启`;
            btn.classList.add("need-restart");
            btn.title = `已就绪 ${d.staged_tag || ""}，点击立即重启服务`;
        } else if (d && d.has_update) {
            txt.textContent = `${curTag} · 新版本`;
            btn.classList.add("has-upd");
            btn.title = `发现新版本 ${d.latest_tag || ""}，点击查看与一键更新`;
        } else {
            txt.textContent = curTag;
            dot.style.display = "none";
            btn.title = "点击检查版本更新或回退历史版本";
        }
    }

    function curVerTag() {
        const el = $("#brandVerText");
        return (VUP.data && VUP.data.current_tag) || (el && el.textContent ? el.textContent.split(" ")[0] : "v—");
    }

    function fmtPubDate(iso) {
        const m = String(iso || "").match(/^(\d{4}-\d{2}-\d{2})/);
        return m ? m[1] : "";
    }

    function activeTasksOf(d) {
        return (d && Array.isArray(d.active_tasks)) ? d.active_tasks : [];
    }

    function verTasksBoxHtml(tasks, title, cls) {
        if (!tasks.length) return "";
        return `<div class="${cls}"><div class="vp-busy-h">${title}</div><ul>${tasks.map((t) => `<li>${esc(t.label || "")}</li>`).join("")}</ul></div>`;
    }

    function dockerLayerHintHtml(d) {
        if (!d || d.deploy_mode !== "docker") return "";
        return `<div class="vp-docker-box">
            <div class="vp-docker-h"><span>Docker 永久升级命令</span><button type="button" class="vp-copy-btn" id="vpCopyDockerBtn">复制</button></div>
            <code class="vp-docker-cmd">${esc(DOCKER_UPGRADE_CMD)}</code>
            <div class="vp-docker-note">面板内更新只写入容器可写层，重建容器会还原为镜像自带版本；需要永久升级请执行上方命令。</div>
        </div>`;
    }

    function verBodyHtml(d) {
        const curTag = curVerTag();
        if (VUP.restarting) {
            return `<div class="vp-hero">
                <div class="vp-spin-lg">${ic("refresh")}</div>
                <div class="vp-state-title">正在重启服务…</div>
                <div class="vp-state-sub">等待新进程上线，确认后自动刷新页面</div>
            </div>`;
        }
        if (VUP.busyOp || (d && d.updating)) {
            return `<div class="vp-hero">
                <div class="vp-spin-lg">${ic("refresh")}</div>
                <div class="vp-state-title">正在应用版本变更</div>
                <div class="vp-state-sub">${esc((d && d.progress) || "正在下载并校验更新包…")}</div>
            </div>`;
        }
        if (!d) {
            return `<div class="vp-hero">
                <div class="vp-ver-big">${esc(curTag)}</div>
                <div class="vp-state-sub">${VUP.checking ? "正在检查 GitHub 最新版本…" : "点击右上角刷新按钮检查版本"}</div>
            </div>`;
        }
        const lock = VUP.inFlight ? "disabled" : "";
        const active = activeTasksOf(d);
        const lastErr = d.last_error ? `<div class="vp-err-note wrap">上次操作失败：${esc(d.last_error)}</div>` : "";

        const broken = d.interrupted_update;
        if (broken) {
            const lbl = broken.action === "rollback" ? "回退" : "更新";
            const retryTag = d.latest_tag || d.current_tag || "";
            let act = "";
            if (!d.can_self_update) act = `<div class="vp-ro-note">代码目录不可写，请手动恢复源码后重启服务</div>`;
            else if (broken.backup_id) act = `<button type="button" class="btn btn-primary btn-sm vp-full-btn" id="vpRecoverBtn" ${lock}>${ic("history")}<span>恢复更新前快照 ${esc(broken.backup_tag || "")}</span></button>`;
            else act = `<div class="vp-ro-note">未找到更新前的本地快照，可重新下载完整源码覆盖修复</div>
                <button type="button" class="btn btn-primary btn-sm vp-full-btn" id="vpRepairBtn" data-vptag="${esc(retryTag)}" ${lock}>${ic("download")}<span>重新安装 ${esc(retryTag)}</span></button>`;
            return `<div class="vp-hero">
                <div class="vp-ver-big">${esc(curTag)}</div>
                <div class="vp-state-title warn">上次${lbl}${broken.target_version ? `至 v${esc(broken.target_version)} ` : ""}中途中断</div>
                <div class="vp-err-note wrap">${esc(broken.message || "源码可能新旧混杂，请先恢复快照再重启服务")}</div>
                <div class="vp-acts">${act}</div>
                ${dockerLayerHintHtml(d)}
            </div>`;
        }
        if (d.pending_restart) {
            const lbl = d.staged_action === "rollback" ? "回退" : "更新";
            const undo = (d.rollback_releases || []).find((x) => x.is_undo && x.has_backup);
            const restartHtml = d.can_restart
                ? `<button type="button" class="btn ${active.length ? "btn-ghost" : "btn-primary"} btn-sm vp-full-btn" id="vpRestartBtn" ${lock}>${ic("refresh")}<span>${active.length ? "仍要立即重启服务" : "立即重启服务"}</span></button>`
                : `<div class="vp-ro-note">当前环境不支持自动重启，请手动重启 hub115 服务</div>`;
            const undoHtml = (undo && d.can_self_update)
                ? `<button type="button" class="btn btn-ghost btn-sm vp-full-btn" data-vprb-tag="${esc(undo.tag)}" data-vprb-bk="${esc(undo.backup_id)}" ${lock}>${ic("history")}<span>撤销本次${lbl}（恢复 ${esc(undo.tag)}）</span></button>`
                : "";
            return `<div class="vp-hero">
                <div class="vp-ver-diff">
                    <span class="vp-ver-old">${esc(curTag)}</span>
                    <span class="vp-ver-arr">→</span>
                    <span class="vp-ver-new ok">${esc(d.staged_tag || "")}</span>
                </div>
                <div class="vp-state-title ok">${lbl}已就绪，请重启服务生效</div>
                <div class="vp-state-sub">重启期间服务会短暂离线，新进程上线后自动刷新面板</div>
                ${lastErr}
                ${verTasksBoxHtml(active, `检测到 ${active.length} 项后台任务运行中（建议完成后再重启）：`, "vp-busy-box")}
                <div class="vp-acts">${restartHtml}${undoHtml}</div>
                ${dockerLayerHintHtml(d)}
            </div>`;
        }
        if (d.has_update) {
            const notes = String(d.release_notes || "").replace(/^#+\s*/gm, "").replace(/\*\*/g, "").trim();
            const updHtml = d.can_self_update
                ? `<button type="button" class="btn btn-primary btn-sm vp-full-btn" id="vpUpdateBtn" ${lock}>${ic("download")}<span>立即更新到 ${esc(d.latest_tag)}</span></button>`
                : `<div class="vp-ro-note">${d.deploy_mode === "docker" ? "容器代码目录为只读，请使用下方 Docker 命令升级" : "代码目录不可写，请检查目录权限或手动升级"}</div>`;
            return `<div class="vp-hero">
                <div class="vp-ver-diff">
                    <span class="vp-ver-old">${esc(curTag)}</span>
                    <span class="vp-ver-arr">→</span>
                    <span class="vp-ver-new">${esc(d.latest_tag)}</span>
                </div>
                <div class="vp-state-sub">发现新版本${d.published_at ? " · " + esc(fmtPubDate(d.published_at)) : ""}</div>
                ${lastErr}
                ${verTasksBoxHtml(active, `当前有 ${active.length} 项任务运行中（更新源码不会中断任务，请等结束后再重启）：`, "vp-busy-box")}
                ${notes ? `<div class="vp-notes">${esc(notes)}</div>` : ""}
                <div class="vp-acts">${updHtml}</div>
                ${dockerLayerHintHtml(d)}
                <a class="vp-gh-link" href="${esc(d.release_url)}" target="_blank" rel="noopener">${ic("github")}<span>查看发布说明</span></a>
            </div>`;
        }
        const known = !d.check_error && Number(d.checked_at || 0) > 0;
        let note = `<div class="vp-state-sub">${known ? "已是最新版本" : (VUP.checking ? "正在检查 GitHub 最新版本…" : "尚未检查更新，点击右上角刷新按钮检查")}</div>`;
        if (d.check_error) note = `<div class="vp-err-note" title="${esc(d.check_error)}">检查失败：${esc(d.check_error)}</div>`;
        return `<div class="vp-hero">
            <div class="vp-ver-line">
                <span class="vp-ver-big">${esc(curTag)}</span>
                ${known ? `<span class="vp-ok-ic">${ic("check")}</span>` : ""}
            </div>
            ${note}
            ${lastErr}
            <a class="vp-gh-link" href="${esc(d.current_release_url || "https://github.com/blu-jeans/hub115/releases")}" target="_blank" rel="noopener">${ic("github")}<span>查看发布</span></a>
        </div>`;
    }

    function verRollbackListHtml(d) {
        const items = (d && Array.isArray(d.rollback_releases)) ? d.rollback_releases : [];
        if (!items.length) return `<div class="vp-rb-empty">暂无可回退的历史版本记录</div>`;
        const locked = !!(VUP.inFlight || VUP.busyOp || VUP.restarting || d.updating);
        return `<div class="vp-rb-list">${items.map((it) => {
            const tag = esc(it.tag || ("v" + it.version));
            const meta = it.has_backup
                ? `<span class="vp-rb-tag bk">${it.is_undo ? "撤销 · 本地备份" : "本地备份"}</span>`
                : `<span class="vp-rb-date">${esc(fmtPubDate(it.published_at) || "GitHub")}</span>`;
            const warn = it.lacks_updater ? `<span class="vp-rb-tag old" title="该版本没有内置更新器，回退后无法在面板内升级">无更新器</span>` : "";
            const act = d.can_self_update
                ? `<button type="button" class="btn btn-ghost btn-xs vp-rb-btn" data-vprb-tag="${tag}" data-vprb-bk="${esc(it.backup_id || "")}" ${locked ? "disabled" : ""}>${it.is_undo ? "撤销" : "回退"}</button>`
                : `<a class="vp-rb-a" href="${esc(it.url)}" target="_blank" rel="noopener">查看</a>`;
            return `<div class="vp-rb-row"><span class="vp-rb-ver mono">${tag}</span>${meta}${warn}${act}</div>`;
        }).join("")}</div>`;
    }

    function renderVerPopover() {
        const pop = $("#verPopover");
        if (!pop || !VUP.open) return;
        const d = VUP.data;
        const locked = !!(VUP.checking || VUP.inFlight || VUP.busyOp || VUP.restarting || (d && d.updating));
        const keep = [".vp-notes", ".vp-rb-list"].map((s) => { const el = $(s, pop); return el ? el.scrollTop : 0; });
        pop.innerHTML = `
            <div class="vp-head">
                <span class="vp-head-t">当前版本</span>
                <button type="button" class="icon-btn vp-ref-btn ${VUP.checking ? "spinning" : ""}" id="vpRefreshBtn" title="立即检查最新版本" ${locked ? "disabled" : ""}>${ic("refresh")}</button>
            </div>
            <div class="vp-body">${verBodyHtml(d)}</div>
            <div class="vp-foot ${VUP.rollbackOpen ? "open" : ""}">
                <button type="button" class="vp-rb-toggle" id="vpRollbackToggle">
                    <span class="vp-rb-tl">${ic("history")}<span>版本回退</span></span>
                    <span class="vp-rb-chev">${ic("chev_down")}</span>
                </button>
                ${VUP.rollbackOpen ? verRollbackListHtml(d) : ""}
            </div>`;
        [".vp-notes", ".vp-rb-list"].forEach((s, i) => { const el = $(s, pop); if (el && keep[i]) el.scrollTop = keep[i]; });
        positionVerPopover();
    }

    function positionVerPopover() {
        const pop = $("#verPopover");
        const btn = $("#brandVerBtn");
        if (!pop || !btn) return;
        const r = btn.getBoundingClientRect();
        const pw = pop.offsetWidth || 304;
        const ph = pop.offsetHeight || 280;
        const left = Math.max(12, Math.min(r.left - 8, window.innerWidth - pw - 12));
        const top = Math.max(12, Math.min(r.bottom + 10, window.innerHeight - ph - 12));
        pop.style.left = `${Math.round(left)}px`;
        pop.style.top = `${Math.round(top)}px`;
    }

    function applyVerData(d) {
        VUP.data = d;
        syncVerBadgeUI();
        renderVerPopover();
        // 其他标签页发起、或刷新页面前就在执行的更新：接续显示进度
        if (d.updating && !VUP.busyOp && !VUP.restarting && !VUP.pollTimer) startVerPoll();
    }

    // mode：local 只读本地状态（零外网请求）；check 使用后端 60 分钟缓存；force 仅由用户点刷新按钮触发
    async function fetchVersionStatus(mode) {
        const local = mode === "local";
        if (!local) {
            if (VUP.checking) return false;
            VUP.checking = true;
            renderVerPopover();
        }
        const my = ++VUP.statusSeq;
        try {
            const d = await api("/api/system/version" + (local ? "?local_only=1" : (mode === "force" ? "?force=1" : "")));
            if (my === VUP.statusSeq) applyVerData(d);
            // 检查 GitHub 期间本地状态已更新过：改为重读本地状态，避免用较早的运行态覆盖
            else if (!local) await fetchVersionStatus("local");
            return true;
        } catch (e) {
            if (mode === "force") toast("检查版本失败：" + e.message, "err");
            return false;
        } finally {
            if (!local) {
                VUP.checking = false;
                renderVerPopover();
            }
        }
    }

    function openVerPopover() {
        const pop = $("#verPopover");
        if (!pop) return;
        VUP.open = true;
        pop.classList.add("show");
        renderVerPopover();
        fetchVersionStatus("local");
    }

    function closeVerPopover() {
        const pop = $("#verPopover");
        VUP.open = false;
        if (pop) pop.classList.remove("show");
    }

    function stopVerPoll() {
        VUP.pollSeq++;
        if (VUP.pollTimer) clearTimeout(VUP.pollTimer);
        VUP.pollTimer = null;
    }

    // 串行进度轮询：上一次响应返回后才安排下一次，只读本地状态
    function startVerPoll() {
        stopVerPoll();
        const my = VUP.pollSeq;
        const step = async () => {
            const ok = await fetchVersionStatus("local");
            if (my !== VUP.pollSeq) return;
            if (!VUP.busyOp && !(VUP.data && VUP.data.updating)) { VUP.pollTimer = null; return; }
            VUP.pollTimer = setTimeout(step, ok ? 800 : 3000);
        };
        VUP.pollTimer = setTimeout(step, 500);
    }

    // 更新 / 回退 / 重启共用的入口锁；同时收起弹窗，保证确认框不被遮挡
    function beginVerOp(kind) {
        if (VUP.inFlight || VUP.busyOp || VUP.restarting || (VUP.data && VUP.data.updating)) {
            toast("已有更新、回退或重启操作正在进行，请稍候", "info");
            return false;
        }
        VUP.inFlight = kind;
        closeVerPopover();
        return true;
    }

    function endVerOp() {
        VUP.inFlight = "";
        renderVerPopover();
    }

    async function liveActiveTasks() {
        await fetchVersionStatus("local");
        return activeTasksOf(VUP.data);
    }

    // 带忙碌确认的提交：用户已确认过任务清单则直接 force；否则遇到 409 且确有任务在跑时再问一次
    async function postWithBusyConfirm(url, body, force, actLbl) {
        try {
            return await api(url, { body: force ? Object.assign({}, body, { force: true }) : body });
        } catch (e) {
            if (e.status !== 409 || force) throw e;
            const tasks = await liveActiveTasks();
            if (!tasks.length || VUP.data.updating || (VUP.data.interrupted_update && VUP.data.interrupted_update.backup_id && VUP.inFlight === "restart")) throw e;
            const go = await confirmDlg(
                `有任务运行中 · 仍要${actLbl}？`,
                `${esc(e.message)}${verTasksBoxHtml(tasks, `正在运行的后台任务（${tasks.length} 项）：`, "vp-dlg-busy")}`,
                { ok: `仍要${actLbl}`, danger: true }
            );
            return go ? api(url, { body: Object.assign({}, body, { force: true }) }) : null;
        }
    }

    // 更新与回退的公共流程：确认 → 提交 → 串行轮询进度 → 展示结果
    async function applyVersionChange(o) {
        if (!beginVerOp(o.kind)) return;
        const lbl = o.kind === "update" ? "更新" : (o.undo ? "撤销" : "回退");
        let reopen = false;
        try {
            const active = await liveActiveTasks();
            const d = VUP.data || {};
            const busy = active.length
                ? `${verTasksBoxHtml(active, `正在运行的后台任务（${active.length} 项）：`, "vp-dlg-busy")}<span class="vp-dlg-warn">写入源码阶段不会中断上述任务，但完成后请等待任务结束再重启服务。确认后将强制执行本次${lbl}。</span>`
                : "";
            const docker = d.deploy_mode === "docker"
                ? `<div class="vp-dlg-note">当前为 Docker 部署：变更只写入容器可写层，重建容器会还原为镜像自带版本。永久升级请使用 <code>${esc(DOCKER_UPGRADE_CMD)}</code>。</div>`
                : "";
            const ok = await confirmDlg(o.title, `${o.html}${docker}${busy}`, {
                ok: active.length ? `仍要${lbl}` : o.ok,
                danger: o.kind !== "update" || active.length > 0,
            });
            if (!ok) return;
            reopen = true;
            VUP.busyOp = true;
            if (VUP.data) VUP.data.progress = o.progress;
            openVerPopover();
            startVerPoll();
            const res = await postWithBusyConfirm(o.url, o.body, active.length > 0, lbl);
            if (!res) return;
            const tag = res.staged_tag || o.tag;
            toast(res.pending_restart === false ? `源码已恢复为当前运行版本 ${tag}，无需重启` : `${tag} 已就绪，请点击「立即重启服务」生效`, "ok");
        } catch (e) {
            // 连接中断或网关超时不代表后端已停止，以本地状态为准
            VUP.busyOp = false;
            await fetchVersionStatus("local");
            if (VUP.data && VUP.data.updating) toast(`与服务的连接中断，${lbl}仍在后台执行`, "info");
            else toast(`${lbl}失败：${e.message}`, "err");
        } finally {
            VUP.busyOp = false;
            stopVerPoll();
            endVerOp();
            if (reopen) openVerPopover();
            // 断线期间状态读不到时保持轮询，恢复后自动更新结果
            if (VUP.data && VUP.data.updating) startVerPoll();
        }
    }

    function doSystemUpdate(tag) {
        return applyVersionChange({
            kind: "update",
            url: "/api/system/update",
            body: { tag },
            tag,
            title: "在线更新 hub115",
            html: `确定下载并更新到 <b>${esc(tag)}</b> 吗？<br><span class="hint">更新前会自动备份当前源码并预编译校验，不改动配置文件与数据库；完成后需重启服务生效。</span>`,
            ok: "开始更新",
            progress: `正在下载 ${tag} 源码包…`,
        });
    }

    // 回退到没有内置更新器的旧版本后，面板内无法再升级，必须提前告知手动恢复方式
    function legacyRollbackWarnHtml(tag) {
        const d = VUP.data || {};
        const diskTag = (d.pending_restart && d.staged_tag) || d.current_tag || "v当前版本";
        const how = d.deploy_mode === "docker"
            ? "在宿主机执行 <code>docker compose up -d --force-recreate</code>，重建容器即还原为镜像自带版本"
            : `在源码目录解压回退前自动保存的快照：<code>tar -xzf 数据目录/update_backups/${esc(diskTag)}_*.tar.gz</code>，再手动重启服务`;
        return `<div class="vp-dlg-danger"><b>${esc(tag)} 没有内置更新器。</b>回退并重启后，面板将不再提供版本更新与回退入口，无法从网页升回新版本。<br>如需恢复：${how}。</div>`;
    }

    function doSystemRollback(tag, backupId) {
        const list = (VUP.data && VUP.data.rollback_releases) || [];
        const item = list.find((x) => (backupId ? x.backup_id === backupId : x.tag === tag)) || {};
        const src = backupId ? `本地快照 <code>${esc(backupId)}</code>（无需联网）` : `GitHub 历史发布 <b>${esc(tag)}</b>`;
        return applyVersionChange({
            kind: "rollback",
            undo: !!item.is_undo,
            url: "/api/system/rollback",
            body: { backup_id: backupId || "", tag: tag || "" },
            tag,
            title: item.is_undo ? `撤销待重启的变更，恢复 ${tag}` : `版本回退至 ${tag}`,
            html: `确定恢复到 ${src} 吗？<br><span class="hint">执行前会自动备份磁盘上的现有源码，不改动配置文件与数据库。若目标版本与当前数据库结构差异较大，请谨慎操作。</span>${item.lacks_updater ? legacyRollbackWarnHtml(tag) : ""}`,
            ok: item.is_undo ? "确认撤销" : "确认回退",
            progress: `正在恢复 ${tag}…`,
        });
    }

    async function readHealth() {
        const ac = new AbortController();
        const t = setTimeout(() => ac.abort(), 4000);
        try {
            const r = await fetch("/health", { cache: "no-store", signal: ac.signal });
            if (!r.ok) throw new Error("HTTP " + r.status);
            return await r.json();
        } finally { clearTimeout(t); }
    }

    // 等待新进程上线；返回新进程的 /health 数据，超时返回 null
    async function waitForNewProcess(prevBootId, prevVer) {
        stopVerPoll();
        const my = VUP.pollSeq;
        const deadline = Date.now() + RESTART_WAIT_MS;
        let sawDown = false;
        while (Date.now() < deadline) {
            await new Promise((resolve) => { VUP.pollTimer = setTimeout(resolve, 1000); });
            if (my !== VUP.pollSeq) return null;
            let h = null;
            try { h = await readHealth(); } catch (_) { sawDown = true; }
            if (!h || h.status !== "ok") continue;
            const verChanged = !!(prevVer && h.version && h.version !== prevVer);
            if (prevBootId) {
                // 旧版本的 /health 不带 boot_id：标识消失且版本已变，同样说明进程已更换
                if (h.boot_id ? h.boot_id !== prevBootId : verChanged) return h;
            } else if (sawDown && verChanged) {
                return h;
            }
        }
        return null;
    }

    async function doSystemRestart() {
        if (!beginVerOp("restart")) return;
        let reopen = false;
        try {
            const active = await liveActiveTasks();
            const d = VUP.data || {};
            if (d.interrupted_update && d.interrupted_update.backup_id) {
                reopen = true;
                toast("上次更新中途中断，请先恢复本地快照再重启", "warn");
                return;
            }
            const busy = active.length > 0;
            const ok = await confirmDlg(
                busy ? "有任务运行中 · 确认强制重启？" : "重启 hub115 服务",
                busy
                    ? `<span class="vp-dlg-warn"><b>现在重启将中断以下任务的当前进度！</b></span>${verTasksBoxHtml(active, `正在运行的后台任务（${active.length} 项）：`, "vp-dlg-busy")}<span class="hint">建议先取消，等任务完成后再从左上角版本徽章重启；备份 / 秒传任务支持断点续跑，浏览器直传文件需重新上传。</span>`
                    : `确定立即重启 hub115 服务以加载 <b>${esc(d.staged_tag || "新版本")}</b> 吗？<br><span class="hint">服务会短暂离线，确认新进程上线后自动刷新页面。</span>`,
                { ok: busy ? "仍要强制重启" : "立即重启", danger: busy }
            );
            if (!ok) return;
            reopen = true;
            const before = await readHealth().catch(() => null);
            const prevBootId = (before && before.boot_id) || VUP.bootId || "";
            const prevVer = (before && before.version) || d.current_version || "";
            try {
                const res = await postWithBusyConfirm("/api/system/restart", {}, busy, "重启");
                if (!res) return;
            } catch (e) {
                // 只有 fetch 自身的网络错误（没有任何 HTTP 响应）才视为服务已开始重启
                if (e.status || !(e instanceof TypeError)) {
                    toast("重启失败：" + e.message, "err");
                    return;
                }
            }
            VUP.restarting = true;
            openVerPopover();
            toast("正在重启服务，等待新进程上线…", "info");
            const h = await waitForNewProcess(prevBootId, prevVer);
            if (h) {
                const want = d.staged_version || "";
                if (want && h.version && h.version !== want) toast(`服务已重启，但运行版本为 v${h.version}，不是预期的 v${want}`, "warn");
                else toast(`服务已重启上线（v${h.version || want}），即将刷新页面…`, "ok");
                setTimeout(() => location.reload(), 800);
                await new Promise(() => {});  // 保持锁定直到页面刷新
            }
            VUP.restarting = false;
            toast("未能确认新进程已上线，请检查服务日志后手动刷新页面", "warn");
        } finally {
            VUP.restarting = false;
            stopVerPoll();
            endVerOp();
            if (reopen) openVerPopover();
        }
    }

    function bindVersionUpdater() {
        const btn = $("#brandVerBtn");
        const pop = $("#verPopover");
        if (!btn || !pop) return;
        btn.addEventListener("click", (ev) => {
            ev.stopPropagation();
            if (VUP.open) closeVerPopover();
            else openVerPopover();
        });
        pop.addEventListener("click", (ev) => {
            const b = ev.target.closest("button");
            if (!b || b.disabled) return;
            if (b.id === "vpRefreshBtn") fetchVersionStatus("force");
            else if (b.id === "vpRollbackToggle") { VUP.rollbackOpen = !VUP.rollbackOpen; renderVerPopover(); }
            else if (b.id === "vpUpdateBtn") { if (VUP.data && VUP.data.latest_tag) doSystemUpdate(VUP.data.latest_tag); }
            else if (b.id === "vpRepairBtn") { if (b.dataset.vptag) doSystemUpdate(b.dataset.vptag); }
            else if (b.id === "vpRecoverBtn") {
                const it = VUP.data && VUP.data.interrupted_update;
                if (it && it.backup_id) doSystemRollback(it.backup_tag, it.backup_id);
            }
            else if (b.id === "vpRestartBtn") doSystemRestart();
            else if (b.id === "vpCopyDockerBtn") copyText(DOCKER_UPGRADE_CMD).then((ok) => toast(ok ? "已复制 Docker 升级命令" : "复制失败，请手动选择命令复制", ok ? "ok" : "err"));
            else if (b.dataset.vprbTag) doSystemRollback(b.dataset.vprbTag, b.dataset.vprbBk || "");
        });
        document.addEventListener("pointerdown", (ev) => {
            if (!VUP.open || pop.contains(ev.target) || btn.contains(ev.target) || ev.target.closest("#confirmModal")) return;
            closeVerPopover();
        });
        document.addEventListener("keydown", (ev) => {
            if (ev.key === "Escape" && VUP.open) closeVerPopover();
        });
        window.addEventListener("resize", () => { if (VUP.open) positionVerPopover(); });
    }

    // 启动（无显式 hash 时自动恢复上次最后停留的侧栏页面）
    hydrate(document);
    bind();
    bindVersionUpdater();
    connectSSE();
    heartbeat();
    setTimeout(() => fetchVersionStatus("check"), 800);
    const initHash = location.hash.slice(1).trim();
    let initSaved = "";
    if (!initHash) {
        try { initSaved = String(localStorage.getItem(LAST_ROUTE_KEY) || "").trim(); } catch (_) {}
        if (initSaved && !PAGES[initSaved.split("/")[0]]) initSaved = "";
    }
    const initRoute = initHash || initSaved || "dashboard";
    if (!initHash && initSaved) {
        history.replaceState(null, "", "#" + initSaved);
    }
    go(initRoute, true);

    // 首屏渲染稳定 1.2s 后，后台低优先级静默预热最常用侧栏页签数据（跨洲高延迟机器点切侧栏也能 0ms 秒开）
    setTimeout(() => {
        if (document.hidden) return;
        if (S.page !== "tasks" && window.HubTasks && window.HubTasks.prewarm) window.HubTasks.prewarm().catch(() => {});
        if (S.page !== "backup" && window.HubBackup && window.HubBackup.prewarm) window.HubBackup.prewarm().catch(() => {});
        if (S.page !== "drive" && window.HubDrive && window.HubDrive.prewarm) window.HubDrive.prewarm().catch(() => {});
        if (S.page !== "settings" && !S.settings) loadSettings().then(() => { pageLoadedAt.settings = Date.now(); }).catch(() => {});
    }, 1200);
})();
