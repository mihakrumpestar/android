# Shared setup

Apps and settings every phone gets. Debloat the stock phone first, see [Debloat](debloat.md).

## Apps

On a fresh phone, enable USB debugging, attach the cable and run `uv run androidctl init`. It reads `policy/init.txt`, installs Shizuku-Next and Obtainium, verifies each APK and starts Shizuku's server over USB. Keep the cable connected until it prints `started`.

To preview or install just Obtainium:

```sh
uv run androidctl install dev.imranr.obtainium --dry-run
uv run androidctl install dev.imranr.obtainium
```

Obtainium installs the remaining apps through Shizuku. In **Settings → Import/export**, turn off **Automatically export on changes** and **Export installed apps only**, and set **Include settings: All**. Use **Pick export directory** to select `uiu-backup-tmp/obtainium` in internal storage, outside Downloads and any synced folder. The backup checks that this is Obtainium's only writable folder grant, removes the temporary export after copying it and omits the device-specific folder from saved settings.

`uv run uiu backup --app dev.imranr.obtainium` saves the public list in `policy/data/obtainium/obtainium.json`, sorted by package ID. Obtainium refills versions, changelogs, timestamps and asset lists on its next check. Use `uv run uiu restore --app dev.imranr.obtainium` to import the list.

An app is one directory under `policy/data` with one `app.py`: package id written once at the top, release facts, device state, screen walks.

```python
from uiu.dsl import app

APP = app(
    package="com.brave.browser",
    roles={"android.app.role.BROWSER": "Brave is the default browser"},
)
```

