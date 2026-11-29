"""Dual-mode UI inspection harness (BeautifulSoup HTML + optional Chromium)."""

import importlib
import importlib.util
import logging
from dataclasses import dataclass, field
from typing import Protocol

from bs4 import BeautifulSoup, Tag

logger = logging.getLogger(__name__)


class PageLike(Protocol):
    """Minimal Playwright ``Page`` protocol for type-safe browser inspection."""

    def on(self, event: str, handler: object) -> None:
        """Register an event listener on the page."""
        ...

    def goto(self, url: str, *, wait_until: str = "load") -> object:
        """Navigate to a URL."""
        ...

    def evaluate(self, expression: str, arg: object = None) -> object:
        """Evaluate JavaScript in the page context."""
        ...

    def locator(self, selector: str) -> "LocatorLike":
        """Create a Playwright locator for a CSS selector."""
        ...


class LocatorLike(Protocol):
    """Minimal Playwright ``Locator`` protocol."""

    @property
    def first(self) -> "LocatorLike":
        """Return locator matching the first element."""
        ...

    def count(self) -> int:
        """Return count of matched elements."""
        ...

    def select_option(self, value: str) -> list[str]:
        """Select option on a native ``<select>`` element."""
        ...

    def click(self) -> None:
        """Click the matched element."""
        ...

    def locator(self, selector: str) -> "LocatorLike":
        """Create a nested locator scoped to the matched element."""
        ...

    def evaluate(self, expression: str, arg: object = None) -> object:
        """Evaluate JS with the matched element as argument."""
        ...


@dataclass(frozen=True)
class DropdownControlInfo:
    """Structural metadata for a native or custom dropdown control."""

    name: str
    element_id: str | None
    tag: str
    is_custom: bool
    has_trigger_button: bool
    has_listbox_or_menu: bool
    option_values: list[str] = field(default_factory=list)
    htmx_trigger_change: bool = False
    form_action: str | None = None


@dataclass(frozen=True)
class UiInspectionResult:
    """Fact-based inspection summary of a rendered HTML document."""

    url: str
    title: str
    nav_links: list[tuple[str, str]]
    favicon_href: str | None
    has_brand_svg_logo: bool
    has_baseline_brand_icon: bool
    brand_wordmark_present: bool
    user_avatar_text: str | None
    static_asset_urls: list[str]
    external_asset_urls: list[str]
    controls: list[DropdownControlInfo]
    has_quote_button: bool
    has_quote_msg: bool
    has_hero_priorities: bool
    has_base_context_header: bool


@dataclass(frozen=True)
class BrowserInspectionResult:
    """Runtime inspection summary collected from headless Chromium."""

    url: str
    console_errors: list[str]
    page_errors: list[str]
    failed_responses: list[tuple[int, str]]
    logo_visible: bool
    logo_bbox: tuple[float, float, float, float] | None
    body_bg: str
    body_color: str
    visible_native_selects: list[str]


def _attr_str(tag: Tag, attr: str) -> str | None:
    raw = tag.get(attr)
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list) and raw:
        return " ".join(str(item) for item in raw)
    return None


def _tag_classes(tag: Tag) -> set[str]:
    raw = tag.get("class")
    if isinstance(raw, list):
        return {str(c) for c in raw}
    if isinstance(raw, str):
        return set(raw.split())
    return set()


_DROPDOWN_MARKERS = ("data-dropdown", "data-select", "data-midas-select")
_WRAPPER_STOP_TAGS = frozenset({"form", "main", "body", "html", "[document]"})
_BACKING_CONTROL_SEL = "select[name], input[type='hidden'][name]"
_TRIGGER_SELECTOR = ", ".join(
    [
        "button[aria-haspopup='listbox']",
        "button[aria-expanded]",
        "[data-dropdown-trigger]",
    ]
)
_MENU_SELECTOR = "[role='listbox'], [data-dropdown-menu], [data-dropdown-list]"
_WRAPPER_TRIGGER_SEL = "button, [role='combobox'], [data-dropdown-trigger]"
_WRAPPER_MENU_SEL = ", ".join(
    [
        "[role='listbox']",
        "[data-dropdown-menu]",
        "[data-dropdown-list]",
        "ul",
    ]
)
_OPTION_SELECTOR = "[role='option'], [data-dropdown-option], [data-value]"


