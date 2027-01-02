# booking

Date-range engagement bookings for lotek, with a month calendar that shows the load against each operator's own capacity. A staff
tool. `docs/BOOKING.md` is the operator doc.

- `booking/service.py` holds the rules: validation, who may handle a booking, the status machine and the one
  derivation of load.
- `booking/blueprint.py` holds the pages and the staff gate.
- `booking/deps.py` reads the host's capabilities.

## Develop

```sh
uvx ruff check booking
cd booking && uv run --extra dev pytest -q && uv run --extra dev pyrefly check
```
