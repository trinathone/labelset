#!/usr/bin/env python3
"""labelset - offline audit of GitHub label usage in a repository.

Joins every label reference found under a repo's .github/ directory (issue
templates, labeler config, dependabot, release-drafter, actions/stale and
workflow files) against the set of labels the repo actually defines (a labels
manifest in YAML or a `gh label list --json name` export, plus GitHub's nine
default labels). Nothing touches the network; everything is parsed from disk
with a small YAML-subset reader built on the standard library only.

Part 1 of the file holds the parsing helpers and the collectors. Each collector
returns (references, findings), except:
  - collect_labeler returns (references, findings, format) where format is
    "v4", "v5", "mixed" or "" (no list values found),
  - collect_workflows returns (references, workflow_infos, findings).
Missing config files are not errors: the collector just returns nothing.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Iterator

VERSION = "0.1.0"

GITHUB_DIRNAME = ".github"

# Labels GitHub creates in every new repository.
DEFAULT_LABELS = (
    "bug",
    "documentation",
    "duplicate",
    "enhancement",
    "good first issue",
    "help wanted",
    "invalid",
    "question",
    "wontfix",
)

SEVERITIES = ("error", "warning", "info")
SEVERITY_RANK = {name: rank for rank, name in enumerate(SEVERITIES)}

YAML_EXTS = (".yml", ".yaml")

# Workflow keys whose values are label names.
WORKFLOW_LABEL_KEYS = ("labels", "add-labels", "remove-labels", "label")

# Actions whose `labels:` input is not a GitHub issue label (OCI image labels).
NON_GITHUB_LABEL_ACTIONS = ("docker/",)

# actions/stale inputs (plus the older probot stale.yml spellings).
STALE_KEYS = (
    "exempt-issue-labels",
    "exempt-pr-labels",
    "only-issue-labels",
    "only-pr-labels",
    "stale-issue-label",
    "stale-pr-label",
    "close-issue-label",
    "close-pr-label",
    "exemptLabels",
    "staleLabel",
    "onlyLabels",
)

RELEASE_DRAFTER_KEYS = ("label", "labels", "exclude-labels", "include-labels")

# Permission names that let a workflow add or remove labels.
LABEL_PERMISSIONS = ("issues", "pull-requests")


@dataclass
class Finding:
    severity: str
    code: str
    message: str
    path: str = ""
    line: int = 0


@dataclass(frozen=True)
class Reference:
    name: str
    path: str
    line: int
    source: str


@dataclass
class LabelerUse:
    """One `uses: actions/labeler` step."""

    line: int
    job: str
    ref: str = ""
    config_path: str = ""


@dataclass
class WorkflowInfo:
    """What a workflow file says about labeler usage and token permissions.

    perms maps a scope to {permission: level}: scope "" is the workflow-level
    block, any other scope is a job id. The key "*" stands for read-all or
    write-all.
    """

    path: str
    name: str = ""
    labeler_uses: list = field(default_factory=list)
    perms: dict = field(default_factory=dict)
    perm_lines: dict = field(default_factory=dict)

    def can_write(self, job: str, perm: str):
        """True/False when a permissions block applies, None when there is none."""
        scope = self.perms.get(job) if job in self.perms else self.perms.get("")
        if scope is None:
            return None
        return scope.get(perm, scope.get("*")) == "write"


# ---------------------------------------------------------------------------
# YAML-subset helpers
# ---------------------------------------------------------------------------

_QUOTES = "\"'"
_BLOCK_RE = re.compile(r"^[|>][+-]?\d*[+-]?$")
_KEY_RE = re.compile(
    r"""^(?P<key>"(?:[^"\\]|\\.)*"|'(?:[^']|'')*'"""
    r"""|[^\s"'#\[\]{}&*!|>%@`,-](?:[^:]|:(?!\s|$))*?)"""
    r"""\s*:(?:\s+(?P<val>.*))?$"""
)


def strip_comment(s: str) -> str:
    """Drop a trailing `# comment`, honouring quotes. Result is right-stripped."""
    quote = ""
    i = 0
    while i < len(s):
        ch = s[i]
        if quote:
            if ch == "\\" and quote == '"':
                i += 1
            elif ch == quote:
                quote = ""
        elif ch in _QUOTES and (i == 0 or s[i - 1] in " \t[{,"):
            quote = ch
        elif ch == "#" and (i == 0 or s[i - 1] in " \t"):
            return s[:i].rstrip()
        i += 1
    return s.rstrip()


