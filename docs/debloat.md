# Debloat

Debloating means disabling preinstalled apps. It applies to the stock work phone. The custom-ROM phone ships fewer apps, but the tool is the same for both: it reports facts and applies only what you approve.

## Reading the device

```sh
uv run androidctl report   # installed packages and the facts behind a keep/kill call
uv run androidctl health   # launcher, keyboard, roles, crash buffer
```

## Disabling

Run the list against the phone:

```sh
uv run androidctl disable policy/packages.txt --dry-run   # preview
uv run androidctl disable policy/packages.txt             # apply
uv run androidctl restore                                 # roll back the newest snapshot
```

`disable` snapshots first and prints the device's own message when a package refuses. `restore` puts back everything the snapshot had enabled, so packages you disabled yourself stay disabled.

`skills/android-debloat/SKILL.md` has the guidance an agent follows to read the report and explain packages to you. You make the call.

### Package lists

`policy/packages.txt` records the full disabled package set observed on the stock Galaxy A56 (`SM-A566B`, firmware `A566BXXSFDZK1`, user 0). Play Services (`com.google.android.gms`) is left out so DRAJV can use it. A package that is not listed is left alone, not automatically enabled.

The tool skips any package that is already disabled, including packages disabled by default or until first use. Applying the list disables any listed package that is currently enabled. Review the dry run and set up replacement apps before applying this list after a reset.

The list names only packages that exist on the firmware it targets. An absent package is reported as drift, not a failure. Delete it rather than leaving it to fail forever.

Samsung Keyboard is not in the list. Samsung protects the package: `pm disable-user` fails and the app's Disable button is greyed out. The system also re-adds its IME to `secure/enabled_input_methods`, so the keyboard stays listed; HeliBoard is the default. Its clipboard access is denied in `policy/data/samsungkeyboard/app.py`, which stops the "pasted from your clipboard" notice. The same profile entry keeps Google voice input out of the enabled list.

### Reading the report

```
state    tier             shared uid         sdk  rating       role    package
enabled  system/priv-app  android.uid.system  37  Recommended  -       com.samsung.android.fmm
enabled  system/priv-app  -                   37  Advanced     -       com.samsung.android.themestore
```

**shared uid** matters most. On a stock Samsung, 87 packages share `android.uid.system`, so disabling one changes behaviour for all of them and the symptom will not name it. The two rows above share nothing except a rating list that ranks them backwards.

**rating** is an [upstream](https://github.com/Universal-Debloater-Alliance/universal-android-debloater-next-generation) opinion, fetched from `main` and revalidated on each run. Good for descriptions, not a verdict.

## Why only disable

Measured on Android 17:

| Package lives in | `pm uninstall --user 0` | Result |
| --- | --- | --- |
| `/system`, `/system_ext`, `/product`, `/vendor`, apex | refused | `only root can delete system app for a particular user` |
| `/data/app` (removable preload) | succeeds | **APK deleted**, `install-existing` cannot restore it |

`uninstall` either does nothing or destroys a removable preload beyond recovery. `disable-user` is reversible, so it is the only verb in the toolchain.

## When something on the phone stops working

[Playbooks](playbooks.md) gives the fixed order of checks for failures that recur after debloating. The cases: nothing handles an action any more, a control sits under the status bar, an app cannot see files, an OEM picker opens and closes, an app has no scripting interface, and commands that report success and do nothing. Start there before requerying anything by hand.
