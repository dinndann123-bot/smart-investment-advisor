import os
import unittest
from unittest.mock import patch
from fastapi import HTTPException

from app_v66_base_3 import test_alpaca_settings, save_alpaca_settings, clear_alpaca_settings


class HostedSettingsSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_render_cannot_change_or_clear_credentials(self):
        with patch.dict(os.environ, {"RENDER": "true"}):
            for endpoint, args in ((test_alpaca_settings, ({},)), (save_alpaca_settings, ({},)), (clear_alpaca_settings, ())):
                with self.assertRaises(HTTPException) as raised:
                    await endpoint(*args)
                self.assertEqual(raised.exception.status_code, 403)
