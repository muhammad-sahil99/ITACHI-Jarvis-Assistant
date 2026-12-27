// Target finder and stability check for a browser page.
// Adapted from OpenSky (MIT, Copyright (c) 2026 Saad Kamal and Opensky contributors).
// This version is evaluated in a private CDP world by jarvis_ai.automation.browser.
// It finds one control by its accessible name, reads nothing from fields, and
// confirms the target two frames in a row before the caller may act on it.
function locate(action, name, scope, choice) {
  const normalize = (s) => String(s || "").trim().replace(/\s+/gu, " ").normalize().toLowerCase();
  const wanted = normalize(name);
  const inside = scope && normalize(scope);
  const optionName = choice && normalize(choice);
  const buttons = "[type=button], [type=submit], [type=reset], [type=checkbox], [type=radio]";
  const selector = {
    type: `input:not(${buttons}), textarea`,
    select: "select",
    click: `button, a[href], input:is(${buttons}), [role=button], [role=link], [role=menuitem], [role=tab], [role=checkbox], [role=radio], [role=switch], [role=combobox], [role=option], [role=menuitemcheckbox], [role=menuitemradio], summary`,
    drag: `[draggable=true], button, a[href], [role=button], [role=slider], [role=option], [role=listitem], [role=tab], input, textarea, select, img, canvas, [aria-label]`,
  }[action];
  if (!selector || !wanted) return null;
  const visible = (el) =>
    el instanceof HTMLElement &&
    el.checkVisibility({ opacityProperty: true, visibilityProperty: true }) &&
    el.getBoundingClientRect().width >= 3 && el.getBoundingClientRect().height >= 3;
  const unavailable = "[inert], [aria-hidden=true i]";
  const sensitive = /pass(word|code)?|pin\b|card|\bcc-|cvv|cvc|secret|token|one.time|\botp\b|verification|2fa|mfa/i;

  function kind(el) {
    if (el.closest(unavailable)) return;
    if (action === "drag") return "drag";
    if (el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement || el instanceof HTMLSelectElement) {
      const type = (el.type || "").toLowerCase();
      if (action === "click") {
        if (["button", "submit", "reset"].includes(type)) return "button";
        if (["checkbox", "radio"].includes(type)) return type;
        return;
      }
      if (sensitive.test(el.name + " " + el.id + " " + (el.getAttribute("autocomplete") || "") + " " + name)) return;
      if (action === "select") return type === "select-one" && el.size <= 1 ? "select" : undefined;
      if (!["text", "search", "email", "tel", "url", "number", "textarea"].includes(type)) return;
      if (el.readOnly || el.disabled || getComputedStyle(el).webkitTextSecurity !== "none") return;
      return "field";
    }
    if (action !== "click") return;
    if (el instanceof HTMLAnchorElement) {
      if (el.target && el.target !== "_self") return;
      return "link";
    }
    const role = el.getAttribute("role");
    if (el instanceof HTMLButtonElement || role === "button" || role === "tab") return "button";
    if (role === "link") return "link";
    if (role === "menuitem") return "menuitem";
    if (role === "checkbox" || role === "radio" || role === "switch" || role === "menuitemcheckbox" || role === "menuitemradio") return "checkbox";
    if (role === "option") return "option";
    if (role === "combobox") return "combobox";
    if (el instanceof HTMLSummaryElement) return "button";
  }

  function labelText(el) {
    if (!el) return "";
    const walk = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    const parts = [];
    let n = 0;
    for (let node = walk.nextNode(); node; node = walk.nextNode()) {
      if (++n > 256) throw new Error("too much text");
      const parent = node.parentElement;
      if (parent && parent.closest("textarea,input,select,script,style,[hidden],[aria-hidden=true i]")) continue;
      parts.push(node.data);
    }
    return parts.join(" ");
  }

  function label(el, group = false) {
    const ref = el.getAttribute("aria-labelledby")?.trim();
    if (ref) return ref.split(/\s+/).map((id) => labelText(document.getElementById(id))).join(" ");
    const aria = el.getAttribute("aria-label");
    if (aria) return aria;
    if (group) {
      const headers = el.querySelectorAll(":scope > :is(legend, h1, h2, h3, h4, h5, h6, [role=heading], th[scope=row], caption, [role=rowheader])");
      return headers.length === 1 && visible(headers[0]) ? labelText(headers[0]) : "";
    }
    if (el.labels?.length) return Array.from(el.labels, labelText).join(" ");
    if (el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement) return el.placeholder || el.getAttribute("aria-placeholder") || "";
    if (el instanceof HTMLSummaryElement) return labelText(el);
    return labelText(el);
  }

  // Open shadow roots inside a root, bounded so a huge component tree is refused, not scanned forever.
  function rootsUnder(root) {
    const out = [root];
    for (let i = 0; i < out.length; i++) {
      for (const el of out[i].querySelectorAll("*")) {
        if (el.shadowRoot && !out.includes(el.shadowRoot)) {
          if (out.length >= 64) return null;
          out.push(el.shadowRoot);
        }
      }
    }
    return out;
  }

  // A modal dialog limits the search to itself. Two unrelated modal dialogs are ambiguous.
  function activeRoot() {
    let root = document, found = false;
    for (const el of document.querySelectorAll("dialog:modal, [aria-modal=true i]:is(dialog, [role=dialog], [role=alertdialog])")) {
      if (!visible(el)) continue;
      if (root !== document && !root.contains(el)) return null;
      root = el; found = true;
    }
    return root;
  }

  function container(root) {
    if (!inside) return root;
    const roots = rootsUnder(root);
    if (!roots) return null;
    const groupSelector = "section, article, form, fieldset, tr, dialog, [role=region], [role=group], [role=row], [role=dialog], [role=alertdialog], li";
    let match;
    let total = 0;
    for (const searchRoot of roots) {
      const groups = Array.from(searchRoot.querySelectorAll(groupSelector));
      if (searchRoot === root && root !== document && root.nodeType === 1) groups.unshift(root);
      total += groups.length;
      if (total > 500) return null;
      for (const el of groups) {
        if (!visible(el) || el.closest(unavailable)) continue;
        if (normalize(label(el, true)) !== inside) continue;
        if (match) return null;
        match = el;
      }
    }
    return match;
  }

  function optionFor(el) {
    if (el.options.length > 500) return null;
    let match;
    for (const option of el.options) {
      if (normalize(option.label || option.textContent) !== optionName) continue;
      if (match || option.matches(":disabled") || option.closest("[hidden],[aria-disabled=true i],[aria-hidden=true i]")) return null;
      for (let node = option; node && node !== el; node = node.parentElement) {
        const style = getComputedStyle(node);
        if (style.display === "none" || style.visibility !== "visible" || style.opacity === "0") return null;
      }
      match = option;
    }
    return match;
  }

  function stateOf(el, role) {
    if (role === "select") return el.selectedIndex;
    if (role === "checkbox" || role === "radio") return el instanceof HTMLInputElement ? el.checked : el.getAttribute("aria-checked");
    if (role === "option") { const selected = el.getAttribute("aria-selected"); return selected === "true" || selected === "false" ? selected === "true" : undefined; }
    if (role === "combobox") { const expanded = el.getAttribute("aria-expanded"); return expanded === "true" || expanded === "false" ? expanded === "true" : undefined; }
    if (role === "button" || role === "menuitem" || role === "tab") {
      const expanded = el.getAttribute("aria-expanded") || el.getAttribute("aria-selected");
      if (expanded === "true" || expanded === "false") return expanded === "true";
    }
  }

  let root = activeRoot();
  if (!root) return null;
  const address = location.href;
  const focus = document.activeElement;
  let stale = false, target, last, timer, observer;
  let cancelled = false;

  function find() {
    if (stale || location.href !== address) return null;
    root = activeRoot();
    if (!root) return null;
    const group = container(root);
    if (!group) return group;
    const roots = rootsUnder(group);
    if (!roots) return null;
    let result;
    let total = 0;
    for (const searchRoot of roots) {
      const nodes = searchRoot.querySelectorAll(selector);
      total += nodes.length;
      if (total > 2500) return null;
      for (const el of nodes) {
        if (!visible(el) || normalize(label(el)) !== wanted) continue;
        const box = el.getBoundingClientRect();
        if (box.width < 3 || box.height < 3) continue;
        const role = kind(el);
        if (!role) return null;
        const option = action === "select" ? optionFor(el) : undefined;
        if (option === null) return null;
        const ownerRoot = el.getRootNode();
        const hit = (ownerRoot && typeof ownerRoot.elementFromPoint === "function" ? ownerRoot : document).elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
        // Only accept the target when the hit test resolves to the element or one of its own children.
        const covered = !hit || !(el === hit || el.contains(hit));
        const onScreen = box.x >= 0 && box.y >= 0 && box.right <= innerWidth && box.bottom <= innerHeight;
        if (result) return null; // more than one control with this name: refuse
        result = {
          el, group, option,
          ready: !covered && onScreen && !el.matches(":disabled, [aria-disabled=true i]") &&
            !el.closest("[aria-disabled=true i], [aria-busy=true i], [inert]") && (action !== "select" || !!option),
          state: stateOf(el, role),
          info: { role, x: box.x, y: box.y, width: box.width, height: box.height, viewportWidth: innerWidth, viewportHeight: innerHeight },
        };
      }
    }
    return result;
  }

  function close(x, y) {
    if (typeof x === "number" && typeof y === "number") return Math.abs(x - y) < 0.6;
    return x === y;
  }

  function same(a, b) {
    return !!a?.ready && !!b?.ready && a.el === b.el && a.group === b.group && a.option === b.option && a.state === b.state &&
      Object.keys(a.info).every((k) => close(a.info[k], b.info[k]));
  }

  function inactive() { stale = true; }

  function arm() {
    const events = ["keydown", "pointerdown", "wheel", "input", "change", "paste", "drop", "pagehide"];
    for (const type of events) window.addEventListener(type, inactive, true);
    observer = new MutationObserver(inactive);
  }

  function release() {
    stale = true;
    if (timer) clearTimeout(timer);
    if (observer) observer.disconnect();
    const events = ["keydown", "pointerdown", "wheel", "input", "change", "paste", "drop", "pagehide"];
    for (const type of events) window.removeEventListener(type, inactive, true);
  }

  function waitStable(started) {
    return new Promise((resolve) => {
      function tick() {
        if (cancelled || stale) return resolve(null);
        const now = find();
        if (now === null) return resolve(null);
        if (now && same(last, now)) {
          target = now;
          observer.observe(target.el, { attributes: true, childList: true, characterData: true, subtree: true });
          for (let a = target.el.parentElement; a; a = a.parentElement) observer.observe(a, { attributes: true, childList: true });
          return resolve({ ...target.info, state: target.state });
        }
        last = now;
        if (Date.now() - started > 1800) return resolve(null);
        requestAnimationFrame(tick);
      }
      // Background tabs pause requestAnimationFrame. A timer keeps them alive.
      if (document.visibilityState === "visible") requestAnimationFrame(tick);
      else setTimeout(tick, 20);
    });
  }

  async function ready() {
    release();
    stale = false;
    let first = find();
    if (!first) return null;
    // Bring the control fully into view before checking for coverage.
    try { first.el.scrollIntoView({ block: "center", inline: "center", behavior: "instant" }); } catch (_) { first.el.scrollIntoView(); }
    await new Promise((r) => setTimeout(r, 35));
    root = activeRoot();
    if (!root) return null;
    first = find();
    if (!first || !first.ready) return null;
    arm();
    timer = setTimeout(release, 30000);
    last = undefined;
    return await waitStable(Date.now());
  }

  function current() {
    if (!target || stale) return false;
    const now = find();
    return same(target, now);
  }

  async function confirm(check) {
    let matched = false;
    const started = Date.now();
    while (Date.now() - started < 500 && !cancelled) {
      if (!target.el.isConnected) return false;
      const ok = check();
      if (ok && matched) return true;
      matched = ok;
      await new Promise((r) => setTimeout(r, 20));
    }
    return "unconfirmed";
  }

  function commit(text, until) {
    if (!current() || (until && Date.now() > until)) return false;
    release();
    const { el, option, state, info } = target;
    if (action === "click") {
      HTMLElement.prototype.click.call(el);
      if (typeof state === "boolean" && info.role !== "option" && info.role !== "combobox") {
        const expected = info.role === "radio" || !state;
        return confirm(() => stateOf(el, info.role) === expected);
      }
    } else if (action === "select") {
      if (!option || text !== choice) return false;
      const selected = () => el.isConnected && el.options[el.selectedIndex] === option && normalize(option.label || option.textContent) === optionName;
      if (selected()) return confirm(selected);
      el.selectedIndex = option.index;
      el.dispatchEvent(new Event("input", { bubbles: true, composed: true }));
      if (!selected()) return "unconfirmed";
      el.dispatchEvent(new Event("change", { bubbles: true }));
      return confirm(selected);
    } else {
      if (el.maxLength >= 0 && text.length > el.maxLength) return false;
      if (el instanceof HTMLInputElement && /[\r\n]/.test(text)) return false;
      const proto = el instanceof HTMLInputElement ? HTMLInputElement.prototype : HTMLTextAreaElement.prototype;
      Object.getOwnPropertyDescriptor(proto, "value").set.call(el, text);
      el.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertReplacementText" }));
    }
    return true;
  }

  return { ready, release, current, commit, read: () => (target && target.el ? (target.el.isConnected ? target.el.value ?? target.el.innerText ?? "" : null) : null) };
}
