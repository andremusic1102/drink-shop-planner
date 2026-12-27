-- drink-shop-planner 的 D1 schema。
--
-- 對應原本 server.py 的檔案結構：
--   state/plans/{id}.json      → plans
--   state/backups/{id}/{rev}.json → revisions
--   state/trash/{id}-{ts}.json → plans.deleted_at（軟刪除，不是真的搬走）

CREATE TABLE IF NOT EXISTS plans (
  id         TEXT PRIMARY KEY,
  name       TEXT NOT NULL DEFAULT '未命名',
  rev        INTEGER NOT NULL DEFAULT 1,
  ts         INTEGER NOT NULL,          -- 秒級 epoch，與 server.py 一致
  plan       TEXT NOT NULL,             -- JSON 字串 {items:[], measures:[]}
  deleted_at INTEGER                    -- NULL = 還在；有值 = 在垃圾桶
);

-- 列表只看沒刪的，依更新時間排序
CREATE INDEX IF NOT EXISTS plans_live ON plans (deleted_at, ts DESC);

CREATE TABLE IF NOT EXISTS revisions (
  plan_id TEXT NOT NULL,
  rev     INTEGER NOT NULL,
  ts      INTEGER NOT NULL,
  plan    TEXT NOT NULL,
  PRIMARY KEY (plan_id, rev)
);

-- 修剪舊版本時要按 plan_id 找最舊的幾筆
CREATE INDEX IF NOT EXISTS revisions_by_plan ON revisions (plan_id, rev DESC);

-- 雜項狀態。digest_last_sent（值是 America/Chicago 的 YYYY-MM-DD），
-- 對應原本 server.py 那邊的 state/last_digest.json。
-- Cron 一天會醒兩次（夏令/冬令各一），靠這個確保一天只寄一封。
-- 設了 NOTIFY_HUB_TOKEN 時另有 digest_event:YYYY-MM-DD，值是給 notify-hub 的事件 JSON。
CREATE TABLE IF NOT EXISTS meta (
  k TEXT PRIMARY KEY,
  v TEXT NOT NULL
);

-- 存檔紀錄（只新增）：每次存檔一列 save，成功的再加一列 check（讀回結果）。同一次嘗試同一個 id。
-- 只有 id、時間、結果、版本；沒有方案內容、名稱或 IP。scripts/import-events 匯出到本機給 scripts/metrics 讀。
CREATE TABLE IF NOT EXISTS events (
  id     TEXT NOT NULL,
  ts     INTEGER NOT NULL,
  event  TEXT NOT NULL,     -- save / check
  result TEXT NOT NULL,     -- save: saved/conflict/not_found/bad_request/error；check: ok/unreadable/silent_overwrite
  rev    INTEGER,
  PRIMARY KEY (id, event)
);
