"""Run recipe steps against a shared screen snapshot.

A dump costs about 150 ms. Reuse a matched wait's dump for the following tap,
but invalidate it whenever the screen could change.
"""

from __future__ import annotations

import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from xml.etree import ElementTree

from . import publication
from .device import DeviceError, UiDevice, _parse_screen, first_line
from .recipe import Recipe, Step
from .thumb import thumb_target
from .transfer import Transfers, export_paths, merge_file
from .tree import Node, Selector, TreeError, hit_target, resolve

__all__ = [
    "Runner",
    "StepError",
    "Transfers",
    "dump",
    "export_paths",
    "indent_xml",
    "merge_file",
    "run",
    "selector_of",
    "tap",
]


def selector_of(step: Step) -> Selector:
    """Hand-built steps can bypass selector validation."""
    if step.selector is None:
        raise DeviceError(f"{step.kind} has no selector")
    return step.selector


def _checked_target(nodes: list[Node], node: Node) -> Node:
    target = hit_target(nodes, node)
    if not target.checkable:
        raise DeviceError("the matched row has no checkable control")
    return target


def _match(runner: Runner, step: Step) -> tuple[list[Node], Node]:
    nodes, _ = runner.snapshot()
    return nodes, resolve(nodes, selector_of(step))


class StepError(RuntimeError):
    """A step that could not run, carrying its position and the step itself."""

    def __init__(self, position: int, step: Step, cause: Exception):
        self.position: int = position
        self.step: Step = step
        self.cause: Exception = cause
        super().__init__(f"step {position + 1} ({step.kind}): {cause}")


def run(device: UiDevice, recipe: Recipe, steps: list[Step], trace: bool = False) -> None:
    """Preflight fixed paths and glob baselines before force-stopping the app."""
    worker = Runner(device, recipe)
    paths = worker.reserve_exports(steps)
    worker.reserve_newest_exports(steps)
    with tempfile.TemporaryDirectory(prefix="uiu-") as directory:
        worker.tmp = Path(directory)
        failure = None
        try:
            device.force_stop(recipe.package)
            device.wait_gone(recipe.package)
            worker.walk(steps, trace)
        except BaseException as error:
            failure = error
            raise
        finally:
            worker.clear_exports(paths, cause=failure)


