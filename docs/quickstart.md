# Quickstart: from install to a cited answer

This path was run end to end in a fresh virtual environment (Windows, Python 3.12, no Docker, no network services).
It needs Python 3.10+ and nothing else.

## 1. Install

```bash
git clone https://github.com/kowshikramtg/WebMind.git
python -m venv .venv && source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install ./WebMind                                    # core: SQLite, local search, no external services
```

Optional extras are only needed for what you use; `webmind doctor` names the exact command when one is missing:

| You want | Install |
| --- | --- |
| PDF / Word / Excel files | `pip install "./WebMind[pdf,docx,xlsx]"` |
| Anthropic Claude | `pip install "./WebMind[anthropic]"` |
| PostgreSQL | `pip install "./WebMind[postgres]"` |
| Local semantic embeddings | `pip install "./WebMind[local-embeddings]"` |

## 2. Initialize

```bash
mkdir my-assistant && cd my-assistant
webmind init .                 # asks a few questions; Enter accepts the default shown
```

`init` asks for: your content (a folder or website URL), who may read it, the language model, embeddings and the
database. Nothing is written until every question is answered; Ctrl-C leaves no files. For scripts use flags and
`--yes`: `webmind init . --yes --source ./docs --llm ollama --embeddings ollama`.

Choices and their defaults:

- **Folder content is restricted to signed-in members** (your application vouches for users with a signed token). Use
  `--access public` only for content anyone may read. Website sources default to public.
- **Secrets** (admin key, token secret, API keys you type, a PostgreSQL URL) go to `.env` (git-ignored), never to
  `webmind.yaml`. API keys already in your environment are referenced, not copied. Re-running `init --force` keeps
  existing secrets.
- **LLM `none`** gives extractive answers (quoted passages with citations). Ollama, OpenAI-compatible endpoints and
  Anthropic are supported; any provider can be changed later by editing `webmind.yaml` (`webmind config show`).

## 3. Check readiness

```bash
webmind doctor
```

Every failure includes a fix: a missing library (`pip install 'webmind[anthropic]'`), an unreachable model
(`ollama serve`, `ollama pull <model>`, check the API key), an empty or unreadable folder, a database that is
unreachable or needs `webmind migrate`. Warnings are not failures.

## 4. Index, then ask

```bash
webmind index                                                   # reads and indexes your content
webmind ask "How many vacation days do I get?" --user alice --role member
```

Add more sources any time: `webmind connectors add --id wiki --type website --url https://wiki.example.org`, then
`webmind connectors test --id wiki` and `webmind index`.

## 5. Use the HTTP API

```bash
webmind serve                                   # http://127.0.0.1:8080 (docs at /docs)
TOKEN=$(webmind token --user alice --role member)
curl -s -X POST http://127.0.0.1:8080/v1/chat \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"message": "How many vacation days do I get?"}'
```

The response has `answer` and `citations`. The same question without a token returns no content from restricted
sources. In production your own backend mints the tokens (see [docs/security](security/README.md)); `webmind token` is
for local testing.

## Known limits

- Not published to PyPI yet: install from a checkout.
- `llm.provider=none` and `embeddings.provider=hashing` are baselines: answers are quoted passages and search matches
  words, not meaning. Configure a language model and neural embeddings for quality.
- `webmind init` does not validate API keys or contact a model; `webmind doctor` does.
