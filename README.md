# cuttape

<img src="https://raw.githubusercontent.com/eindiran/cuttape/master/assets/logo.svg" alt="A piece of cut tape with a smiling face" width="96" align="right">

Looks up electronic and mechanical parts at several suppliers: stock, price breaks, order
quantities, lifecycle, product page and datasheet. It also saves datasheets, CAD files and
images, fills carts, and orders them after an explicit approval. It is a command line tool and
an [MCP](https://modelcontextprotocol.io) server that gives agents the same features.
Gives agents an edge towards building BOMs programmatically.

BYOK - Bring your own API keys.

| Supplier | Search | Part | Files | Cart | Order |
| --- | --- | --- | --- | --- | --- |
| [DigiKey](https://developer.digikey.com) | yes | yes | datasheet, photo, CAD, documents | as a list | on its website |
| [Mouser](https://api.mouser.com/api/docs/ui/index) | yes | yes | datasheet, photo | yes | yes |
| [LCSC](https://www.lcsc.com/agent/docs) | yes | yes | datasheet, photos | yes | on its website |
| [McMaster-Carr](https://www.mcmaster.com/help/api/) | | yes | CAD, datasheets, images | | |
| [AutomationDirect](https://www.automationdirect.com/api) | | yes | | | |

## Install

```bash
uv tool install --python '>=3.12' 'cuttape[mcp]'
```

`pipx install 'cuttape[mcp]'` works too. The `mcp` extra is only for the MCP server. cuttape
needs Python 3.12 or newer, on macOS or Linux.

## Setup

Register with one or more suppliers, accept their terms. Use your own keys/quota. There
is no cuttape server: a key is sent from your machine to the supplier's API only.
`cuttape suppliers` shows which credentials are missing. Each goes on one line of its own file in
`~/.config/cuttape/`, with mode 600, or in an environment variable such as
`CUTTAPE_MOUSER_API_KEY`. Do not paste keys into an agent's chat.

| Files | - |
| --- | --- |
| `digikey_client_id`, `digikey_client_secret` | A production app with [Product Information V4](https://developer.digikey.com/products/product-information-v4), under Organizations on developer.digikey.com. Add Order Status, MyLists and Barcode to it if you want them, with the callback `https://localhost`. MyLists and Barcode also need `cuttape login` |
| `mouser_api_key` | A [Search API](https://www.mouser.com/en/api-search/) key |
| `mouser_order_key` | The separate key for Mouser's Cart and Order APIs |
| `lcsc_api_key`, `lcsc_api_secret` | An [application](https://www.lcsc.com/agent) with an LCSC account. Use the production keys, as the sandbox is not supported, and put your IP address on its allow list |
| `mcmaster_username`, `mcmaster_password`, `mcmaster_certificate_password`, `mcmaster_certificate.pem` | McMaster-Carr, after approval by eprocurement@mcmaster.com. `openssl pkcs12 -in FILE.pfx -out mcmaster_certificate.pem` converts a certificate in a `.pfx` file |

[config.py](https://github.com/eindiran/cuttape/blob/master/src/cuttape/config.py) lists the
keys of the optional `~/.config/cuttape/config.toml`. `suppliers = ["mouser", "digikey"]` are asked by
default, the preferred first. `disabled = ["lcsc"]` turns one off, for orders too. For one run, or
in one project's MCP settings, `CUTTAPE_SUPPLIERS=digikey,mouser` allows only those and
`CUTTAPE_CONFIG_DIR` names another folder for config and keys. The MCP server reads them at start.

## Commands

| Command | - |
| --- | --- |
| `cuttape search KEYWORDS` | Searches by keywords. `--limit N`, `--in-stock`, `--category WORDS`, `--parameters` |
| `cuttape part NUMBER` | Looks up one manufacturer or supplier number. `--manufacturer NAME` |
| `cuttape related NUMBER` | Lists DigiKey's substitutes, or mating parts and the like with `--kind accessories` |
| `cuttape files NUMBER`, `download NUMBER` | Lists or saves files. `--kind cad`, `--match step` |
| `cuttape cart new NUMBER=QUANTITY ...`, `cart show CART` | Makes or shows a cart, at DigiKey a list in MyLists. Orders nothing |
| `cuttape order choices`, `preview`, `place` | Orders a cart, see below |
| `cuttape order status ORDER`, `order list` | Shows orders, also those made on the website |
| `cuttape barcode CODE` | Says what a DigiKey bag holds |
| `cuttape subscribe NUMBER`, `unsubscribe` | Edits the list of parts McMaster-Carr's API shows |
| `cuttape plan NUMBER=QUANTITY ...` | Compares ways to buy a list of parts, by number of shipments and cost. Not with McMaster-Carr or AutomationDirect |
| `cuttape mcp` | Serves agents over stdio: `claude mcp add --scope user cuttape -- cuttape mcp` |

`--from mouser,lcsc` or `--from all` chooses suppliers. `--json` prints one JSON document, whose
fields [model.py](https://github.com/eindiran/cuttape/blob/master/src/cuttape/model.py)
describes. `cuttape --help` lists the exit statuses.

- `null`, or `unknown` in text, means that the supplier did not state the value.
- A part's `stock` is the most that one of its offers can supply.
- `part` returns DigiKey's current data, except for numbers that several manufacturers use:
  those come from its keyword search and can be 24 hours old.

## Antigravity

```bash
agy plugin install https://github.com/eindiran/cuttape
```

The plugin needs `cuttape` on the `PATH` that Antigravity sees.

## Ordering

`order preview` shows the lines, address and total, and prints the command that places exactly
that order. `order place` refuses unless the user has set `allow = true` under `[orders]` in the
config, the total is within `max_total` if that is set, and nothing has changed since the preview. A cart is
ordered once: `~/.local/share/cuttape/ordered` has a mark for it, which also stays when the
answer was lost or unclear.

## Limits and terms

Calls are counted in `~/.cache/cuttape/` against each supplier's limits, over 24 hours, for this
machine only.
