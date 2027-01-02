# Plan: Waiter, out-of-band capture (#443)

- **Status:** public capture built. Private hosting waits for a host capability.

## Who uses it, and what must never happen

Operators use it to prove blind faults. Waiter must never switch the server or the address of a session, never
use a public server in place of a private one, never delete evidence by itself, and never run or request what it
captured.

## What the code showed

| Question | Finding | Decision |
| --- | --- | --- |
| Can an extension run a container? | Yes: `[[service_containers]]`, loopback, built from the wheel. It gets no command, secret or volume | One shared collector container supervises a client for each session. The first token claims it |
| Can it reuse lotek-kali? | Not as a service: runner hosts hold the image, and it has no service entrypoint | An own small image |
| How is the server pinned, with verified TLS? | The client can go through a proxy | The collector gives it a relay on loopback that makes the verified TLS connection itself and reaches the selected server only |
| Does the client report a failed poll? | Mostly not | The relay records the last accepted poll, and why later ones failed |
| Can the host table take live rows? | No: it reads them once, at load | `live-table.js` in the kit |
| Can Registrar offer hosting to Waiter? | No: the host has no seam between the two | Private mode is off and says why |

## Before private hosting can start

1. lotek core: a seam through which one extension provides capture hosting and another uses it.
2. Registrar: a name pool with atomic reservation, a VM lease with an idempotency key, DNS delegation, readiness
   checks for DNS, HTTP, HTTPS and the certificate, and an eight-day expiry that runs without Waiter.
3. Waiter: use the lease. Its collector already takes any server name.
