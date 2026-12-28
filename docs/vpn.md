# VPN

Pilot can close a site, some paths of a site, or Pilot itself to everyone who is not on your VPN. nginx makes the check, so it needs a production bench. All benches of a host share one VPN.

## Connect A VPN

Open **Settings > Security > VPN**. A device is on the VPN when its requests arrive in one of these ways:

- **Fixed address**: the public address of your office or of your VPN server. Pilot refuses a network that holds an edge proxy or a Cloudflare address. Every visitor would then be on the VPN.
- **WireGuard**: this server joins your WireGuard network as a client. Make a client file for this server on your WireGuard server and give it to Pilot. A host can join one WireGuard network.

The last VPN cannot be removed while a site or Pilot needs it.

### WireGuard

`AllowedIPs` in the file must be the network of your VPN devices, such as `10.8.0.0/24`. Pilot refuses `0.0.0.0/0`. It does not use `DNS`, `PostUp` and other keys that change the host.

The client runs without root rights as the systemd user unit `pilot-vpn.service`. It opens no network interface and changes no route.

VPN devices reach TCP ports 22, 80 and 443 of this server. `ports` under `[vpn.wireguard]` in `common_config.toml` holds the list. Set your own list with **Open ports** on the details page of the VPN. It replaces the default, and a new WireGuard file keeps it. A change restarts the client, which closes the connections through the VPN.

- Ports 80 and 443 go to nginx on `127.0.0.1:17080` and `127.0.0.1:17443`, with the address of the device. Without them, no site opens through this VPN.
- Each other port goes to the same port on `127.0.0.1`. The program there sees `127.0.0.1` and not the device, also in the SSH log. Rules and tools that trust `127.0.0.1` then trust every VPN device.
- One VPN device can have 256 open connections, and all devices together 1024. The client refuses more and logs it.
- Pilot refuses the ports of its own Redis, web, realtime and Admin processes. It also refuses to move one of them to a port that the VPN opens.

Your devices must find the site at the VPN address of this server. Add the names that the details page of the VPN lists to the DNS of your VPN. The page lists only names with a certificate on this host. The HTTPS of some sites ends at an edge proxy, such as for a Frappe Cloud domain. They have no certificate here, so a browser cannot open them through WireGuard. Use a fixed address for them.

## Close A Site

When a VPN is connected, each site has a **VPN** tab. **All other requests** sets who can open the site. Rules above it are exceptions. Pilot reads them from top to bottom, and the first rule that matches decides.

A rule has 1 to 10 conditions, and all of them must match:

| Field | Match | Notes |
|---|---|---|
| Path | is, is or is under, matches regex | A slash at the end does not count, except in a regex. |
| HTTP method | is, is not | `HEAD` counts as `GET`. |

A rule for **Only the VPN** also closes the other paths of the same page: `/desk.html`, `/desk.md`, `/desk/index` and `/Desk` for `/desk`, and `/api/v1/method/x` and `/api/method/x/y` for `/api/method/x`. A rule for **Everyone** opens only the exact path.

`/.well-known/acme-challenge/` is always open to everyone, so certificates renew. **Test** shows who can open a request before you save the rules.

The rules are `vpn_access` in `site_config.json`. Only Pilot can change this key through its API and commands, and the site's own Pilot token cannot. When the rules cannot be read, the site is closed. A clone gets the rules of its source. A new site from a backup starts open to everyone, and a restore keeps the rules of the site.

nginx cannot read a request body, and Frappe runs the method named in `cmd` on every path. For this reason the web process also checks `cmd` against the rules, as the path `/api/method/<cmd>`. The first save of rules that open a part of a closed site restarts the web process of the bench one time.

## Close Pilot

**Open Pilot only on the VPN** closes the Admin and the Pilot pages under `/_pilot` on each site. You can turn it on only from a device that is on the VPN.

`GET /api/v1/health` stays open for monitoring. Central also keeps its access, with a token that it signed. A person with access to the server on Frappe Cloud can thus use Pilot from outside the VPN.

When the VPN stops and you cannot open Pilot, run this command on the server:

```bash
pilot admin allow-public-access
```

## Limits

- A rule closes paths, not data. On a site that is open to everyone, a visitor can get the same data at another path. Examples are another API method, or a page name with other accents. To protect data, set **All other requests** to **Only the VPN** and open the public paths.
- Webhooks, the mobile app and other services cannot reach a closed path without the VPN.
- A PDF cannot load images from the public address of a closed site. The server itself is not on the VPN.
- The rules control visitors, not the code of the site. An app that you install on a site can change its `site_config.json`.
- The WireGuard client can keep a Frappe Cloud server that sleeps when idle awake. Use a fixed address there.
- A host with Supervisor or macOS cannot run the WireGuard client. A fixed address works there.

## Where The Code Is

- `pilot/config/vpn.py` and `pilot/config/site_access.py`: the config and its checks.
- `pilot/core/server/vpn.py`: `Server().vpn`, which connects and removes a VPN.
- `pilot/core/site/vpn_access.py` and `pilot/core/bench/admin_vpn.py`: the rules of a site and of Pilot.
- `pilot/managers/nginx/site_access.py`: the nginx maps.
- `pilot/internal/request_guard.py`: the `cmd` check. It runs in Frappe's Python and uses only the standard library and Frappe.
- `vpn-client/`: the WireGuard client in Go. It hands the connections of the VPN devices to nginx and other programs on the server. WireGuard and the network stack run in its process, so it needs no root rights and no network interface. A release contains it. In a checkout, build it with `scripts/build-vpn-client.sh`.
