"""Replay Shizuku-Next setup, including settings the experimental switch changes."""

import pytest
from support import REPO, FakeDevice, xml_node, xml_screen

from uiu import runner, spec
from uiu.device import ShellResult

PACKAGE = "moe.shizuku.privileged.api"


def label(text, y):
    return xml_node(text=text, package=PACKAGE, bounds=f"[100,{y},700,{y + 60}]")


def switch(text, y):
    def view(x, y, width, height, clickable=False):
        return xml_node(
            cls="android.view.View",
            package=PACKAGE,
            clickable=clickable,
            bounds=f"[{x},{y},{x + width},{y + height}]",
        )

    return view(40, y, 1000, 180, True) + label(text, y) + view(844, y + 45, 146, 90)


def startup(method):
    return xml_screen(
        switch("Start on boot", 300),
        switch("Watchdog", 500),
        switch("Disable USB debugging", 700),
        switch("Disable wireless debugging", 900),
        label("Default start method", 1100),
        label(method, 1180),
        switch("Allow ADB fallback", 1300),
        switch("Disable Developer options", 1500),
    )


@pytest.mark.parametrize("initial", ["fresh", "configured", "wrong-method", "tcp-open"])
def test_shizuku_setup_preserves_matching_switches(initial, ui_clock):
    recipe = spec.parse(REPO / "policy/data/shizuku/app.py").recipe
    assert recipe is not None
    settings = xml_screen(
        label("Startup", 300), label("Wireless debugging", 600), label("Appearance", 900)
    )
    bottom = xml_screen(
        switch("Wait for Wi-Fi", 1000), switch("Start without Wi-Fi (experimental)", 1400)
    )
    fresh = initial == "fresh"
    wrong = initial == "wrong-method"
    screens = [
        xml_screen(xml_node(desc="Settings")),
        settings,
        *[startup("Wireless" if fresh or wrong else "Without Wi-Fi")] * (3 if fresh else 1),
        *[bottom] * (2 if fresh else 1),
    ]
    if wrong:
        screens.extend(
            [
                startup("Wireless"),
                xml_screen(label("Without Wi-Fi", 1200), label("Cancel", 1540)),
            ]
        )
    wireless = xml_screen(switch("TCP mode", 400), label("TCP port", 700))
    screens.extend(
        [
            startup("Without Wi-Fi"),
            xml_screen(label("Appearance", 300)),  # Settings restored at the bottom.
            settings,
            wireless,
        ]
    )
    if initial == "tcp-open":
        screens.append(
            xml_screen(
                label(
                    "The TCP port will be closed immediately. "
                    "You will need Wi-Fi to turn on TCP mode again. Continue?",
                    1100,
                ),
                label("OK", 1350),
            )
        )
    if fresh or initial == "tcp-open":
        screens.append(wireless)

    def reply(command):
        if not isinstance(command, str) or not command.startswith("screencap |"):
            return None
        # Decode the actual strip requested by the recipe. Enabling the
        # experiment automatically turns off Wait for Wi-Fi and enables TCP.
        y = int(command.split(" -j ")[1].split()[0]) // 4 // 1080 - 63
        experiment = not fresh or (917, 1490) in device.taps
        checked = {
            300: not fresh or (917, 390) in device.taps,
            400: (fresh or initial == "tcp-open") and (540, 490) not in device.taps,
            500: not fresh or (917, 590) in device.taps,
            1000: not experiment,
            1400: experiment,
        }.get(y, False)
        thumb = range(88, 120) if checked else range(26, 58)
        pixels = ["ff102030" if i in thumb else "ffaabbcc" for i in range(146)]
        return ShellResult(0, "1080 2340 1 1\n" + " ".join(pixels))

    device = FakeDevice(screens, reply=reply)
    runner.run(device, recipe, recipe.setup)

    assert device.launched == [(PACKAGE + "/moe.shizuku.manager.MainActivity", False)]
    assert "{{" not in device.shells[0]
    assert f"pm grant {PACKAGE} android.permission.WRITE_SECURE_SETTINGS" in device.shells[0]
    changes = [(917, 390), (917, 590), (917, 1490)] if fresh else []
    if wrong:
        changes = [(400, 1130), (400, 1230)]
    tcp = [(540, 490)] if fresh or initial == "tcp-open" else []
    if initial == "tcp-open":
        tcp.append((400, 1380))
    assert device.taps == [(50, 50), (400, 330), *changes, (400, 630), *tcp]
