# warpdrive design

Close the lid on your Mac and your running coding agents (Claude Code, Codex) carry on on
another machine you own. Open the lid and they come back. Inspired by closethelid.app, but
the other machine is yours (a DGX Spark, a Mac mini, a VPS) and the plumbing is Herdr
(herdr-core, `hc`), ssh and git.

This document is the spec. Code must match it; change the spec first if it is wrong.

## Words

- local: the laptop (macOS, or as a preview Linux or Windows with WSL). remote: one of the machines in `remotes` (Linux or macOS), tried in
  order, each reachable by ssh and added to herdr-core as a machine (`hc machine add <name>`).
- session: one agent conversation, identified by its id (Claude session id, Codex rollout id).
- terminal: a herdr-core terminal (`hc ls --json`). Local addresses look like `t16`,
  remote ones `spark/t5`.
- owner: which side currently runs a session. Exactly one side owns a session at a time.

## What moves and what does not

Moves: agent conversations (session files), the working tree of every git repo the session
uses (tracked and untracked, staged state, uncommitted edits, HEAD and branch), small
non-git working directories, Claude and Codex configuration, memory, chosen env vars.

Copy only what the remote cannot get for itself. The remote clones repos from their origin
and installs dependencies itself; warpdrive pushes only the git objects the remote lacks and
copies the ignored files that cannot be regenerated (.env, local config, credentials files,
small data files).

Does not move: running processes other than the agent (dev servers, test runs, watchers),
regenerable ignored files (node_modules, virtualenvs, build output, caches: the remote
installs or builds them), a turn in progress (it is interrupted and
the agent is told to carry on), macOS-only tools and credentials (Keychain items other than
the ones we copy deliberately).

## Proven facts this design rests on (tested 2026-11-30)

- A Claude session file copied to `<config>/projects/<slug>/<id>.jsonl` on another machine
  resumes with `claude --resume <id>` there, keeps the same id, and can be copied back and
  resumed again with history from both sides. No rewriting of the file is needed.
- slug = the cwd as Claude sees it (process.cwd(), i.e. the physical path, symlinks resolved)
  with every non-alphanumeric character replaced by `-`. Example:
  `/Users/you/.claude/handoffs/x` -> `-Users-you--claude-handoffs-x`.
- `<config>/sessions/<pid>.json` exists for every interactive claude: pid, sessionId, cwd,
  status, procStart. `hc get <t> --json` gives `.foreground.pid` and `.foreground.argv`
  for the program running in a terminal's shell, plus `.status.app` (claude-code, codex, ...)
  and `.status.state` (idle, working, done, blocked, error), `.keep` and labels.
- `hc interrupt <t>` presses Esc; the session file stays consistent (every tool_use gets a
  tool_result). SIGHUP/SIGTERM to claude also leaves it consistent.
- Codex rollouts live in `~/.codex/sessions/YYYY/MM/DD/rollout-*-<uuid>.jsonl` and embed
  absolute paths; `codex resume <uuid>` works on another machine after copying the file.
- `hc run --bg` children die with the terminal that started them unless
  `--outlive-parent --no-parent` is given.
- Herdr-started Claude sessions may be Code Mode sessions; resuming one needs
  `CLAUDE_CODE_EXPERIMENTAL_CODE_MODE=1` (set in settings.json env, which we sync).
- Mac rsync is openrsync (protocol 29): no `--ignore-missing-args`, no `--info`.
- The lid angle sensor (HID VendorID 0x5ac, ProductID 0x8104, UsagePage 0x20, Usage 0x8A)
  is read with feature report 1, bytes 1-2 little-endian = degrees. Poll it; it does not push.
  Keep the IOHIDManager alive or reads fail with kIOReturnNotOpen.

## Path identity (the key trick)

Everything is far simpler when a path means the same thing on both machines: session
slugs match, hooks and plugin paths in config keep working, Codex rollouts need no rewrite.

Config `path_map` is a list of `[local_prefix, remote_prefix]` pairs (first match wins). For
a DGX Spark it is the identity `[["/Users/you", "/Users/you"]]`: the remote has a real
directory /Users/you (made once with sudo) that holds:

