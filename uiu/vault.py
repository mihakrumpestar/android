"""Seal private exports in SOPS binary mode so even ZIPs round-trip exactly.

App declarations, selectors and unmigrated plaintext pass through on read.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import secretspec

if TYPE_CHECKING:
    from .recipe import Recipe

REASON = "uiu reads the encrypted private tree"

_KEY = "SOPS_AGE_KEY"
_CONFIG = ".sops.yaml"
_BINARY = ("--input-type", "binary", "--output-type", "binary")
_TIMEOUT = 120
_TAIL_LINES = 5
_TAIL_CHARS = 400


class VaultError(RuntimeError):
    """The private tree could not be encrypted or decrypted."""


def encrypted(body: bytes) -> bool:
    """Recognize binary envelopes by shape without decrypting them."""
    return _envelope_metadata(body) is not None


def _envelope_metadata(body: bytes) -> dict[str, Any] | None:
    if not body.lstrip().startswith(b"{"):
        return None
    try:
        raw = json.loads(body)
    except ValueError:
        return None
    sops = raw.get("sops") if isinstance(raw, dict) else None
    if not isinstance(sops, dict):
        return None
    for field in (raw.get("data"), sops.get("mac")):
        if not isinstance(field, str) or not field.startswith("ENC["):
            return None
    return sops


def _has_age_recipient(metadata: dict[str, Any]) -> bool:
    """Whether SOPS addressed the envelope to age in a flat or grouped rule."""
    groups = metadata.get("key_groups", [metadata])
    if not isinstance(groups, list):
        return False
    for group in groups:
        age = group.get("age") if isinstance(group, dict) else None
        if isinstance(age, list) and any(
            isinstance(key, dict)
            and isinstance(key.get("recipient"), str)
            and key["recipient"].strip()
            and isinstance(key.get("enc"), str)
            and key["enc"].startswith("-----BEGIN AGE ENCRYPTED FILE-----\n")
            for key in age
        ):
            return True
    return False


class Vault:
    """Cover only the private root; temporary verification exports stay plaintext."""

    def __init__(
        self,
        root: Path,
        *,
        manifest: Path | None = None,
        identity: Callable[[], str] | None = None,
        run: Callable[[Sequence[str], bytes], bytes] | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.manifest = Path(manifest) if manifest is not None else _default_manifest()
        self.identity = identity if identity is not None else self._from_manifest
        self.run = run
        self._age: str | None = None

    def covers(self, path: Path) -> bool:
        return Path(path).resolve().is_relative_to(self.root)

    def read(self, path: Path) -> bytes:
        body = Path(path).read_bytes()
        if not self.covers(path) or not encrypted(body):
            return body
        try:
            return self._run(self._decrypt_argv(str(path)), b"", identity=self._key())
        except VaultError as error:
            raise VaultError(f"{path}: {error}") from error

    def write(self, path: Path, body: bytes) -> bytes:
        """Require a sealed age envelope even on success. Only a read verifies the key."""
        if not self.covers(path):
            return body
        try:
            envelope = self._run(self._encrypt_argv(path), body)
        except VaultError as error:
            raise VaultError(f"{path}: {error}") from error
        metadata = _envelope_metadata(envelope)
        if metadata is None:
            raise VaultError(f"{path}: sops did not produce an envelope")
        if not _has_age_recipient(metadata):
            raise VaultError(f"{path}: SOPS envelope has no age recipient; check {_CONFIG}")
        return envelope

    def _decrypt_argv(self, source: str) -> list[str]:
        # Creation rules aren't needed to open a tree whose config was lost.
        return ["decrypt", *_BINARY, source]

    def _encrypt_argv(self, path: Path) -> list[str]:
        # Apply the creation rule for the destination, not stdin or the staging file.
        return [
            "--config",
            str(self.root / _CONFIG),
            "encrypt",
            *_BINARY,
            "--filename-override",
            str(path),
            "/dev/stdin",
        ]

    def _key(self) -> str:
        """Resolve once on covered reads; listing and backup never touch the keyring."""
        if self._age is None:
            try:
                value = self.identity().strip()
            except VaultError:
                raise
            except Exception as error:
                raise VaultError(self._missing(str(error))) from error
            if not value:
                raise VaultError(self._missing("the secret is empty"))
            self._age = value
        return self._age

    def _missing(self, detail: str) -> str:
        return (
            f"cannot read {_KEY} from {self.manifest}: {detail};"
            f" set it with `secretspec set {_KEY}`"
        )

    def _from_manifest(self) -> str:
        try:
            resolved = secretspec.resolve(path=str(self.manifest), reason=REASON)
            value = resolved.secrets[_KEY].get
        except Exception as error:
            raise VaultError(self._missing(str(error))) from error
        if not value:
            raise VaultError(self._missing("the secret is empty"))
        return value

    def _run(self, argv: Sequence[str], body: bytes, *, identity: str | None = None) -> bytes:
        if self.run is not None:
            return self.run(argv, body)
        command = ["sops", *argv]
        try:
            result = subprocess.run(
                command,
                input=body,
                capture_output=True,
                env=_child_environment(identity),
                timeout=_TIMEOUT,
                check=False,
            )
        except FileNotFoundError as error:
            raise VaultError("sops is not on PATH; the devenv carries it") from error
        except subprocess.TimeoutExpired as error:
            raise VaultError(f"`{' '.join(command)}` timed out after {_TIMEOUT}s") from error
        if result.returncode != 0:
            raise VaultError(f"sops exited {result.returncode}: {_tail(result.stderr)}")
        return result.stdout


def read(recipe: Recipe, path: Path) -> bytes:
    vault = recipe.vault
    return vault.read(path) if vault is not None else Path(path).read_bytes()


def write(recipe: Recipe, path: Path, body: bytes) -> bytes:
    vault = recipe.vault
    return vault.write(path, body) if vault is not None else body


def _default_manifest() -> Path:
    return Path(os.environ.get("SECRETSPEC_FILE") or "secretspec.toml")


def _child_environment(identity: str | None) -> dict[str, str]:
    """Strip ambient overrides: SOPS_AGE_RECIPIENTS outranks .sops.yaml."""
    env = {name: os.environ[name] for name in os.environ if not name.startswith("SOPS_")}
    if identity is not None:
        env[_KEY] = identity
    return env


def _tail(body: bytes) -> str:
    """The end of sops' stderr, where the reason it failed actually is."""
    lines = [line.strip() for line in body.decode(errors="replace").splitlines() if line.strip()]
    text = " | ".join(lines[-_TAIL_LINES:])
    return text[-_TAIL_CHARS:] if text else "no output"
