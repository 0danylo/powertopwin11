// PowerTOP for Windows: a powertop-style power monitor for Windows 10/11.
//
// Data sources (all readable without admin rights):
//   - RAPL energy counters via the "Energy Meter" perf counter set (package, cores, graphics, DRAM)
//   - Battery charge/discharge rate via WMI root\wmi BatteryStatus
//   - Per-CPU C-state residency, idle break events (wakeups), frequency via "Processor Information"
//   - Per-process CPU time, cycles, context switches, I/O via NtQuerySystemInformation
//   - Per-process GPU use via "GPU Engine" counters
//   - Device D-states via cfgmgr32 DEVPKEY_Device_PowerData
//   - Power plan settings via powrprof (read and write)
//
// Build (C# 5, in-box .NET Framework compiler):
//   csc /nologo /optimize+ /platform:x64 /r:System.Management.dll /out:powertop.exe powertop.cs

using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Management;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;

[assembly: System.Reflection.AssemblyTitle("PowerTOP for Windows")]
[assembly: System.Reflection.AssemblyVersion("0.1.0.0")]

namespace PowerTopWin
{
    // ------------------------------------------------------------------ native
    static class N
    {
        [DllImport("ntdll.dll")]
        public static extern int NtQuerySystemInformation(int infoClass, IntPtr buffer, int length, out int returnLength);
        [DllImport("ntdll.dll")]
        public static extern int NtQueryTimerResolution(out uint maximumTime, out uint minimumTime, out uint currentTime);

        [DllImport("pdh.dll", CharSet = CharSet.Unicode)]
        public static extern uint PdhOpenQueryW(string dataSource, IntPtr userData, out IntPtr query);
        [DllImport("pdh.dll", CharSet = CharSet.Unicode)]
        public static extern uint PdhAddEnglishCounterW(IntPtr query, string path, IntPtr userData, out IntPtr counter);
        [DllImport("pdh.dll")]
        public static extern uint PdhCollectQueryData(IntPtr query);
        [DllImport("pdh.dll", CharSet = CharSet.Unicode)]
        public static extern uint PdhGetFormattedCounterArrayW(IntPtr counter, uint format, ref uint bufferSize, out uint itemCount, IntPtr items);

        [DllImport("powrprof.dll")] public static extern uint PowerGetActiveScheme(IntPtr root, out IntPtr scheme);
        [DllImport("powrprof.dll")] public static extern uint PowerSetActiveScheme(IntPtr root, ref Guid scheme);
        [DllImport("powrprof.dll")] public static extern uint PowerReadACValueIndex(IntPtr root, ref Guid scheme, ref Guid sub, ref Guid setting, out uint value);
        [DllImport("powrprof.dll")] public static extern uint PowerReadDCValueIndex(IntPtr root, ref Guid scheme, ref Guid sub, ref Guid setting, out uint value);
        [DllImport("powrprof.dll")] public static extern uint PowerWriteDCValueIndex(IntPtr root, ref Guid scheme, ref Guid sub, ref Guid setting, uint value);
        [DllImport("powrprof.dll")] public static extern uint PowerReadFriendlyName(IntPtr root, ref Guid scheme, IntPtr sub, IntPtr setting, byte[] buffer, ref uint size);
        [DllImport("powrprof.dll")] public static extern uint PowerGetEffectiveOverlayScheme(out Guid overlay);
        [DllImport("powrprof.dll")] public static extern uint PowerSetActiveOverlayScheme(Guid overlay);

        [StructLayout(LayoutKind.Sequential)]
        public struct SYSTEM_POWER_STATUS
        {
            public byte ACLineStatus, BatteryFlag, BatteryLifePercent, SystemStatusFlag;
            public int BatteryLifeTime, BatteryFullLifeTime;
        }
        [DllImport("kernel32.dll")] public static extern bool GetSystemPowerStatus(out SYSTEM_POWER_STATUS s);
        [DllImport("kernel32.dll")] public static extern IntPtr LocalFree(IntPtr p);
        [DllImport("kernel32.dll", SetLastError = true)] public static extern bool GetLogicalProcessorInformationEx(int relationship, IntPtr buffer, ref uint length);
        [DllImport("kernel32.dll")] public static extern IntPtr GetStdHandle(int n);
        [DllImport("kernel32.dll")] public static extern bool GetConsoleMode(IntPtr h, out uint mode);
        [DllImport("kernel32.dll")] public static extern bool SetConsoleMode(IntPtr h, uint mode);
        [DllImport("kernel32.dll")] public static extern uint GetConsoleOutputCP();
        [DllImport("kernel32.dll")] public static extern bool SetConsoleOutputCP(uint cp);

        [StructLayout(LayoutKind.Sequential)]
        public struct DEVPROPKEY
        {
            public Guid fmtid; public uint pid;
            public DEVPROPKEY(string g, uint p) { fmtid = new Guid(g); pid = p; }
        }
        [DllImport("cfgmgr32.dll", CharSet = CharSet.Unicode)] public static extern int CM_Get_Device_ID_List_SizeW(out uint len, string filter, uint flags);
        [DllImport("cfgmgr32.dll", CharSet = CharSet.Unicode)] public static extern int CM_Get_Device_ID_ListW(string filter, char[] buffer, uint len, uint flags);
        [DllImport("cfgmgr32.dll", CharSet = CharSet.Unicode)] public static extern int CM_Locate_DevNodeW(out uint devInst, string id, uint flags);
        [DllImport("cfgmgr32.dll", CharSet = CharSet.Unicode)] public static extern int CM_Get_DevNode_PropertyW(uint devInst, ref DEVPROPKEY key, out uint type, byte[] buffer, ref uint size, uint flags);
    }

    // ------------------------------------------------------------------ helpers
    static class A
    {
        public const string R = "\x1b[0m", B = "\x1b[1m", Rev = "\x1b[7m", Dim = "\x1b[2m";
        public const string Red = "\x1b[31m", Grn = "\x1b[32m", Yel = "\x1b[33m", Cyan = "\x1b[36m";
    }

    static class U
    {
        public static readonly CultureInfo CI = CultureInfo.InvariantCulture;
        static readonly Regex AnsiRx = new Regex("\x1b\\[[0-9;?]*[A-Za-z]");
        public static string F(string fmt, params object[] a) { return string.Format(CI, fmt, a); }
        public static string Strip(string s) { return AnsiRx.Replace(s, ""); }
        public static int VisLen(string s) { return Strip(s).Length; }

        // Truncate to w visible characters, keeping escape sequences intact.
        public static string Fit(string s, int w)
        {
            var sb = new StringBuilder();
            int n = 0; bool esc = false;
            for (int i = 0; i < s.Length; i++)
            {
                char c = s[i];
                if (c == '\x1b')
                {
                    int j = i + 1;
                    if (j < s.Length && s[j] == '[') { j++; while (j < s.Length && !char.IsLetter(s[j])) j++; }
                    int end = Math.Min(j + 1, s.Length);
                    sb.Append(s, i, end - i); i = end - 1; esc = true; continue;
                }
                if (n >= w) break;
                sb.Append(c); n++;
            }
            if (esc) sb.Append(A.R);
            return sb.ToString();
        }
        public static string Pad(string s, int w)
        {
            int v = VisLen(s);
            return v >= w ? Fit(s, w) : s + new string(' ', w - v);
        }
        public static bool Bad(double v) { return double.IsNaN(v) || double.IsInfinity(v); }
        public static string Watts(double w)
        {
            if (Bad(w) || w < 0) return "-";
            if (w >= 1) return F("{0:0.00} W", w);
            if (w >= 0.001) return F("{0:0.0} mW", w * 1000);
            if (w > 0) return F("{0:0} µW", w * 1e6);
            return "0 mW";
        }
        public static string Bytes(double b)
        {
            if (Bad(b) || b < 1) return "0";
            string[] u = { "B", "KB", "MB", "GB" };
            int i = 0;
            while (b >= 1024 && i < 3) { b /= 1024; i++; }
            return F(i == 0 ? "{0:0} {1}" : "{0:0.0} {1}", b, u[i]);
        }
        public static string Num(double v, string fmt)
        {
            if (Bad(v)) return "-";
            return v.ToString(fmt, CI);
        }
        public static string Hm(double hours)
        {
            if (Bad(hours) || hours < 0 || hours > 1000) return "-";
            int h = (int)hours; int m = (int)Math.Round((hours - h) * 60);
            if (m == 60) { h++; m = 0; }
            return h > 0 ? F("{0} h {1:00} min", h, m) : F("{0} min", m);
        }
        public static double Val(Dictionary<string, double> d, string k)
        {
            double v; return d != null && d.TryGetValue(k, out v) ? v : double.NaN;
        }
        public static double Ema(double old, double now, double a)
        {
            if (Bad(old)) return now;
            if (Bad(now)) return now;
            return old + a * (now - old);
        }
    }

    // ------------------------------------------------------------------ PDH
    sealed class Pdh
    {
        const uint FMT = 0x200 /*DOUBLE*/ | 0x8000 /*NOCAP100*/ | 0x1000 /*NOSCALE*/;
        const uint PDH_MORE_DATA = 0x800007D2;
        readonly IntPtr query;
        readonly Dictionary<string, IntPtr> counters = new Dictionary<string, IntPtr>();

        public Pdh() { N.PdhOpenQueryW(null, IntPtr.Zero, out query); }

        public bool Add(string key, string path)
        {
            IntPtr c;
            if (N.PdhAddEnglishCounterW(query, path, IntPtr.Zero, out c) != 0) return false;
            counters[key] = c; return true;
        }
        public void Collect() { N.PdhCollectQueryData(query); }

