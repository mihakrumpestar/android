"""Find app.py in policy and private trees, and bind exports to one phone.

Declarations and selector lists are plaintext policy. Exports stay encrypted
in the private tree except for the public half of a split export.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

from . import DEFAULT_APPS, DEFAULT_SECRETS, DEFAULT_STATE, artifacts, split, vault
from .recipe import APP_FILE, Recipe, RecipeError, load_private, valid_package
from .spec import App, parse


class StoreError(RuntimeError):
    """A tree that is missing, misplaced, or not text an app file can use."""


@dataclass
class TemporaryExport(Recipe):
    """Comparison-only export, never a source of policy for permanent publication."""

    raw: bytes | None = field(default=None, repr=False)
    missing_private: tuple[str, ...] = field(default=(), repr=False)


def present_fields(recipe: Recipe) -> list[str]:
    """Only a live comparison can distinguish absent entries from a lost overlay."""
    if isinstance(recipe, TemporaryExport) and recipe.missing_private:
        return [name for name in recipe.private if name not in recipe.missing_private]
    return recipe.private


@dataclass
class Store:
    apps: Path | str = DEFAULT_APPS
    secrets: Path | str | None = None
    state: Path | str = DEFAULT_STATE

    def __post_init__(self) -> None:
        self.apps = Path(self.apps)
        self.secrets = Path(
            self.secrets or os.environ.get("ANDROID_SECRETS_DIR") or DEFAULT_SECRETS
        )
        self.state = Path(self.state)

    def data_root(self) -> Path:
        """The private export root, refused when it overlaps the policy tree."""
        return _outside(
            Path(self.secrets or DEFAULT_SECRETS).resolve(),
            Path(self.apps).resolve(),
            "export root",
        )

    def state_root(self) -> Path:
        """Undo copies are plaintext even at 0600. Keep them out of both trees."""
        state = Path(self.state).resolve()
        _outside(state, Path(self.apps).resolve(), "state root")
        secrets = self.data_root()
        if _within(state, secrets):
            raise StoreError(
                f"the state root {state} is inside the private tree {secrets};"
                " an undo copy is plaintext, so it must not sit under the encrypted root"
            )
        if _within(secrets, state):
            raise StoreError(
                f"the state root {state} contains the private tree {secrets};"
                " an undo copy is plaintext, so the encrypted root must not sit inside it"
            )
        return state

    def all(self) -> tuple[list[App], list[RecipeError]]:
        """List valid apps alongside parse errors without decrypting selectors."""
        root = self.data_root()
        paths = app_files(self.apps, self.secrets)
        if not paths:
            raise StoreError(
                f"no app files under {Path(self.apps) / '*' / APP_FILE} or {root / '*' / APP_FILE}"
            )
        apps: list[App] = []
        errors: list[RecipeError] = []
        for path in paths:
            try:
                apps.append(_with_data(parse(path), root))
            except RecipeError as error:
                errors.append(error)
        return apps, errors

    def load(self, package: str, *, decrypt_selectors: bool = True) -> App:
        return self.load_many([package], decrypt_selectors=decrypt_selectors)[0]

    def load_many(
        self,
        packages: Sequence[str],
        *,
        decrypt_selectors: bool = True,
        declarations: list[App] | None = None,
    ) -> list[App]:
        """Check all declarations for duplicate IDs, but load selectors only on request."""
        if not packages:
            return []
        for package in packages:
            if not valid_package(package or ""):
                raise StoreError(f"not a package name: {package!r}")
        root = self.data_root()
        if not root.is_dir():
            raise StoreError(
                f"export root {root} is not a directory: clone the secrets repository"
                " into ./secrets, or pass --secrets"
            )
        if declarations is None:
            apps, errors = self.all()
            if errors:
                raise StoreError(str(errors[0]))
        else:
            # A combined profile + backup preview uses the same parsed files.
            apps = [_with_data(app, root) for app in declarations]
        index: dict[str, list[App]] = {}
        for app in apps:
            index.setdefault(app.package, []).append(app)
        selected = []
        for package in packages:
            matching = index.get(package)
            if not matching:
                raise StoreError(f'no app file declares package "{package}" under {self.apps}')
            if len(matching) > 1:
                names = ", ".join(str(app.dir) for app in matching)
                raise StoreError(
                    f'package "{package}" is declared by more than one app file: {names}'
                )
            found = matching[0]
            if found.recipe is not None:
                loaded = load_private(found.recipe, decrypt=decrypt_selectors)
                found = replace(found, recipe=loaded)
            selected.append(found)
        return selected

    def state_of(self, app: App) -> str:
        """Flag unsealed files on either side of a pair without needing a key."""
        recipe = app.recipe
        if recipe is None:
            return "policy only"
        if not recipe.artifact:
            return "captured" if has_capture(recipe) else "no captures"
        stored = recipe.artifact_path()
        overlay = recipe.private_path() if recipe.is_private else None
        state = "stored" if stored.is_file() else "missing"
        if _unsealed(recipe, stored) or (overlay is not None and _unsealed(recipe, overlay)):
            state += " plaintext"
        if overlay is not None:
            state += " +private" if overlay.is_file() else " no private half"
        if has_capture(recipe):
            state += " +captures"
        return state

    def undo_path(self, app: App) -> Path:
        """Key undo copies by package ID because folder names can be reused."""
        recipe = app.recipe
        if recipe is None:
            raise StoreError(f"{app.package} has no screen walk, so no undo copy")
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        suffix = Path(recipe.artifact).suffix
        root = self.state_root()
        directory = root / "ui" / app.package
        if not directory.resolve().is_relative_to(root):
            raise StoreError("the undo directory is outside the state root")
        base = f"{stamp}-pre-restore"
        path = directory / f"{base}{suffix}"
        # A refused restore and its --force retry may share a timestamp.
        attempt = 1
        while path.exists():
            path = directory / f"{base}-{attempt}{suffix}"
            attempt += 1
        return path


def app_files(apps: Path | str = DEFAULT_APPS, secrets: Path | str | None = None) -> list[Path]:
    """Reject shadowed folders. Custom app trees only use explicit private roots."""
    store = Store(apps=apps, secrets=secrets)
    root = store.data_root()
    paths = list(Path(store.apps).glob(f"*/{APP_FILE}"))
    paired = secrets is not None or Path(store.apps).resolve() == Path(DEFAULT_APPS).resolve()
    if paired and root.is_dir():
        paths.extend(root.glob(f"*/{APP_FILE}"))
    paths.sort(key=lambda path: path.parent.name)
    other = None
    for path in paths:
        name = path.parent.name
        if other is not None and other.parent.name == name:
            raise StoreError(
                f"the app folder {name} exists in both trees: {other} and {path};"
                " a private app file replaces the public one, so remove the duplicate"
            )
        other = path
    return paths


def _with_data(app: App, root: Path) -> App:
    """Bind a copy to the export tree without changing the parsed declaration."""
    if app.recipe is None:
        return app
    data = root / app.name
    recipe = replace(
        app.recipe,
        dir=app.dir,
        data_dir=data,
        vault=vault.Vault(root=root),
        # Only the public half of a split export lives beside the declaration.
        blob_dir=app.dir if app.recipe.is_private else data,
    )
    return replace(app, recipe=recipe)


def _within(child: Path, parent: Path) -> bool:
    """Include the parent itself and normalize any '..' segments."""
    relative = Path(os.path.relpath(child, parent))
    return not relative.parts or relative.parts[0] != ".."


def _outside(root: Path, apps: Path, what: str) -> Path:
    """Refuse a directory that contains, or sits inside, the policy tree."""
    if _within(root, apps):
        raise StoreError(
            f"the {what} {root} is inside the policy tree {apps};"
            " an export must not sit where a commit can publish it"
        )
    if _within(apps, root):
        raise StoreError(f"the {what} {root} contains the policy tree {apps}")
    return root


def _unsealed(recipe: Recipe, path: Path) -> bool:
    """Whether a stored file the vault covers is not a SOPS envelope."""
    if recipe.vault is None or not recipe.vault.covers(path) or not path.is_file():
        return False
    try:
        return not vault.encrypted(path.read_bytes())
    except OSError:
        return False


def has_capture(recipe: Recipe) -> bool:
    directory = recipe.capture_path()
    return directory.is_dir() and any(entry.is_file() for entry in directory.iterdir())


def artifact_digest(recipe: Recipe, path: Path | None = None) -> str:
    """Ignore app-stamped export times and other declared noise."""
    return content_digest(recipe, vault.read(recipe, path or recipe.artifact_path()))


def content_digest(recipe: Recipe, body: bytes) -> str:
    """Hash a known plaintext payload, rejecting unreadable archive backups."""
    canonical = artifacts.validate_export(recipe.artifact, body)
    if canonical is None:
        canonical = artifacts.canonical(body, recipe.volatile, recipe.sort, omit=recipe.omit)
    return artifacts.digest(canonical)


def state_digest(recipe: Recipe, artifact: Path | None = None) -> str:
    """Include the overlay so verification and restore notice private-only changes."""
    return content_digest(recipe, state_bytes(recipe, artifact))


def state_bytes(recipe: Recipe, artifact: Path | None = None) -> bytes:
    """Read the exact import payload, including any private overlay."""
    path = artifact or recipe.artifact_path()
    if not path.is_file():
        raise StoreError(
            f"stored artifact (run `uv run uiu backup --app {recipe.package}` first): {path} does not exist"
        )
    body = vault.read(recipe, path)
    if recipe.is_private:
        overlay = recipe.private_path()
        if not overlay.is_file():
            raise StoreError(
                f"the private half {overlay} is missing; this recipe needs it beside the artifact,"
                " and without it the state cannot be compared or restored"
            )
        body = split.merge_export(body, vault.read(recipe, overlay), present_fields(recipe))
    return body


def write_new_file(to: Path, body: bytes) -> None:
    """Preserve the only pre-restore record without exposing its private fields."""
    to.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Set permissions on creation: chmod afterwards leaves a readable window.
        descriptor = os.open(to, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as error:
        raise StoreError(f"writing {to}: the file already exists") from error
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(body)
    except BaseException:
        # A half-written undo copy would look like a record of the phone.
        to.unlink(missing_ok=True)
        raise
