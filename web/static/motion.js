/* Motion for the dashboard. Loaded in <head>, before the stylesheet, so the first paint already has the right level.
   data-motion on <html> is "full" (moving background, cat, sliding highlights, counting numbers) or "light"
   (short fades only). The person's choice is "auto", "full" or "light" and is kept in this browser only.
   "auto" starts with "full" and moves to "light" when the frames are measured to be slow. */
(function () {
  "use strict";

  var CHOICE_KEY = "stydis-motion";
  var SLOW_KEY = "stydis-motion-slow";  // "1" after "auto" measured that this machine is slow
  var SLOW_FRAME_MS = 40;               // under 25 frames per second
  var SLOW_SHARE = 0.3;                 // this share of slow frames makes a slow sample
  var SAMPLE_MS = 2000;
  var RECHECK_MS = 60000;

  var root = document.documentElement;
  var reduce = window.matchMedia ? window.matchMedia("(prefers-reduced-motion: reduce)") : null;
  var listeners = [];
  var fps = 0;
  var sampling = false;
  var hides = 0;                        // how often the page went to the background
  var lastReveal = null;

  function read(key) {
    try { return window.localStorage.getItem(key); } catch (e) { return null; }
  }
  function write(key, value) {
    try {
      if (value === null) window.localStorage.removeItem(key);
      else window.localStorage.setItem(key, value);
    } catch (e) { /* storage blocked: the choice lasts for this page only */ }
  }

  var choice = read(CHOICE_KEY);
  if (choice !== "full" && choice !== "light") choice = "auto";
  var slow = read(SLOW_KEY) === "1";

  // Why "auto" picked the light level: "system", "slow", "small", or "" when it did not
  function autoReason() {
    if (reduce && reduce.matches) return "system";
    if (slow) return "slow";
    if (navigator.hardwareConcurrency <= 2 || navigator.deviceMemory <= 2) return "small";
    return "";
  }

  function apply() {
    root.dataset.motion = choice === "auto" ? (autoReason() ? "light" : "full") : choice;
    listeners.forEach(function (fn) { fn(); });
  }

  function isFull() {
    return root.dataset.motion === "full";
  }

  // Fades are allowed at both levels, but not when the system asks for less motion (unless "full" was picked by hand)
  function isOn() {
    return isFull() || !(reduce && reduce.matches);
  }

  function setChoice(value) {
    choice = value === "full" || value === "light" ? value : "auto";
    slow = false;
    write(SLOW_KEY, null);
    write(CHOICE_KEY, choice);
    apply();
    check();
  }

  // ---- Speed check ----------------------------------------------------------
  // Calls done(true | false), or done(null) when the page was in the background and the frames say nothing
  function sample(done) {
    var first = 0, last = 0, frames = 0, slowFrames = 0, hidesBefore = hides;
    function step(now) {
      if (document.hidden || hides !== hidesBefore) return done(null);
      if (last) {
        frames++;
        if (now - last > SLOW_FRAME_MS) slowFrames++;
      } else {
        first = now;
      }
      last = now;
      if (now - first < SAMPLE_MS) return requestAnimationFrame(step);
      fps = Math.round(frames * 1000 / (now - first));
      done(slowFrames / frames >= SLOW_SHARE);
    }
    requestAnimationFrame(step);
  }

  // Two slow samples in a row are needed, so one busy moment does not change the look
  function check() {
    if (sampling || document.hidden || !isFull()) return;
    sampling = true;
    sample(function (isSlow) {
      if (!isSlow) return finish(false);
      sample(finish);
    });
    function finish(isSlow) {
      sampling = false;
      if (isSlow && choice === "auto" && isFull()) {
        slow = true;
        write(SLOW_KEY, "1");
        apply();
        if (window.StydisMotion.onSlow) window.StydisMotion.onSlow();
      } else {
        listeners.forEach(function (fn) { fn(); });
      }
    }
  }

  // ---- Numbers ----------------------------------------------------------------
  // Counts from the number on the page to the new one. A small step rolls in instead.
  function count(el, value, format) {
    if (!el) return;
    var known = typeof value === "number" && isFinite(value);
    var text = format(value);
    if (el._goal === text) return;
    var from = typeof el._num === "number" ? el._num : 0;
    el._goal = text;
    el._num = known ? value : null;
    cancelAnimationFrame(el._frame);
    if (!known || !isFull() || document.hidden || !el.getClientRects().length) {
      el.textContent = text;
      return;
    }
    if (Math.abs(value - from) < 5) {
      el.textContent = text;
      el.animate([{ transform: "translateY(45%)", opacity: 0 }, { transform: "none", opacity: 1 }],
        { duration: 380, easing: "cubic-bezier(.2,.8,.2,1)" });
      return;
    }
    var began = performance.now();
    (function step(now) {
      var t = Math.min(1, Math.max(0, now - began) / 900);
      var eased = 1 - Math.pow(1 - t, 4);
      el.textContent = t < 1 ? format(Math.round(from + (value - from) * eased)) : text;
      if (t < 1) el._frame = requestAnimationFrame(step);
    })(began);
  }

  // ---- Sliding highlight --------------------------------------------------------
  // Puts one highlight behind the .active button of a group and slides it when another button becomes active
  function marker(box) {
    if (!box || box._marker || !window.ResizeObserver) return;
    var mark = document.createElement("i");
    mark.className = "marker";
    mark.setAttribute("aria-hidden", "true");
    box.insertBefore(mark, box.firstChild);
    box.classList.add("has-marker");
    box._marker = mark;
    function place(slide) {
      var on = box.querySelector(".active");
      mark.style.opacity = on ? "" : "0";
      if (!on || !on.offsetWidth) return;
      mark.style.transition = slide ? "" : "none";
      mark.style.width = on.offsetWidth + "px";
      mark.style.height = on.offsetHeight + "px";
      mark.style.transform = "translate(" + on.offsetLeft + "px," + on.offsetTop + "px)";
    }
    new MutationObserver(function () { place(true); })
      .observe(box, { subtree: true, attributes: true, attributeFilter: ["class"] });
    new ResizeObserver(function () { place(false); }).observe(box);
  }

  // ---- Lists ----------------------------------------------------------------------
  // Runs change() (which rebuilds a list), then moves the rows that stayed and brings in the new ones.
  // Rows are matched by _key.
  function list(box, change) {
    if (!isFull() || !box.getClientRects().length) return change();
    var before = {};
    Array.prototype.forEach.call(box.children, function (row) {
      if (row._key) before[row._key] = row.offsetTop;
    });
    change();
    var fresh = 0;
    var moves = Array.prototype.map.call(box.children, function (row) {
      return { row: row, from: before[row._key], to: row.offsetTop };
    });
    moves.forEach(function (m) {
      if (m.from === undefined) {
        m.row.animate([{ opacity: 0, transform: "translateX(-18px)" }, { opacity: 1, transform: "none" }],
          { duration: 420, delay: 45 * fresh++, easing: "cubic-bezier(.2,.8,.2,1)", fill: "backwards" });
      } else if (m.from !== m.to) {
        m.row.animate([{ transform: "translateY(" + (m.from - m.to) + "px)" }, { transform: "none" }],
          { duration: 420, easing: "cubic-bezier(.2,.8,.2,1)" });
      }
    });
  }

  // ---- Colour change ------------------------------------------------------------------
  // The new colours open as a circle from the button that was pressed
  function reveal(source, change) {
    if (!isFull() || !document.startViewTransition) return change();
    var r = source.getBoundingClientRect();
    var x = r.left + r.width / 2, y = r.top + r.height / 2;
    var radius = Math.hypot(Math.max(x, window.innerWidth - x), Math.max(y, window.innerHeight - y));
    var at = " at " + x + "px " + y + "px)";
    root.classList.add("recolour");
    var move = lastReveal = document.startViewTransition(change);
    move.ready.then(function () {
      root.animate({ clipPath: ["circle(0" + at, "circle(" + radius + "px" + at] },
        { duration: 560, easing: "cubic-bezier(.4,0,.2,1)", pseudoElement: "::view-transition-new(root)" });
    }).catch(function () { /* skipped by the browser: the new colours are already on */ });
    move.finished.finally(function () {
      if (lastReveal === move) root.classList.remove("recolour");   // a newer change still needs the class
    });
  }

  if (reduce && reduce.addEventListener) reduce.addEventListener("change", apply);
  document.addEventListener("visibilitychange", function () { if (document.hidden) hides++; });
  window.addEventListener("load", function () { setTimeout(check, 1500); });
  setInterval(check, RECHECK_MS);

  window.StydisMotion = {
    isFull: isFull,
    isOn: isOn,
    choice: function () { return choice; },
    reason: function () { return choice === "auto" ? autoReason() : ""; },
    fps: function () { return fps; },
    set: setChoice,
    onChange: function (fn) { listeners.push(fn); },
    onSlow: null,
    count: count,
    marker: marker,
    list: list,
    reveal: reveal
  };
  apply();
})();
