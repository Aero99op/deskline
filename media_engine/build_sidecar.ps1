$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$SrcFile = Join-Path $ScriptDir "src\main.cpp"
$BuildDir = Join-Path $ScriptDir "build"
$OutExe = Join-Path $BuildDir "opendesk-media.exe"

if (-not (Test-Path $SrcFile)) {
    throw "Missing source file: $SrcFile"
}
New-Item -ItemType Directory -Force -Path $BuildDir | Out-Null

# Locate MSVC vcvars64.bat
$VcvarsCandidates = @(
    "C:\Program Files\Microsoft Visual Studio\18\Community\VC\Auxiliary\Build\vcvars64.bat",
    "C:\Program Files\Microsoft Visual Studio\2022\Community\VC\Auxiliary\Build\vcvars64.bat",
    "C:\Program Files\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat",
    "C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat"
)
$VsWhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
if (Test-Path $VsWhere) {
    $VsPath = & $VsWhere -latest -products * -property installationPath
    if ($VsPath) {
        $VcvarsCandidates = @((Join-Path $VsPath "VC\Auxiliary\Build\vcvars64.bat")) + $VcvarsCandidates
    }
}

$Vcvars = $VcvarsCandidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $Vcvars) {
    throw "Could not locate vcvars64.bat for MSVC x64 compilation."
}

Write-Host "Using vcvars64: $Vcvars"
$ObjDir = Join-Path $BuildDir "obj"
New-Item -ItemType Directory -Force -Path $ObjDir | Out-Null

$IncDir = Join-Path $ScriptDir "include"
$Cmd = "`"$Vcvars`" && cl.exe /nologo /std:c++20 /O2 /MT /EHsc /W3 /DUNICODE /D_UNICODE /DWIN32_LEAN_AND_MEAN /DNOMINMAX /I`"$IncDir`" /Fo`"$ObjDir\\`" /Fe`"$OutExe`" `"$SrcFile`" d3d11.lib dxgi.lib mfplat.lib mfuuid.lib mf.lib winmm.lib ws2_32.lib gdi32.lib user32.lib ole32.lib propsys.lib"
cmd.exe /c $Cmd
if ($LASTEXITCODE -ne 0) {
    throw "MSVC compilation failed with exit code $LASTEXITCODE"
}

if (-not (Test-Path $OutExe)) {
    throw "Build succeeded but binary not found: $OutExe"
}

$SizeMb = [Math]::Round((Get-Item $OutExe).Length / 1MB, 2)
Write-Host "Built $OutExe ($SizeMb MB)"
