// One remote session (SSH, RDP or VNC) in the page, over Registrar's WebSocket. See registrar/tunnel.py.
(function () {
  'use strict';
  const byId = (id) => document.getElementById(id);
  const root = byId('rs'), stage = byId('rs-stage'), screen = byId('rs-screen'), form = byId('rs-form');
  const status = byId('rs-status'), errorBox = byId('rs-error');
  const disconnectBtn = byId('rs-disconnect'), popoutBtn = byId('rs-popout'), fullBtn = byId('rs-full');
  const isPopout = Boolean(root.dataset.popout);
  const Client = Guacamole.Client, Tunnel = Guacamole.Tunnel;

  let client = null;     // the running session, or null
  let keyboard = null;
  let credentials = null; // in memory only; the popped out window reads them from here

  // What the codes guacd sends mean to the person at the form.
  function explain(code) {
    const box = 'port ' + root.dataset.port + ' of the server';
    switch (code) {
      case 0x0200: case 0x0203: case 0x0208: case 0x0209:
        return 'The session could not be opened. Is ' + root.dataset.protocol.toUpperCase() + ' running on the server?';
      case 0x0202: case 0x0207:
        // guacd reports a refused VNC password as this, too.
        return (root.dataset.protocol === 'vnc' ? 'Wrong password, or nothing answers on ' : 'Nothing answers on ') + box
          + '. A new server needs a few minutes, and its firewall admits guacd only.';
      case 0x020A: case 0x020B: return 'The server ended the session.';
      case 0x0301: case 0x0303: return 'The server refused these credentials.';
      default: return 'The session ended with an error (code ' + code + ').';
    }
  }

  function setStatus(text, state) {
    status.textContent = text;
    status.dataset.state = state || '';
  }

  // Size in device pixels, so text stays sharp on a dense screen; the display is scaled back to fit.
  function viewport() {
    const ratio = window.devicePixelRatio || 1;
    return {
      width: Math.round(stage.clientWidth * ratio),
      height: Math.round(stage.clientHeight * ratio),
      dpi: Math.round(96 * ratio),
    };
  }

  function rescale() {
    const display = client && client.getDisplay();
    if (!display || !display.getWidth() || !display.getHeight()) return;
    // Never above 1: a server that keeps its own size is shown whole, not blurred.
    display.scale(Math.min(stage.clientWidth / display.getWidth(), stage.clientHeight / display.getHeight(), 1));
  }

  // Guacamole's own WebSocket tunnel puts its data in the URL, where logs keep it. This one sends the
  // credentials as the first message.
  function makeTunnel(opening) {
    const tunnel = new Tunnel();
    const parser = new Guacamole.Parser();
    let socket = null;
    parser.oninstruction = (opcode, args) => tunnel.oninstruction && tunnel.oninstruction(opcode, args);
    tunnel.connect = () => {
      tunnel.setState(Tunnel.State.CONNECTING);
      const scheme = location.protocol === 'https:' ? 'wss://' : 'ws://';
      socket = new WebSocket(scheme + location.host + root.dataset.ws);
      socket.onopen = () => {
        socket.send(JSON.stringify(opening));
        tunnel.setState(Tunnel.State.OPEN);
      };
      socket.onmessage = (ev) => parser.receive(ev.data);
      socket.onclose = () => tunnel.setState(Tunnel.State.CLOSED);
    };
    tunnel.disconnect = () => { if (socket) socket.close(); };
    tunnel.sendMessage = (...elements) => {
      if (tunnel.isConnected() && socket.readyState === WebSocket.OPEN) {
        socket.send(Guacamole.Parser.toInstruction(elements));
      }
    };
    return tunnel;
  }

  function connect() {
    errorBox.hidden = true;
    form.hidden = true;
    screen.hidden = false;
    disconnectBtn.hidden = false;
    setStatus('Connecting…');

    const tunnel = makeTunnel(Object.assign({}, credentials, viewport()));
    const session = client = new Client(tunnel);
    const display = session.getDisplay();
    let failure = '';
    let wasConnected = false;
    let ended = false;

    function end() {
      if (ended) return;
      ended = true;
      session.disconnect();
      keyboard.onkeydown = keyboard.onkeyup = null;
      client = null;
      screen.replaceChildren();
      screen.hidden = true;
      form.hidden = false;
      disconnectBtn.hidden = true;
      setStatus(wasConnected && !failure ? 'Session ended' : 'Not connected');
      if (!failure && !wasConnected) failure = 'The connection closed before the session opened.';
      errorBox.textContent = failure;
      errorBox.hidden = !failure;
      form.querySelector('button').focus();
    }

    session.onerror = (error) => { failure = explain(error.code); };
    session.onstatechange = (state) => {
      if (state === Client.State.CONNECTED) {
        wasConnected = true;
        setStatus('Connected', 'connected');
        fit();
      } else if (state === Client.State.DISCONNECTED) {
        end();
      }
    };
    tunnel.onstatechange = (state) => { if (state === Tunnel.State.CLOSED) end(); };
    display.onresize = rescale;

    const element = display.getElement();
    screen.replaceChildren(element);
    const mouse = new Guacamole.Mouse(element);
    const touch = new Guacamole.Mouse.Touchscreen(element);
    for (const pointer of [mouse, touch]) {
      pointer.onEach(['mousedown', 'mouseup', 'mousemove'], (ev) => {
        if (ev.type === 'mousedown') screen.focus();
        session.sendMouseState(ev.state, true);
      });
    }
    // The remote pointer replaces the local one; drawn into the picture where the browser cannot.
    display.oncursor = (canvas, x, y) => display.showCursor(!mouse.setCursor(canvas, x, y));

    keyboard = keyboard || new Guacamole.Keyboard(screen);
    keyboard.onkeydown = (keysym) => { session.sendKeyEvent(1, keysym); return false; };
    keyboard.onkeyup = (keysym) => session.sendKeyEvent(0, keysym);

    session.connect();
    screen.focus();
  }

  function fit() {
    if (!client) return;
    const size = viewport();
    client.sendSize(size.width, size.height);
    rescale();
  }

  let fitTimer = 0;
  new ResizeObserver(() => {
    rescale();
    clearTimeout(fitTimer);
    fitTimer = setTimeout(fit, 250); // one resize on the server when the drag is over, not one per pixel
  }).observe(stage);

  // The session takes every key, Tab included, so there has to be a way out of it.
  stage.addEventListener('keydown', (ev) => {
    if (client && ev.ctrlKey && ev.altKey && ev.shiftKey) {
      ev.stopPropagation();
      ev.preventDefault();
      keyboard.reset();
      (document.fullscreenElement ? document.exitFullscreen() : Promise.resolve()).then(() => disconnectBtn.focus());
    }
  }, true);
  screen.addEventListener('blur', () => { if (keyboard) keyboard.reset(); });

  form.addEventListener('submit', (ev) => {
    ev.preventDefault();
    credentials = Object.fromEntries(new FormData(form));
    // OpenSSH refuses a key without its last newline, which a copy easily loses.
    if (credentials.private_key) credentials.private_key = credentials.private_key.trim() + '\n';
    connect();
  });
  disconnectBtn.addEventListener('click', () => { if (client) client.disconnect(); });
  fullBtn.addEventListener('click', () => {
    if (document.fullscreenElement) document.exitFullscreen();
    else stage.requestFullscreen().then(() => { if (client) screen.focus(); });
  });
  window.addEventListener('pagehide', () => { if (client) client.disconnect(); });

  if (popoutBtn) {
    popoutBtn.addEventListener('click', () => {
      const url = new URL(location.href);
      url.searchParams.set('popout', '1');
      // A running session moves over: the new window takes the credentials from this one.
      window.registrarHandover = client ? credentials : null;
      const opened = window.open(url, root.dataset.window, 'popup=yes,width=1200,height=800,resizable=yes');
      if (opened && client) client.disconnect();
    });
  }
  if (isPopout) {
    try {
      credentials = window.opener && window.opener.registrarHandover;
      if (credentials) {
        window.opener.registrarHandover = null;
        connect();
      }
    } catch (_) { /* opened by another site: start with the form */ }
  }
})();
