"""Parse a C++ translation unit into an IRModule.

This is a pure extraction pass — no filtering is applied here.
Filtering happens in filters.py after the full IR is built.
"""

from __future__ import annotations

import ctypes
import functools
import platform
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import clang
from clang import cindex
from clang.cindex import AccessSpecifier, AvailabilityKind, CursorKind

from tsujikiri.configurations import SourceConfig
from tsujikiri.ir import (
    IRBase,
    IRClass,
    IRConstructor,
    IREnum,
    IREnumValue,
    IRField,
    IRFunction,
    IRMethod,
    IRModule,
    IRParameter,
    IRUsingDeclaration,
)
from tsujikiri.tir import TIRModule, upgrade_module


def _bind_cursor_predicate(lib: object, symbol: str) -> Optional[Callable[..., int]]:
    """Bind a libclang ``unsigned f(CXCursor)`` predicate, or None if unavailable.

    The repo supports clang 19-22; a symbol missing from an older libclang makes
    this return None so the caller falls back to a token scan.
    """
    if not hasattr(lib, symbol):
        return None
    fn = getattr(lib, symbol)
    fn.argtypes = [cindex.Cursor]
    fn.restype = ctypes.c_uint
    return fn


_CLANG_IS_INLINE_NAMESPACE = _bind_cursor_predicate(cindex.conf.lib, "clang_Cursor_isInlineNamespace")


def _to_camel_case(string: str) -> str:
    parts = string.split("_")
    return parts[0] + "".join(f"{x[0].title()}{x[1:]}" for x in parts[1:] if x)


def _source_file(cursor) -> Optional[str]:
    location = cursor.location
    if location and location.file:
        return location.file.name
    return None


def _get_default_value(cursor, tokens: Optional[List] = None) -> Optional[str]:
    """Return the raw C++ default expression for a parameter cursor, or None.

    libclang does not expose a dedicated default-value API, so we scan the
    parameter cursor's token stream for a ``=`` token and collect everything
    that follows it within the cursor's extent.  *tokens* may carry an
    already-materialised token list to avoid re-tokenising the cursor.
    """
    if tokens is None:
        tokens = list(cursor.get_tokens())
    for i, tok in enumerate(tokens):
        if tok.spelling == "=":
            rest = [t.spelling for t in tokens[i + 1 :]]
            return " ".join(rest).strip() if rest else None
    return None


_WS_RE = re.compile(r"\s+")
_SCOPE_RE = re.compile(r"\s*::\s*")
_QUAL_SCOPE_RE = re.compile(r"\b(const|volatile)::")
_ANGLE_OPEN_RE = re.compile(r"\s*<\s*")
_ANGLE_CLOSE_RE = re.compile(r"\s+>")
_ANGLE_CLOSE2_RE = re.compile(r"\s+>>")
_COMMA_RE = re.compile(r"\s*,\s*")
_PAREN_OPEN_RE = re.compile(r"\(\s*")
_PAREN_CLOSE_RE = re.compile(r"\s+\)")
_RREF_RE = re.compile(r"\s*&&")
_LREF_RE = re.compile(r"\s*&")
_STAR_RE = re.compile(r"\s*\*")


@functools.lru_cache(maxsize=None)
def _normalize_type_spelling(spelling: str) -> str:
    """Return a stable C++ type spelling independent of libclang token spacing.

    Pure over *spelling*, so the result is memoised: the same handful of type
    strings recur across every cursor in a translation unit.
    """
    s = _WS_RE.sub(" ", spelling).strip()
    if not s:
        return s

    s = _SCOPE_RE.sub("::", s)
    # Preserve the space between qualifiers and a leading global qualifier:
    # ``const ::std::string`` is valid, ``const::std::string`` is not.
    s = _QUAL_SCOPE_RE.sub(r"\1 ::", s)

    s = _ANGLE_OPEN_RE.sub("<", s)
    s = _ANGLE_CLOSE_RE.sub(">", s)
    s = _ANGLE_CLOSE2_RE.sub(">>", s)
    s = _COMMA_RE.sub(", ", s)
    s = _PAREN_OPEN_RE.sub("(", s)
    s = _PAREN_CLOSE_RE.sub(")", s)

    s = _RREF_RE.sub(" __RREF__", s)
    s = _LREF_RE.sub(" &", s)
    s = s.replace("__RREF__", "&&")
    s = _STAR_RE.sub(" *", s)
    return _WS_RE.sub(" ", s).strip()


def _type_from_tokens(cursor, tokens: Optional[List] = None) -> str:
    """Extract parameter type spelling from source tokens.

    Works around a libclang bug where some parameter types in constructors
    with initializer lists using std::move are reported with the wrong type
    (e.g. 'int' instead of 'std::string'). Source tokens are always correct.
    *tokens* may carry an already-materialised token list.
    """
    name = cursor.spelling
    if tokens is None:
        tokens = list(cursor.get_tokens())
    if not name or not tokens:
        return _normalize_type_spelling(cursor.type.spelling)
    for i, tok in enumerate(tokens):
        if tok.spelling == name:
            if i == 0:
                return _normalize_type_spelling(cursor.type.spelling)
            raw = " ".join(t.spelling for t in tokens[:i])
            return _normalize_type_spelling(raw) or _normalize_type_spelling(cursor.type.spelling)
    return _normalize_type_spelling(cursor.type.spelling)


def _param_types_from_fn_tokens(cursor) -> List[str]:
    """Extract all parameter type spellings from a function cursor's token stream.

    Fallback for a libclang 19 bug where PARM_DECL children of unnamed parameters
    whose type is a complex template (e.g. ::std::function<T(U...)>) are given
    a zero source extent and empty token stream, making _type_from_tokens unusable.
    """
    tokens = list(cursor.get_tokens())
    name = cursor.spelling
    start = -1
    for i, tok in enumerate(tokens):
        if tok.spelling == name:
            if i + 1 < len(tokens) and tokens[i + 1].spelling == "(":
                start = i + 2
                break
    if start < 0:
        return []

    params: List[str] = []
    current: List[str] = []
    depth_paren = 0
    depth_angle = 0

    for tok in tokens[start:]:
        s = tok.spelling
        if s == "<":
            depth_angle += 1
            current.append(s)
        elif s == ">":
            depth_angle -= 1
            current.append(s)
        elif s == "(":
            depth_paren += 1
            current.append(s)
        elif s == ")":
            if depth_paren == 0 and depth_angle == 0:
                if current:
                    raw = " ".join(current)
                    normalized = _normalize_type_spelling(raw)
                    if normalized:
                        params.append(normalized)
                break
            depth_paren -= 1
            current.append(s)
        elif s == "," and depth_paren == 0 and depth_angle == 0:
            raw = " ".join(current)
            normalized = _normalize_type_spelling(raw)
            if normalized:
                params.append(normalized)
            current = []
        else:
            current.append(s)

    return params


