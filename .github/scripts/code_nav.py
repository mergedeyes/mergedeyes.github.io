"""
Code navigation for the source browser: "go to definition", "find
references" and a per-file symbol outline, the way GitHub's code view does
it - but on a static site, with no language servers and no extra build
dependencies.

How it works, end to end:
  - At build time (this module, called from generate_project_pages.py),
    every source file of a project is tokenized again - not from the raw
    code, but from the Pygments-highlighted HTML that's already on its
    page. That's on purpose: most files on a run are reused out of their
    already-published page without being fetched (see the change-skip cache
    in generate_project_pages.py), so the highlighted HTML is the one thing
    that's always at hand for every file, fetched or not. Pygments' own
    spans are the tokens ("<span class="nf">create_pool</span>"), the text
    between them is whitespace, and every line in its output is balanced
    on its own, so counting newlines gives exact line numbers.
  - Definitions are found with a small set of per-language rules on top of
    those tokens (a "fn"/"struct"/"impl" in Rust, "function"/"class"/
    "interface"/top-level "const" in TypeScript, "def"/"class" in Python,
    "CREATE TABLE" in SQL, ...). Pygments' own token types can't be used
    for this on their own: its TypeScript lexer calls every identifier
    Name.Other, definition or not, and its SQL lexer tags the word TABLE
    as a class name. References are every identifier token, anywhere in
    the project, that spells the name of a known definition in the same
    language.
  - The result is one JSON index per project (<slug>-source-index.json,
    next to its source pages), which code-nav.js loads on every source page
    and uses to make identifiers clickable.

This is "search-based" navigation, the same thing GitHub falls back to for
languages without precise (compiler-backed) navigation: names are matched,
not resolved. So clicking `new` in a Rust repo offers every `fn new` in it,
not just the right one - code-nav.js ranks the candidates (a qualifier like
`User::new` first picks the definitions inside `impl User`, then the
same file, then the same folder) and lists all of them instead of
pretending to know. Local variables are left out on purpose: without real
scoping every `let result` in a repo would list every other one.

Bump INDEX_FORMAT when the index's shape changes in a way code-nav.js has
to know about (it refuses an index whose "format" it doesn't understand,
rather than misreading it). Unlike README_FORMAT and friends it doesn't
need to invalidate any cache - the index is rebuilt from scratch on every
run anyway.
"""
import json
import posixpath
import re
from html import unescape

# 1: first version
INDEX_FORMAT = 1

# File extension -> language family. Names are only matched within one
# family: a SQL table called `users` mustn't become the "definition" of
# every Rust variable called `users`. JavaScript and TypeScript share one,
# since they import each other freely - and Svelte components with them:
# their <script> and template expressions are TypeScript (see SvelteLexer
# in generate_project_pages.py), importing from .ts files and imported by
# them. A file whose extension isn't here still gets line anchors from
# code-nav.js, just no symbols.
FAMILIES = {
    ".rs": "rust",
    ".ts": "ts", ".tsx": "ts", ".mts": "ts", ".cts": "ts",
    ".js": "ts", ".jsx": "ts", ".mjs": "ts", ".cjs": "ts",
    ".svelte": "ts",
    ".py": "python",
    ".java": "java",
    ".sql": "sql",
    ".css": "css",
    ".proto": "proto",
    ".wgsl": "wgsl",
}

# File types whose files each define one component, named after the file
# (see component_name).
COMPONENT_EXTENSIONS = (".svelte",)

# SQL identifiers are case-insensitive (unquoted ones, which is all these
# migrations use) - `CREATE TABLE Users` defines `users` too. Names in such
# a family are stored lowercased, and code-nav.js lowercases a clicked name
# before looking it up (it reads this list from the index).
CASE_INSENSITIVE = ("sql",)

