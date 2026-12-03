# 網頁操作（web controls）設計草案

目標：讓狀態網頁能做到 CLI 的日常操作，而不降低現在「唯讀、預設只聽 127.0.0.1」的安全性。

這份文件是給你確認用的草案，還沒有實作。截圖來自 [`mockup.html`](mockup.html)，是一個靜態樣稿：資料是假的、按鈕沒有作用，用瀏覽器打開後在網址加 `#delete`、`#resolve`、`#auth`、`#login` 可以看到各個對話框。

## 1. 原則

1. **預設行為不變**：不加設定的話，網頁還是跟現在一樣只能看。要能操作，必須明確打開「操作模式」。
2. **操作模式一定要登入**：不管是聽 127.0.0.1 還是 0.0.0.0 都一樣，沒有例外。
3. **網頁和 CLI 共用同一套程式**：網頁上的每個操作都呼叫 CLI 已經在用的函式（`set_channel_upload`、`delete_entry`、`resolve_job`……），規則和鎖都一致。`twrec web` 和 `twrec run` 分開執行也一樣安全，因為現有程式本來就支援多個行程同時存在。
4. **網頁不做耗時的工作**：上傳仍然由 watcher 負責，網頁只「交代」它做。例如「立即重試」只是把下次重試時間改成現在。重新轉檔這種耗時操作在背景執行，結果顯示在「操作紀錄」。
5. **每個變更都有紀錄**：寫進 `actions.jsonl` 和 `twrec.log`，記下時間、來源 IP、操作內容、結果。

## 2. 安全設計

| 項目 | 做法 |
| --- | --- |
| 開啟方式 | `config.toml` 加 `[web] control = true`，或 `twrec web --control` / `twrec run --web 8787 --control` |
| 登入 | 一組隨機 token（32 bytes），第一次啟用時產生並存在 `web_token`（權限 0600）。`twrec web-token` 可以顯示或重新產生；啟動時也會印出一個帶 token 的一次性登入連結 |
| Session | 登入後發 `HttpOnly; SameSite=Strict` cookie，可選擇保留 30 天。重新產生 token 會讓所有 session 失效 |
| CSRF | 所有修改都用 POST，並且必須同時符合三個條件：cookie 正確、`X-Twrec-CSRF` header 正確（double submit）、`Origin`／`Host` 和網頁本身一致 |
| 暴力破解 | 同一 IP 登入失敗 5 次就鎖 10 分鐘；比對 token 用 `hmac.compare_digest` |
| 沒登入時 | 狀態頁照常可以看（跟現在一樣），只是看不到任何操作按鈕；也可以選擇整頁都要登入（`[web] public_view = false`） |
| 不開放的事 | 改 `config.toml`、下載或播放檔案、指定任意路徑都不做。「使用自己的 mp4」只能從該頻道資料夾裡已有的 mp4 中選，不接受路徑也不接受上傳 |

另外建議：要從外網連，用 `tailscale serve` 或 reverse proxy 加 HTTPS，不要直接開 port。README 會寫清楚。

## 3. 功能對照：CLI → 網頁

| CLI | 網頁 | 階段 |
| --- | --- | --- |
| `status` / `files` / 歷史 | 已經有 | — |
| `set-upload [upload\|ia\|youtube] on\|off` | 頻道表格裡每個開關一個 toggle，點了立即生效 | P1 |
| `add` / `rm` | 頻道區上方的新增欄位（可勾選先關掉哪些開關），每列一個「Remove」（需確認） | P1 |
| `upload --retry` | 失敗的檔案旁邊有「Retry now」，上傳區有「Retry all failed now」 | P1 |
| `auth`（狀態） | 「Upload targets」區顯示 IA／YouTube 是否就緒、缺什麼 | P1 |
| `delete` | 檔案清單可以勾選（搭配現有的頻道、日期篩選），「Delete N files…」會跳確認視窗 | P2 |
| `resolve` | 需要處理的檔案旁邊有「Resolve…」，對話框裡三個選項 | P2 |
| `auth youtube` | 「Authorize / Re-authorize…」對話框 | P2 |
| `check` | 不做：狀態頁本來就即時顯示是否開播 | — |
| `init`、`run`、`web`、改 `config.toml` | 不做：屬於行程與設定層級，留在 CLI | — |

建議分三階段，每階段一個 PR：

