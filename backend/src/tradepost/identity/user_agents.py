"""Browser and operating system named in a User-Agent header, for the list of signed-in devices.

Only the common families are told apart, by the tokens their browsers send; anything else is
None. The order matters: most browsers also claim to be the ones they are built on (Edge and
Opera say Chrome, Chrome says Safari, Android says Linux).
"""

_BROWSERS = (
    (("Edg/", "EdgA/", "EdgiOS/"), "Edge"),
    (("OPR/", "OPiOS/"), "Opera"),
    (("SamsungBrowser/",), "Samsung Internet"),
    (("Firefox/", "FxiOS/"), "Firefox"),
    (("Chrome/", "CriOS/", "Chromium/"), "Chrome"),
    (("Safari/",), "Safari"),
)

_SYSTEMS = (
    (("Windows",), "Windows"),
    (("Android",), "Android"),
    (("iPhone", "iPad", "iPod"), "iOS"),
    (("Mac OS X", "Macintosh"), "macOS"),
    (("CrOS",), "ChromeOS"),
    (("Linux", "X11"), "Linux"),
)


def _first_match(user_agent: str, families: tuple[tuple[tuple[str, ...], str], ...]) -> str | None:
    for tokens, name in families:
        if any(token in user_agent for token in tokens):
            return name
    return None


def describe(user_agent: str | None) -> tuple[str | None, str | None]:
    """(browser, operating system), each None when not recognised."""
    if not user_agent:
        return None, None
    return _first_match(user_agent, _BROWSERS), _first_match(user_agent, _SYSTEMS)