def _split_children(cursor) -> Tuple[List, List]:
    """Return the (PARM_DECL, ANNOTATE_ATTR) children of a function-like cursor.

    Walks the children once and reads each kind once: every cursor property
    access pays a null-cursor guard FFI call in libclang's bindings.
    """
    params: List = []
    annotate_attrs: List = []
    for child in cursor.get_children():
        kind = child.kind
        if kind == CursorKind.PARM_DECL:
            params.append(child)
        elif kind == CursorKind.ANNOTATE_ATTR:
            annotate_attrs.append(child)
    return params, annotate_attrs


def _parse_parameters(cursor, params: Optional[List] = None) -> List[IRParameter]:
    # Use PARM_DECL children and token-based type extraction to avoid a
    # libclang bug where constructors with initializer lists using std::move
    # cause parameter types to be reported incorrectly via cursor.type.spelling.
    # *params* may carry the cursor's already-collected PARM_DECL children.
    if params is None:
        params = [arg for arg in cursor.get_children() if arg.kind == CursorKind.PARM_DECL]
    args = params
    # Tokenise each parameter exactly once and thread the list through to
    # _type_from_tokens and _get_default_value below.
    arg_tokens = [list(arg.get_tokens()) for arg in args]

    # libclang 19 bug: unnamed PARM_DECL children whose type is a complex template
    # (e.g. ::std::function<T(U...)>) get a zero source extent and empty token
    # stream, so _type_from_tokens falls back to cursor.type.spelling which also
    # returns the wrong type ('int'). In that case we fall back to parsing the
    # parent function cursor's token stream.
    zero_extent_unnamed = [not arg.spelling and not toks for arg, toks in zip(args, arg_tokens)]
    fallback_types: List[str] = _param_types_from_fn_tokens(cursor) if any(zero_extent_unnamed) else []

    result: List[IRParameter] = []
    for i, (arg, toks) in enumerate(zip(args, arg_tokens)):
        if zero_extent_unnamed[i] and i < len(fallback_types):
            type_spelling = fallback_types[i]
        else:
            type_spelling = _type_from_tokens(arg, tokens=toks)
        result.append(
            IRParameter(
                name=arg.spelling,
                type_spelling=type_spelling,
                default_value=_get_default_value(arg, tokens=toks),
            )
        )
    return result


# ---------------------------------------------------------------------------
# Attribute extraction — source-text scanning
# ---------------------------------------------------------------------------

# Matches [[content]] where content has no unbalanced brackets.
_ATTR_BLOCK_RE = re.compile(r"\[\[([^\[\]]+?)\]\]")

# One or more ``[[...]]`` blocks at the very start of a line.
_LEADING_ATTRS_RE = re.compile(r"\s*(?:\[\[[^\[\]]+?\]\]\s*)+")

# ``clang::annotate("<spec>")`` is an alias for the ``[[<spec>]]`` attribute.
# libclang surfaces it as an ANNOTATE_ATTR child cursor (whose spelling is the
# unescaped payload) rather than through the source text, so _collect_attr_blocks
# drops the raw source form and _get_attributes re-adds the payload.
_ANNOTATE_RE = re.compile(r"clang::annotate\b")

# Per-parse file cache to avoid re-reading the same file for each cursor.
_SOURCE_CACHE: Dict[str, List[str]] = {}


@functools.lru_cache(maxsize=1)
def _get_sdk_path() -> Optional[str]:
    """Return the macOS SDK path from ``xcrun``, or None if unavailable.

    Constant for the life of the process, so the subprocess runs at most once
    instead of once per source file.
    """
    try:
        return subprocess.check_output(["xcrun", "--show-sdk-path"], text=True, stderr=subprocess.DEVNULL).strip()
    except (subprocess.SubprocessError, FileNotFoundError):
        return None


def _reset_caches() -> None:
    """Clear every module-level parse cache. Used to isolate tests."""
    _SOURCE_CACHE.clear()
    _get_sdk_path.cache_clear()
    _normalize_type_spelling.cache_clear()


def _read_source_lines(file_path: str) -> List[str]:
    """Return cached source lines for *file_path*."""
    if file_path not in _SOURCE_CACHE:
        try:
            with open(file_path, encoding="utf-8", errors="replace") as f:
                _SOURCE_CACHE[file_path] = f.readlines()
        except OSError:
            _SOURCE_CACHE[file_path] = []
    return _SOURCE_CACHE[file_path]


def _collect_attr_blocks(text: str) -> List[str]:
    """Return attribute name strings found in ``[[...]]`` blocks in *text*.

    A single block ``[[a, b]]`` yields two entries.  ``clang::annotate(...)``
    entries are omitted — libclang reports them as ANNOTATE_ATTR child cursors
    instead, so _get_attributes picks up their payload separately.  The text is
    assumed to not start inside a line comment; callers are responsible for that
    check.
    """
    result = []
    for m in _ATTR_BLOCK_RE.finditer(text):
        for part in _split_attr_list(m.group(1)):
            part = part.strip()
            if not part or _ANNOTATE_RE.match(part):
                continue
            result.append(part)
    return result


def _split_attr_list(text: str) -> List[str]:
    """Split an attribute list on commas outside parentheses and string literals.

    ``ns::a, ns::b("x, y", "z")`` yields ``["ns::a", ' ns::b("x, y", "z")']``.
    """
    parts: List[str] = []
    depth = 0
    quote = ""
    escaped = False
    start = 0
    for i, ch in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return parts


