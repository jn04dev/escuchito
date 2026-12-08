import asyncio
import struct
import unittest
from unittest.mock import patch
from escuchito_core.capture.device_sync import rtc, protocol as p

NOW = 1_800_000_000

class ClockClient:
    def __init__(self, value, *, fail_read=False, fail_write=False, ignore_write=False):
        self.value=value
        self.fail_read=fail_read
        self.fail_write=fail_write
        self.ignore_write=ignore_write
        self.writes=[]
    async def read_gatt_char(self, char):
        if self.fail_read: raise RuntimeError('read failed')
        return struct.pack('<I',self.value)
    async def write_gatt_char(self, char, data, response):
        if self.fail_write: raise RuntimeError('write failed')
        self.writes.append((char,bytes(data),response))
        if not self.ignore_write:self.value=struct.unpack('<I',data)[0]

class ClockTests(unittest.IsolatedAsyncioTestCase):
    async def test_corrects_old_recent_and_future_clocks_and_verifies(self):
        for value in (0,NOW-1267892,NOW+3600):
            with self.subTest(value=value):
                client=ClockClient(value)
                order=[]
                result=await rtc.check_rtc(client,now_fn=lambda:NOW,before_write=lambda:order.append(len(client.writes)))
                self.assertEqual(order,[0])
                self.assertTrue(result.verified)
                self.assertTrue(result.updated)
                self.assertEqual(result.offset_s,NOW-value)
                self.assertEqual(client.writes,[(p.RTC_WRITE_CHAR,struct.pack('<I',NOW),True)])
    async def test_five_second_tolerance_avoids_unnecessary_writes(self):
        client=ClockClient(NOW-5)
        result=await rtc.check_rtc(client,now_fn=lambda:NOW)
        self.assertTrue(result.verified)
        self.assertFalse(result.updated)
        self.assertEqual(client.writes,[])
    async def test_failures_are_reported_not_claimed_verified(self):
        for options in ({'fail_read':True},{'fail_write':True},{'ignore_write':True}):
            with self.subTest(options=options):
                client=ClockClient(NOW-999,**options)
                result=await rtc.check_rtc(client,now_fn=lambda:NOW)
                self.assertFalse(result.verified)
                self.assertTrue(result.error)
    async def test_evidence_failure_prevents_clock_mutation(self):
        client=ClockClient(NOW-999)
        def failed():raise RuntimeError('evidence not invalidated')
        result=await rtc.check_rtc(client,now_fn=lambda:NOW,before_write=failed)
        self.assertTrue(result.error)
        self.assertEqual(client.writes,[])
    async def test_gatt_read_is_bounded(self):
        class Silent(ClockClient):
            async def read_gatt_char(self,char):await asyncio.sleep(10)
        with patch.object(rtc,'GATT_TIMEOUT_S',0.01):
            result=await rtc.check_rtc(Silent(NOW),now_fn=lambda:NOW)
        self.assertFalse(result.verified)
        self.assertIn('TimeoutError',result.error)
    async def test_bad_host_clock_cannot_overwrite_device(self):
        client=ClockClient(NOW)
        result=await rtc.check_rtc(client,now_fn=lambda:0)
        self.assertTrue(result.error)
        self.assertEqual(client.writes,[])