        public Dictionary<string, double> Get(string key)
        {
            var res = new Dictionary<string, double>();
            IntPtr c;
            if (!counters.TryGetValue(key, out c)) return res;
            for (int attempt = 0; attempt < 4; attempt++)
            {
                uint size = 0, count;
                uint r = N.PdhGetFormattedCounterArrayW(c, FMT, ref size, out count, IntPtr.Zero);
                if (r != PDH_MORE_DATA || size == 0) return res;
                size += 4096;
                IntPtr buf = Marshal.AllocHGlobal((int)size);
                try
                {
                    r = N.PdhGetFormattedCounterArrayW(c, FMT, ref size, out count, buf);
                    if (r == PDH_MORE_DATA) continue;
                    if (r != 0) return res;
                    // PDH_FMT_COUNTERVALUE_ITEM_W on x64: name ptr @0, CStatus @8, double @16, stride 24
                    for (int i = 0; i < count; i++)
                    {
                        IntPtr item = new IntPtr(buf.ToInt64() + i * 24);
                        uint status = (uint)Marshal.ReadInt32(item, 8);
                        if (status != 0 && status != 1) continue;
                        IntPtr np = Marshal.ReadIntPtr(item, 0);
                        string name = np == IntPtr.Zero ? "" : Marshal.PtrToStringUni(np);
                        double v = BitConverter.Int64BitsToDouble(Marshal.ReadInt64(item, 16));
                        double old;
                        res[name] = res.TryGetValue(name, out old) ? old + v : v;
                    }
                    return res;
                }
                finally { Marshal.FreeHGlobal(buf); }
            }
            return res;
        }
    }

    // ------------------------------------------------------------------ processes
    sealed class ProcSample
    {
        public int Pid; public string Name; public long Create, CpuTime, CtxSw, IoBytes; public ulong Cycles; public int Threads;
    }

    static class Procs
    {
        static IntPtr buf = IntPtr.Zero;
        static int bufLen;

        public static Dictionary<int, ProcSample> Snapshot()
        {
            if (buf == IntPtr.Zero) { bufLen = 4 << 20; buf = Marshal.AllocHGlobal(bufLen); }
            while (true)
            {
                int ret;
                int st = N.NtQuerySystemInformation(5 /*SystemProcessInformation*/, buf, bufLen, out ret);
                if (st == unchecked((int)0xC0000004))
                {
                    Marshal.FreeHGlobal(buf);
                    bufLen = Math.Max(bufLen * 2, ret + (1 << 20));
                    buf = Marshal.AllocHGlobal(bufLen);
                    continue;
                }
                if (st != 0) throw new Exception("NtQuerySystemInformation failed: 0x" + st.ToString("X8"));
                break;
            }
            var d = new Dictionary<int, ProcSample>();
            long off = 0;
            while (true)
            {
                // SYSTEM_PROCESS_INFORMATION (x64 offsets)
                IntPtr p = new IntPtr(buf.ToInt64() + off);
                int next = Marshal.ReadInt32(p, 0x00);
                var s = new ProcSample();
                s.Threads = Marshal.ReadInt32(p, 0x04);
                s.Cycles = (ulong)Marshal.ReadInt64(p, 0x18);
                s.Create = Marshal.ReadInt64(p, 0x20);
                s.CpuTime = Marshal.ReadInt64(p, 0x28) + Marshal.ReadInt64(p, 0x30);
                int nameLen = (ushort)Marshal.ReadInt16(p, 0x38);
                IntPtr np = Marshal.ReadIntPtr(p, 0x40);
                s.Name = (np != IntPtr.Zero && nameLen > 0) ? Marshal.PtrToStringUni(np, nameLen / 2) : null;
                s.Pid = (int)Marshal.ReadIntPtr(p, 0x50).ToInt64();
                s.IoBytes = Marshal.ReadInt64(p, 0xE8) + Marshal.ReadInt64(p, 0xF0);
                long cs = 0;
                for (int t = 0; t < s.Threads; t++)   // SYSTEM_THREAD_INFORMATION is 0x50 bytes, ContextSwitches @0x40
                    cs += (uint)Marshal.ReadInt32(p, 0x100 + t * 0x50 + 0x40);
                s.CtxSw = cs;
                if (s.Name == null) s.Name = s.Pid == 0 ? "Idle" : s.Pid == 4 ? "System" : "pid " + s.Pid;
                d[s.Pid] = s;
                if (next == 0) break;
                off += next;
            }
            return d;
        }
    }

    // ------------------------------------------------------------------ battery
    sealed class Battery
    {
        public bool Present, Online, Charging, Discharging;
        public double DischargeW = double.NaN, ChargeW = double.NaN, RemainingWh = double.NaN, FullWh = double.NaN, DesignWh = double.NaN, Volts = double.NaN;
        public int Cycles = -1;
        public string Name = "";
    }

    static class Wmi
    {
        public static List<ManagementBaseObject> Query(string ns, string q)
        {
            var list = new List<ManagementBaseObject>();
            try
            {
                using (var s = new ManagementObjectSearcher(ns, q))
                    foreach (ManagementBaseObject o in s.Get()) list.Add(o);
            }
            catch { }
            return list;
        }
        public static long L(ManagementBaseObject o, string prop)
        {
            try { object v = o[prop]; return v == null ? 0 : Convert.ToInt64(v, CultureInfo.InvariantCulture); }
            catch { return 0; }
        }
        public static bool Bo(ManagementBaseObject o, string prop)
        {
            try { object v = o[prop]; return v != null && Convert.ToBoolean(v, CultureInfo.InvariantCulture); }
            catch { return false; }
        }
        public static string S(ManagementBaseObject o, string prop)
        {
            try { object v = o[prop]; return v == null ? "" : v.ToString().Trim(); }
            catch { return ""; }
        }
    }

    // ------------------------------------------------------------------ devices
    sealed class DevEntry
    {
        public uint DevInst; public string Id, Name, Cls;
        public int State, Samples, OnSamples, Transitions;
    }

    static class Devices
    {
        static N.DEVPROPKEY kPower = new N.DEVPROPKEY("a45c254e-df1c-4efd-8020-67d146a850e0", 32);
        static N.DEVPROPKEY kFriendly = new N.DEVPROPKEY("a45c254e-df1c-4efd-8020-67d146a850e0", 14);
        static N.DEVPROPKEY kDesc = new N.DEVPROPKEY("a45c254e-df1c-4efd-8020-67d146a850e0", 2);
        static N.DEVPROPKEY kClass = new N.DEVPROPKEY("a45c254e-df1c-4efd-8020-67d146a850e0", 9);

        static readonly string[] Skip = { "ROOT\\", "SWD\\", "STORAGE\\", "HTREE\\", "UMB\\", "SW\\", "BTHENUM\\", "BTHLE\\", "BTHLEDEVICE\\", "ACPI_HAL\\", "SCSI\\", "{" };
        static readonly HashSet<string> SkipClass = new HashSet<string>(StringComparer.OrdinalIgnoreCase)
        { "Volume", "VolumeSnapshot", "SoftwareDevice", "SoftwareComponent", "Computer", "Processor", "LegacyDriver", "PrintQueue", "AudioEndpoint", "Monitor", "Firmware", "SecurityDevices", "System" };

        static string Str(uint dev, ref N.DEVPROPKEY key)
        {
            uint type, size = 0;
            N.CM_Get_DevNode_PropertyW(dev, ref key, out type, null, ref size, 0);
            if (size == 0 || size > 65536) return null;
            var b = new byte[size];
            if (N.CM_Get_DevNode_PropertyW(dev, ref key, out type, b, ref size, 0) != 0) return null;
            return Encoding.Unicode.GetString(b, 0, (int)size).TrimEnd('\0');
        }

        public static int PowerState(uint dev)
        {
            uint type, size = 64;
            var b = new byte[64];
            if (N.CM_Get_DevNode_PropertyW(dev, ref kPower, out type, b, ref size, 0) != 0 || size < 8) return 0;
            return BitConverter.ToInt32(b, 4);   // CM_POWER_DATA.PD_MostRecentPowerState: 1=D0 .. 4=D3
        }

        public static List<DevEntry> Enumerate(bool all)
        {
            var res = new List<DevEntry>();
            uint len;
            const uint PRESENT = 0x100;
            if (N.CM_Get_Device_ID_List_SizeW(out len, null, PRESENT) != 0 || len == 0) return res;
            var chars = new char[len];
            if (N.CM_Get_Device_ID_ListW(null, chars, len, PRESENT) != 0) return res;
            foreach (string id in new string(chars).Split(new[] { '\0' }, StringSplitOptions.RemoveEmptyEntries))
            {
                if (!all && Skip.Any(p => id.StartsWith(p, StringComparison.OrdinalIgnoreCase))) continue;
                uint dev;
                if (N.CM_Locate_DevNodeW(out dev, id, 0) != 0) continue;
                int st = PowerState(dev);
                if (st == 0) continue;
                string cls = Str(dev, ref kClass) ?? "";
                if (!all && SkipClass.Contains(cls)) continue;
                var e = new DevEntry();
                e.DevInst = dev; e.Id = id; e.Cls = cls;
                e.Name = Str(dev, ref kFriendly) ?? Str(dev, ref kDesc) ?? id;
                e.State = st;
                res.Add(e);
            }
            return res;
        }
    }

    // ------------------------------------------------------------------ tunables
    sealed class Tunable
    {
        public string Desc;
        public Guid Sub; public Guid[] Settings;
        public Func<uint, bool> IsGood;
        public uint GoodValue, BadValue;
        public Func<uint, string> Fmt;
        public bool Overlay, Exists;
        public uint[] Dc, Ac, Orig;
        public Guid Cur, OrigOverlay;

        public bool Good
        {
            get
            {
                if (Overlay) return Cur == Tunables.Efficiency;
                foreach (uint v in Dc) if (!IsGood(v)) return false;
                return true;
            }
        }
        static string Join(uint[] vals, Func<uint, string> fmt)
        {
            if (vals.All(v => v == vals[0])) return fmt(vals[0]);
            return string.Join(" / ", vals.Select(fmt));
        }
        public string DcText { get { return Overlay ? Tunables.OverlayName(Cur) : Join(Dc, Fmt); } }
        public string AcText { get { return Overlay ? "" : Join(Ac, Fmt); } }
    }

    static class Tunables
    {
        public static Guid Scheme;
        public static string SchemeName = "?";
        public static readonly Guid Efficiency = new Guid("961cc777-2547-4f9d-8174-7d86181b8a7a");
        public static readonly Guid Performance = new Guid("ded574b5-45a0-4f42-8737-46345c09c238");
        public static readonly List<string> Log = new List<string>();
        public static List<Tunable> All = new List<Tunable>();
        static bool built;

