/* ==========================================================================
   STYDIS CONTROL CENTER - CORE APPLICATION & OVERVIEW TELEMETRY
   Vanilla ES6+ - Zero External Dependencies - Strict Security (XSS-Safe)
   Page data is always written with textContent; no innerHTML with API or log data.
   ========================================================================== */
(function () {
  "use strict";

  // Configuration Constants
  var POLL_MS = 3000;
  var FIRST_LINES = 100;
  var MORE_LINES = 100;
  var MAX_ROWS = 2500;
  var FX_BATCH_MAX = 20;                // more new log rows than this in one frame are added without animation
  var SEARCH_DEBOUNCE_MS = 120;
  var THEME_KEY = "stydis-theme";

  // CLI info rows the page already shows in its own cells (anything else goes to the info chips)
  var INFO_SHOWN = { account: 1, channel: 1, prefix: 1, gems: 1, sleep: 1, deep: 1, autostop: 1, captcha: 1 };

  var STATE_LABEL = {
    starting: "Đang khởi động",
    farming: "Đang chạy",
    sleeping: "Đang nghỉ",
    deep_sleep: "Đang nghỉ sâu",
    paused: "Tạm dừng",
    captcha: "Có captcha",
    stopped: "Đã dừng",
    offline: "Mất kết nối"
  };

  // The big status sentence: what is happening, and whether the person has to do something
  var STATE_TEXT = {
    starting: ["Đang khởi động", "Chờ một chút để Stydis kết nối."],
    farming: ["Mọi thứ đang chạy tốt", "Bạn không cần làm gì cả."],
    sleeping: ["Đang nghỉ một chút", "Phiên sẽ tự chạy tiếp khi nghỉ xong."],
    deep_sleep: ["Đang nghỉ một giấc dài", "Phiên sẽ tự chạy tiếp khi nghỉ xong."],
    paused: ["Đang tạm dừng", "OwO chưa trả lời hoặc phiên đang chờ. Xem nhật ký để biết lý do."],
    captcha: ["Cần bạn kiểm tra captcha", "Mọi lệnh đang tạm dừng cho đến khi captcha được giải."],
    stopped: ["Phiên đã dừng", "Hãy chạy lại chương trình nếu bạn muốn tiếp tục."],
    offline: ["Không kết nối được", "Kiểm tra xem cửa sổ chạy chương trình còn mở không. Trang sẽ tự thử lại."]
  };

  // The Windows app: the person starts and stops the bot on this page
  if (document.body.hasAttribute("data-desktop")) {
    STATE_LABEL.stopped = "Chưa chạy";
    STATE_TEXT.stopped = ["Sẵn sàng", "Bấm Chạy để bắt đầu."];
    STATE_TEXT.captcha = ["Cần bạn giải captcha", "Bot đang chờ. Hãy mở trang xác minh và giải captcha, xong thì bot tự chạy tiếp."];
    STATE_TEXT.offline = ["Mất kết nối", "Hãy đóng Stydis rồi mở lại."];
  }

  var CAPTCHA_EVENT = { detected: "phát hiện", resolved: "đã giải", failed: "không giải được" };

  function icon(name) {
    var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    var use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    svg.setAttribute("class", "ico");
    svg.setAttribute("aria-hidden", "true");
    use.setAttribute("href", "#ico-" + name);
    svg.appendChild(use);
    return svg;
  }

  // Safe DOM Helper: Never throws if element is missing
  var $ = function (id) {
    return document.getElementById(id);
  };

  // ==========================================================================
  // MOTION HELPERS (p21): the level (full or light) and the richer effects are in motion.js
  // ==========================================================================
  var motion = window.StydisMotion;
  var motionOn = motion.isOn;

  // Removes and re-adds a class so its CSS animation plays again
  function restartFx(el, cls) {
    if (!el) return;
    el.classList.remove(cls);
    void el.offsetWidth;
    el.classList.add(cls);
  }

  // Shows or hides an element with a fade. `hidden` is set only after the 160 ms fade-out.
  function showFx(el, show) {
    if (!el) return;
    if (show) {
      if (el._fxTimer) {
        clearTimeout(el._fxTimer);
        el._fxTimer = 0;
        el.classList.remove("fx-out");
      }
      if (!el.hidden) return;
      el.hidden = false;
      if (motionOn()) restartFx(el, "fx-in");
      return;
    }
    if (el.hidden || el._fxTimer) return;
    if (!motionOn()) {
      el.hidden = true;
      return;
    }
    el.classList.remove("fx-in");
    restartFx(el, "fx-out");
    el._fxTimer = setTimeout(function () {
      el._fxTimer = 0;
      el.hidden = true;
      el.classList.remove("fx-out");
    }, 160);
  }

  // Safe DOM text setter (used by the 1 s clocks: no animation)
  function safeSetText(id, text) {
    var el = typeof id === "string" ? $(id) : id;
    if (el && el.textContent !== text) {
      el.textContent = (text === null || text === undefined) ? "" : String(text);
    }
  }

  // Text that changed from a poll: the element blurs-in to its new value (only when the text really changed)
  function setTextFx(id, text) {
    var el = typeof id === "string" ? $(id) : id;
    if (!el) return;
    var value = (text === null || text === undefined) ? "" : String(text);
    if (el.textContent === value) return;
    el.textContent = value;
    if (motionOn()) restartFx(el, "fx-swap");
  }

  // A number that changed from a poll counts up to its new value
  function setNumFx(id, value, format) {
    motion.count(typeof id === "string" ? $(id) : id, value, format || fmtNumber);
  }

  // Telemetry Snapshots
  var snap = null;
  var snapAt = 0;

  // Terminal & Log Viewer State
  var autoScroll = true;
  var rawLogLines = [];
  var lastLevel = "INFO";
  var skipOnce = Object.create(null);
  var logFallbackTimer = null;
  var logFallbackPending = false;
  var logFallbackController = null;
  var logCursor = "";
  var logStream = null;
  var logLoad = 0;
  var activeLevelFilter = "ALL";
  var activeSearchQuery = "";
  var pendingLines = [];                // SSE lines waiting for the next animation frame
  var flushQueued = false;
  var searchTimer = 0;

  // Formatting Utilities
  function pad2(n) {
    return (n < 10 ? "0" : "") + n;
  }

  function fmtNumber(n) {
    if (n === null || n === undefined) return "—";
    return Number(n).toLocaleString("vi-VN");
  }

  function fmtDuration(sec) {
    sec = Math.max(0, Math.floor(sec));
    var h = Math.floor(sec / 3600);
    var m = Math.floor((sec % 3600) / 60);
    var s = sec % 60;
    if (h > 0) return h + " giờ " + pad2(m) + " phút";
    if (m > 0) return m + " phút " + pad2(s) + " giây";
    return s + " giây";
  }

  // The schedule texts of the CLI info block ("work 7-19 min, break 4-17 min", "off")
  function viInfo(text) {
    return String(text).replace(/\bwork\b/g, "chạy").replace(/\bbreak\b/g, "nghỉ").replace(/\bsleep\b/g, "ngủ")
      .replace(/\bmin\b/g, "phút").replace(/\boff\b/g, "tắt").replace(/\bauto\b/g, "tự động");
  }

  // "khoảng 412 mỗi giờ" from a count (or a signed delta) per hour of active time
  function fmtRate(value, hours, signed) {
    if (value === null || value === undefined || !(hours > 0)) return "—";
    var perHour = Math.round(Number(value) / hours);
    var text = fmtNumber(perHour);
    if (signed && perHour > 0) text = "+" + text;
    return "khoảng " + text + " mỗi giờ";
  }

  function elapsedSince() {
    return (performance.now() - snapAt) / 1000;
  }

  function clockText() {
    var d = new Date();
    return pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + ":" + pad2(d.getSeconds());
  }

  function infoValue(doc, label) {
    var rows = doc.info || [];
    for (var i = 0; i < rows.length; i++) {
      if (rows[i][0] === label) return rows[i][1];
    }
    return "—";
  }

  // ==========================================================================
  // VIEWS: OVERVIEW, LOGS, SETTINGS
  // ==========================================================================
  var TABS = ["overview", "account", "logs", "settings"].filter(function (name) { return $("view-" + name); });

  // Full motion: the cards come in one after another (style.css). Light: one short fade.
  function enterView(view) {
    if (!motionOn()) return;
    var cls = motion.isFull() ? "enter" : "fx-in";
    view.classList.remove("enter", "fx-in");
    restartFx(view, cls);
    clearTimeout(view._enterTimer);
    view._enterTimer = setTimeout(function () { view.classList.remove(cls); }, 1100);
  }

  function setView(tab, animate) {
    TABS.forEach(function (name) {
      var view = $("view-" + name);
      if (!view) return;
      var on = name === tab;
      var wasHidden = view.hidden;
      view.hidden = !on;
      view.classList.toggle("active", on);
      if (on && wasHidden && animate) enterView(view);
    });
  }

  // ==========================================================================
  // TAB SWITCHER & DEEP LINKING
  // ==========================================================================
  function switchTab(tabName, updateUrl) {
    var tab = TABS.indexOf(tabName) >= 0 ? tabName : "overview";
    TABS.forEach(function (name) {
      var btn = $("tab-btn-" + name);
      if (!btn) return;
      // the log has no button of its own in the app: there it belongs to the first page
      var on = name === tab || (name === "overview" && !$("tab-btn-" + tab));
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-selected", on ? "true" : "false");
    });

    setView(tab, updateUrl !== false);

    if (tab === "logs" && autoScroll) scrollBottom();
    if (tab === "settings" && window.StydisSettings && typeof window.StydisSettings.load === "function") {
      window.StydisSettings.load();
    }

    if (updateUrl !== false) {
      window.scrollTo(0, 0);
      try {
        window.history.replaceState({ tab: tab }, "", tab === "overview" ? "/" : "/?tab=" + tab);
      } catch (e) {
        /* History navigation sandboxed fallback */
      }
    }
  }

  function tabFromUrl() {
    var tab = new URLSearchParams(window.location.search).get("tab");
    var path = window.location.pathname.replace(/\/+$/, "");
    if (tab === "settings" || window.location.hash === "#settings" || path === "/settings") return "settings";
    return TABS.indexOf(tab) >= 0 ? tab : "overview";
  }

  // ==========================================================================
  // TELEMETRY RENDERING (STATUS, polled every 3 s)
  // ==========================================================================
  function renderInfoChips(doc) {
    var box = $("info-chips");
    if (!box) return;
    var rows = (doc.info || []).filter(function (row) {
      return Array.isArray(row) && !Object.prototype.hasOwnProperty.call(INFO_SHOWN, row[0]);
    });
    box.textContent = "";
    rows.forEach(function (row) {
      var chip = document.createElement("span");
      chip.className = "info-chip";
      chip.textContent = row[0] + ": " + row[1];
      box.appendChild(chip);
    });
    box.hidden = rows.length === 0;
  }

  function showState(state) {
    ["badge", "hero"].forEach(function (id) {
      var box = $(id);
      if (box) box.setAttribute("data-state", state);
    });
    var text = STATE_TEXT[state] || [state, ""];
    setTextFx("badge-text", STATE_LABEL[state] || state);
    setTextFx("hero-state", text[0]);
    setTextFx("hero-hint", text[1]);
  }

  function render(doc) {
    if (!doc) return;

    // 1. State: badge, status sentence and the cat
    var state = doc.state || "starting";
    showState(state);

    // Version
    if (doc.version) {
      var versionText = "v" + String(doc.version).replace(/^v/, "");
      safeSetText("i-version", versionText);
    }

    var st = doc.stats || {};

    // 2. Alert pill: captcha (red) or low cowoncy (amber)
    var isCaptcha = state !== "captcha" && Boolean(doc.captcha && doc.captcha.active);
    var isLowCow = Boolean(st.cowoncy_low);
    var alertBanner = $("alert-banner");
    if (alertBanner) {
      if (isCaptcha) {
        alertBanner.setAttribute("data-kind", "captcha");
        safeSetText("alert-title", "Có captcha đang chờ.");
        safeSetText("alert-message", "Các lệnh tạm dừng cho đến khi captcha được giải.");
        var lastEv = doc.captcha && doc.captcha.last_event;
        if (lastEv && lastEv.at) {
          var timePart = String(lastEv.at).substring(11, 19);
          safeSetText("alert-meta", "Lúc " + timePart);
        } else {
          safeSetText("alert-meta", "");
        }
        showFx(alertBanner, true);
      } else if (isLowCow) {
        alertBanner.setAttribute("data-kind", "cowoncy");
        safeSetText("alert-title", "Sắp hết cowoncy.");
        safeSetText("alert-message", "Một số lệnh có thể không chạy được.");
        safeSetText("alert-meta", "Số dư: " + fmtNumber(st.cowoncy));
        showFx(alertBanner, true);
      } else {
        showFx(alertBanner, false);
      }
    }

    // 3. KPI cards
    setNumFx("stat-hunts", st.hunts);
    setNumFx("stat-battles", st.battles);
    setNumFx("stat-prays", st.prays + (st.curses || 0));

    // Cowoncy: balance, delta (green / red) and the balance at the start of the run
    setNumFx("stat-cowoncy", st.cowoncy);
    var hasDelta = st.cowoncy_delta !== null && st.cowoncy_delta !== undefined;
    var cowDelta = $("stat-cowoncy-delta");
    if (cowDelta) {
      setNumFx(cowDelta, hasDelta ? st.cowoncy_delta : null, function (n) {
        return n === null ? "" : (n > 0 ? "+" : "") + fmtNumber(n);
      });
      cowDelta.classList.toggle("good", hasDelta && st.cowoncy_delta > 0);
      cowDelta.classList.toggle("bad", hasDelta && st.cowoncy_delta < 0);
      cowDelta.classList.toggle("off", !hasDelta || st.cowoncy_delta === 0);
    }
    var hasStart = st.cowoncy_initial !== null && st.cowoncy_initial !== undefined;
    setTextFx("stat-cowoncy-start", hasStart ? fmtNumber(st.cowoncy_initial) : "");

    // Gems used / inventory checks
    setNumFx("stat-gems-used", st.gems_used);
    setTextFx("stat-gems-inv", fmtNumber(st.gems_inv));

    setNumFx("stat-boss", st.boss_joined);

    // Health (tri-metric pills)
    setTextFx("stat-warn", fmtNumber(st.warnings));
    setTextFx("stat-err", fmtNumber(st.errors));
    setTextFx("stat-timeouts", fmtNumber(st.reply_timeouts));

    var cardIssues = $("card-issues");
    if (cardIssues) {
      var hasErr = (st.errors || 0) > 0;
      var hasWarn = (st.warnings || 0) > 0 || (st.reply_timeouts || 0) > 0 || st.cowoncy_low;
      cardIssues.classList.toggle("has-err", hasErr);
      cardIssues.classList.toggle("has-warn", !hasErr && Boolean(hasWarn));
      setTextFx("health-text", hasErr ? "Có lỗi" : (hasWarn ? "Cần để ý" : "Ổn định"));
      var seeIssues = $("btn-see-issues");
      if (seeIssues) seeIssues.hidden = !hasErr;
    }

    // 4. Details: gems, schedules, session and environment
    var gemsCfg = infoValue(doc, "gems");
    setTextFx("i-gems", viInfo(gemsCfg));
    var gemsEl = $("i-gems");
    if (gemsEl) {
      gemsEl.classList.toggle("off", gemsCfg === "off" || gemsCfg === "—");
    }

    var gemsBadges = $("gems-badges");
    if (gemsBadges && doc.gems) {
      gemsBadges.textContent = "";
      var activeGems = Array.isArray(doc.gems.active) ? doc.gems.active : [];
      activeGems.forEach(function (gem) {
        var chip = document.createElement("span");
        chip.className = "gem-chip active";
        chip.textContent = gem;
        gemsBadges.appendChild(chip);
      });
      if (doc.gems.status && doc.gems.status !== "all active" && doc.gems.status !== "off") {
        var statusChip = document.createElement("span");
        statusChip.className = "gem-chip " + (doc.gems.status.indexOf("missing") === 0 ? "missing" : "");
        statusChip.textContent = doc.gems.status;
        gemsBadges.appendChild(statusChip);
      }
    }

    setTextFx("i-prefix", doc.prefix ? JSON.stringify(doc.prefix) : "—");

    var sVal = infoValue(doc, "sleep");
    setTextFx("i-sleep", viInfo(sVal));
    var sleepEl = $("i-sleep");
    if (sleepEl) {
      sleepEl.classList.toggle("off", sVal === "off" || sVal === "—");
    }

    var dVal = infoValue(doc, "deep");
    setTextFx("i-deep", viInfo(dVal));
    var deepEl = $("i-deep");
    if (deepEl) {
      deepEl.classList.toggle("off", dVal === "off" || dVal === "—");
    }

    setTextFx("i-account", doc.account || "—");
    setTextFx("i-channel", doc.channel_id || "—");
    setTextFx("i-started", doc.started_at ? new Date(doc.started_at).toLocaleString("vi-VN") : "—");

    // Dashboard LAN address
    var here = window.location.protocol + "//" + window.location.host;
    var url = doc.dashboard_url || "";
    var isLoopback = /^https?:\/\/(127\.0\.0\.1|localhost)(:|$)/.test(url);
    setTextFx("i-dashboard", url ? (url === here || isLoopback ? url : url + " (LAN)") : here);
    setTextFx("f-log", doc.log_file || "—");

    // Captcha status tag
    var capEl = $("i-captcha");
    if (capEl) {
      var capBefore = capEl.textContent;
      capEl.textContent = "";
      var capCfg = infoValue(doc, "captcha");
      capEl.appendChild(document.createTextNode(viInfo(capCfg)));
      if (doc.captcha) {
        var capBadge = document.createElement("span");
        if (doc.captcha.active) {
          capBadge.className = "gem-chip missing";
          capBadge.textContent = "đang chờ";
          capEl.appendChild(document.createTextNode(" "));
          capEl.appendChild(capBadge);
        } else if (doc.captcha.last_event) {
          var ev = doc.captcha.last_event;
          var when = ev.at ? ev.at.substring(11, 19) : "";
          capBadge.className = "gem-chip " + (ev.event === "failed" ? "missing" : "active");
          capBadge.textContent = (CAPTCHA_EVENT[ev.event] || ev.event) + (when ? " lúc " + when : "");
          capEl.appendChild(document.createTextNode(" "));
          capEl.appendChild(capBadge);
        }
      }
      capEl.classList.toggle("off", capCfg.indexOf("off") === 0);
      if (capEl.textContent !== capBefore && motionOn()) restartFx(capEl, "fx-swap");
    }

    renderInfoChips(doc);

    // Local 1s countdown tick
    tick();
  }

  // ==========================================================================
  // LOCAL 1-SECOND TIMER TICK (CLOCKS, COUNTDOWNS, RATES): text only, no animation
  // ==========================================================================
  // The bar slides inside its track: moving it costs less than resizing it
  function setFill(el, pct) {
    el.style.transform = "translateX(" + (pct - 100).toFixed(1) + "%)";
  }

  function tick() {
    if (!snap) return;

    var el = elapsedSince();
    var running = snap.state !== "stopped";

    // Master Uptime
    var upSec = (snap.uptime_seconds || 0) + (running ? el : 0);

    // Active vs Idle
    var idleSec = (snap.idle_seconds || 0) + (running && snap.idle_now ? el : 0);
    idleSec = Math.min(idleSec, upSec);
    var activeSec = Math.max(0, upSec - idleSec);

    safeSetText("time-uptime", fmtDuration(upSec));
    safeSetText("time-active", fmtDuration(activeSec));
    safeSetText("time-idle", fmtDuration(idleSec));

    // Ratio & Idle Pct
    var idlePct = upSec > 0 ? (idleSec / upSec * 100) : 0;
    var activePct = Math.max(0, 100 - idlePct);
    var pctEl = $("time-idle-pct");
    if (pctEl) {
      pctEl.textContent = "(" + Math.round(idlePct) + "%)";
    }

    var barActive = $("ratio-bar-active");
    var barIdle = $("ratio-bar-idle");
    if (barActive && barIdle) {
      barActive.style.width = activePct.toFixed(1) + "%";
      barIdle.style.width = idlePct.toFixed(1) + "%";
    }

    // Per-hour rates of active time (shown as "—" during the first minute)
    var st = snap.stats || {};
    var hours = activeSec / 3600;
    var rateOk = activeSec >= 60;
    safeSetText("rate-hunts", rateOk ? fmtRate(st.hunts, hours) : "—");
    safeSetText("rate-battles", rateOk ? fmtRate(st.battles, hours) : "—");
    safeSetText("rate-prays", rateOk ? fmtRate(st.prays + (st.curses || 0), hours) : "—");
    safeSetText("rate-cowoncy", rateOk ? fmtRate(st.cowoncy_delta, hours, true) : "—");

    // Sleep / deep sleep countdown (in the hero) - hidden while a captcha takes the hero's place
    var hideTimers = snap.state === "captcha" || snap.state === "stopped";
    var captchaNow = Boolean(snap.captcha && snap.captcha.active);
    var timers = $("hero-timers");
    if (timers) {
      timers.hidden = hideTimers || captchaNow;
    }

    var s = snap.sleep || {};
    var sleepWrap = $("sleep-countdown-wrap");
    var nowText = "";

    if (snap.state === "stopped") {
      nowText = STATE_LABEL.stopped;
      showFx(sleepWrap, false);
    } else if (s.active && s.remaining_seconds !== null) {
      var remSec = Math.max(0, s.remaining_seconds - el);
      var isDeep = s.type === "deep_sleep";
      nowText = STATE_LABEL[isDeep ? "deep_sleep" : "sleeping"] + ", còn " + fmtDuration(remSec) + " (đến " + (s.until || "—") + ")";

      if (sleepWrap) {
        showFx(sleepWrap, true);
        safeSetText("sleep-type-tag", "Chạy tiếp lúc " + (s.until || "—"));
        safeSetText("sleep-countdown-timer", "còn " + fmtDuration(remSec));

        var fillEl = $("sleep-progress-fill");
        if (fillEl) {
          // Visual countdown percentage
          var totalApprox = Math.max(s.remaining_seconds, 60);
          var progressPct = Math.min(100, Math.max(5, (remSec / totalApprox) * 100));
          setFill(fillEl, progressPct);
        }
      }
    } else {
      nowText = STATE_LABEL[snap.state] || snap.state;
      showFx(sleepWrap, false);
    }
    safeSetText("i-now", nowText);

    var timing = snap.command_timing;
    var timingText = "—";
    if (timing) {
      timingText = timing.kind + ": chờ lượt " + timing.queue_seconds + " giây, gửi " + timing.request_seconds +
        " giây, trả lời " + timing.reply_seconds + " giây";
      if (timing.attempts > 1) timingText += ", thử lại " + timing.retry_seconds + " giây";
    }
    safeSetText("i-command-timing", timingText);

    // AutoStop countdown (details card and hero strip show the same text)
    var a = snap.autostop || {};
    var aText = "tắt";
    var aPct = 0;
    if (a.enabled) {
      var aRem = (a.remaining_seconds !== null && a.remaining_seconds !== undefined) ? Math.max(0, a.remaining_seconds - el) : null;
      aText = aRem === null ? fmtDuration(a.seconds) : "còn " + fmtDuration(aRem);
      if (aRem !== null && a.seconds > 0) aPct = Math.min(100, aRem / a.seconds * 100);
    }
    var autoEl = $("i-autostop");
    if (autoEl) {
      autoEl.classList.toggle("off", !a.enabled);
    }
    safeSetText("i-autostop", aText);
    safeSetText("hero-autostop", aText);
    var autoWrap = $("autostop-wrap");
    if (autoWrap) autoWrap.hidden = !a.enabled;
    var autoFill = $("autostop-fill");
    if (autoFill) setFill(autoFill, aPct);
  }

  // ==========================================================================
  // STATUS POLLING
  // ==========================================================================
  var activePoll = null;

  function poll() {
    if (activePoll) return activePoll;
    if (document.hidden) return Promise.resolve();

    var controller = new AbortController();
    var timeout = setTimeout(function () { controller.abort(); }, 5000);
    activePoll = fetch("/api/status", { cache: "no-store", signal: controller.signal })
      .then(function (r) {
        if (r.status === 401) {
          window.location.assign("/login");
          throw new Error("Login required");
        }
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (doc) {
        snap = doc;
        snapAt = performance.now();
        render(doc);
        document.dispatchEvent(new CustomEvent("stydis-status", { detail: doc }));
        safeSetText("last-updated", clockText());
      })
      .catch(function (err) {
        // Defensive: Log failure without breaking the UI
        console.warn("Status poll warning:", err);
        showState("offline");
      })
      .finally(function () {
        clearTimeout(timeout);
        activePoll = null;
      });
    return activePoll;
  }

  // ==========================================================================
  // LOG VIEWER & TERMINAL ENGINE
  // ==========================================================================
  var LINE_RE = /^(?:\d{4}-\d\d-\d\d )?(\d\d:\d\d:\d\d) \| (\w+)\s*\| ([^|]*?) \| ([\s\S]*)$/;
  var logBox = $("log");
  var rowsBox = $("log-rows");
  var LEVEL_TEXT = { DEBUG: "Chi tiết", INFO: "Thông tin", WARNING: "Cảnh báo", ERROR: "Lỗi", CRITICAL: "Lỗi nặng" };

  function levelMatch(level) {
    return activeLevelFilter === "ALL" || level === activeLevelFilter ||
      (activeLevelFilter === "ERROR" && level === "CRITICAL");
  }

  // The overview feed: the newest log lines in plain words. A line no rule knows is shown as it was logged.
  var FEED_SIZE = 6;
  var feedShown = "";
  var FEED_RULES = [
    [/^(?:sent: \S+ |SENT (?:ow\S* )?)(\w+)/, "message-circle", "Đã gửi lệnh $1"],
    [/^reply found for (.+?) after/, "check", "OwO đã trả lời $1"],
    [/^(?:reply timeout)/, "timer", "OwO trả lời quá chậm"],
    [/^hunt: (\d+) animals/, "crosshair", "Săn được $1 con thú"],
    [/^battle: won \+(\d+)/, "swords", "Thắng trận, nhận $1 cowoncy"],
    [/^pray: blessed/, "hand-heart", "Đã pray xong"],
    [/^daily reward claimed(?: \(\+(\d+))?/, "coins", "Đã nhận quà hằng ngày"],
    [/^inventory: (\d+) lootbox/, "gem", "Đã xem kho, có $1 lootbox"],
    [/^sell: sold/, "store", "Đã bán thú"],
    [/^gems: (\w+) gem active/, "gem", "Gem $1 đang hoạt động"],
    [/^(\w+) gem used/, "gem", "Đã dùng gem $1"],
    [/^guild boss: joined/, "skull", "Đã tham gia guild boss"],
    [/^guild boss appeared/, "skull", "Guild boss vừa xuất hiện"],
    [/^(?:sleep break|sleeping \d|deep sleep: (?:\d+ s|working))/, "bed", "Bắt đầu nghỉ"],
    [/(?:farming resumed|deep sleep: resuming)/, "activity", "Tiếp tục chạy"],
    [/^farming paused/, "timer", "Tạm dừng"],
    [/^no reply from OwO/, "timer", "OwO không trả lời, tạm dừng"],
    [/^websocket reconnecting/, "refresh-cw", "Đang kết nối lại với Discord"],
    [/^websocket connected/, "check", "Đã kết nối với Discord"],
    [/^captcha detected/, "triangle-alert", "Phát hiện captcha"],
    [/^captcha resolved/, "check", "Đã giải xong captcha"]
  ];

  function feedItem(raw) {
    var m = LINE_RE.exec(raw);
    if (!m || m[2].toUpperCase() === "DEBUG") return null;
    var item = { time: m[1], level: m[2].toUpperCase(), icon: "activity", text: m[4] };
    FEED_RULES.some(function (rule) {
      var hit = rule[0].exec(m[4]);
      if (!hit) return false;
      item.icon = rule[1];
      item.text = rule[2].replace("$1", hit[1] || "");
      return true;
    });
    return item;
  }

  function renderFeed() {
    var box = $("feed");
    if (!box) return;
    var items = [];
    var seen = Object.create(null);
    for (var i = rawLogLines.length - 1; i >= 0 && items.length < FEED_SIZE; i--) {
      var item = feedItem(rawLogLines[i]);
      if (!item) continue;
      seen[rawLogLines[i]] = (seen[rawLogLines[i]] || 0) + 1;
      item.key = seen[rawLogLines[i]] + " " + rawLogLines[i];
      items.push(item);
    }
    var shown = items.map(function (item) { return item.key; }).join("\n");
    if (!items.length || shown === feedShown) return;
    feedShown = shown;
    motion.list(box, function () { fillFeed(box, items); });
  }

  function fillFeed(box, items) {
    box.textContent = "";
    items.forEach(function (item) {
      var li = document.createElement("li");
      li._key = item.key;
      li.className = item.level === "WARNING" ? "is-warn" : (item.level === "INFO" ? "" : "is-err");
      var ico = document.createElement("span");
      ico.className = "feed-ico";
      ico.appendChild(icon(item.icon));
      var text = document.createElement("span");
      text.className = "feed-text";
      text.textContent = item.text;
      var time = document.createElement("time");
      time.textContent = item.time;
      li.appendChild(ico);
      li.appendChild(text);
      li.appendChild(time);
      box.appendChild(li);
    });
  }

  function makeRow(raw) {
    var row = document.createElement("div");
    var m = LINE_RE.exec(raw);
    var level = "INFO";
    var searchText = String(raw).toLowerCase();

    if (m) {
      level = m[2].toUpperCase();
      lastLevel = level;
      row.className = "row lv-" + level;
      row.setAttribute("data-level", level);
      row.setAttribute("data-raw", searchText);

      var t = document.createElement("span");
      t.className = "t";
      t.textContent = m[1];

      var lv = document.createElement("span");
      lv.className = "lv";
      lv.textContent = LEVEL_TEXT[level] || level;

      var c = document.createElement("span");
      c.className = "c";
      c.textContent = m[3];

      var msg = document.createElement("span");
      msg.className = "msg";
      msg.textContent = m[4].replace(/ {3,}/g, "  ");

      row.appendChild(t);
      row.appendChild(lv);
      row.appendChild(c);
      row.appendChild(msg);
    } else {
      level = lastLevel;
      row.className = "row plain lv-" + level;
      row.setAttribute("data-level", level);
      row.setAttribute("data-raw", searchText);
      row.textContent = raw;
    }

    // Check filter match
    var levelMatches = levelMatch(level);
    var searchMatches = (!activeSearchQuery || searchText.indexOf(activeSearchQuery) >= 0);
    row.hidden = !(levelMatches && searchMatches);

    return row;
  }

  function nearBottom() {
    if (!logBox || !logBox.clientHeight) return true;
    return logBox.scrollHeight - logBox.scrollTop - logBox.clientHeight < 50;
  }

  function scrollBottom() {
    if (logBox) {
      logBox.scrollTop = logBox.scrollHeight;
    }
  }

  function updateLogCounters() {
    var counterEl = $("log-counter");
    if (!counterEl || !rowsBox) return;
    var total = rowsBox.children.length;
    var visible = 0;
    for (var i = 0; i < total; i++) {
      if (!rowsBox.children[i].hidden) visible++;
    }
    counterEl.textContent = (visible === total) ? total + " dòng" : visible + " / " + total + " dòng";
    var emptyEl = $("log-empty");
    if (emptyEl) emptyEl.hidden = !(total > 0 && visible === 0);
  }

  function filterAllRows() {
    if (!rowsBox) return;
    var children = rowsBox.children;
    for (var i = 0; i < children.length; i++) {
      var row = children[i];
      var rLevel = row.getAttribute("data-level") || "INFO";
      var rText = row.getAttribute("data-raw") || "";

      var levelMatches = levelMatch(rLevel);
      var searchMatches = (!activeSearchQuery || rText.indexOf(activeSearchQuery) >= 0);
      row.hidden = !(levelMatches && searchMatches);
    }
    updateLogCounters();
    if (autoScroll) scrollBottom();
  }

  // Drops the oldest rows beyond MAX_ROWS; when the user reads history the view stays on the same line
  function trimRows() {
    if (!rowsBox || !logBox) return;
    var extra = rowsBox.children.length - MAX_ROWS;
    if (extra <= 0) return;
    var before = logBox.scrollHeight;
    rawLogLines.splice(0, extra);
    for (var i = 0; i < extra; i++) {
      rowsBox.removeChild(rowsBox.firstElementChild);
    }
    if (!autoScroll) {
      logBox.scrollTop = Math.max(0, logBox.scrollTop - (before - logBox.scrollHeight));
    }
  }

  // SSE lines are queued and written once per animation frame (one DOM update per frame, not per line)
  function addLines(lines) {
    lines.forEach(function (raw) {
      if (skipOnce[raw]) {
        skipOnce[raw]--;
        return;
      }
      pendingLines.push(raw);
    });
    if (pendingLines.length && !flushQueued) {
      flushQueued = true;
      requestAnimationFrame(flushLines);
    }
  }

  function flushLines() {
    flushQueued = false;
    if (!rowsBox || !pendingLines.length) {
      pendingLines = [];
      return;
    }
    var batch = pendingLines;
    pendingLines = [];

    // Small batches fade in (new rows only); a big batch is added at once
    var animate = motionOn() && batch.length <= FX_BATCH_MAX;
    var added = [];
    var frag = document.createDocumentFragment();
    batch.forEach(function (raw) {
      rawLogLines.push(raw);
      String(raw).split("\n").forEach(function (part) {
        var row = makeRow(part);
        if (animate) {
          row.classList.add("fx-in");
          added.push(row);
        }
        frag.appendChild(row);
      });
    });
    rowsBox.appendChild(frag);
    if (added.length) {
      setTimeout(function () {
        added.forEach(function (row) {
          row.classList.remove("fx-in");
        });
      }, 600);
    }

    trimRows();
    if (autoScroll) scrollBottom();
    updateLogCounters();
    renderFeed();
  }

  function clearLogRows() {
    if (rowsBox) rowsBox.textContent = "";
    rawLogLines = [];
    pendingLines = [];
    skipOnce = Object.create(null);
  }

  function loadLines(count, replace, signal) {
    var load = ++logLoad;
    return fetch("/api/logs?lines=" + count, { cache: "no-store", signal: signal })
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (doc) {
        if (load !== logLoad || !rowsBox || !logBox) return;

        var oldHeight = logBox.scrollHeight;
        var oldTop = logBox.scrollTop;

        clearLogRows();
        // Files managed by the logger have a byte boundary tied to the stream cursor.
        if (doc.may_overlap) {
          doc.lines.slice(-40).forEach(function (line) {
            skipOnce[line] = (skipOnce[line] || 0) + 1;
          });
        }

        var keep = autoScroll;
        var frag = document.createDocumentFragment();
        doc.lines.forEach(function (raw) {
          rawLogLines.push(raw);
          frag.appendChild(makeRow(raw));
        });
        rowsBox.appendChild(frag);

        var btnMore = $("btn-more");
        if (btnMore) {
          btnMore.hidden = !doc.has_more || count >= MAX_ROWS;
        }

        updateLogCounters();
        renderFeed();

        if (replace && !keep) {
          logBox.scrollTop = logBox.scrollHeight - oldHeight + oldTop;
        } else {
          scrollBottom();
        }
        logCursor = doc.cursor || String(doc.last_seq);
        openStream(logCursor);
      });
  }

  function logConnectionState(state, label) {
    var conn = $("conn");
    if (conn) {
      conn.setAttribute("data-state", state);
      safeSetText(conn.querySelector(".conn-label") || conn, label);
    }
  }

  function showLogGapWarning() {
    var warning = $("log-gap-warning");
    if (warning) warning.hidden = false;
  }

  function startLogViewer() {
    loadLines(FIRST_LINES, false).catch(function () {
      if (!logStream) openStream(0);
    });
  }

  function openStream(cursor) {
    if (logStream) logStream.close();
    var es = new EventSource("/api/logs/stream?after=" + encodeURIComponent(cursor || 0));
    logStream = es;
    es.onopen = function () {
      if (es === logStream) {
        if (logFallbackTimer) clearInterval(logFallbackTimer);
        logFallbackTimer = null;
        logConnectionState("live", "đang cập nhật trực tiếp");
      }
    };

    es.onmessage = function (ev) {
      if (es !== logStream) return;
      try {
        var data = JSON.parse(ev.data);
        if (data && data.line) {
          addLines([data.line]);
        }
        if (ev.lastEventId) logCursor = ev.lastEventId;
      } catch (e) {
        /* Ignore malformed stream chunk */
      }
    };

    es.onerror = function () {
      if (es === logStream) {
        logConnectionState("retry", "đang kết nối lại…");
        es.close();
        if (!logFallbackTimer) {
          logFallbackTimer = setInterval(pollLogFallback, 5000);
        }
      }
    };

    es.addEventListener("reset", function () {
      if (es !== logStream) return;
      es.close();
      logStream = null;
      clearLogRows();
      updateLogCounters();
      logConnectionState("retry", "đang tải lại…");
      startLogViewer();
    });
    es.addEventListener("gap", function () {
      if (es === logStream) showLogGapWarning();
    });
  }

  function pollLogFallback() {
    if (logFallbackPending) return;
    logFallbackPending = true;
    var controller = new AbortController();
    logFallbackController = controller;
    var timeout = setTimeout(function () { controller.abort(); }, 5000);
    function finish() {
      clearTimeout(timeout);
      if (logFallbackController === controller) logFallbackController = null;
      logFallbackPending = false;
    }
    if (!logCursor) {
      loadLines(FIRST_LINES, false, controller.signal).catch(function () {}).finally(finish);
      return;
    }
    var cursor = logCursor;
    var stream = logStream;
    fetch("/api/logs/changes?after=" + encodeURIComponent(cursor), { cache: "no-store", signal: controller.signal })
      .then(function (response) {
        if (!response.ok) throw new Error("HTTP " + response.status);
        return response.json();
      })
      .then(function (doc) {
        if (stream !== logStream || cursor !== logCursor || !logFallbackTimer) return;
        if (doc.reset) {
          return loadLines(Math.min(MAX_ROWS, Math.max(FIRST_LINES, rowsBox ? rowsBox.children.length : 0)), true, controller.signal)
            .then(function () { addLines(["[Nhật ký đã bắt đầu lại; vừa tải các dòng mới nhất.]"]); });
        }
        if (doc.gap) showLogGapWarning();
        addLines(doc.lines);
        logCursor = doc.cursor;
        openStream(logCursor);
      })
      .catch(function () {})
      .finally(finish);
  }

  function setAutoScroll(on) {
    autoScroll = on;
    var btn = $("btn-scroll");
    if (btn) {
      btn.setAttribute("aria-pressed", on ? "true" : "false");
      var label = btn.querySelector("span");
      if (label) label.textContent = "Tự cuộn: " + (on ? "bật" : "tắt");
    }
    if (on) scrollBottom();
  }

  // ==========================================================================
  // COPY: use the textarea fallback when the browser blocks the clipboard API
  // ==========================================================================
  function fallbackCopy(text) {
    var area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.left = "-9999px";
    document.body.appendChild(area);
    area.select();
    var ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (e) {
      ok = false;
    }
    document.body.removeChild(area);
    return ok;
  }

  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText && window.isSecureContext) {
      return navigator.clipboard.writeText(text).then(function () {
        return true;
      }, function () {
        return fallbackCopy(text);
      });
    }
    return Promise.resolve(fallbackCopy(text));
  }

  // One-Click Copy Handlers: the button shows a check mark for 1.2 s
  function setupCopyButton(btnId, targetId) {
    var btn = $(btnId);
    if (!btn) return;
    var timer = 0;
    btn.addEventListener("click", function () {
      var target = $(targetId);
      if (!target) return;
      var text = target.textContent.trim();
      if (!text || text === "—") return;
      copyText(text).then(function (ok) {
        if (!ok) return;
        clearTimeout(timer);
        btn.replaceChildren(icon("check"));
        btn.classList.add("copied");
        timer = setTimeout(function () {
          btn.replaceChildren(icon("copy"));
          btn.classList.remove("copied");
        }, 1200);
      });
    });
  }

  // ==========================================================================
  // EVENT BINDINGS & INTERACTIONS
  // ==========================================================================

  // Tab Switcher Click Handlers
  TABS.forEach(function (name) {
    var btn = $("tab-btn-" + name);
    if (btn) btn.addEventListener("click", function () { switchTab(name, true); });
  });

  // Shortcuts from the overview to the log page
  function openLogs(level) {
    var chip = document.querySelector('#log-filter-chips [data-level="' + level + '"]');
    if (chip) chip.click();
    switchTab("logs", true);
  }
  if ($("btn-all-logs")) $("btn-all-logs").addEventListener("click", function () { openLogs("ALL"); });
  if ($("btn-see-issues")) $("btn-see-issues").addEventListener("click", function () { openLogs("ERROR"); });

  // Look menu: light / dark and the accent colour, both remembered in this browser
  var look = $("look");
  var btnLook = $("btn-look");
  function setLook(open) {
    if (!look || !btnLook) return;
    look.hidden = !open;
    if (open && motionOn()) restartFx(look, motion.isFull() ? "fx-pop" : "fx-in");
    btnLook.setAttribute("aria-expanded", open ? "true" : "false");
  }
  if (look && btnLook) {
    btnLook.addEventListener("click", function () { setLook(look.hidden); });
    document.addEventListener("click", function (ev) {
      if (!look.hidden && !look.contains(ev.target) && !btnLook.contains(ev.target)) setLook(false);
    });
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && !look.hidden) {
        setLook(false);
        btnLook.focus();
      }
    });
  }
  var swatches = document.querySelectorAll("#swatches .swatch");
  function markAccent() {
    swatches.forEach(function (s) {
      s.setAttribute("aria-pressed", s.dataset.accent === document.documentElement.dataset.accent ? "true" : "false");
    });
  }
  swatches.forEach(function (s) {
    s.addEventListener("click", function () {
      motion.reveal(s, function () {
        document.documentElement.dataset.accent = s.dataset.accent;
        markAccent();
      });
      try {
        window.localStorage.setItem("stydis-accent", s.dataset.accent);
      } catch (e) {
        /* storage blocked: the choice lasts for this page only */
      }
    });
  });
  markAccent();

  // Theme toggle
  var btnTheme = $("btn-theme");
  if (btnTheme) {
    btnTheme.addEventListener("click", function () {
      var root = document.documentElement;
      var next = root.dataset.theme === "light" ? "dark" : "light";
      motion.reveal(btnTheme, function () { root.dataset.theme = next; });
      try {
        window.localStorage.setItem(THEME_KEY, next);
      } catch (e) {
        /* storage blocked: the choice lasts for this page only */
      }
    });
  }

  // Shortcut from the look menu to Settings, page "Giao diện"
  if ($("btn-motion")) $("btn-motion").addEventListener("click", function () {
    setLook(false);
    switchTab("settings", true);
    var page = document.querySelector('#category-nav [data-category="look"]');
    page.click();
    page.focus();   // the button that was pressed is hidden now
  });

  [document.querySelector(".tabs"), $("log-filter-chips"), $("category-nav")].forEach(motion.marker);

  // The cat rests while it is scrolled out of sight, and hops when it is clicked
  var hero = $("hero");
  if (hero && window.IntersectionObserver) {
    new IntersectionObserver(function (entries) {
      hero.classList.toggle("offscreen", !entries[entries.length - 1].isIntersecting);
    }).observe(hero);
  }
  var cat = document.querySelector(".hero-cat");
  if (cat) cat.addEventListener("click", function () {
    if (motion.isFull()) restartFx(cat, "hop");
  });

  // Refresh Button: the icon turns while the fetch runs; the rest of the page stays usable
  var btnRefresh = $("btn-refresh");
  if (btnRefresh) {
    btnRefresh.addEventListener("click", function () {
      var began = Date.now();
      btnRefresh.classList.add("spinning");
      poll().then(function () {
        var wait = Math.max(0, 450 - (Date.now() - began));
        setTimeout(function () {
          btnRefresh.classList.remove("spinning");
        }, wait);
      });
    });
  }

  // Auto-Scroll Toggle Button
  var btnScroll = $("btn-scroll");
  if (btnScroll) {
    btnScroll.addEventListener("click", function () {
      setAutoScroll(!autoScroll);
    });
  }

  // Load More Logs
  var btnMore = $("btn-more");
  if (btnMore) {
    btnMore.addEventListener("click", function () {
      btnMore.disabled = true;
      var curRows = rowsBox ? rowsBox.children.length : FIRST_LINES;
      loadLines(Math.min(MAX_ROWS, curRows + MORE_LINES), true).finally(function () {
        btnMore.disabled = false;
      });
    });
  }

  // Terminal Scroll Listener (Auto-scroll detector)
  if (logBox) {
    logBox.addEventListener("scroll", function () {
      if (!nearBottom() && autoScroll) {
        setAutoScroll(false);
      } else if (nearBottom() && !autoScroll) {
        setAutoScroll(true);
      }
    }, { passive: true });
  }

  // Level Filter Chips
  var filterContainer = $("log-filter-chips");
  if (filterContainer) {
    filterContainer.addEventListener("click", function (ev) {
      var chip = ev.target.closest(".chip");
      if (!chip) return;
      var level = chip.getAttribute("data-level") || "ALL";
      activeLevelFilter = level;
      var chips = filterContainer.querySelectorAll(".chip");
      chips.forEach(function (c) {
        c.classList.toggle("active", c === chip);
        c.setAttribute("aria-pressed", c === chip ? "true" : "false");
      });
      filterAllRows();
    });
  }

  // Keyword Search Input (the rows are filtered 120 ms after the last keystroke)
  var logSearchInput = $("log-search");
  var btnClearSearch = $("btn-clear-log-search");
  if (logSearchInput) {
    logSearchInput.addEventListener("input", function () {
      activeSearchQuery = logSearchInput.value.trim().toLowerCase();
      if (btnClearSearch) {
        btnClearSearch.hidden = !activeSearchQuery;
      }
      clearTimeout(searchTimer);
      searchTimer = setTimeout(filterAllRows, SEARCH_DEBOUNCE_MS);
    });
  }
  if (btnClearSearch) {
    btnClearSearch.addEventListener("click", function () {
      if (logSearchInput) logSearchInput.value = "";
      activeSearchQuery = "";
      btnClearSearch.hidden = true;
      clearTimeout(searchTimer);
      filterAllRows();
      if (logSearchInput) logSearchInput.focus();
    });
  }

  // Export .log Button
  var btnDownload = $("btn-download-log");
  if (btnDownload) {
    btnDownload.addEventListener("click", function () {
      if (!rawLogLines.length) return;
      var textData = rawLogLines.join("\n");
      var blob = new Blob([textData], { type: "text/plain;charset=utf-8" });
      var url = URL.createObjectURL(blob);
      var link = document.createElement("a");
      var nowIso = new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-");
      link.href = url;
      link.download = "stydis-" + nowIso + ".log";
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      URL.revokeObjectURL(url);
    });
  }

  setupCopyButton("btn-copy-channel", "i-channel");
  setupCopyButton("btn-copy-url", "i-dashboard");

  // ==========================================================================
  // INITIALIZATION & ROUTING
  // ==========================================================================
  function initRouting() {
    var isSettings = tabFromUrl() === "settings";
    switchTab(tabFromUrl(), false);
    if (motion.isFull()) enterView($("view-" + tabFromUrl()));

    if (isSettings) {
      // settings.js loads after this script: the form is requested once the page has finished loading
      window.addEventListener("load", function () {
        if (window.StydisSettings && typeof window.StydisSettings.load === "function") {
          window.StydisSettings.load();
        }
      });
    }

    window.addEventListener("popstate", function () {
      switchTab(tabFromUrl(), false);
    });
  }

  initRouting();
  poll();
  setInterval(poll, POLL_MS);
  document.addEventListener("visibilitychange", poll);
  setInterval(tick, 1000);

  startLogViewer();
  window.addEventListener("pagehide", function () {
    if (logStream) logStream.close();
    logStream = null;
    if (logFallbackTimer) clearInterval(logFallbackTimer);
    logFallbackTimer = null;
    if (logFallbackController) logFallbackController.abort();
  });
  window.addEventListener("pageshow", function (event) {
    if (event.persisted) startLogViewer();
  });

  // Global namespace export for inter-module coordination (settings.js uses the fade helpers)
  window.StydisApp = {
    switchTab: switchTab,
    poll: poll,
    showFx: showFx,
    restartFx: restartFx,
    motionOn: motionOn
  };
})();
