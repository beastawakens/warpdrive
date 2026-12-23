# warpdrive

Close the lid on your Mac and your running coding agents (Claude Code and Codex) carry on on another machine you own. Open the lid and they come back, with their conversation, files and git state as the remote left them.

The other machine can be a DGX Spark, a Mac mini or a VPS. warpdrive uses [Herdr](https://herdr.dev) (herdr-core, `hc`) to run and show terminals on both machines, and ssh, git and rsync to move work between them.

[DESIGN.md](DESIGN.md) is the spec. This file explains how to set it up and use it.

The laptop can also run Linux, or Windows with WSL, as a preview: nobody has tried either on a real laptop yet. See [Linux and Windows laptops](#linux-and-windows-laptops-preview).

## Who it is for

You need warpdrive if you:

- run long Claude Code or Codex sessions in Herdr terminals on a Mac laptop
- have another machine that is always on and that you can reach by ssh
- want those sessions to keep working when the laptop sleeps

## How it works

`warpdrive go` hands sessions over:

1. It finds the session running in each terminal and stops any turn in progress.
2. For every git repo the session uses, it takes a snapshot of HEAD, branch, staged changes and the working tree without touching your copy. It pushes only the git objects the remote lacks. The remote clones from origin the first time, then checks out the exact same state.
3. It copies ignored files the remote cannot rebuild, such as `.env` and local config. It does not copy `node_modules`, virtual environments, build output or caches: the remote installs dependencies itself in its own terminal.
4. It copies the session file, trusts the folder on the remote and starts the agent there with `--resume`.
5. Only when the remote agent is running does it stop the local one. Your pane then shows the remote agent, so you can keep driving it from the Mac.

`warpdrive back` brings sessions home. If nobody touched the Mac copy, warpdrive moves it forward to match the remote exactly. If the Mac copy changed meanwhile, warpdrive leaves your files alone and puts the remote's work on a branch called `warpdrive/<id>`.

warpdrive never deletes or overwrites a local file that changed while the session was away. When both sides changed an ignored file or a file in a non-git folder, the remote copy lands beside yours as `<name>.warpdrive-<id>`.

## What you need

On the Mac:

- Python 3.9 or later, git and rsync (the ones macOS ships are fine)
- herdr-core, with the remote added: `hc machine add spark`
- ssh access to the remote with a key, so `ssh spark true` works without a prompt

On the remote:

- Linux or macOS with Python 3.9 or later, git and rsync
- Claude Code and Codex installed and logged in for each account you use
- `gh auth login` if your repos are private, so the remote can clone them

## Set up

### Install

Install on the Mac with one of these. All three need the Xcode command line tools, because the menu bar app builds on your Mac.

```sh
brew install beastawakens/tap/warpdrive
brew services start warpdrive
```

```sh
curl -fsSL https://beastawakens.github.io/warpdrive/install.sh | sh
```

```sh
git clone https://github.com/beastawakens/warpdrive && cd warpdrive && ./install.sh
```

With Homebrew, `brew services start warpdrive` runs the app and starts it at login. Do not also run the launchd agent that `install.sh` loads: if you installed that way before, run `./install.sh --uninstall` first.

The curl script downloads the latest release, checks its SHA-256 sum, unpacks it to `~/.local/share/warpdrive/X.Y.Z` and runs its `install.sh`. Set `WARPDRIVE_VERSION=X.Y.Z` to pick a version.

Then set up warpdrive:

```sh
warpdrive init --remote spark --hc-machine spark
```

`install.sh` builds the WarpDrive menu bar app first (it needs the Xcode command line tools), so a failed build changes nothing. It then copies it to `~/Applications` and `warpdrive` to `~/.local/bin`, and loads the launchd agent that starts the app at login. If the old `lidwatch` agent is there, it removes it. `./install.sh --uninstall` removes everything and keeps your config and state.

The app watches the lid and puts a menu in the menu bar. It shows how many sessions are away, what a running move is doing and how far a long copy has got, and lets you bring them back, show one in Herdr, cmux or Rex, move local terminals or whole spaces to each remote, pause the lid trigger, sync config, run doctor and open the log. It checks for updates 60 seconds after it starts and once a day, and shows "Update available" in the menu; "Check for updates" checks at once. "Quit WarpDrive" stops the app, and so the lid trigger, until you next log in. The menu needs `warpdrive list --json`, `history --json`, `show`, `pause` and `resume`; see [DESIGN.md](DESIGN.md).

`init` writes `~/.config/warpdrive/config.json` and runs `doctor`. See [config.example.json](config.example.json) for every setting. Edit `path_map` for your remote (below), then run:

```sh
warpdrive setup-remote
warpdrive sync-config
warpdrive doctor
```

Run `setup-remote` and `sync-config` again whenever you change your agent settings. Both are safe to repeat.

### Linux and Windows laptops (preview)

Nobody has closed the lid of a real Linux or Windows laptop on this yet. Check that yours goes to sleep before you put it in a bag.

There is no menu, right-click move or Homebrew package: use the command line. cmux and Rex work only on a Mac. There is no Keychain either, so `setup-remote` cannot copy the tokens you name in `keychain_token`. It says where to save each one on the remote.

`install.sh` puts `warpdrive` in `~/.local/bin` and starts a lid watcher. When you close the lid, sessions move for 28 seconds at most, then the laptop does what your own lid setting says. Only closing the lid moves sessions: sleep from a menu or an idle timeout does not, because the system gives programs too little time. Run `warpdrive go` first.

`warpdrive doctor` checks the lid watcher. `./install.sh --uninstall` removes everything but your config and state.

#### Linux

You need systemd, Python 3.9 or later, git, rsync, ssh access to the remote and herdr-core.

```sh
curl -fsSL https://beastawakens.github.io/warpdrive/install.sh | sh
```

Or run `./install.sh` in a checkout. Then set up as on a Mac: `init`, `setup-remote`, `sync-config`, `doctor`.

The lid watcher is a systemd user service. It holds off sleep while sessions move, then lets go, and systemd does what `HandleLidSwitch` in `logind.conf` says, which is suspend unless you changed it. If the service crashes, hangs, stops or is removed, the lid goes back to that too. For a hang that takes up to a minute.

Know these limits:

- Some desktops handle the lid themselves and suspend at once. We expect KDE Plasma to, but have not tried it. Closing the lid then moves nothing, and `warpdrive doctor` tells you.
- The screen may not lock until the laptop sleeps, up to 28 seconds after you close the lid. If you are walking away from it, lock the screen first.
- systemd lets only someone logged in at the laptop itself hold the lid, not someone logged in over ssh.

`journalctl --user -u warpdrive` shows what the service did. `systemctl --user stop warpdrive` stops it until you next log in.

#### Windows, inside WSL

This moves agents that run inside WSL, not ones in PowerShell or the Windows apps.

1. In your WSL distribution, install Python 3.9 or later, git, rsync, an ssh client, your agents and herdr-core. Work in the WSL file system, not under `/mnt/c`.
2. Set up ssh inside WSL. It does not use your Windows keys: make a key with `ssh-keygen`, copy it with `ssh-copy-id spark`, and check that `ssh spark true` works without a prompt. If the key has a passphrase, start its agent from your login profile (`~/.profile`, `~/.bash_profile` or `~/.zprofile`), because the lid helper reads that and not `~/.bashrc`.
3. Stop WSL from shutting down while agents run in the background. By default it stops a distribution about 15 seconds after its last window closes, systemd services included. Run this in PowerShell, then restart WSL with `wsl --shutdown`. If your `.wslconfig` already has a `[general]` section, add the second line to it by hand instead.

   ```powershell
   Add-Content "$env:USERPROFILE\.wslconfig" "[general]`ninstanceIdleTimeout=-1"
   ```

4. In a WSL terminal, clone this repo and run `./install.sh`. It asks before it changes what closing the lid does. `./install.sh --yes` agrees without asking.
5. Run `hc machine add spark` and `warpdrive init --remote spark --hc-machine spark`, then carry on as for a Mac. Your home is `/home/you`, so use that in `path_map`.

Windows does not wait for a move before it sleeps. So the helper sets "When I close the lid" to "Do nothing" while it runs, moves your sessions, then does what you had chosen: sleep, hibernate, shut down or nothing. It waits 28 seconds at most. What to know:

- Windows shows "Do nothing" while the helper runs. If you pick something else there, the helper takes that as your new choice within 10 seconds. It cannot see you pick "Do nothing": to choose that, uninstall, set it, and install again.
- Your own setting comes back when you sign out, shut down or uninstall. If the helper crashes, Windows starts it again within about a minute, and it finishes a lid close it missed. Closing the lid does nothing, and the laptop stays awake, if the helper hangs or cannot start again, and after a power cut until you next sign in.
- If the laptop does not go to sleep, the helper tries again every minute while the lid is shut. From the third try it hibernates if it can.
- If you shut the lid plugged in and then unplug, the helper applies your battery setting within about 10 seconds, even with an external display. It moves your sessions first.
- It changes the power plan in use, and follows you when you switch to another.
- If your organisation sets the lid action by group policy, the helper does not install. An organisation that blocks unsigned programs or PowerShell scripts blocks it too.
- With an external display attached, closing the lid moves nothing only when your lid setting is "Do nothing". With any other setting the laptop sleeps, so the sessions move.
- Only one Windows user at a time can run the helper.

The helper's log is `%LOCALAPPDATA%\warpdrive\lid.log` in Windows. `./install.sh --uninstall` also puts your lid setting back.

### Update

The menu bar app checks for a new release 60 seconds after it starts and once a day. When there is one, the menu shows "Update available: vX.Y.Z" and an "Update to vX.Y.Z" item. "Check for updates" checks at once. From the command line:

```sh
warpdrive update --check   # report only
warpdrive update           # download, check and install
```

`warpdrive update` downloads the latest release from GitHub and checks it against the release's `SHA256SUMS` file. It refuses a download that does not match, a new script that does not run on your Python, and any older version. It downloads and builds before it takes warpdrive's lock, so a lid close does not wait for it. The app, or the lid watcher on Linux or Windows, then restarts into the new version, whether you updated from the menu or the terminal. It also copies the new version to each remote it can reach. If that fails for one, `go` and `back` copy it before they next use the remote, because they check that the remote runs the same version as the Mac.

After an update from the terminal, `warpdrive update` runs the launch check (`warpdrive doctor --launch`) on each remote it updated, so a new start-up prompt shows up now rather than in a move. A failed check does not undo the update: it prints what stopped the agent and the command to run again once you have fixed it. `--no-launch-check` skips it. An update from the menu skips it too, and the next `warpdrive doctor` runs it instead.

A Homebrew install updates with `brew upgrade warpdrive`, and a git checkout with `git pull`. `warpdrive update` tells you which to use. [RELEASING.md](RELEASING.md) explains how to cut a release.

### A DGX Spark or other Linux machine where you have sudo

Keep paths the same on both machines. This is the simplest option: session folders, hooks and plugin paths keep working without any rewriting.

```json
"path_map": [["/Users/you", "/Users/you"]]
```

`setup-remote` prints the one command to run on the remote to create `/Users/you`, for example `sudo mkdir -p /Users/you && sudo chown $(id -un) /Users/you`. Run it, then run `setup-remote` again. It links `/Users/you/.claude`, `.claude-personal` and `.codex` to the remote home. Working trees go in `/Users/you/src` on the remote, separate from your own checkouts there.

### A Mac mini with the same user name

Use the same identity map. The home folder already exists, so there is nothing to create.

### A VPS without sudo

Map your home to a folder you own on the remote:

```json
"path_map": [["/Users/you", "/home/me/warpdrive"]]
```

warpdrive rewrites paths in Codex sessions and in the config it copies. Claude session files need no rewriting.

### More than one machine

`remotes` lists machines in priority order. Each one takes the same keys as `remote`, and can have its own `path_map`; one without uses the top-level `path_map`:

```json
"remotes": [
  {"name": "spark", "ssh": "spark", "hc_machine": "spark"},
  {"name": "vps", "ssh": "vps", "hc_machine": "vps", "path_map": [["/Users/you", "/home/me/warpdrive"]]}
],
"path_map": [["/Users/you", "/Users/you"]]
```

To convert a config, rename `remote` to `remotes` and put its object in a list, then add the others after it. Add each machine to Herdr (`hc machine add vps`) and run `setup-remote` and `sync-config`, which now cover every remote.

When the lid closes, warpdrive hands all the sessions to the first machine that is ready. It skips one Herdr says needs a login or cannot be reached, asks the rest over ssh at the same time, and uses the first in your order that answers within 8 seconds and runs (or can be given) this version of warpdrive. To pick a machine yourself, use `warpdrive go --to NAME` or "Move to <machine>" in the menu. Opening the lid brings sessions back from every machine; one that cannot be reached does not hold up the others.

The Mac holds off sleep for 28 seconds at most while sessions move. Before it interrupts anyone, a lid close works out how long the move will take: how much of each session's files the machine still lacks, at the speed the last move to it copied. If it will not finish in time, every session stays on the Mac, keeps its turn and carries on when the Mac wakes, and warpdrive sends one notification, such as "reviews stays here: copying about 9.2 MB to spark would take about 41 s, but this computer sleeps in 27 s; move it by hand before closing the lid". Moves from the menu or the command line always go ahead. Over a slow link (under 20 MB a second at the last move), warpdrive compresses what it copies.

A repo or folder in use on one machine cannot go to another until its session comes back. When the lid closes, the machine that already has a session's repo goes first. If it is not ready, warpdrive leaves that session working on the Mac and tells you which machine has the repo.

Do not rename or remove a machine while sessions are on it. warpdrive finds them by name, and cannot bring them back until you put the machine back in the config.

### Move from inside Herdr

warpdrive comes with a mod for the Herdr app. Install it once, and again after each update:

```sh
warpdrive herdr-mod install
```

It copies the mod to `~/.config/herdr-app/mods/warpdrive/` and checks it with `herdr-app check`. It does not change your layouts or other mods. Herdr picks it up at once, with no restart.

Open the command palette and choose "WarpDrive: move this space or tab, or bring it back". The popup shows the space and tab you are in, the sessions from that space that are away, and a button for each move: the whole space or this tab to each remote, or bring sessions back. While a move runs it shows what warpdrive is doing, and any error. `warpdrive doctor` warns when the installed mod is older than your warpdrive. `warpdrive herdr-mod uninstall` removes it.

Herdr has no way yet for a mod to add items to its right-click menus. To get "Move to spark…" and "Bring back…" on a space or tab, follow [docs/herdr-right-click.md](docs/herdr-right-click.md), which has a prompt you can give to a coding agent.

### Use cmux instead of Herdr

warpdrive can work with [cmux](https://github.com/manaflow-ai/cmux) on the Mac instead of Herdr. Set `harness` in the config. Each remote then needs only `ssh`, and `name` if you want one other than the ssh destination; `hc_machine` is not used:

```json
"harness": "cmux",
"remotes": [{"name": "spark", "ssh": "spark"}]
```

- By default cmux lets only its own terminals use its socket. In cmux, set Settings > Automation > Socket control to password mode, so warpdrive can reach it from the menu bar app or any terminal. `warpdrive doctor` says so when cmux refuses.
- Each remote needs tmux. A moved session runs there in a tmux session named `wd-` and the first 8 characters of its session ID, and the `hold` pane attaches to it over ssh. Press `Ctrl+B D` to detach.
- Install the cmux agent hooks (`cmux hooks setup`) so warpdrive can tell when an agent is working. Without them every agent reads as idle: a move neither interrupts it nor tells it to carry on, and closing the lid moves nothing, because `lid_states` picks only agents that are working or waiting for an answer.
- A session brought back with no `hold` pane to take it opens in a new terminal in the cmux workspace it came from, or in a new workspace with that name.

What does not work yet with cmux:

- The remote cannot tell whether its agent is working, so `back` stops it without first interrupting it and waiting for the session file to settle.
- Sessions on the remote have no space or tab, so `remote_space` does nothing.
- `warpdrive list` shows no status for sessions away.
- `warpdrive init` writes a Herdr config: add `harness` by hand. The Herdr mod does not apply.
- cmux types a new terminal's command into its shell, so anything your shell start-up puts on the command line runs in front of it.

### Use Rex instead of Herdr

warpdrive can work with [Rex](https://www.superlogical.com/rex) on the Mac too. Set `"harness": "rex"`; remotes are set up as for cmux.

- warpdrive needs the `rex` command on your PATH. Rex adds it only to its own terminals, so link it: `ln -s "/Applications/Rex.app/Contents/Helpers/Rex Server.rex/Contents/MacOS/rex" ~/.local/bin/rex`. The Rex app must be running.
- Each remote needs tmux, not Rex. Moved sessions run and detach as they do with cmux.
- Claude Code and Codex tell Rex their state themselves, so you need no hooks, and closing the lid can pick the agents that are working.
- The first time you pick "Show in Rex" in the menu, macOS asks whether WarpDrive may control Rex. It may ask again after an update. If you refuse, Rex opens on the session it showed last. You can change this in System Settings > Privacy & Security > Automation.
- A session brought back with no `hold` pane to take it opens in a new window in the Rex session it came from, or in a new session with that name.

As with cmux, `back` stops the remote agent without interrupting it first, `remote_space` does nothing, `warpdrive list` shows no status for sessions away, and `warpdrive init` writes a Herdr config.

### Move sessions between Herdr, cmux and Rex

`warpdrive move` moves running sessions from one app to another on the same Mac. Both apps must be open.

```sh
warpdrive move --to cmux --space portal         # every agent in the space
warpdrive move --to rex t67                     # one terminal, by its address
warpdrive move --from cmux --to herdr --space portal
```

`--from` defaults to the `harness` in your config. `warpdrive list` shows the addresses of terminals in that app only. For another app, use `--space`, or the app's own ID: the surface ID in cmux, the block ID in Rex.

For each session, warpdrive opens a terminal in the new app, stops the old agent, then resumes the session in the new terminal. If the new terminal does not open, the old agent carries on. The old terminal keeps its shell, so you can close it yourself, unless the agent was started as the terminal's own program: then it closes.

What moves:

- the conversation, folder and account, and Claude's model and permission mode
- the space, as a Herdr space, a cmux workspace or a Rex session with the same name, and the tab's name if someone gave it one (cmux cannot tell, so a tab you named there loses its name)
- a turn in progress: warpdrive interrupts Claude and tells it to carry on. Codex runs turns in a background server, so the new terminal joins the same turn; with `--no-daemon` it is interrupted like Claude

What does not move: split layouts, terminals with no agent, text you have not sent, and other options you started the agent with. warpdrive lists those options.

warpdrive does not move a session that:

- is away on a remote: run `warpdrive back` first
- is waiting for an answer
- is running a background command in Claude, which would stop with it
- is in Codex, when warpdrive cannot be sure which session the terminal shows, for example with two Codex terminals in one folder
- runs the `warpdrive move` command itself, in Claude

Closing the lid and the menu bar app see only the app your config names. warpdrive says so when it moves a session to another one. To use the new app for everything, change `harness`.

### Accounts and secrets

List each Claude account in `accounts`. If you keep a setup token in the Keychain, set `keychain_token` to its service name and `setup-remote` copies it to `~/.config/warpdrive/tokens/<account>` on the remote, readable only by you. `env_vars` lists variables to copy from your login shell into `~/.config/warpdrive/env.sh` on the remote, also readable only by you.

## Commands

| Command | What it does |
| --- | --- |
| `warpdrive init [--remote SSH] [--hc-machine NAME]` | Writes a starter config, then runs doctor |
| `warpdrive doctor [--remote NAME] [--launch\|--no-launch]` | Checks this machine and each remote and prints a fix for each problem. `--launch` also starts each agent on each remote for a few seconds, as a move does, to catch a prompt that would stop a move. Plain doctor does this too when Claude, Codex or warpdrive has a new version since the last check that passed. `--no-launch` never starts agents on the remote and only says when the check is due. |
| `warpdrive setup-remote [--remote NAME]` | Installs warpdrive on each remote and sets up folders, shell aliases, env.sh and tokens |
| `warpdrive sync-config [--account NAME] [--remote NAME]` | Copies agent settings, hooks, skills, commands, memory and one-off consents to each remote, and has it install the same plugins from their marketplaces |
| `warpdrive go [--all \| --space NAME \| TERMINAL...] [--to NAME]` | Hands sessions over to the first remote that is ready, or the one `--to` names. `--space` takes every agent terminal in that Herdr space |
| `warpdrive back [--all \| ID...]` | Brings sessions back |
| `warpdrive move --to herdr\|cmux\|rex [--from APP] [--space NAME \| TERMINAL...]` | Moves sessions to another terminal app on this Mac |
| `warpdrive herdr-mod install\|uninstall` | Copies the Herdr app mod to `~/.config/herdr-app/mods/warpdrive/` and checks it, or removes it |
| `warpdrive update [--check] [--json] [--yes] [--no-launch-check]` | Checks for a newer release and installs it, then runs `doctor --launch` on each remote it updated. `--check` only reports |
| `warpdrive status [--json]` | Shows which machine owns each session, its remote, and any folders or files a move left behind because they were too big |
| `warpdrive show ID` | Brings the app a session went from to the front, with that session in it |
| `warpdrive list --json` | Prints the remotes, the sessions on them and the agent terminals that could go, as JSON |
| `warpdrive history --json [--limit N]` | Prints recent handovers and returns as JSON, newest first (50 unless you give `--limit`) |
| `warpdrive pause` and `warpdrive resume` | Turn the lid trigger off and on again. While it is off, closing or opening the lid does nothing |
| `warpdrive hold ID` | Runs in the local pane while the remote owns the session |
| `warpdrive lid closed\|open [--external-display]` | Applies the lid rules: on close, hand over sessions that are working or waiting for an answer (`lid_states`); on open, bring back the ones the lid sent |

Session IDs can be shortened to their first 8 characters.

The `hold` pane hides the agent's status reports, so Herdr counts only the remote terminal as an agent. Set `hold_shows_status` to `true` in the config to show them again.

In the pane that `hold` runs in, press `Ctrl+\` to detach. warpdrive then asks whether to bring the session back, attach again or leave it on the remote.

Logs go to `~/.local/state/warpdrive/warpdrive.log`. Session state is in `~/.local/state/warpdrive/sessions/`, and every session event is also in `~/.local/state/warpdrive/events.jsonl`. When that file passes 1 MB, warpdrive moves it to `events.jsonl.1` and starts a new one.

## Limits

- Only the agent moves. Dev servers, test runs and watchers stop with the local terminal.
- A turn in progress is interrupted. warpdrive tells the agent it moved and asks it to carry on. If the move then fails, warpdrive tells the agent on the Mac to carry on there.
- The lid close's time check guesses the time that setting up repos takes, and does not count ignored files in repos. `setup-remote` measures the link once, so the first lid close to a machine has a real rate; before any sample it assumes a slow link (0.5 MB a second).
- Submodules keep their recorded commit, but warpdrive does not copy their contents. Untracked repos nested inside a repo are not copied at all.
- warpdrive refuses to hand over a repo during a merge, rebase, cherry-pick or revert, and never checks out over a repo on the remote that it did not create.
- When the Mac copy cannot be moved forward safely (it changed meanwhile, it is a sparse checkout, or the remote stopped tracking files that exist here), the remote work comes back on a `warpdrive/<id>` branch instead.
- warpdrive does not delete local files when the remote deleted them, except tracked and untracked files in a repo it moves forward.
- Sessions do not move from one remote to another; a repo or folder in use on one remote cannot go to another until its session comes back.
- Keychain items other than the tokens you name, and other macOS-only tools, stay on the Mac.
- With an external display attached, closing the lid does nothing unless you set `handover_with_external_display` to true, because the Mac can stay awake in clamshell mode. If the Mac goes to sleep anyway (on battery, say), the sessions move then.
- The tests run the remote as a local folder. Real ssh, rsync and Herdr remote terminals have not been tested end to end yet.

## Run the tests

```sh
make test
make test PYTHON=/usr/bin/python3
```

`make test` runs each test in its own process, as many at once as the machine has cores (`JOBS=4 make test` to change that). `make test-serial` runs them one by one in a single process, which is easier to follow when a test fails.

The tests need git 2.28 or later and no network. They run the remote side in a temp folder (`remote.ssh = "local"`) and stand in for Herdr and cmux with fakes. The cmux tests run a real tmux on a private socket, and are skipped when tmux is not installed.

## Licence

warpdrive is source-available under the [PolyForm Shield License 1.0.0](LICENSE.md). You can use, change and share it for any purpose, including at work. You cannot sell it, or offer a product or service that competes with it. For anything else, ask the author.
