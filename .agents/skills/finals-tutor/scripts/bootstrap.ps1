# Windows PowerShell 5.1+. No administrator rights, profile or global PATH changes.
[CmdletBinding()]
param([switch]$Install, [switch]$Media, [switch]$Render, [string]$Root, [string]$Pixi)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
if (-not $Root) {
    $base = if ($env:FINALS_TUTOR_CACHE_DIR) { $env:FINALS_TUTOR_CACHE_DIR } else { Join-Path $env:LOCALAPPDATA 'finals-tutor' }
    $Root = Join-Path $base 'tools'
}
$Root = [IO.Path]::GetFullPath($Root)
$bin = Join-Path $Root 'bin'
$cached = Join-Path $bin 'pixi.exe'
$runtime = Join-Path $Root 'runtime'
$manifest = Join-Path $runtime 'pixi.toml'
if ($Pixi) {
    $Pixi = (Get-Command -Name $Pixi -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
} elseif (Test-Path -LiteralPath $cached -PathType Leaf) {
    $Pixi = $cached
} else {
    $Pixi = (Get-Command pixi.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
}
$packages = @('python = "3.12.*"', 'pip = "*"')
$marker = '# finals-tutor private runtime v1'
$old = @()
if (Test-Path -LiteralPath $manifest) {
    $old = @(Get-Content -LiteralPath $manifest -Encoding UTF8)
    if ($old[0] -ne $marker) { throw 'Unrelated project in runtime directory. Use a different -Root.' }
}
if ($Media -or $old -contains 'ffmpeg = "*"') { $packages += 'ffmpeg = "*"' }
if ($Render -or $old -contains 'poppler = "*"') { $packages += 'poppler = "*"' }
if (-not $Install) {
    [ordered]@{pixi=$Pixi; manifest=$manifest; dependencies=$packages; installed=(Test-Path -LiteralPath (Join-Path $runtime '.pixi/envs/default/python.exe'))} | ConvertTo-Json
    exit 0
}
if (-not $Pixi) {
    $arch = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
    switch ($arch) {
        'AMD64' {
            $asset = 'pixi-x86_64-pc-windows-msvc.zip'
            $digest = '55da369cbc62518294ac73b182edf7f80ac55d9742e87a90ea6166572d61770c'
        }
        'ARM64' {
            $asset = 'pixi-aarch64-pc-windows-msvc.zip'
            $digest = '0c8547dc7f25fab94e755a0f61274d620a8f93f6bf208636d65310a136bdcd40'
        }
        default { throw 'Unsupported Windows architecture. Supply -Pixi with a compatible executable.' }
    }
    [void][IO.Directory]::CreateDirectory($bin)
    $zip = Join-Path $bin ([IO.Path]::GetRandomFileName())
    try {
        Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/prefix-dev/pixi/releases/download/v0.86.0/$asset" -OutFile $zip -TimeoutSec 180
        if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne $digest) { throw 'Pixi checksum mismatch.' }
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $archive = [IO.Compression.ZipFile]::OpenRead($zip)
        try {
            $entry = $archive.GetEntry('pixi.exe')
            if (-not $entry) { throw 'Pixi executable missing in archive.' }
            [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $cached, $false)
        } finally { $archive.Dispose() }
    } finally {
        if (Test-Path -LiteralPath $zip -PathType Leaf) { Remove-Item -LiteralPath $zip }
    }
    $Pixi = $cached
}
[void][IO.Directory]::CreateDirectory($runtime)
# Run x64 packages on supported 64-bit Windows, including ARM64 with x64 emulation.
$lines = @($marker, '[workspace]', 'name = "finals-tutor-tools"', 'channels = ["conda-forge"]',
           'platforms = ["win-64"]', '[dependencies]') + $packages
[IO.File]::WriteAllLines($manifest, [string[]]$lines, [Text.UTF8Encoding]::new($false))
& $Pixi install --manifest-path $manifest
if ($LASTEXITCODE -ne 0) { throw "Pixi could not install the requested packages. Manifest: $manifest" }
$argv = @('run','--manifest-path',$manifest,'python')
& $Pixi @argv -I -c "import sys; print(sys.version.split()[0])" | Out-Host
if ($LASTEXITCODE -ne 0) { throw 'Installed Python could not start.' }
[ordered]@{python_command=@($Pixi)+$argv; manifest=$manifest} | ConvertTo-Json