        static readonly Guid NOSUB = new Guid("fea3413e-7e05-4911-9a71-700331f1c294");
        static readonly Guid PROC = new Guid("54533251-82be-4824-96c1-47b60b740d00");
        static readonly Guid PCIE = new Guid("501a4d13-42af-4429-9fd1-a8218c268e20");
        static readonly Guid USB = new Guid("2a737441-1930-4402-8d77-b2bebba308a3");
        static readonly Guid WIFI = new Guid("19cbb8fa-5279-450e-9fac-8a3d5fedd0c1");
        static readonly Guid SLEEP = new Guid("238c9fa8-0aad-41ed-83f4-97be242c8f20");
        static readonly Guid VIDEO = new Guid("7516b95f-f776-4464-8c53-06167f40cc99");
        static readonly Guid MEDIA = new Guid("9596fb26-9850-41fd-ac3e-f7c3c00afd4b");
        static readonly Guid ESAVER = new Guid("de830923-a562-41af-a086-e3a2c6bad2da");
        static readonly Guid DESKTOP = new Guid("0d7dbae2-4294-402a-ba8e-26777e8488cd");
        static readonly Guid INTELGFX = new Guid("44f3beca-a7c0-460e-9df2-bb8b99e0cba6");

        public static string OverlayName(Guid g)
        {
            if (g == Guid.Empty) return "Balanced";
            if (g == Efficiency) return "Best power efficiency";
            if (g == Performance) return "Best performance";
            if (g == new Guid("3af9b8d9-7c97-431d-ad78-34a8bfea439f")) return "Better battery";
            return g.ToString();
        }

        static Func<uint, string> Labels(params string[] l) { return v => v < l.Length ? l[v] : v.ToString(U.CI); }
        static string Secs(uint v)
        {
            if (v == 0) return "Never";
            if (v < 60) return v + " s";
            if (v % 60 == 0) return (v / 60) + " min";
            return U.F("{0} min {1} s", v / 60, v % 60);
        }

        static void Add(string desc, Guid sub, string[] settings, Func<uint, bool> good, uint gv, uint bv, Func<uint, string> fmt)
        {
            var t = new Tunable();
            t.Desc = desc; t.Sub = sub; t.Settings = settings.Select(s => new Guid(s)).ToArray();
            t.IsGood = good; t.GoodValue = gv; t.BadValue = bv; t.Fmt = fmt;
            All.Add(t);
        }

        static void Build()
        {
            var ov = new Tunable();
            ov.Desc = "Windows power mode (applies to the current power source)";
            ov.Overlay = true; ov.Settings = new Guid[0];
            All.Add(ov);
            Add("Processor energy/performance preference (EPP), all core types", PROC,
                new[] { "36687f9e-e3a5-4dbf-b1dc-15eb381c6863", "36687f9e-e3a5-4dbf-b1dc-15eb381c6864", "36687f9e-e3a5-4dbf-b1dc-15eb381c6865" },
                v => v >= 60, 70, 50, v => v + "%");
            Add("Processor boost mode", PROC, new[] { "be337238-0d82-4146-a960-4f3749d470c7" },
                v => v == 0 || v == 3, 3, 2, Labels("Disabled", "Enabled", "Aggressive", "Efficient enabled", "Efficient aggressive", "Aggressive at guaranteed", "Efficient aggressive at guaranteed"));
            Add("Processor idle states", PROC, new[] { "5d76a2ca-e8c0-402f-a133-2158492d58ad" },
                v => v == 0, 0, 1, Labels("Enabled", "Disabled"));
            Add("PCI Express link state power management (ASPM)", PCIE, new[] { "ee12f906-d277-404b-b6da-e5fa1a576df5" },
                v => v == 2, 2, 0, Labels("Off", "Moderate power savings", "Maximum power savings"));
            Add("USB selective suspend", USB, new[] { "48e6b7a6-50f5-4782-a5d4-53bb8f07e226" },
                v => v == 1, 1, 0, Labels("Disabled", "Enabled"));
            Add("USB 3 link power management", USB, new[] { "d4e98f31-5ffe-4ce1-be31-1b38b384c009" },
                v => v == 3, 3, 1, Labels("Off", "Minimum power savings", "Moderate power savings", "Maximum power savings"));
            Add("Wi-Fi adapter power saving mode", WIFI, new[] { "12bbebe6-58d6-4636-95bb-3217ef867c1a" },
                v => v == 3, 3, 0, Labels("Maximum performance", "Low power saving", "Medium power saving", "Maximum power saving"));
            Add("Intel graphics power plan", INTELGFX, new[] { "3619c3f2-afb2-4afc-b0e9-e7fef372de36" },
                v => v == 0, 0, 1, Labels("Maximum battery life", "Balanced", "Maximum performance"));
            Add("Device idle policy", NOSUB, new[] { "4faab71a-92e5-4726-b531-224559672d19" },
                v => v == 1, 1, 0, Labels("Performance", "Power savings"));
            Add("Network connectivity in standby", NOSUB, new[] { "f15576e8-98b7-4186-b944-eafa664402d9" },
                v => v == 0, 0, 1, Labels("Disabled", "Enabled", "Managed by Windows"));
            Add("Wake timers", SLEEP, new[] { "bd3b718a-0680-4d9d-8ab2-e1d2b4ac806d" },
                v => v != 1, 2, 1, Labels("Disabled", "Enabled", "Important only"));
            Add("Turn off display after", VIDEO, new[] { "3c0bc021-c8a8-4e07-a973-6b14cbcb2b7e" },
                v => v > 0 && v <= 300, 180, 900, Secs);
            Add("Sleep after", SLEEP, new[] { "29f6c1db-86da-48c5-9fdb-f2b67b1f44da" },
                v => v > 0 && v <= 900, 600, 0, Secs);
            Add("Video playback quality bias", MEDIA, new[] { "10778347-1370-4ee0-8bbd-33bdacaade49" },
                v => v == 0, 0, 1, Labels("Power-saving bias", "Performance bias"));
            Add("When playing video", MEDIA, new[] { "34c7b99f-9a6d-4b3c-8dc7-b6693b78cef4" },
                v => v == 2, 2, 1, Labels("Optimize video quality", "Balanced", "Optimize power savings"));
            Add("Energy saver policy", ESAVER, new[] { "5c5bb349-ad29-4ee2-9d0b-2b25270f7a81" },
                v => v == 1, 1, 0, Labels("User", "Aggressive"));
            Add("Energy saver turns on at battery level", ESAVER, new[] { "e69653ca-cf7f-4f05-aa73-cb833fa90ad4" },
                v => v >= 20, 30, 10, v => v + "%");
            Add("Desktop background slideshow", DESKTOP, new[] { "309dce9b-bef4-4119-9921-a851fb12f0f4" },
                v => v == 1, 1, 0, Labels("Running", "Paused"));
        }

        public static void Refresh()
        {
            if (!built) { Build(); built = true; }
            IntPtr p;
            if (N.PowerGetActiveScheme(IntPtr.Zero, out p) == 0)
            {
                Scheme = (Guid)Marshal.PtrToStructure(p, typeof(Guid));
                N.LocalFree(p);
                uint size = 512; var b = new byte[512];
                if (N.PowerReadFriendlyName(IntPtr.Zero, ref Scheme, IntPtr.Zero, IntPtr.Zero, b, ref size) == 0)
                    SchemeName = Encoding.Unicode.GetString(b, 0, (int)size).TrimEnd('\0');
            }
            foreach (var t in All)
            {
                if (t.Overlay)
                {
                    Guid g;
                    try { t.Exists = N.PowerGetEffectiveOverlayScheme(out g) == 0; }
                    catch (EntryPointNotFoundException) { t.Exists = false; g = Guid.Empty; }
                    t.Cur = g;
                    if (t.Orig == null && t.Exists) { t.OrigOverlay = g; t.Orig = new uint[0]; }
                    continue;
                }
                var dc = new uint[t.Settings.Length]; var ac = new uint[t.Settings.Length];
                bool ok = true;
                for (int i = 0; i < t.Settings.Length; i++)
                {
                    Guid sub = t.Sub, set = t.Settings[i];
                    uint v;
                    if (N.PowerReadDCValueIndex(IntPtr.Zero, ref Scheme, ref sub, ref set, out v) != 0) { ok = false; break; }
                    dc[i] = v;
                    if (N.PowerReadACValueIndex(IntPtr.Zero, ref Scheme, ref sub, ref set, out v) == 0) ac[i] = v;
                }
                t.Exists = ok;
                if (!ok) continue;
                t.Dc = dc; t.Ac = ac;
                if (t.Orig == null) t.Orig = (uint[])dc.Clone();
            }
        }

        // Flip a tunable between its power-saving value and the value it had at startup
        // (or a stock "bad" value if it started out good). Battery (DC) values only.
        public static string Toggle(Tunable t)
        {
            if (!t.Exists) return "Not available on this machine";
            if (t.Overlay)
            {
                Guid target = t.Good ? (t.OrigOverlay != Efficiency ? t.OrigOverlay : Guid.Empty) : Efficiency;
                uint r = N.PowerSetActiveOverlayScheme(target);
                if (r != 0) return U.F("Could not set power mode (error {0})", r);
                Log.Add(U.F("{0}: {1} -> {2}", t.Desc, OverlayName(t.Cur), OverlayName(target)));
                Refresh();
                return "Power mode set to " + OverlayName(target);
            }
            bool good = t.Good;
            string before = t.DcText;
            for (int i = 0; i < t.Settings.Length; i++)
            {
                uint target = good ? (t.IsGood(t.Orig[i]) ? t.BadValue : t.Orig[i]) : t.GoodValue;
                Guid sub = t.Sub, set = t.Settings[i];
                uint r = N.PowerWriteDCValueIndex(IntPtr.Zero, ref Scheme, ref sub, ref set, target);
                if (r != 0) return U.F("Could not write \"{0}\" (error {1}{2})", t.Desc, r, r == 5 ? ", access denied: try an elevated prompt" : "");
            }
            N.PowerSetActiveScheme(IntPtr.Zero, ref Scheme);
            Refresh();
            Log.Add(U.F("{0} (on battery): {1} -> {2}", t.Desc, before, t.DcText));
            return U.F("{0} on battery: {1} -> {2}", t.Desc, before, t.DcText);
        }
    }

    // ------------------------------------------------------------------ sampler
    sealed class Row
    {
        public string Key, Category, Desc;
        public double Power = double.NaN, CpuMs, Events, Gpu, Io;
        public bool Platform;
    }

    sealed class CpuRow
    {
        public string Inst, Type = ""; public int Index;
        public double Busy, C1, C2, C3, C1s, C2s, C3s, Breaks, Actual, Nominal, Perf, Limit, Parked, Intr;
    }

