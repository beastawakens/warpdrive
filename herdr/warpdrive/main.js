// warpdrive's Herdr mod: move a space's or a tab's agents to a remote, or bring them back.
// Opened from the command palette, or as a popup with props {space, tab} (Herdr ids) by a right-click menu.
// warpdrive herdr-mod install copies it to ~/.config/herdr-app/mods/warpdrive/.
import { View, div } from "gpui-kit";
import { h_flex, v_flex } from "gpui-base";
import { checking, closeOverlay, exec, focused, home, panes, props, readTextFile, spaces, theme } from "herdr";

// The app's PATH may lack warpdrive, so look where its installs put it.
const RUN = `for w in "$HOME/.local/bin/warpdrive" /opt/homebrew/bin/warpdrive /usr/local/bin/warpdrive; do
  [ -x "$w" ] && exec "$w" "$@"
done
echo "warpdrive is not in ~/.local/bin, /opt/homebrew/bin or /usr/local/bin" >&2
exit 127`;

function warpdrive(args, timeout) {
  return exec("/bin/sh", ["-c", RUN, "warpdrive", ...args], { timeout });
}

// What a failed run said: warpdrive puts its reason on stderr, go and back their skips on stdout.
function failure(r) {
  return [r.stdout, r.stderr].map((s) => String(s || "").trim()).filter(Boolean).join("\n") || `exit ${r.code}`;
}

export default class WarpDrive extends View {
  init(_props, cx) {
    const p = props() ?? {};
    const f = focused();
    this.space = p.space ?? f?.space;
    this.tab = p.tab ?? (p.space ? null : f?.tab);
    this.list = null;
    this.busy = null;
    this.progress = [];
    this.error = null;
    this.done = null;
    if (checking()) return;
    this.load(cx);
  }

  load(cx) {
    cx.spawn(async (cx) => {
      try {
        const r = await warpdrive(["list", "--json"]);
        if (r.code !== 0) throw new Error(failure(r));
        this.list = JSON.parse(r.stdout);
      } catch (e) {
        this.list = this.list ?? { remotes: [], here: [], away: [] };
        this.error = String(e?.message ?? e);
      }
      cx.notify();
    });
  }

  run(label, args, cx) {
    if (this.busy) return;
    this.busy = label;
    this.progress = [];
    this.error = this.done = null;
    cx.notify();
    // progress.json exists only while go or back runs (the menu bar app reads it too).
    const path = `${home()}/.local/state/warpdrive/progress.json`;
    const poll = cx.timer.every(500, (cx) => cx.spawn(async (cx) => {
      try {
        const lines = JSON.parse((await readTextFile(path)) ?? "{}").lines ?? [];
        if (this.busy) { this.progress = lines; cx.notify(); }
      } catch { /* caught mid-rewrite: the next tick reads it whole */ }
    }));
    cx.spawn(async (cx) => {
      try {
        const r = await warpdrive(args, 600000);
        if (r.code === 0) this.done = `${label}: done`;
        else this.error = failure(r);
      } catch (e) {
        this.error = `${String(e?.message ?? e)}. A move may still be running: the WarpDrive menu shows it.`;
      }
      poll.cancel();
      this.busy = null;
      this.progress = [];
      this.load(cx);
    });
  }

