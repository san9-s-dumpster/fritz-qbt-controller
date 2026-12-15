# FRITZ!Box upstream → qBittorrent controller

A small Python service for cable FRITZ!Box routers. It reads shared upstream
utilization and adjusts qBittorrent using its Web API. Requires Python 3.11+
with no runtime dependencies.

## Upload control

The controller sets the normal qBittorrent upload cap once per fresh router
sample, usually once a minute. It budgets
**65% of estimated total upstream capacity**, subtracts the previous minute's
estimated background upload, and uses the remainder as the next cap, up to your
own uplink speed. Background upload includes your other devices and everyone
else on the segment. When the router and qBittorrent both report usable data,
the controller credits qBittorrent's measured share of the same interval.

The capacity estimate comes from the router's SC-QAM upstream channel table.
Lower modulation reduces the estimate through the same formula. If the table is
unavailable or incomplete, the controller keeps the existing cap and retries.
Real load and available capacity can change between samples.

A typical log line shows the router's sample time, upstream utilization,
estimated capacity, qBittorrent credit, and upload cap in qBittorrent's units.

```text
21:24:00 upstream 60.0% of 80.0 Mbit/s | qBittorrent credit 976.56 KiB/s | Cap set from 1.50 MiB/s to 1.43 MiB/s
```

See the [DOCSIS capacity model and upload calculation](docs/dynamic-capacity.md) for details.

## Run locally

Copy [config.example.toml](config.example.toml) to `config.toml`. Fill in the
router and WebUI URLs and usernames, then put the passwords in the specified files. Relative paths resolve from the config
file. `password_env` and `username_env` are also supported. Git ignores
`config.toml`, `secrets/`, and `*.local.toml` files. The FRITZ!Box account needs
access to cable statistics. qBittorrent must use normal speed mode.

From the project directory, validate the config and credentials locally, then
observe the proposed settings with an authenticated dry-run.

```sh
python -m fritz_qbt --config config.toml --check-config
python -m fritz_qbt --config config.toml --dry-run --once
python -m fritz_qbt --config config.toml --dry-run
```

Omitting `--apply` defaults to dry-run. Use `--apply` to enable qBittorrent
changes. Numeric changes affect the normal upload preset and are read back for
verification. The latest valid setting stays in place on shutdown. A per-user
lock prevents multiple local controller instances. Stale, future or regressing
samples are rejected, and failed polls retry with backoff.

The router usually publishes samples close to the minute boundary. The first
poll runs immediately and later polls run at second 5 by default. In `[control]`,
`poll_seconds` controls the router interval and `poll_phase_seconds` sets the
phase within that interval. Upload counters are sampled every five seconds by
default. The [example config](config.example.toml) shows the required settings.
Use its layout when migrating a config from an older checkout.

After two consecutive connection or HTTP failures during polling, the
controller clears both sessions and signs in again on the next request to
each service. It never immediately repeats a failed change to the upload cap.
Upload sampling continues during slow router requests and retry delays.
If a counter read fails, the next successful read can bridge a gap of up
to 15 seconds at the default settings. Longer gaps require fresh measurements.

## Eddie VPN Up hook

Run `python -m fritz_qbt.eddie --apply` from the project directory in the
background of Eddie's VPN Up hook. The launcher starts qBittorrent if needed,
waits up to 60 seconds for an authenticated Web API read, then starts the
controller. Subsequent VPN Up events leave a running controller and its
upload history alone. If the controller has exited, the next VPN Up event
starts it again. When qBittorrent exits, the launcher stops the controller
and exits too.
Use Eddie's **Wait End = No** for this hook. The launcher requires Linux process
file descriptors and the configured qBittorrent Web API.

## Optional systemd user service

The [unit template](systemd/fritz-qbt-controller.service) expects code at
`~/.local/share/fritz-qbt-controller` and config at
`~/.config/fritz-qbt-controller/config.toml`. From the project directory, set
up that layout with the following commands.

```sh
install -d "$HOME/.local/share/fritz-qbt-controller"
cp -r fritz_qbt "$HOME/.local/share/fritz-qbt-controller/"
install -d -m 700 "$HOME/.config/fritz-qbt-controller/secrets"
install -m 600 config.toml "$HOME/.config/fritz-qbt-controller/config.toml"
install -m 600 secrets/fritz-password "$HOME/.config/fritz-qbt-controller/secrets/fritz-password"
install -m 600 secrets/qbt-password "$HOME/.config/fritz-qbt-controller/secrets/qbt-password"
install -d "$HOME/.config/systemd/user"
install -m 644 systemd/fritz-qbt-controller.service "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now fritz-qbt-controller.service
journalctl --user -u fritz-qbt-controller.service -f
```

The template starts in dry-run. It can read optional environment credentials
from `~/.config/fritz-qbt-controller/secrets.env`. To enable writes, set
`--apply` in the installed unit, reload the user manager and restart the unit.
After a source update, copy the new package into the installed directory and
restart the service.

## Development and credits

Run `python -m unittest discover -v` to run the test suite. HTTP integration tests
use local simulated router and qBittorrent servers.
[DOCSight](https://github.com/itsDNNS/docsight) provided the reference for the
FRITZ!Box endpoint and channel math. See [credits](CREDITS.md) and the
[router interface notes](docs/router-interface.md).
