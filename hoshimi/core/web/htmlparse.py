"""A small HTML tree, for reading a search engine's result page with the standard library only.

Ported in spirit from the ``dom_query`` use in hanafubuki-agent's ``service/providers/html.rs``: the selectors there
are a tag, a class and an attribute, so that is what this offers. It is not a browser DOM: no CSS engines, no
namespaces, and unclosed tags are tolerated rather than corrected.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser

_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}


class Node:
    """One element: its tag, its attributes, its children (elements and text), and its parent."""

    __slots__ = ("attrs", "children", "parent", "tag")

    def __init__(self, tag: str, attrs: dict[str, str] | None = None, parent: Node | None = None) -> None:
        self.tag = tag
        self.attrs = attrs or {}
        self.children: list[Node | str] = []
        self.parent = parent

    def attr(self, name: str) -> str | None:
        """The attribute's value, or ``None`` when it is not there."""
        return self.attrs.get(name)

    def classes(self) -> list[str]:
        names: str = self.attrs.get("class") or ""
        return [name for name in names.split()]

    def text(self) -> str:
        """All text below this node, its whitespace folded to single spaces."""
        parts: list[str] = []
        self._collect(parts)
        return re.sub(r"\s+", " ", "".join(parts)).strip()

    def _collect(self, parts: list[str]) -> None:
        for child in self.children:
            if isinstance(child, str):
                parts.append(child)
            else:
                child._collect(parts)

    def iter(self):
        """This node's descendants, in document order (not this node itself)."""
        for child in self.children:
            if isinstance(child, Node):
                yield child
                yield from child.iter()

    def find_all(self, tag: str | None = None, *, cls: str | None = None, **attrs: str) -> list[Node]:
        """Descendants with this tag (any when ``None``), this class, and these attribute values."""
        out: list[Node] = []
        for node in self.iter():
            if tag is not None and node.tag != tag:
                continue
            if cls is not None and cls not in node.classes():
                continue
            if any(node.attrs.get(name.replace("_", "-")) != value for name, value in attrs.items()):
                continue
            out.append(node)
        return out

    def find(self, tag: str | None = None, **kw: str) -> Node | None:
        """The first descendant matching, or ``None``."""
        found = self.find_all(tag, **kw)
        return found[0] if found else None


class _Builder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("#document")
        self.current = self.root

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = Node(tag, {name: (value if value is not None else "") for name, value in attrs}, self.current)
        self.current.children.append(node)
        if tag not in _VOID:
            self.current = node

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.current.children.append(Node(tag, {name: (value if value is not None else "") for name, value in attrs}, self.current))

    def handle_endtag(self, tag: str) -> None:
        # Walk up to the matching tag: a page that forgot a </li> or a </p> should not swallow the rest of it.
        node: Node | None = self.current
        while node is not None and node is not self.root and node.tag != tag:
            node = node.parent
        if node is not None and node is not self.root:
            self.current = node.parent or self.root

    def handle_data(self, data: str) -> None:
        self.current.children.append(data)


def parse_html(html: str) -> Node:
    """The document tree of ``html``; its descendants are found with :meth:`Node.find_all`."""
    builder = _Builder()
    builder.feed(html)
    builder.close()
    return builder.root
