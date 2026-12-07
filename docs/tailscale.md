**English** · [Français](fr/tailscale.md) · [Español](es/tailscale.md)

# Tailscale

**Optional** — to turn on in *Administration › Features › Optional*.

You use [Tailscale](https://tailscale.com): loco reads your tailnet through the Tailscale API, **read-only**, and shows its
devices next to your fleet. It changes nothing in the tailnet and installs nothing.

**Contents** —
[Link the tailnet](#linking-the-tailnet) ·
[What loco shows](#what-loco-shows) ·
[Subnet routers](#subnet-routers) ·
[Rights](#rights) ·
[If it does not work](#if-it-does-not-work)

---

## Linking the tailnet

*My fleet › Tailscale*, **Access to the Tailscale API** block:

| Access | How to create it | Note |
|---|---|---|
| **OAuth client** (recommended) | Tailscale admin console › *Settings › Trust credentials* › OAuth client, with the single scope `devices:core:read` | its access does not expire: loco gets a one-hour token from it at each reading |
| **API key** | Tailscale admin console › *Settings › Keys › Generate access token* | carries all its creator's rights and expires after 90 days at most |

**Tailnet**: leave `-` for the credential's own tailnet. loco checks the access by reading the tailnet before saving it;
the secret is encrypted with the server's key and never shown again. loco reaches `api.tailscale.com` over HTTPS, through
the server's proxy if it has one. **Unlink** erases the access and the device list from loco — then revoke the client or
the key in the Tailscale console.

## What loco shows

loco reads the tailnet every 5 minutes (**Read again** to do it at once). For each device:

- its **Tailscale addresses** (100.x and `fd7a:115c:a1e0::`) and its **MagicDNS** name;
- **connected** to Tailscale's coordination server, or when it was last seen;
- the **client version**, and *update available* when Tailscale says so;
- its **key**: *does not expire*, *expires in N days* (flagged under 14 days) or *expired*;
- its **routes**: approved subnet routes, routes *to approve* in the console, *exit node*;
- tags, *shared* (device of another tailnet), *ephemeral*, *to authorize*, *same key on several machines*;
- the **fleet device** it is: same Tailscale address declared by the loco agent, otherwise same name.

The top of the page sums up what needs attention: expired or soon expiring keys, clients to update, routes waiting for
approval, devices waiting for authorization. The device page shows the device's tailnet entry, the
[IP addresses](fleet.md#ip-addresses) page lists the tailnet's addresses, and the MCP / REST `get_device` tool returns it in
`network.tailscale`.

## Subnet routers

A device that reaches loco through a Tailscale **subnet router** (an Android phone with *Use Tailscale subnets*, for
instance) is seen by loco from the router's local address, not its own. loco recognizes it: the router's local address
is among the endpoints Tailscale reports, so My fleet shows *via Tailscale · router-name* and the device page *Tailscale
subnet router “router-name”: the device reaches loco through Tailscale*. Even without the integration, the main address
stays the device's local network address.

## Rights

| Right | What it allows |
|---|---|
| **View Tailscale** | the Tailscale page, read the tailnet again |
| **Link Tailscale** (sensitive) | save or remove the OAuth client or the API key |

## If it does not work

| Message | What to check |
|---|---|
| *Tailscale refuses access (HTTP 401/403)* | the client ID and secret, or the key; the OAuth client's scope must include reading devices |
| *Tailnet not found (HTTP 404)* | leave `-`, or give the exact tailnet name |
| *Tailscale API unreachable from this server* | the server's DNS and outgoing HTTPS, or its proxy (*Administration › Configuration*) |

The last reading stays shown when a new one fails, with the error above the list.

---

[← Back to the overview](../README.md) · [All the documentation](README.md)
