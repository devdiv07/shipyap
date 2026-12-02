<#
  Shipyap review links, shared by setup.ps1, run-and-notify.ps1, browser-launch.ps1 and
  open-review.ps1 (dot-source this file). Nothing here runs on load.

  - A toast for a ready draft carries shipyap://review/<64-hex story id>; every other toast carries
    shipyap://review (the drafts list). Its Review button opens that link, which Windows hands to
    open-review.ps1 through a per-user (HKCU) protocol handler.
  - The handler never takes a config, port or URL from the link: the config path comes from
    HKCU\Software\Shipyap, written by setup.ps1, and the link must be exactly one of those two.
  - While a review page runs, browser-launch.ps1 keeps a session file holding its address and the
    launcher's key, so a later click reuses that page after checking that it still answers (it does
    so even while it is busy). The key unlocks the page, so the file is created with an ACL that
    grants the current user alone, and is deleted when the page stops.
  - A browser is only ever given a one-use ticket, which the page exchanges for its session and
    redirects away from: nothing left in browser history opens the page again.
#>

# \z, not $: in .NET, $ also matches before a trailing newline.
$ShipyapLinkPattern = '^shipyap://review/([0-9a-f]{64})/?\z'
$ShipyapListLink = 'shipyap://review'
$ShipyapUrlPattern = '^(http://127\.0\.0\.1:([0-9]{1,5})/[A-Za-z0-9_-]{32,128}/)\?token=([A-Za-z0-9_-]{32,128})\z'
$ShipyapPagePattern = '^http://127\.0\.0\.1:([0-9]{1,5})/[A-Za-z0-9_-]{32,128}/\z'
$ShipyapSecretPattern = '^[A-Za-z0-9_-]{32,128}\z'
$ShipyapConfigKey = 'HKCU:\Software\Shipyap'
$ShipyapClassKey = 'HKCU:\Software\Classes\shipyap'

function Get-ShipyapStoryId([string]$Uri) {
    if ($Uri -cmatch $ShipyapLinkPattern) { return $Matches[1] }
    return $null
}

