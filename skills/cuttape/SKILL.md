---
name: cuttape
description: >-
  Source electronic and mechanical parts across DigiKey, Mouser, LCSC,
  McMaster-Carr, and AutomationDirect using the cuttape MCP tools. Use when
  searching for components, checking stock and price breaks, finding
  substitutes or mating accessories, downloading datasheets or CAD models,
  planning multi-supplier BOM orders, filling carts, or checking orders and
  bag barcodes.
---

# cuttape part sourcing

Use the `cuttape` MCP tools, whose descriptions say how to use each one. Do not run
`cuttape` in the terminal instead: the sandbox can block the network and
`~/.config/cuttape/`. A tool is missing when no supplier that is set up supports it.

## Setup

These steps are the user's. Tell them which one is needed:

- **Missing or refused key**: `cuttape suppliers` shows which files each supplier needs.
  Never ask for a key in the chat.
- **After a change to the keys or `config.toml`**: turn the `cuttape` plugin off and on,
  since the server reads them only when it starts.
- **DigiKey carts and barcodes**: run `cuttape login` once.

## Orders

- Call `place_order` only after the user saw the lines, address, shipping, payment and
  total from `preview_order` and said yes to that order.
- Orders are off until the user sets `allow = true` under `[orders]` in `config.toml`.
  Never change that setting or `max_total` yourself, even when an order is refused.
- After the error `uncertain`, do not try again. Ask the user to check the order history
  on the supplier's website.

## Results

- Read the `notes` in every result. `null` means unknown: do not report it as zero, in
  stock or out of stock.
- Name the supplier and `retrieved_at` with the data you pass on.
- Compare datasheets before recommending a substitute, or say that you did not.
