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
    menu.style.left = Math.max(8, Math.min(rect.left, window.innerWidth - Math.max(rect.width, 132) - 8)) + "px";
    menu.style.top = rect.bottom + margin + "px";

    var menuRect = menu.getBoundingClientRect();
    if (menuRect.bottom > window.innerHeight - 12 && rect.top > menuRect.height + margin) {
      menu.style.top = Math.max(8, rect.top - menuRect.height - margin) + "px";
    }
  }

  function closeAllDropdowns(exceptEntry) {
    openRegistry.forEach(function (entry) {
      if (exceptEntry && entry === exceptEntry) return;
      entry.wrapper.classList.remove("is-open");
      entry.trigger.setAttribute("aria-expanded", "false");
      entry.menu.classList.add("hidden");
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
    wrapper.className = "midas-dropdown" + (isCompact ? " midas-dropdown--compact" : "");
    if (selectEl.classList.contains("col-span-4")) {
      wrapper.classList.add("col-span-4");
    }

    var trigger = document.createElement("button");
    trigger.type = "button";
    trigger.className = "midas-dropdown-trigger";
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
    document.body.appendChild(menu);

    var entry = { wrapper: wrapper, trigger: trigger, menu: menu, selectEl: selectEl };
    openRegistry.push(entry);

    function renderOptions() {
      menu.innerHTML = "";
      var selectedOption =
        selectEl.options[selectEl.selectedIndex] || selectEl.options[0];
      labelSpan.textContent = selectedOption ? selectedOption.text : "";

      Array.prototype.forEach.call(selectEl.options, function (opt, idx) {
        var li = document.createElement("li");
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

        li.addEventListener("click", function (ev) {
          ev.stopPropagation();
          var changed = selectEl.value !== opt.value;
          selectEl.value = opt.value;
          renderOptions();
          closeAllDropdowns();
          trigger.focus();
          if (changed) {
            selectEl.dispatchEvent(new Event("change", { bubbles: true }));
          }
        });
        menu.appendChild(li);
      });
    }

    trigger.addEventListener("click", function (ev) {
      ev.stopPropagation();
      var willOpen = !wrapper.classList.contains("is-open");
      closeAllDropdowns(entry);
      if (willOpen) {
        wrapper.classList.add("is-open");
        menu.classList.remove("hidden");
        trigger.setAttribute("aria-expanded", "true");
        positionMenu(trigger, menu);
      } else {
        closeAllDropdowns();
      }
    });

    trigger.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") {
        closeAllDropdowns();
      } else if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
        ev.preventDefault();
        if (!wrapper.classList.contains("is-open")) {
          closeAllDropdowns(entry);
          wrapper.classList.add("is-open");
          menu.classList.remove("hidden");
          trigger.setAttribute("aria-expanded", "true");
          positionMenu(trigger, menu);
        }
        var items = Array.prototype.slice.call(
          menu.querySelectorAll(".midas-dropdown-option")
        );
        if (!items.length) return;
        var current = items.findIndex(function (el) {
          return el.getAttribute("aria-selected") === "true";
        });
        var next =
          ev.key === "ArrowDown"
            ? (current + 1) % items.length
            : (current - 1 + items.length) % items.length;
        items[next].click();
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

  document.addEventListener("DOMContentLoaded", function () {
    initDropdowns(document);
    initSidebarBackdrop();
  });

  document.addEventListener("htmx:afterSwap", function (ev) {
    initDropdowns(ev.target || document);
  });

  document.addEventListener("htmx:beforeSwap", function (ev) {
    var xhr = ev.detail && ev.detail.xhr;
    if (!xhr || xhr.status !== 422) return;
    var elt = ev.detail.elt;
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
})();
