# Build the React SPA and embed it in the Go binary.
# Usage (from anywhere):  .\server\build.ps1
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot

Push-Location (Join-Path $root "web")
try {
    npm ci
    npm run build
} finally {
    Pop-Location
}

Push-Location $PSScriptRoot
try {
    New-Item -ItemType Directory -Force bin | Out-Null
    go build -o bin/brew.exe ./cmd/brew
} finally {
    Pop-Location
}

Write-Host "Built $PSScriptRoot\bin\brew.exe"