# Pygments short class names that can be an identifier: Name and its
# subtypes, minus Name.Builtin.Pseudo (self/this) and Name.Attribute (HTML
# and JSX attributes - `className` isn't a reference to anything). Two
# odd ones are here on purpose: Keyword.Type ("kt"), because the
# TypeScript lexer tags every name after a ":" as a type keyword (so
# `user: User` has `User` as kt), and Name.Builtin ("nb"), because Rust's
# lexer calls Result/Option/String builtins even when the repo defines its
# own `type Result<T> = ...`. Neither causes false hits: a token only
# becomes a reference when a definition with its exact name exists.
# Name.Tag ("nt") is a JSX/Svelte tag name, and counts only capitalized
# (see is_ident): `<ActionLayer />` uses a component, while `<span>` or
# `<label>` is a plain HTML element - both JSX and Svelte draw the line
# exactly there - that would otherwise "use" every variable called
# `label`, which in a Svelte project with forms is hundreds of false hits.
IDENT_CLASSES = frozenset({
    "n", "nx", "nf", "fm", "nc", "nn", "nv", "no", "nl", "py",
    "vc", "vg", "vi", "vm", "nt", "nb", "kt", "ne",
})
IDENT_RE = re.compile(r"[A-Za-z_$][\w$]*\Z")
CSS_VAR_RE = re.compile(r"--[\w-]+\Z")
# Token classes that braces, brackets, "," and "::" come in: Punctuation,
# Operator (Bash and the TypeScript lexer use it for some of them) and
# plain text.
PUNCT_CLASSES = ("p", "o", "pm", "")

# What a qualified name's qualifier is joined to it with: `User::new`,
# `api.posts`. See _qualified.
QUALIFIER_SEPARATORS = ("::", ".")

# Where the code is in a page Pygments rendered with linenos="table" (see
# fetch_highlighted_source in generate_project_pages.py). Markdown files in
# the source browser are rendered instead of highlighted and simply don't
# have this, which is how they're told apart.
CODE_START = '<td class="code"><div><pre>'
CODE_END = '</pre></div></td>'
# Pygments emits flat spans (never nested) with one short class each, and
# plain escaped text for whitespace between them. The bare-tag branch
# swallows the empty "<span></span>" it puts at the very start.
TOKEN_RE = re.compile(r'<span class="([^"]*)">([^<]*)</span>|([^<]+)|<[^>]*>')

# A definition's preview line in the index (the line it's on, as shown in
# the popover) is cut at this many characters - a minified one-liner
# shouldn't bloat the whole index.
PREVIEW_MAX = 140


class Tok:
    """One Pygments token: its class ("nf", "" for plain text), its text
    (unescaped), and where it starts (1-based line, 0-based column)."""
    __slots__ = ("cls", "text", "line", "col", "is_def")

    def __init__(self, cls, text, line, col):
        self.cls = cls
        self.text = text
        self.line = line
        self.col = col
        self.is_def = False

    def is_ident(self, name_re=IDENT_RE):
        if self.cls == "nt" and not self.text[:1].isupper():
            return False
        return self.cls in IDENT_CLASSES and bool(name_re.match(self.text))


def family_for(path: str):
    dot = path.rfind(".")
    return FAMILIES.get(path[dot:].lower()) if dot != -1 else None


def tokenize(highlighted: str):
    """Turns one file's highlighted HTML back into its token stream, plus
    the plain text of each line (for previews). Returns (tokens, lines),
    or None when the HTML isn't a highlighted code table - a rendered
    markdown file, or the "Could not fetch ..." placeholder a failed fetch
    leaves behind."""
    start = highlighted.find(CODE_START)
    if start == -1:
        return None
    start += len(CODE_START)
    end = highlighted.find(CODE_END, start)
    if end == -1:
        return None

    tokens = []
    line, col = 1, 0
    for match in TOKEN_RE.finditer(highlighted, start, end):
        if match.group(1) is not None:
            cls, raw = match.group(1), match.group(2)
        elif match.group(3) is not None:
            cls, raw = "", match.group(3)
        else:
            continue
        text = unescape(raw)
        if not text:
            continue
        tokens.append(Tok(cls, text, line, col))
        newlines = text.count("\n")
        if newlines:
            line += newlines
            col = len(text) - text.rfind("\n") - 1
        else:
            col += len(text)

    plain = unescape(re.sub(r"<[^>]*>", "", highlighted[start:end]))
    return tokens, plain.split("\n")


