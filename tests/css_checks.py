"""Reads the app's stylesheet for the design guardrails (tests/test_design_guardrails.py): CSS variables that resolve to
nothing (#751) and type sizes off the scale however they are written (#760). Nothing here needs a browser."""
from __future__ import annotations

import ast
import operator
import re
from dataclasses import dataclass, field

import tinycss2

REM = 16
# Conditions and layers that hold ordinary rules. @font-face and @property hold descriptors.
_NESTING = {"media", "supports", "container", "layer", "scope", "starting-style", "keyframes"}
_CALCULATIONS = {"calc", "min", "max", "clamp"}


@dataclass(frozen=True)
class Declaration:
    selector: str
    media: tuple[str, ...]  # the @media conditions around the rule, outermost first
    name: str
    line: int
    value: list = field(compare=False, repr=False)

    @property
    def text(self) -> str:
        return " ".join(tinycss2.serialize(self.value).split())


def _text(tokens) -> str:
    return " ".join(tinycss2.serialize(tokens).split())


def declarations(css: str) -> list[Declaration]:
    """Every declaration with the rule it is in, through nested conditions and nested rules. Comments are ignored."""
    found: list[Declaration] = []

    def block(content, selector, media):
        for node in tinycss2.parse_blocks_contents(content, skip_comments=True, skip_whitespace=True):
            if node.type == "declaration":
                found.append(Declaration(selector, media, node.name, node.source_line, node.value))
            else:
                rule(node, selector, media)

    def rule(node, selector, media):
        if node.type == "error":
            raise ValueError(f"line {node.source_line}: {node.message}")
        if node.type == "qualified-rule":
            block(node.content, _text(node.prelude), media)
        elif node.type == "at-rule" and node.content is not None and node.lower_at_keyword in _NESTING:
            inner = (*media, _text(node.prelude)) if node.lower_at_keyword == "media" else media
            if selector:
                block(node.content, selector, inner)
                return
            for child in tinycss2.parse_rule_list(node.content, skip_comments=True, skip_whitespace=True):
                rule(child, selector, inner)

    for node in tinycss2.parse_stylesheet(css, skip_comments=True, skip_whitespace=True):
        rule(node, "", ())
    return found


def _registered(css: str) -> set[str]:
    """Names given a value by @property, which needs no declaration."""
    names = set()
    for node in tinycss2.parse_stylesheet(css, skip_comments=True, skip_whitespace=True):
        if node.type == "at-rule" and node.lower_at_keyword == "property" and node.content is not None:
            inside = tinycss2.parse_blocks_contents(node.content, skip_comments=True, skip_whitespace=True)
            if any(d.type == "declaration" and d.lower_name == "initial-value" for d in inside):
                names.add(_text(node.prelude))
    return names


def _variable(function) -> tuple[str, list | None]:
    """The name in a var() and its fallback tokens, None when it has none. An empty fallback is a working one."""
    inside = function.arguments
    comma = next((i for i, token in enumerate(inside) if token.type == "literal" and token.value == ","), None)
    return _text(inside if comma is None else inside[:comma]), None if comma is None else inside[comma + 1:]


def _unresolved(tokens, known) -> list[str]:
    missing = []
    for token in tokens:
        if token.type == "function" and token.lower_name == "var":
            name, fallback = _variable(token)
            if name in known:
                continue
            if fallback is None:
                missing.append(name)
            else:
                missing += _unresolved(fallback, known)
        elif token.type == "function":
            missing += _unresolved(token.arguments, known)
        elif hasattr(token, "content") and isinstance(token.content, list):
            missing += _unresolved(token.content, known)
    return missing


def unresolved_variables(css: str, runtime=()) -> list[str]:
    """Each var() that no declaration, @property value, documented runtime input or fallback can fill.

    A variable a narrower rule declares counts as defined: which elements sit inside that rule is in the templates,
    not here. ``runtime`` names the inputs a script sets without a value in the stylesheet.
    """
    rules = declarations(css)
    known = {d.name for d in rules if d.name.startswith("--")} | _registered(css) | set(runtime)
    return [f"line {d.line}, {d.selector} {{ {d.name} }}: {name}" for d in rules for name in _unresolved(d.value, known)]


# ---------------------------------------------------------------- type sizes
def type_scale(css: str) -> dict[str, set[float]]:
    """The --t-* tokens in pixels. A token has one value for each density that sets it."""
    scale: dict[str, set[float]] = {}
    for d in declarations(css):
        if d.name.startswith("--t-") and d.selector.startswith(":root"):
            number = re.fullmatch(r"([0-9.]+)rem", d.text)
            if number is None:
                raise ValueError(f"line {d.line}: {d.name} is not a rem size")
            scale.setdefault(d.name, set()).add(float(number[1]) * REM)
    return scale


