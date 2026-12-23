// The action control is rendered by the real UI; action state and submission are synthetic.
import { chromium } from "playwright-core";
import assert from "node:assert/strict";
const [url, browserPath] = process.argv.slice(2);
const browser = await chromium.launch({ executablePath: browserPath });
try {
  const page = await browser.newPage();
  const errors = [];
  page.on("pageerror", error => errors.push(String(error)));
  const requests = [
    {step:"first", action:"list_files", effect:"read", argument_preview:"Inbox", scope_sha256:"a".repeat(64)},
    {step:"second", action:"list_files", effect:"read", argument_preview:"Sources", scope_sha256:"b".repeat(64)},
  ];
  let submitted;
  await page.route("**/api/state", async route => {
    const response = await route.fetch();
    const state = await response.json();
    state.actions = [...(state.actions || []), {id:"scope-fixture",name:"Scope fixture",status:"paused",reason:"scope_person",scope_requests:requests}];
    await route.fulfill({response, json:state});
  });
  await page.route("**/api/actions/scope-fixture/resume", async route => {
    submitted = route.request().postDataJSON();
    await route.fulfill({json:{status:"running"}});
  });
  await page.goto(url);
  const card = page.getByRole("group", {name:"Scope fixture is paused"});
  await card.waitFor();
  await card.getByText("Inbox", {exact:true}).waitFor();
  assert.equal(await card.getByText("Scope SHA-256: " + "a".repeat(64)).count(), 1);
  const submit = card.getByRole("button", {name:"Submit decisions"});
  assert.equal(await submit.isDisabled(), true);
  await card.getByLabel("Decision for step first").selectOption("approve_once");
  assert.equal(await submit.isDisabled(), true);
  await card.getByLabel("Decision for step second").selectOption("decline");
  await submit.click();
  assert.deepEqual(submitted, {choices:{first:"approve_once",second:"decline"}});
  assert.deepEqual(errors, []);
  console.log("PASS: grouped scope previews, explicit decisions and one submission");
} finally { await browser.close(); }
