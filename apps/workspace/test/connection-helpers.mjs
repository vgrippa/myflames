// Public connection actions live in the row's overflow menu.
export const connectionRow = name => `.connection-row:has(button[aria-label=${JSON.stringify(`Actions for ${name}`)}])`;
export async function connectionAction(page, name, action) {
  await page.locator(`button[aria-label=${JSON.stringify(`Actions for ${name}`)}]`).click();
  const label = action === 'Forget password' ? `Forget the saved password of ${name}`
    : action === 'Delete' ? `Delete ${name}…` : `${action} ${name}`;
  await page.locator(`[role="menu"] button[aria-label=${JSON.stringify(label)}]`).click();
}
// The Connections pane opens on its Map; these suites test the List view.
export const listView = page => page.evaluateOnNewDocument(() => { try { localStorage.setItem('myflames.connections.view', 'list'); } catch {} });

const HOME_LISTS = {
  topologies: '[data-testid="home-group-connections"]',
  servers: '[data-testid="home-server-connections"]',
  databases: '#connections-table',
  ssh: '[data-testid="home-ssh-connections"]',
};

export async function showHomeList(page, kind) {
  const listSelector = HOME_LISTS[kind];
  if (!listSelector) throw new Error(`Unknown Home connection list: ${kind}`);
  const listTab = '.connections-view-switch button[data-value="list"]';
  await page.waitForSelector(listTab, { visible: true });
  if (await page.$eval(listTab, button => button.getAttribute('aria-pressed') !== 'true')) {
    await page.click(listTab);
  }
  const segment = `[aria-label="Connection lists"] button[data-value="${kind}"]`;
  await page.waitForSelector(segment, { visible: true });
  if (await page.$eval(segment, button => button.getAttribute('aria-pressed') !== 'true')) {
    await page.click(segment);
  }
  await page.waitForSelector(listSelector, { visible: true });
}
