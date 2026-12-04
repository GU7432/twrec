# twrec

[English](README.md) | 繁體中文

Twitch 直播監控錄製，錄完自動上傳 Internet Archive。純 CLI，以 Python 撰寫（`src/twrec/`）。

- 開播檢測：Twitch GQL 批次查詢（做法取自 [biliup](https://github.com/biliup/biliup)），一次最多 30 個頻道
- 錄製：streamlink（內建 Twitch 廣告過濾），可選擇分段
- 上傳：直接打 IA S3 API；失敗會以指數退避重試；還沒傳完的檔案重啟後會再上傳（中斷的上傳會從頭開始，IA 不支援續傳）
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
uv run twrec check [頻道…]    # 單次檢查是否開播
uv run twrec upload [--retry] # 只上傳佇列中的檔案（搭配 run --no-upload）
uv run twrec set-upload on|off 頻道…  # 個別頻道的上傳開關，見下方
uv run twrec files [頻道…]    # 列出本機所有錄製檔與狀態，見下方
uv run twrec delete 頻道 日期|檔名…  # 刪除本機錄製檔，見下方
uv run twrec resolve 檔案 …   # 處理轉 mp4 失敗的檔案，見下方
```

想常駐的話，用 tmux 或 systemd user service 執行 `uv run --project /path/to/twrec twrec -c /path/to/config.toml run` 即可（能正常停止的 systemd 設定見[停止](#停止)）。

## 個別頻道的上傳開關

`run --no-upload` 會關掉所有頻道的上傳。如果只想關掉某些頻道：

```sh
uv run twrec add --no-upload somechannel     # 加入頻道，只錄不上傳
uv run twrec set-upload off somechannel      # 關閉已存在頻道的上傳
uv run twrec set-upload on somechannel       # 重新開啟
uv run twrec ls                              # 關閉上傳的頻道會標「(no upload)」
```

或直接編輯 `channels.txt`，在頻道後面加上 `no-upload`：

```text
somechannel
other no-upload   # 只錄不上傳
```

- 關閉上傳時照常錄製，分段、改名也都照常，只是檔案留在 `recordings/`，不上傳也不刪除
- 重新開啟後，留在本機的檔案會自動接著上傳
- 執行中的 run 會立即套用；正在上傳的那個檔案會傳完，之後的檔案才留在本機
- `twrec upload` 也會跳過這些頻道；`twrec status` 與狀態網頁會把它們的檔案顯示為「Not uploading」
- 狀態網頁只顯示開關狀態，要切換請用 CLI 或改 `channels.txt`

## 之後再上傳沒上傳的檔案

沒上傳的錄製檔不會被丟掉，之後隨時可以補傳。每個檔案旁邊的 `*.job.json` 會一直保留，直到 IA 上傳成功才刪除；只要它還在，檔案就還在上傳佇列裡。

依當初關閉上傳的方式：

| 當初怎麼關的 | 之後怎麼上傳 |
| --- | --- |
| 個別頻道（`set-upload off`、`add --no-upload` 或 `channels.txt` 的 `no-upload`） | 先 `uv run twrec set-upload on <頻道>`，再執行 `uv run twrec upload`；或讓 `run`（不加 `--no-upload`）自動接手 |
| 整體關閉（`run --no-upload`） | 執行 `uv run twrec upload`，或拿掉 `--no-upload` 重新啟動 `run` |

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
| `failed` | 上傳失敗，稍後自動重試 |
| `attention` | 轉 mp4 失敗，留在本機，等你[處理](#轉檔失敗時) |
| `held` | 該頻道關閉上傳，留在本機 |
| `uploaded, verifying` | 已上傳，等 IA 列出檔案以比對 MD5 |
| `uploaded, auto-delete in N h` | 已上傳並驗證，N 小時後自動刪除本機檔 |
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

之後每個錄影檔照常收尾（改名、編號），由下次的 run 上傳。正在上傳的檔案會中斷，下次重傳（IA 不支援續傳；不算一次失敗）；正在轉檔的也會下次重做，不計入[需要處理](#轉檔失敗時)的次數。停止後不會留下任何 twrec 的 streamlink、ffmpeg 或 ffprobe。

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
uv run twrec run --web 8787   # 監控時順便開網頁（只聽 127.0.0.1）
uv run twrec web 8787         # 或分開跑，唯讀，不影響錄製
```

可以看到：正在錄哪些頻道、已錄時長、開播時長、各頻道寫入速度與碼率、整機網路上下行、磁碟剩餘空間、IA 上傳進度與速度、上傳佇列與失敗原因、哪些頻道關閉上傳，還有歷史紀錄（`history.jsonl`，每個錄完的檔案一筆）。頁面每 2 秒更新一次。

「Files on disk」會依頻道分組列出本機所有錄製檔，日期、大小、狀態與 item 都和 `twrec files` 相同（狀態說明見上方表格）。可以用頻道和日期範圍篩選；上傳失敗的檔案還會顯示原因和多久後重試。這份清單每 10 秒更新一次。這裡只能看，不能從網頁下載、播放或刪除檔案；要刪除請用 `twrec delete`。

預設只聽 `127.0.0.1`，只有本機能開。要讓同一個區網的手機或電腦看，改成監聽所有介面：

```sh
uv run twrec run --web 0.0.0.0:8787   # 之後用 http://<這台的區網 IP>:8787/ 開啟
```

網頁沒有密碼，同一個區網的人都看得到（只能看，不能操作，也不會顯示 IA 金鑰）。有開防火牆的話記得放行這個 port。

## 分段

`segment = "2h"` 會把長直播切成多個檔案，好處是錄完一段就能開始上傳、比較省硬碟，上傳失敗也只需要重傳一段。
快到分段時間時會**先開下一段**的 streamlink，舊的那段再多錄 `segment_overlap` 秒（預設 15 秒）才結束。
所以相鄰兩段的頭尾會重疊幾秒，不會漏掉畫面。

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
- **本機保留**：`delete_after_upload = true` 時，本機檔案要等 MD5 驗證通過，而且距離上傳超過 `keep_hours`（預設 72 小時）才會刪除。等待驗證或刪除的檔案記錄在 `verify.json`，`twrec status` 看得到

## 其他檔案

- `channels.txt`：頻道清單，一行一個（登入名或網址）；行尾加 `no-upload` 表示該頻道不上傳，`#` 之後是註解
- `recordings/<頻道>/`：錄製中的檔案叫做 `rec_*.ts`，錄完才改名；旁邊的 `*.job.json` 記錄上傳狀態
- `uploaded.jsonl`：上傳紀錄；`history.jsonl`：錄製紀錄；`twrec.log`：執行紀錄；`recordings/<頻道>/streamlink.log`：streamlink 輸出

## 注意

- twrec 怎麼停止、錄影和上傳會怎樣：見[停止](#停止)
- `<直播主>-<日期>` 這種 item 名稱在 IA 上是全站共用的命名空間。如果別人已經用了同名的 item，上傳會失敗並回傳 403，這時可以在 `identifier` 模板前面加上前綴
- 上傳別人的直播內容前，請先確認版權與 IA 的使用條款
