/**
 * drink-shop-planner —— Cloudflare Workers 版後端。
 *
 * 從 server.py（271 行 Python，跑在 Mac mini 上）移植過來，API 契約完全一致，
 * 前端 app.html 一行都不用改。
 *
 * ## 樂觀鎖怎麼換掉 threading.Lock
 *
 * server.py 用一把全域 threading.Lock 把「讀 rev → 比對 baseRev → 寫入」框成
 * 臨界區。Workers 沒有跨請求的鎖，也不該有 —— 它可能同時在多個節點執行。
 *
 * 改用 D1 的條件式 UPDATE：
 *
 *     UPDATE plans SET rev = rev + 1, ... WHERE id = ? AND rev = ?
 *
 * SQLite 保證單一 statement 的原子性，所以 WHERE 子句本身就是 compare-and-swap。
 * `meta.changes === 0` 表示 rev 已經被別人改掉了 —— 這就是衝突，回 409 帶上目前
 * 版本讓前端重載。**比原本的鎖更正確**：原版在多行程部署下會失效，這版不會。
 *
 * 垃圾桶改成 deleted_at 軟刪除，不再搬檔案。
 */

import { DEFAULT_STRUCTURE, floorOf } from "./rules.js";
import { isParked } from "./floors.js";

const KEEP_REVISIONS = 50;

// 建築結構（梁／樓梯／廁所／玄關）全部方案共用一份，存在 plans 表的保留列。
// 它的 id 不是 hex，所以 /api/plans/{id} 那組路由碰不到它；列表也要濾掉。
const STRUCTURE_ID = "structure";
// 探測專用的保留列，永遠帶 deleted_at：列表、摘要信、縮圖都看不到它，也碰不到任何真的方案。
const PROBE_ID = "probe";
const PLAN_W = 1300;
const PLAN_H = 375;

// 結構元件的 kind 允許集合。前端 app.html 的「＋ 梁／＋ 廁所／＋ 房間隔層」按鈕
// （加上預設的玄關、原本就有的樓梯）只會送這五種；其他值一律當壞 body 回 400，
// 因為 kind 會被寫進縮圖 SVG 的屬性，不能讓任意字串進 D1。
// partition（房間隔層）2026-09-17 加：隔間牆從方案設備搬進結構，全部方案共用。
// walkway（走道）2026-09-18 加：樓梯前後與梯段下方要留的 80 cm 通道，設備壓到會警告。
const ELEMENT_KINDS = ["beam", "stairs", "bath", "entry", "partition", "walkway"];

