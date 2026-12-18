"""Directional sync. Plan all selected work before the first persistent write."""

import argparse
import io

from uiu.device import Device as UiDevice
from uiu.publication import OBTAINIUM
from uiu.store import Store

from . import commands, profile, sync_policy
from .adb import Adb
from .commands import CommandError
from .profile_commands import read_current
from .sync_apps import AppPlan


def run(args: argparse.Namespace) -> int:
    if args.force and not (args.to_phone and args.yes and args.app):
        raise CommandError("--force requires --to-phone --yes and --app")
    allowed = frozenset(args.allow_public_app)
    if allowed and (args.to_phone or OBTAINIUM not in args.app):
        raise CommandError(f"--allow-public-app requires --from-phone --app {OBTAINIUM}")

    keys = set(args.key)
    policy = None
    if args.profile or keys or not args.app:
        policy = sync_policy.Policy.parse(sync_policy.sources())
    entries = policy.select(keys) if policy else []
    files = Store(state=args.state)
    apps = AppPlan.load_many(files, args.app, args.to_phone, policy.apps if policy else None)
    if args.to_phone:
        files.state_root()
    device = Adb(args.serial)
    ui = UiDevice(device.serial)
    print("Repository -> phone" if args.to_phone else "Phone -> repository")
    initial = read_current(device, entries)
    live, skipped = initial
    changes = {}
    for entry in entries:
        key = profile.key(entry)
        if key in skipped:
            if args.key:
                raise CommandError(f"{key}: required package not installed")
            print(f"skip    {key} (not installed)")
            continue
        value, state = live[key]
        if not profile.satisfied(entry, value, state):
            if args.from_phone and state != profile.State.EXPLICIT:
                raise CommandError(f"{key}: {state.value} value cannot be imported")
            changes[key] = value
            print(f"change  {key}")
    edits = policy.edits_for(changes) if policy and args.from_phone else {}
    pending = []
    for plan in apps:
        changed = plan.preview(ui, allowed)
        if changed:
            pending.append(plan)
        print(f"{'change' if changed else 'match':7} {plan.recipe.package}")

    print(
        f"{len(changes)} of {len(live)} settings and {len(pending)} of {len(apps)} backups differ"
    )
    if not args.yes:
        print(
            "Dry run. Use --yes to write"
            + (" and --force to restore apps." if args.to_phone and pending else ".")
        )
        return 0
    if args.to_phone and pending and not args.force:
        raise CommandError("app data differs; --force is required to restore it")
    if not changes and not pending:
        print("Already in sync.")
        return 0

    staged = {p.recipe.package: p.stage(ui) for p in pending} if args.from_phone else {}
    if policy:
        # A handle caches reads. Recheck on a fresh one after potentially long UI walks.
        device = Adb(device.serial)
        if sync_policy.sources() != policy.before or read_current(device, entries) != initial:
            raise CommandError("policy or phone settings changed during sync; preview again")
        if args.to_phone and changes:
            requested = [e for e in entries if profile.key(e) in changes]
            commands.apply(device, state=args.state, entries=requested, yes=True, out=io.StringIO())
        elif edits:
            sync_policy.publish(policy.before, edits)
            entries = sync_policy.Policy.parse(sync_policy.sources()).select(keys)
        commands.verify(Adb(device.serial), entries=entries, out=io.StringIO())
        print(f"verified {len(live)} settings")
    for plan in pending:
        if args.to_phone:
            plan.restore(files, ui)
        else:
            plan.publish(files, *staged[plan.recipe.package], allowed=allowed)
        print(f"verified {plan.recipe.package}")
    print("Selected changes verified.")
    return 0