- real directories for working trees, notably /Users/you/src (a mirror owned by warpdrive,
  separate from the remote user's own ~/src, so warpdrive never overwrites the remote
  user's own checkouts);
- symlinks to the remote home for config: .claude, .claude-personal, .codex (and any other
  names in `remote.home_links`).

A non-identity map (no sudo on a VPS, say `[["/Users/you", "/home/me/warpdrive"]]`) must
also work: session files are placed by the slug of the remote realpath, Codex rollouts are
rewritten with the map, and config files get the map applied to absolute paths.

Always compute the remote slug from `realpath` of the mapped cwd on the remote, never by
string-mapping the local slug (cwd under a symlinked directory resolves elsewhere).

## Config

`~/.config/warpdrive/config.json` on the local side (JSON; Python 3.9 has no tomllib).

```json
{
  "remote": {
    "name": "spark",               // label used in messages
    "ssh": "spark",                // ssh destination for ssh/rsync/git
    "hc_machine": "spark",         // hc machine name (Herdr only); remote terminals are spark/tN
    "home_links": [".claude", ".claude-personal", ".codex"]
  },
  "path_map": [["/Users/you", "/Users/you"]],
  "accounts": [
    {"name": "work", "local_dir": "~/.claude", "local_json": "~/.claude.json",
     "remote_dir": "~/.claude", "remote_json": "~/.claude.json", "keychain_token": "claude-setup-token-work"},
    {"name": "personal", "local_dir": "~/.claude-personal", "local_json": "~/.claude-personal/.claude.json",
     "remote_dir": "~/.claude-personal", "remote_json": "~/.claude-personal/.claude.json", "keychain_token": "claude-setup-token-personal"}
  ],
  "agents": ["claude-code", "codex"],
  "return_on_open": true,
  "lid_states": ["working", "blocked"],
  "handover_with_external_display": false,
  "max_repos_per_session": 8,
  "max_plain_dir_mb": 200,
  "max_ignored_file_mb": 10,
  "install_deps": true,
  "env_vars": ["SHORTCUT_API_TOKEN"],
  "notify": true,
  "remote_space": "{space}",
  "stay_if_used_remotely": true,
  "hold_shows_status": false,
  "large_copy_mb": 100,
  "keep_remotes_awake": true,
  "space_remotes": {"gpu": ["spark"]},
  "space_limits": {"data": {"max_plain_dir_mb": 2000, "max_ignored_file_mb": 50}},
  "checkpoint_every": 15,
  "checkpoint_public_repos": false
}
```

`remote_space` names the space a moved session gets in Herdr on the remote; its tab keeps the
Mac's tab name. `{space}` and `{tab}` are the names on the Mac, `{from}` is the Mac's host name
and `{to}` the remote's name, so `"{space} ({from})"` adds a suffix. Sessions whose spaces get the
same name share one remote space, a tab each, with a `deps` tab for dependency installs. go names
them in the Herdr app after every handover is saved, and gives up after 3 s in all.

`stay_if_used_remotely` (default true): when the lid opens, a session someone typed a prompt into on the
remote since the handover stays there, and later lid opens leave it too (its trigger becomes manual).
Tool results, notes the harness adds and warpdrive's own carry-on prompt do not count. Bring it back from
the menu or with `warpdrive back`.

`hold_shows_status` (default false): the local hold pane drops the agent's status reports (OSC 7501) from
what `hc attach` shows, so Herdr does not list the pane as a second agent beside the remote one. Set it
to true to keep them. It must be true or false.

`large_copy_mb` (default 100): when the ignored files and session files a move must copy (go 4f, 5 and 6,
what the remote lacks) add up to more than this many megabytes, go sends one notification saying at least
how much and to which remote ("Copying at least 120 MB to spark"), so someone on phone data knows. The
figure counts only the repos, folders and sessions whose copy has started, so the move may copy more. It does not wait or ask: a closed lid has nobody to answer. It
must be a number, 0 or more.

`keep_remotes_awake` (default true): a moved agent runs under `caffeinate -i` on a macOS remote or
`systemd-inhibit --what=idle` on a Linux one, so the remote does not idle-sleep while it holds a session.
It can still be told to sleep or shut down. When the agent ends, so does the block. If neither tool is on
the remote, the agent runs as before. It must be true or false.

`space_remotes` maps a Herdr space name to the remotes it prefers, in order. When every session in a move
shares that space, those remotes are tried first; the rest of `remotes` follows, so a move still lands
somewhere when none of the space's remotes are ready. A remote that already holds some of the batch's work
still goes first of all. Spaces not listed, and moves that span several spaces, use the global order.

`space_limits` maps a Herdr space name to its own `max_plain_dir_mb` and `max_ignored_file_mb`, so one
large project does not force bigger limits on every other. Either key may be given alone; a key not given,
a space not listed and a session with no space use the global value. Each value must be a number of
megabytes above 0. The limits are the moved session's: its space decides whether its folder and its plain-dir
files go (steps 3 and 5). A repo copies once for the whole batch (step 4), so it takes the largest value of
each limit among the batch's sessions that use it: its one remote copy serves them all, and none should miss a
file another may need. The numbers a repo went with are kept in repos.json and back asks the remote with those
same numbers, so a config edit while it is away, or a session that failed to move, cannot make back skip
edits to a file that went. A plain dir comes back with its session's space limits. A repo already away is not
copied again when a session from a space with higher limits joins it: bring it back first. A message about
something left behind for its size names the setting to raise, for example "raise max_ignored_file_mb, or
set it per space under space_limits".

`checkpoint_every` (default 15 minutes; 0 turns it off): see Checkpoints below. It must be a number, 0 or more.
`checkpoint_public_repos` (default false): checkpoint public GitHub repos too, where anyone can fetch the work.

`harness` (default `"herdr"`): the terminal harness, `"herdr"`, `"cmux"` or `"rex"` (see Terminal harness). It is not one
of the defaults `init` writes, so a Herdr config stays as it was.

`remotes` lists the machines in priority order. Each takes the keys above (`name`, `ssh`,
`hc_machine`, `home_links`) and may have its own `path_map`; a remote without one uses the
top-level `path_map`:

```json
"remotes": [
  {"name": "spark", "ssh": "spark", "hc_machine": "spark"},
  {"name": "vps", "ssh": "vps", "hc_machine": "vps", "path_map": [["/Users/you", "/home/me/warpdrive"]]}
]
```

The single `remote` key still works and means a one-item `remotes`; a config with both is refused.
`ssh` and `hc_machine` are required; `name` defaults to `hc_machine` and must not be empty or start
with `-`. Names must be unique, and so must `hc_machine` values (remote terminal addresses, and so old
state, are keyed by machine). With `"harness": "cmux"` or `"rex"` only `ssh` is required, `name` defaults to it and must
not contain `/` (it starts remote terminal addresses), and `hc_machine` is not used. Each remote's `home_links` defaults as before. `init` writes a
one-remote config; to add machines, turn `remote` into `remotes` by hand.

`~` in remote_* values expands on the remote. Defaults: if accounts is missing, use one
account `{name: default, local_dir: ~/.claude, local_json: ~/.claude.json}` mirrored on the
remote. The first `warpdrive init --remote <ssh> --hc-machine <name>` writes a starter config.

## Commands

```
warpdrive init [--remote SSH] [--hc-machine NAME]   write a starter config, run doctor
warpdrive doctor [--remote NAME] [--launch|--no-launch]  check both sides, print fixes
warpdrive setup-remote [--remote NAME]               idempotent remote setup (below)
warpdrive sync-config [--account NAME] [--remote NAME]
                                                     push agent config to the remotes
warpdrive go [--all | --space NAME | TERMINAL...] [--to NAME] [--trigger T]
                                                     hand sessions over to a remote
warpdrive back [--all | ID...] [--trigger T]         bring sessions back
warpdrive move --to APP [--from APP] (--space NAME | TERMINAL...)
                                                     move sessions to another terminal app on this Mac
warpdrive status [--json]                            who owns what
warpdrive list [--json]                              sessions away and agents here, as JSON (menu bar app)
warpdrive history [--json] [--limit N]               recent session events, newest first, as JSON
warpdrive pause | resume                             turn the lid trigger off or on
warpdrive hold ID                                    runs in a local pane while the remote owns ID
warpdrive lid closed|open [--external-display]       called by the WarpDrive app or a lid watcher; applies config rules
warpdrive update [--check] [--json] [--yes] [--no-launch-check]
                                                     update to the latest release (below)
warpdrive herdr-mod install|uninstall                copy the Herdr app mod into place, or remove it
warpdrive remote <subcommand> ...                    runs ON the remote (same script installed there)
```

Exit 0 on success; non-zero with a one-line reason on stderr. `--json` where useful.
All mutating commands take an exclusive lock (`fcntl.flock` on
`~/.local/state/warpdrive/lock`); move takes it once per session. Logs append to `~/.local/state/warpdrive/warpdrive.log`.
URLs in logged or printed text lose any `user:token@` part.

## State

`~/.local/state/warpdrive/sessions/<id>.json` per handed-over session:
id, agent (claude-code|codex), account, local_terminal, local_cwd, remote_cwd,
remote_terminal, repos (list of local repo roots), plain_dirs, owner (remote|local|failed),
was_working, handed_at, returned_at, space and tab (the herdr "where" of the local terminal at
handover), remote (the name of the remote it went to), not_copied (while the session is away: the local
paths of the repos, folders and files go left out, as step 9 counts them; `status` lists them and `status
--json` prints the field as it is), history of events. State from 0.3.0 has no
`remote`: such a session belongs to the remote whose `hc_machine` is the machine part of its
`remote_terminal` (`spark/t5`), else to the first remote. back writes `remote` into it before it
clears `remote_terminal`. A session on a remote that has since been renamed or removed from config
cannot come back until the remote is put back; list still shows it under the old name.

`~/.local/state/warpdrive/events.jsonl`: every session event (the same ones as in each
session's history) as one JSON line {at, id, event, space, tab}. `history` reads its tail.
When it grows past 1 MB, the next event moves it to `events.jsonl.1` (replacing any older one)
and starts a new file, so `history` never reads more than 1 MB.

`~/.local/state/warpdrive/lid.json` holds the last lid state and, after a lid open that left a remote
unreachable, `down`: those remotes' names (see lid open); the file `paused` exists while
the lid trigger is paused.

`~/.local/state/warpdrive/rates.json`: per remote name, `{bytes, seconds, at}` of the last go or back to it that
copied at least 8 MB (ignored files and session files; smaller copies are mostly rsync start-up, so they keep
the old record), and `sample`, `{bytes, seconds, at}` from setup-remote pushing 8 MB of incompressible data once
with plain rsync, so the first lid gate to a remote has a real rate before any move. bytes/seconds is the
remote's rate; it falls back to the sample, and to 0.5 MB/s (a DERP relay) before either. `rates` holds the
last 3 such rates in bytes a second. One remote measured 0.55 MB/s over a relay and 43 MB/s direct, so the lid gate
plans with the slowest of the 3: a lid close over a relay must not pass on a direct-link move's rate and overrun
sleep. The cost is that after a slow move, a large lid move over a fast link is refused until 3 faster moves have
replaced it. rsync compression follows the latest rate.
seconds is
the time in which at least one copy ran, so copies at once (sessions, repos) count their time once. The lid
gate and rsync compression use it. `moves` holds the last 3 go runs to that remote in which every session moved
and at least one repo synced: `overhead`, the seconds from the lid gate's place in go to the end of starting the
sessions, less the wait for session files to settle and less the time the session files took to copy (interrupt,
plan, repo syncs with their ignored files, folders, placing and launching, which run in parallel). The copy time
taken out is the shorter of how long those copies ran and their bytes divided by the rate, so each rsync's
start-up stays in the overhead, as the gate adds back only bytes divided by the rate. `session` is the mean
seconds finish_local took per session (these run one after another), and `repos` the number of repos synced. The
lid gate uses the median of each, so one quick move does not decide; of 2 it uses the larger.

`~/.local/state/warpdrive/repos.json`: per local repo root: remote path, baseline
{head, branch (or null if detached), worktree_commit, index_tree} = the state both sides
agreed on at the last transfer, and owner (remote while any remote-owned session uses it).
It has no remote field: the remote holding a repo is the remote of its remote-owned sessions, and
a second record of the same fact would need migrating.

`~/.local/state/warpdrive/launch.json`: per remote name, `{versions, warpdrive, at}` of the last clean launch
check (doctor below): the remote's claude and codex versions as its doctor reported them, and this warpdrive's.
A failed check removes the remote's entry.

`~/.local/state/warpdrive/progress.json` exists only while go or back runs: `{pid, lines}`, where
lines say what it is doing for the menu bar app, the step first ("Resolving sessions", "Choosing a
remote", "Interrupting", "Planning", "Syncing to <remote>", "Starting on <remote>", "Stopping here";
back: "Checking <remote>", "Stopping <tab> on <remote>", "Bringing back <repo>", "Resuming <tab> here"),
then one line per repo or folder being synced ("Syncing cvml", then "Copying cvml: 40 of 144 files, 60
of 165 MB") and per session being placed when it copies 1 MB or more ("Copying reviews: 2 of 9 MB", by its
tab name, else the first 8 characters of its id; the line moves on after each of its four copies). Threads share one in-memory list behind a lock and rewrite the whole file on each change; the
command lock means one go or back at a time. go and back remove it when they end, on errors too.

Writes are atomic (write temp file, fsync, rename).

## go: hand over

For the selected terminals (`--all`: every live LOCAL terminal, address without "/",
whose `status.app` is in `agents`, excluding terminals named `wd-*` and sessions already
owned remotely; `--space NAME`: the same, limited to terminals whose herdr space, the part of
`hc ls` "where" before " / ", is NAME):

After step 1 and before interrupting anyone, go picks one remote for the whole batch (the
waterfall). `--to NAME` picks that one, and so does a config with one remote, which has nothing to
fall back to: as in 0.3.0, neither filter nor short budget applies. Otherwise:

- Priority order, except that a remote holding the repo or folder some session in the batch runs in
  (its current directory's repo, or the directory) goes first, so that session is not refused.
- `hc machine ls --json` (3 s): a remote whose machine hc lists as `needs_login` or `unreachable`
  is skipped. `connecting`, `connected`, a missing machine, or every one when hc fails, is asked
  over ssh.
- The rest are asked at once for their home and warpdrive version (`warpdrive remote info`), all
  within `PROBE_BUDGET` (8 s; the lid holds sleep about 28 s and a handover takes about 5 s).
- In priority order, the first that answered is used, without waiting for slower ones further
  down. If ssh could not connect (exit 255, or no answer in time), the next is tried. If its
  version differs from the local one, or its warpdrive is there but fails (a cut-off copy, say),
  go first installs this script there (as setup-remote step 1) and asks again, so an update on
  the Mac reaches the remote before any remote subcommand runs; if that fails, the next is tried.
  This check and install get `INSTALL_BUDGET` (10 s) past the probe budget, every ssh, scp and
  info call bounded by what is left; a remote reached after that is skipped. A remote whose
  `info` prints something that is not JSON (a shell banner) counts as a failing warpdrive.
- If none is ready, nothing is handed over and nobody is interrupted.

Lid gate (`--trigger lid` only; a move from the menu or the command line is never gated): after the refusals
below and before anyone is interrupted, go checks that the batch can finish before the Mac sleeps. The app
holds sleep for `LID_HOLD` (28 s, the same figure as in the app) from when the lid command starts at the
latest, so the time left is 28 s minus the time since `warpdrive lid` started (the lock wait included). The
time needed is the remote's measured overhead + its measured seconds per session for each session + 5 s for the
session files to settle when an agent is working + the session files the remote lacks divided by the remote's
rate (all from rates.json). The measured part is used only when it is less than the fixed costs below: the first
move to a remote clones repos and pushes a lot, and a lid close the gate refuses records nothing that could
bring the median down again. Repos sync in parallel (8 at
once): on 2 Dec a move synced 6 repos in 5.2 s and another synced 1 in 6.9 s, so the overhead is not scaled by
the number of repos.
Before any move to that remote is measured, it uses fixed costs from relay moves on 1-2 Dec instead: 5 s
(settle, plan, remote start) + 7 s per session (go 8 runs one after another, 6.3-7.1 s each) + 3 s per repo or
folder the sessions run in or ran in on their last move (saved state). What the remote lacks comes from one
`warpdrive remote sizes` call with every remote path of step 6 (sizes of every file, with no cap: one subagent
transcript was 34 MB). The remote folder is the realpath the session's last move to that remote saved, when
its remote_cwd is the same: on spark ~/.claude is a link, so the transcripts sit under the link target's slug.
A session not moved there before uses the mapped cwd, so under a link it counts as all new. A file there that is shorter
counts only its missing tail, as session files only grow and rsync sends only the change. If the call fails,
every file counts. If the batch does not fit, nobody is interrupted, nothing moves, go logs the estimate and
sends one notice ("reviews stays here: copying about 9.2 MB to spark would take about 41 s, but this computer
sleeps in 27 s; move it by hand before closing the lid"; past 90 s the time is in minutes), and the
lid close ends as one with nothing to move (exit 0, or 1 when sessions refused before the gate get their own
"stays here" notice). The agents keep their turns and carry on when the Mac
wakes. It is all or none: a batch that fits only in part would still interrupt agents it then could not move
in time, and the next lid close, with the remote holding more, may fit. Repos found by planning and their
ignored files are not counted (planning comes after the interrupt); the overheads stand in for them, as a
measured overhead includes the measured move's repo syncs and their ignored files. With the
fixed costs, a session with 5 repos needs 27 s of the 28 s before copying anything, and choosing the remote
takes 1 to 3 s first, so the gate keeps it on the Mac until a move to that remote is measured. A move that copies a lot in a git push or in ignored
files counts that as overhead, but as a measurement only lowers the fixed costs, such a move cannot close the gate.

From then on every step uses the chosen remote and its path_map. With several remotes, one that
answers ssh in more than 8 s counts as not ready, and the log says so.

A batch goes to one remote, so a session that needs a repo or plain folder held on another remote
(by a session still away there) is refused: "<path> is on <remote> with session
<id8>; bring that session back first, or move this one with go --to <remote>". Its current
directory's repo or folder is checked once the remote is chosen, before anyone is interrupted, so
such a session keeps its turn; the repos planning finds are checked again after planning, when it
has already been interrupted. Every path counts, not only the first one away: a repo held on the
chosen remote does not hide another held on a third. A plain folder counts as held when a folder
away is the same, inside it or around it. A refused session that is still working joins the busy
ones, so another session in the batch that shares one of its repos or folders is refused too. A
session file that cannot be read stops go before the waterfall.

back makes the same version check per remote before its step 1; if that fails, back stops nothing on
that remote, its sessions stay there, and it exits 1.

1. Resolve the session.
   - claude-code: pid = `.foreground.pid` (else the terminal pid, else walk children);
     find `<account local_dir>/sessions/<pid>.json` across accounts; its sessionId and cwd and
     the account it was found under. Check procStart/liveness. Session file =
     `<local_dir>/projects/<slug(cwd)>/<id>.jsonl` (if missing, search projects/*/<id>.jsonl).
   - codex: the rollout file the codex process has open (`lsof -p PID -Fn`, when lsof is on PATH), else the newest
     rollout whose session_meta cwd equals the terminal cwd, else (Codex 0.177+ keeps the rollout
     open in a daemon) the one thread for that cwd in the `state_*.sqlite` index. account = "codex".
   - Unresolvable: skip with a reason; never guess between two candidates.
2. Interrupt if working: `hc interrupt <t>`, remember was_working. Wait until the session
   file size is unchanged for 500 ms (max 5 s). If the interrupt fails, that session stays here
   (it is still working), and so does every other session sharing a repo or plain dir with it:
   never snapshot files an active agent may be editing. If step 3 fails for that busy session,
   every session whose repo or plain dir holds its cwd stays here too.
3. Work out what to sync.
   - repos: git toplevel of the cwd (if any) plus git toplevels of absolute paths under a
     mapped prefix that appear in the session file's tool inputs (file_path, path, cwd,
     notebook_path, and `cd <path>` in Bash commands). Keep those that exist. Cap at
     `max_repos_per_session` (cwd repo first, then most-mentioned) and say what was dropped.
   - plain dir: if the cwd is not inside a git repo, is not the home directory and is not a
     mapped root such as ~/src, and is smaller than `max_plain_dir_mb` (the session's space limit; excluding ignored
     junk like node_modules, .venv, target, dist, build), sync it as a plain dir; if it is over, say so.
4. Sync each repo (once per batch; skip repos whose owner is already remote: the remote copy
   is newer and must not be overwritten). If such a repo changed here since it went, the session stays
   here: "<repo> changed here while session <id8> (<agent>, space <space>) still has it on <remote>; bring
   it back first: warpdrive back <id8>", naming every session away with that repo and one back command
   for all of them:
   a. Local snapshot WITHOUT touching the local index or working tree:
      copy .git/index to a temp file, `GIT_INDEX_FILE=tmp git add -A`,
      `git write-tree` -> worktree tree, `git commit-tree tree -p HEAD` (no parent if unborn)
      -> W. Index tree I = `git write-tree` with the real index (read only). H = HEAD commit,
      branch = symbolic ref or null. Worktrees (.git is a file) and submodules must work
      (submodules: record the gitlink; do not recurse in v1, log it).
   b. `warpdrive remote ensure-repo RPATH ORIGIN_URL`: if RPATH has no repo, clone ORIGIN_URL
      (convert git@github.com:o/r to https://github.com/o/r; remote gh auth handles
      credentials) or, without an origin, `git init`. This makes the first push cheap.
   c. `git push --no-verify -q <ssh>:<rpath> +W:refs/warpdrive/w +H:refs/warpdrive/h` and
      push I's tree via a throwaway commit `refs/warpdrive/i` (commit-tree I).
   d. `warpdrive remote checkout RPATH --head H --branch B --worktree W --index I`:
      if the remote tree has changes not yet returned, save them first as a commit under
      `refs/warpdrive/saved/<ts>` (same snapshot method) so nothing is lost; then
      `git clean -fdq` (not -x: keep remote-only ignored files such as node_modules so the
      remote can build), `git checkout -q -f -B B H` (or `--detach H`),
      `git read-tree -u --reset W`, then `git read-tree I`. Result: remote HEAD, branch,
      index and working tree equal the local ones; `git status` matches.
   e. Record baseline {H, B, W, I} and owner=remote in repos.json.
   f. Ignored files that cannot be regenerated: `git ls-files -z -o -i --exclude-standard --directory`,
      drop regenerable paths (any path component in `regenerable`, default: node_modules,
      .venv, venv, __pycache__, .pytest_cache, .mypy_cache, .ruff_cache, target, dist, build,
      out, .next, .nuxt, .turbo, .cache, .parcel-cache, coverage, .gradle, .terraform, vendor,
      .bundle, tmp, log, logs, .DS_Store and the rest of REGENERABLE; .dvc/cache too unless .dvc/config sets cache.type symlink) and files over `max_ignored_file_mb` (default 10),
      say which files were too big and only log the regenerable ones and nested repos. Ask the remote for its manifest of the same files (`warpdrive remote
      ignored`); a file with the same size and sha1 there is not counted. rsync the rest
      (--files-from) to the remote repo in batches of at most max(500, n/20) files or max(8 MB, total/20),
      so about 40 at most (20 by count, 20 by bytes), and write the count to the progress file after each (openrsync has no
      `--info=progress2`, and its other output differs from rsync 3). The files the remote already has
      go with the first batch, so rsync still sets their times and modes. When the bytes this move
      copies pass `large_copy_mb`, notify once with the total so far, worded as "at least", since repos
      and folders that start later are not counted yet. Record
      a manifest (relpath -> size, mtime_ns) in repos.json so back can return edits to them.
   g. Dependencies: after checkout, start `warpdrive remote install-deps RPATH` in its own
      remote terminal (`hc run --on M --bg --name wd-deps-<repo8> --outlive-parent --no-parent --cwd RPATH`),
      not blocking the handover. install-deps runs, per lockfile found at the repo root and in
      workspace roots: package-lock.json -> npm ci; pnpm-lock.yaml -> pnpm install
      --frozen-lockfile; yarn.lock -> yarn install --frozen-lockfile; bun.lock/bun.lockb ->
      bun install; uv.lock -> uv sync; poetry.lock -> poetry install; requirements.txt (no
      uv.lock) -> python3 -m venv .venv && .venv/bin/pip install -r; Gemfile.lock -> bundle
      install; go.mod -> go mod download; Cargo.lock -> cargo fetch. It skips a step when the
      lockfile hash matches the one recorded in .git/warpdrive/deps-<name> and the output dir
      exists, and when the tool is missing it logs that and carries on. Config
      `install_deps` (default true) turns it off.
5. Plain dir: rsync it to the mapped path (same regenerable and size filters, same batches and
   notice as 4f); record a manifest (relpath -> size, mtime_ns).
6. Place the session on the remote.
   - claude: remote cwd = map(cwd); `warpdrive remote realpath` (mkdir -p first);
     slug = slug(realpath). Copy the session file to `<remote_dir>/projects/<slug>/<id>.jsonl`,
     and if present the sibling directory `projects/<localslug>/<id>/` (subagent
     transcripts), `file-history/<id>/`, and `projects/<localslug>/memory/` (rsync -u, newer
     wins). Mark the folder trusted in the remote account json (`projects[realpath]`
     .hasTrustDialogAccepted = true), atomically and holding `<json>.lock` (sessions
     are placed in parallel, so unlocked writes would lose entries). The lock is the one Claude
     Code takes for its own config saves: mkdir `<json>.lock`, retry while it exists (a lock
     older than 10 s is stale and removed), rmdir when done. A plain file there would block
     Claude's saves for good.
   - codex: copy the rollout to the same relative path under the remote ~/.codex/sessions,
     applying path_map to its contents when the map is not the identity.
   - Before copying, ask the remote for the sizes of what it has (`remote sizes`, as the lid gate does),
     add what it lacks to the move's total for `large_copy_mb` and the progress line, and time each copy
     for rates.json.
   - Never link `projects/<slug>` or a session folder to another: Claude Code refuses to write tool results
     under a link below `projects/` (links above it, such as the home links, are fine; checked against
     Claude Code 2.1.335 on 3 Dec).
7. Start it on the remote:
   `hc run --on <hc_machine> --bg --name wd-<id8> --outlive-parent --no-parent --cwd <remote cwd> --label warpdrive=<id> [--label herdr.space=sp<hash> --label herdr.tab=tb<hash>] warpdrive remote launch --account A --agent X --id ID [--continue]`
   `remote launch` sources ~/.config/warpdrive/env.sh, sets CLAUDE_CONFIG_DIR for non-default
   accounts (unset CLAUDE_CODE_OAUTH_TOKEN), and execs `claude --resume ID [PROMPT]` or
   `codex resume --dangerously-bypass-hook-trust ID [PROMPT]`. The flag skips the remote's own untrusted-hook review, which a headless resume cannot answer. For Codex it also marks the session's folder trusted in the remote Codex config first, so resume does not stop on the folder-trust prompt either. PROMPT (only when was_working): "warpdrive moved this session
   from <local> to <remote> while you were working. Files and git state are as you left
   them. Carry on where you left off." When a deps terminal was started, add: "Dependencies
are being installed in <machine>/<t> (`hc wait <machine>/<t>` before running tests)."
   Confirm it is alive: within 15 s `hc get <machine>/<t> --json` shows state live and the
   agent status is not error. If blocked (a trust or login dialog), report it in the failure.
8. Save the session state (owner=remote) first: the hold command typed next reads it at once.
   Only now stop the local copy: SIGTERM the local agent pid, wait up to 5 s for it to exit
   (SIGKILL after). Then type into the local terminal's shell: `hc send <t> "warpdrive hold <id>"`.
   If the local terminal's program was the agent itself (no shell), rely on `keep` (set it
   with `hc keep <t>` before step 8) so a shell replaces it.
9. Record the remote's name in each session's state. Notify "Moved N sessions to <remote>", plus
   " (<names> not ready)" when the waterfall skipped any, plus "; N folders and M files not copied (see
   warpdrive status)" when steps 3-5 left out anything the moved sessions may need: repos over
   `max_repos_per_session`, a folder over `max_plain_dir_mb`, and ignored or plain-dir files over
   `max_ignored_file_mb` or past the `max_plain_dir_mb` total. Regenerable files, nested repos and files
   deleted while listing do not count.

Failure in steps 4-7 for a session: kill the remote terminal if started, leave the local
agent running (send it nothing), set owner back to local, restore repos.json baseline for
repos synced only for it, notify with the reason. One session failing never stops the rest.
The same rollback applies when step 8 fails before the local agent is stopped (hc cannot
read or keep the terminal), when Ctrl-C arrives while repos sync or sessions start (go waits
for the steps already running, then undoes them all), and when writing state fails or Ctrl-C
arrives in step 8: every handover not yet complete (state saved and local agent stopped) is
undone and taken out of repos.json; completed ones stay. If the local agent stopped but the
hold command could not be typed, the handover stands and the user is told to run
`warpdrive hold <id>` there.
A session that go interrupted and then could not move gets a prompt typed into its pane (`hc send`):
"warpdrive could not move this session to <remote>, so it stays on <local>. Files and git state are as you
left them. Carry on where you left off." Nothing else would set it going again. It is sent only when the
local agent still runs and its terminal shows idle or done, so an agent someone has prompted since is left
alone, and not after Ctrl-C. Nor is it sent when the remote agent could not be stopped: two agents would work
on the same session. The notice then ends "so the agent here was left idle".

rsync to a remote adds `-z --compress-level=3` while the remote's rate (rates.json) is below 20 MB/s, and
never for a local-folder remote. Over a relay (about 0.6 MB/s) it copies 2-3.5 times faster; over a direct
link (61 MB/s) rsync -z is CPU-bound at about 25 MB/s, so a fast remote copies without it once a move has
measured it. Level 3 keeps about 85% of level 6's saving at twice its speed. A failed rsync names what it was
copying ("copying <source> to <destination> failed: <rsync's last line>"), never the command cut short.
An rsync that fails on the link (exit 10 socket I/O, 12 protocol stream, 30 or 35 timeout, 255 ssh) runs
once more after RSYNC_RETRY_WAIT (2 s) and the log says so; any other exit, a second failure, or no answer
within NET_TIMEOUT fails at once. Other ssh calls are not retried.

Speed matters (the lid is closing): resolve and interrupt all sessions first, then sync repos
in parallel (threads), then place and start sessions in parallel. Target under 10 s for a few
sessions on warm mirrors. go and back log one line per phase with its duration (resolve and
interrupt, each repo, each session's placement and remote start, each local stop; back: each
stop, each repo), so slow steps can be found in the log.

## hold (runs in the local pane)

Loop:
1. Load state. If owner is local: take the command lock, check again, and exec the local
   resume command for the account (`claude --resume ID [PROMPT]` with CLAUDE_CONFIG_DIR for
   non-default accounts, or `codex resume ID [PROMPT]`). PROMPT only if the remote was working
   when brought back. Deciding under the lock that back holds while it runs step 5 means
   exactly one of them starts the agent; exec releases the lock.
2. Print one line naming the session's remote ("Running on spark as spark/t9. Ctrl+ to detach.") and run
   `hc attach <remote terminal>`. The user sees and can drive the remote agent in the same pane.
   Unless `hold_shows_status` is true (or when stdin or stdout is not a terminal), attach runs on a
   pty of its own that copies bytes both ways, passes the window size on, and removes OSC 7501
   reports (`ESC ] 7501 ; state=working` ended by BEL or `ESC \`). Nothing else is changed, so
   Ctrl+\ still detaches. A lone ESC, or a start cut before `ESC ] 7501 ;`, waits up to 50 ms from when it
   arrived. Once `ESC ] 7501 ;` has arrived the proxy waits for the end however long it takes, and a
   start with no end within 1024 bytes passes through.
3. When attach returns: reload state. If owner is local, go to 1. If the remote terminal is
   finished, run back for this id, then go to 1. If the attach ended because the user
   detached, ask "b = bring back here, a = attach again, q = leave it on <remote>" (default a
   after 30 s). If the connection was lost (Mac asleep, network down), wait 3 s and go to 2.

## back: bring sessions home

For each id (`--all`: every session with owner=remote), grouped by the remote the session is on, one
remote after another in priority order. Each group checks its remote first; a remote that cannot be
reached stops only its own sessions, and the others still come back. A session on a remote that is no
longer in config fails with a message saying to add it back.

1. If the remote agent is working: `hc interrupt <machine>/<t>`, remember was_working. Wait for
   its session file to settle. Stop it: `hc kill <machine>/<t>` and wait until finished (it
   was started with --keep, so turn keep off first: `hc keep --off`).
2. Copy the session file back to `<local_dir>/projects/<local slug>/<id>.jsonl` (and the
   subagent dir, file-history, memory with newer-wins). Codex: copy back, reverse path_map.
   The temp file rsync copies into starts as the local session file (Codex: with path_map applied, as the
   remote has it), so rsync sends only what the remote added, not a 55 MB transcript each time.
3. Repos used by this session (each once): 
   a. `warpdrive remote snapshot RPATH` -> remote H2, B2, W2, I2 (same method as go 4a), stored
      under refs/warpdrive/back/{h,w,i}. Local `git fetch -q --no-tags <ssh>:<rpath> '+refs/warpdrive/back/*:refs/warpdrive/back/*'`.
   b. If W2 == baseline W and H2 == baseline H: nothing changed remotely; skip.
   c. Local snapshot now (W_now). If W_now tree == baseline W tree and local HEAD == baseline H
      (nobody touched the Mac copy): apply fast-forward:
      - HEAD: if H2 != H: if B2 == B update refs/heads/B to H2 (H2 descends from H; if not,
        still move it: the remote rewrote history and the local copy was untouched); if B2
        differs, create or move refs/heads/B2 to H2 and point HEAD at it; detached: move HEAD.
      - working tree: make every non-ignored path equal W2: delete paths present in W but not
        in W2, write paths from W2 (via `git read-tree -u --reset W2` or an equivalent that
        provably handles untracked files), never touch ignored files.
      - index = I2 (`git read-tree I2`), then `git update-index -q --refresh`.
      - Verify: a fresh local snapshot tree equals W2's tree. If not, stop and report.
      - new baseline = {H2, B2, W2, I2}.
   d. Else (the Mac copy changed meanwhile): do not touch the working tree. Create branch
      `warpdrive/<id8>` (suffix -2, -3 if taken) pointing at W2 and notify:
      "the copy here changed while away; remote work is on branch warpdrive/<id8>". Baseline stays.
   e. Ignored, non-regenerable files: for each file in the manifest (or new on the remote,
      same filters) that the remote changed: if the local file is unchanged since the
      manifest, copy it into place; else write it beside as `<name>.warpdrive-<id8>` (or -2, -3
      if taken: an earlier copy may hold edits) and report the name used.
   f. repo owner = local unless another remote-owned session still uses it.
   A repo that another remote-owned session not stopped in this run also uses is not returned
   (that agent may be editing it): the session comes back, the repo stays remote with that
   session, and back says so.
4. Plain dirs: for each file the remote changed since the manifest: if the local file is
   unchanged since the manifest, copy it into place; else write it beside as
   `<name>.warpdrive-<id8>` (or -2, -3 if taken) and report. Never delete local files in v1
   (log remote deletions).
5. owner=local, returned_at. If the local terminal is gone, start the agent in a new local
   terminal with `hc run --bg --outlive-parent --no-parent --cwd <cwd> ...`. Otherwise the
   hold loop in that pane resumes it.

## move: between terminal apps on this Mac

`move --to APP` stops a session's agent in one app and resumes it in another. No files move. The rule is that two
agents never run one session, and a session is never left without a way back. For each session, under the lock:

1. Resolve it, and refuse if it is away, blocked, running a background command (Claude's `sessions/<pid>.json` says
   `shell`), running this command, or a Codex session with another Codex terminal in its folder or started on another
   session than the one found. `busy` in Claude's file also counts as working, because cmux without its hooks calls
   every agent idle.
2. Save `moving: {pid, started}`, the old agent's process, in the session's state.
3. Open a terminal in the new app with `warpdrive hold ID --moved`, by the running script's own path. It checks that
   the agent program and the folder exist, writes its hold file and waits for the lock. No hold file within 15 s: undo.
4. Resolve again, as the agent may have started a turn or changed session meanwhile. Interrupt a working Claude, let
   its file settle, check it again (mid-turn, Claude says `busy` even with a background command) and save a prompt to
   carry on. Codex runs turns and commands in its daemon, where they outlive the terminal, and a resume joins them
   again: no interrupt, no prompt. A Codex that holds its session file open itself (`--no-daemon`, or before 0.177)
   is treated as Claude is.
5. `before_stop`, save `moving.stopping`, stop the agent, `after_stop`, save the new `harness` and `local_terminal`.
6. Release the lock. The waiting hold takes it, drops `moving` and execs the resume. move then checks that the
   process lasts 3 s.

Undo, before the agent is sent a signal, drops `moving` and tells an interrupted agent to carry on. A `hold --moved`
that finds no `moving` gives up, so a late terminal starts nothing. After the signal `moving` stays until a hold takes
it. Any hold that finds the old process still there gives up (after 10 s if move was stopping it), so a move that dies
half way leaves either the old agent or `warpdrive hold ID`, never two agents.

`before_stop` and `after_stop` keep the old app from starting the agent again. Herdr can resume a kept terminal whose own
program was ended by a signal, so keep goes off first. cmux keeps a resume command for each agent and runs it when
cmux next opens. Claude's exit hook clears it but Codex's stays, so warpdrive clears it. Rex resumes nothing unless
you install its agent hook.

## Checkpoints

A remote lost before a bring-back (the machine dies or is wiped) would take with it any work done while
away. A checkpoint is a safety net: it pushes that work to the repo's own GitHub origin, where the Mac
can fetch it back.

When `checkpoint_every` is more than 0, go starts a loop on the remote once the agent is up, in its own
terminal `wd-ckpt-<id8>` with `--outlive-parent --no-parent` so it survives the Mac sleeping. Every
`checkpoint_every` minutes the loop runs `warpdrive remote checkpoint --id <id> <remote repo paths>`.
For each repo whose `origin` is on github.com, that pushes `git stash create` — a commit of the tracked,
uncommitted changes — or `HEAD` when the tree is clean, force, to `refs/warpdrive/checkpoints/<id>`.
Before each push the remote asks GitHub for the repo without logging in, and pushes only if GitHub refuses (401 or
404). A public repo, or one it could not check, is logged and skipped, unless `checkpoint_public_repos` is true.
Tracked files only, never untracked or ignored ones. A repo with no GitHub origin, or any push that
fails, is logged and stepped over so the rest still checkpoint. The agent's own gh credentials on the
remote authenticate the push.

The ref lives under `refs/warpdrive/`, so it never shows up as a branch, a pull request or a CI build.
Each session id has one such ref; each checkpoint and each later handover overwrites it.

back stops the loop (it kills `wd-ckpt-<id8>` along with the agent). It leaves the ref in place — the
next handover overwrites it, and it is hidden and bounded. To recover from one by hand:
`git fetch origin '+refs/warpdrive/checkpoints/<id>:refs/warpdrive/recovered'`, then inspect that ref.

## lid

`warpdrive lid closed [--external-display]`: if an external display is attached and
handover_with_external_display is false, do nothing (clamshell desk use). The app passes
--external-display only when the angle says the lid closed, never from its will-sleep handler: a Mac
going to sleep keeps nothing running whatever displays are attached (on battery, for one). A close
the display rule declined does not count as handled, so a sleep after it still hands over. Else `go --all --trigger lid`
limited to terminals whose status is in `lid_states` (default working and blocked): idle sessions
lose nothing by staying, and each one moved costs memory on the remote.
Record the lid state in state dir. While the lid trigger is paused (`warpdrive pause`, undone by
`warpdrive resume`), `lid closed` and `lid open` record the state, say they are paused and do
nothing else.

## list and history (for the menu bar app)

`warpdrive list --json` prints
`{remote: {name, hc_machine}, remotes: [{name, hc_machine}], lid: {paused, state: open|closed|unknown}, away: [...], here: [...], hc_error, harness}`.
`harness` is the config's; each `away` entry has its own, the one it went with. `remotes` is every remote in priority order; `remote` is the first, for apps from 0.3.0.
`away` has one entry per remote-owned session: id, harness, agent, account, space, tab, local_terminal,
remote_terminal, remote_status (the remote terminal's status in `hc ls`, or null when it is not
live), handed_at, trigger, cwd, remote (the name of the remote it is on), not_copied (the local paths
it left behind, as in the session file; an empty list when none). `here` has one entry per terminal `go --all` would pick, before
the lid_states filter: space, tab, terminal, agent, status, cwd. The app calls it often, so it
makes one `hc ls` call and reads state files: no ssh and no `hc get` per terminal.
If `hc ls` fails, `hc_error` holds the reason (null otherwise), `here` is empty and `away` still
lists every remote-owned session from the state files, with `remote_status` null. A session file
that cannot be read is logged and left out; `go` and `back` still stop on it.

The space comes from `hc ls`'s "where" (`space / tab`), split at the first ` / `. `hc ls` has
no space IDs, so a space whose name contains ` / ` is not supported: it reads as the space named
by its first part.

`warpdrive history --json [--limit N]` (default 50) prints the newest N lines of events.jsonl,
newest first. A line cut short by a crash, or one that is not a JSON object, is skipped.
`warpdrive lid open`: if return_on_open, `back --all --trigger lid` for sessions handed over by
the lid trigger (manual handovers stay remote until brought back by hand), from every remote that has
any. First it waits up to 45 s (wall clock, for all remotes at once) for each of those remotes to
answer, since a Mac just opened may still be rejoining Wi-Fi and Tailscale; each try gets only the
time left. A remote that ssh reaches but whose warpdrive fails counts as reachable, so back's version
check can repair it. Sessions on remotes that answered come back; those on a remote that never answers
are not touched, and the command exits 3 while any such remote is left; the app runs `lid open` again
every 60 s, up to 15 times, while the lid stays open. Such a run records those remotes as `down` in
lid.json, and a `lid open` that follows another `lid open` (the app's retry) only brings sessions
back from them: a session whose back failed on a remote that answered waits for the next real lid
open, as in 0.3.0. A remote removed from config is reported, not retried.

The app never starts a lid command once the Mac has agreed to sleep (until it wakes, or 30 s if the
sleep is called off): a command started then hangs mid-way until the next wake. An "open" still
waiting when the Mac goes to sleep is dropped, and runs after the wake only if the sensor then reads
the lid as open.

## WarpDrive app (Swift, macOS)

A menu bar app, `app/WarpDrive.swift` (single file, AppKit, no Xcode project). `app/build.sh`
compiles it with `swiftc -O` into `build/WarpDrive.app` (`LSUIElement` true, so no Dock icon;
bundle id `dev.warpdrive.app`). `install.sh` builds it before it touches anything, so a failed build
changes nothing, then swaps it into `~/Applications/WarpDrive.app` with two renames (no moment without
an app there), installs the CLI, and loads `~/Library/LaunchAgents/dev.warpdrive.app.plist` (RunAtLoad, KeepAlive only after a crash, PATH including
~/.local/bin and /opt/homebrew/bin, log ~/Library/Logs/warpdrive.log). It replaces lidwatch;
install.sh removes the old `dev.warpdrive.lidwatch` agent and binary. The app holds no state:
it runs the `warpdrive` CLI and shows what the CLI says. `app/build.sh` reads the bundle version (`CFBundleShortVersionString`, `CFBundleVersion`) from `VERSION` in the `warpdrive` script. "Quit WarpDrive" stops the app, and so
lid watching, until the next login (launchd restarts it only after a crash). Quit is disabled
while an action runs, because the app would lose track of it.

### Lid watching (everything lidwatch did)

- Polls the lid angle at 10 Hz. Arms above 60 degrees. Fires "closed" when the angle stays
  below 45 degrees for 400 ms; fires "open" when it stays above 60 degrees for 1 s after a
  closed event. Runs `warpdrive lid closed|open [--external-display]` as a child process
  (never two at once; queue the latest).
- External display: any active display that is not built in (CGGetActiveDisplayList,
  CGDisplayIsBuiltin).
- Sleep fallback: IORegisterForSystemPower. On kIOMessageCanSystemSleep (0xe0000270) allow.
  On kIOMessageSystemWillSleep (0xe0000280): if no "closed" handover ran since the last open,
  run `warpdrive lid closed` and wait for it (max 28 s, `LID_HOLD` in warpdrive, which must match; Apple allows about 30 s, and a handover
  mid-task took about 5 s, measured on one Mac to a DGX Spark over Tailscale) before IOAllowPowerChange. A running menu action
  holds warpdrive's lock, so the wait covers it too, within the same 28 s. No alert opens
  during the wait: a modal alert would keep sleep waiting until someone clicked OK, so alerts
  wait until it ends.
- The angle timer and the 15 s refresh run in the common run loop modes, so they keep running
  while the menu or an alert is open.
- Macs without the sensor: log it once and rely on the sleep fallback.
- Options: `--print` prints the angle and exits (for doctor and testing); `--dry-run` logs the
  commands instead of running them, menu actions included; `--warpdrive PATH` names the CLI (default: `warpdrive` on PATH).

### Menu

The status item shows an SF Symbol (`bolt.horizontal.circle`; `arrow.triangle.2.circlepath.circle`
while an action or lid command runs) and, beside it, the number of sessions away when it is above 0. The app
runs `warpdrive list --json` when the menu opens and every 15 s, and `warpdrive history --json
--limit 15` with it, never two at once. If `list` fails, the header shows its last stderr line; the
menu does not alert. If only `hc` fails, a second header line says so and the away list still
shows. New data that arrives while the menu is open waits until it closes: rebuilding an open
menu would close the submenu under the pointer.

```
<remote>, <remote>...: N away · lid trigger on|off
Away on <remote>                              one section per remote with sessions on it
  <space> / <tab>  <status> · <time away>  >  Bring back | Show in <app>
                    (with not_copied: "· N not copied" ends the title, and the submenu adds one greyed line per path)
                    (no space: the local terminal, or the first 8 characters of the id)
  Bring all back                              (disabled when none)
On this Mac
  <space> >  Move whole space | <tab> (<status>) ...   one item per agent terminal
Recent >      last 15 history lines under day headings (Today, Yesterday, 1st Dec, 28th Nov 2025),
              e.g. "13:02 handed over api / auth"; an event over 60 characters is cut short, full text on hover
Lid trigger   checkmark; click to pause or resume
Sync config to <remote>, <remote>... | Run doctor (output in an alert) | Open config | Open log | Quit WarpDrive
```

Away sections follow the order of `remotes`, then any remote named by a session but no longer in
config. With nothing away there is one "Away on <every remote>" header and "Nothing away". With one
remote the menu is the same as in 0.3.0. With several, each space submenu offers "Move whole space
to <remote>" per remote, and each terminal is a submenu of "Move to <remote>" items (`go --to=NAME`).
There is no "move to whichever is ready" item: a click picks a machine, and the lid does the
waterfall.

"Open config" opens `~/.config/warpdrive/config.json` in the default text editor (`open -t`), or says to run `warpdrive init --remote HOST` when there is none; warpdrive reads the file on every run, so an edit applies from the next move.
"Open log" opens the file the app's stdout goes to (install.sh: `~/Library/Logs/warpdrive.log`; brew services: Homebrew's `var/log/warpdrive.log`), or `~/Library/Logs/warpdrive.log` when stdout is not a file.

Actions run asynchronously, one at a time; while one runs the menu header says so and every
action that would start another is disabled. While an action or lid command runs, the app reads
`~/.local/state/warpdrive/progress.json` every 0.3 s and shows its lines as headers at the end of the
header block, changing them in place so an open menu stays open. It ignores the file when its `pid`
is no longer running. A non-zero exit shows the last 8 lines of output
in an alert, stdout then stderr: warpdrive gives most failure reasons on stdout. "Show in <app>" runs `warpdrive show ID`, beside whatever else runs, and alerts only when that fails.

Commands the app runs: `back ID`, `back --all`, `go [--to=NAME] TERMINAL...`, `go [--to=NAME] --space=NAME`, `sync-config`, `doctor`,
`pause`, `resume`, `show ID`, `list --json`, `history --json --limit N`.

### What the app reads

From `warpdrive list --json`: the names in `remotes` (or `remote.name` from an older CLI); `lid.paused` (the lid trigger is on when false); each
`away` entry's `id`, `harness` (Herdr when missing, as at the top level), `space`, `tab`, `local_terminal`, `remote_status`, `remote` (the first remote when missing) and `handed_at` (time away is now minus
`handed_at`) and `not_copied` (absent from an older CLI: nothing shown); and the `here` list of agent terminals (`space`, `tab`, `terminal`, `status`),
which the app groups by `space`. From `warpdrive history --json --limit 15`: `at`, `event`, `space`,
`tab`. Any of `space` and `tab` may be null. Menu actions run `back ID`, `back --all`, `go [--to=NAME] TERMINAL`,
`go [--to=NAME] --space=NAME` (one argument, so a name that starts with `-` works; not offered for terminals with no space), `sync-config`, `doctor`, `pause`
and `resume`.

### Updates

The app runs `warpdrive update --check --json` 60 seconds after launch and every 24 hours, and from "Check for updates" (which also shows an alert with the result). The output is `{"current", "latest", "update_available", "how"}`, with `how` one of `self`, `brew` or `git`. When an update is available the menu starts with "Update available: vX.Y.Z". If `how` is `self`, an "Update to vX.Y.Z" item runs `warpdrive update --yes`; if it is `brew` or `git`, the item ("Update with Homebrew", "Update with git") shows an alert with the command to run (`brew upgrade warpdrive`, `git pull`) and runs nothing. A failed automatic check goes to the log only.

After `update --yes` succeeds and its output says `updated warpdrive`, the app exits with status 75. An
exit 0 without that line means nothing was installed (a stale menu item): the app shows "Nothing to
update", clears the update item and keeps running. The running process is still the old binary. launchd (`KeepAlive` with `SuccessfulExit` false) restarts a job that exits non-zero, so the new binary starts. A clean exit 0 would not restart it. If the update fails, the app shows the last lines of output and carries on.

### Testing

`WarpDrive --dump-menu [--json-file PATH] [--now TIME]` prints the menu as indented text and exits. With
`--json-file` it reads `{"list": ..., "history": ..., "update": ..., "busy": ..., "progress": ...}` (`update` is optional, shaped like `update --check --json`; `busy`, optional, is the label of a running action and `progress` is shaped like the progress file) (see `app/fixtures/`); without, it runs
`warpdrive`. `--now` fixes the clock (for example `2026-11-30T13:30:00+0000`) so the time away is the same on every run. In the dump, `>` marks a submenu, `[x]` a checkmark, `---` a separator, `#` a
non-clickable line, and `->` the command a click runs. Clicking in the real menu bar is not tested.

## Linux lid watcher

A preview: it has run in a container with systemd 257 and a made-up lid, not on a real laptop.

`linux/lidwatch.py` is the Linux half of what the app does with the lid. There is no menu. `linux/install.sh` copies it to
`~/.local/share/warpdrive/lidwatch.py` and starts it as the systemd user service `warpdrive.service`.

- It holds logind's `block` lock on `handle-lid-switch`, by running `systemd-inhibit` as a child that ends when its stdin
  closes. So the lock goes when the watcher crashes, stops or is removed. `WatchdogSec` kills a watcher that hangs for
  60 s.
- It reads `LidClosed` and the `HandleLidSwitch*` settings with one `busctl get-property` every 2 s (about 3 ms of CPU).
  logind 257 signals a change of `LidClosed`, but older versions may not.
- On close it runs `warpdrive lid closed`. When that ends, or after 28 s (`LID_HOLD`), it lets go of the lock. logind then
  looks at the lid again and does what the user set. The watcher never puts the machine to sleep, and does not take the
  lock again until the lid opens, because holding it would keep a shut laptop awake.
- On open it takes the lock again and runs `warpdrive lid open`, with the app's retries (exit 3, every 60 s, 15 times).
- One command at a time; the newest request replaces a waiting one. None starts while logind says `PreparingForSleep`.
  Each runs through `systemd-run --user`, so it sees an ssh agent that started after the watcher, and a restart of the
  watcher does not cut it short.
- logind counts an external display as docked. Docked, and set to stay awake, the watcher passes `--external-display` and
  keeps the lock while the lid is shut, so an undock can still hand over before the machine sleeps.
- From its source, GNOME takes its own lid lock for 8 s after a monitor comes or goes. So when someone else holds the lid
  lock, the watcher keeps its own and looks again for up to 10 s, then moves if the other lock has gone. That wait counts
  towards the 28 s, and `--waited` tells `lid closed` how much has gone. Not tried on a real GNOME desktop.
- A desktop that locks the screen as the machine suspends does so only after the watcher lets go, so a shut laptop can
  stay unlocked for up to 28 s.
- With `HandleLidSwitch=lock` it takes no lock: logind locks the screen only at the moment the lid shuts, so holding the
  lid would leave the screen unlocked. Nothing sleeps then, so there is nothing to hold off.
- Started with the lid shut, it moves nothing until the lid opens or an undock.
- When someone else still holds the lid lock after that (a desktop that suspends by itself), or logind refuses it to us,
  a close moves nothing: the machine is already going to sleep, and a move cut off half way is worse than none. polkit
  gives the lock to a user with a session at the machine, active or not, and refuses one with only an ssh session or
  none. The watcher asks again every 30 s.
- If logind does not answer for 10 s it lets go. A restart of logind keeps the lock.
- A sleep with no lid close hands nothing over. A `delay` lock lasts 5 s by default (`InhibitDelayMaxSec`), and network
  managers may take the link down in that time.

`lidwatch.py --check` prints what `doctor` reports as JSON, `[[good, what, fix], ...]`.

## Windows lid helper (for WSL)

A preview: no real laptop has run it yet. Windows owns the lid, and gives programs about 2 s before sleep
([PBT_APMSUSPEND](https://learn.microsoft.com/en-us/windows/win32/power/pbt-apmsuspend)), so nothing inside WSL can hold
a lid close for a move. `windows/` has a helper that runs in Windows. There is no tray menu.

- `LidMachine.cs`: what to do and when. No Windows calls, so `tests/LidMachineTest.cs` runs it anywhere.
- `WarpDriveLid.cs`: a hidden window that hears the lid, the lid setting, `wsl.exe`, and the ways to sleep.
- `helper.ps1`: build, start, stop, status, notification and removal, run from WSL through `powershell.exe`.
- `install.sh` asks and runs `helper.ps1`. `lid.sh` stays in WSL: it runs `warpdrive` through the login shell,
  for its PATH and ssh agent.

Windows PowerShell 5.1 builds it at install with `Add-Type`, which uses the C# 5 compiler that comes with Windows. So
there is no toolchain to install, and a windowed program has no console to flash up, which a PowerShell script would.

Lid events come from `GUID_LIDSWITCH_STATE_CHANGE`, which reports the current state first. On a close:

1. Run `wsl.exe -d DISTRO -u USER --exec /bin/sh lid.sh lid closed`. Add `--external-display` only when one is active
   and the user's lid setting is "do nothing": with any other setting the machine sleeps, so nothing can stay.
2. When that ends, or 28 s after the close (`Hold`; `LID_HOLD` in warpdrive must match), do what the user's setting for
   the power source in use says. An opened lid calls it off.
3. Still awake a minute later: try again, every minute while the lid is shut, and hibernate from the third try on.

If the power cable goes while the lid is shut and the user's battery setting is not "do nothing", that counts as a new
close: the setting for mains may have left the laptop awake. The helper looks every 10 s.

`SetSuspendState` sleeps an S3 machine. Modern Standby machines refuse it with error 50 and go to standby when the
display turns off, so there the helper turns the display off (`SC_MONITORPOWER`). A dark display is no proof of standby,
as shutting the lid may darken it. So on battery only a gap in the helper's own ticks counts as sleep, because Windows
[freezes programs in standby](https://learn.microsoft.com/en-us/windows-hardware/design/device-experiences/prepare-software-for-modern-standby);
plugged in, where that can take longer, a dark display is enough. On an open it runs `lid open`, and retries on exit 3
as the app does. Only one lid command runs at a time, and none starts within 30 s of going to sleep.
A sleep with no lid close moves nothing, because 2 s is too short.

The lid setting is the dangerous part: "do nothing" with no helper is a laptop awake in a bag.

- The helper changes it only after Windows has reported a lid, and only if the user may suspend the machine and no group
  policy sets it. It first writes the user's values, plugged in and on battery, through to the disk
  (`%LOCALAPPDATA%\warpdrive\lid-action.txt`).
- It restores them on stop, sign-out, shutdown, uninstall and an error, but never over a newer choice. Windows then does
  nothing about a lid that is already shut, so a helper that stops part way through a close hibernates the laptop, or
  sleeps it, as it goes. An update does the same.
- Every 10 s it checks. If the power plan changed, it restores the old plan and takes the new one, so only one plan is
  ever changed. If the user picked something else in Windows, that becomes the value to restore.
- A scheduled task starts it every minute, ignored while it runs. That is both the start at sign-in and the restart after
  a crash. A helper that finds the values or a `lid-closed` file left behind, and the lid shut with no external display,
  finishes that close: it moves the sessions and sleeps.
- What is left: up to a minute after a crash, a helper that cannot start again, one that hangs, and the time between a
  power cut and the next sign-in. The lid does nothing then.

`WARPDRIVE_NO_RELOAD=1` builds the new program beside the running one, which Windows lets us rename but not replace.
If that fails, install.sh warns and exits 0, so `warpdrive update` still updates the remotes. The old helper stays.
Before a release, check on a real Modern Standby laptop, on battery, that a shut lid leads to standby.

## Herdr mod

`herdr/warpdrive/` (`main.js`, `mod.json`) is a mod for the Herdr app (herdr-app 0.1.18): a dialog that
moves the agents in one Herdr space or tab, or brings them back. Its `mod.json` adds a command palette
entry that runs `mod.open {name: "warpdrive"}`, and asks for a 440 by 380 dialog.

- What it acts on: props `{space, tab}` (Herdr ids, as a right-click menu passes them), else
  `focused()`'s space and tab. With `space` and no `tab` it acts on the space only.
- It runs warpdrive by absolute path, the first executable of `~/.local/bin/warpdrive`,
  `/opt/homebrew/bin/warpdrive` and `/usr/local/bin/warpdrive`, because the app's PATH may not have it.
- `warpdrive list --json` once when it opens and after each action. It matches terminals, not names:
  Herdr's `panes()` say which terminals are in the space or tab; `here` entries among them can move,
  and `away` entries whose `local_terminal` or `remote_terminal` is among them can come back (a
  remote space holds the remote terminals). Herdr and hc name an unnamed tab differently ("2" and
  "tab 2"), so names would not match.
- Actions, for each remote: "Move whole space to R" runs `go --to=R` with the space's agent terminals,
  not `go --space`, which matches hc's space name, and two Herdr spaces can share a name (an unnamed
  space takes its first terminal's folder name); "Move this tab to R" runs `go --to=R` with the tab's
  terminals, shown only when the tab has fewer agents than the space.
  "Bring back this tab" and "Bring back whole space" run `back` with those session ids.
- While a command runs it reads `~/.local/state/warpdrive/progress.json` every 500 ms and shows its
  lines, as the menu bar app does. A failed command shows its stdout and stderr; the timeout is
  10 minutes, Herdr's most.

`warpdrive herdr-mod install` copies `main.js` and `mod.json` to `mods/warpdrive/` under
`$HERDR_APP_HOME` or `~/.config/herdr-app`, each through a hidden temp file and a rename (Herdr
reloads on every save and skips hidden files), then runs `herdr-app check` on it when `herdr-app` is
on PATH; a failed check exits 1. It refuses when the app folder does not exist, and refuses to replace
or remove a `mods/warpdrive/` whose `main.js` does not start with `// warpdrive's Herdr mod`. It
never changes layouts or other mods. `uninstall` removes the folder. It finds the files beside the
script (`herdr/warpdrive/`: a checkout or an unpacked tarball), else in `../share/warpdrive/herdr/warpdrive/`
from the script's real path (install.sh puts them in `~/.local/share/warpdrive/herdr/`, the formula in
the keg's `share/warpdrive/herdr/`). doctor warns when an installed mod differs from those files.

Herdr has no menu extension point: a mod cannot add items to another mod's menu. [docs/herdr-right-click.md](docs/herdr-right-click.md)
explains how to add them through your own clones of Herdr's mods, and gives a prompt for a coding agent.

## setup-remote (idempotent)

Runs for every remote, or the one `--remote NAME` names. With several, a failure on one is
reported and the others still run; the exit code is 1 if any failed.

1. Install this script on the remote as ~/.local/bin/warpdrive: scp to ~/.local/bin/.warpdrive.new,
   then chmod and `mv -f` over the old one. scp writes in place, so copying straight over it would
   leave a broken script if the copy were cut off.
2. If path_map is the identity for the home: check the mapped home exists and is writable (if
   not, print the one sudo command the user must run); create mapped src dirs; create
   symlinks home_links -> remote home equivalents (never replace a real directory).
3. Write ~/.config/warpdrive/shell.sh and source it from ~/.bashrc and ~/.zshrc (marker line,
   added once). It defines, per account that is not the default, an alias like the local
   one (`claude-personal` = `env -u CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CONFIG_DIR=~/.claude-personal claude`),
   `claude-token` (reads ~/.config/warpdrive/tokens/<account>, 0600) and
   `<alias>-bg`, and sources ~/.config/warpdrive/env.sh.
4. env.sh (0600): exports of env_vars read from the local login shell.
5. Tokens: each account's keychain_token copied from the local Keychain
   (`security find-generic-password -s NAME -w`) to the remote tokens dir (0600).

## sync-config

Runs for every remote, or the one `--remote NAME` names, as setup-remote does. First refresh the
remote's copy of warpdrive. Then, per account, local_dir -> remote_dir with
rsync: top-level *.md, settings.json, settings.local.json, statusline scripts (any top-level
*.sh), hooks/, skills/, commands/, agents/, output-styles/, and projects/*/memory/ (newer
wins, in both directions). Symlinks that point inside an account dir stay links when path_map
is the identity; symlinks that point elsewhere (a repo checkout, ~/.agents) are copied as what
they point at; dangling ones are skipped with a message. When the map is not the identity,
only relative links that stay inside the copied dir stay links; every other link is copied
as what it points at. Apply path_map to settings.json when the map is not the identity
(also when it is reached through a link). Memory files brought back must be regular files on
the remote and land under no symlinked directory here; they are written atomically and never
through a link.
Plugins: the remote keeps its own plugin lists (copying ours would pin it to our versions). It
adds the marketplaces our enabled plugins come from (github, git or url sources as they are; a
local-folder marketplace is copied to ~/.local/share/warpdrive/marketplaces/<name> first) and
runs `claude plugin install` for each one it lacks.
Account json merge (remote side, atomic, keeps the remote's oauthAccount, userID and other
keys): mcpServers <- local; for each local projects[path] under a mapped prefix, set
projects[map(path)] fields hasTrustDialogAccepted, mcpServers, enabledMcpjsonServers,
disabledMcpjsonServers, allowedTools from local; and consents and preferences the person gave
once (boolean keys like codeModeCaveatsAcceptedV1, hasCompletedOnboarding, *Dismissed, *Seen,
plus autoModeEnvSetup, workflowSizeGuideline, showSpinnerTree, autoUpdates), so a resumed
session does not stop at a first-run dialog. Caches, ids and counters stay as they are.
Codex: ~/.codex/config.toml, AGENTS.md, prompts/, skills/ (never auth.json, sessions,
logs, *.sqlite).
Then `doctor` lists programs referenced by hooks, statusLine and mcpServers commands that the
remote lacks.

## update

`warpdrive update [--check] [--json] [--yes] [--no-launch-check]` updates warpdrive from its GitHub releases.

1. Read `https://api.github.com/repos/beastawakens/warpdrive/releases/latest` (10 s timeout,
   no token). Drafts, pre-releases and tags that are not strict `vX.Y.Z` count as no release.
   `WARPDRIVE_RELEASES_URL` replaces that URL; it is for tests only.
2. Work out how this copy was installed, from the real path of the script: `brew` (under a
   Homebrew Cellar or prefix), `git` (its folder holds `.git`) or `self` (install.sh or the
   curl installer).
3. `--check` stops here and reports `{current, latest, update_available, how}` (JSON with
   `--json`). `update_available` is true only when latest is strictly newer by semver, so
   update never downgrades. A local `VERSION` that is not strict X.Y.Z (a hand-made build)
   counts as older than any release.
4. With an update available: `brew` says to run `brew upgrade warpdrive` and `git` says to
   `git pull`; both exit 1 and change nothing. `self` asks first unless `--yes` is given (with no
   terminal to ask, it exits 1 and says to add `--yes`).
5. Without the command lock, so a lid close never waits behind it: download the release's
   `warpdrive-X.Y.Z.tar.gz` and `SHA256SUMS` assets and refuse unless the tarball's sha256
   matches its entry. Extract to a temp dir, refusing any entry that is not a plain file or
   folder under `warpdrive-X.Y.Z/`. Run the new script's `--version` with this Python and refuse
   unless it prints X.Y.Z: a script that cannot start here would break every command, update
   included. Build the app there with its `app/build.sh`; a failed build installs nothing.
6. Under the command lock, so never mid-handover: run its `install.sh --no-build` with
   `WARPDRIVE_NO_RELOAD=1`, which installs the script and the built app bundle and makes no
   launchctl call, because the app may be the one running the update. Then install the new
   script on every remote at once (as setup-remote step 1), so one that cannot be reached holds
   the lock about 5 s, not 5 s each. For each that fails, say so and carry on: go and back push
   it before they use that remote.
7. Still under the lock, restart the app: the app sets `WARPDRIVE_FROM_APP=1` when it runs
   `update --yes`, and restarts itself after its own update (exit 75, above). Without that
   variable (an update from a terminal), when `launchctl print gui/UID/dev.warpdrive.app` finds
   the job, run `launchctl kickstart -k` on it, so the old app does not keep running. On Linux, run `systemctl --user
   try-restart warpdrive.service`. In WSL, restart the Windows lid helper, if it is installed.
8. Print `updated warpdrive X to Y`.
9. Unless `--no-launch-check` is given or the app ran the update, run the launch check on each remote
   step 6 updated: `doctor --launch --remote NAME` with this Python and the new script from the temp
   dir, since this process is still the old code and the probe must match the remote's new copy.
   Without the lock, so a lid close need not wait. Print its lines. When it exits non-zero or does not
   finish in 10 minutes, print a line that says the update is installed and to run
   `warpdrive doctor --launch --remote NAME` once fixed; update still exits 0. The app's update skips
   it: the app throws the output away on success, and a lid close waits while the app's update runs.
   The next plain doctor runs it instead, because warpdrive's version changed (doctor, below).

## doctor

For every remote, or the one `--remote NAME` names (config and hc once, then a `== name` block per
remote when there are several, then the Mac's own checks once).
Checks and prints a fix for each failure: config valid; hc present, machine connected; ssh
works non-interactively; remote warpdrive version equals local; mapped home writable;
remote claude/codex versions vs local (warn on skew); each remote account logged in
(`claude auth status` with CLAUDE_CONFIG_DIR) and which email; lid sensor readable;
launchd agent loaded (on Linux: a lid switch exists, the lid watcher runs and holds the lid lock, and nothing else
handles the lid; in WSL: the Windows lid helper is installed, runs and holds the lid setting); missing remote programs;
an installed Herdr mod that differs from this script's (a warning).
Plain doctor runs the launch check below on a remote whose warpdrive matches when there has been no clean
check yet, or when the remote's claude or codex version or this warpdrive's version differs from the last
clean check in `launch.json`; new start-up prompts come with new versions, and Claude Code updates itself.
Otherwise it prints a one-line note with the time the check last passed. A clean check (no FAIL line from it)
records the versions; a failed one removes the record, so the next doctor checks again.

`doctor --launch` also starts each agent in `agents` that is installed on a remote whose warpdrive
matches this one, the way a move does (go step 7), and reports "starts cleanly" or why not, with the
screen. It runs `warpdrive remote launch` with no `--id`, so `claude` or
`codex --dangerously-bypass-hook-trust` starts a fresh session, in one fixed folder,
`~/.local/state/warpdrive/probe` on the remote, which it pre-trusts like a move: Claude's trust dialog
in the first account's json, Codex's folder trust in its config.toml. Claude uses the first account. It
waits for the agent exactly as a move does, sends no prompt (no tokens used), and always kills and removes
the terminal, also on failure or Ctrl-C. It opens a terminal on the remote for a few seconds, so plain
doctor runs it only when a version changed; it catches a new start-up prompt before a real move rolls back
on it.

## Terminal harness

All terminal work goes through one `Harness` object, passed down as `hc`. `harness(cfg)` builds the one the
config's `harness` key names: `HerdrHarness` (`"herdr"`, the default), `CmuxHarness` (`"cmux"`) or `RexHarness` (`"rex"`). Only the
harness runs its programs and reads terminal addresses; the one rule the rest of the code knows is that a remote
address has a slash and a local one has none. Tests put a fake in its place: `FakeHc` (a `HerdrHarness` with `hc`
faked) or `FakeCmux` or `FakeRex` (a `CmuxHarness` or `RexHarness` with its command runner faked, and a real tmux).

A harness provides what `Harness` lists:

- terminals: `get`, `ls`, `run(cmd, machine, name, cwd, labels, space)` (returns the new address), `interrupt`,
  `send` and `read`
- what go, back and hold want done, not how: `leave_shell(t, pid)` (leave a shell in the local pane once the agent
  goes), `close(t)` (close a remote terminal for good) and `attach(t)` (show the remote terminal in this pane until
  it ends or the user detaches)
- `show(s)`: bring the harness's app to the front with away session s in it. Herdr focuses the remote terminal; cmux
  and Rex the local pane `hold` runs in, because the remote's tmux session has none of its own
- `may_run(t)`: whether a `run` that raised may have started t all the same, so go's rollback must stop it or leave
  the local agent idle
- words for messages: `cli`, `detach_keys`, `close_hint(t)` and `wait_hint(t)` (the command an agent runs to wait
  for a dependency install)
- addresses: `is_local(t)`; `machine_for(remote)`, the machine `run` takes for a config remote
- machines: `machines()`, with the states pick_remote skips on (`needs_login`, `unreachable`)
- placing: `split_where` (space and tab from an `ls` record), `place` (kept in the session's
  `herdr_place` field), `place_labels` and `name_place`
- move: `before_stop(s)` and `after_stop(s)` (keep this app from starting a stopped agent again), `labels_in(space)` (labels
  that put a new local terminal in a space; only Herdr needs them) and `name_here` (name the new tab and space)
- doctor: `check_installed`, `check_machine` and `check_app`

`get` and `ls` return Herdr's records. The `Harness` docstring lists the keys warpdrive reads, and every harness
returns them with the same meanings. Two matter most. `status` (`app` and `state`) is the harness's reading of the
agent: wait_started, resolve, carry_on, stop_remote, `go --all` and the lid states decide on it. `name` and
`labels` mark warpdrive's own terminals: `run` sets the name `wd-<id8>` and the label `warpdrive=<session id>`,
and `is_ours` checks both before back or hold touch a remote terminal.

go saves the harness in the session (`harness`; state without it is Herdr's). back and hold use that one for the
session's terminals, whatever the config names by then: another harness would not find the remote terminal and would
take a running agent for gone. A new local terminal opens in the config's harness.

### Herdr

`HerdrHarness` runs `hc` and `herdr-app`. Remote addresses are `machine/tN`, the machine being the remote's
`hc_machine`. Herdr's agents report their own state (OSC 7501), so `status` comes straight from `hc get`.
`leave_shell` is `hc keep` when the agent is the terminal's own program, and `close` is keep off, kill, wait, rm.

### cmux, with tmux on the remotes

`CmuxHarness` drives cmux on the Mac and tmux on the remotes. Its remote half, `TmuxTerminals`, is a class of its own,
and `LocalAppHarness` holds what it shares with `RexHarness`: which calls go to the app and which to tmux.

Local terminals are cmux terminal surfaces, addressed by surface UUID. `cmux top --all --processes` lists them:
workspace title is the space, surface title the tab and the name. It is used rather than `cmux tree` because tree
gives no tty for a surface that has never been shown, while top lists the processes in it. cmux gives no pid, cwd or
agent state per surface, so they come from the surface's tty: `ps` gives the session leader (`pid`) and the
foreground process group (`foreground`), and one `lsof` the foreground's cwd. A foreground group with a process
named `claude` or `codex` is that agent. When the cmux agent hooks are installed, `cmux sessions list` gives the
agent and its state for a surface (`running` is working, `needsInput` blocked), trusted only when its pid is on that
surface's tty. Without them a found agent reads as idle. `run` with no machine makes a new surface, with
`--command`, in the workspace named `space`, or a new workspace with that name. cmux types the command into the
surface's login shell, which stays when the agent exits, so `leave_shell` does nothing.

Remote terminals are tmux sessions, reached over ssh with `SSH_OPTS` (`ssh: "local"` runs tmux here, which the
tests use). The address is `<remote name>/<session name>`, and the session name is the terminal's name. Labels are
tmux user options (`@warpdrive`). `run` is one tmux call: `new-session`, then `remain-on-exit failed` (`on`
before tmux 3.3), so an agent that fails at start keeps its screen for start_failed, then the labels. The command
cds to the folder itself, so a folder that is not there fails the start and `#` in a path stays as it is. If any
part of the call fails, `run` kills the session before it raises, so no agent runs unrecorded. When that fails
too, `may_run` says so, and go leaves the local agent idle. Each start command carries a mark of its own, so this
never kills another session of the same name. A name taken by a
dead session is freed and the start goes on; one taken by a live session fails the start. `read` is `capture-pane`, `interrupt`
sends Escape, `send` is `send-keys -l` and Enter, `close` is `kill-session` and a wait for the
agent's process to end, since back copies its session file next, and `attach` runs
`ssh -t <target> tmux attach`. tmux knows nothing of agents, so `status.app` comes from the `--agent` in the
command the session started with, or the pane's program, and `status.state` is `error` once the pane has died and
`idle` once a process named `claude` or `codex` has run in the pane's process tree (below wrappers such as
`caffeinate`, read with `ps`) for `TMUX_SETTLE` seconds. Only "can't find session" or a socket no server
holds means a session is gone: when the socket is missing, `lsof` tells whether a tmux server still holds it, and
if one does, `get` raises instead. It also raises when the session lives on under another name (`@wd_name` keeps
the one `run` gave it). A remote agent never reads as
working, so back stops it without interrupting it first. `machines()` calls every remote connected and leaves the
choice to pick_remote's ssh probe. There is no space or tab on the remote: `place` returns None.

### Rex, with tmux on the remotes

`RexHarness` drives Rex on the Mac; its remote half is the same `TmuxTerminals`. Local terminals are Rex terminal blocks,
addressed by full block ID (`block:UUID`). `rex ls` and `rex window ls` list them: the session label is the space, and
the tab is the window's label if someone named it, else the terminal's title. For each block, `process` gives the
terminal's program, foreground process and cwd, and `program_status` the reports agents make themselves (OSC 7501).
A report counts only while an agent runs here under the process that made it: `done` and `error` outlive their agent,
and a report that came through ssh belongs to the ssh. The root report goes before those of its parts. An agent that reports nothing is found by its program name and reads as idle.

`run` with no machine makes a window in the session labelled `space`, or a new session, running the command in an
interactive login shell that becomes a plain one when the agent exits, so `leave_shell` does nothing. A block started
with the agent as its program (`rex run -- claude`) closes with it, so go opens a new window for `hold`
(`closes_on_exit`). Every call passes
`--autostart=false`, so warpdrive never starts a Rex server the app does not run. `send` types the text and then
presses Enter: Rex 1.0.1 has no `send --submit`, though its docs show one. Remotes do not need Rex.

## Safety rules

- Never write to the local working tree except the verified fast-forward in back 3c.
- Never delete local files outside that fast-forward.
- Never touch terminals that warpdrive did not select; never touch remote terminals that it
  did not start (name wd-*, label warpdrive).
- One owner per session; refuse to hand over a session the state says is remote, and refuse
  to bring back one that is local.
- Every step logs; every failure says what to do next.

## Tests

`tests/` with Python unittest, no network: a "local remote" mode (`remote.ssh = "local"`)
runs remote subcommands as local subprocesses and pushes to local paths, with a temp
path_map. `MultiRemoteTests` adds a second local remote with its own mirror, so code that still
reads the first remote puts files in the wrong place. Cover slug, path mapping, session-file path extraction, snapshot and checkout
(modified, staged, untracked, deleted, renamed, binary, executable bit, ignored untouched,
unborn HEAD, detached HEAD, linked worktree), back fast-forward and back conflict branch,
plain-dir return with conflicts, state locking. `tests/test_install.py` runs the real `install.sh`
against a temp HOME with fake `launchctl` and `systemctl` programs and a fake app build, and
`tests/test_windows_install.py` runs `windows/install.sh` with a fake `powershell.exe`. `tests/test_lidwatch.py` drives the
Linux lid watcher with fake `busctl`, `systemd-inhibit` and `systemd-run` programs, so it runs on a Mac too.
`tests/test_get.py` runs `scripts/get.sh` against a release in a temp folder. `make test` runs them all.
`tests/test_helper.ps1` builds and runs the Windows lid helper on a real Windows; only CI runs it, and a CI machine has
no lid and is never put to sleep.

## Releases

The version is `VERSION` in the `warpdrive` script, and `app/build.sh` reads it. Semver: major for incompatible changes to config, state files or the command line; minor for features; patch for fixes. Tags are `vX.Y.Z`. [RELEASING.md](RELEASING.md) has the steps.

Each release has `warpdrive-X.Y.Z.tar.gz` (one top folder, `warpdrive-X.Y.Z/`, holding `warpdrive`, `app/`, `herdr/warpdrive/` (the mod's `main.js` and `mod.json` only), `launchd/`, `linux/`, `windows/`, `install.sh`, `LICENSE.md`, `README.md` and `CHANGELOG.md`) and `SHA256SUMS`. `scripts/build-tarball.sh` makes both.

Three ways in, one way out of date:

- Homebrew: `packaging/homebrew/warpdrive.rb` is the formula for `beastawakens/homebrew-tap`. It builds the app from the tarball before `bin.install` moves the script away (`app/build.sh` reads the version from it), installs it and the Herdr mod in the keg and defines the `brew services` job, which restarts only after a non-zero exit, so Quit stays quit. Its service sets `PATH` to Homebrew's bin folder first, because the app runs `warpdrive` through `PATH` and launchd gives agents only the system folders. `scripts/bump-tap.sh X.Y.Z` downloads the release's tarball and `SHA256SUMS`, refuses a mismatch, and copies the formula to the tap with the release's `url` and `sha256`.
- `scripts/get.sh`, served as `https://beastawakens.github.io/warpdrive/install.sh`: finds the latest release from the `/releases/latest` redirect (no API token), downloads the tarball and `SHA256SUMS`, refuses on a hash mismatch, unpacks to `~/.local/share/warpdrive/X.Y.Z` and runs `install.sh`. `WARPDRIVE_VERSION` pins a version. `WARPDRIVE_RELEASES_URL` replaces the releases URL, for tests only.
- From source: `./install.sh`.

Workflows in `.github/workflows/`: `ci.yml` runs the tests on macOS (system Python 3.9; on the owner's Mac through a self-hosted runner, or a GitHub-hosted one for pull requests from forks) and Ubuntu (Python 3.10 and 3.12), runs them again on Ubuntu with a bare `PATH=/usr/bin:/bin`, and on macOS builds the app, dumps the menu for each fixture, and installs the release tarball in the formula's order (build the app, then move the script). On Windows it runs `tests/test_helper.ps1`. `release.yml` runs only on a strict `vX.Y.Z` tag (a pre-release tag such as `v0.2.0-rc.1` would become the latest release, which nothing can install): tests on Python 3.9 and 3.12, check that the tag, `VERSION` and a `CHANGELOG.md` section agree, build, create the GitHub release, and update the tap when the `TAP_TOKEN` secret exists. `agent-canary.yml` runs weekly and fails when the latest Codex or Claude Code lacks a flag warpdrive launches them with. `pages.yml` deploys `site/` plus `scripts/get.sh` as `install.sh` to GitHub Pages. Actions are pinned to commit SHAs, and Dependabot keeps them current.
