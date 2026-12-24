"""The colours of jff (`jff msg theme`), for the phone to draw itself like the PC."""

from jff_ipc import JffError


class ThemeWatch:
    """Tells when the theme is another one than last time."""

    def __init__(self, jff):
        self._jff = jff
        self._told = False
        self._theme = None

    def poll(self):
        """`(changed, theme)` (blocking: run it in a thread). The first answer counts as a change.

        The theme is `{"mode": "dark", "dark": {"base": "#14171f", ...}, "light": {...}}`, None from
        a jff too old to have one: the app uses its own colours then.
        """
        try:
            theme = self._jff.request("theme").get("theme")
        except JffError as err:
            if "unknown command" not in str(err):
                # jff is not there right now, the colours stay until it is
                return False, self._theme
            theme = None
        changed = not self._told or theme != self._theme
        self._told, self._theme = True, theme
        return changed, theme
