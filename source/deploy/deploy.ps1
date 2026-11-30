# Deploy BlueSpin ROC Source via Python Paramiko (safe, LF-normalized, no secrets leak)
$ErrorActionPreference = "Stop"
$RepoRoot = Resolve-Path (Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) "..\..")
& (Join-Path $RepoRoot ".venv\Scripts\python.exe") -u (Join-Path $RepoRoot "deploy_bt_source.py")