def is_comment(cls: str) -> bool:
    """Comments, and doc comments/docstrings: Pygments calls Rust's `///`
    and Python's docstrings String.Doc ("sd"), but they're prose, not
    code. Mirrored in code-nav.js."""
    return cls.startswith("c") or cls == "sd"


def significant(tokens: list) -> list:
    """The tokens the definition rules look at: everything but whitespace
    and comments. Comments go because a commented-out `fn old_name()`
    isn't a definition (and Rust's #[attributes] are mostly Comment.Preproc,
    so skipping them also lets a rule see past `#[derive(...)]`)."""
    return [t for t in tokens if t.text.strip() and not is_comment(t.cls)]


# ============================================================
# Definition rules
# Every rule function takes a file's significant tokens and returns a list
# of (token, kind, container) for the definitions in it: the name token
# itself (so its exact line is known and it isn't counted as a reference
# to itself), a short kind for the popover ("fn", "struct", ...) and the
# name of the type/class/object it's defined in, or "" - that's what lets
# code-nav.js pick the right `new` for `User::new`.
# ============================================================

def _next_ident(sig: list, i: int, skip=(), name_re=IDENT_RE):
    """The identifier right after sig[i], stepping over any words in skip
    (`static mut X`, `function* gen`); None if something else comes
    first (`const fn` - that `const` defines nothing, the `fn` does)."""
    j = i + 1
    while j < len(sig) and sig[j].text in skip:
        j += 1
    if j < len(sig) and sig[j].is_ident(name_re):
        return j
    return None


class _Frame:
    """One open brace in a brace-language file: the container it opened
    (`impl User {` -> name "User", kind "impl"), or name "" for any other
    block (a function body, an `if`, an object literal nobody named).
    parens is how many ( and [ were open when it opened: an entry of the
    container (a variant, a member) only starts at that same depth - in
    Java's `DE("de", Locale.GERMANY)` the `Locale` after the comma is a
    constructor argument, not the next enum constant."""
    __slots__ = ("name", "kind", "parens")

    def __init__(self, name="", kind="", parens=0):
        self.name = name
        self.kind = kind
        self.parens = parens


