"""Fakes for an opened PPK2, shared by the open-path and adapter tests.

``test_ppk2_adapter.py`` drives the open path (``open_ppk2`` and its helpers)
and the ``Driver``/``Device`` built on top with them.
"""


class FakeSerial:
    def __init__(self):
        self.closed = False
        # Bytes waiting to be read, and how often the input buffer was flushed.
        self.in_waiting = 0
        self.resets = 0

    def close(self):
        self.closed = True

    def reset_input_buffer(self):
        self.resets += 1


class FakeDevice:
    """Stand-in for an opened PPK2_API.

    ``calibrated`` decides whether it answers the calibration read; ``commands``
    records the control commands it receives, in order.
    """

    def __init__(self, calibrated=True):
        self.ser = FakeSerial()
        self.calibrated = calibrated
        self.commands = []

    def set_source_voltage(self, millivolts):
        self.commands.append(("set_source_voltage", millivolts))

    def use_source_meter(self):
        self.commands.append(("use_source_meter",))

    def use_ampere_meter(self):
        self.commands.append(("use_ampere_meter",))

    def toggle_DUT_power(self, state):
        self.commands.append(("toggle_DUT_power", state))

    def start_measuring(self):
        self.commands.append(("start_measuring",))

    def stop_measuring(self):
        self.commands.append(("stop_measuring",))

    def close(self):
        self.commands.append(("close",))

    def get_data(self):
        return b"raw-read"
