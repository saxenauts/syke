"""In-place HTML page bundler with local asset inlining, SSRF-safe font inlining, and sandbox shim.

Never modifies source folders and never copies user files into ~/.syke/workspace/.
"""

from __future__ import annotations

import base64
import logging
import mimetypes
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

import httpx

from syke.pages.safe_reader import (
    MAX_SINGLE_FILE_BYTES,
    SafeReadError,
    SecretLeakError,
    safe_read_under_root,
    scan_text_for_secrets,
    validate_external_url_no_ssrf,
    verify_no_symlink_components,
)

log = logging.getLogger(__name__)

# Injected at top of <head> so HTML pages using localStorage/sessionStorage inside
# an opaque null-origin sandbox iframe never crash with SecurityError.
SANDBOX_COMPAT_SHIM = """<script data-syke-shim="1">(function(){
function makeMem(){var m=Object.create(null);return{getItem:function(k){return Object.prototype.hasOwnProperty.call(m,k)?m[k]:null;},setItem:function(k,v){m[String(k)]=String(v);},removeItem:function(k){delete m[String(k)];},clear:function(){m=Object.create(null);},key:function(i){return Object.keys(m)[i]||null;},get length(){return Object.keys(m).length;}};}
['localStorage','sessionStorage'].forEach(function(n){try{var s=window[n];s.setItem('__syke_t','1');s.removeItem('__syke_t');}catch(_){try{Object.defineProperty(window,n,{value:makeMem(),configurable:true});}catch(__){}}});
document.addEventListener('click',function(e){var a=e.target&&e.target.closest?e.target.closest('a[href]'):null;if(!a)return;var h=a.getAttribute('href')||'';if(/^https?:\\/\\//i.test(h)){e.preventDefault();try{window.parent.postMessage({type:'syke-open-link',href:h},'*');}catch(_){}}});
})();</script>"""

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_HEAD_OPEN_RE = re.compile(r"(<head\b[^>]*>)", re.IGNORECASE)
_LINK_CSS_RE = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
_SCRIPT_SRC_RE = re.compile(
    r"<script\b([^>]*?)\bsrc\s*=\s*([\"'])([^\"']+)\2([^>]*)>\s*</script>",
    re.IGNORECASE | re.DOTALL,
)
_IMG_SRC_RE = re.compile(
    r"(<(?:img|source|video|audio)\b[^>]*?\bsrc\s*=\s*)([\"'])([^\"']+)\2",
    re.IGNORECASE,
)
_CSS_URL_RE = re.compile(r"url\(\s*([\"']?)([^\"')]+)\1\s*\)", re.IGNORECASE)
_ATTR_RE = re.compile(r"([a-zA-Z0-9_\-:]+)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))")

_ALLOWED_FONT_HOSTS = frozenset({"fonts.googleapis.com", "fonts.gstatic.com"})
_WOFF2_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


@dataclass(frozen=True)
class BundleResult:
    html: str
    title: str
    source_path: Path
    bundled_bytes: int
    inlined_local_assets: int
    inlined_external_fonts: int
    warnings: tuple[str, ...] = field(default_factory=tuple)
    local_only: bool = False
    space_id: str | None = None


def _load_spaces_registry(*, home: Path | None = None):
    from syke.spaces import SPACES_PATH, SpacesRegistry, load_spaces

    if home is not None:
        return load_spaces(home=home)
    home_spaces = Path.home() / ".syke" / "spaces.json"
    if home_spaces.is_file():
        return load_spaces(home=Path.home())
    if SPACES_PATH.is_file():
        return load_spaces(home=None)
    return SpacesRegistry()


def _check_asset_space_boundary(
    asset_path: Path,
    *,
    source_space,
    registry,
) -> None:
    """Refuse inlining any asset inside a local_only Space into a non-local (or foreign) page."""
    if not registry.spaces:
        return
    asset_space = registry.resolve_for_path(asset_path)
    if asset_space is None or not asset_space.local_only:
        return
    if source_space is None or not source_space.local_only:
        raise ValueError("Refusing to inline local_only Space asset into non-local page")
    if source_space.id != asset_space.id:
        raise ValueError(
            f"Refusing to inline local_only Space asset from {asset_space.id!r} "
            f"into {source_space.id!r}"
        )