def _brace_defs(sig: list, keywords: dict, containers: set, skip=(), top_level_vars=(), aliases=(),
                rust_impl=False, class_methods=False, object_members=False, trust_nf=False):
    """The shared walker for the brace languages (Rust, TypeScript/JS,
    Java, WGSL, protobuf). Tracks open braces so a definition knows what
    it's inside of, and applies the rules the caller switches on:
      keywords        - keyword -> kind of the name that follows it
      containers      - which of those kinds open a container (their
                        braces hold methods/variants worth attributing)
      top_level_vars  - keywords that define something only at the top
                        level of the file (`const` in TypeScript - the same
                        word inside a function is a local variable)
      aliases         - keywords that only define when an "=" (or a
                        generic's "<") follows the name: TypeScript's
                        `type X = ...` - while in `import { type X }` the
                        same keyword only marks an import as type-only
      rust_impl       - `impl [Trait for] Type {` makes Type the container
      class_methods   - `name(` directly in a class body is a method (TS)
      object_members  - `key:` directly in a top-level `const X = {` is a
                        member of X, nested objects too - TypeScript code
                        organizes API clients as `export const api = {
                        posts: { list: () => ... } }`
      trust_nf        - Pygments' own Name.Function marks a definition
                        (Java's lexer only uses it for declarations)
    Enum variants are always recorded (`enum Status { Active, ... }`),
    since `Status::Active` is the most common thing to click in Rust."""
    defs = []
    stack = []
    pending = None  # (name, kind) for the next "{" to open
    parens = 0

    def container():
        return stack[-1] if stack else None

    for i, tok in enumerate(sig):
        text = tok.text

        # Braces live in punctuation/operator tokens, sometimes several to
        # a token ("::{", "});"), so count characters, in order. Strings
        # and template literals are other token classes and never count.
        if tok.cls in PUNCT_CLASSES:
            for ch in text:
                if ch == "{":
                    stack.append(_Frame(*pending, parens) if pending else _Frame(parens=parens))
                    pending = None
                elif ch == "}":
                    if stack:
                        parens = stack.pop().parens
                elif ch in "([":
                    parens += 1
                elif ch in ")]":
                    parens = max(parens - 1, 0)
                elif ch == ";":
                    pending = None  # `struct Unit;` - no body coming
            continue

        top = container()
        prev_tok = sig[i - 1] if i else None
        prev = prev_tok.text if prev_tok is not None else ""
        # Directly in the container's braces, not inside a call's parens
        # in them; and "{" or "," must be real punctuation - a template
        # literal's "${" (a string token) opens no entry.
        at_entry = top is not None and parens == top.parens and prev_tok is not None \
            and prev_tok.cls in PUNCT_CLASSES and (prev.endswith("{") or prev.endswith(","))

        # Enum variants and object members: the first identifier of each
        # entry directly inside the container's braces.
        if at_entry and tok.is_ident():
            if top.kind == "enum":
                defs.append((tok, "variant", top.name))
                continue
            if top.kind == "object":
                member = _object_member(sig, i)
                if member:
                    defs.append((tok, "member", top.name))
                    if member == "object":
                        pending = (text, "object")
                continue

        if class_methods and top is not None and top.kind == "class" and parens == top.parens \
                and tok.is_ident() and text not in keywords and text != "constructor":
            nxt = sig[i + 1].text if i + 1 < len(sig) else ""
            after_member = prev.endswith(("{", "}", ";")) or (prev_tok is not None and prev_tok.text in skip)
            if after_member and (nxt.startswith("(") or nxt == "<"):
                defs.append((tok, "method", top.name))
                continue

        if trust_nf and tok.cls == "nf" and tok.is_ident():
            defs.append((tok, "method" if top is not None and top.name else "function", top.name if top else ""))
            continue

        if rust_impl and text == "impl" and tok.cls.startswith("k"):
            # impl<T> path::Type<T> [for path::Other<T>] [where ...] {
            # -> the last name at angle depth 0, restarting after `for`.
            # Only an impl *block* - not `impl Trait` in a type position,
            # where `fn f(x: impl Display) -> String {` would otherwise make
            # that function's body an impl of String. Recognized by what's
            # in front of it (a type follows ":", "(", ",", "->", "&", ...)
            # rather than by what an item starts after: before a block
            # there can be anything an #[attribute] ends with.
            if prev.endswith((":", "(", ",", "->", "&", "<", "=", "|", "+")) or prev in ("mut", "dyn", "as"):
                continue
            depth, target = 0, None
            for t in sig[i + 1:]:
                if t.text.startswith("{") or t.text == ";" or t.text == "where":
                    break
                depth += t.text.count("<") - t.text.count(">")
                if depth <= 0:
                    if t.text == "for":
                        target = None
                    elif t.is_ident():
                        target = t.text
            if target:
                pending = (target, "impl")
            continue

        kind = keywords.get(text)
        if kind and (tok.cls.startswith("k") or tok.cls in ("fm",)):
            if text in top_level_vars and (stack or parens):
                continue  # a local variable (or a top-level `for (let i`), not worth indexing
            if rust_impl and kind == "type" and top is not None and top.kind == "impl":
                # `type Err = String;` in an `impl FromStr for X` fills in
                # the trait's associated type - it doesn't define a new
                # name, and indexing it would make every `Err(..)` in the
                # repo a "reference" to it.
                continue
            j = _next_ident(sig, i, skip)
            if j is None:
                continue
            name_tok = sig[j]
            if text in aliases and not (j + 1 < len(sig) and sig[j + 1].text.startswith(("=", "<"))):
                continue
            if kind == "fn" and top is not None and top.name:
                kind = "method"
            defs.append((name_tok, kind, top.name if top is not None else ""))
            if kind in containers:
                pending = (name_tok.text, kind)
            elif object_members and text in top_level_vars:
                # const X = {  (or const X: Type = {) -> X's members follow
                for k in range(j + 1, min(j + 40, len(sig) - 1)):
                    if sig[k].text in (";", "=>"):
                        break
                    if sig[k].text == "=":
                        if sig[k + 1].text.startswith("{"):
                            pending = (name_tok.text, "object")
                        break
    return defs


