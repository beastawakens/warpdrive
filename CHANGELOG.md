# Changelog

All notable changes to warpdrive are in this file. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the version numbers follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.21.0] - 2026-12-23

### Added

- The laptop can run Linux or Windows, as a preview: nobody has tried either on a real laptop yet. `install.sh` adds a lid watcher that hands sessions over when the lid closes and brings them back when it opens. `warpdrive doctor`, `warpdrive update` and notifications work there too. There is no menu. See "Linux and Windows laptops" in the README for what does not work.
  - On Linux it is a systemd user service. It holds off sleep for 28 seconds at most, then leaves the lid to your systemd settings.
  - On Windows it moves agents that run inside WSL. Its helper sets the Windows lid action to "Do nothing" while it runs, and does what you had chosen itself once the sessions have moved. It asks first, and puts your own setting back when it stops.

### Changed

- Messages say "this computer", "this machine" or "here" where they said "the Mac", and name the `warpdrive back` command instead of the menu, so they fit every laptop.

## [0.20.1] - 2026-12-23

### Fixed

- Checkpoints no longer go to public GitHub repos, where anyone could fetch unfinished work. The remote asks GitHub for the repo without logging in before each push, and skips it if GitHub shows it or cannot be reached. Set `checkpoint_public_repos` to `true` to checkpoint public repos as before. Checkpoints already on GitHub stay there: to delete one, run `git push origin :refs/warpdrive/checkpoints/<id>` in the repo.

### Changed

- The website is new. Scrolling shuts a 3D MacBook, sends the session to a DGX Spark and brings it home again. New sections cover `warpdrive move` between Herdr, cmux and Rex, choosing between machines, what happens when a move goes wrong, and the menu bar app. The Light, Dark and System switch is gone, because the page itself goes from day to night. Without WebGL or JavaScript, on a short window or with reduced motion, it is a plain page.

## [0.20.0] - 2026-12-22

### Added

- `warpdrive move --to herdr|cmux|rex` moves agent sessions from one terminal app to another on the same Mac: the terminals you name, or every agent in a space with `--space`. `--from` names the app they are in, when it is not the `harness` in your config. warpdrive opens the new terminal first, so the old agent stops only once the new one is ready to take over. See "Move sessions between Herdr, cmux and Rex" in the README for what moves and what does not.

### Fixed

- warpdrive finds a Codex session when `codex exec`, a subagent or Codex's own approval reviewer also wrote a session in the same folder. Before, it could not tell which session the terminal used, or took the wrong one.
- A session of the default Claude account no longer resumes under another account when the terminal app was started from that account's shell.

### Changed

- When `back` opens a new terminal in Herdr, a shell stays in it after the agent exits, as in cmux and Rex.

## [0.19.0] - 2026-12-22

### Added

- cmux can stand in for Herdr. Set `"harness": "cmux"` in the config: warpdrive then finds agents in cmux terminals on the Mac and runs moved sessions in tmux on the remote, which `hold` attaches to over ssh. Remotes need tmux, and cmux needs its socket set to password mode. Without the cmux agent hooks every agent reads as idle, so closing the lid moves nothing. See "Use cmux instead of Herdr" in the README for what does not work yet. Herdr stays the default. You can change `harness` while sessions are away: each comes back through the one it went with.
- Rex can stand in for Herdr too. Set `"harness": "rex"` in the config. It works as cmux does, with tmux on the remote, but needs no agent hooks, because Rex reads the state Claude Code and Codex report. It needs the `rex` command on your PATH. See "Use Rex instead of Herdr" in the README.
- The menu bar app works with cmux and Rex. It names the app you use, and "Show in Rex" or "Show in cmux" brings that app to the front with the session's pane in it. The new `warpdrive show ID` does the same from the command line, and `warpdrive list --json` has a `harness` field, for the config and for each session away.

### Fixed

- "Run doctor" in the menu shows doctor's output again. Since 0.18.0 it showed nothing when every check passed, and only the last 8 lines when one failed.
- "Show in Herdr" says why when Herdr cannot show the session.
- `back` no longer stops part way when it cannot open a terminal for a session. It brings the rest home, says which session has no terminal and how to open one, and exits 1.

