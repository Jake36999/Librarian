// Real browser and native library. Only the Geo state response is simulated.
import { chromium } from "playwright-core";

const [url, browserPath] = process.argv.slice(2);
const browser = await chromium.launch({ executablePath: browserPath });
try {
  const page = await browser.newPage({ viewport: { width: 1200, height: 850 } });
  const errors = [];
  page.on("pageerror", error => errors.push(String(error)));
  const cases = [
    { plugin_state: "healthy", state: "running" },
    { plugin_state: "absent", state: "stopped", configured: false },
    { plugin_state: "unavailable", state: "failed", error: "Fixture unavailable" },
    { plugin_state: "incompatible", state: "running", contract_reason: "Fixture incompatible" },
    { plugin_state: "interrupted", state: "failed", error: "GEOGRAPHER_EXITED: fixture" },
  ];
  let geo = cases[0];
  await page.route(url => url.pathname === "/api/geographer", route => route.fulfill({ json: geo }));
  await page.goto(url);
  await page.locator("nav button").filter({ hasText: "Search" }).click();
  for (const state of cases) {
    geo = state;
    const started = performance.now();
    const pill = page.locator(`button[data-plugin-state="${state.plugin_state}"]`);
    await pill.waitFor({ state: "visible", timeout: 5000 });
    const observedMs = Math.round(performance.now() - started);
    if (!(await pill.innerText()).toLowerCase().includes(state.plugin_state)) {
      throw new Error(`Geo state is missing from the visible button: ${state.plugin_state}`);
    }
    await page.locator(".lib-search input[type=search]").fill("operating system");
    await page.locator(".lib-search input[type=search]").press("Enter");
    await page.locator(".lib-search .lib-tile").filter({ hasText: "osquery" }).first().waitFor();
    console.log(JSON.stringify({ plugin_state: state.plugin_state, observed_ms: observedMs, search: "passed" }));
  }
  if (errors.length) throw new Error(errors.join("\n"));
} finally {
  await browser.close();
}
