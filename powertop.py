#!/usr/bin/env python3
"""PowerTOP for Windows, run from WSL.

A powertop-style battery and power monitor for the Windows host. Data comes from two long-running
powershell.exe collectors (built-in cmdlets, .NET Framework and WinRT classes only) and from
powercfg.exe, so nothing unsigned runs on the Windows side and Smart App Control can stay on.

Power estimates: RAPL core power is split across processes by CPU time, RAPL graphics power by GPU
engine use. The rest of the package, DRAM, and (on battery) everything else the battery reports are
shown as platform rows, so the rows add up to the battery discharge rate. The Breakdown tab splits
"rest of system" into modelled estimates (screen, Wi-Fi, SSD, ...) and learns this machine's screen
cost from quiet moments on battery.
"""

import argparse
import curses
import json
import locale
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.realpath(__file__))
NAN = float('nan')
POWERSHELL = shutil.which('powershell.exe') or '/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe'
POWERCFG = shutil.which('powercfg.exe') or '/mnt/c/Windows/System32/powercfg.exe'
SC = shutil.which('sc.exe') or '/mnt/c/Windows/System32/sc.exe'
WIN_CWD = '/mnt/c' if os.path.isdir('/mnt/c') else None
STATE_DIR = os.path.join(os.environ.get('XDG_STATE_HOME') or os.path.expanduser('~/.local/state'), 'powertop-win')

ZERO = '00000000-0000-0000-0000-000000000000'
EFFICIENCY = '961cc777-2547-4f9d-8174-7d86181b8a7a'
PERFORMANCE = 'ded574b5-45a0-4f42-8737-46345c09c238'
KERNEL_NAMES = {'System', 'Registry', 'Memory Compression', 'Secure System', 'Interrupts'}
CPU_RX = re.compile(r'^(\d+),(\d+)$')
GPU_RX = re.compile(r'^pid_(\d+)_(.*)_engtype_(.*)$')
TABS = ['Overview', 'Breakdown', 'Idle stats', 'Frequency stats', 'Device stats', 'Tunables']
T_OVERVIEW, T_BREAKDOWN, T_IDLE, T_FREQ, T_DEVICES, T_TUNABLES = range(len(TABS))
SORTS = ['power', 'CPU', 'events', 'GPU', 'I/O']
COLLECTOR_TAG = 'powertop data collector'

# Rough component models for the "rest of system" split. They are typical values, not measurements;
# the screen slope is replaced by a learned one once there is enough data (see DisplayModel).
PANEL_BASE_W = 0.25      # panel electronics and timing controller, 14" low-power IPS
BACKLIGHT_FULL_W = 2.0   # backlight at 100%. Notebookcheck measured ~3.2 W between idle at min and max
                         # brightness on a similar 14" 1920x1200 ThinkPad (part of that is not backlight)
WIFI_IDLE_W = {3: 0.04, 2: 0.07, 1: 0.10, 0: 0.15}   # connected and idle, by Wi-Fi power saving mode
WIFI_ACTIVE_W = 0.8      # extra while moving >= 2 MB/s
SSD_IDLE_W, SSD_ACTIVE_W = 0.03, 3.0
AUDIO_ON_W = 0.03        # audio DSP in D0; Intel's DSP idles internally (D0ix) when nothing plays
CAMERA_ON_W = 0.35
LOSS_FRACTION = 0.10     # voltage regulator and battery path losses, share of total draw


# ------------------------------------------------------------------ formatting

def bad(v):
    return v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v)))


def z(v):
    return 0.0 if bad(v) else v


def watts(w):
    if bad(w) or w < 0:
        return '-'
    if w >= 1:
        return f'{w:.2f} W'
    if w >= 0.001:
        return f'{w * 1000:.1f} mW'
    if w > 0:
        return f'{w * 1e6:.0f} µW'
    return '0 mW'


def approx(w):
    """Estimates: fewer digits, so they don't look like measurements."""
    if bad(w):
        return '-'
    if w >= 1:
        return f'~{w:.1f} W'
    return f'~{w * 1000:.0f} mW'


def nbytes(b):
    if bad(b) or b < 1:
        return '0'
    for unit in ('B', 'KB', 'MB'):
        if b < 1024:
            return f'{b:.0f} {unit}' if unit == 'B' else f'{b:.1f} {unit}'
        b /= 1024
    return f'{b:.1f} GB'


def num(v, fmt='.1f'):
    return '-' if bad(v) else format(v, fmt)


def hm(hours):
    if bad(hours) or hours < 0 or hours > 1000:
        return '-'
    h = int(hours)
    m = round((hours - h) * 60)
    if m == 60:
        h, m = h + 1, 0
    return f'{h} h {m:02d} min' if h else f'{m} min'


def ema(old, new, a):
    if bad(old) or bad(new):
        return new
    return old + a * (new - old)


def to_int(s):
    try:
        return int(s)
    except (TypeError, ValueError):
        return 0


def overlay_name(g):
    g = (g or '').strip().lower()
    names = {ZERO: 'Balanced', EFFICIENCY: 'Best power efficiency', PERFORMANCE: 'Best performance',
             '3af9b8d9-7c97-431d-ad78-34a8bfea439f': 'Better battery', '': '-'}
    return names.get(g, g)


def bar(frac, width):
    if bad(frac) or frac <= 0:
        return ''
    frac = min(1.0, frac)
    cells = frac * width
    full = int(cells)
    s = '█' * full
    rem = int((cells - full) * 8)
    if full < width and rem:
        s += ' ▏▎▍▌▋▊▉'[rem]
    return s


def grade(v, good_below, fair_below, words=('GOOD', 'FAIR', 'HIGH')):
    """Lower is better. Returns a (label, style) segment."""
    if bad(v):
        return ('?', '')
    if v < good_below:
        return (words[0], 'grn')
    if v < fair_below:
        return (words[1], 'yel')
    return (words[2], 'red')


def L(*parts):
    """A display line: plain str parts, or (text, style) tuples."""
    return [p if isinstance(p, tuple) else (p, '') for p in parts]


def plain(line):
    return ''.join(t for t, _ in line)


def run_win(args, timeout=20):
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, cwd=WIN_CWD)


_lenovo_cache = None


def lenovo_thermal_running():
    """Lenovo's Intelligent Thermal Solution service rewrites processor power settings (EPP and others)
    whenever the charger is plugged in or out."""
    global _lenovo_cache
    if _lenovo_cache is None:
        try:
            out = run_win([SC, 'query', 'LITSSVC'], timeout=10).stdout.decode('utf-8', 'replace')
            _lenovo_cache = 'RUNNING' in out
        except Exception:
            _lenovo_cache = False
    return _lenovo_cache


# ------------------------------------------------------------------ collectors

class Collector:
    """Runs a PowerShell collector script and hands each END-terminated block to a callback."""

    def __init__(self, name, script_file, interval, on_block):
        with open(os.path.join(HERE, script_file), encoding='utf-8') as f:
            script = f'$interval = {interval}\n' + f.read()
        self.name = name
        self.on_block = on_block
        self.errors = []
        self.alive = True
        self.proc = subprocess.Popen([POWERSHELL, '-NoProfile', '-NonInteractive', '-Command', script],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     cwd=WIN_CWD)
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()

    def _read(self):
        block = []
        for raw in self.proc.stdout:
            line = raw.decode('utf-8', 'replace').rstrip('\r\n')
            if line == 'END':
                try:
                    self.on_block(block)
                except Exception as e:  # keep collecting; show the error in the UI
                    self.errors = (self.errors + [f'{self.name}: {type(e).__name__}: {e}'])[-3:]
                block = []
            else:
                block.append(line)
        self.alive = False

    def _read_err(self):
        for raw in self.proc.stderr:
            s = raw.decode('utf-8', 'replace').strip()
            if s:
                self.errors = (self.errors + [f'{self.name}: {s}'])[-3:]

    def stop(self):
        try:
            self.proc.kill()
        except Exception:
            pass


# ------------------------------------------------------------------ screen power model

class DisplayModel:
    """Screen power = panel base + slope * brightness%.

    Starts from a typical 14-inch low-power IPS panel. While on battery and quiet, it records
    "rest of system" power per brightness level; once two levels at least 20 points apart have
    enough samples, the slope comes from this machine instead. Stored in ~/.local/state.
    """

    MIN_SAMPLES, MIN_SPREAD, KEEP = 8, 20, 200

    def __init__(self, path=os.path.join(STATE_DIR, 'display.json')):
        self.path = path
        self.buckets = {}
        self.unsaved = 0
        try:
            with open(path) as f:
                data = json.load(f)
            self.buckets = {int(k): [float(x) for x in v] for k, v in data.get('buckets', {}).items()}
        except (OSError, ValueError, AttributeError):
            pass

    def observe(self, brightness, rest_w):
        b = int(round(brightness / 5.0) * 5)
        samples = self.buckets.setdefault(b, [])
        samples.append(round(rest_w, 4))
        del samples[:-self.KEEP]
        self.unsaved += 1
        if self.unsaved >= 20:
            self.save()

    def save(self):
        if not self.unsaved:
            return
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, 'w') as f:
                json.dump({'version': 1, 'buckets': {str(k): v for k, v in self.buckets.items()}}, f)
            self.unsaved = 0
        except OSError:
            pass

    def learned_slope(self):
        pts = [(b, statistics.median(v), min(len(v), 50)) for b, v in self.buckets.items() if len(v) >= self.MIN_SAMPLES]
        if len(pts) < 2 or max(p[0] for p in pts) - min(p[0] for p in pts) < self.MIN_SPREAD:
            return None
        sw = sum(p[2] for p in pts)
        mx = sum(p[0] * p[2] for p in pts) / sw
        my = sum(p[1] * p[2] for p in pts) / sw
        sxx = sum(p[2] * (p[0] - mx) ** 2 for p in pts)
        sxy = sum(p[2] * (p[0] - mx) * (p[1] - my) for p in pts)
        slope = sxy / sxx if sxx else 0.0
        return slope if 0.002 <= slope <= 0.06 else None   # 0.2 to 6 W across the full range

    def status(self):
        levels = sorted(b for b, v in self.buckets.items() if len(v) >= self.MIN_SAMPLES)
        return levels

    def per_pct(self):
        s = self.learned_slope()
        return (s, True) if s is not None else (BACKLIGHT_FULL_W / 100.0, False)

    def estimate(self, brightness):
        slope, learned = self.per_pct()
        return PANEL_BASE_W + slope * brightness, learned


# ------------------------------------------------------------------ CPU core types

