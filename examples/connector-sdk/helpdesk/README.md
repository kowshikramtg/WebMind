# webmind-connector-helpdesk

An **external** WebMind connector: a separate package that indexes tickets of a helpdesk API using only the public
[Connector SDK](../../../docs/connectors/sdk.md) (`webmind.connector_sdk`). WebMind core knows nothing about it; it is
discovered through the `webmind.connectors` entry point like any third-party plugin.

What it demonstrates: a secret in the configuration, explicit scope (`queues`), `check_config` across settings, cursor
pagination with loop and size guards, untrusted ids and text, incremental sync with `Watermark` (and periodic full
listings that reconcile deletions), ticket watchers as narrowing per-ticket ACL and the queue as a label for G2
conditions, scope enforced on targeted (webhook) fetches, classified errors, health check and diagnostics.

## Try it (nothing is installed into your environment's WebMind)

```bash
cd examples/connector-sdk/helpdesk
pip install -e ".[test]"        # or: webmind connector package . && pip install dist/*.whl
pytest                          # SDK contract suite + connector tests against tests/provider.py
webmind connector check .       # metadata and compatibility
webmind connector info          # `helpdesk` is listed with its version and sdk_api
```

A source (see the contract and the provider for what the API looks like):

```yaml
sources:
  - id: support
    type: helpdesk
    base_url: https://helpdesk.example.com
    api_key: ${HELPDESK_API_KEY}
    queues: [it, hr]               # scope: nothing outside these queues is listed or fetched
    incremental: true              # the API's updated_since filter is reliable; every 24th sync is a full one
    acl: true                      # watchers -> per-ticket access (needs policy_model: 2)
    access: {visibility: restricted, roles: [employee]}
```

```bash
webmind connectors add --from-file source.yaml
webmind connectors test --id support          # health check through the connector
webmind sync --source support
webmind connectors status --id support       # health, mode, requests/retries, pages, tickets, failure category
```

The WebMind repository's `tests/integration/test_sdk_helpdesk_example.py` proves the whole path: it builds this
package into a wheel, installs it with pip into an isolated directory, drives it through the CLI against a local
provider, and checks governance (path rules, row ACL, G2 label condition), tenant isolation, incremental checkpoints,
failure behaviour and credential redaction.
