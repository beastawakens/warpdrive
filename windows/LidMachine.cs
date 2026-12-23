using System;

// What to do when the lid moves: plain logic with no Windows calls, so tests/LidMachineTest.cs can run it anywhere.
// Times are seconds from any steady clock that keeps counting while the machine sleeps.
// See DESIGN.md, "Windows lid helper".
public sealed class LidMachine
{
    public const double Hold = 28;  // LID_HOLD in warpdrive must match
    const double Gap = 10;          // no tick for this long means the machine slept

    readonly Func<string, bool> run;    // starts "warpdrive lid closed|open"; false: it did not start
    readonly Func<int, bool> sleep;     // sleeps, given the try number, 1 up; false: the user wants it left awake
    readonly Func<bool> asleep;         // true when the machine counts as in standby although we still run
    readonly Action<string> log;
    bool known, closed, running;
    string pending;             // never two lid commands at once; a newer one replaces a waiting one
    string current;
    double sleepAt = -1;        // sleep by then, whatever the move is doing
    double checkAt = -1;        // still awake then: sleep again
    double quietUntil = -1;     // going to sleep: a lid command started now would hang until the next wake
    double retryAt = -1;
    double last = -1;
    int tries, openRetries;

    public LidMachine(Func<string, bool> run, Func<int, bool> sleep, Func<bool> asleep, Action<string> log)
    {
        this.run = run; this.sleep = sleep; this.asleep = asleep; this.log = log;
    }

    /// <summary>True while a closed lid waits for its move, so the host keeps the idle timer from ending it.</summary>
    public bool Waiting { get { return sleepAt >= 0; } }

    /// <summary>True from a lid close until the machine is known to have slept.</summary>
    public bool Unfinished { get { return sleepAt >= 0 || checkAt >= 0; } }

    /// <summary>The first report is the state at start. It counts as a change only when resume says an earlier helper
    /// left this lid event unfinished. ours: Windows leaves the lid to us; if not, it is acting on it now.</summary>
    public void Lid(bool nowClosed, bool ours, bool resume, double now)
    {
        if (known && nowClosed == closed) return;
        bool first = !known;
        known = true;
        closed = nowClosed;
        log("lid " + (closed ? "closed" : "open") + (first ? " at start" : ""));
        if (first && !resume) return;
        checkAt = retryAt = -1;
        if (closed)
        {
            if (!ours) { log("Windows handles this lid close itself, so nothing moves"); return; }
            Close(now);
            return;
        }
        sleepAt = quietUntil = -1;
        openRetries = 0;
        pending = "open";
        Pump(now);
    }

    /// <summary>The power cable went, and on battery the user wants a shut lid to do something. A lid shut on mains may
    /// have left the machine awake, so handle it as if it had shut now.</summary>
    public void Unplugged(double now)
    {
        if (!closed || Unfinished) return;
        log("on battery now, with the lid shut");
        Close(now);
    }

    void Close(double now)
    {
        pending = "closed";
        sleepAt = now + Hold;
        tries = 0;
        Pump(now);
    }

    public void Suspending(double now) { quietUntil = now + 30; }  // a sleep that is called off sends no resume

    public void Resumed(double now)
    {
        quietUntil = checkAt = -1;
        // Woken mid-move: let the report of an opened lid arrive before sleeping again.
        if (sleepAt >= 0) sleepAt = Math.Max(sleepAt, now + 5);
    }

    /// <summary>A call to sleep the machine failed. Such a call can take longer than Gap, which must not read as sleep.</summary>
    public void StillAwake(double now) { last = now; }

    /// <summary>The lid command ended.</summary>
    public void Exited(int code, double now)
    {
        running = false;
        if (current != "open") return;
        // Exit 3: the remote cannot be reached yet (Wi-Fi or a VPN still coming up).
        if (code != 3 || openRetries >= 15) { openRetries = 0; return; }
        openRetries++;
        retryAt = now + 60;
        log("remote not reachable: trying lid open again in 60 s (" + openRetries + " of 15)");
    }

    public void Tick(double now)
    {
        if (last >= 0 && now - last > Gap) Resumed(now);
        last = now;
        if (retryAt >= 0 && now >= retryAt)
        {
            retryAt = -1;
            if (!closed && pending == null) pending = "open";
        }
        Pump(now);
        if (sleepAt >= 0 && (now >= sleepAt || (!running && pending == null)))
        {
            if (running) log("the move is not done after " + Hold + " s: sleeping anyway");
            sleepAt = -1;
            GoToSleep(now);
        }
        else if (checkAt >= 0 && now >= checkAt)
        {
            checkAt = -1;
            if (asleep()) { log("the display is off and the power is plugged in: taken as standby"); return; }
            log("still awake a minute after going to sleep");
            GoToSleep(now);  // for as long as the lid stays shut
        }
    }

    void GoToSleep(double now)
    {
        // Before sleep(), which returns only after the wake on some machines.
        quietUntil = now + 30;
        checkAt = now + 60;
        if (sleep(++tries)) pending = null;
        else quietUntil = checkAt = -1;
    }

    void Pump(double now)
    {
        if (running || pending == null || now < quietUntil) return;
        current = pending;
        pending = null;
        running = run(current);
    }
}