class CpuTopology:
    """Core types on hybrid CPUs. Windows' per-CPU "Processor Frequency" (nominal) moves around,
    especially on AC, but each core's highest value is stable: P-cores report a higher base than
    E-cores. The highest value per CPU is kept across runs, since the core layout never changes."""

    def __init__(self, path=os.path.join(STATE_DIR, 'cpus.json')):
        self.path = path
        self.base = {}
        self.dirty = False
        try:
            with open(path) as f:
                self.base = {int(k): float(v) for k, v in json.load(f).get('base_mhz', {}).items()}
        except (OSError, ValueError, AttributeError):
            pass

    def update(self, index, nominal):
        if not bad(nominal) and nominal > self.base.get(index, 0):
            self.base[index] = nominal
            self.dirty = True

    def check(self, ncpu):
        if self.base and (len(self.base) != ncpu or max(self.base) >= ncpu):
            self.base, self.dirty = {}, True      # different CPU than last time

    def save(self):
        if not self.dirty:
            return
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, 'w') as f:
                json.dump({'version': 1, 'base_mhz': {str(k): v for k, v in self.base.items()}}, f)
            self.dirty = False
        except OSError:
            pass

    def types(self):
        """CPU index -> 'P' / 'E' / 'LP-E' / ''. Values within 10% of each other are one type."""
        groups = []
        for v in sorted(set(self.base.values())):
            if groups and v <= groups[-1][-1] * 1.1:
                groups[-1].append(v)
            else:
                groups.append([v])
        names = {2: ['E', 'P'], 3: ['LP-E', 'E', 'P']}.get(len(groups), [''] * len(groups))
        out = {}
        for i, v in self.base.items():
            out[i] = next(names[g] for g, grp in enumerate(groups) if v in grp)
        return out


# ------------------------------------------------------------------ model

class WslProcs:
    """CPU use of the processes inside WSL, read from /proc. powertop runs in WSL, so it can see what
    vmmemWSL (the Windows process that runs the WSL VM) is busy with, and split its power the same
    way Windows process power is split: by CPU time."""

    INTERPRETERS = {'node', 'python', 'python3', 'java', 'ruby', 'perl', 'deno', 'bun'}
    KERNEL = 'Linux kernel and short-lived processes'

    def __init__(self):
        self.prev = {}          # pid -> (start time, CPU ticks)
        self.prev_busy = None   # busy ticks of the whole VM, from /proc/stat
        self.labels = {}        # (pid, start time) -> group label
        self.groups = {}        # label -> [CPU ms/s smoothed, process count]
        self.hz = os.sysconf('SC_CLK_TCK')
        self.me = os.getpid()
        self.last = None

    def label(self, pid, comm):
        if pid == self.me:
            return 'powertop (this program)'
        try:
            with open(f'/proc/{pid}/cmdline', 'rb') as f:
                argv = [a.decode(errors='replace') for a in f.read().split(b'\0') if a]
        except OSError:
            argv = []
        if not argv:                                # kernel threads have no command line
            return self.KERNEL
        exe = os.path.basename(argv[0])
        if exe == 'init' or comm.startswith('Relay('):
            return 'WSL init and Windows-program relays'
        if exe.rstrip('0123456789.') in self.INTERPRETERS:
            args, i = argv[1:], 0
            while i < len(args):
                a = args[i]
                if a == '-jar' and i + 1 < len(args):
                    return f'{exe} {os.path.basename(args[i + 1])}'
                if a == '-m' and i + 1 < len(args):
                    return f'{exe} -m {args[i + 1]}'
                if a in ('-cp', '-classpath', '--class-path'):
                    i += 2
                    continue
                if not a.startswith('-'):
                    return f'{exe} {os.path.basename(a)}'
                i += 1
            return exe
        return comm or exe

    def sample(self, alpha):
        now = time.monotonic()
        dt = now - self.last if self.last else 0.0
        cur, cpu, counts = {}, {}, {}
        try:
            pids = [int(d) for d in os.listdir('/proc') if d.isdigit()]
        except OSError:
            return
        for pid in pids:
            try:
                with open(f'/proc/{pid}/stat') as f:
                    s = f.read()
            except OSError:
                continue
            r = s.rfind(')')
            comm, fields = s[s.find('(') + 1:r], s[r + 2:].split()
            try:
                ticks, start = int(fields[11]) + int(fields[12]), int(fields[19])
            except (IndexError, ValueError):
                continue
            cur[pid] = (start, ticks)
            key = (pid, start)
            lab = self.labels.get(key)
            if lab is None:
                lab = self.labels[key] = self.label(pid, comm)
            counts[lab] = counts.get(lab, 0) + 1
            p = self.prev.get(pid)
            used = ticks - p[1] if p and p[0] == start else ticks if self.last else 0
            cpu[lab] = cpu.get(lab, 0) + max(0, used)
        busy = None
        try:
            with open('/proc/stat') as f:
                v = [int(x) for x in f.readline().split()[1:]]
            busy = v[0] + v[1] + v[2] + v[5] + v[6]     # user, nice, system, irq, softirq
        except (OSError, ValueError, IndexError):
            pass
        if busy is not None and self.prev_busy is not None:
            # CPU not seen in any process still alive: kernel work and processes that already exited
            cpu[self.KERNEL] = cpu.get(self.KERNEL, 0) + max(0, (busy - self.prev_busy) - sum(cpu.values()))
        self.labels = {k: v for k, v in self.labels.items() if k[0] in cur and cur[k[0]][0] == k[1]}
        self.prev, self.prev_busy, self.last = cur, busy, now
        if dt <= 0:
            return
        for lab in set(cpu) | set(self.groups):
            ms = cpu.get(lab, 0) * 1000.0 / self.hz / dt
            g = self.groups.get(lab)
            if g is None:
                self.groups[lab] = [ms, counts.get(lab, 0)]
            else:
                g[0], g[1] = ema(g[0], ms, alpha), counts.get(lab, 0)
                if g[0] < 0.05 and not g[1]:
                    del self.groups[lab]


class Row:
    __slots__ = ('key', 'cat', 'desc', 'power', 'cpu', 'events', 'gpu', 'io', 'platform', 'detail')

    def __init__(self, key, cat, desc, power=NAN, cpu=0.0, events=0.0, gpu=0.0, io=0.0, platform=False, detail=''):
        self.key, self.cat, self.desc, self.power = key, cat, desc, power
        self.cpu, self.events, self.gpu, self.io, self.platform, self.detail = cpu, events, gpu, io, platform, detail


class Device:
    __slots__ = ('id', 'cls', 'name', 'state', 'samples', 'on', 'changes')

    def __init__(self, id_):
        self.id, self.cls, self.name = id_, '', id_
        self.state, self.samples, self.on, self.changes = 0, 0, 0, 0


PI_COUNTERS = {
    'busy': '% Processor Time', 'c1': '% C1 Time', 'c2': '% C2 Time', 'c3': '% C3 Time',
    'c1s': 'C1 Transitions/sec', 'c2s': 'C2 Transitions/sec', 'c3s': 'C3 Transitions/sec',
    'breaks': 'Idle Break Events/sec', 'actual': 'Actual Frequency', 'nominal': 'Processor Frequency',
    'perf': '% Processor Performance', 'limit': '% Performance Limit', 'parked': 'Parking Status',
    'intr': 'Interrupts/sec', 'dpcs': 'DPCs Queued/sec', 'intrpct': '% Interrupt Time', 'dpcpct': '% DPC Time',
}


