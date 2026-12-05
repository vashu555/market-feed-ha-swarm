$ErrorActionPreference = 'Stop'
$message = [Console]::In.ReadToEnd() | ConvertFrom-Json
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$tray = New-Object System.Windows.Forms.NotifyIcon
$timer = New-Object System.Windows.Forms.Timer
$context = New-Object System.Windows.Forms.ApplicationContext
try {
    $tray.Icon = [System.Drawing.SystemIcons]::Information
    $tray.Text = 'HA Lab monitoring'
    $tray.Visible = $true
    $tray.ShowBalloonTip(10000, [string]$message.title, [string]$message.body, [System.Windows.Forms.ToolTipIcon]::Info)
    # Keep the tray icon and its message loop alive while Windows displays the notification.
    $timer.Interval = 12000
    $timer.Add_Tick({ $context.ExitThread() }.GetNewClosure())
    $timer.Start()
    [System.Windows.Forms.Application]::Run($context)
} finally {
    $timer.Stop()
    $timer.Dispose()
    $tray.Visible = $false
    $tray.Dispose()
    $context.Dispose()
}
