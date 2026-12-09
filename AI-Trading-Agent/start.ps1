param([switch]$Watch)

$ErrorActionPreference = 'Stop'
$project = $PSScriptRoot
$python = Join-Path $project '.venv\Scripts\python.exe'
if (!(Test-Path -LiteralPath $python)) {
    throw 'The agent virtual environment is missing. Follow the repository README setup.'
}
$env:STREAMLIT_BROWSER_GATHER_USAGE_STATS = 'false'
$env:OMP_NUM_THREADS = '2'
$env:OPENBLAS_NUM_THREADS = '2'
$env:MKL_NUM_THREADS = '2'
$data = Join-Path $project 'data'
New-Item -ItemType Directory -Force -Path $data | Out-Null

function Start-DeskProcess($name, $arguments) {
    Start-Process -FilePath $python -ArgumentList $arguments -WorkingDirectory $project `
        -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $data "$name.out.log") `
        -RedirectStandardError (Join-Path $data "$name.err.log")
}

$worker = Start-DeskProcess 'agent' 'agent.py'
Start-Sleep -Seconds 2
if ($worker.HasExited) {
    throw "The worker exited. Check $data\agent.err.log."
}
$ui = Start-DeskProcess 'dashboard' '-m streamlit run dashboard.py'
Start-Sleep -Seconds 2
if ($ui.HasExited) {
    throw "The dashboard exited. The worker is still running. Check $data\dashboard.err.log."
}
Write-Output "NSE Paper Desk is starting at http://127.0.0.1:8501 (worker PID $($worker.Id), dashboard PID $($ui.Id))."
if ($Watch) {
    while ($true) {
        Start-Sleep -Seconds 15
        if ($worker.HasExited) {
            $worker = Start-DeskProcess 'agent' 'agent.py'
        }
        if ($ui.HasExited) {
            $ui = Start-DeskProcess 'dashboard' '-m streamlit run dashboard.py'
        }
    }
}
