// Generated file. Do not edit.
// Regenerate: cd ui && node tools/build-legacy-ime.cjs
// source-sha256: 6326a75c4018c52f7cafdc016b4120cb13b785b8afbee759fce1e9e2f68e4370
var TetherTerminalIme = (() => {
  var __defProp = Object.defineProperty;
  var __getOwnPropDesc = Object.getOwnPropertyDescriptor;
  var __getOwnPropNames = Object.getOwnPropertyNames;
  var __hasOwnProp = Object.prototype.hasOwnProperty;
  var __export = (target, all) => {
    for (var name in all)
      __defProp(target, name, { get: all[name], enumerable: true });
  };
  var __copyProps = (to, from, except, desc) => {
    if (from && typeof from === "object" || typeof from === "function") {
      for (let key of __getOwnPropNames(from))
        if (!__hasOwnProp.call(to, key) && key !== except)
          __defProp(to, key, { get: () => from[key], enumerable: !(desc = __getOwnPropDesc(from, key)) || desc.enumerable });
    }
    return to;
  };
  var __toCommonJS = (mod) => __copyProps(__defProp({}, "__esModule", { value: true }), mod);

  // src/legacyTerminalIme.ts
  var legacyTerminalIme_exports = {};
  __export(legacyTerminalIme_exports, {
    attachTerminalIme: () => attachTerminalIme,
    installTerminalIme: () => installTerminalIme
  });

  // src/androidBrowser.ts
  function isAndroidBrowser(nav) {
    return /Android/i.test(nav.userAgent) || nav.userAgentData?.platform === "Android" || nav.platform === "Linux armv81";
  }

  // src/terminalIme.ts
  function imeDiff(sent, next) {
    const before = Array.from(sent), after = Array.from(next);
    let prefix = 0;
    while (prefix < before.length && before[prefix] === after[prefix]) prefix++;
    return "\x7F".repeat(before.length - prefix) + after.slice(prefix).join("").replace(/\r?\n/g, "\r");
  }
  function terminalInput(term) {
    if (typeof term?.input === "function") return (data) => term.input?.(data, true);
    const core = term?._core?.coreService;
    if (typeof core?.triggerDataEvent === "function") return (data) => core.triggerDataEvent?.(data, true);
  }
  var KEY_SENT = "tether-key-sent";
  function installTerminalIme(win, term) {
    const marked = win;
    if (marked.__tetherIme || !isAndroidBrowser(win.navigator)) return;
    const textarea = term.element?.querySelector(".xterm-helper-textarea");
    if (!textarea) return;
    const send = terminalInput(term);
    if (!send) {
      console.warn("Android terminal IME fix is off. The ttyd/xterm input API changed (expected ttyd 1.7.4).");
      return;
    }
    marked.__tetherIme = true;
    textarea.style.minWidth = "1px";
    textarea.style.minHeight = "1px";
    let sent = textarea.value;
    let sentKeypress = false;
    term.onKey?.(({ domEvent }) => {
      if (domEvent.type === "keypress" && domEvent.target === textarea) sentKeypress = true;
    });
    const isImeKey = (event) => event.type === "keydown" && event.keyCode === 229;
    const capture = (event) => {
      if (event.target !== textarea) return;
      if (event.type === "keydown") {
        sentKeypress = false;
        if (!isImeKey(event)) return;
      }
      event.stopImmediatePropagation();
      if (event.type !== "input") return;
      const next = textarea.value;
      if (!sentKeypress || event.inputType !== "insertText") {
        const data = imeDiff(sent, next);
        if (data) send(data);
      }
      sentKeypress = false;
      sent = next;
    };
    for (const type of ["compositionstart", "compositionupdate", "compositionend", "input", "keydown"]) {
      win.addEventListener(type, capture, true);
    }
    const resync = (event) => {
      if (event.target === textarea && !isImeKey(event)) sent = textarea.value;
    };
    textarea.addEventListener("keyup", () => {
      sentKeypress = false;
    });
    textarea.addEventListener(KEY_SENT, () => {
      textarea.value = "";
      sent = "";
    });
    for (const type of ["keydown", "paste", "blur", "focusout"]) win.addEventListener(type, resync);
    textarea.addEventListener("keydown", resync, true);
    textarea.addEventListener("paste", resync);
    textarea.addEventListener("blur", resync);
  }

  // src/legacyTerminalIme.ts
  var attached = /* @__PURE__ */ new WeakSet();
  function attachTerminalIme(frame) {
    if (attached.has(frame)) return;
    attached.add(frame);
    let timer;
    const check = (tries) => {
      clearTimeout(timer);
      timer = void 0;
      if (!frame.isConnected) return;
      let win;
      let frameDocument;
      try {
        win = frame.contentWindow;
        if (!win) return;
        frameDocument = win.document;
        if (frameDocument.URL === "about:blank") return;
      } catch {
        return;
      }
      const poll = () => {
        if (!frame.isConnected) return;
        let term;
        try {
          if (frame.contentWindow !== win || win.document !== frameDocument) return;
          term = win.term;
        } catch {
          return;
        }
        if (term) installTerminalIme(win, term);
        else if (--tries > 0) timer = setTimeout(poll, 250);
      };
      poll();
    };
    frame.addEventListener("load", () => check(20));
    check(1);
  }
  return __toCommonJS(legacyTerminalIme_exports);
})();
