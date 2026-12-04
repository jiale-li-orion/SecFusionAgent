from apps.application.queries.library import _classify_public_material


def test_unchanged_public_document_reuses_text_classification_without_caching_access():
    _classify_public_material.cache_clear()
    text = "A security review describes model evaluation and evidence from an independent study. "
    args = ("Model evaluation", "", None, text * 4, "https://example.org/report", True)
    try:
        first = _classify_public_material(*args)
        assert first is not None
        assert _classify_public_material(*args) == first
        assert _classify_public_material.cache_info().hits == 1
        _classify_public_material(*(*args[:3], text * 5, *args[4:]))
        assert _classify_public_material.cache_info().misses == 2
    finally:
        _classify_public_material.cache_clear()
