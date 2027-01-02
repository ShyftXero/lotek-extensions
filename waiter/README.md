# Waiter

Out-of-band interaction capture for lotek, with
[interactsh](https://github.com/projectdiscovery/interactsh). An operator starts a session, gets an address on
a public interactsh server, and sees each DNS, HTTP, HTTPS, SMTP or LDAP interaction that reaches it. Collection
goes on with the page closed. Evidence stays until an operator deletes it.

Private hosting is **not available yet**. It needs a capability that no lotek host offers today. See
[docs/WAITER.md](docs/WAITER.md).

## How it fits together

```mermaid
flowchart LR
    B[Browser] -- "pages, live stream" --> W[Waiter in lotek]
    W -- "start, read, stop" --> C[Collector container]
    C -- "one supervised process per session" --> I[interactsh-client 1.4.1]
    I -- "verified TLS, made by the relay in collector.py" --> S[Selected interactsh server]
    W -- "each interaction" --> D[(Database)]
```

| File | What it holds |
| --- | --- |
| `waiter/collector/` | The image: the client, and `collector.py`, which supervises it. Standard library only |
| `waiter/collect.py` | The thread that moves interactions from the collector into the database |
| `waiter/service.py` | What an operator may do, and what the browser may see |
| `waiter/blueprint.py` | Pages, live stream, downloads, and the one access rule (`gate`) |
| `waiter/models.py` | `waiter_sessions` and `waiter_interactions` |

The table is `live-table.js` of the shared kit (`../kit`).

## Work on it

```sh
uv run --extra dev pytest -q
uvx ruff check . && uv run --extra dev pyrefly check
```

The tests run the real collector with a fake `interactsh-client`. They contact no server, and make
their certificates with the `openssl` command.

- **After a change in `waiter/collector/`, put the new image tag in `lotek-extension.toml` and `collect.py`.**
  The host builds an image only when its tag is absent. `tests/test_manifest.py` prints the tag to use.
- **Keep the relay in `collector.py`.** It makes the TLS connection itself, verifies the certificate, pins the
  server, and sees whether each poll worked. The client speaks plain HTTP to it, on container loopback only.
