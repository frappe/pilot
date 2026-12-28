package main

import (
	"context"
	"encoding/json"
	"fmt"
	"log"
	"os"
	"os/signal"
	"syscall"
	"time"
)

const closeDelay = 300 * time.Millisecond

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

	if err := run(ctx, config, os.Args[2]); err != nil {
		log.Fatal(err)
	}
}

// run keeps the server on the VPN until the context ends.
func run(ctx context.Context, config Config, statusPath string) error {
	tunnel, err := openTunnel(config)
	if err != nil {
		return fmt.Errorf("open the tunnel: %w", err)
	}
	defer tunnel.close()

	failed, devices := make(chan error, len(config.Forwards)), newDevices()
	for port, target := range config.Forwards {
		listener, err := tunnel.listen(port)
		if err != nil {
			return fmt.Errorf("listen on port %d: %w", port, err)
		}
		go func() { failed <- forward(ctx, listener, target, devices) }()
	}
	go tunnel.watch(ctx, statusPath)

	select {
	case <-ctx.Done():
		// The devices must hear that their connections closed. Else a browser waits for an answer that never comes.
		time.Sleep(closeDelay)
		return nil
	case err := <-failed:
		return fmt.Errorf("forward connections: %w", err)
	}
}

// Config is the file that Pilot writes. Keys are in base64, as in a WireGuard file.
type Config struct {
	Address         string             `json:"address"`
	PrivateKey      string             `json:"private_key"`
	PublicKey       string             `json:"public_key"`
	PresharedKey    string             `json:"preshared_key"`
	Endpoint        string             `json:"endpoint"`
	AllowedNetworks []string           `json:"allowed_networks"`
	Forwards        map[uint16]Forward `json:"forwards"`
}

// Forward is where the connections to one port go.
type Forward struct {
	Target             string `json:"target"`
	SendsDeviceAddress bool   `json:"sends_device_address"`
}

func readConfig(path string) (Config, error) {
	var config Config
	data, err := os.ReadFile(path)
	if err != nil {
		return config, err
	}
	return config, json.Unmarshal(data, &config)
}
