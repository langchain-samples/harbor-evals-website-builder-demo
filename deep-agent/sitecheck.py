"""Structural checks on a generated static site.

This file is deliberately dependency-free (stdlib only) and deliberately
shared. It is used in two places:

  * as an agent tool (`check_site`), so the builder can lint its own work
    before it claims to be done
  * inside every Harbor eval container, as the structural half of the reward

Sharing it is the point. The spec for "a working page" gets written once; the
agent treats it as a linter and the grader treats it as a rubric. What the
eval adds on top is the part the agent *cannot* lint its way to — whether the
page actually contains what the brief asked for. Those content assertions
live in each task's verifier, never here.

Errors fail the build. Warnings are style: they are reported to the agent and
recorded by the grader, but they do not by themselves sink a task.
"""

from __future__ import annotations

import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlparse

# Tags that must be explicitly closed for the document to be well formed.
# Void elements and the optional-close tags (p, li, td...) are excluded on
# purpose — browsers close them and flagging them would be noise.
_MUST_CLOSE = {
    "html", "head", "body", "div", "section", "article", "header", "footer",
    "nav", "main", "aside", "form", "table", "ul", "ol", "select", "textarea",
    "button", "a", "h1", "h2", "h3", "figure", "label",
}
_VOID = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}


class _Page(HTMLParser):
    """Collects everything the checks need in a single pass."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.unclosed: list[str] = []
        self.stray_close: list[str] = []
        self.has_doctype = False
        self.html_lang: str | None = None
        self.title = ""
        self._in_title = False
        self.viewport = False
        self.headings: list[tuple[str, str]] = []
        self._heading: str | None = None
        self._heading_text = ""
        self.images: list[dict] = []
        self.links: list[str] = []
        self.stylesheets: list[str] = []
        self.scripts: list[str] = []
        self.inline_scripts: list[str] = []
        self.local_script_refs: list[str] = []
        self._in_script = False
        self.forms: list[dict] = []
        self.controls: list[tuple[str, dict, dict | None]] = []
        self._form: dict | None = None
        self.style_blocks = 0
        self.inline_styles = 0
        self.form_fields: list[dict] = []
        self.labels_for: set[str] = set()
        self.text_len = 0

    def handle_decl(self, decl: str) -> None:
        if decl.lower().startswith("doctype"):
            self.has_doctype = True

    def handle_starttag(self, tag: str, attrs_list: list) -> None:
        attrs = {k.lower(): (v or "") for k, v in attrs_list}
        if tag in _MUST_CLOSE:
            self.stack.append(tag)
        if "style" in attrs and attrs["style"].strip():
            self.inline_styles += 1

        if tag == "html":
            self.html_lang = attrs.get("lang") or None
        elif tag == "title":
            self._in_title = True
        elif tag == "meta":
            if attrs.get("name", "").lower() == "viewport":
                self.viewport = True
        elif tag == "style":
            self.style_blocks += 1
        elif tag in {"h1", "h2", "h3"}:
            self._heading, self._heading_text = tag, ""
        elif tag == "img":
            self.images.append({"src": attrs.get("src", ""), "alt": attrs.get("alt")})
        elif tag == "a":
            if "href" in attrs:
                self.links.append(attrs["href"])
        elif tag == "link":
            rel = attrs.get("rel", "").lower()
            if "stylesheet" in rel:
                self.stylesheets.append(attrs.get("href", ""))
        elif tag == "script":
            executable = attrs.get("type", "").strip().lower() in {
                "", "module", "text/javascript", "application/javascript",
            }
            if attrs.get("src"):
                self.scripts.append(attrs["src"])
                if executable:
                    self.local_script_refs.append(attrs["src"])
            elif executable and "src" not in attrs:
                self._in_script = True
        elif tag == "form":
            self.forms.append(attrs)
            self._form = attrs
        if tag in {"input", "textarea", "select", "button"}:
            self.controls.append((tag, attrs, self._form))
        if tag in {"input", "textarea", "select"}:
            self.form_fields.append({
                "tag": tag,
                "type": attrs.get("type", "text").lower(),
                "name": attrs.get("name", ""),
                "id": attrs.get("id", ""),
                "required": "required" in attrs,
            })
        elif tag == "label":
            if attrs.get("for"):
                self.labels_for.add(attrs["for"])

    def handle_startendtag(self, tag: str, attrs: list) -> None:
        self.handle_starttag(tag, attrs)
        if self.stack and self.stack[-1] == tag:
            self.stack.pop()

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._in_script = False
        if tag == "form":
            self._form = None
        if tag == "title":
            self._in_title = False
        if self._heading == tag:
            self.headings.append((tag, self._heading_text.strip()))
            self._heading = None
        if tag in _VOID or tag not in _MUST_CLOSE:
            return
        if tag in self.stack:
            # Popping past still-open elements means they were never closed.
            # A browser recovers silently here; we report it, because it is
            # exactly the kind of damage a repair task asks the agent to find.
            while self.stack:
                popped = self.stack.pop()
                if popped == tag:
                    break
                self.unclosed.append(popped)
        else:
            self.stray_close.append(tag)

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self.inline_scripts.append(data)
        if self._in_title:
            self.title += data
        if self._heading is not None:
            self._heading_text += data
        self.text_len += len(data.strip())

    def close(self) -> None:  # type: ignore[override]
        super().close()
        self.unclosed += list(self.stack)


def _is_external(url: str) -> bool:
    return urlparse(url).scheme in {"http", "https"} or url.startswith("//")


def _is_offsite_ref(url: str) -> bool:
    """A link we should not try to resolve on disk."""
    return _is_external(url) or urlparse(url).scheme in {"mailto", "tel", "data"} or url.startswith("#") or not url.strip()


def _resolve(site: Path, page: Path, url: str) -> Path:
    """Resolve an href/src the way a browser serving `site` statically would."""
    target = unquote(urlparse(url).path)
    if not target:
        return page
    base = site if target.startswith("/") else page.parent
    resolved = (base / target.lstrip("/")).resolve()
    if resolved.is_dir():
        resolved = resolved / "index.html"
    return resolved


_JS_STRING = r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)"""
_JS_TOKEN = re.compile(rf"{_JS_STRING}|//[^\n]*|/\*[\s\S]*?\*/|[{{}}]")
_IDENTIFIER = r"[A-Za-z_$][\w$]*"
_CALLBACK = rf"(?:function\s*(?:{_IDENTIFIER}\s*)?\(([^)]*)\)|\(([^)]*)\)\s*=>|({_IDENTIFIER})\s*=>)\s*\{{"


