"""轻量 HTML 结构解析（仅标准库），用于把字幕站页面按条目切分，避免相邻条目串味。"""
from __future__ import annotations

from html.parser import HTMLParser
from typing import Iterator

_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})
_SKIP_TEXT_TAGS = frozenset({"script", "style", "noscript", "template"})


class Node:
    """HTML 元素节点；children 中既可能是子元素 Node，也可能是文本片段 str。"""

    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs: dict[str, str] | None = None, parent: "Node | None" = None):
        self.tag = tag
        self.attrs = attrs or {}
        self.children: list[Node | str] = []
        self.parent = parent

    def attr(self, name: str, default: str = "") -> str:
        value = self.attrs.get(name)
        return default if value is None else str(value)

    @property
    def classes(self) -> set[str]:
        return {c for c in self.attr("class").split() if c}

    def has_classes(self, *names: str) -> bool:
        cls = self.classes
        return all(n in cls for n in names)

    def iter_nodes(self, tag: str | None = None) -> Iterator["Node"]:
        """按文档顺序遍历后代元素（含自身）。"""
        stack: list[Node] = [self]
        while stack:
            node = stack.pop()
            if tag is None or node.tag == tag:
                yield node
            for child in reversed(node.children):
                if isinstance(child, Node):
                    stack.append(child)

    def pieces(self) -> list[str]:
        """按文档顺序返回去除首尾空白后的文本片段（跳过 script/style 等）。"""
        out: list[str] = []
        stack: list[Node | str] = [self]
        while stack:
            item = stack.pop()
            if isinstance(item, str):
                text = item.strip()
                if text:
                    out.append(text)
                continue
            if item.tag in _SKIP_TEXT_TAGS:
                continue
            for child in reversed(item.children):
                stack.append(child)
        return out

    def text(self, sep: str = " ") -> str:
        return sep.join(self.pieces())


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("#root")
        self.stack: list[Node] = [self.root]

    @staticmethod
    def _attrs(attrs: list[tuple[str, str | None]]) -> dict[str, str]:
        out: dict[str, str] = {}
        for key, value in attrs:
            if key:
                out[key.lower()] = "" if value is None else value
        return out

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        node = Node(tag, self._attrs(attrs), self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in _VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        node = Node(tag, self._attrs(attrs), self.stack[-1])
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _VOID_TAGS:
            return
        # 容忍未闭合/错配标签：只闭合栈中最近的同名元素
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data: str) -> None:
        if data:
            self.stack[-1].children.append(data)


def parse_html(markup: str) -> Node:
    """把 HTML 文本解析为 Node 树；畸形 HTML 尽量保留已解析部分。"""
    builder = _TreeBuilder()
    try:
        builder.feed(markup or "")
        builder.close()
    except Exception:
        pass
    return builder.root