class Model:
    def __init__(self, display=None):
        self.lock = threading.RLock()
        self.version = 0
        self.fast_blocks = 0
        self.slow_blocks = 0
        self.measured = 0.0
        self.prev_t = None
        self.prev_procs = {}
        self.prev_ctx = {}          # pid -> (start, context switch sum) at the last Thread sample
        self.prev_ctx_t = None
        self.ev_rate = {}           # 'pid:start' -> context switches/s from the last Thread sample pair
        self.prev_energy = {}
        self.rows = {}
        self.cpus = []
        self.all = {}
        self.max_mhz = {}
        self.pkg = self.cores = self.gfx = self.dram = self.psys = self.meter = NAN
        self.rest = NAN             # battery - package - DRAM, smoothed
        self.wakeups = self.interrupts = self.dpcs = self.ctxsw = self.cpu_pct = self.gpu_pct = 0.0
        self.disk = self.net = self.disk_busy = 0.0
        self.engine_types = {}      # GPU engine type -> busiest engine of that type, %
        self.temps = {}
        self.passive = {}
        self.bat = {'present': False}
        self.bat_w = NAN
        self.state = {}
        self.devices = {}
        self.services = {}
        self.wmi_owed = {}          # pid -> CPU time (100 ns) a WMI process spent on the slow collector
        self.display = display or DisplayModel()
        self.topo = CpuTopology()
        self.wsl = WslProcs()
        self.brightness_since = time.time()

    # ---- fast block: counters, processes, battery
    def on_fast(self, lines):
        C, energy, procs, ctx, bats, S = {}, {}, {}, {}, [], {}
        t = None
        for line in lines:
            f = line.split('\t')
            k = f[0]
            try:
                if k == 'C':
                    C.setdefault((f[1], f[2]), {})[f[3]] = float(f[4])
                elif k == 'E':
                    energy[f[1].lower()] = (float(f[2]), float(f[3]))
                elif k == 'P':
                    procs[int(f[1])] = (f[2], to_int(f[3]), to_int(f[4]), to_int(f[5]))
                elif k == 'X':
                    ctx[int(f[1])] = to_int(f[2])
                elif k == 'B':
                    bats.append(f[1:])
                elif k == 'S':
                    S[f[1]] = f[2] if len(f) > 2 else ''
                elif k == 'T':
                    t = int(f[1])
            except (ValueError, IndexError):
                continue
        with self.lock:
            self.state.update(S)
            if t is not None:
                self._fast(t, C, energy, procs, ctx, bats)
            self.fast_blocks += 1
            self.version += 1

    def _fast(self, t, C, energy, procs, ctx, bats):
        first = self.prev_t is None
        dt = 0.0 if first else max(1e-3, (t - self.prev_t) / 1e7)
        alpha = 1 - math.exp(-dt / 4.0) if dt else 1.0
        self.measured += dt
        self.wsl.sample(alpha)

        # CPUs
        pi = {key: C.get(('PI', name), {}) for key, name in PI_COUNTERS.items()}

        def cpu_row(inst):
            return {key: vals.get(inst, NAN) for key, vals in pi.items()}

        cpus = []
        for inst in pi['busy']:
            m = CPU_RX.match(inst)
            if not m:
                continue
            r = cpu_row(inst)
            r['index'] = int(m[1]) * 64 + int(m[2])
            if not bad(r['actual']):
                self.max_mhz[r['index']] = max(self.max_mhz.get(r['index'], 0), r['actual'])
            cpus.append(r)
        if cpus:
            cpus.sort(key=lambda r: r['index'])
            if first:
                self.topo.check(len(cpus))
            for r in cpus:
                self.topo.update(r['index'], r['nominal'])
            types = self.topo.types()
            for r in cpus:
                r['type'] = types.get(r['index'], '')
                r['base'] = self.topo.base.get(r['index'], NAN)
                r['of_base'] = 100 * r['actual'] / r['base'] if not bad(r['actual']) and r.get('base') else NAN
            self.cpus = cpus
            self.all = cpu_row('_Total')
            self.cpu_pct = self.all['busy']
            self.wakeups = sum(r['breaks'] for r in cpus if not bad(r['breaks']))
            self.interrupts = self.all['intr']
            self.dpcs = self.all['dpcs']
        sysc = C.get(('SYS', 'Context Switches/sec'), {})
        self.ctxsw = next(iter(sysc.values()), NAN)

        # RAPL energy: Energy is in picowatt-hours, Time in milliseconds
        dom = {}
        for inst, (e, tm) in energy.items():
            if inst == '_total':
                continue
            prev = self.prev_energy.get(inst)
            self.prev_energy[inst] = (e, tm)
            if not prev:
                continue
            de, dtm = e - prev[0], tm - prev[1]
            if de < 0 or dtm <= 0:
                continue
            w = de * 3.6e-9 / (dtm / 1000.0)
            for suffix, name in (('_pkg', 'pkg'), ('_pp0', 'cores'), ('_pp1', 'gfx'), ('_dram', 'dram'), ('psys', 'psys')):
                if inst.endswith(suffix):
                    dom[name] = dom.get(name, 0.0) + w
        # Raw values for this interval drive the per-row estimates; the header shows the smoothed ones,
        # which match the smoothed rows.
        pkg, cores, gfx, dram = (dom.get(k, NAN) for k in ('pkg', 'cores', 'gfx', 'dram'))
        if not first:
            self.pkg, self.cores = ema(self.pkg, pkg, alpha), ema(self.cores, cores, alpha)
            self.gfx, self.dram = ema(self.gfx, gfx, alpha), ema(self.dram, dram, alpha)
            self.psys = ema(self.psys, dom.get('psys', NAN), alpha)
        self.meter = C.get(('PM', 'Power'), {}).get('_Total', NAN) / 1000.0
        self.temps = {k: v / 10.0 - 273.15 for k, v in C.get(('TZ', 'High Precision Temperature'), {}).items() if v > 0}
        self.passive = C.get(('TZ', '% Passive Limit'), {})
        self.disk = C.get(('DISK', 'Disk Bytes/sec'), {}).get('_Total', 0.0)
        idle = C.get(('DISK', '% Idle Time'), {}).get('_Total', NAN)
        self.disk_busy = 0.0 if bad(idle) else min(100.0, max(0.0, 100.0 - idle))
        self.net = sum(C.get(('NET', 'Bytes Total/sec'), {}).values())

        # GPU: per engine, sum over processes; a process's value is its busiest engine
        per_pid, per_engine, eng_type = {}, {}, {}
        for inst, v in C.get(('GPU', 'Utilization Percentage'), {}).items():
            m = GPU_RX.match(inst)
            if not m:
                continue
            pid, eng = int(m[1]), m[2]
            e = per_pid.setdefault(pid, {})
            e[eng] = e.get(eng, 0.0) + v
            per_engine[eng] = per_engine.get(eng, 0.0) + v
            eng_type[eng] = m[3]
        self.gpu_pct = min(100.0, max(per_engine.values(), default=0.0))
        types = {}
        for eng, v in per_engine.items():
            types[eng_type[eng]] = max(types.get(eng_type[eng], 0.0), min(100.0, v))
        self.engine_types = types
        gpu_by_pid = {pid: min(100.0, max(e.values())) for pid, e in per_pid.items()}

        # battery (WinRT aggregate report): rate is negative while discharging
        b = {'present': bool(bats), 'dis': 0.0, 'chg': 0.0, 'rem': 0.0, 'full': 0.0, 'design': 0.0,
             'online': False, 'charging': False, 'discharging': False}
        for x in bats:
            x = x + [''] * (6 - len(x))
            rate = to_int(x[0])
            if -500000 < rate < 0:
                b['dis'] += -rate / 1000.0
            elif 0 < rate < 500000:
                b['chg'] += rate / 1000.0
            b['rem'] += to_int(x[1]) / 1000.0
            b['full'] += to_int(x[2]) / 1000.0
            b['design'] += to_int(x[3]) / 1000.0
            b['charging'] |= x[4] == 'Charging'
            b['discharging'] |= x[4] == 'Discharging'
            b['online'] |= x[5] in ('Adequate', 'Inadequate')
        self.bat = b
        on_battery = b['present'] and b['discharging'] and b['dis'] > 0
        self.bat_w = ema(self.bat_w, b['dis'], alpha) if on_battery else NAN

        # Context switches arrive with every other block; turn each pair into per-process rates.
        if ctx:
            if self.prev_ctx_t is not None:
                cdt = max(1e-3, (t - self.prev_ctx_t) / 1e7)
                rates = {}
                for pid, (name, start, cpu, io) in procs.items():
                    if pid not in ctx:
                        continue
                    prev = self.prev_ctx.get(pid)
                    if prev and prev[0] == start:
                        base = prev[1]
                    elif start >= self.prev_ctx_t:
                        base = 0
                    else:
                        continue
                    rates[f'{pid}:{start}'] = max(0, ctx[pid] - base) / cdt
                self.ev_rate = rates
            self.prev_ctx = {pid: (procs[pid][1], c) for pid, c in ctx.items() if pid in procs}
            self.prev_ctx_t = t

        if first:
            self.prev_t, self.prev_procs = t, procs
            return

        # "Rest of system" and screen learning: only quiet moments on battery, after the brightness
        # has been steady for 30 s (the battery's reported rate lags behind changes).
        rest = b['dis'] - pkg - z(dram) if on_battery and not bad(pkg) else NAN
        self.rest = ema(self.rest, rest, alpha) if not bad(rest) else NAN
        bright = to_int(self.state.get('brightness')) if self.state.get('brightness') else None
        quiet = (z(self.cpu_pct) < 10 and self.disk_busy < 3 and self.net < 100e3 and self.gpu_pct < 10)
        if not bad(rest) and bright is not None and quiet and time.time() - self.brightness_since > 30:
            self.display.observe(bright, rest)

        # processes. CPU that WMI spent answering the slow collector (it reports how much, per WMI
        # process) moves from that process's row to the collector's own row.
        deltas, moved = [], 0
        owed = self.wmi_owed
        for pid in [p for p in owed if p not in procs]:
            del owed[pid]
        for pid, (name, start, cpu, io) in procs.items():
            prev = self.prev_procs.get(pid)
            if prev and prev[1] == start:
                pcpu, pio = prev[2], prev[3]
            elif start >= self.prev_t:      # started during this interval
                pcpu = pio = 0
            else:
                continue
            used = max(0, cpu - pcpu)
            if owed.get(pid):
                take = min(owed[pid], used)
                owed[pid] -= take
                used -= take
                moved += take
            ev = self.ev_rate.get(f'{pid}:{start}', 0.0)
            iob = max(0, io - pio) / dt
            deltas.append((pid, name, start, used / 1e4 / dt, ev, iob))
        slow_pid = to_int(self.state.get('pid_slow'))
        if moved and any(d[0] == slow_pid for d in deltas):
            deltas = [(p, n, s, c + moved / 1e4 / dt if p == slow_pid else c, e, i) for p, n, s, c, e, i in deltas]
        total_cpu = sum(d[3] for d in deltas)

        a = self.all or {}
        intr_ms = 0.0 if bad(a.get('intrpct')) else a['intrpct'] / 100 * 1000 * len(self.cpus)
        dpc_ms = 0.0 if bad(a.get('dpcpct')) else a['dpcpct'] / 100 * 1000 * len(self.cpus)
        denom = total_cpu + intr_ms + dpc_ms
        rapl = not bad(cores)
        gpu_total = sum(g for p, g in gpu_by_pid.items() if p)
        attributed_gpu = 0.0
        raw = []
        mine_pids = (self.state.get('pid_fast'), self.state.get('pid_slow'))
        for pid, name, start, cpu_ms, ev, iob in deltas:
            g = gpu_by_pid.get(pid, 0.0)
            base = re.sub(r'#\d+$', '', name)
            svc = self.services.get(pid)
            mine = str(pid) in mine_pids
            cat = 'Kernel' if pid == 4 or base in KERNEL_NAMES else 'Service' if svc and not mine else 'Process'
            tag = COLLECTOR_TAG + (', incl. its WMI queries' if pid == slow_pid else '')
            desc = f'{base} [{tag}]' if mine else f'{base} [{svc}]' if svc else base
            power = NAN
            if rapl:
                gw = g / gpu_total * gfx if gpu_total > 0 and not bad(gfx) else 0.0
                attributed_gpu += gw
                power = (cpu_ms / denom if denom > 0 else 0.0) * cores + gw
            if cpu_ms < 0.01 and ev < 0.1 and iob < 1 and g < 0.01:
                continue
            raw.append(Row(f'{pid}:{start}', cat, desc, power, cpu_ms, ev, g, iob))
        if self.cpus:
            p = intr_ms / denom * cores if rapl and denom > 0 else NAN
            raw.append(Row('k:intr', 'Kernel', '[Hardware interrupts (ISRs)]', p, intr_ms, self.interrupts))
            p = dpc_ms / denom * cores if rapl and denom > 0 else NAN
            raw.append(Row('k:dpc', 'Kernel', '[Deferred procedure calls (DPCs)]', p, dpc_ms, self.dpcs))

        def plat(key, desc, w, detail=''):
            if not bad(w):
                raw.append(Row(key, 'Platform', desc, max(0.0, w), platform=True, detail=detail))

        if not bad(gfx):
            plat('p:gfx', 'GPU, idle or not tied to an app', gfx - attributed_gpu)
        if not bad(pkg):
            plat('p:soc', 'SoC uncore (package - cores - GPU)', pkg - z(cores) - z(gfx),
                 'memory controller, fabric, display and media engines, I/O. What drives it: Breakdown tab')
        if not bad(dram):
            plat('p:dram', 'Memory (DRAM)', dram)
        if not bad(rest):
            plat('p:rest', 'Rest of system (battery - package - DRAM)', rest)

        # smooth into displayed rows; idle processes decay, exited ones are dropped
        seen = set()
        for r in raw:
            seen.add(r.key)
            s = self.rows.get(r.key)
            if s is None:
                self.rows[r.key] = r
                continue
            s.power, s.cpu = ema(s.power, r.power, alpha), ema(s.cpu, r.cpu, alpha)
            s.events, s.gpu, s.io = ema(s.events, r.events, alpha), ema(s.gpu, r.gpu, alpha), ema(s.io, r.io, alpha)
            s.desc, s.cat, s.detail = r.desc, r.cat, r.detail
        live = {f'{pid}:{v[1]}' for pid, v in procs.items()}
        for k in list(self.rows):
            if k in seen:
                continue
            s = self.rows[k]
            if k not in live:
                del self.rows[k]
                continue
            s.power = ema(s.power, 0.0 if rapl else NAN, alpha)
            s.cpu, s.events = ema(s.cpu, 0.0, alpha), ema(s.events, 0.0, alpha)
            s.gpu, s.io = ema(s.gpu, 0.0, alpha), ema(s.io, 0.0, alpha)
            if s.cpu < 0.005 and s.events < 0.05 and s.io < 0.5 and s.gpu < 0.005:
                del self.rows[k]

        self.prev_t, self.prev_procs = t, procs

    # ---- slow block: device power states, services, display, battery details
    def on_slow(self, lines):
        names, states, svc, S, wmi = {}, {}, None, {}, {}
        for line in lines:
            f = line.split('\t')
            k = f[0]
            if k == 'N' and len(f) >= 4:
                names[f[1]] = (f[2], f[3])
            elif k == 'D' and len(f) >= 3:
                states[f[1]] = to_int(f[2])
            elif k == 'VRESET':
                svc = {}
            elif k == 'V' and svc is not None and len(f) >= 3:
                svc[to_int(f[1])] = f[2]
            elif k == 'W' and len(f) >= 3:
                wmi[to_int(f[1])] = to_int(f[2])
            elif k == 'S' and len(f) >= 2:
                S[f[1]] = f[2] if len(f) > 2 else ''
        with self.lock:
            for pid, v in wmi.items():
                self.wmi_owed[pid] = self.wmi_owed.get(pid, 0) + v
            if 'brightness' in S and S['brightness'] != self.state.get('brightness'):
                self.brightness_since = time.time()
            self.state.update(S)
            if names:
                devices = {}
                for id_, (cls, name) in names.items():
                    d = self.devices.get(id_) or Device(id_)
                    d.cls, d.name = cls, name
                    devices[id_] = d
                self.devices = devices
            for id_, st in states.items():
                d = self.devices.get(id_)
                if d is None or not 1 <= st <= 4:
                    continue
                if d.samples and st != d.state:
                    d.changes += 1
                d.state = st
                d.samples += 1
                d.on += st == 1
            if svc is not None:
                self.services = svc
            self.slow_blocks += 1
            self.version += 1

    def reset_devices(self):
        with self.lock:
            for d in self.devices.values():
                d.samples = d.on = d.changes = 0

    # ---- helpers for the views
    def devices_where(self, pred):
        return [d for d in self.devices.values() if d.samples and pred(d.cls.lower(), d.name.lower())]

    def collector_events(self):
        return sum(r.events for r in self.rows.values() if COLLECTOR_TAG in r.desc)


