from splent_framework.blueprints.base_blueprint import create_blueprint
from splent_framework.services.service_locator import register_service

from splent_io.splent_feature_spl_registry.listings import FeatureListingService
from splent_io.splent_feature_spl_registry.services import SplRegistryService

spl_registry_bp = create_blueprint(__name__)


def init_feature(app):
    register_service(app, "SplRegistryService", SplRegistryService)
    register_service(app, "FeatureListingService", FeatureListingService)
    _exempt_token_api_from_csrf(app)


def _exempt_token_api_from_csrf(app):
    """The token API is authenticated by a bearer token, not by the
    session cookie a forged form would ride on."""
    csrf = app.extensions.get("splent_csrf")
    if csrf is None:
        return
    from splent_io.splent_feature_spl_registry.routes import (
        api_create_release,
        api_list_feature,
    )

    csrf.exempt(api_create_release)
    csrf.exempt(api_list_feature)


def inject_context_vars(app):
    return {}
