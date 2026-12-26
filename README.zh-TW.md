![Agent Bridge](docs/images/bridge.svg)

[English](README.md) · **繁體中文**　|　[Windows 安裝指南](release/README.md) · [MCP 工具](docs/tools.md) · [MIT 授權](LICENSE)

# Agent Bridge

在一個 MCP 客戶端派工，換到另一個客戶端看 Git 差異、退回修改或核准合併。Agent Bridge 在 Windows 本機保存工單，由 [Orca](https://orca.dev/download) 在指定工作區啟動你選的 agent。

例如，先在 Mammouth Web 討論安裝文件要改哪裡。確認派工後，讓 Orca 開獨立的 Git 工作樹。稍後回到桌面，在另一個已授權的客戶端用工單 ID 取回報告與差異。**兩邊能接手同一張工單，各自的聊天紀錄仍留在原客戶端。**

**Windows · Python 3.12 以上 · 候選版 1.0.0-rc.2**<br>
系統匣介面支援繁體中文、英文、日文與西班牙文。

![Windows 系統匣介面顯示五張示範工單、所屬工作區與原始工作報告](docs/images/tray-zh-TW.png)

*畫面取自 RC2 實際介面，工單使用示範資料。可派工的 agent 以本機 Orca 回報為準。*

## 快速開始

1. 安裝含 Tcl/Tk 的 [Windows 版 Python](https://www.python.org/downloads/windows/)。將原始碼下載並解壓縮至本機一般資料夾，或用 Git 複製這個版本庫。
2. 在含有 `AgentBridge.cmd` 的資料夾開啟「命令提示字元」，依序執行以下兩行。

```bat
py -3 -m venv "%LOCALAPPDATA%\AgentBridge\.venv"
"%LOCALAPPDATA%\AgentBridge\.venv\Scripts\python.exe" -m pip install -r requirements.txt
```

3. 雙擊 **`AgentBridge.cmd`** 開啟系統匣介面，初始化個人設定。引導可協助安裝或指定 Orca。開啟 Orca，登入要使用的 agent，選擇專案。若要隔離施工，請選有初始提交的 Git 專案。
4. 雙擊 **`start-user.cmd`** 啟動 MCP 服務，保留服務視窗。系統匣與 MCP 服務可分別啟閉。
5. 在可信任的本機 MCP 客戶端選擇 **Streamable HTTP**，填入 `http://127.0.0.1:18765/mcp`。從系統匣複製權杖，貼到客戶端的 **Bearer token** 欄位。請勿貼進聊天或日誌。

雲端客戶端需另設有驗證保護的 HTTPS 入口。請參閱[繁中安裝指南](release/README.md)第 6 節，了解遠端連線與 Mammouth 選配通知。

## 用一張工單試試跨客戶端交接

以下假設你在 Orca 有一個叫 Atlas 的測試專案。請換成實際專案，並在客戶端保留工具呼叫的人工核准。

**第一步，在原對話規劃**

> 先列出 Orca 的專案和可用 agent。我要替 Atlas 的 README.md 補一段 Windows 安裝範例。請推薦一個 agent，列出工單內容及允許修改的檔案，等我確認後再派工。

**第二步，確認後派工**

> 確認派工。用剛才選定的 agent 和預設模型，建立獨立 Git 工作樹，只修改 README.md。請回覆派工時使用的 project 和收到的 job_id，先不要合併。

**第三步，換到另一個已授權的客戶端**

> 用 project `orca-pilot` 和工單 `<job_id>` 取回報告及 Git 差異，列出這次的 revision，檢查有沒有修改 README.md 以外的檔案。等我決定再處理。

請將範例中的兩個值換成上一步保留的資料。需要修改時可退回原工作樹。確認無誤後，核准剛看過的版本，再另外決定是否清理工作樹。[查看工具參數與範例](docs/tools.md)

## 架構

```mermaid
flowchart LR
    A[網頁客戶端] <-->|HTTPS 代理| B[Agent Bridge]
    C[桌面客戶端] <-->|本機 MCP| B
    B <--> D[(工單與報告)]
    B <-->|CLI| O[Orca]
    O --> W[在指定工作區執行的 agent]
    O --> G[在獨立 Git 工作樹執行的 agent]
```

| 常見問題 | 實際行為 |
| --- | --- |
| agent 和模型怎麼選？ | 由 Orca 提供可啟動的清單。模型與強度可以一起省略，或指定 Orca 支援的組合。 |
| 切換專案會影響舊單嗎？ | 單次指定優先，其次是對話設定，最後是使用者預設。接單後會固定工作區，改預設只影響新單。 |
| 會直接修改目前的檔案嗎？ | 預設 `shared` 會直接在選定的工作區操作。想先審查再合併，派工時就要選 `worktree`。 |
| 額度恢復後會自動繼續嗎？ | 不會。先查工單與可取得的額度資訊，再檢查續跑條件。符合條件且你確認後才接續。 |
| 一定要用 Mammouth 嗎？ | 不用。預設憑 ID 取件。若需要原對話通知，可另外啟用 Mammouth 投遞。 |

## 開放存取前

共用同一個端點與權杖的客戶端，能操作同一批工單。請只授權可信任的客戶端，並保留派工、續跑與審核的人工確認。Bridge 無法從聊天文字自行判斷你是否同意。

RC2 已在 Windows VM 的既有帳號驗證，加入使用者 Git PATH 後，從原桌面捷徑開啟 Orca 即可建立工作樹。全新 Windows 帳號的首次安裝仍待驗證。

[繁中安裝與排錯](release/README.md) · [建置與驗證](docs/build.md) · [版本說明](docs/release-notes.md)

## 授權

採用 [MIT 授權](LICENSE) © 2026 Agent Bridge contributors。Orca 與各家 agent 需另行安裝。
