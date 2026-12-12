"""Offline tests for style-title pinning (rag.style_title_docs).

'Tell me about English IPA.' retrieved 8/8 recipe chunks — recipe style
lines ("Style: English IPA") crowd the BJCP style guideline out of top-k.
Style docs whose TITLE covers every content token of the query are now
pinned deterministically (same rule as style disambiguation, but over the
whole store). Run: .venv\\Scripts\\python.exe tests\\test_style_pins.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from langchain_core.documents import Document  # noqa: E402

import rag  # noqa: E402
from rag import (  # noqa: E402
    MAX_STYLE_PINS,
    import_style_doc,
    style_title_docs,
    tightest_style_doc,
)


def _dump(docs: list[Document]):
    documents = tuple(d.page_content for d in docs)
    metadatas = tuple(d.metadata for d in docs)
    return documents, metadatas


def _patch_store(monkey_docs: list[Document]) -> None:
    rag._store_dump.cache_clear()
    rag._style_title_index.cache_clear()
    original = rag._store_dump
    rag._store_dump = lambda: _dump(monkey_docs)  # type: ignore[assignment]
    rag._style_title_index.cache_clear()
    # rebuild the index lazily via the patched dump: clear the cached
    # function itself so the next call re-executes against the patched dump
    rag._style_title_index = rag.lru_cache(maxsize=1)(
        lambda: _build_index(monkey_docs)
    )


def _build_index(docs: list[Document]):
    entries = []
    for i, d in enumerate(docs):
        if d.metadata.get("type") not in rag.STYLE_TYPES:
            continue
        tokens = rag._tokens(d.metadata.get("title", ""))
        if tokens:
            entries.append((tokens, i))
    return tuple(entries)


def _restore_store() -> None:
    rag._store_dump = original_store_dump
    rag._style_title_index = original_style_index
    rag._style_title_index.cache_clear()


original_store_dump = rag._store_dump
original_style_index = rag._style_title_index


def _doc(source: str, title: str, type_: str = "style", content: str = "prose") -> Document:
    return Document(page_content=content, metadata={"source": source, "title": title, "type": type_})


FAKE_STORE = [
    _doc("recipes/old_world_india_pale_ale.xml", "Old World India Pale Ale (recipe)", type_="recipe"),
    _doc("recipes/atlantic_ipa_ale.xml", "Atlantic IPA (recipe)", type_="recipe"),
    _doc("bjcp/bjcp/11c-english-ipa.md", "11C. English IPA", type_="bjcp_style"),
    _doc("ba/styles/english-style-india-pale-ale.md", "English-Style India Pale Ale", type_="style"),
    _doc("whitelabs/ingredients/yeast-wlp009-english-ale.md", "WLP009 English Ale Yeast", type_="yeast"),
]


def test_english_ipa_pins_bjcp_style():
    _patch_store(FAKE_STORE)
    try:
        pinned = style_title_docs("Tell me about English IPA.")
        sources = [d.metadata["source"] for d in pinned]
        assert sources == ["bjcp/bjcp/11c-english-ipa.md"], sources
    finally:
        _restore_store()


def test_partial_token_match_does_not_pin():
    # 'hops'/'yeast' questions must not pin a style doc whose title lacks
    # the token — every question token must be covered by the title
    _patch_store(FAKE_STORE)
    try:
        assert style_title_docs("Which yeasts might be good for English IPA?") == []
        assert style_title_docs("What hops are typical in English IPA?") == []
    finally:
        _restore_store()


def test_multi_guideline_styles_all_pin():
    # 'American Light Lager' matches both guidelines -> both pinned, in
    # store order, so the deterministic disambiguation reply fires
    store = FAKE_STORE + [
        _doc("bjcp/bjcp/1a-american-light-lager.md", "1A American Light Lager", type_="bjcp_style"),
        _doc("ba/styles/contemporary-american-style-light-lager.md",
             "Contemporary American-Style Light Lager", type_="style"),
    ]
    _patch_store(store)
    try:
        pinned = style_title_docs("Tell me about American Light Lager.")
        sources = [d.metadata["source"] for d in pinned]
        assert sources == [
            "bjcp/bjcp/1a-american-light-lager.md",
            "ba/styles/contemporary-american-style-light-lager.md",
        ], sources
    finally:
        _restore_store()


def test_generic_token_pins_capped():
    store = [
        _doc(f"ba/styles/saison-{i}.md", f"BA Saison Variant {i}", type_="style")
        for i in range(10)
    ]
    _patch_store(store)
    try:
        pinned = style_title_docs("Tell me about Saison.")
        assert len(pinned) == MAX_STYLE_PINS
    finally:
        _restore_store()


def test_no_style_tokens_no_pins():
    _patch_store(FAKE_STORE)
    try:
        # stopwords and part codes produce no style-title pins
        assert style_title_docs("What is the attenuation of WLP029?") == []
        assert style_title_docs("the the") == []
    finally:
        _restore_store()


# --- import style pin (tightest single doc) ---------------------------------

LAGER_STORE = [
    _doc("ba/styles/american-style-amber-lager.md", "American-Style Amber Lager", type_="style"),
    _doc("ba/styles/american-style-dark-lager.md", "American-Style Dark Lager", type_="style"),
    _doc("ba/styles/american-style-india-pale-lager.md", "American-Style India Pale Lager", type_="style"),
    _doc("ba/styles/american-style-lager.md", "American-Style Lager", type_="style"),
    _doc("ba/styles/american-style-light-lager.md", "American-Style Light Lager", type_="style"),
    _doc("bjcp/bjcp/1a-american-light-lager.md", "1A American Light Lager", type_="bjcp_style"),
    _doc("bjcp/bjcp/1b-american-lager.md", "1B American Lager", type_="bjcp_style"),
    _doc("ba/styles/contemporary-american-style-light-lager.md",
         "Contemporary American-Style Light Lager", type_="style"),
]


def test_import_pin_picks_tightest_match():
    # "American Lager" covers every * Lager title that contains both words,
    # but only the actual American Lager guidelines have ZERO extra tokens —
    # Amber/Dark/India Pale/Light must never win.
    _patch_store(LAGER_STORE)
    try:
        doc = tightest_style_doc("American Lager")
        assert doc.metadata["source"] in (
            "ba/styles/american-style-lager.md",
            "bjcp/bjcp/1b-american-lager.md",
        ), doc.metadata
        assert doc.metadata["source"] == "ba/styles/american-style-lager.md"
    finally:
        _restore_store()


def test_import_pin_light_lager():
    _patch_store(LAGER_STORE)
    try:
        doc = tightest_style_doc("Light American Lager")
        assert doc.metadata["source"] in (
            "ba/styles/american-style-light-lager.md",
            "bjcp/bjcp/1a-american-light-lager.md",
        ), doc.metadata
    finally:
        _restore_store()


def test_import_pin_lite_normalization():
    # US recipe names say "Lite", guideline titles say "Light"
    _patch_store(LAGER_STORE)
    try:
        doc = tightest_style_doc("Lite American Lager")
        assert doc.metadata["title"].lower().find("light") >= 0, doc.metadata
    finally:
        _restore_store()


def test_import_pin_scope_filter():
    _patch_store(LAGER_STORE)
    try:
        assert tightest_style_doc("American Lager", types=["recipe"]) is None
        doc = tightest_style_doc("American Lager", types=["style"])
        assert doc.metadata["type"] == "style"
    finally:
        _restore_store()


def test_import_pin_no_match_returns_none():
    _patch_store(LAGER_STORE)
    try:
        # brand words no title contains -> no match, no pin (never a guess)
        assert tightest_style_doc("Just Brand Name Amber Thing") is None
        assert tightest_style_doc("the the") is None
        assert tightest_style_doc("") is None
    finally:
        _restore_store()


def test_import_pin_candidate_windows():
    _patch_store(LAGER_STORE)
    try:
        # style field first; the full name fails on the brand word, the
        # trailing window matches the Light Lager guideline
        candidates = ["American Lager", "Just Lite American Lager",
                      "Lite American Lager"]
        doc = import_style_doc(candidates)
        assert doc.metadata["source"] == "ba/styles/american-style-lager.md"

        doc = import_style_doc(candidates[1:])
        assert doc.metadata["source"] == "ba/styles/american-style-light-lager.md"

        assert import_style_doc([]) is None
    finally:
        _restore_store()


# --- guideline preference ("from BJCP") --------------------------------------

def test_guideline_preference_parsing():
    assert tightest_style_doc is not None  # sanity import
    assert rag.style_guideline_preference(
        "Change the style to American Light Lager from BJCP") == "BJCP"
    assert rag.style_guideline_preference("Use the BA guideline instead") == "BA"
    assert rag.style_guideline_preference("Change the style to Light Lager") is None
    assert rag.style_guideline_preference("") is None
    # not a standalone word
    assert rag.style_guideline_preference("change to amber") is None


def test_import_pin_prefers_requested_guideline():
    # BA "American-Style Light Lager" is the tightest match overall, but an
    # explicit BJCP request must pin the BJCP doc
    _patch_store(LAGER_STORE)
    try:
        doc = tightest_style_doc("American Light Lager", guideline="BJCP")
        assert doc.metadata["source"] == "bjcp/bjcp/1a-american-light-lager.md"
        # same without a preference: overall tightest (BA) still wins
        doc = tightest_style_doc("American Light Lager")
        assert doc.metadata["source"] == "ba/styles/american-style-light-lager.md"
    finally:
        _restore_store()


def test_import_pin_style_text_with_guideline_suffix():
    # "American Light Lager (BJCP)" as a style VALUE: the guideline name is
    # dropped from the tokens so the title rule still matches
    _patch_store(LAGER_STORE)
    try:
        doc = tightest_style_doc("American Light Lager (BJCP)", guideline="BJCP")
        assert doc.metadata["source"] == "bjcp/bjcp/1a-american-light-lager.md"
        doc = tightest_style_doc("American Light Lager (BJCP)")
        assert doc is not None  # matches (BA wins unfiltered), never None
    finally:
        _restore_store()


def test_import_pin_guideline_fallback():
    # The requested guideline has no such style -> fall back to the overall
    # tightest doc instead of pinning nothing
    _patch_store(LAGER_STORE)
    try:
        doc = tightest_style_doc("Contemporary Light Lager", guideline="BJCP")
        assert doc.metadata["source"] == (
            "ba/styles/contemporary-american-style-light-lager.md")
    finally:
        _restore_store()


def main() -> None:
    test_english_ipa_pins_bjcp_style()
    print("PASS: 'English IPA' question pins the BJCP style doc")
    test_partial_token_match_does_not_pin()
    print("PASS: partial token coverage never pins (yeast/hops questions)")
    test_multi_guideline_styles_all_pin()
    print("PASS: multi-guideline matches pin both docs (disambiguation fires)")
    test_generic_token_pins_capped()
    print("PASS: generic token pins capped at MAX_STYLE_PINS")
    test_no_style_tokens_no_pins()
    print("PASS: no style tokens -> no pins")
    test_import_pin_picks_tightest_match()
    print("PASS: import pin picks the tightest American Lager guideline")
    test_import_pin_light_lager()
    print("PASS: import pin matches Light American Lager titles")
    test_import_pin_lite_normalization()
    print("PASS: 'Lite' normalizes to 'Light' for the import pin")
    test_import_pin_scope_filter()
    print("PASS: import pin respects the type scope filter")
    test_import_pin_no_match_returns_none()
    print("PASS: no title coverage -> no import pin (never a guess)")
    test_import_pin_candidate_windows()
    print("PASS: import pin tries candidates in priority order")
    test_guideline_preference_parsing()
    print("PASS: style_guideline_preference parses explicit BJCP/BA mentions")
    test_import_pin_prefers_requested_guideline()
    print("PASS: explicit BJCP request pins the BJCP doc over the tighter BA doc")
    test_import_pin_style_text_with_guideline_suffix()
    print("PASS: '(BJCP)' suffix in the style value still matches a guideline")
    test_import_pin_guideline_fallback()
    print("PASS: requested guideline without the style falls back to tightest")
    print("ALL 16 PASSED")


if __name__ == "__main__":
    main()
