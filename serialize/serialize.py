"""RS232-style (de)serialization of the Unix timestamp carried on GPIO / D1.

The pure ``calculate_parity`` / ``rs232_serialize`` / ``rs232_deserialize``
functions are the timestamping arithmetic: their results must stay identical.

gpiozero is imported lazily inside the GPIO helper functions so that the pure
(de)serialization functions can be imported and tested on machines without
gpiozero / GPIO hardware.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gpiozero import DigitalOutputDevice

# The package re-exports this module with a wildcard import; name the public
# surface so helpers like `time` or `TYPE_CHECKING` do not leak into it.
__all__ = [
    "calculate_parity",
    "rs232_serialize",
    "rs232_deserialize",
    "rs232_init_gpio",
    "rs232_close_gpio",
    "rs232_send",
]


def calculate_parity(bits: str, parity_type: str = "none") -> str:
    """Calculates the parity bit according to the specified type."""
    if parity_type == "none":
        return ""
    bit_count = bits.count("1")
    if parity_type == "even":
        return "0" if bit_count % 2 == 0 else "1"
    elif parity_type == "odd":
        return "1" if bit_count % 2 == 0 else "0"
    else:
        raise ValueError("Invalid parity type")


def rs232_serialize(number: int, data_bits: int = 8, parity: str = "none",
                    stop_bits: int = 1) -> str:
    """Serializes an integer following the RS232 protocol."""
    if number < 0 or number >= 2**data_bits:
        raise ValueError("Number out of range for specified data bits")

    binary_data = f"{number:0{data_bits}b}"  # Converts integer to binary
    parity_bit = calculate_parity(binary_data, parity)
    frame = "0" + binary_data + parity_bit + "1" * stop_bits  # Start bit + Data + Parity + Stop bit

    return frame


def rs232_deserialize(serialized_data: str, data_bits: int = 8, parity: str = "none",
                      stop_bits: int = 1) -> int:
    """Deserializes an RS232 encoded integer."""
    if serialized_data[0] != "0" or not serialized_data.endswith("1" * stop_bits):
        raise ValueError("Invalid RS232 frame format")

    binary_data = serialized_data[1:data_bits+1]  # Extracts data bits
    extracted_parity = serialized_data[data_bits+1:data_bits+2] if parity != "none" else ""
    expected_parity = calculate_parity(binary_data, parity)

    if parity != "none" and extracted_parity != expected_parity:
        raise ValueError("Parity error detected")

    return int(binary_data, 2)  # Converts binary to integer


def rs232_init_gpio(gpio_pin: int = 17) -> "DigitalOutputDevice":
    """Initializes the GPIO pin for RS232 communication."""
    from gpiozero import DigitalOutputDevice
    tx = DigitalOutputDevice(
        pin=gpio_pin,
        active_high=True,
        initial_value=True
    )
    return tx


def rs232_close_gpio(tx: "DigitalOutputDevice") -> None:
    """Releases the GPIO pin used for RS232 communication.

    Drives the line low and hands the pin back to the GPIO layer. The timestamp
    sender must call this on its way out: it is stopped with SIGTERM, which runs
    no ``atexit`` hook, so nothing else would release the pin.
    """
    tx.off()
    tx.close()


def rs232_send(serialized_data: str, tx: "DigitalOutputDevice", baud_rate: int = 9600) -> None:
    """Sends serialized RS232 data using gpiozero."""
    bit_time = 1.0 / baud_rate  # Calculate bit duration

    for bit in serialized_data:
        tx.value = int(bit)
        time.sleep(bit_time)
