import assert from "node:assert/strict";
import { chromium } from "playwright-core";

const [url, executablePath] = process.argv.slice(2);
if (!url || !executablePath) throw new Error("usage: node work-reconciliation-smoke.mjs <url> <browser-path>");
const browser = await chromium.launch({executablePath});
const page = await browser.newPage({viewport:{width:1200,height:820}});
const pageErrors = [];
page.on("pageerror", error => pageErrors.push(String(error)));

const ticketId = "ui-reconcile-ticket";
const ticketVersion = 17;
const attempts = [
  {id:"attempt-never-sent", status:"uncertain", reservation_usd:0.25},
  {id:"attempt-settled", status:"reserved", reservation_usd:0.8},
];
const calls = [];
let releaseResume;
let resumeStarted;
const resumeGate = new Promise(resolve => { releaseResume = resolve; });
const resumeSeen = new Promise(resolve => { resumeStarted = resolve; });
const detail = {
  id:ticketId, version:ticketVersion, status:"blocked", objective:"Reconcile interrupted provider calls",
  type:"research_extraction", owner:"person", approval:{approved:true},
  spec:{objective:"Reconcile interrupted provider calls", owner:"person", completion_target:"candidate",
    acceptance:["Both interrupted attempts have an evidenced disposition"],
    budget:{usd:2,calls:4}},
  usage:{spent_usd:0,reserved_usd:1.05,calls:0},
  attempts,
};

await page.route("**/api/tool/**", async route => {
  const request = route.request();
  const name = new URL(request.url()).pathname.split("/").at(-1);
  const body = request.postDataJSON()?.arguments ?? {};
  calls.push({name, body});
  if (name === "work_list") return route.fulfill({json:{tickets:[{
    id:ticketId, version:ticketVersion, status:"blocked", objective:detail.objective,
    type:detail.type, owner:detail.owner, completion_target:"candidate",
  }],next_cursor:"",integrity:""}});
  if (name === "work_get") return route.fulfill({json:detail});
  if (name === "work_reconciliation_evidence")
    return route.fulfill({json:{evidence:`work:${body.attempt_id}`}});
  if (name === "work_resume") {
    resumeStarted();
    await resumeGate;
    return route.fulfill({json:{error:"STALE_VERSION",detail:"Ticket changed while reconciliation was pending."}});
  }
  return route.fulfill({json:{error:"UNEXPECTED_TOOL",detail:`Unexpected tool call: ${name}`} });
});

try {
  await page.goto(url);
  await page.getByRole("tab",{name:"Staging",exact:true}).click();
  await page.getByRole("group",{name:"Kind",exact:true}).getByRole("button",{name:"Work",exact:true}).click();
  await page.getByRole("button",{name:/Reconcile interrupted provider calls/}).click();
  await page.getByRole("heading",{name:"Reconcile interrupted attempts",exact:true}).waitFor();

  const first = page.locator("fieldset").filter({has:page.getByText("attempt-never-sent",{exact:false})});
  const second = page.locator("fieldset").filter({has:page.getByText("attempt-settled",{exact:false})});
  await first.getByLabel("Disposition").selectOption("not_sent");
  await first.getByLabel("Evidence").fill("Provider request log confirms this attempt was never sent.");
  await second.getByLabel("Disposition").selectOption("settled");
  await second.getByLabel("Settled cost (USD)").fill("0.37");
  await second.getByLabel("Evidence").fill("Receipt provider-ref-204 confirms a cost of USD 0.37.");

  const submit = page.getByRole("button",{name:"Reconcile and resume",exact:true});
  await submit.click();
  await resumeSeen;
  assert.equal(submit.isDisabled ? await submit.isDisabled() : false, true,
    "the action remains disabled while resume is pending");
  // A second activation during the in-flight request must not duplicate the resume.
  await submit.click({force:true});
  releaseResume();
  await page.getByRole("alert").filter({hasText:"Ticket changed while reconciliation was pending."}).waitFor();

  const evidenceCalls = calls.filter(c => c.name === "work_reconciliation_evidence");
  assert.equal(evidenceCalls.length, 2, "one evidence record is requested for each attempt");
  for (const [index, expectedText] of [
    "Provider request log confirms this attempt was never sent.",
    "Receipt provider-ref-204 confirms a cost of USD 0.37.",
  ].entries()) {
    assert.equal(evidenceCalls[index].body.ticket_id,ticketId);
    assert.equal(evidenceCalls[index].body.version,ticketVersion);
    assert.equal(evidenceCalls[index].body.attempt_id,attempts[index].id);
    assert.equal(evidenceCalls[index].body.evidence_text,expectedText);
  }
  const resumes = calls.filter(c => c.name === "work_resume");
  assert.equal(resumes.length,1,"duplicate activation did not send a second resume");
  const resume = resumes[0].body;
  assert.equal(resume.ticket_id,ticketId);
  assert.equal(resume.version,ticketVersion);
  assert.match(resume.request_key,/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i,
    "resume includes a UUID request key");
  assert.deepEqual(resume.reconciliation,[
    {attempt_id:attempts[0].id, disposition:"not_sent", cost_usd:0,
      evidence:`work:${attempts[0].id}`},
    {attempt_id:attempts[1].id, disposition:"settled", cost_usd:0.37,
      evidence:`work:${attempts[1].id}`},
  ]);
  assert.deepEqual(pageErrors,[],"the UI produced no uncaught browser errors");
  console.log("Work reconciliation browser checks passed: dispositions, evidence/version binding, UUID request key, stale response, and duplicate click.");
} catch (error) {
  console.error("Page errors",pageErrors);
  console.error((await page.locator("body").innerText()).slice(0,1800));
  throw error;
} finally {
  await browser.close();
}
