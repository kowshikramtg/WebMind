# File repository example

A directory tree of PDF, DOCX, XLSX, PPTX, Markdown, TXT and HTML documents, synchronized into WebMind with per-folder
access rules. Full reference: [docs/connectors/files.md](../../docs/connectors/files.md).

```bash
cd examples/file-repository
pip install "webmind[pdf,docx,xlsx]" reportlab      # parsers (+ reportlab only to generate the sample PDF)
python make_samples.py                              # writes ./repository (skips formats whose library is missing)
export WEBMIND_JWT_SECRET=$(python -c "import secrets;print(secrets.token_hex(24))")
webmind connectors validate
webmind connectors test --id company-docs           # directory, formats found, parsers, size, skipped files
webmind sync --source company-docs                  # new=7: drafts/ is excluded
webmind ask "Marketing budget" --user f --role finance     # cites budget-2026.xlsx
webmind ask "Marketing budget" --user e --role employee    # finance documents are not visible to employees
```

| Folder | Who can read it |
| --- | --- |
| `public/` | everyone (`^public/` rule) |
| `handbook/` | employees (the source default) |
| `finance/` | role `finance` |
| `hr/` | role `hr` |
| `drafts/` | not indexed (`exclude`) |

Try the lifecycle against the running index:

```bash
echo "Remote work: four days a week." > repository/handbook/remote-work.txt   # update
mv repository/hr/salary-bands.pdf repository/public/                          # rename: the new folder's rule applies
rm repository/finance/budget-2026.xlsx                                        # delete
webmind sync --source company-docs      # changed=1 new=1 deleted=2 (a rename is a delete plus a new path)
webmind connectors status --id company-docs
```

`file_roots` in `webmind.yaml` limits what any filesystem source may read; `document_metadata: narrow` lets an HTML
file restrict its own access but never widen it. Both are explained in the reference.