def _is_explicit_dropdown_wrapper(tag: Tag) -> bool:
    has_marker = any(tag.has_attr(attr) for attr in _DROPDOWN_MARKERS)
    return has_marker or _attr_str(tag, "role") == "combobox"


def _has_nested_dropdown_wrapper(container: Tag) -> bool:
    for desc in container.find_all(True):
        if _is_explicit_dropdown_wrapper(desc):
            return True
        has_trig = desc.select_one(_TRIGGER_SELECTOR) is not None
        has_menu = desc.select_one(_MENU_SELECTOR) is not None
        if has_trig and has_menu and desc.select_one(_BACKING_CONTROL_SEL) is not None:
            return True
    return False


def _find_dropdown_wrapper(tag: Tag) -> Tag | None:
    parent = tag.parent
    depth = 0
    while isinstance(parent, Tag) and depth < 4:
        if (parent.name or "").lower() in _WRAPPER_STOP_TAGS:
            break
        if _is_explicit_dropdown_wrapper(parent):
            return parent
        has_trigger = parent.select_one(_TRIGGER_SELECTOR) is not None
        has_menu = parent.select_one(_MENU_SELECTOR) is not None
        if has_trigger and has_menu:
            backing_controls = parent.select(_BACKING_CONTROL_SEL)
            if len(backing_controls) <= 1 and not _has_nested_dropdown_wrapper(parent):
                return parent
        parent = parent.parent
        depth += 1
    return None


def _is_hidden_select(tag: Tag, wrapper: Tag | None) -> bool:
    if wrapper is not None:
        return True
    classes = _tag_classes(tag)
    if classes & {"hidden", "sr-only", "invisible"}:
        return True
    if tag.has_attr("hidden") or _attr_str(tag, "aria-hidden") == "true":
        return True
    style = (_attr_str(tag, "style") or "").replace(" ", "").lower()
    return "display:none" in style or "visibility:hidden" in style


def _infer_htmx_change(tag: Tag) -> bool:
    trigger = _attr_str(tag, "hx-trigger") or ""
    if "change" in trigger:
        return True
    if tag.has_attr("hx-post") or tag.has_attr("hx-get"):
        return True
    form = tag.find_parent("form")
    if isinstance(form, Tag):
        form_trigger = _attr_str(form, "hx-trigger") or ""
        if "change" in form_trigger:
            return True
    return False


def _infer_form_action(tag: Tag) -> str | None:
    form = tag.find_parent("form")
    if not isinstance(form, Tag):
        return _attr_str(tag, "hx-post") or _attr_str(tag, "hx-get")
    action = _attr_str(form, "action")
    hx_get = _attr_str(form, "hx-get")
    hx_post = _attr_str(form, "hx-post")
    return action or hx_get or hx_post


def _option_value(opt: Tag) -> str | None:
    if opt.has_attr("value"):
        return _attr_str(opt, "value")
    return opt.get_text(strip=True)


