# Releasing warpdrive

## Version numbers

The version lives in one place: `VERSION = 'X.Y.Z'` in the `warpdrive` script. `app/build.sh`, `scripts/build-tarball.sh` and the release workflow read it the same way, with `python3 warpdrive --version`. Tags are `vX.Y.Z`. Pre-release tags such as `v0.2.0-rc.1` are not supported: the release workflow ignores them, because GitHub would mark the release as latest and nothing could install it.

- Major: a change to the config, the state files or the command line that breaks existing setups.
- Minor: a new feature.
- Patch: a fix.

## Cut a release

1. Move the `[Unreleased]` entries in `CHANGELOG.md` under a new `## [X.Y.Z] - YYYY-MM-DD` heading.
2. Set `VERSION` in `warpdrive` to `X.Y.Z`.
3. Commit and merge to `main`.
4. Tag and push: `git tag vX.Y.Z && git push origin vX.Y.Z`.

The release workflow then runs the tests, checks that the tag, `VERSION` and the changelog section agree, builds `warpdrive-X.Y.Z.tar.gz` and `SHA256SUMS`, and creates the GitHub release with the changelog section as its notes. To build the files yourself, run `scripts/build-tarball.sh`; they land in `dist/`.

## Homebrew tap

The formula is `packaging/homebrew/warpdrive.rb`. The tap is `beastawakens/homebrew-tap`, and its `Formula/warpdrive.rb` is that file with `url` and `sha256` set for the release.

The workflow updates the tap when the repository secret `TAP_TOKEN` is set. Without it, the workflow says so in its log, and you run this once the release exists:

```sh
scripts/bump-tap.sh X.Y.Z
```

It needs `gh` logged in with push access to the tap.

### Set up TAP_TOKEN

1. On GitHub, create a fine-grained personal access token. Give it only the `beastawakens/homebrew-tap` repository and the Contents permission, read and write.
2. In the warpdrive repository, go to Settings, Secrets and variables, Actions, and add a secret named `TAP_TOKEN` with that token.

## Agent canary

A weekly canary workflow (`agent-canary.yml`) installs the latest Codex and Claude Code and fails when they drop a flag warpdrive launches them with.

## Install page

Pushes to `main` that touch `site/` or `scripts/get.sh` deploy the site to GitHub Pages. The workflow copies `scripts/get.sh` to `install.sh`, which is the file behind the `curl` one-liner. Pages must be set to deploy from GitHub Actions (Settings, Pages).