def is_wifi(cls, name):
    return cls == 'net' and any(w in name for w in ('wi-fi', 'wireless', 'wlan', '802.11'))


def is_audio(cls, name):
    return (cls == 'media' or 'smart sound' in name or 'audio' in name) and 'bluetooth' not in name


# ------------------------------------------------------------------ tunables

SUB = {
    'none': 'fea3413e-7e05-4911-9a71-700331f1c294', 'proc': '54533251-82be-4824-96c1-47b60b740d00',
    'pcie': '501a4d13-42af-4429-9fd1-a8218c268e20', 'usb': '2a737441-1930-4402-8d77-b2bebba308a3',
    'wifi': '19cbb8fa-5279-450e-9fac-8a3d5fedd0c1', 'sleep': '238c9fa8-0aad-41ed-83f4-97be242c8f20',
    'video': '7516b95f-f776-4464-8c53-06167f40cc99', 'media': '9596fb26-9850-41fd-ac3e-f7c3c00afd4b',
    'esaver': 'de830923-a562-41af-a086-e3a2c6bad2da', 'desktop': '0d7dbae2-4294-402a-ba8e-26777e8488cd',
    'intelgfx': '44f3beca-a7c0-460e-9df2-bb8b99e0cba6',
}
WIFI_SAVING = '12bbebe6-58d6-4636-95bb-3217ef867c1a'


def labels(*names):
    return lambda v: names[v] if 0 <= v < len(names) else str(v)


def secs(v):
    if v == 0:
        return 'Never'
    if v < 60:
        return f'{v} s'
    return f'{v // 60} min' if v % 60 == 0 else f'{v // 60} min {v % 60} s'


def pct(v):
    return f'{v}%'


# description, subgroup, setting GUIDs, is_good(value), good value, bad value, formatter, managed by Lenovo
TUNABLE_SPECS = [
    ('Processor energy/performance preference (EPP)', 'proc',
     ['36687f9e-e3a5-4dbf-b1dc-15eb381c6863', '36687f9e-e3a5-4dbf-b1dc-15eb381c6864', '36687f9e-e3a5-4dbf-b1dc-15eb381c6865'],
     lambda v: v >= 60, 70, 50, pct, True),
    ('Processor boost mode', 'proc', ['be337238-0d82-4146-a960-4f3749d470c7'], lambda v: v in (0, 3), 3, 2,
     labels('Disabled', 'Enabled', 'Aggressive', 'Efficient enabled', 'Efficient aggressive',
            'Aggressive at guaranteed', 'Efficient aggressive at guaranteed'), False),
    ('Processor idle states', 'proc', ['5d76a2ca-e8c0-402f-a133-2158492d58ad'], lambda v: v == 0, 0, 1,
     labels('Enabled', 'Disabled'), False),
    ('PCI Express link state power management (ASPM)', 'pcie', ['ee12f906-d277-404b-b6da-e5fa1a576df5'],
     lambda v: v == 2, 2, 0, labels('Off', 'Moderate power savings', 'Maximum power savings'), False),
    ('USB selective suspend', 'usb', ['48e6b7a6-50f5-4782-a5d4-53bb8f07e226'], lambda v: v == 1, 1, 0,
     labels('Disabled', 'Enabled'), False),
    ('USB 3 link power management', 'usb', ['d4e98f31-5ffe-4ce1-be31-1b38b384c009'], lambda v: v == 3, 3, 1,
     labels('Off', 'Minimum power savings', 'Moderate power savings', 'Maximum power savings'), False),
    ('Wi-Fi adapter power saving mode', 'wifi', [WIFI_SAVING], lambda v: v == 3, 3, 0,
     labels('Maximum performance', 'Low power saving', 'Medium power saving', 'Maximum power saving'), False),
    ('Intel graphics power plan', 'intelgfx', ['3619c3f2-afb2-4afc-b0e9-e7fef372de36'], lambda v: v == 0, 0, 1,
     labels('Maximum battery life', 'Balanced', 'Maximum performance'), False),
    ('Device idle policy', 'none', ['4faab71a-92e5-4726-b531-224559672d19'], lambda v: v == 1, 1, 0,
     labels('Performance', 'Power savings'), False),
    ('Network connectivity in standby', 'none', ['f15576e8-98b7-4186-b944-eafa664402d9'], lambda v: v == 0, 0, 1,
     labels('Disabled', 'Enabled', 'Managed by Windows'), False),
    ('Wake timers', 'sleep', ['bd3b718a-0680-4d9d-8ab2-e1d2b4ac806d'], lambda v: v != 1, 2, 1,
     labels('Disabled', 'Enabled', 'Important only'), False),
    ('Turn off display after', 'video', ['3c0bc021-c8a8-4e07-a973-6b14cbcb2b7e'], lambda v: 0 < v <= 300, 180, 900, secs, False),
    ('Sleep after', 'sleep', ['29f6c1db-86da-48c5-9fdb-f2b67b1f44da'], lambda v: 0 < v <= 900, 600, 0, secs, False),
    ('Video playback quality bias', 'media', ['10778347-1370-4ee0-8bbd-33bdacaade49'], lambda v: v == 0, 0, 1,
     labels('Power-saving bias', 'Performance bias'), False),
    ('When playing video', 'media', ['34c7b99f-9a6d-4b3c-8dc7-b6693b78cef4'], lambda v: v == 2, 2, 1,
     labels('Optimize video quality', 'Balanced', 'Optimize power savings'), False),
    ('Energy saver policy', 'esaver', ['5c5bb349-ad29-4ee2-9d0b-2b25270f7a81'], lambda v: v == 1, 1, 0,
     labels('User', 'Aggressive'), False),
    ('Energy saver turns on at battery level', 'esaver', ['e69653ca-cf7f-4f05-aa73-cb833fa90ad4'],
     lambda v: v >= 20, 30, 10, pct, False),
    ('Desktop background slideshow', 'desktop', ['309dce9b-bef4-4119-9921-a851fb12f0f4'], lambda v: v == 1, 1, 0,
     labels('Running', 'Paused'), False),
]


class Tunable:
    def __init__(self, desc, sub, settings, is_good, good_value, bad_value, fmt, lenovo=False, overlay=False):
        self.desc, self.sub, self.settings = desc, SUB.get(sub, sub), settings
        self.is_good, self.good_value, self.bad_value, self.fmt = is_good, good_value, bad_value, fmt
        self.lenovo, self.overlay = lenovo, overlay
        self.exists = False
        self.external = False       # changed by something other than powertop during this session
        self.written = None         # values powertop itself last wrote
        self.dc, self.ac, self.orig = [], [], None


class Tunables:
    def __init__(self, model):
        self.model = model
        self.items = [Tunable('Windows power mode (change it in Settings > Power & battery)',
                              None, [], None, None, None, None, overlay=True)]
        self.items += [Tunable(*spec) for spec in TUNABLE_SPECS]
        self.scheme = '?'
        self.log = []
        self.loaded = False
        self.lock = threading.Lock()

    def refresh(self):
        try:
            out = run_win([POWERCFG, '/qh', 'SCHEME_CURRENT']).stdout.decode('utf-8', 'replace')
        except Exception:
            return
        vals, cur = {}, None
        for line in out.splitlines():
            m = re.search(r'Power Setting GUID: ([0-9a-fA-F-]{36})', line)
            if m:
                cur = m[1].lower()
                continue
            m = re.search(r'Current (AC|DC) Power Setting Index: 0x([0-9a-fA-F]+)', line)
            if m and cur:
                vals.setdefault(cur, {})[m[1]] = int(m[2], 16)
        m = re.search(r'Power Scheme GUID: [0-9a-fA-F-]{36}\s+\((.*)\)', out)
        with self.lock:
            if m:
                self.scheme = m[1].strip()
            for t in self.items:
                if t.overlay:
                    continue
                got = [vals.get(s) for s in t.settings]
                t.exists = all(g and 'DC' in g for g in got)
                if not t.exists:
                    continue
                dc = [g['DC'] for g in got]
                if t.dc and dc != t.dc and dc != t.written:
                    t.external = True
                t.dc, t.ac = dc, [g.get('AC', 0) for g in got]
                if t.orig is None:
                    t.orig = list(dc)
            self.loaded = True

    def refresh_async(self):
        threading.Thread(target=self.refresh, daemon=True).start()

    def visible(self):
        with self.lock:
            return [t for t in self.items if (self.overlay_known() if t.overlay else t.exists)]

    def overlay_known(self):
        return 'overlay_dc' in self.model.state

    def managed(self, t):
        """Why powertop leaves this setting alone, or None if it may change it."""
        if t.overlay:
            return 'Windows'
        if t.lenovo and lenovo_thermal_running():
            return 'Lenovo'
        if t.external:
            return 'Changed'
        return None

    def good(self, t):
        if t.overlay:
            return self.model.state.get('overlay_dc', '').lower() == EFFICIENCY
        return all(t.is_good(v) for v in t.dc)

    @staticmethod
    def _join(vals, fmt):
        if not vals:
            return ''
        return fmt(vals[0]) if all(v == vals[0] for v in vals) else ' / '.join(fmt(v) for v in vals)

    def dc_text(self, t):
        return overlay_name(self.model.state.get('overlay_dc')) if t.overlay else self._join(t.dc, t.fmt)

    def ac_text(self, t):
        return overlay_name(self.model.state.get('overlay_ac')) if t.overlay else self._join(t.ac, t.fmt)

    def dc_value(self, guid):
        for t in self.items:
            if guid in t.settings and t.exists:
                return t.dc[t.settings.index(guid)]
        return None

    def toggle(self, t):
        """Flip a tunable's battery value between its power-saving value and its startup value
        (or a stock non-saving value if it started out good). Settings owned by Windows' power mode,
        Lenovo's thermal service, or changed by something else this session are left alone."""
        why = self.managed(t)
        if why == 'Windows':
            return 'Power mode can only be changed in Settings > System > Power & battery.'
        if why == 'Lenovo':
            return ('Managed by Lenovo\'s thermal service: it rewrites this whenever the charger is plugged in or out. '
                    'powertop leaves it alone.')
        if why == 'Changed':
            return 'Something other than powertop changed this setting during this session, so powertop leaves it alone.'
        if not t.exists:
            return 'Not available on this machine'
        before = self.dc_text(t)
        good = self.good(t)
        targets = []
        for i, setting in enumerate(t.settings):
            orig = t.orig[i] if t.orig else t.dc[i]
            targets.append((t.bad_value if t.is_good(orig) else orig) if good else t.good_value)
        t.written = targets
        for setting, target in zip(t.settings, targets):
            r = run_win([POWERCFG, '/setdcvalueindex', 'SCHEME_CURRENT', t.sub, setting, str(target)])
            if r.returncode != 0:
                err = (r.stdout + r.stderr).decode('utf-8', 'replace').strip().splitlines()
                return f'powercfg failed for "{t.desc}": {err[-1] if err else r.returncode}'
        run_win([POWERCFG, '/setactive', 'SCHEME_CURRENT'])
        self.refresh()
        after = self.dc_text(t)
        self.log.append(f'{t.desc} (on battery): {before} -> {after}')
        return f'{t.desc} on battery: {before} -> {after}'