    sealed class Sampler
    {
        readonly Pdh pdh = new Pdh();
        static readonly Regex CpuRx = new Regex(@"^(\d+),(\d+)$");
        static readonly Regex GpuRx = new Regex(@"^pid_(\d+)_(.*)_engtype_(.*)$");
        public readonly int NCpu = Environment.ProcessorCount;
        public readonly Dictionary<string, int> EffClass = new Dictionary<string, int>();
        public string CoreSummary = "";
        readonly Dictionary<int, string> classLabel = new Dictionary<int, string>();
        Dictionary<int, ProcSample> prevProcs;
        long prevFileTime;
        DateTime prevAt;
        readonly Dictionary<string, double[]> prevEnergy = new Dictionary<string, double[]>();
        public readonly Dictionary<string, Row> Rows = new Dictionary<string, Row>();
        public List<CpuRow> Cpus = new List<CpuRow>();
        public CpuRow All = new CpuRow();
        public double Dt, PkgW = double.NaN, CoresW = double.NaN, GfxW = double.NaN, DramW = double.NaN, PsysW = double.NaN, MeterW = double.NaN;
        public double Wakeups, Interrupts, Dpcs, CtxSw, Syscalls, CpuPct, GpuPct, DiskBps, NetBps;
        public List<KeyValuePair<string, double>> Temps = new List<KeyValuePair<string, double>>();
        public Dictionary<string, double> Passive = new Dictionary<string, double>();
        public Battery Bat = new Battery();
        public double BatW = double.NaN;    // smoothed discharge rate
        public N.SYSTEM_POWER_STATUS Sps;
        public double TimerCurMs, TimerFinestMs, TimerCoarsestMs;
        public int Brightness = -1;
        public List<DevEntry> Devs = new List<DevEntry>();
        public readonly bool AllDevices;
        DateTime devsAt = DateTime.MinValue;
        volatile Dictionary<int, string> services = new Dictionary<int, string>();
        string batDesign = ""; double designWh = double.NaN; int cycles = -1;
        public int SampleCount;
        public string LastError;
        public double MeasuredSeconds;

        public Sampler(bool allDevices)
        {
            AllDevices = allDevices;
            string pi = @"\Processor Information(*)\";
            pdh.Add("busy", pi + "% Processor Time");
            pdh.Add("c1", pi + "% C1 Time"); pdh.Add("c2", pi + "% C2 Time"); pdh.Add("c3", pi + "% C3 Time");
            pdh.Add("c1s", pi + "C1 Transitions/sec"); pdh.Add("c2s", pi + "C2 Transitions/sec"); pdh.Add("c3s", pi + "C3 Transitions/sec");
            pdh.Add("breaks", pi + "Idle Break Events/sec");
            pdh.Add("actual", pi + "Actual Frequency");
            pdh.Add("nominal", pi + "Processor Frequency");
            pdh.Add("perf", pi + "% Processor Performance");
            pdh.Add("limit", pi + "% Performance Limit");
            pdh.Add("parked", pi + "Parking Status");
            pdh.Add("intr", pi + "Interrupts/sec");
            pdh.Add("dpcs", pi + "DPCs Queued/sec");
            pdh.Add("intrpct", pi + "% Interrupt Time");
            pdh.Add("dpcpct", pi + "% DPC Time");
            pdh.Add("ctxsw", @"\System\Context Switches/sec");
            pdh.Add("syscalls", @"\System\System Calls/sec");
            pdh.Add("energy", @"\Energy Meter(*)\Energy");
            pdh.Add("etime", @"\Energy Meter(*)\Time");
            pdh.Add("epower", @"\Energy Meter(*)\Power");
            pdh.Add("pmeter", @"\Power Meter(*)\Power");
            pdh.Add("temp", @"\Thermal Zone Information(*)\High Precision Temperature");
            pdh.Add("passive", @"\Thermal Zone Information(*)\% Passive Limit");
            pdh.Add("gpu", @"\GPU Engine(*)\Utilization Percentage");
            pdh.Add("disk", @"\PhysicalDisk(_Total)\Disk Bytes/sec");
            pdh.Add("net", @"\Network Interface(*)\Bytes Total/sec");

            LoadCoreTypes();
            LoadBatteryStatic();
            var t = new Thread(ServiceLoop); t.IsBackground = true; t.Start();

            pdh.Collect();
            prevProcs = Procs.Snapshot();
            prevAt = DateTime.UtcNow;
            prevFileTime = prevAt.ToFileTimeUtc();
            ReadEnergy();   // prime energy deltas
            Tunables.Refresh();
        }

        void ServiceLoop()
        {
            while (true)
            {
                var d = new Dictionary<int, List<string>>();
                foreach (var o in Wmi.Query(@"root\cimv2", "SELECT Name, ProcessId FROM Win32_Service WHERE ProcessId > 0"))
                {
                    int pid = (int)Wmi.L(o, "ProcessId");
                    List<string> l;
                    if (!d.TryGetValue(pid, out l)) d[pid] = l = new List<string>();
                    l.Add(Wmi.S(o, "Name"));
                }
                var m = new Dictionary<int, string>();
                foreach (var kv in d) m[kv.Key] = string.Join(", ", kv.Value.OrderBy(x => x));
                services = m;
                Thread.Sleep(60000);
            }
        }

        void LoadCoreTypes()
        {
            uint len = 0;
            N.GetLogicalProcessorInformationEx(0 /*RelationProcessorCore*/, IntPtr.Zero, ref len);
            if (len == 0) return;
            IntPtr b = Marshal.AllocHGlobal((int)len);
            try
            {
                if (!N.GetLogicalProcessorInformationEx(0, b, ref len)) return;
                var coresPerClass = new SortedDictionary<int, int>();
                long off = 0;
                while (off < len)
                {
                    IntPtr p = new IntPtr(b.ToInt64() + off);
                    int rel = Marshal.ReadInt32(p, 0), size = Marshal.ReadInt32(p, 4);
                    if (size <= 0) break;
                    if (rel == 0)
                    {
                        int eff = Marshal.ReadByte(p, 9);
                        int groups = (ushort)Marshal.ReadInt16(p, 30);
                        int n;
                        coresPerClass[eff] = coresPerClass.TryGetValue(eff, out n) ? n + 1 : 1;
                        for (int g = 0; g < groups; g++)
                        {
                            long mask = Marshal.ReadInt64(p, 32 + g * 16);
                            int group = (ushort)Marshal.ReadInt16(p, 32 + g * 16 + 8);
                            for (int bit = 0; bit < 64; bit++)
                                if (((mask >> bit) & 1) != 0) EffClass[group + "," + bit] = eff;
                        }
                    }
                    off += size;
                }
                var classes = coresPerClass.Keys.ToList();
                string[] names = classes.Count == 1 ? new[] { "" }
                               : classes.Count == 2 ? new[] { "E", "P" }
                               : classes.Count == 3 ? new[] { "LP-E", "E", "P" }
                               : classes.Select(c => "C" + c).ToArray();
                for (int i = 0; i < classes.Count; i++) classLabel[classes[i]] = names[i];
                if (classes.Count > 1)
                    CoreSummary = string.Join(", ", classes.AsEnumerable().Reverse().Select(c => U.F("{0} {1}-cores (efficiency class {2})", coresPerClass[c], classLabel[c], c)));
                else CoreSummary = U.F("{0} cores", coresPerClass.Values.Sum());
            }
            finally { Marshal.FreeHGlobal(b); }
        }

        void LoadBatteryStatic()
        {
            double design = 0;
            foreach (var o in Wmi.Query(@"root\wmi", "SELECT DesignedCapacity, DeviceName, ManufactureName FROM BatteryStaticData"))
            {
                design += Wmi.L(o, "DesignedCapacity");
                batDesign = (Wmi.S(o, "ManufactureName") + " " + Wmi.S(o, "DeviceName")).Trim();
            }
            if (design > 0) designWh = design / 1000.0;
            foreach (var o in Wmi.Query(@"root\wmi", "SELECT CycleCount FROM BatteryCycleCount"))
            {
                long c = Wmi.L(o, "CycleCount");
                if (c > 0) cycles = (int)c;
            }
        }

        Battery ReadBattery()
        {
            var b = new Battery();
            double dis = 0, chg = 0, rem = 0, volts = 0, full = 0;
            foreach (var o in Wmi.Query(@"root\wmi", "SELECT * FROM BatteryStatus"))
            {
                b.Present = true;
                long d = Wmi.L(o, "DischargeRate"), c = Wmi.L(o, "ChargeRate");
                if (d > 0 && d < 500000) dis += d;
                if (c > 0 && c < 500000) chg += c;
                rem += Wmi.L(o, "RemainingCapacity");
                volts = Math.Max(volts, Wmi.L(o, "Voltage"));
                b.Online |= Wmi.Bo(o, "PowerOnline");
                b.Charging |= Wmi.Bo(o, "Charging");
                b.Discharging |= Wmi.Bo(o, "Discharging");
            }
            if (!b.Present) return b;
            foreach (var o in Wmi.Query(@"root\wmi", "SELECT FullChargedCapacity FROM BatteryFullChargedCapacity"))
                full += Wmi.L(o, "FullChargedCapacity");
            b.DischargeW = dis / 1000.0; b.ChargeW = chg / 1000.0; b.RemainingWh = rem / 1000.0;
            b.Volts = volts / 1000.0; b.FullWh = full > 0 ? full / 1000.0 : double.NaN;
            b.DesignWh = designWh; b.Cycles = cycles; b.Name = batDesign;
            return b;
        }

        void ReadEnergy()
        {
            var en = pdh.Get("energy"); var et = pdh.Get("etime"); var ep = pdh.Get("epower");
            double pkg = double.NaN, cores = double.NaN, gfx = double.NaN, dram = double.NaN, psys = double.NaN;
            foreach (var kv in en)
            {
                string inst = kv.Key;
                if (inst == "_Total") continue;
                double e = kv.Value, t = U.Val(et, inst), w = double.NaN;
                double[] prev;
                if (prevEnergy.TryGetValue(inst, out prev))
                {
                    double de = e - prev[0], dtm = t - prev[1];
                    // Energy is in picowatt-hours, Time in milliseconds.
                    if (de >= 0 && dtm > 0) w = de * 3.6e-9 / (dtm / 1000.0);
                }
                prevEnergy[inst] = new[] { e, t };
                if (double.IsNaN(w)) { double p = U.Val(ep, inst); if (!double.IsNaN(p)) w = p / 1000.0; }
                if (double.IsNaN(w)) continue;
                string l = inst.ToLowerInvariant();
                if (l.EndsWith("_pkg")) pkg = (double.IsNaN(pkg) ? 0 : pkg) + w;
                else if (l.EndsWith("_pp0")) cores = (double.IsNaN(cores) ? 0 : cores) + w;
                else if (l.EndsWith("_pp1")) gfx = (double.IsNaN(gfx) ? 0 : gfx) + w;
                else if (l.EndsWith("_dram")) dram = (double.IsNaN(dram) ? 0 : dram) + w;
                else if (l.Contains("psys")) psys = (double.IsNaN(psys) ? 0 : psys) + w;
            }
            PkgW = pkg; CoresW = cores; GfxW = gfx; DramW = dram; PsysW = psys;
        }