### Changed

- All Herdr calls now go through one `HerdrHarness` class behind a small `Harness` interface, so another terminal harness can be added as one more class. With Herdr, moves work as before, and your config needs no change.

## [0.18.0] - 2026-12-17

### Added

- `space_limits` in the config sets `max_plain_dir_mb` and `max_ignored_file_mb` for one Herdr space, for example `"space_limits": {"data": {"max_plain_dir_mb": 2000, "max_ignored_file_mb": 50}}`. A large project no longer forces bigger limits on everything else. Either key may be given alone; anything not set, and sessions with no space, use the global values. A repo shared by sessions from several spaces in one move takes the largest limit among them.

### Changed

- The lid-close gate plans with the slowest of the last three measured transfer rates, not the latest. The same remote can be reached directly one day and over a slow relay the next, and a lid close on the slow path used to pass on the fast move's rate, which would start a copy that could not finish before sleep. After a slow move, a large lid move over a fast link is refused until three faster moves have replaced it; move it by hand in the meantime.
- When a move leaves a folder or file behind for its size, the message now names the setting that would let it through, for example "raise max_ignored_file_mb, or set it per space under space_limits".
- `warpdrive update` from the terminal now runs the launch check (`doctor --launch`) on each remote it updated and prints the result. A failed check does not undo the update: it says what stopped the agent and to run `warpdrive doctor --launch` once it is fixed. `--no-launch-check` skips it.
- Plain `warpdrive doctor` runs the launch check on a remote by itself when it has never passed there, or when Claude, Codex or warpdrive has changed version since it last passed. Otherwise it says when the check last passed, in place of the hint about `--launch`. warpdrive keeps what each clean check saw in `~/.local/state/warpdrive/launch.json`.
- When a lid close keeps sessions on the Mac because the copy would not finish before sleep, the notification now says how long the copy would take and how long was left, and suggests moving by hand, for example "reviews stays here: copying about 313 MB to spark would take about 11 min, but the Mac sleeps in 27 s; move it by hand before closing the lid". A move from the menu or the command line is never held back this way.
- The menu bar app shows what a move left behind. An away session with folders, files or repos not copied ends its menu line with "· 2 not copied", and its submenu lists the paths. `warpdrive list --json` has them in a new `not_copied` field on each `away` entry.

## [0.17.0] - 2026-12-17

### Added

- `warpdrive doctor --launch` starts Claude and Codex on each remote the way a move does, as a fresh session in one scratch folder, and says whether each one starts cleanly or what stopped it, with its screen. It catches a new start-up prompt (a trust, login or other dialog) before a real move rolls back on it. It sends no prompt, so it uses no tokens, and it always closes the terminal afterwards. Plain `doctor` ends with a hint that the option exists.

### Changed

- A move that leaves something behind no longer reads as a plain success. When a folder is over `max_plain_dir_mb`, an ignored file is over `max_ignored_file_mb`, or a session uses more repos than `max_repos_per_session`, the last line and the desktop notification end with, for example, "1 folder not copied (see warpdrive status)". `warpdrive status` lists what was left behind while the session is away, and `status --json` has it in a new `not_copied` field. Regenerable folders such as `node_modules` still go unmentioned.
- When a move stops because a repo changed on the Mac while another session still has it on the remote, the message now names that session (short id, agent and Herdr space) and gives the command that brings it back, such as `warpdrive back 1a2b3c4d`.

### Fixed

- warpdrive adds `/usr/bin`, `/bin`, `/usr/sbin` and `/sbin` to the end of its PATH when the shell that started it lacks them, so tools such as `lsof` are found.
- A missing tool now ends a command with `<tool>: not found on PATH` instead of a Python traceback.
- A copy that loses its connection part-way, such as rsync's "unexpected end of file" or an ssh connect timeout, is tried once more after 2 seconds instead of rolling the whole move back. Errors a second try cannot fix, such as a missing file, still fail at once.

