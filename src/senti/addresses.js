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
  // The Back to the suggestions link of an instance's page (id back-to-findings) goes to the findings of the instance
  // the address names now; a page that changes its address for another instance calls this again
  function followHere() {
    const link = document.getElementById('back-to-findings');
    const open = here();
    if (link && open?.instance) link.href = instancePage(open.service, open.instance);
  }
  return { INSTANCE_PAGES, SERVICE_PAGES, instancePage, servicePage, findingPage, here, followHere };
})();