  render(cx) {
    const t = theme();
    const space = spaces().find((s) => s.id === this.space);
    const tab = space?.tabs.find((c) => c.id === this.tab);
    const l = this.list;
    const box = v_flex().id("warpdrive").size_full().p(12).gap(6).bg(t.popover)
      .text_size(12.5).text_color(t.foreground).overflow_y_scrollbar();
    box.child(div().font_semibold().child("WarpDrive"));
    if (!space) return box.child(div().text_color(t.muted).child("No space to act on. Open this from a space."));
    box.child(div().text_size(11.5).text_color(t.muted)
      .child(`Space: ${space.name}${tab ? ` · Tab: ${tab.name}` : ""}${space.machine ? ` (on ${space.machine})` : ""}`));
    if (!l) return box.child(div().text_color(t.muted).child("Asking warpdrive…"));

    // Match by terminal, not by name: Herdr and hc name an unnamed tab differently.
    const ids = new Set(space.tabs.map((c) => c.id));
    const inSpace = new Set(panes().filter((p) => ids.has(p.tab) && p.terminal).map((p) => p.terminal));
    const inTab = new Set(panes().filter((p) => p.tab === this.tab && p.terminal).map((p) => p.terminal));
    const here = (set) => l.here.filter((h) => set.has(h.terminal));
    const away = (set) => l.away.filter((a) => set.has(a.local_terminal) || set.has(a.remote_terminal));
    const hereSpace = here(inSpace), hereTab = here(inTab), awaySpace = away(inSpace), awayTab = away(inTab);
    const n = (k, what) => `${k} ${what}${k === 1 ? "" : "s"}`;

    const actions = [];
    for (const r of l.remotes) {
      // Terminals, not --space: --space matches hc's space name, and two Herdr spaces can share one.
      if (hereSpace.length) actions.push([`Move whole space to ${r.name} (${n(hereSpace.length, "agent")})`,
        ["go", `--to=${r.name}`, ...hereSpace.map((h) => h.terminal)]]);
      if (hereTab.length && hereTab.length < hereSpace.length) actions.push([`Move this tab to ${r.name} (${n(hereTab.length, "agent")})`,
        ["go", `--to=${r.name}`, ...hereTab.map((h) => h.terminal)]]);
    }
    if (awayTab.length && awayTab.length < awaySpace.length) actions.push([`Bring back this tab (${n(awayTab.length, "session")})`,
      ["back", ...awayTab.map((a) => a.id)]]);
    if (awaySpace.length) actions.push([`Bring back whole space (${n(awaySpace.length, "session")})`,
      ["back", ...awaySpace.map((a) => a.id)]]);

    if (awaySpace.length) {
      box.child(div().pt(4).text_size(11).text_color(t.dim).child("Away"));
      for (const a of awaySpace) box.child(h_flex().gap(8).child(div().flex_1().min_w(0).truncate().child(a.tab || a.id.slice(0, 8)))
        .child(div().text_size(11).text_color(t.dim).child(`${a.remote} · ${a.remote_status ?? "not running"}`)));
    }
    if (!actions.length && !this.busy) box.child(div().text_color(t.muted)
      .child(l.hc_error ? `hc is not answering: ${l.hc_error}` : "No agents here for warpdrive to move, and none away."));
    actions.forEach(([label, args], i) => {
      const ready = !this.busy;
      box.child(div().id(`act-${i}`).px(10).py(5).rounded(6)
        .bg(ready ? t.surface : t.border).text_color(ready ? t.foreground : t.dim)
        .when(ready, (el) => el.hover((s) => s.bg(t.hover)))
        .on_click((_e, cx) => this.run(label, args, cx))
        .child(label));
    });
    if (this.busy) {
      box.child(h_flex().gap(6).pt(4).child(div().frames(["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"], 90)).child(this.busy));
      for (const line of this.progress) box.child(div().text_size(11.5).text_color(t.muted).truncate().child(line));
    }
    if (this.done) box.child(div().text_size(11.5).text_color(t.muted).child(this.done));
    if (this.error) {
      const err = div().id("error").text_size(11.5).text_color(t.blocked);
      for (const line of this.error.split("\n")) err.child(div().min_w(0).whitespace_normal().child(line || " "));
      box.child(err);
    }
    return box.child(h_flex().pt(4).child(div().flex_1())
      .child(div().id("close").text_color(t.muted).hover((s) => s.text_color(t.foreground))
        .on_click(() => closeOverlay(props().overlay)).child("Close")));
  }
}
