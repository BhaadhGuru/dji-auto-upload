# Export iPhone media, verify, and delete originals
# -----------------------------------------------------
# This script is self‑contained and writes a log file *as soon as it starts*,
# so you always have a log even if something goes wrong early.
#
# Usage (run from PowerShell or double‑click the accompanying .bat file):
#   powershell -NoProfile -ExecutionPolicy Bypass -File "...\iphone_export.ps1" -DestRoot "D:\iPhone\Export"
#
# Parameters:
#   -DestRoot : Root folder where media will be placed. Sub‑folders are created per date (yyyy‑mm‑dd).
#   -LogPath  : Where the run log is written. By default it goes to your Desktop so you can see it immediately.
# -----------------------------------------------------

[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)]
    [string]$DestRoot = 'D:\iPhone\Export',
    [string]$LogPath  = "$env:USERPROFILE\Desktop\iPhoneExport.log"
)

# -----------------------------------------------------------------
# Helper to compute SHA‑256 (used for verification)
function Get-FileHash256([string]$Path) {
    (Get-FileHash -Algorithm SHA256 -Path $Path -ErrorAction Stop).Hash
}

# -----------------------------------------------------------------
# Write an *early* log entry – this file now exists even if the script aborts later.
$earlyLog = @(
    "=== iPhone Export started $(Get-Date -Format o) ===",
    "Attempting to locate iPhone device…"
)
# Ensure the folder for the log exists
$logFolder = Split-Path $LogPath -Parent
if (-not (Test-Path $logFolder)) { New-Item -ItemType Directory -Path $logFolder | Out-Null }
[IO.File]::WriteAllLines($LogPath, $earlyLog)

# -----------------------------------------------------------------
# 1️⃣ Find the iPhone device via the Shell COM API
$shell = New-Object -ComObject Shell.Application
$iphone = $shell.Namespace(0).Items() |
          Where-Object { $_.Name -match 'iPhone|Apple iPhone' } |
          Select-Object -First 1

if (-not $iphone) {
    Add-Content $LogPath 'ERROR: iPhone not detected – unlock it and tap "Trust this computer".'
    Write-Error "iPhone not detected – unlock it and tap \"Trust this computer\"."
    exit 1
}
Add-Content $LogPath "Device found: $($iphone.Name)"

# -----------------------------------------------------------------
# 2️⃣ Build a flat list of media objects (photos & videos)
$mediaExt = '.JPG','.HEIC','.HEIF','.MOV','.MP4'   # add more extensions if needed
$files = @()
$dcimItem = $shell.Namespace($iphone.Path).ParseName('Internal Storage\DCIM')
if (-not $dcimItem) {
    Add-Content $LogPath "ERROR: Cannot locate DCIM folder on the iPhone."
    Write-Error "Cannot locate DCIM folder on the iPhone."
    exit 1
}
$folders = $shell.Namespace($dcimItem.Path).Items()
foreach ($folder in $folders) {
    $sub = $shell.Namespace($folder.Path)
    foreach ($item in $sub.Items()) {
        if ($mediaExt -contains $item.Extension.ToUpper()) {
            $dateTaken = (Get-Date $item.ModifyDate).ToString('yyyy-MM-dd')
            $files += [pscustomobject]@{
                SourceItem = $item
                SourcePath = $item.Path
                Name       = $item.Name
                Size       = $item.Size
                DateTaken  = $dateTaken
            }
        }
    }
}
Add-Content $LogPath "Files discovered: $($files.Count)"
if ($files.Count -eq 0) {
    Add-Content $LogPath "No media found – exiting."
    Write-Host "No photos / videos found on the iPhone."
    exit 0
}

# -----------------------------------------------------------------
# 3️⃣ Copy each file silently to the destination (date‑based subfolders)
$copyMap = @{}
$copied = 0
Write-Host "Copying $($files.Count) items…"
foreach ($f in $files) {
    $targetDir = Join-Path $DestRoot $f.DateTaken
    if (-not (Test-Path $targetDir)) { New-Item -ItemType Directory -Path $targetDir | Out-Null }
    $destPath = Join-Path $targetDir $f.Name
    # 0x10 = No UI prompts, 0x4 = respond "yes" to any overwrite (won't happen here)
    $shell.Namespace($targetDir).CopyHere($f.SourceItem, 0x10)
    $copyMap[$f.SourcePath] = $destPath
    $copied++
    if ($copied % 200 -eq 0) { Write-Host "... $copied copied" }
}
Start-Sleep -Seconds 2   # ensure Windows flushes the writes
Add-Content $LogPath "Copy phase completed – $copied files copied."

# -----------------------------------------------------------------
# 4️⃣ Verify each file (size + SHA‑256)
$verifyErrors = @()
Write-Host "Verifying $($copyMap.Count) files…"
foreach ($kvp in $copyMap.GetEnumerator()) {
    $src = $kvp.Key
    $dst = $kvp.Value
    try {
        $srcInfo = Get-Item $src -ErrorAction Stop
        $dstInfo = Get-Item $dst -ErrorAction Stop
        if ($srcInfo.Length -ne $dstInfo.Length) {
            $verifyErrors += "SIZE mismatch: $src -> $dst"
            continue
        }
        $srcHash = Get-FileHash256 $src
        $dstHash = Get-FileHash256 $dst
        if ($srcHash -ne $dstHash) {
            $verifyErrors += "HASH mismatch: $src -> $dst"
        }
    } catch {
        $verifyErrors += "VERIFICATION error on $src -> $dst : $($_.Exception.Message)"
    }
}
Add-Content $LogPath "Verification completed – errors: $($verifyErrors.Count)"

# -----------------------------------------------------------------
# 5️⃣ Delete originals only if EVERY verification succeeded
if ($verifyErrors.Count -eq 0) {
    Write-Host "All files verified – deleting originals from iPhone…"
    Add-Content $LogPath "All files verified – proceeding with deletion."
    foreach ($srcPath in $copyMap.Keys) {
        try {
            Remove-Item -LiteralPath $srcPath -Force -ErrorAction Stop
        } catch {
            $verifyErrors += "DELETE failed for $srcPath : $($_.Exception.Message)"
        }
    }
    $finalStatus = 'SUCCESS'
} else {
    Write-Warning "Verification failed – NO files will be deleted!"
    Add-Content $LogPath "Verification failed – aborting deletion."
    $finalStatus = 'ABORTED – NO DELETION'
}

# -----------------------------------------------------------------
# 6️⃣ Append a concise summary to the log (and also print to console)
$summary = @(
    "=== iPhone Export $(Get-Date -Format o) ===",
    "Device            : $($iphone.Name)",
    "Destination root  : $DestRoot",
    "Files discovered  : $($files.Count)",
    "Files copied      : $copied",
    "Verification errors: $($verifyErrors.Count)",
    "Final status      : $finalStatus",
    "--- End of run ---"
)
Add-Content $LogPath $summary
Write-Host "[$finalStatus]  Log written to $LogPath"
if ($finalStatus -eq 'SUCCESS') {
    exit 0
} else {
    exit 1
}
