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
- **a file is opened race-free, not "checked, then opened"** (V2.5). Nothing is validated by name and opened later:
  - *Linux, macOS, BSD:* the path is walked one component at a time through directory descriptors with `O_NOFOLLOW`.
    A directory or file swapped for a link after it was looked at is refused by the kernel instead of followed. Symbolic
    links are resolved by WebMind itself, never by the kernel, and `..` is applied to its own stack, so no link can
    climb out of the root, not even a link that leaves and re-enters it;
  - *Windows:* the file is opened first and the **opened handle** is validated: its final path (junctions, symlinks and
    8.3 short names all show up there) must be inside the root, and it must be a disk file. Device names (`NUL`, `CON`,
    `COM1`...), alternate data streams (`a.md:stream`), reserved characters and trailing dots or spaces are refused
    before anything is opened;
  - in both cases the opened object must be a regular file, and the rules (hidden, excluded) are applied to where the
    file really is, so a link into `.git/` or an excluded folder reads nothing;
- symbolic links are followed only for **files** whose target stays inside the root and is itself eligible
  (`follow_symlinks: false` refuses any path through a link, also for webhook URIs); directory links, junctions and
  mount points are **never traversed** (no escapes, no loops, no duplicates);
- named pipes, sockets and devices are never opened (a pipe cannot block a sync); files that are cloud placeholders
  (OneDrive "online only") are reported as unreadable instead of being downloaded, and the index keeps what it has;
- large listings are bounded (200,000 files); a file larger than the limit is refused before and while it is read;
- `ingestion.file_roots` can confine every filesystem source to approved directories, checked at validation and again
  at sync time.

**Concurrent changes.** A file that is deleted, renamed, replaced by a directory or a pipe, or modified while a sync
runs is never read from anywhere but its place in the repository. A read is a consistent snapshot (size and
modification time are compared before and after; one retry, then the file is reported as changed and the indexed
version is kept). A directory that is renamed, removed or swapped for a link *while it is being scanned* makes the
listing **incomplete**: absence proves nothing, so nothing is deleted on its evidence. Each file below it is then
checked individually and removed only if it is provably gone or no longer eligible; anything unreadable is kept.

**Names.** Unicode names are used exactly as stored (no normalization): a file's name is its identity, on every
platform. On Windows, names are matched case-insensitively and the real (on-disk) path is the identity, so an 8.3 short
name, a junction route or a different case can never create a second resource for the same file.

Limits:

- A directory *listing* on Windows cannot be made race-free the way a read is (there is no `openat`): a folder swapped
  for a junction between two steps of a scan can make the scan list file **names and sizes** from outside the root. It
  can never read their content, because every read is validated on its opened handle and refused. The names it lists
  are then reported as errors for that sync, not indexed.
- A hung network mount can block a read in the operating system. Each read is bounded by the sync's fetch timeout and
  the sync carries on, but the blocked thread stays occupied until the mount answers.
- Mount points *inside* the repository are walked like directories (bind mounts of other trees included). If
  untrusted users can create mounts inside the repository, restrict that.
- If untrusted users can write inside the repository **and** the server runs with access to more than the repository,
  run WebMind under an account that can read only the repository.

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
