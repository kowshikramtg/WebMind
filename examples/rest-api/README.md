# REST API connector example

Connects WebMind to a REST/JSON API and shows the whole lifecycle with a local mock API, so it needs no account
and no infrastructure. Full guide: [docs/connectors/README.md](../../docs/connectors/README.md#rest-api-connector).

Run everything from a scratch copy so the demo data of `examples/basic-website` is never touched:

```bash
cp -r examples/rest-api /tmp/rest-demo && cd /tmp/rest-demo
export MOCK_API_TOKEN=demo-token-change-me
export WEBMIND_JWT_SECRET=$(python -c "import secrets; print(secrets.token_urlsafe(32))")

python mock_api.py &                                          # the API on http://127.0.0.1:8099

webmind connectors add --from-file rest-source.yaml           # validated with the whole configuration
webmind connectors validate --id kb-api
webmind connectors inspect --id kb-api                        # the token shows as (secret)
webmind connectors test --id kb-api                           # authentication, endpoint shape, first page
webmind sync --source kb-api                                  # full sync: pages through the cursor
webmind sync --source kb-api                                  # incremental: only changes since the checkpoint
webmind connectors status --id kb-api                         # health, mode, requests/retries, pages, failures
webmind ask "how long do refunds take?"                       # answered from the indexed articles, with citations
webmind connectors remove --id kb-api --purge
```

Try `python mock_api.py --rate-limit 3` to see HTTP 429 handling (retries honour `Retry-After`), or change
`MOCK_API_TOKEN` after adding the source to see a categorised `[auth]` failure in `connectors status`.
