# labelset

Your issue templates name labels that do not exist. Nothing errors. Issues just arrive unlabelled.

On December 25, 2026, a repo audit found the full shape in one place: issue templates named `content` and `tracks`, `labeler.yml` named `traces`, `web`, `ci` and `docs`, and none of those labels existed in the repo. No workflow ever ran the labeler, and the labeler file was in a format the current action will not load. Every report arrived unlabelled, so nobody could filter work by area. The proposed fix was one sentence: add a check that every label named in `.github` exists in a small committed list.

labelset is that check, widened to every place a label name hides.

## What it joins

References, collected offline from `.github/`:

- Issue forms and templates: `labels:` in `ISSUE_TEMPLATE/*.yml`, Markdown frontmatter
- `labeler.yml` keys (the label names themselves)
- `dependabot.yml` update labels
- `release-drafter.yml` category, exclude and version-resolver labels
- `stale.yml` exempt, only, stale and close labels
- Workflow `labels:`, `add-labels:`, `remove-labels:` and `label:` inputs

Defined set: a committed `.github/labels.yml` manifest, or a `gh label list --json` export passed with `--labels`, plus GitHub's default labels (`bug`, `enhancement`, `documentation`, and friends) unless `--no-defaults`.

## Findings

- `UNDEFINED-LABEL` (HIGH): referenced, not defined. The silent failure.
- `NEAR-MISS` (HIGH): case-only or edit-distance match to a defined label, with the suggestion. `Bug` and `enhancment` land here.
- `LABELER-V4-FORMAT` (HIGH): labeler config in the old list-of-globs format that actions/labeler v5 and later will not load.
- `LABELER-NO-WORKFLOW` (HIGH): `labeler.yml` exists but no workflow uses actions/labeler, so it does nothing.
- `LABELER-PERMISSIONS` (MEDIUM): the labeler workflow grants neither `issues: write` nor `pull-requests: write`, so label creation 403s.
- `DUPLICATE-LABEL` (MEDIUM): the manifest defines a name twice.
- `UNUSED-LABEL` (LOW): defined in the manifest, referenced nowhere.
- `NO-MANIFEST` (LOW): references exist but there is no manifest or export to verify them against. Run `--emit` to generate one.

Dynamic labels (`${{ ... }}`) are reported as info, never guessed. Docker image `labels:` in workflow steps are skipped; they are not issue labels.

Sync tools do a different job: github-label-sync and friends push a config into the repo, and actions/labeler applies labels at runtime. None of them cross-check every reference against the defined set before the fact, offline, in one pass.

## Demo

Broken fixture (templates and labeler name labels the manifest never defines):

```console
$ python3 labelset.py fixtures/broken
labelset: 8 references, 3 defined labels
HIGH LABELER-NO-WORKFLOW fixtures/broken/.github/labeler.yml labeler config exists but no workflow uses actions/labeler
HIGH LABELER-V4-FORMAT fixtures/broken/.github/labeler.yml labeler config uses the v4 format, which actions/labeler v5 and later will not load; rewrite each entry as a list of changed-files / head-branch / base-branch matchers
HIGH NEAR-MISS fixtures/broken/.github/ISSUE_TEMPLATE/bug.yml:3 label "Bug" is not defined, did you mean "bug"? (1 reference)
HIGH NEAR-MISS fixtures/broken/.github/dependabot.yml:9 label "enhancment" is not defined, did you mean "enhancement"? (1 reference)
HIGH UNDEFINED-LABEL fixtures/broken/.github/ISSUE_TEMPLATE/bug.yml:3 label "content" is not defined (1 reference)
HIGH UNDEFINED-LABEL fixtures/broken/.github/dependabot.yml:8 label "dependencies" is not defined (1 reference)
HIGH UNDEFINED-LABEL fixtures/broken/.github/labeler.yml:1 label "traces" is not defined (1 reference)
HIGH UNDEFINED-LABEL fixtures/broken/.github/ISSUE_TEMPLATE/bug.yml:3 label "tracks" is not defined (1 reference)
HIGH UNDEFINED-LABEL fixtures/broken/.github/labeler.yml:3 label "web" is not defined (1 reference)
MEDIUM DUPLICATE-LABEL fixtures/broken/.github/labels.yml:7 label "ci" is defined more than once
LOW UNUSED-LABEL fixtures/broken/.github/labels.yml:1 label "bug" is defined but never referenced
LOW UNUSED-LABEL fixtures/broken/.github/labels.yml:3 label "enhancement" is defined but never referenced
FAIL: 10 findings (9 high, 1 medium, 0 low)
```

Clean fixture:

```console
$ python3 labelset.py fixtures/clean
labelset: 4 references, 4 defined labels
CLEAN
```

## Usage

```console
python3 labelset.py [repo-root]          # audit, exit 0 clean / 1 findings / 2 usage error
python3 labelset.py . --labels labels.json   # verify against a gh label list --json export
python3 labelset.py . --emit > .github/labels.yml   # generate a manifest from references
python3 labelset.py . --json             # machine-readable findings
python3 labelset.py . --strict           # LOW findings also fail
python3 labelset.py . --no-defaults      # do not assume GitHub default labels exist
```

One Python file, standard library only, no network, no LLM. The YAML handling is a deliberate subset parser: it reads the shapes these config files actually use, and reports what it cannot verify instead of guessing.

## Tests

```console
python3 -m unittest discover -s tests
```

55 tests, hermetic temp repos plus the shipped fixtures.

## Related tools

Part of a series of small deterministic audits for agent-era repos: [orphancheck](https://github.com/trinathone/orphancheck) (required status checks no job can report), [laneclash](https://github.com/trinathone/laneclash) (concurrency groups cancelling each other), [truststale](https://github.com/trinathone/truststale) (executable config inside already-trusted folders), [galaxyfallback](https://github.com/trinathone/galaxyfallback) (Ansible projects that cannot install without Galaxy), [publishgate](https://github.com/trinathone/publishgate) (can a plain branch push alone publish a release), [goworkshadow](https://github.com/trinathone/goworkshadow) (go.work replaces shadowing go.mod versions).

## License

MIT