## [0.16.0] - 2026-12-15

### Fixed

- Moving a Codex session no longer crashes when `lsof` is not on the PATH of the shell that launched the move. `lsof` lives in `/usr/sbin`, which some shells (a Codex or Herdr pane among them) drop, so the move died with `FileNotFoundError: 'lsof'` before it started. warpdrive now treats a missing `lsof` as no open-file hint and resolves the session from the app-server index and rollout files instead, which is how a Codex 0.177 daemon session resolves anyway.

## [0.15.0] - 2026-12-14

### Fixed

- Moving a Codex session to a remote no longer stops on Codex's folder-trust prompt. Before launch, warpdrive marks the session's folder `trust_level = "trusted"` in the remote Codex config, as it already does for Claude's trust dialog, so resuming into a folder the remote has not seen runs instead of waiting for an answer that rolls the move back.

## [0.14.0] - 2026-12-14

### Fixed

- Moving a Codex session to a remote works again under Codex 0.177. The remote `codex resume` runs with `--dangerously-bypass-hook-trust`, so it no longer stops on the remote's own untrusted plugin hooks, which warpdrive could not answer and which rolled the move back.
- warpdrive finds a Codex session through the `state_*.sqlite` index when the rollout file alone is ambiguous, such as a pane you resumed but have not typed into, and says plainly when a pane has no session yet instead of printing a confusing error.

## [0.13.0] - 2026-12-07

### Added

- `checkpoint_every` (minutes, default 15; 0 turns it off). While a session is away, a loop on the remote pushes each of its repos with a GitHub origin to a hidden ref, `refs/warpdrive/checkpoints/<id>`, every `checkpoint_every` minutes, so a remote lost before a bring-back does not lose committed work or tracked, uncommitted changes. Tracked files only (`git stash create`), never untracked or ignored ones; a repo with no GitHub origin is skipped. The loop stops when the session comes home.

## [0.12.0] - 2026-12-07

### Changed

- The menu bar app no longer gets throttled by App Nap, so its menu opens without a lag after the Mac has been idle. It holds a user-initiated activity for its lifetime; the Mac can still sleep on a lid close. Opening the menu no longer spawns two `warpdrive` subprocesses each time, since the 15-second refresh already keeps it current.

## [0.11.0] - 2026-12-07

### Added

- `space_remotes` in the config maps a Herdr space to the remotes it prefers, in order. A move whose sessions all share that space tries those remotes first, then falls back to the global order, so work still lands when none are ready.
- `keep_remotes_awake` (default true) runs a moved agent under `caffeinate -i` or `systemd-inhibit --what=idle`, so a remote does not idle-sleep while it holds a session.

## [0.10.0] - 2026-12-07

### Changed

- The menu bar app now shows the progress of a move started elsewhere, such as from Herdr's right-click menu, not only moves it starts itself. It watches the same progress file and shows the same "Syncing to spark" lines and working mark, and stops showing them when the move ends or its process dies.

## [0.9.0] - 2026-12-04

### Added

- `setup-remote` measures a remote's link once (8 MB, plain rsync) and records the rate, so the first lid close to a remote uses a real number instead of the slow 0.5 MB/s default.

## [0.8.0] - 2026-12-03

### Added

- A mod for the Herdr app. `warpdrive herdr-mod install` copies it to `~/.config/herdr-app/mods/warpdrive/` and checks it with `herdr-app check`; `warpdrive herdr-mod uninstall` removes it. Open it from Herdr's command palette to move the space or tab you are in to a remote, or bring its sessions back, and watch the move's progress. It never changes your layouts or other mods.
- `warpdrive doctor` warns when the installed Herdr mod differs from the one that came with your warpdrive.
- [docs/herdr-right-click.md](docs/herdr-right-click.md) explains how to add "Move to …" and "Bring back…" to Herdr's right-click menus until Herdr lets mods add menu items, with a prompt to give a coding agent.

### Changed

