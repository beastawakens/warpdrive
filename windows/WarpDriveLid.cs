using System;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

// The Windows side of warpdrive in WSL: hears the lid, runs "warpdrive lid" there, then does what the lid was set to.
// See DESIGN.md, "Windows lid helper". C# 5 only: helper.ps1 builds it with the compiler that ships with Windows.

static class Files
{
    static readonly string dir = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "warpdrive");
    public static readonly string Target = Path.Combine(dir, "target.txt");     // distro, user and lid.sh, a line each
    public static readonly string Saved = Path.Combine(dir, "lid-action.txt");  // the user's lid setting while held
    public static readonly string Closed = Path.Combine(dir, "lid-closed");     // there from a lid close until it opens
    static readonly string LogFile = Path.Combine(dir, "lid.log");
    static readonly object gate = new object();

    public static void Log(string s)
    {
        lock (gate)
        {
            try
            {
                if (File.Exists(LogFile) && new FileInfo(LogFile).Length > 1000000)
                {
                    File.Delete(LogFile + ".1");
                    File.Move(LogFile, LogFile + ".1");
                }
                File.AppendAllText(LogFile, DateTime.Now.ToString("s") + " " + s + Environment.NewLine);
            }
            catch (IOException) { }                  // a full disk must not stop the lid
            catch (UnauthorizedAccessException) { }
        }
    }

    /// <summary>Written through to the disk: it must survive the power going right after.</summary>
    public static void WriteSafe(string path, string text)
    {
        string tmp = path + ".tmp";
        using (var f = new FileStream(tmp, FileMode.Create))
        {
            byte[] b = Encoding.ASCII.GetBytes(text);
            f.Write(b, 0, b.Length);
            f.Flush(true);
        }
        if (File.Exists(path)) File.Replace(tmp, path, null); else File.Move(tmp, path);
    }
}

/// <summary>The "when I close the lid" setting of the power plan in use. While we hold it, it is "do nothing" and Saved
/// has the user's own values. 0 do nothing, 1 sleep, 2 hibernate, 3 shut down.</summary>
public static class LidAction
{
    static Guid buttons = new Guid("4f971e89-eebd-4455-a8de-9e59040e7347");
    static Guid lid = new Guid("5ca83367-6e45-459f-a27b-476b1d01c936");

    [DllImport("powrprof.dll")] static extern uint PowerGetActiveScheme(IntPtr root, out IntPtr scheme);
    [DllImport("powrprof.dll")] static extern uint PowerSetActiveScheme(IntPtr root, ref Guid scheme);
    [DllImport("powrprof.dll")]
    static extern uint PowerReadACValueIndex(IntPtr root, ref Guid plan, ref Guid sub, ref Guid name, out uint value);
    [DllImport("powrprof.dll")]
    static extern uint PowerReadDCValueIndex(IntPtr root, ref Guid plan, ref Guid sub, ref Guid name, out uint value);
    [DllImport("powrprof.dll")]
    static extern uint PowerWriteACValueIndex(IntPtr root, ref Guid plan, ref Guid sub, ref Guid name, uint value);
    [DllImport("powrprof.dll")]
    static extern uint PowerWriteDCValueIndex(IntPtr root, ref Guid plan, ref Guid sub, ref Guid name, uint value);
    [DllImport("powrprof.dll")] static extern uint PowerSettingAccessCheck(int access, ref Guid setting);
    [DllImport("kernel32.dll")] static extern IntPtr LocalFree(IntPtr p);

    static void Check(uint error, string what)
    {
        if (error != 0) throw new InvalidOperationException(what + " failed with error " + error);
    }

    static Guid Active()
    {
        IntPtr p;
        Check(PowerGetActiveScheme(IntPtr.Zero, out p), "reading the power plan");
        try { return (Guid)Marshal.PtrToStructure(p, typeof(Guid)); }
        finally { LocalFree(p); }
    }

    static void Read(Guid plan, out uint ac, out uint dc)
    {
        Check(PowerReadACValueIndex(IntPtr.Zero, ref plan, ref buttons, ref lid, out ac), "reading the lid setting");
        Check(PowerReadDCValueIndex(IntPtr.Zero, ref plan, ref buttons, ref lid, out dc), "reading the lid setting");
    }