def _get_attributes(cursor, annotate_attrs: Optional[List] = None) -> List[str]:
    """Extract C++ ``[[...]]`` attribute contents by scanning source text.

    Covers the three practical placements:

    * Leading on the same line: ``[[attr]] void method()``
    * Trailing on the same line: ``void method() [[attr]]``
    * Leading on its own previous line::

        [[attr]]
        void method();

    libclang does not expose custom namespace attributes as child cursors, so we parse the source text directly.
    ``[[clang::annotate("<spec>")]]`` is the exception: libclang exposes it as an
    ANNOTATE_ATTR child cursor, so its (unescaped) payload is collected here and
    treated as the attribute spec itself.  *annotate_attrs* may carry the
    cursor's already-collected ANNOTATE_ATTR children to avoid walking them again.
    """
    source_file = cursor.location.file
    if source_file is None:
        return []

    lines = _read_source_lines(source_file.name)
    if not lines:
        return []

    # cursor.extent builds a fresh SourceRange on every access; bind it once.
    extent_start = cursor.extent.start
    extent_end = cursor.extent.end
    start_line = extent_start.line  # 1-indexed
    end_line = extent_end.line  # 1-indexed
    start_col = extent_start.column  # 1-indexed
    end_col = extent_end.column  # 1-indexed

    attrs: List[str] = []

    # Text before the cursor start on the same line (leading attr, same line)
    before = lines[start_line - 1][: start_col - 1]
    attrs.extend(_collect_attr_blocks(before))

    # clang 21+ may extend the cursor extent to include an attribute-only line
    # before the declaration, making start_line the attribute line and start_col
    # point past the "[[". In that case "before" misses the "[["; scan the full
    # start line when it contains "[[" that "before" did not capture.
    # A single-line declaration (``[[attr]] void f();``) contains a terminator,
    # so only the attribute blocks leading the line are taken in that case.
    full_start = lines[start_line - 1]
    if "[[" in full_start and "[[" not in before:
        if not any(c in full_start for c in (";", "{", "}")):
            attrs.extend(_collect_attr_blocks(full_start))
        else:
            leading = _LEADING_ATTRS_RE.match(full_start)
            if leading:
                attrs.extend(_collect_attr_blocks(leading.group(0)))

    # Text after the cursor end on the same line (trailing attr)
    after = lines[end_line - 1][end_col - 1 :]
    attrs.extend(_collect_attr_blocks(after))

    # Previous line — only scan if it contains [[ and no statement terminators
    # (;, {, }) so we don't accidentally pick up attributes from sibling decls.
    if start_line > 1:
        prev = lines[start_line - 2]
        has_bracket = "[[" in prev
        has_terminator = any(c in prev for c in (";", "{", "}"))
        # Skip if [[ is inside a line comment
        bracket_pos = prev.find("[[")
        comment_pos = prev.find("//")
        inside_comment = has_bracket and comment_pos != -1 and comment_pos < bracket_pos
        if has_bracket and not has_terminator and not inside_comment:
            attrs.extend(_collect_attr_blocks(prev))

    # ``[[clang::annotate("<spec>")]]`` is exposed by libclang as an
    # ANNOTATE_ATTR child cursor whose spelling is the *unescaped* payload.
    # Treat that payload as the attribute spec itself, making annotate(...) an
    # alias for ``[[...]]``.  Reading it from the cursor (rather than the source
    # text) also covers placements the scanner cannot see, such as
    # ``class [[clang::annotate("skip")]] Name`` and enum/enumerator attributes.
    if annotate_attrs is None:
        annotate_attrs = [child for child in cursor.get_children() if child.kind == CursorKind.ANNOTATE_ATTR]
    for child in annotate_attrs:
        if child.spelling:
            attrs.append(child.spelling)

    return attrs


def _is_deleted(cursor, tokens: Optional[List] = None) -> bool:
    """Return True if the cursor's declaration has '= delete'.

    *tokens* may carry an already-materialised token list.
    """
    if tokens is None:
        tokens = list(cursor.get_tokens())
    for i, tok in enumerate(tokens):
        if tok.spelling == "=" and i + 1 < len(tokens) and tokens[i + 1].spelling == "delete":
            return True
    return False


def _is_deprecated(cursor) -> bool:
    """Return True if the cursor is marked as deprecated."""
    return cursor.availability == AvailabilityKind.DEPRECATED


def _get_deprecation_message(cursor) -> Optional[str]:
    """Return the deprecation message if present, or None.

    Scans source text for [[deprecated("msg")]] or __attribute__((deprecated("msg"))) patterns.
    """
    # Scan source text for deprecated("msg") pattern
    source_file = cursor.location.file
    if source_file is None:
        return None
    lines = _read_source_lines(source_file.name)
    if not lines:
        return None
    start_line = cursor.extent.start.line
    # Check current and previous lines for deprecated message
    check_range = range(max(0, start_line - 3), min(len(lines), start_line + 1))
    for idx in check_range:
        line = lines[idx]
        m = re.search(r'deprecated\s*\(\s*"([^"]*)"\s*\)', line)
        if m:
            return m.group(1)
    return None


_DOC_COMMAND_RE = re.compile(r"^[@\\](\w+)\b[ \t]*(.*)$")


def _strip_comment_markers(raw: str) -> List[str]:
    """Strip C/C++ comment delimiters from a raw comment, returning content lines.

    Handles ``///``, ``//!``, ``//``, ``/** ... */``, ``/*! ... */``, their
    trailing-member ``<`` forms (``///<``, ``/**< ... */``) and the per-line
    leading ``*`` convention. Returned lines keep their interior text
    but have surrounding markers and a single leading space removed.
    """
    text = raw.strip()
    if text.startswith("/*"):
        # Block comment: drop the opening /** or /*! or /* and trailing */.
        text = text[2:]
        if text.startswith(("*", "!")):
            text = text[1:]
            if text.startswith("<"):
                text = text[1:]
        if text.endswith("*/"):
            text = text[:-2]
        lines = []
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("*"):
                stripped = stripped[1:]
                if stripped.startswith(" "):
                    stripped = stripped[1:]
            lines.append(stripped.rstrip())
        return lines
    # Line comments: strip leading // / //! / /// markers per line.
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("//"):
            stripped = stripped[2:]
            if stripped.startswith(("/", "!")):
                stripped = stripped[1:]
                if stripped.startswith("<"):
                    stripped = stripped[1:]
            if stripped.startswith(" "):
                stripped = stripped[1:]
        lines.append(stripped.rstrip())
    return lines


