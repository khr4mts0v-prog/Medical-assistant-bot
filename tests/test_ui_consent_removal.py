"""Stage 0.1.4: focused UI copy tests for consent-language removal.

Asserts that user-facing UI surfaces no longer contain consent/permission wording
and that the demo banner describes the factual data flow (mandatory local
de-identification) without mentioning consent.
"""
import re
from pathlib import Path


def test_demo_banner_describes_deidentification_without_consent():
    source = Path(__file__).resolve().parent.parent / "webapp.py"
    text = source.read_text(encoding="utf-8")
    # Find the demo banner line in the home page handler.
    banner_match = re.search(r"b\.append\('<div class=\"notice-warning\">.*?</div>'\)", text)
    assert banner_match, "demo banner not found in webapp.py"
    banner = banner_match.group(0)
    lowered = banner.lower()
    assert "согласи" not in lowered, "demo banner must not mention consent"
    assert "разрешаю" not in lowered, "demo banner must not contain permission granting language"
    assert "де-идентификац" in lowered or "деидентификац" in lowered, (
        "demo banner must describe mandatory local de-identification"
    )
    assert "ocr" in lowered or "локально" in lowered, (
        "demo banner must state that OCR is local"
    )


def test_frontend_source_has_no_user_facing_consent_language():
    frontend = Path(__file__).resolve().parent.parent / "frontend" / "src" / "main.tsx"
    text = frontend.read_text(encoding="utf-8")
    lowered = text.lower()
    # User-facing consent strings must not appear.
    assert "разрешаю отправить" not in lowered
    assert "явного согласия" not in lowered
    assert "после явного согласия" not in lowered
    assert "consent" not in lowered
    assert "needs_consent" not in lowered
    assert "ai-consent" not in lowered
    # The factual data-flow description must be present.
    assert "де-идентификац" in lowered or "деидентификац" in lowered


def test_frontend_upload_forms_do_not_send_consent_field():
    frontend = Path(__file__).resolve().parent.parent / "frontend" / "src" / "main.tsx"
    text = frontend.read_text(encoding="utf-8")
    assert "ai_consent" not in text.lower()
    assert 'name="ai_consent"' not in text.lower()
    assert "consent" not in text.lower()


if __name__ == "__main__":
    import unittest
    unittest.main()