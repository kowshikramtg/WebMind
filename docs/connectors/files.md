# File repository connector (`filesystem`)

Indexes a directory tree of documents into WebMind's governed index: **PDF, DOCX, XLSX, PPTX, Markdown, TXT and HTML**.
It is the existing `filesystem` source type, extended (same `type: filesystem`, same configuration keys, new optional
ones). Everything else is the existing platform: the connector registry and lifecycle, `ConfigService`, sync leases,
the ingestion pipeline, versions, tenants and the G1/G2/G3 authorization.

## Quick start

```bash
webmind connectors add --id docs --type filesystem --path ./documents \
    --pattern "**/*.pdf" --pattern "**/*.docx" --pattern "**/*.xlsx" --pattern "**/*.pptx" \
    --pattern "**/*.md" --pattern "**/*.txt" --pattern "**/*.html" --visibility restricted --roles employee
webmind connectors test --id docs      # health: directory, formats found, missing parsers, oversize files
webmind sync --source docs
webmind connectors status --id docs    # health, files per format, what was skipped and why
webmind ask "expense limit for flights" --user e --role employee
```

A complete, runnable example with per-folder access rules is in [`examples/file-repository`](../../examples/file-repository/README.md).

The default `patterns` are unchanged (`html`, `md`, `txt`, `pdf`) so existing sources keep indexing what they did;
list the formats you want. The optional parsers need their libraries: `pip install "webmind[pdf,docx,xlsx]"`
(PPTX, Markdown, TXT and HTML need nothing). `connectors test` names the extra a source is missing.

## Configuration

```yaml
sources:
  - id: company-docs
    type: filesystem
    path: ./repository                    # relative to the configuration file
    patterns: ["**/*.pdf", "**/*.docx", "**/*.xlsx", "**/*.pptx", "**/*.md", "**/*.txt", "**/*.html"]
    exclude: ["drafts/*"]                 # shell patterns over the relative path
    base_url: https://intranet.example.com/docs   # optional: citation links
    follow_symlinks: true                 # only links that stay inside `path`; escapes are never followed
    allow_mass_deletion: false            # see "Safe deletion"
    document_metadata: narrow             # trust | narrow | ignore, see "Access"
    access: { visibility: restricted, roles: [employee] }
    path_rules:
      - { pattern: "^finance/", access: { visibility: restricted, roles: [finance] } }
    sync: { interval_minutes: 15 }
```

`patterns` follow `pathlib` globbing (`*.md` matches only the top level, `**/*.md` every level) and are
case-insensitive. Patterns must be relative and cannot contain `..`. Optional global allow-list:

```yaml
ingestion:
  max_document_bytes: 26214400            # per file (default 25 MB)
  file_roots: ["/srv/documents"]          # sources may only read inside these directories (default: unrestricted)
```

## What is indexed, and how

| Format | Extraction |
| --- | --- |
| PDF | Text per page (page numbers are citable). A page that cannot be read is skipped and reported; a corrupt, encrypted or fully unreadable PDF is an error. No OCR: scanned pages without a text layer index nothing |
| DOCX | Paragraphs under their headings (heading path kept), title from the properties or the first heading. Tables and text boxes are not extracted |
| XLSX | One section per **visible** sheet, rows as `a \| b \| c`, cached formula results (not formulas). Hidden sheets are skipped; at most 100 sheets, 5,000 rows per sheet and 250,000 cells, with a warning when truncated |
| PPTX | One section per slide in presentation order: title, body text, table cells and speaker notes. Standard library only |
| Markdown / TXT / HTML | As before. HTML may declare its own ACL and labels (see "Access") |

Office files are zip archives from untrusted authors. Before parsing, archives with too many parts, an expanded size over
250 MB or a compression ratio over 200 are refused, XML that declares a DTD or entities is refused, and all errors
are generic (they never repeat file content). Parsing runs off the event loop.

Anything else matching a pattern (images, binaries) is **not indexed** and is counted in the diagnostics as
`unsupported`. Hidden files and folders (`.git`, `.cache`), Office lock files (`~$name.docx`) and files whose name is
not valid text are skipped and counted.

## Identity, change detection, renames

- A file's identity is its **path relative to the repository root** (POSIX form). It is the resource URI, so citations,
  access rules and the audit trail refer to it.
- A file is re-read when its modification time or size changed. Whether the *content* changed is decided by the engine's
  content hash: a touched file creates no new version.
- A file read while it is being written is read again once; if it still changes, it is reported as an error and the
  indexed version is kept. The next sync reads it.
- **A rename or move is a deletion at the old path and a new resource at the new path** (`new=1 deleted=1`). That is
  deliberate: the new path's access rules apply at once (moving a file into `public/` publishes it; moving it into
  `hr/` restricts it), and a file never keeps the permissions of a place it left. Nothing is embedded again, because
  embeddings are cached by content. The diagnostics report `renamed_detected` when a disappeared and an appeared file have
  the same modification time and size.
- Two files with the same content at different paths are two resources (their access may differ). A file reachable
  through several symbolic links, or matched by several patterns, is indexed **once**: under its real path.

## Safe deletion and failure

