"""What Ctrl+P finds: the commands of koda, by their names and by what they do, and the themes."""
from __future__ import annotations

from functools import partial

from textual.command import DiscoveryHit, Hit, Hits, Provider
from textual.markup import escape
from textual.theme import ThemeProvider


class Commands(Provider):
    async def discover(self) -> Hits:
        for name, about, does in self.app.finds:
            yield DiscoveryHit(name, does, help=escape(about))

    async def search(self, query: str) -> Hits:
        matcher = self.matcher(query)
        for name, about, does in self.app.finds:
            if (fit := max(matcher.match(name), matcher.match(about))) > 0:
                yield Hit(fit, matcher.highlight(name), does, text=name, help=escape(about))


class Themes(ThemeProvider):
    """The one that is chosen here stays, like one that was named."""

    @property
    def commands(self) -> list:
        return [(name, partial(self.app.wears, name)) for name in sorted(self.app.available_themes)]
