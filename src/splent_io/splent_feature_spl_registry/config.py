"""
spl_registry feature configuration.

Injects environment variables into Flask app.config.
Every value has a working default, so the feature runs with no .env entry.

UVLHUB_API_KEY is deliberately ABSENT from this file. app.config is dumped by
`splent product:config`, by the settings screens and by Flask's own debug
pages, and a permanent publishing credential belongs in none of them. The key
is read from the environment at call time, in exactly one place:
``uvlhub.api_key()``.

To regenerate from source code: splent feature:inject-config splent_feature_spl_registry
"""

import os


def _flag(name: str, default: str) -> bool:
    return (os.getenv(name, default) or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def inject_config(app):
    app.config.update(
        {
            # Which UVLHub instance the marketplace relays to.
            "UVLHUB_URL": os.getenv("UVLHUB_URL", "https://www.uvlhub.io"),
            # The arming switch, and it defaults to OFF.
            #
            # Turning it on opens the one path that spends the marketplace's
            # single UVLHub key, and what that key spends is irreversible: a
            # DOI is permanent and nothing takes it back. Everything else about
            # this deployment is reversible, so this is the value that has to
            # be typed on purpose rather than inherited.
            #
            # It used to default to on, which meant a development marketplace
            # was armed against production the moment anything put a key in the
            # environment. The framework calls load_dotenv() at import, so the
            # workspace .env was enough: `docker exec ... printenv` showed no
            # UVLHUB_API_KEY in the container and the write path was live
            # anyway. Combined with a public token endpoint, seeded
            # credentials and auto-claiming of any free name, anyone who could
            # reach the dev app could mint permanent DOIs on the owner's
            # account, and at least one was.
            #
            # Off, every read path still works: the listings, the public pages
            # and the CLI's index. Only publishing answers 503.
            "SPL_REGISTRY_PUBLISHING_ENABLED": _flag(
                "SPL_REGISTRY_PUBLISHING_ENABLED", "false"
            ),
            # How long a publication waits for the gate that serialises the
            # quota window before giving up and telling the caller to retry.
            "SPL_REGISTRY_GATE_TIMEOUT_SECONDS": int(
                os.getenv("SPL_REGISTRY_GATE_TIMEOUT_SECONDS", "10")
            ),
            # Seconds to wait on any single UVLHub call.
            "SPL_REGISTRY_UVLHUB_TIMEOUT": int(
                os.getenv("SPL_REGISTRY_UVLHUB_TIMEOUT", "60")
            ),
            # After publishing, download the file from UVLHub and compare it
            # with what was sent, the way `splent spl:publish` did.
            "SPL_REGISTRY_VERIFY_PUBLISHED": _flag(
                "SPL_REGISTRY_VERIFY_PUBLISHED", "true"
            ),
            # ── Quotas ────────────────────────────────────────────────
            # The rolling window every count below is measured over.
            "SPL_REGISTRY_QUOTA_WINDOW_HOURS": int(
                os.getenv("SPL_REGISTRY_QUOTA_WINDOW_HOURS", "24")
            ),
            # Releases one developer may publish in the window.
            "SPL_REGISTRY_MAX_RELEASES_PER_USER": int(
                os.getenv("SPL_REGISTRY_MAX_RELEASES_PER_USER", "10")
            ),
            # Releases one product line may receive in the window.
            "SPL_REGISTRY_MAX_RELEASES_PER_SPL": int(
                os.getenv("SPL_REGISTRY_MAX_RELEASES_PER_SPL", "5")
            ),
            # The ceiling that bounds the single marketplace UVLHub key: the
            # most the whole world can spend of it in one window.
            "SPL_REGISTRY_MAX_RELEASES_TOTAL": int(
                os.getenv("SPL_REGISTRY_MAX_RELEASES_TOTAL", "100")
            ),
            # Product lines one developer may own.
            "SPL_REGISTRY_MAX_SPLS_PER_USER": int(
                os.getenv("SPL_REGISTRY_MAX_SPLS_PER_USER", "5")
            ),
        }
    )
