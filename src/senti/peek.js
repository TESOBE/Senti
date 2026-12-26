// The quick look at a file's uncommitted changes, shared by the Changes page and a finding's Related files: right of the mouse to the window's right edge and its whole height. It opens when the mouse rests on the file's name (or the name has focus) and stays, while the page redraws or scrolls and while the mouse is in it to scroll, until the mouse goes back left (towards the names), rests on another file's name, or Escape. Each page decides what pressing the name does, and what Escape does.
(() => {
  const DELAY_MS = 400;
  const BACK_PX = 8;  // how far left of where it left the file's name the mouse goes before the quick look closes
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
  let pending = null;    // the file name the mouse or focus rests on, until its quick look opens
  let mouseX = null;     // where the mouse was on the file name: the quick look opens right of it
  let current = null;    // the file name the quick look shown is for
  let leftAt = null;     // how far right the mouse was when it left the file's name, while it has not come back
  const keyOf = (target) => `${target._peek.service}\n${target._peek.path}`;

  // The mouse or focus came to a file's name: its quick look opens after a short rest; one already open stays until then
  function soon(target, x) {
    if (current && keyOf(current) === keyOf(target)) {  // back on the same file, perhaps drawn again
      leftAt = null;
      cancel();
      if (current !== target) { current.removeAttribute('aria-describedby'); current = target; target.setAttribute('aria-describedby', 'peek'); }
      return;
    }
    cancel();
    pending = target;
    // Not waited for: show puts a failed fetch into the quick look itself
    showTimer = setTimeout(() => { showTimer = null; mouseX = x; void show(target); }, DELAY_MS);
  }

  function cancel() {
    clearTimeout(showTimer);
    showTimer = null;
    pending = null;
  }

  // The mouse left a file's name: one still waiting to open does not; one shown stays until the mouse goes back left
  function left(target, e) {
    if (pending === target) cancel();
    if (!peek.hidden) leftAt = e.clientX;
  }

  function hide() {
    cancel();
    if (current) current.removeAttribute('aria-describedby');
    current = null;
    leftAt = null;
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
    if (pending !== target && !(current && keyOf(current) === keyOf(target))) return;  // the mouse or focus moved on meanwhile
    if (pending === target) {  // it replaces the quick look of another file, if one was open
      if (current) current.removeAttribute('aria-describedby');
      current = target;
      pending = null;
    }
    target = current;  // the same file, perhaps drawn again meanwhile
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
    target.addEventListener('mouseleave', (e) => left(target, e));  // not at once: the mouse may be on its way into the quick look
    target.addEventListener('blur', () => { if (pending === target) cancel(); if (current === target && mouseX === null) hide(); });  // opened from the keyboard: it follows the focus
    return target;
  }

  // Closes only when the mouse goes back left: past where it left the file's name, or out of the quick look's left edge.
  // Up, down or right of the name, on its way in, inside it, or out of its other edges, it stays.
  document.addEventListener('mousemove', (e) => {
    if (peek.hidden || leftAt === null) return;
    if (peek.contains(e.target)) { leftAt = Math.min(leftAt, peek.getBoundingClientRect().left); return; }
    if (e.clientX < leftAt - BACK_PX) hide();
  }, { passive: true });

  // A page that draws its file names again calls hideIfGone: a quick look on its way for a name that is gone does not open, one shown stays
  window.Peek = { attach, hide, isOpen: () => !peek.hidden, hideIfGone: () => { if (pending && !pending.isConnected) cancel(); }, diffLines };
})();