        string TypeOf(string inst)
        {
            int c; string l;
            return EffClass.TryGetValue(inst, out c) && classLabel.TryGetValue(c, out l) ? l : "";
        }

        public void Sample()
        {
            try { SampleInner(); LastError = null; }
            catch (Exception e) { LastError = e.Message; }
        }

        void SampleInner()
        {
            pdh.Collect();
            var procs = Procs.Snapshot();
            DateTime now = DateTime.UtcNow;
            double dt = Math.Max(0.001, (now - prevAt).TotalSeconds);
            Dt = dt; MeasuredSeconds += dt; SampleCount++;
            double alpha = 1 - Math.Exp(-dt / 4.0);

            // ---- CPUs
            var busy = pdh.Get("busy"); var c1 = pdh.Get("c1"); var c2 = pdh.Get("c2"); var c3 = pdh.Get("c3");
            var c1s = pdh.Get("c1s"); var c2s = pdh.Get("c2s"); var c3s = pdh.Get("c3s");
            var breaks = pdh.Get("breaks"); var actual = pdh.Get("actual"); var nominal = pdh.Get("nominal");
            var perf = pdh.Get("perf"); var limit = pdh.Get("limit"); var parked = pdh.Get("parked");
            var intr = pdh.Get("intr"); var dpcs = pdh.Get("dpcs"); var intrpct = pdh.Get("intrpct"); var dpcpct = pdh.Get("dpcpct");
            Func<string, CpuRow> mk = inst =>
            {
                var r = new CpuRow();
                r.Inst = inst; r.Type = TypeOf(inst);
                r.Busy = U.Val(busy, inst); r.C1 = U.Val(c1, inst); r.C2 = U.Val(c2, inst); r.C3 = U.Val(c3, inst);
                r.C1s = U.Val(c1s, inst); r.C2s = U.Val(c2s, inst); r.C3s = U.Val(c3s, inst);
                r.Breaks = U.Val(breaks, inst); r.Actual = U.Val(actual, inst); r.Nominal = U.Val(nominal, inst);
                r.Perf = U.Val(perf, inst); r.Limit = U.Val(limit, inst); r.Parked = U.Val(parked, inst);
                r.Intr = U.Val(intr, inst);
                return r;
            };
            var cpus = new List<CpuRow>();
            foreach (var inst in busy.Keys)
            {
                var m = CpuRx.Match(inst);
                if (!m.Success) continue;
                var r = mk(inst);
                r.Index = int.Parse(m.Groups[1].Value) * 64 + int.Parse(m.Groups[2].Value);
                cpus.Add(r);
            }
            cpus.Sort((a, b) => a.Index.CompareTo(b.Index));
            Cpus = cpus;
            All = mk("_Total");
            CpuPct = All.Busy;
            Wakeups = cpus.Sum(r => U.Bad(r.Breaks) ? 0 : r.Breaks);
            Interrupts = U.Val(intr, "_Total");
            Dpcs = U.Val(dpcs, "_Total");
            double intrPct = U.Val(intrpct, "_Total"), dpcPct = U.Val(dpcpct, "_Total");
            CtxSw = U.Val(pdh.Get("ctxsw"), "");
            if (U.Bad(CtxSw)) CtxSw = pdh.Get("ctxsw").Values.FirstOrDefault();
            Syscalls = pdh.Get("syscalls").Values.FirstOrDefault();

            // ---- energy, meters, thermal, I/O
            ReadEnergy();
            MeterW = U.Val(pdh.Get("pmeter"), "_Total") / 1000.0;
            var temps = new List<KeyValuePair<string, double>>();
            foreach (var kv in pdh.Get("temp"))
                if (kv.Value > 0) temps.Add(new KeyValuePair<string, double>(kv.Key, kv.Value / 10.0 - 273.15));
            temps.Sort((a, b) => string.CompareOrdinal(a.Key, b.Key));
            Temps = temps;
            Passive = pdh.Get("passive");
            DiskBps = pdh.Get("disk").Values.FirstOrDefault();
            NetBps = pdh.Get("net").Values.Sum();

            // ---- GPU per process: per engine sum over processes, process value = max over engines
            var perPidEngine = new Dictionary<int, Dictionary<string, double>>();
            var perEngine = new Dictionary<string, double>();
            foreach (var kv in pdh.Get("gpu"))
            {
                var m = GpuRx.Match(kv.Key);
                if (!m.Success) continue;
                int pid = int.Parse(m.Groups[1].Value);
                string eng = m.Groups[2].Value;
                Dictionary<string, double> e;
                if (!perPidEngine.TryGetValue(pid, out e)) perPidEngine[pid] = e = new Dictionary<string, double>();
                double o;
                e[eng] = (e.TryGetValue(eng, out o) ? o : 0) + kv.Value;
                perEngine[eng] = (perEngine.TryGetValue(eng, out o) ? o : 0) + kv.Value;
            }
            GpuPct = Math.Min(100, perEngine.Count > 0 ? perEngine.Values.Max() : 0);
            var gpuByPid = perPidEngine.ToDictionary(kv => kv.Key, kv => Math.Min(100, kv.Value.Values.Max()));

            // ---- battery and system state
            Bat = ReadBattery();
            if (Bat.Present && Bat.Discharging && Bat.DischargeW > 0) BatW = U.Ema(BatW, Bat.DischargeW, alpha);
            else BatW = double.NaN;
            N.GetSystemPowerStatus(out Sps);
            uint tmax, tmin, tcur;
            if (N.NtQueryTimerResolution(out tmax, out tmin, out tcur) == 0)
            { TimerCurMs = tcur / 1e4; TimerFinestMs = tmin / 1e4; TimerCoarsestMs = tmax / 1e4; }
            if (SampleCount % 3 == 1)
            {
                foreach (var o in Wmi.Query(@"root\wmi", "SELECT CurrentBrightness FROM WmiMonitorBrightness"))
                    Brightness = (int)Wmi.L(o, "CurrentBrightness");
            }
            Tunables.Refresh();

            // ---- devices
            if ((now - devsAt).TotalSeconds > 120)
            {
                var fresh = Devices.Enumerate(AllDevices);
                var old = Devs.ToDictionary(d => d.Id, d => d);
                foreach (var d in fresh)
                {
                    DevEntry o;
                    if (old.TryGetValue(d.Id, out o)) { d.Samples = o.Samples; d.OnSamples = o.OnSamples; d.Transitions = o.Transitions; d.State = o.State; }
                }
                Devs = fresh; devsAt = now;
            }
            foreach (var d in Devs)
            {
                int st = Devices.PowerState(d.DevInst);
                if (st == 0) continue;
                if (d.Samples > 0 && st != d.State) d.Transitions++;
                d.State = st; d.Samples++;
                if (st == 1) d.OnSamples++;
            }

            // ---- processes
            var svc = services;
            var raw = new List<Row>();
            var deltas = new List<KeyValuePair<ProcSample, double[]>>();   // cpuMs/s, cycles, events/s, io/s
            double totalCycles = 0, totalCpuMs = 0;
            foreach (var p in procs.Values)
            {
                if (p.Pid == 0) continue;
                ProcSample q;
                if (!prevProcs.TryGetValue(p.Pid, out q) || q.Create != p.Create)
                {
                    if (p.Create < prevFileTime) continue;   // not new and not comparable
                    q = new ProcSample();                     // started during this interval
                }
                double cpuMs = Math.Max(0, p.CpuTime - q.CpuTime) / 1e4 / dt;
                double cyc = p.Cycles >= q.Cycles ? (double)(p.Cycles - q.Cycles) : 0;
                double ev = Math.Max(0, p.CtxSw - q.CtxSw) / dt;
                double io = Math.Max(0, p.IoBytes - q.IoBytes) / dt;
                totalCycles += cyc; totalCpuMs += cpuMs;
                deltas.Add(new KeyValuePair<ProcSample, double[]>(p, new[] { cpuMs, cyc, ev, io }));
            }
            double intrMs = U.Bad(intrPct) ? 0 : intrPct / 100 * 1000 * NCpu;
            double dpcMs = U.Bad(dpcPct) ? 0 : dpcPct / 100 * 1000 * NCpu;
            double mhz = U.Bad(All.Actual) || All.Actual <= 0 ? 1000 : All.Actual;
            double intrCyc = intrMs / 1000 * dt * mhz * 1e6, dpcCyc = dpcMs / 1000 * dt * mhz * 1e6;
            bool byCycles = totalCycles > 0;
            double denom = byCycles ? totalCycles + intrCyc + dpcCyc : totalCpuMs + intrMs + dpcMs;
            double gpuTotal = gpuByPid.Where(kv => kv.Key != 0).Sum(kv => kv.Value);
            bool rapl = !U.Bad(CoresW);
            double attributedGpu = 0;

            foreach (var kv in deltas)
            {
                var p = kv.Key; var d = kv.Value;
                double g; gpuByPid.TryGetValue(p.Pid, out g);
                var r = new Row();
                r.Key = p.Pid + ":" + p.Create;
                r.CpuMs = d[0]; r.Events = d[2]; r.Io = d[3]; r.Gpu = g;
                string sv;
                bool hasSvc = svc.TryGetValue(p.Pid, out sv);
                r.Category = IsKernel(p) ? "Kernel" : hasSvc ? "Service" : "Process";
                r.Desc = hasSvc ? U.F("{0} [{1}]", p.Name, sv) : p.Name;
                if (rapl)
                {
                    double share = denom > 0 ? (byCycles ? d[1] : d[0]) / denom : 0;
                    double gshare = gpuTotal > 0 ? g / gpuTotal : 0;
                    double gw = U.Bad(GfxW) ? 0 : gshare * GfxW;
                    attributedGpu += gw;
                    r.Power = share * CoresW + gw;
                }
                if (r.CpuMs < 0.01 && r.Events < 0.1 && r.Io < 1 && r.Gpu < 0.01) continue;
                raw.Add(r);
            }
            if (!U.Bad(intrPct))
            {
                var r = new Row(); r.Key = "k:intr"; r.Category = "Kernel"; r.Desc = "[Hardware interrupts (ISRs)]";
                r.CpuMs = intrMs; r.Events = Interrupts;
                if (rapl && denom > 0) r.Power = (byCycles ? intrCyc : intrMs) / denom * CoresW;
                raw.Add(r);
                r = new Row(); r.Key = "k:dpc"; r.Category = "Kernel"; r.Desc = "[Deferred procedure calls (DPCs)]";
                r.CpuMs = dpcMs; r.Events = Dpcs;
                if (rapl && denom > 0) r.Power = (byCycles ? dpcCyc : dpcMs) / denom * CoresW;
                raw.Add(r);
            }
            // Platform rows: the parts of measured power that are not per-process.
            Action<string, string, double> plat = (key, desc, w) =>
            {
                if (U.Bad(w)) return;
                var r = new Row(); r.Key = key; r.Category = "Platform"; r.Desc = desc; r.Power = Math.Max(0, w); r.Platform = true;
                raw.Add(r);
            };
            if (!U.Bad(GfxW)) plat("p:gfx", "[GPU idle / unattributed]", GfxW - attributedGpu);
            if (!U.Bad(PkgW)) plat("p:soc", "[SoC uncore: memory controller, fabric, media, I/O (package - cores - GPU)]",
                PkgW - (U.Bad(CoresW) ? 0 : CoresW) - (U.Bad(GfxW) ? 0 : GfxW));
            if (!U.Bad(DramW)) plat("p:dram", "[DRAM]", DramW);
            if (!U.Bad(Bat.DischargeW) && Bat.Discharging && Bat.DischargeW > 0 && !U.Bad(PkgW))
                plat("p:rest", "[Rest of platform: display, storage, Wi-Fi, VRM losses (battery - package - DRAM)]",
                    Bat.DischargeW - PkgW - (U.Bad(DramW) ? 0 : DramW));

            // ---- smooth into the displayed rows
            var seen = new HashSet<string>();
            foreach (var r in raw)
            {
                seen.Add(r.Key);
                Row s;
                if (!Rows.TryGetValue(r.Key, out s)) { Rows[r.Key] = r; continue; }
                s.Power = U.Ema(s.Power, r.Power, alpha); s.CpuMs = U.Ema(s.CpuMs, r.CpuMs, alpha);
                s.Events = U.Ema(s.Events, r.Events, alpha); s.Gpu = U.Ema(s.Gpu, r.Gpu, alpha); s.Io = U.Ema(s.Io, r.Io, alpha);
                s.Desc = r.Desc; s.Category = r.Category;
            }
            // Processes that were idle this interval decay instead of vanishing; exited ones are dropped.
            foreach (var k in Rows.Keys.ToList())
            {
                if (seen.Contains(k)) continue;
                var s = Rows[k];
                int pid; string[] parts = k.Split(':');
                ProcSample ps;
                bool alive = int.TryParse(parts[0], out pid) && procs.TryGetValue(pid, out ps) && ps.Create.ToString(U.CI) == parts[1];
                if (!alive) { Rows.Remove(k); continue; }
                s.Power = U.Ema(s.Power, rapl ? 0 : double.NaN, alpha); s.CpuMs = U.Ema(s.CpuMs, 0, alpha);
                s.Events = U.Ema(s.Events, 0, alpha); s.Gpu = U.Ema(s.Gpu, 0, alpha); s.Io = U.Ema(s.Io, 0, alpha);
                if (s.CpuMs < 0.005 && s.Events < 0.05 && s.Io < 0.5 && s.Gpu < 0.005) Rows.Remove(k);
            }

            prevProcs = procs; prevAt = now; prevFileTime = now.ToFileTimeUtc();
        }

