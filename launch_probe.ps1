param(
    [Parameter(Mandatory = $true)][int[]]$Seeds,
    [Parameter(Mandatory = $true)][string]$Out,
    [Parameter(Mandatory = $true)][string]$Ckpt1,
    [string]$Ckpt2 = '',
    [Parameter(Mandatory = $true)][string[]]$Modes,
    [Parameter(Mandatory = $true)][string[]]$Layouts
)
$ErrorActionPreference = 'Stop'
Set-Location D:\code\zhanguo-rl
New-Item -ItemType Directory -Force $Out | Out-Null
$procs = @()
for ($i = 0; $i -lt $Seeds.Count; $i++) {
    $argv = @('-u', 'probe_mixed.py', '--checkpoint', $Ckpt1)
    if ($Ckpt2 -ne '') { $argv += @('--checkpoint2', $Ckpt2) }
    $argv += @('--layout', $Layouts[$i], '--seeds', $Seeds[$i], '--mode', $Modes[$i],
        '--turns', '120', '--out', $Out, '--workers', '1')
    $procs += Start-Process -FilePath ".\.venv\Scripts\python.exe" -ArgumentList $argv `
        -RedirectStandardOutput "$Out\run-$($Seeds[$i]).log" `
        -RedirectStandardError "$Out\run-$($Seeds[$i]).err" -PassThru -NoNewWindow
}
Write-Host "launched $($procs.Count) worlds into $Out"
$procs | Wait-Process -Timeout 4800
Write-Host 'BATCH DONE'
