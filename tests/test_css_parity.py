"""Testes de paridade CSS para classes utilitárias Tailwind nos templates Jinja2."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = ROOT / "app" / "web" / "templates"
TAILWIND_CSS = ROOT / "app" / "web" / "static" / "css" / "tailwind.min.css"
MIDAS_CSS = ROOT / "app" / "web" / "static" / "css" / "midas.css"

_CLASS_ATTR_RE = re.compile(r'class="([^"]+)"')
_JINJA_TAG_RE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}")
_JINJA_STR_RE = re.compile(r"'([^']+)'")
_RESPONSIVE_RE = re.compile(r"^(?:sm|md|lg|xl):[A-Za-z0-9_\-\[\]/.:%]+$")
_TAILWIND_UTILITY_RE = re.compile(
    r"^(?:(?:sm|md|lg|xl|2xl|hover|focus|focus-visible|disabled|group-open"
    r"|last|first|odd|even):)*"
    r"(?:p|px|py|pt|pr|pb|pl|m|mx|my|mt|mr|mb|ml|w|h|min-w|max-w|min-h|max-h"
    r"|gap|gap-x|gap-y|space-x|space-y|grid|grid-cols|col-span|flex|inline-flex"
    r"|block|inline-block|hidden|items|justify|text|bg|border|rounded|opacity"
    r"|shadow|z|top|bottom|left|right|inset|overflow|whitespace|truncate|leading"
    r"|tracking|font|cursor|transition|duration|rotate|translate|scale|divide"
    r"|ring|outline|sr-only|pointer-events|select|shrink|grow|flex-1|flex-wrap"
    r"|flex-col|flex-row|relative|absolute|fixed|sticky|tabular-nums|uppercase"
    r"|lowercase|capitalize|underline|no-underline|line-through|break"
    r"|antialiased)(?:-[A-Za-z0-9_\[\]/.:%-]+)?$"
)


def _escape_css_class(token: str) -> str:
    """Converte um nome de classe Tailwind em seletor CSS escapado.

    Args:
        token: Nome literal da classe CSS (ex.: ``lg:grid-cols-5``).

    Returns:
        Seletor escapado correspondente (ex.: ``.lg\\:grid-cols-5``).
    """
    escaped = re.sub(r"([:\[\]/\.%])", r"\\\1", token)
    return f".{escaped}"


def _extract_tokens(html_text: str) -> set[str]:
    """Extrai tokens de classes CSS de atributos class, incluindo strings Jinja.

    Args:
        html_text: Conteúdo HTML/Jinja2 bruto de um template.

    Returns:
        Conjunto de tokens encontrados.
    """
    tokens: set[str] = set()
    for match in _CLASS_ATTR_RE.finditer(html_text):
        raw = match.group(1)
        cleaned = _JINJA_TAG_RE.sub(" ", raw)
        tokens.update(cleaned.split())
        for literal in _JINJA_STR_RE.findall(raw):
            tokens.update(literal.split())
    return tokens


def _collect_matching_classes(pattern: re.Pattern[str]) -> dict[str, set[str]]:
    """Coleta classes que casam com ``pattern`` por arquivo de template.

    Args:
        pattern: Expressão regular aplicada a cada token de classe.

    Returns:
        Mapa ``caminho_relativo -> conjunto_de_classes``.
    """
    found: dict[str, set[str]] = {}
    for html_path in sorted(TEMPLATES_DIR.rglob("*.html")):
        content = html_path.read_text(encoding="utf-8")
        tokens = {t for t in _extract_tokens(content) if pattern.match(t)}
        if tokens:
            rel = str(html_path.relative_to(ROOT))
            found[rel] = tokens
    return found


def _load_css_bundle() -> str:
    """Carrega o CSS combinado de tailwind.min.css e midas.css.

    Returns:
        Conteúdo concatenado das folhas de estilo locais.
    """
    return (
        TAILWIND_CSS.read_text(encoding="utf-8")
        + "\n"
        + MIDAS_CSS.read_text(encoding="utf-8")
    )


def test_all_responsive_classes_exist_in_stylesheets() -> None:
    """Garante que nenhuma classe sm:/md:/lg:/xl: fique ausente dos CSS locais."""
    css_bundle = _load_css_bundle()
    usage = _collect_matching_classes(_RESPONSIVE_RE)
    missing: list[str] = []

    for rel_path, classes in usage.items():
        for cls in sorted(classes):
            selector = _escape_css_class(cls)
            if selector not in css_bundle:
                missing.append(f"{rel_path}: {cls} ({selector})")

    assert not missing, (
        "Classes responsivas sem definição em tailwind.min.css ou midas.css:\n"
        + "\n".join(missing)
    )


def test_all_tailwind_utility_classes_exist_in_stylesheets() -> None:
    """Garante que todas as classes utilitárias Tailwind existam no CSS compilado."""
    css_bundle = _load_css_bundle()
    usage = _collect_matching_classes(_TAILWIND_UTILITY_RE)
    missing: list[str] = []

    for rel_path, classes in usage.items():
        for cls in sorted(classes):
            selector = _escape_css_class(cls)
            if selector not in css_bundle:
                missing.append(f"{rel_path}: {cls} ({selector})")

    assert not missing, (
        "Classes Tailwind sem definição em tailwind.min.css ou midas.css "
        "(recompilar tailwind.min.css):\n" + "\n".join(missing)
    )
