"""The vault: envelopes inside the private tree, plaintext everywhere else."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import NoReturn

import pytest
from support import ENVELOPE, VALID, FakeDevice, app_file, recipe_in, xml_screen

from uiu import artifacts, commands, vault
from uiu.store import Store
from uiu.vault import Vault, VaultError, encrypted

KEY = "AGE-SECRET-KEY-1QQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQ"
PLAIN = b'{"keep": 1}'
BINARY = ["--input-type", "binary", "--output-type", "binary"]
NEEDS_SOPS = pytest.mark.skipif(
    shutil.which("sops") is None, reason="the sops binary is not on PATH"
)

# Disposable test-only pair so real SOPS runs without a keyring.
SOPS_RECIPIENT = "age1hkygek0uzhy58kvrkh50mwpve5lnrdr4eye9y7f24fuy03943gysutg6m4"
SOPS_IDENTITY = "AGE-SECRET-KEY-1GDF3XJ9AF85V7XY926DQ6XNY3NLAUTHKGFZ25FNUTX4EV2CQTWYS4UXZ5Q"


def refuse(*_args: object) -> NoReturn:
    raise AssertionError("the identity was resolved before a covered file needed it")


@pytest.fixture
def root(tmp_path):
    return tmp_path / "secrets"


@pytest.fixture
def sealed(root):
    root.mkdir()
    path = root / "demo.json"
    path.write_bytes(ENVELOPE)
    return path


@pytest.fixture
def reader(root, tmp_path):
    return Vault(root, manifest=tmp_path / "secretspec.toml", identity=lambda: KEY)


def recorder(result: bytes):
    calls: list[tuple[list[str], bytes]] = []

    def run(argv, body):
        calls.append((list(argv), body))
        return result

    return run, calls


def test_an_envelope_is_recognised_by_its_shape():
    assert encrypted(ENVELOPE)


@pytest.mark.parametrize(
    "body",
    [
        PLAIN,
        b'["a", "b"]',
        b"[]",
        b"PK\x03\x04\x14\x00\x00\x00",
        b"\x00\xff\x00",
        b'{"data": "not ciphertext", "sops": {"mac": "ENC[x]"}}',
        b'{"data": "ENC[x]", "sops": {"mac": "not ciphertext"}}',
        b'{"data": "ENC[x]"}',
    ],
)
def test_anything_else_is_not_an_envelope(body):
    assert not encrypted(body)


def test_covers_the_private_root_and_nothing_beside_it(root, tmp_path):
    subject = Vault(root, identity=refuse, run=refuse)
    assert subject.covers(root / "demo" / "roundsync.zip")
    assert not subject.covers(root.with_name("secrets-copy") / "demo.json")
    assert not subject.covers(tmp_path / "policy" / "data" / "demo" / "app.py")


@pytest.mark.parametrize(("folder", "body"), [("policy", ENVELOPE), ("secrets", PLAIN)])
def test_read_passes_uncovered_or_plaintext_files_through(root, tmp_path, folder, body):
    path = tmp_path / folder / "demo.json"
    path.parent.mkdir()
    path.write_bytes(body)
    assert Vault(root, identity=refuse, run=refuse).read(path) == body


def test_read_decrypts_a_covered_envelope(root, reader):
    path = root / "demo" / "demo.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(ENVELOPE)
    reader.run, calls = recorder(PLAIN)
    assert reader.read(path) == PLAIN
    assert calls == [(["decrypt", *BINARY, str(path)], b"")]


def test_write_returns_an_envelope_without_resolving_an_identity(root):
    path = root / "demo" / "demo.json"
    run, calls = recorder(ENVELOPE)
    expected = ["--config", str(root / ".sops.yaml"), "encrypt", *BINARY]
    expected.extend(["--filename-override", str(path), "/dev/stdin"])
    assert Vault(root, identity=refuse, run=run).write(path, PLAIN) == ENVELOPE
    assert calls == [(expected, PLAIN)]


def test_write_passes_bytes_through_outside_the_root(root, tmp_path):
    subject = Vault(root, identity=refuse, run=refuse)
    assert subject.write(tmp_path / "policy" / "demo.json", PLAIN) == PLAIN


def test_write_refuses_plaintext_from_a_run_that_did_not_encrypt(root):
    subject = Vault(root, identity=refuse, run=lambda argv, body: body)
    with pytest.raises(VaultError, match="did not produce an envelope"):
        subject.write(root / "demo.json", PLAIN)


@pytest.mark.parametrize("age", [[], [{"recipient": "age1test-recipient", "enc": "plaintext"}]])
def test_write_refuses_an_envelope_without_an_age_recipient_stanza(root, age):
    path = root / "demo.json"
    envelope = json.loads(ENVELOPE)
    envelope["sops"]["age"] = age
    subject = Vault(root, identity=refuse, run=lambda argv, body: json.dumps(envelope).encode())
    with pytest.raises(VaultError, match=r"no age recipient; check \.sops\.yaml") as caught:
        subject.write(path, PLAIN)
    assert str(path) in str(caught.value)


@pytest.mark.parametrize("source", ["keyring", "sdk"])
def test_identity_error_names_secretspec_command(root, sealed, tmp_path, monkeypatch, source):
    def fail(**_kwargs):
        if source == "sdk":
            raise vault.secretspec.MissingRequiredError(["SOPS_AGE_KEY"])
        raise RuntimeError("the keyring is locked")

    monkeypatch.setattr(vault.secretspec, "resolve", fail)
    manifest = tmp_path / "secretspec.toml"
    identity = fail if source == "keyring" else None
    subject = Vault(root, manifest=manifest, identity=identity, run=refuse)
    with pytest.raises(VaultError, match="secretspec set SOPS_AGE_KEY") as caught:
        subject.read(sealed)
    assert str(manifest) in str(caught.value)
    assert str(sealed) in str(caught.value)


def test_a_failing_sops_names_the_file_and_does_not_blame_the_key(root, sealed, reader):
    def run(argv, body):
        raise VaultError("sops exited 128: no identity matched any of the recipients")

    reader.run = run
    with pytest.raises(VaultError, match="no identity matched") as caught:
        reader.read(sealed)
    message = str(caught.value)
    assert str(sealed) in message
    assert "secretspec set SOPS_AGE_KEY" not in message
    with pytest.raises(VaultError, match="no identity matched") as caught:
        reader.write(root / "other.json", b"{}")
    assert str(root / "other.json") in str(caught.value)


def test_a_missing_sops_binary_does_not_blame_the_key(reader, sealed, monkeypatch):
    def run(command, **_kwargs):
        raise FileNotFoundError(2, "No such file or directory", "sops")

    monkeypatch.setattr(vault.subprocess, "run", run)
    with pytest.raises(VaultError, match="sops is not on PATH") as caught:
        reader.read(sealed)
    assert "secretspec set SOPS_AGE_KEY" not in str(caught.value)


def test_a_hanging_sops_is_a_vault_error_that_names_the_command(reader, sealed, monkeypatch):
    def run(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(vault.subprocess, "run", run)
    with pytest.raises(VaultError, match="timed out after 120s") as caught:
        reader.read(sealed)
    assert "sops decrypt" in str(caught.value)


@pytest.fixture
def child_envs(monkeypatch):
    seen: list[dict[str, str]] = []

    def run(command, **kwargs):
        seen.append(kwargs["env"])
        body = PLAIN if "decrypt" in command else ENVELOPE
        return subprocess.CompletedProcess(command, 0, body, b"")

    monkeypatch.setattr(vault.subprocess, "run", run)
    return seen


def test_child_env_has_only_the_resolved_identity(reader, sealed, child_envs, monkeypatch):
    monkeypatch.setenv("SOPS_AGE_RECIPIENTS", "age1foreignrecipient")
    monkeypatch.setenv("SOPS_AGE_KEY_FILE", "/tmp/foreign-key.txt")
    reader.identity = lambda: f" {KEY}\n"
    assert reader.read(sealed) == PLAIN
    assert [name for name in child_envs[0] if name.startswith("SOPS_")] == ["SOPS_AGE_KEY"]
    assert child_envs[0]["SOPS_AGE_KEY"] == KEY


def test_encryption_strips_sops_variables(root, tmp_path, child_envs, monkeypatch):
    monkeypatch.setenv("SOPS_CONFIG", str(tmp_path / "foreign.yaml"))
    monkeypatch.setenv("SOPS_AGE_RECIPIENTS", "not-a-recipient")
    monkeypatch.setenv("SOPS_AGE_KEY", "not-an-identity")
    monkeypatch.setenv("SOPS_AGE_KEY_FILE", str(tmp_path / "foreign-identity"))
    monkeypatch.setenv("SOPS_AGE_KEY_CMD", "never-run-this-command")
    assert Vault(root, identity=refuse).write(root / "demo.json", b"export") == ENVELOPE
    assert len(child_envs) == 1
    assert not any(name.startswith("SOPS_") for name in child_envs[0])


SOPS_FAILURE = b"""Failed to get the data key required to decrypt the SOPS file.