def _parse_doc_comment(raw: Optional[str]) -> Tuple[Optional[str], Dict[str, str], Optional[str]]:
    """Parse a raw C++ doc comment into ``(description, {param: desc}, return_desc)``.

    Recognises Doxygen/Javadoc ``@brief``/``@param``/``@return`` style commands
    (both ``@`` and ``\\`` prefixes). The description is the leading free text
    (or the ``@brief`` body when no leading text precedes any command).
    Continuation lines are appended to the command currently being read.
    """
    if not raw:
        return None, {}, None
    lines = _strip_comment_markers(raw)

    description_parts: List[str] = []
    brief_parts: List[str] = []
    params: Dict[str, List[str]] = {}
    return_parts: List[str] = []
    # current target: ("desc"|"brief"|"return"|"param"<name>|None)
    current: Optional[Tuple[str, Optional[str]]] = ("desc", None)

    def _append(fragment: str) -> None:
        if current is None:
            return
        kind, key = current
        if kind == "desc":
            description_parts.append(fragment)
        elif kind == "brief":
            brief_parts.append(fragment)
        elif kind == "return":
            return_parts.append(fragment)
        else:  # kind == "param"
            params.setdefault(key or "", []).append(fragment)

    for line in lines:
        command = _DOC_COMMAND_RE.match(line.strip())
        if command:
            name = command.group(1).lower()
            rest = command.group(2).strip()
            if name == "brief":
                current = ("brief", None)
                if rest:
                    brief_parts.append(rest)
            elif name in ("return", "returns", "result"):
                current = ("return", None)
                if rest:
                    return_parts.append(rest)
            elif name in ("param", "parameter"):
                # Drop an optional Doxygen direction specifier (``[in]``,
                # ``[out]``, ``[in,out]``) that may precede the parameter name.
                rest = re.sub(r"^\[[^\]]*\]\s*", "", rest)
                parts = rest.split(None, 1)
                if parts:
                    pname = parts[0]
                    pdesc = parts[1].strip() if len(parts) > 1 else ""
                    current = ("param", pname)
                    if pdesc:
                        params.setdefault(pname, []).append(pdesc)
                else:
                    current = None
            else:
                # Unknown command (e.g. @note, @see): stop accumulating text.
                current = None
            continue
        if not line.strip():
            # Blank line ends the current block but preserves gathered text.
            if current and current[0] == "desc":
                continue
            current = current if current and current[0] == "desc" else None
            continue
        _append(line.strip())

    description = " ".join(p for p in description_parts if p).strip()
    if not description:
        description = " ".join(p for p in brief_parts if p).strip()
    param_docs = {name: " ".join(parts).strip() for name, parts in params.items() if " ".join(parts).strip()}
    return_desc = " ".join(return_parts).strip() or None
    return (description or None), param_docs, return_desc


def _extract_docs(cursor) -> Tuple[Optional[str], Dict[str, str], Optional[str]]:
    """Return ``(doc, {param: desc}, return_doc)`` extracted from *cursor*'s comment."""
    raw = cursor.raw_comment
    if raw:
        return _parse_doc_comment(raw)
    brief = cursor.brief_comment
    return (brief or None), {}, None


def _apply_param_docs(params: List[IRParameter], param_docs: Dict[str, str]) -> None:
    """Attach parsed ``@param`` descriptions to matching parameters by name."""
    if not param_docs:
        return
    for param in params:
        desc = param_docs.get(param.name)
        if desc:
            param.doc = desc


def _is_noexcept(cursor) -> bool:
    kind = cursor.exception_specification_kind
    return kind in (
        cindex.ExceptionSpecificationKind.BASIC_NOEXCEPT,
        cindex.ExceptionSpecificationKind.COMPUTED_NOEXCEPT,
    )


def _is_explicit(cursor, tokens: Optional[List] = None) -> bool:
    """Return True if the cursor has the explicit specifier (checked via tokens).

    *tokens* may carry an already-materialised token list.
    """
    if tokens is None:
        tokens = list(cursor.get_tokens())
    return any(tok.spelling == "explicit" for tok in tokens)


_RECORD_KINDS = (CursorKind.UNION_DECL, CursorKind.STRUCT_DECL, CursorKind.CLASS_DECL)


def _field_decl_type_hashes(children) -> set:
    """Return the declaration hashes of the types of the FIELD_DECLs in *children*."""
    return {child.type.get_declaration().hash for child in children if child.kind == CursorKind.FIELD_DECL}


def _is_anonymous_member_record(child, field_decl_type_hashes: set) -> bool:
    """Return True if *child* is a truly anonymous union/struct member.

    libclang exposes ``union { int a; };`` as a record child with no matching
    ``FIELD_DECL``, whereas ``union { int a; } u;`` yields both the record and a
    ``FIELD_DECL`` named ``u``.  Comparing the record's hash against the
    declaration hashes of its sibling fields separates the two cases; the
    spelling cannot be used because libclang reports both as
    ``"(anonymous union at path:line:col)"``.
    """
    return child.kind in _RECORD_KINDS and child.is_anonymous() and child.hash not in field_decl_type_hashes


def _field_from_cursor(cursor, is_static: bool = False) -> IRField:
    field_doc, _fp, _fr = _extract_docs(cursor)
    return IRField(
        name=cursor.spelling,
        type_spelling=cursor.type.spelling,
        is_const="const" in cursor.type.spelling,
        is_static=is_static,
        attributes=_get_attributes(cursor),
        doc=field_doc,
    )


def _anonymous_member_fields(cursor) -> List[IRField]:
    """Return the fields of an anonymous union/struct member, flattened.

    C++ injects the names declared inside an anonymous member into the
    enclosing class scope, so these become plain fields of the parent class.
    Recursion handles an anonymous struct nested inside an anonymous union,
    whose names are injected all the way up.
    """
    children = list(cursor.get_children())
    field_decl_type_hashes = _field_decl_type_hashes(children)
    fields: List[IRField] = []
    for child in children:
        if child.kind == CursorKind.FIELD_DECL:
            fields.append(_field_from_cursor(child))
        elif _is_anonymous_member_record(child, field_decl_type_hashes):
            fields.extend(_anonymous_member_fields(child))
    return fields


def _canonicalize_operator(spelling: str, num_params: int, *, is_member: bool = True) -> str:
    """Return a canonical operator type string, disambiguating unary/binary cases.

    A free operator declares its left-hand operand as an extra leading
    parameter, so *num_params* is normalised to the member convention before
    dispatch: free ``operator-(const Foo&)`` is unary while free
    ``operator-(const Foo&, const Foo&)`` is binary.
    """
    arity = num_params if is_member else max(num_params - 1, 0)
    if spelling in ("operator-", "operator+") and arity == 0:
        return f"{spelling}unary"
    if spelling == "operator++" and arity == 0:
        return "operator++prefix"
    if spelling == "operator++" and arity == 1:
        return "operator++postfix"
    if spelling == "operator--" and arity == 0:
        return "operator--prefix"
    if spelling == "operator--" and arity == 1:
        return "operator--postfix"
    return spelling