def _object_member(sig: list, i: int):
    """Whether the key at sig[i] (first thing in an object entry) is worth
    indexing as a member: "method" for a function (`get: (id) => ...`,
    `list: async () => ...`, `get(id) { ... }`), "object" for a nested
    object (`posts: { ... }`, whose own members follow), None for plain
    data (`post: "Post"`, `ok: true`). Data keys are left out because
    they're mostly lookup tables - a label map with a `post` key would
    otherwise turn up for every `post` in the codebase."""
    nxt = sig[i + 1].text if i + 1 < len(sig) else ""
    if nxt.startswith("("):
        return "method"
    if nxt != ":" or i + 2 >= len(sig):
        return None
    value = sig[i + 2]
    if value.text.startswith("{"):
        return "object"
    if value.text.startswith("(") or value.text in ("async", "function"):
        return "method"
    if value.is_ident() and i + 3 < len(sig) and sig[i + 3].text.startswith("=>"):
        return "method"  # x => ...
    return None


RUST_KEYWORDS = {
    "fn": "fn", "struct": "struct", "enum": "enum", "union": "union", "trait": "trait",
    "type": "type", "mod": "mod", "const": "const", "static": "static",
    "macro_rules!": "macro",
}


def _defs_rust(sig):
    return _brace_defs(sig, RUST_KEYWORDS, containers={"struct", "enum", "union", "trait"},
                       skip=("mut",), rust_impl=True)


TS_KEYWORDS = {
    "function": "function", "class": "class", "interface": "interface", "type": "type",
    "enum": "enum", "const": "const", "let": "let", "var": "var",
    # Svelte's `{#snippet row(item)}` defines a piece of template that
    # `{@render row(x)}` uses - the block tag is one keyword token there.
    "#snippet": "snippet",
}
TS_MODIFIERS = ("*", "async", "static", "public", "private", "protected", "readonly",
                "override", "abstract", "get", "set", "declare")


def _defs_ts(sig):
    return _brace_defs(sig, TS_KEYWORDS, containers={"class", "enum"}, skip=TS_MODIFIERS,
                       top_level_vars=("const", "let", "var"), aliases=("type",),
                       class_methods=True, object_members=True)


JAVA_KEYWORDS = {"class": "class", "interface": "interface", "enum": "enum", "record": "record"}


def _defs_java(sig):
    return _brace_defs(sig, JAVA_KEYWORDS, containers={"class", "interface", "enum", "record"}, trust_nf=True)


WGSL_KEYWORDS = {"fn": "fn", "struct": "struct", "alias": "type", "const": "const", "override": "const"}


def _defs_wgsl(sig):
    return _brace_defs(sig, WGSL_KEYWORDS, containers={"struct"})


PROTO_KEYWORDS = {"message": "message", "enum": "enum", "service": "service", "rpc": "rpc"}


def _defs_proto(sig):
    return _brace_defs(sig, PROTO_KEYWORDS, containers={"message", "service"})


