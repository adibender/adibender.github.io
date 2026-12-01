#!/usr/bin/env python3
"""Build scripts/pub_links.json: a map from publication title to its real URL.

Sources, in order of trust:
  1. Zotero, library "AB (private)", collection "my publications" (DOI, else url)
  2. the local bib files (CV bib, group-website bib)
  3. a fuzzy match against 1 and 2, for titles Google Scholar truncated or recased
  4. Crossref title search, accepted only on an exact normalized-title match

Entries written by hand into pub_links.json survive a rerun unless Zotero knows
the same title.

The publications page generator (check_scholar.py) reads the resulting JSON and
links each title to the real article instead of a Google Scholar search. Titles
that stay unmatched keep the Scholar-search fallback.

Run manually after adding papers to Zotero:  python3 scripts/build_pub_links.py
"""
import difflib
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
LINKS_PATH = SCRIPT_DIR / "pub_links.json"
PUBS_PAGE = SCRIPT_DIR.parent / "publications.qmd"
ZOTERO_SCRIPTS = Path.home() / "Dropbox/ssot/scripts"
BIB_FILES = [
    Path.home() / "Dropbox/Apps/Overleaf/CV/shared/my_publications.bib",
    Path.home() / "Dropbox/GitHub/compstatag/website/_bibliography/bender.bib",
]
# Below this similarity a fuzzy hit is not trustworthy enough to publish.
FUZZY_CUTOFF = 0.92
# Generic client name on purpose: no personal data in outgoing requests.
USER_AGENT = "publication-link-builder/1.0"


def norm(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", title.lower())


def doi_url(doi: str) -> str:
    """Zotero and bib DOI fields sometimes already carry a full URL."""
    doi = doi.strip().rstrip(".")
    doi = re.sub(r"^(https?://)?(dx\.)?doi\.org/", "", doi, flags=re.I)
    doi = re.sub(r"^doi:\s*", "", doi, flags=re.I)
    return f"https://doi.org/{doi}" if doi else ""


def is_preprint(url: str) -> bool:
    return "arxiv" in url.lower() or "biorxiv" in url.lower() or "medrxiv" in url.lower()


def prefer(current: str, candidate: str) -> str:
    """Keep the version of record; a preprint never replaces a published DOI."""
    if not current:
        return candidate
    if is_preprint(current) and not is_preprint(candidate):
        return candidate
    return current


def from_zotero() -> dict:
    sys.path.insert(0, str(ZOTERO_SCRIPTS))
    from zotero_api import ZoteroClient

    client = ZoteroClient()
    items = client.get_items("AB (private)", collection="my publications", limit=200)
    links = {}
    for item in items:
        d = item.get("data", {})
        if d.get("itemType") in ("attachment", "note"):
            continue
        title = d.get("title", "").strip()
        if not title:
            continue
        doi = (d.get("DOI") or "").strip()
        url = (d.get("url") or "").strip()
        target = doi_url(doi) if doi else url
        if target:
            links[title] = prefer(links.get(title, ""), target)
    return links


def from_bibs() -> dict:
    """title -> url, from the bib files that already carry DOIs."""
    out = {}
    for path in BIB_FILES:
        if not path.exists():
            print(f"  bib not found: {path}")
            continue
        text = path.read_text(errors="ignore")
        for entry in re.finditer(r"@\w+\{[^,]+,(.*?)\n\}", text, re.S):
            body = entry.group(1)

            def field(name):
                m = re.search(rf"\b{name}\s*=\s*[{{\"](.+?)[}}\"],?\s*\n", body, re.S | re.I)
                return re.sub(r"[{}\s]+", " ", m.group(1)).strip() if m else ""

            title, doi, url = field("title"), field("doi"), field("url")
            target = doi_url(doi) if doi else url
            # some bib entries carry HTML instead of a bare URL
            if title and target.startswith("http") and " " not in target:
                out[title] = prefer(out.get(title, ""), target)
    return out


def fuzzy_lookup(title: str, candidates: dict) -> str | None:
    """Scholar truncates and recases titles; match those back to a known entry."""
    best, best_ratio = None, 0.0
    for cand, target in candidates.items():
        ratio = difflib.SequenceMatcher(None, norm(title), norm(cand)).ratio()
        if ratio > best_ratio:
            best, best_ratio = target, ratio
    return best if best_ratio >= FUZZY_CUTOFF else None


def crossref_lookup(title: str) -> str | None:
    """Return a DOI URL only when Crossref's best hit has the very same title."""
    q = urllib.parse.urlencode({"query.bibliographic": title, "rows": 3})
    req = urllib.request.Request(
        f"https://api.crossref.org/works?{q}", headers={"User-Agent": USER_AGENT}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.load(resp)
    except Exception as exc:  # network hiccup, rate limit, ...
        print(f"    crossref failed: {exc}")
        return None
    for item in data.get("message", {}).get("items", []):
        for cand in item.get("title", []):
            if norm(cand) == norm(title):
                return f"https://doi.org/{item['DOI']}"
    return None


def titles_on_page() -> list:
    if not PUBS_PAGE.exists():
        return []
    return re.findall(r"^- \[(.+?)\]\(", PUBS_PAGE.read_text(), flags=re.M)


def main():
    zotero = from_zotero()
    print(f"Zotero: {len(zotero)} linkable items")
    bibs = from_bibs()
    print(f"Bib files: {len(bibs)} linkable entries")

    known = json.loads(LINKS_PATH.read_text()) if LINKS_PATH.exists() else {}
    links = dict(known)
    for source in (bibs, zotero):
        for title, target in source.items():
            key = norm(title)
            links[key] = target if key not in links else prefer(links[key], target)

    by_title = dict(bibs)
    for title, target in zotero.items():
        by_title.setdefault(title, target)

    missing = [t for t in titles_on_page() if norm(t) not in links]
    print(f"Still unlinked on the publications page: {len(missing)}")
    for title in missing:
        found = fuzzy_lookup(title, by_title)
        source = "fuzzy"
        if not found:
            found, source = crossref_lookup(title), "crossref"
            time.sleep(0.5)
        print(f"  {'OK ' if found else '-- '} [{source if found else 'none'}] {title[:60]}")
        if found:
            links[norm(title)] = found

    LINKS_PATH.write_text(json.dumps(links, indent=1, sort_keys=True) + "\n")
    print(f"\nWrote {LINKS_PATH} with {len(links)} entries")


if __name__ == "__main__":
    main()
