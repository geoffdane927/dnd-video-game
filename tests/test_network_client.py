import asyncio
import unittest

from network_client import NetworkClient


class NetworkClientRecoveryTests(unittest.TestCase):
    def test_old_session_commands_are_discarded_before_reconnect(self):
        client = NetworkClient("ws://127.0.0.1:8765", "test-token")
        client._outgoing = asyncio.Queue()
        client._outgoing.put_nowait({"type": "despawn", "entity_id": 7})
        client._outgoing.put_nowait({"type": "move_entity", "entity_id": 8,
                                     "position": [1000, 0, 1000]})

        client._discard_pending_messages()

        self.assertTrue(client._outgoing.empty())


if __name__ == "__main__":
    unittest.main()