class Runner(Transfers):
    def __init__(self, device: UiDevice, recipe: Recipe):
        super().__init__(device, recipe)
        self._screen: tuple[list[Node], str] | None = None

    def walk(self, steps: list[Step], trace: bool) -> None:
        for position, step in enumerate(steps):
            step = step.expand(self.recipe.artifact, self.recipe.package)
            began = time.monotonic()
            try:
                self.step(step)
            except Exception as error:
                raise StepError(position, step, error) from error
            if trace:
                elapsed = time.monotonic() - began
                print(
                    f"trace {position + 1:2d} {step.kind:<7} {elapsed:6.2f}s {step.summary()}",
                    file=sys.stderr,
                )

    def stale(self) -> None:
        self._screen = None

    def snapshot(self) -> tuple[list[Node], str]:
        if self._screen is None:
            body = self.device.dump()
            self._screen = _parse_screen(body), body
        return self._screen

    def step(self, step: Step) -> None:
        handler = getattr(self, "_" + step.kind, None)
        if handler is None:
            raise DeviceError(f'unknown step "{step.kind}"')
        handler(step)

    def _launch(self, step: Step) -> None:
        self.stale()
        self.device.launch(step.component, step.clear)

    def _tap(self, step: Step) -> None:
        nodes, _ = self.snapshot()
        try:
            node = resolve(nodes, selector_of(step))
        except TreeError:
            if step.optional:
                # The dialog is already absent, so the cached screen is still valid.
                return
            raise
        self._press(hit_target(nodes, node), step.duration)

    def _if_absent(self, step: Step) -> None:
        """Reuse the deciding dump either way. A failed read is not an absence."""
        nodes, _ = self.snapshot()
        try:
            node = resolve(nodes, selector_of(step))
        except TreeError:
            pass
        else:
            if step.checked is None or self._switch(step, nodes, node).checked == step.checked:
                return
        for child in step.steps:
            self.step(child)

    def _press(self, target: Node, duration: int = 0) -> None:
        x, y = target.bounds.centre
        self.stale()
        if duration > 0:
            self.device.long_press(x, y, duration)
        else:
            self.device.tap(x, y)

    def _type(self, step: Step) -> None:
        if step.selector is not None:
            nodes, node = _match(self, step)
            self._press(hit_target(nodes, node))
        # Typing even without a tap can change the field's label or row layout.
        self.device.set_text(step.text)
        self.stale()

    def _clear(self, step: Step) -> None:
        nodes, node = _match(self, step)
        self._press(hit_target(nodes, node))
        self.device.clear_text()
        _, node = _match(self, step)
        if not node.text:
            return
        # The key fallback can leave text behind; the field tells us how many deletes.
        left = len(node.text)
        self.device.shell(["input", "keyevent"] + ["KEYCODE_DEL"] * left)
        self.stale()
        _, node = _match(self, step)
        if node.text:
            raise DeviceError(f'field still holds "{node.text}" after deleting {left} characters')

    def _wait(self, step: Step) -> None:
        selector = selector_of(step)
        deadline = time.monotonic() + step.timeout
        last: Exception
        while True:
            try:
                nodes, _ = self.snapshot()
                node = resolve(nodes, selector)
                if step.absent:
                    last = DeviceError(f"{selector} is still on screen")
                elif step.checked is None:
                    return
                else:
                    now = self._switch(step, nodes, node).checked
                    if now == step.checked:
                        return
                    last = DeviceError(
                        f"checked is still {str(now).lower()}, want {str(step.checked).lower()}"
                    )
            except TreeError as error:
                if step.absent:
                    return
                last = error
            except DeviceError as error:
                # A failed read or a half-painted row proves nothing.
                last = error
            if time.monotonic() > deadline:
                raise DeviceError(f"waited {step.timeout:.0f}s: {last}") from last
            # Avoid flooding the app's UI thread with dumps while waiting.
            self.stale()
            time.sleep(0.15)

    def _key(self, step: Step) -> None:
        self.stale()
        self.device.key(step.code)

    def _shell(self, step: Step) -> None:
        # A command can change the screen.
        self.stale()
        result = self.device.shell(step.command)
        if not result.ok:
            raise DeviceError(f"shell {step.command}: {first_line(result.output)}")

    def _scroll(self, step: Step) -> None:
        self.stale()
        width, height = self.device.screen_size()
        x = width // 2
        near, far = height * 3 // 4, height // 4
        start, end = (far, near) if step.direction == "up" else (near, far)
        for _ in range(step.times):
            self.device.swipe(x, start, x, end, 300)
            # Don't outrun lazy-loaded pages.
            time.sleep(1.0)
            if step.selector is not None and self._present(step.selector):
                return
        if step.selector is not None:
            raise DeviceError(
                f"scrolled {step.times} time(s) {step.direction} without finding {step.selector}"
            )

    def _present(self, selector: Selector) -> bool:
        self.stale()
        try:
            nodes, _ = self.snapshot()
            resolve(nodes, selector)
        except (TreeError, DeviceError):
            return False
        return True

    def _sleep(self, step: Step) -> None:
        self.stale()
        time.sleep(step.seconds)

    def _capture(self, step: Step) -> None:
        _, body = self.snapshot()
        directory = self.recipe.capture_path()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / (step.name + ".xml")
        publication.write_capture(self.recipe, path, indent_xml(body).encode())

    def _assert(self, step: Step) -> None:
        nodes, node = _match(self, step)
        target = _checked_target(nodes, node)
        if target.checked != step.checked:
            raise DeviceError(
                f"checked is {str(target.checked).lower()}, want {str(step.checked).lower()}"
            )

    def _switch(self, step: Step, nodes: list[Node], node: Node) -> Node:
        if step.thumb:
            return thumb_target(self.device, self.recipe.package, nodes, node)
        return _checked_target(nodes, node)

    def _ensure(self, step: Step) -> None:
        nodes, node = _match(self, step)
        target = self._switch(step, nodes, node)
        if target.checked == step.checked:
            # A second tap would undo the previous run.
            return
        self._press(target)
        # A repaint may temporarily hide the switch. Poll it, never tap it twice.
        self._wait(replace(step, timeout=5))


def dump(device: UiDevice) -> list[Node]:
    """The current screen, parsed, for a probe that runs no recipe."""
    return _parse_screen(device.dump())


def tap(device: UiDevice, selector: Selector, timeout: float = 15.0) -> None:
    """Wait for a previous tap or cold app to finish painting before tapping."""
    deadline = time.monotonic() + timeout
    while True:
        nodes = dump(device)
        try:
            node = resolve(nodes, selector)
        except TreeError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.25)
            continue
        device.tap(*hit_target(nodes, node).bounds.centre)
        return


def indent_xml(body: str) -> str:
    """Re-indent a dump so a capture is readable and diffable."""
    root = ElementTree.fromstring(body)
    ElementTree.indent(root, space="  ")
    return ElementTree.tostring(root, encoding="unicode") + "\n"
