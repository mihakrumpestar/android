# Shared setup

Apps and settings every phone gets. Debloat the stock phone first, see [Debloat](debloat.md).

## Apps

Obtainium is the only app store; its export is the app list. `task ui-backup -- --app dev.imranr.obtainium` stores it in `policy/data/obtainium/obtainium.json`, dropping versions, changelogs, timestamps and asset lists and ordering apps by package id; Obtainium refills the rest on its next check. `task ui-restore -- --app dev.imranr.obtainium` brings it back, and each app installs from it.

Use the repo task for backups. In Obtainium's **Settings → Import/export**, turn off **Automatically export on changes** and **Export installed apps only**, and set **Include settings: All**. Use **Pick export directory** to select `uiu-backup-tmp/obtainium` in internal storage, outside Downloads and any synced folder. The walk checks that it is Obtainium's only writable folder grant, removes the temporary export after copying it, and leaves the device-specific folder out of the saved settings.

Fresh phone: enable USB debugging, attach the cable, run `task init`. It reads `policy/init.txt`, installs Shizuku-Next and Obtainium, verifies each APK, and starts Shizuku's server over USB so Obtainium installs every app through it. Keep the cable until it prints `started`.

```sh
task install -- dev.imranr.obtainium
task install -- dev.imranr.obtainium --dry-run
```

An app is one directory under `policy/data` with one `app.py`: package id written once at the top, release facts, device state, screen walks.

```python
from uiu.dsl import app

APP = app(
    package="org.ironfoxoss.ironfox",
    install={
        "release": "https://api.github.com/repos/ironfox-oss/IronFox/releases/latest",
        "checksum": "asset",
        "assets": {"universal": "IronFox.apk"},
    },
    roles={"android.app.role.BROWSER": "IronFox is the browser"},
    permissions={"android.permission.POST_NOTIFICATIONS": ("granted", "update notices")},
)
```

The release URL must end in `/releases/latest`; `assets` maps an ABI to a release file with a `universal` fallback; `checksum` is `asset` for the publisher's `.sha256` or `digest` for GitHub's; `start` is optional; no `install` means the app arrives another way. Adding an app is adding a directory.

## Settings

`policy/profile.conf` holds device settings, each app file holds its own. Together they are one declaration, a duplicate key is an error, and one snapshot covers both.

```sh
task apply            # dry run
task apply -- --yes   # write
task verify           # report drift
task revert           # restore the values captured before the last apply
```

`apply -- --yes` grants every permission, app op, role and doze entry across `policy/data/*/app.py` in one run and enables the services named in `profile.conf`. The section picks the store:

- `system`, `secure`, `global`: the Settings provider.
- `telephony` and the listed DeviceConfig namespaces: DeviceConfig.
- `permissions`, `appops`, `role`, `deviceidle`, `standby`, `locale`, `applinks`, `applinks_domain`, `applinks_selection`: their own service.

An unknown section is an error. App-scoped keys name the package (`<package>:<permission>` for permissions, app ops and domains, the package alone otherwise); an entry for a package not installed for user 0 is skipped and counted, so one file covers both phones.

Every write is read back, because the platform sometimes accepts one and ignores it. A key is `explicit` (apply writes, revert restores), `implicit` (derived; apply writes, revert resets) or `unset` (nothing stored, which is how a typo shows up). DeviceConfig rejects unknown keys; the Settings provider echoes them back, so a vendor key can read as matching while the UI ignores it, and a setting that matters on one phone belongs in a per-phone file.

Preferences under `/data/data/<package>` need root, so a profile stops at platform state; apps keeping files under `/sdcard/Android/data/<package>/` are the exception, which is how Obtainium's list moves.

## Steps no command can do

By hand, once per phone; everything else is a command above or a walk (`task ui-setup -- --app <package>`, `task ui-restore -- --app <package>`).

- **Shizuku-Next**: grant auto-start, enable Start on boot, allow Background processes; Android 12+ otherwise kills the boot-started server. `WRITE_SECURE_SETTINGS` is an install permission, so `apply` cannot verify it:

  ```sh
  adb shell pm grant moe.shizuku.privileged.api android.permission.WRITE_SECURE_SETTINGS
  ```

