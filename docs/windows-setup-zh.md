# 在新的 Windows 電腦上設定 Clawdmeter

把 Clawdmeter 搬到另一台 Windows 電腦（例如辦公室）、或改用另一個 Claude 帳號時的完整流程。
2026-12-15 在一台全新的 Windows 11 上實際走過一遍，下面的「卡住時」都是當天真的遇到的狀況。

英文版的完整參考在 [`daemon/README-windows.md`](../daemon/README-windows.md)；這份是照順序做的清單。

---

## 先知道的兩件事

- **板子本身不存帳號。** 它只顯示 daemon 透過藍牙傳過去的數字；daemon 讀的是這台電腦上
  **Claude Code 命令列工具**的登入。所以「換帳號」= 換這台電腦上 Claude Code 的登入，
  板子和韌體都不用動。
- **Claude app 的登入不算數。** 在 Claude app / claude.ai 登入了，不代表這台電腦上有
  Claude Code 的登入檔。daemon 只讀 `%USERPROFILE%\.claude\.credentials.json`。
- **板子一次只認一台電腦。** 韌體把板子鎖給第一台配對的電腦，換電腦前要先清掉舊配對（第 3 步）。

---

## 1. 安裝 Claude Code 並登入

先看這台電腦是不是已經有登入檔：

```powershell
Test-Path "$env:USERPROFILE\.claude\.credentials.json"
```

`True` 的話，打開 `claude` 輸入 `/status` 看帳號對不對，對就跳到第 2 步。
`False`（或 `claude` 指令根本不存在）的話，安裝：

```powershell
irm https://claude.ai/install.ps1 | iex
```

裝好後**開一個新的 PowerShell 視窗**，啟動：

```powershell
claude
```

> **卡住時：裝好了還是說「無法辨識 'claude'」。** 安裝程式把 `claude.exe` 放在
> `%USERPROFILE%\.local\bin`，但不一定會加進 PATH。先用完整路徑啟動：
>
> ```powershell
> & "$env:USERPROFILE\.local\bin\claude.exe"
> ```
>
> 它會直接進設定畫面，先把登入做完（下一段），之後再回來補 PATH。

第一次啟動會引導設定：

1. 主題：Enter（Auto 就好）。
2. 登入方式：選 **Claude account with subscription**（Pro / Max），**不要**選 Console 或 API key。
3. 瀏覽器跳出來 → 確認右上角是你要用的帳號 → 授權。
4. 回到終端機，其他問題照預設 Enter。
5. 輸入 `/status` 確認：**Login method** 是 `Claude Pro account`（或 Max），**Email** 是對的帳號。
6. `Esc` 關掉，`/exit` 離開。

`/status` 底下如果有黃字 *Native installation exists but ...\.local\bin is not in your PATH*，
就是上面那個 PATH 問題。補上（執行後沒有輸出是正常的）：

```powershell
[Environment]::SetEnvironmentVariable("Path", [Environment]::GetEnvironmentVariable("Path","User") + ";$env:USERPROFILE\.local\bin", "User")
```

關掉所有 PowerShell 視窗，開新的，確認：

```powershell
claude --version
```

```powershell
Test-Path "$env:USERPROFILE\.claude\.credentials.json"
```

有版本號、而且是 `True`，就完成了。

> **公司電腦擋腳本**（錯誤訊息提到 execution policy）：
>
> ```powershell
> Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
> ```
>
> 連不上 claude.ai（提到連線 / proxy / SSL）的話，要請 IT 開放。

---

## 2. 安裝 Python 3.11 以上

```powershell
python --version
```

沒有、或版本太舊、或跳出 Microsoft Store：

```powershell
winget install Python.Python.3.12
```

（沒有 winget 就到 python.org 下載，安裝時**勾選「Add python.exe to PATH」**。）
裝完**開新視窗**再確認一次版本。

---

## 3. 清掉板子的舊配對

三顆白色按鈕的板子（AMOLED-2.16），**PWR 是中間那一顆**。

先輕按一下確認是它：動畫畫面會換下一個動畫，用量畫面會變亮度。

