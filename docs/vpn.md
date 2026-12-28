# VPN

Pilot can close a site, some paths of a site, or Pilot itself to everyone who is not on your VPN. nginx makes the check, so it needs a production bench. All benches of a host share one VPN.

## Connect A VPN

Open **Settings > Security > VPN** and add the address or the network of your VPN. Pilot counts a request from there as on the VPN. It is one of these:

- The public address of your office or of your VPN server.
- The network of your VPN devices, such as `10.8.0.0/24`, when this server is itself on the VPN. See [WireGuard](#wireguard).

Pilot refuses a network that holds an edge proxy or a Cloudflare address. Every visitor would then be on the VPN. The last VPN cannot be removed while a site or Pilot needs it.

### WireGuard

Pilot does not run WireGuard. Set it up on the server as root:

1. Make a client file for this server on your WireGuard server. `AllowedIPs` must be the network of your VPN devices, and not `0.0.0.0/0`. Save it as `/etc/wireguard/wg0.conf`.
2. Run `sudo systemctl enable --now wg-quick@wg0`.
3. Add the network of your VPN devices in Settings, as above.
4. Point the names of your sites to the VPN address of this server in the DNS of your VPN. A site needs a certificate on this host. The HTTPS of some sites ends at an edge proxy, such as for a Frappe Cloud domain, so a browser cannot open them through WireGuard.

Programs on this server can then also open connections to the VPN.

- VPN devices reach every port of this server that listens on all addresses, such as a database. Use a firewall to open only 22, 80 and 443 on `wg0`.
- Pilot knows a VPN device only by its address. While WireGuard is down, a machine on the local network of this server can use such an address. Do not add a network that the local network also uses, and refuse it on other interfaces in the firewall.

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
- A PDF cannot load images from the public address of a closed site. The server does not reach that address through the VPN.
- The rules control visitors, not the code of the site. An app that you install on a site can change its `site_config.json`.

## Where The Code Is

- `pilot/config/vpn.py` and `pilot/config/site_access.py`: the config and its checks.
- `pilot/core/server/vpn.py`: `Server().vpn`, which adds and removes a network.
- `pilot/core/site/vpn_access.py` and `pilot/core/bench/admin_vpn.py`: the rules of a site and of Pilot.
- `pilot/managers/nginx/site_access.py`: the nginx maps.
- `pilot/internal/request_guard.py`: the `cmd` check. It runs in Frappe's Python and uses only the standard library and Frappe.
