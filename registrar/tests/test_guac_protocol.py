"""The guacamole wire format, guacd's handshake, and the filter that keeps private data off a screen."""

from __future__ import annotations

import pytest

from registrar.guac import Decoder, GuacdError, GuacdSocket, ProtocolError, encode, screen_only


def test_lengths_count_characters_not_bytes():
    """RED before: 'é' was sent with length 2, and guacd dropped the connection on the next element."""
    assert encode("key", "é", "") == "3.key,1.é,0.;"


def test_an_instruction_may_arrive_in_any_pieces():
    wire = (encode("name", "héllo;1.x,") + encode("sync", "1")).encode()
    decoder = Decoder()
    got = [i for n in range(len(wire)) for i in decoder.feed(wire[n:n + 1])]
    assert got == [("name", "héllo;1.x,"), ("sync", "1")]


@pytest.mark.parametrize("junk", ["GET / HTTP/1.1", ".x;", "-1.x;", "1.ab;", "99999999.x", "²."])
def test_what_is_not_the_protocol_is_refused(junk):
    with pytest.raises(ProtocolError):
        Decoder().feed(junk)


def test_an_endless_instruction_is_refused():
    with pytest.raises(ProtocolError, match="too long"):
        Decoder().feed("9999999." + "x" * (1 << 20))


class FakeGuacd:
    def __init__(self, *answers: str):
        self.answers = [a.encode() for a in answers]
        self.sent = b""

    def sendall(self, data):
        self.sent += data

    def recv(self, _size):
        return self.answers.pop(0) if self.answers else b""


def _connect(*answers, target="ssh", **args):
    guacd = FakeGuacd(*answers)
    link = GuacdSocket("h", 1, opener=lambda *_: guacd)
    ref = link.connect(target, args=args, width=800, height=600, dpi=96)
    return ref, link, Decoder().feed(guacd.sent)


def test_the_handshake_answers_arguments_by_the_names_guacd_gives():
    """RED before: values were sent blindly, in the caller's order, before guacd had named any."""
    ref, link, sent = _connect(
        encode("args", "VERSION_1_5_0", "port", "hostname", "font-size"),
        encode("ready", "$id") + encode("size", "0", "800", "600"),
        hostname="203.0.113.10", port="22")
    assert ref == "$id"
    assert sent[0] == ("select", "ssh")
    assert sent[1] == ("size", "800", "600", "96")
    assert sent[-1] == ("connect", "VERSION_1_5_0", "22", "203.0.113.10", "")
    assert link.read() == [("size", "0", "800", "600")]  # what came with `ready` is not lost


def test_a_dead_session_is_an_error():
    with pytest.raises(GuacdError, match="No such connection"):
        _connect(encode("error", "No such connection.", "516"), target="$gone")
    with pytest.raises(GuacdError):
        _connect(target="$gone")


def test_screen_only_drops_clipboard_and_files_with_their_data():
    show = screen_only()
    stream = [
        (("img", "1", "14", "0", "image/png", "0", "0"), True), (("blob", "1", "cGl4"), True),
        (("clipboard", "2", "text/plain"), False), (("blob", "2", "c2VjcmV0"), False),
        (("blob", "1", "cGl4"), True), (("end", "2"), False), (("end", "1"), True),
        (("filesystem", "0", "/"), False),
        (("body", "0", "2", "text/plain", "/etc/passwd"), False), (("blob", "2", "cm9vdA=="), False),
        # guacd gave the stream up without an `end` and uses its index again, for the screen.
        (("img", "2", "14", "0", "image/png", "0", "0"), True), (("blob", "2", "cGl4"), True),
        (("sync", "1"), True),
    ]
    assert [show(i) for i, _ in stream] == [visible for _, visible in stream]
