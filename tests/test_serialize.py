"""Unit tests for the pure RS232 (de)serialization helpers.

These tests need no hardware: they exercise framing, parity and round-trip
behavior of serialize.serialize, including the exact configuration used by the
timestamping path (32 data bits, even parity, one stop bit).
"""

import pytest

from serialize import calculate_parity, rs232_deserialize, rs232_serialize

# Configuration used by the project to serialize the Unix timestamp.
TS_KWARGS = {"data_bits": 32, "parity": "even", "stop_bits": 1}


class TestCalculateParity:
    def test_none_returns_empty(self):
        assert calculate_parity("1011", "none") == ""

    @pytest.mark.parametrize(
        "bits, expected",
        [
            ("0000", "0"),  # zero ones -> even
            ("1100", "0"),  # two ones -> even
            ("1000", "1"),  # one one  -> odd
            ("1110", "1"),  # three ones -> odd
        ],
    )
    def test_even_parity(self, bits, expected):
        # Even parity bit makes the total number of ones even.
        assert calculate_parity(bits, "even") == expected
        assert (bits + expected).count("1") % 2 == 0

    @pytest.mark.parametrize(
        "bits, expected",
        [
            ("0000", "1"),
            ("1100", "1"),
            ("1000", "0"),
            ("1110", "0"),
        ],
    )
    def test_odd_parity(self, bits, expected):
        assert calculate_parity(bits, "odd") == expected
        assert (bits + expected).count("1") % 2 == 1

    def test_invalid_parity_type_raises(self):
        with pytest.raises(ValueError):
            calculate_parity("1010", "weird")


class TestSerializeFraming:
    def test_frame_structure(self):
        # Start bit + 8 data + even parity + 1 stop.
        frame = rs232_serialize(0b10110010, data_bits=8, parity="even", stop_bits=1)
        assert frame[0] == "0"  # start bit
        assert frame[1:9] == "10110010"  # data bits, MSB first
        assert frame[-1] == "1"  # stop bit
        assert len(frame) == 1 + 8 + 1 + 1

    def test_timestamp_frame_is_35_bits(self):
        # The decoder in data_collector expects exactly 35 bits for a timestamp.
        frame = rs232_serialize(1781018634, **TS_KWARGS)
        assert len(frame) == 35  # 1 start + 32 data + 1 parity + 1 stop

    def test_stop_bits_count(self):
        frame = rs232_serialize(5, data_bits=8, parity="none", stop_bits=2)
        assert frame.endswith("11")
        assert len(frame) == 1 + 8 + 0 + 2

    @pytest.mark.parametrize("number", [-1, 2**8, 2**8 + 5])
    def test_out_of_range_raises(self, number):
        with pytest.raises(ValueError):
            rs232_serialize(number, data_bits=8)


class TestRoundTrip:
    @pytest.mark.parametrize(
        "number",
        [0, 1, 42, 2**31, 2**32 - 1, 1781018634],
    )
    def test_roundtrip_timestamp_config(self, number):
        frame = rs232_serialize(number, **TS_KWARGS)
        assert rs232_deserialize(frame, **TS_KWARGS) == number

    @pytest.mark.parametrize("parity", ["none", "even", "odd"])
    def test_roundtrip_each_parity(self, parity):
        frame = rs232_serialize(200, data_bits=8, parity=parity, stop_bits=1)
        assert rs232_deserialize(frame, data_bits=8, parity=parity, stop_bits=1) == 200


class TestDeserializeErrors:
    def test_missing_start_bit_raises(self):
        # A frame that does not begin with the start bit "0".
        frame = "1" + "1" * 8 + "1"
        with pytest.raises(ValueError):
            rs232_deserialize(frame, data_bits=8, parity="none", stop_bits=1)

    def test_missing_stop_bit_raises(self):
        frame = "0" + "0" * 8 + "0"  # stop bit should be "1"
        with pytest.raises(ValueError):
            rs232_deserialize(frame, data_bits=8, parity="none", stop_bits=1)

    def test_parity_error_raises(self):
        frame = list(rs232_serialize(200, data_bits=8, parity="even", stop_bits=1))
        # Flip the parity bit (index 1 + data_bits) to corrupt the frame.
        parity_index = 1 + 8
        frame[parity_index] = "1" if frame[parity_index] == "0" else "0"
        with pytest.raises(ValueError):
            rs232_deserialize("".join(frame), data_bits=8, parity="even", stop_bits=1)
