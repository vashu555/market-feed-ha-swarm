# Stores a Cloudflare Tunnel token as a Swarm secret. Run it yourself, once per tunnel:
#   powershell -ExecutionPolicy Bypass -File scripts\demo\set-tunnel-token.ps1                    # main tunnel  -> cf_tunnel_token
#   powershell -ExecutionPolicy Bypass -File scripts\demo\set-tunnel-token.ps1 -Tunnel mumbai     # per-VM tunnel -> cf_tunnel_token_mumbai
#   powershell -ExecutionPolicy Bypass -File scripts\demo\set-tunnel-token.ps1 -Tunnel hyderabad  # per-VM tunnel -> cf_tunnel_token_hyderabad
# The token is typed (or pasted) at a hidden prompt and sent over SSH on standard input, so it never
# shows on screen, in a file, in shell history or in a process list. Swarm keeps it encrypted.
param([ValidateSet("main", "mumbai", "hyderabad")][string]$Tunnel = "main")
. (Join-Path $PSScriptRoot "common.ps1")

$name = if ($Tunnel -eq "main") { "cf_tunnel_token" } else { "cf_tunnel_token_$Tunnel" }
Write-Host "Storing the token of the '$Tunnel' tunnel as Swarm secret $name" -ForegroundColor Cyan

$secure = Read-Host "Paste the tunnel token (or the whole 'cloudflared ... install <token>' command); it stays hidden" -AsSecureString
$plain = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure))
# Tokens are base64 JSON, so they start with "eyJ". Pull just the token out of a pasted install command.
$m = [regex]::Match($plain, 'eyJ[A-Za-z0-9+/=_-]{40,}')
$plain = $null
if (-not $m.Success) { Write-Host "That does not look like a tunnel token (it should start with eyJ). Nothing was changed." -ForegroundColor Red; exit 1 }

# Show only the start of the tunnel ID inside the token (not the secret part), so you can check in the
# Cloudflare dashboard that you pasted the token of the right tunnel.
try {
  $b64 = $m.Value.Replace('-', '+').Replace('_', '/'); while ($b64.Length % 4) { $b64 += '=' }
  $tid = ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b64)) | ConvertFrom-Json).t
  if ($tid) { Write-Host "This token belongs to the tunnel whose ID starts with $($tid.Substring(0, 8))" }
} catch { }

foreach ($n in $cfg.MUMBAI_NODE, $cfg.HYDERABAD_NODE) {      # any manager can create a secret
  $exists = On $n "sudo docker secret ls --format '{{.Name}}' | grep -qx $name && echo yes || echo no"
  if ($LASTEXITCODE -ne 0) { continue }
  if ($exists -eq "yes") {
    Write-Host "$name already exists. Secrets can't be changed: to rotate, see docs/CLOUDFLARE-TUNNEL.md." -ForegroundColor Yellow
    exit 1
  }
  $m.Value | & $ssh -o ConnectTimeout=10 -i $hosts[$n][0] $hosts[$n][1] "tr -d '\r\n' | sudo docker secret create $name - >/dev/null && echo created"
  if ($LASTEXITCODE -eq 0) { Write-Host "Swarm secret $name created (via $($hosts[$n][2]))." -ForegroundColor Green; exit 0 }
}
Write-Host "No manager accepted the secret. Nothing was changed." -ForegroundColor Red
exit 1