def _access_str(access_specifier) -> str:
    if access_specifier == AccessSpecifier.PUBLIC:
        return "public"
    if access_specifier == AccessSpecifier.PROTECTED:
        return "protected"
    return "private"


def _is_scoped_enum(cursor) -> bool:
    """Return True if the enum is declared as 'enum class' or 'enum struct'."""
    after_enum = False
    for tok in cursor.get_tokens():
        if after_enum:
            return tok.spelling in ("class", "struct")
        if tok.spelling == "enum":
            after_enum = True
    return False


def _is_anonymous_enum(cursor) -> bool:
    """Return True if the enum is anonymous (has no user-defined name)."""
    # libclang Python reports anonymous types with spellings like
    # "(unnamed enum at /path/file.hpp:17:1)" rather than empty string.
    s = cursor.spelling
    return not s or s.startswith("(") or "unnamed" in s


def _is_inherited_enumerator_comment(cursor, previous) -> bool:
    """Return True if libclang handed *cursor* the doc comment of the *previous* enumerator.

    libclang attaches a leading doc comment to every following enumerator up to the
    next comment (``/// a`` above ``A, B`` documents both).  The comment is only
    genuinely B's own when another comment starts between the two enumerators.
    """
    if previous is None or not cursor.raw_comment or cursor.raw_comment != previous.raw_comment:
        return False
    lines = _read_source_lines(cursor.location.file.name)
    end = previous.extent.end
    start = cursor.extent.start
    if end.line == start.line:
        gap = lines[end.line - 1][end.column - 1 : start.column - 1]
    else:
        gap_lines = [lines[end.line - 1][end.column - 1 :], *lines[end.line : start.line - 1]]
        gap_lines.append(lines[start.line - 1][: start.column - 1])
        # A trailing ``///<`` comment on the previous enumerator's line belongs to it.
        gap_lines[0] = re.sub(r"(//[/!]<|/\*[*!]<).*", "", gap_lines[0])
        gap = "\n".join(gap_lines)
    return "//" not in gap and "/*" not in gap


def _is_explicit_enumerator(cursor) -> bool:
    """Return True if the enumerator pins its own integer value.

    ``A = 4`` and ``Flag = 1 << 3`` are explicit.  An enumerator without an
    initializer is not, and neither is one whose initializer names another
    enumerator (``Last = Count - 1``, ``All = A | B``): its value is derived and
    only moves because the enumerator it refers to moved.
    """
    initializers = [child for child in cursor.get_children() if child.kind.is_expression()]
    if not initializers:
        return False
    for initializer in initializers:
        for node in initializer.walk_preorder():
            if node.kind == CursorKind.DECL_REF_EXPR:
                referenced = node.referenced
                if referenced is not None and referenced.kind == CursorKind.ENUM_CONSTANT_DECL:
                    return False
    return True


def _parse_enum(cursor, namespace: str) -> IREnum:
    is_anonymous = _is_anonymous_enum(cursor)
    name = cursor.spelling if not is_anonymous else f"__anon_enum_{cursor.location.line}"
    qualified = f"{namespace}::{name}" if namespace else name
    values = []
    annotate_attrs = []
    previous = None
    for child in cursor.get_children():
        kind = child.kind
        if kind == CursorKind.ANNOTATE_ATTR:
            annotate_attrs.append(child)
        elif kind == CursorKind.ENUM_CONSTANT_DECL:
            value_doc = None if _is_inherited_enumerator_comment(child, previous) else _extract_docs(child)[0]
            previous = child
            values.append(
                IREnumValue(
                    name=child.spelling,
                    value=child.enum_value,
                    attributes=_get_attributes(child),
                    doc=value_doc,
                    is_explicit=_is_explicit_enumerator(child),
                )
            )
    deprecated = _is_deprecated(cursor)
    enum_doc, _ep, _er = _extract_docs(cursor)
    return IREnum(
        name=name,
        qualified_name=qualified,
        values=values,
        is_scoped=_is_scoped_enum(cursor),
        is_anonymous=is_anonymous,
        is_deprecated=deprecated,
        deprecation_message=_get_deprecation_message(cursor) if deprecated else None,
        attributes=_get_attributes(cursor, annotate_attrs=annotate_attrs),
        doc=enum_doc,
    )


