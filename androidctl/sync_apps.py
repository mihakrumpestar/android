"""Compare selected app exports privately before accepting either direction."""

import io
from contextlib import contextmanager, redirect_stderr
from dataclasses import dataclass, replace

from uiu import commands as ui
from uiu import publication, runner, split, store, vault
from uiu.device import DeviceError, UiDevice
from uiu.recipe import Recipe
from uiu.spec import App

from .commands import CommandError


@contextmanager
def _quiet(package: str):
    # A failed walk can print the entire screen, selectors or a private diff.
    with redirect_stderr(io.StringIO()):
        try:
            yield
        except (publication.PublicationError, ui.CommandError) as error:
            # Guarded restore errors identify the conflict or the undo copy, not its contents.
            raise CommandError(str(error)) from None
        except runner.StepError as error:
            raise CommandError(
                f"{package}: step {error.position + 1} ({error.step.kind}) failed"
            ) from None
        except (OSError, ValueError, DeviceError, store.StoreError, vault.VaultError) as error:
            raise CommandError(
                f"{package}: {type(error).__name__}; check the backup and retry"
            ) from None


def _split_digest(recipe: Recipe) -> str:
    """Compare both halves separately: moving an existing row is also a change."""
    overlay = vault.read(recipe, recipe.private_path())
    # New selectors need not exist in yesterday's backup. Every existing private
    # value must still be covered, and the new export must match every identity.
    digest = store.content_digest(recipe, overlay)
    if not isinstance(recipe, store.TemporaryExport):
        selected = split.split_export(overlay, recipe.private, allow_missing=True)
        if store.content_digest(recipe, selected.private) != digest:
            raise CommandError(f"{recipe.package}: selectors no longer cover the saved overlay")
    return store.artifact_digest(recipe) + digest


def _stored(recipe: Recipe, to_phone: bool) -> str | None:
    path = recipe.artifact_path()
    sealed = recipe.private_path() if recipe.is_private else path
    if (
        not recipe.vault
        or not recipe.vault.covers(sealed)
        or sealed.is_symlink()
        or path.is_symlink()
    ):
        raise CommandError(f"{recipe.package}: unsafe backup path")
    if not path.exists() and not sealed.exists():
        return None
    if not vault.encrypted(sealed.read_bytes()):
        raise CommandError(f"{recipe.package}: private backup is not SOPS encrypted")
    return (
        _split_digest(recipe) if recipe.is_private and not to_phone else store.state_digest(recipe)
    )


@contextmanager
def _export(device: UiDevice, recipe: Recipe, to_phone: bool):
    device.unlock()
    with ui.export_temp(device, recipe, io.StringIO(), False) as (digest, temp):
        if not to_phone and temp.is_private:
            if temp.missing_private:
                raise CommandError(f"{recipe.package}: private entries missing on phone")
            digest = _split_digest(temp)
        yield digest, temp


@dataclass
class AppPlan:
    recipe: Recipe
    saved: str | None
    to_phone: bool
    live: str = ""

    @classmethod
    def load_many(
        cls, files: store.Store, packages: list[str], to_phone: bool, declarations: list[App] | None
    ):
        packages = list(dict.fromkeys(packages))
        with _quiet(", ".join(packages)):
            apps = files.load_many(packages, decrypt_selectors=False, declarations=declarations)
        return [cls._plan(app, to_phone) for app in apps]

    @classmethod
    def _plan(cls, app: App, to_phone: bool):
        package = app.package
        with _quiet(package):
            recipe = app.recipe
            if not recipe or not (recipe.artifact and recipe.backup and recipe.restore):
                raise CommandError(f"{package}: sync requires both backup and restore")
            saved = _stored(recipe, to_phone)
            if to_phone and saved is None:
                raise CommandError(f"{package}: no stored backup")
            return cls(recipe, saved, to_phone)

    def preview(self, device: UiDevice, allowed: frozenset[str]) -> bool:
        recipe = self.recipe
        with _quiet(recipe.package), _export(device, recipe, self.to_phone) as (digest, temp):
            if not self.to_phone and recipe.is_private and recipe.package == publication.OBTAINIUM:
                publication.check_public_apps(
                    recipe.artifact_path(), temp.artifact_path().read_bytes(), allowed
                )
            self.live = digest
            return self.saved != self.live

    def _recheck(self, files: store.Store) -> App:
        package = self.recipe.package
        app = files.load(package, decrypt_selectors=False)
        current = app.recipe
        if (
            current is None
            or replace(current, vault=self.recipe.vault) != self.recipe
            or _stored(current, self.to_phone) != self.saved
        ):
            raise CommandError(f"{package}: backup changed during sync; preview again")
        return app

    def restore(self, files: store.Store, device: UiDevice) -> None:
        assert self.saved is not None
        with _quiet(self.recipe.package):
            checked = self._recheck(files)
            ui.restore(
                files,
                checked,
                None,
                force=True,
                device=device,
                out=io.StringIO(),
                expected=(self.saved, self.live),
            )

    def stage(self, device: UiDevice) -> tuple[bytes, bytes | None]:
        package = self.recipe.package
        with _quiet(package), _export(device, self.recipe, False) as (digest, temp):
            if digest != self.live:
                raise CommandError(f"{package}: inconsistent exports; nothing saved")
            overlay = temp.private_path().read_bytes() if temp.is_private else None
            return temp.artifact_path().read_bytes(), overlay

    def publish(
        self, files: store.Store, body: bytes, overlay: bytes | None, allowed: frozenset[str]
    ) -> None:
        recipe = self.recipe
        with _quiet(recipe.package):
            self._recheck(files)
            publication.publish(
                recipe, recipe.artifact_path(), body, overlay, verify_seal=True, allowed=allowed
            )
            if _stored(recipe, False) != self.live:
                raise CommandError(f"{recipe.package}: saved state failed verification")
