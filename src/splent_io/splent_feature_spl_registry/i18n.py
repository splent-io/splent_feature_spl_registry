"""Translation that survives being called without a request.

Every refusal this feature raises is user visible, so it goes through
``gettext``. The catch is where those refusals are raised from. Two places:

* the HTTP routes, which have a request, an Accept-Language header and a
  session to negotiate a language against;
* the CLI commands (``splent feature:spl_registry settle``, ``visibility``),
  which run inside an app context and nothing more.

SPLENT selects the locale with ``LocaleManager.get_locale``, whose first line
reads ``flask.session``. Outside a request there is no session, so
``flask_babel.gettext`` does not quietly fall back to the default locale, it
raises RuntimeError. A service shared by routes and commands therefore cannot
call gettext directly without breaking the commands.

So the guard lives here, once, instead of at every raise site. A caller with a
request gets the translation. A caller without one gets the message as written,
which is English and is exactly what an administrator at a terminal was going
to get anyway.
"""

from flask import has_request_context
from flask_babel import gettext


def translate(message: str) -> str:
    """The message in the caller's language, or as written if there is none."""
    if not has_request_context():
        return message
    try:
        return gettext(message)
    except RuntimeError:  # pragma: no cover - a selector needing more than this
        return message
