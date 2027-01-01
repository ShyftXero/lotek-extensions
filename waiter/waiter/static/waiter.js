/* The live parts of Waiter's pages. Captured data is hostile: it reaches the page as text only, through the
 * kit's table or textContent, and no captured address ever becomes a link or a request. */
(function () {
  "use strict";

  function sessionList(container) {
    var table = window.lotekLiveTable.mount(container, {
      storageKey: "waiter.sessions.columns",
      label: "Capture sessions",
      defaultSort: { key: "created_at", dir: "desc" },
      // What is shown by default fits lotek's page in a window of 1280 pixels. A test measures it.
      columns: [
        { key: "name", label: "Session", hrefKey: "url", wide: true },
        { key: "state", label: "State", nowrap: true },
        { key: "address", label: "Address", hidden: true, wide: true },
        { key: "stored_count", label: "Stored" },
        { key: "gap_count", label: "Possible gaps" },
        { key: "rejected_count", label: "Not stored", hidden: true },
        { key: "contact_at", label: "Last server contact", nowrap: true },
        { key: "created_at", label: "Started", nowrap: true },
        { key: "created_by", label: "Started by", hidden: true },
        { key: "server", label: "Server", hidden: true },
        { key: "error", label: "Problem", hidden: true },
        { key: "outcome", label: "How it ended", hidden: true },
        { key: "ended_at", label: "Ended", hidden: true, nowrap: true }
      ]
    });
    var problem = document.createElement("p");
    problem.className = "wt-alert";
    problem.setAttribute("role", "alert");
    problem.hidden = true;
    container.before(problem);

    function refresh() {
      fetch(container.dataset.url, { headers: { Accept: "application/json" } })
        .then(function (response) {
          if (!response.ok) throw new Error("HTTP " + response.status);
          return response.json();
        })
        .then(function (rows) {
          rows.forEach(function (row) { row.name = row.label || "Capture on " + row.server; });
          table.replace(rows); // a session that somebody deleted leaves the list
          table.message("No sessions yet. Start a capture to get an address.");
          problem.hidden = true;
        })
        .catch(function () {
          problem.textContent = "The list is not up to date: the server did not answer. Trying again.";
          problem.hidden = false;
          table.message("The sessions could not be loaded.");
        })
        .then(function () { setTimeout(refresh, 5000); });
    }
    refresh();
  }

  function sessionPage(page) {
    var table = window.lotekLiveTable.mount(document.getElementById("wt-interactions"), {
      storageKey: "waiter.interactions.columns",
      label: "Interactions",
      defaultSort: { key: "seq", dir: "desc" },
      columns: [
        { key: "seq", label: "No.", hrefKey: "url" },
        { key: "occurred_at", label: "Received", nowrap: true },
        { key: "protocol", label: "Protocol" },
        { key: "q_type", label: "DNS type" },
        { key: "remote_address", label: "Source" },
        { key: "full_id", label: "Full id", wide: true },
        { key: "size", label: "Bytes" },
        { key: "unique_id", label: "Unique id", hidden: true },
        { key: "smtp_from", label: "SMTP sender", hidden: true },
        { key: "stored_at", label: "Stored", hidden: true, nowrap: true },
        { key: "truncated", label: "Cut off", hidden: true }
      ]
    });
    table.message("Nothing received yet.");

    function field(name) { return page.querySelector('[data-field="' + name + '"]'); }
    var said = {};
    /** Write only what differs: a new text node would end the reader's focus and selection. The host may
     * have rewritten a time since, so compare with what was said, not with what is shown. */
    function say(name, text) {
      var node = field(name);
      text = text || "";
      if ((name in said ? said[name] : node.textContent) !== text) {
        var focused = node.contains(document.activeElement);
        node.textContent = text;
        if (focused) {
          node.tabIndex = -1;
          node.focus({ preventScroll: true });
        }
      }
      said[name] = text;
      node.hidden = !text;
    }

    function show(status) {
      say("address", status.address || "Waiting for an address");
      copy.hidden = !status.address;
      say("state", status.state);
      say("contact_at", status.contact_at || "None yet");
      say("stored", String(status.stored_count));
      say("error", status.error);
      say("outcome", status.outcome);
      say("rejected", status.rejected_count ? status.rejected_count + " not stored. " + status.rejected_reason : "");
      say("gap", status.gap_count
        ? "Possible capture gaps: " + status.gap_count + ". Last at " + status.gap_at + ": " + status.gap_reason : "");
      page.querySelector('[data-when="running"]').hidden = ["starting", "collecting"].indexOf(status.state) < 0;
      page.querySelector('[data-when="ended"]').hidden = status.active;
    }

    var copy = document.getElementById("wt-copy");
    copy.addEventListener("click", function () {
      var code = field("address");
      // The clipboard needs HTTPS. Without it, select the address so that one keystroke copies it.
      var done = navigator.clipboard ? navigator.clipboard.writeText(code.textContent) : Promise.reject();
      done.then(function () { copy.textContent = "Copied"; }, function () {
        window.getSelection().selectAllChildren(code);
        copy.textContent = "Press Ctrl+C";
      }).then(function () { setTimeout(function () { copy.textContent = "Copy"; }, 2000); });
    });

    var problem = document.getElementById("wt-live-error");
    var stream = new EventSource(page.dataset.stream);
    var silence;
    /** The server says something every second, and a reconnect takes two. Ten without a word are a lost
     * connection, which the browser may not notice for minutes. */
    function heard() {
      problem.hidden = true;
      clearTimeout(silence);
      silence = setTimeout(function () {
        problem.textContent = "This page is not up to date. There is no contact with lotek, so new interactions "
          + "may be missing here. The page goes on when the contact is back.";
        problem.hidden = false;
      }, 10000);
    }
    heard();
    ["open", "waiting", "status", "interactions"].forEach(function (name) { stream.addEventListener(name, heard); });
    stream.addEventListener("status", function (event) { show(JSON.parse(event.data)); });
    stream.addEventListener("interactions", function (event) {
      var rows = JSON.parse(event.data);
      rows.forEach(function (row) { row.url = page.dataset.interactions + row.id; });
      table.upsert(rows);
    });
    stream.addEventListener("end", function () {
      stream.close();
      clearTimeout(silence);
      table.message("This session received nothing.");
    });
    stream.addEventListener("error", function () {
      // The server ends a stream every minute and the browser reconnects by itself. Only CLOSED is final.
      if (stream.readyState !== EventSource.CLOSED) return;
      clearTimeout(silence);
      problem.textContent = "Live updates stopped. Collection goes on. Reload the page to see new interactions.";
      problem.hidden = false;
    });
  }

  var list = document.getElementById("wt-sessions");
  if (list) sessionList(list);
  var page = document.getElementById("wt-session");
  if (page) sessionPage(page);
})();
