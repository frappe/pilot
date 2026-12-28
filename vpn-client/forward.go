package main

import (
	"context"
	"fmt"
	"io"
	"log"
	"net"
	"time"
)

type halfCloser interface{ CloseWrite() error }

// forward hands each connection to the target until the listener fails. The end of the context closes them.
func forward(ctx context.Context, listener net.Listener, target Forward) error {
	for {
		client, err := listener.Accept()
		if err != nil {
			return err
		}
		go serve(ctx, client, target)
	}
}

// serve copies one connection both ways, until the program on this host closes it.
func serve(ctx context.Context, client net.Conn, target Forward) {
	defer client.Close()
	defer context.AfterFunc(ctx, func() { client.Close() })()
	server, err := net.DialTimeout("tcp", target.Target, 5*time.Second)
	if err != nil {
		log.Printf("connect to %s: %v", target.Target, err)
		return
	}
	defer server.Close()
	if target.SendsDeviceAddress {
		if _, err := io.WriteString(server, proxyHeader(client.RemoteAddr(), client.LocalAddr())); err != nil {
			return
		}
	}
	go func() {
		io.Copy(server, client)
		closeWrite(server)
	}()
	io.Copy(client, server)
	closeWrite(client)
}

// proxyHeader tells nginx the address of the VPN device, in PROXY protocol version 1.
func proxyHeader(source, destination net.Addr) string {
	from, to := source.(*net.TCPAddr), destination.(*net.TCPAddr)
	family := "TCP6"
	if from.IP.To4() != nil {
		family = "TCP4"
	}
	return fmt.Sprintf("PROXY %s %s %s %d %d\r\n", family, from.IP, to.IP, from.Port, to.Port)
}

func closeWrite(connection net.Conn) {
	if half, ok := connection.(halfCloser); ok {
		half.CloseWrite()
	}
}
