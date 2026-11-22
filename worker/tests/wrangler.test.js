// wrangler.toml 的 [triggers].crons：每日摘要要在 02:00 與 03:00 UTC 都觸發
// （21:00 America/Chicago 的夏令／冬令兩個時刻，程式裡再判斷當地是不是 21 點）。
// 2026-11-21 兩條合成一條 `0 2,3 * * *` 騰 cron 名額 —— 這裡守「觸發時刻不變」
// 與「只佔一條」；同一條內的等價寫法（例如 `0 2-3 * * *`）都會過。
// 零依賴：只解析我們用得到的那一小段 TOML 與 cron 語法。
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const worker = dirname(dirname(fileURLToPath(import.meta.url)));
// WRANGLER_TOML 只給變異測試用（指到暫存的壞副本），平常讀 repo 裡那份。
const tomlPath = process.env.WRANGLER_TOML || join(worker, "wrangler.toml");

function triggerCrons(text) {
  let section = "";
  for (const raw of text.split("\n")) {
    const line = raw.replace(/#.*$/, "").trim();
    if (!line) continue;
    const header = line.match(/^\[+([^\]]+)\]+$/);
    if (header) { section = header[1].trim(); continue; }
    if (section !== "triggers") continue;
    const m = line.match(/^crons\s*=\s*\[(.*)\]$/);
    if (m) return [...m[1].matchAll(/"([^"]*)"/g)].map((x) => x[1]);
  }
  return null;
}

function expandField(field, min, max) {
  const out = new Set();
  for (const part of field.split(",")) {
    const [range, stepStr] = part.split("/");
    const step = stepStr ? Number(stepStr) : 1;
    let lo, hi;
    if (range === "*") { lo = min; hi = max; }
    else if (range.includes("-")) { [lo, hi] = range.split("-").map(Number); }
    else { lo = hi = Number(range); }
    assert.ok(Number.isInteger(lo) && Number.isInteger(hi) && step > 0, `cron 欄位看不懂：${field}`);
    for (let v = lo; v <= hi; v += step) out.add(v);
  }
  return out;
}

// 每天的 (hour, minute) 觸發時刻；日／月／週必須都是 *，否則就不是「每天」。
function dailyFireTimes(crons) {
  const times = new Set();
  for (const expr of crons) {
    const f = expr.trim().split(/\s+/);
    assert.equal(f.length, 5, `cron 不是五欄：${expr}`);
    assert.deepEqual(f.slice(2), ["*", "*", "*"], `不是每天觸發：${expr}`);
    for (const h of expandField(f[1], 0, 23))
      for (const m of expandField(f[0], 0, 59)) times.add(`${h}:${m}`);
  }
  return times;
}

test("wrangler.toml 有 [triggers].crons", () => {
  const crons = triggerCrons(readFileSync(tomlPath, "utf8"));
  assert.ok(Array.isArray(crons) && crons.length > 0, "找不到 [triggers].crons");
});

test("每日摘要剛好在 02:00 與 03:00 UTC 觸發", () => {
  const crons = triggerCrons(readFileSync(tomlPath, "utf8"));
  assert.deepEqual([...dailyFireTimes(crons)].sort(), ["2:0", "3:0"]);
});

test("只佔一條 cron（騰名額給 freebie-tracker keepalive）", () => {
  const crons = triggerCrons(readFileSync(tomlPath, "utf8"));
  assert.equal(crons.length, 1, `crons 有 ${crons.length} 條：${JSON.stringify(crons)}`);
});
