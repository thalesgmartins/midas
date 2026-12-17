(function () {
  "use strict";

  var CHEVRON_SVG =
    '<svg class="midas-dropdown-chevron" viewBox="0 0 20 20" fill="none" aria-hidden="true">' +
    '<path d="M5.5 7.75L10 12.25L14.5 7.75" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"/>' +
    "</svg>";

  var CHECK_SVG =
    '<svg class="midas-dropdown-check" viewBox="0 0 20 20" fill="none" aria-hidden="true">' +
    '<path d="M4.5 10.5L8.25 14.25L15.5 6.5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>' +
    "</svg>";

  var openRegistry = [];
  var dropdownCounter = 0;

  function showToast(message, variant) {
    var container = document.getElementById("midas-toast-container");
    if (!container || !message) return;
    var el = document.createElement("div");
    el.className =
      "midas-toast" + (variant === "error" ? " midas-toast--error" : "");
    el.setAttribute("role", "status");
    el.textContent = message;
    container.appendChild(el);
    window.setTimeout(function () {
      el.style.opacity = "0";
      el.style.transform = "translateY(4px)";
      window.setTimeout(function () {
        if (el.parentNode) el.parentNode.removeChild(el);
      }, 220);
    }, 3200);
  }

  function positionMenu(trigger, menu) {
    var rect = trigger.getBoundingClientRect();
    var margin = 6;
    menu.style.minWidth = Math.max(rect.width, 132) + "px";
    menu.style.left =
      Math.max(
        8,
        Math.min(rect.left, window.innerWidth - Math.max(rect.width, 132) - 8)
      ) + "px";
    menu.style.top = rect.bottom + margin + "px";

    var menuRect = menu.getBoundingClientRect();
    if (
      menuRect.bottom > window.innerHeight - 12 &&
      rect.top > menuRect.height + margin
    ) {
      menu.style.top = Math.max(8, rect.top - menuRect.height - margin) + "px";
    }
  }

  function closeAllDropdowns(exceptEntry) {
    openRegistry.forEach(function (entry) {
      if (exceptEntry && entry === exceptEntry) return;
      if (typeof entry.close === "function") {
        entry.close(false);
      }
    });
  }

  function pruneDetachedMenus() {
    openRegistry = openRegistry.filter(function (entry) {
      if (!document.body.contains(entry.wrapper)) {
        if (entry.menu.parentNode) entry.menu.parentNode.removeChild(entry.menu);
        return false;
      }
      return true;
    });
  }

  function enhanceSelect(selectEl) {
    if (!selectEl || selectEl.dataset.midasEnhanced === "1") return;
    selectEl.dataset.midasEnhanced = "1";
    dropdownCounter += 1;
    var menuId = "midas-dd-menu-" + dropdownCounter;

    var isCompact =
      selectEl.classList.contains("rounded-lg") ||
      selectEl.dataset.midasSize === "compact";

    var wrapper = document.createElement("div");
    wrapper.className =
      "midas-dropdown" + (isCompact ? " midas-dropdown--compact" : "");
    if (selectEl.classList.contains("col-span-4")) {
      wrapper.classList.add("col-span-4");
    }
    if (selectEl.classList.contains("w-full")) {
      wrapper.classList.add("w-full");
    }

    var trigger = document.createElement("button");
    trigger.type = "button";
    trigger.className = "midas-dropdown-trigger";
    trigger.setAttribute("role", "combobox");
    trigger.setAttribute("aria-haspopup", "listbox");
    trigger.setAttribute("aria-expanded", "false");
    trigger.setAttribute("aria-controls", menuId);

    var labelSpan = document.createElement("span");
    labelSpan.className = "midas-dropdown-label";
    trigger.appendChild(labelSpan);
    trigger.insertAdjacentHTML("beforeend", CHEVRON_SVG);

    var menu = document.createElement("ul");
    menu.id = menuId;
    menu.className = "midas-dropdown-menu hidden";
    menu.setAttribute("role", "listbox");
    menu.setAttribute("tabindex", "-1");
    document.body.appendChild(menu);

    var focusedIndex = -1;

    function getOptionItems() {
      return Array.prototype.slice.call(
        menu.querySelectorAll(".midas-dropdown-option")
      );
    }

    function setFocusedIndex(idx) {
      var items = getOptionItems();
      if (!items.length) {
        focusedIndex = -1;
        trigger.removeAttribute("aria-activedescendant");
        return;
      }
      var safeIdx = ((idx % items.length) + items.length) % items.length;
      focusedIndex = safeIdx;
      items.forEach(function (el, i) {
        el.classList.toggle("is-focused", i === safeIdx);
      });
      var activeEl = items[safeIdx];
      trigger.setAttribute("aria-activedescendant", activeEl.id);
      if (typeof activeEl.scrollIntoView === "function") {
        activeEl.scrollIntoView({ block: "nearest" });
      }
    }

    function closeMenu(restoreFocus) {
      var wasOpen = wrapper.classList.contains("is-open");
      wrapper.classList.remove("is-open");
      menu.classList.add("hidden");
      trigger.setAttribute("aria-expanded", "false");
      trigger.removeAttribute("aria-activedescendant");
      focusedIndex = -1;
      getOptionItems().forEach(function (el) {
        el.classList.remove("is-focused");
      });
      if (restoreFocus && wasOpen) {
        trigger.focus();
      }
    }

    function openMenu() {
      closeAllDropdowns(entry);
      wrapper.classList.add("is-open");
      menu.classList.remove("hidden");
      trigger.setAttribute("aria-expanded", "true");
      positionMenu(trigger, menu);
      var selectedIdx = selectEl.selectedIndex >= 0 ? selectEl.selectedIndex : 0;
      setFocusedIndex(selectedIdx);
    }

    function commitIndex(idx) {
      var opt = selectEl.options[idx];
      if (!opt) {
        closeMenu(true);
        return;
      }
      var changed = selectEl.value !== opt.value;
      selectEl.value = opt.value;
      renderOptions();
      closeMenu(true);
      if (changed) {
        selectEl.dispatchEvent(new Event("change", { bubbles: true }));
      }
    }

    var entry = {
      wrapper: wrapper,
      trigger: trigger,
      menu: menu,
      selectEl: selectEl,
      close: closeMenu,
    };
    openRegistry.push(entry);

    function renderOptions() {
      menu.innerHTML = "";
      var selectedOption =
        selectEl.options[selectEl.selectedIndex] || selectEl.options[0];
      labelSpan.textContent = selectedOption ? selectedOption.text : "";

      Array.prototype.forEach.call(selectEl.options, function (opt, idx) {
        var li = document.createElement("li");
        li.id = menuId + "-opt-" + idx;
        li.className = "midas-dropdown-option";
        li.setAttribute("role", "option");
        li.dataset.value = opt.value;
        li.dataset.index = String(idx);
        var isSelected = opt.value === selectEl.value;
        li.setAttribute("aria-selected", isSelected ? "true" : "false");

        var textSpan = document.createElement("span");
        textSpan.textContent = opt.text;
        li.appendChild(textSpan);
        li.insertAdjacentHTML("beforeend", CHECK_SVG);

        li.addEventListener("mouseenter", function () {
          setFocusedIndex(idx);
        });

        li.addEventListener("click", function (ev) {
          ev.stopPropagation();
          commitIndex(idx);
        });
        menu.appendChild(li);
      });
    }

    trigger.addEventListener("click", function (ev) {
      ev.stopPropagation();
      if (wrapper.classList.contains("is-open")) {
        closeMenu(false);
      } else {
        openMenu();
      }
    });

    trigger.addEventListener("keydown", function (ev) {
      var isOpen = wrapper.classList.contains("is-open");
      var items = getOptionItems();
      if (ev.key === "Escape") {
        if (isOpen) {
          ev.preventDefault();
          closeMenu(true);
        }
        return;
      }
      if (ev.key === "Tab") {
        if (isOpen) {
          closeMenu(false);
        }
        return;
      }
      if (ev.key === "ArrowDown") {
        ev.preventDefault();
        if (!isOpen) {
          openMenu();
        } else if (items.length) {
          setFocusedIndex(focusedIndex + 1);
        }
        return;
      }
      if (ev.key === "ArrowUp") {
        ev.preventDefault();
        if (!isOpen) {
          openMenu();
        } else if (items.length) {
          setFocusedIndex(focusedIndex - 1);
        }
        return;
      }
      if (ev.key === "Home") {
        if (isOpen && items.length) {
          ev.preventDefault();
          setFocusedIndex(0);
        }
        return;
      }
      if (ev.key === "End") {
        if (isOpen && items.length) {
          ev.preventDefault();
          setFocusedIndex(items.length - 1);
        }
        return;
      }
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        if (isOpen) {
          if (focusedIndex >= 0) {
            commitIndex(focusedIndex);
          } else {
            closeMenu(true);
          }
        } else {
          openMenu();
        }
      }
    });

    selectEl.addEventListener("midas:sync", renderOptions);
    selectEl.addEventListener("change", renderOptions);

    selectEl.classList.add("midas-native-select-hidden");
    selectEl.setAttribute("tabindex", "-1");
    selectEl.setAttribute("aria-hidden", "true");
    selectEl.parentNode.insertBefore(wrapper, selectEl.nextSibling);
    wrapper.appendChild(trigger);

    renderOptions();
  }

  function initDropdowns(root) {
    pruneDetachedMenus();
    var scope = root || document;
    scope.querySelectorAll("select").forEach(enhanceSelect);
  }

  function initSidebarBackdrop() {
    var sidebar = document.getElementById("sidebar");
    var backdrop = document.getElementById("sidebar-backdrop");
    var toggleBtn = document.getElementById("sidebar-toggle-btn");
    var closeBtn = document.getElementById("sidebar-close-btn");
    if (!sidebar || !backdrop || !toggleBtn) return;

    function toggleSidebar(forceClose) {
      var isClosed = sidebar.classList.contains("-translate-x-full");
      if (forceClose || !isClosed) {
        sidebar.classList.add("-translate-x-full");
        backdrop.classList.add("hidden");
      } else {
        sidebar.classList.remove("-translate-x-full");
        backdrop.classList.remove("hidden");
      }
    }

    toggleBtn.addEventListener("click", function () {
      toggleSidebar(false);
    });
    if (closeBtn) {
      closeBtn.addEventListener("click", function () {
        toggleSidebar(true);
      });
    }
    backdrop.addEventListener("click", function () {
      toggleSidebar(true);
    });
  }

  document.addEventListener("click", function () {
    closeAllDropdowns();
  });

  window.addEventListener("resize", function () {
    closeAllDropdowns();
  });

  window.addEventListener(
    "scroll",
    function () {
      openRegistry.forEach(function (entry) {
        if (entry.wrapper.classList.contains("is-open")) {
          positionMenu(entry.trigger, entry.menu);
        }
      });
    },
    true
  );

  /* ------------------------------------------------------------------------
     Chiaroscuro ASCII Privacy Mode (Cunho choreography) + Shortcuts + Save Flash
     ------------------------------------------------------------------------ */
  var PRIVACY_RAMP = "·:-=+*%#";
  var PRIVACY_STATIC = "·:=*=:·";
  var PRIVACY_TICK_MS = 240;
  var PRIVACY_SHUTTER_MS = 220;
  var PRIVACY_KEY = "midas_privacy";

  var privacyTimer = null;
  var privacyShutterTimer = null;
  var privacyPhase = 0;

  function isReducedMotion() {
    return (
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches
    );
  }

  function isPrivacyActive() {
    try {
      if (localStorage.getItem(PRIVACY_KEY) === "1") return true;
    } catch (_e) {
      /* ignore storage errors */
    }
    return document.documentElement.classList.contains("pc-privacy");
  }

  function repeatStaticMask(len) {
    var out = "";
    while (out.length < len) {
      out += PRIVACY_STATIC;
    }
    return out.slice(0, len);
  }

  function prepareSensitiveEl(el, idx) {
    if (el.dataset.origText === undefined) {
      el.dataset.origText = el.textContent || "";
    }
    var trimmedLen = Math.max(4, el.dataset.origText.trim().length);
    el.style.minWidth = trimmedLen + "ch";
    el.dataset.privacyReady = "1";
    el.classList.add("pc-privacy-mask");
    el._pcMaskLen = trimmedLen;
    el._pcMaskOffset = (idx + 1) * 0.85;
    if (!el._pcBaseIdx || el._pcBaseIdx.length !== trimmedLen) {
      var base = [];
      for (var k = 0; k < trimmedLen; k++) {
        base.push(1 + ((k * 3 + idx) % (PRIVACY_RAMP.length - 2)));
      }
      el._pcBaseIdx = base;
    }
    return trimmedLen;
  }

  function renderMaskedFrame(el, phase) {
    var len = el._pcMaskLen || Math.max(4, (el.dataset.origText || "").trim().length);
    if (isReducedMotion()) {
      el.textContent = repeatStaticMask(len);
      return;
    }
    var base = el._pcBaseIdx || [];
    var offset = el._pcMaskOffset || 0;
    var html = "";
    for (var k = 0; k < len; k++) {
      var delta = Math.round(Math.sin(phase + k * 0.55 + offset));
      var idx = (base[k] !== undefined ? base[k] : 2) + delta;
      if (idx < 0) idx = 0;
      if (idx >= PRIVACY_RAMP.length) idx = PRIVACY_RAMP.length - 1;
      var cls = delta > 0 ? "pc-privacy-hi" : "pc-privacy-lo";
      html += '<span class="' + cls + '">' + PRIVACY_RAMP.charAt(idx) + "</span>";
    }
    el.innerHTML = html;
  }

  function stopPrivacyLoop() {
    if (privacyTimer !== null) {
      window.clearInterval(privacyTimer);
      privacyTimer = null;
    }
  }

  function startPrivacyLoop() {
    stopPrivacyLoop();
    if (!isPrivacyActive() || isReducedMotion() || document.hidden) return;
    privacyTimer = window.setInterval(function () {
      if (document.hidden || !isPrivacyActive()) {
        stopPrivacyLoop();
        return;
      }
      privacyPhase += 0.35;
      var els = document.querySelectorAll("[data-sensitive]");
      for (var i = 0; i < els.length; i++) {
        renderMaskedFrame(els[i], privacyPhase);
      }
    }, PRIVACY_TICK_MS);
  }

  function syncPrivacyButton(active) {
    var btn = document.getElementById("privacy-toggle");
    if (!btn) return;
    btn.setAttribute("aria-pressed", active ? "true" : "false");
    var icon = btn.querySelector("i");
    if (icon) {
      icon.classList.toggle("mdi-eye-outline", !active);
      icon.classList.toggle("mdi-eye-off-outline", active);
    }
  }

  function applyPrivacyToRoot(root) {
    var active = isPrivacyActive();
    syncPrivacyButton(active);
    if (!active) return;
    document.documentElement.classList.add("pc-privacy");
    var scope = root && root.querySelectorAll ? root : document;
    var els = scope.querySelectorAll("[data-sensitive]");
    for (var i = 0; i < els.length; i++) {
      prepareSensitiveEl(els[i], i);
      renderMaskedFrame(els[i], privacyPhase);
    }
    startPrivacyLoop();
  }

  function runPrivacyShutter(turningOn) {
    if (privacyShutterTimer !== null) {
      window.clearInterval(privacyShutterTimer);
      privacyShutterTimer = null;
    }
    stopPrivacyLoop();
    var els = document.querySelectorAll("[data-sensitive]");
    var reduced = isReducedMotion();

    if (turningOn) {
      document.documentElement.classList.add("pc-privacy");
      syncPrivacyButton(true);
      for (var i = 0; i < els.length; i++) {
        prepareSensitiveEl(els[i], i);
      }
      if (reduced || !els.length) {
        for (var r = 0; r < els.length; r++) {
          renderMaskedFrame(els[r], privacyPhase);
        }
        return;
      }
      var stepOn = 0;
      var totalSteps = 4;
      var stepMs = Math.max(20, Math.round(PRIVACY_SHUTTER_MS / totalSteps));
      privacyShutterTimer = window.setInterval(function () {
        stepOn += 1;
        for (var j = 0; j < els.length; j++) {
          var el = els[j];
          var orig = (el.dataset.origText || "").trim();
          var len = el._pcMaskLen || Math.max(4, orig.length);
          var cut = Math.ceil((stepOn / totalSteps) * len);
          if (stepOn >= totalSteps) {
            renderMaskedFrame(el, privacyPhase);
          } else {
            var maskedPart = repeatStaticMask(len).slice(0, cut);
            var tailPart = orig.slice(cut);
            el.textContent = maskedPart + tailPart;
          }
        }
        if (stepOn >= totalSteps) {
          window.clearInterval(privacyShutterTimer);
          privacyShutterTimer = null;
          startPrivacyLoop();
        }
      }, stepMs);
      return;
    }

    syncPrivacyButton(false);
    if (reduced || !els.length) {
      for (var k = 0; k < els.length; k++) {
        var elem = els[k];
        if (elem.dataset.origText !== undefined) {
          elem.textContent = elem.dataset.origText;
        }
        elem.classList.remove("pc-privacy-mask");
        delete elem.dataset.privacyReady;
        elem.style.minWidth = "";
      }
      document.documentElement.classList.remove("pc-privacy");
      return;
    }

    var stepOff = 0;
    var offSteps = 4;
    var offStepMs = Math.max(20, Math.round(PRIVACY_SHUTTER_MS / offSteps));
    privacyShutterTimer = window.setInterval(function () {
      stepOff += 1;
      for (var j = 0; j < els.length; j++) {
        var el = els[j];
        var orig = el.dataset.origText !== undefined ? el.dataset.origText : "";
        var trimmed = orig.trim();
        var len = el._pcMaskLen || Math.max(4, trimmed.length);
        var cut = Math.ceil((stepOff / offSteps) * len);
        if (stepOff >= offSteps) {
          el.textContent = orig;
          el.classList.remove("pc-privacy-mask");
          delete el.dataset.privacyReady;
          el.style.minWidth = "";
        } else {
          var maskTail = repeatStaticMask(len).slice(cut);
          el.textContent = trimmed.slice(0, cut) + maskTail;
        }
      }
      if (stepOff >= offSteps) {
        window.clearInterval(privacyShutterTimer);
        privacyShutterTimer = null;
        document.documentElement.classList.remove("pc-privacy");
      }
    }, offStepMs);
  }

  function togglePrivacyMode() {
    var next = !isPrivacyActive();
    try {
      localStorage.setItem(PRIVACY_KEY, next ? "1" : "0");
    } catch (_e) {
      /* ignore storage errors */
    }
    runPrivacyShutter(next);
  }

  function initPrivacyControls() {
    var btn = document.getElementById("privacy-toggle");
    if (btn && !btn.dataset.privacyBound) {
      btn.dataset.privacyBound = "1";
      btn.addEventListener("click", function () {
        togglePrivacyMode();
      });
    }
    applyPrivacyToRoot(document);
  }

  function isEditableTarget(target) {
    if (!target || !target.tagName) return false;
    var tag = target.tagName.toUpperCase();
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
    return Boolean(target.isContentEditable);
  }

  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape") {
      var active = document.activeElement;
      if (active && active.classList && active.classList.contains("pc-tip")) {
        active.classList.add("pc-tip-dismissed");
        active.blur();
      }
      var hoveredTips = document.querySelectorAll(".pc-tip:hover");
      for (var t = 0; t < hoveredTips.length; t++) {
        hoveredTips[t].classList.add("pc-tip-dismissed");
      }
      var openTips = document.querySelectorAll(".pc-tip.is-tip-open");
      for (var ot = 0; ot < openTips.length; ot++) {
        openTips[ot].classList.remove("is-tip-open");
      }
      var drawer = document.getElementById("asset-edit-drawer");
      if (drawer && drawer.innerHTML) {
        drawer.innerHTML = "";
      }
      return;
    }
    if (isEditableTarget(ev.target)) return;
    if (
      ev.shiftKey &&
      !ev.ctrlKey &&
      !ev.metaKey &&
      !ev.altKey &&
      (ev.key === "P" || ev.key === "p")
    ) {
      ev.preventDefault();
      togglePrivacyMode();
      return;
    }
    if (ev.key === "/" && !ev.ctrlKey && !ev.metaKey && !ev.altKey) {
      var searchInput = document.getElementById("global-ticker-search");
      if (searchInput) {
        ev.preventDefault();
        searchInput.focus();
        if (typeof searchInput.select === "function") {
          searchInput.select();
        }
      }
    }
  });

  document.addEventListener("visibilitychange", function () {
    if (document.hidden) {
      stopPrivacyLoop();
    } else if (isPrivacyActive()) {
      startPrivacyLoop();
    }
  });

  document.addEventListener("DOMContentLoaded", function () {
    initDropdowns(document);
    initSidebarBackdrop();
    initPrivacyControls();
    initQuickFilters();
    initHtmxProgress();
  });

  document.addEventListener("htmx:afterSwap", function (ev) {
    var target = ev.target || document;
    initDropdowns(target);
    applyPrivacyToRoot(target);
    initQuickFilters();
    if (target && target.id === "asset-edit-drawer") {
      var firstField = target.querySelector(
        "select, input:not([type='hidden']), textarea"
      );
      if (firstField && typeof firstField.focus === "function") {
        firstField.focus();
      }
    }
  });

  document.addEventListener("htmx:oobAfterSwap", function (ev) {
    var target = ev.target || document;
    initDropdowns(target);
    applyPrivacyToRoot(target);
  });

  document.addEventListener("htmx:afterRequest", function (ev) {
    var detail = ev.detail || {};
    if (!detail.successful) return;
    var elt = detail.elt;
    if (!elt || !elt.getAttribute) return;
    var postUrl = elt.getAttribute("hx-post") || "";
    if (elt.getAttribute("hx-swap") !== "none" || postUrl.indexOf("/ativos/") !== 0) {
      return;
    }
    var flashEl = elt;
    if (elt.tagName === "SELECT") {
      var wrapper = elt.closest(".midas-dropdown");
      var trigger = wrapper ? wrapper.querySelector(".midas-dropdown-trigger") : null;
      if (trigger) flashEl = trigger;
    }
    flashEl.classList.add("pc-save-flash");
    window.setTimeout(function () {
      flashEl.classList.remove("pc-save-flash");
    }, 600);
    showToast("Alteração salva", "success");
  });

  document.addEventListener("htmx:beforeSwap", function (ev) {
    var xhr = ev.detail && ev.detail.xhr;
    if (!xhr || xhr.status !== 422) return;
    var elt = ev.detail.elt;
    var drawerBox = elt && elt.closest ? elt.closest("#asset-edit-drawer") : null;
    if (drawerBox) {
      var errSlot = drawerBox.querySelector("#asset-drawer-error");
      if (errSlot) {
        errSlot.innerHTML = xhr.responseText || "";
        errSlot.classList.remove("hidden");
        ev.detail.shouldSwap = false;
        return;
      }
    }
    if (elt && elt.getAttribute && elt.getAttribute("hx-swap") === "none") {
      var tmp = document.createElement("div");
      tmp.innerHTML = xhr.responseText || "";
      showToast(tmp.textContent.trim() || "Valor inválido.", "error");
      ev.detail.shouldSwap = false;
      return;
    }
    ev.detail.shouldSwap = true;
    ev.detail.isError = false;
  });

  document.addEventListener("midas:toast", function (ev) {
    var detail = ev.detail || {};
    showToast(detail.message || "", detail.variant || "success");
  });

  function clampTooltipShift(tipEl) {
    if (!tipEl || !tipEl.getBoundingClientRect) return;
    tipEl.style.setProperty("--pc-tip-shift", "0px");
    var pos = tipEl.getAttribute("data-tip-pos") || "";
    if (pos === "left" || pos === "right") return;
    var rect = tipEl.getBoundingClientRect();
    var vw = window.innerWidth || document.documentElement.clientWidth || 390;
    var halfW = Math.min(240, vw - 24) / 2;
    var center = rect.left + rect.width / 2;
    var shift = 0;
    if (center - halfW < 12) {
      shift = 12 - (center - halfW);
    } else if (center + halfW > vw - 12) {
      shift = (vw - 12) - (center + halfW);
    }
    tipEl.style.setProperty("--pc-tip-shift", Math.round(shift) + "px");
  }

  function closeAllTouchTips(exceptEl) {
    var openTips = document.querySelectorAll(".pc-tip.is-tip-open");
    for (var i = 0; i < openTips.length; i++) {
      if (openTips[i] !== exceptEl) {
        openTips[i].classList.remove("is-tip-open");
      }
    }
  }

  document.addEventListener(
    "mouseenter",
    function (ev) {
      var target = ev.target;
      if (target && target.closest) {
        var tipEl = target.closest(".pc-tip[data-tip]");
        if (tipEl) clampTooltipShift(tipEl);
      }
    },
    true
  );

  document.addEventListener(
    "focusin",
    function (ev) {
      var target = ev.target;
      if (target && target.closest) {
        var tipEl = target.closest(".pc-tip[data-tip]");
        if (tipEl) clampTooltipShift(tipEl);
      }
    },
    true
  );

  document.addEventListener("click", function (ev) {
    var tipEl = ev.target && ev.target.closest ? ev.target.closest(".pc-tip[data-tip]") : null;
    if (!tipEl) {
      closeAllTouchTips(null);
      return;
    }
    var isTouchLike =
      window.matchMedia &&
      (window.matchMedia("(hover: none)").matches || window.innerWidth < 768);
    if (!isTouchLike) return;
    var wasOpen = tipEl.classList.contains("is-tip-open");
    closeAllTouchTips(tipEl);
    if (wasOpen) {
      tipEl.classList.remove("is-tip-open");
    } else {
      clampTooltipShift(tipEl);
      tipEl.classList.add("is-tip-open");
    }
  });

  document.addEventListener(
    "mouseleave",
    function (ev) {
      var el = ev.target;
      if (el && el.classList && el.classList.contains("pc-tip-dismissed")) {
        el.classList.remove("pc-tip-dismissed");
      }
    },
    true
  );

  document.addEventListener(
    "blur",
    function (ev) {
      var el = ev.target;
      if (el && el.classList && el.classList.contains("pc-tip-dismissed")) {
        el.classList.remove("pc-tip-dismissed");
      }
    },
    true
  );

  /* ------------------------------------------------------------------------
     Quick Client-Side Table Filters (/estatisticas & /valuation)
     ------------------------------------------------------------------------ */
  function initQuickFilters() {
    var bars = document.querySelectorAll("[data-quick-bar]");
    for (var i = 0; i < bars.length; i++) {
      (function (bar) {
        var scope = bar.getAttribute("data-quick-bar");
        if (!scope || bar.dataset.quickBound) return;
        bar.dataset.quickBound = "1";
        var textEl = bar.querySelector('[data-quick-text="' + scope + '"]');
        var classEl = bar.querySelector('[data-quick-class="' + scope + '"]');
        var statusEl = bar.querySelector('[data-quick-status="' + scope + '"]');
        var countEl = bar.querySelector('[data-quick-count="' + scope + '"]');

        function apply() {
          var q = textEl ? textEl.value.trim().toLowerCase() : "";
          var cls = classEl ? classEl.value : "";
          var st = statusEl ? statusEl.value : "";
          var rows = document.querySelectorAll('[data-filter-row="' + scope + '"]');
          var totalKeys = {};
          var totalKeyCount = 0;
          var visibleKeys = {};
          var visible = 0;
          var hasKeys = false;
          for (var r = 0; r < rows.length; r++) {
            var row = rows[r];
            var fKey = row.getAttribute("data-filter-key");
            if (fKey) {
              hasKeys = true;
              if (!totalKeys[fKey]) {
                totalKeys[fKey] = true;
                totalKeyCount += 1;
              }
            }
            var hay = (row.getAttribute("data-search") || "").toLowerCase();
            var rCls = row.getAttribute("data-class") || "";
            var rSt = row.getAttribute("data-status") || "";
            var ok =
              (!q || hay.indexOf(q) !== -1) &&
              (!cls || rCls === cls) &&
              (!st || rSt === st);
            row.classList.toggle("hidden", !ok);
            if (ok) {
              if (fKey) {
                if (!visibleKeys[fKey]) {
                  visibleKeys[fKey] = true;
                  visible += 1;
                }
              } else {
                visible += 1;
              }
            }
          }
          var totalCount = hasKeys ? totalKeyCount : rows.length;
          var groups = document.querySelectorAll('[data-quick-group="' + scope + '"]');
          for (var g = 0; g < groups.length; g++) {
            var grp = groups[g];
            var anyVis = grp.querySelector(
              '[data-filter-row="' + scope + '"]:not(.hidden)'
            );
            grp.classList.toggle("hidden", !anyVis);
          }
          if (countEl) {
            countEl.textContent = visible + " / " + totalCount + " visíveis";
          }
        }

        if (textEl) textEl.addEventListener("input", apply);
        if (classEl) classEl.addEventListener("change", apply);
        if (statusEl) statusEl.addEventListener("change", apply);
        apply();
      })(bars[i]);
    }
  }

  /* ------------------------------------------------------------------------
     Linear 2px Top HTMX Progress Indicator
     ------------------------------------------------------------------------ */
  function initHtmxProgress() {
    var bar = document.getElementById("htmx-progress");
    if (!bar) return;
    var inflight = 0;
    var resetTimer = null;

    function start() {
      inflight += 1;
      if (resetTimer !== null) {
        window.clearTimeout(resetTimer);
        resetTimer = null;
      }
      bar.classList.remove("is-done");
      bar.classList.add("is-loading");
    }

    function finish() {
      inflight = Math.max(0, inflight - 1);
      if (inflight > 0) return;
      bar.classList.remove("is-loading");
      bar.classList.add("is-done");
      resetTimer = window.setTimeout(function () {
        bar.classList.remove("is-done");
        resetTimer = null;
      }, 340);
    }

    document.addEventListener("htmx:beforeRequest", start);
    document.addEventListener("htmx:afterRequest", finish);
    document.addEventListener("htmx:responseError", finish);
    document.addEventListener("htmx:sendError", finish);
  }

  window.midasCloseAssetDrawer = function () {
    var drawer = document.getElementById("asset-edit-drawer");
    if (drawer) drawer.innerHTML = "";
  };
})();