def _defs_python(sig):
    """Python has no braces - containers come from indentation instead: a
    `class X:` owns every following line indented deeper than it. Brackets
    are still counted, so the continuation lines of a long call (indented
    however the author liked) never close a class early. Module-level
    `NAME = ...` (and `NAME: type = ...`) count as definitions too - that's
    how Python spells constants and config."""
    defs = []
    frames = []  # (indent, name, kind) - kind "class" or "def"
    depth = 0
    last_line = 0
    for i, tok in enumerate(sig):
        first_on_line = tok.line != last_line
        last_line = tok.line
        # A line that only continues a multi-line string (a docstring's
        # body - Pygments gives every line of it its own string token)
        # says nothing about indentation: its text can start anywhere,
        # column 0 included, and would close the def it's documenting.
        continues_string = tok.cls.startswith("s") and i > 0 and sig[i - 1].cls.startswith("s")
        if first_on_line and depth == 0 and not continues_string:
            indent = tok.col + len(tok.text) - len(tok.text.lstrip())
            while frames and frames[-1][0] >= indent:
                frames.pop()
            nxt = sig[i + 1] if i + 1 < len(sig) else None
            if not frames and tok.cls == "n" and tok.is_ident() and nxt is not None and nxt.line == tok.line \
                    and (nxt.text == "=" or nxt.text == ":"):
                defs.append((tok, "variable", ""))
        if tok.cls in ("p", "o"):
            depth += sum(tok.text.count(c) for c in "([{") - sum(tok.text.count(c) for c in ")]}")
            depth = max(depth, 0)
            continue
        if tok.text in ("def", "class") and tok.cls.startswith("k"):
            j = _next_ident(sig, i)
            if j is None:
                continue
            owner = frames[-1] if frames else None
            line_indent = _line_indent(sig, i)
            if tok.text == "class":
                defs.append((sig[j], "class", owner[1] if owner and owner[2] == "class" else ""))
                frames.append((line_indent, sig[j].text, "class"))
            else:
                in_class = owner is not None and owner[2] == "class"
                defs.append((sig[j], "method" if in_class else "function", owner[1] if in_class else ""))
                frames.append((line_indent, sig[j].text, "def"))
    return defs


def _line_indent(sig, i):
    """Column of the first significant token on sig[i]'s line (`async def`
    starts at `async`, not at `def`)."""
    line = sig[i].line
    while i > 0 and sig[i - 1].line == line:
        i -= 1
    return sig[i].col


SQL_OBJECTS = {
    "TABLE": "table", "VIEW": "view", "INDEX": "index", "FUNCTION": "function",
    "PROCEDURE": "procedure", "TYPE": "type", "TRIGGER": "trigger", "SEQUENCE": "sequence",
    "DOMAIN": "domain", "SCHEMA": "schema", "POLICY": "policy", "AGGREGATE": "aggregate",
}
SQL_CREATE_SKIP = {"OR", "REPLACE", "UNIQUE", "TEMP", "TEMPORARY", "UNLOGGED", "MATERIALIZED", "RECURSIVE"}
SQL_NAME_SKIP = {"IF", "NOT", "EXISTS", "CONCURRENTLY"}


def _defs_sql(sig):
    """CREATE [OR REPLACE ...] TABLE|FUNCTION|... [IF NOT EXISTS] [schema.]name.
    Matched on the words themselves, not on Pygments' classes, because
    the (Transact-SQL) lexer it picks for .sql files is erratic about them:
    TABLE comes out as a class name, REPLACE as a function, TYPE as a plain
    name. Names are lowercased (see CASE_INSENSITIVE)."""
    defs = []
    n = len(sig)
    for i, tok in enumerate(sig):
        if tok.text.upper() != "CREATE":
            continue
        j = i + 1
        while j < n and sig[j].text.upper() in SQL_CREATE_SKIP:
            j += 1
        if j >= n or sig[j].text.upper() not in SQL_OBJECTS:
            continue
        kind = SQL_OBJECTS[sig[j].text.upper()]
        j += 1
        while j < n and sig[j].text.upper() in SQL_NAME_SKIP:
            j += 1
        # schema-qualified (public.users): the name is the last part
        while j + 2 < n and sig[j + 1].text == "." and IDENT_RE.match(sig[j + 2].text):
            j += 2
        if j < n and IDENT_RE.match(sig[j].text) and sig[j].text.upper() not in ("ON", "AS"):
            defs.append((sig[j], kind, ""))
    return defs


def _defs_css(sig):
    """Custom properties: `--red: #FF6B5E;` defines --red, `var(--red)`
    refers to it. (Selectors aren't indexed - a class is "defined" by the
    HTML that uses it as much as by the CSS that styles it.)"""
    defs = []
    for i, tok in enumerate(sig):
        if tok.cls == "nv" and CSS_VAR_RE.match(tok.text) and i + 1 < len(sig) and sig[i + 1].text == ":":
            defs.append((tok, "property", ""))
    return defs


RULES = {
    "rust": _defs_rust,
    "ts": _defs_ts,
    "python": _defs_python,
    "java": _defs_java,
    "sql": _defs_sql,
    "css": _defs_css,
    "proto": _defs_proto,
    "wgsl": _defs_wgsl,
}


