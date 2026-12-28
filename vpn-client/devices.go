package main

import "sync"

const (
	// Many people can share one address, when a VPN server hides the devices behind it.
	maxDeviceConnections = 256
	maxConnections       = 1024
)

// devices counts the open connections of each VPN device, so one device cannot use all the memory.
type devices struct {
	mutex sync.Mutex
	total int
	open  map[string]int
}

func newDevices() *devices {
	return &devices{open: map[string]int{}}
}

// connect counts one more connection. It returns false when the device or the client has too many.
func (d *devices) connect(device string) bool {
	d.mutex.Lock()
	defer d.mutex.Unlock()
	if d.total >= maxConnections || d.open[device] >= maxDeviceConnections {
		return false
	}
	d.total++
	d.open[device]++
	return true
}

// disconnect forgets one connection that connect counted.
func (d *devices) disconnect(device string) {
	d.mutex.Lock()
	defer d.mutex.Unlock()
	d.total--
	d.open[device]--
	if d.open[device] == 0 {
		delete(d.open, device)
	}
}