    static void Write(Guid plan, uint ac, uint dc)
    {
        Check(PowerWriteACValueIndex(IntPtr.Zero, ref plan, ref buttons, ref lid, ac), "changing the lid setting");
        Check(PowerWriteDCValueIndex(IntPtr.Zero, ref plan, ref buttons, ref lid, dc), "changing the lid setting");
        Guid active = Active();  // a change to the plan in use counts only once the plan is set again
        Check(PowerSetActiveScheme(IntPtr.Zero, ref active), "applying the lid setting");
    }

    /// <summary>What Saved holds, or false. A file that cannot be read counts as sleep, the safe choice.</summary>
    static bool Load(out Guid plan, out uint ac, out uint dc)
    {
        plan = Guid.Empty; ac = dc = 1;
        if (!File.Exists(Files.Saved)) return false;
        string[] w = File.ReadAllText(Files.Saved).Split(' ');
        if (w.Length != 3 || !Guid.TryParse(w[0], out plan) || !uint.TryParse(w[1], out ac)
            || !uint.TryParse(w[2], out dc))
        {
            Files.Log("cannot read " + Files.Saved + ": taking the lid setting to be sleep");
            plan = Active(); ac = dc = 1;
        }
        return true;
    }

    static void Save(Guid plan, uint ac, uint dc) { Files.WriteSafe(Files.Saved, plan + " " + ac + " " + dc); }

    public static bool LockedByPolicy()
    {
        return PowerSettingAccessCheck(0, ref lid) != 0 || PowerSettingAccessCheck(1, ref lid) != 0;
    }

    /// <summary>Sets the lid to do nothing and keeps the user's choice. Call it often: it follows a switch to another
    /// power plan, and takes over a new choice the user makes in Windows.</summary>
    public static void Hold()
    {
        Guid plan = Active(), was;
        uint ac, dc, oldAc, oldDc;
        bool held = Load(out was, out oldAc, out oldDc);
        if (held && was != plan) { Restore(); held = false; }
        Read(plan, out ac, out dc);
        if (held && ac == 0 && dc == 0) return;
        Save(plan, held && ac == 0 ? oldAc : ac, held && dc == 0 ? oldDc : dc);  // first, so a crash never loses it
        if (ac == 0 && dc == 0) return;
        Write(plan, 0, 0);
        Files.Log("lid setting was " + ac + " plugged in and " + dc + " on battery; now 0, do nothing");
    }

    /// <summary>Puts the user's choice back, unless they have picked something else since.</summary>
    public static void Restore()
    {
        Guid plan;
        uint ac, dc, nowAc, nowDc;
        if (!Load(out plan, out ac, out dc)) return;
        bool there = true;
        try { Read(plan, out nowAc, out nowDc); }
        catch (InvalidOperationException) { there = false; nowAc = nowDc = 0; }  // a plan deleted since
        if (there)
        {
            Write(plan, nowAc == 0 ? ac : nowAc, nowDc == 0 ? dc : nowDc);
            Files.Log("lid setting back to " + ac + " plugged in and " + dc + " on battery");
        }
        File.Delete(Files.Saved);
    }

    /// <summary>True when Windows will do nothing about the lid, so it is ours to handle.</summary>
    public static bool Held()
    {
        uint ac, dc;
        if (!File.Exists(Files.Saved)) return false;
        Read(Active(), out ac, out dc);
        return (OnBattery() ? dc : ac) == 0;
    }

    /// <summary>What the user wants the lid to do on the power source in use now.</summary>
    public static uint Wanted()
    {
        Guid plan;
        uint ac, dc;
        Load(out plan, out ac, out dc);
        return OnBattery() ? dc : ac;
    }

    public static bool OnBattery() { return SystemInformation.PowerStatus.PowerLineStatus != PowerLineStatus.Online; }
}

public static class Machine
{
    [StructLayout(LayoutKind.Sequential, Pack = 4)]
    struct TokenPrivileges { public int Count; public long Luid; public int Attributes; }

