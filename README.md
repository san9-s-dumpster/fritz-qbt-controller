# FRITZ!Box upstream → qBittorrent speed-mode controller

A small Python service for Arch Linux. It reads cable **total upstream segment
utilization** from the router and switches between qBittorrent's existing normal
and alternative speed limits, sets stepped upload caps, or adapts upload caps
using its own upstream share and measured qBittorrent uploads.
Requires Python 3.11+; no runtime dependencies.

The initial implementation is complete and tested with mocks and local fake HTTP
servers. An authenticated, read-only dry-run has also verified router login,
fresh segment data, and mode reads from qBittorrent 5.2.4 (Web API 2.15.1).
Actual speed-mode and numeric upload-cap changes have only been tested against simulated servers.
The included systemd unit defaults to dry-run and has not been installed or started.

Validation on 2026-10-10: **306 tests passed**, including authenticated local HTTP
integration tests for explicit setting, legacy toggling, and both older and
qBittorrent 5.2 login formats, router timing probes, one retry for inconsistent
segment snapshots, optional phase alignment,
stepped upload control, paired own/total parsing, conservative upload windows,
own-aware shadow safeguards, and adaptive live-control recovery, guarded ramps,
verified emergency changes, dynamic DOCSIS capacity, channel authentication,
capacity-change recovery, cautious 8-QAM profiles, startup half-budget control,
modulation emergencies and recovery, and dry-run
behavior. The systemd user unit
passed `systemd-analyze --user verify`. A local `.venv` was created with access to
the system's build tools; the project was installed there in editable mode without
downloading dependencies, and its command-line entry point was checked. No global
Python packages were changed. Use `.venv/bin/fritz-qbt-controller` if preferred.

## Behavior

Configuration files label settings by strategy. Choose `strategy = "mode"` for
normal/alternative switching, `strategy = "tiers"` for stepped upload caps, or
`strategy = "adaptive"` for own-aware adaptive upload control.

| Scope | Section | Settings |
| --- | --- | --- |
| All three strategies | `[fritzbox]`, `[qbittorrent]` | Connection URLs, credentials and optional CA files |
| All three strategies | `[control]` | `strategy`, `poll_seconds`, `poll_phase_seconds`, `max_sample_age_seconds`, `future_tolerance_seconds`, `timeout_seconds`, `error_backoff_max_seconds` |
| Mode switching only | `[control]` | `enable_at`, `disable_at`, `min_hold_seconds` |
| Stepped and adaptive upload | `[tiers]` | `node_capacity_mbps`, `emergency_at`, `emergency_upload_kbps` |
| Stepped upload only | `[tiers]` | `reserve_percent`, `hysteresis_percent`, `release_seconds`, `bands` |
| Own-aware control or tier shadow | `[adaptive]` | Own uplink estimate, soft target, `startup_budget_fraction`, recovery/history, ramp size, counter sampling and hypothesized window offset |
| Tier shadow only | `[adaptive]` | `shadow_enabled`; ignored when strategy is adaptive |
| Stepped and adaptive upload only | `[docsis]` | Dynamic SC-QAM capacity, overhead adjustment, assumed symbol rate, observation age, modulation guard and expected channel count |
| Adaptive upload or tier shadow only | `[docsis]` | `degraded_target_percent`, `degraded_ramp_upload_kbps`, `degraded_ramp_headroom_fraction`, `healthy_hold_seconds` |

Mode-switching keys stay in `[control]` even though they have their own comment
group. They do not affect the stepped policy. The `[tiers]` settings do not affect
mode switching. `min_hold_seconds` holds alternative mode; `release_seconds`
delays an increase in a stepped upload cap. `[adaptive].recovery_seconds` delays
adaptive increases. Values in an inactive group are still
validated if present. Editing comments or rearranging keys does not change behavior.

