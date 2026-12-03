import unittest
import psycopg2
import os

DB_HOST = os.environ.get("DB_HOST", "localhost")
DB_NAME = os.environ.get("DB_NAME", "vaultsync")
DB_USER = os.environ.get("DB_USER", "vaultsync")
DB_PASS = os.environ.get("DB_PASS", "vaultsync_password")

class TestDBSchema(unittest.TestCase):
    def test_key_wrapping_columns_exist(self):
        conn = psycopg2.connect(host=DB_HOST, database=DB_NAME, user=DB_USER, password=DB_PASS)
        cur = conn.cursor()

        for column in ("wrapped_key", "recovery_wrapped_key", "key_reset_at"):
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name='users' AND column_name=%s", (column,))
            self.assertIsNotNone(cur.fetchone(), f"{column} column missing")

        # The security-question recovery is gone.
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name='users' AND column_name='recovery_payload'")
        self.assertIsNone(cur.fetchone(), "recovery_payload column should be dropped")

        for table in ("password_resets", "key_transfers"):
            cur.execute("SELECT to_regclass(%s)", (table,))
            self.assertIsNotNone(cur.fetchone()[0], f"{table} table missing")

        cur.close()
        conn.close()

if __name__ == "__main__":
    unittest.main()
