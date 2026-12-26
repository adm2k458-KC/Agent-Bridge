[English](../README.md) · [繁體中文](../README.zh-TW.md)

# Agent Bridge 1.0.0-rc.2

Windows release candidate · Windows 候選版

### Changes

- Git Help distinguishes a Git executable detected by Bridge from one available to Orca Desktop.
- A verified per-user Git installation can be added to the user's PATH after confirmation. The original shortcut stays intact.
- When Orca reports a missing Git executable during worktree creation, Bridge suggests checking Orca's launch environment and the worktree list before retrying.

### Verification

The Windows checks covered Git guidance, localization, PATH handling, error reporting, and an MCP review using a simulated Orca with real Git. In a separate VM run, a user opened Orca from its desktop shortcut and the application created a real worktree. Four existing workspaces and the original Bridge settings stayed intact. This run used an existing account and did not start a model.

A first install under a brand-new Windows account still needs verification. The source snapshot includes the release verifier. Private test logs, local configuration, credentials and browser profiles are excluded.

### 主要變更

- Git 引導說明 Bridge 偵測到 Git 後，Orca 仍需要能從自己的啟動環境找到 Git。
- 使用者同意後，可將經過檢查的個人 Git 安裝目錄加入使用者 PATH，保留原本的 Orca 捷徑。
- Orca 建立工作樹時若回報找不到 Git，Bridge 會提醒檢查啟動環境與既有工作樹，避免重派。

### 驗證範圍

Windows 測試涵蓋 Git 引導、四語介面、PATH 處理、錯誤提示，以及模擬 Orca 搭配實際 Git 的 MCP 審核。另在 VM 用原桌面捷徑啟動 Orca，成功建立真實工作樹。原有四個工作區與 Bridge 設定保持不變。該次測試使用既有帳號，未呼叫模型。

全新 Windows 帳號的首次安裝仍待驗證。原始碼包含封裝驗證程式，已排除私人驗收紀錄、本機設定、憑證與瀏覽器設定檔。
