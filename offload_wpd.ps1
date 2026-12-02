param(
    [string]$DestDir = "D:\iPhone_Backup\Brandons_iPhone"
)

Write-Host "==========================================" -ForegroundColor Cyan
Write-Host " iPhone Media Offloader (Windows WPD/MTP) " -ForegroundColor Cyan
Write-Host "==========================================" -ForegroundColor Cyan
Write-Host "Target Destination: $DestDir"

$shell = New-Object -ComObject Shell.Application
$thisPC = $shell.Namespace(17) # ssfDRIVES

$iphone = $null
foreach ($item in $thisPC.Items()) {
    if ($item.Name -match "iPhone|Apple") {
        $iphone = $item
        break
    }
}

if (-not $iphone) {
    Write-Error "Apple iPhone not found under This PC. Ensure device is connected and unlocked."
    exit 1
}

Write-Host "Connected Device: $($iphone.Name)" -ForegroundColor Green

$storage = $null
foreach ($s in $iphone.GetFolder.Items()) {
    if ($s.Name -match "Internal Storage") {
        $storage = $s
        break
    }
}

if (-not $storage) {
    # If not specifically named 'Internal Storage', take the first storage item
    foreach ($s in $iphone.GetFolder.Items()) {
        $storage = $s
        break
    }
}

if (-not $storage) {
    Write-Error "Could not access Internal Storage. Check if iPhone is unlocked."
    exit 1
}

$dateFolders = @()
foreach ($f in $storage.GetFolder.Items()) {
    $dateFolders += $f
}

Write-Host "Found $($dateFolders.Count) storage folder(s) in Internal Storage." -ForegroundColor Yellow

if (-not (Test-Path $DestDir)) {
    New-Item -ItemType Directory -Path $DestDir -Force | Out-Null
}

$totalDiscovered = 0
$totalCopied = 0
$totalSkipped = 0
$failedFiles = @()

# First pass: collect all items to show a grand total
$queue = @()
foreach ($folder in $dateFolders) {
    $sub = $folder.GetFolder
    foreach ($file in $sub.Items()) {
        $queue += [PSCustomObject]@{
            FolderObj = $folder
            FolderName = $folder.Name
            FileObj = $file
            FileName = $file.Name
            Size = $file.Size
        }
    }
}

$totalDiscovered = $queue.Count
Write-Host "Total media files discovered across all folders: $totalDiscovered" -ForegroundColor Green
Write-Host "Starting transfer...`n"

$sw = [System.Diagnostics.Stopwatch]::StartNew()

$currentIdx = 0
foreach ($item in $queue) {
    $currentIdx++
    $folderName = $item.FolderName
    $fileName = $item.FileName
    $targetFolder = Join-Path $DestDir $folderName
    
    if (-not (Test-Path $targetFolder)) {
        New-Item -ItemType Directory -Path $targetFolder -Force | Out-Null
    }
    
    $targetFile = Join-Path $targetFolder $fileName
    
    # Check if file exists and has size
    if (Test-Path $targetFile) {
        $existingSize = (Get-Item $targetFile).Length
        if ($existingSize -gt 0) {
            Write-Host "[$currentIdx/$totalDiscovered] [SKIP] $folderName/$fileName (Already exists: $existingSize bytes)" -ForegroundColor DarkGray
            $totalSkipped++
            continue
        }
    }
    
    # Copy file via Shell.Application
    Write-Host "[$currentIdx/$totalDiscovered] [COPY] $folderName/$fileName ..." -ForegroundColor Cyan
    $destShellFolder = $shell.NameSpace($targetFolder)
    $destShellFolder.CopyHere($item.FileObj, 16) # 16 = FOF_NOCONFIRMATION
    
    # Wait for file to land
    $waited = 0
    $copiedOk = $false
    while ($waited -lt 30) {
        Start-Sleep -Milliseconds 500
        $waited += 0.5
        if (Test-Path $targetFile) {
            $len = (Get-Item $targetFile).Length
            if ($len -gt 0) {
                $copiedOk = $true
                break
            }
        }
    }
    
    if ($copiedOk) {
        $sizeMB = [math]::Round((Get-Item $targetFile).Length / 1MB, 2)
        Write-Host "[$currentIdx/$totalDiscovered] [DONE] $folderName/$fileName ($sizeMB MB)" -ForegroundColor Green
        $totalCopied++
    } else {
        Write-Host "[$currentIdx/$totalDiscovered] [FAIL] $folderName/$fileName timed out!" -ForegroundColor Red
        $failedFiles += "$folderName/$fileName"
    }
}

$sw.Stop()
$elapsedMin = [math]::Round($sw.Elapsed.TotalMinutes, 2)

Write-Host "`n==========================================" -ForegroundColor Cyan
Write-Host " Transfer Summary " -ForegroundColor Cyan
Write-Host "==========================================" -ForegroundColor Cyan
Write-Host "Total Discovered : $totalDiscovered"
Write-Host "Newly Copied     : $totalCopied"
Write-Host "Skipped (Exists) : $totalSkipped"
Write-Host "Failed           : $($failedFiles.Count)"
Write-Host "Time Elapsed     : $elapsedMin minutes"
Write-Host "Destination      : $DestDir"
Write-Host "==========================================" -ForegroundColor Cyan
