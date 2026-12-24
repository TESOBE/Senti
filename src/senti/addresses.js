// Senti's page addresses, shared by every page (served as /addresses.js; web.py has the same list in INSTANCE_PAGES).
// The grid, /grid, lists the services and their instances (/ opens it). Each instance has its own pages under
// /service/<service>/instance/<instance>/, such as .../findings (the suggested improvements), .../findings/57 (one
// finding), .../watching or .../goals. A service's own pages are under /service/<service>/, such as .../changes.
const Addresses = (() => {
  // The pages each instance has, in the order of the line of links on its findings page
  const INSTANCE_PAGES = ['findings', 'watching', 'analyst', 'source-review', 'sonarcloud',
                          'goals', 'features', 'observations', 'resilience', 'iso27001'];
  // The pages each service has
  const SERVICE_PAGES = ['changes'];
  const part = (text) => encodeURIComponent(text);
  // The address of one of an instance's pages; `rest` follows it, such as '/57' for a finding or '#12' for an item
  const instancePage = (serviceName, instanceName, page = 'findings', rest = '') =>
    `/service/${part(serviceName)}/instance/${part(instanceName)}/${page}${rest}`;
  // The address of one of a service's pages
  const servicePage = (serviceName, page, rest = '') => `/service/${part(serviceName)}/${page}${rest}`;
  // A finding's own address
  const findingPage = (serviceName, instanceName, findingId) => instancePage(serviceName, instanceName, 'findings', `/${findingId}`);
  // What this page's address names: its service, its instance (on an instance's page), the page, and the finding
  // (on a finding's address); null on the grid and on pages that are about neither
  function here(pathname = location.pathname) {
    const onInstance = pathname.match(/^\/service\/([^/]+)\/instance\/([^/]+)\/([a-z0-9-]+)(?:\/(\d+))?\/?$/);
    if (onInstance && INSTANCE_PAGES.includes(onInstance[3])) {
      return { service: decodeURIComponent(onInstance[1]), instance: decodeURIComponent(onInstance[2]),
               page: onInstance[3], finding: onInstance[4] ? Number(onInstance[4]) : null };
    }
    const onService = pathname.match(/^\/service\/([^/]+)\/([a-z0-9-]+)\/?$/);
    if (onService && SERVICE_PAGES.includes(onService[2])) {
      return { service: decodeURIComponent(onService[1]), instance: null, page: onService[2], finding: null };
    }
    return null;
  }
  // Senti's menu, the same on every page: [text, address or the instance page it names, hint, whether it is an action].
  // An instance's pages are in it only on that instance's pages, where the address names the instance.
  const MENU = [
    ['Grid', '/grid', 'The services and their instances'],
    ['Add observation', {page: 'observations'}, 'Tell Senti something you noticed on a service, such as a log file', true],
    ['Feature requests', {page: 'features'}, 'Ask Senti to build something a service does not do yet, one commit at a time', true],
    ['Goals', {page: 'goals'}, 'Medium to long term aims for a service, which Senti works towards a step at a time'],
    ['Fixed', '/fixed', 'The problems Senti noticed that were fixed since'],
    ['Resilience', {page: 'resilience'}, 'How well the code resists careless changes: its score, parts and trend'],
    ['Changes', '/changes', 'Group the uncommitted changes in a checkout into commits'],
    ['ISO 27001', {page: 'iso27001'}, 'The findings by the ISO 27001 control each relates to, as evidence for an audit'],
    ['Setup', '/setup', 'What Senti watches and what is still missing'],
    ['Settings', '/settings', 'How much each part of a finding counts towards its priority'],
    ['Help', '/help', 'How Senti works and how to use it'],
  ];
  const MENU_STYLE = `
    nav.menu { margin: 0 0 0 auto; border: 0; display: flex; flex-wrap: wrap; align-items: center; gap: 4px 16px; font-size: 14px; }
    .menu a { color: var(--accent); }
    .menu a.action { border: 1px solid var(--accent); border-radius: 6px; padding: 2px 10px; text-decoration: none; }
    .menu a[aria-current="page"] { font-weight: 700; color: var(--ink); }`;
  // Whether a menu entry is the page shown now: the same address, or for Changes any service's Changes page
  function isCurrent(address, open) {
    if (typeof address !== 'string') return open?.instance != null && open.page === address.page;
    return location.pathname.replace(/\/$/, '') === address || (address === '/changes' && open?.page === 'changes');
  }
  // Fill the page's <nav id="menu">, marking the page shown now; again whenever the address names another instance
  function menu() {
    const nav = document.getElementById('menu');
    if (!nav) return;
    if (!document.getElementById('menu-style')) {
      const style = document.createElement('style');
      style.id = 'menu-style';
      style.textContent = MENU_STYLE;
      document.head.append(style);
    }
    const open = here();
    nav.replaceChildren(...MENU.filter(([, address]) => typeof address === 'string' || open?.instance).map(([text, address, hint, action]) => {
      const link = document.createElement('a');
      link.textContent = text;
      link.title = hint;
      link.href = typeof address === 'string' ? address : instancePage(open.service, open.instance, address.page);
      if (action) link.className = 'action';
      if (isCurrent(address, open)) link.setAttribute('aria-current', 'page');
      return link;
    }));
  }
  // The Back to the suggestions link of an instance's page (id back-to-findings) goes to the findings of the instance
  // the address names now, and the menu's links to that instance's pages follow; a page that changes its address for
  // another instance calls this again
  function followHere() {
    const link = document.getElementById('back-to-findings');
    const open = here();
    if (link && open?.instance) link.href = instancePage(open.service, open.instance);
    menu();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', menu);
  else menu();
  return { INSTANCE_PAGES, SERVICE_PAGES, instancePage, servicePage, findingPage, here, followHere, menu };
})();
