/* A remote session in the browser: guacamole-common-js over Registrar's WebSocket bridge. */
(function () {
  'use strict';
  const root = document.getElementById('remote');
  const config = JSON.parse(root.dataset.config);
  const $ = (id) => document.getElementById(id);
  const screen = $('rs-screen'), status = $('rs-status'), form = $('rs-open');
  let client = null, tunnel = null, files = null, folder = '/', poll = 0, secrets = [];

  function say(text, bad) {
    status.textContent = text;
    status.classList.toggle('bad', Boolean(bad));
  }

  /* Like Guacamole.WebSocketTunnel, but the credentials travel in the first frame, never in the URL,
     and the reason for an end reaches the person. */
  function Tunnel(url, hello) {
    Guacamole.Tunnel.call(this);
    const self = this, State = Guacamole.Tunnel.State, parser = new Guacamole.Parser();
    let socket = null;
    parser.oninstruction = function (opcode, args) {
      if (opcode === '') { self.setUUID(args[0]); self.setState(State.OPEN); return; }
      if (self.oninstruction) self.oninstruction(opcode, args);
    };
    this.connect = function () {
      self.setState(State.CONNECTING);
      socket = new WebSocket(url);
      socket.onopen = function () { socket.send(JSON.stringify(hello)); hello = null; };
      socket.onmessage = function (event) { parser.receive(event.data); };
      socket.onclose = function (event) {
        if (self.state === State.CLOSED) return;
        /* A reason the server gave came before this, as an error instruction. */
        if (event.code !== 1000) self.reason = self.reason || event.reason || 'the connection was lost';
        self.setState(State.CLOSED);
      };
    };
    this.disconnect = function () { self.setState(State.CLOSED); if (socket) socket.close(); };
    this.sendMessage = function (...elements) {
      if (self.isConnected() && socket.readyState === WebSocket.OPEN) {
        socket.send(Guacamole.Parser.toInstruction(elements));
      }
    };
  }

  const ratio = () => window.devicePixelRatio || 1;

  function connect(hello) {
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    root.classList.add('active');
    hello.width = Math.round(screen.clientWidth * ratio());
    hello.height = Math.round(screen.clientHeight * ratio());
    hello.dpi = Math.round(96 * ratio());
    tunnel = new Tunnel(proto + '//' + location.host + config.ws, hello);
    client = new Guacamole.Client(tunnel);
    const display = client.getDisplay();
    screen.replaceChildren(display.getElement());
    say('Connecting…');

    tunnel.onuuid = function () {
      root.classList.add('live');
      say(config.mode === 'view' ? 'Watching' : 'Connected');
      refresh();
      poll = setInterval(refresh, 5000);
      screen.focus();
    };
    tunnel.onstatechange = function (state) {
      if (state === Guacamole.Tunnel.State.CLOSED) ended(tunnel.reason);
    };
    /* The first picture is here, so the session has a terminal that can take a clipboard. */
    client.onstatechange = function (state) {
      if (state === Guacamole.Client.State.CONNECTED && $('rs-clip-send')) $('rs-clip-send').disabled = false;
    };
    client.onerror = function (error) { tunnel.reason = tunnel.reason || error.message; };
    display.onresize = fit;
    client.onclipboard = fromRemote;
    client.onfilesystem = function (object) { files = object; root.classList.add('files'); };
    if (config.mode === 'control') control(display);
    client.connect();
  }

  function ended(reason) {
    clearInterval(poll);
    secrets = [];
    root.classList.remove('live', 'files');
    $('rs-side').hidden = true;
    say(reason ? 'Ended: ' + reason : 'The session ended.', Boolean(reason));
    $('rs-again').hidden = false;
  }

  /* The opener's window sets the size of the session. Everybody else scales the picture to fit. */
  function fit() {
    const display = client.getDisplay();
    if (!display.getWidth()) return;
    display.scale(config.join
      ? Math.min(screen.clientWidth / display.getWidth(), screen.clientHeight / display.getHeight())
      : 1 / ratio());
  }
  let resizing = 0;
  new ResizeObserver(function () {
    clearTimeout(resizing);
    resizing = setTimeout(function () {
      if (!client || !root.classList.contains('live')) return;
      if (!config.join) {
        client.sendSize(Math.round(screen.clientWidth * ratio()), Math.round(screen.clientHeight * ratio()));
      }
      fit();
    }, 150);
  }).observe(screen);

  function control(display) {
    const mouse = new Guacamole.Mouse(display.getElement());
    mouse.onEach(['mousedown', 'mouseup', 'mousemove'], function (event) {
      if (event.type === 'mousedown') screen.focus();
      client.sendMouseState(event.state, true);
    });
    const keyboard = new Guacamole.Keyboard(screen);
    const down = new Set();
    keyboard.onkeydown = function (key) {
      down.add(key);
      /* The session takes every key, Tab too. Ctrl+Alt+Shift gives the keyboard back to the page. */
      const held = (left) => down.has(left) || down.has(left + 1);
      if (held(0xFFE3) && held(0xFFE9) && held(0xFFE1)) {
        keyboard.reset(); down.clear(); $('rs-leave').focus();
        return false;
      }
      client.sendKeyEvent(1, key);
      return false;
    };
    keyboard.onkeyup = function (key) { down.delete(key); client.sendKeyEvent(0, key); };
    screen.addEventListener('blur', function () { keyboard.reset(); down.clear(); });
  }

  /* ── clipboard ──
     Everybody who controls the session can paste what it holds. So the page never sends the person's
     clipboard by itself, only what they send from the drawer, and never the login of this session. */
  function fromRemote(stream, mimetype) {
    if (!mimetype.startsWith('text/')) return;
    const reader = new Guacamole.StringReader(stream);
    let text = '';
    reader.ontext = function (part) { text += part; };
    reader.onend = function () {
      $('rs-clip').value = text;
      if (navigator.clipboard) navigator.clipboard.writeText(text).catch(function () {});
    };
  }
  function toRemote(text) {
    if (secrets.some((secret) => text.includes(secret))) {
      clipNote('Not sent: this holds the key or passphrase of this session.', true);
      return;
    }
    const writer = new Guacamole.StringWriter(client.createClipboardStream('text/plain'));
    for (let i = 0; i < text.length; i += 4096) writer.sendText(text.slice(i, i + 4096));
    writer.sendEnd();
    clipNote('Sent. Ctrl+Shift+V pastes it in the terminal.');
  }
  function clipNote(text, bad) {
    $('rs-clip-note').textContent = text;
    $('rs-clip-note').classList.toggle('bad', Boolean(bad));
  }

  /* ── files ── */
  const Code = Guacamole.Status.Code;
  const DIRECTORY = Guacamole.Object.STREAM_INDEX_MIMETYPE;
  const nameOf = (path) => path.replace(/\/+$/, '').split('/').pop();

  function row(label, kind, action) {
    const item = document.createElement('li'), button = document.createElement('button');
    button.type = 'button';
    button.className = kind;
    button.textContent = label;
    button.addEventListener('click', action);
    item.append(button);
    return item;
  }
  function list(path, done) {
    folder = path;
    $('rs-path').textContent = path;
    $('rs-files').replaceChildren();
    note('Loading…');
    files.requestInputStream(path, function (stream, mimetype) {
      if (mimetype !== DIRECTORY) { stream.sendAck('not a folder', Code.UNSUPPORTED); return; }
      stream.sendAck('OK', Code.SUCCESS);
      const reader = new Guacamole.JSONReader(stream);
      reader.onprogress = function () { stream.sendAck('OK', Code.SUCCESS); };
      reader.onend = function () {
        if (path !== folder) return;
        const found = Object.entries(reader.getJSON());
        const isFolder = (entry) => entry[1] === DIRECTORY;
        found.sort((a, b) => isFolder(b) - isFolder(a) || nameOf(a[0]).localeCompare(nameOf(b[0])));
        const rows = found.map((entry) => isFolder(entry)
          ? row(nameOf(entry[0]) + '/', 'dir', () => list(entry[0]))
          : row(nameOf(entry[0]), 'file', () => download(entry[0])));
        if (path !== '/') rows.unshift(row('..', 'dir', () => list(path.replace(/\/+[^/]*\/*$/, '') || '/')));
        $('rs-files').replaceChildren(...rows);
        note(done || (found.length ? '' : 'This folder is empty.'));
      };
    });
  }
  function note(text, bad) {
    $('rs-note').textContent = text;
    $('rs-note').classList.toggle('bad', Boolean(bad));
  }
  function download(path) {
    note('Downloading ' + nameOf(path) + '…');
    files.requestInputStream(path, function (stream, mimetype) {
      stream.sendAck('OK', Code.SUCCESS);
      const reader = new Guacamole.BlobReader(stream, mimetype);
      reader.onprogress = function () {
        note('Downloading ' + nameOf(path) + ': ' + Math.round(reader.getLength() / 1024) + ' KB');
        stream.sendAck('OK', Code.SUCCESS);
      };
      reader.onend = function () {
        const link = document.createElement('a');
        link.href = URL.createObjectURL(reader.getBlob());
        link.download = nameOf(path);
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 10000);
        note('Downloaded ' + nameOf(path) + '.');
      };
    });
  }
  function upload(file) {
    const target = folder.replace(/\/*$/, '/') + file.name;
    const stream = files.createOutputStream(file.type || 'application/octet-stream', target);
    const into = folder;
    const failed = (reason) => note('Upload failed: ' + (reason.message || 'the server refused it'), true);
    note('Uploading ' + file.name + '…');
    /* The first answer says whether the file may be written. Only then does the writer take over. */
    stream.onack = function (answer) {
      if (answer.isError()) { failed(answer); return; }
      const writer = new Guacamole.BlobWriter(stream);
      writer.onprogress = function (blob, sent) {
        note('Uploading ' + file.name + ': ' + Math.round(100 * sent / (blob.size || 1)) + '%');
      };
      writer.oncomplete = function () {
        writer.sendEnd();
        const done = 'Uploaded ' + file.name + '.';
        if (folder === into) list(into, done); else note(done);
      };
      writer.onerror = function (blob, offset, error) { failed(error); };
      writer.sendBlob(file);
    };
  }

  /* ── toolbar ── */
  function refresh() {
    fetch(config.sessions + tunnel.uuid + '/status').then((r) => r.ok ? r.json() : null).then(function (now) {
      if (!now) return;
      $('rs-people').textContent = now.people.map(
        (p) => p.name + (p.mode === 'view' ? ' (watching)' : '')).join(', ');
      if ($('rs-share') && document.activeElement !== $('rs-share')) $('rs-share').value = now.share;
    }).catch(function () {});
  }
  function on(id, event, run) { const node = $(id); if (node) node.addEventListener(event, run); }

  on('rs-share', 'change', function () {
    const body = new FormData();
    body.set('share', this.value);
    body.set('csrf_token', root.dataset.csrf);
    fetch(config.sessions + tunnel.uuid + '/share', {method: 'POST', body: body}).then(function (r) {
      if (!r.ok) throw new Error(r.status);
      say($('rs-share').value === 'off' ? 'Connected' : 'Shared');
    }).catch(function () { say('Sharing did not change.', true); refresh(); });
  });
  on('rs-popout', 'click', function () {
    window.open(config.sessions + tunnel.uuid + '?popout=1&mode=' + config.mode,
                'registrar-' + tunnel.uuid, 'width=1100,height=760');
  });
  on('rs-full', 'click', function () {
    if (document.fullscreenElement) document.exitFullscreen(); else root.requestFullscreen();
  });
  on('rs-leave', 'click', function () { client.disconnect(); });
  on('rs-again', 'click', function () { location.reload(); });
  for (const [button, panel] of [['rs-clip-open', 'rs-clip-panel'], ['rs-files-open', 'rs-files-panel']]) {
    on(button, 'click', function () {
      const show = $(panel).hidden;
      for (const id of ['rs-clip-panel', 'rs-files-panel']) $(id).hidden = true;
      $(panel).hidden = !show;
      $('rs-side').hidden = !show;
      if (show && panel === 'rs-files-panel') list(folder);
    });
  }
  on('rs-clip-send', 'click', function () { toRemote($('rs-clip').value); });
  on('rs-upload', 'change', function () { for (const file of this.files) upload(file); this.value = ''; });
  window.addEventListener('beforeunload', function () { if (client) client.disconnect(); });

  on('rs-keyfile', 'change', function () {
    if (this.files[0]) this.files[0].text().then(function (text) { form.private_key.value = text; });
    this.value = '';
  });
  if (form) form.addEventListener('submit', function (event) {
    event.preventDefault();
    const hello = {username: form.username.value, private_key: form.private_key.value,
                   passphrase: form.passphrase.value};
    secrets = [hello.private_key.trim(), hello.passphrase].filter(Boolean);
    form.private_key.value = form.passphrase.value = '';
    connect(hello);
  });
  if (config.join) connect({});
})();
