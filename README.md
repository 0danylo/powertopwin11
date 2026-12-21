# powertopwin11

A powertop-style battery and power monitor for Windows 11, run from WSL. It measures where the
power goes, explains it in plain language, and points at the biggest levers for battery life.

Built and tested on a 2026 Lenovo ThinkPad (Intel Core Ultra, hybrid P/E cores) running Windows 11
with WSL2. Other Intel laptops should work; AMD machines lack some counters (see Limits).
Not affiliated with Intel's PowerTOP.

```
powertop                 # interactive
powertop --report -t 30  # measure 30 s, print every tab as text
powertop --auto-tune     # set "Bad" tunables to their power-saving battery value
```

From a Windows terminal: `wsl powertop`.

## Install

Requirements: Windows 11, WSL2 with Windows interop (the default), Python 3.8+ in WSL. No admin
rights, no Windows-side installs.

```
git clone https://github.com/0danylo/powertopwin11 ~/powertop-win
sudo ln -s ~/powertop-win/powertop.py /usr/local/bin/powertop
```

## Tabs

| Tab | What it shows |
| --- | --- |
| Overview | Battery drain and time left, then every process and platform component with an estimated power cost, CPU time, wakeups, GPU and I/O. Rows add up to the battery discharge rate. Composite rows list their parts underneath: vmmemWSL split by the CPU time of each process inside WSL, Rest of system by the modeled estimates, and SoC uncore by what drives it (no sensor splits it, so no watts). |
| Breakdown | Measured split (CPU cores, GPU, uncore, memory, rest of system), an estimated split of the rest (screen, Wi-Fi, SSD, audio, losses), what keeps the SoC uncore busy, and the biggest savings available right now with minutes gained. |
| Idle stats | Per-CPU sleep states and wakeups, with a verdict (deep-sleep share, wakeup rate, processes with the most events, parked P-cores). |
| Frequency stats | Per-CPU speed against its base speed, boost detection, throttling, with a verdict. |
| Device stats | Battery health and draw, temperatures, display, and every device's power state with a note on whether it should be awake. |
| Tunables | Power plan settings rated Good or Bad for battery. Enter toggles one. Settings owned by Windows' power mode or Lenovo's thermal service are read only. |

Keys: Tab / Shift+Tab or Left / Right switch tabs, 1-6 jump to a tab, Up / Down / PgUp / PgDn scroll,
Enter or Space toggles the selected tunable, `s` changes the Overview sort, `r` resets device stats,
`q` or Esc quits. Settings changed during a session are listed on exit.

## How it measures

Nothing custom runs on the Windows side, so Smart App Control can stay on. `powertop.py` starts two
long-running `powershell.exe -Command` collectors that only use built-in cmdlets, .NET Framework and
WinRT classes, and calls `powercfg.exe` for power settings.

- `collector_fast.ps1` (every 3 s): performance counters (Processor Information, Energy Meter, Power
  Meter, Thermal Zone, GPU Engine, Process, Thread), WinRT battery report, power mode.
- `collector_slow.ps1` (every 15 s): battery voltage and brightness. Every 60 s: device power
  states, service names per process, display info, battery cycle count. These go through WMI, and
  the CPU that WMI spends answering them is counted in powertop's own row, not under WmiPrvSE.

Measured: battery discharge (WinRT), CPU package, cores, integrated GPU and DRAM power (Intel RAPL
through the Windows "Energy Meter" counters; Energy is in picowatt-hours, Time in milliseconds).

Estimated:
- Per-process power: core power split by CPU time, GPU power by GPU engine use.
- Rest of system (battery minus package minus DRAM): screen from brightness and a typical 14" low-power
  IPS panel, Wi-Fi from traffic and power-saving mode, SSD from busy time, audio, camera, and ~10%
  conversion losses. Whatever is left is shown as "unaccounted".
- The screen model learns this machine's cost per brightness point from quiet moments on battery
  at different brightness levels (two levels at least 20 points apart). Change brightness now and
  then while on battery and the estimate becomes yours.

Learned data lives in `~/.local/state/powertop-win/` (screen model, each core's base speed).

## Lenovo laptops

Lenovo's Intelligent Thermal Solution service (`LITSSVC`) rewrites processor power settings, including
EPP, every time the charger is plugged in or out. powertop detects the service and leaves those
settings alone instead of fighting it. Any setting that something else changes during a session is
also marked "Changed" and left alone.

## Limits

- Estimates are estimates. Measured values are labelled; modelled ones are shown with `~`.
- Windows process CPU time is tick-based, so light processes move in ~5 ms/s steps.
- The Windows power mode (Best power efficiency / Balanced / Best performance) is shown but can only
  be changed in Settings; there is no command-line tool for it.
- The collectors cost about 15 mW in steady state and show in the Overview as `powertop data collector`.
  Their one-time startup scan briefly loads WMI, which dominates very short `--report` runs.
- Without RAPL counters (most AMD systems) there is no per-process power, only CPU time.
- Thread context switches stand in for powertop's per-process wakeups.

## native/

`native/powertop.cs` is an earlier single-file C# version (P/Invoke, cycle-accurate per-process CPU,
timer resolution). It compiles with the in-box .NET Framework compiler (`native/build.cmd`), but Smart
App Control blocks unsigned executables, so it has never been run. Treat it as untested.

## License

MIT. See `LICENSE`.
