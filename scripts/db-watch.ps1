# Opened by db-watch.cmd: closes the windows it opened before, then opens three new ones and places them:
#   top-left = PRIMARY database    top-right = REPLICA database    bottom = DELAY per trade
param([string]$Cmd)
Add-Type -AssemblyName System.Windows.Forms
Add-Type @"
using System; using System.Runtime.InteropServices;
public class DbWatchWin { [DllImport("user32.dll")] public static extern bool MoveWindow(IntPtr h, int x, int y, int w, int ht, bool repaint); }
"@

# Old windows, and everything they started: a window's tree is not enough (Git Bash's processes can
# outlive it), so also every bash running db-watch.sh and every ssh started by one. Once its ssh ends,
# the VM hangs up the session and the remote viewer or delay loop stops by itself.
$bash = @(Get-CimInstance Win32_Process -Filter "Name='bash.exe'" | Where-Object { $_.CommandLine -match 'db-watch\.sh' })
$ids  = $bash | ForEach-Object { $_.ProcessId }
$ssh  = @(Get-CimInstance Win32_Process -Filter "Name='ssh.exe'" | Where-Object { $ids -contains $_.ParentProcessId })
$win  = @(Get-Process cmd -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowTitle -like '*DB watch*' })
foreach ($p in @($ssh) + @($bash)) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
foreach ($p in $win) { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue }

$wa = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea
$half = [int]($wa.Width / 2); $topH = [int]($wa.Height * 0.66)
function Open-Window($mode, $x, $y, $w, $h) {
  $p = Start-Process -FilePath $Cmd -ArgumentList $mode -PassThru
  for ($i = 0; $i -lt 50 -and $p.MainWindowHandle -eq 0; $i++) { Start-Sleep -Milliseconds 100; $p.Refresh() }
  if ($p.MainWindowHandle -ne 0) { [void][DbWatchWin]::MoveWindow($p.MainWindowHandle, $x, $y, $w, $h, $true) }
}
Open-Window primary $wa.Left           $wa.Top $half $topH
Open-Window replica ($wa.Left + $half) $wa.Top $half $topH
Open-Window delay   $wa.Left ($wa.Top + $topH) $wa.Width ($wa.Height - $topH)
