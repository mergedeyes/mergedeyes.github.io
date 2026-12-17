#!/usr/bin/env python3
"""
Generates a standalone HTML page under /projects for every project card in
index.html that has a "Repository" link pointing at GitHub. Each page gets:
  - the project title
  - its README, fetched pre-rendered as HTML via the GitHub API
  - its tags and license badge, copied from the card - except the
    language tags, which come straight from GitHub (see "Language tags"
    below)
  - a link back to the repository
  - a "Commit history" page listing every commit (title, short id, date,
    author), each card linking straight out to that commit on GitHub -
    generated for every project with a Repository link, unlike the
    source browser below which is opt-in
  - for opted-in projects (data-source-file="..." on the card), one or more
    syntax-highlighted source files with line numbers. The attribute is a
    comma-separated list; each entry is either a literal file path, a
    "dir/*" wildcard that expands recursively to every file under that
    directory, or a glob like "*.toml" (shell-style: * stays within one
    directory level, so that's the root's .toml files only). The page
    opens on the first literal entry, or on data-source-primary="path"
    if the card sets one. One file -> a single wide source page, same as before.
    Two or more files -> a file-tree sidebar plus one page per file.
    Markdown files (.md/.markdown) are the exception: they're shown
    rendered, the same way as the README, instead of as highlighted
    source - links between them stay inside the source browser.
    Code pages also get code navigation - linkable lines, and "go to
    definition"/"find references" on identifiers across the whole
    project - from a per-project symbol index (see code_nav.py) that
    code-nav.js loads in the browser.
  - the site's own navbar (extracted from index.html, not hand-copied,
    so it can never drift out of sync with the real one)

Change-skip caching (added 2026-08-30): re-fetching everything from GitHub
on every run (every push to main, the daily cron, manual dispatch) got
wasteful once commit history was added on top of the README/source-browser
fetches - most runs touch zero repos. .github/data/project-pages-cache.json
tracks, per project, the repo's last-seen `pushed_at` and (for the source
browser) each file's git blob sha. A project whose repo hasn't been pushed
to since the cache entry was written skips re-fetching its README, source
files, and commits entirely - the content is read back out of the already-
published page for that project instead (see extract_readme_html/
extract_highlighted/extract_commit_cards) rather than duplicated into the
cache file itself, so there's only ever one copy of the actual content.
Two things always still happen even when a repo is unchanged: the page is
still re-rendered (so an index.html-only edit - a retitled card, a changed
tag - is never missed just because the linked repo stayed quiet), and
individual source files are additionally checked file-by-file via blob sha
(so a big repo where one file changed doesn't force every file to be
re-fetched), and the commit history is extended incrementally - only
commits newer than the last known one are fetched, then prepended onto the
previously-rendered cards - instead of re-walking the whole history every
time. See fetch_commits_since()'s docstring for exactly how that degrades
if a repo's history is ever rewritten (force-push/rebase) or an API call
fails outright.

Language tags (added 2026-12-17): a card's tags used to be entirely
hand-written, so the language ones drifted - a repo picked up Svelte or
dropped Bash and the card never found out. Now a card has two kinds of
tag: <span class="tag tag--lang"> ones, owned by this script and
rewritten every run from GitHub's own language breakdown (the same one
shown in the repo's sidebar, see fetch_repo_languages), and plain
<span class="tag"> ones, which are hand-written and never touched -
that's where everything GitHub can't know goes: "Infrastructure",
"Docker", data formats like TOML/YAML (GitHub's breakdown leaves those
out on purpose). Unlike everything else above, this writes back into
index.html itself (see patch_card_languages), so the home page's cards
stay current too, not only the generated pages - the workflow commits
index.html along with projects/ for that. The languages are re-fetched on
every run instead of riding on the pushed_at cache: GitHub recomputes the
breakdown asynchronously after a push, so the first run after a push can
still see the old numbers, and caching those until the next push would
leave them stale for days on a quiet repo. One cheap call per repo; a
failed call just keeps the card's current language tags.

Run from the repository root (that's how the workflow invokes it):
    python .github/scripts/generate_project_pages.py

Reads GITHUB_TOKEN from the environment to authenticate API calls (raises
the rate limit well past what these repos need, and would be required for
private repos - not the case here, but no reason not to use it).
"""
import fnmatch
import hashlib
import json
import os
import posixpath
import re
from datetime import datetime
from html import escape as html_escape, unescape as html_unescape
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexer import bygroups, inherit, using
from pygments.lexers import HtmlLexer, TextLexer, TypeScriptLexer, get_lexer_for_filename
from pygments.style import Style
from pygments.util import ClassNotFound
from pygments.token import Comment, Keyword, Name, Operator, Punctuation, String, Text, Token

# Sits next to this file in .github/scripts/ - importable as-is, since
# Python puts the running script's own directory first on sys.path.
import code_nav

# NOTE: this file lives at .github/scripts/generate_project_pages.py, but
# it's invoked with the repo root as the working directory (see the
# workflow) - so SITE_ROOT must be Path.cwd(), NOT Path(__file__).parent
# (which would resolve to .github/scripts/ and never find index.html).
SITE_ROOT = Path.cwd()
INDEX_HTML = SITE_ROOT / "index.html"
PROJECTS_DIR = SITE_ROOT / "projects"
CACHE_PATH = SITE_ROOT / ".github" / "data" / "project-pages-cache.json"
# Bump whenever clean_readme_html's output changes shape, so READMEs reused
# out of already-published pages (see extract_readme_html) get re-fetched
# once and pick the change up, instead of waiting for each repo's next push.
# 2: headings keep their ids (in-page #anchor links work)
# 3: code blocks lose data-snippet-clipboard-copy-content
README_FORMAT = 3
# Same idea for markdown files in the source browser (rendered like the
# README, see fetch_source_html): blob-sha reuse alone would keep serving
# last build's output for every unchanged file forever, so a change to how
# markdown gets rendered needs this bump to reach them. Only markdown files
# are invalidated by it - the (far more numerous) highlighted code files
# keep being reused, so a bump doesn't re-fetch whole source trees.
# 1: rendered like the README (before that: highlighted as plain source)
# 2: links to repo files kept as blob URLs, made local by link_repo_files
MARKDOWN_FORMAT = 2
MARKDOWN_EXTENSIONS = (".md", ".markdown")
# And for highlighted code, per file extension: the version of how files
# with that extension get highlighted. A file is only reused from its
# published page if its extension's entry is the same as on the build that
# published it (recorded in the cache as "highlight_formats"), so a lexer
# change re-fetches exactly the files it affects - every .svelte file in
# every project, say - and nothing else. Extensions not listed are 0, so
# adding one here never re-fetches the others.
# .svelte 1: SvelteLexer (before: plain text - Pygments has no Svelte lexer)
HIGHLIGHT_FORMATS = {".svelte": 1}
# A language has to make up at least this share of a repo's code (by
# bytes, as GitHub counts it) to get a tag. Without a floor every repo
# collects a tail of incidental languages - a Dockerfile, an install
# script, the CSS of a tiny web UI - that are true but say nothing about
# what the project is written in. 2% keeps Klar's Shell (4%) and
# Terminaal's Fluent translations (5%) while dropping the sub-1% noise.
MIN_LANGUAGE_SHARE = 0.02

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
# GITHUB_SHA is set automatically by every GitHub Actions run (no wiring
# needed) - using it as a cache-busting query string on styles.css means
# every commit that touches it automatically forces browsers to refetch
# the new version, instead of relying on manual hard-refreshes.
ASSET_VERSION = os.environ.get("GITHUB_SHA", "")[:8] or "dev"

AUTH_HEADERS = {"X-GitHub-Api-Version": "2022-11-28"}
if GITHUB_TOKEN:
    AUTH_HEADERS["Authorization"] = f"Bearer {GITHUB_TOKEN}"

API_HEADERS_JSON = {**AUTH_HEADERS, "Accept": "application/vnd.github+json"}
API_HEADERS_HTML = {**AUTH_HEADERS, "Accept": "application/vnd.github.html+json"}
API_HEADERS_RAW = {**AUTH_HEADERS, "Accept": "application/vnd.github.raw+json"}


class ColortestStyle(Style):
    """Matches the site's own palette (see styles.css :root) instead of
    importing a generic Pygments theme: the dark terminal panel (--term-bg)
    with the brighter --term-* variants of the six colortest hues -
    keywords magenta, strings green, types/operators cyan, numbers yellow,
    functions/builtins blue, tags red. No new hues introduced.

    The formatter only emits CSS classes (no inline styles), so it's the
    static `.highlight .x` rules in styles.css that actually color the
    code; this class is the reference those rules were taken from. Change
    both together."""
    background_color = "#1F1D3A"  # --term-bg
    styles = {
        Token:                  "#B5B2CE",        # --term-dim (default)
        Comment:                "italic #8C89AA", # --term-muted
        Comment.Preproc:        "italic #8C89AA",
        Keyword:                "bold #DC9EFF",   # --term-magenta
        Keyword.Constant:       "#DC9EFF",
        Keyword.Declaration:    "bold #DC9EFF",
        Keyword.Type:           "bold #5FDCE8",   # --term-cyan
        Token.Literal.String:   "#6EE0A0",        # --term-green
        Token.Literal.String.Escape: "bold #6EE0A0",
        Token.Literal.Number:   "#FFD166",        # --term-yellow
        Name:                   "#ECEAF7",        # --term-text
        Name.Function:          "#8FB0FF",        # --term-blue
        Name.Class:             "bold #5FDCE8",
        Name.Builtin:           "#8FB0FF",
        Name.Decorator:         "#FFD166",
        Name.Attribute:         "#FFD166",
        Name.Tag:               "#FF8A7F",        # --term-red
        Operator:               "#5FDCE8",
        Operator.Word:          "bold #DC9EFF",
        Punctuation:            "#8C89AA",
    }


