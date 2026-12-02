<#
  Shipyap: what Windows runs for a shipyap://review link (the Review button on a notification):
  shipyap://review/<story id> opens that draft, shipyap://review the drafts list. Registered for
  the current user only by setup.ps1.

  Deliberately no param() block: everything Windows passes lands in $args, and anything other
  than exactly one well-formed link is refused. The config path comes from HKCU\Software\Shipyap,
  never from the link. A review page that still answers is reused; otherwise one starts in a new
  console window on a free port. This window is hidden, so a failure is shown as a notification
  and noted in %LOCALAPPDATA%\Shipyap\open-review.log.
#>
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'review-link.ps1')
exit (Invoke-ShipyapHandler -Arguments $args -ScriptsDirectory $PSScriptRoot)
