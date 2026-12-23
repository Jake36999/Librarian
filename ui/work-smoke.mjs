import { chromium } from "playwright-core";
const [url, executablePath] = process.argv.slice(2);
const browser = await chromium.launch({executablePath});
const page = await browser.newPage({viewport:{width:1200,height:820}});
const errors=[];
page.on("pageerror", error=>errors.push(String(error)));
const assert=(condition,message)=>{if(!condition)throw new Error(message);};
const tool=(name,args)=>page.evaluate(async ({name,args})=>{
  const token=document.querySelector("meta[name=librarian-token]")?.getAttribute("content") ?? "";
  const response=await fetch(`/api/tool/${name}`,{method:"POST",headers:{
    "Content-Type":"application/json","X-Librarian-Token":token},body:JSON.stringify({arguments:args})});
  const out=await response.json(); if(out.error)throw new Error(out.detail||out.error); return out;
},{name,args});
async function openWork(){
  await page.getByRole("tab",{name:"Staging",exact:true}).click();
  await page.getByRole("group",{name:"Kind",exact:true}).getByRole("button",{name:"Work",exact:true}).click();
}

try {
  await page.goto(url);
  await openWork();
  await page.getByText("No work tickets in this library.",{exact:true}).waitFor();
  assert(await page.locator(".lib-staging .lib-work-column").count()===5,"an empty board still shows five columns");
  await page.getByRole("group",{name:"Kind",exact:true}).getByRole("button",{name:/^Sources/}).click();
  await page.getByRole("button",{name:"Add source",exact:true}).waitFor();
  await openWork();
  const spec={objective:"Compare the repository evidence",type:"research_extraction",owner:"person",
    acceptance:["An exact extract from each required source"],
    sources:[{id:"source",reason:"required",tool:"get_note",arguments:{name:"osquery"}}],
    budget:{usd:.25,seconds:120,calls:6,output_tokens:1024}};
  const ticket=await tool("work_create",{request_key:"ui-smoke-work-draft",spec});
  assert(ticket.id,"a durable draft was created");
  await page.locator(".lib-work-toolbar").getByRole("button",{name:"Refresh",exact:true}).click();
  await page.getByRole("button",{name:/Compare the repository evidence/}).click();
  await page.getByRole("heading",{name:"Acceptance",exact:true}).waitFor();
  assert(await page.getByRole("button",{name:"Approve and run",exact:true}).count()===0,"a draft cannot be approved");
  await page.getByRole("button",{name:"Cancel",exact:true}).click();
  await page.locator(".lib-work-column[aria-label=Finished]").getByText(spec.objective,{exact:true}).waitFor();
  await page.reload(); await openWork();
  await page.locator(".lib-work-column[aria-label=Finished]").getByText(spec.objective,{exact:true}).waitFor();
  const blocked=await tool("work_create",{request_key:"ui-smoke-role-gap",spec:{...spec,objective:"Check role prerequisites"}});
  await tool("work_prepare",{ticket_id:blocked.id,version:blocked.version,request_key:"prepare"});
  for(let i=0;i<50;i++){
    const row=await tool("work_get",{ticket_id:blocked.id});
    if(row.status==="blocked"){
      assert(row.usage.calls===0,"missing prerequisites must prevent paid calls"); break;
    }
    if(i===49)throw new Error("prerequisite failure did not become visible");
    await page.waitForTimeout(100);
  }
  await page.locator(".lib-work-toolbar").getByRole("button",{name:"Refresh",exact:true}).click();
  const attention=page.locator(".lib-work-column[aria-label='Needs attention']");
  await attention.getByText("Check role prerequisites",{exact:true}).waitFor();
  // The blocker is said plainly with its next action; nothing undelivered looks delivered.
  await attention.getByText("Role assignments missing or not independent",{exact:true}).waitFor();
  await attention.getByText("Next: prepare the plan again; the earlier approval no longer applies.",{exact:true}).waitFor();
  await attention.getByText("Nothing delivered yet",{exact:true}).waitFor();
  assert(await page.getByText(/^Landed$/).count()===0,"no ticket may claim to be landed");
  await page.route("**/api/tool/work_list",route=>route.fulfill({status:503,contentType:"application/json",body:'{"error":"offline"}'}));
  await page.locator(".lib-work-toolbar").getByRole("button",{name:"Refresh",exact:true}).click();
  await page.getByRole("alert").filter({hasText:"Work could not be loaded"}).waitFor();
  assert(await page.getByText("No work tickets in this library.",{exact:true}).count()===0,"disconnected must not look empty");
  await page.unroute("**/api/tool/work_list");
  await page.getByRole("button",{name:"Retry",exact:true}).click();
  await page.getByText(spec.objective,{exact:true}).waitFor();
  await page.setViewportSize({width:390,height:800});
  await attention.scrollIntoViewIfNeeded();
  assert(await page.locator(".lib-staging .lib-work-host").isVisible(),"the board stays visible on a phone");
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=391),"Work must fit phone width");
  await page.screenshot({path:process.env.LIBRARIAN_WORK_SCREENSHOT || "work-board-phone.png",fullPage:true});
  await page.setViewportSize({width:1200,height:820});
  await page.locator(".lib-staging").evaluate(el=>el.scrollTop=0);
  await page.screenshot({path:process.env.LIBRARIAN_WORK_SCREENSHOT_WIDE || "work-board-desktop.png",fullPage:true});
  assert(!errors.length,"page errors: "+errors.join("\n"));
  console.log("Work browser checks passed: persistence, cancellation, readiness, disconnect, and phone width.");
} catch(error) {
  console.error("Page errors", errors);
  console.error((await page.locator("body").innerText()).slice(0,1600));
  await page.screenshot({path:process.env.LIBRARIAN_WORK_SCREENSHOT_FAILURE || "work-board-failure.png",fullPage:true});
  throw error;
} finally {await browser.close();}
