# Printing daemon (`nano_printing`)

Prints on network printers by URI, as found by `network.identify` and stored
in memory:

| URI | Protocol |
|---|---|
| `ipp://host:631/ipp/print`, `ipps://...` | IPP Print-Job (CUPS, AirPrint, most network printers) |
| `socket://host:9100` | raw / JetDirect, PJL-wrapped |

- `status(printer)` returns state, make/model, accepted formats or PJL status.
- `print(printer, content | data_base64, document_format?, job_name?, copies?)`
  is marked `x-nano-effects: physical`, so chat confirms an unconfirmed
  printer with the user first. Jobs for one printer run one at a time
  (`exclusive` per printer URI).

`NANO_PRINT_ALLOWED` (CIDRs) limits which printers may be used. The default
is loopback and private networks.