        static bool IsKernel(ProcSample p)
        {
            return p.Pid == 4 || p.Name == "Registry" || p.Name == "Memory Compression" || p.Name == "Secure System" || p.Name == "Interrupts";
        }
    }

    // ------------------------------------------------------------------ views
    sealed class View
    {
        public List<string> Head = new List<string>();
        public List<string> Body = new List<string>();
        public bool Selectable;
    }

    static class Views
    {
        public static readonly string[] TabNames = { "Overview", "Idle stats", "Frequency stats", "Device stats", "Tunables" };
        public static readonly string[] SortNames = { "power", "CPU", "events", "GPU", "I/O" };

        static string Heat(double frac, string text)
        {
            if (U.Bad(frac)) return text;
            if (frac >= 0.5) return A.Red + text + A.R;
            if (frac >= 0.2) return A.Yel + text + A.R;
            return text;
        }

        static string Bar(double frac, int width)
        {
            if (U.Bad(frac) || frac <= 0) return "";
            frac = Math.Min(1, frac);
            double cells = frac * width;
            int full = (int)cells;
            string[] parts = { "", "▏", "▎", "▍", "▌", "▋", "▊", "▉" };
            string s = new string('█', full);
            int rem = (int)((cells - full) * 8);
            if (full < width && rem > 0) s += parts[rem];
            return s;
        }

        public static View Overview(Sampler s, int sort)
        {
            var v = new View();
            var b = s.Bat;
            if (b.Present)
            {
                double pct = !U.Bad(b.FullWh) && b.FullWh > 0 ? 100 * b.RemainingWh / b.FullWh : s.Sps.BatteryLifePercent;
                if (b.Discharging && !U.Bad(s.BatW))
                {
                    v.Head.Add(U.F("The battery reports a discharge rate of {0}{1}{2}", A.B, U.Watts(s.BatW), A.R));
                    v.Head.Add(U.F("The estimated remaining time is {0}{1}{2} ({3:0}%, {4:0.0} of {5:0.0} Wh)",
                        A.B, U.Hm(b.RemainingWh / s.BatW), A.R, pct, b.RemainingWh, b.FullWh));
                }
                else if (b.Charging)
                    v.Head.Add(U.F("On AC power. Battery charging at {0} ({1:0}%).", U.Watts(b.ChargeW), pct));
                else if (b.Discharging)
                    v.Head.Add(U.F("On battery ({0:0}%). Waiting for the first discharge rate reading.", pct));
                else
                    v.Head.Add(U.F("On AC power. Battery not charging ({0:0}%).", pct));
            }
            else v.Head.Add("No battery found.");
            if ((s.Sps.SystemStatusFlag & 1) != 0) v.Head[v.Head.Count - 1] += A.Grn + "  Energy saver is on." + A.R;
            v.Head.Add("");
            v.Head.Add(U.F("Summary: {0}{1:0.0}{2} wakeups/s, {3:0} interrupts/s, {4:0} context switches/s, {5:0.0}% CPU, {6:0.0}% GPU",
                A.B, s.Wakeups, A.R, s.Interrupts, s.CtxSw, s.CpuPct, s.GpuPct));
            if (!U.Bad(s.PkgW))
                v.Head.Add(U.F("CPU package {0} (cores {1}, GPU {2}, uncore {3})   DRAM {4}{5}",
                    U.Watts(s.PkgW), U.Watts(s.CoresW), U.Watts(s.GfxW),
                    U.Watts(s.PkgW - (U.Bad(s.CoresW) ? 0 : s.CoresW) - (U.Bad(s.GfxW) ? 0 : s.GfxW)), U.Watts(s.DramW),
                    U.Bad(s.PsysW) ? "" : "   Platform (PSys) " + U.Watts(s.PsysW)));
            else v.Head.Add("No RAPL energy counters found: per-process power estimates are not available.");
            var ov = Tunables.All.FirstOrDefault(t => t.Overlay);
            string temp = s.Temps.Count > 0 ? U.F("{0:0.0} °C", s.Temps.Max(t => t.Value)) : "-";
            v.Head.Add(U.F("Power mode: {0}   Plan: {1}   Timer resolution: {2:0.###} ms   Temp: {3}",
                ov != null && ov.Exists ? ov.DcText : "-", Tunables.SchemeName, s.TimerCurMs, temp));
            if (s.LastError != null) v.Head.Add(A.Red + "Sampling error: " + s.LastError + A.R);
            v.Head.Add("");
            string[] cols = { "Power est.", "CPU ms/s", "Events/s", "GPU %", "I/O/s" };
            cols[sort] = cols[sort] + "*";
            v.Head.Add(A.B + U.F("{0,11} {1,9} {2,9} {3,6} {4,9}  {5,-9} {6}", cols[0], cols[1], cols[2], cols[3], cols[4], "Category", "Description") + A.R);

            Func<Row, double> key;
            switch (sort)
            {
                case 1: key = r => r.CpuMs; break;
                case 2: key = r => r.Events; break;
                case 3: key = r => r.Gpu; break;
                case 4: key = r => r.Io; break;
                default: key = r => U.Bad(r.Power) ? r.CpuMs / 1e6 : r.Power; break;
            }
            double total = !U.Bad(s.BatW) ? s.BatW : s.PkgW;
            foreach (var r in s.Rows.Values.OrderByDescending(key).ThenByDescending(r => r.CpuMs))
            {
                string pw = U.Watts(r.Power);
                if (!U.Bad(r.Power) && !U.Bad(total) && total > 0) pw = Heat(r.Power / total, U.F("{0,11}", pw));
                else pw = U.F("{0,11}", pw);
                string cat = r.Platform ? A.Cyan + U.F("{0,-9}", r.Category) + A.R : U.F("{0,-9}", r.Category);
                if (r.Platform)
                    v.Body.Add(U.F("{0} {1,9} {2,9} {3,6} {4,9}  {5} {6}", pw, "", "", "", "", cat, r.Desc));
                else
                    v.Body.Add(U.F("{0} {1,9:0.0} {2,9:0.0} {3,6} {4,9}  {5} {6}", pw, r.CpuMs, r.Events,
                        r.Gpu >= 0.05 ? r.Gpu.ToString("0.0", U.CI) : "", r.Io >= 1 ? U.Bytes(r.Io) : "", cat, r.Desc));
            }
            return v;
        }