def _size_tokens(d: Declaration) -> list:
    """The size in a font-size or font declaration; empty when it takes its size from elsewhere (inherit)."""
    parts = [token for token in d.value if token.type not in ("whitespace", "comment")]
    if len(parts) == 1 and parts[0].type == "ident" and parts[0].lower_value in (
            "inherit", "initial", "unset", "revert", "revert-layer"):
        return []
    if d.name == "font-size":
        return parts
    slash = next((i for i, token in enumerate(parts) if token.type == "literal" and token.value == "/"), None)
    if slash:
        return [parts[slash - 1]]
    sized = [token for token in parts if token.type in ("dimension", "percentage")
             or token.type == "function" and token.lower_name in _CALCULATIONS | {"var"}]
    return sized[:1] or parts[:1]


_OPERATORS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}


def _arithmetic(expression: str) -> float:
    """Work out a calculation made of numbers only. Anything else is a ValueError."""
    def value(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.BinOp) and type(node.op) in _OPERATORS:
            return _OPERATORS[type(node.op)](value(node.left), value(node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            number = value(node.operand)
            return -number if isinstance(node.op, ast.USub) else number
        raise ValueError(expression)

    try:
        return value(ast.parse(expression.strip(), mode="eval").body)
    except (SyntaxError, ZeroDivisionError) as error:
        raise ValueError(expression) from error


def _arguments(tokens) -> list[list]:
    parts: list[list] = [[]]
    for token in tokens:
        if token.type == "literal" and token.value == ",":
            parts.append([])
        else:
            parts[-1].append(token)
    return parts


def _on_scale(tokens, scale: dict[str, set[float]]) -> bool:
    """Whether a size lands on the scale in every density. em, % and viewport units depend on where the text is, so
    they never do."""
    steps = {round(step, 3) for sizes in scale.values() for step in sizes}
    tokens = [token for token in tokens if token.type not in ("whitespace", "comment")]
    if len(tokens) == 1 and tokens[0].type == "function":
        only = tokens[0]
        if only.lower_name == "var":
            name, _ = _variable(only)
            return name in scale
        if only.lower_name in ("min", "max", "clamp"):
            return all(_on_scale(argument, scale) for argument in _arguments(only.arguments))

    def pixels(tokens, density: int) -> str:
        text = ""
        for token in tokens:
            if token.type == "dimension" and token.lower_unit in ("rem", "px"):
                text += repr(token.value * (REM if token.lower_unit == "rem" else 1))
            elif token.type == "number":
                text += repr(token.value)
            elif token.type == "whitespace":
                text += " "
            elif token.type == "literal" and token.value in "+-*/":
                text += token.value
            elif token.type == "() block":
                text += f"({pixels(token.content, density)})"
            elif token.type == "function" and token.lower_name == "calc":
                text += f"({pixels(token.arguments, density)})"
            elif token.type == "function" and token.lower_name == "var" and _variable(token)[0] in scale:
                sizes = sorted(scale[_variable(token)[0]])
                text += repr(sizes[min(density, len(sizes) - 1)])
            else:
                raise ValueError(token.type)
        return text

    try:
        return all(round(_arithmetic(pixels(tokens, density)), 3) in steps for density in (0, 1))
    except ValueError:
        return False


def _is_narrow_title(d: Declaration) -> bool:
    """DESIGN.md section 4: page and record titles reduce to 1.5 rem at 760 px and narrower."""
    widths = [float(w) for query in d.media for w in re.findall(r"max-width:\s*([0-9.]+)px", query)]
    titles = all(re.search(r"(?:^|\s)h[12]$", part.strip()) for part in d.selector.split(","))
    return d.text == "1.5rem" and titles and bool(widths) and min(widths) <= 760


def _is_pixels(tokens) -> bool:
    return len(tokens) == 1 and tokens[0].type == "dimension" and tokens[0].lower_unit == "px"


def _sizes(css: str):
    for d in declarations(css):
        if d.name in ("font-size", "font") and (tokens := _size_tokens(d)):
            yield d, tokens


def pixel_sizes(css: str) -> list[str]:
    """Type sizes written as a plain number of pixels."""
    return [f"{d.selector}: {_text(tokens)}" for d, tokens in _sizes(css) if _is_pixels(tokens)]


def off_scale_sizes(css: str, scale: dict[str, set[float]] | None = None) -> list[str]:
    """Type sizes in rem, em, % or a calculation that are not a step of the scale. Plain pixels are pixel_sizes()."""
    scale = scale or type_scale(css)
    return [f"{d.selector}: {_text(tokens)}" for d, tokens in _sizes(css)
            if not _is_pixels(tokens) and not _is_narrow_title(d) and not _on_scale(tokens, scale)]