Optional [dynamic DOCSIS capacity](docs/dynamic-capacity.md) replaces the fixed
node estimate with a model based on observed upstream SC-QAM modulation at each
main poll. The adaptive example enables it. This is a partial signal-capacity
estimate, excludes OFDMA, and keeps your own uplink ceiling separate. It is not
a measurement of full usable node capacity. Missing data blocks increases.
The optional modulation guard (also enabled in the adaptive example) selects a
cautious adaptive profile when any DOCSIS 3.0 upstream channel is 8-QAM: target
70%, increase by at most 250 KB/s and 12.5% of remaining headroom per new sample.
Upload can remain well above 300 KB/s when conditions allow it.
Any channel at 4-QAM or worse, or uncertain channel health, uses the 10 KB/s
emergency cap. Utilization emergencies still win. Persistent 8-QAM permits
gradual recovery within the cautious profile. All channels must remain ≥16-QAM
for 180 seconds before the normal profile returns; this stabilization hold runs
alongside the existing upload recovery wait. Stepped control retains its own
bands and capacity-based headroom rules.
Download limits are untouched. See the linked document for configuration and
the treatment of missing channels. The systemd template remains unchanged;
manual runs read the updated code/config after you stop and launch them again.

The following defaults describe the mode-switching strategy:

| Setting | Default |
| --- | --- |
| Poll cadence | Approximately 60 seconds |
| Enable alternative limits | Total upstream ≥60% |
| Restore normal limits | Total upstream ≤45% |
| Between thresholds | Preserve the current mode |
| Minimum alternative hold | 180 seconds; set to 0 to disable |
| Maximum sample age | 150 seconds |
| Future clock tolerance | 10 seconds |
| HTTP timeout | 10 seconds per request |
| Failure retry spacing | 60, 120, 240, then 300 seconds |

The hold starts after a verified activation, or when an already active mode is
first observed after startup. It uses monotonic time and is not extended by each
high reading. Startup/restart in alternative mode conservatively starts a full
hold. Policy state is kept in memory; every live poll reads qBittorrent's mode.

Only a **new, fresh** upstream sample can change the mode. Trailing nulls retain
the timestamp of the last non-null value. Duplicate, backwards, future, missing,
malformed or stale samples cannot trigger a change. Router/data errors preserve
the current mode, including an already active alternative mode. qBittorrent
errors stop further commands in that poll; if a command was applied but its
response was lost, the next poll reconciles the observed mode before writing.
Freshness is checked again immediately before writes.

Commands are sent only when the desired mode differs from the latest observed
mode, and the result is read back. SIGINT/SIGTERM or service shutdown leaves the
mode in place. A per-user lock prevents duplicate controller instances.

Dry-run authenticates and reads both services. It simulates transitions and holds
from the initial observed mode, logs `would set …`, and sends **no mode-changing
requests**. The tier strategy likewise sends no numeric limit commands.
Subsequent manual changes are reported as actual mode while the
dry-run policy continues its simulated trajectory. `--apply` is the explicit
opt-in for writes; omitting it always means dry-run.

## Credits

