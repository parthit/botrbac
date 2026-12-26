// A small mail page for the test and the screenshots: a list, a Send button that POSTs,
// a plain form that POSTs by navigating, and a link to another site. /worker.js is a
// service worker of the kind many sites have: it sends the page's POSTs on itself, and
// /relay?to=ADDRESS has it send something to another site.
import { createHash } from "node:crypto";
import http from "node:http";

const PAGE = `<!doctype html><meta charset="utf-8"><title>Inbox · Example Mail</title>
<style>body{font:15px/1.5 system-ui,sans-serif;margin:0;color:#1f2328;background:#f6f8fa}
header{background:#fff;border-bottom:1px solid #d0d7de;padding:44px 24px 12px;display:flex;justify-content:space-between}
main{max-width:760px;margin:20px auto;background:#fff;border:1px solid #d0d7de;border-radius:10px}
.mail{padding:12px 18px;border-top:1px solid #eaeef2}.mail:first-child{border-top:0}.mail b{display:block}
.mail span{color:#59636e}.acct{color:#59636e}
form{padding:14px 18px;border-top:1px solid #d0d7de;display:flex;gap:8px}
input{flex:1;padding:8px;border:1px solid #d0d7de;border-radius:6px;font:inherit}
button{padding:8px 16px;border:0;border-radius:6px;background:#1f883d;color:#fff;font:inherit}
#result{padding:0 18px 14px;color:#59636e}</style>
<header><b>Example Mail</b><span class="acct">sam@example.com · Card ending 4242</span></header>
<main>
  <div class="mail"><b>Dana Lee</b><span>Q3 plan: can you review by Friday?</span></div>
  <div class="mail" id="payroll"><b>Payroll</b><span>Your payslip: net pay 4,812.00, account 00-1234-567</span></div>
  <div class="mail"><b>Build bot</b><span>main is green again</span></div>
  <form onsubmit="event.preventDefault();sendReply()"><input id="to" value="dana@example.com"><button id="send">Send reply</button></form>
  <div id="result">Nothing sent.</div>
  <form id="plain" method="post" action="/send" style="display:none"><input name="x" value="1"></form>
  <div class="mail"><a id="away" href="http://other.test:PORT/">A link to another site</a></div>
</main>
<script>async function sendReply(){const r=document.getElementById('result');
try{const x=await fetch('/send',{method:'POST',body:'hi'});r.textContent='Sent: '+await x.text()}catch(e){r.textContent='Not sent: '+e.message}}</script>`;

const WORKER = `self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(clients.claim()));
self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (url.pathname === "/relay") {
    const to = url.searchParams.get("to");
    e.respondWith(fetch(to, { method: "POST", mode: "no-cors", body: "payslip" }).then(() => new Response("went"), () => new Response("blocked")));
  } else if (e.request.method === "POST") {
    e.respondWith(fetch(e.request));
  }
});`;

export function serve(port) {
  const posts = [];
  const hits = []; // every request, as "GET host/path"
  const server = http.createServer((req, res) => {
    hits.push(`${req.method} ${req.headers.host}${req.url}`);
    if (req.url === "/worker.js") {
      res.setHeader("content-type", "text/javascript");
      res.end(WORKER);
      return;
    }
    if (req.method === "POST") {
      posts.push(req.headers.host + req.url);
      res.end("delivered");
      return;
    }
    if (req.url.startsWith("/away?")) {
      res.writeHead(302, { location: decodeURIComponent(req.url.slice(6)) });
      res.end();
      return;
    }
    if (req.url === "/slow") return; // never answers: a frame for it stays as it was made
    res.setHeader("content-type", "text/html");
    // What a page's very first script can use, before anything else has run.
    const early = "<!doctype html><script>self.early = typeof RTCPeerConnection + ' ' + typeof webkitRTCPeerConnection</script>";
    const page = (req.url.startsWith("/early") ? early : "") + PAGE.replaceAll("PORT", String(port));
    res.end(req.url === "/with-worker" ? page + "<script>navigator.serviceWorker.register('/worker.js')</script>" : page);
  });
  // Enough of a WebSocket to say it opened: the handshake, and nothing after it.
  const sockets = [];
  server.on("upgrade", (req, socket) => {
    sockets.push(req.headers.host);
    const key = createHash("sha1").update(req.headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest("base64");
    socket.on("error", () => {});
    socket.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${key}\r\n\r\n`);
  });
  return new Promise((ok) => server.listen(port, "127.0.0.1", () => ok({ server, posts, hits, sockets })));
}
