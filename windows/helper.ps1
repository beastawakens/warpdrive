# The Windows half of windows/install.sh: builds the lid helper, starts it at sign-in and takes it away again.
# Needs no admin rights. Windows PowerShell 5.1, ASCII only. Actions:
#   show                          print what the lid does now, or fail when a group policy sets it
#   install DISTRO USER SCRIPT    build, and register the task that runs SCRIPT in DISTRO as USER
#   files                         build only; a running helper carries on with the old program until restart
#   restart                       stop the helper, start it and check that it runs
#   status                        key=value lines for warpdrive doctor
#   notify BASE64                 show a notification (UTF-8 text)
#   uninstall                     stop the helper, put the lid setting back and remove everything
param([string]$Action, [string]$Distro, [string]$User, [string]$Script)
$ErrorActionPreference = 'Stop'
$dir = Join-Path $env:LOCALAPPDATA 'warpdrive'
$exe = Join-Path $dir 'WarpDriveLid.exe'
$saved = Join-Path $dir 'lid-action.txt'
$task = "WarpDrive lid ($env:USERNAME)"   # task names are shared by every user of the machine
$setting = '5ca83367-6e45-459f-a27b-476b1d01c936'
$names = 'do nothing', 'sleep', 'hibernate', 'shut down'

function Get-LidAction {
    # /qh: the lid setting can be hidden, and /q leaves hidden ones out. The words are translated; the last two numbers
    # are always plugged in, then on battery.
    $n = [regex]::Matches((powercfg.exe /qh SCHEME_CURRENT SUB_BUTTONS $setting | Out-String), '0x([0-9a-fA-F]{8})')
    if ($n.Count -lt 2) { return $null }
    $n[$n.Count - 2], $n[$n.Count - 1] | ForEach-Object { [Convert]::ToInt32($_.Groups[1].Value, 16) }
}

function Test-Policy { Test-Path "HKLM:\SOFTWARE\Policies\Microsoft\Power\PowerSettings\$setting" }

# Path is empty for another Windows user's process.
function Get-Helper { Get-Process -Name 'WarpDriveLid*' -ErrorAction SilentlyContinue | Where-Object Path }

function Build-Helper {
    New-Item -ItemType Directory -Force $dir | Out-Null
    $new = Join-Path $dir 'new.exe'
    Remove-Item $new -ErrorAction SilentlyContinue
    # Windows PowerShell builds this with the C# compiler of the .NET Framework, so nothing needs installing.
    Add-Type -LiteralPath (Join-Path $PSScriptRoot 'LidMachine.cs'), (Join-Path $PSScriptRoot 'WarpDriveLid.cs') `
        -ReferencedAssemblies System.Windows.Forms, System.Drawing -OutputAssembly $new -OutputType WindowsApplication
    # Windows does not let a running program be replaced, but does let it be renamed.
    if (Test-Path $exe) {
        Get-ChildItem $dir -Filter 'WarpDriveLid.*.old' | Remove-Item -ErrorAction SilentlyContinue
        Rename-Item $exe ('WarpDriveLid.{0}.old' -f [Guid]::NewGuid().ToString('N'))
    }
    Rename-Item $new 'WarpDriveLid.exe'
    Copy-Item -LiteralPath $PSCommandPath (Join-Path $dir 'helper.ps1')
}

function Stop-Helper {
    if (Get-Helper) {
        try { [void][Threading.EventWaitHandle]::OpenExisting('Global\WarpDriveLid.stop').Set() }
        catch { Write-Verbose "$_" }
        Get-Helper | Wait-Process -Timeout 10 -ErrorAction SilentlyContinue
        Get-Helper | Stop-Process -Force
    }
    # It puts the setting back itself when it stops; this is for one that was killed.
    if ((Test-Path $saved) -and (Test-Path $exe)) { Start-Process $exe '--restore' -Wait }
}

switch ($Action) {
    'show' {
        if (Test-Policy) { throw 'a group policy sets what the lid does here, so warpdrive cannot change it' }
        $now = Get-LidAction
        if ($null -eq $now) { throw 'Windows has no lid setting on this computer' }
        if (Test-Path $saved) { $now = (Get-Content $saved).Split(' ')[1, 2] }
        'plugged in: {0}; on battery: {1}' -f $names[$now[0]], $names[$now[1]]
    }
    'install' {
        Build-Helper
        # No byte order mark, which Set-Content -Encoding UTF8 would add.
        [IO.File]::WriteAllLines((Join-Path $dir 'target.txt'), [string[]]($Distro, $User, $Script))
        # Every minute, and ignored while the helper runs: this starts it at sign-in, and again soon after it dies.
        # A sign-in trigger would do only the first.
        $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 1)
        $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
            -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -Priority 5
        $me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
        $who = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive
        Register-ScheduledTask -TaskName $task -Action (New-ScheduledTaskAction -Execute $exe) -Trigger $trigger `
            -Settings $settings -Principal $who -Force | Out-Null
    }
    'files' {
        if (Test-Path $exe) { Build-Helper } else { 'the lid helper is not installed, so there is nothing to update' }
    }
    'restart' {
        if (-not (Test-Path $exe)) { return }
        Stop-Helper
        # Again and again: the scheduler ignores a start until it has seen the old helper end.
        for ($i = 0; $i -lt 10 -and -not (Get-Helper); $i++) {
            Start-ScheduledTask -TaskName $task
            Start-Sleep -Seconds 1
        }
        Start-Sleep -Seconds 1   # one that fails at once is gone by now
        if (-not (Get-Helper)) { throw "the lid helper did not start; see $(Join-Path $dir 'lid.log')" }
    }
    'status' {
        $now = Get-LidAction
        'installed={0}' -f [int](Test-Path $exe)
        'running={0}' -f [int][bool](Get-Helper)
        'task={0}' -f [int][bool](Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue)
        'policy={0}' -f [int](Test-Policy)
        'holding={0}' -f [int](Test-Path $saved)
        'lid={0}' -f ($now -join ',')
    }
    'notify' {
        [void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
        $text = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($Distro))
        $xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent('ToastText02')
        $line = $xml.GetElementsByTagName('text')
        [void]$line.Item(0).AppendChild($xml.CreateTextNode('warpdrive'))
        [void]$line.Item(1).AppendChild($xml.CreateTextNode($text))
        # Windows shows a notification only for an app it knows, and it knows PowerShell.
        $app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
        [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show(
            [Windows.UI.Notifications.ToastNotification]::new($xml))
    }
    'uninstall' {
        # The task first, or it would start the helper again.
        if (Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $task -Confirm:$false
        }
        Stop-Helper
        if (Test-Path $saved) { throw "could not put the lid setting back; set it in Windows, then delete $dir" }
        if (Test-Path $dir) { Remove-Item -Recurse -Force $dir }
    }
    default { throw "no such action: $Action" }
}
