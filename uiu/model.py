"""The data shared by the Python DSL, probe parser and runner."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path

from .tree import Selector
from .vault import Vault

APP_FILE = "app.py"


class RecipeError(ValueError):
    """A recipe file that cannot be run or cannot be compared."""


@dataclass(frozen=True)
class Step:
    kind: str
    component: str = ""
    clear: bool = False
    selector: Selector | None = None
    optional: bool = False
    duration: int = 0
    text: str = ""
    timeout: float = 0.0
    code: str = ""
    direction: str = ""
    times: int = 0
    seconds: float = 0.0
    source: str = ""
    target: str = ""
    newest: bool = False
    name: str = ""
    checked: bool | None = None
    thumb: bool = False
    absent: bool = False
    command: str = ""
    steps: tuple[Step, ...] = ()

    def expand(self, artifact: str, package: str) -> Step:
        def fill(value: str) -> str:
            return value.replace("{{artifact}}", artifact).replace("{{package}}", package)

        selector = self.selector
        if selector is not None:
            names = ("text", "resource_id", "desc", "text_contains", "class_name")
            selector = replace(selector, **{key: fill(getattr(selector, key)) for key in names})
        fields = ("component", "text", "code", "direction", "source", "target", "name", "command")
        return replace(
            self,
            **{key: fill(getattr(self, key)) for key in fields},
            selector=selector,
            steps=tuple(step.expand(artifact, package) for step in self.steps),
        )

    def summary(self) -> str:
        """The part of a step that a trace line or an error message needs."""
        if self.selector is not None:
            return str(self.selector)
        for value in (self.component, self.source, self.code, self.name, self.command):
            if value:
                return value
        if self.kind == "scroll":
            return f"{self.direction} x{self.times}"
        if self.kind == "sleep":
            return f"{self.seconds:g}s"
        return ""


@dataclass
class Recipe:
    package: str = ""
    artifact: str = ""
    volatile: list[str] = field(default_factory=list)
    omit: list[str] = field(default_factory=list)
    redact: list[str] = field(default_factory=list)
    private: list[str] = field(default_factory=list)
    private_file: str = ""
    sort: list[str] = field(default_factory=list)
    backup: list[Step] = field(default_factory=list)
    restore: list[Step] = field(default_factory=list)
    setup: list[Step] = field(default_factory=list)

    # Store-owned paths: app files cannot claim another app's directory.
    dir: Path | None = None
    data_dir: Path | None = None
    blob_dir: Path | None = None
    vault: Vault | None = None

    @property
    def name(self) -> str:
        return self.dir.name if self.dir is not None else ""

    @property
    def is_private(self) -> bool:
        return bool(self.private) or bool(self.private_file)

    def artifact_path(self) -> Path:
        return _join(self.blob_dir, self.artifact)

    def private_path(self) -> Path:
        return _join(self.data_dir, _stem(self.artifact) + ".private.json")

    def capture_folder(self) -> str:
        return _stem(self.artifact) + ".d" if self.artifact else "captures"

    def capture_path(self) -> Path:
        return _join(self.data_dir, self.capture_folder())

    def expand(self) -> Recipe:
        return replace(
            self,
            backup=[step.expand(self.artifact, self.package) for step in self.backup],
            restore=[step.expand(self.artifact, self.package) for step in self.restore],
            setup=[step.expand(self.artifact, self.package) for step in self.setup],
        )

    def with_data_dir(self, directory: Path) -> Recipe:
        # A temporary verify export stays outside the vault root.
        return replace(self, data_dir=directory, blob_dir=directory)

    def with_artifact(self, name: str) -> Recipe:
        return replace(self, artifact=name)


def _join(root: Path | None, name: str) -> Path:
    return (root / name) if root is not None else Path(name)


def _stem(artifact: str) -> str:
    return artifact.rsplit(".", 1)[0]
