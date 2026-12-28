from __future__ import annotations

import sys
from pathlib import Path

NEXT_STEPS = """
Pilot no longer has a WireGuard client. Sites and Pilot stop answering on the VPN address of this host.
The old client still runs, so SSH through the VPN works. Move to wg-quick:
  1. sudo install -m 600 {file} /etc/wireguard/pilot.conf
  2. systemctl --user disable --now pilot-vpn; sudo systemctl enable --now wg-quick@pilot
     Run it as one command in tmux or screen, because it closes the connections through the VPN.
  3. When Pilot opens only on the VPN, run `pilot admin allow-public-access`.
     In Settings > Security > VPN, add {networks}. Then close Pilot again.
  4. Delete {folder}, which holds the private key.
Every open port of this host is then open to the VPN, so check the firewall. See docs/vpn.md.
"""


def run(benches_root: Path) -> None:
    """Save the tunnel of the old client as a file for wg-quick. The client keeps running, because it can be
    the only SSH way into the host."""
    from pilot.config.common import CommonConfig
    from pilot.internal.atomic_file import atomic_write_private_text

    with CommonConfig.open(benches_root, mode="raw") as data:
        tunnel = data.get("vpn", {}).pop("wireguard", None)
        if not tunnel:
            return
        file = benches_root.parent / "system" / "vpn" / "wireguard.conf"
        file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_write_private_text(file, wireguard_file(tunnel))
    networks = ", ".join(tunnel["allowed_networks"])
    print(NEXT_STEPS.format(file=file, folder=file.parent, networks=networks))


def wireguard_file(tunnel: dict) -> str:
    """The tunnel as a client file for wg-quick."""
    lines = [
        "[Interface]",
        f"PrivateKey = {tunnel['private_key']}",
        f"Address = {tunnel['address']}",
        "",
        "[Peer]",
        f"PublicKey = {tunnel['public_key']}",
        f"Endpoint = {tunnel['endpoint']}",
        f"AllowedIPs = {', '.join(tunnel['allowed_networks'])}",
        "PersistentKeepalive = 25",
    ]
    if tunnel.get("preshared_key"):
        lines.append(f"PresharedKey = {tunnel['preshared_key']}")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).parent.parent.parent))
    from pilot.core.server import Server

    run(Server().benches_dir)