[DOCSight](https://github.com/itsDNNS/docsight), by Dennis Braun (`itsDNNS`) and
contributors, provided the reference for the FRITZ!Box segment endpoint,
authentication flow, JSON structure and sample timestamps. This controller uses
a separate implementation and does not bundle DOCSight or depend on it at runtime.
See [CREDITS.md](CREDITS.md) for the inspected source files and upstream MIT license.

## Source inspection

See [router-interface.md](docs/router-interface.md) for inspected DOCSight code,
the JSON schema and timestamp formula, AVM authentication references, and the
qBittorrent API compatibility strategy. The private router endpoint is confirmed
from DOCSight source and an authenticated read-only check on the local router.

## Poll publication timing

A three-minute read-only experiment observed new upstream samples within
0.75 seconds of each minute boundary. See [poll-timing.md](docs/poll-timing.md)
for the measurement and its uncertainty. To poll about five seconds after that
boundary, optionally add `poll_phase_seconds = 5` to `[control]` with
`poll_seconds = 60`. The first poll remains immediate; errors keep their backoff.
Existing configuration files retain their original cadence until edited.

Repeat the router-only timing probe when needed:

```sh
python -m fritz_qbt.probe --config config.toml --duration 180 --interval 1 --output timing.local.json
```

This reuses the router session and sends no requests to qBittorrent.

## Own-aware adaptive control and shadow comparison

Choose `[control].strategy = "adaptive"` in your private config. The third strategy
uses paired router `own` readings and five-second qBittorrent session-counter
observations. `--apply` lets it set and verify the normal upload cap. Use
`config.adaptive.example.toml` as the complete sample. The default model targets
75%, throttles to 10 KB/s at 80%, and sets an initial cap at half its conservative
budget on the first safe startup decision. This uses zero own-upload credit and
can act before upload windows exist. Set `[adaptive].startup_budget_fraction = 0`
to disable it. Emergency/unsafe startup data still triggers reductions, and the
startup exception is consumed once per run rather than repeated after errors or
capacity changes. Later increases require three minutes of fresh safe readings
and substantial use of the actual cap. Recovery from the
exact configured emergency cap skips the usage check for its first bounded
increase, so low emergency throughput cannot keep it stuck. Missing upload
windows or own readings prevent later increases; conservative reductions and emergency
throttling still work. The router averaging window remains an explicit assumption.

Valid DOCSIS capacity changes keep the measured upload history and recovery wait.
Affected minutes receive zero own-upload credit until a full window follows the
capacity observation. Logs show `own credit withheld (capacity changed)` with
the measured `qbt_window`; increases can still proceed within the conservative
budget, and capacity losses can reduce the cap immediately.

To compare without selecting adaptive control, keep `strategy = "tiers"` and
set `[adaptive].shadow_enabled = true`. Only this combination produces
`SHADOW ONLY` proposals that never apply, including with `--apply`.

Read [adaptive-shadow.md](docs/adaptive-shadow.md) for the calculation, timer
differences, and averaging-window uncertainty. `--once` normally has insufficient
counter history to grant credit; use continuous observation. Adaptive dry-run
always compares real measurements with the actual cap and sends no writes; it
does not invent the traffic that would follow an unapplied adaptive change.

## Start locally in dry-run

Run these commands from this project directory. No installation is needed:

```sh
python -m unittest discover -v
cp config.example.toml config.toml
mkdir -m 700 secrets
install -m 600 /dev/null secrets/fritz-password
install -m 600 /dev/null secrets/qbt-password
```

Edit `config.toml` with your actual router URL, FRITZ!Box username, qBittorrent
WebUI URL and WebUI username. Enter each password into its corresponding local
password file using your editor. Do not post credentials in chat. A single final
newline is ignored; other whitespace is preserved. The account must have access
to the router's cable statistics. Enable authenticated qBittorrent WebUI access
yourself if it is not already enabled.

The example URLs are placeholders, not discovered local addresses. Password-file
paths resolve relative to the config file. Alternatively use `password_env` and
`username_env` settings; the default environment names are `FRITZ_USERNAME`,
`FRITZ_PASSWORD`, `QBT_USERNAME`, and `QBT_PASSWORD`. Choose one source per field.
TOML password values are deliberately unsupported. `config.toml`, `secrets/`,
`.env` and `*.env` are ignored by Git; store other private config as `*.local.toml`.
Keep secret files mode 600 and their directory mode 700.

```sh
# Local validation only; no router/qBittorrent requests:
python -m fritz_qbt --config config.toml --check-config
# One authenticated read-only poll:
python -m fritz_qbt --config config.toml --dry-run --once
# Continuous read-only observation:
python -m fritz_qbt --config config.toml --dry-run
```

Logs show UTC sample timestamps, sample age, upstream percentage, observed mode
and the decision reason. Upload rates automatically use KiB/s or MiB/s, matching
qBittorrent's binary units; an uncapped profile is shown as `unlimited`. Config
values named `upload_kbps` remain decimal KB/s (1000 bytes/s), while 1 KiB/s is
1024 bytes/s. Log-line timestamps use the machine's local timezone.
All output goes to stderr (or the journal under systemd). Exit codes: 0 success,
1 failed one-shot poll, 2 configuration/startup problem. Continuous polling logs
errors and recovers with bounded backoff, honoring a longer AVM login `BlockTime`.

After a successful dry-run and **your confirmation to activate control**, use:

```sh
python -m fritz_qbt --config config.toml --apply
```

The default mode strategy never changes the numeric speed limits. Choose suitable normal and
alternative limits in qBittorrent yourself; the alternative mode affects both
upload and download according to those settings. Keep the built-in alternative
speed scheduler and other mode controllers inactive while using this service.
They can race with a legacy toggle, which has no atomic compare-and-set API.
Manual changes may be overridden on the next new sample outside the hysteresis
band. The mode strategy edits no scheduler, numeric limit, authentication or
torrent preferences.

## Optional stepped upload caps

The separate [config.tiers.example.toml](config.tiers.example.toml) enables
`strategy = "tiers"`. Its initial bands are 2500/1500/1000/600/100 KB/s,
with a 10 KB/s emergency request at **≥80%**. KB is decimal; caps round down to
whole KiB/s, so the emergency cap becomes 9216 B/s (9 KiB/s).

The policy uses the supplied 80 Mbit/s shared-node estimate and a five-point
reserve. A headroom check can select a smaller cap before 80%. Caps tighten
immediately on fresh data; increases need extra utilization margin and 180
seconds of lower readings. Errors restart the increase timer. These settings
reduce our contribution but cannot guarantee total shared utilization below 80%.

See [stepped-limits.md](docs/stepped-limits.md) for the provisional thresholds,
capacity arithmetic, safeguards and dry-run setup. Tier control requires normal
mode, edits only its upload preset, and leaves the last cap in place on shutdown.
It does not toggle modes for you. The existing config and running qBittorrent
settings were left unchanged. Live numeric changes require explicit activation.

## Optional systemd user service for Arch

The template expects code at `~/.local/share/fritz-qbt-controller` and configuration
at `~/.config/fritz-qbt-controller/config.toml`. Copying is optional; no files
outside the development workspace have been created by this task.

To prepare that layout later, from the project directory:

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

This starts **dry-run**. If you use additional CA files, copy them and adjust
paths too. For optional environment credentials, create a mode-600
`~/.config/fritz-qbt-controller/secrets.env` using systemd EnvironmentFile syntax,
and configure the matching `*_env` settings instead of password files. Secrets
must not be pasted into the unit or command line.

After local verification and confirmation, replace `--dry-run` in the installed
unit with `--apply`, reload the user manager and restart the unit. To stop:

```sh
systemctl --user disable --now fritz-qbt-controller.service
```

User services normally follow the user session. Running after logout requires
lingering, which is an optional system setting to enable deliberately. Nothing
in this project enables lingering or installs/starts a service automatically.
After updating source, repeat the code copy and restart the unit.

## Limits and next validation

This measures the **shared cable segment**, not only your own upload. Router
figures are estimates. A minute-sampled source and minute polling cannot detect
sub-minute crossings; normal detection may take a sampling interval plus a poll
interval, and longer during errors. Only the newest usable value is evaluated;
missed history is not replayed as mode changes. Keep router and host clocks synced.

HTTP on a trusted LAN sends qBittorrent credentials and cookies without encryption.
Use verified HTTPS where available; optional `ca_file` supports your own CA.
TLS verification stays enabled. Redirects and environment HTTP proxies are
disabled to keep credentials at the configured endpoint. Configure the final
URL directly, including a reverse-proxy base path when needed.

Development used Arch, Python 3.14.7 and systemd 262. No packages were installed
globally. Tests use synthetic data and simulated services only. A separate
authenticated one-shot dry-run confirmed local router parsing and qBittorrent
5.2.4 login. Observe a longer dry-run before enabling control; actual mode changes
still require your confirmation. The optional tier strategy was tested against
simulated servers; its real upload-limit read succeeded, with no numeric writes.

## Project layout

```text
fritz_qbt/config.py       validated config and secret sources
fritz_qbt/http.py         cookie sessions, timeouts and verified TLS
fritz_qbt/fritzbox.py     AVM login and segment sample parsing
fritz_qbt/qbittorrent.py  authenticated mode/upload reads and guarded changes
fritz_qbt/policy.py       hysteresis and minimum hold
fritz_qbt/tiers.py        optional upload bands, headroom and release delay
fritz_qbt/telemetry.py    conservative windowed qBittorrent byte-counter history
fritz_qbt/adaptive.py     own-aware policy shared by adaptive control and tier shadow
fritz_qbt/formatting.py   qBittorrent-style KiB/s and MiB/s log values
fritz_qbt/probe.py        router-only publication timing diagnostic
fritz_qbt/service.py      polling, freshness, simulation and recovery
fritz_qbt/__main__.py     safe CLI and single-instance lock
tests/                   offline unit and local HTTP integration tests
systemd/                 dry-run user-service template
docs/                    router/API findings
```

Optional packaging: `python -m pip install --no-deps .` in a virtual environment
provides the `fritz-qbt-controller` command. Running `python -m fritz_qbt` from
the checkout avoids build tools and network package installation entirely.
