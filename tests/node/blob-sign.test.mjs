// api/blob-sign.mjs: only the Python app may ask, only for held-file pieces.
// Run with `npm test` (node --test). Vercel is never called: most tests pass a fake SDK; the
// last ones use the real one, against a local server standing in for Blob's control API.

import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import { existsSync } from "node:fs";
import { createServer } from "node:http";
import { test } from "node:test";

import { makeHandler, sign, signerKey } from "../../api/blob-sign.mjs";

const KEY = "test-encryption-key-0123456789abcdefghijkl";
const NOW = Date.UTC(2026, 10, 24, 12, 0, 0);
// A piece of a file held until a day after `ms`.
const pathAt = (ms) => `drops/${Math.floor(ms / 1000) + 86400}/AbC_d-9/0`;
const PATH = pathAt(NOW);

function fakeToken(validUntil) {
  const payload = { storeId: "store123", pathname: "*", operations: ["put", "get"], validUntil };
  const seg = Buffer.from(JSON.stringify(payload)).toString("base64url");
  return { delegationToken: `${seg}.sig`, clientSigningToken: "client-secret", validUntil };
}

function fakeBlob() {
  const calls = { issued: 0, presigned: [] };
  return {
    calls,
    blob: {
      async issueSignedToken(options) {
        calls.issued += 1;
        calls.issueOptions = options;
        return fakeToken(options.validUntil);
      },
      async presignUrl(_token, options) {
        calls.presigned.push(options);
        return { presignedUrl: `https://vercel.com/api/blob/?pathname=${options.pathname}` };
      },
    },
  };
}

/** The real SDK, or null (and a skip) when it is not installed. Installed but failing to load
 * is a failure: that is how a broken update would look. */
async function realSdk(t) {
  if (!existsSync(new URL("../../node_modules/@vercel/blob", import.meta.url))) {
    t.skip("@vercel/blob is not installed (npm ci)");
    return null;
  }
  return import("@vercel/blob");
}

function request(payload, { key = KEY, at = NOW, method = "POST", raw, signature } = {}) {
  const body = raw ?? JSON.stringify(payload);
  const ts = String(Math.floor(at / 1000));
  const headers = {
    "content-type": "application/json",
    "x-botrbac-timestamp": ts,
    "x-botrbac-signature": signature ?? sign(signerKey(key), ts, body),
  };
  return new Request("https://example.test/api/blob-sign", {
    method,
    headers,
    body: method === "POST" ? body : undefined,
  });
}

const put = { op: "put", pathname: PATH, maxBytes: 1024, validForSeconds: 900, ttlDays: 2 };

function handler(extra = {}) {
  const fake = fakeBlob();
  const handle = makeHandler({ blob: fake.blob, env: { ENCRYPTION_KEY: KEY }, now: () => NOW, ...extra });
  return { fake, handle };
}

test("the key matches the Python derivation", () => {
  // drop_storage.signer_key: HMAC-SHA256(ENCRYPTION_KEY.strip(), "botrbac blob signer v1").
  const expected = createHmac("sha256", KEY).update("botrbac blob signer v1").digest("hex");
  assert.equal(signerKey(`  ${KEY}\n`).toString("hex"), expected);
});

