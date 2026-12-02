# subswitch

Subswitch switches automatically between your **own Claude Code and ChatGPT/Codex subscriptions** before one runs out. It watches provider usage, selects an eligible account home for new launches, and can continue a guarded Claude session on a verified home after a usage wall. An account home is a local credential directory; each account must be yours and authenticated normally.

[Forge](https://github.com/Gus1403/forge) uses subswitch for switching between your own accounts.

## Linux install

Requires Python 3, systemd user services, `tmux`, and installed Claude Code and Codex CLIs. Clone the repository, inspect `config.example.json`, and run:

```sh
./install.sh
```

The installer places shims in `~/.local/bin`, copies the example config to `~/.config/subswitch/config.json` if absent, and installs user unit templates resolved to your checkout and home paths. Review the config before enabling enforcement. Create or authenticate each Claude/Codex home using the provider's normal login flow. Set `claude.homes` and `codex.homes` or `codex.homeGlob` to the homes you own. Run `subswitchctl status` to inspect observations and eligibility. The example keeps `enforce` off until you opt in.

The daemon and heartbeat use `systemctl --user`; inspect them with `systemctl --user status subswitchd.service subswitch-heartbeat.timer`. `./uninstall.sh` removes installed user wiring but does not erase account credentials or state.

## Optional operator integration

The public defaults have notifications disabled and no remote host or browser profile. Configure a generic `notifyCommand` for local notices, or load a private add-on with an absolute `addons.path`. See [the add-on contract](docs/addons.md). The add-on is loaded and validated at daemon start; a configured missing add-on is an error.

## Safety and development

A launch pointer affects future unpinned CLI processes; it is not a live credential exchange or proof of recovered work. Session continuation requires exact session and process checks and later real progress. Run the offline suite with `tests/run-all.sh`. See [architecture](docs/ARCHITECTURE.md) and [policy](docs/POLICY.md).

MIT licensed; see [LICENSE](LICENSE).