def _parse_class(cursor, namespace: str, parent_name: Optional[str] = None) -> IRClass:
    class_name = cursor.spelling
    if parent_name:
        qualified = f"{parent_name}::{class_name}"
        var_name = _to_camel_case(f"class_{parent_name}_{class_name}")
    else:
        qualified = f"{namespace}::{class_name}" if namespace else class_name
        var_name = _to_camel_case(f"class_{class_name}")

    # Walk the cursor's children once; every section below reuses this list, so
    # iteration order — and therefore IR ordering — is exactly as before.  Each
    # cursor property access pays a null-cursor guard FFI call in libclang's
    # bindings, so the kinds are read once as well.
    children = list(cursor.get_children())
    kinds = [child.kind for child in children]

    ir_class = IRClass(
        name=class_name,
        qualified_name=qualified,
        namespace=namespace,
        variable_name=var_name,
        parent_class=parent_name,
        source_file=_source_file(cursor),
        attributes=_get_attributes(
            cursor, annotate_attrs=[c for c, kind in zip(children, kinds) if kind == CursorKind.ANNOTATE_ATTR]
        ),
        doc=_extract_docs(cursor)[0],
    )

    # --- Bases ---
    for child, kind in zip(children, kinds):
        if kind == CursorKind.CXX_BASE_SPECIFIER:
            ir_class.bases.append(
                IRBase(
                    qualified_name=child.type.get_canonical().spelling,
                    access=_access_str(child.access_specifier),
                )
            )

    # --- Methods ---
    methods_by_name: Dict[str, list] = defaultdict(list)
    for child, kind in zip(children, kinds):
        if kind == CursorKind.CXX_METHOD:
            methods_by_name[child.spelling].append(child)

    for cursors in methods_by_name.values():
        is_overload = len(cursors) > 1
        for m in cursors:
            m_params, m_annotate_attrs = _split_children(m)
            params = _parse_parameters(m, params=m_params)
            m_spelling = m.spelling
            m_access = m.access_specifier
            is_op = m_spelling.startswith("operator") and not m_spelling[len("operator") :].isalpha()
            op_type = _canonicalize_operator(m_spelling, len(params)) if is_op else None
            deprecated = _is_deprecated(m)
            is_varargs = m.type.is_function_variadic()
            m_doc, m_param_docs, m_return_doc = _extract_docs(m)
            _apply_param_docs(params, m_param_docs)
            method = IRMethod(
                name=m_spelling,
                spelling=m_spelling,
                qualified_name=f"{qualified}::{m_spelling}",
                return_type=m.result_type.spelling,
                parameters=params,
                is_static=m.is_static_method(),
                is_const=m.is_const_method(),
                is_virtual=m.is_virtual_method(),
                is_pure_virtual=m.is_pure_virtual_method(),
                is_noexcept=_is_noexcept(m),
                is_varargs=is_varargs,
                is_overload=is_overload,
                is_operator=is_op,
                operator_type=op_type,
                source_file=_source_file(m),
                is_deprecated=deprecated,
                deprecation_message=_get_deprecation_message(m) if deprecated else None,
                attributes=_get_attributes(m, annotate_attrs=m_annotate_attrs),
                doc=m_doc,
                return_doc=m_return_doc,
            )
            # Collect public and protected methods; protected methods are suppressed by default
            if m_access == AccessSpecifier.PUBLIC:
                ir_class.methods.append(method)
            elif m_access == AccessSpecifier.PROTECTED:
                method.access = "protected"
                ir_class.methods.append(method)

    # --- Conversion operators ---
    for child, kind in zip(children, kinds):
        if kind == CursorKind.CONVERSION_FUNCTION and child.access_specifier == AccessSpecifier.PUBLIC:
            deprecated = _is_deprecated(child)
            conv_spelling = child.spelling
            conv_target = child.result_type.spelling
            conv_doc, _conv_param_docs, conv_return_doc = _extract_docs(child)
            method = IRMethod(
                name=conv_spelling,
                spelling=conv_spelling,
                qualified_name=f"{qualified}::{conv_spelling}",
                return_type=conv_target,
                parameters=[],
                is_static=False,
                is_const=child.is_const_method(),
                is_virtual=child.is_virtual_method(),
                is_pure_virtual=child.is_pure_virtual_method(),
                is_noexcept=_is_noexcept(child),
                is_overload=False,
                is_operator=True,
                operator_type=conv_spelling,  # e.g. "operator bool"
                is_conversion_operator=True,
                conversion_target_type=conv_target,
                source_file=_source_file(child),
                is_deprecated=deprecated,
                deprecation_message=_get_deprecation_message(child) if deprecated else None,
                attributes=_get_attributes(child),
                doc=conv_doc,
                return_doc=conv_return_doc,
            )
            ir_class.methods.append(method)

    # --- Constructors ---
    all_ctors = [c for c, kind in zip(children, kinds) if kind == CursorKind.CONSTRUCTOR]
    # Walk, tokenise, parse parameters and the deleted flag once per constructor:
    # the copy/move detection below and the public-constructor list both need them.
    ctor_children = [_split_children(c) for c in all_ctors]
    ctor_tokens = [list(c.get_tokens()) for c in all_ctors]
    ctor_params = [_parse_parameters(c, params=ch[0]) for c, ch in zip(all_ctors, ctor_children)]
    ctor_deleted = [_is_deleted(c, tokens=toks) for c, toks in zip(all_ctors, ctor_tokens)]

    # Detect deleted copy/move constructors for move-only type inference
    class_name_for_ctor = class_name
    for ctor, params, deleted in zip(all_ctors, ctor_params, ctor_deleted):
        if len(params) == 1:
            t = params[0].type_spelling
            # Copy constructor: takes const ClassName& or ClassName const&
            if (
                f"const {class_name_for_ctor} &" in t
                or f"{class_name_for_ctor} const &" in t
                or t.strip() == f"const {class_name_for_ctor} &"
            ):
                if deleted or ctor.access_specifier != AccessSpecifier.PUBLIC:
                    ir_class.has_deleted_copy_constructor = True
            # Move constructor: takes ClassName&&
            elif f"{class_name_for_ctor} &&" in t or f"{class_name_for_ctor}&&" in t:
                if deleted or ctor.access_specifier != AccessSpecifier.PUBLIC:
                    ir_class.has_deleted_move_constructor = True

    public_ctors = [
        (c, params, ch, toks)
        for c, params, ch, toks, deleted in zip(all_ctors, ctor_params, ctor_children, ctor_tokens, ctor_deleted)
        if c.access_specifier == AccessSpecifier.PUBLIC and not deleted
    ]
    is_ctor_overload = len(public_ctors) > 1
    for ctor, ctor_parameters, ctor_ch, ctor_toks in public_ctors:
        deprecated = _is_deprecated(ctor)
        ctor_doc, ctor_param_docs, ctor_return_doc = _extract_docs(ctor)
        _apply_param_docs(ctor_parameters, ctor_param_docs)
        ir_class.constructors.append(
            IRConstructor(
                parameters=ctor_parameters,
                is_overload=is_ctor_overload,
                is_noexcept=_is_noexcept(ctor),
                is_explicit=_is_explicit(ctor, tokens=ctor_toks),
                is_varargs=ctor.type.is_function_variadic(),
                is_deprecated=deprecated,
                deprecation_message=_get_deprecation_message(ctor) if deprecated else None,
                attributes=_get_attributes(ctor, annotate_attrs=ctor_ch[1]),
                doc=ctor_doc,
                return_doc=ctor_return_doc,
            )
        )

    # --- Virtual / abstract class flags ---
    ir_class.has_virtual_methods = any(m.is_virtual for m in ir_class.methods)
    ir_class.is_abstract = any(m.is_pure_virtual for m in ir_class.methods)

    # --- Class-level deprecation ---
    ir_class.is_deprecated = _is_deprecated(cursor)
    if ir_class.is_deprecated:
        ir_class.deprecation_message = _get_deprecation_message(cursor)

    # --- Fields ---
    # Derive access from CXX_ACCESS_SPEC_DECL nodes rather than trusting
    # FIELD_DECL.access_specifier directly.  libclang 16 on Linux misreports
    # the access specifier of private fields that have in-class default member
    # initialisers (e.g. `std::string name_ = "entity";`), causing them to
    # appear as PUBLIC.  CXX_ACCESS_SPEC_DECL cursors always carry the correct
    # access level because they are derived straight from the `public:` /
    # `private:` / `protected:` keyword tokens.
    _default_access: object = (
        AccessSpecifier.PRIVATE if cursor.kind == CursorKind.CLASS_DECL else AccessSpecifier.PUBLIC
    )
    _tracked_access: object = _default_access
    _field_type_hashes = _field_decl_type_hashes(
        [c for c, kind in zip(children, kinds) if kind == CursorKind.FIELD_DECL]
    )
    for child, kind in zip(children, kinds):
        if kind == CursorKind.CXX_ACCESS_SPEC_DECL:
            _tracked_access = child.access_specifier
        elif kind == CursorKind.FIELD_DECL and _tracked_access == AccessSpecifier.PUBLIC:
            ir_class.fields.append(_field_from_cursor(child))
        elif kind == CursorKind.VAR_DECL and _tracked_access == AccessSpecifier.PUBLIC:
            # Static member variables (class-level, not instance fields)
            ir_class.fields.append(_field_from_cursor(child, is_static=True))
        elif (
            kind in _RECORD_KINDS
            and _tracked_access == AccessSpecifier.PUBLIC
            and _is_anonymous_member_record(child, _field_type_hashes)
        ):
            # An anonymous union/struct member has no FIELD_DECL of its own; its
            # members are injected into this class' scope and bind as our fields.
            ir_class.fields.extend(_anonymous_member_fields(child))

    # --- Using declarations ---
    for child, kind in zip(children, kinds):
        if kind == CursorKind.USING_DECLARATION:
            access = _access_str(child.access_specifier)
            member_name = child.spelling
            # Extract base class qualified name from child TYPE_REF cursor
            base_qname = ""
            for ch in child.get_children():
                if ch.kind == CursorKind.TYPE_REF:
                    base_qname = ch.type.get_canonical().spelling
                    break
            ir_class.using_declarations.append(
                IRUsingDeclaration(
                    member_name=member_name,
                    base_qualified_name=base_qname,
                    access=access,
                )
            )

    # --- Nested enums ---
    for child, kind in zip(children, kinds):
        if kind == CursorKind.ENUM_DECL and child.access_specifier == AccessSpecifier.PUBLIC:
            ir_class.enums.append(_parse_enum(child, qualified))

    # --- Inner classes ---
    # Anonymous records are excluded: an anonymous member is flattened into our
    # fields above, and a named field of an unnamed struct type (``struct {...} s;``)
    # cannot be referred to by name at all, so it would only yield a bogus inner
    # class called "(unnamed struct at ...)".
    for child, kind in zip(children, kinds):
        if (
            kind in (CursorKind.CLASS_DECL, CursorKind.STRUCT_DECL)
            and child.access_specifier == AccessSpecifier.PUBLIC
            and not child.is_anonymous()
        ):
            ir_class.inner_classes.append(_parse_class(child, namespace, parent_name=qualified))

    return ir_class