def _extract_controls(soup: BeautifulSoup) -> list[DropdownControlInfo]:
    controls: list[DropdownControlInfo] = []
    seen_names: set[str] = set()

    for select_tag in soup.select("select[name]"):
        name = _attr_str(select_tag, "name") or ""
        if not name:
            continue
        wrapper = _find_dropdown_wrapper(select_tag)
        is_custom = _is_hidden_select(select_tag, wrapper)
        trig_el = wrapper.select_one(_WRAPPER_TRIGGER_SEL) if wrapper else None
        menu_el = wrapper.select_one(_WRAPPER_MENU_SEL) if wrapper else None
        has_trigger = trig_el is not None
        has_menu = menu_el is not None
        options = [_option_value(opt) for opt in select_tag.find_all("option")]
        controls.append(
            DropdownControlInfo(
                name=name,
                element_id=_attr_str(select_tag, "id"),
                tag="select",
                is_custom=is_custom,
                has_trigger_button=has_trigger,
                has_listbox_or_menu=has_menu,
                option_values=[val for val in options if val is not None],
                htmx_trigger_change=_infer_htmx_change(select_tag),
                form_action=_infer_form_action(select_tag),
            )
        )
        seen_names.add(name)

    for input_tag in soup.select("input[type='hidden'][name]"):
        name = _attr_str(input_tag, "name") or ""
        if not name or name in seen_names:
            continue
        wrapper = _find_dropdown_wrapper(input_tag)
        if wrapper is None:
            continue
        opt_tags = wrapper.select(_OPTION_SELECTOR)
        option_vals: list[str] = []
        for opt in opt_tags:
            if opt.has_attr("data-value"):
                val = _attr_str(opt, "data-value")
            else:
                val = opt.get_text(strip=True)
            if val is not None:
                option_vals.append(val)
        has_trig = wrapper.select_one(_WRAPPER_TRIGGER_SEL) is not None
        has_menu = wrapper.select_one(_WRAPPER_MENU_SEL) is not None
        controls.append(
            DropdownControlInfo(
                name=name,
                element_id=_attr_str(input_tag, "id"),
                tag="input",
                is_custom=True,
                has_trigger_button=has_trig,
                has_listbox_or_menu=has_menu,
                option_values=option_vals,
                htmx_trigger_change=_infer_htmx_change(input_tag),
                form_action=_infer_form_action(input_tag),
            )
        )
        seen_names.add(name)

    return controls


def _brand_candidates_from_sidebar(sidebar: Tag) -> list[Tag]:
    candidates: list[Tag] = []
    for child in sidebar.children:
        if not isinstance(child, Tag):
            continue
        if (child.name or "").lower() == "nav":
            break
        if child.select_one("button[hx-post='/cotacoes/atualizar']") is not None:
            continue
        candidates.append(child)
    return candidates


def _inspect_branding(soup: BeautifulSoup) -> tuple[bool, bool, bool]:
    sidebar = soup.select_one("aside#sidebar")
    brand_container: Tag | None = None
    brand_sel = "svg, i.mdi-finance, img[src$='.svg']"
    if sidebar is not None:
        candidates = _brand_candidates_from_sidebar(sidebar)
        for cand in candidates:
            if "Midas" in cand.get_text() and cand.select_one(brand_sel) is not None:
                brand_container = cand
                break
        if brand_container is None:
            for cand in candidates:
                if "Midas" in cand.get_text():
                    brand_container = cand
                    break
        if brand_container is None:
            for cand in candidates:
                if cand.select_one(brand_sel) is not None:
                    brand_container = cand
                    break
    else:
        for block in soup.select("main div, main a, main header"):
            has_logo = block.select_one(brand_sel) is not None
            if "Midas" in block.get_text() and (has_logo or brand_container is None):
                brand_container = block

    if brand_container is None:
        return False, False, "Midas" in soup.get_text()

    svg_el = brand_container.select_one("svg, img[src$='.svg']")
    has_svg = svg_el is not None
    has_baseline_icon = brand_container.select_one("i.mdi-finance") is not None
    has_wordmark = "Midas" in brand_container.get_text()
    return has_svg, has_baseline_icon, has_wordmark