def unquote(s: str) -> str:
    """Strip one pair of surrounding quotes and undo the quote escapes."""
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in _QUOTES:
        inner = s[1:-1]
        if s[0] == "'":
            return inner.replace("''", "'")
        return re.sub(r'\\(["\\])', r"\1", inner)
    return s


def clean_scalar(s: str) -> str:
    """Comment-stripped, unquoted scalar text."""
    return unquote(strip_comment(s).strip())


def split_commas(s: str) -> list:
    """Split on commas outside quotes; pieces are unquoted, empties dropped."""
    parts, buf, quote, esc = [], [], "", False
    for ch in s:
        if quote:
            buf.append(ch)
            if esc:
                esc = False
            elif ch == "\\" and quote == '"':
                esc = True
            elif ch == quote:
                quote = ""
        elif ch in _QUOTES and not "".join(buf).strip():
            quote = ch
            buf.append(ch)
        elif ch == ",":
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return [p for p in (unquote(x) for x in parts) if p]


def parse_inline_list(s: str):
    """Parse `[a, b]` into a list of strings, or return None if s is not one."""
    s = strip_comment(s).strip()
    if s.startswith("[") and s.endswith("]"):
        return split_commas(s[1:-1])
    return None


def _whole_quoted(s: str) -> bool:
    return len(s) >= 2 and s[0] == s[-1] and s[0] in _QUOTES and s[0] not in s[1:-1]


def parse_scalar_or_list(s: str) -> list:
    """Inline list, quoted or bare comma list, or a single scalar -> list of names."""
    s = strip_comment(s).strip()
    items = parse_inline_list(s)
    if items is not None:
        return items
    if not s or s in ("~", "null") or s.startswith("{"):
        return []
    if _whole_quoted(s):
        s = unquote(s)
    return split_commas(s)


def is_block_indicator(val: str) -> bool:
    return bool(_BLOCK_RE.match(val.strip()))


def split_mapping(text: str):
    """Split `key: value` into (key, value), or None when text is not a mapping line."""
    m = _KEY_RE.match(text.strip())
    if not m:
        return None
    return unquote(m.group("key")), (m.group("val") or "").strip()


def scan_lines(text: str, start: int = 1, expand: bool = True) -> Iterator[tuple]:
    """Yield (indent, key, value, lineno) for mapping lines and list items.

    List items come out as key "-" with the item text as the value. With
    expand=True, an item like `- uses: x` is followed by a second entry for
    the inline mapping (key "uses") at its real column, so `- name: x` items
    can be handled like ordinary mappings. Comments, blank lines, document
    markers and block-scalar bodies (after `|` or `>`) are skipped. Values are
    comment-stripped but not unquoted.
    """
    block_indent = None
    for lineno, raw in enumerate(text.splitlines(), start):
        stripped = raw.strip()
        indent = len(raw) - len(raw.lstrip(" \t"))
        if block_indent is not None:
            if not stripped or indent > block_indent:
                continue
            block_indent = None
        if not stripped or stripped.startswith("#"):
            continue
        if stripped in ("---", "...") or stripped.startswith("--- "):
            continue
        body = strip_comment(stripped)
        if not body:
            continue
        if body == "-" or body.startswith("- "):
            rest = body[1:].strip()
            yield indent, "-", rest, lineno
            if is_block_indicator(rest):
                block_indent = indent
                continue
            pair = split_mapping(rest) if expand and rest else None
            if pair:
                after = raw[indent + 1:]
                col = indent + 1 + (len(after) - len(after.lstrip()))
                yield col, pair[0], pair[1], lineno
                if is_block_indicator(pair[1]):
                    block_indent = col
            continue
        pair = split_mapping(body)
        if pair:
            yield indent, pair[0], pair[1], lineno
            if is_block_indicator(pair[1]):
                block_indent = indent


def walk(entries: list) -> Iterator[tuple]:
    """Yield (index, ancestor_keys) for every scanned entry.

    ancestor_keys is the chain of enclosing mapping keys, outermost first. List
    items do not push onto the chain, so `steps:` stays the parent of the keys
    inside its items.
    """
    stack: list = []
    for i, (indent, key, _val, _ln) in enumerate(entries):
        if key == "-":
            while stack and stack[-1][0] > indent:
                stack.pop()
            yield i, [k for _, k in stack]
            continue
        while stack and stack[-1][0] >= indent:
            stack.pop()
        yield i, [k for _, k in stack]
        stack.append((indent, key))