        public static View Idle(Sampler s)
        {
            var v = new View();
            v.Head.Add("Idle state residency per logical CPU, as reported by Windows.");
            v.Head.Add("C1 is a light halt. C2 and C3 are the deeper states the firmware maps to hardware core C-states.");
            v.Head.Add(U.F("Wakeups (idle break events): {0}{1:0.0}/s{2}   Interrupts: {3:0}/s   DPCs: {4:0}/s   Timer resolution: {5:0.###} ms (finest {6:0.###}, coarsest {7:0.###})",
                A.B, s.Wakeups, A.R, s.Interrupts, s.Dpcs, s.TimerCurMs, s.TimerFinestMs, s.TimerCoarsestMs));
            if (s.CoreSummary != "") v.Head.Add("Cores: " + s.CoreSummary);
            v.Head.Add("");
            v.Head.Add(A.B + U.F("{0,5} {1,-5} {2,7} {3,7} {4,7} {5,7} {6,9} {7,9} {8,9} {9,10} {10,8}  {11}",
                "CPU", "Type", "Busy %", "C1 %", "C2 %", "C3 %", "C1/s", "C2/s", "C3/s", "Wakeups/s", "Intr/s", "C3 residency") + A.R);
            Action<CpuRow, string> add = (r, name) =>
            {
                v.Body.Add(U.F("{0,5} {1,-5} {2,7} {3,7} {4,7} {5,7} {6,9} {7,9} {8,9} {9,10} {10,8}  {11}{12}",
                    name, r.Type, U.Num(r.Busy, "0.0"), U.Num(r.C1, "0.0"), U.Num(r.C2, "0.0"), U.Num(r.C3, "0.0"),
                    U.Num(r.C1s, "0.0"), U.Num(r.C2s, "0.0"), U.Num(r.C3s, "0.0"), U.Num(r.Breaks, "0.0"), U.Num(r.Intr, "0"),
                    Bar(r.C3 / 100, 20), r.Parked > 0 ? A.Dim + " parked" + A.R : ""));
            };
            foreach (var r in s.Cpus) add(r, r.Index.ToString(U.CI));
            if (s.Cpus.Count > 0) { v.Body.Add(""); add(s.All, "All"); }
            return v;
        }

        public static View Freq(Sampler s)
        {
            var v = new View();
            v.Head.Add("Effective frequency per logical CPU while not idle (Windows \"Actual Frequency\").");
            v.Head.Add("Perf % is relative to the base frequency; above 100 means turbo. Limit % below 100 means the CPU is being held back (power, thermal, or policy).");
            double avg = s.All.Actual;
            v.Head.Add(U.F("Average: {0}{1} MHz{2}   Base: {3} MHz   Busy: {4:0.0}%", A.B, U.Num(avg, "0"), A.R, U.Num(s.All.Nominal, "0"), s.All.Busy));
            v.Head.Add("");
            v.Head.Add(A.B + U.F("{0,5} {1,-5} {2,11} {3,9} {4,8} {5,8} {6,7}  {7}", "CPU", "Type", "Actual MHz", "Base MHz", "Perf %", "Limit %", "Busy %", "") + A.R);
            double max = Math.Max(1, s.Cpus.Count > 0 ? s.Cpus.Max(r => U.Bad(r.Actual) ? 0 : r.Actual) : 1);
            foreach (var r in s.Cpus)
            {
                string lim = U.Num(r.Limit, "0");
                if (!U.Bad(r.Limit) && r.Limit < 100) lim = A.Yel + U.F("{0,8}", lim) + A.R; else lim = U.F("{0,8}", lim);
                v.Body.Add(U.F("{0,5} {1,-5} {2,11} {3,9} {4,8} {5} {6,7}  {7}{8}", r.Index, r.Type, U.Num(r.Actual, "0"), U.Num(r.Nominal, "0"),
                    U.Num(r.Perf, "0.0"), lim, U.Num(r.Busy, "0.0"), Bar(r.Actual / max, 24), r.Parked > 0 ? A.Dim + " parked" + A.R : ""));
            }
            return v;
        }

        public static View Device(Sampler s)
        {
            var v = new View();
            var b = s.Bat;
            v.Head.Add(A.B + "Battery" + A.R);
            if (b.Present)
            {
                string state = b.Charging ? "charging" : b.Discharging ? "discharging" : b.Online ? "on AC, not charging" : "idle";
                double wear = !U.Bad(b.DesignWh) && b.DesignWh > 0 && !U.Bad(b.FullWh) ? 100 * (1 - b.FullWh / b.DesignWh) : double.NaN;
                v.Head.Add(U.F("  {0}   state: {1}   rate: {2}   voltage: {3} V", b.Name == "" ? "Battery" : b.Name, state,
                    b.Charging ? U.Watts(b.ChargeW) + " in" : b.Discharging ? U.Watts(b.DischargeW) + " out" : "-", U.Num(b.Volts, "0.00")));
                v.Head.Add(U.F("  capacity: {0} / {1} Wh now, design {2} Wh, wear {3}%{4}", U.Num(b.RemainingWh, "0.0"), U.Num(b.FullWh, "0.0"),
                    U.Num(b.DesignWh, "0.0"), U.Num(wear, "0.0"), b.Cycles > 0 ? ", " + b.Cycles + " cycles" : ""));
            }
            else v.Head.Add("  none");
            v.Head.Add(A.B + "Power meters" + A.R);
            v.Head.Add(U.F("  RAPL package {0}   cores {1}   graphics {2}   DRAM {3}{4}   ACPI power meter {5}",
                U.Watts(s.PkgW), U.Watts(s.CoresW), U.Watts(s.GfxW), U.Watts(s.DramW), U.Bad(s.PsysW) ? "" : "   PSys " + U.Watts(s.PsysW), U.Watts(s.MeterW)));
            v.Head.Add(A.B + "Thermal" + A.R);
            v.Head.Add("  " + (s.Temps.Count == 0 ? "no thermal zones" : string.Join("   ", s.Temps.Select(t =>
            {
                double pl = U.Val(s.Passive, t.Key);
                return U.F("{0} {1:0.0} °C{2}", t.Key, t.Value, !U.Bad(pl) && pl < 100 ? U.F(" (throttled to {0:0}%)", pl) : "");
            }))));
            v.Head.Add(A.B + "Other" + A.R);
            v.Head.Add(U.F("  display brightness: {0}   disk: {1}/s   network: {2}/s", s.Brightness >= 0 ? s.Brightness + "%" : "-", U.Bytes(s.DiskBps), U.Bytes(s.NetBps)));
            v.Head.Add("");
            v.Head.Add(A.B + "Device power states" + A.R + U.F("  (D0 = on, D3 = off. Active = share of {0} samples spent in D0.)", s.SampleCount));
            v.Head.Add(A.B + U.F("{0,8} {1,-5} {2,7}  {3,-16} {4}", "Active", "State", "Changes", "Class", "Device") + A.R);
            foreach (var d in s.Devs.OrderByDescending(d => d.Samples > 0 ? (double)d.OnSamples / d.Samples : 0).ThenBy(d => d.Cls).ThenBy(d => d.Name))
            {
                double act = d.Samples > 0 ? 100.0 * d.OnSamples / d.Samples : double.NaN;
                string st = d.State >= 1 && d.State <= 4 ? "D" + (d.State - 1) : "?";
                if (st == "D0") st = A.Yel + U.F("{0,-5}", st) + A.R; else st = A.Grn + U.F("{0,-5}", st) + A.R;
                v.Body.Add(U.F("{0,7}% {1} {2,7}  {3,-16} {4}", U.Num(act, "0.0"), st, d.Transitions, d.Cls.Length > 16 ? d.Cls.Substring(0, 16) : d.Cls, d.Name));
            }
            return v;
        }

        public static View Tunes()
        {
            var v = new View(); v.Selectable = true;
            v.Head.Add(U.F("Power plan \"{0}\". Values shown are for battery (and AC for reference). <Enter> toggles the selected setting's battery value.", Tunables.SchemeName));
            v.Head.Add("Changes go to the active plan and take effect immediately. No admin needed.");
            v.Head.Add("");
            v.Head.Add(A.B + U.F("  {0,-6} {1,-62} {2,-28} {3}", "Status", "Setting", "On battery", "On AC") + A.R);
            foreach (var t in Tunables.All)
            {
                if (!t.Exists) continue;
                string st = t.Good ? A.Grn + "Good  " + A.R : A.Red + "Bad   " + A.R;
                v.Body.Add(U.F("  {0} {1,-62} {2,-28} {3}", st, t.Desc, t.DcText, t.AcText));
            }
            return v;
        }

        public static View Get(int tab, Sampler s, int sort)
        {
            switch (tab)
            {
                case 1: return Idle(s);
                case 2: return Freq(s);
                case 3: return Device(s);
                case 4: return Tunes();
                default: return Overview(s, sort);
            }
        }
    }

    // ------------------------------------------------------------------ program
    static class Program
    {
        static double interval = 2;
        static TextWriter Out;

        static int Main(string[] args)
        {
            bool report = false, autoTune = false, allDevices = false;
            double time = 10;
            for (int i = 0; i < args.Length; i++)
            {
                string a = args[i].ToLowerInvariant();
                if (a == "--report" || a == "-r") report = true;
                else if (a == "--auto-tune") autoTune = true;
                else if (a == "--all-devices") allDevices = true;
                else if ((a == "--time" || a == "-t") && i + 1 < args.Length) time = double.Parse(args[++i], U.CI);
                else if ((a == "--interval" || a == "-i") && i + 1 < args.Length) interval = Math.Max(0.5, double.Parse(args[++i], U.CI));
                else if (a == "--help" || a == "-h" || a == "/?") { Usage(); return 0; }
                else { Console.Error.WriteLine("Unknown option: " + args[i]); Usage(); return 2; }
            }

            IntPtr hOut = N.GetStdHandle(-11);
            uint oldMode; bool haveMode = N.GetConsoleMode(hOut, out oldMode);
            uint oldCp = N.GetConsoleOutputCP();
            if (haveMode) { N.SetConsoleMode(hOut, oldMode | 0x4 /*VT processing*/); N.SetConsoleOutputCP(65001); }
            Out = new StreamWriter(Console.OpenStandardOutput(), new UTF8Encoding(false));
            try
            {
                if (autoTune) return AutoTune();
                if (report) return Report(time, allDevices);
                if (Console.IsInputRedirected)
                {
                    Out.WriteLine("Interactive mode needs a console. Use --report for a text report.");
                    return 1;
                }
                return Interactive(allDevices);
            }
            finally
            {
                Out.Flush();
                if (haveMode) { N.SetConsoleMode(hOut, oldMode); N.SetConsoleOutputCP(oldCp); }
            }
        }

