// SUSE EP Studio UI helpers: live Terraform log (Server-Sent Events) and copy buttons.
// Everything else is plain HTMX in the templates.

(function () {
  "use strict";

  // Connect every [data-stream] log viewer found in `root` to its SSE endpoint.
  function initLogViewers(root) {
    root.querySelectorAll("[data-stream]").forEach(function (box) {
      if (box.dataset.started) return;
      box.dataset.started = "1";
      followLog(box);
    });
  }

  function followLog(box) {
    var out = box.querySelector("[data-output]");
    var state = box.querySelector("[data-state]");
    var step = box.querySelector("[data-step]");
    var runLabel = box.querySelector("[data-run]");
    var elapsed = box.querySelector("[data-elapsed]");
    var follow = box.querySelector("[data-follow]");
    // The timer counts from the start of the run (sent by the server), not from when the page was
    // opened; once the run is over it shows how long it took.
    var started = null;
    function showElapsed(until) {
      if (started === null) return;
      var s = Math.max(0, Math.floor((until - started) / 1000));
      elapsed.textContent = Math.floor(s / 60) + "m " + (s % 60) + "s";
    }
    var timer = setInterval(function () { showElapsed(Date.now()); }, 1000);

    function setState(text, cls) {
      state.textContent = text;
      state.className = "badge " + cls;
    }

    var source = new EventSource(box.dataset.stream);

    source.addEventListener("run", function (e) {
      var info = JSON.parse(e.data);
      runLabel.textContent = "· run #" + info.run + " (" + info.action + ")";
      started = Date.parse(info.started_at) || Date.now();
      showElapsed(Date.now());
      setState("running", "busy");
    });

    source.onmessage = function (e) {
      out.textContent += e.data + "\n";
      // Show the most recent resource line as the current step.
      var m = e.data.match(/^([\w.\[\]"-]+): (Creating|Destroying|Still creating|Still destroying|Creation complete|Destruction complete)/);
      if (m) step.textContent = e.data;
      if (follow.checked) out.scrollTop = out.scrollHeight;
    };

    source.addEventListener("end", function (e) {
      source.close();
      clearInterval(timer);
      var info = {};
      try { info = JSON.parse(e.data); } catch (err) { /* "no run found" */ }
      if (info.started_at) started = Date.parse(info.started_at);
      if (info.finished_at) showElapsed(Date.parse(info.finished_at));
      var ok = info.run_status === "succeeded";
      setState(info.status || "finished", ok ? "ok" : "bad");
      step.textContent = ok
        ? "Finished: deployment is " + info.status + "."
        : "Finished with errors: see the end of the log.";
      if (follow.checked) out.scrollTop = out.scrollHeight;
      // Lets the lab page refresh its summary (status, URLs, buttons).
      document.body.dispatchEvent(new CustomEvent("deployment-finished"));
    });

    source.onerror = function () {
      // EventSource retries by itself; show it, but do not spam.
      if (source.readyState === EventSource.CONNECTING) setState("reconnecting…", "busy");
    };
  }

  // Copy-to-clipboard buttons: <button data-copy="value">.
  document.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-copy]");
    if (!btn) return;
    navigator.clipboard.writeText(btn.dataset.copy).then(function () {
      var old = btn.textContent;
      btn.textContent = "copied";
      setTimeout(function () { btn.textContent = old; }, 1200);
    });
  });

  // Create form and lab page: <button data-add-ip="1.2.3.4" data-target="field-id"> appends the address to the field.
  document.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-add-ip]");
    if (!btn) return;
    var field = document.getElementById(btn.dataset.target);
    var ip = btn.dataset.addIp;
    var current = field.value.split(/[\s,;]+/).filter(Boolean);
    if (current.indexOf(ip) === -1 && current.indexOf(ip + "/32") === -1) current.push(ip);
    field.value = current.join(", ");
    field.focus();
  });

  // Error responses from hx-post buttons (409/422) go into the target as a message.
  document.addEventListener("htmx:beforeSwap", function (e) {
    if (e.detail.xhr.status >= 400 && e.detail.xhr.status < 500) {
      e.detail.shouldSwap = true;
      e.detail.isError = false;
    }
  });

  // Lab page: notice operations started elsewhere (TTL auto-destroy, another tab, the CLI).
  // Every 10 s, if the lab has a run newer than the page knows, reload following it live.
  function watchForNewRuns() {
    var el = document.querySelector("[data-watch-runs]");
    if (!el) return;
    var known = Number(el.dataset.lastRun || 0);
    setInterval(function () {
      fetch("/api/deployments/" + el.dataset.depId)
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (d) {
          if (!d || !d.runs.length) return;
          var newest = d.runs[d.runs.length - 1].id;
          if (newest > known) window.location.href = "/instances/" + el.dataset.depId + "?follow=" + known;
        })
        .catch(function () {});
    }, 10000);
  }

  document.addEventListener("DOMContentLoaded", function () { initLogViewers(document); watchForNewRuns(); });
  document.addEventListener("htmx:afterSettle", function (e) { initLogViewers(e.detail.elt); });
})();
