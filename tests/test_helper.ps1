# Tests windows/helper.ps1 and the program it builds, for real, on a Windows machine you can throw away: it changes the
# lid setting, adds a scheduled task and removes both. ci.yml runs it with Windows PowerShell 5.1.
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot
$dir = Join-Path $env:LOCALAPPDATA 'warpdrive'
$lid = '5ca83367-6e45-459f-a27b-476b1d01c936'

function Assert-Equal($what, $got, $want) {
    if ("$got" -ne "$want") { throw "${what}: wanted '$want', got '$got'" }
    "ok    $what"
}
function Invoke-Helper {
    $out = powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root 'windows\helper.ps1') @args
    if ($LASTEXITCODE -ne 0) { throw "helper.ps1 $args failed: $out" }
    $out
}
# In a process of its own, so this one never locks the program.
function Invoke-Program($code) {
    $load = "`$ErrorActionPreference = 'Stop'; [void][Reflection.Assembly]::LoadFile('$dir\WarpDriveLid.exe')"
    $out = powershell.exe -NoProfile -Command "$load; $code"
    if ($LASTEXITCODE -ne 0) { throw "$code failed: $out" }
    $out
}
function Set-Lid($ac, $dc) {
    powercfg.exe /setacvalueindex SCHEME_CURRENT SUB_BUTTONS $lid $ac
    powercfg.exe /setdcvalueindex SCHEME_CURRENT SUB_BUTTONS $lid $dc
    powercfg.exe /setactive SCHEME_CURRENT
}
function Get-Status($key) { (Invoke-Helper status | Where-Object { $_ -like "$key=*" }) -replace '^.*=' }

$test = Join-Path $env:TEMP 'LidMachineTest.exe'
Add-Type -LiteralPath (Join-Path $root 'windows\LidMachine.cs'), (Join-Path $PSScriptRoot 'LidMachineTest.cs') `
    -OutputAssembly $test -OutputType ConsoleApplication
& $test
Assert-Equal 'the state machine passes its tests' $LASTEXITCODE 0

Set-Lid 1 2
Assert-Equal 'show names the setting' (Invoke-Helper show) 'plugged in: sleep; on battery: hibernate'
Invoke-Helper install 'My Distro' me /home/me/lid.sh
Assert-Equal 'target' ((Get-Content "$dir\target.txt") -join '|') 'My Distro|me|/home/me/lid.sh'
$task = Get-ScheduledTask -TaskName "WarpDrive lid ($env:USERNAME)"
Assert-Equal 'the task runs every minute' $task.Triggers[0].Repetition.Interval 'PT1M'
Assert-Equal 'with no end' $task.Triggers[0].Repetition.Duration ''
$set = $task.Settings
Assert-Equal 'on battery too' "$($set.DisallowStartIfOnBatteries) $($set.StopIfGoingOnBatteries)" 'False False'
Assert-Equal 'with no time limit' $task.Settings.ExecutionTimeLimit 'PT0S'
# Not the scheduler's copy: a runner may have nobody signed in for it to run as.
$task | Disable-ScheduledTask | Out-Null

Invoke-Program '[LidAction]::Hold()'
Assert-Equal 'held: Windows does nothing' (Get-Status lid) '0,0'
Assert-Equal 'held: show still names the user''s own' (Invoke-Helper show) 'plugged in: sleep; on battery: hibernate'
Invoke-Program '[LidAction]::Hold()'
Assert-Equal 'held twice keeps the user''s own' ((Get-Content "$dir\lid-action.txt").Split(' ')[1, 2] -join ',') '1,2'
Set-Lid 3 0
Invoke-Program '[LidAction]::Hold()'
Assert-Equal 'a new choice is taken over' ((Get-Content "$dir\lid-action.txt").Split(' ')[1, 2] -join ',') '3,2'
Start-Process "$dir\WarpDriveLid.exe" '--restore' -Wait
Assert-Equal 'restored' (Get-Status lid) '3,2'
Assert-Equal 'and let go' (Get-Status holding) 0
Assert-Equal 'may suspend' (Invoke-Program '[Machine]::AllowSuspend()') True
"displays: external = $(Invoke-Program '[Machine]::ExternalDisplay()')"

Set-Lid 1 2
Invoke-Program '[LidAction]::Hold()'
Start-Process "$dir\WarpDriveLid.exe"
Start-Sleep -Seconds 3
Assert-Equal 'the helper runs' (Get-Status running) 1
Invoke-Helper files
Assert-Equal 'and carries on through an update' (Get-Status running) 1
Invoke-Helper uninstall
Assert-Equal 'uninstall: files gone' (Test-Path $dir) False
Assert-Equal 'uninstall: helper gone' @(Get-Process 'WarpDriveLid*' -ErrorAction SilentlyContinue).Count 0
Assert-Equal 'uninstall: task gone' @(Get-ScheduledTask 'WarpDrive lid*').Count 0
Assert-Equal 'uninstall: the lid setting is back' (Invoke-Helper show) 'plugged in: sleep; on battery: hibernate'
'all passed'
