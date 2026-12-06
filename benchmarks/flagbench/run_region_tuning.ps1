param(
    [ValidateSet("k_stencil", "k_ptrchase", "k_reduce", "k_multistage_gemm", "k_mix2")]
    [string]$Kernel = "k_stencil",
    [string]$PinRoot = $env:PIN_ROOT,
    [string]$WorkDir = "C:\flagbench-region-tuning",
    [string]$BuildDir = "C:\champsim-knobbed-win",
    [int]$TraceInstructions = 300000,
    [int]$Budget = 12,
    [int]$Seeds = 1,
    [int]$WarmupInstructions = 10000,
    [int]$SimulationInstructions = 30000,
    [int]$Jobs = 2,
    [int]$MaxRegions = 6,
    [switch]$RebuildSimulator
)

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$kernelDir = Join-Path $repoRoot "benchmarks\flagbench\kernels"
if ([string]::IsNullOrWhiteSpace($PinRoot)) {
    throw "Set PIN_ROOT to your Intel PIN installation or pass -PinRoot."
}

$pinExe = Join-Path $PinRoot "pin.exe"
$pinToolDir = Join-Path $repoRoot "champsim\source-windows\tracer\pin"
$tracerDll = Join-Path $pinToolDir "obj-intel64\champsim_tracer_regions.dll"
$clangExe = "C:\Program Files\LLVM\bin\clang.exe"
$objdumpExe = "C:\Program Files\LLVM\bin\llvm-objdump.exe"
$source = Join-Path $kernelDir "$Kernel.c"
$runDir = Join-Path $WorkDir $Kernel

foreach ($required in @($pinExe, $clangExe, $objdumpExe, $source)) {
    if (-not (Test-Path -LiteralPath $required)) {
        throw "Required file not found: $required"
    }
}

New-Item -ItemType Directory -Force $runDir | Out-Null
$exePath = Join-Path $runDir "$Kernel.exe"
$tracePath = Join-Path $runDir "$Kernel.champsimtrace"
$imageMapPath = Join-Path $runDir "$Kernel.image-map.txt"
$manifestPath = Join-Path $runDir "$Kernel.regions.json"
$pinLogPath = Join-Path $runDir "$Kernel.pin.log"
$resultsPath = Join-Path $runDir "results"

$makeCommand = Get-Command make -ErrorAction Stop
$env:PIN_ROOT = (Resolve-Path -LiteralPath $PinRoot).Path
Write-Host "== Building the region-aware PIN tracer =="
& $makeCommand.Source -C $pinToolDir "TOOL_ROOTS=champsim_tracer_regions" tools
if ($LASTEXITCODE -ne 0) { throw "PIN tracer build failed with exit code $LASTEXITCODE" }
if (-not (Test-Path -LiteralPath $tracerDll)) {
    throw "PIN tracer build produced no DLL: $tracerDll"
}

Write-Host "== Compiling $Kernel =="
& $clangExe "-I$kernelDir" "-O3" "-DNO_M5OPS" "-g" `
    "-Wl,/DEBUG" "-o" $exePath $source
if ($LASTEXITCODE -ne 0) { throw "Kernel compile failed with exit code $LASTEXITCODE" }

Write-Host "== Generating PIN trace and runtime image map =="
& $pinExe "-t" $tracerDll "-o" $tracePath "-image_map_file" $imageMapPath `
    "-start_symbol" "main" "-t" $TraceInstructions "--" $exePath *> $pinLogPath
if ($LASTEXITCODE -ne 0) {
    Get-Content -LiteralPath $pinLogPath -Tail 40
    throw "PIN tracing failed with exit code $LASTEXITCODE"
}

Write-Host "== Generating static PE region manifest =="
& python (Join-Path $repoRoot "champsim\make_pe_region_manifest.py") `
    "--binary" $exePath "--image-map" $imageMapPath "--trace" $tracePath `
    "--objdump" $objdumpExe `
    "--out" $manifestPath
if ($LASTEXITCODE -ne 0) { throw "Manifest generation failed with exit code $LASTEXITCODE" }

Write-Host "== Tuning $Kernel regions =="
$tuneArgs = @(
    (Join-Path $repoRoot "champsim\run_knob_tuning_windows.py"),
    "--trace", $tracePath,
    "--region-manifest", $manifestPath,
    "--out", $resultsPath,
    "--build-dir", $BuildDir,
    "--budget", $Budget,
    "--seeds", $Seeds,
    "--warmup-instructions", $WarmupInstructions,
    "--sim-instructions", $SimulationInstructions,
    "--jobs", $Jobs,
    "--max-regions", $MaxRegions,
    "--skip-tests",
    "--no-plots"
)
if ($RebuildSimulator) { $tuneArgs += "--rebuild" }
& python @tuneArgs
if ($LASTEXITCODE -ne 0) { throw "Region tuning failed with exit code $LASTEXITCODE" }

Write-Host "`nDone. Trace, manifest, and results are in $runDir"
