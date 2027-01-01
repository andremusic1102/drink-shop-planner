# Cloudflare Workers 版後端

從 `../server.py` 移植。**API 契約完全一致，`app.html` 一行都不用改。**

搬上雲的目的只有一個：Mac mini 關機或當機時，師傅和家人還是打得開平面圖。

## 樂觀鎖怎麼換掉 `threading.Lock`

`server.py` 用一把全域鎖把「讀 rev → 比對 baseRev → 寫入」框成臨界區。Workers 沒有跨請求的鎖，也不該有——同一個 Worker 可能同時在多個節點執行。

改用 D1 的條件式 UPDATE：

```sql
UPDATE plans SET rev = rev + 1, ts = ?, plan = ?
  WHERE id = ? AND rev = ? AND deleted_at IS NULL
```

SQLite 保證單一 statement 原子性，`WHERE` 子句本身就是 compare-and-swap。`meta.changes === 0` 就是衝突，回 409 帶目前版本讓前端重載。

**這比原本的鎖更正確**：`threading.Lock` 只在單一行程內有效，原版如果哪天用多個 worker 跑就會失效；條件式 UPDATE 沒有這個問題。

實測 10 個並發 PUT 帶相同 `baseRev`：**1 個 200、9 個 409、rev 精準 +1**，沒有遺失更新。

## 與 Python 版的差異

| | server.py | Worker |
|---|---|---|
| 平面圖 | `state/plans/{id}.json` | D1 `plans` 表 |
| 版本歷史 | `state/backups/{id}/{rev}.json`，留 50 份 | D1 `revisions` 表，同樣留 50 份 |
| 刪除 | 搬去 `state/trash/` | `deleted_at` 軟刪除 |
| 併發控制 | `threading.Lock` | 條件式 UPDATE |
| 原子寫入 | `tempfile` + `os.replace` | D1 交易 |

縮圖 SVG 是逐位元組移植的——同一份資料，兩邊輸出 `cmp` 完全相同。

## 本機開發

```bash
npx wrangler d1 execute drink-shop-planner --local --file=schema.sql
python3 export-seed.py > seed.sql
npx wrangler d1 execute drink-shop-planner --local --file=seed.sql
npx wrangler dev --local --port 8799
```

不需要登入 Cloudflare，`--local` 用內建的 miniflare 與本機 SQLite。

## 部署

只部署 `origin/main` 上測試全綠的 commit。在 repo 根目錄跑，流程與限制見
[ADR-0001](../docs/adr/0001-release-separation.md)：

```bash
python3 scripts/release.py upload <commit>                 # 測試、build、上傳，不給流量
python3 scripts/release.py deploy <version-id> --approved  # 切流量，每次要 Andre 點頭
python3 scripts/release.py status                          # 只讀
python3 scripts/release.py rollback --approved             # 退回上一版，每次要 Andre 點頭
```

`npm run deploy` 已停用，也不要直接跑 `wrangler deploy`：它會把未合併的工作目錄送上線。
cron、網域與 D1 schema 不跟著版本走，要改時照 ADR-0001 另外處理。

### 從零建立（只有重建環境時才用）

需要有 Workers / D1 權限的憑證（`purchase-tracker/config.json` 裡那把 token 只有 Tunnel / DNS / Access 權限，不夠）。

```bash
npx wrangler login                                  # 或設 CLOUDFLARE_API_TOKEN

npx wrangler d1 create drink-shop-planner           # 把回傳的 database_id 填進 wrangler.toml
npx wrangler d1 execute drink-shop-planner --remote --file=schema.sql
npx wrangler d1 execute drink-shop-planner --remote --file=seed.sql
npm run build && npx wrangler deploy                # 只有第一次；之後一律用 release.py
```

`drinkshop-new.andremusic.dev` 與正式的 `drinkshop.andremusic.dev` 指向同一個 Worker、同一個 D1，部署時兩邊一起換。

## 切過去之後

**2026-08-11 已完成切換。** `com.andre.drinkshop` 與 `com.andre.drinkshop-digest` 兩個 launchd 服務已移除，digest 改用 Cron Trigger（見下）。

`state/` 底下的檔案留著當搬遷前的最後快照。

## 量測紀錄

Worker 每次存檔（方案與建築結構的 PUT）在 D1 `events` 表記一列結果，成功的再讀回驗一次。
`events` 表不存在時只留一行 log，存檔照常。要開始記，正式 D1 得先套用 `schema.sql`（只新增表），Worker 再上線。

看數字（第一行會連正式 D1，只讀）：

```bash
npx wrangler d1 execute drink-shop-planner --remote --json \
  --command "SELECT id, ts, event, result, rev FROM events ORDER BY rowid" | ../scripts/import-events
../scripts/probe      # 手動探測一次：打得開＋能存檔（寫進看不到的保留列，不碰任何方案）
../scripts/metrics
```

`scripts/probe` 沒有排程。同一天只要有一次探測失敗，那天就不算可用。

## 每日摘要（Cron Trigger）

移植自 `../notify_digest.py`。**只有當天真的有方案被更新才有摘要**，沒有就完全不出聲。

Worker 自己不寄信。摘要由 Mac mini 上的 notify-hub 拉走後寄到 Gmail，主旨開頭是 `[Duet]`（issue #3）。

### 時區

Cron 只吃 UTC，而 21:00 America/Chicago 夏令是 02:00 UTC、冬令是 03:00 UTC。所以**兩個時間都排**，程式裡再判斷當地是不是 21 點，不是就直接離開。這樣日光節約時間換來換去都不用改設定。`meta.digest_last_sent` 保證一天只有一份。

**Cron Triggers 要求帳號先註冊 workers.dev 子網域**，否則 API 回 `code=10063`。已註冊 `andremusic.workers.dev`，但 `workers_dev = false` 仍然有效——實測那個網址回 HTTP 000，服務只走自己的網域。

### 交給 notify-hub

摘要存成 `meta` 的 `digest_event:YYYY-MM-DD`，由 notify-hub 的 `scripts/pull_drinkshop_events.py` 來拉：

```
GET /api/notify-hub/events?since=<cursor>      Authorization: Bearer <NOTIFY_HUB_TOKEN>
→ {"events": [...], "cursor": "2026-12-26", "more": false}
```

需要 Worker secret `NOTIFY_HUB_TOKEN`，值跟 Mac mini 上 notify-hub 的 `drinkshop-token` 相同。
沒設的話端點回 404、摘要送不出去；事件照存，補設之後仍拉得到。

`tests/fixtures/notify-hub-page.json` 與 notify-hub 的 `tests/fixtures/drinkshop-page.json`
是同一份，兩邊各自驗；改格式要兩邊一起改。要接真的 notify-hub 驗一次：
`NOTIFY_HUB_CHECKOUT=<checkout 路徑> npm test`。

### 本機測試

```bash
npx wrangler dev --local --port 8799 --test-scheduled \
  --var DIGEST_HOUR:$(TZ=America/Chicago date +%-H) --var NOTIFY_HUB_TOKEN:local-test
curl http://127.0.0.1:8799/__scheduled
curl -H "Authorization: Bearer local-test" http://127.0.0.1:8799/api/notify-hub/events
```

`DIGEST_HOUR` 覆寫掉 21 點的限制，才走得到產生摘要那條路徑。