// XML 屬性值跳脫（& < > " '）。縮圖 SVG 插進屬性的字串都要過這裡 ——
// 即使 D1 裡已經有 normalizeElements 上線前寫入的舊資料，也不會跳出屬性。
const xmlAttr = (v) => String(v)
  .replace(/&/g, "&amp;")
  .replace(/</g, "&lt;")
  .replace(/>/g, "&gt;")
  .replace(/"/g, "&quot;")
  .replace(/'/g, "&#39;");

const CAT_FILL = {
  counter: "#d3e3de", cold: "#cfe0e8", water: "#cfe6e2", heat: "#f0dcc6",
  seal: "#e4ddf1", shrine: "#eee0c2", shelf: "#dee4e4",
};
const CAT_STROKE = {
  counter: "#2f6f63", cold: "#4a86a6", water: "#2f8f8a", heat: "#c47a3a",
  seal: "#7a5fb0", shrine: "#a5842f", shelf: "#6b7a7a",
};

const json = (obj, status = 200) =>
  new Response(JSON.stringify(obj), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" },
  });

const validId = (id) => /^[a-f0-9]{6,32}$/.test(id || "");
const now = () => Math.floor(Date.now() / 1000);

function hexId() {
  const b = new Uint8Array(8);
  crypto.getRandomValues(b);
  return [...b].map((x) => x.toString(16).padStart(2, "0")).join("");
}

async function readBody(request) {
  try {
    const t = await request.text();
    if (!t || t.length > 8_000_000) return {};
    return JSON.parse(t);
  } catch {
    return {};
  }
}

/** 存一份版本快照，並修剪到只留最近 KEEP_REVISIONS 份。 */
async function writeRevision(db, planId, rev, ts, planText) {
  await db.prepare(
    "INSERT OR REPLACE INTO revisions (plan_id, rev, ts, plan) VALUES (?, ?, ?, ?)"
  ).bind(planId, rev, ts, planText).run();

  await db.prepare(
    `DELETE FROM revisions WHERE plan_id = ?1 AND rev NOT IN
       (SELECT rev FROM revisions WHERE plan_id = ?1 ORDER BY rev DESC LIMIT ?2)`
  ).bind(planId, KEEP_REVISIONS).run();
}

/** 存檔後讀回：版本紀錄要有這一版且內容相同，目前那列不能比它舊、同版內容要一樣。 */
async function readBack(db, planId, rev, planText) {
  const row = await db.prepare(
    `SELECT p.rev, p.plan, r.plan AS saved FROM plans p
       LEFT JOIN revisions r ON r.plan_id = p.id AND r.rev = ?2 WHERE p.id = ?1`
  ).bind(planId, rev).first();
  if (!row || row.saved == null) return "unreadable";
  const overwritten = row.saved !== planText || row.rev < rev || (row.rev === rev && row.plan !== planText);
  return overwritten ? "silent_overwrite" : "ok";
}

// 「存檔」＝這兩個 PUT。scripts/metrics 讀的 save／check 就是這裡記的（表：schema.sql 的 events）。
const SAVE_PATH = /^\/api\/(structure|plans\/[a-f0-9]+)$/;
const SAVE_RESULT = { 200: "saved", 400: "bad_request", 404: "not_found", 409: "conflict" };

/** 記一次存檔嘗試，成功的再讀回驗一次。只存 id／時間／結果／版本；失敗只留 log，不影響存檔。 */
async function recordSave(db, status, saved) {
  try {
    const id = hexId();
    const add = (event, result) => db.prepare(
      "INSERT INTO events (id, ts, event, result, rev) VALUES (?, ?, ?, ?, ?)"
    ).bind(id, now(), event, result, saved.rev ?? null).run();
    await add("save", SAVE_RESULT[status] ?? "error");
    if (saved.rev) await add("check", await readBack(db, saved.planId, saved.rev, saved.planText));
  } catch (err) {
    console.log("events:", String(err));
  }
}

/** POST /api/probe —— 在保留列走一次真的寫入＋讀回（scripts/probe 用）。 */
async function handleProbe(db) {
  const planText = JSON.stringify({ probe: hexId() });
  const ts = now();
  const { rev } = await db.prepare(
    `INSERT INTO plans (id, name, rev, ts, plan, deleted_at) VALUES (?1, ?1, 1, ?2, ?3, ?2)
       ON CONFLICT (id) DO UPDATE SET rev = rev + 1, ts = ?2, plan = ?3, deleted_at = ?2 RETURNING rev`
  ).bind(PROBE_ID, ts, planText).first();
  await writeRevision(db, PROBE_ID, rev, ts, planText);
  const ok = (await readBack(db, PROBE_ID, rev, planText)) === "ok";
  return json({ ok }, ok ? 200 : 500);
}

// 方案列表的縮圖：只畫 1F（floor 缺＝1）。結構元件從共用的 structure 列來，梁畫斜線。
function thumbSvg(plan, elements = DEFAULT_STRUCTURE) {
  const items = ((plan && plan.items) || []).filter((it) => floorOf(it) === 1);
  const els = (Array.isArray(elements) ? elements : []).filter((e) => floorOf(e) === 1);
  const W = 260;
  const H = Math.round((260 * PLAN_H) / PLAN_W);
  const sx = W / PLAN_W;
  const sy = H / PLAN_H;
  const n = (v) => (Number(v) || 0).toFixed(1);
  const g = [
    `<svg xmlns="http://www.w3.org/2000/svg" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}">`,
    `<defs><pattern id="beam" width="4" height="4" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><rect width="4" height="4" fill="#e9ecec"/><rect width="1.2" height="4" fill="#8a9491"/></pattern></defs>`,
    `<rect width="${W}" height="${H}" fill="#ffffff"/>`,
  ];
  for (const e of els) {
    // 房間隔層畫成深色實心（跟前端牆同色），走道空心虛框，其他殼是淡灰；梁是斜線
    const fill = e.kind === "beam" ? "url(#beam)" : e.kind === "partition" ? "#2f3a3a" : e.kind === "walkway" ? "none" : "#e9ecec";
    const stroke = e.kind === "partition" ? "#2f3a3a" : e.kind === "walkway" ? "#9bb0a8" : "#c6d0ce";
    g.push(`<rect data-kind="${xmlAttr(e.kind)}" x="${n(e.x * sx)}" y="${n(e.y * sy)}" width="${n(e.w * sx)}" height="${n(e.d * sy)}" fill="${fill}" stroke="${stroke}" stroke-width="0.6"/>`);
  }
  for (const it of items) {
    if (it.hidden || isParked(it)) continue;   // 暫放（完全在框外）的不是擺法的一部分
    const x = n((it.x || 0) * sx), y = n((it.y || 0) * sy);
    const w = n((it.w || 0) * sx), h = n((it.d || 0) * sy);
    if (it.door || it.win) {
      g.push(`<rect x="${x}" y="${y}" width="${w}" height="${h}" fill="none" stroke="#7a5fb0" stroke-width="0.8"/>`);
    } else if (it.wall) {
      g.push(`<rect x="${x}" y="${y}" width="${w}" height="${h}" fill="#2b3236"/>`);
    } else {
      const c = it.c || "shelf";
      g.push(`<rect x="${x}" y="${y}" width="${w}" height="${h}" fill="${CAT_FILL[c] || "#dee4e4"}" stroke="${CAT_STROKE[c] || "#6b7a7a"}" stroke-width="0.6"/>`);
    }
  }
  g.push(`<rect x="0.5" y="0.5" width="${n(W - 1)}" height="${n(H - 1)}" fill="none" stroke="#2b3236" stroke-width="1"/>`);
  g.push("</svg>");
  return g.join("");
}

async function getPlan(db, id) {
  return db.prepare(
    "SELECT id, name, rev, ts, plan FROM plans WHERE id = ? AND deleted_at IS NULL"
  ).bind(id).first();
}

// saved：存檔成功時填 {planId, rev, planText}，給 recordSave 讀回用。
async function handleApi(request, env, url, saved) {
  const db = env.DB;
  const path = url.pathname;
  const method = request.method;

  // GET /api/plans —— 列表（不含建築結構那一列）
  if (path === "/api/plans" && method === "GET") {
    const { results } = await db.prepare(
      "SELECT id, name, rev, ts AS updatedAt FROM plans WHERE deleted_at IS NULL AND id <> ? ORDER BY ts DESC"
    ).bind(STRUCTURE_ID).all();
    return json((results || []).filter((r) => r.id !== STRUCTURE_ID));
  }

  if (path === "/api/structure" || path === "/api/structure/history" || path === "/api/structure/restore") {
    return handleStructure(request, db, path, method, saved);
  }

  if (path === "/api/probe" && method === "POST") return handleProbe(db);

  // POST /api/plans —— 新增
  if (path === "/api/plans" && method === "POST") {
    const body = await readBody(request);
    const name = String(body.name || "新方案").trim().slice(0, 80);
    const plan = body.plan || { items: [], measures: [] };
    const planText = JSON.stringify(plan);
    const id = hexId();
    const ts = now();
    await db.prepare(
      "INSERT INTO plans (id, name, rev, ts, plan) VALUES (?, ?, 1, ?, ?)"
    ).bind(id, name, ts, planText).run();
    await writeRevision(db, id, 1, ts, planText);
    return json({ id, rev: 1 });
  }

  if (path === "/api/notify-hub/events" && method === "GET" && env.NOTIFY_HUB_TOKEN) {
    return digestEvents(request, env, url);
  }

  const m = path.match(/^\/api\/plans\/([a-f0-9]+)(\/history|\/thumb\.svg|\/restore|\/fork)?$/);
  if (!m) return json({ error: "not found" }, 404);

  const id = m[1];
  const sub = m[2] || "";
  if (!validId(id)) return json({ error: "bad id" }, 404);

  // GET /api/plans/{id}[/history|/thumb.svg]
  if (method === "GET") {
    const row = await getPlan(db, id);
    if (!row) return json({ error: "not found" }, 404);

    if (sub === "/thumb.svg") {
      let plan = {};
      try { plan = JSON.parse(row.plan); } catch { /* 壞掉就給空縮圖 */ }
      const { elements } = structureOf(await getPlan(db, STRUCTURE_ID));
      return new Response(thumbSvg(plan, elements), {
        headers: { "Content-Type": "image/svg+xml; charset=utf-8", "Cache-Control": "no-store" },
      });
    }
    if (sub === "/history") {
      const { results } = await db.prepare(
        "SELECT rev, ts FROM revisions WHERE plan_id = ? ORDER BY rev DESC"
      ).bind(id).all();
      return json(results || []);
    }
    return json({
      id: row.id,
      name: row.name,
      plan: JSON.parse(row.plan),
      rev: row.rev,
      updatedAt: row.ts,
    });
  }

  // PUT /api/plans/{id} —— 存檔（樂觀鎖）
  if (method === "PUT" && sub === "") {
    const body = await readBody(request);
    const base = body.baseRev ?? -1;
    const plan = body.plan || { items: [], measures: [] };
    const planText = JSON.stringify(plan);
    const ts = now();

    // 這一句就是 compare-and-swap：rev 對不上就 0 rows affected
    const res = await db.prepare(
      `UPDATE plans SET rev = rev + 1, ts = ?, plan = ?
         WHERE id = ? AND rev = ? AND deleted_at IS NULL`
    ).bind(ts, planText, id, base).run();

    if (!res.meta.changes) {
      const row = await getPlan(db, id);
      if (!row) return json({ error: "not found" }, 404);
      // 樂觀鎖衝突：回傳目前伺服器版本，前端載入最新
      return json({ ok: false, rev: row.rev, plan: JSON.parse(row.plan) }, 409);
    }
    const newRev = base + 1;
    await writeRevision(db, id, newRev, ts, planText);
    Object.assign(saved, { planId: id, rev: newRev, planText });
    return json({ ok: true, rev: newRev });
  }

  // PATCH /api/plans/{id} —— 改名
  if (method === "PATCH" && sub === "") {
    const body = await readBody(request);
    const row = await getPlan(db, id);
    if (!row) return json({ error: "not found" }, 404);
    const name = String(body.name || row.name || "未命名").trim().slice(0, 80);
    await db.prepare("UPDATE plans SET name = ?, ts = ? WHERE id = ?")
      .bind(name, now(), id).run();
    return json({ ok: true });
  }

  // DELETE /api/plans/{id} —— 軟刪除
  if (method === "DELETE" && sub === "") {
    const res = await db.prepare(
      "UPDATE plans SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL"
    ).bind(now(), id).run();
    if (!res.meta.changes) return json({ error: "not found" }, 404);
    return json({ ok: true });
  }

  // POST /api/plans/{id}/restore —— 還原成某個版本
  if (method === "POST" && sub === "/restore") {
    const body = await readBody(request);
    const want = body.rev;
    const row = await getPlan(db, id);
    if (!row) return json({ error: "not found" }, 404);
    const bak = await db.prepare(
      "SELECT plan FROM revisions WHERE plan_id = ? AND rev = ?"
    ).bind(id, want).first();
    if (!bak) return json({ error: "no such version" }, 404);

    const ts = now();
    const res = await db.prepare(
      `UPDATE plans SET rev = rev + 1, ts = ?, plan = ?
         WHERE id = ? AND rev = ? AND deleted_at IS NULL`
    ).bind(ts, bak.plan, id, row.rev).run();
    if (!res.meta.changes) {
      const fresh = await getPlan(db, id);
      return json({ ok: false, rev: fresh ? fresh.rev : row.rev }, 409);
    }
    const newRev = row.rev + 1;
    await writeRevision(db, id, newRev, ts, bak.plan);
    return json({ ok: true, rev: newRev });
  }

  // POST /api/plans/{id}/fork {rev, name?} —— 把某一版複製成新方案（2026-09-18）。
  // 原方案與它的版本紀錄完全不動；新方案從 rev 1 起算、內容是那一版的原文。
  if (method === "POST" && sub === "/fork") {
    const body = await readBody(request);
    const want = body.rev;
    const row = await getPlan(db, id);
    if (!row) return json({ error: "not found" }, 404);
    const bak = await db.prepare(
      "SELECT plan FROM revisions WHERE plan_id = ? AND rev = ?"
    ).bind(id, want).first();
    if (!bak) return json({ error: "no such version" }, 404);

    const name = String(body.name || `${row.name} · 版本 ${want}`).trim().slice(0, 80);
    const newId = hexId();
    const ts = now();
    await db.prepare(
      "INSERT INTO plans (id, name, rev, ts, plan) VALUES (?, ?, 1, ?, ?)"
    ).bind(newId, name, ts, bak.plan).run();
    await writeRevision(db, newId, 1, ts, bak.plan);
    return json({ id: newId, rev: 1 });
  }

  return json({ error: "not found" }, 404);
}

/* ── 建築結構 ──────────────────────────────────────────────────────────
 *
 * 一棟房子只有一份：梁、樓梯、廁所、玄關。存在 plans 表 id='structure' 那列，
 * plan 欄放 {elements:[...]}，所以 rev／409／revisions／restore 全部沿用方案那套。
 * 沒有那一列（還沒人改過結構）時 GET 回 rules.js 的 DEFAULT_STRUCTURE、rev 0；
 * 第一次 PUT 帶 baseRev 0 就 INSERT。
 */
function structureOf(row) {
  if (!row) return { rev: 0, elements: DEFAULT_STRUCTURE, updatedAt: null };
  let elements = [];
  try { elements = JSON.parse(row.plan).elements || []; } catch { /* 壞掉當空 */ }
  return { rev: row.rev, elements, updatedAt: row.ts };
}

function normalizeElements(body) {
  const src = body && body.structure && Array.isArray(body.structure.elements) ? body.structure.elements : null;
  if (!src) return null;
  // 每個元素都得是物件；[null]、["x"] 這種 body 是壞的，回 400 而不是在 e.id 上炸成 500。
  if (!src.every((e) => e && typeof e === "object" && !Array.isArray(e))) return null;
  // kind 不在允許集合 → 整個 body 當壞的，同樣回 400（見 ELEMENT_KINDS 的註解）。
  if (!src.every((e) => ELEMENT_KINDS.includes(e.kind))) return null;
  return src.map((e) => ({
    id: String(e.id || ""),
    kind: String(e.kind || ""),
    floor: Number(e.floor) || 1,
    name: String(e.name || ""),
    x: Number(e.x) || 0, y: Number(e.y) || 0, w: Number(e.w) || 0, d: Number(e.d) || 0,
  }));
}

async function handleStructure(request, db, path, method, saved) {
  const id = STRUCTURE_ID;
  const sub = path.slice("/api/structure".length);

  if (method === "GET" && sub === "") {
    return json(structureOf(await getPlan(db, id)));
  }

  if (method === "GET" && sub === "/history") {
    const { results } = await db.prepare(
      "SELECT rev, ts FROM revisions WHERE plan_id = ? ORDER BY rev DESC"
    ).bind(id).all();
    return json(results || []);
  }

  if (method === "PUT" && sub === "") {
    const body = await readBody(request);
    const base = Number(body.baseRev ?? -1);
    const elements = normalizeElements(body);
    if (!elements) return json({ error: "structure.elements must be an array" }, 400);
    const planText = JSON.stringify({ elements });
    const ts = now();

    if (base === 0) {
      // 還沒有那一列：建它。INSERT OR IGNORE 讓兩個「第一次」只有一個成功，
      // 輸的那個 changes 為 0，走下面的 409。
      const ins = await db.prepare(
        "INSERT OR IGNORE INTO plans (id, name, rev, ts, plan) VALUES (?, '建築結構', 1, ?, ?)"
      ).bind(id, ts, planText).run();
      if (ins.meta.changes) {
        await writeRevision(db, id, 1, ts, planText);
        Object.assign(saved, { planId: id, rev: 1, planText });
        return json({ ok: true, rev: 1 });
      }
    } else {
      const res = await db.prepare(
        `UPDATE plans SET rev = rev + 1, ts = ?, plan = ?
           WHERE id = ? AND rev = ? AND deleted_at IS NULL`
      ).bind(ts, planText, id, base).run();
      if (res.meta.changes) {
        await writeRevision(db, id, base + 1, ts, planText);
        Object.assign(saved, { planId: id, rev: base + 1, planText });
        return json({ ok: true, rev: base + 1 });
      }
    }
    const cur = structureOf(await getPlan(db, id));
    return json({ ok: false, rev: cur.rev, structure: { elements: cur.elements } }, 409);
  }

  if (method === "POST" && sub === "/restore") {
    const body = await readBody(request);
    const row = await getPlan(db, id);
    if (!row) return json({ error: "not found" }, 404);
    const bak = await db.prepare(
      "SELECT plan FROM revisions WHERE plan_id = ? AND rev = ?"
    ).bind(id, body.rev).first();
    if (!bak) return json({ error: "no such version" }, 404);
    const ts = now();
    const res = await db.prepare(
      `UPDATE plans SET rev = rev + 1, ts = ?, plan = ?
         WHERE id = ? AND rev = ? AND deleted_at IS NULL`
    ).bind(ts, bak.plan, id, row.rev).run();
    if (!res.meta.changes) {
      const fresh = await getPlan(db, id);
      return json({ ok: false, rev: fresh ? fresh.rev : row.rev }, 409);
    }
    await writeRevision(db, id, row.rev + 1, ts, bak.plan);
    return json({ ok: true, rev: row.rev + 1 });
  }

  return json({ error: "not found" }, 404);
}

/* ── 每日摘要 ──────────────────────────────────────────────────────────
 *
 * 移植自 notify_digest.py（原本是 launchd 每晚 21:00 跑）。行為保持一致：
 * **只有當天真的有方案被更新才寄信**，沒有就完全不出聲。
 *
 * 時區是這裡唯一麻煩的地方。Cron 一律用 UTC，而 21:00 America/Chicago
 * 夏令是 02:00 UTC、冬令是 03:00 UTC。所以排兩個時間都醒，醒來先算當地
 * 幾點，不是 21 點就直接離開 —— 這樣不用管什麼時候換日光節約時間。
 * meta.digest_last_sent 再保證一天只寄一封。
 */

const TZ = "America/Chicago";
// 正式是 21 點。本機測試時用 DIGEST_HOUR 覆寫成當下的小時，才走得到寄信那條路。
const DEFAULT_DIGEST_HOUR = 21;

/** 回傳當地時間的 {y, m, d, hour} 與 YYYY-MM-DD 字串。 */
function localParts(date, timeZone = TZ) {
  const f = new Intl.DateTimeFormat("en-CA", {
    timeZone, year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", hour12: false,
  });
  const p = Object.fromEntries(f.formatToParts(date).map((x) => [x.type, x.value]));
  return { ymd: `${p.year}-${p.month}-${p.day}`, hour: Number(p.hour) };
}

/** 當地某一天的起點，換算成 epoch 秒。用來篩「今天更新過的」。 */
function localDayStartEpoch(date, timeZone = TZ) {
  // 先問這個時區現在偏移多少，再用它把當地零點推回 UTC
  const asUTC = new Date(date.toLocaleString("en-US", { timeZone: "UTC" }));
  const asLocal = new Date(date.toLocaleString("en-US", { timeZone }));
  const offsetMs = asUTC.getTime() - asLocal.getTime();
  const { ymd } = localParts(date, timeZone);
  return Math.floor((Date.parse(`${ymd}T00:00:00Z`) + offsetMs) / 1000);
}

async function runDigest(env, opts = {}) {
  const nowDate = new Date();
  const { ymd, hour } = localParts(nowDate);
  const wantHour = Number(env.DIGEST_HOUR ?? DEFAULT_DIGEST_HOUR);

  if (hour !== wantHour) {
    return `當地 ${hour} 點，不是 ${wantHour} 點，跳過`;
  }

  const sent = await env.DB.prepare("SELECT v FROM meta WHERE k = 'digest_last_sent'").first();
  if (sent && sent.v === ymd) return `${ymd} 已經寄過了`;

  const since = localDayStartEpoch(nowDate);
  const { results } = await env.DB.prepare(
    "SELECT name, ts FROM plans WHERE deleted_at IS NULL AND ts >= ? ORDER BY ts DESC"
  ).bind(since).all();

  // 沒改動就不寄 —— 這是這個功能的重點
  if (!results || !results.length) {
    await env.DB.prepare(
      "INSERT OR REPLACE INTO meta (k, v) VALUES ('digest_last_sent', ?)"
    ).bind(ymd).run();
    return "今天沒有方案被更新，不寄信";
  }

  const lines = ["今天有這些飲料店平面方案被更新：", ""];
  for (const r of results) {
    const t = new Intl.DateTimeFormat("en-GB", {
      timeZone: TZ, hour: "2-digit", minute: "2-digit", hour12: false,
    }).format(new Date(r.ts * 1000));
    lines.push(`· ${r.name}（${t}）`);
  }
  lines.push("", "打開查看：https://drinkshop.andremusic.dev");

  const body = lines.join("\n");
  await sendMail(env, `飲料店平面 · 今日更新 ${results.length} 份方案`, body);
  await env.DB.prepare(
    "INSERT OR REPLACE INTO meta (k, v) VALUES ('digest_last_sent', ?)"
  ).bind(ymd).run();

  // 信已經寄出也記下了，這裡才留一筆給 notify-hub；失敗只記 log，不影響寄信。
  if (env.NOTIFY_HUB_TOKEN) {
    try {
      await recordDigestEvent(env, ymd, nowDate, body);
    } catch (err) {
      console.error("digest event not recorded:", err?.name);
    }
  }
  return `已寄出：${results.length} 份方案`;
}

/* ── 摘要給 notify-hub 拉取（issue #3）─────────────────────────────────
 *
 * notify-hub 在 Mac mini 上，Worker 連不到它，所以由它來拉。每天的摘要存成 meta 的
 * 一列 `digest_event:YYYY-MM-DD`，格式照 notify-hub README「Remote repos (ingest)」。
 * 沒設 secret NOTIFY_HUB_TOKEN 就整個關閉：不記錄，端點是 404。
 */
const EVENT_PREFIX = "digest_event:";
const EVENT_PAGE = 50;
const EVENT_BODY_MAX = 10_000;   // notify-hub 的 BODY_MAX，以 code point 計

/** notify-hub 不收換行以外的控制字元、落單的 surrogate 與過長的內文，一列不合格整批都會被退。 */
function eventBody(text) {
  const chars = [...text.replace(/(?!\n)[\p{Cc}\p{Cs}]/gu, " ")];
  if (chars.length <= EVENT_BODY_MAX) return chars.join("");
  const tail = "\n…（過長，已截斷）";
  return chars.slice(0, EVENT_BODY_MAX - [...tail].length).join("") + tail;
}

async function recordDigestEvent(env, ymd, date, body) {
  const row = {
    repo: "drink-shop-planner",
    id: `drink-shop-planner:digest:${ymd}`,
    kind: "drinkshop.digest",
    title_generic: "Drink shop daily digest",
    body: eventBody(body),
    urgency: "normal",
    when: date.toISOString(),
    legacy_channel: "gmail",   // 舊管道（上面的 sendMail）實際寄到的地方
  };
  await env.DB.prepare("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)")
    .bind(EVENT_PREFIX + ymd, JSON.stringify(row)).run();
}

const sha256 = async (s) =>
  new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s))).join();

