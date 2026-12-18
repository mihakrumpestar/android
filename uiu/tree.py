"""Match selectors, route taps and render probe rows from a flat UIAutomator tree."""

from __future__ import annotations

from dataclasses import dataclass
from xml.etree import ElementTree


class TreeError(ValueError):
    pass


class NoMatch(TreeError):
    pass


@dataclass(frozen=True)
class Rect:
    x1: int
    y1: int
    x2: int
    y2: int

    @property
    def centre(self) -> tuple[int, int]:
        return (self.x1 + self.x2) // 2, (self.y1 + self.y2) // 2

    @property
    def area(self) -> int:
        return max(0, self.x2 - self.x1) * max(0, self.y2 - self.y1)

    @property
    def empty(self) -> bool:
        return self.x2 <= self.x1 or self.y2 <= self.y1

    def contains(self, x: int, y: int) -> bool:
        return self.x1 <= x <= self.x2 and self.y1 <= y <= self.y2


@dataclass(frozen=True)
class Node:
    index: int
    text: str
    resource_id: str
    desc: str
    class_name: str
    package: str
    checkable: bool
    checked: bool
    clickable: bool
    bounds: Rect


@dataclass(frozen=True)
class Selector:
    text: str = ""
    resource_id: str = ""
    desc: str = ""
    text_contains: str = ""
    class_name: str = ""
    index: int = 0

    @property
    def empty(self) -> bool:
        return not (
            self.text or self.resource_id or self.desc or self.text_contains or self.class_name
        )

    def matches(self, node: Node) -> bool:
        return (
            (not self.text or node.text == self.text)
            and (not self.resource_id or node.resource_id == self.resource_id)
            and (not self.desc or node.desc == self.desc)
            and (not self.text_contains or self.text_contains in node.text)
            and (not self.class_name or node.class_name == self.class_name)
        )

    def __str__(self) -> str:
        fields = (
            ("text", self.text),
            ("id", self.resource_id),
            ("desc", self.desc),
            ("textContains", self.text_contains),
            ("class", self.class_name),
            ("index", self.index),
        )
        parts = [f"{name}={value}" for name, value in fields if value]
        return "{" + ", ".join(parts) + "}"


def _bounds(text: str) -> Rect:
    digits = text.replace("[", " ").replace("]", " ").replace(",", " ").split()
    if len(digits) != 4:
        return Rect(0, 0, 0, 0)
    try:
        return Rect(*map(int, digits))
    except ValueError:
        return Rect(0, 0, 0, 0)


def parse_dump(xml: str) -> list[Node]:
    """Decode a UIAutomator hierarchy, in document order, which selectors index into."""
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError as error:
        raise TreeError(f"parsing dump: {error}") from error
    nodes = [
        Node(
            index=index,
            text=element.get("text", ""),
            resource_id=element.get("resource-id", ""),
            desc=element.get("content-desc", ""),
            class_name=element.get("class", ""),
            package=element.get("package", ""),
            checkable=element.get("checkable") == "true",
            checked=element.get("checked") == "true",
            clickable=element.get("clickable") == "true",
            bounds=_bounds(element.get("bounds", "")),
        )
        for index, element in enumerate(root.iter("node"))
    ]
    if not nodes:
        raise TreeError("dump has no nodes")
    return nodes


def resolve(nodes: list[Node], selector: Selector) -> Node:
    """The node a selector names, or NoMatch saying what it found instead."""
    if selector.empty:
        raise NoMatch("empty selector")
    found = 0
    for node in nodes:
        if not selector.matches(node):
            continue
        if found == selector.index:
            return node
        found += 1
    raise NoMatch(f"no matching node for {selector} ({found} match(es))")


def _same_row_switch(nodes: list[Node], label: Node) -> Node | None:
    """Find the nearest radio on the left or switch on the right.

    A two-line row's switch can start below the title's centre. Require vertical
    overlap, but not just touching edges, which belong to adjacent rows.
    """
    best, best_distance = None, 0
    row = label.bounds
    for node in nodes:
        box = node.bounds
        if not node.checkable or box.empty or box.y2 <= row.y1 or box.y1 >= row.y2:
            continue
        if box.x1 >= row.x2:
            distance = box.x1 - row.x2
        elif box.x2 <= row.x1:
            distance = row.x1 - box.x2
        else:
            # Overlapping controls are handled by the smallest-checkable rule.
            continue
        if best is None or distance < best_distance:
            best, best_distance = node, distance
    return best


