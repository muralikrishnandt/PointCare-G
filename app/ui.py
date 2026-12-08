"""Low-level Playwright helpers for PointCare Add Member UI.

Selectors prefer accessible labels / nearby controls. Custom dropdowns
(placeholder "Select an Option" / "Select Location") are handled by
open-then-click-exact-option. Delimited masks (SSN / phone) receive digits only.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Iterable
from weakref import WeakKeyDictionary

from playwright.async_api import Locator, Page, TimeoutError as PlaywrightTimeoutError

from app.perf import timed

logger = logging.getLogger(__name__)

# Per-page caches (invalidated on navigation / call cleanup).
_field_locators: WeakKeyDictionary[Page, dict[str, Locator]] = WeakKeyDictionary()
_form_roots: WeakKeyDictionary[Page, Locator] = WeakKeyDictionary()


async def wait_brief(page: Page, ms: int = 200) -> None:
    await page.wait_for_timeout(ms)


def clear_field_locator_cache(page: Page | None = None) -> None:
    """Drop cached field locators / form roots for one page or all pages."""
    if page is None:
        _field_locators.clear()
        _form_roots.clear()
        return
    try:
        _field_locators.pop(page, None)
    except Exception:
        pass
    try:
        _form_roots.pop(page, None)
    except Exception:
        pass


def _cache_get(page: Page, key: str) -> Locator | None:
    try:
        return _field_locators.get(page, {}).get(key)
    except Exception:
        return None


def _cache_put(page: Page, key: str, loc: Locator) -> None:
    try:
        bucket = _field_locators.setdefault(page, {})
        bucket[key] = loc
    except Exception:
        pass


async def _cached_control_usable(control: Locator, label: str) -> bool:
    """Fast check that a primed Personal control is still attached/visible."""
    try:
        # Avoid expensive label rematching on every answer — Personal controls
        # were exact-label primed during prepare. A count+visible check is enough.
        if await control.count() < 1:
            return False
        return bool(await control.is_visible(timeout=120))
    except Exception:
        return False


def _label_pattern(label: str) -> re.Pattern[str]:
    # Leading "*"; trailing help-text / info-icon glyphs (e.g. Medicaid Subscriber ID ℹ️).
    # Use \W so "First Name" never matches "First Names", but "MRN *" / "… ID i" still match.
    return re.compile(
        rf"^\s*\*?\s*{re.escape(label)}(?:\s*\*?|\W.*)?\s*$",
        re.I,
    )


async def _first_visible(candidates: Iterable[Locator], timeout_ms: int = 500) -> Locator | None:
    for loc in candidates:
        try:
            target = loc.first
            if await target.is_visible(timeout=timeout_ms):
                return target
        except Exception:
            continue
    return None


async def _form_root_has_name_fields(root: Locator) -> bool:
    """True when root actually contains Personal name field hosts (not a title-only panel)."""
    try:
        # has= must use a page-relative locator; nesting root.locator() breaks matching.
        page = root.page
        n = await root.locator(".slds-form-element, lightning-input").filter(
            has=page.locator("label, .slds-form-element__label").filter(
                has_text=_label_pattern("First Name")
            )
        ).count()
        if n > 0:
            return True
        n2 = await root.locator(".slds-form-element, lightning-input").filter(
            has=page.locator("label, .slds-form-element__label").filter(
                has_text=_label_pattern("Last Name")
            )
        ).count()
        return n2 > 0
    except Exception:
        return False


async def _form_root(page: Page) -> Locator:
    """Scope to New Health System Member form — never the top member Search bar.

    Prefer a container that actually holds Personal fields (not a title-only panel).
    Cached per page until navigation / call cleanup.
    """
    cached = None
    try:
        cached = _form_roots.get(page)
    except Exception:
        cached = None
    if cached is not None:
        try:
            if await cached.is_visible(timeout=200) and await _form_root_has_name_fields(
                cached
            ):
                return cached
            clear_field_locator_cache(page)
        except Exception:
            clear_field_locator_cache(page)

    candidates = [
        page.locator("form").filter(
            has=page.get_by_text(re.compile(r"^\s*Personal\s*$", re.I))
        ),
        # Require a real field host so we do not pick a heading-only wrapper.
        page.locator("div, section, main, article").filter(
            has=page.locator(".slds-form-element").filter(
                has=page.locator("label, .slds-form-element__label").filter(
                    has_text=_label_pattern("First Name")
                )
            )
        ),
        page.locator("div, section, main, article").filter(
            has=page.get_by_text(re.compile(r"New Health System Member", re.I))
        ).filter(has=page.get_by_text(_label_pattern("First Name"))),
        page.locator("div, section, main, article").filter(
            has=page.get_by_text(re.compile(r"New Health System Member", re.I))
        ).filter(has=page.get_by_text(_label_pattern("Household Role"))),
        page.locator("div, section").filter(
            has=page.get_by_text(re.compile(r"^\s*Personal\s*$", re.I))
        ).filter(has=page.get_by_text(_label_pattern("First Name"))),
        page.locator("div, section").filter(
            has=page.get_by_text(re.compile(r"^\s*Personal\s*$", re.I))
        ).filter(has=page.get_by_text(re.compile(r"^\s*Contact\s*$", re.I))),
    ]
    for root in candidates:
        try:
            target = root.first
            if await target.is_visible(timeout=400) and await _form_root_has_name_fields(
                target
            ):
                try:
                    _form_roots[page] = target
                except Exception:
                    pass
                return target
        except Exception:
            continue
    # Page body keeps dropdowns resolvable when panel wrappers are awkward.
    body = page.locator("body")
    try:
        _form_roots[page] = body
    except Exception:
        pass
    return body


async def _is_global_search(control: Locator) -> bool:
    """True for the header 'Search for Health System Members' box."""
    try:
        placeholder = (await control.get_attribute("placeholder") or "").lower()
        aria = (await control.get_attribute("aria-label") or "").lower()
        name = (await control.get_attribute("name") or "").lower()
        blob = f"{placeholder} {aria} {name}"
        if "search for health system members" in blob:
            return True
        if "search" in blob and "member" in blob:
            return True
    except Exception:
        pass
    return False


def _normalize_label_text(raw: str) -> str:
    return re.sub(r"\s+", " ", (raw or "").replace("*", " ")).strip().lower()


async def _control_label_text(control: Locator) -> str:
    """Best-effort accessible / nearby label for a control (for exact match checks)."""
    try:
        return await control.evaluate(
            """(el) => {
              const norm = (s) => (s || '').replace(/\\*/g, ' ').replace(/\\s+/g, ' ').trim();
              const host = el.closest(
                'lightning-input, lightning-combobox, lightning-textarea, lightning-datepicker, .slds-form-element'
              );
              if (host) {
                const attr = host.getAttribute('label') || host.getAttribute('data-label');
                if (attr) return norm(attr);
                const lab = host.querySelector('label, .slds-form-element__label');
                if (lab) return norm(lab.innerText || lab.textContent || '');
              }
              if (el.id) {
                const byFor = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                if (byFor) return norm(byFor.innerText || byFor.textContent || '');
              }
              const aria = el.getAttribute('aria-label');
              if (aria) return norm(aria);
              const labelledBy = el.getAttribute('aria-labelledby');
              if (labelledBy) {
                const node = document.getElementById(labelledBy.split(/\\s+/)[0]);
                if (node) return norm(node.innerText || node.textContent || '');
              }
              return '';
            }"""
        )
    except Exception:
        return ""


async def _label_matches(control: Locator, label: str) -> bool:
    got = _normalize_label_text(await _control_label_text(control))
    want = _normalize_label_text(label)
    if not got:
        return False
    # Exact or "Label …" with trailing help/icon text — never sibling names.
    return got == want or got.startswith(want + " ")


async def locate_labeled_control(page: Page, label: str) -> Locator | None:
    """Find the ONE control whose label exactly matches (never sibling fields)."""
    pattern = _label_pattern(label)
    root = await _form_root(page)
    want = label.strip()

    # Prefer Lightning / SLDS field host with exact label attribute or child label.
    host_candidates = [
        root.locator(
            f'lightning-input[label="{want}"], lightning-combobox[label="{want}"], '
            f'lightning-textarea[label="{want}"], lightning-datepicker[label="{want}"]'
        ),
        root.locator(
            "lightning-input, lightning-combobox, lightning-textarea, lightning-datepicker, "
            ".slds-form-element"
        ).filter(
            has=page.locator("label, .slds-form-element__label").filter(has_text=pattern)
        ),
        root.get_by_role("textbox", name=pattern),
        root.get_by_role("combobox", name=pattern),
        root.get_by_label(pattern),
    ]

    for host_loc in host_candidates:
        try:
            count = await host_loc.count()
        except Exception:
            continue
        for i in range(min(count, 8)):
            host = host_loc.nth(i)
            try:
                if not await host.is_visible(timeout=600):
                    continue
            except Exception:
                continue

            # If this is already an input/combobox, validate label then use it.
            try:
                tag = (await host.evaluate("el => (el.tagName || '').toLowerCase()")).lower()
            except Exception:
                tag = ""
            if tag in {"input", "textarea", "select"} or (
                await host.get_attribute("role") or ""
            ).lower() in {"textbox", "combobox"}:
                if await _is_global_search(host):
                    continue
                if await _label_matches(host, label):
                    return host
                # Role/name match with exact accessible name is still OK
                try:
                    accessible = await host.evaluate(
                        "el => (el.getAttribute('aria-label') || el.getAttribute('name') || '')"
                    )
                    if _normalize_label_text(accessible) == _normalize_label_text(label):
                        return host
                except Exception:
                    pass
                continue

            # Host is a field wrapper — take its input/combobox only.
            inner = host.locator(
                "input:not([type='hidden']):visible, textarea:visible, select:visible, "
                "[role='combobox']:visible, button.slds-combobox__input:visible, "
                "[aria-haspopup='listbox']:visible"
            ).first
            try:
                if not await inner.is_visible(timeout=600):
                    continue
                if await _is_global_search(inner):
                    continue
                # Confirm this host is for OUR label (not a parent wrapping many fields)
                host_label = await host.evaluate(
                    """(el) => {
                      const norm = (s) => (s || '').replace(/\\*/g, ' ').replace(/\\s+/g, ' ').trim().toLowerCase();
                      const attr = el.getAttribute('label') || el.getAttribute('data-label') || '';
                      if (attr) return norm(attr);
                      const lab = el.querySelector(':scope > label, :scope .slds-form-element__label, label');
                      if (!lab) return '';
                      // Only accept if this label is a direct field label, not a section of many
                      const text = norm((lab.innerText || lab.textContent || '').split('\\n')[0]);
                      return text;
                    }"""
                )
                if host_label != _normalize_label_text(label):
                    # Fallback: check control's own associated label
                    if not await _label_matches(inner, label):
                        continue
                return inner
            except Exception:
                continue

    # Last resort: exact label node → next control inside the same form-element only
    labels = root.locator("label, .slds-form-element__label").filter(has_text=pattern)
    try:
        n = await labels.count()
    except Exception:
        n = 0
    for i in range(min(n, 8)):
        lab = labels.nth(i)
        try:
            text = _normalize_label_text(await lab.inner_text())
            if text != _normalize_label_text(label):
                continue
            control = lab.locator(
                "xpath=ancestor::*[contains(@class,'slds-form-element') or "
                "self::lightning-input or self::lightning-combobox or "
                "self::lightning-textarea or self::lightning-datepicker][1]"
                "//input[not(@type='hidden')] | "
                "xpath=ancestor::*[contains(@class,'slds-form-element') or "
                "self::lightning-input or self::lightning-combobox][1]"
                "//*[@role='combobox'] | "
                "xpath=ancestor::*[contains(@class,'slds-form-element')][1]//select | "
                "xpath=ancestor::*[contains(@class,'slds-form-element')][1]//textarea"
            ).first
            if await control.is_visible(timeout=800) and not await _is_global_search(control):
                # Exact label node + same form-element control is trusted
                return control
        except Exception:
            continue
    return None


_SECTION_MARKERS: dict[str, list[str]] = {
    "Personal": ["First Name", "Last Name", "DOB"],
    "Contact": ["Preferred Contact Method", "Home Phone", "Email"],
    "Home Address": ["Is Address Available", "Street Address", "City"],
    "Additional": ["Preferred Language", "PCP", "Patient Type"],
}


async def section_expanded(page: Page, section: str) -> bool:
    """True when a field unique to that accordion section is usable."""
    if section == "Personal":
        # Open = Personal body showing. Ready-to-type is first_name_input_ready().
        return await personal_fields_visible(page) or await first_name_input_ready(page)

    markers = _SECTION_MARKERS.get(section, [])
    for label in markers[:2]:
        try:
            if await page.locator(f'lightning-input[label="{label}"]').first.is_visible(timeout=200):
                return True
        except Exception:
            pass
        try:
            if await page.get_by_text(_label_pattern(label)).first.is_visible(timeout=200):
                return True
        except Exception:
            pass
    for label in markers:
        try:
            loc = page.get_by_label(re.compile(rf"^\s*\*?\s*{re.escape(label)}", re.I))
            if await loc.first.is_visible(timeout=200):
                return True
        except Exception:
            continue
    return False


async def _section_header(page: Page, section: str) -> Locator | None:
    title = re.compile(rf"^\s*{re.escape(section)}\s*$", re.I)
    # Prefer Lightning accordion section (label attr + shadow button).
    return await _first_visible(
        [
            page.locator(f'lightning-accordion-section[label="{section}"]'),
            page.locator("lightning-accordion-section").filter(has_text=title),
            page.get_by_role("button", name=title),
            page.locator(
                "lightning-accordion-section, [role='button'], button, h2, h3, summary, "
                ".slds-accordion__summary, .accordion-header, [class*='accordion']"
            ).filter(has_text=title),
            page.locator("div, section, li").filter(has_text=title).locator(
                "[role='button'], button, summary, a"
            ).first,
            page.get_by_text(title),
        ],
        timeout_ms=4000,
    )


async def _header_aria_expanded(header: Locator) -> bool | None:
    """Return True/False when aria-expanded is present, else None."""
    try:
        aria = await header.get_attribute("aria-expanded")
        if aria is not None:
            return aria.strip().lower() == "true"
    except Exception:
        pass
    try:
        inner = header.locator(
            "button[aria-expanded], [role='button'][aria-expanded], "
            ".slds-accordion__summary[aria-expanded]"
        ).first
        if await inner.count() > 0:
            aria = await inner.get_attribute("aria-expanded")
            if aria is not None:
                return aria.strip().lower() == "true"
    except Exception:
        pass
    return None


async def _js_personal_expanded(page: Page) -> bool:
    """True when Personal header reports expanded (shadow-DOM safe)."""
    try:
        return bool(
            await page.evaluate(
                """() => {
                  const needle = 'personal';
                  const walk = (root, out) => {
                    if (!root || !root.querySelectorAll) return;
                    for (const el of root.querySelectorAll('*')) {
                      out.push(el);
                      if (el.shadowRoot) walk(el.shadowRoot, out);
                    }
                  };
                  const all = [];
                  walk(document, all);
                  const hit = all.find((el) => {
                    const label = (
                      (el.getAttribute && (el.getAttribute('label') || el.getAttribute('data-label'))) || ''
                    ).trim().toLowerCase();
                    if (label === needle) return true;
                    const line = ((el.innerText || el.textContent || '').split('\\n')[0] || '')
                      .trim().toLowerCase();
                    const role = (el.getAttribute && el.getAttribute('role')) || '';
                    const tag = (el.tagName || '').toLowerCase();
                    return line === needle && (role === 'button' || tag === 'button' || tag === 'summary');
                  });
                  if (!hit) return false;
                  const btn =
                    (hit.shadowRoot && hit.shadowRoot.querySelector('[aria-expanded]')) ||
                    (hit.querySelector && hit.querySelector('[aria-expanded]')) ||
                    hit;
                  return (btn.getAttribute('aria-expanded') || '').toLowerCase() === 'true';
                }"""
            )
        )
    except Exception:
        return False


async def _js_click_accordion(page: Page, section: str) -> bool:
    """Click accordion header only when collapsed (never toggle an open section closed)."""
    return bool(
        await page.evaluate(
            """(name) => {
              const needle = String(name || '').trim().toLowerCase();
              const walk = (root, out) => {
                if (!root) return;
                const nodes = root.querySelectorAll ? root.querySelectorAll('*') : [];
                for (const el of nodes) {
                  out.push(el);
                  if (el.shadowRoot) walk(el.shadowRoot, out);
                }
              };
              const all = [];
              walk(document, all);
              const hit = all.find((el) => {
                const tag = (el.tagName || '').toLowerCase();
                const label = (
                  (el.getAttribute && (el.getAttribute('label') || el.getAttribute('data-label'))) || ''
                ).trim().toLowerCase();
                if (label === needle) return true;
                const role = (el.getAttribute && el.getAttribute('role')) || '';
                const line = ((el.innerText || el.textContent || '').split('\\n')[0] || '')
                  .trim().toLowerCase();
                if ((role === 'button' || tag === 'button' || tag === 'summary') && line === needle) {
                  return true;
                }
                return false;
              });
              if (!hit) return false;
              const clickable =
                hit.shadowRoot && hit.shadowRoot.querySelector(
                  "button, [role='button'], .slds-accordion__summary, a"
                )
                  ? hit.shadowRoot.querySelector(
                      "button, [role='button'], .slds-accordion__summary, a"
                    )
                  : hit;
              const expanded = (clickable.getAttribute('aria-expanded') || '').toLowerCase();
              if (expanded === 'true') return true; // already open — do not click
              clickable.click();
              return true;
            }""",
            section,
        )
    )


async def personal_fields_visible(page: Page) -> bool:
    """True when Personal body fields are on screen (section already open)."""
    for label in ("First Name", "Last Name", "Middle Name", "DOB"):
        try:
            control = await _slds_form_element_input(page, label)
            if control is not None and await control.is_visible(timeout=200):
                return True
        except Exception:
            pass
        try:
            loc = page.locator("div.slds-form-element, .slds-form-element").filter(
                has_text=_label_pattern(label)
            ).locator(
                "input:not([type='hidden']):not([type='checkbox']):not([type='radio'])"
            )
            if await loc.count() > 0 and await loc.first.is_visible(timeout=200):
                return True
        except Exception:
            pass
        try:
            if await page.get_by_text(_label_pattern(label)).first.is_visible(timeout=200):
                return True
        except Exception:
            pass
    return False


async def personal_already_open(page: Page) -> bool:
    """Do not click Personal when content is showing or aria says expanded."""
    if await personal_fields_visible(page):
        return True
    if await first_name_input_ready(page):
        return True
    if await _js_personal_expanded(page):
        return True
    header = await _section_header(page, "Personal")
    if header is not None:
        aria = await _header_aria_expanded(header)
        if aria is True:
            return True
    return False


async def expand_section(page: Page, section: str) -> None:
    """Expand ONE accordion section (no-op if already open). Never toggle closed."""
    if section == "Personal":
        if await personal_already_open(page):
            return
    elif await section_expanded(page, section):
        return

    header = await _section_header(page, section)
    if header is None:
        if section == "Personal" and await personal_already_open(page):
            return
        if await _js_click_accordion(page, section):
            await wait_brief(page, 300)
            return
        raise RuntimeError(f"Accordion section not found: {section}")

    # Never click an already-expanded header (that closes Personal).
    aria = await _header_aria_expanded(header)
    if aria is True:
        return
    if section == "Personal" and await personal_already_open(page):
        return

    click_target = header
    try:
        tag = (await header.evaluate("el => (el.tagName || '').toLowerCase()")).strip()
        if tag == "lightning-accordion-section":
            inner = header.locator(
                "button, [role='button'], .slds-accordion__summary-heading, "
                ".slds-accordion__summary, a"
            ).first
            if await inner.count() > 0:
                click_target = inner
    except Exception:
        pass

    inner_aria = await _header_aria_expanded(click_target)
    if inner_aria is True:
        return

    await click_target.scroll_into_view_if_needed()
    try:
        await click_target.click(timeout=2500)
    except Exception:
        try:
            await click_target.click(force=True, timeout=2500)
        except Exception:
            try:
                await click_target.evaluate("el => el.click()")
            except Exception:
                await _js_click_accordion(page, section)
    await wait_brief(page, 350)
    # Intentionally no second click — a retry would toggle Personal closed.


async def _slds_form_element_input(page: Page, label: str) -> Locator | None:
    """PointCare Add Member fields: label text lives in .slds-form-element (no label= attr).

    Never return a sibling Name input (First vs Last vs Middle) via broad hosts.
    Prefer a visible input; if Personal is open but imask marks the input hidden,
    still return the attached labeled input so fill(force)/JS can write it.
    """
    pattern = _label_pattern(label)
    want = _normalize_label_text(label)
    root = await _form_root(page)
    scopes = [root, page.locator("body")]

    # Fast exact Lightning attr match first (avoids First/Last mix-ups).
    for scope in scopes:
        exact = scope.locator(
            f'lightning-input[label="{label}"] input:not([type="hidden"]):not([type="checkbox"])'
        )
        try:
            target = exact.first
            if await target.count() > 0 and not await _is_global_search(target):
                if await target.is_visible(timeout=200):
                    return target
        except Exception:
            pass

    attached_fallback: Locator | None = None
    for scope in scopes:
        # has= must NOT be scope.locator(...) — that breaks Last Name matching.
        hosts = scope.locator(
            "div.slds-form-element, .slds-form-element, lightning-input"
        ).filter(
            has=page.locator("label, .slds-form-element__label").filter(
                has_text=pattern
            )
        )
        try:
            count = await hosts.count()
        except Exception:
            count = 0
        for i in range(min(count, 12)):
            host = hosts.nth(i)
            try:
                # Reject multi-field wrappers (e.g. Personal panel containing all names).
                host_text = _normalize_label_text(await host.inner_text())
                name_hits = sum(
                    1
                    for other in ("first name", "last name", "middle name")
                    if other in host_text
                )
                lab = host.locator("label, .slds-form-element__label").first
                try:
                    lab_text = _normalize_label_text(await lab.inner_text())
                except Exception:
                    lab_text = ""
                if name_hits > 1:
                    if lab_text != want and not lab_text.startswith(want + " "):
                        continue
                elif want in {"first name", "last name", "middle name"}:
                    if lab_text != want and not lab_text.startswith(want + " "):
                        if want not in host_text:
                            continue

                inp = host.locator(
                    "input.slds-input, input:not([type='hidden']):not([type='checkbox']):not([type='radio']), "
                    "textarea"
                ).first
                if await host.locator(
                    "input:not([type='hidden']):not([type='checkbox']):not([type='radio']), "
                    "textarea"
                ).count() == 0:
                    continue
                if await _is_global_search(inp):
                    continue
                associated = await _control_label_text(inp)
                if associated:
                    assoc = _normalize_label_text(associated)
                    if assoc != want and not assoc.startswith(want + " "):
                        continue
                if await inp.is_visible(timeout=250):
                    return inp
                # Keep a labeled attached input as last resort (collapsed/imask).
                if attached_fallback is None:
                    attached_fallback = inp
            except Exception:
                continue
    return attached_fallback


async def first_name_input_locator(page: Page) -> Locator | None:
    """Exact First Name input only (not a visible label)."""
    found = await _slds_form_element_input(page, "First Name")
    if found is not None:
        return found
    found = await _js_find_field_input(page, "First Name")
    if found is not None:
        return found
    found = await locate_labeled_control(page, "First Name")
    if found is not None:
        return found
    candidates = [
        page.locator('lightning-input[label="First Name"] input:not([type="hidden"])'),
        page.locator("lightning-input")
        .filter(
            has=page.locator(
                ":scope > label, :scope .slds-form-element__label"
            ).filter(has_text=_label_pattern("First Name"))
        )
        .locator("input:not([type='hidden']):not([type='checkbox'])"),
        page.get_by_label(_label_pattern("First Name")),
        page.get_by_role("textbox", name=_label_pattern("First Name")),
    ]
    for loc in candidates:
        try:
            target = loc.first
            if await target.count() == 0:
                continue
            if await _is_global_search(target):
                continue
            input_type = (await target.get_attribute("type") or "text").lower()
            if input_type in {"checkbox", "radio", "hidden"}:
                continue
            return target
        except Exception:
            continue
    return None


async def first_name_input_ready(page: Page) -> bool:
    """True only when the First Name input exists, is visible, and is enabled."""
    control = await first_name_input_locator(page)
    if control is None:
        return False
    try:
        if not await control.is_visible(timeout=400):
            return False
        disabled = await control.get_attribute("disabled")
        aria_disabled = await control.get_attribute("aria-disabled")
        if disabled is not None or (aria_disabled or "").lower() == "true":
            return False
        try:
            if not await control.is_enabled(timeout=400):
                return False
        except Exception:
            pass
        if await _is_global_search(control):
            return False
        return True
    except Exception:
        return False


async def personal_ready(page: Page) -> bool:
    """Personal section is ready only when the First Name input is usable."""
    return await first_name_input_ready(page)


async def personal_header_present(page: Page) -> bool:
    try:
        if await page.locator(
            'lightning-accordion-section[label="Personal"]'
        ).first.is_visible(timeout=200):
            return True
    except Exception:
        pass
    try:
        if await page.get_by_role(
            "button", name=re.compile(r"^\s*Personal\s*$", re.I)
        ).first.is_visible(timeout=200):
            return True
    except Exception:
        pass
    try:
        if await page.get_by_text(re.compile(r"^\s*Personal\s*$", re.I)).first.is_visible(
            timeout=200
        ):
            return True
    except Exception:
        pass
    return False


async def wait_for_personal_shell(page: Page, timeout_ms: int = 12000) -> bool:
    """Wait until Personal accordion header mounts (not First Name label alone)."""
    elapsed = 0
    step = 400
    while elapsed <= timeout_ms:
        if (
            await first_name_input_ready(page)
            or await personal_fields_visible(page)
            or await personal_header_present(page)
        ):
            return True
        await wait_brief(page, step)
        elapsed += step
    return (
        await first_name_input_ready(page)
        or await personal_fields_visible(page)
        or await personal_header_present(page)
    )


async def await_add_member_first_name_ready(
    page: Page,
    *,
    timeout_ms: int = 20000,
) -> bool:
    """Bounded wait for First Name. Clicks Personal at most once."""
    clicked = False
    elapsed = 0
    step = 400
    while elapsed <= timeout_ms:
        if await first_name_input_ready(page):
            return True
        on_form = await on_add_member_form(page)
        if on_form and await personal_already_open(page):
            # Section is open — wait for input; never click again.
            await wait_brief(page, step)
            elapsed += step
            continue
        if on_form and not clicked and await personal_header_present(page):
            try:
                await expand_section(page, "Personal")
            except Exception:
                pass
            clicked = True
        elif on_form and not await personal_header_present(page):
            await wait_for_personal_shell(page, timeout_ms=min(2000, timeout_ms - elapsed))
        await wait_brief(page, step)
        elapsed += step
    return await first_name_input_ready(page)


async def ensure_personal_open(page: Page) -> bool:
    """Open Personal at most once, then wait for First Name (no toggle loop)."""
    if await first_name_input_ready(page):
        return True

    await wait_for_personal_shell(page, timeout_ms=12000)
    if await first_name_input_ready(page):
        return True

    if not await personal_already_open(page):
        try:
            await expand_section(page, "Personal")
        except Exception:
            pass

    for _ in range(20):
        if await first_name_input_ready(page):
            return True
        await wait_brief(page, 300)

    return await first_name_input_ready(page)


async def require_add_member_first_name_ready(page: Page, *, timeout_ms: int = 20000) -> None:
    """Raise a diagnostic error if First Name input never becomes ready."""
    ok = await await_add_member_first_name_ready(page, timeout_ms=timeout_ms)
    if ok:
        return
    on_form = await on_add_member_form(page)
    header = await personal_header_present(page)
    raise RuntimeError(
        "Add Member First Name input not ready after wait. "
        f"on_form={on_form} personal_header={header} url={page.url}"
    )


async def _js_find_field_input(page: Page, label: str) -> Locator | None:
    """Locate input by exact Lightning/SLDS label (avoids First/Last Name mix-ups)."""
    slds = await _slds_form_element_input(page, label)
    if slds is not None:
        return slds
    root = await _form_root(page)
    pattern = _label_pattern(label)
    candidates = [
        root.locator(f'lightning-input[label="{label}"] input:not([type="hidden"])'),
        root.locator(f'lightning-textarea[label="{label}"] textarea'),
        root.locator(f'lightning-datepicker[label="{label}"] input:not([type="hidden"])'),
        root.locator("lightning-input, lightning-textarea, lightning-datepicker, .slds-form-element")
        .filter(
            has=page.locator(
                "label, .slds-form-element__label, span"
            ).filter(has_text=pattern)
        )
        .locator(
            "input:not([type='hidden']):not([type='checkbox']):not([type='radio']), textarea, select"
        ),
        root.locator("div.slds-form-element, .slds-form-element")
        .filter(has_text=pattern)
        .locator(
            "input:not([type='hidden']):not([type='checkbox']):not([type='radio']), textarea"
        ),
    ]
    for loc in candidates:
        try:
            target = loc.first
            if not await target.is_visible(timeout=250):
                continue
            if await _is_global_search(target):
                continue
            input_type = (await target.get_attribute("type") or "text").lower()
            if input_type in {"checkbox", "radio", "hidden"}:
                continue
            associated = await _control_label_text(target)
            if associated:
                assoc = _normalize_label_text(associated)
                want = _normalize_label_text(label)
                if assoc != want and not assoc.startswith(want + " "):
                    continue
            return target
        except Exception:
            continue
    return None


async def fill_text(page: Page, label: str, value: str) -> None:
    if value is None or value == "":
        return
    cache_key = f"text:{label}"
    control: Locator | None = None
    stage = "resolve"

    with timed("fill_text_total", field=label):
        with timed("fill_text_locate", field=label):
            cached = _cache_get(page, cache_key)
            if cached is not None and await _cached_control_usable(cached, label):
                control = cached
            else:
                if cached is not None:
                    try:
                        _field_locators.get(page, {}).pop(cache_key, None)
                    except Exception:
                        pass
                control = await _slds_form_element_input(page, label)
                if control is None:
                    control = await _js_find_field_input(page, label)
                if control is None:
                    control = await locate_labeled_control(page, label)
                if control is None:
                    raise RuntimeError(f"Field locator not found: {label}")
                if await _is_global_search(control):
                    raise RuntimeError(f"Refusing to fill global Search bar for {label}")
                associated = await _control_label_text(control)
                # SLDS hosts often expose empty accessible names; skip mismatch only when present.
                if associated and not await _label_matches(control, label):
                    raise RuntimeError(
                        f"Wrong label match rejected for {label!r} "
                        f"(matched label length={len(associated)})"
                    )
                _cache_put(page, cache_key, control)

        assert control is not None
        stage = "fill"
        with timed("fill_text_fill", field=label):
            try:
                await control.scroll_into_view_if_needed(timeout=1500)
            except Exception:
                pass
            # Prefer direct fill (force helps PointCare imask / stacked fields).
            filled = False
            try:
                await control.fill(value, timeout=2500, force=True)
                filled = True
            except Exception:
                filled = False
            if not filled:
                try:
                    await control.click(timeout=1500, force=True)
                    await control.press_sequentially(value, delay=8)
                    filled = True
                except Exception:
                    filled = False
            if not filled:
                try:
                    await control.evaluate(
                        """(el, next) => {
                          el.focus();
                          const proto = el.tagName === 'TEXTAREA'
                            ? window.HTMLTextAreaElement.prototype
                            : window.HTMLInputElement.prototype;
                          const desc = Object.getOwnPropertyDescriptor(proto, 'value');
                          if (desc && desc.set) desc.set.call(el, next);
                          else el.value = next;
                          el.dispatchEvent(new Event('input', { bubbles: true }));
                          el.dispatchEvent(new Event('change', { bubbles: true }));
                        }""",
                        value,
                    )
                except Exception as js_exc:
                    raise RuntimeError(f"Fill command failed for {label}") from js_exc

        stage = "verify"
        with timed("fill_text_verify", field=label):
            try:
                # Blur helps Lightning / imask commit the value before we read it.
                try:
                    await control.evaluate("el => el.blur && el.blur()")
                except Exception:
                    pass
                current = await control.input_value(timeout=800)
            except Exception as verify_exc:
                clear_field_locator_cache(page)
                raise RuntimeError(
                    f"Final value verification failed for {label} (input detached)"
                ) from verify_exc
            cur = current or ""
            if value in cur or cur.replace("-", "") == value.replace("-", ""):
                return
            # IDs: compare alphanumeric only (form may reformat dashes/case).
            want_alnum = re.sub(r"[^A-Za-z0-9]", "", value).lower()
            got_alnum = re.sub(r"[^A-Za-z0-9]", "", cur).lower()
            if want_alnum and want_alnum == got_alnum:
                return
            if want_alnum and want_alnum in got_alnum:
                return
            # Stale cache / wrong box — drop cache and fail clearly.
            clear_field_locator_cache(page)
            raise RuntimeError(f"Final value verification failed for {label}")

async def prime_personal_field_cache(page: Page) -> None:
    """Resolve stable Personal controls during call preparation, not live answers."""
    for label in (
        "First Name",
        "Middle Name",
        "Last Name",
        "Medicaid Subscriber ID",
        "MRN",
        "DOB",
    ):
        key = f"text:{label}"
        if _cache_get(page, key) is not None:
            continue
        try:
            control = await _slds_form_element_input(page, label)
            if control is not None and not await _is_global_search(control):
                _cache_put(page, key, control)
        except Exception:
            # Priming is an optimization only; normal exact-label lookup remains.
            logger.debug("Could not prime Personal control label=%s", label)

    # Prime dropdown hosts for first Household Role / Sex interaction.
    for label in ("Household Role", "Sex"):
        key = f"dropdown_host:{label}"
        if _cache_get(page, key) is not None:
            continue
        try:
            host = await _dropdown_host(page, label)
            if host is not None:
                _cache_put(page, key, host)
        except Exception:
            logger.debug("Could not prime Personal dropdown label=%s", label)


async def fill_masked_digits(page: Page, label: str, value: str) -> None:
    """Type only digits into masked phone fields (hyphens are UI delimiters)."""
    if not value:
        return
    digits = re.sub(r"\D", "", value)
    if not digits:
        return
    control = await _js_find_field_input(page, label)
    if control is None:
        control = await locate_labeled_control(page, label)
    if control is None:
        raise RuntimeError(f"Masked field not found: {label}")
    await control.scroll_into_view_if_needed()
    await control.click()
    await control.press("Control+A")
    await control.press("Backspace")
    await control.press_sequentially(digits, delay=15)
    current = await control.input_value(timeout=800)
    got = re.sub(r"\D", "", current or "")
    if got != digits:
        raise RuntimeError(f"Verification failed for {label}")


async def fill_date(page: Page, label: str, value: str) -> None:
    """Fill canonical MM-DD-YYYY into an exact-labeled date field only."""
    if not value:
        return
    from app.date_normalizer import is_canonical_mm_dd_yyyy

    normalized = (value or "").strip().replace("/", "-")
    if not is_canonical_mm_dd_yyyy(normalized):
        raise RuntimeError(
            f"Date value for {label} must be canonical MM-DD-YYYY; got noncanonical input."
        )
    with timed("fill_date_total", field=label):
        control = None
        with timed("fill_date_locate", field=label):
            cached = _cache_get(page, f"text:{label}")
            if cached is not None and await _cached_control_usable(cached, label):
                control = cached
            else:
                control = await _slds_form_element_input(page, label)
                if control is None:
                    control = await _js_find_field_input(page, label)
                if control is None:
                    control = await locate_labeled_control(page, label)
                if control is None:
                    raise RuntimeError(f"Date field not found with exact label: {label}")
                associated = await _control_label_text(control)
                if associated and _normalize_label_text(associated) != _normalize_label_text(
                    label
                ):
                    raise RuntimeError(f"Refusing wrong date control for {label}")
                if not await _label_matches(control, label) and associated:
                    raise RuntimeError(f"Refusing wrong date control for {label}")
                _cache_put(page, f"text:{label}", control)

        assert control is not None
        with timed("fill_date_fill", field=label):
            filled = False
            try:
                await control.fill(normalized, timeout=2500, force=True)
                filled = True
            except Exception:
                filled = False
            if not filled:
                digits = re.sub(r"\D", "", normalized)
                await control.click(timeout=1500, force=True)
                await control.press("Control+A")
                await control.press("Backspace")
                await control.press_sequentially(digits, delay=8)
        with timed("fill_date_verify", field=label):
            current = (await control.input_value(timeout=800) or "").replace("/", "-")
            want_digits = re.sub(r"\D", "", normalized)
            got_digits = re.sub(r"\D", "", current)
            if want_digits and want_digits != got_digits and normalized not in current:
                clear_field_locator_cache(page)
                raise RuntimeError(f"Verification failed for {label}")


async def set_checkbox(page: Page, label: str, checked: bool) -> None:
    pattern = _label_pattern(label)
    box = await _first_visible(
        [
            page.get_by_role("checkbox", name=pattern),
            page.locator("label").filter(has_text=pattern).locator("input[type='checkbox']"),
            page.locator("label").filter(has_text=pattern),
            page.get_by_text(pattern).locator("xpath=ancestor::label[1]//input[@type='checkbox'] | ancestor::*[1]//input[@type='checkbox']"),
        ]
    )
    if box is None:
        raise RuntimeError(f"Checkbox not found: {label}")
    await box.scroll_into_view_if_needed()
    try:
        if await box.evaluate("el => el.tagName === 'INPUT' && el.type === 'checkbox'"):
            if checked:
                await box.check(force=True)
            else:
                await box.uncheck(force=True)
            final = await box.is_checked()
            if bool(final) != bool(checked):
                raise RuntimeError(f"Checkbox verification failed for {label}")
            return
    except RuntimeError:
        raise
    except Exception:
        pass
    aria = await box.get_attribute("aria-checked")
    is_on = aria == "true"
    if checked != is_on:
        await box.click()
        await wait_brief(page, 100)
    aria2 = await box.get_attribute("aria-checked")
    if aria2 is not None and (aria2 == "true") != bool(checked):
        raise RuntimeError(f"Checkbox verification failed for {label}")


async def _dropdown_host(page: Page, label: str) -> Locator | None:
    """Find the .slds-form-element / lightning-combobox for an exact field label."""
    pattern = _label_pattern(label)
    # Substring match for hosts whose innerText also includes "Select an Option".
    contains = re.compile(re.escape(label), re.I)
    root = await _form_root(page)
    scopes = [root, page.locator("body")]
    for scope in scopes:
        host = await _first_visible(
            [
                scope.locator(f'lightning-combobox[label="{label}"]'),
                scope.locator(
                    "div.slds-form-element, .slds-form-element, lightning-combobox"
                ).filter(
                    has=page.locator(
                        "label, .slds-form-element__label, span, legend"
                    ).filter(has_text=pattern)
                ),
                scope.locator("div.slds-form-element, .slds-form-element").filter(
                    has_text=contains
                ),
            ],
            timeout_ms=1500,
        )
        if host is not None:
            # Prefer a compact field host (not a giant accordion wrapper).
            try:
                text = _normalize_label_text(await host.inner_text())
                if len(text) > 120 and _normalize_label_text(label) not in text.split(" ")[:6]:
                    pass
            except Exception:
                pass
            return host
    return None


async def select_option(page: Page, label: str, option: str, *, searchable: bool = False) -> None:
    """Open exact Lightning/SLDS combobox once and pick the option (no caret / fixed waits)."""
    if not option:
        return

    with timed("dropdown_total", field=label):
        with timed("dropdown_resolve_host", field=label):
            cache_key = f"dropdown_host:{label}"
            host = None
            cached = _cache_get(page, cache_key)
            if cached is not None:
                try:
                    if await cached.is_visible(timeout=120):
                        host = cached
                    else:
                        _field_locators.get(page, {}).pop(cache_key, None)
                except Exception:
                    _field_locators.get(page, {}).pop(cache_key, None)
            if host is None:
                host = await _dropdown_host(page, label)
            if host is None:
                # Prefer explicit lightning-combobox[label=...] when present.
                host = await _first_visible(
                    [
                        page.locator(f'lightning-combobox[label="{label}"]'),
                        page.locator("div.slds-form-element, .slds-form-element").filter(
                            has_text=re.compile(re.escape(label), re.I)
                        ),
                    ],
                    timeout_ms=1200,
                )
            if host is None:
                raise RuntimeError(f"Dropdown not found: {label}")
            _cache_put(page, cache_key, host)

            trigger = await _first_visible(
                [
                    host.locator(
                        "button.slds-combobox__input, button[role='combobox'], [role='combobox']"
                    ),
                    host.locator("input[role='combobox'], input.slds-combobox__input"),
                    host.locator("select"),
                ],
                timeout_ms=800,
            )
            if trigger is None:
                raise RuntimeError(
                    f"Dropdown trigger not found for {label} "
                    "(refusing broad button/SVG fallbacks)."
                )

        # Already selected → skip open/click.
        try:
            current = _normalize_label_text(await trigger.inner_text())
            if _normalize_label_text(option) in current:
                return
        except Exception:
            pass

        tag = ""
        try:
            tag = (await trigger.evaluate("el => el.tagName")).lower()
        except Exception:
            pass

        if tag == "select":
            await trigger.select_option(label=option)
            selected = await trigger.evaluate(
                "el => (el.options && el.selectedIndex >= 0) ? el.options[el.selectedIndex].text : ''"
            )
            if _normalize_label_text(selected) != _normalize_label_text(option):
                raise RuntimeError(f"Dropdown verification failed for {label}")
            return

        with timed("dropdown_open", field=label):
            try:
                expanded = (await trigger.get_attribute("aria-expanded") or "").lower()
            except Exception:
                expanded = ""
            if expanded != "true":
                # Single click on the combobox button only — never caret/SVG.
                await trigger.click(timeout=2500)
                opened = False
                handle = await trigger.element_handle()
                if handle is not None:
                    try:
                        await page.wait_for_function(
                            """(el) => (el.getAttribute('aria-expanded') || '').toLowerCase() === 'true'""",
                            arg=handle,
                            timeout=2500,
                        )
                        opened = True
                    except Exception:
                        opened = False
                if not opened:
                    try:
                        await page.locator(
                            "[role='listbox']:visible, .slds-listbox:visible, "
                            "[role='option']:visible"
                        ).first.wait_for(state="visible", timeout=2000)
                        opened = True
                    except Exception as exc:
                        raise RuntimeError(
                            f"Dropdown for {label} did not expand after one click"
                        ) from exc

        if searchable:
            try:
                await trigger.fill(option)
            except Exception:
                pass

        # Case-insensitive — ASR / tools often send "male" for catalog "Male".
        exact = re.compile(rf"^\s*{re.escape(option)}\s*$", re.IGNORECASE)
        with timed("dropdown_find_option", field=label):
            listbox = None
            try:
                controls_id = await trigger.get_attribute("aria-controls")
                if controls_id:
                    listbox = page.locator(f"[id='{controls_id}']").first
                    if not await listbox.is_visible(timeout=300):
                        listbox = None
            except Exception:
                listbox = None
            if listbox is None:
                listbox = await _first_visible(
                    [
                        host.locator("[role='listbox'], .slds-listbox"),
                        page.locator("[role='listbox'].slds-listbox"),
                    ],
                    timeout_ms=600,
                )

            scopes: list[Any] = []
            if listbox is not None:
                scopes.append(listbox)
            scopes.append(host)

            opt = None
            for scope in scopes:
                opt = await _first_visible(
                    [
                        scope.get_by_role("option", name=exact),
                        scope.locator(
                            "[role='option'], .slds-listbox__option, "
                            "lightning-base-combobox-item"
                        ).filter(has_text=exact),
                    ],
                    timeout_ms=1200,
                )
                if opt is not None:
                    break
            if opt is None:
                raise RuntimeError(f"Option {option!r} not found for {label}")

        with timed("dropdown_select", field=label):
            await opt.click(timeout=2500)

        with timed("dropdown_verify", field=label):
            verified = False
            try:
                text = await trigger.inner_text()
                if _normalize_label_text(option) in _normalize_label_text(text):
                    verified = True
            except Exception:
                pass
            if not verified:
                try:
                    host_text = await host.inner_text()
                    if _normalize_label_text(option) in _normalize_label_text(host_text):
                        verified = True
                except Exception:
                    pass
            if not verified:
                raise RuntimeError(f"Dropdown verification failed for {label}")


async def select_ethnicity(page: Page, values: list[str]) -> None:
    """Move ethnicity values Available → Selected via shuttle controls."""
    if not values:
        return

    # Scope near Ethnicity label when possible
    scope = page.locator("div, section, fieldset").filter(
        has=page.get_by_text(re.compile(r"^\s*Ethnicity\s*$", re.I))
    ).first
    try:
        if not await scope.is_visible(timeout=1500):
            scope = page
    except Exception:
        scope = page

    for value in values:
        item = await _first_visible(
            [
                scope.get_by_role("option", name=re.compile(rf"^\s*{re.escape(value)}\s*$")),
                scope.locator("select, [role='listbox'], ul, div").filter(
                    has=page.get_by_text(re.compile(r"Available", re.I))
                ).get_by_text(re.compile(rf"^\s*{re.escape(value)}\s*$")),
                scope.get_by_text(re.compile(rf"^\s*{re.escape(value)}\s*$")),
            ],
            timeout_ms=2500,
        )
        if item is None:
            raise RuntimeError(f"Ethnicity option not found: {value}")
        await item.scroll_into_view_if_needed()
        await item.click()
        await wait_brief(page, 150)

        mover = await _first_visible(
            [
                scope.get_by_role("button", name=re.compile(r"move|add|select|to selected|>|›|→", re.I)),
                scope.locator(
                    "button[aria-label*='right' i], button[title*='right' i], "
                    "button:has-text('>'), button:has-text('›'), button:has-text('→'), "
                    "[class*='move-right'], [class*='transfer'] button"
                ),
                # Mid-column arrow between Available and Selected
                scope.locator("button, [role='button']").filter(has_text=re.compile(r"^>|›|→$")),
            ],
            timeout_ms=2000,
        )
        if mover is None:
            # Double-click item as common shuttle alternate
            await item.dblclick()
        else:
            await mover.click()
        await wait_brief(page, 200)
        # Verify value appears under Selected
        selected = await _first_visible(
            [
                scope.locator("select, [role='listbox'], ul, div").filter(
                    has=page.get_by_text(re.compile(r"Selected", re.I))
                ).get_by_text(re.compile(rf"^\s*{re.escape(value)}\s*$")),
                scope.get_by_text(re.compile(rf"^\s*{re.escape(value)}\s*$")),
            ],
            timeout_ms=1500,
        )
        if selected is None:
            raise RuntimeError(f"Ethnicity verification failed for {value}")


async def click_button(page: Page, name: str) -> None:
    pattern = re.compile(rf"^\s*{re.escape(name)}\s*$", re.I)
    btn = await _first_visible(
        [
            page.get_by_role("button", name=pattern),
            page.locator("button, [role='button'], a, input[type='submit']").filter(has_text=pattern),
        ],
        timeout_ms=3000,
    )
    if btn is None:
        raise RuntimeError(f"Button not found: {name}")
    await btn.scroll_into_view_if_needed()
    await btn.click()


_SEND_DIGITAL_APP_RE = re.compile(r"Send\s+Digital\s+Application", re.I)


def _send_digital_app_candidates(page: Page) -> list[Locator]:
    """Prefer real buttons; avoid bare text matches that can go stale mid-navigation."""
    return [
        page.get_by_role("button", name=_SEND_DIGITAL_APP_RE),
        page.locator("button, [role='button'], a").filter(has_text=_SEND_DIGITAL_APP_RE),
    ]


async def _find_send_digital_application(page: Page, timeout_ms: int = 250) -> Locator | None:
    return await _first_visible(_send_digital_app_candidates(page), timeout_ms=timeout_ms)


async def _wait_for_send_digital_application(
    page: Page,
    *,
    attempts: int = 60,
    interval_ms: int = 400,
) -> Locator | None:
    """Poll through post-Save SPA navigation until the member-page button is stable.

    PointCare often destroys the execution context while leaving createrecord; a single
    long is_visible() call fails fast on those errors. Short retries survive that.
    """
    stable = 0
    last: Locator | None = None
    for _ in range(max(1, attempts)):
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=500)
        except Exception:
            pass
        btn = await _find_send_digital_application(page, timeout_ms=250)
        if btn is None:
            stable = 0
            await wait_brief(page, interval_ms)
            continue
        try:
            if not await btn.is_enabled():
                stable = 0
                await wait_brief(page, interval_ms)
                continue
        except Exception:
            stable = 0
            await wait_brief(page, interval_ms)
            continue
        stable += 1
        last = btn
        if stable >= 2:
            # Extra settle so Lightning finishes painting before the click.
            await wait_brief(page, 600)
            again = await _find_send_digital_application(page, timeout_ms=1000)
            return again or last
        await wait_brief(page, interval_ms)
    return last


async def click_save(page: Page) -> dict:
    """Click Save and wait for PointCare to finish before returning.

    Returns {clicked, confirmed, status} without inventing success.
    Does not treat a success toast alone as enough — waits for the member
    profile (Send Digital Application) when possible so the next click is safe.
    """
    await click_button(page, "Save")
    saw_success_toast = False
    left_create_form = False
    last_status = "clicked_unconfirmed"

    # Phase 1: catch validation quickly, or detect toast / navigation start.
    for _ in range(50):  # ~15s
        await wait_brief(page, 300)
        err = await _first_visible(
            [
                page.get_by_text(
                    re.compile(
                        r"error|required|review the following|failed to save",
                        re.I,
                    )
                ),
                page.locator(
                    ".slds-theme_error, .slds-notify_toast.slds-theme_error, [role='alert']"
                ),
            ],
            timeout_ms=200,
        )
        if err is not None:
            return {"clicked": True, "confirmed": False, "status": "validation_or_error"}

        dig = await _find_send_digital_application(page, timeout_ms=200)
        if dig is not None:
            # Button already on screen — settle then confirm member page.
            ready = await _wait_for_send_digital_application(
                page, attempts=8, interval_ms=300
            )
            if ready is not None:
                return {"clicked": True, "confirmed": True, "status": "member_page_ready"}

        ok = await _first_visible(
            [
                page.get_by_text(
                    re.compile(
                        r"success|saved successfully|record was saved|was created",
                        re.I,
                    )
                ),
                page.locator(
                    ".slds-theme_success, .slds-notify_toast.slds-theme_success"
                ),
            ],
            timeout_ms=200,
        )
        if ok is not None:
            saw_success_toast = True
            last_status = "confirmed"
            # Do not return yet — wait for member page after toast.
            break

        if "createrecord" not in (page.url or "").lower():
            left_create_form = True
            last_status = "navigated_unconfirmed"
            break

    # Phase 2: PointCare often needs a few seconds after Save before the
    # member profile (and Send Digital Application) is interactive.
    if saw_success_toast or left_create_form or last_status == "clicked_unconfirmed":
        logger.info(
            "click_save waiting for member page toast=%s left_form=%s",
            saw_success_toast,
            left_create_form,
        )
        ready = await _wait_for_send_digital_application(
            page, attempts=55, interval_ms=400
        )
        if ready is not None:
            return {"clicked": True, "confirmed": True, "status": "member_page_ready"}

    if saw_success_toast:
        # Toast confirmed save; digital button may still appear in click_send.
        return {"clicked": True, "confirmed": True, "status": "confirmed"}
    if left_create_form:
        # Left the create form — allow Send Digital Application attempt.
        return {"clicked": True, "confirmed": True, "status": "navigated_unconfirmed"}
    return {"clicked": True, "confirmed": False, "status": "clicked_unconfirmed"}


async def click_send_digital_application(page: Page) -> dict:
    """Click Send Digital Application on the member page (top-right).

    Waits for the post-Save member profile to finish loading before clicking.
    """
    btn = await _wait_for_send_digital_application(page, attempts=55, interval_ms=400)
    if btn is None:
        logger.warning("Send Digital Application button not found after wait")
        return {"clicked": False, "status": "button_not_found"}

    last_error = ""
    for attempt in range(3):
        try:
            fresh = await _find_send_digital_application(page, timeout_ms=1500) or btn
            try:
                await fresh.scroll_into_view_if_needed(timeout=2000)
            except Exception:
                pass
            try:
                await fresh.click(timeout=4000)
            except Exception:
                await fresh.click(timeout=4000, force=True)
            await wait_brief(page, 600)
            logger.info("Send Digital Application clicked attempt=%s", attempt + 1)
            return {"clicked": True, "status": "clicked"}
        except Exception as exc:
            last_error = type(exc).__name__
            logger.warning(
                "Send Digital Application click failed attempt=%s error=%s",
                attempt + 1,
                last_error,
            )
            await wait_brief(page, 700)
            btn = await _wait_for_send_digital_application(
                page, attempts=12, interval_ms=350
            )
            if btn is None:
                break

    return {
        "clicked": False,
        "status": "click_failed",
        "error": last_error or "unknown",
    }


async def on_add_member_form(page: Page) -> bool:
    """True when New Health System Member / Personal accordion is visible."""
    markers = [
        page.get_by_text(re.compile(r"New Health System Member", re.I)),
        page.get_by_text(re.compile(r"^\s*Personal\s*$", re.I)),
        page.get_by_label(re.compile(r"^\s*\*?\s*First Name", re.I)),
    ]
    for loc in markers:
        try:
            if await loc.first.is_visible(timeout=800):
                return True
        except Exception:
            continue
    return False


async def app_shell_ready(page: Page) -> bool:
    """True when staff PointCare chrome (nav / signed-in user) is visible."""
    markers = [
        page.get_by_text(re.compile(r"^\s*ADD MEMBER\s*$", re.I)),
        page.get_by_text(re.compile(r"^\s*COVERAGE EVENTS\s*$", re.I)),
        page.get_by_text(re.compile(r"^\s*MEMBERS\s*$", re.I)),
        page.get_by_placeholder(re.compile(r"Search for Health System Members", re.I)),
    ]
    for loc in markers:
        try:
            if await loc.first.is_visible(timeout=800):
                return True
        except Exception:
            continue
    return False


def _login_scopes(page: Page) -> list[Any]:
    """Main page + child frames (SSO login often lives in an iframe)."""
    scopes: list[Any] = [page]
    try:
        for frame in page.frames:
            if frame is page.main_frame:
                continue
            scopes.append(frame)
    except Exception:
        pass
    return scopes


async def on_login_page(page: Page) -> bool:
    if await app_shell_ready(page) or await on_add_member_form(page):
        return False
    for scope in _login_scopes(page):
        markers = [
            scope.get_by_text(re.compile(r"Sign in to\s*PointCare", re.I)),
            scope.get_by_role("button", name=re.compile(r"^\s*Log\s*In\s*$", re.I)),
            scope.get_by_text(re.compile(r"^\s*Log\s*In\s*$", re.I)),
            scope.locator("input[type='password']"),
            scope.get_by_text(re.compile(r"Forgot your password", re.I)),
        ]
        for loc in markers:
            try:
                if await loc.first.is_visible(timeout=800):
                    return True
            except Exception:
                continue
    return False


async def _locate_login_button(page: Page) -> Locator | None:
    for scope in _login_scopes(page):
        found = await _first_visible(
            [
                scope.get_by_role("button", name=re.compile(r"^\s*Log\s*In\s*$", re.I)),
                scope.get_by_role("button", name=re.compile(r"log\s*in|sign\s*in|login", re.I)),
                scope.locator("button, [role='button'], input[type='submit'], a").filter(
                    has_text=re.compile(r"^\s*Log\s*In\s*$", re.I)
                ),
                scope.get_by_text(re.compile(r"^\s*Log\s*In\s*$", re.I)),
                scope.locator("button[type='submit'], input[type='submit']"),
            ],
            timeout_ms=2500,
        )
        if found is not None:
            return found
    return None


async def _js_submit_login(page: Page) -> bool:
    """Click / submit Log In via DOM (covers Lightning / non-standard buttons)."""
    script = """
    () => {
      const match = (el) => {
        const t = ((el.innerText || el.value || el.getAttribute('aria-label') || '') + '').trim();
        return /^log\\s*in$/i.test(t) || /^sign\\s*in$/i.test(t);
      };
      const nodes = Array.from(document.querySelectorAll(
        "button, [role='button'], input[type='submit'], a, lightning-button, .slds-button"
      ));
      const btn = nodes.find(match);
      if (btn) {
        btn.click();
        return 'clicked';
      }
      const form = document.querySelector("form");
      if (form) {
        if (typeof form.requestSubmit === 'function') form.requestSubmit();
        else form.submit();
        return 'form';
      }
      const pwd = document.querySelector("input[type='password']");
      if (pwd) {
        pwd.focus();
        pwd.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
        pwd.dispatchEvent(new KeyboardEvent('keyup', { key: 'Enter', bubbles: true }));
        return 'enter';
      }
      return null;
    }
    """
    for scope in _login_scopes(page):
        try:
            result = await scope.evaluate(script)
            if result:
                return True
        except Exception:
            continue
    return False


async def click_login_if_present(page: Page) -> bool:
    """Click the orange Log In button (works with browser-autofilled username/password)."""
    if not await on_login_page(page):
        return False

    # Give Chrome password manager a moment to paint autofill.
    await wait_brief(page, 1500)

    submit = await _locate_login_button(page)
    clicked = False

    if submit is not None:
        try:
            await submit.scroll_into_view_if_needed()
        except Exception:
            pass
        for _ in range(3):
            try:
                await submit.click(timeout=5000)
                clicked = True
                break
            except Exception:
                try:
                    await submit.click(force=True, timeout=5000)
                    clicked = True
                    break
                except Exception:
                    try:
                        box = await submit.bounding_box()
                        if box:
                            await page.mouse.click(
                                box["x"] + box["width"] / 2,
                                box["y"] + box["height"] / 2,
                            )
                            clicked = True
                            break
                    except Exception:
                        try:
                            await submit.evaluate("el => el.click()")
                            clicked = True
                            break
                        except Exception:
                            await wait_brief(page, 400)

    if not clicked:
        clicked = await _js_submit_login(page)

    if not clicked:
        for scope in _login_scopes(page):
            pwd = await _first_visible([scope.locator("input[type='password']")], timeout_ms=1000)
            if pwd is not None:
                try:
                    await pwd.click()
                    await pwd.press("Enter")
                    clicked = True
                    break
                except Exception:
                    continue

    try:
        await page.wait_for_load_state("domcontentloaded", timeout=20000)
    except Exception:
        pass
    await wait_brief(page, 2000)
    return clicked


async def complete_login(page: Page, timeout_ms: int = 60000) -> bool:
    """Keep clicking Log In until the staff app shell appears or timeout."""
    if not await on_login_page(page):
        return True

    steps = max(1, timeout_ms // 2500)
    for _ in range(steps):
        if not await on_login_page(page):
            return True
        await click_login_if_present(page)
        if await wait_for_app_shell(page, timeout_ms=4000):
            return True
        if await on_add_member_form(page):
            return True
        # Still on Sign in to PointCare — try again (also JS submit each pass)
        await _js_submit_login(page)
        await wait_brief(page, 1200)
    return not await on_login_page(page)


async def wait_for_app_shell(page: Page, timeout_ms: int = 45000) -> bool:
    """Wait until logged-in PointCare shell appears (nav bar)."""
    steps = max(1, timeout_ms // 500)
    for _ in range(steps):
        if await app_shell_ready(page):
            return True
        if await on_add_member_form(page):
            return True
        await wait_brief(page, 500)
    return await app_shell_ready(page) or await on_add_member_form(page)


async def click_add_member_nav(page: Page) -> bool:
    """Click the ADD MEMBER tab in the blue staff nav bar."""
    nav = await _first_visible(
        [
            page.get_by_role("link", name=re.compile(r"ADD\s*MEMBER", re.I)),
            page.get_by_role("button", name=re.compile(r"ADD\s*MEMBER", re.I)),
            page.get_by_role("tab", name=re.compile(r"ADD\s*MEMBER", re.I)),
            page.locator("a, button, [role='tab'], [role='link'], span, div").filter(
                has_text=re.compile(r"^\s*ADD\s*MEMBER\s*$", re.I)
            ),
        ],
        timeout_ms=5000,
    )
    if nav is None:
        return False
    await nav.scroll_into_view_if_needed()
    await nav.click()
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=20000)
    except Exception:
        pass
    await wait_brief(page, 1000)
    return True


async def ensure_add_member_form(page: Page, target_url: str = "") -> None:
    """Land on New Health System Member even if login redirects to Coverage Events."""
    if await on_add_member_form(page):
        # Title can appear before accordion sections hydrate — wait briefly.
        await wait_for_personal_shell(page, timeout_ms=8000)
        return

    # 1) "Sign in to PointCare" with autofilled creds → click orange Log In (retry)
    if await on_login_page(page):
        ok = await complete_login(page, timeout_ms=60000)
        if not ok and await on_login_page(page):
            raise RuntimeError(
                "Stuck on PointCare Log In page. Autofill is present but Log In did not navigate. "
                f"Current URL: {page.url}"
            )

    # 2) Deep-link again after login (SSO often drops the original create-record URL)
    if target_url and not await on_add_member_form(page):
        try:
            await page.goto(target_url, wait_until="domcontentloaded", timeout=60_000)
            await wait_brief(page, 800)
        except Exception:
            pass
        if await on_login_page(page):
            await complete_login(page, timeout_ms=45000)
            try:
                await page.goto(target_url, wait_until="domcontentloaded", timeout=60_000)
                await wait_brief(page, 800)
            except Exception:
                pass

    # 3) Staff default landing is often Coverage Events — force ADD MEMBER nav
    if not await on_add_member_form(page):
        await click_add_member_nav(page)
        await wait_brief(page, 800)
        if target_url and not await on_add_member_form(page):
            try:
                await page.goto(target_url, wait_until="domcontentloaded", timeout=60_000)
                await wait_brief(page, 1000)
            except Exception:
                pass

    # 4) One more nav click if still not there
    if not await on_add_member_form(page):
        await click_add_member_nav(page)

    if await on_login_page(page):
        raise RuntimeError(
            "Still on PointCare login after retries. Click Log In once manually in the agent Chrome, "
            "then retry the call so the session is reused."
        )

    if not await on_add_member_form(page):
        raise RuntimeError(
            "New Health System Member form not found after login. "
            "Signed-in app opened, but ADD MEMBER / create-record page did not load. "
            f"Current URL: {page.url}"
        )


async def maybe_login(page: Page, username: str = "", password: str = "") -> bool:
    """Complete login: fill creds if provided, otherwise click Log In for autofill."""
    if not await on_login_page(page):
        return False

    if username and password:
        user_box = await _first_visible(
            [
                page.get_by_label(re.compile(r"user|email|login", re.I)),
                page.get_by_placeholder(re.compile(r"user|email|login", re.I)),
                page.locator(
                    "input[type='email'], input[name*='user' i], input[name*='email' i], input[id*='user' i]"
                ),
            ],
            timeout_ms=2500,
        )
        pass_box = await _first_visible(
            [
                page.get_by_label(re.compile(r"password", re.I)),
                page.get_by_placeholder(re.compile(r"password", re.I)),
                page.locator("input[type='password']"),
            ],
            timeout_ms=2500,
        )
        if user_box is not None and pass_box is not None:
            await user_box.fill(username)
            await pass_box.fill(password)

    return await click_login_if_present(page)
