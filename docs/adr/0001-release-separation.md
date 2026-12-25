# ADR-0001 用 Cloudflare versions 分開開發線與上線線

狀態：提案，機制就緒、尚未切換。依據 [GOAL §9](../../GOAL.md#9-開發線與上線線分離)。
Andre 選定用 Cloudflare versions。

## 背景

唯一現役的程式是 Worker `drink-shop-planner`（HTTP 與每日摘要的 cron）。現在的部署方式是在
checkout 裡跑 `npm run deploy`，上傳的是當下的工作目錄，未提交或未合併的修改也會上線。

## 決定

用 `python3 scripts/release.py`，把「上傳版本」與「給流量」分成兩步。

- `upload <commit>`：腳本先自己 `git fetch origin`（失敗就拒絕），只收 `origin/main` 上的 commit。
  用 `git archive` 匯出到暫存目錄跑該 commit 的 `.claude-verify.json` 測試；測試過後另外匯出一份乾淨的
  跑 `worker/package.json` 的 build，全過才
  `wrangler versions upload --tag <SHA 前 12 碼> --message <full-sha>`。version id 取自 wrangler 的
  [結構化輸出](https://developers.cloudflare.com/workers/wrangler/commands/workers/#versions-upload)。不給流量。
- `deploy <version-id> --approved`：只收本腳本上傳過的版本。先讀回目前線上版本並記下，再
  `wrangler versions deploy <id>@100% -y --name drink-shop-planner`，最後再讀回確認。
  **這是切換步驟，每次要 Andre 點頭。**
- `rollback --approved`：部署上一次成功切換前的線上版本。第一次 deploy 之後就能退，因為前版來自
  伺服器讀回。連跑兩次會換回來。**每次要 Andre 點頭。**
- `status`：只讀，印紀錄最後一筆與 `wrangler deployments status`。

紀錄在 `~/.claude/drink-shop-planner/releases.jsonl`（commit、version id、UTC 時間），同目錄的
`release.lock` 讓寫入指令互斥。`DRINKSHOP_RELEASE_ROOT`、`DRINKSHOP_WRANGLER`、`DRINKSHOP_CF_ACCOUNT_ID`
可覆寫根目錄、執行檔與帳號。帳號一律由腳本明確指定個人帳號，不沿用 shell 的設定。
wrangler 是本機全域安裝的 4.115.0，`versions upload`、`versions deploy`、`triggers deploy`
都在它的 `--help` 裡，本次沒有升級。

## 不變式

- **回退目標只來自成功紀錄**：切換前先記嘗試，讀回確認新版已上線才記 `confirmed`。`rollback` 取最後一筆
  `confirmed` 的前版，失敗的部署不會蓋掉它。
- **不猜線上狀態**：線上版本與最後一筆 `confirmed` 不一致時 `rollback` 拒絕。切換成功但指令失敗或紀錄沒寫進去時，
  帶 `--approved` 重跑同一個指令會補記，不重新部署。線上版本不是本腳本切的就不記。
- **沒有 `--approved` 不切流量**：只是防誤觸，任何人都能打這個旗標；真正的關卡是 Andre 每次點頭。
- **測試不能被環境弱化**：測試與 build 只繼承白名單變數（`PATH`、`HOME`、`TMPDIR`、語系、使用者名稱），
  `PYTEST_ADDOPTS`、`NODE_OPTIONS`、`npm_config_*` 等都不帶進去。`HOME` 保留，所以家目錄裡的設定檔
  （例如 `~/.npmrc`）與 `--user` 安裝的 pytest 仍然有效。
- **上傳的內容沒被測試碰過**：測試與 build／upload 各用一份匯出。

本 repo 沒有本機快照、symlink 切換或 green 標記，imessage-triage ADR 裡路徑比對與 `current`／`previous`
順序的不變式在這裡不適用。

## versions 之下不會跟著走的東西

**Cron 與網域。** `versions upload`／`versions deploy` 不套用 triggers（cron、routes、custom domains），
要另外跑 [`wrangler triggers deploy`](https://developers.cloudflare.com/workers/wrangler/commands/workers/#triggers-deploy)
（官方標為 experimental），見
[Deployment management](https://developers.cloudflare.com/workers/versions-and-deployments/deployment-management/)。
所以只改 `wrangler.toml` 的 `[triggers]` 或 `[[routes]]` 時，deploy 版本之後排程不會變；反過來
rollback 也不會還原 cron。`release.py` 不跑 `triggers deploy`。需要時在 `versions deploy` 確認之後，
另外取得 Andre 同意，在該 commit 的乾淨 checkout 跑 `wrangler triggers deploy --dry-run` 看過再執行。
用 `wrangler deploy` 時 cron 會以設定檔為準整組覆蓋，見
[Cron Triggers](https://developers.cloudflare.com/workers/configuration/cron-triggers/)。

**D1。** 版本包含 binding，不包含資料與 schema。本 repo 沒有 migrations 目錄、沒有 predeploy，
`worker/schema.sql` 是手動套用的。要改 schema 時：`upload` 之後、`deploy` 之前，另外取得 Andre 同意後套用，
而且必須讓新舊兩版都能讀寫
（[Storage changes](https://developers.cloudflare.com/workers/versions-and-deployments/deployment-management/#storage-changes)）。
rollback 不會撤銷資料庫變更，綁定的資源被刪改後也可能無法回退
（[Rollbacks](https://developers.cloudflare.com/workers/versions-and-deployments/rollbacks/)）。

**Secrets。** 這個 Worker 目前沒有用 secret。`[vars]` 與 `send_email` binding 跟著版本走。

## 測試入口的限制

`drinkshop-new.andremusic.dev` 與正式網址是同一個 Worker、同一個 D1，`versions deploy` 100% 會兩邊一起換。
GOAL §9 說「新版先上這裡」，versions 流程本身做不到。可行的做法是把新版以 0% 放進 deployment，再用
[version override](https://developers.cloudflare.com/workers/versions-and-deployments/version-overrides/)
標頭測（仍是一次部署、仍寫正式 D1），或另建一個用獨立 D1 的測試 Worker。這點由 Andre 決定，本 ADR 不做。

[Version URL](https://developers.cloudflare.com/workers/versions-and-deployments/version-urls/) 會用同一份
D1 且公開。`workers_dev = false` 且沒有既有設定時預設停用；第一次 upload 前要在伺服器端確認是停用的。

## 切換清單（另案，每一步都要先取得 Andre 同意）

1. PR 合併後 `git fetch`，確認要上線的 SHA 在 `origin/main`。
2. 讀回現況：`wrangler deployments status`（記下目前版本）、Version URL 設定、cron 設定。
3. `release.py upload <sha>`。第一次上傳會建立 `~/.claude/drink-shop-planner/`。
4. `release.py deploy <version-id> --approved`，再用 `release.py status` 與正式網址讀回。
5. 之後停用 `npm run deploy` 這條路（改 `worker/package.json` 與 README），才算合併與上線分離。

## 回復

`release.py rollback --approved`。紀錄不在時，用 `wrangler versions list` 找版本，再 `wrangler versions deploy <id>@100%`。
可部署的範圍是最近 100 個版本。
