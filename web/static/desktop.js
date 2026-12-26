/* The Windows app: the Run button, the one account and the notice of the first start. Loaded only in the app window. */
(function () {
  "use strict";

  var $ = function (id) { return document.getElementById(id); };
  var app = null;                 // the `app` part of the last /api/status answer
  var busy = "";                  // "start" or "stop" while that request runs
  var REMOVE_TEXT = "Xóa tài khoản";

  function toast(text, kind) {
    window.StydisSettings.toast(text, kind);
  }

  // Resolves with the answer, rejects with a text for the person
  function send(method, path, body) {
    var options = { method: method, cache: "no-store" };
    if (body) {
      options.headers = { "Content-Type": "application/json" };
      options.body = JSON.stringify(body);
    }
    return fetch(path, options).then(function (response) {
      return response.json().catch(function () { return {}; }).then(function (doc) {
        if (!response.ok) throw new Error(doc.error || "Có lỗi xảy ra (mã " + response.status + ").");
        return doc;
      });
    }, function () {
      throw new Error("Mất kết nối. Hãy đóng Stydis rồi mở lại.");
    });
  }

  // ---- Run page ---------------------------------------------------------------------------------------------------
  function renderRun(doc) {
    var running = app.running || busy === "start";
    var stopping = app.stopping || busy === "stop";
    var captcha = app.running && !stopping && doc.captcha.active;
    var button = $("btn-run");
    button.classList.toggle("is-running", running || stopping);
    button.classList.toggle("btn-primary", !running && !stopping);
    button.disabled = stopping || busy === "start";
    $("btn-stop-text").textContent = stopping ? "Đang dừng…" : busy === "start" ? "Đang mở…" : "Dừng";

    $("btn-captcha").hidden = !captcha;
    $("btn-captcha").classList.toggle("btn-primary", captcha);
    $("btn-continue").hidden = !(captcha || (app.running && !stopping && doc.waiting_for_owner));
    $("btn-continue").lastElementChild.textContent = captcha ? "Tôi đã giải xong" : "Chạy tiếp";

    var note = "";
    var warn = false;
    if (!running && !stopping) {
      if (app.message) {
        note = app.message;
        warn = true;
      } else if (!app.account_ready) {
        note = "Bạn chưa nhập tài khoản. Hãy mở mục Tài khoản để nhập token và ID kênh.";
      }
    } else if (doc.waiting_for_owner && !captcha) {
      note = doc.waiting_for_owner === "rules"
        ? "OwO cần bạn đồng ý quy định của OwO trước. Hãy mở kênh trong Discord, đọc và chấp nhận quy định, rồi bấm Chạy tiếp."
        : "OwO không trả lời nhiều lần liền. Hãy xem kênh trong Discord rồi bấm Chạy tiếp.";
      warn = true;
    } else if (!captcha) {
      note = "Đóng cửa sổ này thì bot cũng dừng.";
    }
    $("run-note").textContent = note;
    $("run-note").classList.toggle("is-warn", warn);
    $("run-note").hidden = !note;
  }

  var lastDoc = null;
  document.addEventListener("stydis-status", function (ev) {
    lastDoc = ev.detail;
    app = lastDoc.app;
    renderRun(lastDoc);
    lockAccount(app.running || app.stopping);
    if (!app.risk_accepted && $("risk").hidden) {
      $("risk").hidden = false;
      $("btn-risk").focus();
    }
  });

  function refresh() {
    if (lastDoc) renderRun(lastDoc);
    return window.StydisApp.poll();
  }

  $("btn-run").addEventListener("click", function () {
    var action = app.running ? "stop" : "start";
    if (action === "start" && !app.account_ready) {
      window.StydisApp.switchTab("account", true);
      $("account-token").focus();
      return;
    }
    busy = action;
    renderRun(lastDoc);
    send("POST", "/api/run", { action: action }).catch(function (error) {
      toast(error.message, "error");
    }).finally(function () {
      // a poll that was already under way may still carry the old state: ask once more after it
      window.StydisApp.poll().then(function () { return window.StydisApp.poll(); }).finally(function () {
        busy = "";
        refresh();
      });
    });
  });

  $("btn-continue").addEventListener("click", function () {
    // what the button said when it was pressed: a captcha that came a moment later stays untouched
    var action = lastDoc.captcha.active ? "captcha_solved" : "resume";
    send("POST", "/api/run", { action: action }).then(function () {
      toast("Bot sẽ chạy tiếp sau vài giây.", "success");
    }, function (error) {
      toast(error.message, "error");
    }).finally(function () { setTimeout(refresh, 400); });
  });

  $("btn-captcha").addEventListener("click", function () {
    send("POST", "/api/captcha-page").catch(function (error) { toast(error.message, "error"); });
  });

  $("btn-back").addEventListener("click", function () { window.StydisApp.switchTab("overview", true); });

  // ---- Account page -----------------------------------------------------------------------------------------------
  var token = $("account-token");
  var channel = $("account-channel");
  var removeButton = $("btn-account-remove");
  var removeTimer = 0;

  function lockAccount(locked) {
    $("account-locked").hidden = !locked;
    if (locked && !$("account-fields").disabled) showResult("", true);     // an old message says nothing now
    $("account-fields").disabled = locked;
  }

  function showResult(text, ok) {
    $("account-result").textContent = text;
    $("account-result").classList.toggle("is-error", !ok);
    $("account-result").hidden = !text;
  }

  function loadAccount() {
    return send("GET", "/api/account").then(function (doc) {
      token.value = "";
      token.placeholder = doc.has_token ? "•••••••••••• (đã lưu, để trống nếu không đổi)" : "Dán token vào đây";
      channel.value = doc.channel;
      removeButton.hidden = !doc.has_token && !doc.channel;
    }).catch(function (error) { showResult(error.message, false); });
  }

  function accountRequest(method, path, body, done) {
    var buttons = document.querySelectorAll(".account-actions button");
    buttons.forEach(function (b) { b.disabled = true; });
    showResult("Đang xử lý…", true);
    return send(method, path, body).then(done, function (error) {
      showResult(error.message, false);
    }).finally(function () {
      buttons.forEach(function (b) { b.disabled = false; });
      refresh();
    });
  }

  $("account-form").addEventListener("submit", function (ev) {
    ev.preventDefault();
    accountRequest("POST", "/api/account", { token: token.value, channel: channel.value }, function () {
      return loadAccount().then(function () { showResult("Đã lưu. Bạn có thể về trang Chạy và bấm Chạy.", true); });
    });
  });

  $("btn-account-check").addEventListener("click", function () {
    accountRequest("POST", "/api/account/check", { token: token.value }, function (doc) {
      showResult("Token dùng được. Tài khoản: " + doc.name + ".", true);
    });
  });

  function disarmRemove() {
    clearTimeout(removeTimer);
    removeTimer = 0;
    removeButton.textContent = REMOVE_TEXT;
  }
  removeButton.addEventListener("click", function () {
    if (!removeTimer) {
      removeButton.textContent = "Bấm lần nữa để xóa";
      removeTimer = setTimeout(disarmRemove, 4000);
      return;
    }
    disarmRemove();
    accountRequest("DELETE", "/api/account", null, function () {
      return loadAccount().then(function () { showResult("Đã xóa tài khoản khỏi máy này.", true); });
    });
  });

  // ---- Notice of the first start ----------------------------------------------------------------------------------
  $("risk-form").addEventListener("submit", function (ev) {
    ev.preventDefault();
    send("POST", "/api/risk").then(function () {
      app.risk_accepted = true;
      $("risk").hidden = true;
      return refresh();
    }).catch(function (error) { toast(error.message, "error"); });
  });

  loadAccount();
  window.StydisApp.poll().then(function () { return window.StydisApp.poll(); });
})();
