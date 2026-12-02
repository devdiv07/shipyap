<# Offline tests: native command and browser opening are replaced by local stubs. #>
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'browser-launch.ps1')
$StartDirectory = (Get-Location).Path
$TestRoot = Join-Path ([IO.Path]::GetTempPath()) ('pros-wrapper-' + [guid]::NewGuid().ToString('N'))
[void](New-Item -ItemType Directory -Path $TestRoot)
$Config = Join-Path $TestRoot 'config with spaces.toml'
Set-Content -LiteralPath $Config -Value '# synthetic test only'
$script:Urls = @()
$script:Lines = @()
$script:Arguments = @()
$script:StartArguments = ''
$script:SessionAtOpen = $null
$SavedLocalAppData = $env:LOCALAPPDATA
$env:LOCALAPPDATA = $TestRoot  # session files go to the test directory only
function uv {
    $script:Arguments = @($args)
    $script:Lines | ForEach-Object { Write-Output $_ }
    $global:LASTEXITCODE = $script:Code
}
function Start-Process {
    param([string]$FilePath, [string]$ArgumentList)
    $script:Urls += $FilePath
    $script:StartArguments = $ArgumentList
    $script:SessionAtOpen = (Get-ChildItem -LiteralPath (Join-Path $TestRoot 'Shipyap') -Filter 'review-*.json' -ErrorAction SilentlyContinue | Select-Object -First 1)
}
function Require($Condition, $Reason) { if (-not $Condition) { throw $Reason } }
# The checks below report every failure at the end, not only the first.
$script:Failed = @()
function Check([string]$Name, [scriptblock]$Body) {
    try { & $Body } catch { $script:Failed += "${Name}: $($_.Exception.Message)" }
}
# A page on a free port that answers every request with $Reply ('' accepts and never answers).
function Start-FakePage([string]$Reply) {
    $Listener = New-Object Net.Sockets.TcpListener([Net.IPAddress]::Loopback, 0)
    $Listener.Start()
    $Worker = [powershell]::Create()
    $Seen = [Collections.ArrayList]::Synchronized((New-Object Collections.ArrayList))
    if ($Reply) {
        [void]$Worker.AddScript({
            param($Listener, $Reply, $Seen)
            while ($true) {
                $Client = $Listener.AcceptTcpClient()
                $Stream = $Client.GetStream()
                $Stream.ReadTimeout = 3000
                $Buffer = New-Object byte[] 8192
                $Text = ''
                # The whole request: the headers and the body may arrive apart.
                try {
                    while ($Text -notmatch '(?s)\r\n\r\nsecret=[A-Za-z0-9_-]{43}\z') {
                        $Read = $Stream.Read($Buffer, 0, 8192)
                        if ($Read -eq 0) { break }
                        $Text += [Text.Encoding]::ASCII.GetString($Buffer, 0, $Read)
                    }
                } catch { }
                [void]$Seen.Add($Text)
                $Bytes = [Text.Encoding]::ASCII.GetBytes($Reply.Replace('{port}', [string]$Listener.LocalEndpoint.Port))
                try { $Stream.Write($Bytes, 0, $Bytes.Length) } catch { }
                $Client.Close()
            }
        }).AddArgument($Listener).AddArgument($Reply).AddArgument($Seen)
        [void]$Worker.BeginInvoke()
    }
    return @{ Listener = $Listener; Worker = $Worker; Port = $Listener.LocalEndpoint.Port; Seen = $Seen; Page = "http://127.0.0.1:$($Listener.LocalEndpoint.Port)/" + ('p' * 43) + '/' }
}
function Stop-FakePage($Page) {
    $Page.Listener.Stop()
    if ($Page.Worker) { [void]$Page.Worker.BeginStop($null, $null) }
}
$Key = 'k' * 43
$Ticket = 't' * 43
$Granted = "HTTP/1.0 200 OK`r`nX-Shipyap-Page: pros_review_{port}`r`nContent-Length: 43`r`n`r`n$Ticket"
function Test-OwnerOnly([string]$Path) {
    $Acl = Get-Acl -LiteralPath $Path
    $Rules = @($Acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
    $Me = [Security.Principal.WindowsIdentity]::GetCurrent().User
    return $Acl.AreAccessRulesProtected -and $Rules.Count -eq 1 -and
        $Rules[0].IdentityReference -eq $Me -and $Rules[0].AccessControlType -eq 'Allow' -and
        ($Rules[0].FileSystemRights -band [Security.AccessControl.FileSystemRights]::FullControl) -eq [Security.AccessControl.FileSystemRights]::FullControl
}
try {
    $Url = 'http://127.0.0.1:1/' + ('p' * 43) + '/?token=' + ('a' * 43)  # nothing listens on port 1
    $Heading = 'Open this in your browser (Ctrl+click):'
    $script:Code = 0
    $script:Lines = @($Heading, $Url, $Heading, $Url)
    $Code = Invoke-ProsBrowser -Command demo
    Require ($Code -eq 0 -and $script:Urls.Count -eq 1 -and $script:Urls[0] -ceq $Url) 'Demo did not open exactly once'
    Require (($script:Arguments -join '|') -ceq 'run|--locked|--no-dev|pros|demo') 'Demo args changed'
    $script:Urls = @()
    $Code = Invoke-ProsBrowser -Command review -Config $Config -Port 0
    Require ($script:Arguments[6] -ceq (Resolve-Path -LiteralPath $Config).Path) 'Config path with spaces was split'
    Require ($script:Arguments[7] -ceq '--port' -and $script:Arguments[8] -ceq '0') 'Port lost'
    Require ((Get-Location).Path -ceq $StartDirectory) 'Working directory was not restored'
    foreach ($Bad in @('https://example.org', 'http://localhost:8765/?token=abc', $Url.Replace(':1/', ':65536/'), ('http://127.0.0.1:1/?token=' + ('a' * 43)), ($Url + '&next=https://example.org'))) {
        $script:Urls = @()
        $script:Lines = @($Heading, $Bad)
        [void](Invoke-ProsBrowser -Command demo)
        Require ($script:Urls.Count -eq 0) 'Untrusted output opened a browser'
    }
    $script:Lines = @('startup failed')
    $script:Code = 2
    Require ((Invoke-ProsBrowser -Command demo) -eq 2) 'Startup exit code lost'
    $script:Code = 0

    # --- each of these is reported on its own ------------------------------------------------
    $LinkSid = 'cd' * 32
    $LinkSession = Get-ShipyapSessionPath $Config
    function Get-ShipyapConfig { return $script:HandlerConfig }
    function Show-ShipyapToast([string]$Title, [string]$Text, [string]$Link) { $script:Toasts += "$Title|$Text|$Link" }
    $script:HandlerConfig = $Config
    $HandlerLog = Join-Path (Join-Path $TestRoot 'Shipyap') 'open-review.log'
    function Open-Link([object[]]$Arguments) {
        $script:Urls = @(); $script:Toasts = @(); $script:StartArguments = ''
        return (Invoke-ShipyapHandler -Arguments $Arguments -ScriptsDirectory $PSScriptRoot)
    }
    function Test-Reuse([string]$Reply) {
        $Page = Start-FakePage $Reply
        try {
            Write-ShipyapSession $LinkSession $PID $Page.Page $Key
            $Clock = [Diagnostics.Stopwatch]::StartNew()
            $Live = Get-LiveShipyapSession $LinkSession
            Require ($Clock.Elapsed.TotalSeconds -lt 10) 'The page check took too long'
            if ($null -ne $Live) { Require ($Live -ceq "$($Page.Page)?ticket=$Ticket") 'Not a ticket address' }
            return ($null -ne $Live)
        }
        finally { Stop-FakePage $Page; Remove-ShipyapSession $LinkSession $PID }
    }
    Check 'a page that answers is reused, one that never answers is not' {
        Require (Test-Reuse $Granted) 'A healthy page was not reused'
        Require (-not (Test-Reuse '')) 'A page that never answers was reused'
    }
    Check 'a page that refuses the key is not reused' {
        Require (-not (Test-Reuse "HTTP/1.0 403 Forbidden`r`nContent-Length: 0`r`n`r`n")) 'A refusing page was reused'
    }
    Check 'a page that names another port is not reused' {
        foreach ($Name in @('pros_review_1', 'pros_review_{port}1', 'pros_review_', 'PROS_REVIEW_{port}', 'x pros_review_{port}')) {
            Require (-not (Test-Reuse $Granted.Replace('pros_review_{port}', $Name))) "Reused: $Name"
        }
    }
    Check 'another program on the port is not reused' {
        Require (-not (Test-Reuse $Granted.Replace('200 OK', '303 See Other'))) 'A redirect was reused'
        Require (-not (Test-Reuse $Granted.Replace('200 OK', '201 Created'))) 'A 201 was reused'
        Require (-not (Test-Reuse "HTTP/1.0 200 OK`r`nContent-Length: 43`r`n`r`n$Ticket")) 'A page without its name was reused'
        Require (-not (Test-Reuse $Granted.Replace($Ticket, ('&' * 43)))) 'A malformed ticket was used'
        Require (-not (Test-Reuse $Granted.Replace("43`r`n`r`n$Ticket", "900`r`n`r`n" + ('t' * 900)))) 'A huge answer was used'
        Require (-not (Test-Reuse "garbage`r`n`r`n")) 'Garbage was reused'
    }
    Check 'the launcher opens a one-use ticket, not the printed link' {
        $Page = Start-FakePage $Granted
        $OldLines = $script:Lines
        try {
            $script:Urls = @(); $script:SessionAtOpen = $null
            $Printed = "$($Page.Page)?token=" + ('a' * 43)
            $script:Lines = @($Heading, $Printed)
            Require ((Invoke-ProsBrowser -Command review -Config $Config -Port 0 -Story $LinkSid) -eq 0) 'Review failed'
            Require ($script:Urls.Count -eq 1 -and $script:Urls[0] -ceq "$($Page.Page)?ticket=$Ticket&story=$LinkSid") 'The browser was not given the ticket'
            Require ($null -ne $script:SessionAtOpen -and -not (Test-Path -LiteralPath $LinkSession)) 'The session was not recorded, or was left behind'
            Require ($Page.Seen.Count -eq 2 -and $Page.Seen[0] -cmatch '^POST /p{43}/key ' -and $Page.Seen[0].EndsWith('secret=' + ('a' * 43)) -and $Page.Seen[1] -cmatch '^POST /p{43}/ticket ' -and $Page.Seen[1].EndsWith("secret=$Ticket")) 'Wrong requests'
        }
        finally { $script:Lines = $OldLines; Stop-FakePage $Page }
    }
    Check 'a taken 8765 with no session file leads to a free port' {
        Require ((Open-Link @("shipyap://review/$LinkSid")) -eq 0) 'The link was refused'
        Require ($script:StartArguments -cmatch ' -Port 0 ' -and $script:StartArguments.EndsWith(" -Story $LinkSid")) 'The new page was not given a free port'
    }
    Check 'the bare link opens the drafts list on a new page' {
        foreach ($Bare in @('shipyap://review', 'shipyap://review/')) {
            Require ((Open-Link @($Bare)) -eq 0) "Refused: $Bare"
            Require ($script:StartArguments -cmatch ' -Port 0$' -and $script:StartArguments -cnotmatch 'Story') "Wrong page for $Bare"
            Require ($script:Toasts.Count -eq 0) 'A working link showed an error'
        }
    }
    Check 'the bare link reuses a running page' {
        $Page = Start-FakePage $Granted
        try {
            Write-ShipyapSession $LinkSession $PID $Page.Page $Key
            Require ((Open-Link @('shipyap://review')) -eq 0 -and $script:Urls[0] -ceq "$($Page.Page)?ticket=$Ticket") 'The running page was not reused'
        }
        finally { Stop-FakePage $Page; Remove-ShipyapSession $LinkSession $PID }
    }
    Check 'malformed links are refused, shown and logged without their text' {
        foreach ($Bad in @('shipyap://review//', 'shipyap://reviews', 'SHIPYAP://review', "shipyap://review`n", 'shipyap://review?x=secrettext', 'shipyap://review/probe-secrettext')) {
            Require ((Open-Link @($Bad)) -eq 2) "Not refused: $Bad"
            Require ($script:Urls.Count -eq 0 -and $script:Toasts.Count -eq 1) "No error was shown for: $Bad"
        }
        $Log = Get-Content -LiteralPath $HandlerLog -Raw
        Require ($Log -match 'LINK_REFUSED' -and $Log -notmatch 'secrettext') 'The log is missing the refusal or quotes the link'
    }
    Check 'a missing config is shown and logged' {
        $script:HandlerConfig = Join-Path $TestRoot 'gone.toml'
        try { Require ((Open-Link @("shipyap://review/$LinkSid")) -eq 2 -and $script:Toasts.Count -eq 1) 'A missing config was silent' }
        finally { $script:HandlerConfig = $Config }
        Require ((Get-Content -LiteralPath $HandlerLog -Raw) -match 'CONFIG_MISSING') 'A missing config was not logged'
    }
    Check 'an exception is shown and logged without its text' {
        function Get-ShipyapConfig { throw 'secrettext http://127.0.0.1:1/?token=secrettext' }
        Require ((Open-Link @("shipyap://review/$LinkSid")) -eq 1 -and $script:Toasts.Count -eq 1) 'An exception was silent'
        Require (($script:Toasts -join '') -notmatch 'secrettext') 'The toast quotes the exception'
        $Log = Get-Content -LiteralPath $HandlerLog -Raw
        Require ($Log -match 'HANDLER_FAILED' -and $Log -notmatch 'secrettext') 'The log is missing the failure or quotes it'
    }
    Check 'the log has no token, is owner-only and capped' {
        $Page = Start-FakePage $Granted
        try {
            Write-ShipyapSession $LinkSession $PID $Page.Page $Key
            [void](Open-Link @("shipyap://review/$LinkSid"))
        }
        finally { Stop-FakePage $Page; Remove-ShipyapSession $LinkSession $PID }
        $Log = Get-Content -LiteralPath $HandlerLog -Raw
        Require ($Log -notmatch 'token|ticket|127\.0\.0\.1|kkkkkk|tttttt|pppppp' -and $Log -notmatch $LinkSid) 'The log holds a token, a URL or a whole id'
        Require ($Log -match "REUSED .*$($LinkSid.Substring(0, 12))") 'A reused page was not logged'
        Require (Test-OwnerOnly $HandlerLog) 'The log is not restricted to the current user'
        for ($i = 0; $i -lt 260; $i++) { Write-ShipyapLog 'LINK_REFUSED' '' }
        Require (@(Get-Content -LiteralPath $HandlerLog).Count -eq 200) 'The log is not capped'
        Require (Test-OwnerOnly $HandlerLog) 'The capped log lost its restriction'
    }
    Check 'a log that cannot be written never stops the link' {
        function Get-ShipyapLogPath { return (Join-Path $TestRoot 'no|such:path\x.log') }
        Require ((Open-Link @("shipyap://review/$LinkSid")) -eq 0) 'The log failure stopped the link'
    }
    Check 'the handler script itself runs the handler' {
        $Text = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'open-review.ps1') -Raw
        Require ($Text -match 'exit \(Invoke-ShipyapHandler -Arguments \$args -ScriptsDirectory \$PSScriptRoot\)') 'open-review.ps1 does not call the handler'
    }
    Check 'every timer toast goes through the linked toast' {
        $Text = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'run-and-notify.ps1') -Raw
        Require ($Text -match 'Show-ShipyapToast \$Parts\[0\] \$Parts\[1\] \$Parts\[2\]') 'A timer toast bypasses the shared toast'
        foreach ($Link in @('', 'shipyap://review')) {
            $Toast = [xml](New-ShipyapToastXml 'Shipyap needs you' 'x' $Link)
            Require ($Toast.toast.launch -ceq 'shipyap://review') 'A toast without a draft has no link'
        }
    }
    if ($script:Failed.Count) { $script:Failed | ForEach-Object { Write-Host "CHECK FAILED $_" }; throw "$($script:Failed.Count) review link check(s) failed" }
    Remove-Item -LiteralPath (Join-Path $TestRoot 'Shipyap') -Recurse -Force

    # --- review links: notification -> one draft, owner-only session file, reuse -------------
    $Sid = 'ab' * 32
    $Session = Get-ShipyapSessionPath $Config
    $script:Urls = @()
    $script:Lines = @($Heading, $Url)
    $script:SessionAtOpen = $null
    Require ((Invoke-ProsBrowser -Command review -Config $Config -Port 0 -Story $Sid) -eq 0) 'Review with a story failed'
    Require ($script:Urls.Count -eq 1 -and $script:Urls[0] -ceq "$Url&story=$Sid") 'Story link not opened'
    Require ($null -eq $script:SessionAtOpen) 'A page that gave no key was recorded'
    Require (-not (Test-Path -LiteralPath $Session)) 'Session file left behind after the page stopped'
    $script:Urls = @()
    Require ((Invoke-ProsBrowser -Command review -Config $Config -Port 0) -eq 0 -and $script:Urls[0] -ceq $Url) 'Plain review link changed'
    $Refused = $false
    try { [void](Invoke-ProsBrowser -Command review -Config $Config -Story 'not-a-story') } catch { $Refused = $true }
    Require $Refused 'A malformed -Story was accepted'

    # The token file: owner-only ACL from creation, inheritance off, removed only by its writer.
    Write-ShipyapSession $Session $PID $Url.Split('?')[0] $Key
    Require (Test-OwnerOnly $Session) 'Session file is not restricted to the current user'
    Require (Test-OwnerOnly (Split-Path -Parent $Session)) 'Session directory is not restricted to the current user'
    foreach ($Bad in @(@('https://example.org/', $Key), @($Url, $Key), @($Url.Split('?')[0], ''), @($Url.Split('?')[0], "$Key&x=1"))) {
        $Refused = $false
        try { Write-ShipyapSession $Session $PID $Bad[0] $Bad[1] } catch { $Refused = $true }
        Require $Refused 'An unexpected page or key was recorded'
    }
    Remove-ShipyapSession $Session ($PID + 1)
    Require (Test-Path -LiteralPath $Session) 'Another page removed this session file'

    # Reuse needs the recorded process alive AND the port listening; anything else is ignored.
    $Page = Start-FakePage $Granted
    try {
        $LivePage = $Page.Page
        $LiveUrl = "$LivePage`?ticket=$Ticket"
        Write-ShipyapSession $Session $PID $LivePage $Key
        Require ((Get-LiveShipyapSession $Session) -ceq $LiveUrl) 'A live page was not found'
        $script:Urls = @()
        Require ((Open-ShipyapLink -Arguments @("shipyap://review/$Sid") -Config $Config -ScriptsDirectory $PSScriptRoot) -eq 0) 'Live link refused'
        Require ($script:Urls.Count -eq 1 -and $script:Urls[0] -ceq "$LiveUrl&story=$Sid") 'The running page was not reused'
        Write-ShipyapSession $Session 2147483647 $LivePage $Key
        Require ($null -eq (Get-LiveShipyapSession $Session)) 'A dead process was treated as live'
        [IO.File]::WriteAllText($Session, '{"pid":' + $PID + ',"page":"http://evil.example/' + ('p' * 43) + '/","key":"' + $Key + '"}')
        Require ($null -eq (Get-LiveShipyapSession $Session)) 'A foreign URL was trusted'
        [IO.File]::WriteAllText($Session, 'not json')
        Require ($null -eq (Get-LiveShipyapSession $Session)) 'A malformed session file was trusted'
    }
    finally { Stop-FakePage $Page }
    Write-ShipyapSession $Session $PID $LivePage $Key
    Require ($null -eq (Get-LiveShipyapSession $Session)) 'A closed port was treated as live'
    Remove-ShipyapSession $Session $PID
    Require (-not (Test-Path -LiteralPath $Session)) 'The writer could not remove its session file'

    # No live page: a new console runs review.ps1 for that draft, the config quoted whole.
    $script:Urls = @()
    Require ((Open-ShipyapLink -Arguments @("shipyap://review/$Sid/") -Config $Config -ScriptsDirectory $PSScriptRoot) -eq 0) 'Fresh link refused'
    $ReviewScript = Join-Path $PSScriptRoot 'review.ps1'
    Require ($script:Urls[0] -ceq 'powershell.exe') 'No review console started'
    Require ($script:StartArguments -ceq "-NoProfile -NoExit -ExecutionPolicy Bypass -File `"$ReviewScript`" -Config `"$Config`" -Port 0 -Story $Sid") 'Review console arguments changed'

    # The handler takes one argument that is exactly one link; config comes from the registry.
    $BadLinks = @(
        @(), @("shipyap://review/$Sid", '-Config'), @("shipyap://review/$Sid", "shipyap://review/$Sid"),
        @("shipyap://review/$($Sid.ToUpper())"), @("shipyap://review/$($Sid.Substring(1))"),
        @("shipyap://review/$Sid" + 'a'), @("shipyap://review/$Sid`" -Config `"x"),
        @("shipyap://review/$Sid?x=1"), @("http://review/$Sid"), @("SHIPYAP://review/$Sid"),
        @("shipyap://review/../$Sid"), @("shipyap://review/$Sid//"), @("shipyap://review/$Sid`n")
    )
    foreach ($Bad in $BadLinks) {
        $script:Urls = @()
        Require ((Open-ShipyapLink -Arguments $Bad -Config $Config -ScriptsDirectory $PSScriptRoot) -eq 2 -and $script:Urls.Count -eq 0) "A bad link was followed: $($Bad -join ' ')"
    }
    foreach ($BadConfig in @('', (Join-Path $TestRoot 'missing.toml'), 'C:\a"b.toml', $TestRoot)) {
        Require ((Open-ShipyapLink -Arguments @("shipyap://review/$Sid") -Config $BadConfig -ScriptsDirectory $PSScriptRoot) -eq 2) "A bad config was used: $BadConfig"
    }

    # What setup.ps1 registers (checked as text; the registry is not touched here).
    $Command = Get-ShipyapProtocolCommand $PSScriptRoot
    $Handler = Join-Path $PSScriptRoot 'open-review.ps1'
    Require ($Command.StartsWith('"' + (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe') + '" ')) 'Handler does not use Windows PowerShell by full path'
    Require ($Command.EndsWith(" -File `"$Handler`" `"%1`"")) 'Handler must pass the link as one quoted argument, last'
    Require ($Command -cmatch ' -NoProfile ' -and $Command -cmatch ' -NonInteractive ') 'Handler flags changed'
    Require ($ShipyapClassKey -ceq 'HKCU:\Software\Classes\shipyap' -and $ShipyapConfigKey -ceq 'HKCU:\Software\Shipyap') 'Handler is not per-user'
    $Refused = $false
    try { [void](Get-ShipyapProtocolCommand 'C:\a"b') } catch { $Refused = $true }
    Require $Refused 'A quote in the repository path was accepted'
    $SetupText = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'setup.ps1') -Raw
    Require ($SetupText -match 'Register-ShipyapProtocol' -and $SetupText -match 'Unregister-ShipyapProtocol') 'setup.ps1 does not register and remove the handler'
    Require ($SetupText -notmatch 'HKLM|HKEY_LOCAL_MACHINE') 'setup.ps1 must not touch HKLM'

    # Toasts: text always escaped; only a valid link gets a click target and a Review button.
    $Toast = [xml](New-ShipyapToastXml 'Shipyap: 2 drafts <ready> & "set"' 'Body' "shipyap://review/$Sid")
    Require ($Toast.toast.visual.binding.text[0] -ceq 'Shipyap: 2 drafts <ready> & "set"') 'Toast title not preserved as text'
    Require ($Toast.toast.activationType -ceq 'protocol' -and $Toast.toast.launch -ceq "shipyap://review/$Sid") 'Toast click target missing'
    Require ($Toast.toast.actions.action.content -ceq 'Review' -and $Toast.toast.actions.action.arguments -ceq "shipyap://review/$Sid") 'Review button missing'
    foreach ($NoLink in @('', 'https://example.org', "shipyap://review/$Sid&x")) {
        $Plain = [xml](New-ShipyapToastXml 'Title' 'Text' $NoLink)
        Require ($Plain.toast.actions.action.arguments -ceq 'shipyap://review' -and $Plain.toast.launch -ceq 'shipyap://review' -and $Plain.toast.activationType -ceq 'protocol') "A toast without a draft link must open the drafts list: $NoLink"
    }
    Write-Host 'BROWSER_WRAPPER_CHECK: PASS (locked args, spaces, one open, URL validation, exit/cleanup, review links, owner-only session, handler)'
}
finally {
    $env:LOCALAPPDATA = $SavedLocalAppData
    # Only the checked, uniquely named test directory is removed.
    $Resolved = [IO.Path]::GetFullPath($TestRoot)
    $TempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
    if (-not $Resolved.StartsWith($TempRoot, [StringComparison]::OrdinalIgnoreCase) -or
        -not ([IO.Path]::GetFileName($Resolved)).StartsWith('pros-wrapper-')) { throw 'Unsafe cleanup target' }
    Remove-Item -LiteralPath $Resolved -Recurse -Force
}
# The deliberate startup-failure case leaves LASTEXITCODE nonzero. Only a fully successful
# harness reaches this point; an assertion/cleanup exception remains a failing script.
exit 0