def inspect_html_document(html: str, url: str) -> UiInspectionResult:
    """Inspect rendered HTML markup for structure, assets, branding, and dropdowns.

    Args:
        html: Full HTML response body.
        url: Request URL or path associated with the HTML response.

    Returns:
        ``UiInspectionResult`` containing objective structural facts.
    """
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(strip=True) if soup.title else ""

    nav_links: list[tuple[str, str]] = []
    for anchor in soup.select("aside#sidebar nav a"):
        href = _attr_str(anchor, "href") or ""
        label = " ".join(anchor.get_text().split())
        nav_links.append((href, label))

    favicon_tag = soup.select_one("link[rel='icon']")
    favicon_href = _attr_str(favicon_tag, "href") if favicon_tag else None

    has_svg, has_baseline_icon, has_wordmark = _inspect_branding(soup)

    avatar_el = soup.select_one("header div.rounded-full[title]")
    avatar_text = avatar_el.get_text(strip=True) if avatar_el else None

    static_assets: list[str] = []
    external_assets: list[str] = []
    asset_selectors = [
        ("link[href]", "href"),
        ("script[src]", "src"),
        ("img[src]", "src"),
    ]
    for selector, attr in asset_selectors:
        for el in soup.select(selector):
            ref = (_attr_str(el, attr) or "").strip()
            ref_lower = ref.lower()
            if ref.startswith("/static/"):
                static_assets.append(ref)
            elif ref_lower.startswith(("http://", "https://", "//")):
                external_assets.append(ref)

    quote_btn = soup.select_one("button[hx-post='/cotacoes/atualizar']")
    return UiInspectionResult(
        url=url,
        title=title,
        nav_links=nav_links,
        favicon_href=favicon_href,
        has_brand_svg_logo=has_svg,
        has_baseline_brand_icon=has_baseline_icon,
        brand_wordmark_present=has_wordmark,
        user_avatar_text=avatar_text,
        static_asset_urls=static_assets,
        external_asset_urls=external_assets,
        controls=_extract_controls(soup),
        has_quote_button=quote_btn is not None,
        has_quote_msg=soup.select_one("#quote-msg") is not None,
        has_hero_priorities=soup.select_one("#hero-priorities") is not None,
        has_base_context_header=(
            soup.select_one("header #global-ticker-search") is not None
            and soup.select_one("aside#sidebar") is not None
        ),
    )


def is_chromium_available() -> bool:
    """Detect whether Playwright and a Chromium binary are runnable locally.

    Returns:
        ``True`` if Playwright launches headless Chromium cleanly, else ``False``.
    """
    try:
        if importlib.util.find_spec("playwright") is None:
            return False
        if importlib.util.find_spec("playwright.sync_api") is None:
            return False
    except ModuleNotFoundError:
        return False

    pw_sync = importlib.import_module("playwright.sync_api")
    pw_errors = importlib.import_module("playwright._impl._errors")
    pw_error_cls = getattr(pw_errors, "Error", RuntimeError)

    try:
        with pw_sync.sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            browser.close()
        return True
    except (ImportError, OSError, RuntimeError, pw_error_cls) as exc:
        logger.info("Playwright Chromium unavailable: %s", exc)
        return False