test("a signed put is answered with a URL and the upload headers", async () => {
  const { fake, handle } = handler();
  const res = await handle(request(put));
  assert.equal(res.status, 200);
  const data = await res.json();
  assert.match(data.url, /^https:\/\/vercel\.com\/api\/blob\//);
  assert.equal(data.headers["x-vercel-blob-access"], "private");
  assert.equal(data.headers["x-vercel-blob-store-id"], "store123");
  const [options] = fake.calls.presigned;
  assert.equal(options.operation, "put");
  assert.equal(options.maximumSizeInBytes, 1024);
  assert.equal(options.ttlDays, 2);
  assert.equal(options.allowOverwrite, false);
  assert.equal(options.access, "private");
  assert.equal(options.validUntil, NOW + 900 * 1000);
  assert.deepEqual(options.allowedContentTypes, ["application/octet-stream"]);
  assert.equal(options.cacheControlMaxAge, 60);
  // The token can sign uploads and reads only, never more than one assistant upload.
  assert.deepEqual(fake.calls.issueOptions.operations, ["put", "get"]);
  assert.equal(fake.calls.issueOptions.maximumSizeInBytes, 50 * 1024 * 1024);
});

test("nothing is signed for a file whose hold has ended, or held past Blob's own expiry", async () => {
  const { fake, handle } = handler();
  const now = Math.floor(NOW / 1000);
  const get = { op: "get", validForSeconds: 300 };
  assert.equal((await handle(request({ ...get, pathname: `drops/${now}/abc/0` }))).status, 400);
  assert.equal((await handle(request({ ...put, pathname: `drops/${now - 1}/abc/0` }))).status, 400);
  // ttlDays is 2: Blob deletes the piece then, so the file may not be held longer.
  const late = `drops/${now + 2 * 86400 + 1}/abc/0`;
  assert.equal((await handle(request({ ...put, pathname: late }))).status, 400);
  assert.equal((await handle(request({ ...put, pathname: `drops/${now + 2 * 86400}/abc/0` }))).status, 200);
  assert.equal(fake.calls.presigned.length, 1);
});

test("the token is reused until near its expiry", async () => {
  let now = NOW;
  const { fake, handle } = handler({ now: () => now });
  await handle(request(put, { at: now }));
  await handle(request({ op: "get", pathname: PATH, validForSeconds: 300 }, { at: now }));
  assert.equal(fake.calls.issued, 1);
  now += 2 * 60 * 60 * 1000 - 10 * 60 * 1000; // 10 minutes left: less than one URL's life
  await handle(request(put, { at: now }));
  assert.equal(fake.calls.issued, 2);
});

test("a wrong signature, another key, or no signature is refused", async () => {
  const { fake, handle } = handler();
  assert.equal((await handle(request(put, { key: "another-key" }))).status, 401);
  assert.equal((await handle(request(put, { signature: "0".repeat(64) }))).status, 401);
  assert.equal((await handle(request(put, { signature: "nothex" }))).status, 401);
  const bare = new Request("https://example.test/api/blob-sign", { method: "POST", body: "{}" });
  assert.equal((await handle(bare)).status, 401);
  assert.equal(fake.calls.issued, 0);
});

test("a body changed after signing is refused", async () => {
  const { handle } = handler();
  const body = JSON.stringify(put);
  const ts = String(Math.floor(NOW / 1000));
  const signature = sign(signerKey(KEY), ts, body);
  const tampered = JSON.stringify({ ...put, maxBytes: 4 * 1024 * 1024 });
  const res = await handle(request(null, { raw: tampered, signature }));
  assert.equal(res.status, 401);
});

test("a request older or newer than 60 seconds is refused", async () => {
  const { handle } = handler();
  assert.equal((await handle(request(put, { at: NOW - 61_000 }))).status, 401);
  assert.equal((await handle(request(put, { at: NOW + 61_000 }))).status, 401);
  assert.equal((await handle(request(put, { at: NOW - 59_000 }))).status, 200);
});

test("only held-file piece pathnames are signed", async () => {
  const { fake, handle } = handler();
  for (const pathname of [
    PATH.replace("drops/", "other/"),
    `${PATH}/../../secret`,
    PATH.replace(/\/0$/, ""),
    "drops/x/abc/0",
    PATH.replace("AbC_d-9", "a.b"),
    `${PATH}1234`,
    PATH.replace("AbC_d-9", "a".repeat(65)),
    `drops/${"9".repeat(13)}/abc/0`,
    ` ${PATH}`,
    `${PATH}\n`,
    "*",
  ]) {
    const res = await handle(request({ ...put, pathname }));
    assert.equal(res.status, 400, pathname);
  }
  assert.equal(fake.calls.presigned.length, 0);
});

test("sizes, lifetimes and operations are bounded", async () => {
  const { handle } = handler();
  const bad = [
    { ...put, op: "delete" },
    { ...put, maxBytes: 4 * 1024 * 1024 + 30 },
    { ...put, maxBytes: 0 },
    { ...put, maxBytes: undefined },
    { ...put, validForSeconds: 901 },
    { ...put, ttlDays: 0 },
    { ...put, ttlDays: 1.5 },
    { op: "get", pathname: PATH, validForSeconds: 0 },
  ];
  for (const payload of bad) {
    assert.equal((await handle(request(payload))).status, 400, JSON.stringify(payload));
  }
  assert.equal((await handle(request(null, { raw: "not json" }))).status, 400);
  assert.equal((await handle(request(null, { raw: "[1]" }))).status, 400);
});

test("only POST, and nothing without ENCRYPTION_KEY", async () => {
  const { handle } = handler();
  assert.equal((await handle(request(put, { method: "GET" }))).status, 405);
  const fake = fakeBlob();
  const unset = makeHandler({ blob: fake.blob, env: {}, now: () => NOW });
  assert.equal((await unset(request(put))).status, 503);
});

test("a large body is refused before it is read", async () => {
  const { handle } = handler();
  const res = await handle(request(null, { raw: `{"pad":"${"x".repeat(5000)}"}` }));
  assert.equal(res.status, 413);
});

test("a large body without content-length is cut off while it is read", async () => {
  const { fake, handle } = handler();
  let sent = 0;
  const stream = new ReadableStream({
    pull(controller) {
      sent += 1024;
      controller.enqueue(new Uint8Array(1024).fill(120));
      if (sent > 1024 * 1024) controller.close();
    },
  });
  const ts = String(Math.floor(NOW / 1000));
  const req = new Request("https://example.test/api/blob-sign", {
    method: "POST",
    body: stream,
    duplex: "half",
    headers: { "x-botrbac-timestamp": ts, "x-botrbac-signature": "0".repeat(64) },
  });
  assert.equal(req.headers.get("content-length"), null);
  const res = await handle(req);
  assert.equal(res.status, 413);
  assert.ok(sent < 64 * 1024, `read ${sent} bytes`);
  assert.equal(fake.calls.issued, 0);
});

test("a failure from Blob is a 502 and the next request asks for a new token", async () => {
  const fake = fakeBlob();
  let fail = true;
  const blob = {
    ...fake.blob,
    async presignUrl(token, options) {
      if (fail) throw new Error("boom");
      return fake.blob.presignUrl(token, options);
    },
  };
  const handle = makeHandler({ blob, env: { ENCRYPTION_KEY: KEY }, now: () => NOW });
  assert.equal((await handle(request(put))).status, 502);
  fail = false;
  assert.equal((await handle(request(put))).status, 200);
  assert.equal(fake.calls.issued, 2);
});

test("the real presignUrl accepts what is asked of it", async (t) => {
  const real = await realSdk(t);
  if (!real) return;
  const fake = fakeBlob();
  const blob = { issueSignedToken: fake.blob.issueSignedToken, presignUrl: real.presignUrl };
  // The real presignUrl checks expiry against the real clock.
  const handle = makeHandler({ blob, env: { ENCRYPTION_KEY: KEY } });
  const at = Date.now();
  const pathname = pathAt(at);
  const res = await handle(request({ ...put, pathname }, { at }));
  assert.equal(res.status, 200);
  const upload = new URL((await res.json()).url);
  assert.equal(upload.origin, "https://vercel.com");
  assert.equal(upload.pathname, "/api/blob/");
  assert.equal(upload.searchParams.get("pathname"), pathname);
  assert.equal(upload.searchParams.get("vercel-blob-allowed-content-types"), "application/octet-stream");
  assert.equal(upload.searchParams.get("vercel-blob-cache-control-max-age"), "60");
  assert.equal(upload.searchParams.get("vercel-blob-maximum-size-in-bytes"), "1024");
  assert.equal(upload.searchParams.get("vercel-blob-ttl-days"), "2");
  assert.equal(upload.searchParams.get("vercel-blob-allow-overwrite"), "false");
  const got = await handle(request({ op: "get", pathname, validForSeconds: 300 }, { at }));
  assert.equal(got.status, 200);
  const download = new URL((await got.json()).url);
  assert.equal(download.origin, "https://store123.private.blob.vercel-storage.com");
  assert.equal(download.pathname, `/${pathname}`);
});

// ---- assistant uploads (uploads/<expiry>/<id>) -----------------------------------------

const UPLOAD = `uploads/${Math.floor(NOW / 1000) + 900}/AbCdEfGhIjKlMnOp_-12`;
const uploadPut = { op: "put", pathname: UPLOAD, maxBytes: 20 * 1024 * 1024, validForSeconds: 900, ttlDays: 1 };

test("an assistant upload gets a put URL for that pathname, up to the whole file", async () => {
  const { fake, handle } = handler();
  const res = await handle(request(uploadPut));
  assert.equal(res.status, 200);
  const data = await res.json();
  assert.match(data.url, /^https:\/\/vercel\.com\/api\/blob\//);
  const [options] = fake.calls.presigned;
  assert.equal(options.pathname, UPLOAD);
  assert.equal(options.maximumSizeInBytes, 20 * 1024 * 1024);
  assert.equal(options.allowOverwrite, false);
  assert.equal(options.addRandomSuffix, false);
  assert.equal(options.access, "private");
});

test("an assistant upload is never readable through the signer, and is bounded", async () => {
  const { fake, handle } = handler();
  const now = Math.floor(NOW / 1000);
  const bad = [
    { op: "get", pathname: UPLOAD, validForSeconds: 60 },
    { ...uploadPut, maxBytes: 50 * 1024 * 1024 + 1 },
    { ...uploadPut, pathname: `uploads/${now}/AbCdEfGhIjKlMnOp` },
    { ...uploadPut, pathname: `uploads/${now + 2 * 86400}/AbCdEfGhIjKlMnOp` },
    { ...uploadPut, pathname: `uploads/${now + 60}/short` },
    { ...uploadPut, pathname: `uploads/${now + 60}/AbCdEfGhIjKlMnOp/0` },
    { ...uploadPut, pathname: `uploads/${now + 60}/../drops/AbCdEfGhIjKlMnOp` },
    { ...uploadPut, pathname: `uploads/${now + 60}/AbCdEfGhIjKlMnOp.pdf` },
  ];
  for (const payload of bad) {
    assert.equal((await handle(request(payload))).status, 400, JSON.stringify(payload));
  }
  assert.equal(fake.calls.presigned.length, 0);
  // A held-file piece keeps its own, smaller cap.
  assert.equal((await handle(request({ ...put, maxBytes: 4 * 1024 * 1024 + 30 }))).status, 400);
});

// ---- the real SDK, end to end but for Vercel itself ------------------------------------

/** A local stand-in for Blob's control API: records each request, answers with `reply`. */
async function controlApi(t, reply) {
  const seen = [];
  const server = createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const body = JSON.parse(Buffer.concat(chunks).toString("utf8"));
    seen.push({ method: req.method, url: req.url, headers: req.headers, body });
    const [status, data] = reply(body);
    res.writeHead(status, { "content-type": "application/json" });
    res.end(JSON.stringify(data));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => {
    server.close();
    server.closeAllConnections();
  });
  return { seen, url: `http://127.0.0.1:${server.address().port}` };
}

/** Sets environment variables for one test (undefined unsets). */
function setEnv(t, values) {
  for (const [name, value] of Object.entries(values)) {
    const before = process.env[name];
    const put = (v) => (v === undefined ? delete process.env[name] : (process.env[name] = v));
    put(value);
    t.after(() => put(before));
  }
}

/** The handler on the real SDK; only issueSignedToken is pointed at the stand-in. */
async function realHandler(t, api) {
  const real = await realSdk(t);
  if (!real) return null;
  setEnv(t, { VERCEL_BLOB_API_URL: undefined, VERCEL_BLOB_RETRIES: "0" });
  const blob = {
    presignUrl: real.presignUrl,
    async issueSignedToken(options) {
      process.env.VERCEL_BLOB_API_URL = api.url;
      try {
        return await real.issueSignedToken(options);
      } finally {
        delete process.env.VERCEL_BLOB_API_URL;
      }
    },
  };
  return makeHandler({ blob, env: { ENCRYPTION_KEY: KEY } });
}

const RW_TOKEN = "vercel_blob_rw_store123_not-a-real-secret";

test("the real SDK asks for the token this function needs, and its version is the one handed out", async (t) => {
  const api = await controlApi(t, (body) => [200, fakeToken(body.validUntil)]);
  const handle = await realHandler(t, api);
  if (!handle) return;
  setEnv(t, { BLOB_READ_WRITE_TOKEN: RW_TOKEN, BLOB_STORE_ID: undefined, VERCEL_OIDC_TOKEN: undefined });
  const at = Date.now();
  const pathname = pathAt(at);
  const res = await handle(request({ ...put, pathname }, { at }));
  assert.equal(res.status, 200);
  const { url, headers } = await res.json();

  assert.equal(api.seen.length, 1);
  const [asked] = api.seen;
  assert.equal(`${asked.method} ${asked.url}`, "POST /signed-token");
  assert.equal(asked.headers.authorization, `Bearer ${RW_TOKEN}`);
  assert.equal(asked.headers["x-vercel-blob-store-id"], "store123");
  assert.deepEqual(asked.body.operations, ["put", "get"]);
  assert.equal(asked.body.pathname, "*");
  assert.equal(asked.body.maximumSizeInBytes, 50 * 1024 * 1024);
  // The browser's PUT has to name the API version its URL was signed for.
  assert.equal(headers["x-api-version"], asked.headers["x-api-version"]);

  // Blob checks this signature: HMAC-SHA256 over the operation, the pathname and every limit
  // in the URL. A limit left out of it could be edited by whoever holds the URL.
  const query = new URL(url).searchParams;
  const signed = ["operation=put", `pathname=${pathname}`];
  for (const [name, value] of query) {
    if (name === "pathname" || /^vercel-blob-(delegation|signature)$/.test(name)) continue;
    signed.push(`${name}=${value}`);
  }
  // Operation, pathname and the 7 limits makeHandler sets. One more or less is worth a look.
  assert.equal(signed.length, 9);
  const mac = createHmac("sha256", "client-secret").update(signed.sort().join("\n")).digest("base64url");
  assert.equal(query.get("vercel-blob-signature"), mac);
  const until = Number(query.get("vercel-blob-valid-until"));
  assert.ok(until >= at + 900_000 && until < at + 960_000, `valid until ${until}`);
});

test("the real SDK signs in with Vercel's OIDC token when only the store id is set", async (t) => {
  const api = await controlApi(t, (body) => [200, fakeToken(body.validUntil)]);
  const handle = await realHandler(t, api);
  if (!handle) return;
  setEnv(t, { BLOB_READ_WRITE_TOKEN: undefined, BLOB_STORE_ID: "store_store123", VERCEL_OIDC_TOKEN: undefined });
  const claims = Buffer.from(JSON.stringify({ exp: Math.floor(Date.now() / 1000) + 3600 }));
  const oidc = `e30.${claims.toString("base64url")}.sig`;
  // Where Vercel's runtime puts it, for each request.
  const context = Symbol.for("@vercel/request-context");
  globalThis[context] = { get: () => ({ headers: { "x-vercel-oidc-token": oidc } }) };
  t.after(() => delete globalThis[context]);
  const at = Date.now();
  const res = await handle(request({ ...put, pathname: pathAt(at) }, { at }));
  assert.equal(res.status, 200);
  assert.equal(api.seen[0].headers.authorization, `Bearer ${oidc}`);
  assert.equal(api.seen[0].headers["x-vercel-blob-store-id"], "store123");
});

test("a refusal from Blob through the real SDK is a 502 that names no secret", async (t) => {
  const api = await controlApi(t, () => [403, { error: { code: "forbidden", message: RW_TOKEN } }]);
  const handle = await realHandler(t, api);
  if (!handle) return;
  setEnv(t, { BLOB_READ_WRITE_TOKEN: RW_TOKEN, BLOB_STORE_ID: undefined, VERCEL_OIDC_TOKEN: undefined });
  const logged = t.mock.method(console, "error", () => {});
  const at = Date.now();
  const res = await handle(request({ ...put, pathname: pathAt(at) }, { at }));
  assert.equal(res.status, 502);
  assert.deepEqual(await res.json(), { error: "signing failed" });
  assert.equal(api.seen.length, 1);
  assert.doesNotMatch(JSON.stringify(logged.mock.calls.map((c) => c.arguments)), /not-a-real-secret/);
});
