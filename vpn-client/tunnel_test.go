package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/netip"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"golang.org/x/crypto/curve25519"
	"golang.zx2c4.com/wireguard/conn"
	"golang.zx2c4.com/wireguard/device"
	"golang.zx2c4.com/wireguard/tun/netstack"
)

const (
	serverAddress = "10.8.0.1"
	clientAddress = "10.8.0.12"
)

func TestDeviceOnTheVpnReachesTheServer(t *testing.T) {
	serverPrivate, serverPublic := newKey(1)
	clientPrivate, clientPublic := newKey(2)
	server, port := startServer(t, serverPrivate, clientPublic)
	nginx := listenLocal(t)
	folder := t.TempDir()
	config, err := readConfig(writeFile(t, folder, fmt.Sprintf(`{
		"address": %q, "private_key": %q, "public_key": %q, "preshared_key": "",
		"endpoint": "127.0.0.1:%s", "allowed_networks": ["10.8.0.0/24"], "forwards": {
			"22": {"target": %[5]q, "sends_device_address": false}, "80": {"target": %[5]q, "sends_device_address": true}
		}
	}`, clientAddress, clientPrivate, serverPublic, port, nginx.Addr())))
	if err != nil {
		t.Fatal(err)
	}

	client, err := openTunnel(config)
	if err != nil {
		t.Fatal(err)
	}
	defer client.close()
	for port, target := range config.Forwards {
		listener, err := client.listen(port)
		if err != nil {
			t.Fatal(err)
		}
		go forward(listener, target)
	}
	go echo(nginx)

	if answer := ask(t, server, 22, "SSH-2.0"); answer != "SSH-2.0" {
		t.Errorf("a program other than nginx got more than the request: %q", answer)
	}
	answer := ask(t, server, 80, "GET /desk")
	fields := strings.Fields(strings.SplitN(answer, "\r\n", 2)[0])
	if len(fields) != 6 || strings.Join(fields[:4], " ") != "PROXY TCP4 10.8.0.1 10.8.0.12" || fields[5] != "80" {
		t.Errorf("nginx got the wrong device address: %q", answer)
	}
	if !strings.HasSuffix(answer, "\r\nGET /desk") {
		t.Errorf("nginx got the wrong request: %q", answer)
	}

	status := filepath.Join(folder, "status.json")
	stopped, stop := context.WithCancel(context.Background())
	stop()
	client.watch(stopped, status)
	saved := readStatus(t, status)
	for _, key := range []string{"updated", "last_handshake"} {
		if age := time.Now().Unix() - saved[key]; age < 0 || age > 60 {
			t.Errorf("%s is %d seconds old", key, age)
		}
	}
}

func TestStatusWithoutAnAnswerHasNoHandshake(t *testing.T) {
	path := filepath.Join(t.TempDir(), "status.json")
	if err := writeStatus(path, time.Time{}); err != nil {
		t.Fatal(err)
	}
	if handshake, found := readStatus(t, path)["last_handshake"]; !found || handshake != 0 {
		t.Errorf("last_handshake is %d", handshake)
	}
}

func TestInvalidKeyIsRefused(t *testing.T) {
	private, public := newKey(1)
	short := base64.StdEncoding.EncodeToString([]byte("short"))
	for _, config := range []Config{
		{PrivateKey: short, PublicKey: public},
		{PrivateKey: private, PublicKey: short},
		{PrivateKey: private, PublicKey: public, PresharedKey: "not base64"},
	} {
		if _, err := config.deviceSettings(); err == nil {
			t.Errorf("accepted %+v", config)
		}
	}
}

// startServer runs a WireGuard server on a free port of this host.
func startServer(t *testing.T, private, peer string) (*netstack.Net, string) {
	t.Helper()
	link, stack, err := netstack.CreateNetTUN([]netip.Addr{netip.MustParseAddr(serverAddress)}, nil, mtu)
	if err != nil {
		t.Fatal(err)
	}
	server := device.NewDevice(link, conn.NewDefaultBind(), device.NewLogger(device.LogLevelSilent, ""))
	t.Cleanup(server.Close)
	settings, err := Config{PrivateKey: private, PublicKey: peer, AllowedNetworks: []string{clientAddress + "/32"}}.deviceSettings()
	if err != nil {
		t.Fatal(err)
	}
	if err := server.IpcSet(settings); err != nil {
		t.Fatal(err)
	}
	if err := server.Up(); err != nil {
		t.Fatal(err)
	}
	state, err := server.IpcGet()
	if err != nil {
		t.Fatal(err)
	}
	_, rest, _ := strings.Cut(state, "listen_port=")
	port, _, _ := strings.Cut(rest, "\n")
	return stack, port
}

// ask sends a request to the client through the tunnel and returns the whole answer.
func ask(t *testing.T, server *netstack.Net, port uint16, request string) string {
	t.Helper()
	deadline, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	connection, err := server.DialContextTCPAddrPort(deadline, netip.AddrPortFrom(netip.MustParseAddr(clientAddress), port))
	if err != nil {
		t.Fatal(err)
	}
	defer connection.Close()
	connection.SetDeadline(time.Now().Add(20 * time.Second))
	io.WriteString(connection, request)
	connection.CloseWrite()
	answer, err := io.ReadAll(connection)
	if err != nil {
		t.Fatal(err)
	}
	return string(answer)
}

// echo answers each connection with everything that it got.
func echo(listener net.Listener) {
	for {
		connection, err := listener.Accept()
		if err != nil {
			return
		}
		received, _ := io.ReadAll(connection)
		connection.Write(received)
		connection.Close()
	}
}

func listenLocal(t *testing.T) net.Listener {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { listener.Close() })
	return listener
}

func newKey(seed byte) (private, public string) {
	secret := make([]byte, curve25519.ScalarSize)
	secret[1] = seed
	point, _ := curve25519.X25519(secret, curve25519.Basepoint)
	return base64.StdEncoding.EncodeToString(secret), base64.StdEncoding.EncodeToString(point)
}

func writeFile(t *testing.T, folder, content string) string {
	t.Helper()
	path := filepath.Join(folder, "client.json")
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func readStatus(t *testing.T, path string) map[string]int64 {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var status map[string]int64
	if err := json.Unmarshal(data, &status); err != nil {
		t.Fatal(err)
	}
	return status
}