For apps installed directly, see [Obtainium's install block](../policy/data/obtainium/app.py). The release URL must end in `/releases/latest`; `assets` maps an ABI to a release file with a `universal` fallback; `checksum` is `asset` for the publisher's `.sha256` or `digest` for GitHub's; `start` is optional. Apps without `install`, such as Brave, arrive another way.

## Settings

`policy/profile.conf` holds device settings, each app file holds its own. Together they are one declaration, a duplicate key is an error, and one snapshot covers both.

```sh
uv run androidctl apply         # preview
uv run androidctl apply --yes   # write
uv run androidctl verify        # report drift
uv run androidctl revert        # undo the latest profile write on this phone
```

`apply --yes` applies the permissions, app ops, roles and doze entries in `policy/data/*/app.py` and enables the services named in `profile.conf`. The section picks the store:

- `system`, `secure`, `global`: the Settings provider.
- `telephony` and the listed DeviceConfig namespaces: DeviceConfig.
- `permissions`, `appops`, `role`, `deviceidle`, `standby`, `locale`, `applinks`, `applinks_domain`, `applinks_selection`: their own service.

An unknown section is an error. App-scoped keys name the package (`<package>:<permission>` for permissions, app ops and domains, the package alone otherwise); an entry for a package not installed for user 0 is skipped and counted, so one file covers both phones.

Every write is read back, because the platform sometimes accepts one and ignores it. A key is `explicit` (revert restores its previous value), `implicit` (derived) or `unset` (nothing stored). Revert tries to reset derived and unset keys. It reports an error if a store cannot reset a key or the result does not match. DeviceConfig rejects unknown keys; the Settings provider echoes them back, so a vendor key can read as matching while the UI ignores it.

## Sync

Choose one direction. Start with a preview, then repeat with `--yes` to write. The default scope is the declared settings, not the whole phone.

```sh
uv run androidctl sync --from-phone
uv run androidctl sync --from-phone --key system/vibrate_when_ringing --yes
uv run androidctl sync --to-phone --key telephony/ramping_ringer_duration
uv run androidctl sync --from-phone --app dev.imranr.obtainium --app de.felixnuesse.extract
uv run androidctl sync --to-phone --app eu.ottop.yamlauncher
```

Repeat `--key SECTION/KEY` to narrow the settings. Pulls update quoted values in `policy/profile.conf` and direct permission, app-op and doze literals in `app.py`, keeping reasons and comments. They refuse changed role assignments, computed expressions, unset or derived values and values the source cannot represent. Resolve those manually or select other keys. Missing packages are skipped unless you requested their key explicitly. Review the diff before committing, especially values that identify this phone.

`--app PACKAGE` selects only the named backups. Add `--profile` for all declared settings or `--key` for specific ones. Obtainium, Round Sync and Yam Launcher support both directions. Setup and restore-only walks are excluded. Even a preview needs the app ready to export: it unlocks the screen, stops and opens the app, creates temporary files and removes them. It does not import data or update saved backups. Use the private tree and SOPS identity described below.

On a pull, changed backups must export consistently twice. Sync checks the encrypted staged copy before replacement and checks the saved state afterwards. For new Obtainium entries, add private IDs to `secrets/obtainium/private.json` as `apps[id=com.example.bank]`. Approve each new **public** ID explicitly with `--allow-public-app ID` on the sync command. `uv run uiu backup` also refuses unclassified entries.

On a push, **`--yes` alone never overwrites differing app data**. Review the preview before repeating with `--yes --force`. Sync checks every selected app before the first write, then applies settings and restores changed backups in order. If a step fails, sync stops without undoing completed steps. Preview again to see what remains. `uv run androidctl revert` covers profile writes only; app undo files are full pre-import exports in `.state/ui/<package>/`. Keep them private and use the app's own import to recover.

## Per-phone setup

Some apps need manual setup before you can run their UI steps.

- **Shizuku-Next**: finish the welcome screens and apply the profile first. With USB debugging connected, run `uv run uiu setup --app moe.shizuku.privileged.api` to grant and verify `WRITE_SECURE_SETTINGS` and configure startup and Watchdog.
- **Mindful**: set the screen time limits and bedtime.
- **MicroG**: run the self-check.
- **Orbot**: start it and enable VPN mode.
- **Aurora Store**: tap **Anonymous** on the splash screen; the status moves from "Requesting new session" to "Verifying new session" and lands on the grid. Nothing is typed.
- **Brave**: choose your autofill provider in Android and finish Brave's first-run prompts. Run `uv run uiu setup --app com.brave.browser` to use Android autofill, turn off password saving, automatic sign-in and usage reports, and enable Aggressive Shields, cookie notice blocking and Night Mode. Brave may restart. The [browser policy](../policy/data/brave/app.py) sets Brave as the default when you apply the profile.
- **OsmAnd**: `uv run uiu restore --app net.osmand.plus` imports the stored `.osf` and selects **Replace all**. There is no automatic undo or comparison.
- **Round Sync**: `uv run uiu restore --app de.felixnuesse.extract` brings back config and triggers. The zip lives in `secrets/roundsync/roundsync.zip` because `rclone.conf` holds the WebDAV password; a phone without the backup has the remote but no password until it is typed once.

## Backups

Back up pictures and downloads, and run Round Sync to copy new backups to the server.

## App settings through their own UI

App preferences move through the app's own export and import, driven by walks in its file:

```
policy/data/<app>/app.py                  committed: package, install facts, device state, walks
policy/data/<app>/<export>.json           committed: the export, sensitive values zeroed
policy/data/<app>/<payload>.json          committed: a file the app imports, untouched
secrets/<app>/<export>.private.json       private: the values that were zeroed, SOPS-encrypted
secrets/<app>/<export>.zip                private: an export that cannot be split, SOPS-encrypted
```

A walk is Python built with `uiu.dsl`, and the module-level `APP` is the whole contract; a step that cannot run fails at load. Selectors are `text`, `id`, `desc`, `text_contains`, `class_name` (`class`, renamed) and `index`. See any `policy/data/*/app.py`.

Two trees: most recipes are public policy, while an export describes one person's phone. The private tree is `--secrets`, `ANDROID_SECRETS_DIR` or `./secrets`, in that order, and is its own git repository; a private app keeps `<app>/app.py` there in plaintext, and the store reads both trees.

`uv run uiu backup` encrypts private exports as SOPS binary envelopes using only the public age recipient in the private tree's `.sops.yaml`. Its SHA-256 is of the saved file, not the decrypted app state. Keep selector lists as plaintext policy in the private tree so a backup can split the export without a key.

Verification and restore decrypt private exports in memory and need the private `SOPS_AGE_KEY` from `secretspec.toml` (system keyring; `secretspec set SOPS_AGE_KEY` once per machine). Back up that key offline; see `secrets/README.md`.

The runner refuses to overwrite a file already on the phone and removes device files it can attribute to the current walk, even if the walk fails. If it cannot confirm cleanup, the command fails instead of reporting success.

App files, selector lists and undo copies under `.state/ui/<package>/` (pre-restore export at 0600) stay plaintext and must not be synced or committed.

Two lists decide what must not be published:

- `redact`: thrown away; exports zero it and restore empties the field.
- `private`: kept in the private tree; the public file keeps the zero, restore merges the half back, verify compares both, a missing file is refused.

A path is in one list, never both. `private` needs JSON and may name a file, the safer default because the list states which entries exist:

```json
"private": "private.json"
```

A plain path moves one value; an identity (`apps[id=com.example.bank]`) moves one element and leaves the rest public. A duplicate identity or a path crossing a list is refused. An absent plain path only warns. A missing identity blocks saving a backup, but a fresh phone that lacks it can still be compared and restored from a complete backup. `volatile` masks self-changing fields and `sort` orders lists whose order is meaningless.

```sh
uv run uiu list                                         # recipes and stored exports
uv run uiu setup --app moe.shizuku.privileged.api       # Shizuku-Next startup and watchdog
uv run uiu setup --app com.aurora.store                  # run the in-app setup walk
uv run uiu setup --app org.fossify.phone                 # turn off dialpad vibrations and beeps
uv run uiu setup --app com.sec.android.app.clockpackage  # 05:40 weekday alarm
uv run uiu setup --app com.android.settings              # Sleeping Do Not Disturb rule
uv run uiu setup --app md.obsidian                       # Nextcloud sync plugin
uv run uiu setup --app deckers.thibault.aves.libre       # default photo viewer on One UI
uv run uiu backup --app eu.ottop.yamlauncher             # export and store
uv run uiu verify --app eu.ottop.yamlauncher             # re-export and diff
uv run uiu restore --app eu.ottop.yamlauncher            # guarded import
```

Run the Aves setup after installing Aves Libre on the Samsung phone. It sets and checks the photo viewer without changing video defaults. If another viewer is already the default, clear that app's defaults first in **Settings > Apps > [viewer] > Set as default**. Samsung Camera's thumbnail still targets Samsung Gallery. With Samsung Gallery disabled, review your shots in **Aves Libre > Albums > Camera**.

Obsidian's vault must be named like the desktop's, because that name is the remote folder; the first sync pulls notes, attachments and plugin settings. The engine is `uiu` (`uv run uiu`), driving uiautomator2 as the shell user. A step is one action: `launch`, `tap`, `type`, `clear`, `wait`, `key`, `scroll`, `sleep`, `pull`, `push`, `capture`, `assert`, `shell`, `ensure`, `if_absent`.

Probe JSON uses `textContains` and `class` for the Python selectors `text_contains` and `class_name`. `assert_checked`, `ensure` and checked waits normally require an actual checkable control, not just a label. `ensure` taps only on a mismatch and waits for confirmation. For Shizuku-Next 14.0.47's unlabelled switches, `ensure(..., thumb=True)` reads the thumb position from a strip of the switch image and stops if it cannot tell. `if_absent` also accepts an expected checked state. A plain `scroll` always swipes; use `uiu.workflows.scroll_to` to leave a visible target alone.

The shared picker waits for the DocumentsUI roots drawer, selects Downloads by title, waits for the drawer to close and selects the exact filename. It assumes English labels and the Google DocumentsUI resource IDs seen on the Samsung A56. OsmAnd's unlabelled drawer opener and Obsidian's gear and search field still use coordinates for a 1080×2340 screen. Allow for animation and import delays when adapting walks to another device. A `newest` pull accepts only one newly created matching file, never an old export.

`uv run uiu restore` exports the current state first and stops if it matches. Otherwise it reports drift, saves the full original export at mode 0600, and refuses without `--force`. After importing it exports again and reports success only on a match. ZIPs compare by member content, not timestamps. **Restore-only recipes such as HeliBoard and OsmAnd push without a comparison, undo copy or post-import verification.** Back these up manually first. A lock or biometrics gate can block a walk.

Write a walk by probing, not guessing:

```sh
uv run uiu probe --launch dev.imranr.obtainium/.MainActivity --clear \
  --tap '{"desc": "Settings"}' --tap '{"desc": "Import/export"}'
```

The probe prints the exact selector per control. Flutter apps (Obtainium is one) put labels in `content-desc`, reported as `desc`, so a `text` selector misses them. `--step` takes a step as JSON for what `--tap` cannot express. Apps with no export use `capture`, writing the screens as XML into `<secrets>/<app>/captures/`, a record to diff against, not a replay.

## Apps no longer installed

Kept for reference:

- AccuBattery
- Simple-Flag-Secure: screenshots and recording with FLAG_SECURE; caused a boot failure.
- Basic Call Recorder: stopped working on Android 15 and 16. Replaced by ShizuCallRecorder.
- VSCodroid: VS Code on Android.
- Niimbot: companion app for a label printer.
- 1688 and Taobao idlefish.
- Termux: no use for it.
- mLauncher: buggy search; replaced by EasyLauncher, then Yam Launcher.
- KeePassDX and Key Driver: the hardware key driver did not work properly.
- AdAway: does not work with KernelSU.
- Super Backup: used for scheduled contact, message and call history backups.
- APKPure
- Cinema-FV5
- Filmic Pro
- Lucky Patcher
- RHVoice: download the English voice, then Settings, Accessibility, Text-to-speech output, Preferred engine, select it again to activate.
- BetterBatteryStats
- Shelter: work profile sandboxing, now built in.
- Island: unmaintained, replaced by Shelter.