# ------------------------------------------------------------------ estimates

def estimate_rest(m, tun):
    """Modelled split of "rest of system". Returns (items, measured_rest); items are
    (name, watts, basis) and end with the unaccounted remainder when the rest is measured."""
    items = []
    st = m.state
    bright = to_int(st.get('brightness')) if st.get('brightness') else None
    size = st.get('panel_in', '')
    hz = (st.get('refresh') or '').split()
    panel = ' '.join(x for x in (f'{size}"' if size else '', st.get('resolution', ''),
                                 f'{hz[0]} Hz' if hz else '') if x)
    if bright is not None:
        w, learned = m.display.estimate(bright)
        basis = f'brightness {bright}%, {panel}; ' + ('learned from this machine' if learned
                                                     else 'typical 14" low-power IPS panel')
        items.append(('Screen (panel + backlight)', w, basis))

    wifi = m.devices_where(is_wifi)
    if wifi:
        if any(d.state == 1 for d in wifi):
            mode = tun.dc_value(WIFI_SAVING) if tun else None
            idle = WIFI_IDLE_W.get(mode if mode is not None else 3, 0.07)
            active = WIFI_ACTIVE_W * min(1.0, m.net / 2e6)
            items.append(('Wi-Fi', idle + active, f'on, {nbytes(m.net)}/s traffic'
                          + (f', power saving {mode}/3' if mode is not None else '')))
        else:
            items.append(('Wi-Fi', 0.005, 'adapter asleep'))

    items.append(('SSD', SSD_IDLE_W + SSD_ACTIVE_W * m.disk_busy / 100, f'{m.disk_busy:.1f}% busy, {nbytes(m.disk)}/s'))

    audio = m.devices_where(is_audio)
    if audio:
        on = any(d.state == 1 for d in audio)
        items.append(('Audio hardware', AUDIO_ON_W if on else 0.01,
                      'on (D0); Intel\'s audio DSP idles internally when nothing plays' if on else 'asleep'))
    cams = m.devices_where(lambda c, n: c == 'camera')
    if any(d.state == 1 for d in cams):
        items.append(('Camera', CAMERA_ON_W, 'camera is on'))

    rest = m.rest
    total = m.bat_w
    if not bad(total):
        items.append(('Power conversion losses', LOSS_FRACTION * total, f'~{LOSS_FRACTION:.0%} of total draw (typical)'))
    if not bad(rest):
        left = rest - sum(w for _, w, _ in items)
        items.append(('Unaccounted', left, 'embedded controller, sensors, USB devices, keyboard light, estimate error'))
    return items, rest


def uncore_drivers(m):
    """What keeps the SoC uncore busy. There is no sensor that splits it, so these are indicators."""
    out = []
    wk = m.wakeups
    if z(m.cpu_pct) >= 50:
        out.append((f'CPU busy {m.cpu_pct:.0f}%', ('HIGH', 'red'),
                    'busy cores keep the fabric and memory controller awake and moving data'))
    else:
        out.append((f'Wakeups {wk:,.0f}/s', grade(wk, 1000, 2500),
                    'each wakeup pulls the fabric and memory controller out of deep package sleep'))
    hz = (m.state.get('refresh') or '').split()
    if hz:
        drr = f', dynamic {hz[1]}-{hz[2]} Hz supported' if len(hz) >= 3 and hz[1] != hz[2] else ''
        out.append((f'Screen on, {hz[0]} Hz{drr}', ('ON', ''),
                    'the display engine reads memory every refresh; a static screen lets it rest'))
    video = max(m.engine_types.get(k, 0.0) for k in ('VideoDecode', 'VideoProcessing', 'VideoEncode', 'VideoProcessor')) \
        if m.engine_types else 0.0
    out.append((f'Video engines {video:.0f}% busy', ('IDLE', 'grn') if video < 1 else ('ACTIVE', 'yel'),
                'video playback, calls, or screen recording'))
    out.append((f'GPU 3D {m.engine_types.get("3D", 0.0):.0f}% busy', grade(m.engine_types.get('3D', 0.0), 5, 30, ('LOW', 'SOME', 'BUSY')),
                'animations, browsers, games'))
    npu = m.devices_where(lambda c, n: c == 'computeaccelerator' or 'npu' in n)
    if npu:
        on = any(d.state == 1 for d in npu)
        out.append(('NPU ' + ('on' if on else 'off'), ('ON', 'yel') if on else ('OFF', 'grn'),
                    'AI features such as Studio Effects or Recall'))
    usb4 = m.devices_where(lambda c, n: 'usb4' in n or 'thunderbolt' in n)
    if usb4:
        on = any(d.state == 1 for d in usb4)
        out.append(('USB4 / Thunderbolt ' + ('awake' if on else 'asleep'), ('ON', 'yel') if on else ('OFF', 'grn'),
                    'wakes when something is plugged into a USB-C port'))
    if not bad(m.dram):
        out.append((f'Memory {watts(m.dram)}', grade(m.dram, 0.35, 0.8, ('LOW', 'MODERATE', 'HIGH')),
                    'tracks memory traffic: busy apps and the screen'))
    return out


def device_note(d):
    """Plain-language note for one device: (text, style)."""
    cls, name = d.cls.lower(), d.name.lower()
    frac = d.on / d.samples if d.samples else 0.0
    if d.state != 1 and frac == 0:
        return ('asleep', 'grn')
    if 0 < frac < 1:
        return ('sleeps when idle', 'grn')
    if cls == 'camera':
        return ('camera on: an app may be using it', 'red')
    if is_audio(cls, name):
        return ('on; Intel audio stays in D0 and idles internally', 'dim')
    if 'usb4' in name or 'thunderbolt' in name:
        return ('awake: something plugged into USB-C?', 'yel')
    if cls in ('usb', 'usbdevice'):
        if 'host controller' in name or 'root hub' in name:
            return ('awake because a USB device on it is active', 'dim')
        return ('USB device not suspending: keeps its controller awake', 'yel')
    if cls == 'computeaccelerator':
        return ('NPU awake: an AI feature is running', 'yel')
    if cls == 'biometric':
        return ('fingerprint reader awake', 'yel')
    if cls == 'bluetooth':
        return ('Bluetooth on', 'dim')
    return ('expected', 'dim')


def savings(m, tun):
    """Biggest levers right now: list of (watts saved, text)."""
    out = []
    total = m.bat_w if not bad(m.bat_w) else NAN
    bright = to_int(m.state.get('brightness')) if m.state.get('brightness') else None
    if bright is not None and bright > 20:
        slope, learned = m.display.per_pct()
        drop = min(20, bright - 10)
        out.append((slope * drop, f'Screen brightness {bright}% -> {bright - drop}%'
                    + ('' if learned else ' (typical panel; learns your panel as you change brightness on battery)')))
    apps = sorted((r for r in m.rows.values() if not r.platform and r.cat != 'Kernel' and COLLECTOR_TAG not in r.desc
                   and not bad(r.power)), key=lambda r: r.power, reverse=True)
    for r in apps[:2]:
        if not bad(total) and r.power >= 0.03 * total:
            out.append((r.power, f'Close or pause {r.desc} ({r.cpu:.0f} ms/s CPU)'))
    if any(d.state == 1 for d in m.devices_where(lambda c, n: c == 'camera')):
        out.append((CAMERA_ON_W, 'Close the app using the camera'))
    if m.net > 500e3:
        out.append((WIFI_ACTIVE_W * min(1.0, m.net / 2e6), f'Pause network transfers ({nbytes(m.net)}/s)'))
    if m.wakeups > 2500:
        top = sorted(m.rows.values(), key=lambda r: r.events, reverse=True)[:3]
        out.append((0.0, 'Wakeups are high; most events come from ' + ', '.join(f'{r.desc} {r.events:.0f}/s' for r in top)))
    hz = (m.state.get('refresh') or '').split()
    if hz and to_int(hz[0]) > 60:
        out.append((0.3, f'Lower the refresh rate from {hz[0]} Hz to 60 Hz (Settings > Display > Advanced display)'))
    pctv = 100 * m.bat.get('rem', 0) / m.bat['full'] if m.bat.get('full') else NAN
    if m.state.get('energysaver') == 'Off' and not bad(pctv) and pctv < 30 and m.bat.get('discharging'):
        out.append((0.0, 'Turn on Energy saver (dims the screen, limits background work)'))
    out.sort(key=lambda x: -x[0])
    return out


def gained_minutes(m, saved):
    total, rem = m.bat_w, m.bat.get('rem', 0.0)
    if bad(total) or saved <= 0 or saved >= total or rem <= 0:
        return NAN
    return (rem / (total - saved) - rem / total) * 60


# ------------------------------------------------------------------ views

