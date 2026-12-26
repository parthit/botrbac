const W = new URL("./", import.meta.url).href;
const { botrbacHome, freePort, launch, sleep } = await import(W + "browser.mjs");
const { serve } = await import(W + "site.mjs");
const PORT = await freePort(); const MAIL = `http://mail.test:${PORT}/`, OTHER = `http://other.test:${PORT}/`;
const { server } = await serve(PORT); const b = botrbacHome(); b.role(["*", "site/mail.test"]);
const { guard, agent, close } = await launch({ link: b.link });
const A = (n, ...a) => agent.call((n, a) => self.agent[n](...a), n, a);
for (let i = 0; i < 80 && !(await guard.call(() => status.at)); i++) await sleep(250);
await guard.call(() => { self.T = []; const t = (...x) => T.push([Math.round(performance.now()*10)/10, ...x]);
 chrome.declarativeNetRequest.onRuleMatchedDebug.addListener(({request:r}) => t("match", r.tabId, r.type, r.url, r.initiator||"-"));
 chrome.tabs.onCreated.addListener(x => t("created", x.id, x.url, x.pendingUrl));
 chrome.tabs.onUpdated.addListener((id,c) => t("updated", id, JSON.stringify(c)));
 for (const e of ["onBeforeNavigate","onCommitted","onErrorOccurred","onCompleted","onCreatedNavigationTarget"]) chrome.webNavigation[e].addListener(d => t(e, d.tabId, d.url, d.error||"", d.frameId||0));
 const g = chrome.tabs.get.bind(chrome.tabs); const u = chrome.tabs.update.bind(chrome.tabs);
 chrome.tabs.update = (id,p) => { t("UPDATE", id, p.url); return u(id,p).then(r=>{t("update done",id);return r},e=>{t("update FAILED",id,String(e));throw e}); };
 chrome.tabs.get = (id) => g(id).catch(e => { t("GET FAILED", id, String(e)); throw e; });
});
const tab = await A("open", MAIL); await sleep(1200); await A("attach", tab); await sleep(1200);
let bad = 0; const N = Number(process.env.N || 100);
for (let i = 0; i < N; i++) {
  await guard.call(() => { T.length = 0; });
  if (process.env.PRE) { const keep = new Set(await agent.call(async()=>(await chrome.tabs.query({})).map(t=>t.id)));
    for (const o of ["_blank','noopener","_blank","p','popup"]) await agent.call(async (id,e)=>{await chrome.debugger.sendCommand({tabId:id},"Runtime.evaluate",{expression:e,userGesture:true})}, tab, "void window.open('"+OTHER+"leak','"+o+"')");
    await sleep(1200); for (const id of await agent.call(async()=>(await chrome.tabs.query({})).map(t=>t.id))) if (!keep.has(id)) await agent.call(i=>chrome.tabs.remove(i), id);
    await guard.call(() => { T.length = 0; }); }
  const mine = await A("open", OTHER + "mine");
  await sleep(1200);
  let r; try { r = await agent.call(async id => (await chrome.scripting.executeScript({target:{tabId:id},func:()=>location.href}))[0].result, mine); } catch (e) { r = "ERR " + e.message.split("\n")[0]; }
  if (r !== OTHER + "mine" || i === 0) {
    if (r !== OTHER + "mine") bad++;
    if (bad < 9) { const t = await guard.call(() => T); console.log(i, r); for (const x of t) console.log("   ", ...x); 
      await sleep(1500); console.log("   later:", await guard.call(async id => ({ url:(await chrome.tabs.get(id)).title, free: free.has(id), g: guarded.has(id) }), mine)); }
  }
  await agent.call(i => chrome.tabs.remove(i), mine); await sleep(Math.random()*150);
}
console.log("bad", bad, "of", N); close(); server.close(); b.remove(); process.exit(0);
