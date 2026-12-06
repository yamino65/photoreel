# フォトリールのPCサーバーを「PCの起動時」に自動で動くよう登録し、今すぐ起動するスクリプト
#   - ログインしていなくても（ログイン画面のままでも）動く。Wake on LAN でiPhoneからPCを起動したときもすぐ使える
#   - Windowsの「タスク スケジューラ」に「フォトリールPCサーバー」という名前で登録する
# 使い方: PowerShell で  ./pcserver/install.ps1  を実行（一度だけでよい。管理者の許可を求める画面が出る）
# やめるとき: 管理者の PowerShell で  Unregister-ScheduledTask -TaskName "フォトリールPCサーバー"

$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
$server = Join-Path $here "server.py"
$taskName = "フォトリールPCサーバー"

# タスクの登録には管理者の権限が要るので、なければ「管理者として」このスクリプトを開き直す
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
  [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) {
  Write-Host "管理者の許可を求める画面が出たら「はい」を押してください…"
  $exe = (Get-Process -Id $PID).Path   # いま動いている PowerShell をそのまま使う
  Start-Process $exe -Verb RunAs -Wait -ArgumentList "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$PSCommandPath`""
  exit
}

# 記録を残す（管理者の画面はすぐ閉じるので、結果はファイルでも確かめられるように）
$data = Join-Path $env:LOCALAPPDATA "photoreel-pc"
New-Item -ItemType Directory -Force $data | Out-Null
Start-Transcript -Path (Join-Path $data "install.log") | Out-Null
try {
  # pythonw.exe ではなく python.exe を使うのは、Windowsのファイアウォールで通信の許可が済んでいるため
  # （タスクとして動くと画面には何も出ないので、黒い画面が出る心配はない）
  $python = (Get-Command python).Source

  # 以前の「ログインしたら起動」（スタートアップフォルダのショートカット）は、二重に起動しないよう消す
  $lnk = Join-Path ([Environment]::GetFolderPath("Startup")) "$taskName.lnk"
  if (Test-Path $lnk) { Remove-Item $lnk; Write-Host "以前のログイン時の自動起動を外しました" }

  # ---- タスクの中身 ----
  $action = New-ScheduledTaskAction -Execute $python -Argument "`"$server`"" -WorkingDirectory $here
  # PCの起動時に動かす。ネットワークがつながるのを待つため30秒おく（IPアドレスを正しく記録するため）
  $trigger = New-ScheduledTaskTrigger -AtStartup
  $trigger.Delay = "PT30S"
  # 「S4U」= パスワードを保存せずに、このユーザーとしてログインなしで動かす方式。
  #   自分のPCの中のファイルは読めるが、ネットワーク上の共有フォルダは読めない（今の見せる場所には関係なし）
  $user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
  $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType S4U -RunLevel Limited
  # ずっと動かしっぱなしにする（初期値の「3日で止める」を外す）。落ちたら1分おきに3回まで起動し直す
  $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew
  Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal `
    -Settings $settings -Description "iPhoneのフォトリールからPCの写真・動画を見たり、電源を切ったりするためのサーバー" -Force | Out-Null
  Write-Host "PCの起動時に自動で動くよう登録しました（タスク スケジューラ: $taskName）"

  # すでに動いているサーバーがあれば止めてから、タスクとして起動し直す
  Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
    Where-Object { $_.CommandLine -like "*$server*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
  Start-Sleep -Seconds 1
  Start-ScheduledTask -TaskName $taskName

  # iPhoneで開くURLを表示する（サーバーが起動時に書き出す）
  $urlFile = Join-Path $data "url.txt"
  $before = if (Test-Path $urlFile) { (Get-Item $urlFile).LastWriteTime } else { [datetime]::MinValue }
  for ($i = 0; $i -lt 10 -and -not ((Test-Path $urlFile) -and (Get-Item $urlFile).LastWriteTime -gt $before); $i++) { Start-Sleep -Seconds 1 }
  if ((Test-Path $urlFile) -and (Get-Item $urlFile).LastWriteTime -gt $before) {
    Write-Host "`niPhoneのSafariでこのURLを開いてください:"
    Write-Host ("  " + (Get-Content $urlFile -Raw).Trim())
  } else {
    Write-Host "サーバーの起動を確認できませんでした。記録: $(Join-Path $data 'server.log')"
  }
} finally {
  Stop-Transcript | Out-Null
}
Start-Sleep -Seconds 3   # 管理者の画面がすぐ閉じないよう、結果を読む時間をとる
