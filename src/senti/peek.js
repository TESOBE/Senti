// The quick look at a file's uncommitted changes, shared by the Changes page and a finding's Related files: right of the mouse to the window's right edge and its whole height, while the mouse rests on the file's name (or it has focus) and while the mouse is in it, to scroll. Each page decides what pressing the name does, and what Escape does.
(() => {
  const DELAY_MS = 400;
  const HIDE_MS = 300;  // time to move the mouse from the file name into the quick look
  const LINES_MOST = 2000;  // the most lines in it, to scroll through
  const MIN_WIDTH = 480;  // with less room right of the mouse, it moves left to be this wide

  const el = (tag, props = {}, children = []) => { const e = Object.assign(document.createElement(tag), props); e.append(...children); return e; };

  document.head.append(el('style', { textContent: `
#peek { position: fixed; z-index: 10; top: 8px; height: calc(100vh - 16px); overflow: auto; overscroll-behavior: contain; font: 13px var(--mono);
  background: var(--surface); color: var(--ink); border: 1px solid var(--line); border-radius: 6px; box-shadow: 0 4px 16px rgba(0, 0, 0, 0.25); }
#peek[hidden] { display: none; }
#peek pre { margin: 0; border: 0; padding: 8px 0; background: none; overflow: visible; font: inherit; }
#peek pre span { display: block; padding: 0 12px; white-space: pre; min-height: 1.4em; }
#peek .add { background: rgba(46, 160, 67, 0.15); }
#peek .del { background: rgba(248, 81, 73, 0.15); }
#peek .hunk { color: var(--accent); background: var(--bg); }
#peek .meta { color: var(--muted); }
#peek .note { padding: 8px 12px; margin: 0; color: var(--muted); font: 13px var(--sans); }
#peek pre + .note { border-top: 1px solid var(--line); }` }));
  const peek = el('div', { id: 'peek', role: 'tooltip', tabIndex: -1, hidden: true });
  document.body.append(peek);

  // A diff's lines, each coloured by what it is
  function diffLines(text) {
    return text.split('\n').map((line) => el('span', { textContent: line, className:
      line.startsWith('@@') ? 'hunk'
      : /^(diff --git|index |--- |\+\+\+ |new file mode|deleted file mode|similarity index|rename (from|to) |old mode|new mode)/.test(line) ? 'meta'
      : line.startsWith('+') ? 'add' : line.startsWith('-') ? 'del' : '' }));
  }

  const fetched = {};    // each file's diff once fetched, by service and path, kept while the page is open
  let showTimer = null;
  let hideTimer = null;
  let mouseX = null;     // where the mouse was on the file name: the quick look opens right of it
  let current = null;    // the file name the quick look is for, while it is shown or on its way

  function soon(target, x) {
    if (current === target && !peek.hidden) { clearTimeout(hideTimer); return; }  // back on the same name
    hide();
    current = target;
    mouseX = x;
    showTimer = setTimeout(() => show(target), DELAY_MS);
  }

  function hideSoon() {
    clearTimeout(hideTimer);
    hideTimer = setTimeout(hide, HIDE_MS);
  }

  function hide() {
    clearTimeout(showTimer);
    clearTimeout(hideTimer);
    if (current) current.removeAttribute('aria-describedby');
    current = null;
    peek.hidden = true;
  }

  async function show(target) {
    const { service, path, unchanged, more } = target._peek;
    const key = `${service}\n${path}`;
    // A failed fetch is forgotten, so the next rest on the file tries again
    fetched[key] ||= fetch(`/api/commits/diff?service=${encodeURIComponent(service)}&path=${encodeURIComponent(path)}`)
      .then(async (r) => { const d = await r.json(); if (!r.ok) throw Object.assign(new Error(d.error || `HTTP ${r.status}`), { status: r.status }); return d; })
      .catch((e) => { delete fetched[key]; throw e; });
    let shown;
    try {
      const d = await fetched[key];
      if (d.diff) {
        const lines = d.diff.split('\n');
        const left = lines.length - LINES_MOST;
        shown = [el('pre', {}, diffLines(lines.slice(0, LINES_MOST).join('\n'))),
          ...(left > 0 ? [el('p', { className: 'note', textContent: `${left} more line${left === 1 ? ' is' : 's are'} not shown here. ${more}` })] : [])];
      } else {
        shown = [el('p', { className: 'note', textContent: d.note || 'Nothing to show.' })];
      }
    } catch (e) {
      shown = [el('p', { className: 'note', textContent: e.status === 404 && unchanged ? unchanged : `Could not show its changes: ${e.message}` })];
    }
    if (current !== target || !target.isConnected) return;  // the mouse or focus moved on meanwhile
    peek.hidden = false;
    peek.replaceChildren(...shown);
    peek.scrollTop = 0;
    peek.scrollLeft = 0;
    target.setAttribute('aria-describedby', 'peek');
    // Right of the mouse (or of the name, from the keyboard) to the window's right edge; the CSS gives it the whole height
    const from = (mouseX ?? target.getBoundingClientRect().right) + 12;
    const left = Math.max(8, Math.min(from, innerWidth - MIN_WIDTH - 8));
    peek.style.left = `${left}px`;
    peek.style.width = `${innerWidth - left - 8}px`;
  }

  // Gives a file's name (a button or link) the quick look at the changes to `path` in `service`'s checkout. `unchanged`: what to say when the file has no changes there (otherwise the server's reason); `more`: what to say after the lines cut off
  function attach(target, { service, path, unchanged = null, more = '' }) {
    target._peek = { service, path, unchanged, more };
    target.addEventListener('mouseenter', (e) => soon(target, e.clientX));
    target.addEventListener('mousemove', (e) => { if (current === target && peek.hidden) mouseX = e.clientX; });  // where it opens
    target.addEventListener('focus', () => soon(target, null));
    target.addEventListener('mouseleave', hideSoon);  // not at once: the mouse may be on its way into the quick look
    target.addEventListener('blur', hideSoon);
    return target;
  }

  // Fixed in place, so it would drift from its file when the page or a panel scrolls; its own scrolling keeps it
window.addEventListener('scroll', (e) => { if (!(e.target instanceof Node && peek.contains(e.target))) hide(); }, { passive: true, capture: true });
  // The mouse in the quick look keeps it, to scroll and read; leaving it closes it
  peek.addEventListener('mouseenter', () => clearTimeout(hideTimer));
  peek.addEventListener('mouseleave', hideSoon);

  // A page that draws its file names again calls hideIfGone, as no mouse is on the old ones
  window.Peek = { attach, hide, isOpen: () => !peek.hidden, hideIfGone: () => { if (current && !current.isConnected) hide(); }, diffLines };
})();
