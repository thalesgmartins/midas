"""Testes de paridade CSS para classes responsivas usadas nos templates Jinja2."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = ROOT / "app" / "web" / "templates"
TAILWIND_CSS = ROOT / "app" / "web" / "static" / "css" / "tailwind.min.css"
MIDAS_CSS = ROOT / "app" / "web" / "static" / "css" / "midas.css"

_CLASS_ATTR_RE = re.compile(r'class="([^"]+)"')
_RESPONSIVE_RE = re.compile(r"^(?:sm|md|lg|xl):[A-Za-z0-9_\-\[\]/.:%]+$")


def _escape_css_class(token: str) -> str:
    """Converte um nome de classe Tailwind em seletor CSS escapado.

    Args:
        token: Nome literal da classe CSS (ex.: ``lg:grid-cols-5``).

    Returns:
        Seletor escapado correspondente (ex.: ``.lg\\:grid-cols-5``).
    """
    escaped = re.sub(r"([:\[\]/\.%])", r"\\\1", token)
    return f".{escaped}"


def _collect_responsive_classes() -> dict[str, set[str]]:
    """Coleta classes responsivas (sm/md/lg/xl) por arquivo de template.

    Returns:
        Mapa ``caminho_relativo -> conjunto_de_classes``.
    """
    found: dict[str, set[str]] = {}
    for html_path in sorted(TEMPLATES_DIR.rglob("*.html")):
        content = html_path.read_text(encoding="utf-8")
        tokens: set[str] = set()
        for match in _CLASS_ATTR_RE.finditer(content):
            raw = re.sub(r"\{\{.*?\}\}|\{%.*?%\}", " ", match.group(1))
            for tok in raw.split():
                if _RESPONSIVE_RE.match(tok):
                    tokens.add(tok)
        if tokens:
            rel = str(html_path.relative_to(ROOT))
            found[rel] = tokens
    return found


def test_all_responsive_classes_exist_in_stylesheets() -> None:
    """Garante que nenhuma classe sm:/md:/lg:/xl: fique ausente dos CSS locais."""
    css_bundle = (
        TAILWIND_CSS.read_text(encoding="utf-8")
        + "\n"
        + MIDAS_CSS.read_text(encoding="utf-8")
    )
    usage = _collect_responsive_classes()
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
