[English](../README.md) · [繁體中文](../README.zh-TW.md)

# Rebuild RC2 · 重建候選版本

The repository includes the application, release builder and offline verifier. The historical RC2 runtime ZIP contains the 19 allowlisted program files and the Windows guide. It predates the bilingual homepage and license file. Keep the [MIT notice](../LICENSE) with copies of the software.

本版本庫包含程式、建置工具與離線檢查程式。原始 RC2 執行包在雙語首頁和授權檔加入前已封存，包含 19 個程式檔與 Windows 指南。散布時請一併提供 [MIT 授權聲明](../LICENSE)。

From the repository root in Windows Command Prompt, use a fresh output folder. Run the following commands after [setting up Python](windows.md).

請先依照[安裝指南](../release/README.md)建立 Python 環境。在版本庫根目錄開啟命令提示字元，使用空白的輸出資料夾。

```bat
py -3 -B release\build_release.py --output-dir dist
py -3 -B release\verify_release.py --zip dist\AgentBridge-1.0.0-rc.2.zip --offline-python "%LOCALAPPDATA%\AgentBridge\.venv\Scripts\python.exe"
```

For byte comparisons, keep file endings, Python and zlib versions identical. The checksum below is for the original runtime ZIP, not GitHub's generated source archive.

若要比對位元組，請使用相同的檔案換行格式、Python 和 zlib 版本。以下雜湊只適用於原始執行包，不適用於 GitHub 的原始碼 ZIP。

```text
317714b6a2d318fd737e6365cdabd4eff9b28b302a6067a665f4d6f4cfa9bdb9  AgentBridge-1.0.0-rc.2.zip
```
