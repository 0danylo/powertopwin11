# powertop slow collector. Passed to powershell.exe via -Command by powertop.py, which prepends
# "$interval = <seconds>". Uses only built-in cmdlets.
# Output: one block per cycle, terminated by "END".
#   N  <instance id> <class> <name>      (device list, sent after each enumeration)
#   D  <instance id> <state 1=D0..4=D3>
#   VRESET, then V <pid> <service names>  (every 4th cycle)
#   S  <key> <value>
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$idRx = '^(PCI|USB|USB4|HDAUDIO|INTELAUDIO|DISPLAY|ACPI|INTC|THBUS)\\'
$skipClass = @('Processor','Computer','Firmware','SoftwareDevice','SoftwareComponent','Volume','Monitor','AudioEndpoint','Battery','SecurityDevices','HIDClass','Keyboard','Mouse')
$devs = @(); $devsAt = [DateTime]::MinValue; $cycle = 0
while ($true) {
  $sw = [Diagnostics.Stopwatch]::StartNew()
  $sb = New-Object System.Text.StringBuilder
  if (((Get-Date) - $devsAt).TotalMinutes -ge 5) {
    $devs = @(Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -match $idRx -and ($skipClass -notcontains $_.Class) -and
              -not ($_.InstanceId -like 'ACPI\*' -and $_.Class -eq 'System') })
    $devsAt = Get-Date
    foreach ($d in $devs) {
      $name = if ($d.FriendlyName) { $d.FriendlyName } else { $d.Description }
      [void]$sb.Append("N`t" + $d.InstanceId + "`t" + $d.Class + "`t" + $name + "`n")
    }
  }
  for ($j = 0; $j -lt $devs.Count; $j += 25) {
    $batch = @($devs[$j..([Math]::Min($j + 24, $devs.Count - 1))] | ForEach-Object { $_.InstanceId })
    foreach ($p in (Get-PnpDeviceProperty -InstanceId $batch -KeyName DEVPKEY_Device_PowerData)) {
      if ($p.Data -and $p.Data.Length -ge 8) { [void]$sb.Append("D`t" + $p.InstanceId + "`t" + [BitConverter]::ToInt32($p.Data, 4) + "`n") }
    }
  }
  if ($cycle % 4 -eq 0) {
    [void]$sb.Append("VRESET`n")
    $svc = @{}
    foreach ($s in (Get-CimInstance Win32_Service -Filter 'ProcessId > 0' -Property Name,ProcessId)) {
      $svc[[int]$s.ProcessId] = @($svc[[int]$s.ProcessId]) + $s.Name
    }
    foreach ($k in $svc.Keys) { [void]$sb.Append("V`t" + $k + "`t" + ((@($svc[$k]) | Where-Object { $_ } | Sort-Object) -join ', ') + "`n") }
    $bname = @(Get-CimInstance Win32_Battery | ForEach-Object { $_.Name }) -join ', '
    foreach ($v in (Get-CimInstance Win32_VideoController)) {
      if ($v.CurrentRefreshRate) { [void]$sb.Append("S`trefresh`t" + $v.CurrentRefreshRate + ' ' + $v.MinRefreshRate + ' ' + $v.MaxRefreshRate + "`n") }
      if ($v.CurrentHorizontalResolution) { [void]$sb.Append("S`tresolution`t" + $v.CurrentHorizontalResolution + 'x' + $v.CurrentVerticalResolution + "`n") }
    }
    foreach ($p in (Get-CimInstance -Namespace root\wmi -ClassName WmiMonitorBasicDisplayParams)) {
      if ($p.MaxHorizontalImageSize -gt 0) { [void]$sb.Append("S`tpanel_in`t" + [Math]::Round([Math]::Sqrt($p.MaxHorizontalImageSize * $p.MaxHorizontalImageSize + $p.MaxVerticalImageSize * $p.MaxVerticalImageSize) / 2.54, 1) + "`n") }
    }
    [void]$sb.Append("S`tbattery_name`t" + $bname + "`n")
    foreach ($b in (Get-CimInstance -Namespace root\wmi -ClassName BatteryCycleCount)) { if ($b.CycleCount -gt 0) { [void]$sb.Append("S`tcycles`t" + $b.CycleCount + "`n") } }
  }
  $volts = 0; foreach ($b in (Get-CimInstance -Namespace root\wmi -ClassName BatteryStatus)) { if ($b.Voltage -gt $volts) { $volts = $b.Voltage } }
  [void]$sb.Append("S`tvoltage_mv`t" + $volts + "`n")
  foreach ($b in (Get-CimInstance -Namespace root\wmi -ClassName WmiMonitorBrightness)) { [void]$sb.Append("S`tbrightness`t" + $b.CurrentBrightness + "`n") }
  [void]$sb.Append("S`tslow_ms`t" + $sw.ElapsedMilliseconds + "`n")
  [void]$sb.Append("S`tpid_slow`t" + $PID + "`n")
  [void]$sb.Append("END`n")
  try { [Console]::Out.Write($sb.ToString()); [Console]::Out.Flush() } catch { exit }
  $cycle++
  $left = [int]($interval * 1000 - $sw.ElapsedMilliseconds)
  if ($left -gt 50) { Start-Sleep -Milliseconds $left }
}
