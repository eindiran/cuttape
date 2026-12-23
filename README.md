# cuttape

Looks up electronic and mechanical parts at [DigiKey](https://www.digikey.com): stock,
price breaks, minimum quantities, lead time, lifecycle, product page and datasheet. It is a
command line tool and an [MCP](https://modelcontextprotocol.io) server for agents. It only
reads: the [endpoints it can call](https://github.com/eindiran/cuttape/blob/master/src/cuttape/transport.py)
are a fixed list without carts, orders, quotes, lists or accounts.

## Install

```bash
uv tool install 'cuttape[mcp]'
```

`pipx install 'cuttape[mcp]'` works too. The `mcp` extra is only for the MCP server. It needs
Python 3.12 or newer, on macOS or Linux.

## Keys

Each credential goes on one line of its own file in `~/.config/cuttape/`, or in the
environment variable.

| File | Variable | Where it comes from |
| --- | --- | --- |
| `digikey_client_id` | `CUTTAPE_DIGIKEY_CLIENT_ID` | A production app with the product [Product Information V4](https://developer.digikey.com/products/product-information-v4), under Organizations > Production Apps on [developer.digikey.com](https://developer.digikey.com) |
| `digikey_client_secret` | `CUTTAPE_DIGIKEY_CLIENT_SECRET` | The same app |

The files must be readable by their owner only:

```bash
mkdir -p ~/.config/cuttape && touch ~/.config/cuttape/{digikey_client_id,digikey_client_secret} && chmod 600 ~/.config/cuttape/digikey_*
```

`~/.config/cuttape/config.toml` is optional. It sets the locale and currency, and a DigiKey
account ID, which lookups work without although DigiKey's API spec calls it required. Its
keys are listed in [config.py](https://github.com/eindiran/cuttape/blob/master/src/cuttape/config.py).

## Commands

| Command | Does |
| --- | --- |
| `cuttape search KEYWORDS` | Searches by keywords. `--limit N` (up to 50), `--in-stock` |
| `cuttape part NUMBER` | Looks up one exact manufacturer or DigiKey number |
| `cuttape mcp` | Serves the two as the MCP tools `search_parts` and `get_part` over stdio |

`--json` prints one JSON document, whose fields are described in
[model.py](https://github.com/eindiran/cuttape/blob/master/src/cuttape/model.py). `cuttape --help` lists the exit statuses.

- `null`, or `unknown` in text, means that DigiKey did not state the value.
- DigiKey's keyword search data can be 24 hours old, which `may_be_stale_hours` says.
  `part` returns current data, except for a number that several manufacturers use or that
  DigiKey spells differently: those come from the keyword search. Look one up by its DigiKey
  number for current data.
- A part's `stock` is the most that one of its offers can supply, since an order is filled
  from one offer.
- DigiKey's API does not state an order multiple.

Register the server in Claude Code:

```bash
claude mcp add --scope user cuttape -- cuttape mcp
```

## Limits and terms

DigiKey [allows](https://developer.digikey.com/documentation) 120 calls per minute and 1000
per day. Calls are counted in `~/.cache/cuttape/`, over the last 24 hours, for all runs on
the machine. That directory also holds the DigiKey token. Part data is never stored.

Read [DigiKey's agreement](https://developer.digikey.com/api-user-agreement) before
publishing results or looking up parts in bulk.

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
pre-commit install
.venv/bin/pytest
git ls-files --cached --others --exclude-standard -z | xargs -0 pre-commit run --files
```

The tests use made-up answers shaped after the published API spec and do not contact
DigiKey.

To release, set `version` in `pyproject.toml`, commit and push, and run
`gh release create vX.Y.Z --title "cuttape X.Y.Z" --notes-file NOTES.md`.
[release.yml](https://github.com/eindiran/cuttape/blob/master/.github/workflows/release.yml)
then tests and builds the package and, once the `release` deployment is approved, publishes it to
[PyPI](https://pypi.org/project/cuttape/). A published version cannot be replaced.