- The release tarball, `install.sh` and the Homebrew formula now include the Herdr mod. `install.sh` puts it in `~/.local/share/warpdrive/herdr/`, and `install.sh --uninstall` removes that folder.
- Before a lid close interrupts anyone, warpdrive checks that the move can finish before the Mac sleeps (the app holds sleep for 28 seconds). It counts the session files the remote does not have yet, and uses the speed of the last move or return to that remote and how long the last 3 moves there spent on work other than copying. If the move will not fit, every session stays on the Mac and keeps working, and you get one notification, such as "reviews stays here: about 9.2 MB to copy to spark, more than fits before sleep". Moves from the menu or the command line are never stopped. On 2 Dec a lid close slept part way through copying 9 MB over a slow link and left the agent stopped on the Mac.
- If a move fails after warpdrive interrupted an agent, warpdrive now tells the agent on the Mac to carry on. Before, it sat idle until someone noticed. It is left idle if warpdrive could not stop the copy it started on the remote, so that two agents do not work on the same session.
- warpdrive records how fast each move and return copied, and how long each move spent on planning, syncing repos and stopping agents, in `~/.local/state/warpdrive/rates.json`. When the last one was under 20 MB a second, it compresses what rsync copies, which is 2 to 3.5 times faster over a relay.
- The menu bar app's progress lines now include a session's own files, such as "Copying reviews: 2 of 9 MB", and those files count towards `large_copy_mb`. The notification now reads "Copying at least 120 MB to spark".
- Bringing a session back now copies only what the remote added to its transcript, not the whole file.
- A failed copy now says which file or folder it was copying, instead of the first 120 characters of the rsync command.

## [0.7.1] - 2026-12-03

### Changed

- The menu bar app's Recent submenu groups events by day, under Today, Yesterday or a date such as 1st Dec. An event longer than 60 characters, such as an rsync error, is cut short with the full text on hover.
- Four timing tests allow more time, so they pass on a busy machine.

## [0.7.0] - 2026-12-02

### Added

- While a move runs, the menu bar app shows what warpdrive is doing, such as "Syncing to spark", and how far a long copy has got, such as "Copying cvml: 40 of 144 files, 60 of 165 MB". It shows this for moves the lid starts too.
- When a move must copy more than `large_copy_mb` megabytes of ignored files (100 by default), warpdrive sends one notification saying at least how much and to which machine, so you know before it uses your phone data. It does not stop or ask.

### Changed

- warpdrive now copies ignored files in up to about 40 batches, so it can count them. It no longer counts files the remote already has.
- The site's demo shows three machines in priority order: a DGX Spark, a Mac mini and a VPS. Mark one asleep or move it up the list, and the next lid close sends the work to the first one that is ready. If none is ready, the work stays on the Mac. The rest of the site no longer says you have only one other machine.

## [0.6.0] - 2026-12-02

### Added

- The menu bar app has an Open config item. It opens `~/.config/warpdrive/config.json` in your default text editor, or tells you to run `warpdrive init --remote HOST` if there is no config yet.

### Changed

- `make test` runs each test in its own process, several at once, so the suite takes about 80 seconds on a 10-core Mac and about 110 seconds with 4 at once, instead of about 8 minutes. `make test-serial` runs them one by one. Tests no longer sit out a 5-second wait for a `warpdrive hold` that never starts.

## [0.5.0] - 2026-12-02

### Fixed

- Moving a repo no longer copies other repos or git worktrees inside it that git ignores, such as Claude Code's `.claude/worktrees`. One repo with 26 worktrees there sent 59,000 files. A session that works in one of them still takes it along as a repo of its own.

### Changed

- The pane that `warpdrive hold` runs in no longer counts as a second working agent in Herdr. It now removes the agent's status reports from what it shows. Set `hold_shows_status` to `true` in the config to keep the old behaviour. If `hc` cannot start in that pane, warpdrive now says so instead of closing it without a word.

## [0.4.2] - 2026-12-02

### Changed