def _script_body(script: str, start: int) -> str:
    depth = 1
    for token in _JS_TOKEN.finditer(script, start):
        if token[0] == "{":
            depth += 1
        elif token[0] == "}":
            depth -= 1
            if not depth:
                return script[start:token.start()]
    return ""


def _submit_handlers(form: dict, scripts: list[str], only_form: bool):
    inline = form.get("onsubmit", "").strip()
    if inline:
        yield inline, r"this|event\.(?:currentTarget|target)", "event", True

    selectors = [r"""document\.querySelector\(\s*['"]form['"]\s*\)"""] if only_form else []
    for lookup in ("getElementById", "querySelector"):
        if value := form.get("id"):
            selector = re.escape(("#" if lookup == "querySelector" else "") + value)
            selectors.append(rf"""document\.{lookup}\(\s*['"]{selector}['"]\s*\)""")
    if not selectors:
        return
    selector = "(?:" + "|".join(selectors) + ")"
    for script in scripts:
        aliases = re.findall(rf"\b(?:const|let|var)\s+({_IDENTIFIER})\s*=\s*{selector}", script)
        receivers = "|".join([selector, *map(re.escape, aliases)])
        binding = rf"""(?<![\w$.])(?:{receivers})\s*\.\s*(?:addEventListener\(\s*['"]submit['"]\s*,|onsubmit\s*=)\s*"""
        for match in re.finditer(rf"{_JS_STRING}|{binding}", script):
            if match[0][0] in "\"'`":
                continue
            callback = re.match(rf"(?:async\s+)?{_CALLBACK}", script[match.end():])
            assigned = match[0].rstrip().endswith("=")
            if callback:
                body = _script_body(script, match.end() + callback.end())
            else:
                name = re.match(rf"({_IDENTIFIER})\s*(?=[,;)])", script[match.end():])
                if not name:
                    continue
                callback = re.search(rf"\bfunction\s+{re.escape(name[1])}\s*\(([^)]*)\)\s*\{{", script)
                if not callback:
                    continue
                body = _script_body(script, callback.end())
            params = next((group for group in callback.groups() if group is not None), "")
            event = re.escape(params.split(",")[0].strip())
            target = rf"this|{receivers}"
            if event:
                target += rf"|{event}\.(?:currentTarget|target)"
            if body.strip():
                yield body, target, event, assigned


