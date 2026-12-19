"""Webhook signature tests: the public vector, rotation, stale time and tampering."""

from __future__ import annotations

import unittest

from seller360_site import SignatureError, compute_signature, verify_signature

SECRET = "whsec_test_seller360"
T = 1762930000
BODY = b'{"id":"evt_test","type":"ping"}'
VECTOR = "25ece598dedd14967fd7b77a3a873814605f38d98eac7bad39feecc1f8559349"


class SignatureTests(unittest.TestCase):
    """SPEC §5 and §7: signature behaviour."""

    def test_public_vector(self) -> None:
        self.assertEqual(compute_signature(SECRET, T, BODY), VECTOR)
        self.assertEqual(verify_signature(BODY, f"t={T},v1={VECTOR}", SECRET, now=T), T)

    def test_rotation_any_v1_matches(self) -> None:
        other = compute_signature("whsec_old_secret", T, BODY)
        header = f"t={T},v1={other},v1={VECTOR}"
        self.assertEqual(verify_signature(BODY, header, SECRET, now=T), T)
        self.assertEqual(verify_signature(BODY, header, "whsec_old_secret", now=T), T)
        # Order and spaces do not matter.
        self.assertEqual(verify_signature(BODY, f"v1={VECTOR}, t={T}", SECRET, now=T), T)

    def test_stale_timestamp(self) -> None:
        header = f"t={T},v1={VECTOR}"
        verify_signature(BODY, header, SECRET, now=T + 300)
        with self.assertRaises(SignatureError):
            verify_signature(BODY, header, SECRET, now=T + 301)
        with self.assertRaises(SignatureError):
            verify_signature(BODY, header, SECRET, now=T - 301)
        verify_signature(BODY, header, SECRET, now=T + 900, tolerance=1000)

    def test_tampered_body(self) -> None:
        with self.assertRaises(SignatureError):
            verify_signature(b'{"id":"evt_test","type":"pong"}', f"t={T},v1={VECTOR}", SECRET, now=T)

    def test_wrong_secret_and_bad_headers(self) -> None:
        with self.assertRaises(SignatureError):
            verify_signature(BODY, f"t={T},v1={VECTOR}", "whsec_other", now=T)
        for header in ("", f"v1={VECTOR}", f"t={T}", f"t=abc,v1={VECTOR}"):
            with self.assertRaises(SignatureError, msg=header):
                verify_signature(BODY, header, SECRET, now=T)

    def test_str_body_is_utf8(self) -> None:
        self.assertEqual(compute_signature(SECRET, T, BODY.decode()), VECTOR)


if __name__ == "__main__":
    unittest.main()
