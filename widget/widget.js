(() => {
  if (window.__SIDECHAT_LOADED__) return;
  window.__SIDECHAT_LOADED__ = true;

  const scriptTag = document.currentScript;
  const apiBase = (
    scriptTag?.getAttribute("data-api-base") ||
    (scriptTag?.src ? new URL(scriptTag.src).origin : window.location.origin)
  ).replace(/\/$/, "");

  const attrTheme = scriptTag?.getAttribute("data-theme");
  const savedTheme = localStorage.getItem("sidechat_theme");
  const attrInstantData = scriptTag?.getAttribute("data-instant-data");
  const savedInstantData = localStorage.getItem("sidechat_data_only");

  const cfg = {
    side: scriptTag?.getAttribute("data-side") === "left" ? "left" : "right",
    theme: attrTheme === "dark" || (!attrTheme && savedTheme === "dark") ? "dark" : "light",
    title: scriptTag?.getAttribute("data-title") || "SideChat Studio",
    accent: scriptTag?.getAttribute("data-accent") || "#2563EB",
    open: scriptTag?.getAttribute("data-open") === "true",
    wide: false,
  };

  const getClientId = () => {
    let cid = localStorage.getItem("sidechat_client_id");
    if (!cid) {
      cid = (window.crypto?.randomUUID ? window.crypto.randomUUID() : `sc-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`);
      localStorage.setItem("sidechat_client_id", cid);
    }
    return cid;
  };

  const state = {
    view: "chat", // "chat" | "history" | "source" | "settings"
    clientId: getClientId(),
    adminKey: sessionStorage.getItem("sidechat_admin_key") || "",
    centralMode: false,
    isAdmin: true,
    allowPublicUploads: false,
    documents: [],
    activeDocIds: new Set(),
    sessions: [],
    sessionId: localStorage.getItem("sidechat_session_id") || null,
    messages: [],
    settings: null,
    presets: {},
    llm: null,
    lms: null,
    tablesFirst: false,
    dataOnly: savedInstantData !== null ? savedInstantData === "true" : attrInstantData === "true",
    streaming: false,
    abortCtrl: null,
    clearToken: false,
    editingSessionId: null,
    toastTimer: null,
    sourceView: { docId: null, page: 1, totalPages: 1, snippet: "" },
  };

  const hostEl = document.createElement("sidechat-widget");
  hostEl.style.cssText = "all: initial; position: fixed; z-index: 2147483000;";
  const shadow = hostEl.attachShadow({ mode: "open" });

  const esc = (s) =>
    String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");

  const splitStreamingThinking = (raw) => {
    const s = String(raw || "");
    const openIdx = s.indexOf("<think>");
    if (openIdx === -1) return { content: s, thinking: "" };
    const closeIdx = s.indexOf("</think>", openIdx + 7);
    if (closeIdx === -1) {
      return {
        content: s.slice(0, openIdx).trim(),
        thinking: s.slice(openIdx + 7).trim(),
      };
    }
    const thinking = s.slice(openIdx + 7, closeIdx).trim();
    const content = (s.slice(0, openIdx) + s.slice(closeIdx + 8)).trim();
    return { content, thinking };
  };

  const renderMarkdown = (raw, citations = []) => {
    const blocks = [];
    const text = String(raw || "").replace(/```[a-zA-Z0-9_-]*\n([\s\S]*?)```/g, (_m, c) => {
      const i = blocks.length;
      blocks.push(`<pre><code>${esc(c.trimEnd())}</code></pre>`);
      return `@@CB_${i}@@`;
    });

    const inline = (s) => {
      let out = esc(s)
        .replace(/`([^`]+)`/g, "<code>$1</code>")
        .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
        .replace(/\*([^*]+)\*/g, "<em>$1</em>");
      out = out.replace(/\[Source\s+(\d+)\]/gi, (full, nStr) => {
        const n = Number(nStr);
        const c = citations.find((x) => x.source_num === n);
        if (!c) return full;
        return `<button type="button" class="cite-chip" data-doc-id="${esc(c.doc_id)}" data-page="${c.page_number}" data-src="${n}" title="${esc(c.filename)} · ${esc(c.section_label)}">Source ${n}</button>`;
      });
      return out;
    };

    const lines = text.split(/\r?\n/);
    const out = [];
    let listTag = null;
    let tblRows = [];

    const closeList = () => {
      if (listTag) {
        out.push(`</${listTag}>`);
        listTag = null;
      }
    };
    const flushTbl = () => {
      if (!tblRows.length) return;
      const rows = tblRows.filter((r) => !/^\s*\|?[\s:-]+\|[\s|:-]*$/.test(r));
      if (rows.length) {
        const parse = (r) => r.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => inline(c.trim()));
        out.push('<div class="tbl-wrap"><table><thead><tr>' + parse(rows[0]).map((h) => `<th>${h}</th>`).join("") + "</tr></thead><tbody>");
        rows.slice(1).forEach((r) => out.push("<tr>" + parse(r).map((c) => `<td>${c}</td>`).join("") + "</tr>"));
        out.push("</tbody></table></div>");
      }
      tblRows = [];
    };

    for (const line of lines) {
      const t = line.trim();
      if (t.startsWith("|") && t.includes("|")) {
        closeList();
        tblRows.push(t);
        continue;
      }
      flushTbl();
      const cb = t.match(/^@@CB_(\d+)@@$/);
      if (cb) {
        closeList();
        out.push(blocks[Number(cb[1])] || "");
        continue;
      }
      if (!t) {
        closeList();
        continue;
      }
      const hm = t.match(/^(#{1,4})\s+(.*)$/);
      if (hm) {
        closeList();
        const lv = Math.min(hm[1].length + 1, 5);
        out.push(`<h${lv}>${inline(hm[2])}</h${lv}>`);
        continue;
      }
      const ul = t.match(/^[-*•]\s+(.*)$/);
      if (ul) {
        if (listTag !== "ul") {
          closeList();
          listTag = "ul";
          out.push("<ul>");
        }
        out.push(`<li>${inline(ul[1])}</li>`);
        continue;
      }
      const ol = t.match(/^\d+\.\s+(.*)$/);
      if (ol) {
        if (listTag !== "ol") {
          closeList();
          listTag = "ol";
          out.push("<ol>");
        }
        out.push(`<li>${inline(ol[1])}</li>`);
        continue;
      }
      closeList();
      out.push(`<p>${inline(t)}</p>`);
    }
    closeList();
    flushTbl();
    return out.join("");
  };

  const styles = `
    :host { all: initial; font-family: "Inter", "Segoe UI", system-ui, -apple-system, sans-serif; }
    * { box-sizing: border-box; }
    .hidden { display: none !important; }
    .row-flex { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }
    .sc-root {
      --sc-accent: ${esc(cfg.accent)};
      --sc-bg: #ffffff;
      --sc-surface: #f8fafc;
      --sc-surface-2: #f1f5f9;
      --sc-border: #e2e8f0;
      --sc-text: #0f172a;
      --sc-muted: #64748b;
      --sc-user-bg: var(--sc-accent);
      --sc-user-fg: #ffffff;
      --sc-bot-bg: #f1f5f9;
      --sc-shadow: -8px 0 36px rgba(15, 23, 42, 0.14);
      color: var(--sc-text);
      font-size: 13.5px;
      line-height: 1.48;
    }
    .sc-root.dark {
      --sc-bg: #0f172a;
      --sc-surface: #1e293b;
      --sc-surface-2: #273449;
      --sc-border: #334155;
      --sc-text: #f1f5f9;
      --sc-muted: #94a3b8;
      --sc-bot-bg: #1e293b;
      --sc-shadow: -8px 0 40px rgba(0, 0, 0, 0.5);
    }
    .sc-root.left { --sc-shadow: 8px 0 36px rgba(15, 23, 42, 0.14); }
    .sc-root.left.dark { --sc-shadow: 8px 0 40px rgba(0, 0, 0, 0.5); }

    .launcher {
      position: fixed;
      bottom: 22px;
      right: 22px;
      display: flex;
      align-items: center;
      gap: 9px;
      padding: 11px 16px;
      border-radius: 999px;
      border: 1px solid rgba(255,255,255,0.22);
      background: var(--sc-accent);
      color: #ffffff;
      font: inherit;
      font-weight: 600;
      font-size: 13.5px;
      cursor: pointer;
      box-shadow: 0 10px 26px rgba(37, 99, 235, 0.34);
      transition: transform 0.16s ease, box-shadow 0.16s ease;
    }
    .sc-root.left .launcher { right: auto; left: 22px; }
    .launcher:hover { transform: translateY(-2px); box-shadow: 0 14px 30px rgba(37, 99, 235, 0.42); }
    .launcher-dot { width: 8px; height: 8px; border-radius: 50%; background: #4ade80; box-shadow: 0 0 0 3px rgba(74, 222, 128, 0.28); }
    .launcher-dot.off { background: #fbbf24; box-shadow: 0 0 0 3px rgba(251, 191, 36, 0.25); }

    .drawer {
      position: fixed;
      top: 0;
      right: 0;
      bottom: 0;
      width: 420px;
      max-width: 100vw;
      background: var(--sc-bg);
      color: var(--sc-text);
      border-left: 1px solid var(--sc-border);
      box-shadow: var(--sc-shadow);
      display: flex;
      flex-direction: column;
      transform: translateX(0);
      transition: transform 0.22s cubic-bezier(0.22, 1, 0.36, 1), width 0.2s ease;
    }
    .sc-root.left .drawer { right: auto; left: 0; border-left: none; border-right: 1px solid var(--sc-border); }
    .drawer.wide { width: 560px; }
    .drawer.closed { transform: translateX(104%); pointer-events: none; }
    .sc-root.left .drawer.closed { transform: translateX(-104%); }
    .drawer.drop-active::after {
      content: "Drop PDF, DOCX, CSV, or Markdown to chat";
      position: absolute;
      inset: 10px;
      border-radius: 12px;
      border: 2px dashed var(--sc-accent);
      background: rgba(37, 99, 235, 0.12);
      color: var(--sc-text);
      font-weight: 700;
      display: grid;
      place-items: center;
      z-index: 25;
      pointer-events: none;
    }

    .hdr {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      padding: 10px 12px;
      background: var(--sc-surface);
      border-bottom: 1px solid var(--sc-border);
    }
    .brand { display: flex; align-items: center; gap: 8px; min-width: 0; }
    .brand-mark {
      width: 26px; height: 26px; border-radius: 7px;
      background: var(--sc-accent); color: #fff; font-weight: 700; font-size: 13px;
      display: grid; place-items: center; flex-shrink: 0;
    }
    .brand-title { font-weight: 700; font-size: 13.5px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .hdr-actions { display: flex; align-items: center; gap: 4px; flex-shrink: 0; }
    .icon-btn, .pill-btn {
      border: 1px solid var(--sc-border);
      background: var(--sc-bg);
      color: var(--sc-text);
      border-radius: 8px;
      font: inherit;
      font-size: 11px;
      font-weight: 600;
      padding: 4px 6px;
      cursor: pointer;
      transition: background 0.12s, border-color 0.12s;
    }
    .icon-btn:hover, .pill-btn:hover { background: var(--sc-surface-2); }
    .icon-btn.active, .pill-btn.active { border-color: var(--sc-accent); color: var(--sc-accent); background: rgba(37,99,235,0.08); }
    .btn-primary { background: var(--sc-accent); color: #fff; border-color: transparent; }
    .btn-primary:hover { filter: brightness(1.06); background: var(--sc-accent); }
    .btn-danger { color: #ef4444; }

    .status-row {
      display: flex; align-items: center; justify-content: space-between; gap: 8px;
      padding: 6px 12px; border-bottom: 1px solid var(--sc-border);
      background: var(--sc-bg); font-size: 11.5px;
    }
    .status-pill {
      display: inline-flex; align-items: center; gap: 6px; padding: 3px 9px;
      border-radius: 999px; border: 1px solid var(--sc-border); background: var(--sc-surface);
      cursor: pointer; font: inherit; font-size: 11.5px; font-weight: 600; color: var(--sc-text);
      max-width: 245px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }
    .dot { width: 7px; height: 7px; border-radius: 50%; background: #f59e0b; flex-shrink: 0; }
    .dot.on { background: #16a34a; }

    .docs-strip {
      display: flex; align-items: center; gap: 6px; padding: 7px 12px;
      overflow-x: auto; border-bottom: 1px solid var(--sc-border); background: var(--sc-surface);
      scrollbar-width: thin;
    }
    .doc-chip {
      display: inline-flex; align-items: center; gap: 5px; padding: 3px 8px;
      border-radius: 999px; border: 1px solid var(--sc-border); background: var(--sc-bg);
      font-size: 11.5px; white-space: nowrap; cursor: pointer; color: var(--sc-muted);
    }
    .doc-chip.active {
      border-color: var(--sc-accent); color: var(--sc-text); background: rgba(37, 99, 235, 0.08); font-weight: 600;
    }
    .doc-del { border: none; background: transparent; color: var(--sc-muted); cursor: pointer; font-size: 13px; padding: 0 2px; line-height: 1; }
    .doc-del:hover { color: #ef4444; }

    .toast {
      margin: 6px 12px 0;
      padding: 7px 10px;
      border-radius: 8px;
      background: var(--sc-surface-2);
      border: 1px solid var(--sc-border);
      font-size: 12px;
      color: var(--sc-text);
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
    }
    .toast.err { border-color: rgba(239, 68, 68, 0.45); background: rgba(239, 68, 68, 0.1); color: #ef4444; }

    .body { flex: 1; overflow-y: auto; padding: 14px 12px; display: flex; flex-direction: column; gap: 12px; }
    .welcome { text-align: center; padding: 20px 10px; }
    .welcome h3 { margin: 0 0 6px; font-size: 16px; }
    .welcome p { margin: 0 0 14px; color: var(--sc-muted); font-size: 12.5px; }
    .starter-list { display: flex; flex-direction: column; gap: 7px; }
    .starter-btn {
      text-align: left; padding: 9px 11px; border-radius: 10px;
      border: 1px solid var(--sc-border); background: var(--sc-surface); color: var(--sc-text);
      font: inherit; font-size: 12.5px; cursor: pointer;
    }
    .starter-btn:hover { border-color: var(--sc-accent); background: var(--sc-surface-2); }

    .msg-user {
      align-self: flex-end; max-width: 86%; padding: 9px 13px;
      border-radius: 14px 14px 4px 14px; background: var(--sc-user-bg); color: var(--sc-user-fg);
      white-space: pre-wrap; overflow-wrap: anywhere; word-break: break-word; font-size: 13.5px;
    }
    .msg-bot-wrap { display: flex; flex-direction: column; gap: 6px; width: 100%; max-width: 96%; min-width: 0; align-self: flex-start; }
    .msg-bot {
      padding: 10px 12px; border-radius: 14px 14px 14px 4px;
      background: var(--sc-bot-bg); color: var(--sc-text);
      border: 1px solid var(--sc-border); min-width: 0; max-width: 100%; overflow-wrap: anywhere; word-break: break-word;
    }
    .msg-bot p { margin: 0 0 7px; }
    .msg-bot p:last-child { margin-bottom: 0; }
    .msg-bot ul, .msg-bot ol { margin: 4px 0 8px 18px; padding: 0; }
    .msg-bot li { margin-bottom: 3px; }
    .msg-bot h2, .msg-bot h3, .msg-bot h4, .msg-bot h5 { margin: 8px 0 4px; font-size: 13.5px; }
    .msg-bot pre { background: #0b1120; color: #e2e8f0; padding: 9px; border-radius: 8px; overflow-x: auto; max-width: 100%; font-size: 12px; }
    .msg-bot code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; background: rgba(148,163,184,0.2); padding: 1px 4px; border-radius: 4px; }
    .msg-bot pre code { background: transparent; padding: 0; }
    .tbl-wrap { overflow-x: auto; max-width: 100%; min-width: 0; margin: 6px 0; }
    .msg-bot table { width: 100%; border-collapse: collapse; font-size: 12px; }
    .msg-bot th, .msg-bot td { border: 1px solid var(--sc-border); padding: 4px 7px; text-align: left; }
    .msg-bot th { background: var(--sc-surface-2); font-weight: 600; }

    .think-box {
      margin-bottom: 8px;
      border: 1px solid var(--sc-border);
      background: var(--sc-bg);
      border-radius: 8px;
      padding: 5px 8px;
      font-size: 11.5px;
      color: var(--sc-muted);
    }
    .think-box summary { cursor: pointer; font-weight: 600; color: var(--sc-text); user-select: none; }
    .think-body { margin-top: 6px; white-space: pre-wrap; max-height: 180px; overflow-y: auto; line-height: 1.4; }

    .cite-chip {
      border: 1px solid var(--sc-accent); background: rgba(37, 99, 235, 0.12); color: var(--sc-accent);
      border-radius: 6px; padding: 0 5px; font: inherit; font-size: 11px; font-weight: 600; cursor: pointer; margin: 0 1px;
    }
    .src-row { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 8px; padding-top: 7px; border-top: 1px solid var(--sc-border); }
    .src-pill {
      border: 1px solid var(--sc-border); background: var(--sc-bg); color: var(--sc-text);
      border-radius: 999px; padding: 2px 8px; font: inherit; font-size: 11px; cursor: pointer;
    }
    .src-pill:hover { border-color: var(--sc-accent); color: var(--sc-accent); }
    .msg-actions { display: flex; align-items: center; gap: 6px; padding-left: 2px; }
    .msg-act-btn {
      border: 1px solid var(--sc-border); background: transparent; color: var(--sc-muted);
      border-radius: 6px; padding: 2px 7px; font: inherit; font-size: 11px; cursor: pointer;
    }
    .msg-act-btn:hover { color: var(--sc-text); border-color: var(--sc-accent); }

    .src-view { display: flex; flex-direction: column; gap: 10px; }
    .src-nav { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
    .src-img { width: 100%; border-radius: 8px; border: 1px solid var(--sc-border); background: #fff; }
    .src-snippet { font-size: 12px; padding: 8px 10px; border-left: 3px solid var(--sc-accent); background: var(--sc-surface-2); border-radius: 6px; white-space: pre-wrap; }
    .src-text { font-size: 12px; color: var(--sc-muted); white-space: pre-wrap; max-height: 220px; overflow-y: auto; border: 1px solid var(--sc-border); padding: 8px; border-radius: 8px; }

    .history-list { display: flex; flex-direction: column; gap: 8px; }
    .hist-item {
      border: 1px solid var(--sc-border); background: var(--sc-surface); border-radius: 10px;
      padding: 9px 10px; display: flex; flex-direction: column; gap: 6px;
    }
    .hist-item.active { border-color: var(--sc-accent); background: rgba(37, 99, 235, 0.08); }
    .hist-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
    .hist-title { font-weight: 600; font-size: 13px; cursor: pointer; flex: 1; text-align: left; border: none; background: transparent; color: var(--sc-text); padding: 0; font-family: inherit; }
    .hist-title:hover { color: var(--sc-accent); }
    .hist-meta { font-size: 11px; color: var(--sc-muted); display: flex; justify-content: space-between; align-items: center; }

    .set-panel { display: flex; flex-direction: column; gap: 10px; }
    .mode-tabs { display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; }
    .mode-tab {
      padding: 7px 4px; border-radius: 8px; border: 1px solid var(--sc-border);
      background: var(--sc-surface); color: var(--sc-text); font: inherit; font-size: 11.5px; font-weight: 600; cursor: pointer;
    }
    .mode-tab.active { background: var(--sc-accent); color: #fff; border-color: transparent; }
    .field { display: flex; flex-direction: column; gap: 4px; }
    .field label { font-size: 11.5px; font-weight: 600; color: var(--sc-muted); }
    .field-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
    .input {
      width: 100%; padding: 7px 9px; border-radius: 8px; border: 1px solid var(--sc-border);
      background: var(--sc-bg); color: var(--sc-text); font: inherit; font-size: 12.5px;
    }
    .hint { font-size: 11.5px; color: var(--sc-muted); line-height: 1.4; }

    .quick-bar {
      display: flex; align-items: center; gap: 5px; padding: 6px 12px 0;
      border-top: 1px solid var(--sc-border); background: var(--sc-surface);
      overflow-x: auto; scrollbar-width: none;
    }
    .quick-chip {
      border: 1px solid var(--sc-border); background: var(--sc-bg); color: var(--sc-muted);
      border-radius: 999px; padding: 3px 9px; font: inherit; font-size: 11px; font-weight: 600;
      white-space: nowrap; cursor: pointer;
    }
    .quick-chip:hover { color: var(--sc-text); border-color: var(--sc-accent); }
    .quick-chip.on { background: rgba(37, 99, 235, 0.12); color: var(--sc-accent); border-color: var(--sc-accent); }

    .composer {
      display: flex; gap: 7px; align-items: flex-end; padding: 8px 12px 10px;
      background: var(--sc-surface);
    }
    .composer textarea {
      flex: 1; resize: none; min-height: 38px; max-height: 120px; padding: 8px 10px;
      border-radius: 10px; border: 1px solid var(--sc-border); background: var(--sc-bg);
      color: var(--sc-text); font: inherit; font-size: 13px; line-height: 1.4;
    }
    .composer textarea:focus { outline: 2px solid rgba(37, 99, 235, 0.28); border-color: var(--sc-accent); }
  `;

  shadow.innerHTML = `
    <style>${styles}</style>
    <div id="root" class="sc-root ${cfg.side === "left" ? "left" : ""} ${cfg.theme === "dark" ? "dark" : ""}">
      <button id="launcher" class="launcher ${cfg.open ? "hidden" : ""}" type="button" aria-label="Open SideChat">
        <span id="launcherDot" class="launcher-dot"></span>
        <span>${esc(cfg.title)}</span>
      </button>

      <section id="drawer" class="drawer ${cfg.open ? "" : "closed"}" aria-label="${esc(cfg.title)}">
        <header class="hdr">
          <div class="brand">
            <span class="brand-mark">S</span>
            <span class="brand-title">${esc(cfg.title)}</span>
          </div>
          <div class="hdr-actions">
            <button id="btnHistory" class="icon-btn" type="button" title="Chat History">History</button>
            <button id="btnNew" class="icon-btn" type="button" title="New Chat">New</button>
            <button id="btnExportChat" class="icon-btn" type="button" title="Export Chat as Markdown">Export</button>
            <button id="btnTheme" class="icon-btn" type="button" title="Toggle Dark/Light Theme">${cfg.theme === "dark" ? "☀" : "☾"}</button>
            <button id="btnWide" class="icon-btn" type="button" title="Toggle Width">Wide</button>
            <button id="btnSide" class="icon-btn" type="button" title="Dock Left/Right">⇄</button>
            <button id="btnClose" class="icon-btn" type="button" title="Minimize">×</button>
          </div>
        </header>

        <div class="status-row">
          <button id="btnStatus" class="status-pill" type="button" title="Configure AI Model / LM Studio">
            <span id="statusDot" class="dot"></span>
            <span id="statusText">Connecting...</span>
          </button>
          <button id="btnUploadTop" class="pill-btn" type="button">+ Add Doc</button>
        </div>

        <div id="docsStrip" class="docs-strip"></div>
        <div id="toast" class="toast hidden"></div>

        <div id="chatView" class="body"></div>

        <div id="historyView" class="body hidden">
          <div class="src-nav">
            <strong>Chat History</strong>
            <div class="row-flex">
              <button id="btnHistNew" class="pill-btn btn-primary" type="button">+ New Chat</button>
              <button id="btnBackHist" class="pill-btn" type="button">Back</button>
            </div>
          </div>
          <div id="historyList" class="history-list"></div>
        </div>

        <div id="sourceView" class="body hidden src-view">
          <div class="src-nav">
            <button id="btnBackChat" class="pill-btn" type="button">← Back</button>
            <span id="srcPageLbl" style="font-weight:600;font-size:12px;">Page 1</span>
            <div class="row-flex">
              <button id="btnSrcPrev" class="icon-btn" type="button">Prev</button>
              <button id="btnSrcNext" class="icon-btn" type="button">Next</button>
            </div>
          </div>
          <div id="srcSnippet" class="src-snippet hidden"></div>
          <img id="srcImg" class="src-img hidden" alt="Document Page Preview" />
          <div id="srcText" class="src-text"></div>
        </div>

        <div id="settingsView" class="body hidden set-panel">
          <div class="src-nav">
            <strong>AI Connection &amp; Retrieval</strong>
            <div class="row-flex">
              <button id="btnLockAdmin" class="pill-btn hidden" type="button">Lock</button>
              <button id="btnCloseSet" class="pill-btn" type="button">Done</button>
            </div>
          </div>

          <div id="adminLockBox" class="hint hidden" style="display:flex;flex-direction:column;gap:8px;padding:10px;border:1px solid var(--sc-border);border-radius:10px;background:var(--sc-surface);">
            <strong>Central Server Mode</strong>
            <span>Global AI keys and knowledge-base settings are protected. Instant Data chat &amp; history remain open to all visitors.</span>
            <div class="row-flex" style="flex-wrap:nowrap;">
              <input id="inpAdminKey" class="input" type="password" placeholder="Enter SIDECHAT_ADMIN_KEY" />
              <button id="btnUnlockAdmin" class="pill-btn btn-primary" type="button">Unlock</button>
            </div>
            <div id="adminMsg" class="hint"></div>
          </div>

          <div id="settingsBodyWrap" class="set-panel">
            <div class="mode-tabs">
              <button class="mode-tab" data-mode="online" type="button">Online API</button>
              <button class="mode-tab" data-mode="local" type="button">Local (LM Studio)</button>
              <button class="mode-tab" data-mode="offline" type="button">Instant Data</button>
            </div>

          <div id="setFormArea">
            <div class="field">
              <label for="selPreset">Provider</label>
              <select id="selPreset" class="input"></select>
            </div>
            <div id="presetHint" class="hint"></div>
            <div class="field">
              <label for="inpUrl">API Base URL</label>
              <input id="inpUrl" class="input" type="text" />
            </div>
            <div class="field">
              <label for="inpKey">API Key / Token <span id="keyHint"></span></label>
              <div class="row-flex" style="flex-wrap:nowrap;">
                <input id="inpKey" class="input" type="password" placeholder="Paste API key or LM Studio token" />
                <button id="btnClearKey" class="pill-btn" type="button">Clear</button>
              </div>
            </div>
            <div id="lmsTools" class="row-flex hidden" style="margin:6px 0;">
              <button id="btnStartLms" class="pill-btn" type="button">Start LM Studio</button>
              <button id="btnLoadLms" class="pill-btn" type="button">Load Model</button>
            </div>
            <div class="field">
              <label for="inpModel">Model</label>
              <input id="inpModel" class="input" list="scModelList" type="text" placeholder="e.g. openrouter/free" />
              <datalist id="scModelList"></datalist>
            </div>
            <div class="field-grid">
              <div class="field">
                <label for="inpTopK">Context Chunks (top_k)</label>
                <input id="inpTopK" class="input" type="number" min="2" max="15" step="1" value="5" />
              </div>
              <div class="field">
                <label for="inpTemp">Temperature</label>
                <input id="inpTemp" class="input" type="number" min="0" max="1.0" step="0.1" value="0.2" />
              </div>
            </div>
            <div id="testMsg" class="hint"></div>
            <div class="row-flex" style="margin-top:4px;">
              <button id="btnTestConn" class="pill-btn" type="button">Test &amp; Load Models</button>
              <button id="btnSaveSet" class="pill-btn btn-primary" type="button">Save &amp; Apply</button>
            </div>
          </div>
          <div id="offlineNote" class="hint hidden">
            Instant Data answers directly from your uploaded PDFs, tables, DOCX, and CSVs with zero external API latency.
          </div>
          </div>
        </div>

        <div id="quickBar" class="quick-bar">
          <button id="btnDataOnly" class="quick-chip ${state.dataOnly ? "on" : ""}" type="button" title="Answer instantly from document data &amp; tables (skips slow AI API)">Instant Data</button>
          <button id="btnTablesFirst" class="quick-chip" type="button" title="Prioritize extracted tables during retrieval">Tables 1st</button>
          <button class="quick-chip" data-quick="Give me a complete overview across the whole book, every chapter/section, rows, columns, and key numbers combined." type="button" title="Synthesize across start, middle, end, chapters &amp; tables">Full Book</button>
          <button class="quick-chip" data-quick="Summarize the key points of these documents with citations." type="button">Summarize</button>
          <button class="quick-chip" data-quick="List the top 5 takeaways and action items with page references." type="button">Takeaways</button>
          <button class="quick-chip" data-quick="Extract and explain the most important numbers and tables." type="button">Tables</button>
          <button class="quick-chip" data-quick="What risks, caveats, or open issues are mentioned?" type="button">Risks</button>
        </div>

        <footer id="composer" class="composer">
          <textarea id="inpPrompt" rows="1" placeholder="Ask about your PDFs or docs..."></textarea>
          <button id="btnStop" class="pill-btn hidden" type="button">Stop</button>
          <button id="btnSend" class="pill-btn btn-primary" type="button">Send</button>
        </footer>
      </section>
      <input id="filePicker" type="file" multiple accept=".pdf,.docx,.csv,.txt,.md,.markdown" class="hidden" />
    </div>
  `;

  document.addEventListener("DOMContentLoaded", () => {
    if (!hostEl.isConnected && document.body) document.body.appendChild(hostEl);
  });
  if (document.body) document.body.appendChild(hostEl);

  const $ = (id) => shadow.getElementById(id);

  const showToast = (msg, isErr = false) => {
    const el = $("toast");
    clearTimeout(state.toastTimer);
    el.innerHTML = `<span>${esc(msg)}</span><button id="btnToastClose" class="doc-del" type="button">×</button>`;
    el.className = `toast ${isErr ? "err" : ""}`;
    $("btnToastClose")?.addEventListener("click", () => el.classList.add("hidden"));
    state.toastTimer = setTimeout(() => el.classList.add("hidden"), 3800);
  };

  const clientHeaders = (extra = {}) => ({
    "X-SideChat-Client": state.clientId,
    ...(state.adminKey ? { "X-Admin-Key": state.adminKey } : {}),
    ...extra,
  });

  const api = async (path, opts = {}) => {
    const res = await fetch(`${apiBase}${path}`, {
      ...opts,
      headers: clientHeaders(opts.headers || {}),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `Error ${res.status}`);
    return data;
  };

  const emit = (name, detail = {}, cancelable = false) => {
    const ev = new CustomEvent(name, { detail, cancelable });
    return window.dispatchEvent(ev);
  };

  const applyTheme = (theme, broadcast = true) => {
    const next = theme === "dark" ? "dark" : "light";
    const changed = cfg.theme !== next;
    cfg.theme = next;
    $("root").classList.toggle("dark", next === "dark");
    $("btnTheme").textContent = next === "dark" ? "☀" : "☾";
    localStorage.setItem("sidechat_theme", next);
    if (broadcast && changed) emit("sidechat:theme-changed", { theme: next });
  };

  const setOpen = (isOpen) => {
    cfg.open = isOpen;
    $("drawer").classList.toggle("closed", !isOpen);
    $("launcher").classList.toggle("hidden", isOpen);
    if (isOpen) $("inpPrompt").focus();
    emit("sidechat:drawer-toggled", { open: cfg.open, side: cfg.side, wide: cfg.wide });
  };

  const showView = (view) => {
    state.view = view;
    $("chatView").classList.toggle("hidden", view !== "chat");
    $("historyView").classList.toggle("hidden", view !== "history");
    $("sourceView").classList.toggle("hidden", view !== "source");
    $("settingsView").classList.toggle("hidden", view !== "settings");
    $("quickBar").classList.toggle("hidden", view !== "chat");
    $("composer").classList.toggle("hidden", view !== "chat");
    $("btnHistory").classList.toggle("active", view === "history");
  };

  const renderStatus = () => {
    if (!state.settings || !state.llm) return;
    const mode = state.settings.active_mode;
    const model = state.settings.chat_model || state.llm.models?.[0] || "";
    const online = mode !== "offline" && state.llm.online && Boolean(model);
    $("statusDot").className = `dot ${online || mode === "offline" ? "on" : ""}`;
    $("launcherDot").className = `launcher-dot ${online || mode === "offline" ? "" : "off"}`;

    if (mode === "offline") $("statusText").textContent = "Instant Data Mode";
    else if (online) $("statusText").textContent = `${state.settings.provider_preset} · ${model}`;
    else if (state.centralMode && !state.isAdmin) $("statusText").textContent = "Data Chat Ready";
    else $("statusText").textContent = mode === "online" ? "Add API Key" : "LM Studio Setup";
  };

  const canDeleteDoc = (d) => !state.centralMode || state.isAdmin || d.owner_id !== "public";

  const renderDocs = () => {
    $("btnUploadTop").classList.toggle("hidden", state.centralMode && !state.isAdmin && !state.allowPublicUploads);
    const strip = $("docsStrip");
    if (!state.documents.length) {
      strip.innerHTML = `<span style="font-size:11.5px;color:var(--sc-muted);">No docs attached — ${state.centralMode && !state.isAdmin ? "admin knowledge base empty" : "drop or upload a PDF"}</span>`;
      return;
    }
    strip.innerHTML = state.documents
      .map((d) => {
        const active = state.activeDocIds.has(d.doc_id);
        const tBadge = d.table_count ? ` · ${d.table_count}t` : "";
        const delBtn = canDeleteDoc(d)
          ? `<button class="doc-del" type="button" data-doc-del="${esc(d.doc_id)}" aria-label="Remove">×</button>`
          : "";
        return `
          <span class="doc-chip ${active ? "active" : ""}" data-doc-toggle="${esc(d.doc_id)}" title="Click to toggle in chat">
            <span>${esc(d.filename)} (${d.total_pages}p${tBadge})</span>
            ${delBtn}
          </span>
        `;
      })
      .join("");
  };

  const renderBotInner = (m) => {
    const cites = m.citations || [];
    let displayContent = m.content || "";
    let thinking = m.thinking || "";
    if (!thinking && displayContent.includes("<think>")) {
      const split = splitStreamingThinking(displayContent);
      displayContent = split.content;
      thinking = split.thinking;
    }
    const thinkHtml = thinking
      ? `<details class="think-box"><summary>Reasoning</summary><div class="think-body">${esc(thinking)}</div></details>`
      : "";
    const srcRow = cites.length
      ? `<div class="src-row">${cites
          .map(
            (c) =>
              `<button class="src-pill" type="button" data-doc-id="${esc(c.doc_id)}" data-page="${c.page_number}" data-src="${c.source_num}">[${c.source_num}] ${esc(c.filename)} · ${esc(c.section_label)}</button>`
          )
          .join("")}</div>`
      : "";
    return `${thinkHtml}${renderMarkdown(displayContent, cites)}${srcRow}`;
  };

  let streamRaf = null;
  const scheduleBotStreamPaint = (bot) => {
    if (streamRaf) return;
    streamRaf = window.requestAnimationFrame(() => {
      streamRaf = null;
      const el = $("activeBotMsg");
      if (!el) {
        renderChat();
        return;
      }
      el.innerHTML = renderBotInner(bot);
      const box = $("chatView");
      box.scrollTop = box.scrollHeight;
    });
  };

  const renderChat = () => {
    const box = $("chatView");
    if (!state.messages.length) {
      const activeDocs = state.documents.filter((d) => state.activeDocIds.has(d.doc_id));
      const starters = activeDocs.flatMap((d) => d.starter_questions || []).slice(0, 3);
      box.innerHTML = `
        <div class="welcome">
          <h3>Chat with your Docs</h3>
          <p>Drop any PDF, DOCX, CSV, or Markdown file here. Click citations to jump to the exact page.</p>
          ${
            activeDocs.length
              ? `<div class="starter-list">${starters
                  .map((q) => `<button class="starter-btn" type="button" data-starter="${esc(q)}">${esc(q)}</button>`)
                  .join("")}</div>`
              : `<button id="btnWelUpload" class="pill-btn btn-primary" type="button">Upload PDF or Document</button>`
          }
        </div>
      `;
      $("btnWelUpload")?.addEventListener("click", () => $("filePicker").click());
      return;
    }

    box.innerHTML = state.messages
      .map((m, idx) => {
        if (m.role === "user") return `<div class="msg-user">${esc(m.content)}</div>`;
        const isStreamingLast = state.streaming && idx === state.messages.length - 1;
        const actions = !isStreamingLast
          ? `<div class="msg-actions">
              <button class="msg-act-btn" type="button" data-copy-idx="${idx}">Copy</button>
              <button class="msg-act-btn" type="button" data-retry-idx="${idx}">Retry</button>
            </div>`
          : "";
        return `<div class="msg-bot-wrap"><div ${isStreamingLast ? 'id="activeBotMsg"' : ""} class="msg-bot">${renderBotInner(m)}</div>${actions}</div>`;
      })
      .join("");
    box.scrollTop = box.scrollHeight;
  };

  const renderHistory = () => {
    const list = $("historyList");
    if (!state.sessions.length) {
      list.innerHTML = `<div class="hint">No saved chat threads yet. Ask a question to start your first thread.</div>`;
      return;
    }
    list.innerHTML = state.sessions
      .map((s) => {
        const isActive = s.id === state.sessionId;
        const isEditing = state.editingSessionId === s.id;
        return `
          <div class="hist-item ${isActive ? "active" : ""}">
            <div class="hist-top">
              ${
                isEditing
                  ? `<input class="input" id="inpRenameSess" data-rename-input="${esc(s.id)}" value="${esc(s.title)}" />
                     <button class="pill-btn btn-primary" type="button" data-save-rename="${esc(s.id)}">Save</button>`
                  : `<button class="hist-title" type="button" data-open-sess="${esc(s.id)}">${esc(s.title)}</button>
                     <div class="row-flex">
                       <button class="icon-btn" type="button" data-edit-sess="${esc(s.id)}">Rename</button>
                       <button class="icon-btn btn-danger" type="button" data-del-sess="${esc(s.id)}">Del</button>
                     </div>`
              }
            </div>
            <div class="hist-meta">
              <span>${s.message_count || 0} msg(s) · ${(s.doc_ids || []).length} doc(s)</span>
              <span>${esc((s.updated_at || "").slice(0, 16).replace("T", " "))}</span>
            </div>
          </div>
        `;
      })
      .join("");
    if (state.editingSessionId) $("inpRenameSess")?.focus();
  };

  const refreshSessions = async () => {
    try {
      const data = await api("/api/sessions");
      state.sessions = data.sessions || [];
      if (state.view === "history") renderHistory();
    } catch (_) {}
  };

  const loadHealth = async () => {
    const data = await api("/api/health");
    state.centralMode = Boolean(data.central_mode);
    state.isAdmin = data.is_admin !== false;
    state.allowPublicUploads = Boolean(data.allow_public_uploads);
    state.settings = data.settings;
    state.presets = data.presets;
    state.llm = data.llm;
    state.lms = data.lms;
    state.sessions = data.sessions || [];
    const prev = new Set(state.documents.map((d) => d.doc_id));
    state.documents = data.documents || [];
    if (!prev.size && !state.activeDocIds.size) {
      state.documents.forEach((d) => state.activeDocIds.add(d.doc_id));
    }
    if (state.sessionId) {
      try {
        const sData = await api(`/api/sessions/${state.sessionId}`);
        state.messages = sData.messages || [];
      } catch (_) {
        state.sessionId = null;
        localStorage.removeItem("sidechat_session_id");
        state.messages = [];
      }
    }
    renderStatus();
    renderDocs();
    renderChat();
    emit("sidechat:admin-changed", {
      centralMode: state.centralMode,
      isAdmin: state.isAdmin,
      allowPublicUploads: state.allowPublicUploads,
    });
    emit("sidechat:documents-changed", { documents: state.documents });
    emit("sidechat:drawer-toggled", { open: cfg.open, side: cfg.side, wide: cfg.wide });
    emit("sidechat:theme-changed", { theme: cfg.theme });
  };

  const uploadFiles = async (files) => {
    for (const file of Array.from(files || [])) {
      showToast(`Uploading & indexing ${file.name}...`);
      const form = new FormData();
      form.append("file", file);
      try {
        const res = await api("/api/documents/upload", { method: "POST", body: form });
        const d = res.document;
        if (!state.documents.some((x) => x.doc_id === d.doc_id)) state.documents.unshift(d);
        state.activeDocIds.add(d.doc_id);
        renderDocs();
        renderChat();
        showToast(`Added ${d.filename} (${d.total_pages} pages)`);
        emit("sidechat:documents-changed", { documents: state.documents, latest: d });
      } catch (err) {
        showToast(err.message || "Upload failed", true);
      }
    }
  };

  const openSource = async (docId, page, snippet = "") => {
    const shouldOpenInternal = emit(
      "sidechat:open-source",
      { docId, page: Number(page) || 1, snippet },
      true
    );
    if (!shouldOpenInternal) return;
    state.sourceView = { docId, page: Number(page) || 1, totalPages: 1, snippet };
    showView("source");
    await refreshSourcePage();
  };

  const refreshSourcePage = async () => {
    const { docId, page, snippet } = state.sourceView;
    const data = await api(`/api/documents/${docId}/pages/${page}`);
    state.sourceView.totalPages = data.total_pages || 1;
    $("srcPageLbl").textContent = `${data.section_label} (${data.page_number} / ${data.total_pages})`;
    $("btnSrcPrev").disabled = data.page_number <= 1;
    $("btnSrcNext").disabled = data.page_number >= data.total_pages;
    $("srcSnippet").classList.toggle("hidden", !snippet);
    $("srcSnippet").textContent = snippet ? `Cited excerpt:\n${snippet}` : "";
    if (data.has_image && data.image_path) {
      $("srcImg").src = `${apiBase}${data.image_path}`;
      $("srcImg").classList.remove("hidden");
    } else {
      $("srcImg").classList.add("hidden");
    }
    $("srcText").textContent = data.text || "(No text extracted)";
  };

  const sendMessage = async (override = null) => {
    if (state.streaming) return;
    const text = (override ?? $("inpPrompt").value).trim();
    if (!text) return;
    if (!override) $("inpPrompt").value = "";

    state.streaming = true;
    state.abortCtrl = new AbortController();
    $("btnSend").classList.add("hidden");
    $("btnStop").classList.remove("hidden");

    state.messages.push({ role: "user", content: text });
    const bot = { role: "assistant", content: "", thinking: "", citations: [] };
    state.messages.push(bot);
    renderChat();

    try {
      const res = await fetch(`${apiBase}/api/chat`, {
        method: "POST",
        headers: clientHeaders({ "Content-Type": "application/json" }),
        signal: state.abortCtrl.signal,
        body: JSON.stringify({
          message: text,
          session_id: state.sessionId,
          doc_ids: Array.from(state.activeDocIds),
          tables_first: state.tablesFirst,
          data_only: state.dataOnly,
        }),
      });
      if (!res.ok) throw new Error(`Chat failed (${res.status})`);

      const reader = res.body.getReader();
      const dec = new TextDecoder();
      let buf = "";
      const handle = (chunk) => {
        let ev = "message";
        let dataStr = "";
        for (const ln of chunk.split("\n")) {
          if (ln.startsWith("event:")) ev = ln.slice(6).trim();
          else if (ln.startsWith("data:")) dataStr += ln.slice(5).trim();
        }
        if (!dataStr) return;
        const p = JSON.parse(dataStr);
        if (ev === "meta") {
          state.sessionId = p.session_id;
          localStorage.setItem("sidechat_session_id", state.sessionId);
          bot.citations = p.citations || [];
          renderChat();
        } else if (ev === "token") {
          bot.content += p.text || "";
          scheduleBotStreamPaint(bot);
        } else if (ev === "done" && p.message) {
          bot.content = p.message.content;
          bot.thinking = p.message.thinking || "";
          bot.citations = p.message.citations || bot.citations;
          renderChat();
        }
      };

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        const parts = buf.split("\n\n");
        buf = parts.pop() || "";
        parts.forEach((pt) => pt.trim() && handle(pt));
      }
      if (buf.trim()) handle(buf);
      refreshSessions();
    } catch (err) {
      bot.content = err.name === "AbortError" ? (bot.content || "*Stopped.*") : `**Error:** ${err.message}`;
      renderChat();
    } finally {
      state.streaming = false;
      state.abortCtrl = null;
      $("btnSend").classList.remove("hidden");
      $("btnStop").classList.add("hidden");
      renderChat();
    }
  };

  // ─── Settings View Logic ──────────────────────────────────────────────────
  let setMode = "online";
  const renderSettingsForm = (mode) => {
    const locked = state.centralMode && !state.isAdmin;
    $("adminLockBox").classList.toggle("hidden", !locked);
    $("settingsBodyWrap").classList.toggle("hidden", locked);
    $("btnLockAdmin").classList.toggle("hidden", !(state.centralMode && state.isAdmin));
    if (locked) return;

    setMode = mode;
    shadow.querySelectorAll(".mode-tab").forEach((b) => b.classList.toggle("active", b.dataset.mode === mode));
    $("setFormArea").classList.toggle("hidden", mode === "offline");
    $("offlineNote").classList.toggle("hidden", mode !== "offline");
    if (mode === "offline") return;

    const prof = mode === "online" ? state.settings.online_profile : state.settings.local_profile;
    const opts = Object.entries(state.presets).filter(([k, v]) => v.mode === mode || k === "custom");
    $("selPreset").innerHTML = opts.map(([k, v]) => `<option value="${esc(k)}">${esc(v.label)}</option>`).join("");
    $("selPreset").value = opts.some(([k]) => k === prof.provider_preset) ? prof.provider_preset : opts[0][0];
    $("inpTopK").value = state.settings?.top_k ?? 6;
    $("inpTemp").value = state.settings?.temperature ?? 0.2;
    fillPresetFields(prof);
  };

  const fillPresetFields = (prof = null) => {
    const key = $("selPreset").value;
    const info = state.presets[key] || {};
    const match = prof && prof.provider_preset === key;
    state.clearToken = false;
    $("inpUrl").value = match ? prof.base_url : (info.base_url || "");
    $("inpKey").value = "";
    $("keyHint").textContent = match && prof.api_key_masked ? `(saved: ${prof.api_key_masked})` : "";
    const lmsModels = key === "lmstudio"
      ? [...new Set([...(state.lms?.loaded_models || []), ...(state.lms?.downloaded_models || [])])]
      : [];
    const models = [...new Set([...(info.suggested_models || []), ...lmsModels])];
    $("inpModel").value = (match && prof.chat_model) ? prof.chat_model : (models[0] || "");
    $("presetHint").textContent = info.hint || "";
    $("lmsTools").classList.toggle("hidden", key !== "lmstudio");
    $("scModelList").innerHTML = models.map((m) => `<option value="${esc(m)}"></option>`).join("");
    $("testMsg").textContent = "";
  };

  const settingsPayload = () => {
    const typed = $("inpKey").value;
    const prof = setMode === "online" ? state.settings.online_profile : state.settings.local_profile;
    const same = prof?.provider_preset === $("selPreset").value;
    return {
      active_mode: setMode,
      provider_preset: $("selPreset").value,
      base_url: $("inpUrl").value.trim(),
      api_key: typed === "" ? (state.clearToken ? "" : (same ? "__KEEP__" : "")) : typed,
      chat_model: $("inpModel").value.trim(),
      top_k: Math.max(2, Math.min(15, parseInt($("inpTopK").value, 10) || 5)),
      temperature: Math.max(0, Math.min(1.0, parseFloat($("inpTemp").value) || 0)),
    };
  };

  // ─── Event Wiring ─────────────────────────────────────────────────────────
  $("launcher").addEventListener("click", () => setOpen(true));
  $("btnClose").addEventListener("click", () => setOpen(false));
  $("btnSide").addEventListener("click", () => {
    cfg.side = cfg.side === "right" ? "left" : "right";
    $("root").classList.toggle("left", cfg.side === "left");
    emit("sidechat:drawer-toggled", { open: cfg.open, side: cfg.side, wide: cfg.wide });
  });
  $("btnWide").addEventListener("click", () => {
    cfg.wide = !cfg.wide;
    $("drawer").classList.toggle("wide", cfg.wide);
    $("btnWide").textContent = cfg.wide ? "Slim" : "Wide";
    emit("sidechat:drawer-toggled", { open: cfg.open, side: cfg.side, wide: cfg.wide });
  });
  $("btnTheme").addEventListener("click", () => applyTheme(cfg.theme === "dark" ? "light" : "dark", true));

  const startNewChat = () => {
    state.sessionId = null;
    localStorage.removeItem("sidechat_session_id");
    state.messages = [];
    showView("chat");
    renderChat();
  };
  $("btnNew").addEventListener("click", startNewChat);
  $("btnHistNew").addEventListener("click", startNewChat);

  $("btnHistory").addEventListener("click", async () => {
    if (state.view === "history") {
      showView("chat");
      return;
    }
    state.editingSessionId = null;
    showView("history");
    renderHistory();
    await refreshSessions();
  });
  $("btnBackHist").addEventListener("click", () => showView("chat"));

  $("btnExportChat").addEventListener("click", async () => {
    if (!state.sessionId || !state.messages.length) {
      showToast("Send a message first before exporting.", true);
      return;
    }
    try {
      const res = await fetch(`${apiBase}/api/sessions/${state.sessionId}/export`, { headers: clientHeaders() });
      if (!res.ok) throw new Error(`Export failed (${res.status})`);
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `sidechat-${state.sessionId}.md`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch (err) {
      showToast(err.message || "Export failed", true);
    }
  });

  $("historyList").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && e.target.id === "inpRenameSess") {
      e.preventDefault();
      shadow.querySelector(`[data-save-rename="${e.target.dataset.renameInput}"]`)?.click();
    } else if (e.key === "Escape" && e.target.id === "inpRenameSess") {
      state.editingSessionId = null;
      renderHistory();
    }
  });

  $("historyList").addEventListener("click", async (e) => {
    const openId = e.target.closest("[data-open-sess]")?.dataset.openSess;
    if (openId) {
      const sData = await api(`/api/sessions/${openId}`).catch(() => null);
      if (!sData) return;
      state.sessionId = openId;
      localStorage.setItem("sidechat_session_id", openId);
      state.messages = sData.messages || [];
      const docIds = sData.session?.doc_ids || [];
      if (docIds.length) {
        const available = new Set(state.documents.map((d) => d.doc_id));
        const filtered = docIds.filter((id) => available.has(id));
        if (filtered.length) state.activeDocIds = new Set(filtered);
      }
      renderDocs();
      showView("chat");
      renderChat();
      return;
    }
    const editId = e.target.closest("[data-edit-sess]")?.dataset.editSess;
    if (editId) {
      state.editingSessionId = editId;
      renderHistory();
      return;
    }
    const saveId = e.target.closest("[data-save-rename]")?.dataset.saveRename;
    if (saveId) {
      const title = ($("inpRenameSess")?.value || "").trim();
      if (title) {
        await api(`/api/sessions/${saveId}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ title }),
        });
      }
      state.editingSessionId = null;
      await refreshSessions();
      return;
    }
    const delId = e.target.closest("[data-del-sess]")?.dataset.delSess;
    if (delId) {
      await api(`/api/sessions/${delId}`, { method: "DELETE" });
      if (state.sessionId === delId) {
        state.sessionId = null;
        localStorage.removeItem("sidechat_session_id");
        state.messages = [];
        renderChat();
      }
      await refreshSessions();
    }
  });

  $("btnStatus").addEventListener("click", () => {
    renderSettingsForm(state.settings?.active_mode || "online");
    showView("settings");
  });
  $("btnUnlockAdmin").addEventListener("click", async () => {
    const k = ($("inpAdminKey").value || "").trim();
    if (!k) { $("adminMsg").textContent = "Enter your admin key."; return; }
    state.adminKey = k;
    try {
      await api("/api/admin/verify", { method: "POST" });
      sessionStorage.setItem("sidechat_admin_key", k);
      $("inpAdminKey").value = "";
      $("adminMsg").textContent = "";
      await loadHealth();
      renderSettingsForm(state.settings?.active_mode || "online");
      showToast("Admin unlocked");
    } catch (err) {
      state.adminKey = "";
      sessionStorage.removeItem("sidechat_admin_key");
      $("adminMsg").textContent = err.message || "Invalid admin key";
    }
  });
  $("btnLockAdmin").addEventListener("click", async () => {
    state.adminKey = "";
    sessionStorage.removeItem("sidechat_admin_key");
    await loadHealth();
    renderSettingsForm(state.settings?.active_mode || "online");
    showToast("Admin locked");
  });
  $("btnCloseSet").addEventListener("click", () => showView("chat"));
  $("btnBackChat").addEventListener("click", () => showView("chat"));
  $("btnUploadTop").addEventListener("click", () => $("filePicker").click());
  $("filePicker").addEventListener("change", (e) => { uploadFiles(e.target.files); e.target.value = ""; });

  $("docsStrip").addEventListener("click", async (e) => {
    const delId = e.target.closest("[data-doc-del]")?.dataset.docDel;
    if (delId) {
      e.stopPropagation();
      await api(`/api/documents/${delId}`, { method: "DELETE" });
      state.documents = state.documents.filter((d) => d.doc_id !== delId);
      state.activeDocIds.delete(delId);
      renderDocs();
      renderChat();
      emit("sidechat:documents-changed", { documents: state.documents });
      return;
    }
    const togId = e.target.closest("[data-doc-toggle]")?.dataset.docToggle;
    if (togId) {
      if (state.activeDocIds.has(togId)) state.activeDocIds.delete(togId);
      else state.activeDocIds.add(togId);
      renderDocs();
      renderChat();
    }
  });

  $("chatView").addEventListener("click", async (e) => {
    const st = e.target.closest("[data-starter]")?.dataset.starter;
    if (st) { sendMessage(st); return; }

    const copyBtn = e.target.closest("[data-copy-idx]");
    if (copyBtn) {
      const m = state.messages[Number(copyBtn.dataset.copyIdx)];
      if (m) {
        try {
          await navigator.clipboard.writeText(m.content || "");
          copyBtn.textContent = "Copied";
          setTimeout(() => { copyBtn.textContent = "Copy"; }, 1400);
        } catch (_) {
          showToast("Clipboard unavailable", true);
        }
      }
      return;
    }

    const retryBtn = e.target.closest("[data-retry-idx]");
    if (retryBtn) {
      const idx = Number(retryBtn.dataset.retryIdx);
      for (let i = idx - 1; i >= 0; i -= 1) {
        if (state.messages[i]?.role === "user") {
          sendMessage(state.messages[i].content);
          break;
        }
      }
      return;
    }

    const cite = e.target.closest("[data-doc-id][data-page]");
    if (cite) {
      const docId = cite.dataset.docId;
      const page = Number(cite.dataset.page);
      const src = Number(cite.dataset.src);
      let snip = "";
      for (const m of state.messages) {
        const f = (m.citations || []).find((c) => c.doc_id === docId && c.page_number === page && c.source_num === src);
        if (f) { snip = f.snippet; break; }
      }
      openSource(docId, page, snip);
    }
  });

  const syncDataOnlyUI = () => {
    $("btnDataOnly").classList.toggle("on", state.dataOnly);
    $("inpPrompt").placeholder = state.dataOnly
      ? "Ask your docs (Instant Data — no API wait)..."
      : "Ask about your PDFs or docs...";
  };
  syncDataOnlyUI();

  $("btnDataOnly").addEventListener("click", () => {
    state.dataOnly = !state.dataOnly;
    localStorage.setItem("sidechat_data_only", state.dataOnly ? "true" : "false");
    syncDataOnlyUI();
    showToast(
      state.dataOnly
        ? "Instant Data ON — replying directly from document data & tables."
        : "AI Model Mode ON — using configured API / LM Studio."
    );
  });

  $("btnTablesFirst").addEventListener("click", () => {
    state.tablesFirst = !state.tablesFirst;
    $("btnTablesFirst").classList.toggle("on", state.tablesFirst);
  });

  $("quickBar").addEventListener("click", (e) => {
    const prompt = e.target.closest("[data-quick]")?.dataset.quick;
    if (prompt) sendMessage(prompt);
  });

  $("btnSrcPrev").addEventListener("click", () => {
    if (state.sourceView.page > 1) { state.sourceView.page -= 1; state.sourceView.snippet = ""; refreshSourcePage(); }
  });
  $("btnSrcNext").addEventListener("click", () => {
    if (state.sourceView.page < state.sourceView.totalPages) { state.sourceView.page += 1; state.sourceView.snippet = ""; refreshSourcePage(); }
  });

  $("inpPrompt").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendMessage(); }
  });
  $("btnSend").addEventListener("click", () => sendMessage());
  $("btnStop").addEventListener("click", () => state.abortCtrl?.abort());

  shadow.querySelectorAll(".mode-tab").forEach((b) => b.addEventListener("click", () => renderSettingsForm(b.dataset.mode)));
  $("selPreset").addEventListener("change", () => fillPresetFields());
  $("btnClearKey").addEventListener("click", () => { state.clearToken = true; $("inpKey").value = ""; $("keyHint").textContent = "(cleared)"; });
  $("inpKey").addEventListener("input", () => { state.clearToken = false; });

  $("btnTestConn").addEventListener("click", async () => {
    $("testMsg").textContent = "Testing...";
    try {
      const res = await api("/api/settings/test", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(settingsPayload()),
      });
      const models = [...new Set([...(res.llm.models || []), ...(res.lms?.downloaded_models || [])])];
      $("scModelList").innerHTML = models.map((m) => `<option value="${esc(m)}"></option>`).join("");
      if (res.llm.online && !$("inpModel").value.trim() && models.length) $("inpModel").value = models[0];
      $("testMsg").textContent = res.llm.online ? `Connected! ${res.llm.models.length} model(s) ready.` : (res.llm.error || "Not reachable");
    } catch (err) { $("testMsg").textContent = err.message; }
  });

  $("btnSaveSet").addEventListener("click", async () => {
    try {
      const res = await api("/api/settings", {
        method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(settingsPayload()),
      });
      state.settings = res.settings;
      state.llm = res.llm;
      state.lms = res.lms;
      renderStatus();
      showView("chat");
      showToast("Settings saved");
    } catch (err) { $("testMsg").textContent = err.message; }
  });

  $("btnStartLms").addEventListener("click", async () => {
    $("testMsg").textContent = "Starting LM Studio...";
    const res = await api("/api/lmstudio/start", { method: "POST" });
    state.llm = res.llm;
    state.lms = res.lms;
    const models = [...new Set([...(res.llm.models || []), ...(res.lms.downloaded_models || [])])];
    $("scModelList").innerHTML = models.map((m) => `<option value="${esc(m)}"></option>`).join("");
    if (!$("inpModel").value.trim() && models.length) $("inpModel").value = models[0];
    $("testMsg").textContent = res.llm.online ? "LM Studio started!" : (res.llm.error || res.message);
  });

  $("btnLoadLms").addEventListener("click", async () => {
    const key = $("inpModel").value.trim();
    if (!key) { $("testMsg").textContent = "Enter or select a model first."; return; }
    $("testMsg").textContent = `Loading ${key}...`;
    const res = await api("/api/lmstudio/load", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ model_key: key }),
    });
    state.settings = res.settings;
    state.llm = res.llm;
    state.lms = res.lms;
    $("testMsg").textContent =
      res.loaded && !res.llm?.online && res.llm?.error
        ? `Loaded ${key}, but ${res.llm.error}`
        : (res.loaded ? `Loaded ${key}!` : res.message);
    renderStatus();
  });

  $("drawer").addEventListener("dragover", (e) => { e.preventDefault(); $("drawer").classList.add("drop-active"); });
  $("drawer").addEventListener("dragleave", () => $("drawer").classList.remove("drop-active"));
  $("drawer").addEventListener("drop", (e) => {
    e.preventDefault();
    $("drawer").classList.remove("drop-active");
    if (e.dataTransfer?.files?.length) uploadFiles(e.dataTransfer.files);
  });

  window.addEventListener("sidechat:theme-changed", (e) => {
    if (e.detail?.theme) applyTheme(e.detail.theme, false);
  });

  window.SideChatWidget = {
    open: () => setOpen(true),
    close: () => setOpen(false),
    toggle: () => setOpen(!cfg.open),
    refreshDocs: () => loadHealth(),
    setSide: (s) => {
      cfg.side = s === "left" ? "left" : "right";
      $("root").classList.toggle("left", cfg.side === "left");
      emit("sidechat:drawer-toggled", { open: cfg.open, side: cfg.side, wide: cfg.wide });
    },
    setTheme: (t) => applyTheme(t, true),
  };

  loadHealth().catch(() => {});
})();