def _parse_attrs(tag: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in _ATTR_RE.finditer(tag):
        key = match.group(1).lower()
        val = (
            match.group(2)
            if match.group(2) is not None
            else (match.group(3) or match.group(4) or "")
        )
        attrs[key] = val
    return attrs


def _is_relative_local_ref(ref: str) -> bool:
    s = ref.strip()
    if not s or s.startswith(("#", "data:", "blob:", "mailto:", "tel:", "javascript:", "//")):
        return False
    parsed = urlsplit(s)
    if parsed.scheme:
        return False
    return not s.startswith("/")


def _clean_rel_path(ref: str) -> str:
    parsed = urlsplit(ref.strip())
    return unquote(parsed.path)


def _guess_mime(path: Path, default: str = "application/octet-stream") -> str:
    mime, _ = mimetypes.guess_type(path.name)
    return mime or default


def _to_data_uri(data: bytes, mime: str) -> str:
    b64 = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _fetch_safe_font_bytes(url: str, *, max_bytes: int = 2 * 1024 * 1024) -> bytes | None:
    try:
        checked = validate_external_url_no_ssrf(url)
    except SafeReadError as exc:
        log.debug("Skipping external asset %s: %s", url, exc)
        return None
    host = (urlsplit(checked).hostname or "").lower()
    if host not in _ALLOWED_FONT_HOSTS:
        return None
    try:
        with httpx.Client(
            timeout=6.0,
            follow_redirects=False,
            headers={"User-Agent": _WOFF2_UA},
        ) as client:
            resp = client.get(checked)
            if resp.status_code != 200 or len(resp.content) > max_bytes:
                return None
            return resp.content
    except httpx.HTTPError:
        return None


def _inline_google_fonts_css(url: str) -> tuple[str | None, int]:
    raw_css = _fetch_safe_font_bytes(url, max_bytes=256 * 1024)
    if raw_css is None:
        return None, 0
    css_text = raw_css.decode("utf-8", errors="replace")
    font_count = 0

    def _replace_font_url(match: re.Match[str]) -> str:
        nonlocal font_count
        ref = match.group(2).strip()
        if not ref.startswith("https://"):
            return match.group(0)
        font_bytes = _fetch_safe_font_bytes(ref, max_bytes=2 * 1024 * 1024)
        if font_bytes is None:
            return match.group(0)
        font_count += 1
        mime = "font/woff2" if ref.lower().endswith(".woff2") else "font/woff"
        return f"url({_to_data_uri(font_bytes, mime)})"

    inlined = _CSS_URL_RE.sub(_replace_font_url, css_text)
    return inlined, font_count


def _inline_local_css_urls(
    css_text: str,
    css_dir: Path,
    root: Path,
    warnings: list[str],
    *,
    allow_secrets: bool = False,
    source_space=None,
    spaces_registry=None,
) -> tuple[str, int]:
    count = 0

    def _replace(match: re.Match[str]) -> str:
        nonlocal count
        ref = match.group(2).strip()
        if not _is_relative_local_ref(ref):
            return match.group(0)
        rel = _clean_rel_path(ref)
        candidate = css_dir / rel
        if spaces_registry is not None:
            _check_asset_space_boundary(
                candidate,
                source_space=source_space,
                registry=spaces_registry,
            )
        try:
            raw = safe_read_under_root(root, candidate)
        except SafeReadError as exc:
            warnings.append(f"Skipped CSS asset {ref}: {exc}")
            return match.group(0)
        if not allow_secrets:
            leaked = scan_text_for_secrets(raw.decode("utf-8", errors="ignore"))
            if leaked:
                raise SecretLeakError(leaked)
        count += 1
        return f"url({_to_data_uri(raw, _guess_mime(Path(rel)))})"

    return _CSS_URL_RE.sub(_replace, css_text), count


def bundle_html_file(
    html_path: str | Path,
    *,
    title: str | None = None,
    max_bytes: int = MAX_SINGLE_FILE_BYTES,
    inline_external_fonts: bool = True,
    allow_secrets: bool = False,
    home: Path | None = None,
) -> BundleResult:
    """Bundle an HTML file in place into a single self-contained HTML string in memory.

    Never writes to the source directory or ~/.syke/workspace/.
    """
    entry = Path(html_path).expanduser()
    if entry.suffix.lower() not in {".html", ".htm"}:
        raise SafeReadError(f"Only .html/.htm entrypoints are supported (got {entry.name})")
    if entry.is_symlink():
        raise SafeReadError(f"Refusing symlinked HTML entrypoint: {entry}")
    verify_no_symlink_components(entry)
    if not entry.exists():
        raise SafeReadError(f"HTML file not found: {entry}")

    root = entry.parent.resolve(strict=True)
    resolved_entry = entry.resolve(strict=True)
    spaces_registry = _load_spaces_registry(home=home)
    source_space = spaces_registry.resolve_for_path(resolved_entry)
    raw_source_space = spaces_registry.resolve_for_path(entry)
    if raw_source_space is not None and raw_source_space.local_only:
        if source_space is None or not source_space.local_only:
            source_space = raw_source_space
    source_local_only = bool(source_space and source_space.local_only)
    effective_inline_fonts = bool(inline_external_fonts) and not source_local_only

    raw_html = safe_read_under_root(root, Path(entry.name), max_bytes=max_bytes)
    html = raw_html.decode("utf-8", errors="replace")

    # Early pre-network secret scan so leaked source files never trigger external font fetches
    if not allow_secrets:
        early_leaked = scan_text_for_secrets(html)
        if early_leaked:
            raise SecretLeakError(early_leaked)

    warnings: list[str] = []
    local_count = 0
    font_count = 0

    # 1. Inline local and allowlisted Google Font <link rel="stylesheet"> tags
    def _replace_link(match: re.Match[str]) -> str:
        nonlocal local_count, font_count
        tag = match.group(0)
        attrs = _parse_attrs(tag)
        rel_attr = attrs.get("rel", "").lower().split()
        href = attrs.get("href", "").strip()
        if "preconnect" in rel_attr:
            return ""
        if "stylesheet" not in rel_attr or not href:
            return tag

        if _is_relative_local_ref(href):
            rel = _clean_rel_path(href)
            candidate = root / rel
            _check_asset_space_boundary(
                candidate,
                source_space=source_space,
                registry=spaces_registry,
            )
            try:
                css_bytes = safe_read_under_root(root, candidate, max_bytes=max_bytes)
            except SafeReadError as exc:
                warnings.append(f"Skipped stylesheet {href}: {exc}")
                return tag
            css_text = css_bytes.decode("utf-8", errors="replace")
            css_text, sub_count = _inline_local_css_urls(
                css_text,
                candidate.parent,
                root,
                warnings,
                allow_secrets=allow_secrets,
                source_space=source_space,
                spaces_registry=spaces_registry,
            )
            local_count += 1 + sub_count
            return f'<style data-inlined-from="{rel}">\n{css_text}\n</style>'

        if effective_inline_fonts and href.startswith("https://fonts.googleapis.com/"):
            inlined_css, fcount = _inline_google_fonts_css(href)
            if inlined_css is not None:
                font_count += fcount
                return f'<style data-inlined-fonts="google">\n{inlined_css}\n</style>'
            warnings.append(f"Could not inline external font stylesheet (using fallback): {href}")
            return ""

        return tag

    html = _LINK_CSS_RE.sub(_replace_link, html)

    # 2. Inline local <script src="..."> tags
    def _replace_script(match: re.Match[str]) -> str:
        nonlocal local_count
        before, _q, src, after = match.group(1), match.group(2), match.group(3), match.group(4)
        if not _is_relative_local_ref(src):
            return match.group(0)
        rel = _clean_rel_path(src)
        candidate = root / rel
        _check_asset_space_boundary(
            candidate,
            source_space=source_space,
            registry=spaces_registry,
        )
        try:
            js_bytes = safe_read_under_root(root, candidate, max_bytes=max_bytes)
        except SafeReadError as exc:
            warnings.append(f"Skipped script {src}: {exc}")
            return match.group(0)
        js_text = js_bytes.decode("utf-8", errors="replace").replace("</script", "<\\/script")
        local_count += 1
        extra_attrs = (before + " " + after).strip()
        attr_str = f" {extra_attrs}" if extra_attrs else ""
        return f"<script{attr_str}>\n{js_text}\n</script>"

    html = _SCRIPT_SRC_RE.sub(_replace_script, html)

    # 3. Inline local <img/source/video/audio src="..."> tags
    def _replace_media(match: re.Match[str]) -> str:
        nonlocal local_count
        prefix, quote, src = match.group(1), match.group(2), match.group(3)
        if not _is_relative_local_ref(src):
            return match.group(0)
        rel = _clean_rel_path(src)
        candidate = root / rel
        _check_asset_space_boundary(
            candidate,
            source_space=source_space,
            registry=spaces_registry,
        )
        try:
            data = safe_read_under_root(root, candidate, max_bytes=max_bytes)
        except SafeReadError as exc:
            warnings.append(f"Skipped media asset {src}: {exc}")
            return match.group(0)
        if not allow_secrets:
            leaked = scan_text_for_secrets(data.decode("utf-8", errors="ignore"))
            if leaked:
                raise SecretLeakError(leaked)
        local_count += 1
        return f"{prefix}{quote}{_to_data_uri(data, _guess_mime(Path(rel)))}{quote}"

    html = _IMG_SRC_RE.sub(_replace_media, html)

    # 4. Inline local url(...) references inside inline <style> blocks
    def _replace_inline_style(match: re.Match[str]) -> str:
        nonlocal local_count
        style_open, body, style_close = match.group(1), match.group(2), match.group(3)
        new_body, cnt = _inline_local_css_urls(
            body,
            root,
            root,
            warnings,
            allow_secrets=allow_secrets,
            source_space=source_space,
            spaces_registry=spaces_registry,
        )
        local_count += cnt
        return f"{style_open}{new_body}{style_close}"

    html = re.sub(
        r"(<style\b[^>]*>)(.*?)(</style>)",
        _replace_inline_style,
        html,
        flags=re.IGNORECASE | re.DOTALL,
    )

    # 5. Inject sandbox localStorage/sessionStorage & link compatibility shim
    if 'data-syke-shim="1"' not in html:
        if _HEAD_OPEN_RE.search(html):
            html = _HEAD_OPEN_RE.sub(r"\1\n" + SANDBOX_COMPAT_SHIM, html, count=1)
        else:
            html = SANDBOX_COMPAT_SHIM + "\n" + html

    # 6. Post-bundle secret-content scan (blocks prompt-injected credential laundering)
    if not allow_secrets:
        leaked = scan_text_for_secrets(html)
        if leaked:
            raise SecretLeakError(leaked)

    encoded_size = len(html.encode("utf-8"))
    if encoded_size > max_bytes:
        raise SafeReadError(
            f"Bundled HTML exceeds limit ({encoded_size:,} bytes > {max_bytes:,} bytes)"
        )

    resolved_title = (title or "").strip()
    if not resolved_title:
        m = _TITLE_RE.search(html)
        if m:
            resolved_title = re.sub(r"\s+", " ", m.group(1)).strip()
    if not resolved_title:
        resolved_title = entry.stem

    return BundleResult(
        html=html,
        title=resolved_title,
        source_path=resolved_entry,
        bundled_bytes=encoded_size,
        inlined_local_assets=local_count,
        inlined_external_fonts=font_count,
        warnings=tuple(warnings),
        local_only=source_local_only,
        space_id=source_space.id if source_space is not None else None,
    )
