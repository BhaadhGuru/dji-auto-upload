param(
    [string]$DestBase = "D:\iPhone_Backup\Brandons_Max",
    [string]$FolderFilter = ""  # Optional: e.g. "202505" to only do May 2025
)

$ErrorActionPreference = "Stop"

Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host " Brandon's Max Media Offloader (WPD / Date Folders)       " -ForegroundColor Cyan
Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "Destination: $DestBase"
if ($FolderFilter) {
    Write-Host "Filter: Only folders matching '$FolderFilter'" -ForegroundColor Yellow
}

$shell = New-Object -ComObject Shell.Application
$thisPC = $shell.Namespace(17)

$iphone = $null
foreach ($item in $thisPC.Items()) {
    if ($item.Name -match "iPhone|Apple") {
        $iphone = $item
        break
    }
}

if (-not $iphone) {
    Write-Error "Apple iPhone not found under This PC. Ensure Brandon's Max is unlocked."
    exit 1
}

$storage = $null
foreach ($s in $iphone.GetFolder.Items()) {
    $storage = $s
    break
}

if (-not $storage) {
    Write-Error "Could not access Internal Storage. Verify phone screen is unlocked."
    exit 1
}

$folders = $storage.GetFolder.Items()
Write-Host "Device: $($iphone.Name)" -ForegroundColor Green
Write-Host "Discovered $($folders.Count) date folders in Internal Storage.`n"

New-Item -ItemType Directory -Path $DestBase -Force | Out-Null

$totalCopied = 0
$totalSkipped = 0
$failedFiles = @()
$sw = [System.Diagnostics.Stopwatch]::StartNew()

for ($i = 0; $i -lt $folders.Count; $i++) {
    $f = $folders.Item($i)
    $folderName = $f.Name

    if ($FolderFilter -and ($folderName -notmatch $FolderFilter)) {
        continue
    }

    $destFolderDir = Join-Path $DestBase $folderName
    if (-not (Test-Path $destFolderDir)) {
        New-Item -ItemType Directory -Path $destFolderDir -Force | Out-Null
    }
    $destShellFolder = $shell.NameSpace($destFolderDir)

    $subItems = $f.GetFolder.Items()
    $fileCount = $subItems.Count
    Write-Host "[$($i+1)/$($folders.Count)] Folder: $folderName ($fileCount files)" -ForegroundColor Cyan

    for ($j = 0; $j -lt $fileCount; $j++) {
        $file = $subItems.Item($j)
        $fileName = $file.Name
        $targetFile = Join-Path $destFolderDir $fileName

        # Skip check
        if (Test-Path $targetFile) {
            $len = (Get-Item $targetFile).Length
            if ($len -gt 0) {
                Write-Host "  [SKIP] $fileName (Already exists: $([math]::Round($len/1MB, 2)) MB)" -ForegroundColor DarkGray
                $totalSkipped++
                continue
            }
        }

        Write-Host "  [COPY] $fileName ..." -ForegroundColor White -NoNewline
        $destShellFolder.CopyHere($file, 16) # 16 = no overwrite prompt

        # Poll for file completion
        $waited = 0
        $copiedOk = $false
        $prevSize = -1
        while ($waited -lt 120) { # Allow up to 2 minutes for very large 4K videos
            Start-Sleep -Milliseconds 500
            $waited += 0.5
            if (Test-Path $targetFile) {
                $curSize = (Get-Item $targetFile).Length
                if ($curSize -gt 0 -and $curSize -eq $prevSize) {
                    $copiedOk = $true
                    break
                }
                $prevSize = $curSize
            }
        }

        if ($copiedOk) {
            $sizeMB = [math]::Round((Get-Item $targetFile).Length / 1MB, 2)
            Write-Host " OK ($sizeMB MB)" -ForegroundColor Green
            $totalCopied++
        } else {
            Write-Host " TIMEOUT / FAILED" -ForegroundColor Red
            $failedFiles += "$folderName/$fileName"
        }
    }
}

$sw.Stop()
$elapsedMin = [math]::Round($sw.Elapsed.TotalMinutes, 1)

Write-Host "`n==========================================================" -ForegroundColor Cyan
Write-Host " Offload Complete!                                        " -ForegroundColor Cyan
Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "Newly Copied     : $totalCopied" -ForegroundColor Green
Write-Host "Skipped (Exists) : $totalSkipped" -ForegroundColor Yellow
Write-Host "Failed           : $($failedFiles.Count)" -ForegroundColor $(if ($failedFiles.Count -eq 0) { "Green" } else { "Red" })
Write-Host "Elapsed Time     : $elapsedMin minutes"
Write-Host "Destination      : $DestBase"
Write-Host "==========================================================" -ForegroundColor Cyan