- A file that is no longer in a **complete** listing is deleted from the index.
- If part of the tree cannot be read (permission denied on a folder), the listing is incomplete: nothing beneath it is
  deleted; only files that are provably gone (or no longer eligible) are removed.
- The repository directory missing, unreadable or outside `ingestion.file_roots` fails the sync and deletes nothing.
- **Mass-deletion guard:** a sync that would delete every indexed file, or more than half of at least ten, is refused
  (`failed`, with an explanation). An unmounted share or a wrong path looks exactly like an empty folder. Set
  `allow_mass_deletion: true` to accept it deliberately.
- A file that fails (corrupt, too large, unreadable, changing) keeps its **previously indexed version** and is
  reported; the rest of the sync continues. New content is built completely before the old content is replaced.
- Files above `ingestion.max_document_bytes` are never read in full.

**Interrupted runs.** Each file is committed on its own, and deletions are applied only after a complete listing, so an
interrupted sync (a crash, a cancelled job, a lost lease) loses nothing and deletes nothing. The next sync recognises
what was already committed (`not_modified` / `unchanged`) and carries on. This connector keeps no checkpoint: its change
hints are stored per file in the index, so there is no separate state that could go stale.

## Filesystem boundaries

The configured directory is the boundary. Whatever a file name, a symbolic link, a junction, a webhook URI or a
document says:

- paths with `..`, absolute paths, drive letters or null bytes are refused (targeted syncs from webhooks included);
- a path is opened only after it is resolved, and only if the result is inside the root and is not hidden or excluded;
- symbolic links are followed only for **files** whose target stays inside the root and is itself eligible; directory
  links, junctions and mount points are **never traversed** (no escapes, no loops, no duplicates);
- only regular files are opened (never pipes or devices); large listings are bounded (200,000 files);
- `ingestion.file_roots` can confine every filesystem source to approved directories, checked at validation and again
  at sync time.

Limits: the check happens at open time, so a symlink swapped in the microseconds between resolving and opening is not
excluded on every platform. If untrusted users can write inside the repository **and** the server runs with access to
more than the repository, run WebMind under an account that can read only the repository.

## Access: paths, names and content never grant anything

Access comes only from this source's `access` and `path_rules` and from the policy (G1/G2/G3). Tenants come only from
the source's `tenant`. Nothing in a file selects a tenant or a role.

- `path_rules` patterns are regular expressions matched anywhere in the path. **Anchor them with `^`**
  (`^finance/`): `finance/` would also match `hr/finance/x.md`. `connectors test` warns about unanchored rules.
- `document_metadata` controls what HTML files may declare about themselves (`<meta name="webmind:acl:users|groups">`,
  `webmind:label:*`): `trust` (the default, the long-standing behaviour: the ACL narrows access, labels can feed policy
  conditions), `narrow` (only the ACL is read, so a file can only restrict itself) or `ignore`. Use `narrow` or `ignore`
  when people who can write files must not influence policy conditions that depend on labels. An ACL can never admit
  someone the source's rule or the policy does not.
- Two tenants may index the same directory; they get separate resources and separate access.

## Health and diagnostics

`webmind connectors test --id docs` checks: the directory (exists, readable, inside `file_roots`), files per format,
parsers that are not installed, files over the size limit, files not indexed (unsupported formats), what was skipped
(hidden, links, escapes, unreadable folders, unusable names) and unanchored path rules.
Each sync records `files`, `formats`, `skipped`, `unsupported`, `complete_listing` and `renamed_detected`; partial
extraction (a skipped page, a truncated sheet) appears as a **warning** on the sync report (`webmind sync`, job record)
while the document stays indexed. Diagnostics hold counts only, never paths or content.

## Architecture and remote repositories

`filesystem.py` has two layers. `FileStore` (a `Protocol`: `problem`, `list`, `eligible`, `validate`, `read`, `exists`)
is the storage boundary; `LocalFileStore` implements it with all filesystem rules. `FilesystemConnector` maps a store
onto the existing connector contract. A remote repository (object storage, a document share) would be a new
`FileStore` and a new source type reusing the connector; **no remote store exists yet**, and nothing here pretends
otherwise.

## Compatibility

- Existing `filesystem` sources are unchanged: same keys, default patterns, URIs and access.
- Behaviour changes that apply to existing sources: `*.html` style patterns are matched case-insensitively; files whose
  type WebMind cannot parse are not listed (they used to be fetched and then skipped, with the same result); symbolic
  links to hidden or excluded files and directory links are no longer indexed; a sync that would remove everything
  (or most of a larger index) is refused until `allow_mass_deletion: true`.
- Parsing of PDF and DOCX is stricter: corrupt files are an error (previously some raised library-specific errors);
  `ParsedDocument` gained `warnings`.

## Limitations

- No OCR, no password-protected PDFs, no DOCX tables or text boxes, no XLSX formulas or hidden sheets, no legacy
  `.doc`/`.xls`/`.ppt`.
- The tree is listed on every sync (a local `stat` walk); there is no filesystem watcher. Use the schedule or a webhook.
- Parsing cannot be interrupted once started: a pathological file can occupy a worker thread until it finishes.
- No remote repositories yet.
