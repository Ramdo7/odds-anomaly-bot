import asyncio
import json

from oddsbot.sources.winamax import Winamax, decode_payload, encode_packet, parse_events, parse_match

from .fixtures import WINAMAX_STATE


def test_payload_codec():
    handshake = '{"sid":"abc","upgrades":["websocket"],"pingInterval":25000}'
    text = encode_packet("0" + handshake) + encode_packet("40")
    assert decode_payload(text) == ["0" + handshake, "40"]
    assert decode_payload("") == []


class FakeResponse:
    def __init__(self, text, status=200):
        self.text, self.status_code = text, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class FakeSocketServer:
    """Mimics Winamax's Engine.IO v3 polling endpoint."""

    def __init__(self, reply_state):
        self.reply_state = reply_state
        self.request_id = None
        self.polls = 0
        self.route = None

    async def get(self, url, params=None, **kw):
        if "sid" not in params:
            return FakeResponse(encode_packet('0{"sid":"S1","pingInterval":25000}') + encode_packet("40"))
        self.polls += 1
        if self.polls == 1:
            # unsolicited live update first: must be ignored
            push = "42" + json.dumps(["m", {"matches": {}, "bets": {"x": {}}}])
            return FakeResponse(encode_packet(push))
        reply = "42" + json.dumps(["m", {**self.reply_state, "requestId": self.request_id}])
        return FakeResponse(encode_packet("3") + encode_packet(reply))

    async def post(self, url, params=None, data=None, **kw):
        assert params["sid"] == "S1"
        packet = decode_payload(data)[0]
        event, payload = json.loads(packet[2:])
        assert event == "m"
        self.request_id, self.route = payload["requestId"], payload["route"]
        return FakeResponse("ok")


def test_socket_request_waits_for_matching_reply():
    server = FakeSocketServer(WINAMAX_STATE)
    src = Winamax(server, {})

    async def run():
        events = await src.list_events({"name": "LaLiga", "winamax": "1/32/36"})
        assert server.route == "tournament:36"
        quotes = await src.event_quotes(events[0])
        assert server.route == "match:72478780"
        return events, quotes

    events, quotes = asyncio.run(run())
    assert len(events) == 1 and events[0].sr_id == 72478780
    expected = parse_match(src, events[0], WINAMAX_STATE)
    assert len(quotes) == len(expected) > 0
    assert parse_events(WINAMAX_STATE, 36)[0].home == "Real Madrid"