def hit_target(nodes: list[Node], node: Node) -> Node:
    """Prefer a settings row's state-bearing control over its clickable container."""
    x, y = node.bounds.centre
    under = [
        n
        for n in nodes
        if (n.checkable or n.clickable) and not n.bounds.empty and n.bounds.contains(x, y)
    ]

    def area(item: Node) -> int:
        return item.bounds.area

    return (
        min((n for n in under if n.checkable), key=area, default=None)
        or _same_row_switch(nodes, node)
        or min((n for n in under if n.clickable), key=area, default=None)
        or node
    )


def label_of(node: Node) -> tuple[str, str]:
    """The field to write into a selector, preferring what a person sees."""
    for field in ("desc", "text", "id"):
        if value := field_value(node, field):
            return field, value
    return "", ""


def field_value(node: Node, field: str) -> str:
    return {"desc": node.desc, "text": node.text, "id": node.resource_id}.get(field, "")


def kind_of(node: Node) -> str:
    return node.class_name.rpartition(".")[2].lower() or "node"


def _selector_json(field: str, value: str, class_name: str | None, index: int | None) -> str:
    parts = []
    if class_name is not None:
        parts.append(f'"class": {_quote(class_name)}')
    if index is not None:
        parts.append(f'"index": {index}')
    parts.append(f'"{field}": {_quote(value)}')
    return "{" + ", ".join(parts) + "}"


def _quote(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


@dataclass
class ProbeRow:
    selector: str
    notes: list[str]


def probe_rows(
    nodes: list[Node], focus: str | None = None, show_all: bool = False
) -> list[ProbeRow]:
    """Show one selector per tap target, disambiguating by class before index."""
    chosen: dict[int, tuple[Node, Node]] = {}

    def score(node: Node, target: Node) -> tuple[bool, bool]:
        # Prefer readable labels to ids, then prefer the control's own bounds.
        return label_of(node)[0] == "id", node.bounds != target.bounds

    for node in nodes:
        field, _ = label_of(node)
        interactive = node.clickable or node.checkable or "EditText" in node.class_name
        if not field or (field == "id" and not show_all and not interactive):
            continue
        target = hit_target(nodes, node)
        previous = chosen.get(target.index)
        if previous is None or score(node, target) < score(previous[0], target):
            chosen[target.index] = node, target

    groups: dict[tuple[str, str], list[Node]] = {}
    for node, _ in chosen.values():
        groups.setdefault(label_of(node), []).append(node)

    focus_package = focus.partition("/")[0] if focus else ""
    rows = []
    for node, target in chosen.values():
        field, value = label_of(node)
        notes = [kind_of(target)]
        if node.package and focus_package and node.package != focus_package:
            notes.append("in " + node.package)
        if target.checkable and target.checked:
            notes.append("checked")

        class_name = rank = None
        group = groups[(field, value)]
        if len(group) > 1:
            if len({other.class_name for other in group}) == len(group):
                class_name = node.class_name
                notes.append("label shared, class tells them apart")
            else:
                # resolve(text=...) also counts nodes labelled by their description.
                rank = sum(
                    1
                    for other in nodes
                    if other.index < node.index and field_value(other, field) == value
                )
                notes.append(f"{len(group)} share label and class")
        rows.append(ProbeRow(_selector_json(field, value, class_name, rank), notes))
    return rows


def unlabelled_clickable(nodes: list[Node]) -> int:
    return sum(1 for node in nodes if not label_of(node)[0] and node.clickable)


def render_probe(focus: str | None, rows: list[ProbeRow], unlabelled: int) -> str:
    lines = []
    if focus:
        lines.append(f"screen  {focus}")
    width = max((len(row.selector) for row in rows), default=0)
    for position, row in enumerate(rows):
        lines.append(f"{position + 1:3d}  {row.selector:<{width}}  {', '.join(row.notes)}")
    if unlabelled:
        lines.append(
            f"{unlabelled} clickable node(s) carry no label, so no selector can reach them"
        )
    return "\n".join(lines) + "\n"