function Get-ShipyapProtocolCommand([string]$ScriptsDirectory) {
    $Handler = Join-Path $ScriptsDirectory 'open-review.ps1'
    if ($Handler.Contains('"')) { throw 'The repository path must not contain a double quote.' }
    $PowerShell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    # "%1" is the whole link as one argument; open-review.ps1 refuses anything else.
    return "`"$PowerShell`" -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$Handler`" `"%1`""
}

function Register-ShipyapProtocol([string]$Config, [string]$ScriptsDirectory) {
    if ($Config.Contains('"')) { throw 'The config path must not contain a double quote.' }
    $Command = Get-ShipyapProtocolCommand $ScriptsDirectory
    New-Item -Path $ShipyapConfigKey -Force | Out-Null
    Set-ItemProperty -LiteralPath $ShipyapConfigKey -Name 'Config' -Value $Config
    New-Item -Path "$ShipyapClassKey\shell\open\command" -Force | Out-Null
    Set-ItemProperty -LiteralPath $ShipyapClassKey -Name '(default)' -Value 'URL:Shipyap review link'
    Set-ItemProperty -LiteralPath $ShipyapClassKey -Name 'URL Protocol' -Value ''
    Set-ItemProperty -LiteralPath "$ShipyapClassKey\shell\open\command" -Name '(default)' -Value $Command
}

function Unregister-ShipyapProtocol {
    foreach ($Key in @($ShipyapClassKey, $ShipyapConfigKey)) {
        if (Test-Path -LiteralPath $Key) { Remove-Item -LiteralPath $Key -Recurse -Force }
    }
}

function Get-ShipyapSessionPath([string]$Config) {
    $Full = [IO.Path]::GetFullPath($Config).ToLowerInvariant()
    $Sha = [Security.Cryptography.SHA256]::Create()
    try { $Digest = $Sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($Full)) } finally { $Sha.Dispose() }
    $Name = 'review-' + (-join ($Digest[0..7] | ForEach-Object { $_.ToString('x2') })) + '.json'
    return Join-Path (Join-Path $env:LOCALAPPDATA 'Shipyap') $Name
}

function New-ShipyapOwnerOnlyRule {
    $Me = [Security.Principal.WindowsIdentity]::GetCurrent().User
    return New-Object Security.AccessControl.FileSystemAccessRule($Me, 'FullControl', 'Allow')
}

function Test-ShipyapListLink([string]$Uri) { return $Uri -cmatch '^shipyap://review/?\z' }

function New-ShipyapDirectory([string]$Path) {
    $Directory = Split-Path -Parent $Path
    if (-not (Test-Path -LiteralPath $Directory -PathType Container)) {
        $DirectorySecurity = New-Object Security.AccessControl.DirectorySecurity
        $DirectorySecurity.SetAccessRuleProtection($true, $false)
        $Me = [Security.Principal.WindowsIdentity]::GetCurrent().User
        $DirectorySecurity.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule(
            $Me, 'FullControl', 'ContainerInherit, ObjectInherit', 'None', 'Allow')))
        [void][IO.Directory]::CreateDirectory($Directory, $DirectorySecurity)
    }
}

function Write-ShipyapFile([string]$Path, [string]$Text) {
    New-ShipyapDirectory $Path
    if (Test-Path -LiteralPath $Path) { Remove-Item -LiteralPath $Path -Force }
    # The ACL is part of creation, so the content is never in a file anyone else can read:
    # inheritance off, one rule (current user, full control).
    $Security = New-Object Security.AccessControl.FileSecurity
    $Security.SetAccessRuleProtection($true, $false)
    $Security.AddAccessRule((New-ShipyapOwnerOnlyRule))
    $Bytes = (New-Object Text.UTF8Encoding($false)).GetBytes($Text)
    $Stream = New-Object IO.FileStream($Path, [IO.FileMode]::CreateNew,
        [Security.AccessControl.FileSystemRights]::Write, [IO.FileShare]::None, 4096,
        [IO.FileOptions]::None, $Security)
    try { $Stream.Write($Bytes, 0, $Bytes.Length) } finally { $Stream.Dispose() }
}

function Write-ShipyapSession([string]$Path, [int]$ProcessId, [string]$Page, [string]$Key) {
    if ($Page -cnotmatch $ShipyapPagePattern -or $Key -cnotmatch $ShipyapSecretPattern) {
        throw 'Refusing to record an unexpected review page.'
    }
    Write-ShipyapFile $Path (ConvertTo-Json -Compress -InputObject ([ordered]@{ pid = $ProcessId; page = $Page; key = $Key }))
}

function Remove-ShipyapSession([string]$Path, [int]$ProcessId) {
    # Only the page that wrote the file removes it; a newer page's file is left alone.
    try {
        $Session = Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json
        if ([int]$Session.pid -eq $ProcessId) { Remove-Item -LiteralPath $Path -Force }
    }
    catch { }
}

function Request-ShipyapGrant([string]$Page, [string]$Name, [string]$Secret) {
    # 'key' (for the printed link's token) or 'ticket' (for the key); $null when refused. Also the
    # health check: a listening port is not enough (the page may be stuck, or another program may
    # have the port). The page must answer within 3 seconds, naming this very port; it does so
    # without waiting for an action in progress. Nothing here is ever shown or logged.
    if ($Page -cnotmatch $ShipyapPagePattern) { return $null }
    $Port = $Matches[1]
    try {
        $Request = [Net.WebRequest]::Create("$Page$Name")
        $Request.Method = 'POST'
        $Request.ContentType = 'application/x-www-form-urlencoded'
        $Request.ServicePoint.Expect100Continue = $false
        $Request.AllowAutoRedirect = $false
        $Request.Proxy = $null
        $Request.KeepAlive = $false
        $Request.Timeout = 3000
        $Request.ReadWriteTimeout = 3000
        $Bytes = [Text.Encoding]::ASCII.GetBytes("secret=$Secret")
        $Request.ContentLength = $Bytes.Length
        $Out = $Request.GetRequestStream()
        try { $Out.Write($Bytes, 0, $Bytes.Length) } finally { $Out.Close() }
        $Response = $Request.GetResponse()
        try {
            if ([int]$Response.StatusCode -ne 200) { return $null }
            if ([string]$Response.Headers['X-Shipyap-Page'] -cne "pros_review_$Port") { return $null }
            if ($Response.ContentLength -lt 32 -or $Response.ContentLength -gt 128) { return $null }
            $Reader = New-Object IO.StreamReader($Response.GetResponseStream(), [Text.Encoding]::ASCII)
            $Value = $Reader.ReadToEnd()
            if ($Value -cnotmatch $ShipyapSecretPattern) { return $null }
            return $Value
        }
        finally { $Response.Close() }
    }
    catch { return $null }
}

function Get-ShipyapTicketUrl([string]$Page, [string]$Key) {
    $Ticket = Request-ShipyapGrant $Page 'ticket' $Key
    if (-not $Ticket) { return $null }
    return "$Page`?ticket=$Ticket"
}

