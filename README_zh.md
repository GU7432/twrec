# twrec

[English](README.md) | 繁體中文

Twitch 直播監控錄製，錄完自動上傳 Internet Archive。純 CLI，單一 Python 檔（`src/twrec/__init__.py`）。

- 開播檢測：Twitch GQL 批次查詢（做法取自 [biliup](https://github.com/biliup/biliup)），一次最多 30 個頻道
- 錄製：streamlink（內建 Twitch 廣告過濾），可選擇分段
- 上傳：直接打 IA S3 API；失敗會以指數退避重試，重啟後也會接續上傳
- 依賴：`streamlink`；選用 `ffmpeg`（錄完後無損轉 mp4，沒開上傳的頻道也會轉）

## 使用

```sh
uv sync                       # 在本目錄建立 .venv
uv run twrec init             # 產生 config.toml、channels.txt
$EDITOR config.toml           # 填入 IA 金鑰：https://archive.org/account/s3.php
uv run twrec add somechannel https://www.twitch.tv/other
uv run twrec run              # 前景監控，Ctrl+C 停止（會等 streamlink 收尾）
```

另開一個終端：

```sh
uv run twrec status           # 頻道/錄製中/上傳進度/失敗佇列
uv run twrec ls | add | rm    # 管理頻道，執行中的 run 會在下次檢查時套用
uv run twrec check [頻道…]    # 單次檢查是否開播
uv run twrec upload [--retry] # 只上傳佇列中的檔案（搭配 run --no-upload）
uv run twrec set-upload on|off 頻道…  # 個別頻道的上傳開關，見下方
```

想常駐的話，用 tmux 或 systemd user service 執行 `uv run --project /path/to/twitch-recoder twrec -c /path/to/config.toml run` 即可。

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

## 狀態網頁

```sh
uv run twrec run --web 8787   # 監控時順便開網頁（只聽 127.0.0.1）
uv run twrec web 8787         # 或分開跑，唯讀，不影響錄製
```

可以看到：正在錄哪些頻道、已錄時長、開播時長、各頻道寫入速度與碼率、整機網路上下行、磁碟剩餘空間、IA 上傳進度與速度、上傳佇列與失敗原因、哪些頻道關閉上傳，還有歷史紀錄（`history.jsonl`，每個錄完的檔案一筆）。頁面每 2 秒更新一次。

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
- item 的 metadata 只會在第一次上傳（建立 item）時寫入
- **derive 只送一次**：每個檔案上傳時都帶 `queue-derive=0`，不會因為前一段的 derive 卡住下一段。
  等 item 沒有還在錄製或等待上傳的檔案，並且距離最後一次上傳超過 `derive_delay`（預設 1 小時，用來容許斷線重錄），才透過 Tasks API 對整個 item 送一次 `derive.php`。
  效果等同 `ia upload item p1 p2 p3` 只在最後一個檔案 derive。待 derive 的 item 記錄在 `derive.json`，`twrec status` 看得到
- **MD5 驗證**：上傳前先算出檔案的 MD5，並用 `Content-MD5` 送出，檔案在傳輸中損毀時 IA S3 會直接拒收（等同 `ia upload --verify`）。
  上傳完成後，再用 metadata API 比對 IA 上的 MD5 和本機是否一致：上傳後 10 分鐘第一次檢查，之後每 30 分鐘檢查一次，直到 IA 列出該檔案為止。不一致的話會重新排入上傳
- **本機保留**：`delete_after_upload = true` 時，本機檔案要等 MD5 驗證通過，而且距離上傳超過 `keep_hours`（預設 72 小時）才會刪除。等待驗證或刪除的檔案記錄在 `verify.json`，`twrec status` 看得到

## 其他檔案

- `channels.txt`：頻道清單，一行一個（登入名或網址）；行尾加 `no-upload` 表示該頻道不上傳，`#` 之後是註解
- `recordings/<頻道>/`：錄製中的檔案叫做 `rec_*.ts`，錄完才改名；旁邊的 `*.job.json` 記錄上傳狀態
- `uploaded.jsonl`：上傳紀錄；`history.jsonl`：錄製紀錄；`twrec.log`：執行紀錄；`recordings/<頻道>/streamlink.log`：streamlink 輸出

## 注意

- `<直播主>-<日期>` 這種 item 名稱在 IA 上是全站共用的命名空間。如果別人已經用了同名的 item，上傳會失敗並回傳 403，這時可以在 `identifier` 模板前面加上前綴
- 上傳別人的直播內容前，請先確認版權與 IA 的使用條款
