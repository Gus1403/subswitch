# Add-ons

Set `addons.path` in `~/.config/subswitch/config.json` to an **absolute directory** containing `addon.py`. The daemon loads and validates it at startup. A missing configured directory or file is a startup error. The directory is trusted Python code; keep it private and owned by the account running subswitch. No add-on is required for ordinary account switching.

`addon.py` defines `API_VERSION = 1` and `register() -> dict`. Supported hook objects are:

| Hook | Fields | Default |
| --- | --- | --- |
| `notify` | `fleet_command`, `fleet_message`, `login_command`, `forecast_command`, `state_fields`, `timezone` | No external send; optional top-level `notifyCommand` |
| `session_policy` | `customer_prefixes`, `customer_handoff`, `cut_turn_suffix` | No special session classification or handoff |
| `browser_profiles` | `ssh_host`, `profile_routes(email, provider)`, `notice_command`, `chrome_exclusion_name`, `client_base`, `excluded_codex_home` | Browser login disabled |
| `remote_host` | `health_ssh_argv`, `incident_mac_scope`, `incident_prompt`, `incident_launcher`, `coord_log`, `coord_prefix` | No remote dispatch; local alert log |
| `paths` | `install_repo`, `home`, `default_project`, `fleet_census_script` | Installer uses its actual checkout and `$HOME` |

A notifier command is an executable path. The daemon calls it with one message argument and keeps persisted attempt, outcome, and delivery fields for state compatibility. An operator add-on may supply `state_fields` as the three existing field names in that order. A failed or uncertain send stays recorded. `fleet_message` may contain `{provider}` and `{host}`. `profile_routes` returns ordered `(profile name, Chrome directory)` tuples.

For an offline verification run, `SUBSWITCH_ADDON_PATH` can point at an absolute test add-on directory. This overrides only an omitted `addons.path`, so a real configured path remains authoritative. Never put credentials or tokens in the add-on contract.
