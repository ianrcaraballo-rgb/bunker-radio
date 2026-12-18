/* On-screen keyboard for the bunker's own screen (no keyboard plugged in: a touchscreen or a mouse).

   Every page with text fields loads this. It shows only where the page was opened on this machine
   (127.0.0.1 / localhost: the kiosk); phones, the uConsole and the apps have keyboards of their own.
   The console's pages sit in iframes, so the top page draws the one keyboard, docked at the top or
   the bottom of the screen, away from the field being typed in. Turn it off or on in Settings >
   CONSOLE (kept in this browser: localStorage "bunker.osk"). */
(function () {
  "use strict";
  const LOCAL = ["127.0.0.1", "localhost", "::1", "[::1]"].includes(location.hostname);
  const TEXT = /^(text|password|search|email|url|tel|number)$/;

  function topHost() {
    try {
      if (window.top !== window && window.top.BunkerOSK) return window.top.BunkerOSK;
    } catch (e) {}
    return null;
  }
  // a bunker's own screen (Linux) starts with it on; a Mac or a PC has a keyboard, so it starts off there
  const DESK = /Mac|Win/.test(navigator.platform || "") && navigator.maxTouchPoints < 2;
  const enabled = () => { try { const v = localStorage.getItem("bunker.osk"); return v ? v !== "off" : !DESK; } catch (e) { return !DESK; } };

  // ---------------------------------------------------------------- the keyboard (top page only)
  function makeHost() {
    const css = `
      #bosk { position: fixed; left: 50%; transform: translateX(-50%); z-index: 2147483647; width: min(100vw, 1180px);
        padding: 8px; background: #16170f; border: 1px solid #3a3d31; box-shadow: 0 0 30px rgba(0,0,0,.8);
        display: none; flex-direction: column; gap: 6px; user-select: none; -webkit-user-select: none; touch-action: manipulation;
        font-family: "DejaVu Sans Mono", "Liberation Mono", monospace; }
      #bosk.show { display: flex; } #bosk.bottom { bottom: 0; border-radius: 12px 12px 0 0; } #bosk.top { top: 0; border-radius: 0 0 12px 12px; }
      #bosk .r { display: flex; gap: 6px; justify-content: center; }
      #bosk button { flex: 1 1 0; min-width: 0; height: 58px; border: 0; border-radius: 7px; cursor: pointer; padding: 0;
        background: linear-gradient(180deg, #3a3d31, #26281f); color: #e4e8cc; font: 22px "DejaVu Sans Mono", monospace; }
      #bosk button:active, #bosk button.dn { background: #ffb000; color: #111; }
      #bosk button.fn { background: linear-gradient(180deg, #2b2d24, #1c1d16); color: #c9cdb4; font-size: 15px; letter-spacing: 1px; }
      #bosk button.on { box-shadow: inset 0 0 0 2px #ffb000; color: #ffb000; }
      #bosk button.w2 { flex-grow: 1.6; } #bosk button.sp { flex-grow: 5; } #bosk button.go { background: linear-gradient(180deg, #ffcf55, #ffb000 50%, #c98a00); color: #111; flex-grow: 1.8; }
      #bosk .pv { height: 26px; color: #8dff6e; font-size: 16px; padding: 0 6px; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }`;
    const st = document.createElement("style"); st.textContent = css; document.head.appendChild(st);
    const kb = document.createElement("div"); kb.id = "bosk"; document.body.appendChild(kb);

    const LETTERS = ["1234567890", "qwertyuiop", "asdfghjkl", "zxcvbnm"];
    const SYMBOLS = ["1234567890", "!@#$%^&*()", "-_=+/\\|:;\"'", "<>[]{}~`€£"];
    const NUMPAD = ["123", "456", "789"];
    let el = null, layout = "abc", shift = false, caps = false, hideTimer = null;

    const key = (label, cls, act) => `<button class="${cls || ""}" data-a="${act === undefined ? "c" : act}" data-k="${encodeURIComponent(label)}">${label}</button>`;
    function draw() {
      const up = shift || caps;
      let rows;
      if (layout === "num") {
        rows = NUMPAD.map(r => [...r].map(c => key(c)).join(""));
        rows.push(key(".") + key("0") + key("-") + key("⌫", "fn", "bs"));
        rows.push(key("ABC", "fn", "abc") + key("◀", "fn", "left") + key("▶", "fn", "right") + key("HIDE", "fn", "hide") + key("ENTER", "go", "enter"));
      } else {
        const src = layout === "sym" ? SYMBOLS : LETTERS;
        rows = src.map(r => [...r].map(c => key(up && layout === "abc" ? c.toUpperCase() : c)).join(""));
        rows[3] = (layout === "abc" ? key("⇧", "fn w2" + (caps ? " on" : shift ? " on" : ""), "shift") : key("", "fn w2", "none")) + rows[3] + key("⌫", "fn w2", "bs");
        rows.push(key(layout === "sym" ? "ABC" : "?123", "fn w2", layout === "sym" ? "abc" : "sym") + key(",") + key("SPACE", "fn sp", "space") + key(".") +
          key("@") + key("◀", "fn", "left") + key("▶", "fn", "right") + key("HIDE", "fn", "hide") + key("ENTER", "go", "enter"));
      }
      const pv = el && el.type === "password" ? "•".repeat((el.value || "").length) : (el ? el.value : "");
      kb.innerHTML = `<div class="pv">${esc(pv)}</div>` + rows.map(r => `<div class="r">${r}</div>`).join("");
    }
    const esc = s => String(s).replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"})[c]);

    function fire(type) { el.dispatchEvent(new Event(type, {bubbles: true})); }
    function insert(text) {
      if (!el) return;
      try {
        const a = el.selectionStart, b = el.selectionEnd;
        el.setRangeText(text, a, b, "end");
      } catch (e) { el.value += text; }       // type=number has no selection
      if (el.maxLength > 0 && el.value.length > el.maxLength) el.value = el.value.slice(0, el.maxLength);
      fire("input");
    }
    function backspace() {
      try {
        let a = el.selectionStart, b = el.selectionEnd;
        if (a === b) { if (!a) return; a -= 1; }
        el.setRangeText("", a, b, "end");
      } catch (e) { el.value = el.value.slice(0, -1); }
      fire("input");
    }
    function move(d) {
      try { const p = Math.max(0, Math.min(el.value.length, (d < 0 ? el.selectionStart : el.selectionEnd) + d)); el.setSelectionRange(p, p); } catch (e) {}
    }
    function act(a, k) {
      if (!el) return;
      if (a === "c") { insert(k); if (shift && !caps) { shift = false; } }
      else if (a === "space") insert(" ");
      else if (a === "bs") backspace();
      else if (a === "left") move(-1);
      else if (a === "right") move(1);
      else if (a === "shift") { if (shift && !caps) caps = true; else if (caps) { caps = false; shift = false; } else shift = true; }
      else if (a === "sym" || a === "abc") layout = a;
      else if (a === "hide") { const e = el; hide(); try { e.blur(); } catch (x) {} return; }
      else if (a === "enter") {
        if (el.tagName === "TEXTAREA") { insert("\n"); }
        else {
          const e = el, opts = {key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true};
          e.dispatchEvent(new KeyboardEvent("keydown", opts)); e.dispatchEvent(new KeyboardEvent("keyup", opts));
          fire("change");
          if (el === e) { hide(); try { e.blur(); } catch (x) {} }
          return;
        }
      }
      draw();
    }
    // press on pointerdown, and keep the field focused (a click would move focus to the keyboard)
    kb.addEventListener("pointerdown", ev => {
      ev.preventDefault();
      const b = ev.target.closest("button"); if (!b) return;
      b.classList.add("dn"); setTimeout(() => b.classList.remove("dn"), 120);
      act(b.dataset.a, decodeURIComponent(b.dataset.k));
    });
    kb.addEventListener("mousedown", ev => ev.preventDefault());

    function screenRect(node) {
      // the field's box in this (top) window, through any iframes it sits in
      let r = node.getBoundingClientRect(), x = r.left, y = r.top, w = node.ownerDocument.defaultView;
      try {
        while (w && w !== window && w.frameElement) {
          const f = w.frameElement.getBoundingClientRect(); x += f.left; y += f.top; w = w.parent;
        }
      } catch (e) {}
      return {top: y, bottom: y + r.height, left: x};
    }
    function show(target) {
      if (!enabled()) return;
      clearTimeout(hideTimer);
      const fresh = el !== target;
      el = target;
      if (fresh) {     // a new field starts on letters (or digits, for a number)
        const im = (el.getAttribute("inputmode") || "").toLowerCase();
        shift = caps = false;
        layout = el.type === "number" || im === "numeric" || im === "decimal" ? "num" : "abc";
      }
      draw();
      kb.classList.add("show");
      const r = screenRect(el), mid = (r.top + r.bottom) / 2;
      const top = mid > window.innerHeight / 2;
      kb.classList.toggle("top", top); kb.classList.toggle("bottom", !top);
      // a field that the keyboard would still cover (a short page): scroll it clear
      requestAnimationFrame(() => {
        const k = kb.getBoundingClientRect(), r2 = screenRect(el);
        if (r2.bottom > k.top && r2.top < k.bottom) try { el.scrollIntoView({block: top ? "end" : "start"}); } catch (e) {}
      });
    }
    function hide() { el = null; kb.classList.remove("show"); }
    function blurred(target) { clearTimeout(hideTimer); hideTimer = setTimeout(() => { if (el === target) hide(); }, 150); }
    function typed(target) { if (el === target && kb.classList.contains("show")) draw(); }
    return {show, blurred, typed, hide};
  }

  // ---------------------------------------------------------------- every page: watch its fields
  function wanted(t) {
    if (!t || t.readOnly || t.disabled) return false;
    if (t.tagName === "TEXTAREA") return true;
    return t.tagName === "INPUT" && TEXT.test(t.type || "text");
  }
  function attach(host) {
    document.addEventListener("focusin", e => { if (wanted(e.target)) host.show(e.target); });
    document.addEventListener("focusout", e => { if (wanted(e.target)) host.blurred(e.target); });
    document.addEventListener("input", e => { if (wanted(e.target)) host.typed(e.target); });
    // a field tapped while it already has focus (keyboard hidden with HIDE): show it again
    document.addEventListener("pointerup", e => { if (wanted(e.target) && document.activeElement === e.target) host.show(e.target); });
  }

  if (!LOCAL) return;
  // the top page's keyboard if it has one (looked up at each use: frames can load before the top page's
  // script has run); else one of this page's own
  let own = null;
  const host = () => topHost() || own || (window.BunkerOSK = own = makeHost());
  if (window.top === window) {
    const start = () => { if (!window.BunkerOSK) window.BunkerOSK = own = makeHost(); };
    if (document.body) start(); else document.addEventListener("DOMContentLoaded", start);
  }
  attach({show: t => host().show(t), blurred: t => host().blurred(t), typed: t => host().typed(t)});
})();
