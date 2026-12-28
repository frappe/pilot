package main

import (
	"bufio"
	"context"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"log"
	"net"
	"net/netip"
	"os"
	"strconv"
	"strings"
	"time"

	"golang.zx2c4.com/wireguard/conn"
	"golang.zx2c4.com/wireguard/device"
	"golang.zx2c4.com/wireguard/tun/netstack"
)

const (
	// The largest packet that fits in a WireGuard packet on a 1500-byte network.
	mtu           = 1420
	watchInterval = 2 * time.Second
	// WireGuard makes a new handshake every 2 minutes while packets flow, and the keepalive makes them flow.
	staleAfter = 3 * time.Minute
)

type tunnel struct {
	config  Config
	address netip.Addr
	device  *device.Device
	stack   *netstack.Net
}

func openTunnel(config Config) (*tunnel, error) {
	address, err := netip.ParseAddr(config.Address)
	if err != nil {
		return nil, err
	}
	link, stack, err := netstack.CreateNetTUN([]netip.Addr{address}, nil, mtu)
	if err != nil {
		return nil, err
	}
	logger := &device.Logger{Verbosef: device.DiscardLogf, Errorf: log.Printf}
	t := &tunnel{config, address, device.NewDevice(link, conn.NewDefaultBind(), logger), stack}
	settings, err := config.deviceSettings()
	if err != nil {
		return nil, err
	}
	// The device sends its first packet as soon as it has the peer, so the endpoint comes with it. A name
	// that does not resolve yet must not stop the client: watch tries again.
	if address, err := net.ResolveUDPAddr("udp", config.Endpoint); err != nil {
		log.Printf("resolve the VPN server: %v", err)
	} else {
		settings += fmt.Sprintf("endpoint=%s\n", address)
	}
	if err := t.device.IpcSet(settings); err != nil {
		return nil, err
	}
	return t, t.device.Up()
}

func (t *tunnel) listen(port uint16) (net.Listener, error) {
	return t.stack.ListenTCPAddrPort(netip.AddrPortFrom(t.address, port))
}

func (t *tunnel) close() {
	t.device.Close()
}

// watch writes the status file, and looks the endpoint up again while the VPN server does not answer.
func (t *tunnel) watch(ctx context.Context, statusPath string) {
	ticker := time.NewTicker(watchInterval)
	defer ticker.Stop()
	resolved := time.Now()
	for {
		handshake := t.lastHandshake()
		if err := writeStatus(statusPath, handshake); err != nil {
			log.Printf("write the status: %v", err)
		}
		if time.Since(handshake) > staleAfter && time.Since(resolved) > time.Minute {
			resolved = time.Now()
			if err := t.resolveEndpoint(); err != nil {
				log.Print(err)
			}
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

// resolveEndpoint points the device at the current address of the VPN server.
func (t *tunnel) resolveEndpoint() error {
	address, err := net.ResolveUDPAddr("udp", t.config.Endpoint)
	if err != nil {
		return fmt.Errorf("resolve the VPN server: %w", err)
	}
	key, err := hexKey(t.config.PublicKey)
	if err != nil {
		return err
	}
	return t.device.IpcSet(fmt.Sprintf("public_key=%s\nupdate_only=true\nendpoint=%s\n", key, address))
}

// lastHandshake is the time the VPN server last answered, or the zero time.
func (t *tunnel) lastHandshake() time.Time {
	state, err := t.device.IpcGet()
	if err != nil {
		return time.Time{}
	}
	lines := bufio.NewScanner(strings.NewReader(state))
	for lines.Scan() {
		if value, found := strings.CutPrefix(lines.Text(), "last_handshake_time_sec="); found {
			if seconds, err := strconv.ParseInt(value, 10, 64); err == nil && seconds > 0 {
				return time.Unix(seconds, 0)
			}
		}
	}
	return time.Time{}
}

// deviceSettings is the device setup in the WireGuard configuration protocol.
func (c Config) deviceSettings() (string, error) {
	private, err := hexKey(c.PrivateKey)
	if err != nil {
		return "", err
	}
	public, err := hexKey(c.PublicKey)
	if err != nil {
		return "", err
	}
	settings := fmt.Sprintf("private_key=%s\npublic_key=%s\npersistent_keepalive_interval=25\n", private, public)
	if c.PresharedKey != "" {
		preshared, err := hexKey(c.PresharedKey)
		if err != nil {
			return "", err
		}
		settings += "preshared_key=" + preshared + "\n"
	}
	// The device drops packets from any other source, so nginx can trust the address of a client.
	for _, network := range c.AllowedNetworks {
		settings += "allowed_ip=" + network + "\n"
	}
	return settings, nil
}

func hexKey(key string) (string, error) {
	raw, err := base64.StdEncoding.DecodeString(key)
	if err != nil || len(raw) != device.NoisePublicKeySize {
		return "", fmt.Errorf("a WireGuard key is not valid")
	}
	return hex.EncodeToString(raw), nil
}

func writeStatus(path string, handshake time.Time) error {
	status := map[string]int64{"updated": time.Now().Unix(), "last_handshake": 0}
	if !handshake.IsZero() {
		status["last_handshake"] = handshake.Unix()
	}
	data, err := json.Marshal(status)
	if err != nil {
		return err
	}
	temporary := path + ".new"
	if err := os.WriteFile(temporary, data, 0o600); err != nil {
		return err
	}
	return os.Rename(temporary, path)
}