def _guards_validity(body: str, target: str, event: str, return_cancels: bool) -> bool:
    guard = re.search(
        rf"\bif\s*\(\s*!\s*(?:{target})\s*\.\s*(?:checkValidity|reportValidity)\(\s*\)\s*\)"
        r"\s*(\{[^{}]*\}|return\b[^;\n}]*)",
        body,
    )
    if not guard or not re.search(r"\breturn\b", guard[1]):
        return False
    return bool(
        (return_cancels and re.search(r"\breturn\s+false\b", guard[1]))
        or (event and re.search(rf"\b{event}\s*\.\s*preventDefault\(\s*\)", body[:guard.start()] + guard[1]))
    )


def _usable_action(action: str) -> bool:
    try:
        url = urlparse(action)
    except ValueError:
        return False
    if url.scheme or action.startswith("//"):
        return url.scheme in {"", "http", "https"} and bool(url.hostname)
    return bool(url.path)


def _form_errors(parser: _Page, scripts: list[str]):
    constrained = set()
    bypassed = set()
    forms_by_id = {form["id"]: form for form in parser.forms if form.get("id")}
    for tag, attrs, parent in parser.controls:
        form = forms_by_id.get(attrs["form"]) if "form" in attrs else parent
        if form is None or "disabled" in attrs:
            continue
        kind = attrs.get("type", "").lower()
        if "formnovalidate" in attrs and (
            (tag == "button" and kind not in {"button", "reset"})
            or (tag == "input" and kind in {"submit", "image"})
        ):
            bypassed.add(id(form))
        if tag == "button" or (tag == "input" and kind in {"hidden", "button", "reset", "submit", "image"}):
            continue
        if kind in {"email", "url", "number", "date", "datetime-local", "month", "time", "week"} or (
            attrs.keys() & {"required", "pattern", "min", "max", "step", "minlength", "maxlength"}
        ):
            constrained.add(id(form))

    for index, form in enumerate(parser.forms, 1):
        label = f"form #{form['id']}" if form.get("id") else f"form {index}"
        action = form.get("action", "").strip()
        handlers = list(_submit_handlers(form, scripts, len(parser.forms) == 1))
        if action.startswith("#"):
            yield f"{label}: placeholder action {action!r}"
        elif not handlers and not _usable_action(action):
            yield f"{label}: provide a submission endpoint or a submit handler"
        if id(form) in constrained and ("novalidate" in form or id(form) in bypassed):
            if not any(_guards_validity(*handler) for handler in handlers):
                yield f"{label}: enable native validation or reject invalid submissions in its submit handler"


