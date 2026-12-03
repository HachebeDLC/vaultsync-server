import unittest
import requests

SERVER_URL = "http://localhost:5436"

class TestAccountAPI(unittest.TestCase):
    def test_key_endpoint_needs_a_token(self):
        resp = requests.get(f"{SERVER_URL}/api/v1/auth/key")
        self.assertEqual(resp.status_code, 401, "Expected 401 Unauthorized without token")

    def test_old_recovery_payload_endpoint_is_gone(self):
        resp = requests.post(f"{SERVER_URL}/api/v1/auth/recovery/payload", json={
            "email": "test@example.com"
        })
        self.assertEqual(resp.status_code, 404)

if __name__ == "__main__":
    unittest.main()