_CLANG_SEVERITY: dict[int, str] = {
    0: "ignored",
    1: "note",
    2: "warning",
    3: "error",
    4: "fatal",
}


def _is_inline_namespace(cursor: "cindex.Cursor") -> bool:
    """Return True if this NAMESPACE cursor is declared as 'inline namespace ...'.

    The C API is authoritative: it also reports macro-defined inline namespaces
    such as libcxx's ``inline namespace __1``, which a token scan cannot see
    because the tokens at the cursor start are the unexpanded macro name.
    """
    if _CLANG_IS_INLINE_NAMESPACE is not None:
        return bool(_CLANG_IS_INLINE_NAMESPACE(cursor))
    first = next(cursor.get_tokens(), None)
    return first is not None and first.spelling == "inline"


def _namespace_in_filter(path: str, filters: List[str]) -> bool:
    """True if path exactly matches any filter entry."""
    return path in filters


def _namespace_should_recurse(path: str, filters: List[str]) -> bool:
    """True if we should enter a namespace at this path.

    We recurse if:
    - path equals a filter entry (already matched, collect its descendants)
    - path is a strict ancestor of a filter ("outer" when filter is "outer::inner")
    - path is a strict descendant of a filter ("outer::inner::detail" when filter is "outer::inner")
    """
    if not filters:
        return True
    for f in filters:
        if path == f:
            return True
        if f.startswith(path + "::"):
            return True
        if path.startswith(f + "::"):
            return True
    return False


_SCOPE_DECL_KINDS = (
    CursorKind.CLASS_DECL,
    CursorKind.STRUCT_DECL,
    CursorKind.FUNCTION_DECL,
    CursorKind.ENUM_DECL,
)


def _iter_scope_decls(cursors, filter_prefixes: List[str], current_path: str = ""):
    """Recursively yield (decl_cursor, kind, scope_path) for CLASS_DECL, STRUCT_DECL,
    FUNCTION_DECL, and ENUM_DECL reachable under namespaces matching filter_prefixes,
    or at global scope when filter_prefixes is empty.

    Inline namespaces are transparent: a declaration inside 'inline namespace v2'
    nested under 'outer' is treated as being in 'outer'.  The cursor kind is
    yielded so callers do not pay for reading it again.
    """
    for cursor in cursors:
        kind = cursor.kind
        if kind == CursorKind.NAMESPACE:
            if _is_inline_namespace(cursor):
                # Transparent: keep parent path for both matching and storage
                child_path = current_path
            else:
                child_path = f"{current_path}::{cursor.spelling}" if current_path else cursor.spelling

            if _namespace_should_recurse(child_path, filter_prefixes):
                yield from _iter_scope_decls(cursor.get_children(), filter_prefixes, child_path)

        elif kind in _SCOPE_DECL_KINDS:
            if not filter_prefixes or _namespace_in_filter(current_path, filter_prefixes):
                yield (cursor, kind, current_path)


