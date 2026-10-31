"""
spl_registry feature configuration.

[tool.splent.config_schema] in pyproject.toml declares every key this
feature reads, and the framework resolves each one into app.config, typed,
right after inject_config: the default, the product's [tool.splent.config],
then the environment. Every value has a working default, so the feature
runs with no .env entry, and publishing stays off until a deployment arms
it (SPL_REGISTRY_PUBLISHING_ENABLED).

UVLHUB_API_KEY is deliberately ABSENT from the schema. app.config is dumped
by `splent product:config`, by the settings screens and by Flask's own debug
pages, and a permanent publishing credential belongs in none of them. The key
is read from the environment at call time, in exactly one place:
``uvlhub.api_key()``.
"""


def inject_config(app):
    """Nothing to derive: the framework resolves every declared key."""