def inspect_rendered_page(page: PageLike, url: str) -> BrowserInspectionResult:
    """Inspect a live page in headless Chromium for runtime and style health.

    Args:
        page: Active Playwright page instance.
        url: Loopback URL to navigate to and inspect.

    Returns:
        ``BrowserInspectionResult`` with console, response, and style facts.
    """
    console_errors: list[str] = []
    page_errors: list[str] = []
    failed_responses: list[tuple[int, str]] = []

    def _on_console(msg: object) -> None:
        msg_type = getattr(msg, "type", "")
        if msg_type == "error":
            console_errors.append(str(getattr(msg, "text", "")))

    def _on_pageerror(err: object) -> None:
        page_errors.append(str(err))

    def _on_response(resp: object) -> None:
        status = int(getattr(resp, "status", 200))
        if status >= 400:
            failed_responses.append((status, str(getattr(resp, "url", ""))))

    page.on("console", _on_console)
    page.on("pageerror", _on_pageerror)
    page.on("response", _on_response)
    page.goto(url, wait_until="networkidle")

    logo_loc = page.locator("aside#sidebar svg, main svg").first
    logo_visible = False
    logo_bbox: tuple[float, float, float, float] | None = None
    if logo_loc.count() > 0:
        bbox_js = "\n".join(
            [
                "el => {",
                "  const r = el.getBoundingClientRect();",
                "  return [r.x, r.y, r.width, r.height];",
                "}",
            ]
        )
        raw_box = logo_loc.evaluate(bbox_js)
        if isinstance(raw_box, list) and len(raw_box) == 4:
            x, y, w, h = (float(v) for v in raw_box)
            logo_bbox = (x, y, w, h)
            logo_visible = w > 0 and h > 0

    style_js = "\n".join(
        [
            "() => {",
            "  const s = getComputedStyle(document.body);",
            "  return [s.backgroundColor, s.color];",
            "}",
        ]
    )
    styles = page.evaluate(style_js)
    body_bg = str(styles[0]) if isinstance(styles, list) and len(styles) >= 2 else ""
    body_color = str(styles[1]) if isinstance(styles, list) and len(styles) >= 2 else ""

    raw_selects = page.evaluate(
        "() => Array.from(document.querySelectorAll('select[name]'))"
        ".filter(el => {"
        "  const cs = getComputedStyle(el);"
        "  return el.offsetParent !== null && cs.display !== 'none'"
        "    && cs.visibility !== 'hidden' && cs.opacity !== '0';"
        "}).map(el => el.getAttribute('name') || '')"
    )
    visible_selects: list[str] = []
    if isinstance(raw_selects, list):
        visible_selects = [str(s) for s in raw_selects if str(s)]

    return BrowserInspectionResult(
        url=url,
        console_errors=console_errors,
        page_errors=page_errors,
        failed_responses=failed_responses,
        logo_visible=logo_visible,
        logo_bbox=logo_bbox,
        body_bg=body_bg,
        body_color=body_color,
        visible_native_selects=visible_selects,
    )


def select_dropdown_option(
    page: PageLike,
    name: str,
    value: str,
) -> None:
    """Select an option on either a native ``<select>`` or custom dropdown.

    Args:
        page: Active Playwright page instance.
        name: Form field ``name`` attribute of the dropdown control.
        value: Option value to select.

    Raises:
        RuntimeError: When no matching control or option is found.
    """
    select_loc = page.locator(f"select[name='{name}']").first
    if select_loc.count() > 0:
        vis_js = "\n".join(
            [
                "el => el.offsetParent !== null",
                "  && getComputedStyle(el).display !== 'none'",
            ]
        )
        is_visible = bool(select_loc.evaluate(vis_js))
        if is_visible:
            select_loc.select_option(value)
            return

    safe_name = name.replace("'", "\\'")
    wrapper_sel = (
        f"[data-dropdown]:has([name='{safe_name}']), "
        f"[data-select]:has([name='{safe_name}']), "
        f"[data-midas-select]:has([name='{safe_name}']), "
        f"[role='combobox']:has([name='{safe_name}'])"
    )
    wrapper = page.locator(wrapper_sel).first
    if wrapper.count() == 0:
        field_loc = page.locator(f"[name='{safe_name}']").first
        if field_loc.count() == 0:
            raise RuntimeError(f"Dropdown trigger not found for field '{name}'.")
        wrapper = field_loc.locator("..")

    trigger_sel = ", ".join(
        [
            "[data-dropdown-trigger]",
            "button[aria-haspopup='listbox']",
            "button[aria-expanded]",
        ]
    )
    trigger_loc = wrapper.locator(trigger_sel).first
    if trigger_loc.count() == 0:
        trigger_loc = wrapper.locator("button, [role='combobox']").first
    if trigger_loc.count() == 0:
        raise RuntimeError(f"Dropdown trigger not found for field '{name}'.")
    trigger_loc.click()

    safe_val = value.replace("'", "\\'")
    option_loc = wrapper.locator(
        f"[data-value='{safe_val}'], [role='option'][data-value='{safe_val}']"
    ).first
    if option_loc.count() > 0:
        option_loc.click()
        return

    raise RuntimeError(f"Option '{value}' not found for dropdown '{name}'.")