def block_items(entries: list, i: int) -> list:
    """Items of the block list under entry i, as [(item_text, lineno)].

    Accepts items indented deeper than the key or level with it
    (`labels:` followed by `- bug` at the same column).
    """
    parent = entries[i][0]
    out, item_indent = [], None
    for j in range(i + 1, len(entries)):
        ind, key, val, ln = entries[j]
        if key == "-":
            if ind < parent:
                break
            if item_indent is None:
                item_indent = ind
            if ind == item_indent:
                out.append((val, ln))
        elif ind <= parent:
            break
    return out


def read_values(entries: list, i: int) -> list:
    """Label names under entry i as [(name, lineno)]: inline, scalar, or block."""
    _ind, _key, val, ln = entries[i]
    if val:
        if is_block_indicator(val):
            return []
        return [(name, ln) for name in parse_scalar_or_list(val)]
    out = []
    for text, item_ln in block_items(entries, i):
        if not text or split_mapping(text):
            continue
        name = clean_scalar(text)
        if name:
            out.append((name, item_ln))
    return out


# ---------------------------------------------------------------------------
# File helpers shared by the collectors
# ---------------------------------------------------------------------------

def _read(path: str, findings: list):
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as fh:
            return fh.read()
    except OSError as exc:
        findings.append(
            Finding("warning", "FILE-UNREADABLE", "cannot read file: %s" % (exc.strerror or exc), path, 0)
        )
        return None


def _list_dir(directory: str, exts: tuple) -> list:
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return []
    paths = [os.path.join(directory, n) for n in names if n.lower().endswith(exts)]
    return [p for p in paths if os.path.isfile(p)]


def _find_config(gh_dir: str, stem: str) -> str:
    for ext in YAML_EXTS:
        path = os.path.join(gh_dir, stem + ext)
        if os.path.isfile(path):
            return path
    return ""


def _add_refs(refs: list, findings: list, values: list, path: str, source: str) -> None:
    for name, ln in values:
        name = name.strip()
        if not name:
            continue
        if "${{" in name:
            findings.append(
                Finding("info", "DYNAMIC-LABEL", "label expression cannot be resolved offline: %s" % name, path, ln)
            )
            continue
        refs.append(Reference(name, path, ln, source))


def _scan_keys(path, wanted, source, refs, findings, top_only=False, text=None, start=1) -> None:
    """Collect label values under every entry whose key is in `wanted`."""
    if text is None:
        text = _read(path, findings)
        if text is None:
            return
    entries = list(scan_lines(text, start))
    for i, (ind, key, _val, _ln) in enumerate(entries):
        if key not in wanted or (top_only and ind):
            continue
        src = source(key) if callable(source) else source
        _add_refs(refs, findings, read_values(entries, i), path, src)