# How a use of a name has to be written to refer to a definition of a
# given kind ("shape" rules). Matching names alone drowns in false hits:
# terminaal has a `fn path(&self)`, so every local variable called `path`
# (800+ of them) "referred" to it; egui code passes a `ui` parameter to
# every function, and terminaal also has a `mod ui`; with an `enum Value {
# String(..) }` in a repo, every `String` type referred to that. But the
# syntax around a use usually says what it can be:
#   q - only ever used qualified: `x.method()`, `Self::new()`,
#       `Status::Active`, `api.posts` (see _qualified) - a bare name is a
#       local variable, a field, or something else entirely
#   n - the token right after it must start with one of these
#   b - same, but only checked for a bare (unqualified) use: a bare Rust
#       function is called (`path(..)`), a bare module is a path start
#       (`ui::Theme`) - while a qualified one may also be imported
#       (`use crate::util::path;`)
# So in Rust `json!({..})` is a macro call and matches only a macro_rules!
# definition, and `ui.label(..)` matches nothing. Kinds not listed match
# any use (types and constants turn up in too many positions to pin down).
# Java's methods aren't qualified-only: inside its class a method is
# called bare (implicit `this`). These rules are written into the index
# (as "shapes"), so code-nav.js applies exactly the same ones to a clicked
# name as this module does to references.
SHAPES = {
    "rust": {
        "variant": {"q": True},
        "method": {"q": True, "n": ["(", "::<"]},
        "fn": {"b": ["(", "::<"]},
        "mod": {"b": ["::"]},
        "macro": {"n": ["!"]},
    },
    "ts": {"variant": {"q": True}, "method": {"q": True}, "member": {"q": True}},
    "python": {"method": {"q": True}},
}
DEFAULT_SHAPES = {"variant": {"q": True}}


def shapes_for(family: str) -> dict:
    return SHAPES.get(family, DEFAULT_SHAPES)


def _qualified(prev: Tok) -> bool:
    """Whether a name is written qualified (`User::new`, `api.posts`),
    judged by the significant token in front of it."""
    return prev is not None and prev.cls in PUNCT_CLASSES and prev.text.endswith(QUALIFIER_SEPARATORS)


def _matches(kinds: set, family: str, qualified: bool, nxt: str) -> bool:
    """Whether a use of a name (qualified or not, followed by the token
    text nxt) can refer to at least one of its definitions, of these
    kinds - see SHAPES. Mirrored by usableDefs() in code-nav.js."""
    shapes = shapes_for(family)
    for kind in kinds:
        rule = shapes.get(kind, {})
        if rule.get("q") and not qualified:
            continue
        if "n" in rule and not nxt.startswith(tuple(rule["n"])):
            continue
        if "b" in rule and not qualified and not nxt.startswith(tuple(rule["b"])):
            continue
        return True
    return False


def _ref_name(tok: Tok, family: str):
    """The name a token would refer to, or None if it can't be a
    reference at all (not an identifier in this family's sense)."""
    if family == "css":
        return tok.text if tok.cls == "nv" and CSS_VAR_RE.match(tok.text) else None
    if not tok.is_ident():
        return None
    return tok.text.lower() if family in CASE_INSENSITIVE else tok.text


def component_name(path: str):
    """The component a single-file component defines, named after its
    file: web/src/lib/ActionLayer.svelte is `ActionLayer` - that's the
    name `import ActionLayer from './ActionLayer.svelte'` binds and
    `<ActionLayer />` uses (a capitalized Name.Tag, see Tok.is_ident). Only
    capitalized names, as Svelte requires of components: lowercase file
    names are things like SvelteKit's +page.svelte routes, which nothing
    refers to by name."""
    base = posixpath.basename(path)
    stem, ext = posixpath.splitext(base)
    if ext.lower() in COMPONENT_EXTENSIONS and IDENT_RE.match(stem) and stem[0].isupper():
        return stem
    return None


