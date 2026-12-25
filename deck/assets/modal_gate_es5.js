/* Shared Chrome 56 strict-ES5 modal gate and focus trap helper for Ghost Deck. */
(function (global) {
  "use strict";

  var stack = [];
  var listenersAttached = false;
  var refocusing = false;

  var FOCUSABLE_SELECTOR = [
    "a[href]",
    "area[href]",
    'input:not([disabled]):not([type="hidden"])',
    "select:not([disabled])",
    "textarea:not([disabled])",
    "button:not([disabled])",
    "iframe",
    "object",
    "embed",
    '[tabindex]:not([tabindex="-1"])',
    '[contenteditable="true"]'
  ].join(",");

  function isElement(node) {
    return !!(node && node.nodeType === 1);
  }

  function isConnected(node) {
    if (!isElement(node)) return false;
    if (typeof document === "undefined" || !document.body) return false;
    return node === document.body || document.body.contains(node);
  }

  function isNodeVisible(node, stopAt) {
    if (!isElement(node)) return false;
    var cur = node;
    while (cur && cur.nodeType === 1) {
      if (cur.hidden) return false;
      if (cur.style && (cur.style.display === "none" || cur.style.visibility === "hidden")) {
        return false;
      }
      if (typeof global.getComputedStyle === "function") {
        var cs = global.getComputedStyle(cur);
        if (cs && (cs.display === "none" || cs.visibility === "hidden")) {
          return false;
        }
      }
      if (cur === stopAt) break;
      cur = cur.parentNode;
    }
    if (typeof node.getClientRects === "function") {
      if (node.getClientRects().length === 0 && node.offsetWidth <= 0 && node.offsetHeight <= 0) {
        return false;
      }
    }
    return true;
  }

  function isGateActive(el) {
    if (!isConnected(el)) return false;
    return isNodeVisible(el, document.body);
  }

  function isFocusableElement(node, container) {
    if (!isElement(node)) return false;
    if (node.disabled) return false;
    var tabAttr = node.getAttribute("tabindex");
    if (tabAttr !== null && parseInt(tabAttr, 10) < 0) return false;
    return isNodeVisible(node, container);
  }

  function getFocusableElements(container) {
    var result = [];
    if (!isElement(container) || typeof container.querySelectorAll !== "function") {
      return result;
    }
    var list = container.querySelectorAll(FOCUSABLE_SELECTOR);
    var i;
    for (i = 0; i < list.length; i++) {
      if (isFocusableElement(list[i], container)) {
        result.push(list[i]);
      }
    }
    return result;
  }

  function resolveTarget(target, root) {
    if (!target) return null;
    if (typeof target === "function") {
      try {
        return resolveTarget(target(), root);
      } catch (e) {
        return null;
      }
    }
    if (typeof target === "string") {
      if (root && typeof root.querySelector === "function") {
        var found = root.querySelector(target);
        if (found) return found;
      }
      if (typeof document !== "undefined" && typeof document.querySelector === "function") {
        return document.querySelector(target);
      }
      return null;
    }
    return isElement(target) ? target : null;
  }

  function safeFocus(el) {
    if (!isElement(el) || typeof el.focus !== "function") return false;
    try {
      el.focus();
      return true;
    } catch (e) {
      return false;
    }
  }

  function focusEntry(entry, preferLast) {
    if (!entry || !isGateActive(entry.el)) return;
    var container = entry.el;
    var focusables = getFocusableElements(container);
    var target = null;

    if (!preferLast && entry.opts && entry.opts.initialFocus) {
      var initEl = resolveTarget(entry.opts.initialFocus, container);
      if (initEl && container.contains(initEl) && isFocusableElement(initEl, container)) {
        target = initEl;
      }
    }
    if (!target && focusables.length > 0) {
      target = preferLast ? focusables[focusables.length - 1] : focusables[0];
    }
    if (!target) {
      if (container.getAttribute("tabindex") === null) {
        container.setAttribute("tabindex", "-1");
      }
      target = container;
    }

    refocusing = true;
    try {
      safeFocus(target);
    } finally {
      refocusing = false;
    }
  }

  function saveAttr(el, name) {
    return {
      had: el.hasAttribute(name),
      val: el.getAttribute(name)
    };
  }

  function restoreAttr(el, name, saved) {
    if (!isElement(el) || !saved) return;
    if (saved.had) {
      el.setAttribute(name, saved.val === null ? "" : saved.val);
    } else {
      el.removeAttribute(name);
    }
  }

  function hideSiblings(el) {
    var hidden = [];
    var parent = el.parentNode;
    if (!parent || !parent.children) return hidden;
    var children = parent.children;
    var i, sib, tag;
    for (i = 0; i < children.length; i++) {
      sib = children[i];
      if (!isElement(sib) || sib === el) continue;
      tag = (sib.tagName || "").toUpperCase();
      if (tag === "SCRIPT" || tag === "STYLE") continue;
      hidden.push({
        node: sib,
        had: sib.hasAttribute("aria-hidden"),
        val: sib.getAttribute("aria-hidden")
      });
      sib.setAttribute("aria-hidden", "true");
    }
    return hidden;
  }

  function restoreSiblings(hidden) {
    if (!hidden) return;
    var i, item;
    for (i = hidden.length - 1; i >= 0; i--) {
      item = hidden[i];
      if (!item || !isElement(item.node)) continue;
      if (item.had) {
        item.node.setAttribute("aria-hidden", item.val === null ? "" : item.val);
      } else {
        item.node.removeAttribute("aria-hidden");
      }
    }
  }

  function cleanupEntry(entry) {
    if (!entry) return;
    restoreSiblings(entry.hiddenSiblings);
    if (isElement(entry.el) && entry.prevAttrs) {
      restoreAttr(entry.el, "role", entry.prevAttrs.role);
      restoreAttr(entry.el, "aria-modal", entry.prevAttrs.ariaModal);
      restoreAttr(entry.el, "aria-label", entry.prevAttrs.ariaLabel);
      restoreAttr(entry.el, "aria-labelledby", entry.prevAttrs.ariaLabelledBy);
      restoreAttr(entry.el, "tabindex", entry.prevAttrs.tabindex);
    }
  }

  function pruneDisconnected() {
    var i;
    for (i = stack.length - 1; i >= 0; i--) {
      if (!isConnected(stack[i].el)) {
        var removed = stack.splice(i, 1)[0];
        cleanupEntry(removed);
      }
    }
  }

  function getTopEntry() {
    pruneDisconnected();
    var i;
    for (i = stack.length - 1; i >= 0; i--) {
      if (isGateActive(stack[i].el)) {
        return stack[i];
      }
    }
    return null;
  }

  function indexOfGate(el) {
    var i;
    for (i = 0; i < stack.length; i++) {
      if (stack[i].el === el) return i;
    }
    return -1;
  }

  function onDocumentKeydown(ev) {
    if (!ev) return;
    var isTab = ev.key === "Tab" || ev.keyCode === 9;
    if (!isTab) return;

    var top = getTopEntry();
    if (!top) return;

    var container = top.el;
    var focusables = getFocusableElements(container);
    if (focusables.length === 0) {
      ev.preventDefault();
      focusEntry(top, false);
      return;
    }

    var first = focusables[0];
    var last = focusables[focusables.length - 1];
    var active = document.activeElement;

    if (!active || !container.contains(active)) {
      ev.preventDefault();
      refocusing = true;
      try {
        safeFocus(ev.shiftKey ? last : first);
      } finally {
        refocusing = false;
      }
      return;
    }

    if (focusables.length === 1) {
      ev.preventDefault();
      refocusing = true;
      try {
        safeFocus(first);
      } finally {
        refocusing = false;
      }
      return;
    }

    if (ev.shiftKey) {
      if (active === first || active === container) {
        ev.preventDefault();
        refocusing = true;
        try {
          safeFocus(last);
        } finally {
          refocusing = false;
        }
      }
    } else {
      if (active === last) {
        ev.preventDefault();
        refocusing = true;
        try {
          safeFocus(first);
        } finally {
          refocusing = false;
        }
      }
    }
  }

  function onDocumentFocusin(ev) {
    if (refocusing) return;
    var top = getTopEntry();
    if (!top) return;
    var target = (ev && ev.target) || document.activeElement;
    if (target && top.el.contains(target)) return;
    focusEntry(top, false);
  }

  function ensureListeners() {
    if (listenersAttached) return;
    if (typeof document === "undefined" || typeof document.addEventListener !== "function") {
      return;
    }
    document.addEventListener("keydown", onDocumentKeydown, true);
    document.addEventListener("focusin", onDocumentFocusin, true);
    listenersAttached = true;
  }

  function pushModalGate(el, opts) {
    if (!isElement(el)) return false;
    ensureListeners();
    pruneDisconnected();
    opts = opts || {};

    var existingIdx = indexOfGate(el);
    if (existingIdx !== -1) {
      var existing = stack.splice(existingIdx, 1)[0];
      existing.opts = opts;
      stack.push(existing);
      if (opts.autoFocus !== false) {
        focusEntry(existing, false);
      }
      return true;
    }

    var prevFocus = null;
    if (typeof document !== "undefined" && isElement(document.activeElement) && !el.contains(document.activeElement)) {
      prevFocus = document.activeElement;
    }

    var prevAttrs = {
      role: saveAttr(el, "role"),
      ariaModal: saveAttr(el, "aria-modal"),
      ariaLabel: saveAttr(el, "aria-label"),
      ariaLabelledBy: saveAttr(el, "aria-labelledby"),
      tabindex: saveAttr(el, "tabindex")
    };

    el.setAttribute("role", "dialog");
    el.setAttribute("aria-modal", "true");
    if (opts.ariaLabelledBy || opts.labelledBy) {
      el.setAttribute("aria-labelledby", String(opts.ariaLabelledBy || opts.labelledBy));
    } else if (opts.ariaLabel || opts.label) {
      el.setAttribute("aria-label", String(opts.ariaLabel || opts.label));
    } else if (!el.getAttribute("aria-label") && !el.getAttribute("aria-labelledby")) {
      el.setAttribute("aria-label", "Dialog");
    }

    var hiddenSiblings = hideSiblings(el);

    var entry = {
      el: el,
      opts: opts,
      prevFocus: prevFocus,
      prevAttrs: prevAttrs,
      hiddenSiblings: hiddenSiblings
    };
    stack.push(entry);

    if (opts.autoFocus !== false) {
      focusEntry(entry, false);
    }
    return true;
  }

  function popModalGate(el, opts) {
    pruneDisconnected();
    if (stack.length === 0) return false;
    opts = opts || {};

    var idx = -1;
    if (isElement(el)) {
      idx = indexOfGate(el);
    } else if (el === undefined || el === null) {
      idx = stack.length - 1;
    }
    if (idx === -1) return false;

    var entry = stack.splice(idx, 1)[0];
    cleanupEntry(entry);

    var nextTop = getTopEntry();
    if (nextTop) {
      focusEntry(nextTop, false);
      return true;
    }

    var restoreTarget =
      resolveTarget(opts.restoreFocus, document) ||
      resolveTarget(entry.opts && entry.opts.restoreFocus, document) ||
      (isConnected(entry.prevFocus) ? entry.prevFocus : null);

    if (restoreTarget && isNodeVisible(restoreTarget, document.body)) {
      refocusing = true;
      try {
        safeFocus(restoreTarget);
      } finally {
        refocusing = false;
      }
    }
    return true;
  }

  function isModalGateOpen() {
    return getTopEntry() !== null;
  }

  function isTopModalGate(el) {
    if (!isElement(el)) return false;
    var top = getTopEntry();
    return !!(top && top.el === el);
  }

  global.pushModalGate = pushModalGate;
  global.popModalGate = popModalGate;
  global.isModalGateOpen = isModalGateOpen;
  global.isTopModalGate = isTopModalGate;
})(typeof window !== "undefined" ? window : this);
