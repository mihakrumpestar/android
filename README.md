# Android dotfiles

Tooling and notes for provisioning an Android phone with a custom ROM or stock firmware.

## Guides

- [Custom ROM](docs/custom-rom.md): bootloader, recovery and ROM.
- [Debloat](docs/debloat.md): what to disable on the stock firmware, and why only disable.
- [Shared setup](docs/shared-setup.md): apps, accounts and declarative settings.
- [App data backup](docs/app-data-backup.md): what app state is reachable without root, and how.

## Prerequisites

Run everything inside the devenv shell, which provides `adb` (the Android Debug Bridge, a command line link to the phone), `fastboot`, Python, `uv` and `task`:

```sh
devenv shell
```

For device commands, enable USB debugging on the phone and authorize the host. Help and `task check` work without a phone.

## Commands

```sh
uv run androidctl --help           # packages, settings and sync
uv run uiu --help                  # in-app setup, backups and restore
task check                         # lint, formatting and tests
```

Start with a preview:

```sh
uv run androidctl sync --from-phone  # phone settings → repository
uv run androidctl sync --to-phone    # repository settings → phone
uv run uiu list                      # app recipes and stored backups
```

See [Sync](docs/shared-setup.md#sync) to select keys or app backups. Add `--yes` to write changes. Replacing different app data also requires `--force`. An app preview runs its export UI; a settings-only preview does not.

Device settings live in `policy/profile.conf`. Each `policy/data/<app>/app.py` declares the package ID, optional install instructions, app-specific settings and UI steps.

## License

[MIT](LICENSE)
