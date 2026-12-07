# subswitch

Subswitch switches automatically between your **own Claude Code and ChatGPT/Codex subscriptions** before one runs out. It watches provider usage, selects an eligible account home for new launches, and can continue a guarded Claude session on a verified home after a usage wall. An account home is a local credential directory; each account must be yours and authenticated normally.

## With Forge

[Forge](https://github.com/Gus1403/forge) is a board for the Claude Code and Codex sessions on your machines. Install
subswitch first, then Forge: new sessions started from Forge (and from your shell) go through subswitch's `claude` and
`codex` shims, so each one starts on the account with room left, and Forge shows those accounts. Forge also runs
without subswitch when you use a single account.

## Linux install

Requires Python 3, systemd user services, `tmux`, and Claude Code and/or Codex installed **and logged in once** with
the real CLIs (`claude`, then log in; `codex login`). Each account you own lives in its own home directory
(`~/.claude`, `~/.claude-2`, … and `~/.codex`, `~/.codex-2`, …); log in to each one with the provider's normal flow
(`CLAUDE_CONFIG_DIR=~/.claude-2 claude`, `CODEX_HOME=~/.codex-2 codex login`). Then:

```sh
git clone https://github.com/Gus1403/subswitch.git
cd subswitch
./install.sh
```

The installer:

- writes `~/.config/subswitch/config.json` if absent, from `config.example.json`, listing the Claude homes it finds
  logged in on this machine (`claude.homes`); Codex homes are found with `codex.homeGlob` (`~/.codex*`);
- places the `claude` and `codex` shims in `~/.local/bin` only for a provider that has a logged-in home (a provider
  without one keeps its real CLI, so you can still log in), plus `subswitchctl` and `cswap`;
- installs and starts the user units (`subswitchd.service`, `subswitch-heartbeat.timer`, …).

Put `~/.local/bin` before the real CLI directories in `PATH`. After logging in to another account, add its home to
the config if needed and run `./install.sh` again. Review the config before enabling enforcement; the example keeps
`enforce` off until you opt in. Run `subswitchctl --status` to inspect observations and eligibility.

The daemon and heartbeat use `systemctl --user`; inspect them with `systemctl --user status subswitchd.service subswitch-heartbeat.timer`.
To keep them running after you log out: `sudo loginctl enable-linger $USER`. `./uninstall.sh` removes installed user
wiring but does not erase account credentials or state.

## Optional operator integration

The public defaults have notifications disabled and no remote host or browser profile. Configure a generic `notifyCommand` for local notices, or load a private add-on with an absolute `addons.path`. See [the add-on contract](docs/addons.md). The add-on is loaded and validated at daemon start; a configured missing add-on is an error.

## Safety and development

A launch pointer affects future unpinned CLI processes; it is not a live credential exchange or proof of recovered work. Session continuation requires exact session and process checks and later real progress. Run the offline suite with `tests/run-all.sh`. See [architecture](docs/ARCHITECTURE.md) and [policy](docs/POLICY.md).

MIT licensed; see [LICENSE](LICENSE).
