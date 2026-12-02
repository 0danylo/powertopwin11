# powertop fast collector. Passed to powershell.exe via -Command by powertop.py, which prepends
# "$interval = <seconds>". Uses only built-in cmdlets and .NET Framework classes.
# Output: one block of tab-separated records per sample, terminated by a line "END".
#   T  <filetime utc>
#   C  <tag> <counter> <instance> <cooked value>
#   E  <instance> <energy pWh raw> <time ms raw>
#   P  <pid> <name> <start filetime> <cpu time 100ns> <io bytes>
#   X  <pid> <sum of thread context switches>   (every 2nd sample: the Thread category is the costliest read)
#   B  <charge rate mW, negative = discharging> <remaining mWh> <full mWh> <design mWh> <status> <power supply>
#   S  <key> <value>
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$inv = [Globalization.CultureInfo]::InvariantCulture
function New-PerfCategory($n) { New-Object System.Diagnostics.PerformanceCounterCategory($n) }
$cats = @{ PI = (New-PerfCategory 'Processor Information'); GPU = (New-PerfCategory 'GPU Engine'); PM = (New-PerfCategory 'Power Meter');
           TZ = (New-PerfCategory 'Thermal Zone Information'); SYS = (New-PerfCategory 'System'); DISK = (New-PerfCategory 'PhysicalDisk'); NET = (New-PerfCategory 'Network Interface') }
$want = @{
  PI   = @('% Processor Time','% C1 Time','% C2 Time','% C3 Time','C1 Transitions/sec','C2 Transitions/sec','C3 Transitions/sec',
           'Idle Break Events/sec','Actual Frequency','Processor Frequency','% Processor Performance','% Performance Limit',
           'Parking Status','Interrupts/sec','DPCs Queued/sec','% Interrupt Time','% DPC Time')
  GPU  = @('Utilization Percentage'); PM = @('Power'); TZ = @('High Precision Temperature','% Passive Limit')
  SYS  = @('Context Switches/sec','System Calls/sec'); DISK = @('Disk Bytes/sec','% Idle Time'); NET = @('Bytes Total/sec')
}
$catEM = New-PerfCategory 'Energy Meter'; $catProc = New-PerfCategory 'Process'; $catThr = New-PerfCategory 'Thread'
$pm = [Windows.System.Power.PowerManager,Windows.System.Power,ContentType=WindowsRuntime]
$bat = [Windows.Devices.Power.Battery,Windows.Devices.Power,ContentType=WindowsRuntime]
$schemesKey = 'HKLM:\SYSTEM\CurrentControlSet\Control\Power\User\PowerSchemes'
$prev = @{}
$iter = 0
while ($true) {
  $sw = [Diagnostics.Stopwatch]::StartNew()
  $sb = New-Object System.Text.StringBuilder
  [void]$sb.Append("T`t" + [DateTime]::UtcNow.ToFileTimeUtc() + "`n")
  $next = @{}
  foreach ($tag in $cats.Keys) {
    $data = $cats[$tag].ReadCategory()
    if ($data -eq $null) { continue }
    foreach ($cn in $want[$tag]) {
      $col = $data[$cn]
      if ($col -eq $null) { continue }
      foreach ($inst in $col.Values) {
        $key = $tag + '|' + $cn + '|' + $inst.InstanceName
        $s = $inst.Sample
        $o = $prev[$key]
        if ($o -ne $null) {
          $v = [Diagnostics.CounterSample]::Calculate($o, $s)
          [void]$sb.Append("C`t" + $tag + "`t" + $cn + "`t" + $inst.InstanceName + "`t" + $v.ToString($inv) + "`n")
        }
        $next[$key] = $s
      }
    }
  }
  $prev = $next

  $em = $catEM.ReadCategory()
  if ($em -ne $null) {
    $e = $em['Energy']; $t = $em['Time']
    foreach ($k in $e.Keys) { [void]$sb.Append("E`t" + $k + "`t" + $e[$k].RawValue + "`t" + $t[$k].RawValue + "`n") }
  }

  $pd = $catProc.ReadCategory()
  $ids = $pd['ID Process']; $cpu = $pd['% Processor Time']; $io = $pd['IO Data Bytes/sec']; $el = $pd['Elapsed Time']
  foreach ($k in $ids.Keys) {
    $id = $ids[$k].RawValue
    if ($id -eq 0) { continue }
    [void]$sb.Append("P`t" + $id + "`t" + $ids[$k].InstanceName + "`t" + $el[$k].RawValue + "`t" + $cpu[$k].RawValue + "`t" + $io[$k].RawValue + "`n")
  }

  if ($iter % 2 -eq 0) {
    $td = $catThr.ReadCategory()
    $tcs = $td['Context Switches/sec']; $tid = $td['ID Process']
    $agg = @{}
    foreach ($k in $tcs.Keys) { $p = $tid[$k].RawValue; $agg[$p] = $agg[$p] + $tcs[$k].RawValue }
    foreach ($p in $agg.Keys) { [void]$sb.Append("X`t" + $p + "`t" + $agg[$p] + "`n") }
  }

  $br = $bat::AggregateBattery.GetReport()
  if ($br -ne $null -and $br.Status -ne 'NotPresent') {
    [void]$sb.Append("B`t" + $br.ChargeRateInMilliwatts + "`t" + $br.RemainingCapacityInMilliwattHours + "`t" +
                     $br.FullChargeCapacityInMilliwattHours + "`t" + $br.DesignCapacityInMilliwattHours + "`t" + $br.Status + "`t" +
                     $pm::PowerSupplyStatus + "`n")
  }
  [void]$sb.Append("S`tenergysaver`t" + $pm::EnergySaverStatus + "`n")
  $r = Get-ItemProperty $schemesKey
  [void]$sb.Append("S`toverlay_ac`t" + $r.ActiveOverlayAcPowerScheme + "`n")
  [void]$sb.Append("S`toverlay_dc`t" + $r.ActiveOverlayDcPowerScheme + "`n")
  [void]$sb.Append("S`tcollect_ms`t" + $sw.ElapsedMilliseconds + "`n")
  [void]$sb.Append("S`tpid_fast`t" + $PID + "`n")
  [void]$sb.Append("END`n")
  try { [Console]::Out.Write($sb.ToString()); [Console]::Out.Flush() } catch { exit }
  $left = [int]($interval * 1000 - $sw.ElapsedMilliseconds)
  if ($left -gt 50) { Start-Sleep -Milliseconds $left }
  $iter++
}