class View:
    def __init__(self):
        self.head = []
        self.body = []
        self.selectable = False


def heat(frac, text):
    if bad(frac):
        return (text, '')
    return (text, 'red' if frac >= 0.5 else 'yel' if frac >= 0.2 else '')


def battery_lines(m):
    b = m.bat
    full = b.get('full', 0.0)
    if not b.get('present'):
        return [L('No battery found.' if m.fast_blocks else 'Measuring...')]
    pctv = 100 * b['rem'] / full if full > 0 else NAN
    if b['discharging'] and not bad(m.bat_w):
        out = [L('The battery reports a discharge rate of ', (watts(m.bat_w), 'b')),
               L('The estimated remaining time is ', (hm(b['rem'] / m.bat_w), 'b'),
                 f' ({num(pctv, ".0f")}%, {b["rem"]:.1f} of {num(full, ".1f")} Wh)')]
    elif b['charging']:
        out = [L(f'On AC power. Battery charging at {watts(b["chg"])} ({num(pctv, ".0f")}%).')]
    elif b['discharging']:
        out = [L(f'On battery ({num(pctv, ".0f")}%). Waiting for the first discharge rate reading.')]
    else:
        out = [L(f'On AC power. Battery not charging ({num(pctv, ".0f")}%).')]
    if m.state.get('energysaver') == 'On':
        out[-1].append(('  Energy saver is on.', 'grn'))
    return out


def view_overview(m, tun, sort):
    v = View()
    v.head += battery_lines(m)
    v.head.append(L())
    v.head.append(L('Summary: ', (f'{m.wakeups:.1f}', 'b'),
                    f' wakeups/s, {num(m.interrupts, ".0f")} interrupts/s, {num(m.ctxsw, ".0f")} context switches/s, '
                    f'{num(m.cpu_pct)}% CPU, {m.gpu_pct:.1f}% GPU'))
    if not bad(m.pkg):
        v.head.append(L(f'CPU package {watts(m.pkg)} (cores {watts(m.cores)}, GPU {watts(m.gfx)}, '
                        f'uncore {watts(m.pkg - z(m.cores) - z(m.gfx))})   DRAM {watts(m.dram)}'
                        + ('' if bad(m.psys) else f'   Platform (PSys) {watts(m.psys)}')))
    elif m.fast_blocks > 1:
        v.head.append(L('No RAPL energy counters found: per-process power estimates are not available.'))
    temp = f'{max(m.temps.values()):.1f} °C' if m.temps else '-'
    mode = overlay_name(m.state.get('overlay_dc' if m.bat.get('discharging') else 'overlay_ac'))
    v.head.append(L(f'Power mode: {mode}   Plan: {tun.scheme}   Temp: {temp}   '
                    f'Energy saver: {m.state.get("energysaver", "-")}'))
    v.head.append(L())
    cols = ['Power est.', 'CPU ms/s', 'Events/s', 'GPU %', 'I/O/s']
    cols[sort] += '*'
    v.head.append(L((f'{cols[0]:>11} {cols[1]:>9} {cols[2]:>9} {cols[3]:>6} {cols[4]:>9}  {"Category":<9} Description', 'b')))

    keys = [
        lambda r: r.cpu / 1e6 if bad(r.power) else r.power,
        lambda r: r.cpu, lambda r: r.events, lambda r: r.gpu, lambda r: r.io,
    ]
    total = m.bat_w if not bad(m.bat_w) else m.pkg
    rows = sorted(m.rows.values(), key=lambda r: (keys[sort](r), r.cpu), reverse=True)
    for r in rows:
        pw = f'{watts(r.power):>11}'
        pw = heat(r.power / total, pw) if not bad(r.power) and not bad(total) and total > 0 else (pw, '')
        if r.platform:
            v.body.append(L(pw, f' {"":>9} {"":>9} {"":>6} {"":>9}  ', (f'{r.cat:<9}', 'cyan'), f' {r.desc}'))
            if r.key == 'p:rest':
                v.body += rest_children(m, tun)
            elif r.key == 'p:soc':
                v.body += uncore_children(m)
            elif r.detail:  # second line uses the full width, not just the Description column
                v.body.append(L('  ', (r.detail, 'dim')))
        else:
            gpu = f'{r.gpu:.1f}' if r.gpu >= 0.05 else ''
            io = nbytes(r.io) if r.io >= 1 else ''
            v.body.append(L(pw, f' {r.cpu:>9.1f} {r.events:>9.1f} {gpu:>6} {io:>9}  {r.cat:<9} {r.desc}'))
            if r.desc.startswith('vmmem'):
                v.body += wsl_children(m, r)
    return v


def child(last, power, cpu, *desc):
    """A sub-row under an Overview row: what that row is made of."""
    return L(f'{power:>11} {cpu:>9} {"":>9} {"":>6} {"":>9}  {"":<9} ', ('└─ ' if last else '├─ ', 'dim'), *desc)


def rest_children(m, tun):
    items, _ = estimate_rest(m, tun)
    items = [i for i in items if abs(i[1]) >= 0.005]
    out = []
    for n, (name, w, basis) in enumerate(items):
        last = n == len(items) - 1
        if name == 'Unaccounted' and w < -0.05:
            out.append(child(last, f'-{approx(-w)[1:]}', '', (name, 'yel'),
                             ('  estimates exceed the measurement: the screen model is probably too high', 'dim')))
        else:
            out.append(child(last, approx(w), '', name, (f'  {basis}', 'dim')))
    return out


def uncore_children(m):
    out = [L(f'{"":>11} {"":>9} {"":>9} {"":>6} {"":>9}  {"":<9} ',
             ('No sensor splits it into parts. What drives it:', 'dim'))]
    drivers = uncore_drivers(m)
    for n, (text, (g, style), why) in enumerate(drivers):
        out.append(child(n == len(drivers) - 1, '', '', f'{text:<46} ', (f'{g:<9}', style)))
    return out


def wsl_children(m, r, shown=5):
    """vmmemWSL split by the CPU time of the processes inside WSL."""
    if not (r.cpu >= 20 or (not bad(r.power) and r.power >= 0.03)):
        return []
    groups = sorted(m.wsl.groups.items(), key=lambda kv: -kv[1][0])
    total = sum(g[0] for _, g in groups)
    if total <= 0:
        return []
    top = [(lab, g) for lab, g in groups[:shown] if g[0] >= 0.01 * total]
    rest = [g for lab, g in groups if (lab, g) not in top]
    if rest:
        top.append((f'other ({sum(g[1] for g in rest)} processes)', [sum(g[0] for g in rest), 0]))
    out = []
    for n, (lab, (ms, count)) in enumerate(top):
        share = ms / total
        power = watts(r.power * share) if not bad(r.power) else ''
        out.append(child(n == len(top) - 1, power, f'{ms:.1f}', lab + (f' ×{count}' if count > 1 else '')))
    return out


def view_breakdown(m, tun):
    v = View()
    total = m.bat_w
    v.head.append(L(('Where the power goes', 'b'), '   measured = sensor reading, ~ = estimate from a model'))
    v.head.append(L())

    def share(w):
        return f'{100 * w / total:5.0f}%  {bar(w / total, 20)}' if not bad(total) and total > 0 and not bad(w) else ''

    def row(w, label, sub=False, style=''):
        # One fixed-width label column, so every share and bar starts in the same place.
        label = ('  ' + label) if sub else label
        return L(f'  {watts(w):>10}  ', (f'{label:<46}', style), f' {share(w)}')

    if not bad(total):
        v.body.append(row(total, 'Battery discharge (measured)', style='b'))
    else:
        v.body.append(L('  On AC power or no discharge reading yet: the battery split below only works on battery power.'))
    if not bad(m.pkg):
        unc = m.pkg - z(m.cores) - z(m.gfx)
        v.body.append(row(m.pkg, 'CPU package (measured)'))
        v.body.append(row(m.cores, 'cores: running apps (per app: Overview)', sub=True))
        v.body.append(row(m.gfx, 'integrated GPU', sub=True))
        v.body.append(row(unc, 'uncore: fabric, memory controller, I/O', sub=True))
    if not bad(m.dram):
        v.body.append(row(m.dram, 'Memory / DRAM (measured)'))
    items, rest = estimate_rest(m, tun)
    if not bad(rest):
        v.body.append(row(rest, 'Rest of system (battery - package - DRAM)'))
    v.body.append(L())
    v.body.append(L(('Rest of system, estimated split', 'b'), '  (no sensors here; typical values scaled by what this machine reports)'))
    for name, w, basis in items:
        if name == 'Unaccounted':
            style = 'yel' if w < -0.05 else 'dim'
            text = approx(w) if w >= 0 else f'-{approx(-w)[1:]}'
            note = basis if w >= -0.05 else 'estimates exceed the measurement: the screen model is probably too high'
            v.body.append(L(f'  {text:>10}  ', (f'{name:<28}', style), (note, 'dim')))
        else:
            v.body.append(L(f'  {approx(w):>10}  {name:<28}', (basis, 'dim')))
    levels = m.display.status()
    slope, learned = m.display.per_pct()
    v.body.append(L(('  Screen model: ', 'dim'),
                    ((f'learned, {slope * 1000:.0f} mW per brightness point' if learned else
                      f'default, {slope * 1000:.0f} mW per brightness point; learning from brightness levels '
                      f'{levels or "none yet"} (requires two levels 20+ apart, on battery, while idle)'), 'dim')))
    v.body.append(L())
    v.body.append(L(('SoC uncore: what keeps it busy', 'b'), '  (no sensor splits uncore power; these are the drivers)'))
    for text, (g, style), why in uncore_drivers(m):
        v.body.append(L(f'  {text:<46} ', (f'{g:<9}', style), (why, 'dim')))
    v.body.append(L())
    v.body.append(L(('Biggest levers right now', 'b'), '  (estimates; time gained is at the current draw)'))
    levers = savings(m, tun)
    if not levers:
        v.body.append(L(('  Nothing stands out. The system is close to its idle floor.', 'grn')))
    for i, (w, text) in enumerate(levers[:6], 1):
        gain = gained_minutes(m, w)
        amount = (approx(w) + (f', +{gain:.0f} min' if not bad(gain) else '')) if w > 0 else ''
        v.body.append(L(f'  {i}. {text}', (f'   {amount}' if amount else '', 'grn')))
    return v


