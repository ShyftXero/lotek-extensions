/* The Reverse/Callback and Direct command builders.
 *
 * Everything is computed here, in the browser. The page makes one request, and only when the operator
 * presses Save. `build()` is pure and has no DOM, so tests/test_builder.py runs it in node and
 * tests/test_e2e_builder_pivot.py runs the text it returns against a real sshd.
 *
 * Each value ends up in a shell command that somebody pastes. So every field is checked against a narrow
 * character set first, and a form with an invalid field yields no command at all. */
(function (root) {
  "use strict";

  var NAME = /^[A-Za-z0-9][A-Za-z0-9._-]*$/;
  var USER = /^[A-Za-z0-9_][A-Za-z0-9._-]*$/;
  var IPV6 = /^(?=.*:.*:)[0-9A-Fa-f:.]+$/;  // two colons, or 10.0.0.1:22 would pass as a host
  var CIDR = /^[0-9A-Fa-f.:]+(\/\d{1,3})?$/;
  var KEY = /^[A-Za-z0-9._~\/\\][A-Za-z0-9._~:\/\\-]*$/;
  var JUMP = /^(?:([^@]+)@)?(\[[^\]]+\]|[^:\[\]]+)(?::(\d+))?$/;

  function isHost(v) { return NAME.test(v) || IPV6.test(v); }
  function bracket(host) { return host.indexOf(":") === -1 ? host : "[" + host + "]"; }
  function login(user, host) { return user ? user + "@" + host : host; }

  // ── fields ────────────────────────────────────────────────────────────────

  function reader(inputs) {
    var errors = {};
    function raw(name) { return String(inputs[name] == null ? "" : inputs[name]).trim(); }
    function checked(name, ok, message) {
      var v = raw(name);
      if (v && !ok(v)) errors[name] = message;
      return v;
    }
    return {
      errors: errors,
      host: function (name) {
        var v = checked(name, isHost, "use a host name or an IP address");
        if (!v) errors[name] = "required";
        return v;
      },
      user: function (name) {
        return checked(name, function (v) { return USER.test(v); }, "use letters, digits, '.', '-' or '_'");
      },
      number: function (name, fallback, min, max) {
        var v = raw(name);
        if (!v) return fallback;
        var n = /^\d+$/.test(v) ? Number(v) : NaN;
        if (!(n >= min && n <= max)) errors[name] = "use a number from " + min + " to " + max;
        return n;
      },
      key: function (name) {
        return checked(name, function (v) { return KEY.test(v); }, "use a file path without spaces");
      },
      cidr: function (name) {
        return checked(name, function (v) { return CIDR.test(v); }, "use a subnet such as 10.10.5.0/24");
      },
      jumps: function (name) {
        var v = raw(name);
        if (!v) return [];
        return v.split(",").map(function (part) {
          var m = JUMP.exec(part.trim());
          var host = m ? m[2].replace(/^\[|\]$/g, "") : "";
          var port = m && m[3] ? Number(m[3]) : 22;
          if (!m || !isHost(host) || (m[1] && !USER.test(m[1])) || port < 1 || port > 65535) {
            errors[name] = "use user@host:port, with a comma between hops";
          }
          return { user: m ? m[1] : "", host: host, port: port };
        });
      }
    };
  }

  // ── one ssh command line ──────────────────────────────────────────────────

  function jumpList(jumps) {
    return jumps.map(function (j) { return login(j.user, bracket(j.host)) + ":" + j.port; }).join(",");
  }

  /* The options every ssh leg shares, the same ones plan.py puts on a relay leg. */
  function options(windows, o) {
    var out = ["-o UserKnownHostsFile=" + (windows ? "NUL" : "/dev/null"),
      "-o StrictHostKeyChecking=accept-new", "-o LogLevel=ERROR", "-o ExitOnForwardFailure=yes"];
    if (o.keepalive) out.push("-o ServerAliveInterval=" + o.keepalive, "-o ServerAliveCountMax=3");
    // A POSIX shell eats a backslash, and OpenSSH reads C:/path as well as C:\path.
    if (o.key) out.push("-i " + (windows ? o.key : o.key.replace(/\\/g, "/")), "-o IdentitiesOnly=yes");
    if (o.jumps.length) out.push("-J " + jumpList(o.jumps));
    return out;
  }

  function ssh(windows, o) {
    var program = windows ? "ssh.exe" : o.autossh ? "autossh -M 0" : "ssh";
    return [program, o.forward, "-N"].concat(options(windows, o),
      ["-p " + o.port, "--", login(o.user, o.host)]).join(" ");
  }

  function plink(o) {
    var out = ["plink -ssh -N", o.forward];
    if (o.key) out.push("-i " + o.key);
    o.jumps.forEach(function (j) {
      out.push('-proxycmd "plink -ssh -P ' + j.port + " -nc " + bracket(o.host) + ":" + o.port + " " +
        login(j.user, j.host) + '"');
    });
    return out.concat(["-P " + o.port, login(o.user, o.host)]).join(" ");
  }

  function sshuttle(o, cidr) {
    return "sshuttle --dns -e 'ssh " + options(false, o).join(" ") + "' -r " +
      login(o.user, bracket(o.host)) + ":" + o.port + " " + cidr;
  }

  function signIn(o) {
    return (o.key ? "that key signs in" : "your agent or a password signs in") + " at " +
      login(o.user, o.host) + (o.jumps.length
        ? ". Each jump host signs in with your agent or ~/.ssh/config, not with this key" : "");
  }

  /* -J starts a second ssh, and our host key options do not reach it. */
  function jumpKeys(o, where) {
    return o.jumps.length ? " ssh checks a jump host's key as usual: it may ask you, and it stores it in " +
      "known_hosts on " + where + "." : "";
  }

  // ── the two builders ──────────────────────────────────────────────────────

  function direct(f, inputs) {
    var socks = f.number("socks_port", 1080, 1, 65535);
    var cidr = f.cidr("cidr");
    var o = {
      forward: "-D 127.0.0.1:" + socks, host: f.host("anchor_host"), port: f.number("anchor_port", 22, 1, 65535),
      user: f.user("anchor_user"), jumps: f.jumps("jumps"), key: f.key("key"),
      keepalive: f.number("keepalive", 15, 0, 3600)
    };
    var proxy = "Assumes " + signIn(o) + ". Use socks5h://127.0.0.1:" + socks +
      " so that the anchor resolves names." + jumpKeys(o, "this machine");
    var out = [
      { label: "You: OpenSSH", text: ssh(false, o), assumes: proxy },
      { label: "You: Windows OpenSSH", text: ssh(true, o), assumes: proxy },
      o.jumps.length > 1
        ? { label: "You: plink", text: "", assumes: "Not available: plink takes one jump host at most." }
        : { label: "You: plink", text: plink(o), assumes: "Assumes PuTTY's plink, a .ppk key or Pageant, " +
            "and host keys it already trusts. plink stores host keys in the registry." }
    ];
    if (cidr) {
      out.push({ label: "You: sshuttle", text: sshuttle(o, cidr), assumes: "Assumes Linux or macOS with sudo " +
        "here and Python 3 on the anchor. Add -x <your LAN> if it overlaps " + cidr + "." +
        jumpKeys(o, "this machine") });
    }
    return out;
  }

  function reverse(f, inputs) {
    var anchor = f.host("anchor_host");
    var anchorUser = f.user("anchor_user");
    var published = f.number("publish_port", NaN, 1024, 65535);
    if (!published && !f.errors.publish_port) f.errors.publish_port = "required";
    var socks = f.number("socks_port", 1080, 1, 65535);
    var keepalive = f.number("keepalive", 15, 0, 3600);
    // The anchor forwards to its OWN loopback: a cloud box often cannot reach its own public address.
    var call = {
      forward: "-R 127.0.0.1:" + published + ":127.0.0.1:" + f.number("anchor_port", 22, 1, 65535),
      host: f.host("server_host"), port: f.number("server_port", 22, 1, 65535), user: f.user("server_user"),
      jumps: f.jumps("jumps"), key: f.key("key"), keepalive: keepalive,
      autossh: inputs.autossh === true
    };
    var back = {
      forward: "-D 127.0.0.1:" + socks, host: "127.0.0.1", port: published, user: anchorUser, jumps: [],
      key: f.key("server_key"), keepalive: keepalive
    };
    var onAnchor = "Assumes " + signIn(call) + ", and sshd listens on the anchor." +
      jumpKeys(call, "the anchor");
    var onServer = "Assumes the anchor has called back, and " + signIn(back) +
      " (the anchor's sshd). Use socks5h://127.0.0.1:" + socks + " on the server.";
    return [
      { label: "1. On " + anchor + (call.autossh ? ": autossh" : ": OpenSSH"), text: ssh(false, call),
        assumes: onAnchor + (call.autossh ? " autossh must be installed there." : "") },
      { label: "1. On " + anchor + ": Windows OpenSSH", text: ssh(true, call),
        assumes: onAnchor + (call.autossh ? " It does not reconnect: autossh is not for Windows." : "") },
      { label: "2. On the server: OpenSSH", text: ssh(false, back), assumes: onServer }
    ];
  }

  function build(transport, inputs) {
    var f = reader(inputs);
    var commands = (transport === "reverse" ? reverse : direct)(f, inputs);
    return { errors: f.errors, commands: Object.keys(f.errors).length ? [] : commands };
  }

  if (typeof module !== "undefined" && module.exports) { module.exports = { build: build }; return; }

  // ── the page ──────────────────────────────────────────────────────────────

  var form = root.document.getElementById("builder");
  if (!form) return;
  var out = root.document.getElementById("builder-out");
  var save = root.document.getElementById("builder-save");
  var message = root.document.getElementById("builder-message");
  var current = [];

  function el(tag, className, text) {
    var node = root.document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
  }

  function readInputs() {
    var inputs = {};
    form.querySelectorAll("[data-input]").forEach(function (i) {
      // For text that is not a number the browser gives "", which would mean "use the default".
      inputs[i.name] = i.type === "checkbox" ? i.checked
        : i.validity.badInput ? "not a number" : i.value.trim();
    });
    return inputs;
  }

  function render() {
    var built = build(form.dataset.transport, readInputs());
    current = built.commands;
    form.querySelectorAll("[data-input]").forEach(function (i) {
      var problem = built.errors[i.name];
      var wrong = Boolean(problem) && problem !== "required";
      var hint = root.document.getElementById("error-" + i.name);
      i.setAttribute("aria-invalid", String(wrong));
      if (hint) hint.textContent = wrong ? problem : "";
    });
    save.disabled = current.length === 0;
    out.replaceChildren();
    if (!current.length) {
      var missing = Object.keys(built.errors).filter(function (n) { return built.errors[n] === "required"; })
        .map(function (n) { return form.elements[n].dataset.label; });
      out.append(el("p", "note", missing.length ? "Fill in: " + missing.join(", ") + "."
        : "Correct the marked fields to get the commands."));
    }
    current.forEach(function (c) {
      var box = el("section", "pane command");
      var head = el("div", "row command-head");
      head.append(el("h3", "", c.label));
      box.append(head);
      if (c.text) {
        var text = el("pre", "", c.text);
        var copy = el("button", "btn", "Copy");
        copy.type = "button";
        copy.setAttribute("aria-label", "Copy " + c.label);
        copy.addEventListener("click", function () { root.sshimCopy(text, copy); });
        head.append(copy);
        box.append(text);
      }
      box.append(el("p", "sub", c.assumes));
      out.append(box);
    });
  }

  form.addEventListener("input", render);
  form.addEventListener("submit", function (event) {
    event.preventDefault();
    if (!current.length) return;
    save.disabled = true;
    message.textContent = "Saving…";
    root.fetch(form.dataset.saveUrl, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({
        transport: form.dataset.transport,
        client: form.elements.client.value,
        engagement: form.elements.engagement.value,
        note: form.elements.note.value,
        inputs: readInputs(),
        commands: current.filter(function (c) { return c.text; })
          .map(function (c) { return { label: c.label, text: c.text }; })
      })
    }).then(function (response) {
      return response.json().catch(function () { return {}; }).then(function (body) {
        if (!response.ok || !body.url) throw new Error(body.error || "the server refused it (" + response.status + ")");
        root.location.assign(body.url);
      });
    }).catch(function (error) {
      save.disabled = false;
      message.textContent = "Not saved: " + error.message + ". The commands above still work.";
    });
  });
  render();
})(typeof window !== "undefined" ? window : globalThis);
