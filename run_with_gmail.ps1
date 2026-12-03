$ErrorActionPreference = "Stop"

$gmailAddress = Read-Host "Gmail address"
if ([string]::IsNullOrWhiteSpace($gmailAddress)) {
    throw "Gmail address is required."
}

$securePassword = Read-Host "Google App Password" -AsSecureString
$appPassword = [System.Net.NetworkCredential]::new("", $securePassword).Password
$appPassword = $appPassword -replace "\s", ""
if ([string]::IsNullOrWhiteSpace($appPassword)) {
    throw "Google App Password is required."
}

$env:EMS_SMTP_HOST = "smtp.gmail.com"
$env:EMS_SMTP_PORT = "587"
$env:EMS_SMTP_SECURITY = "starttls"
$env:EMS_SMTP_USER = $gmailAddress.Trim()
$env:EMS_SMTP_FROM = $gmailAddress.Trim()
$env:EMS_SMTP_PASSWORD = $appPassword
Remove-Variable appPassword, securePassword

try {
    Set-Location $PSScriptRoot
    & "$PSScriptRoot\.venv\Scripts\python.exe" "$PSScriptRoot\app.py"
}
finally {
    Remove-Item Env:EMS_SMTP_HOST -ErrorAction SilentlyContinue
    Remove-Item Env:EMS_SMTP_PORT -ErrorAction SilentlyContinue
    Remove-Item Env:EMS_SMTP_SECURITY -ErrorAction SilentlyContinue
    Remove-Item Env:EMS_SMTP_USER -ErrorAction SilentlyContinue
    Remove-Item Env:EMS_SMTP_FROM -ErrorAction SilentlyContinue
    Remove-Item Env:EMS_SMTP_PASSWORD -ErrorAction SilentlyContinue
}