def view_idle(m):
    v = View()
    cpus = m.cpus
    if cpus:
        idle_c = [r for r in cpus if not bad(r['c3'])]
        deep = sum(r['c3'] for r in idle_c)
        sleep = sum(z(r['c1']) + z(r['c2']) + z(r['c3']) for r in idle_c)
        deep_share = 100 * deep / sleep if sleep > 0 else NAN
        busy = z(m.cpu_pct)
        # Wakeups are exits from a sleep state, so they only mean something when cores are mostly idle:
        # a core that is always busy never sleeps and is never woken.
        if busy >= 90:
            v.head.append(L(('Verdict: ', 'b'), ('BUSY', 'yel'),
                            f' - cores are idle only {100 - busy:.1f}% of the time, too little to judge their sleep states.'))
        else:
            g = grade(100 - deep_share, 10, 30, ('GOOD', 'FAIR', 'POOR'))
            v.head.append(L(('Verdict: ', 'b'), (g[0], g[1]),
                            f' - when idle, cores spend {num(deep_share, ".0f")}% of the time in the deepest sleep state (C3).'))
        mine = m.collector_events()
        if busy >= 50:
            v.head.append(L('Wakeups: ', (f'{m.wakeups:,.0f}/s ', 'b'),
                            f'(times a core left a sleep state). Not graded: cores are busy {busy:.0f}% of the time, '
                            f'so they rarely sleep and rarely need waking.'))
        else:
            gw = grade(m.wakeups, 1000, 2500)
            v.head.append(L('Wakeups: ', (f'{m.wakeups:,.0f}/s ', 'b'), (gw[0], gw[1]),
                            ' (times a core left a sleep state; under 1,000/s is very good, over 2,500/s costs battery).'))
        top = sorted((r for r in m.rows.values() if COLLECTOR_TAG not in r.desc), key=lambda r: r.events, reverse=True)[:4]
        if top:
            v.head.append(L('Most events (context switches, interrupts; these wake cores only when cores are idle): '
                            + ', '.join(f'{r.desc.split(" [")[0]} {r.events:,.0f}/s' for r in top)
                            + f'. powertop itself causes about {mine:.0f}/s.'))
        p_cores = [r for r in cpus if r.get('type') == 'P']
        if p_cores:
            parked = sum(1 for r in p_cores if r.get('parked', 0) > 0)
            note = ('good: light work stays on the efficient E-cores' if parked == len(p_cores)
                    else 'some P-cores are active: an app is asking for speed, or the system is on AC')
            v.head.append(L(f'P-cores parked: {parked} of {len(p_cores)} ({note}).'))
        v.head.append(L(('C-states are CPU sleep levels: deeper = less power but slower to wake. Every wakeup pulls a core '
                         'out of sleep, and frequent wakeups keep it from reaching the deep states.', 'dim')))
    v.head.append(L())
    v.head.append(L((f'{"CPU":>5} {"Type":<5} {"Busy %":>7} {"C1 %":>7} {"C2 %":>7} {"C3 %":>7} {"C1/s":>9} {"C2/s":>9} '
                     f'{"C3/s":>9} {"Wakeups/s":>10} {"Intr/s":>8}  C3 residency', 'b')))

    def add(r, name):
        c3 = r.get('c3', NAN)
        idle = 100 - z(r.get('busy'))
        style = '' if bad(c3) or idle <= 0 else 'grn' if c3 / idle >= 0.9 else 'yel' if c3 / idle >= 0.7 else 'red'
        line = L(f'{name:>5} {r.get("type", ""):<5} {num(r.get("busy")):>7} {num(r.get("c1")):>7} {num(r.get("c2")):>7} ',
                 (f'{num(c3):>7}', style),
                 f' {num(r.get("c1s")):>9} {num(r.get("c2s")):>9} {num(r.get("c3s")):>9} {num(r.get("breaks")):>10} '
                 f'{num(r.get("intr"), ".0f"):>8}  {bar(c3 / 100, 20)}')
        if r.get('parked', 0) > 0:
            line.append((' parked', 'dim'))
        v.body.append(line)

    for r in cpus:
        add(r, str(r['index']))
    if cpus:
        v.body.append(L())
        add(m.all, 'All')
    return v


def view_freq(m):
    v = View()
    a = m.all or {}
    cpus = m.cpus
    if cpus:
        busy = [r for r in cpus if z(r['busy']) > 1 and not bad(r['of_base'])]
        turbo = [r for r in busy if r['of_base'] > 103]
        limited = [r for r in cpus if not bad(r['limit']) and r['limit'] < 100]
        avg_of_base = (sum(r['of_base'] * r['busy'] for r in busy) / sum(r['busy'] for r in busy)) if busy else NAN
        if len(turbo) > len(cpus) / 2:
            g, why = ('HIGH', 'red'), f'{len(turbo)} of {len(cpus)} CPUs are boosting above base speed (fast, but costly on battery)'
        elif turbo:
            g, why = ('FAIR', 'yel'), f'{len(turbo)} CPU(s) boosting above base speed'
        else:
            g, why = ('GOOD', 'grn'), 'busy cores run at or below base speed, nothing is boosting'
        v.head.append(L(('Verdict: ', 'b'), g, f' for battery - {why}.'))
        v.head.append(L(f'Busy cores average {num(avg_of_base, ".0f")}% of their base speed; CPU busy {num(a.get("busy"))}% overall.'))
        if limited:
            v.head.append(L((f'{len(limited)} CPU(s) are held below their requested speed (power, thermal, or policy limit). '
                             'On battery this is usually intentional.', 'yel')))
        p_cores = [r for r in cpus if r.get('type') == 'P']
        if p_cores:
            parked = sum(1 for r in p_cores if r.get('parked', 0) > 0)
            v.head.append(L(f'P-cores parked: {parked} of {len(p_cores)}. Base = highest nominal speed Windows has '
                            'reported for that core; "Max seen" = fastest it ran this session.'))
        v.head.append(L(('Lower clock speed uses less power per unit of work. Windows raises it when work arrives; '
                         'brief boosts are normal, constant boosting drains the battery.', 'dim')))
    v.head.append(L())
    v.head.append(L((f'{"CPU":>5} {"Type":<5} {"Actual MHz":>11} {"Max seen":>9} {"Base MHz":>9} {"% of base":>10} {"Limit %":>8} '
                     f'{"Busy %":>7}', 'b')))
    top = max([r['actual'] for r in cpus if not bad(r['actual'])] + [1])
    for r in cpus:
        lim = f'{num(r["limit"], ".0f"):>8}'
        ob = f'{num(r["of_base"], ".0f"):>10}'
        line = L(f'{r["index"]:>5} {r.get("type", ""):<5} {num(r["actual"], ".0f"):>11} '
                 f'{num(m.max_mhz.get(r["index"], NAN), ".0f"):>9} {num(r.get("base", NAN), ".0f"):>9} ',
                 (ob, 'red' if not bad(r['of_base']) and r['of_base'] > 103 and z(r['busy']) > 1 else ''), ' ',
                 (lim, 'yel' if not bad(r['limit']) and r['limit'] < 100 else ''),
                 f' {num(r["busy"]):>7}  {bar(r["actual"] / top, 24)}')
        if r.get('parked', 0) > 0:
            line.append((' parked', 'dim'))
        v.body.append(line)
    return v


def view_devices(m):
    v = View()
    b, st = m.bat, m.state
    full, design = b.get('full', 0.0), b.get('design', 0.0)
    v.head.append(L(('Battery', 'b')))
    if b.get('present'):
        state = 'charging' if b['charging'] else 'discharging' if b['discharging'] else 'on AC, not charging'
        rate = f'{watts(b["chg"])} in' if b['charging'] else f'{watts(b["dis"])} out' if b['discharging'] else '-'
        wear = max(0.0, 100 * (1 - full / design)) if full > 0 and design > 0 else NAN
        cyc = f', {st["cycles"]} cycles' if st.get('cycles') else ''
        volts = to_int(st.get('voltage_mv')) / 1000.0
        v.head.append(L(f'  {st.get("battery_name") or "Battery"}   state: {state}   rate: {rate}   '
                        f'voltage: {num(volts if volts else NAN, ".2f")} V'))
        gw = grade(wear, 10, 20, ('HEALTHY', 'SOME WEAR', 'WORN'))
        v.head.append(L(f'  capacity: {b["rem"]:.1f} / {num(full if full else NAN)} Wh now, design {num(design if design else NAN)} Wh, '
                        f'wear {num(wear)}%{cyc}  ', gw))
        if not bad(m.bat_w) and full > 0:
            gd = grade(m.bat_w, 3, 6, ('VERY LOW', 'TYPICAL', 'HIGH'))
            v.head.append(L(f'  draw {watts(m.bat_w)}: ', gd, f' - a full charge would last {hm(full / m.bat_w)} at this rate. '
                            '(Light web browsing on efficient 14" laptops is about 4 W.)'))
    else:
        v.head.append(L('  none'))
    v.head.append(L(('Power meters', 'b')))
    v.head.append(L(f'  RAPL package {watts(m.pkg)}   cores {watts(m.cores)}   graphics {watts(m.gfx)}   DRAM {watts(m.dram)}'
                    + ('' if bad(m.psys) else f'   PSys {watts(m.psys)}') + f'   ACPI power meter {watts(m.meter)}'))
    v.head.append(L(('Thermal', 'b')))
    zones = []
    for k, c in sorted(m.temps.items()):
        pl = m.passive.get(k, NAN)
        zones.append(f'{k} {c:.1f} °C' + (f' (throttled to {pl:.0f}%)' if not bad(pl) and pl < 100 else ''))
    if m.temps:
        gt = grade(max(m.temps.values()), 45, 70, ('COOL', 'WARM', 'HOT'))
        v.head.append(L('  ' + '   '.join(zones) + '  ', gt))
    else:
        v.head.append(L('  no thermal zones'))
    v.head.append(L(('Other', 'b')))
    bright = st.get('brightness')
    hz = (st.get('refresh') or '').split()
    v.head.append(L(f'  display: {st.get("panel_in", "?")}" {st.get("resolution", "")} {hz[0] + " Hz" if hz else ""}, '
                    f'brightness {bright + "%" if bright else "-"}   disk: {nbytes(m.disk)}/s ({m.disk_busy:.1f}% busy)   '
                    f'network: {nbytes(m.net)}/s'))
    v.head.append(L())
    devs = sorted((d for d in m.devices.values() if d.samples),
                  key=lambda d: (-d.on / d.samples, d.cls, d.name))
    flagged = [d for d in devs if device_note(d)[1] in ('yel', 'red')]
    nsamp = max((d.samples for d in devs), default=0)
    v.head.append(L(('Device power states', 'b'),
                    f'  D0 = on, D3 = off. Active = share of {nsamp} samples (every ~60 s) spent in D0. ',
                    (f'{len(flagged)} flagged' if flagged else 'nothing flagged', 'yel' if flagged else 'grn')))
    v.head.append(L((f'{"Active":>8} {"State":<5} {"Changes":>7}  {"Class":<18} {"Device":<58} Note', 'b')))
    for d in devs:
        act = f'{100 * d.on / d.samples:.1f}%'
        state = f'D{d.state - 1}' if 1 <= d.state <= 4 else '?'
        note = device_note(d)
        v.body.append(L(f'{act:>8} ', (f'{state:<5}', 'yel' if state == 'D0' else 'grn' if state != '?' else ''),
                        f' {d.changes:>7}  {d.cls[:18]:<18} {d.name[:58]:<58} ', note))
    return v


