// 存檔紀錄的端到端測試：真的 SQLite（schema.sql）＋真的 fetch handler，
// 再經 scripts/probe、scripts/import-events 寫成 events.jsonl，最後跑 scripts/metrics。
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createServer } from "node:http";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

import worker from "../src/index.js";

const sqlite = await import("node:sqlite").catch(() => null);   // Node 22.5 起才有
const opts = { skip: sqlite ? false : "這個 Node 沒有 node:sqlite" };
const root = fileURLToPath(new URL("../..", import.meta.url));

// D1 介面的最小轉接。beforeCheck：在讀回之前動手腳，模擬資料壞掉。
function d1({ events = true } = {}) {
  const raw = new sqlite.DatabaseSync(":memory:");
  raw.exec(readFileSync(join(root, "worker/schema.sql"), "utf8"));
  if (!events) raw.exec("DROP TABLE events");
  const db = { raw, beforeCheck: null };
  db.prepare = (sql) => {
    const stmt = (args) => ({
      bind: (...a) => stmt(a),
      all: async () => ({ results: raw.prepare(sql).all(...args) }),
      first: async () => {
        if (/AS saved/.test(sql)) db.beforeCheck?.();
        return raw.prepare(sql).get(...args) ?? null;
      },
      run: async () => ({ meta: { changes: Number(raw.prepare(sql).run(...args).changes) } }),
    });
    return stmt([]);
  };
  return db;
}

async function call(db, method, path, body) {
  const waits = [];
  const ASSETS = { fetch: async () => new Response(readFileSync(join(root, "app.html"))) };
  const res = await worker.fetch(
    new Request("https://x.test" + path, { method, body: body && JSON.stringify(body) }),
    { DB: db, ASSETS }, { waitUntil: (p) => waits.push(p) });
  await Promise.all(waits);
  return res;
}

const rows = (db) => db.raw.prepare("SELECT * FROM events ORDER BY rowid").all();
const results = (db) => rows(db).map((r) => `${r.event}:${r.result}`);
const newPlan = async (db) => (await (await call(db, "POST", "/api/plans", { name: "媽媽的方案" })).json()).id;

function run(script, args, input = "") {
  return new Promise((resolve, reject) => {
    const p = spawn("python3", ["-B", join(root, "scripts", script), ...args]);
    let out = "", err = "";
    p.stdout.on("data", (d) => { out += d; });
    p.stderr.on("data", (d) => { err += d; });
    p.on("close", (code) => (code ? reject(new Error(err)) : resolve(out)));
    p.stdin.end(input);
  });
}

test("存檔：成功記 save＋check，衝突、找不到、壞 body 只記 save；只有 id／時間／結果", opts, async () => {
  const db = d1();
  const id = await newPlan(db);
  assert.equal((await call(db, "PUT", `/api/plans/${id}`, { baseRev: 1, plan: { items: [{ n: "秘密" }] } })).status, 200);
  assert.equal((await call(db, "PUT", `/api/plans/${id}`, { baseRev: 1, plan: {} })).status, 409);
  assert.equal((await call(db, "PUT", "/api/plans/abcdef12", { baseRev: 1, plan: {} })).status, 404);
  assert.equal((await call(db, "PUT", "/api/structure", { baseRev: 0 })).status, 400);
  assert.equal((await call(db, "PUT", "/api/structure", { baseRev: 0, structure: { elements: [] } })).status, 200);
  await call(db, "GET", `/api/plans/${id}`);
  assert.deepEqual(results(db), ["save:saved", "check:ok", "save:conflict", "save:not_found",
    "save:bad_request", "save:saved", "check:ok"]);
  const [save, check] = rows(db);
  assert.equal(save.id, check.id, "同一次嘗試同一個 id");
  assert.equal(save.rev, 2);
  assert.deepEqual(Object.keys(save), ["id", "ts", "event", "result", "rev"]);
  assert.doesNotMatch(JSON.stringify(rows(db)), new RegExp(`秘密|媽媽|${id}`));
});

