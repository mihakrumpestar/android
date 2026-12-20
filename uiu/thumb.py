"""Read a Material switch whose Compose row omits accessibility checked state."""

from dataclasses import replace

from .device import DeviceError, UiDevice
from .tree import Node, hit_target


def thumb_target(device: UiDevice, package: str, nodes: list[Node], label: Node) -> Node:
    row = hit_target(nodes, label)
    if not package or label.package != package or row.package != package or not row.clickable:
        raise DeviceError("expected a clickable switch row in the target app")
    if row.checkable:
        if row.bounds.contains(*label.bounds.centre):
            return row
        raise DeviceError("unexpected checkable control beside switch label")

    # The title and switch can have different vertical centres on multi-line rows.
    candidates = []
    for node in nodes:
        box = node.bounds
        width, height = box.x2 - box.x1, box.y2 - box.y1
        if (
            node.package == package
            and node.class_name == "android.view.View"
            and not (node.text or node.desc or node.clickable)
            and label.bounds.x2 <= box.x1 < box.x2 <= row.bounds.x2
            and row.bounds.y1 <= box.y1 < box.y2 <= row.bounds.y2
            and height >= 20
            and 1.5 * height <= width <= 1.75 * height
        ):
            candidates.append(node)
    if len(candidates) != 1:
        raise DeviceError(f"expected one switch beside {label.text!r}, found {len(candidates)}")
    switch = candidates[0]
    return replace(switch, checked=_thumb_on_right(device, switch))


def _thumb_on_right(device: UiDevice, switch: Node) -> bool:
    box = switch.bounds
    width = box.x2 - box.x1
    screen_width, screen_height = device.screen_size()
    # Sample above the tick/minus glyph. Send only the 16-byte raw screencap
    # header and one line across the switch, never store the screen.
    y = box.y1 + (box.y2 - box.y1) // 5
    offset = 4 * (y * screen_width + box.x1)
    result = device.shell(
        "screencap | { dd bs=16 count=1 2>/dev/null | od -An -tu4; "
        f"od -An -v -tx4 -j {offset} -N {4 * width}; }}"
    )
    words = result.output.split()
    if (
        not result.ok
        or len(words) != 4 + width
        or words[:3] != [str(screen_width), str(screen_height), "1"]  # RGBA_8888
    ):
        raise DeviceError("cannot read the switch from this screen format")
    pixels = words[4:]

    # The centre shows the track. Only the side opposite the thumb matches
    # it, in either theme. Reject flat, moving or obscured controls.
    def colour(start: int) -> str:
        band = set(pixels[width * start // 100 : width * (start + 6) // 100])
        if len(band) != 1:
            raise DeviceError("switch thumb is not clearly visible")
        return band.pop()

    left, middle, right = colour(27), colour(47), colour(67)
    if left == right or middle not in (left, right):
        raise DeviceError("cannot determine switch thumb position")
    return left == middle
