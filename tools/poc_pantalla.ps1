# Prueba de concepto F4.0 (docs/plan-2026-10-02.md): ¿qué deja leer cada app de reuniones?
# Correr con una reunión ABIERTA en Teams o Meet (Zoom ya se midió: no expone nombres), primero
# con el panel de participantes cerrado y después abierto, mientras alguien habla:
#
#   powershell -ExecutionPolicy Bypass -File tools\poc_pantalla.ps1
#
# Escribe poc-pantalla.txt al lado. Solo lee nombres y tipos de controles (lo que ve un lector de
# pantalla); no captura imágenes ni graba audio. Mandar ese archivo de vuelta.
param([int]$muestras = 6)
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$TS = [System.Windows.Automation.TreeScope]
$TODO = [System.Windows.Automation.Condition]::TrueCondition
$out = Join-Path $PSScriptRoot '..\poc-pantalla.txt'
$log = [System.Collections.Generic.List[string]]::new()
function Note($s) { $log.Add($s); Write-Host $s }

$wins = [System.Windows.Automation.AutomationElement]::RootElement.FindAll($TS::Children, $TODO) |
    Where-Object { $_.Current.Name -match 'Zoom|Teams|Meet|LiveCaptions|Subtítulos' }
if (-not $wins) { Note 'No hay ninguna ventana de Zoom, Teams, Meet ni de Subtítulos en vivo.' }

foreach ($w in $wins) {
    Note "=== $($w.Current.Name) [$($w.Current.ClassName)]"
    # Varias muestras cada 0,5 s: lo que cambia entre una y otra es el candidato a «quién habla»
    $prev = @{}
    for ($i = 1; $i -le $muestras; $i++) {
        $sw = [Diagnostics.Stopwatch]::StartNew()
        $all = $w.FindAll($TS::Descendants, $TODO)
        $now = @{}
        foreach ($e in $all) {
            $c = $e.Current
            if ($c.Name) {
                $k = "$($c.ControlType.ProgrammaticName) | $($c.Name) | $($c.ItemStatus) | $($c.HelpText)"
                $now[$k] = 1
            }
        }
        Note "-- muestra ${i}: $($all.Count) elementos, $($now.Count) con nombre, $($sw.ElapsedMilliseconds) ms"
        if ($i -eq 1) { $now.Keys | Sort-Object | Select-Object -First 300 | ForEach-Object { Note "   $_" } }
        else {
            $now.Keys | Where-Object { -not $prev.ContainsKey($_) } | ForEach-Object { Note " + $_" }
            $prev.Keys | Where-Object { -not $now.ContainsKey($_) } | ForEach-Object { Note " - $_" }
        }
        $prev = $now
        Start-Sleep -Milliseconds 500
    }
}
$log | Set-Content -Encoding UTF8 $out
Write-Host "`nListo: $out"
