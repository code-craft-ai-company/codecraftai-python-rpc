"""
    Regression tests for codec defects:

    - MYT-228: varints are bounded, so a hostile payload cannot make decoding take quadratic time.
    - MYT-229: a peer-supplied exception type name cannot rebuild SystemExit / KeyboardInterrupt / GeneratorExit.
    - MYT-430: encoded exception args are used on decode.
    - MYT-770: a registered (str, Enum) member arrives as the member, an unregistered one as its value.
    - MYT-771: an explicit ByValue wrapper flattens an instance of a @by_ref class.
"""

import enum
import time
import unittest

from ccai.errors.exceptions import ConfigurationError, SemanticError

from ccai.rpc.errors import RemoteError, SerializationError
from ccai.rpc.core.proxy.wrappers import ByValue, by_ref
from ccai.rpc.core.serialization import decode, encode, register_enum, register_flattenable
from ccai.rpc.core.serialization.codec import MAX_INT_VARINT_BYTES
from ccai.rpc.core.serialization.tags import FORMAT_VERSION, Tag


def _exception_payload(type_name: str, message: str) -> bytes:
    """
        Builds an EXCEPTION value exactly as a peer could put it on the wire.
    """
    def text(value: str) -> bytes:
        raw = value.encode("utf-8")
        return bytes([len(raw)]) + raw
    return bytes([FORMAT_VERSION, int(Tag.EXCEPTION)]) + text(type_name) + text(message) + bytes([0]) + text("")


class TestVarintIsBounded(unittest.TestCase):

    def test_overlong_varint_rejected_quickly(self) -> None:
        payload = bytes([FORMAT_VERSION, int(Tag.INT)]) + b"\xff" * 200_000 + b"\x01"
        started = time.monotonic()
        with self.assertRaises(SerializationError):
            decode(payload)
        self.assertLess(time.monotonic() - started, 0.1)
        return

    def test_overlong_length_prefix_rejected_quickly(self) -> None:
        payload = bytes([FORMAT_VERSION, int(Tag.STR)]) + b"\xff" * 200_000 + b"\x01"
        started = time.monotonic()
        with self.assertRaises(SerializationError):
            decode(payload)
        self.assertLess(time.monotonic() - started, 0.1)
        return

    def test_large_int_within_bound_round_trips(self) -> None:
        value = -(2 ** 4000) + 12345
        self.assertEqual(decode(encode(value)), value)
        return

    def test_int_beyond_bound_rejected_on_encode(self) -> None:
        with self.assertRaises(SerializationError):
            encode(2 ** (7 * MAX_INT_VARINT_BYTES + 7))
        return


class TestPeerCannotChooseProcessExitingExceptions(unittest.TestCase):

    def _assert_not_rebuilt(self, type_name: str, forbidden: type) -> None:
        result = decode(_exception_payload(type_name, "peer told this process to exit"))
        self.assertNotIsInstance(result, forbidden)
        self.assertIsInstance(result, Exception)
        return

    def test_system_exit_not_rebuilt(self) -> None:
        self._assert_not_rebuilt("builtins.SystemExit", SystemExit)
        return

    def test_keyboard_interrupt_not_rebuilt(self) -> None:
        self._assert_not_rebuilt("builtins.KeyboardInterrupt", KeyboardInterrupt)
        return

    def test_generator_exit_not_rebuilt(self) -> None:
        self._assert_not_rebuilt("builtins.GeneratorExit", GeneratorExit)
        return

    def test_semantic_error_still_rebuilt(self) -> None:
        self.assertIsInstance(decode(_exception_payload("ccai.errors.exceptions.SemanticError", "misuse")), SemanticError)
        return

    def test_configuration_error_still_rebuilt(self) -> None:
        self.assertIsInstance(decode(_exception_payload("ccai.errors.exceptions.ConfigurationError", "bad input")),
                              ConfigurationError)
        return

    def test_refused_type_keeps_its_remote_type_name(self) -> None:
        result = decode(_exception_payload("builtins.SystemExit", "peer told this process to exit"))
        self.assertIsInstance(result, RemoteError)
        self.assertEqual(result.remote_type_name, "builtins.SystemExit")
        return


class TestExceptionArgsRoundTrip(unittest.TestCase):

    def test_key_error_keeps_its_key(self) -> None:
        result = decode(encode(KeyError("k")))
        self.assertEqual(result.args, ("k",))
        return

    def test_os_error_keeps_errno(self) -> None:
        result = decode(encode(FileNotFoundError(2, "No such file")))
        self.assertIsInstance(result, FileNotFoundError)
        self.assertEqual(result.errno, 2)
        self.assertEqual(result.strerror, "No such file")
        return

    def test_multi_argument_exception_keeps_its_type(self) -> None:
        original = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        result = decode(encode(original))
        self.assertIsInstance(result, UnicodeDecodeError)
        self.assertNotIsInstance(result, RemoteError)
        return

    def test_exception_without_args_payload_uses_message(self) -> None:
        result = decode(_exception_payload("builtins.ValueError", "only a message"))
        self.assertEqual(result.args, ("only a message",))
        return


class Shade(str, enum.Enum):
    LIGHT = "light"
    DARK = "dark"


register_enum("verify.shade", Shade)


class TestStrEnumRoundTrip(unittest.TestCase):

    def test_registered_str_enum_arrives_as_member(self) -> None:
        result = decode(encode(Shade.DARK))
        self.assertIs(result, Shade.DARK)
        return

    def test_unregistered_str_enum_travels_as_its_value(self) -> None:
        class Tone(str, enum.Enum):
            WARM = "warm"
        result = decode(encode(Tone.WARM))
        self.assertEqual(result, "warm")
        self.assertIs(type(result), str)
        return

    def test_unregistered_int_enum_still_rejected(self) -> None:
        class Level(enum.IntEnum):
            HIGH = 3
        with self.assertRaises(SerializationError):
            encode(Level.HIGH)
        return


@by_ref
class Gadget:

    def __init__(self, size: int = 0) -> None:
        self.size = size
        return

    def flatten(self) -> dict:
        return {"size": self.size}

    @classmethod
    def unflatten(cls, data: dict) -> "Gadget":
        return cls(data["size"])


register_flattenable("verify.gadget", Gadget)


class TestByValueOverridesByRef(unittest.TestCase):

    def test_by_value_wrapper_flattens_by_ref_instance(self) -> None:
        calls = []

        def ref_encoder(obj):
            calls.append(obj)
            return None

        result = decode(encode(ByValue(Gadget(7)), ref_encoder=ref_encoder))
        self.assertEqual(calls, [])
        self.assertIsInstance(result, Gadget)
        self.assertEqual(result.size, 7)
        return

    def test_by_value_wrapper_on_unflattenable_by_ref_instance_rejected(self) -> None:
        @by_ref
        class Opaque:
            pass
        with self.assertRaises(SerializationError):
            encode(ByValue(Opaque()), ref_encoder=lambda obj: None)
        return


if __name__ == "__main__":
    unittest.main()