# ============================================================
# Build cache (see the module docstring above)
# ============================================================

def load_cache() -> dict:
    """Loads the per-project build cache. Missing/corrupt/unreadable file
    -> empty cache, which just means every project gets treated as
    changed on this run (same as the very first run ever) - never a hard
    failure."""
    if not CACHE_PATH.exists():
        return {}
    try:
        return json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        print(f"  ! Warning: could not read {CACHE_PATH.relative_to(SITE_ROOT)}, starting fresh (this run will re-fetch everything).")
        return {}


def save_cache(cache: dict):
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    CACHE_PATH.write_text(json.dumps(cache, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _extract_between(text: str, start_marker: str, end_marker: str):
    start = text.find(start_marker)
    if start == -1:
        return None
    start += len(start_marker)
    end = text.find(end_marker, start)
    if end == -1 or end < start:
        return None
    return text[start:end]


def extract_readme_html(path: Path):
    """Reads a previously generated <slug>.html back and pulls the inner
    HTML of its .readme-content div out verbatim (plain string slicing
    against the exact template markup, not a parse-and-reserialize round
    trip through BeautifulSoup, so a reused README's bytes come back
    identical to what's already published - a round trip risks subtle
    re-serialization differences, e.g. attribute quoting, that would show
    up as spurious no-op diffs every run). Returns None (falls back to a
    fresh API fetch) if the file doesn't exist or doesn't look like it
    was expected to - always safe, just costs an extra API call."""
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    return _extract_between(text, '<div class="readme-content">\n', '\n        </div>\n      </section>')


def extract_highlighted(path: Path):
    """Same idea as extract_readme_html, for a single source file's
    Pygments-highlighted block on a previously generated source page."""
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    head_idx = text.find('class="source-page__head">')
    if head_idx == -1:
        return None
    close_marker = "</div>\n        "
    close_idx = text.find(close_marker, head_idx)
    if close_idx == -1:
        return None
    content_start = close_idx + len(close_marker)
    end = text.find("\n      </section>", content_start)
    if end == -1 or end < content_start:
        return None
    return text[content_start:end]


def extract_commit_cards(path: Path):
    """Same idea again, for the rendered commit-card HTML on a previously
    generated <slug>-commits.html."""
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    return _extract_between(text, '<div class="cards commits-list">\n', '\n        </div>\n      </section>')


def parse_github_repo(url: str):
    """Returns (owner, repo) for a github.com repo URL, or None if the URL
    isn't a github.com repo link (e.g. a live-demo link, which we should
    just ignore)."""
    parsed = urlparse(url)
    if parsed.netloc not in ("github.com", "www.github.com"):
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 2:
        return None
    owner, repo = parts[0], parts[1]
    repo = re.sub(r"\.git$", "", repo)
    return owner, repo


def extract_projects(html: str):
    """Parses index.html and returns a list of project dicts, one per
    .card that has a Repository link. Cards without one are skipped
    entirely, per the brief ("every project card where there is a
    github repo link")."""
    soup = BeautifulSoup(html, "html.parser")
    projects = []

    for card in soup.select("#projects .cards > .card"):
        title_el = card.select_one(".card__title")
        title = title_el.get_text(strip=True) if title_el else None

        # Two kinds of tag (see "Language tags" in the module docstring):
        # .tag--lang ones are this script's own output from the last run -
        # read back only as the fallback for when GitHub can't be reached
        # this time - and everything else is hand-written and kept as is.
        languages = [t.get_text(strip=True) for t in card.select(".card__head .tag.tag--lang")]
        custom_tags = [t.get_text(strip=True) for t in card.select(".card__head .tag:not(.tag--lang)")]

        repo_url = None
        for a in card.select(".card__links a, .card__foot > a"):
            if a.get_text(strip=True).lower() == "repository":
                repo_url = a.get("href")
                break

        if not repo_url:
            continue  # no repo link on this card -> nothing to generate

        parsed = parse_github_repo(repo_url)
        if not parsed:
            print(f"  ! '{title}': Repository link isn't a github.com URL ({repo_url}), skipping")
            continue
        owner, repo = parsed

        license_el = card.select_one(".license-badge")
        license_text = license_el.get_text(strip=True) if license_el else None

        raw_source = card.get("data-source-file")
        source_entries = [e.strip() for e in raw_source.split(",") if e.strip()] if raw_source else []
        # data-source-primary="path": the file the source browser opens on
        # (the top-level <slug>-source.html). Without it that's simply the
        # first literal data-source-file entry, which is often not the file
        # worth landing on (a lockfile, a .desktop file) - and the entry
        # order is otherwise free to be whatever reads best. Implemented
        # by putting it in front as one more literal entry: the first
        # literal entry always comes first after expansion (see
        # expand_source_entries), duplicates are dropped, and it becomes
        # part of the cached source_entries, so changing it is noticed
        # like any other entry change. Only applied when the card has a
        # data-source-file at all - it picks among the source files, it
        # doesn't create a source browser of its own.
        primary = (card.get("data-source-primary") or "").strip()
        if primary and source_entries:
            source_entries = [primary] + source_entries

        projects.append({
            "title": title,
            "languages": languages,
            "custom_tags": custom_tags,
            "owner": owner,
            "repo": repo,
            "repo_url": repo_url,
            "license": license_text,
            "source_entries": source_entries,
        })

    return projects


def fetch_repo_meta(owner: str, repo: str):
    """Fetches the repo's pushed_at timestamp and default branch in one
    cheap call - pushed_at is the change-skip signal (see module
    docstring), default_branch feeds the Git Trees API (which, unlike the
    readme/contents endpoints, has no implicit 'use the default branch'
    behavior). Returns None on any failure; callers treat that the same
    as "definitely changed, fetch for real" since a cache can't be
    trusted to still be valid without a fresh pushed_at to compare."""
    url = f"https://api.github.com/repos/{owner}/{repo}"
    try:
        resp = requests.get(url, headers=API_HEADERS_JSON, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        return {"pushed_at": data.get("pushed_at"), "default_branch": data.get("default_branch")}
    except (requests.RequestException, ValueError):
        return None


def fetch_repo_languages(owner: str, repo: str):
    """Returns the repo's languages as GitHub counts them (the bar in the
    repo's sidebar, from github-linguist), biggest first, minus anything
    under MIN_LANGUAGE_SHARE. That's linguist's call on what counts, so
    its exclusions apply too: vendored and generated files don't count
    (a repo can steer that with linguist-* attributes in .gitattributes,
    which this site's own repo does), and neither do data formats like
    JSON/YAML/TOML - which is why those stay hand-written tags.
    Returns None on any failure, which callers treat as "keep the tags
    the card already has" - an API hiccup shouldn't strip every card."""
    url = f"https://api.github.com/repos/{owner}/{repo}/languages"
    try:
        resp = requests.get(url, headers=API_HEADERS_JSON, timeout=15)
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    total = sum(data.values())
    if not total:
        return []  # empty repo, or nothing linguist recognizes as code
    ranked = sorted(data.items(), key=lambda item: item[1], reverse=True)
    return [name for name, size in ranked if size / total >= MIN_LANGUAGE_SHARE]


def card_tags(project: dict) -> list:
    """The tags a card shows, as (name, is_language) pairs: GitHub's
    languages first (biggest first), then the hand-written tags in their
    written order. A hand-written tag that names one of the languages
    wins over the generated one (compared case-insensitively, so a
    hand-written "Typescript" counts) and stays where it was written -
    so a language can always be pinned in place or spelled differently by
    simply writing it as a normal tag, without this script fighting it.
    Used for both the index.html cards and the generated project pages,
    so the two always show the same list."""
    custom_lower = {t.lower() for t in project["custom_tags"]}
    tags = [(lang, True) for lang in project["languages"] if lang.lower() not in custom_lower]
    tags += [(t, False) for t in project["custom_tags"]]
    return tags


def render_tag(name: str, is_language: bool) -> str:
    cls = "tag tag--lang" if is_language else "tag"
    return f'<span class="{cls}">{html_escape(name, quote=False)}</span>'


# The #projects section of index.html, one card in it, a card's tag list,
# and one generated language tag in that list (with the line break and
# indentation in front of it, so removing it leaves no blank line). See
# patch_card_languages for why these are regexes and not BeautifulSoup.
PROJECTS_SECTION_RE = re.compile(r'<section\b[^>]*\bid="projects"[^>]*>.*?</section>', re.S)
CARD_RE = re.compile(r'<article\b[^>]*\bclass="card\b[^"]*"[^>]*>.*?</article>', re.S)
CARD_TAGS_RE = re.compile(r'(<div class="card__tags">)(.*?)(\s*</div>)', re.S)
LANG_TAG_RE = re.compile(r'\s*<span class="tag tag--lang">[^<]*</span>')
REPO_LINK_RE = re.compile(r'<a\b[^>]*\bhref="([^"]+)"[^>]*>\s*Repository\s*</a>', re.I)


def patch_card_languages(html: str, projects: list) -> str:
    """Rewrites the language tags of every card in index.html to match
    each project's current "languages", leaving everything else in the
    file byte-for-byte alone. Done with targeted regex edits instead of
    re-serializing a BeautifulSoup tree on purpose: index.html is
    hand-written and hand-formatted, and a parser round trip would
    reformat all of it (attribute quoting, whitespace, self-closing
    tags) - a noisy bot diff on every run, for a change of a few spans.
    update_visitor_count.py patches the footer counter the same way.

    Per card: every existing tag--lang span is dropped, the new ones go
    in at the top of the list at the same indentation as the others, and
    the hand-written tags stay as they are. A card is matched to its
    project by its Repository link, like extract_projects does; a card
    with no card__tags div is left alone rather than given one, since
    where it would go is a markup decision. Returns the html unchanged
    (same string) when nothing differs, so the caller can skip the write."""
    by_repo = {(p["owner"].lower(), p["repo"].lower()): p for p in projects}

    def patch_tags(match, project):
        opening, inner, closing = match.groups()
        inner = LANG_TAG_RE.sub("", inner)
        # Indent like the hand-written tags; with none left, one step
        # deeper than the closing </div>.
        indent_match = re.search(r"\n([ \t]*)<span", inner)
        indent = indent_match.group(1) if indent_match else closing.split("\n")[-1].replace("</div>", "") + "  "
        new_tags = "".join(
            f"\n{indent}{render_tag(name, True)}"
            for name, is_language in card_tags(project) if is_language
        )
        return opening + new_tags + inner + closing

    def patch_card(match):
        card = match.group(0)
        link = REPO_LINK_RE.search(card)
        parsed = parse_github_repo(html_unescape(link.group(1))) if link else None
        project = by_repo.get((parsed[0].lower(), parsed[1].lower())) if parsed else None
        if not project:
            return card
        return CARD_TAGS_RE.sub(lambda m: patch_tags(m, project), card, count=1)

    section = PROJECTS_SECTION_RE.search(html)
    if not section:
        return html
    patched_section = CARD_RE.sub(patch_card, section.group(0))
    if patched_section == section.group(0):
        return html
    return html[:section.start()] + patched_section + html[section.end():]


def fetch_readme_html(owner: str, repo: str, branch) -> str:
    """Fetches the repo's README already rendered to GitHub-flavored HTML
    (no local markdown parser needed at all). Returns a friendly fallback
    message on any failure (404, no README, rate limit, etc.) rather than
    raising, so one broken repo doesn't fail the whole run. branch is only
    used to resolve relative image/link paths (see clean_readme_html) -
    None falls back to HEAD, which raw.githubusercontent.com also
    understands."""
    url = f"https://api.github.com/repos/{owner}/{repo}/readme"
    try:
        resp = requests.get(url, headers=API_HEADERS_HTML, timeout=15)
    except requests.RequestException as e:
        return f"<p><em>Could not fetch README: {e}</em></p>"

    if resp.status_code == 404:
        return "<p><em>This repository doesn't have a README yet.</em></p>"
    if resp.status_code != 200:
        return f"<p><em>Could not fetch README (HTTP {resp.status_code}).</em></p>"

    return clean_readme_html(resp.text, owner, repo, branch or "HEAD")


def fetch_repo_file_tree(owner: str, repo: str, branch: str) -> dict:
    """Fetches the full recursive file listing (blobs only, no
    directories) of the given branch as a {path: blob_sha} dict - used
    both to resolve dir/* wildcards in data-source-file and, via the
    blob sha, to know which individual files actually changed since the
    last build (see the module docstring). branch is passed in rather
    than looked up here so a caller who already has it from
    fetch_repo_meta doesn't pay for it twice."""
    if not branch:
        return {}
    url = f"https://api.github.com/repos/{owner}/{repo}/git/trees/{branch}?recursive=1"
    try:
        resp = requests.get(url, headers=API_HEADERS_JSON, timeout=15)
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError):
        return {}
    if data.get("truncated"):
        print(f"  ! Warning: {owner}/{repo}'s file tree was truncated by GitHub's API "
              f"(repo too large) - a dir/* wildcard may be missing some files.")
    return {item["path"]: item.get("sha", "") for item in data.get("tree", []) if item.get("type") == "blob"}


# Bump whenever the rules for resolving data-source-file entries change
# (see expand_source_entries): an unchanged repo reuses last run's resolved
# file list without fetching the tree, so without this a rule change only
# reaches each repo on its next push - e.g. a "*.toml" entry that used to
# be taken as a literal file name would stay one. Costs one tree fetch per
# project, once.
# 2: shell-style globs ("*.toml") besides dir/*
SOURCE_ENTRIES_FORMAT = 2


def is_glob(entry: str) -> bool:
    return any(c in entry for c in "*?[")


def unmatched_source_entries(entries: list, file_tree: dict) -> list:
    """The data-source-file entries that resolve to nothing in file_tree -
    a literal path that isn't there (file renamed/moved) or a pattern
    matching zero files. Neither breaks the run, so without a warning a
    stale entry just sits there unnoticed (a literal one even publishes a
    "Could not fetch ... (HTTP 404)" page and re-fetches it every run)."""
    return [e for e in entries if not expand_source_entries([e], file_tree)
            or (not e.endswith("/*") and not is_glob(e) and e not in file_tree)]


def expand_source_entries(entries: list, file_tree: dict) -> list:
    """Resolves data-source-file entries into concrete file paths against
    an already-fetched {path: blob_sha} tree (see fetch_repo_file_tree) -
    this stays a pure function with no API calls of its own; the caller
    decides whether/when the tree is even worth fetching (see main() -
    an unchanged repo with the same data-source-file entries as last
    time skips the tree fetch entirely and reuses the cached file list).
    An entry ending in "/*" expands to every file under that directory,
    recursively; any other entry with glob characters (*, ?, [) is
    matched shell-style - "*" never crosses a "/", so "*.toml" means the
    root's .toml files, not every Cargo.toml in every crate (fnmatch on
    its own would match across directories, hence the extra slash-count
    check); anything else is a literal file path (kept even if it's not
    in file_tree, so a typo'd path still gets attempted and fails
    gracefully at fetch time rather than silently vanishing - main()
    also warns about it, see unmatched_source_entries). The first
    literal entry (if any) is left first in the result, so it becomes
    the "primary" file shown on the top-level <slug>-source.html page;
    pattern-resolved files are appended after. De-duplicates so a file
    matched by both a literal entry and a pattern only appears once.

    file_tree may also be last run's cached {path: blob_sha} - same
    shape, same result - which is how main() rebuilds the file list for
    an unchanged repo without a tree fetch: the cache file is written
    with sorted keys, so its own order can't be used as-is (it would put
    e.g. ".github/..." before a literal "index.html" and silently change
    which file is the primary one)."""
    literal_files = [e for e in entries if not e.endswith("/*") and not is_glob(e)]

    resolved = list(literal_files)
    for entry in entries:
        if entry.endswith("/*"):
            prefix = entry[:-1]  # "src/*" -> "src/"
            resolved.extend(f for f in file_tree if f.startswith(prefix))
        elif is_glob(entry):
            depth = entry.count("/")
            resolved.extend(f for f in file_tree if f.count("/") == depth and fnmatch.fnmatchcase(f, entry))

    seen = set()
    ordered = []
    for f in resolved:
        if f not in seen:
            seen.add(f)
            ordered.append(f)
    return ordered


def is_markdown(path: str) -> bool:
    return path.lower().endswith(MARKDOWN_EXTENSIONS)


def fetch_source_html(owner: str, repo: str, path: str, branch) -> str:
    """Returns the HTML shown for one file in the source browser: markdown
    files rendered like the README (a docs/ folder full of .md files is
    meant to be read, not to be looked at as markup), everything else
    syntax-highlighted (fetch_highlighted_source)."""
    if is_markdown(path):
        return fetch_rendered_markdown(owner, repo, path, branch)
    return fetch_highlighted_source(owner, repo, path)


def fetch_rendered_markdown(owner: str, repo: str, path: str, branch) -> str:
    """Fetches one markdown file already rendered to HTML by GitHub - the
    contents endpoint takes the same html+json Accept header as the readme
    endpoint (see fetch_readme_html), so it's the exact same renderer and
    the same clean_readme_html pass, just with relative links resolved
    against the file's own directory instead of the repo root. Links to
    other repo files come out as github.com blob URLs here, same as in the
    README; link_repo_files points them at this site's pages when the page
    is rendered.

    Wrapped in .readme-content so it gets the README's styling as-is."""
    url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}"
    try:
        resp = requests.get(url, headers=API_HEADERS_HTML, timeout=15)
    except requests.RequestException as e:
        return f"<p><em>Could not fetch {path}: {e}</em></p>"
    if resp.status_code != 200:
        return f"<p><em>Could not fetch {path} (HTTP {resp.status_code}).</em></p>"

    content = clean_readme_html(resp.text, owner, repo, branch or "HEAD", path=path)
    return f'<div class="readme-content">\n{content}\n        </div>'


def link_repo_files(html: str, project: dict, nested: bool) -> str:
    """Points links to repo files at this site's own page for that file
    instead of at github.com, wherever one exists: a file in the source
    browser -> its source page, the root README -> the project page (where
    it's shown). Everything else (issues, actions, files without a page,
    other repos) stays on GitHub. Used on the README (project page) and on
    rendered markdown files (source browser), so the docs and the README
    that links into them can be read without leaving the site.

    Done at render time on every run, not baked in when the content is
    fetched: the content is reused across runs for as long as the repo
    doesn't change (see the module docstring), but the file list can change
    without a push (a data-source-file edit), so links must always follow
    the current one - a file dropped from the source browser has to go
    back to its github.com link instead of pointing at a deleted page.

    So a rewritten link keeps the repo path it stands for, as
    data-repo-path="docs/install.md" next to its href. That makes this
    idempotent on its own output (reused content comes back through here
    every run) and lets the href be recomputed from scratch each time -
    including for a different page depth: the same reused markdown is
    rendered both into <slug>-source.html (nested=False, in projects/)
    and into <slug>-source/<file>.html (nested=True, one level down).
    Plain string regex instead of a BeautifulSoup round trip, so reused
    content keeps its exact bytes (see extract_readme_html for why that
    matters).

    Blob URLs are matched for any branch and case-insensitively on the
    owner/repo part, so absolute links a README spells out by hand
    (github.com/Owner/Repo/blob/main/docs/x.md) are caught too, not just
    the relative ones clean_readme_html resolved. A link with a query
    string (?plain=1 - the raw-markdown view) is left on GitHub, since
    that's not what the page on this site shows."""
    slug = project["repo"].lower()
    files = set(project.get("_resolved_files") or [])
    single = len(files) == 1
    up = "../" if nested else ""
    blob_re = re.compile(
        rf'href="https://github\.com/{re.escape(project["owner"])}/{re.escape(project["repo"])}/blob/[^/"#?]+/([^"#?]+)(#[^"]*)?"'
        r'|href="([^"]*)" data-repo-path="([^"]*)"',
        re.IGNORECASE,
    )
    blob_base = f'https://github.com/{project["owner"]}/{project["repo"]}/blob/HEAD/'

    def repl(match):
        if match.group(1) is not None:
            raw_path, fragment = match.group(1), match.group(2) or ""
        else:
            raw_path = match.group(4)
            fragment = "#" + match.group(3).partition("#")[2] if "#" in match.group(3) else ""
        path = unquote(html_unescape(raw_path))
        if path in files:
            page = f"{slug}-source.html" if single else f"{slug}-source/{safe_filename(path)}.html"
        elif path.lower() == "readme.md":
            page = f"{slug}.html"
        else:
            # Only reachable for a link rewritten on an earlier run whose
            # file has since left the source browser - back to GitHub.
            # HEAD instead of the original branch name (which isn't kept):
            # github.com resolves it to the default branch.
            if match.group(1) is not None:
                return match.group(0)
            return f'href="{blob_base}{raw_path}{fragment}"'
        return f'href="{quote(up + page)}{fragment}" data-repo-path="{raw_path}"'

    return blob_re.sub(repl, html)


# A balanced {...}, up to three levels deep - a Svelte template expression
# such as {items.map((x) => ({ id: x }))} or {#each list as { id, name }}.
# Single characters, not runs, in the repetitions: [^{}]+ inside (...)*
# would make the match ambiguous, and an unclosed "{" would then backtrack
# exponentially instead of just failing.
SVELTE_EXPRESSION = r"\{(?:[^{}]|\{(?:[^{}]|\{[^{}]*\})*\})*\}"
# {#if ...}, {:else}, {/each}, {@html ...}, {@render ...}, {#snippet ...}
SVELTE_BLOCK_TAG_RE = re.compile(r"(\s*)([#:/@][a-z]+)")
_TYPESCRIPT_LEXER = TypeScriptLexer()


def _svelte_expression(lexer, match):
    """Lexes one {...} of a Svelte template: the braces as punctuation, a
    leading block tag ({#each, {:else, {/if, {@render) as a keyword - so
    code_nav.py can see `{#snippet name(...)}` define `name` - and
    everything else as TypeScript, as one piece. Lexing it in one go
    rather than through rules that stop at every brace is what keeps an
    expression with its own braces in it (an arrow function returning an
    object, a destructuring {#each}) tokenized as the TypeScript it is."""
    start, text = match.start(), match.group(0)
    yield start, Punctuation, "{"
    inner, offset = text[1:-1], start + 1
    tag = SVELTE_BLOCK_TAG_RE.match(inner)
    if tag:
        if tag.group(1):
            yield offset, Text.Whitespace, tag.group(1)
        yield offset + tag.start(2), Keyword, tag.group(2)
        inner, offset = inner[tag.end():], offset + tag.end()
    for index, token, value in _TYPESCRIPT_LEXER.get_tokens_unprocessed(inner):
        yield offset + index, token, value
    yield match.end() - 1, Punctuation, "}"


class SvelteLexer(HtmlLexer):
    """Svelte components (.svelte), which Pygments has no lexer for - they
    used to be shown as plain text, so code navigation had no tokens to
    work with either. A component is HTML with a <script> and a <style>,
    so this is Pygments' own HtmlLexer with three changes:
      - the <script> is TypeScript rather than JavaScript (`lang="ts"` is
        the norm, and TypeScript lexes plain JavaScript just as well)
      - every {...} in the markup is a TypeScript expression (see
        _svelte_expression): text content ({count}), attribute values
        (onclick={handler}, class="row {active ? 'on' : ''}"), and the
        attribute shorthands ({value}, {...props})
      - block tags ({#if}, {:else}, {/each}, {@render}) are keywords
    <style> stays CSS, as in HtmlLexer. A "{" that doesn't close within
    three levels of nesting just falls back to plain text, as before."""
    name = "Svelte"
    aliases = ["svelte"]
    filenames = ["*.svelte"]

    tokens = {
        "root": [
            (SVELTE_EXPRESSION, _svelte_expression),
            (r"[^<&{]+", Text),
            inherit,
        ],
        "tag": [
            (SVELTE_EXPRESSION, _svelte_expression),
            inherit,
        ],
        "attr": [
            (SVELTE_EXPRESSION, _svelte_expression, "#pop"),
            # A quoted value with an expression in it - plain quoted
            # values are still the single String token HtmlLexer makes.
            (r'"(?=[^"]*\{)', String, "attr-double"),
            (r"'(?=[^']*\{)", String, "attr-single"),
            inherit,
        ],
        "attr-double": [
            (r'"', String, "#pop:2"),  # this state and "attr"
            (SVELTE_EXPRESSION, _svelte_expression),
            (r'[^"{]+|\{', String),
        ],
        "attr-single": [
            (r"'", String, "#pop:2"),
            (SVELTE_EXPRESSION, _svelte_expression),
            (r"[^'{]+|\{", String),
        ],
        "script-content": [
            (r"(<)(\s*)(/)(\s*)(script)(\s*)(>)",
             bygroups(Punctuation, Text, Punctuation, Text, Name.Tag, Text, Punctuation), "#pop"),
            (r".+?(?=<\s*/\s*script\s*>)", using(TypeScriptLexer)),
            # no closing tag: same fallbacks as HtmlLexer's
            (r".+?\n", using(TypeScriptLexer), "#pop"),
            (r".+", using(TypeScriptLexer), "#pop"),
        ],
    }


# Lexers this script brings along itself, for file types Pygments doesn't
# know (get_lexer_for_filename would fall back to plain text for them).
# A change to how one of these highlights needs a HIGHLIGHT_FORMATS bump
# for its extension, or reused pages keep the old output.
LOCAL_LEXERS = {".svelte": SvelteLexer}


def file_extension(path: str) -> str:
    """"src/App.svelte" -> ".svelte"; "Dockerfile" -> ""."""
    return posixpath.splitext(path)[1].lower()


def fetch_highlighted_source(owner: str, repo: str, path: str) -> str:
    """Fetches one file's raw content and returns it pre-highlighted as
    HTML (Pygments, at build time) - no client-side highlighter needed
    on the page. Falls back to plain (unhighlighted) text on any error,
    same graceful-degradation pattern as the README fetch."""
    url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}"
    try:
        resp = requests.get(url, headers=API_HEADERS_RAW, timeout=15)
    except requests.RequestException as e:
        return f"<p><em>Could not fetch {path}: {e}</em></p>"

    if resp.status_code != 200:
        return f"<p><em>Could not fetch {path} (HTTP {resp.status_code}).</em></p>"

    code = resp.text
    try:
        local = LOCAL_LEXERS.get(file_extension(path))
        lexer = local() if local else get_lexer_for_filename(path, code)
    except ClassNotFound:
        lexer = TextLexer()

    formatter = HtmlFormatter(cssclass="highlight", style=ColortestStyle, linenos="table")
    return highlight(code, lexer, formatter)


