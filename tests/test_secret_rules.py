# SPDX-License-Identifier: Apache-2.0
"""Tests for the content rules of the secret scan."""

import unittest

from ha_gitops.rules import secret_rules as secret_scan


class ScanTest(unittest.TestCase):
    def test_flags_real_looking_secrets(self):
        cases = {
            "private key block": b"-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n",
            "GitHub token": b"token = ghp_" + b"a" * 36 + b"\n",
            "AWS access key": b"id: AKIAABCDEFGHIJKLMNOP\n",
            "inline credential": b"mqtt:\n  password: SuperSecretPassw0rd\n",
        }
        for label, data in cases.items():
            self.assertEqual(secret_scan.scan(data), label)
        self.assertEqual(secret_scan.scan(b'  "api_key": "abcd1234efgh"\n'), "inline credential")

    def test_leaves_normal_config_alone(self):
        for data in (
            b"mqtt:\n  password: !secret mqtt_password\n",
            b"password: '{{ states(\"input_text.pw\") }}'\n",
            b"password: ${MQTT_PASSWORD}\n",
            b"api_key: changeme\n",
            b"api_key: CHANGE_ME\n",
            b"password: short\n",
            b"- alias: Reset password reminder\n  trigger: []\n",
        ):
            self.assertIsNone(secret_scan.scan(data), data)

    def test_binary_content_still_checked_for_keys_and_tokens(self):
        self.assertEqual(
            secret_scan.scan(b"\0\0 -----BEGIN RSA PRIVATE KEY-----"), "private key block"
        )
        self.assertIsNone(secret_scan.scan(b"\0\0\npassword: SuperSecretPassw0rd\n"))

    def test_inline_rule_follows_the_kind_of_file(self):
        label = b'{\n  "password": "Password"\n}\n'
        self.assertEqual(secret_scan.scan(label, path="www/data.json"), "inline credential")
        for path in (
            "custom_components/x/translations/en.json",
            "custom_components/x/strings.json",
        ):
            self.assertIsNone(secret_scan.scan(label, path=path), path)
        for code in (
            b"password = entry.data[CONF_PASSWORD]\n",
            b"    password: Optional[str] = None\n",
            b'    "password": "password",\n',
            b"api_key=self._api_key,\n",
        ):
            self.assertIsNone(secret_scan.scan(code, path="custom_components/x/api.py"), code)
            self.assertEqual(secret_scan.scan(code, path="x.yaml"), "inline credential")
        for code in (b'password = "hunter2abc"\n', b"  'api_key': 'abcd1234efgh',\n"):
            self.assertEqual(secret_scan.scan(code, path="a/b.py"), "inline credential", code)
        # A token is a token in any file, allowed or not
        token = b'"t": "ghp_' + b"a" * 36 + b'"'
        self.assertEqual(
            secret_scan.scan(token, path="x/translations/en.json", inline=False), "GitHub token"
        )
        self.assertIsNone(secret_scan.scan(b"password: SuperSecretPassw0rd\n", inline=False))

    def test_value_length_is_counted_in_characters(self):
        self.assertIsNone(secret_scan.scan("password: пароль\n".encode()))
        self.assertEqual(secret_scan.scan("password: парольпароль\n".encode()), "inline credential")

    def test_match_across_a_chunk_boundary(self):
        token = b"ghp_" + b"a" * 36
        self.assertEqual(
            secret_scan.scan_chunks(iter([b"x " + token[:20], token[20:] + b" y"])), "GitHub token"
        )


if __name__ == "__main__":
    unittest.main()
