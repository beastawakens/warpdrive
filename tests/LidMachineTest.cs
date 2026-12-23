using System;
using System.Collections.Generic;

// Tests of windows/LidMachine.cs. Build the two files together as a console program and run it: exit 0 means they pass.
static class LidMachineTest
{
    static readonly List<string> did = new List<string>();
    static LidMachine m;
    static double now;
    static bool awakeWanted, inStandby, slowFail;
    static int failed;

    static void Start()
    {
        did.Clear(); now = 100; awakeWanted = inStandby = slowFail = false;
        m = new LidMachine(a => { did.Add(a); return true; }, n =>
            {
                did.Add("sleep" + n);
                if (slowFail) { now += 12; m.StillAwake(now); }
                return !awakeWanted;
            },
                           () => inStandby, s => { });
    }
    static void StartOpen() { Start(); m.Lid(false, true, false, now); }
    static void Lid(bool closed) { m.Lid(closed, true, false, now); }
    static void Pass(double seconds) { for (double end = now + seconds; now < end;) { now += 0.5; m.Tick(now); } }
    static void Exit(int code) { m.Exited(code, now); }
    static void Want(string name, string want)
    {
        string got = string.Join(" ", did.ToArray());
        if (got == want) { Console.WriteLine("ok    " + name); return; }
        failed++;
        Console.WriteLine("FAIL  " + name + ": wanted [" + want + "], got [" + got + "]");
    }

    static int Main()
    {
        StartOpen(); Pass(5); Want("an open lid at start does nothing", "");
        Start(); Lid(true); Pass(200); Want("a closed lid at start does nothing (docked)", "");
        Start(); m.Lid(true, true, true, now); Exit(0); Pass(1);
        Want("a closed lid a dead helper left is finished", "closed sleep1");
        Start(); m.Lid(false, true, true, now); Want("an open lid after a shut-down brings sessions back", "open");

        StartOpen(); Lid(true); Pass(5); Want("no sleep during the move", "closed");
        Exit(1); Pass(1); Want("sleep once the move ends, even a failed one", "closed sleep1");
        did.Clear(); did.Add(m.Unfinished.ToString()); m.Resumed(now); did.Add(m.Unfinished.ToString());
        Want("unfinished until it is known to have slept", "True False");
        StartOpen(); Lid(true); Pass(27); Want("held for up to 28 s", "closed");
        Pass(2); Want("sleep after 28 s whatever the move does", "closed sleep1");

        StartOpen(); Lid(true); Pass(3); Lid(false); Pass(40); Want("an opened lid calls off the sleep", "closed");
        Exit(0); Pass(1); Want("open runs after closed ends", "closed open");
        StartOpen(); Lid(true); Lid(false); Lid(true); Exit(0); Pass(1);
        Want("the newest request replaces a waiting one", "closed closed");
        Exit(0); Pass(1); Want("then it sleeps", "closed closed sleep1");
        StartOpen(); Lid(true); Exit(0); Lid(false); Lid(true); Pass(29);
        Want("a close still waiting at the deadline is dropped", "closed open sleep1");
        Exit(0); Pass(10); Want("and does not start as the machine goes to sleep", "closed open sleep1");

        StartOpen(); awakeWanted = true; Lid(true); Exit(0); Pass(300);
        Want("lid action do nothing: stays awake", "closed sleep1");
        Lid(false); Want("and opening works at once", "closed sleep1 open");

        StartOpen(); awakeWanted = true; Lid(true); Exit(0); Pass(300); awakeWanted = false; m.Unplugged(now);
        Pass(5); Want("unplugged with the lid shut: moves sessions first", "closed sleep1 closed");
        Exit(0); Pass(1); Want("then sleeps", "closed sleep1 closed sleep1");
        m.Unplugged(now); Pass(5); Want("unplugged on the way to sleep: no second close", "closed sleep1 closed sleep1");
        StartOpen(); m.Unplugged(now); Pass(100); Want("unplugged with the lid open does nothing", "");

        StartOpen(); Lid(true); Exit(0); Pass(300);
        Want("still awake: tries every minute while the lid is shut", "closed sleep1 sleep2 sleep3 sleep4 sleep5");
        Lid(false); Pass(300); Want("and stops once it opens", "closed sleep1 sleep2 sleep3 sleep4 sleep5 open");
        StartOpen(); slowFail = true; Lid(true); Exit(0); Pass(150);
        Want("a sleep that takes 12 s to fail is not a sleep: tries again", "closed sleep1 sleep2 sleep3");
        StartOpen(); inStandby = true; Lid(true); Exit(0); Pass(300);
        Want("in standby: no second try", "closed sleep1");
        StartOpen(); Lid(true); Exit(0); Pass(1); now += 3600; Pass(300);
        Want("slept and woke: no second try", "closed sleep1");
        StartOpen(); Lid(true); Exit(0); Pass(1); m.Resumed(now); Pass(300);
        Want("a resume counts as slept", "closed sleep1");

        StartOpen(); Lid(true); Pass(2); now += 3600; m.Tick(now);
        Want("woken mid-move: not straight back to sleep", "closed");
        Lid(false); Pass(20); Want("an opened lid then stops it", "closed");
        StartOpen(); Lid(true); Pass(2); now += 3600; Pass(6);
        Want("woken mid-move, still shut: sleeps", "closed sleep1");

        StartOpen(); Lid(true); Exit(0); Pass(1); Lid(false); Want("open at once after a sleep", "closed sleep1 open");
        did.Clear(); Exit(3); Pass(59); Want("no early retry", "");
        Pass(2); Want("exit 3 tries again after 60 s", "open");
        for (int i = 1; did.Count == i; i++) { Exit(3); Pass(61); }  // until no new one starts
        Want("15 retries at most", "open" + new string('x', 14).Replace("x", " open"));
        StartOpen(); Lid(true); Exit(0); Pass(1); Lid(false); Exit(3); Lid(true);
        did.Clear(); Exit(0); Pass(1); now += 100; Pass(100);
        Want("a closed lid stops the retries", "sleep1");
        StartOpen(); Lid(true); Exit(0); Pass(1); Lid(false); Exit(3);
        did.Clear(); Pass(58); m.Suspending(now); Pass(5);
        Want("no retry as the machine goes to sleep", "");
        m.Resumed(now); Pass(1); Want("the retry runs after the wake", "open");

        StartOpen(); m.Lid(true, false, false, now); Pass(100); Want("Windows owns the lid: hands off", "");

        Console.WriteLine(failed == 0 ? "all passed" : failed + " failed");
        return failed == 0 ? 0 : 1;
    }
}
