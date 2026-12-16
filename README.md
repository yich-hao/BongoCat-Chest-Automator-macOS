# Bongo Cat Chest Automator for macOS

Automatically open your own and your lobby friends' chests in Steam Bongo Cat, or build your click balance with automatic tapping.

## Start

Requires Python 3.10+ and Xcode Command Line Tools (`xcode-select --install`).

For automatic chest opening, launch Bongo Cat through Steam and run the launcher from the project directory.

```sh
./scripts/run.sh
```

For a non-default Steam installation, run `./scripts/run.sh --set-game-path "/path/to/BongoCat.app"`.

Persistent settings are stored in `config.json` at the project root.

## Features and commands

Run commands with `./scripts/run.sh`. See `./scripts/run.sh --help` for all options.
Use a unique command prefix such as `star` for `start`. Arguments can narrow the match, as in `w a` for `whitelist add`. A prefix that still matches several commands lists them with their descriptions.

| Command | Effect |
| --- | --- |
| `start`, `start --passive`, `watch` | Start automatic chest opening, connect with it paused, or change the mode of a running watcher. |
| `mode self`, `mode friends`, `mode all` | Set automatic openings for yourself, eligible lobby friends, or both (default). |
| `friend-filter whitelist`, `friend-filter blacklist` | Switch the active friend filter. |
| `idle-check` | Set the idle polling frequency. `off` keeps chest timers and a 30-minute check. |
| `scan` | Read chest status and click balance once. |
| `open-now` | Open eligible chests in active or passive mode, wait for verification, and print status once. |
| `whitelist`, `blacklist` | View saved players. Use `add` or `del` to select players by number or supply Steam IDs. |
| `type` | Start automatic tapping with speed presets, custom WPM, character limits, and optional live balance checks. |
| `status` | View live chest timers, click balance, opening counts, and the next check. Press `q` or `Esc` to exit. |
| `stats` | View saved friend visits, opening counts, and estimated chest timers. Use `--all` to show all recorded friends. |
| `logs`, `start --debug`, `type --debug` | View the latest run log or enable detailed diagnostics for the watcher or tapping. |
| `stop` | Stop the watcher and typing. |
| `restart` | Restart the watcher in its previous mode. |
| `restart-game` | Relaunch Bongo Cat through Steam and restore the watcher if it was running. |
| `reset config`, `reset database` | Confirm a settings or database reset. Both clear the friend lists and restore a running watcher afterward. |

Find Steam IDs with `./scripts/run.sh status --all --verbose`.

`watch`, `scan`, and `open-now` require a running watcher.

For automatic tapping, grant your terminal macOS Accessibility permission, focus the typing window, and press `Esc` there to stop.

## Reference

[AutoCat](https://github.com/kaankutluturk/autocat) informed the original-game method invocation approach.

[MIT License](LICENSE)
