// 每日摘要：信照舊寄，另外留一份給 notify-hub 拉（issue #3）。
// 走真的 scheduled() 與 fetch()；cloudflare:email 在 Node 裡沒有，用 loader 換成假的。
import { test, mock } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { register } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";

const stub = "data:text/javascript," + encodeURIComponent(
  "export class EmailMessage { constructor(from, to, raw) { Object.assign(this, { from, to, raw }); } }");
register("data:text/javascript," + encodeURIComponent(
  `export const resolve = (s, c, next) => s === "cloudflare:email" ? { url: ${JSON.stringify(stub)}, shortCircuit: true } : next(s, c);`));
const { default: worker } = await import("../src/index.js");

const FIXTURE = new URL("./fixtures/notify-hub-page.json", import.meta.url);
const TOKEN = "test-token";
const NOW = Date.parse("2026-12-27T03:00:05Z");   // 12/26 21:00 CST
const PLANS = [{ name: "一號店 · B案", ts: NOW / 1000 - 3600 }, { name: "Plan 🧋 \u0007x\ud83e", ts: NOW / 1000 - 7200 }];

// meta 表用 Map；只認得摘要用到的那幾句 SQL，其他一律丟錯。
function setup({ plans = PLANS, token = TOKEN, failEvent = false, failMail = false } = {}) {
  const meta = new Map();
  const mails = [];
  const run = (sql, args) => {
    if (/FROM plans/.test(sql)) return plans;
    if (/SELECT v FROM meta/.test(sql)) return meta.has("digest_last_sent") ? [{ v: meta.get("digest_last_sent") }] : [];
    if (/SELECT k, v FROM meta/.test(sql)) {
      return [...meta].filter(([k]) => k > args[0] && k.startsWith("digest_event:")).sort(([a], [b]) => (a < b ? -1 : 1))
        .slice(0, args[1]).map(([k, v]) => ({ k, v }));
    }
    assert.match(sql, /INSERT OR REPLACE INTO meta/);
    if (args.length === 2 && failEvent) throw new Error("D1 down");
    meta.set(...(args.length === 2 ? args : ["digest_last_sent", args[0]]));
    return [];
  };
  const stmt = (sql, args = []) => ({
    bind: (...a) => stmt(sql, a),
    first: async () => run(sql, args)[0] ?? null,
    all: async () => ({ results: run(sql, args) }),
    run: async () => { run(sql, args); return { meta: { changes: 1 } }; },
  });
  const env = {
    DB: { prepare: (sql) => stmt(sql) },
    DIGEST: { send: async (m) => { if (failMail) throw new Error("mail down"); mails.push(m); } },
    DIGEST_TO: "me@example.com",
    ...(token ? { NOTIFY_HUB_TOKEN: token } : {}),
  };
  return { env, meta, mails };
}

async function digest(env) {
  mock.timers.enable({ apis: ["Date"], now: NOW });
  try { await worker.scheduled({}, env, {}); } finally { mock.timers.reset(); }
}

const pull = (env, since = "0", auth = `Bearer ${TOKEN}`) => worker.fetch(
  new Request(`https://drinkshop.andremusic.dev/api/notify-hub/events?since=${since}`, { headers: auth ? { Authorization: auth } : {} }), env, {});
const mailBody = (m) => Buffer.from(m.raw.split("\r\n\r\n")[1], "base64").toString();
const eventKeys = (meta) => [...meta.keys()].filter((k) => k.startsWith("digest_event:"));

test("沒設 NOTIFY_HUB_TOKEN：照舊只寄信，不存事件，端點 404", async () => {
  const { env, meta, mails } = setup({ token: "" });
  await digest(env);
  assert.equal(mails.length, 1);
  assert.deepEqual([...meta], [["digest_last_sent", "2026-12-26"]]);
  assert.equal((await pull(env)).status, 404);
  assert.equal((await pull(env, "0", "Bearer undefined")).status, 404);
});

