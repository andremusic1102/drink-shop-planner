# ADR-0001 用 Cloudflare versions 分開開發線與上線線

狀態：已採用，2027-01-01 切換（issue #7）。依據 [GOAL §9](../../GOAL.md#9-開發線與上線線分離)。
Andre 選定用 Cloudflare versions。

## 背景

唯一現役的程式是 Worker `drink-shop-planner`（HTTP 與每日摘要的 cron）。切換前的部署方式是在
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
  伺服器讀回。已經退回就拒絕再退，不會換回剛離開的版本；要往前用 `deploy <version-id> --approved`。**每次要 Andre 點頭。**
- `status`：只讀，印紀錄最後一筆與 `wrangler deployments status`。

紀錄在 `~/.claude/drink-shop-planner/releases.jsonl`（commit、version id、UTC 時間），同目錄的
`release.lock` 讓寫入指令互斥。`DRINKSHOP_RELEASE_ROOT`、`DRINKSHOP_WRANGLER`、`DRINKSHOP_CF_ACCOUNT_ID`
可覆寫根目錄、執行檔與帳號；後兩個只在非正式根目錄可用（見不變式）。帳號一律由腳本明確指定個人帳號，不沿用 shell 的設定。
wrangler 是本機全域安裝的 4.115.0，`versions upload`、`versions deploy`、`triggers deploy`
都在它的 `--help` 裡，本次沒有升級。

## 不變式

- **回退目標只來自成功紀錄**：切換前先記嘗試，讀回確認新版已上線才記 `confirmed`。`rollback` 取最後一筆
  `confirmed` 的前版，失敗的部署不會蓋掉它。
- **不猜線上狀態**：線上版本與最後一筆 `confirmed` 不一致時 `rollback` 拒絕。切換成功但指令失敗或紀錄沒寫進去時，
  帶 `--approved` 重跑同一個指令會補記，不重新部署。線上版本不是本腳本切的就不記。
- **沒有 `--approved` 不切流量**：只是防誤觸，任何人都能打這個旗標；真正的關卡是 Andre 每次點頭。
- **測試不能被環境弱化**：測試與 build 只繼承白名單變數（`PATH`、`TMPDIR`、`LANG`、`LC_*`、使用者名稱、
  `PYTHONDONTWRITEBYTECODE`），`PYTEST_*`、其餘 `PYTHON*`、`NODE_*`、`NODE_OPTIONS`、`npm_config_*`、`VITEST*`、
  `DRINKSHOP_*`、`CLOUDFLARE_*` 都不帶進去。`HOME` 換成暫存目錄，所以 `~/.npmrc`、`~/.claude` 等設定檔不生效；
  只把帳號的 `Library/Python`／`.local/lib` 連進去，讓 `--user` 安裝的 pytest 仍能跑。本 repo 沒有 green 標記。
- **上傳的內容沒被測試碰過**：測試與 build／upload 各用一份匯出。

### 結構防護（最後一輪）

- **旗標不接受縮寫**：所有 argparse 都 `allow_abbrev=False`，`--a` 不會被當成 `--approved`。
- **fetch 用明確 refspec**：`git fetch --no-tags origin +refs/heads/main:refs/remotes/origin/main`，失敗就拒絕。
- **正式根目錄不從 `$HOME` 推**：預設根目錄用 `pwd.getpwuid(os.getuid()).pw_dir` 算。`DRINKSHOP_RELEASE_ROOT`
  與預設根目錄是同一處（st_dev+st_ino；還不存在時比 NFD+casefold 名稱；判不準一律當成同一處）時，
  `DRINKSHOP_WRANGLER`、`DRINKSHOP_CF_ACCOUNT_ID` 一律拒絕，任何子指令都一樣。這兩個覆寫只給實驗用根目錄。
- **紀錄一筆一次寫入**：每筆是一次 `os.write` 加 `fsync`。讀取時最後一行沒有換行就當成那筆不存在
  （`status` 會顯示），下一次寫入前把殘片移到 `releases.torn` 再接著寫；中間任何一行壞掉或缺欄位
  （事件種類、版本、commit、kind、previous）就拒絕所有指令，`upload` 在上傳前就檢查。
  寫入前套用同一個檢查，所以寫不出讀不回的紀錄，也不會在切換後才發現。只有 rollback 的 commit 可以是 `null`
  （前版不是本腳本上傳的）。
- **intent 帶 kind 與預期 previous**：切換前記 `intent`（`kind`=deploy／rollback、目標版本、預期 previous），
  成功記 `confirmed`（同樣帶 kind）。重跑只在 kind 相同、線上等於目標時補記；`deploy` 碰到未完成的
  rollback 會拒絕並指向 `rollback --approved`；未完成的 rollback 的起點與目標都必須等於最後一筆成功紀錄的
  版本與前版，否則拒絕。
- **匯出的就是那個 commit**：所有 git 指令都帶 `GIT_NO_REPLACE_OBJECTS=1`，本機的 replacement refs 不會換掉內容。
- 本 repo 沒有本機快照，`current`／`previous` 切換還原、快照 tree digest、必要檔閉包等不變式不適用。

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

**Secrets。** 只有一個：`NOTIFY_HUB_TOKEN`（見 `worker/README.md`〈每日摘要〉），值不進 repo。
`versions upload` 會沿用最新版本的 secret（wrangler 4.115.0 原始碼 `keepSecrets: true`）。切換後仍要確認它還在，
不見的話摘要會停。

## 測試入口的限制

`drinkshop-new.andremusic.dev` 與正式網址是同一個 Worker、同一個 D1，`versions deploy` 100% 會兩邊一起換。
GOAL §9 說「新版先上這裡」，versions 流程本身做不到。可行的做法是把新版以 0% 放進 deployment，再用
[version override](https://developers.cloudflare.com/workers/versions-and-deployments/version-overrides/)
標頭測（仍是一次部署、仍寫正式 D1），或另建一個用獨立 D1 的測試 Worker。這點由 Andre 決定，本 ADR 不做。

[Version URL](https://developers.cloudflare.com/workers/versions-and-deployments/version-urls/) 會用同一份
D1 且公開。`workers_dev = false` 且沒有既有設定時預設停用；第一次 upload 前要在伺服器端確認是停用的。

## 切換清單（2027-01-01 完成）

以後每次上線照第 1–4 步做，第 4 步每次要 Andre 點頭。

1. PR 合併後 `git fetch`，確認要上線的 SHA 在 `origin/main`。
2. 讀回現況：`wrangler deployments status`（記下目前版本）、Version URL 設定、cron 設定。
3. `release.py upload <sha>`。第一次上傳會建立 `~/.claude/drink-shop-planner/`。
4. `release.py deploy <version-id> --approved`，再用 `release.py status` 與正式網址讀回。
5. 停用 `npm run deploy`：現在只印說明並失敗。`build` 保留，`release.py` 要用。

## 回復

`release.py rollback --approved`。紀錄不在時，用 `wrangler versions list` 找版本，再 `wrangler versions deploy <id>@100%`。
可部署的範圍是最近 100 個版本。
