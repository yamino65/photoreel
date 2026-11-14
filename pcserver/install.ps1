# フォトリールのPCサーバーを、PCにログインしたら自動で起動するように登録し、今すぐ起動するスクリプト
# 使い方: PowerShell で  ./pcserver/install.ps1  を実行（一度だけでよい）
# やめるとき: スタートアップフォルダの「フォトリールPCサーバー」を削除する（Win+R → shell:startup で開ける）

$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
$server = Join-Path $here "server.py"

# python.exe を、黒い画面を出さずに起動する小さなスクリプト（VBScript）を作る
# （pythonw.exe ではなく python.exe を使うのは、Windowsのファイアウォールで通信の許可が済んでいるため）
$python = (Get-Command python).Source
$data = Join-Path $env:LOCALAPPDATA "photoreel-pc"
New-Item -ItemType Directory -Force $data | Out-Null
$vbs = Join-Path $data "start-hidden.vbs"
$vbsText = @"
' フォトリールのPCサーバーを、画面を出さずに起動する（install.ps1 が作ったファイル）
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = "$here"
sh.Run """$python"" ""$server""", 0, False
"@
[IO.File]::WriteAllText($vbs, $vbsText, [Text.Encoding]::Unicode)  # 日本語のパスを正しく読ませるため UTF-16 で保存

# スタートアップフォルダにショートカットを作る（ログインすると中のものが自動で起動する）
$startup = [Environment]::GetFolderPath("Startup")
$lnk = Join-Path $startup "フォトリールPCサーバー.lnk"
$sh = New-Object -ComObject WScript.Shell
$s = $sh.CreateShortcut($lnk)
$s.TargetPath = Join-Path $env:WINDIR "System32\wscript.exe"
$s.Arguments = "`"$vbs`""
$s.WorkingDirectory = $here
$s.Description = "iPhoneのフォトリールからPCの写真を見たり、電源を切ったりするためのサーバー"
$s.Save()
Write-Host "自動起動に登録しました: $lnk"

# すでに動いているサーバーがあれば止めてから、起動し直す
Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
  Where-Object { $_.CommandLine -like "*$server*" } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Start-Process -FilePath (Join-Path $env:WINDIR "System32\wscript.exe") -ArgumentList "`"$vbs`""

# iPhoneで開くURLを表示する（サーバーが起動時に書き出す）
$urlFile = Join-Path $env:LOCALAPPDATA "photoreel-pc\url.txt"
Start-Sleep -Seconds 3
if (Test-Path $urlFile) {
  Write-Host "`niPhoneのSafariでこのURLを開いてください:"
  Write-Host ("  " + (Get-Content $urlFile -Raw).Trim())
} else {
  Write-Host "サーバーの起動を確認できませんでした。記録: $(Join-Path $env:LOCALAPPDATA 'photoreel-pc\server.log')"
}