def parse_translation_unit_ir(
    source: SourceConfig,
    namespaces: List[str],
    module_name: str,
    *,
    verbose: bool = False,
    clang_errors: Optional[List[str]] = None,
) -> IRModule:
    """Parse a C++ translation unit and return a fully populated IRModule.

    No filtering is applied — all discovered entities are added with emit=True.
    When *verbose* is True, all clang diagnostics are printed to stderr; errors
    and fatals are always printed regardless of *verbose*.

    Returns the pre-upgrade IR so callers can cache it and run ``upgrade_module``
    once per consumer; see :mod:`tsujikiri.parse_cache`.
    """
    source_path = Path(source.path)
    if not source_path.exists():
        raise FileNotFoundError(f"Source file not found: {source_path.resolve()}")

    args = list(source.parse_args)
    args += [f"-I{p}" for p in source.include_paths]
    args += [f"-isystem{p}" for p in source.system_include_paths]
    args += [f"-D{d}" for d in source.defines]
    # Ensure we parse as C++ by default if not already specified
    if "-x" not in args:
        args = ["-x", "c++"] + args

    # Ensure sysroot and C++ stdlib headers on darwin.
    clang_native = Path(clang.__file__).resolve().parent / "native"
    bundled_libcxx = clang_native / "libcxx"
    bundled_resource = clang_native / "resource" / "include"
    if bundled_libcxx.is_dir() and bundled_resource.is_dir():
        if "-nostdinc++" not in args:
            args.append("-nostdinc++")
        if not any("libcxx" in a for a in args):
            args += [f"-isystem{bundled_libcxx}", f"-isystem{bundled_resource}"]

    # On macOS the bundled libcxx headers use #include_next to pull in system C
    # headers (stdio.h, wchar.h, etc.).  Without an explicit sysroot clang cannot
    # locate those headers, causing "undeclared identifier 'FILE'", 'BUFSIZ', and
    # similar errors in any third-party C header that includes standard C headers.
    if platform.system() == "Darwin" and not any("-isysroot" in a for a in args):
        sdk_path = _get_sdk_path()
        if sdk_path:
            args += ["-isysroot", sdk_path]

    if verbose:
        print(f"[parse] {source_path}: args={args}", file=sys.stderr)

    index = cindex.Index.create()
    # CXTranslationUnit_KeepGoing (0x200): continue past fatal "too many errors" stops.
    # libclang  hits the error limit from cascading stdlib header failures and aborts
    # before processing all namespaces in the translation unit.
    # PARSE_SKIP_FUNCTION_BODIES: only declarations are read, so parsing bodies is
    # pure cost. Declaration token streams (= default / = delete / explicit /
    # default arguments / enum bases) are unaffected.
    tu = index.parse(
        str(source_path.absolute()),
        args=args,
        options=0x200 | cindex.TranslationUnit.PARSE_SKIP_FUNCTION_BODIES,
    )

    # Print diagnostics only when verbose; always collect errors for --strict.
    for diag in tu.diagnostics:
        loc = diag.location
        loc_str = f"{loc.file.name}:{loc.line}:{loc.column}" if loc.file else "<unknown>"
        sev = _CLANG_SEVERITY.get(diag.severity, str(diag.severity))
        if verbose:
            print(f"[clang:{sev}] {loc_str}: {diag.spelling}", file=sys.stderr)
        if clang_errors is not None and diag.severity >= 3:
            clang_errors.append(f"[clang:{sev}] {loc_str}: {diag.spelling}")

    module = IRModule(name=module_name, namespaces=list(namespaces))

    # Gather all declarations under matching scopes (includes global scope when namespaces=[])
    all_decls = list(_iter_scope_decls(tu.cursor.get_children(), namespaces, current_path=""))

    # --- Free functions ---
    fn_groups: Dict[str, list] = defaultdict(list)
    for cursor, kind, scope_path in all_decls:
        if kind == CursorKind.FUNCTION_DECL:
            fn_groups[cursor.spelling].append((cursor, scope_path))

    for entries in fn_groups.values():
        is_overload = len(entries) > 1
        for fn_cursor, scope_path in entries:
            qualified = f"{scope_path}::{fn_cursor.spelling}" if scope_path else fn_cursor.spelling
            fn_param_cursors, fn_annotate_attrs = _split_children(fn_cursor)
            fn_params = _parse_parameters(fn_cursor, params=fn_param_cursors)
            fn_is_op = fn_cursor.spelling.startswith("operator") and not fn_cursor.spelling[len("operator") :].isalpha()
            fn_op_type = (
                _canonicalize_operator(fn_cursor.spelling, len(fn_params), is_member=False) if fn_is_op else None
            )
            fn_deprecated = _is_deprecated(fn_cursor)
            fn_doc, fn_param_docs, fn_return_doc = _extract_docs(fn_cursor)
            _apply_param_docs(fn_params, fn_param_docs)
            module.functions.append(
                IRFunction(
                    name=fn_cursor.spelling,
                    qualified_name=qualified,
                    namespace=scope_path,
                    return_type=fn_cursor.result_type.spelling,
                    parameters=fn_params,
                    is_overload=is_overload,
                    is_noexcept=_is_noexcept(fn_cursor),
                    is_varargs=fn_cursor.type.is_function_variadic(),
                    is_operator=fn_is_op,
                    operator_type=fn_op_type,
                    is_deprecated=fn_deprecated,
                    deprecation_message=_get_deprecation_message(fn_cursor) if fn_deprecated else None,
                    attributes=_get_attributes(fn_cursor, annotate_attrs=fn_annotate_attrs),
                    doc=fn_doc,
                    return_doc=fn_return_doc,
                )
            )
            if scope_path and scope_path not in module.namespaces:
                module.namespaces.append(scope_path)

    # --- Top-level enums ---
    for cursor, kind, scope_path in all_decls:
        if kind == CursorKind.ENUM_DECL:
            module.enums.append(_parse_enum(cursor, scope_path))
            if scope_path and scope_path not in module.namespaces:
                module.namespaces.append(scope_path)

    # --- Classes ---
    for cursor, kind, scope_path in all_decls:
        if kind not in (CursorKind.CLASS_DECL, CursorKind.STRUCT_DECL):
            continue
        if not cursor.is_definition():
            continue
        ir_class = _parse_class(cursor, namespace=scope_path)
        module.classes.append(ir_class)
        module.class_by_name[ir_class.name] = ir_class
        if scope_path and scope_path not in module.namespaces:
            module.namespaces.append(scope_path)

    if verbose:
        ns_summary = ", ".join(module.namespaces) or "(global)"
        print(
            f"[parse] {source_path}: IR built — "
            f"{len(module.classes)} class(es), "
            f"{len(module.functions)} function(s), "
            f"{len(module.enums)} enum(s) "
            f"in namespaces [{ns_summary}]",
            file=sys.stderr,
        )

    return module


def parse_translation_unit(
    source: SourceConfig,
    namespaces: List[str],
    module_name: str,
    *,
    verbose: bool = False,
    clang_errors: Optional[List[str]] = None,
) -> TIRModule:
    """Parse a C++ translation unit and return the upgraded TIRModule."""
    return upgrade_module(
        parse_translation_unit_ir(
            source,
            namespaces,
            module_name,
            verbose=verbose,
            clang_errors=clang_errors,
        )
    )
