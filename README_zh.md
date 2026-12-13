# twrec

[English](README.md) | 繁體中文

Twitch 與[抖音](#抖音)直播監控錄製，錄完自動上傳 Internet Archive 和／或 YouTube。純 CLI，以 Python 撰寫（`src/twrec/`）。

- 開播檢測：Twitch GQL 批次查詢（做法取自 [biliup](https://github.com/biliup/biliup)），一次最多 30 個頻道；抖音直播間逐一讀取網頁
- 錄製：streamlink（內建 Twitch 廣告過濾），可選擇分段
- 上傳：直接打 IA S3 API 與 YouTube Data API；每個[上傳目標](#上傳目標與-youtube)分開追蹤，失敗會以指數退避重試，還沒傳完的檔案重啟後會再處理（YouTube 會從中斷處續傳；中斷的 IA 上傳會從頭開始，IA 不支援續傳）
- 依賴：`streamlink`；除非設定 `remux_mp4 = false`，否則也需要 `ffmpeg`（含 `ffprobe`；錄完後無損轉 mp4，沒開上傳的頻道也會轉。確認 mp4 內容完整後才會刪除 `.ts`，否則會標成[需要處理](#轉檔失敗時)）

## 使用

```sh
uv sync                       # 在本目錄建立 .venv
uv run twrec init             # 產生 config.toml、channels.txt
$EDITOR config.toml           # 填入 IA 金鑰：https://archive.org/account/s3.php
uv run twrec add somechannel https://www.twitch.tv/other
uv run twrec run              # 前景監控，按 q 或 Ctrl+C 停止，見[停止](#停止)
```

另開一個終端：

```sh
uv run twrec status           # 頻道/錄製中/上傳進度/失敗佇列
uv run twrec stop             # 正常停止執行中的 `twrec run`，見下方
uv run twrec ls | add | rm    # 管理頻道，執行中的 run 會在下次檢查時套用
uv run twrec fmt-channels [--write]  # 把 channels.txt 改寫成 twitch:<登入名>／douyin:<房間號>，見下方
uv run twrec check [頻道…]    # 單次檢查是否開播
uv run twrec upload [--retry] [--no-ia|--no-youtube]  # 只上傳佇列中的檔案（搭配 run --no-upload）
uv run twrec set-upload [upload|ia|youtube] on|off 頻道…  # 個別頻道的上傳開關，見下方
uv run twrec auth [youtube]   # 查看哪些上傳目標可用／授權 YouTube
uv run twrec files [頻道…]    # 列出本機所有錄製檔與狀態，見下方
uv run twrec delete 頻道 日期|檔名…  # 刪除本機錄製檔，見下方
uv run twrec resolve 檔案 …   # 處理轉 mp4 失敗的檔案，見下方
uv run twrec web [8787] [--control]  # 啟動狀態網頁（可選擇開啟操作模式）
uv run twrec web-token [--rotate]    # 顯示或重新產生網頁操作 token
```

想常駐的話，用 tmux 或 systemd user service 執行 `uv run --project /path/to/twrec twrec -c /path/to/config.toml run` 即可（能正常停止的 systemd 設定見[停止](#停止)）。

## 抖音

抖音直播間可以和 Twitch 頻道一起錄。直播間寫成 `douyin:<房間號>` 或直播間網址，會存成 `douyin-<房間號>`，這也是檔名與 item 名稱裡的 `{login}`（`{name}` 是主播暱稱，`{platform}` 是 `Douyin`）：

```sh
uv run twrec add douyin:555976133980 https://live.douyin.com/123456789
uv run twrec check douyin:555976133980   # 是否開播：● douyin-555976133980  live  7u: 听歌  (best stream: origin 1080p 6.1 Mbps h264)
```

```toml
[douyin]
check_interval = 60   # 每個直播間一次網頁請求：最多這麼頻繁檢查一次（秒）
quality = "best"      # 解析度最高、其次位元率最高；或依序列出名稱，例如 "origin,uhd,hd"
min_height = 0        # 例如 1080：最佳串流低於此解析度時，開錄前再讀幾次直播間網頁
```

- 開播檢測讀取每個直播間的網頁（`live.douyin.com/<房間號>`），和 streamlink 的抖音 plugin 做法相同，不需要帳號，也不用簽章 API。直播已結束、但抖音仍回報開播並給回放串流的直播間，視為未開播（同 biliup）
- 網頁會列出每個畫質的實際解析度與位元率（origin、uhd、hd、sd、ld、md）。每次請求列出的畫質不一定相同，名稱也不一定對應解析度（曾看到 `origin` 指向 720p），所以 `best` 依解析度與位元率挑選，開錄前會讀 3 次網頁再決定（達到 `min_height` 就提早決定）：一次錄影從頭到尾都用開錄時選的串流，而且曾經連續兩次網頁都只列出 720p，但直播間其實有 1080p。選到的串流會寫進 log，並記在 job 的 `quality`。主播本身送出的畫質就是上限
- 一次錄影就是一條串流連線。設定 `segment` 時，twrec 會在關鍵幀處切成檔案，不重疊也不缺漏（見[分段](#分段)）。連線中斷但直播間仍在直播時，twrec 會立刻重新連線，不等下一次檢查
- 抖音給的是 FLV：錄製檔為 `.flv`，和 `.ts` 一樣轉成 mp4（H.264 + AAC；實測 1080p30、每 2 秒一個 keyframe，[YouTube 超長拆分](#超過單一影片長度上限的檔案)照常運作）
- 中國大陸以外的 IP、或請求太頻繁時，抖音可能會擋。讀不到的直播間會記下警告並保留上次的狀態，不影響其他頻道
- 只支援直播間網址，不支援使用者主頁或 `v.douyin.com` 短網址

## 上傳開關

上傳有三個開關：**`upload`**（總開關）、**`ia`** 與 **`youtube`**（每個目標一個）。每一層都有同名的這三個開關，而且彼此獨立：關掉再打開其中一個，不會改到其他的。檔案只有在各層、所有相關的開關都開著時，才會上傳到該目標。

| 層級 | `upload`（總開關） | `ia` | `youtube` |
| --- | --- | --- | --- |
| 全部：`config.toml` | `upload = false` | `[ia] enabled = false` | `[youtube] enabled = false`（預設） |
| 單一頻道：`channels.txt` | `no-upload` | `no-ia` | `no-youtube` |
| 單次執行：`twrec run` | `--no-upload` | `--no-ia` | `--no-youtube` |

```sh
uv run twrec set-upload off somechannel          # 單一頻道的總開關（等同 `set-upload upload off`）
uv run twrec set-upload youtube off somechannel  # 只關 YouTube，這個頻道仍會傳 IA
uv run twrec set-upload ia on somechannel        # 把 IA 開回來
uv run twrec add --no-youtube somechannel        # 加入頻道時就關掉某個開關（--no-upload / --no-ia / --no-youtube）
uv run twrec ls                                  # 每個頻道的開關，以及實際會上傳到哪裡
```

```text
config.toml: upload on · IA on · YouTube on

CHANNEL               upload   IA       YouTube  UPLOADS TO
somechannel           on       on       off      IA
other                 off      on       off      nowhere (kept locally)
```

或直接編輯 `channels.txt`：

```text
somechannel no-youtube        # 只傳 IA
other no-upload no-youtube    # 只錄、留在本機；之後打開總開關時只會傳 IA
```

各開關的效果：

- **總開關關閉**（`upload`，任一層）：錄製、分段、改名、轉檔都照常，但檔案留在 `recordings/`，不上傳也不刪除。打開後會自動接著上傳。`twrec status`、`twrec files` 與狀態網頁顯示為 `held`／「Not uploading」
- **頻道關閉某個目標**（`no-ia`／`no-youtube`）：該頻道的檔案不傳到那裡，也不會為它保留：其他目標傳完就算完成（`keep_hours` 後刪除）。重新開啟只對還在佇列中的檔案有效，不會補傳已經傳完其他目標的檔案
- **`config.toml` 關閉某個目標**：同上，套用到所有頻道
- **單次執行關閉某個目標**（`run --no-ia`）則不同：檔案會為它保留（跟總開關一樣），之後的 run 或 `twrec upload` 會補傳。`twrec upload --no-ia`／`--no-youtube` 也一樣
- 執行中的 run 會立即套用 `channels.txt` 的變更；正在上傳的檔案會傳完。改 `config.toml` 要重新啟動
- 狀態網頁預設只顯示開關狀態（頻道旁的「Upload off」「YouTube off」）；開啟[操作模式](#狀態網頁)後也可以直接在網頁上切換

## 之後再上傳沒上傳的檔案

沒上傳的錄製檔不會被丟掉，之後隨時可以補傳。每個檔案旁邊的 `*.job.json` 會一直保留，直到 IA 上傳成功才刪除；只要它還在，檔案就還在上傳佇列裡。

依當初關閉上傳的方式：

| 當初怎麼關的 | 之後怎麼上傳 |
| --- | --- |
| 個別頻道（`set-upload off`、`add --no-upload` 或 `channels.txt` 的 `no-upload`） | 先 `uv run twrec set-upload on <頻道>`，再執行 `uv run twrec upload`；或讓 `run`（不加 `--no-upload`）自動接手 |
| 整體關閉（`run --no-upload`，或 `config.toml` 的 `upload = false`） | 執行 `uv run twrec upload`，或拿掉 `--no-upload` 重新啟動 `run`（`upload = false` 的話要先改成 `true`） |

```sh
uv run twrec set-upload on somechannel   # 只有個別頻道關閉時才需要這步
uv run twrec upload                      # 處理完整個佇列後結束
uv run twrec status                      # 確認進度
```

- **個別頻道一定要先開回來**：頻道還標著 `no-upload` 時，`twrec upload` 會跳過它
- `config.toml` 要先填好 IA 金鑰，否則 `twrec upload` 會直接結束
- item 與日期在錄完時就決定好並寫進 `*.job.json`，所以晚幾天才上傳，檔案還是會進原本日期的 item
- 不要刪除或搬走 `*.job.json`，也不要幫媒體檔改名；少了它，twrec 就不知道這個檔案要上傳，只能自己用 `ia upload` 手動傳

## 列出與刪除本機錄製檔

`twrec files` 列出 `recordings/` 裡所有錄製檔，依頻道、日期分組，並顯示大小、狀態與所屬 item：

```sh
uv run twrec files                          # 全部
uv run twrec files somechannel              # 只看某個頻道
uv run twrec files --date 2026-11-28        # 只看某一天
uv run twrec files --date 2026-11-01..2026-11-15   # 某段日期（任一端可留空，如 2026-11-20..）
```

```text
somechannel
  2026-11-27  somechannel-2026-11-27-p1.mp4    3.2 GiB  queued  → somechannel-2026-11-27
  2026-11-27  somechannel-2026-11-27-p2.mp4    1.1 GiB  failed  → somechannel-2026-11-27
  2026-11-28  somechannel-2026-11-28.mp4       2.8 GiB  uploaded, auto-delete in 70.5 h  → somechannel-2026-11-28
```

| 狀態 | 意思 |
| --- | --- |
| `recording` | 錄製中 |
| `remuxing` / `uploading` | 正在轉 mp4／正在上傳 |
| `queued` | 等待上傳 |
| `failed` | 所有還要上傳的目標都失敗了，稍後自動重試 |
| `attention` | 轉 mp4 失敗，留在本機，等你[處理](#轉檔失敗時) |
| `held` | 該頻道關閉上傳，留在本機 |
| `uploaded, verifying` | 已上傳，等 IA 列出檔案以比對 MD5 |
| `uploaded, auto-delete in N h` | 已上傳並驗證，N 小時後自動刪除本機檔 |
| `uploaded, problem` | 目標收到了但不會保留（例如 YouTube 拒絕了影片），本機檔保留 |
| `local only` | 不在任何佇列裡（例如 `delete_after_upload = false` 時已上傳完成的檔案） |
| `missing` | 有 `*.job.json` 但媒體檔不見了 |

`twrec delete` 刪除某個頻道的某一天、某段日期或指定檔案。刪除前會先列出要刪的檔案並詢問確認：

```sh
uv run twrec delete somechannel 2026-11-28                  # 某一天的所有檔案
uv run twrec delete somechannel 2026-11-01..2026-11-15      # 某段日期
uv run twrec delete somechannel ..2026-10-31                # 某天（含）以前的全部
uv run twrec delete somechannel somechannel-2026-11-27-p2   # 指定檔案（可省略副檔名，可一次給多個）
uv run twrec delete somechannel 2026-11-28 -n               # 只預覽要刪哪些，不真的刪
uv run twrec delete somechannel 2026-11-28 -y               # 不詢問直接刪
```

- **只刪本機檔案，不會動到 IA 上已上傳的內容**
- 連同 `*.job.json` 一起刪除，所以尚未上傳的檔案刪了就不會再上傳；這種情況刪除前會另外警告
- 正在錄製、轉檔或上傳的檔案會被略過，不會刪
- 日期是 item 的日期（直播開始那天），和 `twrec files` 顯示的一致
- 刪除不會重新編號：之後同一個 item 的新檔案會接續原本的 `-pN` 編號

## 轉檔失敗時

`remux_mp4 = true` 時，如果無法轉成完整的 mp4，錄影就會標成「需要處理」（`attention`）：

- ffmpeg 轉檔失敗，或漏掉中途才出現的影片或聲音串流
- mp4 和 `.ts` 的封包數不同，或無法檢查
- 音訊格式（取樣率、聲道或 AAC profile）中途改變：mp4 只能記錄一種格式，播放時可能音調不對、聲音有空隙。不是 AAC 的音訊無法檢查，也會標成需要處理
- 缺少 `ffmpeg` 或 `ffprobe`

有問題的 mp4 會刪掉，`.ts` 會保留，而且**不會自動上傳、刪除或重試**，重新啟動或執行 `twrec upload --retry` 也一樣。原因會顯示在 log、`twrec status`、`twrec files` 和狀態網頁。其他檔案不受影響，同一個 item 的 derive 也不會等它。轉檔途中停止 twrec 不算失敗，不管停幾次，下次執行都會重新轉檔。只有 ffmpeg 或 ffprobe 被其他程序中斷（例如手動 kill）才會計次，第三次就算失敗。

接著選一種方式處理：

```sh
uv run twrec resolve somechannel-2026-11-28 --retry            # 立刻重新轉檔並檢查，例如裝好 ffmpeg 之後
uv run twrec resolve somechannel-2026-11-28 --use fixed.mp4    # 改用你自己做好的 mp4
uv run twrec resolve somechannel-2026-11-28 --upload-ts        # 直接上傳 .ts
```

- 檔案可以用檔名（可省略副檔名）或路徑指定。處理完後照一般流程上傳，所以要開著上傳才會傳
- `--use` 會複製你的 mp4，並沿用原本的 item 和 metadata；檔名也會沿用，除非已經有別的檔案用了。如果 mp4 已經放在 `.ts` 旁邊，而且檔名相同（只有副檔名不同），就直接使用，不另外複製。之後它就和一般錄影一樣，上傳後也可能自動刪除
- **使用 `--use` 時，要自己確認 mp4 內容完整。** 程式只確認它是 mp4，而且有影片和聲音，不會和 `.ts` 比對，因為你可能重新編碼過。`.ts` 不會自動刪除，確認 mp4 沒問題後再自己刪。用 `twrec delete` 時，如果**省略副檔名**或指定日期，會連 mp4 一起刪掉，所以檔名要加上 `.ts`
- 舊版轉檔失敗、但還沒上傳的檔案，也會標成需要處理
- `remux_mp4 = false` 時照舊上傳 `.ts`；已經標成需要處理的檔案，還是要用上面的指令處理

## 上傳目標與 YouTube

一個錄製檔可以上傳到多個目標：Internet Archive（`[ia]`，預設開啟）與 YouTube（`[youtube]`，預設關閉）。每個目標的狀態分開記在錄製檔的 `*.job.json` 裡：一個失敗或在等待，不會卡住其他目標，失敗的目標也會各自重試。本機檔案只有在**所有**上傳過的目標都確認收到（IA：MD5；YouTube：處理完成），且距離最後一次上傳超過 `keep_hours` 後才會刪除。

每個頻道上傳到哪些目標，由[上傳開關](#上傳開關)決定。`uv run twrec auth` 會顯示哪些目標可以上傳、不行的原因。

- 啟用了但還沒設定好的目標（沒有金鑰、還沒授權）會被等待：檔案會為它保留，設定好後自動上傳。`twrec status`、`twrec auth` 與狀態網頁會顯示缺了什麼
- `twrec status`、`twrec files` 與狀態網頁會分別顯示每個檔案在各目標的狀態，例如 `IA ✓ · YouTube failed`，並附上 IA item 與影片的連結

### 設定 YouTube

1. 在 [Google Cloud console](https://console.cloud.google.com/) 建立專案、啟用 **YouTube Data API v3**、設定 OAuth 同意畫面，並建立類型為**電腦版應用程式（Desktop app）**的 OAuth 用戶端
2. **把同意畫面的發布狀態改成「正式版（In production）」**（自用不需要 Google 審查，授權時會看到「應用程式未經驗證」的警告）。維持「測試中（Testing）」的話，授權 7 天後就會失效
3. 在 `config.toml` 的 `[youtube]` 填入 `enabled = true`、`client_id`、`client_secret`（或用 `YT_CLIENT_ID` / `YT_CLIENT_SECRET` 環境變數）
4. 執行 `uv run twrec auth youtube`，用 YouTube 頻道的 Google 帳號開啟它印出的網址。沒有瀏覽器的機器可以在任何地方開：最後一頁（`http://127.0.0.1:…`）會打不開，把網址列上的網址複製貼回終端機即可。也可以轉發連接埠：`--port 8090` 配合 `ssh -L 8090:127.0.0.1:8090`
5. 權杖存在 `youtube_token.json`（只有你能讀，請勿外流）。執行中的 `twrec run` 會自動套用

```toml
[youtube]
enabled = true
client_id = "….apps.googleusercontent.com"
client_secret = "…"
title = "{name} {date}{part_suffix} | {title}"   # 超過 100 字會被截斷
description = "{platform} stream by {name} on {date}\n{title}"   # {platform}：Twitch 或 Douyin
tags = ["{login}", "{platform}", "VOD"]
category_id = "20"           # 20 = 遊戲
privacy = "private"          # private / unlisted / public
made_for_kids = false
notify_subscribers = false
max_duration = "11h55m"      # 單一影片的最長長度（最多 12h）；"" 或 0 = 不檢查
too_long = "split"           # 超過時："split"（切段上傳）或 "block"（不上傳）
```

範本可用的變數與 IA 相同，另外多了 `{part}`（分段編號）與 `{part_suffix}`（` p2` 等，沒有分段編號的檔案為空）。每個檔案是一部影片：開了 `segment` 就是每段一部。

### 超過單一影片長度上限的檔案

YouTube 影片最長 12 小時（且不超過 256 GB），而且要等整個檔案傳完才會拒收。所以上傳 YouTube 前，twrec 會先用 ffprobe 讀取檔案長度（每個檔案只讀一次）。長度超過 `max_duration`（預設 `11h55m`，略低於 12 小時以容許時間戳誤差）或大於 256 GB 的檔案，依 `too_long` 處理：

- **`"split"`**（預設）：以最少的段數、長度大致相同地分成多部影片上傳，標題加上 ` (1/2)`、` (2/2)` 等，說明加上「Part 1 of 2」。所有分段合起來**和原檔完全相同**：每一個影像、聲音封包都剛好在某一段裡出現一次，原樣複製（不重新編碼），不缺也不重疊。切點都在關鍵影格之前，所以每段都從完整的畫面開始
  - **不寫入硬碟**：每一段都由 ffmpeg 讀出原檔中對應的那一段，以分段式 mp4（fragmented MP4；一般的 mp4 無法寫進 pipe）輸出到 pipe，邊產生邊上傳。硬碟的讀取量和整檔上傳一樣，也不佔額外空間。原檔不動，IA 仍上傳完整檔案
  - **成為影片前先驗證**：YouTube 收到最後一塊資料才會把上傳變成影片，而最後一塊要等 ffmpeg 結束、驗證通過才會送出。ffmpeg 會列出讀到的每個封包（含原始時間戳），必須確認：讀取範圍超過這一段的前後兩端（邊緣沒有漏掉）、這一段從關鍵影格開始、封包數正好是應有的數量（ffprobe 會清點實際送出的封包），最後一段還要確認所有分段的封包總數等於原檔。任何一項不符，這一段就不會完成，會顯示錯誤並稍後重試。YouTube 處理完成後，每部影片的長度也必須和該段相符，否則標為 `uploaded, problem` 並保留本機檔案
  - **失敗或重啟後續傳**：已上傳的分段不會重傳，上傳到一半的分段從中斷處繼續。ffmpeg 每次產生的位元組都相同，並以先前送出內容的雜湊確認；若不同（例如中途更新了 ffmpeg），該段會從頭重傳
  - 上傳時不會事先告訴 YouTube 這一段的大小，最後才告知。若 YouTube 不接受，就會先把每一段多讀一次，只為了得知大小（仍然不寫入硬碟），此時狀態會顯示「Preparing YouTube part 1/2」
  - 上傳期間 `twrec status` 與狀態網頁會顯示正在傳第幾段（`→ YouTube (part 1/2)`）。所有分段都處理完成後才算上傳到 YouTube；狀態網頁會列出每一段的連結
  - 需要 **FFmpeg 5.0 以上**（用它的 noise bitstream filter 依時間戳丟掉段外的封包）。版本太舊時，檔案會標為阻擋並說明原因，直到更新 ffmpeg 並重試；`twrec run` 啟動時也會警告
  - 來源是 `.ts`（`remux_mp4 = false`）時，封包會轉成 mp4 的格式（和 remux 時一樣），而計算原檔的封包數需要多讀一次檔案
- **`"block"`**：完全不上傳到 YouTube，不消耗頻寬與配額。該檔案的 YouTube 目標會標為失敗並**阻擋（blocked）**，在 log、`twrec status`（「Blocked …」）與狀態網頁（「YouTube failed · blocked」）顯示實際長度與原因。不會自動重試，本機檔案保留。可以改 `too_long` 或 `max_duration`（下一輪會自動再試）、手動重試（`twrec upload --retry` 或網頁上的「Retry now」），或自行上傳後用 `twrec delete` 刪除

沒有 ffprobe（或讀不出長度）時，檔案會照原樣上傳，並在 log 留下警告。錄影時設定 `segment` 可以從一開始就讓檔案不會太長。

上傳方式：

- 以 64 MiB 為單位的可續傳上傳（resumable upload）。斷線後從 YouTube 已收到的位置接著傳；上傳工作階段存在 job 裡，重啟後也能續傳，已傳完的不會變成第二部影片
- 上傳後每 30 分鐘確認一次 YouTube 是否處理完成。若 YouTube 拒絕（例如判定重複）或處理失敗，本機檔案會保留並標為 `uploaded, problem`，不會自動重傳；確認後用 `twrec delete` 刪除
- 每日 API 配額用完（`quotaExceeded`）時，會等到太平洋時間午夜配額重置後再傳；`uploadLimitExceeded`（頻道本身的上傳上限）則等 6 小時

需要知道的限制：

- **沒通過 Google 稽核的 API 專案只能上傳私人影片**：不論 `privacy` 怎麼設，YouTube 都會把影片鎖成私人。要公開的話，請在 YouTube Studio 手動更改，或申請[稽核](https://support.google.com/youtube/contact/yt_api_form)
- **配額**：每個專案每天有固定配額，每次上傳都會用掉一部分（扣多少曾經調整過，請看 Google 的配額計算機），同一專案的所有程式共用
- 沒有完成[電話驗證](https://www.youtube.com/verify)的帳號不能上傳超過 15 分鐘的影片。影片最長 12 小時（或 256 GB），見[超過單一影片長度上限的檔案](#超過單一影片長度上限的檔案)
- 上傳別人的直播前請確認著作權；Content ID 聲明與警告會算在你的頻道上

## 停止

在 `twrec run` 的終端機按 **q**（跟 ffmpeg 一樣）或 **Ctrl+C**（q 只在終端機前景執行時有效，背景執行或 systemd 底下不行）。在另一個 shell 執行 `twrec stop` 效果相同（跟其他指令一樣，用 `-c` 指到同一份設定）；`kill`（SIGTERM）和關掉終端機（SIGHUP，用 `nohup` 啟動的除外）也一樣。

```sh
uv run twrec stop              # 正常停止，並顯示進度直到它結束
uv run twrec stop --now        # 不等 streamlink 收拾（等於按兩次 q／Ctrl+C）
uv run twrec stop --leftovers  # 停掉之前的 twrec run 留下的 streamlink／ffmpeg（例如被 kill -9 之後）
```

停止流程：

1. 同時通知所有錄影停止（每個 streamlink 一個 SIGINT）。streamlink 會立刻把檔案關好，然後收拾，這可能要一兩分鐘。twrec 最多等 `stop_timeout`（預設 30 秒），所有頻道一起等，每 5 秒顯示還在等什麼（`twrec stop` 和狀態網頁也看得到）
2. 超過 `stop_timeout`，或是**第二次**要求停止：再送一次 SIGINT，streamlink 會跳過收拾直接結束；5 秒後還沒結束的直接 kill。不會少錄任何東西，因為第 1 步時檔案就已經關好了
3. **第三次**要求停止會立刻退出（一樣不會留下 streamlink），錄影檔保留，由下次啟動收尾

之後每個錄影檔照常收尾（改名、編號），由下次的 run 上傳。正在上傳的檔案會中斷（不算一次失敗），下次再接手（YouTube 會從中斷處續傳；IA 會重傳，因 IA 不支援續傳）；正在轉檔的也會下次重做，不計入[需要處理](#轉檔失敗時)的次數。停止後不會留下任何 twrec 的 streamlink、ffmpeg 或 ffprobe。

只有 `kill -9`（或程式崩潰）會讓 streamlink 繼續錄，在它結束前 twrec 不會動那個檔案。`twrec status` 和下次的 `twrec run` 會列出這些行程，`twrec stop --leftovers` 用同樣的方式停掉它們。

用 systemd 的話，讓 twrec 自己處理：

```ini
[Service]
ExecStart=/usr/bin/uv run --project /path/to/twrec twrec -c /path/to/config.toml run
KillMode=mixed        # SIGTERM 只送給 twrec，由它自己停 streamlink 和 ffmpeg
TimeoutStopSec=90     # 要大於 stop_timeout + 15 秒，超過才由 systemd 全部 kill
```

## 狀態網頁

```sh
uv run twrec run --web 8787             # 監控時順便開網頁（預設唯讀、只聽 127.0.0.1）
uv run twrec web 8787                   # 或分開跑，預設唯讀
uv run twrec web 8787 --control         # 開啟操作模式（需要登入）
uv run twrec run --web 8787 --control   # 監控 + 操作模式
uv run twrec web-token [--rotate]       # 顯示或重新產生操作 token
```

可以看到：正在錄哪些頻道、已錄時長、開播時長、各頻道寫入速度與碼率、整機網路上下行、磁碟剩餘空間、上傳進度與速度、上傳佇列與失敗原因、哪些頻道關閉上傳，還有歷史紀錄（`history.jsonl`，每個錄完的檔案一筆）。頁面每 2 秒更新一次。

「Files on disk」會依頻道分組列出本機所有錄製檔，日期、大小、狀態與 item 都和 `twrec files` 相同（狀態說明見上方表格）。可以用頻道和日期範圍篩選；上傳失敗的檔案還會顯示原因和多久後重試。這份清單每 10 秒更新一次。網頁永遠不提供下載或播放錄製檔。

### 操作模式（Control mode）

預設網頁完全唯讀。要在瀏覽器裡管理頻道和錄製檔，可以在 `config.toml` 開啟 `[web] control = true`，或在啟動時加上 `--control`：

```toml
[web]
control = true       # 允許在狀態網頁進行操作（一律需要登入）
public_view = true   # 設為 false 則連查看狀態頁也需要先登入
```

- **登入與安全**：第一次啟用操作模式時會產生 32 bytes 隨機 token 存在 `web_token`（權限 `0600`），啟動時也會印出一次性的登入連結。隨時可用 `twrec web-token [--rotate]` 查看或重新產生（重新產生會立即登出所有瀏覽器）。工作階段採用 `HttpOnly; SameSite=Strict` cookie，所有修改都驗證 CSRF header 與同源 `Origin`/`Host`，同一 IP 連續登入失敗 5 次會鎖定 10 分鐘
- **可做的操作**：新增／移除頻道、切換各頻道的 `upload`／`IA`／`YouTube` 開關、立即重試失敗的上傳、勾選刪除本機檔案（含未上傳警告確認）、處理轉檔失敗（背景重新轉檔、直接上傳 `.ts`、或選用頻道資料夾內已有的 `.mp4`），以及授權 YouTube。每次變更都會寫進 `actions.jsonl` 與 `twrec.log` 並顯示在 **Activity**
- **不開放的事**：修改 `config.toml`、下載或播放錄製檔、指定任意路徑都不會在網頁開放

預設只聽 `127.0.0.1`，只有本機能開。如果要從外網或手機操作，建議搭配 `tailscale serve` 或反向代理加上 HTTPS，不要直接開未加密的 port。僅限同區網查看可用：

```sh
uv run twrec run --web 0.0.0.0:8787   # 之後用 http://<這台的區網 IP>:8787/ 開啟
```

## 分段

`segment = "2h"` 會把長直播切成多個檔案，好處是錄完一段就能開始上傳、比較省硬碟，上傳失敗也只需要重傳一段。
快到分段時間時會**先開下一段**的 streamlink，舊的那段再多錄 `segment_overlap` 秒（預設 15 秒）才結束。
所以相鄰兩段的頭尾會重疊幾秒，不會漏掉畫面。

抖音直播間的分段方式不同，因為 streamlink 無法切割它的 FLV 串流：一次錄影只開一條連線，由 twrec 自己把收到的資料在影像關鍵幀前切成檔案。每一幀只會進到其中一個檔案，相鄰兩段不重疊也不缺漏，`segment_overlap` 不適用。每段都從關鍵幀開始，可以單獨播放與轉檔；長度依影像本身的時間計算，所以串流裡的時間戳跳動不會讓分段變長或變短。

## IA 命名

預設等同於：

```sh
ia upload <直播主>-<YYYY-MM-DD> <檔案.mp4> \
  --metadata="mediatype:movies" --metadata="title:<直播主> VOD - <YYYY-MM-DD>" \
  --metadata="creator:<直播主>" --metadata="date:<YYYY-MM-DD>" \
  --metadata="subject:VOD;livestream;<直播主>"
```

- 日期是開播時間換算成 `timezone` 設定的時區（例如 `"Asia/Taipei"`，留空則用系統時區）後的日期。跨過午夜的直播仍然歸在開播那一天
- 同一天、同一位直播主的所有檔案都放在同一個 item
- **斷線重錄沿用同一個 item**：上一個錄影結束後 `reconnect_window`（預設 30 分鐘）內又開始錄，就沿用上一個的 item 和日期，所以就算重開台時已經過了午夜，也不會被算成隔天。記錄在 `items.json`；設成 `0` 可關閉
- 檔名：只有一個檔案時是 `<直播主>-<日期>.mp4`；有分段，或同一個 item 有第二個檔案起（例如斷線重錄、同一天開第二場），檔名會加上 `-p1`、`-p2`…。編號記錄在 `parts.json`
- 命名格式可以在 `config.toml` 的 `[ia]` 區段用模板修改（`identifier`、`filename`、`title`、`subject`）
- **不會覆蓋 IA 上的其他檔案**：上傳前會先查 item 裡已有的檔案。如果有同名但內容不同的檔案，就在上傳的檔名後面加上 MD5 前 8 碼（本機檔名不變）；內容相同就不重傳；查不到清單就稍後再試。只有 MD5 驗證失敗後重傳時，才會取代 IA 上那個損毀的檔案。上傳時也會請 IA 保留被取代的舊版（`x-archive-keep-old-version`）
- item 的 metadata 只會在第一次上傳（建立 item）時寫入
- **derive 只送一次**：每個檔案上傳時都帶 `queue-derive=0`，不會因為前一段的 derive 卡住下一段。
  等 item 沒有還在錄製或等待上傳的檔案（不含需要處理的檔案），並且距離最後一次上傳超過 `derive_delay`（預設 1 小時，用來容許斷線重錄），才透過 Tasks API 對整個 item 送一次 `derive.php`。
  效果等同 `ia upload item p1 p2 p3` 只在最後一個檔案 derive。待 derive 的 item 記錄在 `derive.json`，`twrec status` 看得到
- **MD5 驗證**：上傳前先算出檔案的 MD5，並用 `Content-MD5` 送出，檔案在傳輸中損毀時 IA S3 會直接拒收（等同 `ia upload --verify`）。
  上傳完成後，再用 metadata API 比對 IA 上的 MD5 和本機是否一致：上傳後 10 分鐘第一次檢查，之後每 30 分鐘檢查一次，直到 IA 列出該檔案為止。不一致的話會重新排入上傳
- **本機保留**：`delete_after_upload = true`（放在 `config.toml` 最上層；舊設定檔寫在 `[ia]` 裡也仍有效）時，本機檔案要等所有目標都驗證通過，而且距離最後一次上傳超過 `keep_hours`（預設 72 小時）才會刪除。等待驗證或刪除的檔案記錄在 `verify.json`，`twrec status` 看得到

## 項目 hook 與時間標記

每個檔案會記下第一筆資料寫入的真實時間（`media_start`，Unix 秒，誤差 0.2 秒內），方便和直播當下的其他東西（例如聊天室紀錄）對時。檔案的錄影開始時間（`start`）會比它早幾秒。兩者都寫在 `*.job.json` 與 `history.jsonl` 裡，另外還有開台時間（`stream_started_at`，只有 Twitch）、分段編號，以及 `changes`：錄影期間標題或分類的變化（`t`、`title`、`game`；誤差在 `check_interval` 內）。

`[hooks] item_done` 是一個項目完成後執行的指令。「完成」指：沒有檔案還在錄影或等待轉 mp4，而且該頻道上次錄影後已經過了 `reconnect_window`。最後一個參數是項目清單 `manifests/<identifier>.json` 的路徑，內容是依序排列的各個檔案，每個都有它的 `history.jsonl` 紀錄和目前位置（`path`，轉檔後是 mp4），還有 `overlap`：相鄰檔案重疊幾秒（Twitch 是 `segment_overlap`，抖音是 0）。它在上傳 worker 裡執行，所以上傳會等它跑完；輸出寫到 `hooks.log`。失敗的話 10 分鐘和 20 分鐘後再試；等待中的項目記在 `hooks.json`。之後如果又有檔案加入同一個項目（例如預設 `identifier` 下同一天開第二次台），會帶著全部檔案再跑一次。

## 其他檔案

- `channels.txt`：頻道清單，一行一個，寫成 `<平台>:<id>`（`twitch:<登入名>`、`douyin:<房間號>`），後面可加上關閉的開關（`no-upload`、`no-ia`、`no-youtube`），`#` 之後是註解。
  `twrec add` 也接受網址和不加前綴的 Twitch 登入名，寫入時會轉成這個格式。以前的寫法（不加前綴視為 Twitch、網址）仍然有效；`twrec fmt-channels` 會列出要怎麼改寫，加上 `--write` 才會真的改寫（舊檔留在 `channels.txt.bak`；頻道、開關、檔名與 item 名稱都不變）
- `recordings/<頻道>/`：錄製中的檔案叫做 `rec_*.ts`（抖音為 `rec_*.flv`），錄完才改名；旁邊的 `*.job.json` 記錄上傳狀態
- `uploaded.jsonl`：上傳紀錄，每個檔案的每個目標各一筆；`youtube_token.json`：YouTube 授權（請勿外流）；`web_token`：網頁操作權杖（請勿外流）；`actions.jsonl`：網頁操作紀錄；`history.jsonl`：錄製紀錄；`twrec.log`：執行紀錄；`recordings/<頻道>/streamlink.log`：streamlink 輸出

## 注意

- twrec 怎麼停止、錄影和上傳會怎樣：見[停止](#停止)
- `<直播主>-<日期>` 這種 item 名稱在 IA 上是全站共用的命名空間。如果別人已經用了同名的 item，上傳會失敗並回傳 403，這時可以在 `identifier` 模板前面加上前綴
- 上傳別人的直播內容前，請先確認版權與 IA 的使用條款
