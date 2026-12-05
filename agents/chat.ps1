# Just type questions about the lab. Empty line or "exit" quits.
# Start a question with "loadtest:" to ask the load-test analyst instead of the lab doctor.
Set-Location $PSScriptRoot
$Host.UI.RawUI.WindowTitle = "MARKET LAB AGENTS - type your question"
Write-Host "Type a question about the market lab and press Enter. For example:" -ForegroundColor Cyan
Write-Host "  did anything happen in the last 1 hour?"
Write-Host "  why were database writes paused?"
Write-Host "  loadtest: analyse the latest run"
Write-Host "Empty line or 'exit' to quit.`n"
while ($true) {
    Write-Host "> " -NoNewline -ForegroundColor Yellow
    $q = [Console]::ReadLine()
    if ($null -eq $q -or -not $q.Trim() -or $q.Trim() -eq "exit") { break }
    Write-Host "thinking..." -ForegroundColor DarkGray
    if ($q -match '^\s*loadtest:\s*(.*)$') {
        & .\.venv\Scripts\python.exe ask.py --loadtest $Matches[1]
    } else {
        & .\.venv\Scripts\python.exe ask.py $q
    }
    Write-Host ""
}
