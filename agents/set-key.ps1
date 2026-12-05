# Saves an API key into agents\.env (git-ignored) and makes that provider the one the agents use.
#   set-key.ps1                      OpenRouter
#   set-key.ps1 -Provider groq       Groq
# The key is typed hidden and never shown.
param([ValidateSet("openrouter", "groq")] [string]$Provider = "openrouter")
Set-Location $PSScriptRoot
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
$var = @{ openrouter = "OPENROUTER_API_KEY"; groq = "GROQ_API_KEY" }[$Provider]
$label = @{ openrouter = "OpenRouter"; groq = "Groq" }[$Provider]

$sec = Read-Host "Paste your $label API key (hidden), then press Enter" -AsSecureString
$key = [Runtime.InteropServices.Marshal]::PtrToStringBSTR([Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec))
if (-not $key.Trim()) { Write-Host "Nothing entered; .env unchanged."; return }

$lines = @(Get-Content .env)
if (-not ($lines -match "^$var=")) { $lines += "$var=" }
if (-not ($lines -match '^LAB_AGENT_PROVIDER=')) { $lines += "LAB_AGENT_PROVIDER=" }
$lines = $lines -replace "^$var=.*", "$var=$($key.Trim())" `
                -replace '^LAB_AGENT_PROVIDER=.*', "LAB_AGENT_PROVIDER=$Provider" `
                -replace '^LAB_AGENT_MODEL=.*', 'LAB_AGENT_MODEL='
[IO.File]::WriteAllLines((Join-Path $PSScriptRoot '.env'), $lines)
Remove-Variable key, sec

if (Select-String "^$var=.+" .env -Quiet) {
    Write-Host "`nSaved. The agents now use $label. Testing the lab-doctor agent..." -ForegroundColor Green
    & .\.venv\Scripts\python.exe ask.py "How is the lab right now? Answer in 3 lines."
    Write-Host "`nAsk more with:  .\ask.cmd `"your question`"   or run chat.ps1" -ForegroundColor Cyan
} else {
    Write-Host "The key was not saved." -ForegroundColor Red
}
