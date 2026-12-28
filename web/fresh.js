/* Keeps an open page up to date: after an update of the bunker's software the page reloads itself.

   Every page loads this; only the top one acts (the console's pages sit in iframes, and reload with
   it). The bridge fills in the version of the pages it serves, here and in /web-version. When the
   two differ the page waits for a quiet minute. With something open or half typed (settings, a
   dialog, a text field) it waits for a quiet hour, and while the radio is listened to through the
   page (window.bunkerListening) it does not reload at all. */
(function () {
  "use strict";
  try { if (window.top !== window && window.top.location.origin === location.origin) return; } catch (e) {}
  const MINE = "@VERSION@", EVERY = 20000, QUIET = 60000, LONG = 3600000;
  const FORMS = /^\/(settings|location\/page|mesh\/search)$/, TEXT = /^(text|password|search|email|url|tel|number)$/;
  const editable = el => !!el && (el.tagName === "TEXTAREA" || el.isContentEditable || (el.tagName === "INPUT" && TEXT.test(el.type)));
  const seen = new WeakSet(), typed = new Set();
  let touched = Date.now();

  function pages(w = window, out = []) {
    try { if (w.document) out.push(w); for (let i = 0; i < w.frames.length; i++) pages(w.frames[i], out); } catch (e) {}
    return out;
  }
  function watch() {
    for (const w of pages()) {
      const d = w.document;
      if (seen.has(d)) continue;
      seen.add(d);
      for (const t of ["pointerdown", "keydown", "wheel", "touchstart", "input"])
        d.addEventListener(t, e => { touched = Date.now(); if (t === "input" && editable(e.target)) typed.add(e.target); }, { capture: true, passive: true });
    }
  }
  const shown = w => { for (; w !== window; w = w.parent) if (!w.frameElement || !w.frameElement.getClientRects().length) return false; return true; };
  function open() {
    for (const el of typed) if (!el.isConnected || !el.value || !el.ownerDocument.defaultView) typed.delete(el);
    return typed.size > 0 || pages().some(w => shown(w) && (FORMS.test(w.location.pathname) || w.document.querySelector("#dlg:not([hidden])") ||
      (w.document.hasFocus() && editable(w.document.activeElement))));
  }
  const listening = () => pages().some(w => w.bunkerListening && w.bunkerListening());

  async function check() {
    watch();
    try {
      if (listening() || Date.now() - touched < (open() ? LONG : QUIET)) return;
      const v = (await (await fetch("/web-version", { cache: "no-store" })).json()).version;
      let tried = ""; try { tried = sessionStorage.getItem("bunker.fresh"); } catch (e) {}
      if (!v || v === MINE || v === tried) return;       // tried: never twice for the same version
      try { sessionStorage.setItem("bunker.fresh", v); } catch (e) {}
      location.reload();                                 // the bridge has just answered, so the page will load
    } catch (e) {}                                       // the bridge is restarting: next time
  }
  watch(); setInterval(watch, 2000); setInterval(check, EVERY);
})();