def check_site(root: str | Path) -> dict:
    """Run every structural check over the site rooted at `root`."""
    site = Path(root).resolve()
    errors: list[str] = []
    warnings: list[str] = []

    if not site.is_dir():
        return {"ok": False, "pages": [], "errors": [f"site root {site} does not exist"], "warnings": []}

    pages = sorted(p for p in site.rglob("*.html") if ".harbor" not in p.parts)
    if not pages:
        return {"ok": False, "pages": [], "errors": ["no .html files found"], "warnings": []}
    if not (site / "index.html").is_file():
        errors.append("no index.html at the site root")

    for page in pages:
        rel = page.relative_to(site).as_posix()
        parser = _Page()
        try:
            parser.feed(page.read_text(encoding="utf-8", errors="replace"))
            parser.close()
        except Exception as exc:  # a page that cannot be parsed at all
            errors.append(f"{rel}: unparseable ({exc})")
            continue

        if not parser.has_doctype:
            errors.append(f"{rel}: missing <!doctype html>")
        if not parser.html_lang:
            errors.append(f"{rel}: <html> has no lang attribute")
        if not parser.title.strip():
            errors.append(f"{rel}: empty or missing <title>")
        if not parser.viewport:
            errors.append(f"{rel}: missing responsive viewport meta tag")
        if parser.unclosed:
            errors.append(f"{rel}: unclosed tags: {', '.join(parser.unclosed)}")
        if parser.stray_close:
            errors.append(f"{rel}: closing tags with no opener: {', '.join(sorted(set(parser.stray_close)))}")

        h1s = [text for tag, text in parser.headings if tag == "h1"]
        if not h1s:
            errors.append(f"{rel}: no <h1>")
        elif len(h1s) > 1:
            warnings.append(f"{rel}: {len(h1s)} <h1> elements, expected one")

        for img in parser.images:
            if img["alt"] is None or not img["alt"].strip():
                errors.append(f"{rel}: <img src=\"{img['src']}\"> has no alt text")

        for href in parser.links:
            if _is_offsite_ref(href):
                continue
            target = _resolve(site, page, href)
            if not target.is_file():
                errors.append(f"{rel}: broken link -> {href}")

        for href in parser.stylesheets:
            if _is_external(href):
                errors.append(f"{rel}: external stylesheet {href} (site must be self-contained)")
            elif not _resolve(site, page, href).is_file():
                errors.append(f"{rel}: stylesheet not found -> {href}")

        for src in parser.scripts:
            if _is_external(src):
                errors.append(f"{rel}: external script {src} (site must be self-contained)")
            elif not _resolve(site, page, src).is_file():
                errors.append(f"{rel}: script not found -> {src}")

        scripts = list(parser.inline_scripts)
        for src in parser.local_script_refs:
            if _is_offsite_ref(src):
                continue
            target = _resolve(site, page, src)
            if target.is_relative_to(site) and target.is_file():
                try:
                    scripts.append(target.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    errors.append(f"{rel}: cannot read script -> {src}")
        scripts = [
            _JS_TOKEN.sub(lambda match: " " if match[0].startswith("/") else match[0], script)
            for script in scripts
        ]
        errors.extend(f"{rel}: {error}" for error in _form_errors(parser, scripts))

        if not parser.stylesheets and parser.style_blocks:
            warnings.append(f"{rel}: styles are inline in a <style> block, not a linked stylesheet")
        if parser.inline_styles:
            warnings.append(f"{rel}: {parser.inline_styles} inline style attribute(s)")
        if parser.text_len < 120:
            warnings.append(f"{rel}: very little text content ({parser.text_len} chars)")

        for field in parser.form_fields:
            if field["type"] in {"hidden", "submit", "button"}:
                continue
            if not field["name"]:
                warnings.append(f"{rel}: <{field['tag']}> has no name attribute")
            if field["id"] and field["id"] not in parser.labels_for:
                warnings.append(f"{rel}: field #{field['id']} has no <label for>")

    css_files = sorted(p for p in site.rglob("*.css"))
    for css in css_files:
        text = css.read_text(encoding="utf-8", errors="replace")
        if text.count("{") != text.count("}"):
            errors.append(f"{css.relative_to(site).as_posix()}: unbalanced braces")
        if not re.search(r"@media", text):
            warnings.append(f"{css.relative_to(site).as_posix()}: no @media query — is it responsive?")

    return {
        "ok": not errors,
        "pages": [p.relative_to(site).as_posix() for p in pages],
        "stylesheets": [p.relative_to(site).as_posix() for p in css_files],
        "errors": errors,
        "warnings": warnings,
    }


def format_report(report: dict) -> str:
    """Human/agent-readable rendering of a report."""
    lines = [f"Pages: {', '.join(report['pages']) or 'none'}"]
    if report.get("stylesheets"):
        lines.append(f"Stylesheets: {', '.join(report['stylesheets'])}")
    if report["errors"]:
        lines.append(f"\n{len(report['errors'])} ERROR(S) — these must be fixed:")
        lines += [f"  - {e}" for e in report["errors"]]
    else:
        lines.append("\nNo errors.")
    if report["warnings"]:
        lines.append(f"\n{len(report['warnings'])} warning(s):")
        lines += [f"  - {w}" for w in report["warnings"]]
    return "\n".join(lines)


if __name__ == "__main__":
    root = sys.argv[1] if len(sys.argv) > 1 else "."
    report = check_site(root)
    if "--json" in sys.argv:
        print(json.dumps(report, indent=2))
    else:
        print(format_report(report))
    sys.exit(0 if report["ok"] else 1)
