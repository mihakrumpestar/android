"""FairEmail: mail notifications, contact suggestions, and background sync."""

from uiu.dsl import app

APP = app(
    package="eu.faircode.email",
    permissions={
        "android.permission.POST_NOTIFICATIONS": ("granted", "new mail and account errors"),
        "android.permission.READ_CONTACTS": ("granted", "look up and suggest recipients"),
    },
    doze=("allow", "sync mail while the phone sleeps"),
)