- **Mindful**: set the screen time limits and bedtime.
- **MicroG**: run the self-check.
- **Orbot**: start it and enable VPN mode.
- **Aurora Store**: tap **Anonymous** on the splash screen; the status moves from "Requesting new session" to "Verifying new session" and lands on the grid. Nothing is typed.
- **IronFox**: add-on pages are GeckoViews the engine cannot read, so install two add-ons by hand; open each link inside IronFox, tap **Add to Firefox**, then **Add**:
  - `https://addons.mozilla.org/android/addon/istilldontcareaboutcookies/`
  - `https://addons.mozilla.org/android/addon/darkreader/`

  They appear under **Extensions** (in the `⋮` menu and Settings), not "Add-ons"; the install switch and Brave as default search engine are set by the setup walk.
- **OsmAnd**: restore a `.osf` from the phone-sync folder: map screen > bottom-left menu > Settings > **Import/export** > **Import from file** > pick the `.osf` > tick three rows (**Continue** stays disabled until one is ticked) > **Continue** > **Replace all** > **Restart**.
- **Round Sync**: `task ui-restore -- --app de.felixnuesse.extract` brings back config and triggers. The zip lives in `secrets/roundsync/roundsync.zip` because `rclone.conf` holds the WebDAV password; a phone without the backup has the remote but no password until it is typed once.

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

`task ui-backup` encrypts private exports as SOPS binary envelopes using only the public age recipient in the private tree's `.sops.yaml`. Its SHA-256 is of the saved file, not the decrypted app state. Keep selector lists as plaintext policy in the private tree so a backup can split the export without a key.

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

A plain path moves one value; a path with an identity (`apps[id=com.example.bank]`) moves one element and leaves the rest public. An identity matching nothing fails, a plain path the app may omit only warns, and a path crossing a list is refused. Neither list handles a value whose path changes with your data. `volatile` names self-changing fields, `sort` names lists whose order is meaningless, so exports compare equal.

```sh
task ui-list                                  # app files and whether an export is stored
task ui-setup -- --app com.aurora.store       # run the in-app setup walk
task ui-setup -- --app org.fossify.phone       # turn off dialpad vibrations and beeps
task ui-setup -- --app com.sec.android.app.clockpackage  # 05:40 weekday alarm
task ui-setup -- --app com.android.settings              # Sleeping Do Not Disturb rule
task ui-setup -- --app md.obsidian                       # Nextcloud sync plugin
task ui-setup -- --app deckers.thibault.aves.libre       # default photo viewer on One UI
task ui-backup -- --app eu.ottop.yamlauncher  # export and store
task ui-verify -- --app eu.ottop.yamlauncher  # re-export and diff
task ui-restore -- --app eu.ottop.yamlauncher # push the stored export back
```

Run the Aves setup after installing Aves Libre on the Samsung phone. It sets and checks the photo viewer without changing video defaults. If another viewer is already the default, clear that app's defaults first in **Settings > Apps > [viewer] > Set as default**. Samsung Camera's thumbnail still targets Samsung Gallery. With Samsung Gallery disabled, review your shots in **Aves Libre > Albums > Camera**.

Obsidian's vault must be named like the desktop's, because that name is the remote folder; the first sync pulls notes, attachments and plugin settings. The engine is `uiu` (`uv run uiu`), driving uiautomator2 as the shell user, so nothing is installed on the device. A step is one action: `launch`, `tap`, `type`, `clear`, `wait`, `key`, `scroll`, `sleep`, `pull`, `push`, `capture`, `assert`, `shell`, `ensure`, `if_absent`.

Selectors use `text`, `id`, `desc` or `textContains` plus `index`, never coordinates. `type` without a selector fills the focused field, for unlabelled search boxes. `launch` with `"clear": true` starts at the root screen; `pull` with `"newest": true` waits for the newest glob match. Repeated runs stay safe: `ensure` taps only when the state differs, `if_absent` runs a block only when nothing matches, `wait` takes `checked` or `absent`, `scroll` takes `until`. A webview control without a label needs `shell` and `input tap`; only Obsidian does this, for the drawer's gear, assuming 1080x2340.

Restore with a backup exports the current state first and stops if it matches; otherwise it prints the diff, writes an undo copy to `.state/ui/<package>/`, and refuses without `--force`. After the import it exports again and prints `restored` only on a match. Without a backup it pushes the stored file. A lock or biometrics gate blocks a recipe, so leave those apps off a driven phone. Exports compare by content, not bytes: `volatile` masked and `sort` ordered in JSON, zips member by member, so `task ui-verify` stays green.

Write a walk by probing, not guessing:

```sh
task ui-probe -- --launch dev.imranr.obtainium/.MainActivity --clear \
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