test("開啟後：信照寄一封，端點吐出約定的那一頁", async () => {
  const { env, meta, mails } = setup();
  await digest(env);
  await digest(env);   // cron 第二次醒來
  assert.equal(mails.length, 1);
  assert.equal(meta.get("digest_last_sent"), "2026-12-26");
  const res = await pull(env);
  assert.equal(res.status, 200);
  const page = await res.json();
  assert.deepEqual(page, JSON.parse(readFileSync(FIXTURE, "utf8")));
  assert.equal(page.events[0].body.split("\n")[2], mailBody(mails[0]).split("\n")[2], "內文跟信一樣");
  assert.deepEqual(await (await pull(env, page.cursor)).json(), { events: [], cursor: page.cursor, more: false });
});

test("存事件失敗不影響寄信與當天標記", async () => {
  const { env, meta, mails } = setup({ failEvent: true });
  const error = mock.method(console, "error", () => {});
  await digest(env);
  assert.deepEqual(error.mock.calls.map((c) => c.arguments), [["digest event not recorded:", "Error"]]);
  error.mock.restore();
  assert.equal(mails.length, 1);
  assert.deepEqual([...meta], [["digest_last_sent", "2026-12-26"]]);
});

test("寄信失敗或沒有更新就不存事件", async () => {
  const down = setup({ failMail: true });
  await assert.rejects(digest(down.env), /mail down/);
  assert.equal(down.meta.size, 0);
  const none = setup({ plans: [] });
  await digest(none.env);
  assert.deepEqual(eventKeys(none.meta), []);
});

test("token 不對 401，cursor 不對 400", async () => {
  const { env } = setup();
  for (const auth of ["", "Bearer ", "Bearer wrong", TOKEN]) assert.equal((await pull(env, "0", auth)).status, 401);
  for (const since of ["x", "2026-12-26%25", "1"]) assert.equal((await pull(env, since)).status, 400);
});

test("超過一頁用 cursor 接著拿，不漏不重", async () => {
  const { env, meta } = setup();
  const days = Array.from({ length: 101 }, (_, i) => new Date(Date.UTC(2026, 0, 1 + i)).toISOString().slice(0, 10));
  for (const d of days) meta.set(`digest_event:${d}`, JSON.stringify({ id: d }));
  const got = [];
  let page = { cursor: "0", more: true };
  while (page.more) {
    page = await (await pull(env, page.cursor)).json();
    got.push(...page.events.map((e) => e.id));
  }
  assert.deepEqual(got, days);
});

test("過長的內文截到 notify-hub 的上限", async () => {
  const { env } = setup({ plans: Array.from({ length: 200 }, () => ({ name: "🧋".repeat(80), ts: NOW / 1000 })) });
  await digest(env);
  const { body } = (await (await pull(env)).json()).events[0];
  assert.equal([...body].length, 10_000);
  assert.ok(body.endsWith("（過長，已截斷）"));
});

// 跨 repo 契約：把 Worker 真的吐出來的列餵給 notify-hub 的 ingest（shadow，不連網、不寄信）。
const hub = process.env.NOTIFY_HUB_CHECKOUT;
test("notify-hub 收下 Worker 產生的列", { skip: !hub && "沒設 NOTIFY_HUB_CHECKOUT" }, async () => {
  const dir = mkdtempSync(join(tmpdir(), "digest-hub-"));
  try {
    for (const plans of [PLANS, Array.from({ length: 200 }, () => ({ name: "🧋".repeat(80), ts: NOW / 1000 }))]) {
      const { env } = setup({ plans });
      await digest(env);
      const { events } = await (await pull(env)).json();
      const out = execFileSync("python3", ["-B", "-m", "notify_hub", "ingest", "--source", "-", "--repo", "drink-shop-planner"], {
        cwd: hub, input: events.map((e) => JSON.stringify(e)).join("\n"), encoding: "utf8",
        env: { PATH: process.env.PATH, HOME: process.env.HOME, NOTIFY_HUB_EMAIL: "me@example.com",
               NOTIFY_HUB_STATE_DB: join(dir, "state.db"), NOTIFY_HUB_LEGACY_DIR: join(dir, "legacy") },
      });
      const summary = JSON.parse(out);
      assert.deepEqual([summary.processed, summary.failed], [1, 0]);
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
