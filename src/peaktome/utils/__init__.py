from .clipboard import read_clipboard_text
from .log import redact_secrets
from .notify import send_desktop_notification
from .paths import (
    ensure_within_dir,
    platform_scoped_dir,
    safe_identity_stem,
    safe_legacy_flat_path,
    safe_platform_segment,
)
from .share_url import (
    canonicalize_url_key,
    extract_supported_urls,
    extract_video_identity_hint,
    match_supported_platform,
)

__all__ = [
    "redact_secrets",
    "read_clipboard_text",
    "send_desktop_notification",
    "match_supported_platform",
    "extract_supported_urls",
    "extract_video_identity_hint",
    "canonicalize_url_key",
    "ensure_within_dir",
    "platform_scoped_dir",
    "safe_identity_stem",
    "safe_legacy_flat_path",
    "safe_platform_segment",
]