    [DllImport("powrprof.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.U1)]
    static extern bool SetSuspendState([MarshalAs(UnmanagedType.U1)] bool hibernate,
        [MarshalAs(UnmanagedType.U1)] bool force, [MarshalAs(UnmanagedType.U1)] bool noWake);
    [DllImport("advapi32.dll", SetLastError = true)]
    static extern bool OpenProcessToken(IntPtr process, int access, out IntPtr token);
    [DllImport("advapi32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern bool LookupPrivilegeValue(string system, string name, out long luid);
    [DllImport("advapi32.dll", SetLastError = true)]
    static extern bool AdjustTokenPrivileges(IntPtr token, bool disableAll, ref TokenPrivileges state, int length,
        IntPtr old, IntPtr oldLength);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr h);
    [DllImport("user32.dll")] static extern int GetDisplayConfigBufferSizes(uint flags, out int paths, out int modes);
    [DllImport("user32.dll")]
    static extern int QueryDisplayConfig(uint flags, ref int paths, byte[] path, ref int modes, byte[] mode,
        IntPtr topology);

    /// <summary>SetSuspendState needs this privilege, which a user has but which is off until asked for.</summary>
    public static bool AllowSuspend()
    {
        IntPtr token;
        var p = new TokenPrivileges { Count = 1, Attributes = 2 };
        if (!OpenProcessToken(Process.GetCurrentProcess().Handle, 0x28, out token)) return false;
        try
        {
            return LookupPrivilegeValue(null, "SeShutdownPrivilege", out p.Luid)
                && AdjustTokenPrivileges(token, false, ref p, 0, IntPtr.Zero, IntPtr.Zero)
                && Marshal.GetLastWin32Error() == 0;  // it returns true even when it grants nothing
        }
        finally { CloseHandle(token); }
    }

    /// <summary>0, or the Windows error. On S3 machines it returns after the wake.</summary>
    public static int Suspend(bool hibernate)
    {
        if (SetSuspendState(hibernate, false, false)) return 0;
        return Math.Max(1, Marshal.GetLastWin32Error());
    }

    /// <summary>Any active display that is not built in. An error counts as none.</summary>
    public static bool ExternalDisplay()
    {
        const uint activeOnly = 2;
        int paths, modes;
        if (GetDisplayConfigBufferSizes(activeOnly, out paths, out modes) != 0) return false;
        var path = new byte[paths * 72];  // DISPLAYCONFIG_PATH_INFO; outputTechnology is at byte 36
        var mode = new byte[modes * 64];
        if (QueryDisplayConfig(activeOnly, ref paths, path, ref modes, mode, IntPtr.Zero) != 0) return false;
        for (int i = 0; i < paths; i++)
        {
            uint kind = BitConverter.ToUInt32(path, i * 72 + 36);
            // LVDS, embedded DisplayPort, embedded UDI, a virtual display, internal
            if (kind != 6 && kind != 11 && kind != 13 && kind != 17 && kind != 0x80000000) return true;
        }
        return false;
    }
}

sealed class Helper : Form
{
    [DllImport("user32.dll", SetLastError = true)]
    static extern IntPtr RegisterPowerSettingNotification(IntPtr window, ref Guid setting, int flags);
    [DllImport("user32.dll")] static extern IntPtr SendMessage(IntPtr window, int message, IntPtr w, IntPtr l);
    [DllImport("kernel32.dll")] static extern uint SetThreadExecutionState(uint flags);

    static Guid lidSwitch = new Guid("BA3E0F4D-B817-4094-A2D1-D56379E6A0F3");      // GUID_LIDSWITCH_STATE_CHANGE
    static Guid displayState = new Guid("6FE69556-704A-47A0-8F24-C28D936FDA47");   // GUID_CONSOLE_DISPLAY_STATE

    readonly LidMachine machine;
    readonly System.Windows.Forms.Timer timer = new System.Windows.Forms.Timer();
    readonly EventWaitHandle stop;
    readonly string[] target;
    readonly bool leftHeld, leftClosed;
    bool lidSeen, displayOff, modernStandby, battery;
    Process child;
    int ticks;

    static double Now() { return (double)Stopwatch.GetTimestamp() / Stopwatch.Frequency; }

    public Helper(EventWaitHandle stop)
    {
        this.stop = stop;
        target = File.ReadAllLines(Files.Target);
        // Before it touches the lid setting: a helper that cannot sleep the machine must leave the lid to Windows.
        if (!Machine.AllowSuspend()) throw new InvalidOperationException("this user may not put the computer to sleep");
        leftHeld = File.Exists(Files.Saved);     // an earlier helper died: the lid did nothing until now
        leftClosed = File.Exists(Files.Closed);
        battery = LidAction.OnBattery();
        // On battery a dark display proves nothing: shutting the lid may have darkened it, and in real standby Windows
        // soon freezes this program, which the machine sees as a gap. Mains can keep both running for longer.
        machine = new LidMachine(Run, n => Sleep(n, LidAction.Wanted()),
            () => modernStandby && displayOff && !LidAction.OnBattery(), Files.Log);
        // Windows sends the current state of each at once, and nothing about the lid on a machine without one.
        if (RegisterPowerSettingNotification(Handle, ref lidSwitch, 0) == IntPtr.Zero)
            throw new InvalidOperationException("cannot watch the lid: error " + Marshal.GetLastWin32Error());
        RegisterPowerSettingNotification(Handle, ref displayState, 0);
        timer.Interval = 500;
        timer.Tick += delegate { Guard(Tick); };
        timer.Start();
    }

    void Tick()
    {
        if (stop.WaitOne(0)) { Quit(); return; }
        if (child != null && child.HasExited)
        {
            int code = child.ExitCode;
            child = null;
            Files.Log("warpdrive lid ended with exit code " + code);
            machine.Exited(code, Now());
        }
        machine.Tick(Now());
        if (machine.Waiting) SetThreadExecutionState(1);  // ES_SYSTEM_REQUIRED: restarts the idle timer, then lapses
        if (!lidSeen || ++ticks % 20 != 0) return;
        LidAction.Hold();
        bool was = battery;
        battery = LidAction.OnBattery();
        if (battery && !was && LidAction.Wanted() != 0) machine.Unplugged(Now());
    }

    /// <summary>An error ends the helper, and the task starts it again.</summary>
    void Guard(Action act)
    {
        try { act(); }
        catch (Exception e)
        {
            Files.Log("stopped: " + e);
            Quit();
        }
    }

    /// <summary>The lid setting this puts back does nothing for a lid that is already shut, so finish a close
    /// here.</summary>
    void Quit()
    {
        timer.Stop();
        uint wanted = 1;
        try { wanted = LidAction.Wanted(); LidAction.Restore(); }
        catch (Exception e) { Files.Log("cannot put the lid setting back: " + e.Message); }  // Watch tries again
        try { if (machine.Unfinished) Sleep(3, wanted); }  // 3: nobody is left to try again, so the surest way
        finally { Application.ExitThread(); }
    }

    void OnLid(bool closed)
    {
        // Only now: a machine without a lid never gets here, so its settings stay as they are.
        if (!lidSeen) LidAction.Hold();
        lidSeen = true;
        bool resume = closed ? (leftHeld || leftClosed) && !Machine.ExternalDisplay() : leftClosed;
        machine.Lid(closed, LidAction.Held(), resume, Now());
        if (!closed) File.Delete(Files.Closed);
    }

    bool Run(string action)
    {
        try { if (action == "closed") File.WriteAllText(Files.Closed, ""); }
        catch (IOException) { }  // a full disk: only a crash before the sleep would need the file
        // An external display matters only when the machine is to stay awake: with any other lid setting it sleeps.
        if (action == "closed" && LidAction.Wanted() == 0 && Machine.ExternalDisplay()) action += " --external-display";
        var i = new ProcessStartInfo(Path.Combine(Environment.SystemDirectory, "wsl.exe"),
            string.Format("-d \"{0}\" -u \"{1}\" --exec /bin/sh \"{2}\" lid {3}",
                target[0], target[1], target[2], action));
        i.UseShellExecute = false;
        i.CreateNoWindow = true;
        i.RedirectStandardInput = i.RedirectStandardOutput = i.RedirectStandardError = true;
        i.StandardOutputEncoding = i.StandardErrorEncoding = Encoding.UTF8;
        i.EnvironmentVariables["WSL_UTF8"] = "1";  // or wsl.exe writes its own errors in UTF-16
        Files.Log("run: warpdrive lid " + action);
        try
        {
            child = Process.Start(i);
            child.StandardInput.Close();
            child.OutputDataReceived += Output;
            child.ErrorDataReceived += Output;
            child.BeginOutputReadLine();
            child.BeginErrorReadLine();
            return true;
        }
        catch (Exception e)
        {
            Files.Log("cannot run wsl.exe: " + e.Message);
            child = null;
            return false;
        }
    }

    static void Output(object sender, DataReceivedEventArgs e)
    {
        if (!string.IsNullOrEmpty(e.Data)) Files.Log("  " + e.Data);
    }

    bool Sleep(int attempt, uint action)
    {
        if (action == 0) { Files.Log("the lid is set to do nothing: staying awake"); return false; }
        if (attempt >= 3) action = 2;
        Files.Log(action == 3 ? "shutting down" : action == 2 ? "hibernating" : "sleeping");
        if (action == 3)
        {
            Process.Start(new ProcessStartInfo(Path.Combine(Environment.SystemDirectory, "shutdown.exe"), "/s /t 0")
                { UseShellExecute = false, CreateNoWindow = true });
            return true;
        }
        if (action == 2)
        {
            int e = Machine.Suspend(true);
            if (e == 0) return true;
            machine.StillAwake(Now());
            Files.Log("cannot hibernate (error " + e + "): sleeping instead");
        }
        int error = Machine.Suspend(false);
        if (error == 0) return true;
        machine.StillAwake(Now());
        // Modern Standby machines refuse SetSuspendState (50, not supported); they go to standby with the display off.
        modernStandby = error == 50;
        Files.Log("no classic sleep here (error " + error + "): turning the display off");
        SendMessage(Handle, 0x112, new IntPtr(0xF170), new IntPtr(2));  // WM_SYSCOMMAND, SC_MONITORPOWER, off
        return true;
    }

    protected override void WndProc(ref Message m)
    {
        if (m.Msg == 0x218)  // WM_POWERBROADCAST
        {
            int what = m.WParam.ToInt32();
            if (what == 0x8013)  // PBT_POWERSETTINGCHANGE: a GUID, the data's length, the data
            {
                var setting = (Guid)Marshal.PtrToStructure(m.LParam, typeof(Guid));
                int value = Marshal.ReadInt32(m.LParam, 20);
                if (setting == lidSwitch) Guard(() => OnLid(value == 0));
                else if (setting == displayState) displayOff = value == 0;
            }
            else if (what == 4) { Files.Log("Windows is going to sleep"); machine.Suspending(Now()); }
            else if (what == 0x12) { Files.Log("Windows woke"); machine.Resumed(Now()); }
        }
        else if (m.Msg == 0x16 && m.WParam != IntPtr.Zero)  // WM_ENDSESSION: Windows ends us next
        {
            timer.Stop();
            LidAction.Restore();
        }
        else if (m.Msg == 0x10) { Quit(); return; }  // WM_CLOSE
        base.WndProc(ref m);
    }
}

static class Program
{
    [STAThread]
    static int Main(string[] args)
    {
        try
        {
            if (args.Length > 0 && args[0] == "--restore") { LidAction.Restore(); return 0; }
            // One helper for the whole machine: a second would take the first one's "do nothing" for the user's choice.
            Mutex one;
            try { one = new Mutex(false, "Global\\WarpDriveLid"); }
            catch (UnauthorizedAccessException) { return 0; }  // another Windows user's helper has it
            using (one)
            {
                try { if (!one.WaitOne(0)) return 0; }
                catch (AbandonedMutexException) { }  // the last one died: it is ours now
                using (var stop = new EventWaitHandle(false, EventResetMode.AutoReset, "Global\\WarpDriveLid.stop"))
                    return Watch(stop);
            }
        }
        catch (Exception e) { Files.Log("stopped: " + e); return 1; }
    }

    static int Watch(EventWaitHandle stop)
    {
        Files.Log("helper started");
        if (LidAction.LockedByPolicy())
        {
            LidAction.Restore();
            Files.Log("a group policy sets what the lid does, so the helper cannot run");
            return 0;
        }
        Application.SetUnhandledExceptionMode(UnhandledExceptionMode.ThrowException);  // not a dialog nobody sees
        try
        {
            using (new Helper(stop)) Application.Run();
        }
        finally { LidAction.Restore(); }
        Files.Log("helper stopped");
        return 0;
    }
}
