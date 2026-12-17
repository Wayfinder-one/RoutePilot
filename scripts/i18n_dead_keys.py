"""Find i18n keys that no console page references (dead dictionary entries).

Two scopes are scanned, both with the same rules:

* the **shared dictionary** in ``router/console/i18n.js`` (all pages read it);
* the **page-local** dictionaries registered through ``registerI18n`` in
  ``logs.js`` / ``decisions.js`` / ``jev-list-view.js`` / ``jev-detail-view.js`` /
  ``routing/i18n-extra.js``.
  Each page-local key is checked against its own page sources only (the dict
  block itself is excluded so an entry cannot "reference" itself).

The console dictionary is a plain object literal; a key that no page reads is
dead weight (and a lie: it looks like a translated string but nothing shows
it). This script lists the unused keys so they can be deleted.

Dynamic references are honoured two ways:

* ``t('prefix' + expr)`` / ``data-i18n="prefix${expr}"`` — every key below the
  literal prefix counts as referenced.
* ``data-i18n="${expr}"`` — the whole attribute value is dynamic, so the
  literal prefix is empty. An empty prefix must NOT be used as a
  ``startswith`` prefix: it matches every key and would make this checker
  vacuously green (the historical bug). It is a full wildcard instead: it
  cannot prove a key dead, but it also cannot prove it live. Keys without any
  static reference are therefore reported as **unverified candidates** that
  need triage (delete them, or teach the script the explicit dynamic pattern),
  never silently counted as used.

Usage:  python scripts/i18n_dead_keys.py [--list]
Exit code 1 when dead keys or unverified candidates exist (usable as a CI lint).
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

CONSOLE = Path(__file__).resolve().parent.parent / "router" / "console"

#: t('key') / tf('key') with a literal key.
LITERAL = re.compile(r"\b(?:t|tf)\(\s*'([^']+)'")
#: t('prefix' + x) — every key below the prefix counts as used.
DYNAMIC = re.compile(r"\b(?:t|tf)\(\s*'([^']*)'\s*\+")
#: data-i18n="key" / data-i18n-aria="key" in the HTML pages.
ATTR = re.compile(r"data-i18n(?:-aria)?=\"([^\"]+)\"")
#: data-i18n="prefix${expr}" template literals (nav.js builds the nav this way).
#: The captured literal prefix may be empty (``data-i18n="${item.label}"``):
#: the whole value is dynamic → full wildcard, handled separately below.
ATTR_DYNAMIC = re.compile(r'data-i18n(?:-aria)?="([^"$]*)\$\{')


#: One dictionary entry: 'key': value. The key sits at the start of a line
#: (after the indentation) or right after a comma — a value that happens to
#: contain a colon is not a key.
ENTRY = re.compile(r"(?:^|[,{])\s*'([^']+)'\s*:", re.MULTILINE)

#: Page-local dictionaries added through ``registerI18n({zh, en})``:
#: (file relative to the console dir, dict name, page sources that may read it).
#: A directory entry expands to its ``*.js`` files. The shared-dictionary scan
#: never sees these keys, so they need the same dead/prefix/wildcard logic
#: against their own page.
PAGE_DICTS = (
    ("logs.js", "LOGS_I18N", ("logs.js", "logs.html")),
    ("decisions.js", "MESSAGES", ("decisions.js", "decisions.html")),
    ("jev-list-view.js", "LIST_I18N",
     ("jev-list-view.js", "jev-list.js", "jev.html")),
    ("jev-detail-view.js", "DETAIL_I18N",
     ("jev-detail-view.js", "jev-detail.js", "jev-detail.html")),
    ("routing/i18n-extra.js", "CANVAS_I18N", ("routing", "routing.html")),
)


def dictionary_keys() -> list[str]:
    """Every key of the zh dictionary (the en one mirrors it)."""
    text = (CONSOLE / "i18n.js").read_text(encoding="utf-8")
    zh = text.split("  zh: {", 1)[1].split("\n  },\n  en: {", 1)[0]
    return ENTRY.findall(zh)


def page_sources() -> str:
    parts = []
    paths = (list(CONSOLE.glob("*.js")) + list(CONSOLE.glob("*.html")) +
             list(CONSOLE.glob("routing/*.js")))
    for path in sorted(paths):
        if path.name == "i18n.js":
            continue
        parts.append(path.read_text(encoding="utf-8"))
    return "\n".join(parts)


def _classify(keys: list[str], source: str) -> tuple[list[str], list[str], int]:
    """Keys with no static reference in ``source`` + the dynamic prefixes seen.

    Returns ``(candidates, prefixes, wildcards)``: when a full wildcard exists
    the caller must treat ``candidates`` as unverified instead of dead.
    """
    captured = DYNAMIC.findall(source) + ATTR_DYNAMIC.findall(source)
    prefixes = sorted({prefix for prefix in captured if prefix})
    wildcards = sum(1 for prefix in captured if not prefix)
    candidates = []
    for key in keys:
        if f"'{key}'" in source or f'"{key}"' in source:
            continue
        if any(key.startswith(prefix) for prefix in prefixes):
            continue
        candidates.append(key)
    return candidates, prefixes, wildcards


def dead_keys() -> tuple[list[str], list[str], list[str], int]:
    """Shared-dictionary keys that no page mentions, and the dynamics behind that.

    A key counts as used when its literal appears anywhere in the page
    sources — not only in a ``t('key')`` call: keys are also passed around as
    plain strings (``['ov.total', value]`` -> ``t(k)``). Being generous here
    only keeps a few extra keys; being strict would delete live strings.

    Returns ``(dead, unverified, prefixes, wildcards)``:

    * ``dead`` — no static reference and no full wildcard in the sources:
      safe to delete.
    * ``unverified`` — no static reference, but a full wildcard
      (``data-i18n="${expr}"``) exists, so it could still be rendered
      dynamically. Triage required before calling the gate green.
    * ``prefixes`` — the non-empty dynamic prefixes that were honoured.
    * ``wildcards`` — how many dynamic attributes had an empty prefix.
    """
    candidates, prefixes, wildcards = _classify(dictionary_keys(), page_sources())
    if wildcards:
        return [], candidates, prefixes, wildcards
    return candidates, [], prefixes, 0


def _page_files(entries: tuple[str, ...]) -> list[Path]:
    files = []
    for entry in entries:
        target = CONSOLE / entry
        if target.is_dir():
            files.extend(sorted(target.glob("*.js")))
        else:
            files.append(target)
    return files


def _page_dictionary_keys(relative: str, name: str) -> list[str]:
    """Every zh key of one page-local ``registerI18n`` dictionary."""
    text = (CONSOLE / relative).read_text(encoding="utf-8")
    start = text.find(f"const {name} = {{")
    if start < 0:
        raise SystemExit(f"i18n_dead_keys: {name} not found in {relative}")
    zh_start = text.find("\n  zh: {", start)
    if zh_start < 0:
        raise SystemExit(f"i18n_dead_keys: {name}.zh not found in {relative}")
    zh_start += len("\n  zh: {")
    zh_end = text.find("\n  },\n  en: {", zh_start)
    if zh_end < 0:
        zh_end = text.find("\n};", zh_start)
    return ENTRY.findall(text[zh_start:zh_end])


def _page_source_without_dictionary(entries: tuple[str, ...],
                                    relative: str, name: str) -> str:
    """Page sources with the dict block removed (an entry must not self-match)."""
    parts = []
    for path in _page_files(entries):
        text = path.read_text(encoding="utf-8")
        if path == CONSOLE / relative:
            start = text.find(f"const {name} = {{")
            if start >= 0:
                # 只去掉字典对象本身：有的页把 registerI18n 调用放在文件末尾，
                # 去掉到调用处会连页面自己的引用代码一起吞掉（假 dead）。
                end = text.find("\n};", start)
                text = text[:start] + text[end + 3:]
        parts.append(text)
    return "\n".join(parts)


def page_dead_keys() -> tuple[list[tuple[str, str]], list[tuple[str, str]], int]:
    """Page-local dictionaries that no page of their own references.

    Returns ``(dead, unverified, total)`` with ``(file, key)`` pairs. Same
    wildcard rule as the shared scan: a full wildcard downgrades every
    candidate of that dictionary to unverified instead of dead.
    """
    dead: list[tuple[str, str]] = []
    unverified: list[tuple[str, str]] = []
    total = 0
    for relative, name, entries in PAGE_DICTS:
        keys = _page_dictionary_keys(relative, name)
        total += len(keys)
        source = _page_source_without_dictionary(entries, relative, name)
        candidates, _prefixes, wildcards = _classify(keys, source)
        if wildcards:
            unverified.extend((relative, key) for key in candidates)
        else:
            dead.extend((relative, key) for key in candidates)
    return dead, unverified, total


def _print_keys(pairs: list[tuple[str, str]]) -> None:
    for relative, key in pairs:
        print(f"  {relative}: {key}")


def main() -> int:
    dead, unverified, prefixes, wildcards = dead_keys()
    page_dead, page_unverified, page_total = page_dead_keys()
    total = len(dictionary_keys())
    print(f"i18n keys: {total}, dynamic prefixes: {len(prefixes)}, "
          f"dynamic wildcards: {wildcards}")
    print(f"page dictionaries: {len(PAGE_DICTS)} "
          f"({', '.join(relative for relative, _name, _entries in PAGE_DICTS)}), "
          f"page-local keys: {page_total}")
    if wildcards:
        print('note: data-i18n="${...}" has no static prefix (full wildcard): keys '
              "without a static reference are listed as unverified candidates and "
              "must be triaged (deleted or covered by an explicit dynamic pattern)")
    if "--list" in sys.argv:
        for key in dead:
            print(" ", key)
        if unverified:
            print("unverified candidates:")
            for key in unverified:
                print(" ", key)
        if page_dead:
            print("page-local dead keys:")
            _print_keys(page_dead)
        if page_unverified:
            print("page-local unverified candidates:")
            _print_keys(page_unverified)
    else:
        print(f"dead keys: {len(dead)}")
        print(f"unverified candidates: {len(unverified)}")
        print(f"page-local dead keys: {len(page_dead)}")
        print(f"page-local unverified candidates: {len(page_unverified)}")
    return 1 if dead or unverified or page_dead or page_unverified else 0


if __name__ == "__main__":
    raise SystemExit(main())