然後：**按住中間那顆，心裡數 1、2、3、4，放開。**

| 放開的時間 | 結果 |
|---|---|
| 不到 3 秒 | 只是一般短按，沒清掉，再來一次 |
| 3–6 秒 | ✅ 清掉所有配對，開始等新電腦 |
| 超過 6 秒 | 這次不算；一直按下去可能會關機（再按一下開機就好，什麼都不會壞） |

---

## 4. 在 Windows 配對

**設定 → 藍牙與裝置 → 新增裝置 → 藍牙** → 選 **Clawdmeter**。

這步一定要做：配對後板子的實體按鍵（Space / Shift+Tab）才能當鍵盤用，daemon 也是走這條已配對的連線。

---

## 5. 下載 Clawdmeter 並安裝 daemon

沒有 git 也沒關係，直接抓 ZIP：

```powershell
cd $env:USERPROFILE
```

```powershell
irm https://github.com/TB1982/Clawdmeter/archive/refs/heads/nova.zip -OutFile Clawdmeter.zip
```

```powershell
Expand-Archive Clawdmeter.zip -DestinationPath .
```

```powershell
Rename-Item Clawdmeter-nova Clawdmeter
```

> 資料夾會在 `%USERPROFILE%\Clawdmeter`。開機自動啟動記的是這個路徑，**之後不要搬動或刪除它。**

執行安裝：

```powershell
cd $env:USERPROFILE\Clawdmeter
```

```powershell
powershell -ExecutionPolicy Bypass -File install-windows.ps1
```

最後一行是 `=== Install complete ===` 就成功了。中間那行
`A new release of pip is available` 只是 pip 自己的版本提醒，**不用理它**。

安裝程式會：建 Python 虛擬環境、裝套件、登記成登入時自動啟動、把系統匣圖示跑起來。

### 之後要更新 daemon

更新不是重新安裝：下載新版、**覆蓋**舊檔案，再跑一次安裝程式。Python 環境、設定檔、配對都會保留，大約一分鐘。
**不要先刪掉舊資料夾。**

1. 右下角系統匣的 Clawdmeter 圖示按右鍵 → **Quit**。
2. 下載並覆蓋：

   ```powershell
   cd $env:USERPROFILE
   ```

   ```powershell
   irm https://github.com/TB1982/Clawdmeter/archive/refs/heads/nova.zip -OutFile Clawdmeter.zip
   ```

   ```powershell
   Expand-Archive Clawdmeter.zip -DestinationPath . -Force
   ```

   ```powershell
   Copy-Item .\Clawdmeter-nova\* .\Clawdmeter -Recurse -Force
   ```

3. 再跑一次安裝程式（它會跳過已經建好的 Python 環境）：

   ```powershell
   cd $env:USERPROFILE\Clawdmeter
   ```

   ```powershell
   powershell -ExecutionPolicy Bypass -File install-windows.ps1
   ```

看到 `=== Install complete ===` 就完成了。

---

## 6. 確認

等一分鐘左右。板子在動畫畫面的話，**輕觸螢幕**切到用量畫面，應該會看到 5 小時 / 7 天的百分比。

沒出現的話，看右下角系統匣（可能要點 `^` 展開）的 Clawdmeter 圖示，按右鍵看狀態。

---

## 7.（選用）天氣、股票、時鐘、提示音

這些設定**跟著電腦走，不跟著板子走**：Mac 的設定檔在 `~/.config/claude-usage-monitor/config`，
Windows 的在 `%LOCALAPPDATA%\Clawdmeter\config`。換電腦後要在新電腦上重寫一份，不然全部都是關閉的。

用記事本開（沒有這個檔案會問要不要新增，選「是」）：

```powershell
New-Item -ItemType Directory -Force "$env:LOCALAPPDATA\Clawdmeter" | Out-Null
```

```powershell
notepad "$env:LOCALAPPDATA\Clawdmeter\config"
```

寫入需要的行，例如：

```
weather = 25.03,121.56
stocks = 2330,0050
clock = auto
```

