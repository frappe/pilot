package main

import (
	"context"
	"fmt"
	"io"
	"net"
	"testing"
	"time"
)

// brokenConnection is a connection that the device reset before the client looked at it.
type brokenConnection struct{ net.Conn }

func (brokenConnection) RemoteAddr() net.Addr { return nil }

func TestConnectionThatTheDeviceBrokeIsClosed(t *testing.T) {
	near, far := net.Pipe()
	target := Forward{Target: listenLocal(t).Addr().String(), SendsDeviceAddress: true}

	serve(context.Background(), brokenConnection{near}, target, newDevices())

	if _, err := far.Read(make([]byte, 1)); err != io.EOF {
		t.Errorf("the connection is still open: %v", err)
	}
}

func TestDeviceWithTooManyConnectionsIsRefused(t *testing.T) {
	program, front := listenLocal(t), listenLocal(t)
	go forward(t.Context(), front, Forward{Target: program.Addr().String()}, newDevices())
	open := func() (device, server net.Conn) {
		device, err := net.Dial("tcp", front.Addr().String())
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { device.Close() })
		program.(*net.TCPListener).SetDeadline(time.Now().Add(300 * time.Millisecond))
		server, _ = program.Accept()
		return device, server
	}
	first, firstServer := open()
	for count := 2; count <= 256; count++ {
		if _, server := open(); server == nil {
			t.Fatalf("connection %d did not reach the program", count)
		}
	}

	if _, server := open(); server != nil {
		t.Error("one device opened more than 256 connections")
	}

	first.Close()
	firstServer.Close()
	for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); {
		if _, server := open(); server != nil {
			return
		}
	}
	t.Error("a closed connection still counts")
}

func TestAllDevicesShareOneLimit(t *testing.T) {
	devices := newDevices()
	for count := range 1024 {
		if !devices.connect(fmt.Sprint("device ", count)) {
			t.Fatalf("refused device %d", count)
		}
	}
	if devices.connect("one more") {
		t.Error("more than 1024 connections are open")
	}
}
