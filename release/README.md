# Agent Bridge 1.0.0-rc.2 · Windows 使用指南

如果平常直接在 Orca 內派工，可以只用 Orca。當你希望外部 MCP 客戶端也能派工、跨客戶端查詢進度或審核 Git 差異時，再啟用 Agent Bridge。

本版為候選版。ZIP 包含程式與本說明，自備 Python、相依套件、Orca 和已登入的代理。預設只開放本機，採用工單 ID 取件。Mammouth 自動投遞須另外設定。

## 1. 首次設定（First run on Windows）

1. 下載 ZIP 與同名的 `.sha256`。可用 PowerShell 的 `Get-FileHash .\AgentBridge-1.0.0-rc.2.zip -Algorithm SHA256` 比對。解壓到本機一般資料夾，避開符號連結和目錄連接點。不要直接在壓縮檔中執行。
2. 安裝含 Tcl/Tk 的 [Python 3.12 以上版本](https://www.python.org/downloads/windows/)。在解壓後含 `AgentBridge.cmd` 的資料夾開啟「命令提示字元」並執行下列指令。若沒有 `py` 啟動器，第一行可改用已安裝的 Python 執行檔。

```bat
py -3 -m venv "%LOCALAPPDATA%\AgentBridge\.venv"
"%LOCALAPPDATA%\AgentBridge\.venv\Scripts\python.exe" -m pip install -r requirements.txt
```

3. 雙擊 `AgentBridge.cmd` 開啟系統匣介面。首次使用時依畫面初始化個人設定，將語言設為自動、繁體中文、英文、日文或西班牙文。若找不到 Orca，可透過引導下載 [Orca 官方 Windows 版](https://orca.dev/download)、手動指定 Orca CLI 的 `orca.exe` 或選擇稍後設定。下載與安裝都需要你的操作。
4. 開啟 Orca 桌面應用，在 Orca 中確認要用的代理已安裝並登入。選擇或建立專案，視需要設成預設。一般資料夾可不裝 Git。要用分支或 worktree，請先完成第 2 節。
5. 雙擊程式資料夾的 `start-user.cmd` 啟動 MCP 服務，保留服務視窗。若沿用既有設定，先確認佇列裡的待派工單仍要執行，服務啟動後會處理這些工單。系統匣與服務可各自關閉。兩個 CMD 入口均可在 Windows PowerShell 限制執行指令碼時使用。

## 2. Git 與工作區

可從 [Git for Windows 官方發行頁](https://github.com/git-for-windows/git/releases/latest) 下載安裝程式。若只需個人安裝，可選擇符合電腦架構的 MinGit ZIP，確認 SHA-256 後解壓至空白的 `%LOCALAPPDATA%\Programs\Git`，確認有 `cmd\git.exe`。請勿覆蓋現有 Git。在 Git 引導按「重新檢查 Git 並重新整理」。Bridge 偵測成功後，從桌面開啟的 Orca 仍需要能從 PATH 找到 Git。

若使用上述位置的 MinGit，可按「加入使用者 PATH」，核對目錄並同意。只會在目前帳號的 PATH 末端加入該 Git 的 cmd 目錄，其他程式也會受影響，原有 Git 仍優先。取消或重複操作不會新增項目。從系統匣完全結束 Orca，再用原桌面捷徑開啟。若仍找不到 Git，請儲存工作後登出 Windows 再登入。曾中斷建立工作樹時，請先在 Orca 核對是否已建立，避免重複派工。

要撤銷時，在 Windows 的「編輯帳戶的環境變數」開啟使用者 Path，僅移除本次新增的 Git cmd 目錄。若原已存在，請保留它。

隔離派工需要 Orca 已納管的 Git 專案和有效的初始提交。一般資料夾請使用共用模式。既有 Git 專案暫時找不到 Git 時，先修復 Git 並重新偵測，保留原工作區與識別碼。

## 3. 連線與驗證

在支援 Streamable HTTP 的 MCP 客戶端，將網址設為 `http://127.0.0.1:18765/mcp`（若已自訂埠號，請依設定調整）。依客戶端指示填入權杖，HTTP 標頭格式為 `Authorization: Bearer <token>`。若欄位已標示 Bearer，通常只需貼上權杖本身。

從系統匣複製權杖，或在程式資料夾的命令提示字元執行下列指令。權杖由 Windows CurrentUser DPAPI 保護，複製後請直接貼到用戶端的憑證欄，清除剪貼簿及其歷程。不要貼到聊天、日誌或版本庫。

```bat
"%LOCALAPPDATA%\AgentBridge\.venv\Scripts\python.exe" -B -P user_config.py copy-token --config "%LOCALAPPDATA%\AgentBridge\user-config.json"
```

使用同一個端點和權杖的客戶端有權操作同一組本機工單。請僅授權可信任的客戶端。需要撤銷舊權杖時，待工單結束後停止服務，執行下列指令，再重新啟動並更新要保留的連線。

```bat
"%LOCALAPPDATA%\AgentBridge\.venv\Scripts\python.exe" -B -P user_config.py ensure-token --config "%LOCALAPPDATA%\AgentBridge\user-config.json" --rotate
```

## 4. 派工、換客戶端與續跑

1. 先用 `list_orca_projects` 和 `list_orca_agents` 查詢。傳入 `include_models=true` 可查模型與強度。清單由本機 Orca 提供，登入與額度仍需另行確認。省略模型時也省略強度，沿用代理預設。
2. 在客戶端保留派工工具的人工核准。建議先要求模型列出工單草稿，等你說「確認派工」再呼叫 `dispatch_orca_job`。這個工具本身不會讀取聊天紀錄來辨識你有沒有說過確認。
3. 必填 `project`（連接器預設識別碼為 `orca-pilot`）、`idempotency_key`、`agent`、`task_body`（最多 3,000 字元）。每筆新工作使用獨立鍵，重送同一筆才重用原鍵。可選 `model`、`effort`、`target_project` 與 `isolation_mode`。
4. 指定 `target_project` 時請用查到的專案識別碼。若需切換本串對話的預設，呼叫 `select_conversation_project` 並在後續請求沿用回傳的 `conversation_id`。單次指定優先，其次是對話指定，最後是全域預設。已受理的工單保留原工作區。
5. 保存回傳的 `project` 和 `job_id`。用 `get_orca_job` 查進度與報告。另一個已授權客戶端也能以相同資料取件，聊天紀錄仍由各客戶端分別管理。
6. 額度不足時可用 `get_quota_status` 查詢，資料缺失時以代理實際畫面為準。恢復後先用 `check_orca_job_continuation` 檢查。符合條件且取得人工確認後，才用 `continue_orca_job` 續跑。再次確認須用新鍵，並將前一次的鍵填入 `previous_confirmation_key`。若回傳 `ambiguous`，先在 Orca 核對，避免重複操作。額度恢復不會自動喚醒工單。

## 5. 審查與合併

共用模式 `shared` 直接在選定工作區執行。要先看差異再合併，派工時指定 `isolation_mode="worktree"`。工作完成後請用 `get_orca_job_diff` 審查變更及 `revision`。

| 決定 | MCP 工具 |
| --- | --- |
| 在原工作區續修 | `revise_orca_worktree_job` |
| 更新基準，再看一次差異 | `refresh_orca_worktree_job` |
| 核准合併 | `approve_orca_worktree_job` |
| 放棄這次變更 | `discard_orca_worktree_job` |
| 合併後移除乾淨的子工作區，保留工作分支 | `cleanup_orca_worktree_job` |

上述操作均須人工確認，再傳入 `human_confirmed=true` 和唯一的 `idempotency_key`。除了清理，還須帶入剛審核的 `expected_revision`。版本已變動時，重新檢視差異再決定。舊工單無法確認目標時，使用 `confirm_legacy_orca_job` 核對後處理。

## 6. 遠端連線與 Mammouth 投遞（選用）

雲端客戶端需要自行設定受保護的 HTTPS 反向代理或通道。服務只綁定本機。代理須保留 Bearer 驗證，將上游 Host 設成服務允許的本機位址及埠號。若帶有 Origin，代理應先驗證允許的來源，再依本機服務允許的格式轉送。請勿直接對公網開放本機埠或取消來源檢查。

預設 `delivery_mode="pull"` 可用工單 ID 取件。若需要 Mammouth 原對話通知，使用同一個個人虛擬環境安裝 `requirements-browser.txt`，準備 Google Chrome 與專用登入設定檔，在系統匣設定對話與連接器，再於派工時指定 `delivery_mode="mammouth_origin_chat"`。不要把其他日常 Chrome 設定檔交給投遞程序。原對話失效或需重新登入時，仍可依 ID 查詢。

若已開啟投遞卻缺少瀏覽器相依套件，請先關閉投遞再啟動服務。要追蹤特定通知，可用個人虛擬環境的 Python 執行 `delivery_monitor.py --orders-db "%LOCALAPPDATA%\AgentBridge\state\fixed-text\orders.sqlite3" --job-id <job_id>`，將佔位文字換成實際 ID。

## 7. 診斷、更新與停用

- 開啟系統匣查看工單狀態、原始報告與設定。可用 `AgentBridge.cmd --snapshot-json` 輸出狀態，或以個人虛擬環境執行 `user_config.py doctor` 診斷。背景最小化啟動可加 `--start-minimized --no-activate`。
- 停用前先核對待派、執行中、待審與未投遞的工作。若有遠端入口，只移除專屬於 Bridge 的路由。停用自行設定的自動啟動項目，在服務視窗按 Ctrl+C，另從系統匣結束介面。停止 Bridge 不保證 Orca 中已啟動的工作會結束。
- 更新前先備份程式和個人設定。若更換程式路徑，請在新資料夾重新執行下列指令，讓個人啟動器指向新位置。自訂設定者請替換對應路徑。

```bat
"%LOCALAPPDATA%\AgentBridge\.venv\Scripts\python.exe" -B -P user_config.py init --config "%LOCALAPPDATA%\AgentBridge\user-config.json" --python-exe "%LOCALAPPDATA%\AgentBridge\.venv\Scripts\python.exe"
```

- 可單獨移除解壓後的程式資料夾。保留 `%LOCALAPPDATA%\AgentBridge` 可保存設定、憑證與工單。先確認資料備份及憑證撤銷，再決定是否清除此個人資料夾和專用瀏覽器設定檔。不要刪除共用的 Orca、Git、通道或專案。

