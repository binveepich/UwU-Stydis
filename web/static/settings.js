/* ==========================================================================
   STYDIS CONTROL CENTER - INTEGRATED SCHEMA-DRIVEN SETTINGS EDITOR
   Vanilla ES6+ - Zero External Dependencies - Strict Security (XSS-Safe)
   ========================================================================== */
(function () {
  "use strict";

  var isDesktop = document.body.hasAttribute("data-desktop");

  var $ = function (id) {
    return document.getElementById(id);
  };

  // Fades come from app.js (window.StydisApp, p21); a plain hidden toggle when app.js is not there
  function setShown(el, show) {
    var fx = window.StydisApp;
    if (!el) return;
    if (fx && typeof fx.showFx === "function") {
      fx.showFx(el, show);
    } else {
      el.hidden = !show;
    }
  }

  function playFx(el, cls) {
    var fx = window.StydisApp;
    if (el && fx && typeof fx.restartFx === "function" && typeof fx.motionOn === "function" && fx.motionOn()) {
      fx.restartFx(el, cls);
    }
  }

  // The rows come in once. Without the class, a later rebuild of the form does not play them again.
  var enterTimer = 0;
  function enterForm() {
    var form = $("settingsForm");
    playFx(form, "fx-in");
    clearTimeout(enterTimer);
    enterTimer = setTimeout(function () { form.classList.remove("fx-in"); }, 1100);
  }

  // Registry of controls: key -> { meta, ctl, errEl, rowEl, originalValue }
  var controls = {};
  var loadedSections = [];
  var dirtyCount = 0;
  var isLoaded = false;
  var isLoading = false;
  var activeCategory = "basic";
  var activeSearchText = "";

  // Dashboard password (p17): kept for this browser session only; asked for only when the server answers 401
  var PW_STORAGE_KEY = "stydis.dashboardPassword";
  var dashPassword = readStoredPassword();
  var pendingRetry = null;   // repeats the POST that the server refused with 401

  // Pages of the settings list -> schema sections. A section named nowhere here is shown under "system".
  var CATEGORY_MAP = {
    basic: ["General"],
    sleep: ["Sleep", "Deep Sleep"],
    gems: ["Gems", "Weapons"],
    auto: ["Pray", "Boss", "Sell", "Chat Experience"],
    notify: ["Webhook"],
    system: ["Dashboard", "Log", "CLI"]
  };

  var MOTION_WORDS = "giao diện hiệu ứng chuyển động animation mượt tự động đầy đủ nhẹ máy yếu máy khỏe tiết kiệm pin";

  // The switch that turns a whole section on: its other rows are dimmed while it is off
  var MASTER_KEYS = ["sleep.enabled", "deep_sleep.enabled", "gems.enabled", "pray.enabled", "sell.enable",
    "chat_exp.enabled", "boss", "dashboard.enabled"];

  // Vietnamese labels and help (settings-text.js); the schema's English text is the fallback
  var TEXT = window.StydisSettingsText || { sections: {}, keys: {}, options: {} };

  function sectionName(name) {
    return TEXT.sections[name] || name;
  }

  function keyText(meta) {
    return TEXT.keys[meta.key] || [meta.label, meta.help];
  }

  function optionText(meta, value) {
    return (TEXT.options[meta.key] || {})[value] || value;
  }

  function categoryOf(section) {
    var found = Object.keys(CATEGORY_MAP).filter(function (c) { return CATEGORY_MAP[c].indexOf(section) >= 0; });
    return found[0] || "system";
  }

  // "chăm sóc" and "cham soc" both match
  function plain(text) {
    return String(text || "").toLowerCase().normalize("NFD").replace(/[\u0300-\u036f]/g, "").replace(/đ/g, "d");
  }

  function icon(name) {
    var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    var use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    svg.setAttribute("class", "ico");
    svg.setAttribute("aria-hidden", "true");
    use.setAttribute("href", "#ico-" + name);
    svg.appendChild(use);
    return svg;
  }

  function isSeconds(meta) {
    return /seconds$/.test(meta.key);
  }

  // 5400 -> "1 giờ 30 phút"
  function humanSeconds(sec) {
    var h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), rest = Math.round(sec % 60);
    var parts = [];
    if (h) parts.push(h + " giờ");
    if (m) parts.push(m + " phút");
    if (rest || !parts.length) parts.push(rest + " giây");
    return parts.join(" ");
  }

  // The line under a duration field; empty when the number already reads well
  function humanValue(meta, value) {
    if (!isSeconds(meta)) return "";
    if (Array.isArray(value)) {
      if (value.some(isNaN) || value[0] > value[1] || value[1] < 60) return "";
      return "Từ " + humanSeconds(value[0]) + " đến " + humanSeconds(value[1]);
    }
    if (value === 0 && meta.key === "auto_stop_seconds") return "Đang tắt";
    return value >= 60 ? "Bằng " + humanSeconds(value) : "";
  }

  function withUnit(input, meta) {
    if (!isSeconds(meta)) return input;
    var wrap = el("span", "with-unit");
    wrap.appendChild(input);
    wrap.appendChild(el("span", null, "giây"));
    return wrap;
  }

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function same(a, b) {
    return JSON.stringify(a) === JSON.stringify(b);
  }

  // ==========================================================================
  // ACCURATE HOT-RELOAD VS. RESTART CLASSIFICATION
  // ==========================================================================
  function isHotReloadKey(meta) {
    var k = meta.key;

    // Explicit Hot-Reload runtime overrides per system behavior
    if (
      k === "boss" ||
      k === "boss_join_chance_percent" ||
      k === "gems.kinds" ||
      k === "gems.tier_order" ||
      k === "gems.special_enabled" ||
      k.indexOf("chat_exp.") === 0
    ) {
      return true;
    }

    // Explicit Restart-Only keys
    if (
      k === "auto_stop_seconds" ||
      k.indexOf("cooldowns.") === 0 ||
      k.indexOf("cli.") === 0 ||
      k.indexOf("deep_sleep.") === 0 ||
      k.indexOf("dashboard.") === 0 ||
      k === "log.max_files" ||
      k === "gems.enabled" ||
      k === "weapons.enabled"
    ) {
      return false;
    }

    // Default to API hot_reload schema flag
    return Boolean(meta.hot_reload);
  }

  // ==========================================================================
  // SMART INPUT CONTROLS FACTORY
  // ==========================================================================
  function makeControl(meta, value) {
    var input;

    // 1. Boolean Toggle Switch
    if (meta.type === "bool") {
      var switchLabel = el("label", "switch");
      input = el("input");
      input.type = "checkbox";
      input.checked = value === true;
      var slider = el("span", "slider");
      switchLabel.appendChild(input);
      switchLabel.appendChild(slider);

      return {
        node: switchLabel,
        input: input,
        read: function () {
          return input.checked;
        },
        reset: function (val) {
          input.checked = val === true;
        },
        error: function () {
          return null;
        }
      };
    }

    // 2. Select: YES / NO -> Animated Toggle Switch
    if (meta.type === "select" && Array.isArray(meta.options) &&
        meta.options.length === 2 && meta.options.indexOf("YES") >= 0 && meta.options.indexOf("NO") >= 0) {
      var ynSwitchLabel = el("label", "switch");
      input = el("input");
      input.type = "checkbox";
      input.checked = (value === "YES");
      var ynSlider = el("span", "slider");
      ynSwitchLabel.appendChild(input);
      ynSwitchLabel.appendChild(ynSlider);

      return {
        node: ynSwitchLabel,
        input: input,
        read: function () {
          return input.checked ? "YES" : "NO";
        },
        reset: function (val) {
          input.checked = (val === "YES");
        },
        error: function () {
          return null;
        }
      };
    }

    // 3. Select: one button per option
    if (meta.type === "select") {
      input = el("input");
      input.type = "hidden";
      input.value = String(value);
      var seg = el("div", "seg");
      seg.setAttribute("role", "group");
      seg.appendChild(input);
      var paintSeg = function () {
        seg.querySelectorAll(".seg-opt").forEach(function (b) {
          b.classList.toggle("active", b.value === input.value);
          b.setAttribute("aria-pressed", b.value === input.value ? "true" : "false");
        });
      };
      (meta.options || []).forEach(function (optVal) {
        var opt = el("button", "seg-opt", optionText(meta, optVal));
        opt.type = "button";
        opt.value = optVal;
        opt.addEventListener("click", function () {
          input.value = optVal;
          paintSeg();
          input.dispatchEvent(new Event("input", { bubbles: true }));
        });
        seg.appendChild(opt);
      });
      paintSeg();
      if (window.StydisMotion) window.StydisMotion.marker(seg);

      return {
        node: seg,
        input: input,
        read: function () {
          return input.value;
        },
        reset: function (val) {
          input.value = String(val);
          paintSeg();
        },
        error: function () {
          return null;
        }
      };
    }

    // 4. List: Pair of Integers [min, max] -> Side-by-Side Min/Max Inputs
    if (meta.type === "list" && meta.item_type === "int" && meta.length === 2) {
      var rangeGroup = el("div", "range-group");
      var arrVal = Array.isArray(value) && value.length === 2 ? value : [meta.min || 0, meta.max || 100];

      var minItem = el("div", "range-item");
      minItem.appendChild(el("small", null, "Ít nhất"));
      var inputMin = el("input", "field");
      inputMin.type = "number";
      inputMin.step = "1";
      if (meta.min !== undefined) inputMin.min = String(meta.min);
      if (meta.max !== undefined) inputMin.max = String(meta.max);
      inputMin.value = String(arrVal[0]);
      inputMin.setAttribute("aria-label", keyText(meta)[0] + ", ít nhất");
      minItem.appendChild(withUnit(inputMin, meta));

      var maxItem = el("div", "range-item");
      maxItem.appendChild(el("small", null, "Nhiều nhất"));
      var inputMax = el("input", "field");
      inputMax.type = "number";
      inputMax.step = "1";
      if (meta.min !== undefined) inputMax.min = String(meta.min);
      if (meta.max !== undefined) inputMax.max = String(meta.max);
      inputMax.value = String(arrVal[1]);
      inputMax.setAttribute("aria-label", keyText(meta)[0] + ", nhiều nhất");
      maxItem.appendChild(withUnit(inputMax, meta));

      rangeGroup.appendChild(minItem);
      rangeGroup.appendChild(maxItem);

      return {
        node: rangeGroup,
        input: inputMin, // primary input for event binding
        extraInput: inputMax,
        read: function () {
          var v1 = parseInt(inputMin.value, 10);
          var v2 = parseInt(inputMax.value, 10);
          return [isNaN(v1) ? NaN : v1, isNaN(v2) ? NaN : v2];
        },
        reset: function (val) {
          if (Array.isArray(val) && val.length === 2) {
            inputMin.value = String(val[0]);
            inputMax.value = String(val[1]);
          }
        },
        error: function () {
          var v1 = parseInt(inputMin.value, 10);
          var v2 = parseInt(inputMax.value, 10);
          if (isNaN(v1) || isNaN(v2)) return "Hãy nhập hai số nguyên";
          if (meta.min !== undefined && (v1 < meta.min || v2 < meta.min)) return "Nhỏ nhất là " + meta.min;
          if (meta.max !== undefined && (v1 > meta.max || v2 > meta.max)) return "Lớn nhất là " + meta.max;
          if (meta.ordered && v1 > v2) return "Số ít nhất phải nhỏ hơn số nhiều nhất";
          return null;
        }
      };
    }

    // 5. List: Options Set (gems.kinds, chat_exp.types) -> Multi-Select Tag Chips
    if (meta.type === "list" && Array.isArray(meta.options) && meta.options.length > 0) {
      var chipsWrap = el("div", "tag-chips-wrap");
      var selectedSet = new Set(Array.isArray(value) ? value : []);
      var dummyInput = el("input");
      dummyInput.type = "hidden";
      chipsWrap.appendChild(dummyInput);

      meta.options.forEach(function (optName) {
        var isSelected = selectedSet.has(optName);
        var chip = el("button", "tag-toggle-chip" + (isSelected ? " selected" : ""));
        chip.value = optName;
        chip.setAttribute("aria-pressed", isSelected ? "true" : "false");
        chip.appendChild(icon("check"));
        chip.appendChild(document.createTextNode(optionText(meta, optName)));
        chip.type = "button";
        chip.addEventListener("click", function (ev) {
          ev.preventDefault();
          if (selectedSet.has(optName)) {
            selectedSet.delete(optName);
            chip.classList.remove("selected");
          } else {
            selectedSet.add(optName);
            chip.classList.add("selected");
          }
          chip.setAttribute("aria-pressed", selectedSet.has(optName) ? "true" : "false");
          dummyInput.dispatchEvent(new Event("input", { bubbles: true }));
        });
        chipsWrap.appendChild(chip);
      });

      return {
        node: chipsWrap,
        input: dummyInput,
        read: function () {
          return Array.from(selectedSet);
        },
        reset: function (val) {
          selectedSet = new Set(Array.isArray(val) ? val : []);
          var buttons = chipsWrap.querySelectorAll(".tag-toggle-chip");
          buttons.forEach(function (b) {
            b.classList.toggle("selected", selectedSet.has(b.value));
            b.setAttribute("aria-pressed", selectedSet.has(b.value) ? "true" : "false");
          });
        },
        error: function () {
          return null;
        }
      };
    }

    // 6a. Percent: slider with its value
    if (meta.type === "int" && /percent$/.test(meta.key)) {
      var sliderRow = el("div", "slider-row");
      input = el("input");
      input.type = "range";
      input.min = String(meta.min);
      input.max = String(meta.max);
      input.value = String(value);
      var out = el("output", null, value + "%");
      input.addEventListener("input", function () { out.textContent = input.value + "%"; });
      sliderRow.appendChild(input);
      sliderRow.appendChild(out);
      return {
        node: sliderRow,
        input: input,
        read: function () { return Number(input.value); },
        reset: function (val) {
          input.value = String(val);
          out.textContent = val + "%";
        },
        error: function () { return null; }
      };
    }

    // 6b. Numbers: Int / Float
    if (meta.type === "int" || meta.type === "float") {
      input = el("input", "field");
      input.type = "number";
      input.step = meta.type === "int" ? "1" : "any";
      if (meta.min !== undefined) input.min = String(meta.min);
      if (meta.max !== undefined) input.max = String(meta.max);
      input.value = (value === null || value === undefined) ? "" : String(value);

      return {
        node: withUnit(input, meta),
        input: input,
        read: function () {
          return input.value === "" ? NaN : Number(input.value);
        },
        reset: function (val) {
          input.value = (val === null || val === undefined) ? "" : String(val);
        },
        error: function () {
          var n = Number(input.value);
          if (input.value === "" || isNaN(n)) return "Hãy nhập một số";
          if (meta.type === "int" && !Number.isInteger(n)) return "Hãy nhập số nguyên";
          if (meta.min !== undefined && n < meta.min) return "Nhỏ nhất là " + meta.min;
          if (meta.max !== undefined && n > meta.max) return "Lớn nhất là " + meta.max;
          return null;
        }
      };
    }

    // 7. Text: String
    if (meta.type === "string") {
      input = el("input", "field");
      input.type = "text";
      if (meta.max_length) input.maxLength = meta.max_length;
      input.value = (value === null || value === undefined) ? "" : String(value);

      return {
        node: input,
        input: input,
        read: function () {
          return input.value;
        },
        reset: function (val) {
          input.value = (val === null || val === undefined) ? "" : String(val);
        },
        error: function () {
          var v = input.value;
          if (meta.validator === "prefix" && (v.trim() === "" || v !== v.replace(/^\s+/, ""))) {
            return "Tiền tố không được để trống hoặc bắt đầu bằng dấu cách";
          }
          if (meta.validator === "ipv4_or_empty" && v.trim() !== "") {
            var parts = v.trim().split(".");
            if (parts.length !== 4 || parts.some(function (p) {
              var n = parseInt(p, 10);
              return isNaN(n) || n < 0 || n > 255 || String(n) !== p;
            })) {
              return "Hãy nhập địa chỉ dạng 192.168.1.100 hoặc để trống";
            }
          }
          return null;
        }
      };
    }

    // 8. Fallback: Generic Input
    input = el("input", "field");
    input.value = String(value);
    return {
      node: input,
      input: input,
      read: function () {
        return input.value;
      },
      reset: function (val) {
        input.value = String(val);
      },
      error: function () {
        return null;
      }
    };
  }

  // ==========================================================================
  // TOAST NOTIFICATIONS
  // ==========================================================================
  var toastTimer = null;
  function toast(message, kind) {
    var box = $("toast");
    if (!box) return;
    box.textContent = message;
    box.className = "toast " + (kind || "info");
    setShown(box, true);
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      setShown(box, false);
    }, 4500);
  }

  // ==========================================================================
  // DIRTY CHANGE TRACKING & SAVE BAR
  // ==========================================================================
  function updateDirty() {
    dirtyCount = 0;
    var keys = Object.keys(controls);

    keys.forEach(function (k) {
      var item = controls[k];
      var isChanged = !same(item.ctl.read(), item.originalValue);
      item.rowEl.classList.toggle("changed", isChanged);
      if (isChanged) dirtyCount++;
      item.humanEl.textContent = humanValue(item.meta, item.ctl.read());
    });

    loadedSections.forEach(function (sec) {
      var master = sec.keys.filter(function (meta) { return MASTER_KEYS.indexOf(meta.key) >= 0; })[0];
      if (!master) return;
      var value = controls[master.key].ctl.read();
      var off = value === false || value === "NO";
      sec.keys.forEach(function (meta) {
        controls[meta.key].rowEl.classList.toggle("inactive", off && meta !== master);
      });
    });

    var savebar = $("savebar");
    var dirtyLabel = $("dirtyCount");
    var btnSave = $("btnSave");

    if (dirtyLabel) {
      dirtyLabel.textContent = dirtyCount === 0 ? "Chưa có thay đổi" : dirtyCount + " thay đổi chưa lưu";
    }

    if (btnSave) {
      btnSave.disabled = (dirtyCount === 0);
    }

    setShown(savebar, dirtyCount > 0);
  }

  function showFieldErrors() {
    var hasErrors = false;
    Object.keys(controls).forEach(function (k) {
      var item = controls[k];
      var isChanged = !same(item.ctl.read(), item.originalValue);
      var err = isChanged ? item.ctl.error() : null;
      if (err) {
        item.errEl.textContent = err;
        item.errEl.hidden = false;
        hasErrors = true;
      } else {
        item.errEl.textContent = "";
        item.errEl.hidden = true;
      }
    });
    return hasErrors;
  }

  // ==========================================================================
  // CATEGORY & SEARCH FILTERING
  // ==========================================================================
  // A search looks through every page of settings, in Vietnamese (with or without accents) and by key
  function applyFilters() {
    var query = plain(activeSearchText);
    var shown = 0;

    loadedSections.forEach(function (sec) {
      var secMatch = query ? true : categoryOf(sec.section) === activeCategory;
      var matchedRowsCount = 0;
      sec.keys.forEach(function (meta) {
        var item = controls[meta.key];
        var words = [sectionName(sec.section), sec.section, meta.key, meta.label].concat(keyText(meta)).join(" ");
        var rowVisible = secMatch && (!query || plain(words).indexOf(query) >= 0);
        item.rowEl.hidden = !rowVisible;
        if (rowVisible) item.rowEl.style.setProperty("--i", Math.min(shown + matchedRowsCount, 12));
        if (rowVisible) matchedRowsCount++;
      });
      sec.cardEl.hidden = matchedRowsCount === 0;
      shown += matchedRowsCount;
    });

    // The motion choice belongs to this browser, not to settings.json, so it is a page of its own
    var panel = $("motion-panel");
    if (panel) {
      panel.hidden = query ? plain(MOTION_WORDS).indexOf(query) < 0 : activeCategory !== "look";
      if (!panel.hidden) shown++;
    }

    var empty = $("settings-empty");
    if (empty) empty.hidden = !loadedSections.length || shown > 0;
    var nav = $("category-nav");
    if (nav) nav.querySelectorAll(".cat-pill").forEach(function (pill) {
      var on = !query && pill.getAttribute("data-category") === activeCategory;
      pill.classList.toggle("active", on);
      pill.setAttribute("aria-pressed", on ? "true" : "false");
    });
  }

  // ==========================================================================
  // SCHEMA FORM RENDERING
  // ==========================================================================
  function render(sections, animateIn) {
    var form = $("settingsForm");
    if (!form) return;

    form.textContent = "";
    controls = {};
    loadedSections = [];

    sections.forEach(function (sec) {
      var card = el("section", "card settings-card");
      var head = el("div", "card-head");
      head.appendChild(el("h2", null, sectionName(sec.section)));
      var btnReset = el("button", "link-btn");
      btnReset.type = "button";
      btnReset.appendChild(icon("rotate-ccw"));
      btnReset.appendChild(document.createTextNode("\u00a0Về mặc định"));
      btnReset.addEventListener("click", function () {
        resetSection(sec);
      });
      head.appendChild(btnReset);
      card.appendChild(head);

      sec.keys.forEach(function (meta) {
        var text = keyText(meta);
        var ctl = makeControl(meta, meta.value);
        var isSwitch = ctl.node.classList.contains("switch");
        var row = el("div", "setting-row" + (isSwitch ? " is-switch" : ""));
        var labelCol = el("div");
        labelCol.appendChild(el("span", "setting-title", text[0]));
        if (text[1]) labelCol.appendChild(el("p", "setting-help", text[1]));
        labelCol.appendChild(el("div", "setting-key", meta.key));

        // Most settings apply at once, so only the exceptions carry a note
        if (!document.body.hasAttribute("data-preview") && !isHotReloadKey(meta)) {
          var note = el("div", "restart-note");
          note.appendChild(icon("refresh-cw"));
          note.appendChild(document.createTextNode(isDesktop ? "Có hiệu lực từ lần bấm Chạy sau" : "Có hiệu lực sau khi khởi động lại"));
          labelCol.appendChild(note);
        }

        var fieldCol = el("div");
        fieldCol.appendChild(ctl.node);
        if (ctl.input.type === "hidden") {
          ctl.node.setAttribute("role", "group");
          ctl.node.setAttribute("aria-label", text[0]);
        } else if (!ctl.extraInput) {
          ctl.input.setAttribute("aria-label", text[0]);
        }
        var humanEl = el("div", "human");
        fieldCol.appendChild(humanEl);

        var errEl = el("div", "field-error");
        errEl.hidden = true;
        fieldCol.appendChild(errEl);

        row.appendChild(labelCol);
        row.appendChild(fieldCol);
        card.appendChild(row);

        var regItem = {
          meta: meta,
          ctl: ctl,
          errEl: errEl,
          humanEl: humanEl,
          rowEl: row,
          originalValue: ctl.read()
        };
        controls[meta.key] = regItem;

        // Change listener
        var triggerInput = ctl.input;
        var eventType = (meta.type === "bool" || (meta.type === "select" && ctl.node.tagName === "LABEL")) ? "change" : "input";
        triggerInput.addEventListener(eventType, function () {
          errEl.hidden = true;
          updateDirty();
        });

        if (ctl.extraInput) {
          ctl.extraInput.addEventListener("input", function () {
            errEl.hidden = true;
            updateDirty();
          });
        }
      });

      sec.cardEl = card;
      loadedSections.push(sec);
      form.appendChild(card);
    });

    applyFilters();
    updateDirty();
    if (animateIn) enterForm();
  }

  // ==========================================================================
  // DASHBOARD PASSWORD (p17)
  // ==========================================================================
  function readStoredPassword() {
    try {
      return window.sessionStorage.getItem(PW_STORAGE_KEY) || "";
    } catch (e) {
      return "";
    }
  }

  // Keeps the password in memory and, when the browser allows it, for this session only (never localStorage)
  function rememberPassword(value) {
    dashPassword = value;
    try {
      if (value) {
        window.sessionStorage.setItem(PW_STORAGE_KEY, value);
      } else {
        window.sessionStorage.removeItem(PW_STORAGE_KEY);
      }
    } catch (e) {
      // storage blocked: the password stays in memory for this page only
    }
  }

  function postHeaders() {
    var headers = { "Content-Type": "application/json" };
    if (dashPassword) headers["X-Dashboard-Password"] = dashPassword;
    return headers;
  }

  // Shows the password box. `retry` repeats the refused save; `wrong` = a password was sent and refused.
  function askPassword(retry, wrong) {
    var box = $("pwPrompt");
    if (!box) {
      toast("Cần mật khẩu dashboard để đổi cài đặt", "error");
      return;
    }
    pendingRetry = retry;
    var err = $("pwError");
    if (err) {
      err.textContent = wrong ? "Mật khẩu chưa đúng. Hãy thử lại." : "";
      err.hidden = !wrong;
    }
    var input = $("pwInput");
    if (input) input.value = "";
    setShown(box, true);
    if (input) input.focus();
  }

  function closePasswordBox() {
    var box = $("pwPrompt");
    if (box) setShown(box, false);
    pendingRetry = null;
  }

  // ==========================================================================
  // SERVER API OPERATIONS (POST /api/settings)
  // ==========================================================================
  function post(payload, okMessage) {
    return fetch("/api/settings", {
      method: "POST",
      headers: postHeaders(),
      body: JSON.stringify(payload),
      cache: "no-store"
    })
      .then(function (r) {
        return r.json().then(
          function (body) { return { status: r.status, body: body }; },
          function () { return { status: r.status, body: { ok: false, errors: ["HTTP " + r.status] } }; }
        );
      })
      .then(function (res) {
        if (res.status === 401 && res.body.login_required) {
          window.location.assign("/login");
          return null;
        }
        if (res.status === 401) {
          // p17: a password is set and missing or wrong: ask for it, then repeat this save (nothing is lost)
          var wasSent = dashPassword !== "";
          rememberPassword("");
          askPassword(function () { return post(payload, okMessage); }, wasSent);
          return null;
        }
        if (res.body && res.body.ok) {
          var restart = !document.body.hasAttribute("data-preview") && (res.body.applied || []).some(function (k) {
            return controls[k] && !isHotReloadKey(controls[k].meta);
          });
          toast(okMessage + (restart ? (isDesktop ? " Một số mục có hiệu lực từ lần bấm Chạy sau." : " Hãy khởi động lại Stydis để áp dụng hết.") : ""), "success");

          // Animate saved rows
          (res.body.applied || []).forEach(function (k) {
            var item = controls[k];
            if (item && item.rowEl) {
              item.rowEl.classList.remove("saved");
              void item.rowEl.offsetWidth; // restart keyframe animation
              item.rowEl.classList.add("saved");
            }
          });

          if (window.StydisApp) window.StydisApp.poll();
          return load();
        }

        var errors = (res.body && res.body.errors) || ["HTTP " + res.status];
        toast("Chưa lưu được: " + errors.join("; "), "error");
        return null;
      })
      .catch(function () {
        toast("Không kết nối được với dashboard. Thay đổi của bạn vẫn còn trên trang này.", "error");
      });
  }

  function save() {
    var changes = {};
    var hasErrors = showFieldErrors();

    if (hasErrors) {
      // An error may sit on another page of settings: open that page
      var bad = Object.keys(controls).filter(function (k) { return !controls[k].errEl.hidden; })[0];
      var home = loadedSections.filter(function (sec) { return sec.keys.indexOf(controls[bad].meta) >= 0; })[0];
      activeCategory = categoryOf(home.section);
      clearSearch();
      controls[bad].rowEl.scrollIntoView({ block: "center" });
      toast("Hãy sửa các ô được đánh dấu trước", "error");
      return;
    }

    Object.keys(controls).forEach(function (k) {
      var item = controls[k];
      var current = item.ctl.read();
      if (!same(current, item.originalValue)) {
        changes[k] = current;
      }
    });

    if (!Object.keys(changes).length) {
      toast("Chưa có thay đổi nào để lưu", "info");
      return;
    }

    var btnSave = $("btnSave");
    if (btnSave) btnSave.disabled = true;

    post(changes, "Đã lưu cài đặt.").finally(function () {
      updateDirty();
    });
  }

  function discard() {
    Object.keys(controls).forEach(function (k) {
      var item = controls[k];
      item.ctl.reset(item.originalValue);
      item.errEl.textContent = "";
      item.errEl.hidden = true;
    });
    updateDirty();
    toast("Đã bỏ các thay đổi", "info");
  }

  // Fills in the defaults; nothing is saved until the person presses save
  function resetSection(sec) {
    sec.keys.forEach(function (meta) {
      var item = controls[meta.key];
      item.ctl.reset(meta.default);
      item.errEl.hidden = true;
    });
    updateDirty();
    toast(dirtyCount ? "Đã điền giá trị mặc định. Bấm Lưu lại để áp dụng." : "Mục này đang ở giá trị mặc định", "info");
  }

  // ==========================================================================
  // FETCH SCHEMA (GET /api/settings)
  // ==========================================================================
  function load() {
    if (isLoading) return Promise.resolve();
    isLoading = true;

    var form = $("settingsForm");
    if (!isLoaded && form) {
      form.textContent = "";
      form.appendChild(el("p", "card soft", "Đang tải cài đặt…"));
    }

    return fetch("/api/settings", { cache: "no-store" })
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (sections) {
        var firstLoad = !isLoaded;
        isLoaded = true;
        render(sections, firstLoad);
      })
      .catch(function (e) {
        if (form) {
          form.textContent = "";
          var errAlert = el("p", "card field-error", "Không tải được cài đặt (" + e.message + "). Hãy kiểm tra chương trình còn chạy không rồi mở lại trang này.");
          form.appendChild(errAlert);
        }
      })
      .finally(function () {
        isLoading = false;
      });
  }

  // ==========================================================================
  // EVENT BINDINGS
  // ==========================================================================

  // Dashboard password prompt (p17)
  var pwForm = $("pwForm");
  if (pwForm) {
    pwForm.addEventListener("submit", function (ev) {
      ev.preventDefault();
      var input = $("pwInput");
      var value = input ? input.value : "";
      if (!value) return;
      rememberPassword(value);
      var retry = pendingRetry;
      closePasswordBox();
      if (retry) retry();
    });
  }
  var btnPwCancel = $("pwCancel");
  if (btnPwCancel) {
    btnPwCancel.addEventListener("click", function () {
      closePasswordBox();
      toast("Chưa lưu. Cần mật khẩu dashboard để đổi cài đặt.", "error");
    });
  }

  // Setting Search Input
  var settingSearch = $("setting-search");
  var btnClearSetting = $("btn-clear-setting-search");

  function clearSearch() {
    if (settingSearch) settingSearch.value = "";
    if (btnClearSetting) btnClearSetting.hidden = true;
    activeSearchText = "";
    applyFilters();
  }

  var showKeys = $("show-keys");
  if (showKeys) {
    showKeys.checked = false;
    showKeys.addEventListener("change", function () {
      $("view-settings").classList.toggle("show-keys", showKeys.checked);
    });
  }

  // Save & Discard Buttons
  var btnSave = $("btnSave");
  if (btnSave) {
    btnSave.addEventListener("click", save);
  }

  var btnDiscard = $("btnDiscard");
  if (btnDiscard) {
    btnDiscard.addEventListener("click", discard);
  }

  // Category Nav Pills
  var catNav = $("category-nav");
  if (catNav) {
    catNav.addEventListener("click", function (ev) {
      var pill = ev.target.closest(".cat-pill");
      if (!pill) return;
      activeCategory = pill.getAttribute("data-category") || "basic";
      clearSearch();
      enterForm();
      playFx($("motion-panel"), "fx-in");
    });
  }

  if (settingSearch) {
    settingSearch.addEventListener("input", function () {
      activeSearchText = settingSearch.value.trim();
      if (btnClearSetting) {
        btnClearSetting.hidden = !activeSearchText;
      }
      applyFilters();
    });
  }
  if (btnClearSetting) {
    btnClearSetting.addEventListener("click", function () {
      clearSearch();
      if (settingSearch) settingSearch.focus();
    });
  }

  // Motion choice: used at once and kept in this browser
  var motion = window.StydisMotion;
  if (motion && $("motion-panel")) {
    var radios = document.querySelectorAll('input[name="motion"]');
    var showMotion = function () {
      var reason = motion.reason();
      radios.forEach(function (r) { r.checked = r.value === motion.choice(); });
      var text = "Đang dùng: hiệu ứng " + (motion.isFull() ? "đầy đủ" : "nhẹ") + "." +
        (reason === "system" ? " Hệ điều hành của bạn đang tắt hiệu ứng." : "") +
        (reason === "slow" ? " Lần đo trước cho thấy máy chạy chậm." : "") +
        (reason === "small" ? " Máy này có ít bộ nhớ hoặc ít nhân xử lý." : "");
      if ($("motion-status").textContent !== text) $("motion-status").textContent = text;
      // Measured every minute, so it stays outside the text that screen readers announce
      $("motion-fps").textContent = motion.isFull() && motion.fps()
        ? "Trang đang chạy khoảng " + motion.fps() + " khung hình mỗi giây." : "";
      $("btn-motion-retry").hidden = reason !== "slow";
    };
    radios.forEach(function (r) {
      r.addEventListener("change", function () { motion.set(r.value); });
    });
    $("btn-motion-retry").addEventListener("click", function () {
      motion.set("auto");
      document.querySelector('input[name="motion"]:checked').focus();   // this button is hidden now
    });
    motion.onChange(showMotion);
    motion.onSlow = function () {
      toast("Máy đang chạy chậm nên Stydis đã chuyển sang hiệu ứng nhẹ. Bạn có thể đổi lại trong Cài đặt, mục Giao diện.");
    };
    showMotion();
  }

  // Prevent accidental navigation when unsaved changes exist
  window.addEventListener("beforeunload", function (ev) {
    if (dirtyCount > 0) {
      ev.preventDefault();
      ev.returnValue = "";
    }
  });

  // Export module interface
  window.StydisSettings = {
    // Called whenever the settings tab opens: a reload would throw away changes that are not saved yet
    load: function () { return dirtyCount > 0 ? Promise.resolve() : load(); },
    save: save,
    discard: discard,
    toast: toast
  };
})();
