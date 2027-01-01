# Waiter: out-of-band capture

Waiter gives you an address and shows what contacts it. Use it to prove blind SSRF, XXE, command injection and
similar faults, where the target's answer shows nothing.

## Capture something

1. Open **Out-of-band capture**.
2. Choose an interaction server, for example `oast.me`. The session stays on this server.
3. Select **Start capture**. The first start on a new host can take some minutes, because the host builds the
   collector image.
4. Copy the address and use it in your test. Any name in front of it works too: `step1.<address>`.
5. Watch the table. Open an interaction for its request, its response and the full record.
6. Select **Stop capture** when you are done. Waiter polls for 12 more seconds, then deregisters the address.

You can close the page. Collection goes on.

The list of sessions starts with the most important columns. Open **Columns** above it for the others, such as
the address, the interactions not stored, and who started the session.

To use another service by hand, the page links to webhook.site. Waiter does not collect from it.

## Who can see it

Every operator sees and controls every session, also those of others. Viewers and signed-out visitors reach
nothing. Sessions do not belong to an engagement, so put no client name in a label that other operators must not
read.

The operator of a public server can see what reaches it. Do not send client secrets to a public address.

## What the session page tells you

| Field | Meaning |
| --- | --- |
| State | `starting`, `collecting`, `stopping`, `stopped`, `failed` (no address received) or `interrupted` (ended without a stop) |
| Last server contact | When the interaction server last accepted the registration or a poll. An error page or a refused certificate does not count, and the page shows it as a problem |
| Possible capture gaps | Lost contact for more than 60 seconds, an error of the client, a cut interaction, or an end without a complete final drain. The count stays after recovery |
| Not stored | Interactions refused at a storage limit |
| Hosting expiry | A public server sets no deadline that Waiter can read. It can drop an idle registration |

## Evidence

- Waiter stores the client's record unchanged, and shows copies of its fields in the table. This is what the
  interaction server recorded. It is not a packet capture.
- **Download evidence** gives one JSON object for each line.
- Waiter never deletes evidence by itself. To delete it, stop the session and select **Delete session**.
- At a storage limit, Waiter refuses new interactions and shows how many. It removes nothing to make room.
- One interaction may be 4 MiB. Waiter cuts a larger one, marks it and counts a gap.

An admin sets the limits under **Settings, Extensions**: active sessions (10), evidence per session (50 MB) and
evidence in total (1000 MB).

## Limits you must know

- **Capture can lose interactions.** The server deletes what it hands out. If the collector stops between the
  hand-out and the store, those interactions are gone.
- **A restart or a redeploy of lotek keeps the address.** The collector holds up to 32 MiB for each session
  until Waiter reads it. Collection into the database goes on with the first request that lotek receives after
  the restart.
- **A restart of the collector ends its sessions.** This also happens when an update brings a new collector
  image. The address stops working, the session becomes `interrupted`, and its evidence stays. Waiter never
  makes a replacement address by itself. Start a new session.
- **IPv6-only sources** do not reach a server without an IPv6 address.

## Private hosting

Private hosting is off, and the start page says why. lotek has no capability yet through which Registrar could
offer names, lease a server, prove that DNS, HTTP and HTTPS work, and enforce an expiry. Waiter never uses a
public server in its place.

## When something is wrong

| You see | Do this |
| --- | --- |
| `Docker is not available` | Waiter needs Docker on the lotek host |
| `The collector container did not start` | Run `lotek services ensure` on the host and read its error |
| `this collector belongs to another token` | Another local process claimed the collector, or the secret key of lotek changed. Restart the collector container. Its sessions end |
| `certificate verify failed` | The server's certificate is not valid, or something between lotek and the server intercepts TLS. Waiter sends nothing through such a connection |
| `This page is not up to date` | Your browser has no contact with lotek. Collection goes on. The page shows what it missed when the contact is back |
| `/poll: HTTP status 502`, or another status | The interaction server refuses polls. Waiter goes on trying. Nothing new arrives until it recovers |

## Security

- The collector listens on host loopback only and obeys the first token it sees. Waiter derives that token
  from the secret key of lotek and stores it nowhere. The keys of a registration exist only inside the
  container.
- The collector makes each connection to the server itself. It verifies the certificate, connects to the
  selected server only, and never falls back to HTTP.
- Captured content is hostile. Waiter shows it as text, makes no link from it, and never requests a captured
  address. A download is an attachment that a browser does not open.