/** GET /api/notify-hub/events?since=<上次的 cursor> —— cursor 是日期，"0" 從頭開始。 */
async function digestEvents(request, env, url) {
  // 比雜湊而不是比原文，比對時間就不會洩漏 token 的內容
  const given = await sha256(request.headers.get("Authorization") || "");
  if (given !== await sha256(`Bearer ${env.NOTIFY_HUB_TOKEN}`)) return json({ error: "unauthorized" }, 401);

  const since = url.searchParams.get("since") || "0";
  if (!/^(0|\d{4}-\d{2}-\d{2})$/.test(since)) return json({ error: "bad cursor" }, 400);
  const { results } = await env.DB.prepare(
    "SELECT k, v FROM meta WHERE k > ? AND k LIKE 'digest_event:%' ORDER BY k LIMIT ?"
  ).bind(EVENT_PREFIX + since, EVENT_PAGE + 1).all();
  const page = results.slice(0, EVENT_PAGE);
  return json({
    events: page.map((r) => JSON.parse(r.v)),
    cursor: page.length ? page.at(-1).k.slice(EVENT_PREFIX.length) : since,
    more: results.length > EVENT_PAGE,
  });
}

/** 用 Cloudflare Email Routing 寄信。
 *
 * 手刻 MIME 有兩個地雷：
 *  - 主旨含中文，必須用 RFC 2047 的 =?UTF-8?B?…?= 編碼，否則會變亂碼
 *  - **一定要有 Message-ID**，少了 Cloudflare 直接擋 `invalid message-id`
 */