- Moving a repo that uses DVC no longer copies `.dvc/cache`. The cache keeps a second copy of every file DVC tracks, so it doubled the data sent; the tracked files themselves are still copied, and `dvc pull` refills the cache on the remote. A repo whose `.dvc/config` sets `cache.type` to symlink still gets its cache, because its tracked files are links into it.
- When an agent fails to start on the remote, the log now holds the last 30 lines of its screen. warpdrive removes the terminal when it rolls back, so the screen was lost, and the message wrongly said to attach to it.

## [0.4.1] - 2026-12-01

### Fixed

- Closing the lid with an external monitor attached hands sessions over when the Mac goes to sleep anyway, as it does on battery. The menu bar app took the monitor to mean the Mac would stay awake, so nothing moved.

## [0.4.0] - 2026-12-01

### Added

- Several remotes in priority order (`remotes`). Closing the lid hands sessions to the first one that is ready. `go --to NAME` picks one. `--remote NAME` limits setup-remote, sync-config and doctor. The menu shows sessions by machine and offers Move to each one. Configs with a single `remote`, and state from 0.3.0, keep working.

### Changed

- Opening the lid brings sessions back from every remote; one that cannot be reached no longer holds up the others.
- `warpdrive update` copies the new version to every remote it can reach.
- `warpdrive status` reads the config to name each session's remote, so it fails without a valid config.
- The website's demo shows one generic "other machine" (a DGX Spark, a Mac mini or a VPS) instead of a switch between the three, which only changed a label.

## [0.3.0] - 2026-12-01

### Added

- `stay_if_used_remotely` (default on): when the lid opens, a session you typed into on the remote since the handover stays there. Bring it back from the menu when you want it.

### Fixed

- Opening the lid waits up to 45 seconds for the remote to answer before bringing sessions back, and if it never does, leaves them there and the menu bar app tries again every minute for 15 minutes.
- The menu bar app no longer starts a lid command while the Mac is going to sleep. One started then hung until the next wake.

## [0.2.0] - 2026-12-01

### Added

- A moved session gets the same space and tab names in Herdr on the remote as on the Mac, rather than a space named after its folder. Sessions from one Mac space share one remote space, and dependency installs sit in a `deps` tab beside them. The `remote_space` setting changes the space name: for example `"{space} ({from})"` adds the Mac's name. Naming happens after the handover is saved and gives up after 3 seconds, so a slow Herdr app never holds up a lid close.

### Fixed

- After a handover, `go` switches the Mac pane to hold when the pane runs its shell inside another shell. It used to wait 5 seconds and give up.

### Changed

- The menu bar icon is a streaming-stars mark instead of a bolt. While a move runs, its streaks light up in turn.
- The website has a cleaner look: a black or light theme with a Light, Dark and System switch, a new ship and the same mark as its logo and favicon.
- `scripts/bump-tap.sh` leaves out the formula's first comment line, which only makes sense in this repository.

## [0.1.1] - 2026-12-01

### Fixed

- The menu bar app no longer takes a fully shut lid for an open one. The lid sensor can read 359° when shut, and the app read that as open: it brought sessions back as soon as they had moved, which interrupted them on the remote, and again when the Mac woke briefly in the night.

## [0.1.0] - 2026-11-30

First release.

### Added

- `warpdrive go` hands running Claude Code and Codex sessions to a remote machine, with git state, ignored files that cannot be rebuilt, and the session file.
- `warpdrive back` brings sessions home. It never overwrites a local file that changed meanwhile: the remote work lands on a `warpdrive/<id>` branch or beside the file.
- `init`, `doctor`, `setup-remote` and `sync-config` set up and check both machines.
- `status`, `list --json` and `history --json` show where sessions are and what moved.
- `lid`, `pause` and `resume` apply the lid rules, and `hold` keeps the local pane attached while the remote owns a session.
- The WarpDrive menu bar app watches the lid and shows the menu. `install.sh` builds and installs it, and loads its launchd agent.
- `warpdrive update` installs the latest release after checking its SHA-256 sum, and `go` and `back` bring the remote up to the same version.
- The menu bar app checks for updates when it starts and once a day, and offers "Update to vX.Y.Z".
- Install with Homebrew (`brew install beastawakens/tap/warpdrive`) or with the curl installer.