def view_tunables(m, tun):
    v = View()
    v.selectable = True
    if not tun.loaded:
        v.head.append(L('Reading power plan settings (powercfg)...'))
        return v
    v.head.append(L(f'Power plan "{tun.scheme}". <Enter> toggles the selected setting\'s battery value '
                    '(AC shown for reference). Applies at once, no admin needed.'))
    if lenovo_thermal_running():
        v.head.append(L(('Lenovo\'s thermal service manages processor settings here and rewrites them whenever the '
                         'charger is plugged in or out. powertop shows those but leaves them alone.', 'cyan')))
    v.head.append(L(('Good = the battery value saves power. Bad = a power-saving option is off. '
                     'Lenovo / Windows / Changed = owned by something else, read only.', 'dim')))
    v.head.append(L())
    v.head.append(L((f'  {"Status":<8} {"Setting":<62} {"On battery":<28} On AC', 'b')))
    for t in tun.visible():
        why = tun.managed(t)
        if why:
            status = (f'{why:<8}', 'cyan')
        else:
            good = tun.good(t)
            status = ('Good    ' if good else 'Bad     ', 'grn' if good else 'red')
        v.body.append(L('  ', status, f' {t.desc:<62} {tun.dc_text(t):<28} {tun.ac_text(t)}'))
    return v


# ------------------------------------------------------------------ app

class App:
    def __init__(self, interval):
        self.interval = interval
        self.model = Model()
        self.tunables = Tunables(self.model)
        self.collectors = [Collector('fast', 'collector_fast.ps1', interval, self.model.on_fast),
                           Collector('slow', 'collector_slow.ps1', 15, self.model.on_slow)]
        self.tunables.refresh_async()

    def view(self, tab, sort):
        m, t = self.model, self.tunables
        with m.lock:
            if tab == T_BREAKDOWN:
                return view_breakdown(m, t)
            if tab == T_IDLE:
                return view_idle(m)
            if tab == T_FREQ:
                return view_freq(m)
            if tab == T_DEVICES:
                return view_devices(m)
            if tab == T_TUNABLES:
                return view_tunables(m, t)
            return view_overview(m, t, sort)

    def errors(self):
        out = []
        for c in self.collectors:
            out += c.errors
            if not c.alive:
                out.append(f'{c.name} collector exited')
        return out

    def stop(self):
        for c in self.collectors:
            c.stop()
        self.model.display.save()
        self.model.topo.save()


def report(app, seconds):
    print(f'PowerTOP for Windows (WSL) report. Measuring for {seconds:.0f} s...', flush=True)
    t0 = time.time()
    m = app.model
    while True:
        elapsed = time.time() - t0
        ready = m.fast_blocks >= 3 and m.slow_blocks >= 1 and app.tunables.loaded
        if (elapsed >= seconds and ready) or elapsed > seconds + 60:
            break
        if all(not c.alive for c in app.collectors):
            break
        time.sleep(0.2)
    print(f'Measured {m.measured:.1f} s over {m.fast_blocks} fast and {m.slow_blocks} slow samples, '
          f'{time.strftime("%Y-%m-%d %H:%M:%S")}')
    for e in app.errors():
        print('error:', e)
    for tab, name in enumerate(TABS):
        print(f'\n==== {name} ====')
        v = app.view(tab, 0)
        for line in v.head + v.body:
            print(plain(line).rstrip())


def auto_tune(tun):
    tun.refresh()
    changed = 0
    for item in tun.items:
        if not item.exists or tun.managed(item) or tun.good(item):
            continue
        print(tun.toggle(item))
        changed += 1
    print('All tunables powertop may change are already Good.' if changed == 0 else f'Changed {changed} setting(s).')


# ------------------------------------------------------------------ curses UI

def tui(stdscr, app):
    curses.curs_set(0)
    curses.start_color()
    try:
        curses.use_default_colors()
        bg = -1
    except curses.error:
        bg = curses.COLOR_BLACK
    for i, c in enumerate((curses.COLOR_RED, curses.COLOR_GREEN, curses.COLOR_YELLOW, curses.COLOR_CYAN), 1):
        curses.init_pair(i, c, bg)
    sty = {'': 0, 'b': curses.A_BOLD, 'dim': curses.A_DIM, 'red': curses.color_pair(1), 'grn': curses.color_pair(2),
           'yel': curses.color_pair(3), 'cyan': curses.color_pair(4)}
    stdscr.timeout(150)
    tab, sort, sel = 0, 0, 0
    scroll = [0] * len(TABS)
    msg, msg_until = None, 0.0
    last_ver, dirty = -1, True
    tunables_read_at = time.time()

    def put(y, segs, width, base=0):
        x = 0
        for text, style in segs:
            if x >= width:
                break
            try:
                stdscr.addnstr(y, x, text, width - x, base | sty.get(style, 0))
            except curses.error:
                pass
            x += len(text)

    while True:
        ch = stdscr.getch()
        if ch != -1:
            dirty = True
            n = len(TABS)
            if ch in (ord('q'), ord('Q'), 27):
                return
            elif ch == ord('\t') or ch == curses.KEY_RIGHT:
                tab = (tab + 1) % n
            elif ch == curses.KEY_BTAB or ch == curses.KEY_LEFT:
                tab = (tab - 1) % n
            elif ord('1') <= ch <= ord(str(n)):
                tab = ch - ord('1')
            elif ch == curses.KEY_UP:
                if tab == T_TUNABLES:
                    sel -= 1
                else:
                    scroll[tab] -= 1
            elif ch == curses.KEY_DOWN:
                if tab == T_TUNABLES:
                    sel += 1
                else:
                    scroll[tab] += 1
            elif ch == curses.KEY_PPAGE:
                scroll[tab] -= 10
                sel -= 10
            elif ch == curses.KEY_NPAGE:
                scroll[tab] += 10
                sel += 10
            elif ch == curses.KEY_HOME:
                scroll[tab] = sel = 0
            elif ch == curses.KEY_END:
                scroll[tab] = sel = 10 ** 6
            elif ch in (ord('s'), ord('S')) and tab == T_OVERVIEW:
                sort = (sort + 1) % len(SORTS)
                msg, msg_until = f'Sorting by {SORTS[sort]}', time.time() + 3
            elif ch in (ord('r'), ord('R')) and tab == T_DEVICES:
                app.model.reset_devices()
                msg, msg_until = 'Device statistics reset', time.time() + 3
            elif ch in (10, 13, curses.KEY_ENTER, ord(' ')) and tab == T_TUNABLES:
                items = app.tunables.visible()
                if items:
                    sel = max(0, min(sel, len(items) - 1))
                    put(stdscr.getmaxyx()[0] - 1, [(' Applying...', '')], stdscr.getmaxyx()[1] - 1, curses.A_REVERSE)
                    stdscr.refresh()
                    msg, msg_until = app.tunables.toggle(items[sel]), time.time() + 8
            elif ch == curses.KEY_RESIZE:
                curses.update_lines_cols()
        if tab == T_TUNABLES and time.time() - tunables_read_at > 30:
            app.tunables.refresh_async()
            tunables_read_at = time.time()
        ver = app.model.version
        if ver != last_ver:
            dirty, last_ver = True, ver
        if msg and time.time() > msg_until:
            msg, dirty = None, True
        if not dirty:
            continue
        dirty = False

        h, w = stdscr.getmaxyx()
        v = app.view(tab, sort)
        stdscr.erase()
        lines = [L((' PowerTOP-Win ', 'b'))]
        for i, name in enumerate(TABS):
            lines[0].append((f' {name} ', 'TAB') if i == tab else (f' {name} ', ''))
            lines[0].append((' ', ''))
        lines.append(L())
        errs = app.errors()
        if errs:
            lines.append(L(('Collector problem: ' + errs[-1], 'red')))
        lines += v.head
        body_rows = max(1, h - len(lines) - 1)
        if v.selectable:
            sel = max(0, min(sel, len(v.body) - 1))
            if sel < scroll[tab]:
                scroll[tab] = sel
            if sel >= scroll[tab] + body_rows:
                scroll[tab] = sel - body_rows + 1
        scroll[tab] = max(0, min(scroll[tab], len(v.body) - body_rows))
        y = 0
        for line in lines[:h - 1]:
            x = 0
            for text, style in line:
                attr = curses.A_REVERSE | curses.A_BOLD if style == 'TAB' else sty.get(style, 0)
                if x < w:
                    try:
                        stdscr.addnstr(y, x, text, w - x, attr)
                    except curses.error:
                        pass
                x += len(text)
            y += 1
        for i in range(body_rows):
            idx = scroll[tab] + i
            if idx >= len(v.body) or y >= h - 1:
                break
            line = [(' ', '')] + v.body[idx]
            if v.selectable and idx == sel:
                put(y, [(plain(line).ljust(w), '')], w, curses.A_REVERSE)
            else:
                put(y, line, w)
            y += 1
        foot = (' <Esc>/q Exit | <Tab>/<Shift+Tab> Switch tab | <Up>/<Down> '
                + ('Select | <Enter> Toggle tunable' if tab == T_TUNABLES else 'Scroll')
                + (f' | s Sort ({SORTS[sort]})' if tab == T_OVERVIEW else '') + (' | r Reset' if tab == T_DEVICES else '')
                + f' | {app.interval:g} s refresh')
        if len(v.body) > body_rows:
            foot += f' | {scroll[tab] + 1}-{min(len(v.body), scroll[tab] + body_rows)} of {len(v.body)}'
        if msg:
            foot = ' ' + msg
        put(h - 1, [(foot.ljust(w - 1), '')], w - 1, curses.A_REVERSE)
        stdscr.noutrefresh()
        curses.doupdate()


def main():
    ap = argparse.ArgumentParser(description='PowerTOP for Windows (runs from WSL, reads the Windows host).')
    ap.add_argument('-r', '--report', action='store_true', help='measure, print a text report of all tabs, and exit')
    ap.add_argument('-t', '--time', type=float, default=20, help='measurement time for --report in seconds (default 20)')
    ap.add_argument('-i', '--interval', type=float, default=3, help='refresh interval in seconds (default 3)')
    ap.add_argument('--auto-tune', action='store_true',
                    help='set every tunable powertop may change to its power-saving battery value and exit '
                         '(skips settings owned by Windows, Lenovo, or changed by something else)')
    args = ap.parse_args()
    if not os.path.exists(POWERSHELL):
        sys.exit('powershell.exe not found. This tool must run under WSL with Windows interop enabled.')
    args.interval = max(1.0, args.interval)

    if args.auto_tune:
        auto_tune(Tunables(Model(display=DisplayModel(path=os.devnull))))
        return
    app = App(args.interval)
    try:
        if args.report:
            report(app, args.time)
        else:
            os.environ.setdefault('ESCDELAY', '25')
            locale.setlocale(locale.LC_ALL, '')
            try:
                curses.wrapper(tui, app)
            except KeyboardInterrupt:
                pass
            if app.tunables.log:
                print(f'Power settings changed this session (battery values, plan "{app.tunables.scheme}"):')
                for line in app.tunables.log:
                    print('  ' + line)
    finally:
        app.stop()


if __name__ == '__main__':
    main()