async function sendMail(env, subject, body) {
  const { EmailMessage } = await import("cloudflare:email");
  const from = "drinkshop@andremusic.dev";
  const b64 = (s) => btoa(String.fromCharCode(...new TextEncoder().encode(s)));
  const rand = crypto.randomUUID();
  const raw =
    `From: ${from}\r\n` +
    `To: ${env.DIGEST_TO}\r\n` +
    `Message-ID: <${rand}@andremusic.dev>\r\n` +
    `Date: ${new Date().toUTCString()}\r\n` +
    `Subject: =?UTF-8?B?${b64(subject)}?=\r\n` +
    `MIME-Version: 1.0\r\n` +
    `Content-Type: text/plain; charset=UTF-8\r\n` +
    `Content-Transfer-Encoding: base64\r\n\r\n` +
    b64(body).replace(/(.{76})/g, "$1\r\n");
  await env.DIGEST.send(new EmailMessage(from, env.DIGEST_TO, raw));
}

export default {
  async scheduled(event, env, ctx) {
    const msg = await runDigest(env);
    console.log("digest:", msg);
  },

  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (url.pathname.startsWith("/api/")) {
      const saved = {};
      let res;
      try {
        res = await handleApi(request, env, url, saved);
      } catch (err) {
        res = json({ error: "server error", detail: String(err) }, 500);
      }
      // 回應先走，記錄在背景
      if (request.method === "PUT" && SAVE_PATH.test(url.pathname)) {
        ctx.waitUntil?.(recordSave(env.DB, res.status, saved));
      }
      return res;
    }
    // 其餘交給靜態資產（app.html）。
    //
    // 注意：預設情況下 assets 會在 Worker 之前就直接回應，所以這行對 `/`
    // 其實不會執行 —— 靜態檔根本進不到這個 handler。曾經在這裡加過「補上
    // charset header」的程式碼，實測完全沒生效（回應仍是 text/html）。
    //
    // 中文亂碼的真正修法是 app.html 檔首的 <meta charset="utf-8">。
    // 那個缺陷本來就存在，只是 server.py 明寫了 charset header 才沒暴露。
    return env.ASSETS.fetch(request);
  },
};
