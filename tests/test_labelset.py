"""Hermetic unittest suite for labelset.py (stdlib only).

Every repo under test is built in a temp directory. The two fixture tests read
fixtures/clean and fixtures/broken from the repo and skip when a fixture has no
.github directory.
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import textwrap
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import labelset  # noqa: E402

FIXTURES = os.path.join(ROOT, "fixtures")


def Y(text):
    return textwrap.dedent(text).lstrip("\n")


LABELER_WORKFLOW = Y("""
    name: Label
    on: pull_request_target
    permissions:
      contents: read
      pull-requests: write
    jobs:
      label:
        runs-on: ubuntu-latest
        steps:
          - uses: actions/labeler@v5
""")

LABELER_V5 = Y("""
    frontend:
      - changed-files:
          - any-glob-to-any-file: src/ui/**
    docs:
      - changed-files:
          - any-glob-to-any-file: docs/**
      - head-branch: ^docs/
""")

LABELER_V4 = Y("""
    frontend:
      - src/ui/**
    docs:
      - docs/**
""")


class RepoCase(unittest.TestCase):
    def make_repo(self, files=None):
        root = tempfile.mkdtemp(prefix="labelset-test-")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        self.write_files(root, files or {})
        return root

    @staticmethod
    def write_files(root, files):
        for rel, content in files.items():
            path = os.path.join(root, *rel.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(content)

    @staticmethod
    def gh(root):
        return os.path.join(root, ".github")

    @staticmethod
    def names(refs):
        return sorted(r.name for r in refs)

    @staticmethod
    def codes(findings):
        return [f.code for f in findings]

    @staticmethod
    def by_code(findings, code):
        return [f for f in findings if f.code == code]

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = labelset.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def template_repo(self, labels_line, manifest="- name: custom\n"):
        files = {".github/ISSUE_TEMPLATE/bug.yml": "name: Bug\n" + labels_line + "\n"}
        if manifest is not None:
            files[".github/labels.yml"] = manifest
        return self.make_repo(files)


class HelperTests(unittest.TestCase):
    def test_edit_distance_values(self):
        self.assertEqual(labelset.edit_distance("a", "a"), 0)
        self.assertEqual(labelset.edit_distance("bug", "bugs"), 1)
        self.assertEqual(labelset.edit_distance("bug", "bgu"), 2)
        self.assertEqual(labelset.edit_distance("kitten", "sitting"), 3)
        self.assertEqual(labelset.edit_distance("", "abc"), 3)

    def test_edit_distance_cap(self):
        self.assertEqual(labelset.edit_distance("abcdef", "uvwxyz"), 4)
        self.assertEqual(labelset.edit_distance("abc", "abcdefgh"), 4)
        self.assertEqual(labelset.edit_distance("kitten", "sitting", 2), 3)

    def test_strip_comment_and_unquote(self):
        self.assertEqual(labelset.strip_comment("bug # note"), "bug")
        self.assertEqual(labelset.strip_comment("a#b"), "a#b")
        self.assertEqual(labelset.strip_comment('"a # b" # c'), '"a # b"')
        self.assertEqual(labelset.unquote("'it''s'"), "it's")
        self.assertEqual(labelset.unquote('"a\\"b"'), 'a"b')
        self.assertEqual(labelset.unquote("plain"), "plain")

    def test_split_commas_respects_quotes(self):
        self.assertEqual(labelset.split_commas('a, "b, c", d'), ["a", "b, c", "d"])
        self.assertEqual(labelset.split_commas("a,,b,"), ["a", "b"])

    def test_parse_scalar_or_list_forms(self):
        f = labelset.parse_scalar_or_list
        self.assertEqual(f("[a, b]"), ["a", "b"])
        self.assertEqual(f("a, b"), ["a", "b"])
        self.assertEqual(f('"a, b"'), ["a", "b"])
        self.assertEqual(f("single"), ["single"])
        self.assertEqual(f("~"), [])
        self.assertEqual(f("{x: 1}"), [])
        self.assertEqual(f(""), [])


class IssueTemplateTests(RepoCase):
    def test_inline_list_top_level_only(self):
        root = self.make_repo({
            ".github/ISSUE_TEMPLATE/bug.yml": Y("""
                name: Bug
                labels: [bug, triage]
                body:
                  - type: input
                    attributes:
                      label: Your name
                      labels: nested-ignored
            """),
        })
        refs, findings = labelset.collect_issue_templates(self.gh(root))
        self.assertEqual(self.names(refs), ["bug", "triage"])
        self.assertEqual({r.source for r in refs}, {"issue-template"})
        self.assertEqual(findings, [])

    def test_block_list(self):
        root = self.make_repo({
            ".github/ISSUE_TEMPLATE/feature.yaml": Y("""
                name: Feature
                labels:
                  - enhancement
                  - needs-triage
                body: []
            """),
        })
        refs, _ = labelset.collect_issue_templates(self.gh(root))
        self.assertEqual(self.names(refs), ["enhancement", "needs-triage"])
        self.assertEqual([r.line for r in sorted(refs, key=lambda r: r.name)], [3, 4])

    def test_scalar_comma_and_quoted(self):
        root = self.make_repo({
            ".github/ISSUE_TEMPLATE/a.yml": "name: A\nlabels: bug, triage\n",
            ".github/ISSUE_TEMPLATE/b.yml": 'name: B\nlabels: "question"\n',
        })
        refs, _ = labelset.collect_issue_templates(self.gh(root))
        self.assertEqual(self.names(refs), ["bug", "question", "triage"])

    def test_markdown_frontmatter(self):
        root = self.make_repo({
            ".github/ISSUE_TEMPLATE/bug_report.md": Y("""
                ---
                name: Bug report
                about: Report a bug
                labels: bug, help wanted
                ---

                Body text
                labels: ignored
            """),
        })
        refs, findings = labelset.collect_issue_templates(self.gh(root))
        self.assertEqual(self.names(refs), ["bug", "help wanted"])
        self.assertEqual({r.line for r in refs}, {4})
        self.assertEqual(findings, [])

    def test_markdown_frontmatter_unterminated(self):
        root = self.make_repo({
            ".github/ISSUE_TEMPLATE/broken.md": "---\nname: x\nlabels: bug\n",
        })
        refs, findings = labelset.collect_issue_templates(self.gh(root))
        self.assertEqual(refs, [])
        self.assertEqual(self.codes(findings), ["FRONTMATTER-UNTERMINATED"])


class LabelerCollectorTests(RepoCase):
    def test_v4_detection(self):
        root = self.make_repo({".github/labeler.yml": LABELER_V4})
        refs, findings, fmt = labelset.collect_labeler(self.gh(root))
        self.assertEqual(fmt, "v4")
        self.assertEqual(self.names(refs), ["docs", "frontend"])
        self.assertEqual({r.source for r in refs}, {"labeler"})
        self.assertEqual(findings, [])

    def test_v5_clean(self):
        root = self.make_repo({".github/labeler.yml": LABELER_V5})
        refs, findings, fmt = labelset.collect_labeler(self.gh(root))
        self.assertEqual(fmt, "v5")
        self.assertEqual(self.names(refs), ["docs", "frontend"])
        self.assertEqual(findings, [])

    def test_mixed_format_warns(self):
        root = self.make_repo({
            ".github/labeler.yml": Y("""
                a:
                  - src/**
                b:
                  - changed-files:
                      - any-glob-to-any-file: x
            """),
        })
        _, findings, fmt = labelset.collect_labeler(self.gh(root))
        self.assertEqual(fmt, "mixed")
        self.assertEqual(self.codes(findings), ["LABELER-MIXED-FORMAT"])
        self.assertEqual(findings[0].severity, "warning")


class OtherCollectorTests(RepoCase):
    def test_dependabot_labels(self):
        root = self.make_repo({
            ".github/dependabot.yml": Y("""
                version: 2
                updates:
                  - package-ecosystem: npm
                    directory: /
                    labels:
                      - dependencies
                      - npm
                  - package-ecosystem: pip
                    directory: /
                    labels: ["python"]
            """),
        })
        refs, findings = labelset.collect_dependabot(self.gh(root))
        self.assertEqual(self.names(refs), ["dependencies", "npm", "python"])
        self.assertEqual({r.source for r in refs}, {"dependabot"})
        self.assertEqual(findings, [])

    RELEASE_DRAFTER = Y("""
        name-template: 'v$RESOLVED_VERSION'
        categories:
          - title: Features
            labels:
              - feature
              - enhancement
          - title: Fixes
            labels: [bug]
        exclude-labels:
          - skip-changelog
        version-resolver:
          major:
            labels:
              - major
          minor:
            labels: [minor]
          default: patch
    """)

    def release_sources(self):
        root = self.make_repo({".github/release-drafter.yml": self.RELEASE_DRAFTER})
        refs, findings = labelset.collect_release_drafter(self.gh(root))
        self.assertEqual(findings, [])
        out = {}
        for r in refs:
            out.setdefault(r.source, []).append(r.name)
        return out

    def test_release_drafter_categories(self):
        out = self.release_sources()
        self.assertEqual(sorted(out["release-drafter:categories"]), ["bug", "enhancement", "feature"])

    def test_release_drafter_exclude(self):
        out = self.release_sources()
        self.assertEqual(out["release-drafter:exclude-labels"], ["skip-changelog"])

    def test_release_drafter_version_resolver(self):
        out = self.release_sources()
        self.assertEqual(out["release-drafter:version-resolver.major"], ["major"])
        self.assertEqual(out["release-drafter:version-resolver.minor"], ["minor"])

    def test_stale_scalar_comma_and_list(self):
        root = self.make_repo({
            ".github/workflows/stale.yml": Y("""
                name: Stale
                on: schedule
                jobs:
                  stale:
                    runs-on: ubuntu-latest
                    steps:
                      - uses: actions/stale@v9
                        with:
                          stale-issue-label: stale
                          exempt-issue-labels: pinned, security
                          exempt-pr-labels:
                            - keep-open
                            - wip
            """),
        })
        refs, _ = labelset.collect_stale(self.gh(root))
        self.assertEqual(self.names(refs), ["keep-open", "pinned", "security", "stale", "wip"])
        sources = {r.name: r.source for r in refs}
        self.assertEqual(sources["pinned"], "stale:exempt-issue-labels")
        self.assertEqual(sources["wip"], "stale:exempt-pr-labels")
        self.assertEqual(sources["stale"], "stale:stale-issue-label")

    def test_stale_probot_file(self):
        root = self.make_repo({
            ".github/stale.yml": "daysUntilStale: 60\nexemptLabels:\n  - pinned\n  - security\nstaleLabel: wontfix\n",
        })
        refs, _ = labelset.collect_stale(self.gh(root))
        self.assertEqual(self.names(refs), ["pinned", "security", "wontfix"])

    def test_workflow_labels_and_add_labels(self):
        root = self.make_repo({
            ".github/workflows/tri.yml": Y("""
                name: Triage
                on: issues
                jobs:
                  x:
                    runs-on: ubuntu-latest
                    steps:
                      - uses: actions-ecosystem/action-add-labels@v1
                        with:
                          labels: triage
                      - uses: some/action@v1
                        with:
                          add-labels: "bug, needs-review"
                      - uses: other/action@v1
                        with:
                          remove-labels: [wip]
            """),
        })
        refs, infos, findings = labelset.collect_workflows(self.gh(root))
        self.assertEqual(self.names(refs), ["bug", "needs-review", "triage", "wip"])
        sources = {r.name: r.source for r in refs}
        self.assertEqual(sources["triage"], "workflow:labels")
        self.assertEqual(sources["bug"], "workflow:add-labels")
        self.assertEqual(sources["wip"], "workflow:remove-labels")
        self.assertEqual(len(infos), 1)
        self.assertEqual(infos[0].name, "Triage")
        self.assertEqual(findings, [])

    DYNAMIC = Y("""
        name: Dyn
        on: issues
        jobs:
          x:
            runs-on: ubuntu-latest
            steps:
              - uses: some/action@v1
                with:
                  labels: ${{ github.event.label.name }}
    """)

    def test_dynamic_label_info_finding(self):
        root = self.make_repo({".github/workflows/dyn.yml": self.DYNAMIC})
        refs, _, findings = labelset.collect_workflows(self.gh(root))
        self.assertEqual(refs, [])
        self.assertEqual(self.codes(findings), ["DYNAMIC-LABEL"])
        self.assertEqual(findings[0].severity, "info")
        self.assertEqual(findings[0].line, 9)

    def test_dynamic_label_is_low_in_audit(self):
        root = self.make_repo({".github/workflows/dyn.yml": self.DYNAMIC})
        findings, refs, _ = labelset.audit(root)
        dyn = self.by_code(findings, "DYNAMIC-LABEL")
        self.assertEqual([f.severity for f in dyn], ["LOW"])
        self.assertEqual(refs, [])

    def test_docker_labels_skipped(self):
        root = self.make_repo({
            ".github/workflows/img.yml": Y("""
                name: Image
                on: push
                jobs:
                  build:
                    runs-on: ubuntu-latest
                    steps:
                      - uses: docker/build-push-action@v5
                        with:
                          labels: org.opencontainers.image.title=demo
                      - uses: docker/metadata-action@v5
                        with:
                          labels: org.opencontainers.image.source=x
                      - uses: some/action@v1
                        with:
                          labels: real-label
            """),
        })
        refs, _, _ = labelset.collect_workflows(self.gh(root))
        self.assertEqual(self.names(refs), ["real-label"])


class AuditTests(RepoCase):
    def test_undefined_label_high(self):
        root = self.template_repo("labels: [mystery-label]")
        findings, refs, defined = labelset.audit(root)
        hits = self.by_code(findings, "UNDEFINED-LABEL")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].severity, "HIGH")
        self.assertIn('label "mystery-label" is not defined', hits[0].message)
        self.assertIn("1 reference", hits[0].message)
        self.assertEqual(hits[0].line, 2)
        self.assertEqual(defined, ["custom"])

    def test_near_miss_case(self):
        root = self.template_repo("labels: [Bug]")
        findings, _, _ = labelset.audit(root)
        hits = self.by_code(findings, "NEAR-MISS")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].severity, "HIGH")
        self.assertIn('did you mean "bug"', hits[0].message)
        self.assertEqual(self.by_code(findings, "UNDEFINED-LABEL"), [])

    def test_near_miss_edit_distance(self):
        root = self.template_repo("labels: [enhancment, frontned]", manifest="- name: frontend\n")
        findings, _, _ = labelset.audit(root)
        msgs = [f.message for f in self.by_code(findings, "NEAR-MISS")]
        self.assertEqual(len(msgs), 2)
        self.assertTrue(any('did you mean "enhancement"' in m for m in msgs))
        self.assertTrue(any('did you mean "frontend"' in m for m in msgs))

    def test_default_labels_accepted(self):
        names = ", ".join(labelset.DEFAULT_LABELS)
        root = self.template_repo("labels: [%s]" % names)
        findings, _, _ = labelset.audit(root)
        self.assertEqual(self.by_code(findings, "UNDEFINED-LABEL"), [])
        self.assertEqual(self.by_code(findings, "NEAR-MISS"), [])

    def test_no_defaults_makes_bug_undefined(self):
        root = self.template_repo("labels: [bug]")
        with_defaults, _, _ = labelset.audit(root)
        self.assertEqual(self.by_code(with_defaults, "UNDEFINED-LABEL"), [])
        findings, _, _ = labelset.audit(root, use_defaults=False)
        hits = self.by_code(findings, "UNDEFINED-LABEL")
        self.assertEqual(len(hits), 1)
        self.assertIn('"bug"', hits[0].message)

    def test_duplicate_manifest_entry(self):
        root = self.template_repo("labels: [a, b]", manifest="- name: a\n- name: b\n- name: a\n")
        findings, _, defined = labelset.audit(root)
        dupes = self.by_code(findings, "DUPLICATE-LABEL")
        self.assertEqual(len(dupes), 1)
        self.assertEqual(dupes[0].severity, "MEDIUM")
        self.assertEqual(dupes[0].line, 3)
        self.assertIn('"a"', dupes[0].message)
        self.assertEqual(defined, ["a", "b"])

    def test_unused_label_low(self):
        root = self.template_repo("labels: [used]", manifest="- name: used\n- name: orphan\n")
        findings, _, _ = labelset.audit(root)
        unused = self.by_code(findings, "UNUSED-LABEL")
        self.assertEqual(len(unused), 1)
        self.assertEqual(unused[0].severity, "LOW")
        self.assertIn('"orphan"', unused[0].message)
        self.assertEqual(unused[0].line, 2)

    def test_no_manifest_low_and_no_undefined(self):
        root = self.template_repo("labels: [anything-at-all]", manifest=None)
        findings, refs, defined = labelset.audit(root)
        self.assertIsNone(defined)
        self.assertEqual(len(refs), 1)
        self.assertEqual(self.codes(findings), ["NO-MANIFEST"])
        self.assertEqual(findings[0].severity, "LOW")

    def test_labels_json_gh_export(self):
        root = self.template_repo("labels: [bug, mystery]", manifest=None)
        export = os.path.join(root, "export.json")
        self.write_files(root, {"export.json": '[\n  {"name": "bug", "color": "d73a4a"},\n  {"name": "triage"}\n]\n'})
        self.assertEqual(labelset.load_defined(export), [("bug", 2), ("triage", 3)])
        findings, _, defined = labelset.audit(root, export)
        self.assertEqual(defined, ["bug", "triage"])
        undefined = self.by_code(findings, "UNDEFINED-LABEL")
        self.assertEqual(len(undefined), 1)
        self.assertIn('"mystery"', undefined[0].message)
        self.assertEqual(self.by_code(findings, "NO-MANIFEST"), [])

    def test_labels_yaml_plain_list(self):
        root = self.make_repo({"plain.yml": "- bug\n- triage\n"})
        path = os.path.join(root, "plain.yml")
        self.assertEqual(labelset.load_defined(path), [("bug", 1), ("triage", 2)])

    def test_labeler_no_workflow(self):
        root = self.make_repo({
            ".github/labeler.yml": LABELER_V5,
            ".github/workflows/ci.yml": "name: CI\non: push\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hi\n",
        })
        findings, _, _ = labelset.audit(root)
        hits = self.by_code(findings, "LABELER-NO-WORKFLOW")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].severity, "HIGH")
        self.assertTrue(hits[0].path.endswith("labeler.yml"))

    def test_labeler_v4_audit_finding(self):
        root = self.make_repo({
            ".github/labeler.yml": LABELER_V4,
            ".github/workflows/label.yml": LABELER_WORKFLOW,
        })
        findings, _, _ = labelset.audit(root)
        hits = self.by_code(findings, "LABELER-V4-FORMAT")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].severity, "HIGH")
        self.assertEqual(self.by_code(findings, "LABELER-NO-WORKFLOW"), [])

    def test_labeler_v5_clean_audit(self):
        root = self.make_repo({
            ".github/labeler.yml": LABELER_V5,
            ".github/workflows/label.yml": LABELER_WORKFLOW,
        })
        findings, _, _ = labelset.audit(root)
        self.assertEqual([c for c in self.codes(findings) if c.startswith("LABELER")], [])

    def test_labeler_permissions_missing(self):
        root = self.make_repo({
            ".github/workflows/label.yml": Y("""
                name: Label
                on: pull_request
                permissions:
                  contents: read
                jobs:
                  label:
                    runs-on: ubuntu-latest
                    steps:
                      - uses: actions/labeler@v5
            """),
        })
        findings, _, _ = labelset.audit(root)
        hits = self.by_code(findings, "LABELER-PERMISSIONS")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].severity, "MEDIUM")
        self.assertEqual(hits[0].line, 3)
        self.assertTrue(hits[0].path.endswith("label.yml"))

    def test_labeler_permissions_write_all_ok(self):
        root = self.make_repo({
            ".github/workflows/label.yml": Y("""
                name: Label
                on: pull_request
                permissions: write-all
                jobs:
                  label:
                    runs-on: ubuntu-latest
                    steps:
                      - uses: actions/labeler@v5
            """),
        })
        findings, _, _ = labelset.audit(root)
        self.assertEqual(self.by_code(findings, "LABELER-PERMISSIONS"), [])

    def test_labeler_permissions_job_override(self):
        root = self.make_repo({
            ".github/workflows/label.yml": Y("""
                name: Label
                on: pull_request
                permissions: write-all
                jobs:
                  label:
                    runs-on: ubuntu-latest
                    permissions:
                      contents: read
                    steps:
                      - uses: actions/labeler@v5
            """),
        })
        findings, _, _ = labelset.audit(root)
        hits = self.by_code(findings, "LABELER-PERMISSIONS")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].line, 7)

    def test_findings_sorted_by_severity(self):
        root = self.template_repo("labels: [mystery-label]", manifest="- name: orphan\n")
        findings, _, _ = labelset.audit(root)
        ranks = [labelset.AUDIT_RANK[f.severity] for f in findings]
        self.assertEqual(ranks, sorted(ranks))
        self.assertEqual(findings[0].severity, "HIGH")
        self.assertEqual(findings[-1].severity, "LOW")


class CliTests(RepoCase):
    def clean_repo(self):
        return self.template_repo("labels: bug", manifest="- name: bug\n")

    def broken_repo(self):
        return self.template_repo("labels: [mystery-label]", manifest="- name: bug\n")

    def test_emit_output_sorted(self):
        root = self.make_repo({
            ".github/ISSUE_TEMPLATE/a.yml": "name: A\nlabels: [zeta, alpha, mid, alpha]\n",
            ".github/dependabot.yml": "version: 2\nupdates:\n  - package-ecosystem: npm\n    labels: [beta]\n",
        })
        code, out, _ = self.run_cli(root, "--emit")
        self.assertEqual(code, 0)
        self.assertEqual(out, "- name: alpha\n- name: beta\n- name: mid\n- name: zeta\n")

    def test_emit_manifest_quotes_and_dedupes(self):
        R = labelset.Reference
        refs = [R("yes", "p", 1, "s"), R("a: b", "p", 2, "s"), R("plain", "p", 3, "s"), R("plain", "p", 4, "s"), R("123", "p", 5, "s")]
        self.assertEqual(
            labelset.emit_manifest(refs),
            '- name: "123"\n- name: "a: b"\n- name: plain\n- name: "yes"\n',
        )

    def test_json_output_shape(self):
        root = self.make_repo({".github/ISSUE_TEMPLATE/a.yml": "name: A\nlabels: [bug, mystery]\n"})
        export = os.path.join(root, "export.json")
        self.write_files(root, {"export.json": '[{"name": "bug"}]'})
        code, out, _ = self.run_cli(root, "--json", "--labels", export)
        self.assertEqual(code, 1)
        doc = json.loads(out)
        self.assertEqual(
            sorted(doc), ["defined", "findings", "references", "root", "verdict", "version"]
        )
        self.assertEqual(doc["version"], labelset.VERSION)
        self.assertEqual(doc["root"], os.path.normpath(root))
        self.assertEqual(doc["defined"], ["bug"])
        self.assertEqual(doc["verdict"], "FAIL")
        self.assertEqual([r["name"] for r in doc["references"]], ["bug", "mystery"])
        self.assertEqual(sorted(doc["references"][0]), ["line", "name", "path", "source"])
        self.assertEqual(sorted(doc["findings"][0]), ["code", "line", "message", "path", "severity"])
        self.assertEqual(doc["findings"][0]["code"], "UNDEFINED-LABEL")

    def test_json_clean_verdict(self):
        code, out, _ = self.run_cli(self.clean_repo(), "--json")
        self.assertEqual(code, 0)
        doc = json.loads(out)
        self.assertEqual(doc["verdict"], "CLEAN")
        self.assertEqual(doc["findings"], [])

    def test_exit_code_0(self):
        code, out, err = self.run_cli(self.clean_repo())
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertTrue(out.rstrip().endswith("CLEAN"))

    def test_exit_code_1(self):
        code, out, _ = self.run_cli(self.broken_repo())
        self.assertEqual(code, 1)
        self.assertIn("FAIL: 1 finding (1 high, 0 medium, 0 low)", out)

    def test_exit_code_2_not_a_directory(self):
        missing = os.path.join(self.make_repo(), "nope")
        code, out, err = self.run_cli(missing)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("not a directory", err)

    def test_exit_code_2_missing_labels_file(self):
        root = self.clean_repo()
        code, _, err = self.run_cli(root, "--labels", os.path.join(root, "missing.yml"))
        self.assertEqual(code, 2)
        self.assertIn("labelset: cannot read", err)

    def test_exit_code_2_invalid_json_labels(self):
        root = self.make_repo({"bad.json": "[not json"})
        code, _, err = self.run_cli(root, "--labels", os.path.join(root, "bad.json"))
        self.assertEqual(code, 2)
        self.assertIn("invalid JSON", err)

    def test_strict_makes_low_fail(self):
        root = self.make_repo({".github/ISSUE_TEMPLATE/a.yml": "name: A\nlabels: [x]\n"})
        code, out, _ = self.run_cli(root)
        self.assertEqual(code, 0)
        self.assertIn("NO-MANIFEST", out)
        code, out, _ = self.run_cli(root, "--strict")
        self.assertEqual(code, 1)
        self.assertIn("FAIL: 1 finding (0 high, 0 medium, 1 low)", out)

    def test_quiet_output(self):
        code, out, _ = self.run_cli(self.clean_repo(), "--quiet")
        self.assertEqual((code, out), (0, ""))
        code, out, _ = self.run_cli(self.broken_repo(), "--quiet")
        self.assertEqual(code, 1)
        lines = out.splitlines()
        self.assertTrue(lines)
        self.assertTrue(lines[0].startswith("HIGH UNDEFINED-LABEL "))
        self.assertFalse(any(line.startswith("labelset:") for line in lines))
        self.assertNotIn("FAIL", out)

    def test_default_output_header_and_location(self):
        code, out, _ = self.run_cli(self.clean_repo())
        self.assertEqual(out, "labelset: 1 reference, 1 defined label\nCLEAN\n")
        code, out, _ = self.run_cli(self.broken_repo())
        lines = out.splitlines()
        self.assertEqual(lines[0], "labelset: 1 reference, 1 defined label")
        finding = next(line for line in lines if "UNDEFINED-LABEL" in line)
        self.assertIn("ISSUE_TEMPLATE", finding)
        self.assertIn("bug.yml:2", finding)

    def test_version_flag(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            labelset.main(["--version"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn(labelset.VERSION, out.getvalue())


class FixtureTests(RepoCase):
    def fixture(self, name):
        path = os.path.join(FIXTURES, name)
        if not os.path.isdir(os.path.join(path, ".github")):
            self.skipTest("fixtures/%s has no .github directory" % name)
        return path

    def test_clean_fixture_dir(self):
        path = self.fixture("clean")
        findings, _, _ = labelset.audit(path)
        serious = [f for f in findings if f.severity in ("CRITICAL", "HIGH", "MEDIUM")]
        self.assertEqual(serious, [])
        code, _, _ = self.run_cli(path)
        self.assertEqual(code, 0)

    def test_broken_fixture_dir(self):
        path = self.fixture("broken")
        findings, _, _ = labelset.audit(path)
        self.assertTrue([f for f in findings if f.severity == "HIGH"])
        code, out, _ = self.run_cli(path)
        self.assertEqual(code, 1)
        self.assertIn("FAIL", out)


if __name__ == "__main__":
    unittest.main()
