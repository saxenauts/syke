"""In-place HTML artifact reading, bundling, and saved-page metadata."""

from syke.pages.bundle import BundleResult, bundle_html_file
from syke.pages.safe_reader import (
    SafeReadError,
    SecretLeakError,
    safe_read_under_root,
    scan_text_for_secrets,
    validate_external_url_no_ssrf,
)

__all__ = [
    "BundleResult",
    "SafeReadError",
    "SecretLeakError",
    "bundle_html_file",
    "safe_read_under_root",
    "scan_text_for_secrets",
    "validate_external_url_no_ssrf",
]
