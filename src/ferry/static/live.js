// ferry live run view (#156). The server renders every fragment; this script only places them, keeps
// what the reader is looking at still, ticks the clock, and swaps in the sealed record at the end.
// No dependencies, no build step. Without it the page is a correct snapshot.
(function () {
  "use strict";
  var main = document.getElementById("main");
  if (!main) return;
  var reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var skew = 0; // server clock - local clock, seconds

  document.addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest("[data-act=expand]");
    if (!b) return;
    var rows = document.querySelectorAll("#changes > details");
    var open = !Array.prototype.every.call(rows, function (d) { return d.open; });
    rows.forEach(function (d) { d.open = open; });
    b.textContent = open ? "Collapse all" : "Expand all";
  });

  function bar() { return document.getElementById("bar"); }
  function readSkew() {
    var b = bar();
    if (b && b.dataset.now) skew = parseFloat(b.dataset.now) - Date.now() / 1000;
  }
  function now() { return Date.now() / 1000 + skew; }
  function dur(s) {
    s = Math.max(0, Math.floor(s));
    if (s < 60) return s + "s";
    var m = Math.floor(s / 60), r = s % 60;
    if (m < 60) return m + "m " + (r < 10 ? "0" : "") + r + "s";
    var h = Math.floor(m / 60); m = m % 60;
    return h + "h " + (m < 10 ? "0" : "") + m + "m";
  }
  function mins(s) { return Math.max(1, Math.round(s / 60)); }

  function tick() {
    var b = bar();
    if (!b || !b.dataset.started) return;
    var started = parseFloat(b.dataset.started), t = now(), el;
    if ((el = b.querySelector("[data-tick=elapsed]"))) el.textContent = dur(t - started);
    var eta = b.querySelector(".eta[data-eta-lo]");
    if (eta && (el = eta.querySelector("[data-tick=eta]"))) {
      var lo = parseFloat(eta.dataset.etaLo), hi = parseFloat(eta.dataset.etaHi), gone = t - started;
      var u = "usually " + eta.dataset.usually;
      if (gone > hi) el.textContent = "Longer than usual (" + u + ")";
      else {
        var a = mins(Math.max(0, lo - gone)), z = mins(hi - gone);
        el.textContent = (gone < lo ? "about " + (a === z ? z : a + "–" + z) : "about " + z) + " min left · " + u;
      }
    }
    var l2 = b.querySelector(".l2[data-waiting]");
    if (l2 && (el = l2.querySelector("[data-tick=waiting]"))) {
      var last = parseFloat(l2.dataset.lastAnswer), ts = parseFloat(l2.dataset.taskStarted);
      var peers = Math.max(1, last - ts), quiet = t - last;
      el.textContent = quiet > Math.max(10, 2 * peers)
        ? " · ◔ waiting on " + l2.dataset.waiting + " for " + dur(t - ts) + ", peers took ~" + dur(peers)
        : "";
    }
  }

  if (!main.dataset.live) return; // a sealed record: expand-all only

  readSkew();
  setInterval(tick, 1000);
  tick();

  var sr = function (text) {
    var r = document.getElementById("sr");
    if (r) r.textContent = text;
  };
  var parse = function (html) {
    var t = document.createElement("template");
    t.innerHTML = html;
    return t.content.firstElementChild;
  };

  // --- keep the reader's place ---
  function barH() { var b = bar(); return b ? b.getBoundingClientRect().height : 0; }
  function anchor(openedOnly) {
    // What the reader opened (a change, a host), nearest the middle of the screen; rows that open by
    // themselves (Unexpected, the board) only when nothing else is there.
    var top = barH(), mid = (top + window.innerHeight) / 2, best = null, bestD = Infinity;
    ["#changes details[open][id], details[open][id^=host-]", "#main details[open][id]"].some(function (sel) {
      document.querySelectorAll(sel).forEach(function (d) {
        if (d.id === "details") return;
        var r = d.getBoundingClientRect();
        if (r.bottom <= top || r.top >= window.innerHeight) return;
        var dist = Math.abs(Math.max(r.top, top) - mid);
        if (dist < bestD) { best = d; bestD = dist; }
      });
      return !!best;
    });
    if (best) return best.matches("#changes details, details[id^=host-]") || !openedOnly ? best : null;
    if (openedOnly) return null;
    var el = document.elementFromPoint(window.innerWidth / 2, mid);
    while (el && el !== main && !el.id) el = el.parentElement;
    return el && el !== main && el.id !== "bar" ? el : null;
  }
  function still(fn) {
    // At the very top only a row the reader opened is held in place (new things may push the rest).
    var a = window.scrollY > 0 ? anchor() : anchor(true), y0 = a ? a.getBoundingClientRect().top : 0;
    var id = a && a.id;
    fn();
    if (a && !document.body.contains(a)) a = id ? document.getElementById(id) : null; // replaced: same id
    if (a) {
      var dy = a.getBoundingClientRect().top - y0;
      if (Math.abs(dy) > 0.5) window.scrollBy(0, dy);
    }
  }

  // --- new rows: pill, follow ---
  var unread = [];
  var pill = document.getElementById("pill");
  var follow = document.getElementById("follow");
  function showPill() {
    unread = unread.filter(function (el) { return document.body.contains(el) && el.classList.contains("new"); });
    if (!pill) return;
    pill.hidden = unread.length === 0;
    pill.textContent = unread.length + " new change" + (unread.length === 1 ? "" : "s") + " ↓";
  }
  var seen = "IntersectionObserver" in window ? new IntersectionObserver(function (es) {
    es.forEach(function (e) {
      if (e.isIntersecting) { e.target.classList.remove("new"); seen.unobserve(e.target); }
    });
    showPill();
  }) : null;
  if (pill) pill.addEventListener("click", function () {
    if (unread[0]) unread[0].scrollIntoView({ block: "center", behavior: reduced ? "auto" : "smooth" });
  });
  window.addEventListener("wheel", function (e) { if (e.deltaY < 0 && follow) follow.checked = false; }, { passive: true });
  window.addEventListener("touchmove", function () { if (follow) follow.checked = false; }, { passive: true });

  // --- patches ---
  var held = [], hold = document.getElementById("hold"), heldEl = document.getElementById("held");
  if (hold) hold.addEventListener("change", function () {
    if (!hold.checked) { var q = held; held = []; heldEl.textContent = ""; run(q); }
  });

  function openIds(root) {
    var ids = {};
    root.querySelectorAll("details[open][id]").forEach(function (d) { ids[d.id] = 1; });
    return ids;
  }
  function keepOpen(el, ids) {
    if (el.matches && el.matches("details[id]")) el.open = !!ids[el.id] || el.open;
    el.querySelectorAll && el.querySelectorAll("details[id]").forEach(function (d) {
      if (ids[d.id]) d.open = true;
    });
  }

  function one(p) {
    var el;
    switch (p.op) {
      case "html":
        el = document.getElementById(p.id);
        if (!el) return;
        var was = openIds(el), wasOpen = el.open, fresh = parse(p.html);
        if (!fresh) return;
        if (el.tagName === "DETAILS") fresh.open = wasOpen;
        keepOpen(fresh, was);
        el.replaceWith(fresh);
        if (p.id === "bar") { readSkew(); tick(); }
        return;
      case "append":
        if (document.getElementById(p.id)) return;
        var parent = document.getElementById(p.parent);
        if (!parent) return;
        el = parse(p.html);
        if (!el) return;
        parent.appendChild(el);
        if (p.parent === "changes") {
          if (follow && follow.checked) {
            el.scrollIntoView({ block: "end", behavior: "auto" });
          } else if (el.getBoundingClientRect().top > window.innerHeight) {
            el.classList.add("new"); unread.push(el); if (seen) seen.observe(el);
          }
        }
        return;
      case "text":
        el = document.getElementById(p.id);
        if (el) el.textContent = p.text;
        return;
      case "show":
        el = document.getElementById(p.id);
        if (el) el.hidden = !p.show;
        return;
      case "title":
        document.title = p.text;
        return;
      case "announce":
        sr(p.text);
        return;
    }
  }
  function run(list) {
    if (!list.length) return;
    still(function () { list.forEach(one); });
    showPill();
  }

  var queue = [], scheduled = false;
  function enqueue(p) {
    if (hold && hold.checked && !(p.op === "html" && p.id === "bar") && p.op !== "title") {
      held.push(p);
      heldEl.textContent = held.length + " update(s) held";
      return;
    }
    queue.push(p);
    if (!scheduled) {
      scheduled = true;
      requestAnimationFrame(function () { scheduled = false; var q = queue; queue = []; run(q); });
    }
  }

  // --- the end: swap in the sealed record without a reload ---
  var es;
  function seal(p) {
    if (es) es.close();
    fetch(location.pathname, { credentials: "same-origin", headers: { Accept: "text/html" } })
      .then(function (r) { return r.text(); })
      .then(function (text) {
        var doc = new DOMParser().parseFromString(text, "text/html");
        var fresh = doc.getElementById("main");
        if (!fresh) { location.reload(); return; }
        var ids = openIds(main);
        still(function () {
          fresh = document.adoptNode(fresh);
          keepOpen(fresh, ids);
          main.replaceWith(fresh);
          main = fresh;
        });
        document.title = doc.title;
        sr("Run ended: " + (p.verdict || "").replace(/[*_`]/g, "") + ". Record sealed.");
      })
      .catch(function () { location.reload(); });
  }

  function connect() {
    var base = main.dataset.base || "";
    var url = base + "/runs/" + main.dataset.run + "/events?after=" + (main.dataset.seq || "0");
    es = new EventSource(url, { withCredentials: true });
    es.addEventListener("patch", function (e) {
      try { enqueue(JSON.parse(e.data)); } catch (x) { /* a bad frame is skipped */ }
    });
    es.addEventListener("seal", function (e) {
      var p = {}; try { p = JSON.parse(e.data); } catch (x) {}
      // apply what is queued first, then seal
      var q = queue.concat(held); queue = []; held = []; run(q);
      seal(p);
    });
    es.addEventListener("end", function (e) {
      var p = {}; try { p = JSON.parse(e.data); } catch (x) {}
      es.close();
      if (p.html) one({ op: "html", id: "bar", html: p.html });
      sr("Run ended: " + (p.word || "ended") + (p.reason ? ": " + p.reason : ""));
    });
  }
  connect();
})();
