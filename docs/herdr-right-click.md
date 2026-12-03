# Add warpdrive to Herdr's right-click menus

Herdr has no way yet for a mod to add items to its right-click menus. The space and tab menus come from Herdr's own `menu` mod, and Herdr replaces its own mods whole every time it starts. You can still get "Move to spark…" and "Bring back…" on a space or a tab, through copies of Herdr's mods that you own.

It changes 2 things in `~/.config/herdr-app`, and nothing else:

1. It adds a copy of Herdr's `menu` mod with the two items. They open warpdrive's popup for the space or tab you right-clicked.
2. The spaces sidebar and the tab bar of your layout open that copy instead of `menu`. If your layout uses Herdr's own sidebar and tab bar, it copies them first and points your layout at the copies. If your layout is one of Herdr's, it copies that too.

warpdrive's own mod must be installed first: run `warpdrive herdr-mod install`.

## What breaks when Herdr updates

Copies are yours: Herdr never updates them. After a Herdr update:

- the menus keep working, but miss any new items Herdr added to its own `menu`, `spaces` or `tabs` mods
- if Herdr changes how mods open menus, the right-click may stop working, and `herdr-app status` shows the error

To catch up, run the prompt below again. It makes fresh copies and adds the items again. To undo, put back the files it backed up, or point your layout at Herdr's own mods again.

When Herdr adds a way for mods to extend menus, use that instead and delete the copies.

## The prompt

Give this to a coding agent (Claude Code, Codex) running on the Mac with Herdr:

```text
Add warpdrive items to my Herdr app's right-click menus for spaces and tabs.

Read ~/.config/herdr-app/AGENTS.md first, and AGENTS.local.md beside it if it exists. They are the
truth for this Herdr version; where they disagree with these steps, follow them and tell me.

Rules:
- Never edit Herdr's own (shipped) layouts or mods: Herdr replaces them on every start. Clone them
  with herdr-app do mod.clone / layout.clone and edit the clones.
- Before you change any file under ~/.config/herdr-app, copy it to a backup folder I can find
  (for example ~/herdr-backup-<date>/ with the same relative path). Tell me where it is.
- Do not restart Herdr, close windows or touch running terminals.
- Run herdr-app check <mod folder> on every mod you change, and fix it until it passes.

Steps:
1. Check that ~/.config/herdr-app/mods/warpdrive/ exists. If not, run warpdrive herdr-mod install,
   or stop and tell me if warpdrive is not installed.
2. Run herdr-app status to find my current layout. Read layouts/<layout>.json and find the mods
   that draw the spaces list and the tab bar, and every place in those mods that opens the "menu"
   mod with openOverlay for a space (props tab: "space") or a tab (props tab: "tab").
3. If the layout is one of Herdr's own, clone it (herdr-app do layout.clone, which also switches to
   the clone) and work on the clone. If the spaces or tabs mods are Herdr's own, clone them
   (herdr-app do mod.clone --name <mod> --as <new name>) and point the cloned layout's
   content.mod at the clones. If they are already my clones, edit them in place after the backup.
4. Clone Herdr's menu mod: herdr-app do mod.clone --name menu --as <layout>-menu. If a clone of that
   name exists, ask me before replacing it.
5. In the menu clone, for the "tab" case add an item per warpdrive remote, labelled
   "Move to <remote>…", plus "Bring back…", before Close. For the "space" case add the same.
   Read the remote names from ~/.config/warpdrive/config.json (a "remotes" list, or a single
   "remote"; use each one's "name", else its "hc_machine"), asynchronously in init, so the menu
   still opens if the file is missing. Each item opens warpdrive's popup instead of running a command:
     openOverlay({ mod: "warpdrive", kind: "dialog", width: 440, height: 380, props })
   with props { space: <space id>, tab: <tab id> } for a tab and { space: <space id> } for a space,
   taken from the menu's target (a tab's target has id and space; a space's target has id).
   Close the menu first, as the menu already does for its worktree items.
6. In the spaces and tabs mods (the clones from step 3), change those openOverlay calls from
   mod: "menu" to mod: "<layout>-menu". If the space menu's popup has a fixed height, make it about
   80 px taller for the new items. Change nothing else.
7. Run herdr-app check on the menu clone and every mod you changed, and node --check on their
   main.js if node is installed. Then run herdr-app status and confirm errors is empty.
8. Tell me: what you changed, where the backups are, that changes apply at once with no restart
   (right-click a space or tab to see the items), and how to undo: copy the backups back, or point
   the layout at Herdr's own mods. Also tell me that after a Herdr update the copies do not get
   Herdr's changes, and I can run this prompt again.
```
