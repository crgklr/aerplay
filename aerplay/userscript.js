// Runs in every frame. Reports video sources to AerPlay and stops popup windows.
(function () {
  if (window.__aerplay) return;
  window.__aerplay = true;
  const seen = new Set();
  const post = (url, kind) => {
    try {
      url = new URL(url, location.href).href;
    } catch (e) { return; }
    if (!/^https?:/.test(url) || seen.has(url)) return;
    seen.add(url);
    try {
      window.webkit.messageHandlers.aerplay.postMessage(JSON.stringify({
        url: url, kind: kind, frame: location.href, title: document.title || ''
      }));
    } catch (e) {}
  };
  // Every frame announces itself: the address of the frame that holds the player is the
  // Referer its video host expects.
  try {
    window.webkit.messageHandlers.aerplay.postMessage(JSON.stringify({ frame: location.href }));
  } catch (e) {}

  const STREAM = /\.(m3u8|mpd)(\?|#|$)/i;
  const check = (u) => { if (typeof u === 'string' && STREAM.test(u)) post(u, 'net'); };

  // Players fetch their playlist by script, often from an address that does not look like
  // one. So look at what comes back: anything that starts like an HLS or DASH playlist counts.
  const sniff = (url, text) => {
    if (typeof text !== 'string') return;
    const head = text.slice(0, 300).trimStart();
    if (head.startsWith('#EXTM3U')) post(url, 'hls');
    else if (head.startsWith('<?xml') && head.includes('<MPD') || head.startsWith('<MPD')) post(url, 'dash');
  };
  const origFetch = window.fetch;
  if (origFetch) {
    window.fetch = function (input, init) {
      let url = '';
      try { url = typeof input === 'string' ? input : (input && input.url) || String(input); check(url); } catch (e) {}
      const result = origFetch.apply(this, arguments);
      try {
        result.then((resp) => {
          const type = resp.headers.get('content-type') || '';
          const size = +(resp.headers.get('content-length') || 0);
          if (/^(video|audio|image|font)\//.test(type) || size > 2000000) return;
          resp.clone().text().then((t) => sniff(resp.url || url, t)).catch(() => {});
        }).catch(() => {});
      } catch (e) {}
      return result;
    };
  }
  const origOpen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url) {
    try { check(String(url)); } catch (e) {}
    this.addEventListener('load', () => {
      try {
        if (this.responseType === '' || this.responseType === 'text') sniff(this.responseURL || String(url), this.responseText);
      } catch (e) {}
    });
    return origOpen.apply(this, arguments);
  };

  // Some players fetch the stream from a background worker, where nothing above can see it.
  // Workers started from a blob get the same playlist detector put in front of their code.
  const workerHook = function () {
    const tell = (url, kind) => { try { self.postMessage({ __aerplay: 1, url: String(url), kind: kind }); } catch (e) {} };
    const STREAM = /\.(m3u8|mpd)(\?|#|$)/i;
    const sniff = (url, text) => {
      if (typeof text !== 'string') return;
      const head = text.slice(0, 300).trimStart();
      if (head.startsWith('#EXTM3U')) tell(url, 'hls');
      else if (head.startsWith('<MPD') || (head.startsWith('<?xml') && head.includes('<MPD'))) tell(url, 'dash');
    };
    const origFetch = self.fetch;
    if (origFetch) {
      self.fetch = function (input) {
        let url = '';
        try { url = typeof input === 'string' ? input : (input && input.url) || String(input); if (STREAM.test(url)) tell(url, 'net'); } catch (e) {}
        const result = origFetch.apply(this, arguments);
        try {
          result.then((resp) => {
            const type = resp.headers.get('content-type') || '';
            const size = +(resp.headers.get('content-length') || 0);
            if (/^(video|audio|image|font)\//.test(type) || size > 2000000) return;
            resp.clone().text().then((t) => sniff(resp.url || url, t)).catch(() => {});
          }).catch(() => {});
        } catch (e) {}
        return result;
      };
    }
    if (self.XMLHttpRequest) {
      const origOpen = XMLHttpRequest.prototype.open;
      XMLHttpRequest.prototype.open = function (method, url) {
        try { if (STREAM.test(String(url))) tell(url, 'net'); } catch (e) {}
        this.addEventListener('load', () => {
          try {
            if (this.responseType === '' || this.responseType === 'text') sniff(this.responseURL || String(url), this.responseText);
          } catch (e) {}
        });
        return origOpen.apply(this, arguments);
      };
    }
  };
  const OrigWorker = window.Worker;
  if (OrigWorker) {
    const Wrapped = function (url, opts) {
      let worker = null;
      const address = String(url);
      if (address.startsWith('blob:') && !(opts && opts.type === 'module')) {
        try {
          // Read the worker's code now: pages often revoke the blob address straight away.
          const xhr = new XMLHttpRequest();
          origOpen.call(xhr, 'GET', address, false);
          xhr.send();
          if (xhr.status === 200 && xhr.responseText) {
            const body = new Blob(['(' + workerHook.toString() + ')();\n' + xhr.responseText],
              { type: 'application/javascript' });
            worker = new OrigWorker(URL.createObjectURL(body), opts);
          }
        } catch (e) { worker = null; }
      }
      if (!worker) worker = new OrigWorker(url, opts);
      worker.addEventListener('message', (ev) => {
        if (ev.data && ev.data.__aerplay) {
          ev.stopImmediatePropagation();
          post(ev.data.url, ev.data.kind);
        }
      });
      return worker;
    };
    Wrapped.prototype = OrigWorker.prototype;
    window.Worker = Wrapped;
  }

  // Newer players keep their <video> inside a shadow root, out of the page's own view.
  const origAttach = Element.prototype.attachShadow;
  const roots = [];
  Element.prototype.attachShadow = function () {
    const root = origAttach.apply(this, arguments);
    roots.push(root);
    return root;
  };
  const scan = () => {
    const videos = [...document.querySelectorAll('video')];
    roots.forEach((r) => videos.push(...r.querySelectorAll('video')));
    videos.forEach((v) => {
      const srcs = [v.currentSrc, v.src];
      v.querySelectorAll('source').forEach((s) => srcs.push(s.src));
      srcs.forEach((s) => { if (s && !s.startsWith('blob:') && !s.startsWith('data:')) post(s, 'element'); });
    });
  };
  setInterval(scan, 1500);
  document.addEventListener('DOMContentLoaded', scan);

  // Popups and pop-unders. Locked so the page cannot put the originals back.
  const lock = (obj, name, value) => {
    try {
      Object.defineProperty(obj, name, { value: value, writable: false, configurable: false });
    } catch (e) {}
  };
  const blocked = () => {
    try { window.webkit.messageHandlers.aerplay.postMessage(JSON.stringify({ blocked: 1 })); } catch (e) {}
  };
  // An invisible sheet laid over the player turns the first clicks into ad popups.
  // When a click lands on one and tries to open something, take the sheet away.
  const isSheet = (el) => {
    if (!el || el === document.body || el === document.documentElement) return false;
    if (el.closest('video') || el.querySelector('video, iframe, canvas, img, svg')) return false;
    if ((el.innerText || '').trim().length > 0) return false;
    const box = el.getBoundingClientRect();
    return box.width * box.height > 0.3 * window.innerWidth * window.innerHeight;
  };
  let lastClick = null, clickedAt = 0;
  const noteClick = (ev) => { if (ev.isTrusted) { lastClick = ev.target; clickedAt = Date.now(); } };
  ['pointerdown', 'mousedown', 'click'].forEach((t) => document.addEventListener(t, noteClick, true));
  const liftSheet = () => {
    let el = lastClick;
    lastClick = null;
    for (let i = 0; el && i < 3; i++, el = el.parentElement) {
      if (isSheet(el)) { el.remove(); return; }
    }
  };
  // "Tab-under": the site opens the page you clicked in a new tab and turns this tab into
  // an ad. A window the site opens onto its own pages, right after a real click, is the
  // page that was wanted: AerPlay goes there in this tab instead.
  const sameSite = (url) => {
    try {
      const host = new URL(url, location.href).hostname.split('.').slice(-2).join('.');
      return host === location.hostname.split('.').slice(-2).join('.');
    } catch (e) { return false; }
  };
  lock(window, 'open', function (url) {
    if (url && Date.now() - clickedAt < 1500 && sameSite(String(url))) {
      try {
        window.webkit.messageHandlers.aerplay.postMessage(JSON.stringify({
          open: new URL(String(url), location.href).href
        }));
      } catch (e) {}
      return null;
    }
    blocked();
    if (url && Date.now() - clickedAt < 1500) {
      // Might be an ad, might be what the click was for. AerPlay offers it without going there.
      try {
        window.webkit.messageHandlers.aerplay.postMessage(JSON.stringify({
          popup: new URL(String(url), location.href).href
        }));
      } catch (e) {}
    }
    liftSheet();
    return null;
  });
  lock(window, 'showModalDialog', function () { return null; });

  // Ad networks install service workers to push notifications and reopen ads later.
  if (navigator.serviceWorker) {
    lock(navigator.serviceWorker, 'register', function () {
      return Promise.reject(new DOMException('Blocked', 'SecurityError'));
    });
  }
  if (window.Notification) {
    lock(window.Notification, 'requestPermission', function () { return Promise.resolve('denied'); });
  }

  // Scripted clicks on links are how pages open ads behind a real click.
  document.addEventListener('click', (ev) => {
    if (ev.isTrusted) return;
    const a = ev.target && ev.target.closest && ev.target.closest('a[href]');
    if (a && (a.target === '_blank' || a.host !== location.host)) {
      ev.preventDefault();
      ev.stopImmediatePropagation();
      blocked();
    }
  }, true);

  // AerPlay asks every frame to pause when playback moves to the TV.
  window.addEventListener('message', (ev) => {
    if (ev.data !== '__aerplay_pause__') return;
    document.querySelectorAll('video,audio').forEach((m) => { try { m.pause(); } catch (e) {} });
    for (let i = 0; i < window.frames.length; i++) {
      try { window.frames[i].postMessage('__aerplay_pause__', '*'); } catch (e) {}
    }
  });
})();
