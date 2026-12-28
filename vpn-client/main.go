// Command pilot-vpn joins a WireGuard VPN as a client and hands the web traffic of its devices to nginx.
//
// WireGuard and the network stack run in this process, so it needs no root and no network interface.
package main

import (
	"context"
	"encoding/json"
	"log"
	"os"
	"os/signal"
	"syscall"
)

func main() {
	log.SetFlags(0)
	if len(os.Args) != 3 {
		log.Fatal("usage: pilot-vpn <config file> <status file>")
	}
	config, err := readConfig(os.Args[1])
	if err != nil {
		log.Fatalf("read the config: %v", err)
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	tunnel, err := openTunnel(config)
	if err != nil {
		log.Fatalf("open the tunnel: %v", err)
	}
	defer tunnel.close()

	failed := make(chan error, len(config.Forwards))
	for port, target := range config.Forwards {
		listener, err := tunnel.listen(port)
		if err != nil {
			log.Fatalf("listen on port %d: %v", port, err)
		}
		go func() { failed <- forward(listener, target) }()
	}
	go tunnel.watch(ctx, os.Args[2])

	select {
	case <-ctx.Done():
	case err := <-failed:
		log.Fatalf("forward connections: %v", err)
	}
}

// Config is the file that Pilot writes. Keys are in base64, as in a WireGuard file.
type Config struct {
	Address         string            `json:"address"`
	PrivateKey      string            `json:"private_key"`
	PublicKey       string            `json:"public_key"`
	PresharedKey    string            `json:"preshared_key"`
	Endpoint        string            `json:"endpoint"`
	AllowedNetworks []string          `json:"allowed_networks"`
	Forwards        map[uint16]string `json:"forwards"`
}

func readConfig(path string) (Config, error) {
	var config Config
	data, err := os.ReadFile(path)
	if err != nil {
		return config, err
	}
	return config, json.Unmarshal(data, &config)
}
