"""Offline checks for ingredient identity matching (plan §8, W5).

Covers the nasty pairs:
- normalization (NFKD, punctuation, generic tokens, '&')
- exact and alias matches
- token-subset over provenance words only ("citra" matches "citra (us)";
  "chocolate" NEVER matches "chocolate rye", "munich" never "munich dark")
- difflib >= 0.88 with a distinctive token shared
- kind isolation and unmatched -> None (never a guess)

Run: .venv\\Scripts\\python.exe tests\\test_ingredient_matching.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from personal import matching  # noqa: E402


def item(name: str) -> dict:
    return {"id": f"inv_{name.replace(' ', '_').lower()}", "name": name}


def test_normalize_name() -> None:
    assert matching.normalize_name("Citra") == "citra"
    assert matching.normalize_name("Citra (US)") == "citra us"
    assert matching.normalize_name("Citra Pellet T90") == "citra t90"
    assert matching.normalize_name("Pale Malt / 2-Row") == "pale 2 row"
    assert matching.normalize_name("Malt, Munich (Dark)") == "munich dark"
    assert matching.normalize_name("Wheat & Barley Malt") == "wheat and barley"
    assert matching.normalize_name("  HOP  ") == ""  # generic token only
    assert matching.normalize_name("") == ""
    assert matching.normalize_name(None) == ""
    # accented characters fold (NFKD): "Sāaz" style edge
    assert matching.normalize_name("Saaz\u00ad") == "saaz"  # soft hyphen dropped


def test_exact_and_alias_matches() -> None:
    items = [item("Citra (US)"), item("Cascade")]
    assert matching.match_item("hops", "Citra", items)["name"] == "Citra (US)"
    assert matching.match_item("hops", "citra us", items)["name"] == "Citra (US)"
    assert matching.match_item("hops", "CITRA (US)", items)["name"] == "Citra (US)"

    # alias: "citra pellet t90" -> "citra us" (learned/confirmed earlier)
    aliases = {matching.normalize_name("Citra Pellet T90"):
               matching.normalize_name("Citra (US)")}
    matched = matching.match_item("hops", "Citra Pellet T90", items, aliases)
    assert matched["name"] == "Citra (US)"

    # a stale alias pointing at nothing matches nothing
    stale = {"ghost": "no-such-canonical"}
    assert matching.match_item("hops", "ghost", items, stale) is None


def test_token_subset_only_over_provenance() -> None:
    items = [item("Citra (US)"), item("Chocolate Rye"), item("Munich Dark")]
    # provenance extras are safe subset matches
    assert matching.match_item("hops", "Citra", items)["name"] == "Citra (US)"
    assert matching.match_item("malt", "Citra US", [
        item("Citra (US)")])["name"] == "Citra (US)"
    # distinctive modifier extras are conflicts, never matches
    assert matching.match_item("malt", "Chocolate", items) is None
    assert matching.match_item("malt", "Munich", items) is None
    # and the reverse direction: a narrower item never matches a wider ask
    assert matching.match_item("malt", "Chocolate Rye Malt", [
        item("Chocolate")]) is None


def test_difflib_with_distinctive_token() -> None:
    # char-level variant ("T-90" vs "T90") with a distinctive token shared:
    # ratio ~0.96 >= 0.88 AND {citra, us} in common -> match
    assert matching.match_item("hops", "Citra US T-90", [
        item("Citra (US) T90")])["name"] == "Citra (US) T90"
    # same tokens in another word order match too
    assert matching.match_item("hops", "US Citra", [
        item("Citra (US)")])["name"] == "Citra (US)"
    # no distinctive token in common -> never a difflib match
    assert matching.match_item("hops", "Hallertau", [item("Saaz")]) is None


def test_kind_isolation_and_unmatched() -> None:
    # kind isolation is the caller passing same-kind items; match_item
    # keys aliases by kind only
    assert matching.match_item("malt", "Citra", [item("Citra (US)")]) is not None
    assert matching.match_item("hops", "Totally Unknown Hop", [
        item("Citra (US)"), item("Saaz")]) is None
    assert matching.match_item("hops", "Citra", []) is None
    assert matching.match_item("hops", "", [item("Citra (US)")]) is None


def main() -> None:
    test_normalize_name()
    print("PASS: normalization (NFKD, punctuation, generic tokens, '&')")
    test_exact_and_alias_matches()
    print("PASS: exact + alias matches; stale alias matches nothing")
    test_token_subset_only_over_provenance()
    print("PASS: token-subset only over provenance words; chocolate/rye, munich/dark rejected")
    test_difflib_with_distinctive_token()
    print("PASS: difflib needs >= 0.88 AND a distinctive token in common")
    test_kind_isolation_and_unmatched()
    print("PASS: unmatched returns None (never a guess); empty inputs")


if __name__ == "__main__":
    main()