- `weather` 是**經緯度**（緯度在前），不是地名。地名、打錯字都會被當成關閉。
- `stocks` 只收台股代號數字，最多四個，用逗號分開。
- 存檔時檔名要是 `config`，**不能變成 `config.txt`**。記事本另存新檔時「存檔類型」選「所有檔案」。
- 改完不用重開，下一次輪詢（約一分鐘內）就會生效。

天氣和股票**不在用量畫面上**：把板子轉 90 度才會出現，往一邊轉是天氣，往另一邊轉是股票。

---

## 8.（選用）量續航：電量記錄

daemon 每分鐘會讀一次板子的電量，寫進 `%LOCALAPPDATA%\Clawdmeter\battery.csv`
（每行一筆：時間、百分比）。不用設定，也不用重燒韌體。

量一次完整續航：

1. 充到 100%，拔掉 USB，記下時間。
2. 照常使用，直到板子沒電關機。
3. 打開 `battery.csv`（Excel 可以直接開），最後一行的時間減掉第一行，就是一次充電的續航。

看最後幾筆：

```powershell
Get-Content "$env:LOCALAPPDATA\Clawdmeter\battery.csv" -Tail 5
```

- 電量有變化時，`daemon.log` 也會多一行 `Battery: 87%`。
- 如果 `daemon.log` 出現 `Battery level unavailable on this link`，表示 Windows 不讓 daemon 讀電量。
  這時「設定 → 藍牙與裝置」裡 Clawdmeter 旁邊通常仍會顯示電量，只是沒辦法自動記錄。
- 沒有接電池的板子會一直顯示 100。
- 電腦睡眠或藍牙斷線的那段時間不會有紀錄，所以量續航時讓電腦保持開機。

---

## 9.（需要時）在 Windows 燒錄韌體

daemon 的更新（第 5 步）不會動到板子。**只有改到板子本身的行為時**（例如充電時的站姿），才需要燒錄韌體。
燒錄只換程式，**藍牙配對、亮度設定都會保留**，不用重新配對。

1. 先照「更新 daemon」把最新版下載到 `%USERPROFILE%\Clawdmeter`。
2. 安裝 PlatformIO（只要第一次）：

   ```powershell
   python -m pip install platformio
   ```

3. 用 USB 線把板子接到電腦，然後燒錄：

   ```powershell
   cd $env:USERPROFILE\Clawdmeter\firmware
   ```

   ```powershell
   python -m platformio run -e waveshare_amoled_216 -t upload
   ```

   **第一次會跑很久**（10–20 分鐘），它要下載編譯工具，大約 1 GB。之後每次只要一兩分鐘。
   看到 `[SUCCESS]` 就完成了，板子會自己重新開機。

- 用 `python -m platformio` 而不是 `pio`，是為了不用再處理一次 PATH。
- 出現 `could not open port` 或找不到裝置：換一條 USB 線（有些線只能充電不能傳資料），或換一個 USB 孔。
- 出現 `This chip is ESP32-C6, not ESP32-S3`：選錯板子型號了，不是你的 2.16。
- 公司網路擋住下載（錯誤提到 connection / SSL）：要請 IT 開放 PlatformIO 和 GitHub。

---

## 之後可能遇到的

- **板子變成「No data」**：多半是太久沒用 Claude Code，登入過期了。**通常不用管它**：daemon
  連續 3 次（約 3 分鐘）讀不到資料後，會自己在背景叫 Claude Code 續期，幾分鐘內就會恢復。
  續期失敗的話最多每 15 分鐘再試一次；一直沒恢復就在 PowerShell 跑一次 `claude login`。
  （續期有時會跑一個極小的 Claude Code 對話，用量數字會動一點點。不想要的話，在
  `%LOCALAPPDATA%\Clawdmeter\config` 寫一行 `token_renew = off`。）
- **帶回家給 Mac 用**：再做一次第 3 步清配對；Mac 那邊先在藍牙設定移除舊的 Clawdmeter，再重新配對。
- **兩個帳號同時看**：Windows 版不支援，一次只看 `claude` 登入的那一個。
- **移除自動啟動**：系統匣圖示右鍵取消「Start at login」，或：

  ```powershell
  reg delete "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v Clawdmeter /f
  ```