def _frontmatter(text: str):
    """Return (frontmatter_text, first_line_number) or None if absent/unterminated."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for k in range(1, len(lines)):
        if lines[k].strip() in ("---", "..."):
            return "\n".join(lines[1:k]), 2
    return None


# ---------------------------------------------------------------------------
# Collectors
# ---------------------------------------------------------------------------

def collect_issue_templates(gh_dir: str):
    """labels: in ISSUE_TEMPLATE/*.yml|yaml (form templates) and *.md frontmatter."""
    refs, findings = [], []
    tdir = os.path.join(gh_dir, "ISSUE_TEMPLATE")
    for path in _list_dir(tdir, YAML_EXTS):
        _scan_keys(path, ("labels",), "issue-template", refs, findings, top_only=True)
    mds = _list_dir(tdir, (".md",))
    legacy = os.path.join(gh_dir, "ISSUE_TEMPLATE.md")
    if os.path.isfile(legacy):
        mds.append(legacy)
    for path in mds:
        text = _read(path, findings)
        if text is None:
            continue
        fm = _frontmatter(text)
        if fm is None:
            if text.startswith("---"):
                findings.append(
                    Finding("warning", "FRONTMATTER-UNTERMINATED", "frontmatter has no closing ---", path, 1)
                )
            continue
        body, start = fm
        _scan_keys(path, ("labels",), "issue-template", refs, findings, top_only=True, text=body, start=start)
    return refs, findings


def collect_labeler(gh_dir: str):
    """Top-level keys of labeler.yml are label names.

    The format flag is "v4" when some top-level value is a list of plain
    strings (or any/all objects), "v5" when list items are mappings such as
    `- changed-files:`, "mixed" when both appear, "" when neither does.
    """
    refs, findings = [], []
    path = _find_config(gh_dir, "labeler")
    if not path:
        return refs, findings, ""
    text = _read(path, findings)
    if text is None:
        return refs, findings, ""
    entries = list(scan_lines(text))
    kinds = set()
    for i, (ind, key, val, ln) in enumerate(entries):
        if ind or key == "-" or not key.strip():
            continue
        refs.append(Reference(key.strip(), path, ln, "labeler"))
        if val:
            if not val.startswith("{") and not is_block_indicator(val):
                kinds.add("v4")
            continue
        for item, _item_ln in block_items(entries, i):
            pair = split_mapping(item) if item else None
            if pair is None:
                if item:
                    kinds.add("v4")
            elif pair[0] in ("any", "all"):
                kinds.add("v4")
            else:
                kinds.add("v5")
    if len(kinds) == 2:
        fmt = "mixed"
        findings.append(
            Finding("warning", "LABELER-MIXED-FORMAT", "labeler config mixes v4 string lists and v5 mapping items", path, 0)
        )
    else:
        fmt = next(iter(kinds), "")
    return refs, findings, fmt


def collect_dependabot(gh_dir: str):
    """labels: lists anywhere in dependabot.yml."""
    refs, findings = [], []
    path = _find_config(gh_dir, "dependabot")
    if path:
        _scan_keys(path, ("labels",), "dependabot", refs, findings)
    return refs, findings


def collect_release_drafter(gh_dir: str):
    """Category labels, exclude/include-labels, version-resolver and autolabeler labels."""
    refs, findings = [], []
    path = _find_config(gh_dir, "release-drafter")
    if not path:
        return refs, findings
    text = _read(path, findings)
    if text is None:
        return refs, findings
    entries = list(scan_lines(text))
    for i, anc in walk(entries):
        key = entries[i][1]
        if key not in RELEASE_DRAFTER_KEYS:
            continue
        if key in ("exclude-labels", "include-labels"):
            source = "release-drafter:" + key
        elif "version-resolver" in anc:
            at = anc.index("version-resolver")
            level = anc[at + 1] if at + 1 < len(anc) else ""
            source = "release-drafter:version-resolver" + ("." + level if level else "")
        elif "categories" in anc:
            source = "release-drafter:categories"
        elif "autolabeler" in anc:
            source = "release-drafter:autolabeler"
        else:
            source = "release-drafter:" + key
        _add_refs(refs, findings, read_values(entries, i), path, source)
    return refs, findings


def collect_stale(gh_dir: str):
    """actions/stale label inputs in workflows, plus a probot .github/stale.yml."""
    refs, findings = [], []
    paths = _list_dir(os.path.join(gh_dir, "workflows"), YAML_EXTS)
    legacy = _find_config(gh_dir, "stale")
    if legacy:
        paths.append(legacy)
    for path in paths:
        _scan_keys(path, STALE_KEYS, lambda k: "stale:" + k, refs, findings)
    return refs, findings


def _parse_perm_value(v: str) -> dict:
    if v in ("write-all", "read-all"):
        return {"*": v.split("-")[0]}
    if v.startswith("{"):
        return dict(re.findall(r"([\w-]+)\s*:\s*([\w-]+)", v))
    return {}


def _parse_workflow(path: str, text: str, refs: list, findings: list) -> WorkflowInfo:
    info = WorkflowInfo(path=path)
    entries = list(scan_lines(text))
    step_uses, cur = "", None
    for i, anc in walk(entries):
        _ind, key, val, ln = entries[i]
        if key == "-":
            if val and split_mapping(val):
                step_uses, cur = "", None
            continue
        v = clean_scalar(val)
        job_scope = len(anc) == 2 and anc[0] == "jobs"
        if not anc and key == "name":
            info.name = v
        elif key == "permissions" and (not anc or job_scope):
            scope = anc[1] if anc else ""
            info.perm_lines[scope] = ln
            info.perms[scope] = _parse_perm_value(v)
        elif anc == ["permissions"]:
            info.perms.setdefault("", {})[key] = v
        elif len(anc) == 3 and anc[0] == "jobs" and anc[2] == "permissions":
            info.perms.setdefault(anc[1], {})[key] = v
        elif key == "uses":
            step_uses, cur = v, None
            if v.lower().startswith("actions/labeler"):
                job = anc[1] if len(anc) >= 2 and anc[0] == "jobs" else ""
                cur = LabelerUse(ln, job, v.partition("@")[2])
                info.labeler_uses.append(cur)
        elif key == "configuration-path" and cur is not None:
            cur.config_path = v
        elif key in WORKFLOW_LABEL_KEYS:
            if step_uses.lower().startswith(NON_GITHUB_LABEL_ACTIONS):
                continue
            _add_refs(refs, findings, read_values(entries, i), path, "workflow:" + key)
    return info


def collect_workflows(gh_dir: str):
    """labels/add-labels/remove-labels/label values, labeler use and permissions.

    Returns (references, workflow_infos, findings).
    """
    refs, infos, findings = [], [], []
    for path in _list_dir(os.path.join(gh_dir, "workflows"), YAML_EXTS):
        text = _read(path, findings)
        if text is None:
            continue
        infos.append(_parse_workflow(path, text, refs, findings))
    return refs, infos, findings


# ---------------------------------------------------------------------------
# Defined label set
# ---------------------------------------------------------------------------

def _load_defined_json(text: str) -> list:
    data = json.loads(text)
    if isinstance(data, dict):
        data = data.get("labels", [])
    if not isinstance(data, list):
        raise ValueError("expected a JSON list of labels")
    items = []
    for item in data:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            items.append((item["name"], True))
        elif isinstance(item, str):
            items.append((item, False))
    out, pos = [], 0
    for name, is_obj in items:
        if not name.strip():
            continue
        needle = "|".join(re.escape(json.dumps(name, ensure_ascii=a)) for a in (True, False))
        pattern = re.compile(r'"name"\s*:\s*(?:%s)' % needle if is_obj else "(?:%s)" % needle)
        m = pattern.search(text, pos)
        if m:
            pos = m.end()
            out.append((name, text.count("\n", 0, m.start()) + 1))
        else:
            out.append((name, 0))
    return out


def _load_defined_yaml(text: str) -> list:
    out, base, pending, item_col, named = [], None, False, None, False
    for ind, key, val, ln in scan_lines(text):
        if key == "-":
            if base is None:
                base = ind
            if ind != base:
                continue
            pending, item_col, named = False, None, False
            if val.startswith("{"):
                m = re.search(r"\bname\s*:\s*([^,}]+)", val)
                if m and clean_scalar(m.group(1)):
                    out.append((clean_scalar(m.group(1)), ln))
            elif not val or split_mapping(val):
                pending = True
            else:
                out.append((clean_scalar(val), ln))
            continue
        if base is None or ind <= base:
            pending, item_col = False, None
            continue
        if pending:
            item_col, pending = ind, False
        if key == "name" and ind == item_col and not named:
            name = clean_scalar(val)
            if name:
                out.append((name, ln))
            named = True
    return out


def load_defined(path: str) -> list:
    """Parse a labels manifest or `gh label list` JSON export into [(name, line)].

    YAML accepts `- name: x` entries or a plain `- x` list. Duplicates are kept
    so callers can report them. Raises OSError for unreadable files and
    ValueError for malformed JSON.
    """
    with open(path, encoding="utf-8-sig") as fh:
        text = fh.read()
    is_json_name = path.lower().endswith(".json")
    if is_json_name or text.lstrip()[:1] in ("[", "{"):
        try:
            return _load_defined_json(text)
        except json.JSONDecodeError as exc:
            if is_json_name:
                raise ValueError("invalid JSON in %s: %s" % (path, exc)) from exc
    return _load_defined_yaml(text)


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------

AUDIT_SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW")
AUDIT_RANK = {name: rank for rank, name in enumerate(AUDIT_SEVERITIES)}

# Collector findings use the lowercase part 1 scale; audit() maps them onto this one.
_COLLECTOR_SEVERITY = {"error": "HIGH", "warning": "MEDIUM", "info": "LOW"}

NEAR_MISS_DISTANCE = 2


def edit_distance(a: str, b: str, cap: int = 3) -> int:
    """Levenshtein distance, or cap + 1 as soon as it is known to exceed cap."""
    if a == b:
        return 0
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        if min(cur) > cap:
            return cap + 1
        prev = cur
    return min(prev[-1], cap + 1)


def _suggest(name: str, candidates: list):
    """Closest defined name by case-insensitive match, then edit distance <= 2."""
    low = name.lower()
    same = sorted(c for c in candidates if c.lower() == low)
    if same:
        return same[0]
    best = None
    for cand in sorted(candidates):
        dist = edit_distance(low, cand.lower(), NEAR_MISS_DISTANCE)
        if dist <= NEAR_MISS_DISTANCE and (best is None or dist < best[0]):
            best = (dist, cand)
    return best[1] if best else None


def _plural(n: int, word: str) -> str:
    return "%d %s%s" % (n, word, "" if n == 1 else "s")


def _sort_findings(findings: list) -> list:
    return sorted(findings, key=lambda f: (AUDIT_RANK.get(f.severity, len(AUDIT_RANK)), f.code, f.message))


def audit(root: str, labels_path=None, use_defaults: bool = True):
    """Join label references under root/.github against the defined label set.

    Returns (findings, references, defined_names). defined_names is None when
    no manifest was given or found. Raises OSError/ValueError when the manifest
    cannot be read or parsed.
    """
    gh_dir = os.path.join(root, GITHUB_DIRNAME)
    refs, findings = [], []

    def take(found):
        for f in found:
            f.severity = _COLLECTOR_SEVERITY.get(f.severity, f.severity)
            findings.append(f)

    r, f = collect_issue_templates(gh_dir)
    refs += r
    take(f)
    r, f, labeler_fmt = collect_labeler(gh_dir)
    refs += r
    take(f)
    r, f = collect_dependabot(gh_dir)
    refs += r
    take(f)
    r, f = collect_release_drafter(gh_dir)
    refs += r
    take(f)
    r, f = collect_stale(gh_dir)
    refs += r
    take(f)
    r, infos, f = collect_workflows(gh_dir)
    refs += r
    take(f)

    manifest = labels_path or _find_config(gh_dir, "labels")
    defined = load_defined(manifest) if manifest else None

    defined_names = None
    if defined is None:
        findings.append(
            Finding(
                "LOW",
                "NO-MANIFEST",
                "no labels manifest found, so references cannot be verified; "
                "run with --emit to generate .github/labels.yml, or pass --labels "
                "with a gh export (gh label list --json name > labels.json)",
            )
        )
    else:
        first_line, seen_dupes = {}, set()
        for name, ln in defined:
            if name in first_line:
                if name not in seen_dupes:
                    seen_dupes.add(name)
                    findings.append(
                        Finding("MEDIUM", "DUPLICATE-LABEL", 'label "%s" is defined more than once' % name, manifest, ln)
                    )
            else:
                first_line[name] = ln
        defined_names = list(first_line)

        effective = list(defined_names)
        if use_defaults:
            effective += [d for d in DEFAULT_LABELS if d not in first_line]
        effective_set = set(effective)

        by_name = {}
        for ref in refs:
            by_name.setdefault(ref.name, []).append(ref)
        for name, group in by_name.items():
            if name in effective_set:
                continue
            first = group[0]
            count = _plural(len(group), "reference")
            hint = _suggest(name, effective)
            if hint:
                msg = 'label "%s" is not defined, did you mean "%s"? (%s)' % (name, hint, count)
                code = "NEAR-MISS"
            else:
                msg = 'label "%s" is not defined (%s)' % (name, count)
                code = "UNDEFINED-LABEL"
            findings.append(Finding("HIGH", code, msg, first.path, first.line))
        for name, ln in first_line.items():
            if name not in by_name:
                findings.append(
                    Finding("LOW", "UNUSED-LABEL", 'label "%s" is defined but never referenced' % name, manifest, ln)
                )

    labeler_path = _find_config(gh_dir, "labeler")
    if labeler_fmt == "v4":
        findings.append(
            Finding(
                "HIGH",
                "LABELER-V4-FORMAT",
                "labeler config uses the v4 format, which actions/labeler v5 and later will not load; "
                "rewrite each entry as a list of changed-files / head-branch / base-branch matchers",
                labeler_path,
                0,
            )
        )
    if labeler_path and not any(info.labeler_uses for info in infos):
        findings.append(
            Finding("HIGH", "LABELER-NO-WORKFLOW", "labeler config exists but no workflow uses actions/labeler", labeler_path, 0)
        )
    for info in infos:
        for use in info.labeler_uses:
            writes = [info.can_write(use.job, perm) for perm in LABEL_PERMISSIONS]
            # None means no permissions block applies, so the repo default decides; only a block can be wrong.
            if any(w is None or w for w in writes):
                continue
            findings.append(
                Finding(
                    "MEDIUM",
                    "LABELER-PERMISSIONS",
                    "actions/labeler needs issues: write or pull-requests: write, "
                    "otherwise creating labels fails with 403",
                    info.path,
                    info.perm_lines.get(use.job, info.perm_lines.get("", use.line)),
                )
            )
    return _sort_findings(findings), refs, defined_names


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

_YAML_RESERVED = {"true", "false", "null", "yes", "no", "on", "off", "~"}


def _yaml_name(name: str) -> str:
    plain = (
        name == name.strip()
        and name[:1] not in "-?:,[]{}#&*!|>'\"%@`"
        and ": " not in name
        and " #" not in name
        and not name.endswith(":")
        and name.lower() not in _YAML_RESERVED
        and not re.match(r"^[\d.+-]+$", name)
    )
    return name if plain else json.dumps(name, ensure_ascii=False)


def emit_manifest(refs: list) -> str:
    names = sorted({r.name for r in refs})
    return "".join("- name: %s\n" % _yaml_name(n) for n in names)


def _location(f: Finding) -> str:
    if not f.path:
        return ""
    return "%s:%d" % (f.path, f.line) if f.line else f.path


def _format_finding(f: Finding) -> str:
    parts = [f.severity, f.code, _location(f), f.message]
    return " ".join(p for p in parts if p)


def _verdict(failing: list) -> str:
    if not failing:
        return "CLEAN"
    counts = {sev: sum(1 for f in failing if f.severity == sev) for sev in AUDIT_SEVERITIES}
    return "FAIL: %s (%d high, %d medium, %d low)" % (
        _plural(len(failing), "finding"),
        counts["HIGH"] + counts["CRITICAL"],
        counts["MEDIUM"],
        counts["LOW"],
    )


def build_parser():
    import argparse

    p = argparse.ArgumentParser(
        prog="labelset",
        description="Audit GitHub label references under .github/ against the labels a repo defines.",
    )
    p.add_argument("root", nargs="?", default=".", help="repository root (default: .)")
    p.add_argument("--labels", metavar="PATH", help="labels manifest (YAML) or gh label list --json export")
    p.add_argument("--no-defaults", action="store_true", help="do not treat GitHub's default labels as defined")
    p.add_argument("--emit", action="store_true", help="print a labels.yml manifest from the referenced labels and exit")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument("--quiet", action="store_true", help="print only findings")
    p.add_argument("--strict", action="store_true", help="LOW findings also fail the run")
    p.add_argument("--version", action="version", version="labelset " + VERSION)
    return p


def main(argv=None) -> int:
    import sys
    from dataclasses import asdict

    args = build_parser().parse_args(argv)
    root = os.path.normpath(args.root)
    if not os.path.isdir(root):
        print("labelset: not a directory: %s" % args.root, file=sys.stderr)
        return 2
    try:
        findings, refs, defined = audit(root, args.labels, not args.no_defaults)
    except (OSError, ValueError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else exc
        target = getattr(exc, "filename", None) or args.labels or "labels manifest"
        print("labelset: cannot read %s: %s" % (target, reason), file=sys.stderr)
        return 2

    if args.emit:
        sys.stdout.write(emit_manifest(refs))
        return 0

    threshold = AUDIT_RANK["LOW" if args.strict else "MEDIUM"]
    failing = [f for f in findings if AUDIT_RANK.get(f.severity, 0) <= threshold]
    verdict = _verdict(failing)

    if args.json:
        doc = {
            "version": VERSION,
            "root": root,
            "references": [asdict(r) for r in refs],
            "defined": defined,
            "findings": [asdict(f) for f in findings],
            "verdict": "CLEAN" if not failing else "FAIL",
        }
        print(json.dumps(doc, indent=2, ensure_ascii=False))
    else:
        if not args.quiet:
            have = "no manifest" if defined is None else _plural(len(defined), "defined label")
            print("labelset: %s, %s" % (_plural(len(refs), "reference"), have))
        for f in findings:
            print(_format_finding(f))
        if not args.quiet:
            print(verdict)
    return 1 if failing else 0


if __name__ == "__main__":
    raise SystemExit(main())
