import io
import shlex
import subprocess

import pytest
from support import REPO, FakeDevice, xml_node, xml_screen

from uiu import commands
from uiu.device import ShellResult
from uiu.runner import StepError
from uiu.store import Store

PACKAGE = "deckers.thibault.aves.libre"
AVES = PACKAGE + "/.MainActivity"
RESOLVER = "android/com.android.internal.app.ResolverActivity"
VIEWER_SCREEN = xml_screen(xml_node(package=PACKAGE, id="android:id/content"))
CHOOSER_SCREEN = xml_screen(
    xml_node(text="Aves Libre", id="android:id/text1", package="android", clickable=True),
    xml_node(
        text="Always",
        id="android:id/button_always",
        package="android",
        bounds="[100,0,200,100]",
        clickable=True,
    ),
)


def photo_device(screens, activities, last_choice=AVES):
    """Run the recipe's shell logic with simulated Android command output."""
    opens = iter(activities)
    preferred = f"""<preferred-activities>
    <item name="{last_choice}" match="600000" always="false" set="0">
        <filter>
            <action name="android.intent.action.VIEW" />
            <cat name="android.intent.category.DEFAULT" />
            <staticType name="image/*" />
        </filter>
    </item>
</preferred-activities>"""

    def reply(command):
        activity = shlex.quote(next(opens))
        program = (
            f"am() {{ printf 'Activity: %s\\n' {activity}; }}; "
            f"dumpsys() {{ printf '%s\\n' {shlex.quote(preferred)}; }}; " + command
        )
        result = subprocess.run(["sh", "-c", program], capture_output=True, text=True, check=False)
        return ShellResult(result.returncode, result.stdout + result.stderr)

    return FakeDevice(screens, reply=reply)


def setup(secrets, device):
    store = Store(apps=REPO / "policy" / "data", secrets=secrets)
    return commands.setup(store, PACKAGE, None, device=device, out=io.StringIO())


def test_aves_setup_sets_and_checks_the_photo_default(tmp_path):
    device = photo_device(
        [CHOOSER_SCREEN, VIEWER_SCREEN, CHOOSER_SCREEN], [RESOLVER, RESOLVER, AVES]
    )

    assert setup(tmp_path, device) == 0
    assert device.taps == [(50, 50), (150, 50)]
    assert all("-t 'image/*'" in command for command in device.shells)


def test_aves_setup_does_not_tap_when_already_the_default(tmp_path):
    device = photo_device(VIEWER_SCREEN, [AVES, AVES, AVES])

    assert setup(tmp_path, device) == 0
    assert device.taps == []


def test_aves_setup_does_not_commit_a_different_chooser_selection(tmp_path):
    device = photo_device(
        [CHOOSER_SCREEN, VIEWER_SCREEN, CHOOSER_SCREEN],
        [RESOLVER, RESOLVER],
        last_choice="example.viewer/.PhotoActivity",
    )

    with pytest.raises(StepError, match="Aves Libre is not the chooser selection"):
        setup(tmp_path, device)

    assert device.taps == [(50, 50)]


def test_aves_setup_fails_if_the_default_did_not_stick(tmp_path):
    device = photo_device(
        [CHOOSER_SCREEN, VIEWER_SCREEN, CHOOSER_SCREEN], [RESOLVER, RESOLVER, RESOLVER]
    )

    with pytest.raises(StepError, match="Aves Libre was not saved as the default photo viewer"):
        setup(tmp_path, device)