Group 0: FAILED
  age1foreignrecipient: FAILED
    - identity did not match any of the recipients
Recovery failed because no master key was able to decrypt the file.
In order for SOPS to recover the file, at least one key has to be successful,
but none were."""


def sops_failure(reader, sealed, monkeypatch, code, stderr):
    def run(command, **_kwargs):
        return subprocess.CompletedProcess(command, code, b"", stderr)

    monkeypatch.setattr(vault.subprocess, "run", run)
    with pytest.raises(VaultError) as caught:
        reader.read(sealed)
    return str(caught.value)


def test_sops_reports_the_last_lines(reader, sealed, monkeypatch):
    message = sops_failure(reader, sealed, monkeypatch, 128, SOPS_FAILURE)
    assert str(sealed) in message
    assert "identity did not match any of the recipients" in message
    assert "but none were." in message
    assert "Failed to get the data key" not in message


def test_sops_caps_its_error_tail(reader, sealed, monkeypatch):
    message = sops_failure(reader, sealed, monkeypatch, 1, b"y" * 1000)
    assert message.endswith("y" * 400)
    assert "y" * 401 not in message


@NEEDS_SOPS
@pytest.mark.parametrize("split", [False, True], ids=["sealed-export", "public-and-sealed"])
def test_backup_uses_only_the_configured_recipient(root, tmp_path, monkeypatch, split, ui_clock):
    private = root / "demo"
    private.mkdir(parents=True)
    (root / ".sops.yaml").write_text(
        f"creation_rules:\n  - path_regex: 'demo/demo(\\.private)?\\.json$'\n    age: {SOPS_RECIPIENT}\n"
    )
    apps = tmp_path / "policy" / "data"
    public = apps / "demo"
    public.mkdir(parents=True)
    recipe = {**VALID, "volatile": ["exportedAt"]}
    if split:
        recipe["private"] = "selectors.json"
        (private / "selectors.json").write_text('["settings.token"]')
    (public / "app.py").write_text(app_file(recipe))

    def refuse_secret(**_kwargs):
        pytest.fail("backup tried to resolve the private age identity")

    monkeypatch.setattr(vault.secretspec, "resolve", refuse_secret)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("SOPS_AGE_RECIPIENTS", "not-a-recipient")
    monkeypatch.setenv("SOPS_AGE_KEY", "not-an-identity")
    store = Store(apps=apps, secrets=root)
    fake = FakeDevice(xml_screen())
    exported = {"exportedAt": 5, "settings": {"token": "private value", "keep": 1}}
    fake.pull_body = artifacts.dumps(exported)
    out = io.StringIO()

    assert commands.backup(store, "com.example.demo", None, out=out, device=fake) == 0

    stored = (public if split else private) / "demo.json"
    digest = hashlib.sha256(stored.read_bytes()).hexdigest()
    assert out.getvalue() == f"artifact {stored}\nsha256   {digest}\n"
    sealed = private / "demo.private.json" if split else stored
    envelope = sealed.read_bytes()
    assert encrypted(envelope)
    assert json.loads(envelope)["sops"]["age"][0]["recipient"] == SOPS_RECIPIENT

    # Only the test reader has the disposable identity; the backup did not.
    opened = Vault(root, identity=lambda: SOPS_IDENTITY).read(sealed)
    if split:
        assert json.loads(stored.read_bytes()) == {
            "exportedAt": 5,
            "settings": {"token": "", "keep": 1},
        }
        assert json.loads(opened) == {"settings": {"token": "private value"}}
        assert (private / "selectors.json").read_text() == '["settings.token"]'
    else:
        assert opened == fake.pull_body


@NEEDS_SOPS
def test_a_real_sops_envelope_round_trips_through_write_and_read(root, tmp_path):
    (root / "demo").mkdir(parents=True)
    (root / ".sops.yaml").write_text(
        f"creation_rules:\n  - path_regex: .*\n    age: {SOPS_RECIPIENT}\n"
    )
    (tmp_path / "secretspec.toml").write_text('[project]\nname = "vault-test"\n')
    subject = Vault(root, manifest=tmp_path / "secretspec.toml", identity=lambda: SOPS_IDENTITY)
    bodies = {
        "demo/roundsync.zip": bytes(range(256)) * 4 + b"PK\x03\x04\x14\x00\x00\x00",
        "demo/private.json": b"[1, 2, 3]",
    }

    for name, body in bodies.items():
        path = root / name
        envelope = subject.write(path, body)
        assert envelope.startswith(b"{")
        assert b'"sops"' in envelope
        path.write_bytes(envelope)

    # Only encryption needs the creation rules.
    (root / ".sops.yaml").unlink()

    for name, body in bodies.items():
        assert subject.read(root / name) == body


def test_the_manifest_defaults_to_the_environment(root, tmp_path, monkeypatch):
    monkeypatch.setenv("SECRETSPEC_FILE", str(tmp_path / "custom.toml"))
    assert Vault(root).manifest == tmp_path / "custom.toml"


def test_the_manifest_defaults_to_the_repository_file(root, monkeypatch):
    monkeypatch.delenv("SECRETSPEC_FILE", raising=False)
    assert Vault(root).manifest == Path("secretspec.toml")


def test_the_default_identity_resolves_through_secretspec(root, sealed, tmp_path, monkeypatch):
    manifest = tmp_path / "secretspec.toml"
    manifest.write_text('[project]\nname = "demo"\n')
    seen: dict[str, str] = {}

    def resolve(*, path: str, reason: str):
        seen["path"] = path
        seen["reason"] = reason
        return SimpleNamespace(secrets={"SOPS_AGE_KEY": SimpleNamespace(get=KEY)})

    monkeypatch.setattr(vault.secretspec, "resolve", resolve)
    run, _ = recorder(PLAIN)
    assert Vault(root, manifest=manifest, run=run).read(sealed) == PLAIN
    assert seen == {"path": str(manifest), "reason": vault.REASON}


def test_diff_compares_a_stored_envelope_with_a_plaintext_export(sealed, tmp_path):
    stored = artifacts.dumps({"keep": 1, "gone": True})
    fresh = tmp_path / "fresh.json"
    fresh.write_bytes(artifacts.dumps({"keep": 2}))
    run, _ = recorder(stored)
    recipe = recipe_in(sealed.parent)
    recipe.vault = Vault(sealed.parent, identity=lambda: KEY, run=run)
    report = commands.diff_artifacts(recipe, fresh)

    assert '- "gone": true' in report
    assert '- "keep": 1' in report
    assert '+ "keep": 2' in report