def format_commit_date(iso_date: str) -> str:
    """Formats a GitHub API commit date ("2026-08-29T12:34:56Z") into a
    short human-readable form ("29 Aug 2026"). Falls back to the raw
    string on anything unexpected rather than raising."""
    if not iso_date:
        return ""
    try:
        dt = datetime.strptime(iso_date, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return iso_date
    return dt.strftime("%d %b %Y")


def fetch_commits_since(owner: str, repo: str, known_newest_sha, max_commits: int = 300):
    """Fetches commits newer than known_newest_sha (paginating from the
    top and stopping the moment that sha shows up) instead of always
    re-walking the whole history - once a project is cached, this is
    usually just one API call, since most runs add only a handful of
    commits since the last build. Returns (commits, status):
      - "ok"        - completed cleanly. commits is either the first
                       max_commits (known_newest_sha was None - first
                       time caching this project) or just the new ones
                       on top of it (often empty - "pushed_at changed
                       but nothing new landed on the default branch" is
                       a normal, cheap-to-detect case, e.g. a push to a
                       different branch, or a tag).
      - "rewritten" - known_newest_sha was never found within
                       max_commits worth of history. Either the default
                       branch's history was rewritten (force-push /
                       rebase / squash - none of the new shas match the
                       old one) or the repo has genuinely gained more
                       than max_commits new commits since the last build
                       (essentially never, for a personal project). The
                       previously-cached cards can't be trusted to
                       prepend onto, so commits here is a full, capped
                       fetch meant to replace them outright.
      - "failed"    - a request errored or returned non-200 before this
                       could reach a conclusion, AND known_newest_sha was
                       set (there's a cache worth protecting) - commits
                       may be partial. The caller should keep whatever it
                       already had rather than treat an empty result here
                       as "nothing changed".
    A failure on a first-ever fetch (known_newest_sha is None) reports
    "ok" with a possibly-empty/partial list instead, matching this
    script's usual one-broken-repo-shouldn't-fail-the-run posture - the
    caller just skips writing a commits page for that project.
    """
    commits = []
    page = 1
    per_page = 100
    found_known = known_newest_sha is None

    while len(commits) < max_commits:
        url = f"https://api.github.com/repos/{owner}/{repo}/commits"
        try:
            resp = requests.get(
                url, headers=API_HEADERS_JSON, timeout=15,
                params={"per_page": per_page, "page": page},
            )
        except requests.RequestException as e:
            print(f"  ! Could not fetch commits for {owner}/{repo}: {e}")
            return commits, ("ok" if found_known else "failed")
        if resp.status_code != 200:
            print(f"  ! Could not fetch commits for {owner}/{repo} (HTTP {resp.status_code}).")
            return commits, ("ok" if found_known else "failed")
        try:
            batch = resp.json()
        except ValueError:
            return commits, ("ok" if found_known else "failed")
        if not batch:
            break

        stop = False
        for item in batch:
            sha = item.get("sha", "")
            if known_newest_sha and sha == known_newest_sha:
                found_known = True
                stop = True
                break
            commit = item.get("commit", {}) or {}
            author_info = commit.get("author") or {}
            message = (commit.get("message") or "").strip()
            commits.append({
                "sha": sha,
                "short_sha": sha[:7],
                "title": message.splitlines()[0] if message else "(no commit message)",
                "author": author_info.get("name") or "Unknown",
                "date": format_commit_date(author_info.get("date", "")),
                "html_url": item.get("html_url") or f"https://github.com/{owner}/{repo}/commit/{sha}",
            })
            if len(commits) >= max_commits:
                stop = True
                break

        if stop or len(batch) < per_page:
            break
        page += 1

    return commits, ("ok" if found_known else "rewritten")


def render_commit_card(commit: dict) -> str:
    return f"""<a class="card commit-card" href="{commit['html_url']}">
            <div class="card__head">
              <div class="card__tags"><span class="tag">{commit['short_sha']}</span></div>
              <h3 class="card__title">{html_escape(commit['title'])}</h3>
            </div>
            <div class="card__foot commit-card__foot">
              <span class="commit-card__author">{html_escape(commit['author'])}</span>
              <span class="commit-card__date">{commit['date']}</span>
            </div>
          </a>"""


# Screenshots pasted into a README on github.com are stored as
# github.com/user-attachments/assets/<uuid>, but the rendered-README API
# hands them back as private-user-images.githubusercontent.com URLs
# signed with a JWT that expires after 5 minutes - dead long before
# anyone visits the page. The uuid is embedded in that signed URL, so the
# permanent form can be rebuilt from it (it redirects to a freshly signed
# URL on every load, and works anonymously for public repos).
ATTACHMENT_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def fix_readme_url(url: str, root_base: str, file_dir: str = "") -> str:
    """Returns a README image/link URL that still works once the README is
    served from this site instead of github.com: expiring
    private-user-images URLs become their permanent user-attachments
    form, and repo-relative paths (e.g. <img src="assets/logo.png">, which
    the API leaves as-is) are resolved against root_base (the repo root
    on raw.githubusercontent.com/github.com). file_dir is the directory
    of the markdown file the link came from ("" for a root README, e.g.
    "docs/guides" for a file in the source browser): "x.md" is relative
    to that directory, "/x.md" to the repo root - same as on github.com.
    Absolute URLs, in-page #anchors, mailto: etc. come back unchanged."""
    parsed = urlparse(url)
    if parsed.netloc == "private-user-images.githubusercontent.com":
        match = ATTACHMENT_UUID_RE.search(parsed.path)
        return f"https://github.com/user-attachments/assets/{match.group(0)}" if match else url
    if not url or url.startswith("#") or parsed.scheme or parsed.netloc:
        return url
    if url.startswith("/") or not file_dir:
        return urljoin(root_base, url.lstrip("/"))
    # Resolved against a stand-in host rather than root_base directly:
    # urljoin clamps excess "../" at the host root, which here is the repo
    # root (like on github.com) - against root_base itself it would climb
    # out into the branch/repo/owner part of the URL instead.
    resolved = urljoin(f"http://repo/{file_dir}/", url)
    return root_base + resolved.removeprefix("http://repo/")


def clean_readme_html(raw_html: str, owner: str, repo: str, branch: str, path: str = "README.md") -> str:
    """Strips GitHub-page-only chrome (heading permalink icons, the
    outer #readme/article wrapper) so the markup drops cleanly into our
    own page template and styling instead of expecting GitHub's own CSS,
    and rewrites image/link URLs that only work on github.com itself (see
    fix_readme_url). Relative paths are resolved against the directory of
    `path` - the repo root for the README (where it almost always lives),
    the file's own folder for markdown files in the source browser.
    """
    soup = BeautifulSoup(raw_html, "html.parser")

    file_dir = posixpath.dirname(path)
    raw_base = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/"
    blob_base = f"https://github.com/{owner}/{repo}/blob/{branch}/"
    for img in soup.find_all("img", src=True):
        img["src"] = fix_readme_url(img["src"], raw_base, file_dir)
    # <picture><source srcset="..."> - the usual light/dark logo pattern
    for el in soup.find_all(["img", "source"], srcset=True):
        candidates = []
        for candidate in el["srcset"].split(","):
            parts = candidate.split()
            if parts:
                candidates.append(" ".join([fix_readme_url(parts[0], raw_base, file_dir), *parts[1:]]))
        el["srcset"] = ", ".join(candidates)
    for a in soup.find_all("a", href=True):
        a["href"] = fix_readme_url(a["href"], blob_base, file_dir)

    # Unwrap heading-permalink wrappers: <div class="markdown-heading">
    # <h2>Text</h2><a class="anchor" id="user-content-text" href="#text">
    # ...</a></div> -> just <h2 id="text">Text</h2>. The permalink <a> is
    # the only thing carrying the heading's id, so it's moved onto the
    # heading before the <a> goes - otherwise in-page links like a
    # README's table of contents (href="#installation") have nothing to
    # land on. The id is taken from the permalink's href rather than its
    # own id, because github.com resolves the "user-content-" prefix with
    # its own JS, which this site doesn't have.
    for heading_wrap in soup.select("div.markdown-heading"):
        heading = heading_wrap.find(["h1", "h2", "h3", "h4", "h5", "h6"])
        for anchor in heading_wrap.select("a.anchor"):
            target = anchor.get("href", "").removeprefix("#") or anchor.get("id", "").removeprefix("user-content-")
            if heading is not None and target and not heading.get("id"):
                heading["id"] = target
            anchor.decompose()
        heading_wrap.unwrap()

    # Any remaining stray anchor-permalink links outside that wrapper
    for anchor in soup.select("a.anchor"):
        anchor.decompose()

    # GitHub repeats every code block's whole text in this attribute for
    # its copy button's JS, which this site doesn't have - dead weight that
    # roughly doubles the size of a code-heavy page (docs full of config
    # examples).
    for el in soup.find_all(attrs={"data-snippet-clipboard-copy-content": True}):
        del el["data-snippet-clipboard-copy-content"]

    # Same prefix problem for any other in-page target GitHub prefixed
    # (raw <a name="..."> / id="..." written in the README itself): point
    # the link at the prefixed id that's actually on the page.
    ids = {el.get("id") for el in soup.find_all(id=True)} | {el.get("name") for el in soup.find_all("a", attrs={"name": True})}
    for a in soup.find_all("a", href=True):
        target = a["href"].removeprefix("#")
        if a["href"].startswith("#") and target not in ids and f"user-content-{target}" in ids:
            a["href"] = f"#user-content-{target}"

    # Unwrap the outer GitHub chrome; keep only the actual content
    article = soup.select_one("article.markdown-body") or soup.select_one("#readme") or soup
    return "".join(str(c) for c in article.contents) if hasattr(article, "contents") else str(article)


def extract_rail(html: str, up: str = "../") -> str:
    """Pulls the whole <header class="rail" id="rail"> nav block out of
    index.html so project pages share the exact same navigation - single
    source of truth, nothing to remember to keep in sync by hand.

    In-page anchor links (#projects, #top, etc.) only make sense on
    index.html itself; from a generated page they're rewritten to point
    back at index.html instead. `up` is how many directory levels to
    climb to reach the site root - "../" for pages directly under
    /projects/, "../../" for per-file pages nested under
    /projects/<slug>-source/.
    """
    soup = BeautifulSoup(html, "html.parser")
    rail = soup.select_one("header.rail#rail")
    if rail is None:
        return ""

    for a in rail.find_all("a", href=True):
        if a["href"].startswith("#"):
            a["href"] = f"{up}index.html{a['href']}"

    return str(rail)


def build_tree(paths: list) -> dict:
    """Turns a flat list of file paths into a nested dict tree, e.g.
    ["src/main.rs", "src/utils/a.rs"] ->
    {"src": {"main.rs": None, "utils": {"a.rs": None}}}.
    A leaf (file) maps to None; a directory maps to a dict of children."""
    root = {}
    for path in paths:
        parts = path.split("/")
        node = root
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = None
    return root


def safe_filename(path: str) -> str:
    """Converts a repo-relative file path into a filesystem-safe filename
    for its generated page, e.g. "src/handlers/auth.rs" -> "src--handlers--auth.rs".

    Strips a single leading "." from the result (e.g. ".github/workflows/x.yml"
    -> "github--workflows--x.yml") so the generated filename never itself
    starts with a literal dot. GitHub Pages' explicit Jekyll build step
    (jekyll-gh-pages.yml, actions/jekyll-build-pages@v1) silently drops any
    file whose name starts with "." from its output -- 404ing the page --
    regardless of this repo's .nojekyll file, which only disables GitHub
    Pages' own *automatic* Jekyll auto-detection pipeline and has no effect
    on an explicitly invoked `jekyll build` command run from a workflow."""
    name = path.replace("/", "--")
    if name.startswith("."):
        name = name[1:]
    return name


def render_tree_html(tree: dict, prefix: str, current_path: str, base: str) -> str:
    """Recursively renders a file tree dict as nested <ul> HTML, with a
    link to each file's generated page. `base` is the relative path
    prefix needed to reach the <slug>-source/ directory from whichever
    page this call renders onto (see generate_source_pages)."""
    items = []
    dirs = sorted(k for k, v in tree.items() if isinstance(v, dict))
    files = sorted(k for k, v in tree.items() if v is None)

    for name in dirs:
        full = f"{prefix}{name}/"
        children_html = render_tree_html(tree[name], full, current_path, base)
        items.append(f'<li class="tree-dir"><span class="tree-dir__name">{name}/</span>{children_html}</li>')

    for name in files:
        full = f"{prefix}{name}"
        file_page = f"{base}{safe_filename(full)}.html"
        active = " tree-file--active" if full == current_path else ""
        items.append(f'<li class="tree-file{active}"><a href="{file_page}">{name}</a></li>')

    return f'<ul class="tree">{"".join(items)}</ul>'


# Every file in the source browser is its own static page, so clicking a
# file in the tree is a full page load - and the tree's own scroll
# container (.file-tree is overflow-y: auto, its own scrollbar separate
# from the page's) always comes back scrolled to the very top. In a long
# tree (Klar-Stack has 200+ files) that throws the visitor back to the
# start after every click, with the file they just opened far out of
# view. Browsers only restore the document's scroll position across
# navigations, never an inner element's, so this has to be done by hand:
#
# - On click, remember the tree's scrollTop in sessionStorage, keyed per
#   project (data-tree-key) so a position from one project's tree never
#   leaks into another's. Read once and removed right away, so it only
#   applies to the very next page load (the one that click caused) and
#   not to some later visit from the project page.
# - Without a saved position (deep link, reload, storage unavailable in
#   a private window), fall back to scrolling the active file to the
#   middle of the tree, but only if it isn't already visible - a file
#   near the top shouldn't make the tree jump for nothing.
#
# The scroll offset is computed from getBoundingClientRect differences
# rather than scrollIntoView(), since scrollIntoView() would also scroll
# the page itself - on <=900px the tree is a static block above the code
# (see styles.css), and the page jumping down to it on load would be its
# own bug. It's inlined right after the <nav> (not in script.js, which
# only runs at the end of the page) so it runs before the code below it is
# parsed and the tree never visibly flashes at the top first; the
# render-blocking stylesheet in <head> guarantees layout is ready by then.
FILE_TREE_SCROLL_SCRIPT = """<script>
(function () {
  var tree = document.currentScript.previousElementSibling;
  var key = "file-tree-scroll:" + tree.dataset.treeKey;
  var saved = null;
  try {
    saved = sessionStorage.getItem(key);
    sessionStorage.removeItem(key);
  } catch (e) {}

  if (saved !== null) {
    tree.scrollTop = +saved;
  } else {
    var active = tree.querySelector(".tree-file--active");
    if (active) {
      var a = active.getBoundingClientRect();
      var t = tree.getBoundingClientRect();
      if (a.bottom > t.bottom) {
        tree.scrollTop += a.top - t.top - (tree.clientHeight - a.height) / 2;
      }
    }
  }

  tree.addEventListener("click", function (e) {
    if (!e.target.closest("a")) return;
    try { sessionStorage.setItem(key, String(tree.scrollTop)); } catch (err) {}
  });
})();
</script>"""


# Every generated page ends by loading the site's script.js, the same one
# index.html and the skill pages load, for the rail extract_rail() copies
# in: on <=900px the rail is a top bar whose menu only opens through
# script.js's toggle - without it the menu button did nothing on every
# project, source and commit page (it was simply never loaded here). The
# rest of script.js has nothing to act on on these pages (no .reveal
# elements, no data-href cards) and is written to be a no-op then. It goes
# at the end of <body> like on the hand-written pages: it runs straight
# away and needs the rail to exist. Cache-busted with ASSET_VERSION like
# styles.css, so it needs no manual ?v= bump here.
PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{title} — Jan</title>
  <link rel="stylesheet" href="../styles.css?v={asset_version}" />
</head>
<body>
  <a class="skip-link" href="#main">Skip to content</a>
  <div class="layout">
    {rail_html}
    <main class="main" id="main">
      <section class="section project-page">
        <p class="section__path"><a href="../index.html#projects" class="link">~/projects</a> / {repo}</p>
        <div class="card__head project-page__head">
          <h1 class="section__title">{title}</h1>
          {tags_html}
        </div>
        <div class="card__foot project-page__foot">
          <div class="card__links">
            <a href="{repo_url}" class="link">Repository</a>
            {source_link_html}
            {commits_link_html}
          </div>
          {license_html}
        </div>
        <div class="readme-content">
{readme_html}
        </div>
      </section>
    </main>
  </div>
  <script src="../script.js?v={asset_version}"></script>
</body>
</html>
"""

# Shared by both the top-level <slug>-source.html page and each per-file
# page under <slug>-source/ - {up}, {tree_html}, {project_href} differ by
# how deep the page sits (0 vs 1 extra directory level). {code_nav_head}
# and {code_nav_attrs} are empty on markdown pages; on code pages they
# load code-nav.js and tell it which file this is and where the project's
# symbol index is (see render_source_file_page). They're on the <section>
# on purpose, not inside the code block or the head row: those are what
# extract_highlighted slices the reused code back out of.
SOURCE_PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{file_path} — {title} — Jan</title>
  <link rel="stylesheet" href="{up}styles.css?v={asset_version}" />{code_nav_head}
</head>
<body>
  <a class="skip-link" href="#main">Skip to content</a>
  <div class="layout">
    {rail_html}
    {tree_html}
    <main class="main" id="main">
      <section class="section source-page"{code_nav_attrs}>
        <p class="section__path">
          <a href="{up}index.html#projects" class="link">~/projects</a> /
          <a href="{project_href}" class="link">{repo}</a> / source
        </p>
        <div class="source-page__head">
          <h1 class="section__title">{file_path}</h1>
          <a href="{project_href}" class="link">← Back to {title}</a>
        </div>
        {highlighted}
      </section>
    </main>
  </div>
  <script src="{up}script.js?v={asset_version}"></script>
</body>
</html>
"""

# Commit history page - one per project, generated unconditionally for
# every card with a Repository link (unlike the source browser, this
# isn't opt-in via data-source-file). Reuses the same .card visual
# language as project cards/skill chips, per the brief - one card per
# commit, the whole card a real link out to that commit on GitHub, and
# the "title + back link" head row reuses .source-page__head as-is.
COMMITS_PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Commits — {title} — Jan</title>
  <link rel="stylesheet" href="../styles.css?v={asset_version}" />
</head>
<body>
  <a class="skip-link" href="#main">Skip to content</a>
  <div class="layout">
    {rail_html}
    <main class="main" id="main">
      <section class="section commits-page">
        <p class="section__path">
          <a href="../index.html#projects" class="link">~/projects</a> /
          <a href="{project_href}" class="link">{repo}</a> / commits
        </p>
        <div class="source-page__head">
          <h1 class="section__title">Commit history</h1>
          <a href="{project_href}" class="link">← Back to {title}</a>
        </div>
        <div class="cards commits-list">
{commit_cards_html}
        </div>
      </section>
    </main>
  </div>
  <script src="../script.js?v={asset_version}"></script>
</body>
</html>
"""


def render_page(project: dict, rail_html: str, has_source: bool, readme_html: str, commit_count: int) -> str:
    tags_html = "\n          ".join(render_tag(name, is_language) for name, is_language in card_tags(project))
    license_html = (
        f'<span class="license-badge">{project["license"]}</span>'
        if project["license"] else ""
    )
    slug = project["repo"].lower()

    source_link_html = ""
    if has_source:
        files = project["_resolved_files"]
        label = f"View source ({files[0]})" if len(files) == 1 else f"Browse source ({len(files)} files)"
        source_link_html = f'<a href="{slug}-source.html" class="link">{label}</a>'

    commits_link_html = (
        f'<a href="{slug}-commits.html" class="link">Commit history ({commit_count})</a>'
        if commit_count else ""
    )

    return PAGE_TEMPLATE.format(
        title=project["title"],
        repo=project["repo"],
        tags_html=tags_html,
        repo_url=project["repo_url"],
        license_html=license_html,
        readme_html=link_repo_files(readme_html, project, nested=False),
        rail_html=rail_html,
        source_link_html=source_link_html,
        commits_link_html=commits_link_html,
        asset_version=ASSET_VERSION,
    )


def render_commits_page(project: dict, rail_html: str, commit_cards_html: str) -> str:
    slug = project["repo"].lower()
    return COMMITS_PAGE_TEMPLATE.format(
        title=project["title"],
        repo=project["repo"],
        rail_html=rail_html,
        project_href=f"{slug}.html",
        commit_cards_html=commit_cards_html,
        asset_version=ASSET_VERSION,
    )


def render_source_file_page(project: dict, rail_html_for: dict, file_path: str, tree, up: str, project_href: str, highlighted: str, nav_index) -> str:
    """Renders one file's page - used both for the single-file case
    (up="../", project_href="<slug>.html") and for each file in the
    multi-file case (index page: up="../", tree base includes the
    subfolder; per-file pages: up="../../", tree base is empty since
    they're siblings). `highlighted` is already-resolved HTML (either
    freshly fetched or reused from the previous build - see
    generate_source_pages), not fetched here. nav_index is the project's
    symbol index as a path relative to projects/ (see
    write_code_nav_index), or None if it has none.

    Every code page loads code-nav.js, index or not: linkable line numbers
    work on any file, symbols only where there's an index to look them up
    in. Markdown pages are prose and get neither."""
    slug = project["repo"].lower()
    tree_base = "" if up == "../../" else f"{slug}-source/"
    code_nav_head = code_nav_attrs = ""
    if is_markdown(file_path):
        highlighted = link_repo_files(highlighted, project, nested=(up == "../../"))
    else:
        code_nav_head = f'\n  <script src="{up}code-nav.js?v={ASSET_VERSION}" defer></script>'
        code_nav_attrs = f' data-file="{html_escape(file_path)}"'
        if nav_index:
            index_href = nav_index if up == "../" else f"../{nav_index}"
            code_nav_attrs += f' data-code-nav="{html_escape(index_href)}"'
    tree_html = ""
    if tree is not None:
        rendered = render_tree_html(tree, "", file_path, base=tree_base)
        tree_html = (
            f'<nav class="file-tree" data-tree-key="{slug}"><p class="file-tree__title">Files</p>{rendered}</nav>'
            + FILE_TREE_SCROLL_SCRIPT
        )

    return SOURCE_PAGE_TEMPLATE.format(
        title=project["title"],
        repo=project["repo"],
        file_path=file_path,
        rail_html=rail_html_for[up],
        tree_html=tree_html,
        up=up,
        project_href=project_href,
        highlighted=highlighted,
        asset_version=ASSET_VERSION,
        code_nav_head=code_nav_head,
        code_nav_attrs=code_nav_attrs,
    )


def write_code_nav_index(project: dict, files: list, pages: dict, highlighted_by_file: dict, out_dir: Path):
    """Writes the project's symbol index, projects/<slug>-source-index.json
    (see code_nav.py for what's in it and how it's built), and returns
    the path its pages load it by, relative to projects/ - or None, and
    nothing written, when the project has nothing to navigate (only data
    files and markdown, say). cleanup_stale_files then takes away an index
    left over from an earlier run.

    Rebuilt from scratch on every run from what the pages are showing
    (fresh or reused alike), never cached: a change in one file can add
    or remove references in any other. The output is deterministic, so a
    run that changed nothing writes the same bytes and commits nothing.
    The ?v= is a hash of the index itself rather than ASSET_VERSION (a
    new one on every commit, i.e. every half hour from the visitor-count
    bot alone), so browsers keep using a cached index until it actually
    changes - for the bigger projects it's a few hundred KB."""
    index = code_nav.build_index(files, pages, highlighted_by_file)
    if not index["symbols"]:
        return None
    text = code_nav.dump_index(index)
    path = out_dir / f"{project['repo'].lower()}-source-index.json"
    path.write_text(text, encoding="utf-8")
    return f"{path.name}?v={hashlib.sha256(text.encode('utf-8')).hexdigest()[:10]}"


def generate_source_pages(project: dict, files: list, rail_html_top: str, rail_html_nested: str, out_dir: Path, site_root: Path, blob_shas: dict, cached_files: dict, branch, markdown_current: bool, highlight_formats: dict) -> set:
    """Writes <slug>-source.html (and, for multiple files, <slug>-source/
    per-file pages plus a file-tree sidebar on every one of them).

    For each file, reuses last build's highlighted HTML (read back from
    its own already-published page - see extract_highlighted) instead of
    re-fetching+re-highlighting it, but ONLY when that exact file's git
    blob sha hasn't changed (blob_shas is this run's {path: sha}, from
    fetch_repo_file_tree; cached_files is the same shape from last run's
    cache) - so within one repo, only the files that actually changed
    get re-fetched, not the whole source browser at once. Markdown files
    additionally need markdown_current (last build used this
    MARKDOWN_FORMAT) to be reused, and code files need their extension's
    entry in highlight_formats (the HIGHLIGHT_FORMATS last build recorded
    in the cache) to match this build's.

    Returns the set of resolved paths it wrote, so main() can tell
    cleanup_stale_files which files in projects/ are still current and
    which are leftovers from a data-source-file that's since been
    removed or narrowed. That includes the project's symbol index for
    code navigation (write_code_nav_index), built from the same resolved
    content once every file's is known."""
    slug = project["repo"].lower()
    owner, repo = project["owner"], project["repo"]
    rail_html_for = {"../": rail_html_top, "../../": rail_html_nested}
    written = set()
    stats = {"reused": 0, "fetched": 0}

    def get_highlighted(file_path: str, existing_page_path: Path) -> str:
        old_sha = cached_files.get(file_path)
        new_sha = blob_shas.get(file_path)
        if is_markdown(file_path):
            format_ok = markdown_current
        else:
            # Missing on both sides means 0 == 0, so an extension that has
            # never been bumped keeps being reused - and so does every file
            # of a cache entry written before highlight_formats existed,
            # except the extensions listed in HIGHLIGHT_FORMATS.
            ext = file_extension(file_path)
            format_ok = highlight_formats.get(ext, 0) == HIGHLIGHT_FORMATS.get(ext, 0)
        if old_sha and new_sha and old_sha == new_sha and format_ok:
            cached = extract_highlighted(existing_page_path)
            if cached is not None:
                stats["reused"] += 1
                return cached
        stats["fetched"] += 1
        return fetch_source_html(owner, repo, file_path, branch)

    def write_index(pages: dict, highlighted_by_file: dict):
        nav_index = write_code_nav_index(project, files, pages, highlighted_by_file, out_dir)
        if nav_index:
            written.add((out_dir / nav_index.partition("?")[0]).resolve())
        return nav_index

    if len(files) == 1:
        out_path = out_dir / f"{slug}-source.html"
        highlighted = get_highlighted(files[0], out_path)
        nav_index = write_index({files[0]: out_path.name}, {files[0]: highlighted})
        page = render_source_file_page(
            project, rail_html_for, files[0], tree=None,
            up="../", project_href=f"{slug}.html", highlighted=highlighted, nav_index=nav_index,
        )
        out_path.write_text(page, encoding="utf-8")
        written.add(out_path.resolve())
        print(f"     -> source page -> {out_path.relative_to(site_root)} ({'reused' if stats['reused'] else 'fetched'})")
        return written

    tree = build_tree(files)
    primary = files[0]
    sub_dir = out_dir / f"{slug}-source"
    sub_dir.mkdir(exist_ok=True)

    # Resolve every file's content BEFORE writing anything - get_highlighted
    # reads each file's existing per-file page, which the loop below is
    # about to overwrite.
    highlighted_by_file = {f: get_highlighted(f, sub_dir / f"{safe_filename(f)}.html") for f in files}
    # Every file's own page is the nested one - including the primary
    # file's, so "go to definition" from anywhere lands on the same URL
    # (code-nav.js stays on the top-level page for jumps within the
    # primary file itself).
    nav_index = write_index(
        {f: f"{sub_dir.name}/{safe_filename(f)}.html" for f in files}, highlighted_by_file,
    )

    index_page = render_source_file_page(
        project, rail_html_for, primary, tree=tree,
        up="../", project_href=f"{slug}.html", highlighted=highlighted_by_file[primary], nav_index=nav_index,
    )
    index_path = out_dir / f"{slug}-source.html"
    index_path.write_text(index_page, encoding="utf-8")
    written.add(index_path.resolve())
    print(f"     -> source index -> {index_path.relative_to(site_root)} ({len(files)} files)")

    for file_path in files:
        page = render_source_file_page(
            project, rail_html_for, file_path, tree=tree,
            up="../../", project_href=f"../{slug}.html", highlighted=highlighted_by_file[file_path],
            nav_index=nav_index,
        )
        file_out = sub_dir / f"{safe_filename(file_path)}.html"
        file_out.write_text(page, encoding="utf-8")
        written.add(file_out.resolve())
    print(f"        {len(files)} file page(s) -> {sub_dir.relative_to(site_root)}/ ({stats['fetched']} fetched, {stats['reused']} reused)")
    return written


def cleanup_stale_files(projects_dir: Path, written: set, site_root: Path):
    """Removes any *.html or *.json file under projects/ that this run
    didn't (re)write - i.e. leftovers from a project card that got removed,
    or a data-source-file attribute that got removed or narrowed to fewer
    files (the .json ones are the code navigation indexes, see
    write_code_nav_index). Nothing under projects/ is hand-authored (see
    repo-structure notes), so anything not in `written` is safe to delete.
    Also removes any directory (e.g. a now-empty <slug>-source/) left empty
    afterwards."""
    if not projects_dir.exists():
        return

    removed = []
    for path in sorted([*projects_dir.rglob("*.html"), *projects_dir.rglob("*.json")]):
        if path.resolve() not in written:
            path.unlink()
            removed.append(path)

    # Deepest directories first, so a parent that's only empty because we
    # just removed its last child also gets cleaned up in the same pass.
    for d in sorted((p for p in projects_dir.rglob("*") if p.is_dir()),
                     key=lambda p: len(p.parts), reverse=True):
        try:
            d.rmdir()  # no-op unless truly empty
        except OSError:
            pass

    if removed:
        print(f"Removed {len(removed)} stale generated page(s) (no longer referenced from index.html):")
        for path in removed:
            print(f"  - {path.relative_to(site_root)}")
    else:
        print("No stale generated pages to remove.")


def main():
    html = INDEX_HTML.read_text(encoding="utf-8")
    projects = extract_projects(html)
    rail_html_top = extract_rail(html, up="../")
    rail_html_nested = extract_rail(html, up="../../")
    if not rail_html_top:
        print("  ! Warning: couldn't find <header class=\"rail\" id=\"rail\"> in index.html - generated pages will have no navbar.")

    if not projects:
        print("No project cards with a GitHub Repository link found.")
        return

    PROJECTS_DIR.mkdir(exist_ok=True)
    cache = load_cache()
    written = set()

    for project in projects:
        slug = project["repo"].lower()
        owner, repo = project["owner"], project["repo"]
        key = f"{owner}/{repo}"
        cache_entry = cache.get(key, {})
        out_path = PROJECTS_DIR / f"{slug}.html"
        existing_commits_path = PROJECTS_DIR / f"{slug}-commits.html"

        meta = fetch_repo_meta(owner, repo)
        pushed_at = meta.get("pushed_at") if meta else None
        default_branch = meta.get("default_branch") if meta else None
        # No pushed_at (repo-meta call failed) -> can't trust a cache
        # comparison either way, so treat it as changed and fetch for
        # real - same safe-by-default behavior this script has always
        # had for a failed call.
        repo_unchanged = bool(pushed_at) and pushed_at == cache_entry.get("pushed_at")

        print(f"  -> {project['title']} ({owner}/{repo}) -> {out_path.relative_to(SITE_ROOT)}"
              + (" (repo unchanged since last build)" if repo_unchanged else ""))

        # ---------------------------------------------------------- languages
        # Fetched every run, unchanged repo or not (see "Language tags" in
        # the module docstring for why the pushed_at cache doesn't cover it).
        languages = fetch_repo_languages(owner, repo)
        if languages is None:
            print(f"  ! '{project['title']}': could not fetch languages - keeping the card's current ones")
        else:
            project["languages"] = languages

        # ---------------------------------------------------------- README
        readme_current = repo_unchanged and cache_entry.get("readme_format") == README_FORMAT
        readme_html = extract_readme_html(out_path) if readme_current else None
        if readme_html is None:
            readme_html = fetch_readme_html(owner, repo, default_branch)

        # ---------------------------------------------------------- source files
        files = []
        blob_shas = {}
        cached_files = cache_entry.get("files", {})
        if project["source_entries"]:
            same_entries = cache_entry.get("source_entries") == project["source_entries"]
            same_rules = cache_entry.get("source_entries_format") == SOURCE_ENTRIES_FORMAT
            reuse_file_list = repo_unchanged and same_entries and same_rules and cached_files
            if reuse_file_list:
                # Nothing was pushed and the same entries were requested
                # last time, so the resolved file list can't have
                # changed either - skip the tree fetch entirely. Still
                # re-expanded (against the cached paths instead of a
                # fresh tree) rather than taken in cache order, so the
                # primary file stays the same one (see
                # expand_source_entries).
                blob_shas = dict(cached_files)
                files = expand_source_entries(project["source_entries"], cached_files)
            elif not default_branch and same_entries and cached_files:
                # The repo-meta call failed outright (no branch to query
                # the tree with, and no reliable pushed_at to compare
                # against either) - rather than resolving dir/* wildcards
                # against an empty tree (which would silently drop every
                # wildcard-matched file and, via cleanup_stale_files,
                # delete their already-published pages), fall back to
                # last known-good file list. Same reasoning as the
                # "failed" status on commits below: a transient API
                # hiccup should never destroy content that was fine
                # yesterday.
                print(f"  ! '{project['title']}': could not reach the GitHub API for repo info - reusing last known file list instead of resolving dir/* wildcards against nothing")
                blob_shas = dict(cached_files)
                files = expand_source_entries(project["source_entries"], cached_files)
            else:
                file_tree = fetch_repo_file_tree(owner, repo, default_branch)
                files = expand_source_entries(project["source_entries"], file_tree)
                blob_shas = {f: file_tree.get(f, "") for f in files}
                unmatched = unmatched_source_entries(project["source_entries"], file_tree) if file_tree else []
                if unmatched:
                    print(f"  ! '{project['title']}': data-source-file entries matching nothing in the repo: {', '.join(unmatched)}")
                if not files:
                    print(f"  ! '{project['title']}': data-source-file entries resolved to zero files, skipping source page(s)")
        project["_resolved_files"] = files

        # ---------------------------------------------------------- commits
        cached_newest_sha = cache_entry.get("newest_commit_sha")
        cached_commit_count = cache_entry.get("commit_count", 0)
        commit_cards_html = None
        commit_count = 0
        newest_commit_sha = cached_newest_sha

        if repo_unchanged and cached_commit_count:
            commit_cards_html = extract_commit_cards(existing_commits_path)
            if commit_cards_html is not None:
                commit_count = cached_commit_count

        if commit_cards_html is None:
            new_commits, status = fetch_commits_since(owner, repo, cached_newest_sha)
            if status == "failed" and cached_commit_count:
                commit_cards_html = extract_commit_cards(existing_commits_path)
                if commit_cards_html is not None:
                    commit_count = cached_commit_count
                    print(f"  ! '{project['title']}': could not refresh commit history this run (API error) - kept the existing page")
            elif status == "rewritten":
                print(f"  ! '{project['title']}': previous newest commit not found in current history "
                      f"(force-push/rebase on the default branch?) - rebuilding the commits page from scratch")
                commit_cards_html = "\n".join(f"          {render_commit_card(c)}" for c in new_commits)
                commit_count = len(new_commits)
                newest_commit_sha = new_commits[0]["sha"] if new_commits else None
            else:  # "ok": first-ever fetch, or genuinely nothing new since cached_newest_sha
                previous_cards_html = extract_commit_cards(existing_commits_path) or ""
                new_cards_html = "\n".join(f"          {render_commit_card(c)}" for c in new_commits)
                combined = "\n".join(p for p in (new_cards_html, previous_cards_html) if p)
                if combined:
                    commit_cards_html = combined
                    commit_count = cached_commit_count + len(new_commits)
                if new_commits:
                    newest_commit_sha = new_commits[0]["sha"]
                    print(f"     -> {len(new_commits)} new commit(s) since last build")

        # ---------------------------------------------------------- render + write
        page = render_page(project, rail_html_top, has_source=bool(files), readme_html=readme_html, commit_count=commit_count)
        out_path.write_text(page, encoding="utf-8")
        written.add(out_path.resolve())

        if files:
            markdown_current = cache_entry.get("markdown_format") == MARKDOWN_FORMAT
            highlight_formats = cache_entry.get("highlight_formats", {})
            written |= generate_source_pages(project, files, rail_html_top, rail_html_nested, PROJECTS_DIR, SITE_ROOT, blob_shas, cached_files, default_branch, markdown_current, highlight_formats)

        if commit_count and commit_cards_html is not None:
            commits_page = render_commits_page(project, rail_html_top, commit_cards_html)
            existing_commits_path.write_text(commits_page, encoding="utf-8")
            written.add(existing_commits_path.resolve())
            print(f"     -> commit history ({commit_count} commits) -> {existing_commits_path.relative_to(SITE_ROOT)}")
        else:
            print(f"  ! '{project['title']}': could not fetch commit history, skipping commits page")

        # ---------------------------------------------------------- update cache
        # Only trust/persist a cache entry when this run actually got a
        # real pushed_at back - a failed repo-meta call leaves whatever
        # was cached before untouched, so the next run can still compare
        # against a known-good timestamp instead of losing all history.
        if pushed_at:
            cache[key] = {
                "pushed_at": pushed_at,
                "readme_format": README_FORMAT,
                "markdown_format": MARKDOWN_FORMAT,
                "highlight_formats": HIGHLIGHT_FORMATS,
                "source_entries": project["source_entries"],
                "files": blob_shas,
                "source_entries_format": SOURCE_ENTRIES_FORMAT,
                "newest_commit_sha": newest_commit_sha,
                "commit_count": commit_count,
            }

    print(f"Generated {len(projects)} project page(s).")

    # Same languages back onto the home page's cards. Only written when a
    # tag actually changed, so a quiet run leaves index.html untouched and
    # the workflow's commit step finds nothing to commit for it.
    patched_html = patch_card_languages(html, projects)
    if patched_html != html:
        INDEX_HTML.write_text(patched_html, encoding="utf-8")
        print("Updated the language tags on the index.html cards.")

    cleanup_stale_files(PROJECTS_DIR, written, SITE_ROOT)
    save_cache(cache)


if __name__ == "__main__":
    main()
