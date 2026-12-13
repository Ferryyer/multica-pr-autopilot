import asyncio
import base64
import importlib.util
import json
import unittest

from decisions import card_capable_client


@unittest.skipUnless(importlib.util.find_spec('lark_oapi'), 'optional Feishu SDK is not installed')
class CardFramesTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Import after the isolated test loop is installed. The SDK captures a loop during module import.
        import lark_oapi as lark
        from lark_oapi.ws.pb.pbbp2_pb2 import Frame
        from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

        self.frame_type = Frame
        self.callbacks, self.written = [], []

        def receive(data):
            self.callbacks.append(data.header.event_id)
            return P2CardActionTriggerResponse({'toast': {'type': 'success', 'content': 'recorded'}})

        builder = lark.EventDispatcherHandler.builder('', '').register_p2_card_action_trigger(receive)
        builder.register_p2_im_message_receive_v1(lambda data: self.callbacks.append(data.event.message.message_id))
        handler = builder.build()
        client_type = card_capable_client(lark.ws.Client)
        self.client = client_type('fixture-app', 'fixture-secret', event_handler=handler)

        async def write(payload):
            frame = Frame()
            frame.ParseFromString(payload)
            self.written.append(frame)

        self.client._write_message = write
        self.payload = json.dumps({'schema': '2.0', 'header': {'event_type': 'card.action.trigger',
                    'event_id': 'real-sdk-shape'}, 'event': {'host': 'im_message',
                    'operator': {'open_id': 'ou_owner', 'tenant_key': 'tenant'},
                    'action': {'value': {'action': 'approve'}}}}).encode()

    async def asyncTearDown(self):
        task = self.client._cache._cron
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def frame(self, payload, total=1, seq=0, msg='frame'):
        frame = self.frame_type()
        frame.SeqID, frame.LogID, frame.service, frame.method = 0, 0, 0, 1
        frame.payload = payload
        for key, value in [('type', 'card'), ('message_id', msg), ('trace_id', 'trace'), ('sum', str(total)), ('seq', str(seq))]:
            h = frame.headers.add()
            h.key, h.value = key, value
        return frame

    async def test_real_sdk_dispatches_card_and_returns_ack_with_original_frame_type(self):
        await self.client._handle_data_frame(self.frame(self.payload))
        self.assertEqual(self.callbacks, ['real-sdk-shape'])
        self.assertEqual(len(self.written), 1)
        self.assertEqual(next(h.value for h in self.written[0].headers if h.key == 'type'), 'card')
        response = json.loads(self.written[0].payload)
        self.assertEqual(response['code'], 200)
        self.assertEqual(json.loads(base64.b64decode(response['data']))['toast']['content'], 'recorded')

    async def test_fragmented_callback_is_assembled_once(self):
        half = len(self.payload) // 2
        await self.client._handle_data_frame(self.frame(self.payload[:half], total=2, seq=0))
        self.assertFalse(self.callbacks)
        await self.client._handle_data_frame(self.frame(self.payload[half:], total=2, seq=1))
        self.assertEqual(self.callbacks, ['real-sdk-shape'])
        self.assertEqual(len(self.written), 1)

    async def test_bad_callback_returns_error_without_sensitive_logs(self):
        await self.client._handle_data_frame(self.frame(b'{broken'))
        self.assertEqual(json.loads(self.written[0].payload)['code'], 500)
        self.assertFalse(self.callbacks)

    async def test_ordinary_messages_keep_the_original_sdk_path(self):
        payload = json.dumps({'schema': '2.0', 'header': {'event_type': 'im.message.receive_v1',
            'event_id': 'message-event'}, 'event': {'message': {'message_id': 'om_original'}}}).encode()
        frame = self.frame(payload)
        next(h for h in frame.headers if h.key == 'type').value = 'event'
        await self.client._handle_data_frame(frame)
        self.assertEqual(self.callbacks, ['om_original'])
        self.assertEqual(json.loads(self.written[0].payload)['code'], 200)
        self.assertEqual(self.client.personal_card_frames, 0)


if __name__ == '__main__':
    unittest.main()