        static void Usage()
        {
            Console.WriteLine("PowerTOP for Windows 0.1");
            Console.WriteLine("Usage: powertop [options]");
            Console.WriteLine("  (no options)       interactive mode");
            Console.WriteLine("  -r, --report       measure, then print a text report of all tabs and exit");
            Console.WriteLine("  -t, --time SEC     measurement time for --report (default 10)");
            Console.WriteLine("  -i, --interval SEC refresh interval (default 2)");
            Console.WriteLine("  --auto-tune        set every tunable to its power-saving value (battery only) and exit");
            Console.WriteLine("  --all-devices      include software and virtual devices in Device stats");
            Console.WriteLine();
            Console.WriteLine("Keys: Tab/Shift+Tab or Left/Right switch tabs, 1-5 jump to a tab, Up/Down/PgUp/PgDn scroll,");
            Console.WriteLine("      Enter/Space toggle a tunable, s change sort (Overview), r reset device stats, q/Esc quit.");
        }

        static int AutoTune()
        {
            Tunables.Refresh();
            int changed = 0;
            foreach (var t in Tunables.All.ToList())
            {
                if (!t.Exists || t.Good) continue;
                Out.WriteLine(Tunables.Toggle(t));
                changed++;
            }
            Out.WriteLine(changed == 0 ? "All tunables are already Good." : U.F("Changed {0} setting(s).", changed));
            return 0;
        }

        static int Report(double time, bool allDevices)
        {
            Out.WriteLine("PowerTOP for Windows report. Measuring for {0} s...", time); Out.Flush();
            var s = new Sampler(allDevices);
            DateTime end = DateTime.UtcNow.AddSeconds(time);
            do
            {
                Thread.Sleep(TimeSpan.FromSeconds(Math.Min(interval, Math.Max(0.2, (end - DateTime.UtcNow).TotalSeconds))));
                s.Sample();
            } while (DateTime.UtcNow < end);

            string cpuName = "";
            foreach (var o in Wmi.Query(@"root\cimv2", "SELECT Name FROM Win32_Processor")) cpuName = Wmi.S(o, "Name");
            string model = "";
            foreach (var o in Wmi.Query(@"root\cimv2", "SELECT Manufacturer, Model FROM Win32_ComputerSystem")) model = Wmi.S(o, "Manufacturer") + " " + Wmi.S(o, "Model");
            Out.WriteLine(U.F("System: {0}, {1}, {2} logical CPUs. {3}", model, cpuName, s.NCpu, s.CoreSummary));
            Out.WriteLine(U.F("Measured {0:0.0} s in {1} samples, {2}", s.MeasuredSeconds, s.SampleCount, DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss", U.CI)));
            for (int tab = 0; tab < Views.TabNames.Length; tab++)
            {
                Out.WriteLine();
                Out.WriteLine("==== " + Views.TabNames[tab] + " ====");
                var v = Views.Get(tab, s, 0);
                foreach (var l in v.Head) Out.WriteLine(U.Strip(l).TrimEnd());
                foreach (var l in v.Body) Out.WriteLine(U.Strip(l).TrimEnd());
            }
            return 0;
        }

        static int Interactive(bool allDevices)
        {
            Console.TreatControlCAsInput = true;
            Out.Write("\x1b[?1049h\x1b[?25l\x1b[H\x1b[2JPowerTOP for Windows: measuring..."); Out.Flush();
            int tab = 0, sort = 0;
            int[] scroll = new int[Views.TabNames.Length];
            int sel = 0;
            string msg = null; DateTime msgUntil = DateTime.MinValue;
            Sampler s = null;
            try
            {
                s = new Sampler(allDevices);
                Thread.Sleep(1000);
                s.Sample();
                DateTime next = DateTime.UtcNow.AddSeconds(interval);
                bool dirty = true; int lastW = 0, lastH = 0;
                while (true)
                {
                    if (DateTime.UtcNow >= next) { s.Sample(); next = DateTime.UtcNow.AddSeconds(interval); dirty = true; }
                    while (Console.KeyAvailable)
                    {
                        var k = Console.ReadKey(true);
                        dirty = true;
                        bool ctrl = (k.Modifiers & ConsoleModifiers.Control) != 0, shift = (k.Modifiers & ConsoleModifiers.Shift) != 0;
                        int n = Views.TabNames.Length;
                        switch (k.Key)
                        {
                            case ConsoleKey.Q: case ConsoleKey.Escape: return 0;
                            case ConsoleKey.C: if (ctrl) return 0; break;
                            case ConsoleKey.Tab: tab = (tab + (shift ? n - 1 : 1)) % n; break;
                            case ConsoleKey.RightArrow: tab = (tab + 1) % n; break;
                            case ConsoleKey.LeftArrow: tab = (tab + n - 1) % n; break;
                            case ConsoleKey.D1: case ConsoleKey.D2: case ConsoleKey.D3: case ConsoleKey.D4: case ConsoleKey.D5:
                                tab = k.Key - ConsoleKey.D1; break;
                            case ConsoleKey.UpArrow: if (tab == 4) sel--; else scroll[tab]--; break;
                            case ConsoleKey.DownArrow: if (tab == 4) sel++; else scroll[tab]++; break;
                            case ConsoleKey.PageUp: scroll[tab] -= 10; if (tab == 4) sel -= 10; break;
                            case ConsoleKey.PageDown: scroll[tab] += 10; if (tab == 4) sel += 10; break;
                            case ConsoleKey.Home: scroll[tab] = 0; sel = 0; break;
                            case ConsoleKey.End: scroll[tab] = int.MaxValue / 2; sel = int.MaxValue / 2; break;
                            case ConsoleKey.S: if (tab == 0) { sort = (sort + 1) % Views.SortNames.Length; msg = "Sorting by " + Views.SortNames[sort]; msgUntil = DateTime.UtcNow.AddSeconds(3); } break;
                            case ConsoleKey.R:
                                foreach (var d in s.Devs) { d.Samples = d.OnSamples = d.Transitions = 0; }
                                msg = "Device statistics reset"; msgUntil = DateTime.UtcNow.AddSeconds(3); break;
                            case ConsoleKey.Enter: case ConsoleKey.Spacebar:
                                if (tab == 4)
                                {
                                    var list = Tunables.All.Where(t => t.Exists).ToList();
                                    if (list.Count > 0)
                                    {
                                        sel = Math.Max(0, Math.Min(sel, list.Count - 1));
                                        msg = Tunables.Toggle(list[sel]);
                                        msgUntil = DateTime.UtcNow.AddSeconds(6);
                                    }
                                }
                                break;
                        }
                    }
                    int w = 120, h = 40;
                    try { w = Console.WindowWidth; h = Console.WindowHeight; } catch { }
                    if (w != lastW || h != lastH) { dirty = true; lastW = w; lastH = h; }
                    if (msg != null && DateTime.UtcNow > msgUntil) { msg = null; dirty = true; }
                    if (dirty)
                    {
                        Render(s, tab, sort, scroll, ref sel, w, h, msg);
                        dirty = false;
                    }
                    Thread.Sleep(30);
                }
            }
            finally
            {
                Out.Write("\x1b[0m\x1b[?25h\x1b[?1049l"); Out.Flush();
                if (Tunables.Log.Count > 0)
                {
                    Out.WriteLine("Power settings changed this session (battery values of plan \"" + Tunables.SchemeName + "\"):");
                    foreach (var l in Tunables.Log) Out.WriteLine("  " + l);
                }
            }
        }

        static void Render(Sampler s, int tab, int sort, int[] scroll, ref int sel, int w, int h, string msg)
        {
            var v = Views.Get(tab, s, sort);
            var lines = new List<string>();

            // Tab bar
            var bar = new StringBuilder(A.B + " PowerTOP-Win " + A.R);
            for (int i = 0; i < Views.TabNames.Length; i++)
                bar.Append(i == tab ? A.Rev + A.B + " " + Views.TabNames[i] + " " + A.R : " " + Views.TabNames[i] + " ").Append(" ");
            lines.Add(bar.ToString());
            lines.Add("");
            foreach (var l in v.Head) lines.Add(" " + l);

            int bodyRows = Math.Max(1, h - lines.Count - 1);
            int maxScroll = Math.Max(0, v.Body.Count - bodyRows);
            if (v.Selectable)
            {
                sel = Math.Max(0, Math.Min(sel, v.Body.Count - 1));
                if (sel < scroll[tab]) scroll[tab] = sel;
                if (sel >= scroll[tab] + bodyRows) scroll[tab] = sel - bodyRows + 1;
            }
            scroll[tab] = Math.Max(0, Math.Min(scroll[tab], maxScroll));
            for (int i = 0; i < bodyRows; i++)
            {
                int idx = scroll[tab] + i;
                if (idx >= v.Body.Count) { lines.Add(""); continue; }
                string l = " " + v.Body[idx];
                if (v.Selectable && idx == sel) l = A.Rev + U.Pad(U.Strip(l), w) + A.R;
                lines.Add(l);
            }

            string foot = " <Esc>/q Exit | <Tab>/<Shift+Tab> Switch tab | <Up>/<Down> " + (tab == 4 ? "Select | <Enter> Toggle tunable" : "Scroll")
                        + (tab == 0 ? " | s Sort (" + Views.SortNames[sort] + ")" : "") + (tab == 3 ? " | r Reset" : "")
                        + U.F(" | {0:0.#} s refresh", interval);
            if (v.Body.Count > bodyRows) foot += U.F(" | {0}-{1} of {2}", scroll[tab] + 1, Math.Min(v.Body.Count, scroll[tab] + bodyRows), v.Body.Count);
            if (msg != null) foot = " " + msg;

            var sb = new StringBuilder("\x1b[H");
            for (int i = 0; i < lines.Count && i < h - 1; i++)
                sb.Append(U.Fit(lines[i], w)).Append("\x1b[K\r\n");
            sb.Append(A.Rev).Append(U.Pad(foot, w - 1)).Append(A.R).Append("\x1b[K\x1b[J");
            Out.Write(sb.ToString());
            Out.Flush();
        }
    }
}
