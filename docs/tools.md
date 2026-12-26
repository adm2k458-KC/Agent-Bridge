[English](../README.md) · [繁體中文](../README.zh-TW.md)

# MCP tools · 工單交接

Both clients must use the same Bridge and have permission to access it. Save the **request's** `project` and the **receipt's** `job_id`. A job ID confirms acceptance. Fetch its status before assuming that the worker finished.

兩個客戶端都要連上同一個 Bridge 並取得授權。保留**派工請求的** `project` 與**回執的** `job_id`。收到工單 ID 代表已接單，完成與否請查工單狀態。

## 1. Discover · 查詢

- `list_orca_projects` returns project identifiers. Use one of these IDs for `target_project`, never a filesystem path. 請用回傳的專案識別碼指定目標。
- `list_orca_agents` with `{"include_models": true}` lists the choices Orca reports. If model selection is unsupported, omit both `model` and `effort`. 可啟動的清單不保證已登入或尚有額度。
- `select_conversation_project` returns a `conversation_id` on first selection. Reuse that ID for subsequent calls in this conversation. 此設定只影響這串對話的新單，MCP 連線本身無法識別對話。

## 2. Dispatch · 確認派工

Example arguments for `dispatch_orca_job`. Replace the example ID and agent with values from step 1. Confirm the selected project and task before allowing the client to send the request.

下列範例使用獨立工作樹。先把專案 ID 與 agent 替換成第一步查到的值，核對後再允許客戶端呼叫工具。

```json
{
  "project": "orca-pilot",
  "target_project": "<project_id>",
  "idempotency_key": "atlas-readme-01",
  "agent": "codex",
  "task_body": "Add one Windows installation example to README.md. Change no other files. Report what you verified.",
  "isolation_mode": "worktree",
  "delivery_mode": "pull"
}
```

`orca-pilot` is the default connector identifier. Use your configured value. Use a fresh key for new work. For a network retry of the same request, reuse the original key **and all original arguments**. A task body can contain up to 3,000 characters.

`orca-pilot` 是預設的連接器識別碼。請以實際設定為準。新工單用新鍵，同一筆因網路問題重送時，鍵與參數都要維持原值。工單正文上限為 3,000 字元。

## 3. Inspect · 在另一個客戶端查詢

Use the following arguments with `get_orca_job` for status and the report, then `get_orca_job_diff` for an isolated job's diff and revision. Replace the placeholder with the full ID.

以下參數可用來查進度、報告與差異。請替換成完整 ID。`shared` 直接使用原工作區，沒有獨立審核差異。

```json
{
  "project": "orca-pilot",
  "job_id": "<job_id>"
}
```

## 4. Decide · 人工審核

| Tool | When to use it | 用途 |
| --- | --- | --- |
| `revise_orca_worktree_job` | Request edits on the same branch | 退回原工作樹續修 |
| `refresh_orca_worktree_job` | Update the base and review again | 更新基準後重新審查 |
| `approve_orca_worktree_job` | Merge exactly the reviewed revision | 核准已審核版本 |
| `discard_orca_worktree_job` | Abandon changes after explicit review | 確認後放棄變更 |
| `cleanup_orca_worktree_job` | Remove the clean child after merge, keeping its branch | 合併後移除乾淨的子工作樹，保留分支 |

Each action requires an explicit human decision, `human_confirmed=true` and a unique `idempotency_key`. Except for cleanup, pass the inspected `revision` as `expected_revision`. If it changed, fetch the diff again and ask the reviewer.

每項動作都需要真人同意、確認參數與獨立的操作鍵。除了清理，還要帶入剛審核的版本。若版本改變，請重新取回差異並再次確認。請在客戶端保留核准提示，避免由模型自行宣告操作已獲同意。

## Interrupted jobs · 中斷後接續

Check `get_orca_job` and optionally `get_quota_status`. Quota data reflects active local sign-ins and can be incomplete. Use the read-only `check_orca_job_continuation` before confirming `continue_orca_job`. If a send was ambiguous, inspect Orca before doing anything else.

額度恢復後，先檢查工單及能否接續。續跑須取得本人確認。重送同一次確認沿用原鍵。若先前已成功送出，之後再次確認續跑才用新鍵，並將上次的鍵填入 `previous_confirmation_key`。遇到 `ambiguous` 時先到 Orca 查明，避免重派。