test("讀回：版本不見＝unreadable，內容被蓋＝silent_overwrite，別人接著存不算遺失", opts, async () => {
  const cases = {
    "check:unreadable": "DELETE FROM revisions",
    "check:silent_overwrite": "UPDATE plans SET plan = '{}'",
    "check:ok": "UPDATE plans SET plan = '{}', rev = rev + 1",
  };
  for (const [want, sql] of Object.entries(cases)) {
    const db = d1();
    const id = await newPlan(db);
    db.beforeCheck = () => db.raw.exec(sql);
    await call(db, "PUT", `/api/plans/${id}`, { baseRev: 1, plan: { items: [1] } });
    assert.equal(results(db)[1], want);
  }
});

test("記錄失敗（表還沒建）不影響存檔", opts, async () => {
  const db = d1({ events: false });
  const id = await newPlan(db);
  const res = await call(db, "PUT", `/api/plans/${id}`, { baseRev: 1, plan: {} });
  assert.deepEqual([res.status, await res.json()], [200, { ok: true, rev: 2 }]);
});

test("存檔中途資料庫出錯：回 500，記 save:error", opts, async () => {
  const db = d1();
  const id = await newPlan(db);
  db.raw.exec("DROP TABLE revisions");
  assert.equal((await call(db, "PUT", `/api/plans/${id}`, { baseRev: 1, plan: {} })).status, 500);
  assert.deepEqual(results(db), ["save:error"]);
});

test("探測＋匯入＋metrics：三個數字都有值，方案與列表不變", opts, async (t) => {
  const db = d1();
  const id = await newPlan(db);
  await call(db, "PUT", `/api/plans/${id}`, { baseRev: 1, plan: { items: [] } });
  await call(db, "PUT", `/api/plans/${id}`, { baseRev: 1, plan: {} });
  const real = () => db.raw.prepare("SELECT * FROM plans WHERE id <> 'probe'").all();
  const before = real();
  const list = await (await call(db, "GET", "/api/plans")).json();

  const state = mkdtempSync(join(tmpdir(), "dsp-events-"));
  let live = true;
  const srv = createServer(async (q, s) => {
    const r = live ? await call(db, q.method, q.url) : new Response("", { status: 503 });
    s.writeHead(r.status).end(Buffer.from(await r.arrayBuffer()));
  });
  await new Promise((ok) => srv.listen(0, "127.0.0.1", ok));
  t.after(() => { srv.close(); rmSync(state, { recursive: true }); });
  const probe = () => run("probe", ["--url", `http://127.0.0.1:${srv.address().port}`, "--state", state]);
  const metrics = async () => JSON.parse(await run("metrics", ["--fixture", state, "--json"]));

  const row = JSON.parse(await probe());
  assert.deepEqual([row.open_ok, row.save_ok], [true, true]);
  assert.match(row.timestamp, /-0[56]:00$/, "寫的是 America/Chicago 當地時間");
  await probe();                                             // 第二次走 UPDATE 那條
  assert.deepEqual(real(), before, "探測不碰真的方案");
  assert.deepEqual(await (await call(db, "GET", "/api/plans")).json(), list, "列表看不到探測列");

  const dump = JSON.stringify([{ results: rows(db), success: true }]);
  assert.match(await run("import-events", ["--state", state], dump), /added 3 of 3/);
  assert.match(await run("import-events", ["--state", state], dump), /added 0 of 3/);
  assert.deepEqual(await metrics(), {
    save_success_rate: { value: 0.5, count: 2 }, data_loss: { value: 0, count: 1 }, availability: { value: 1, count: 1 },
  });

  live = false;                                              // 同一天再失敗一次 → 那天不算可用
  await probe();
  const days = new Set(readFileSync(join(state, "events.jsonl"), "utf8").trim().split("\n").map(JSON.parse)
    .filter((e) => e.event === "probe").map((e) => e.timestamp.slice(0, 10)));
  if (days.size === 1) assert.deepEqual((await metrics()).availability, { value: 0, count: 1 });
});