function Get-LiveShipyapSession([string]$Path) {
    # A one-use sign-in URL of a review page that is running now, or $null. A stale, foreign or
    # malformed file is ignored (and a page that died or hangs is noticed).
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
    try { $Session = Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json }
    catch { return $null }
    $Page = [string]$Session.page
    $Key = [string]$Session.key
    if ($Key -cnotmatch $ShipyapSecretPattern -or $Page -cnotmatch $ShipyapPagePattern) { return $null }
    $Port = [int]$Matches[1]
    if ($Port -lt 1 -or $Port -gt 65535 -or -not ($Session.pid -is [int] -or $Session.pid -is [long])) {
        return $null
    }
    $Process = Get-Process -Id ([int]$Session.pid) -ErrorAction SilentlyContinue
    if ($null -eq $Process -or $Process.ProcessName -notin @('powershell', 'pwsh')) { return $null }
    return Get-ShipyapTicketUrl $Page $Key
}

function Open-ShipyapLink([object[]]$Arguments, [string]$Config, [string]$ScriptsDirectory) {
    # Exit code for open-review.ps1: 0 opened, 2 refused. Exactly one argument: one story id, or
    # the drafts list. $script:ShipyapOutcome is the fixed code the handler logs.
    $script:ShipyapOutcome = 'LINK_REFUSED'
    if ($Arguments.Count -ne 1) { return 2 }
    $Story = Get-ShipyapStoryId ([string]$Arguments[0])
    if (-not $Story -and -not (Test-ShipyapListLink ([string]$Arguments[0]))) { return 2 }
    $script:ShipyapOutcome = 'CONFIG_MISSING'
    if (-not $Config -or $Config.Contains('"') -or -not (Test-Path -LiteralPath $Config -PathType Leaf)) {
        return 2
    }
    $Url = Get-LiveShipyapSession (Get-ShipyapSessionPath $Config)
    if ($Url) {
        $script:ShipyapOutcome = 'REUSED'
        if ($Story) { $Url = "$Url&story=$Story" }
        Start-Process -FilePath $Url
        return 0
    }
    $script:ShipyapOutcome = 'STARTED'
    $Review = Join-Path $ScriptsDirectory 'review.ps1'
    # A visible console: the page runs there until Ctrl+C, and any startup error stays readable.
    # Port 0: any free port, so a page that is running elsewhere is never in the way.
    $Line = "-NoProfile -NoExit -ExecutionPolicy Bypass -File `"$Review`" -Config `"$Config`" -Port 0"
    if ($Story) { $Line += " -Story $Story" }
    Start-Process -FilePath 'powershell.exe' -ArgumentList $Line
    return 0
}

function Get-ShipyapConfig {
    try { return [string](Get-ItemProperty -LiteralPath $ShipyapConfigKey -Name 'Config' -ErrorAction Stop).Config }
    catch { return '' }
}