def build_index(files: list, pages: dict, highlighted_by_file: dict) -> dict:
    """Builds one project's code-navigation index.

    files is the source browser's file list (in its order), pages maps each
    file to its page's path relative to projects/ (what code-nav.js links
    to), highlighted_by_file is the HTML shown for each file - exactly what
    generate_source_pages already holds, fresh or reused.

    The index (all of it plain JSON, kept compact - Klar-Stack has ~280
    files):
      format   - INDEX_FORMAT
      files    - [[path, page, family or ""], ...]; everything else refers
                 to files by their position in this list
      ci       - families whose names are case-insensitive
      shapes   - {family: SHAPES rules}, for the families in symbols - so
                 code-nav.js decides what a clicked name can refer to by
                 exactly the rules references were collected by
      symbols  - {family: {name: {"d": [...], "r": [...]}}}, where
                   d = definitions, [[file, line, kind, container, preview], ...]
                   r = references, [[file, [line, line, ...]], ...]
                 A line listed in r holds one or more uses of the name
                 (not counting the definition itself). Previews for
                 references aren't stored - there are far too many of them;
                 code-nav.js reads them out of the page they're on.
    Output order is deterministic (file order, then line order, names
    sorted), so an unchanged project produces a byte-identical index and
    the workflow has nothing to commit for it."""
    parsed = {}
    defs = {}  # family -> name -> [def rows]
    for fi, path in enumerate(files):
        family = family_for(path)
        result = tokenize(highlighted_by_file.get(path) or "")
        if result is None or family is None:
            continue
        tokens, lines = result
        sig = significant(tokens)
        parsed[fi] = (family, sig)
        component = component_name(path)
        if component:
            # Defined by the file itself, not by any token in it, so
            # there's no name token to mark - it simply points at line 1.
            defs.setdefault(family, {}).setdefault(component, []).append(
                [fi, 1, "component", "", posixpath.basename(path)])
        for tok, kind, container in RULES[family](sig):
            tok.is_def = True
            name = tok.text.lower() if family in CASE_INSENSITIVE else tok.text
            preview = lines[tok.line - 1].strip() if tok.line - 1 < len(lines) else ""
            if len(preview) > PREVIEW_MAX:
                preview = preview[:PREVIEW_MAX - 1] + "…"
            defs.setdefault(family, {}).setdefault(name, []).append([fi, tok.line, kind, container, preview])

    kinds = {family: {name: {row[2] for row in rows} for name, rows in names.items()}
             for family, names in defs.items()}

    refs = {}  # family -> name -> {file: [lines]}
    for fi, (family, sig) in parsed.items():
        family_kinds = kinds.get(family)
        if not family_kinds:
            continue
        for i, tok in enumerate(sig):
            if tok.is_def:
                continue
            name = _ref_name(tok, family)
            if name is None or name not in family_kinds:
                continue
            qualified = _qualified(sig[i - 1] if i else None)
            nxt = sig[i + 1].text if i + 1 < len(sig) else ""
            if not _matches(family_kinds[name], family, qualified, nxt):
                continue
            by_file = refs.setdefault(family, {}).setdefault(name, {})
            lines_in_file = by_file.setdefault(fi, [])
            if not lines_in_file or lines_in_file[-1] != tok.line:
                lines_in_file.append(tok.line)

    symbols = {}
    for family in sorted(defs):
        symbols[family] = {}
        for name in sorted(defs[family]):
            entry = {"d": defs[family][name]}
            by_file = refs.get(family, {}).get(name)
            if by_file:
                entry["r"] = [[fi, by_file[fi]] for fi in sorted(by_file)]
            symbols[family][name] = entry

    return {
        "format": INDEX_FORMAT,
        "files": [[path, pages[path], family_for(path) or ""] for path in files],
        "ci": [f for f in CASE_INSENSITIVE if f in symbols],
        "shapes": {f: shapes_for(f) for f in symbols},
        "symbols": symbols,
    }


def dump_index(index: dict) -> str:
    """Compact JSON (no indentation - it's only ever read by code-nav.js),
    non-ASCII kept as-is (previews can contain any UTF-8)."""
    return json.dumps(index, ensure_ascii=False, separators=(",", ":")) + "\n"
