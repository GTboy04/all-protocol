"""In-memory link for PyModbus serial transports on one asyncio loop."""

import serial


class SerialCable:
    def __init__(self, left, right, on_write):
        self.peers = {left: right, right: left}
        self.ports = {}
        self.on_write = on_write

    def open(self, name, **kwargs):
        if name not in self.peers or (name in self.ports and self.ports[name].is_open):
            raise serial.SerialException(f"Virtual port unavailable: {name}")
        port = CablePort(self, name)
        self.ports[name] = port
        return port


class CablePort:
    def __init__(self, cable, name):
        self.cable, self.name = cable, name
        self.data = bytearray()
        self.is_open = True

    @property
    def in_waiting(self):
        return len(self.data)

    def read(self, size):
        result = bytes(self.data[:size])
        del self.data[:size]
        return result

    def write(self, data):
        self.cable.on_write(self.name, bytes(data))
        peer = self.cable.ports.get(self.cable.peers[self.name])
        if peer and peer.is_open:
            peer.data.extend(data)
        return len(data)

    def close(self):
        self.is_open = False

    def reset_input_buffer(self):
        self.data.clear()