function Get-ShipyapLogPath { return Join-Path (Join-Path $env:LOCALAPPDATA 'Shipyap') 'open-review.log' }

function Write-ShipyapLog([string]$Code, [string]$Story) {
    # Time, fixed code, the start of the story id: never the link, a URL, a token or error text.
    # The newest 200 lines are kept. Best effort: a log failure never stops the link.
    try {
        $Short = '-'
        if ($Story) { $Short = $Story.Substring(0, 12) }
        $Path = Get-ShipyapLogPath
        $Lines = @()
        if (Test-Path -LiteralPath $Path -PathType Leaf) { $Lines = @(Get-Content -LiteralPath $Path -Encoding UTF8) }
        $Now = [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ')
        $Lines = @(@($Lines) + "$Now $Code $Short" | Select-Object -Last 200)
        Write-ShipyapFile $Path (($Lines -join "`n") + "`n")
    }
    catch { }
}

function Invoke-ShipyapHandler([object[]]$Arguments, [string]$ScriptsDirectory) {
    # What open-review.ps1 runs. It is hidden, so every failure is shown as a notification.
    $Code = 1
    $Story = $null
    try {
        if ($Arguments.Count -eq 1) { $Story = Get-ShipyapStoryId ([string]$Arguments[0]) }
        $script:ShipyapOutcome = 'HANDLER_FAILED'
        $Code = Open-ShipyapLink -Arguments $Arguments -Config (Get-ShipyapConfig) -ScriptsDirectory $ScriptsDirectory
    }
    catch {
        $Code = 1
        $script:ShipyapOutcome = 'HANDLER_FAILED'
    }
    Write-ShipyapLog $script:ShipyapOutcome $Story
    if ($Code -ne 0) {
        $Text = switch ($script:ShipyapOutcome) {
            'LINK_REFUSED' { 'That link is not a Shipyap link.' }
            'CONFIG_MISSING' { 'Your pros.toml was not found. Run scripts\setup.ps1 again.' }
            default { 'Run scripts\review.ps1 by hand to see why.' }
        }
        try { Show-ShipyapToast 'Shipyap could not open the review page' $Text '' } catch { }
    }
    return $Code
}

function Show-ShipyapToast([string]$Title, [string]$Text, [string]$Link) {
    [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
    [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null
    $AppId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
    $Xml = New-Object Windows.Data.Xml.Dom.XmlDocument
    $Xml.LoadXml((New-ShipyapToastXml $Title $Text $Link))
    $Toast = [Windows.UI.Notifications.ToastNotification]::new($Xml)
    [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($AppId).Show($Toast)
}

function New-ShipyapToastXml([string]$Title, [string]$Text, [string]$Link) {
    # ToastGeneric text is set through the DOM, so it is always escaped. A toast without a valid
    # draft link opens the drafts list, so no Shipyap notification does nothing when clicked.
    $Doc = New-Object Xml.XmlDocument
    $Toast = $Doc.AppendChild($Doc.CreateElement('toast'))
    $Binding = $Toast.AppendChild($Doc.CreateElement('visual')).AppendChild($Doc.CreateElement('binding'))
    $Binding.SetAttribute('template', 'ToastGeneric')
    foreach ($Value in @($Title, $Text)) {
        [void]$Binding.AppendChild($Doc.CreateElement('text')).AppendChild($Doc.CreateTextNode($Value))
    }
    if (-not (Get-ShipyapStoryId $Link)) { $Link = $ShipyapListLink }
    $Toast.SetAttribute('activationType', 'protocol')
    $Toast.SetAttribute('launch', $Link)
    $Action = $Toast.AppendChild($Doc.CreateElement('actions')).AppendChild($Doc.CreateElement('action'))
    $Action.SetAttribute('content', 'Review')
    $Action.SetAttribute('activationType', 'protocol')
    $Action.SetAttribute('arguments', $Link)
    return $Doc.OuterXml
}
