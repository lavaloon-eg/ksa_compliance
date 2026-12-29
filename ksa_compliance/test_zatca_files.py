# Copyright (c) 2026, LavaLoon and contributors
# For license information, please see license.txt
import base64
import datetime
import os
import shutil
import stat
import tempfile
from unittest.mock import MagicMock, patch

import frappe
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import NameOID
from frappe.tests.utils import FrappeTestCase

from ksa_compliance.ksa_compliance.doctype.zatca_business_settings.zatca_business_settings import (
    ZATCABusinessSettings,
    set_site_move,
)
from ksa_compliance.zatca_files import rebase_zatca_tool_path, write_private_file


def _generate_key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256K1())


def _cli_key(key: ec.EllipticCurvePrivateKey) -> str:
    """The format the ZATCA CLI writes a private key in: base64 DER, without PEM header lines"""
    return base64.b64encode(key.private_bytes(Encoding.DER, PrivateFormat.PKCS8, NoEncryption())).decode()


def _security_token(key: ec.EllipticCurvePrivateKey) -> str:
    """Builds a security token for a certificate of [key]: ZATCA returns the base64 certificate, base64 encoded again"""
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'test')])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return base64.b64encode(base64.b64encode(certificate.public_bytes(Encoding.DER))).decode()


class TestZatcaFiles(FrappeTestCase):
    def test_write_private_file_is_readable_only_by_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'nested', 'key.privkey')

            self.assertTrue(write_private_file(path, b'secret'))

            with open(path, 'rb') as f:
                self.assertEqual(b'secret', f.read())
            self.assertEqual(0o600, stat.S_IMODE(os.stat(path).st_mode))
            self.assertEqual(['key.privkey'], os.listdir(os.path.dirname(path)), 'no temp files should be left behind')

    def test_write_private_file_never_overwrites(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'cert.pem')
            write_private_file(path, b'old')

            self.assertFalse(write_private_file(path, b'new'))

            with open(path, 'rb') as f:
                self.assertEqual(b'old', f.read())
            self.assertEqual(['cert.pem'], os.listdir(directory), 'no temp files should be left behind')

    def test_rebase_moves_automatic_tool_path_to_current_site(self):
        old = '/home/frappe/old-bench/sites/old.site/zatca-tools/zatca-cli-2.10.0/bin/zatca-cli'
        with patch('frappe.get_site_path', side_effect=lambda *parts: os.path.join('./new.site', *parts)):
            rebased = rebase_zatca_tool_path(old)
        self.assertEqual(os.path.abspath('./new.site/zatca-tools/zatca-cli-2.10.0/bin/zatca-cli'), rebased)

    def test_rebase_keeps_manual_tool_path(self):
        manual = '/opt/zatca/zatca-cli-2.10.0/bin/zatca-cli'
        self.assertEqual(manual, rebase_zatca_tool_path(manual))


