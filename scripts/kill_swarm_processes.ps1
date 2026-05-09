# Kill orphaned trading-swarm worker processes (daemon / discord / serve wrapper).
# Use after Ctrl+C left python -m swarm daemon running without the parent "serve" process.
# Requires PowerShell 5+.

$rx = 'python(\.exe)?[^\n]*-m\s+swarm\s+(daemon|discord|serve)'
Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object {
    $_.CommandLine -and ($_.CommandLine -match $rx)
} | ForEach-Object {
    Write-Host "Stopping PID $($_.ProcessId): $($_.CommandLine.Substring(0, [Math]::Min(120, $_.CommandLine.Length)))..."
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}