- **P0 基礎**：操作模式開關、token 與登入、CSRF、操作紀錄、API 骨架與測試。這一階段完成後畫面還沒有新功能，但安全機制先到位。
- **P1 低風險**：上傳開關、新增／移除頻道、立即重試、上游狀態。
- **P2 需要確認的**：刪除檔案、處理轉檔失敗、網頁授權 YouTube。

## 4. 介面

### 主畫面（已登入、操作模式）

![主畫面](01-main.png)

- **頁首**：右上角顯示「Control mode」和「Log out」。沒登入時不顯示這兩個，畫面跟現在一樣。
- **Channels**：取代原本的「Other channels」，每個頻道一列，三個開關各一個 toggle。最後一欄「Uploads to」直接寫出實際會傳到哪裡，跟 `twrec ls` 一致。`config.toml` 裡關掉的開關，網頁上的 toggle 會變灰、不能點，旁邊說明原因。
- **Upload targets**：IA／YouTube 各一張卡片，YouTube 有授權按鈕。
- **Uploads**：失敗的檔案有「Retry now」，上方有「Retry all failed now」。
- **Files on disk**：可以勾選。勾選後出現操作列，顯示已選幾個、共多大、「Delete N files…」。正在錄、轉檔、上傳中的檔案不能勾選。
- **Activity**：網頁上做過的所有變更。
- 每次操作後，畫面底部會出現短暫提示，例如「other: YouTube off · uploads to: IA」。

### 刪除確認

![刪除確認](02-delete.png)

- 列出每個要刪的檔案和它目前的狀態。
- 如果有檔案還沒傳完所有上游，會用黃色警告點名，必須勾選「I understand」才能按刪除。
- 明確寫出只刪本機檔案，不會動到 IA 或 YouTube 上的東西。

### 處理轉檔失敗（resolve）

![resolve](03-resolve.png)

三個選項對應 `resolve --retry` / `--upload-ts` / `--use`。「使用自己的 mp4」只能從下拉選單選該頻道資料夾裡的 mp4。

### 授權 YouTube

![授權 YouTube](04-auth-youtube.png)

Google 的桌面版 OAuth 只允許把結果導回 `127.0.0.1`，所以：

- 瀏覽器和 twrec 在同一台電腦：自動完成。
- 在別台電腦（例如手機）操作：照 CLI 的做法，把打不開的那頁網址貼回來。

### 登入

![登入](05-login.png)

### 手機與深色模式

<img src="06-phone.png" width="320"> <img src="07-dark.png" width="480">

手機上會隱藏次要欄位（例如 Item、來源 IP），比較寬的表格可以左右滑動。深色模式沿用現有配色。

## 5. API 草案

所有修改都用 `POST`，body 是 JSON，回應格式是 `{"ok": bool, "message": str}`。全部需要 session cookie 加 CSRF header。

| Endpoint | 內容 |
| --- | --- |
| `POST /api/login` / `/api/logout` | `{token, remember}` |
| `GET /api/session` | 是否已登入、CSRF token、是否開了操作模式 |
| `POST /api/channels/add` | `{channels: [...], off: ["youtube"]}` |
| `POST /api/channels/remove` | `{channel}` |
| `POST /api/channels/switch` | `{channel, switch: "upload"\|"ia"\|"youtube", on}` |
| `POST /api/files/retry` | `{file}`，或 `{all_failed: true}`：把失敗上游的下次重試時間改成現在 |
| `POST /api/files/delete` | `{files: [...], confirm_unuploaded: bool}` |
| `POST /api/files/resolve` | `{file, how: "retry"\|"upload_ts"\|"use", mp4?}`；`retry` 在背景執行 |
| `POST /api/auth/youtube/start` / `finish` | 開始授權（回傳 Google 網址）／貼回網址完成授權 |
| `GET /api/activity` | 最近的操作紀錄 |

檔案一律用「頻道 + 檔名」指定，伺服器端只在 `recordings/<頻道>/` 底下找，不接受路徑。

## 6. 需要你決定的事

1. **沒登入時要不要讓人看狀態頁？** 建議預設可以看，跟現在一樣。
2. **操作模式的開關放哪裡？** 建議放 `config.toml` 的 `[web] control = true`，CLI 參數只作為暫時覆蓋。
3. **網頁要不要能移除頻道？** 建議可以，但要確認。移除頻道不會刪任何檔案。
4. **要不要支援多個使用者或權限分級（例如只能看、只能切開關）？** 建議先不要，一組 token 就好，以後需要再加。