class TestSiteMove(FrappeTestCase):
    def setUp(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        site_path = patch('frappe.get_site_path', side_effect=lambda *parts: os.path.join(directory, *parts))
        site_path.start()
        self.addCleanup(site_path.stop)

        # The document is never inserted, so keep what would be saved on the instance instead
        def fake_db_set(doc, fieldname, value=None, **_):
            doc.update(fieldname if isinstance(fieldname, dict) else {fieldname: value})

        db_set = patch.object(ZATCABusinessSettings, 'db_set', fake_db_set)
        db_set.start()
        self.addCleanup(db_set.stop)

        self.key = _generate_key()
        self.settings = self._create_settings(_cli_key(self.key), _security_token(self.key))

    def _create_settings(self, key: str, security_token: str) -> ZATCABusinessSettings:
        settings: ZATCABusinessSettings = frappe.new_doc('ZATCA Business Settings')
        settings.name = f'Site Move Test {frappe.generate_hash(length=8)}'
        settings.fatoora_server = 'Simulation'
        settings.security_token = security_token
        settings.production_security_token = security_token
        settings.cli_setup = 'Manual'
        self.addCleanup(frappe.utils.password.remove_encrypted_password, settings.doctype, settings.name, 'private_key')
        write_private_file(settings.private_key_path, key.encode())
        return settings

    def _remove_zatca_files(self):
        shutil.rmtree(os.path.dirname(self.settings.private_key_path))

    def _paths(self) -> list[str]:
        return [self.settings.private_key_path, self.settings.compliance_cert_path, self.settings.cert_path]

    def test_move_restores_the_files_and_removes_the_key_from_the_database(self):
        with open(self.settings.private_key_path) as f:
            original_key = f.read()

        self.settings.prepare_site_move()

        self.assertTrue(self.settings.is_moving_sites)
        self.assertEqual(original_key, self.settings.get_password('private_key'))

        self._remove_zatca_files()
        self.settings.finish_site_move()

        with open(self.settings.private_key_path) as f:
            self.assertEqual(original_key, f.read())
        for path in self._paths():
            self.assertEqual(0o600, stat.S_IMODE(os.stat(path).st_mode), path)
        with open(self.settings.cert_path, 'rb') as f:
            self.assertTrue(f.read().startswith(b'-----BEGIN CERTIFICATE-----\n'))
        self.assertFalse(self.settings.is_moving_sites)
        self.assertIsNone(self.settings.get_password('private_key', raise_exception=False))

    def test_finish_refuses_a_key_that_does_not_match_the_certificates(self):
        self.settings.prepare_site_move()
        self._remove_zatca_files()
        other_key = _cli_key(_generate_key())
        frappe.utils.password.set_encrypted_password(
            self.settings.doctype, self.settings.name, other_key, 'private_key'
        )

        with self.assertRaisesRegex(
            frappe.ValidationError, f'{self.settings.name} does not match the certificate .*-compliance.pem'
        ):
            self.settings.finish_site_move()

        self.assertEqual(other_key, self.settings.get_password('private_key'), 'the key must be left in the database')
        self.assertTrue(self.settings.is_moving_sites)
        for path in self._paths():
            self.assertFalse(os.path.exists(path), f'{path} must not be written')

    def test_finish_refuses_an_invalid_key(self):
        self.settings.prepare_site_move()
        self._remove_zatca_files()
        frappe.utils.password.set_encrypted_password(
            self.settings.doctype, self.settings.name, 'not a key', 'private_key'
        )

        with self.assertRaisesRegex(frappe.ValidationError, 'not valid'):
            self.settings.finish_site_move()

        self.assertTrue(self.settings.is_moving_sites)

    def test_finish_requires_a_move_in_progress(self):
        with self.assertRaisesRegex(frappe.ValidationError, 'No site move is in progress'):
            self.settings.finish_site_move()

    def test_finish_never_overwrites_existing_files(self):
        self.settings.prepare_site_move()
        self._remove_zatca_files()
        write_private_file(self.settings.private_key_path, b'existing key')

        self.settings.finish_site_move()

        with open(self.settings.private_key_path, 'rb') as f:
            self.assertEqual(b'existing key', f.read())
        self.assertTrue(os.path.isfile(self.settings.cert_path), 'missing files are still restored')

    def test_prepare_requires_the_private_key_file(self):
        self._remove_zatca_files()

        with self.assertRaisesRegex(frappe.ValidationError, 'nothing to move'):
            self.settings.prepare_site_move()

    def test_prepare_requires_an_onboarded_settings(self):
        self.settings.security_token = None

        with self.assertRaisesRegex(frappe.ValidationError, 'not been onboarded'):
            self.settings.prepare_site_move()

    def test_sandbox_settings_are_not_supported(self):
        self.settings.fatoora_server = 'Sandbox'

        with self.assertRaisesRegex(frappe.ValidationError, 'Sandbox'):
            self.settings.prepare_site_move()
        with self.assertRaisesRegex(frappe.ValidationError, 'Sandbox'):
            self.settings.finish_site_move()

    def test_finish_rebases_the_paths_of_an_automatic_setup(self):
        self.settings.cli_setup = 'Automatic'
        self.settings.zatca_cli_path = '/old-bench/sites/old.site/zatca-tools/zatca-cli-2.10.0/bin/zatca-cli'
        self.settings.java_home = '/old-bench/sites/old.site/zatca-tools/jre'
        self.settings.prepare_site_move()
        self._remove_zatca_files()

        self.settings.finish_site_move()

        tools = os.path.abspath(frappe.get_site_path('zatca-tools'))
        self.assertEqual(f'{tools}/zatca-cli-2.10.0/bin/zatca-cli', self.settings.zatca_cli_path)
        self.assertEqual(f'{tools}/jre', self.settings.java_home)


class TestSetSiteMove(FrappeTestCase):
    def test_start_flag_picks_the_action(self):
        # The browser sends booleans as strings, which Frappe converts using the type hint
        prepare, finish = 'prepare_site_move', 'finish_site_move'
        for start, method in ((True, prepare), ('true', prepare), (False, finish), ('false', finish), ('0', finish)):
            with self.subTest(start=start), patch('frappe.get_doc') as get_doc:
                settings = get_doc.return_value = MagicMock()

                set_site_move('["Settings A"]', start)

                get_doc.assert_called_once_with('ZATCA Business Settings', 'Settings A')
                getattr(settings, method).assert_called_once_with()

    def test_reports_all_records_in_one_message(self):
        frappe.clear_messages()
        with patch('frappe.get_doc'):
            set_site_move('["Settings A", "Settings B"]', True)

        messages = frappe.get_message_log()
        self.assertEqual(1, len(messages))
        self.assertIn('Settings A, Settings B', messages[0]['message'])

    def test_reports_no_success_when_a_later_record_fails(self):
        frappe.clear_messages()
        failing = MagicMock()
        failing.prepare_site_move.side_effect = frappe.ValidationError
        with patch('frappe.get_doc', side_effect=[MagicMock(), failing]), self.assertRaises(frappe.ValidationError):
            set_site_move('["Settings A", "Settings B"]', True)

        self.assertEqual([], frappe.get_message_log())

    def test_requires_a_selection(self):
        with self.assertRaisesRegex(frappe.ValidationError, 'Select at least one'):
            set_site_move('[]', True)
