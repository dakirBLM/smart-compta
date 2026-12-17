import json
import csv
import os
from datetime import date
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.storage import Storage, default_storage
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management import call_command, CommandError
from rest_framework import status
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.test import APIRequestFactory, APITestCase
from openpyxl import load_workbook

from .models import BankAccount, BankStatement, BankStatementSubmission, ClientAccess, ClientComptable, Ecriture, Entreprise, ExerciceAnnee, Facture, Fournisseur, Journal, LigneEcriture, Message, MessageAttachment, SCFAccount
from .account_helpers import apply_scf_subaccounts
from .bank_test_utils import make_bank
from .reports import build_balance, build_grand_livre
from .scanner import WebhookError, persist_extraction, upload_invoice_image
from .bank_statements import BankStatementError
from .serializers import FactureSerializer
from .views import MAX_BANK_STATEMENT_UPLOAD_BYTES, MAX_MESSAGE_ATTACHMENT_BYTES

SCF_TABLE_CSV = Path(__file__).resolve().parent.parent / "data" / "LA_TABLE_SCF.csv"


def load_scf_table():
    call_command("import_scf", str(SCF_TABLE_CSV), verbosity=0)


class FactureImageUrlSerializerTests(APITestCase):
    def test_relative_image_url_is_made_absolute(self):
        User = get_user_model()
        accountant = User.objects.create_user(
            username="invoice-accountant",
            email="invoice@example.com",
            password="SecurePass123!",
            role="accountant",
        )
        entreprise = Entreprise.objects.create(
            nom="ACME Invoice",
            date_creation=date(2026, 1, 1),
            exercice_comptable="2026",
            accountant=accountant,
        )
        facture = Facture.objects.create(
            entreprise=entreprise,
            client=accountant,
            numero_facture="INV-001",
            date_facture=date(2026, 1, 10),
            montant_ttc=100,
            image_url="/media/factures/inv-001.jpg",
            statut=Facture.Statut.VALIDE,
        )

        request = APIRequestFactory().get("/api/factures/")
        serializer = FactureSerializer(facture, context={"request": request})

        self.assertEqual(
            serializer.data["image_url"],
            "http://testserver/media/factures/inv-001.jpg",
        )

    def test_local_upload_falls_back_to_media_storage(self):
        with patch.dict(os.environ, {"CLOUDINARY_URL": ""}, clear=False):
            url = upload_invoice_image(b"fake-image-bytes", "invoice.jpg")

        self.assertTrue(url.startswith("/media/factures/"))
        self.assertTrue(url.endswith("invoice.jpg"))

    def test_cloudinary_failure_falls_back_to_local_media_storage(self):
        with patch.dict(os.environ, {"CLOUDINARY_URL": "cloudinary://bad:credentials@cloud"}, clear=False):
            with patch("core.scanner._upload_public_url", side_effect=Exception("bad creds")):
                url = upload_invoice_image(b"fake-image-bytes", "invoice.jpg")

        self.assertTrue(url.startswith("/media/factures/"))
        self.assertTrue(url.endswith("invoice.jpg"))


class PrivateDurableTestStorage(Storage):
    files = {}

    def _open(self, name, mode="rb"):
        return ContentFile(self.files[name], name=name)

    def _save(self, name, content):
        self.files[name] = content.read()
        return name

    def delete(self, name):
        self.files.pop(name, None)

    def exists(self, name):
        return name in self.files

    def size(self, name):
        return len(self.files[name])

    def url(self, name):
        raise NotImplementedError


TEST_STORAGES = {
    "default": {"BACKEND": "core.tests.PrivateDurableTestStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}


class ImportScfCommandTests(TestCase):
    def test_import_succeeds_when_csv_contains_global_512_and_updates_existing_account(self):
        SCFAccount.objects.create(
            numero_compte="512", libelle="Old label", classe=4
        )
        with TemporaryDirectory() as temp_dir:
            csv_path = Path(temp_dir) / "scf.csv"
            csv_path.write_text(
                "classe,numero_compte,libelle\n"
                '5,512,"Banques comptes courants"\n'
                '4,401,"Fournisseurs"\n',
                encoding="utf-8",
            )

            call_command("import_scf", str(csv_path), verbosity=0)

        global_bank = SCFAccount.objects.get(
            entreprise__isnull=True, numero_compte="512"
        )
        self.assertEqual(global_bank.libelle, "Banques comptes courants")
        self.assertEqual(global_bank.classe, 5)
        self.assertTrue(SCFAccount.objects.filter(
            entreprise__isnull=True, numero_compte="401"
        ).exists())

    def test_import_fails_when_csv_file_is_missing(self):
        with TemporaryDirectory() as temp_dir:
            csv_path = Path(temp_dir) / "missing.csv"

            with self.assertRaisesRegex(CommandError, "CSV file not found"):
                call_command("import_scf", str(csv_path), verbosity=0)

    def test_import_fails_and_rolls_back_when_csv_does_not_contain_global_512(self):
        with TemporaryDirectory() as temp_dir:
            csv_path = Path(temp_dir) / "scf.csv"
            csv_path.write_text(
                "classe,numero_compte,libelle\n"
                '4,401,"Fournisseurs"\n',
                encoding="utf-8",
            )

            with self.assertRaisesRegex(
                CommandError, "SCF account 512.*CSV contains account 512"
            ):
                call_command("import_scf", str(csv_path), verbosity=0)

        self.assertFalse(SCFAccount.objects.exists())


class CompanyBankAccountAPITests(APITestCase):
    def setUp(self):
        self.accountant = get_user_model().objects.create_user(
            username="bank-api-accountant", password="test-pass", role="accountant"
        )
        self.other_accountant = get_user_model().objects.create_user(
            username="bank-api-other-accountant", password="test-pass", role="accountant"
        )
        SCFAccount.objects.create(numero_compte="512", libelle="Banques", classe=5)
        self.client.force_authenticate(self.accountant)
        self.list_url = "/api/entreprises/"

    def company_payload(self, name, **extra):
        payload = {
            "nom": name,
            "date_creation": "2026-01-01",
            "exercice_comptable": "2026",
            "bank_accounts": [{"bank_name": "First bank"}],
        }
        payload.update(extra)
        return payload

    def test_company_and_client_are_created_together(self):
        payload = self.company_payload(
            "With client",
            client={"nom_client": "Ali", "username": "ali", "password": "Str0ng!Passw0rd#"},
        )

        response = self.client.post(self.list_url, payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        access = ClientAccess.objects.get(client__username="ali")
        self.assertEqual(access.entreprise_id, response.data["id"])

    def test_taken_username_creates_neither_company_nor_client(self):
        get_user_model().objects.create_user(username="ali", password="x", role="client")
        payload = self.company_payload(
            "Taken username",
            client={"nom_client": "Ali", "username": "ali", "password": "Str0ng!Passw0rd#"},
        )

        response = self.client.post(self.list_url, payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("username", response.data)
        self.assertFalse(Entreprise.objects.filter(nom="Taken username").exists())
        self.assertEqual(ClientAccess.objects.count(), 0)

    def test_duplicate_nif_answers_400_not_500(self):
        payload = self.company_payload("Twice", nif="123456789012345")
        self.client.post(self.list_url, payload, format="json")

        response = self.client.post(self.list_url, payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("nif", response.data)

    def test_editing_to_a_used_nis_answers_400_not_500(self):
        self.client.post(
            self.list_url, self.company_payload("Taken", nis="987654321098765"), format="json"
        )
        other = self.client.post(self.list_url, self.company_payload("Other"), format="json")

        response = self.client.put(
            f"{self.list_url}{other.data['id']}/", {"nis": "987654321098765"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("nis", response.data)

    def test_new_company_requires_at_least_one_bank(self):
        for bank_accounts in ([], [{"bank_name": "   "}], [{"account_number": "123"}]):
            response = self.client.post(
                self.list_url,
                self.company_payload("No bank company", bank_accounts=bank_accounts),
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, bank_accounts)
            self.assertIn("bank_accounts", response.data)

        omitted = self.company_payload("No bank company")
        del omitted["bank_accounts"]
        response = self.client.post(self.list_url, omitted, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(Entreprise.objects.filter(nom="No bank company").exists())
        self.assertEqual(BankAccount.objects.count(), 0)

    def test_bank_account_numbers_keep_the_company_digit_rules(self):
        too_long = self.client.post(
            self.list_url,
            self.company_payload(
                "Digits", bank_accounts=[{"bank_name": "BNA", "account_number": "12345678901"}]
            ),
            format="json",
        )
        letters = self.client.post(
            self.list_url,
            self.company_payload(
                "Digits", bank_accounts=[{"bank_name": "BNA", "rib": "12AB"}]
            ),
            format="json",
        )
        self.assertEqual(too_long.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(letters.status_code, status.HTTP_400_BAD_REQUEST)

    def test_renaming_a_bank_updates_its_ledger_account_label(self):
        created = self.client.post(
            self.list_url, self.company_payload("Rename bank"), format="json"
        )
        bank = created.data["bank_accounts"][0]
        self.assertEqual(bank["scf_account"]["libelle"], "BANQUE First bank")

        renamed = self.client.put(
            f"{self.list_url}{created.data['id']}/",
            {"bank_accounts": [{"id": bank["id"], "bank_name": "Renamed bank"}]},
            format="json",
        )
        self.assertEqual(renamed.status_code, status.HTTP_200_OK)
        self.assertEqual(
            SCFAccount.objects.get(pk=bank["scf_account"]["id"]).libelle,
            "BANQUE Renamed bank",
        )
        # A later company save must not write the old label back.
        self.client.put(
            f"{self.list_url}{created.data['id']}/", {"nom": "Rename bank 2"}, format="json"
        )
        self.assertEqual(
            SCFAccount.objects.get(pk=bank["scf_account"]["id"]).libelle,
            "BANQUE Renamed bank",
        )

    def test_legacy_bank_columns_are_read_only_mirrors_of_the_first_two_banks(self):
        created = self.client.post(
            self.list_url,
            self.company_payload(
                "Mirror",
                banque="IGNORED",
                bank_accounts=[
                    {"bank_name": "BNA", "account_number": "123", "rib": "111"},
                    {"bank_name": "CPA", "account_number": "456", "rib": "222"},
                    {"bank_name": "BEA"},
                ],
            ),
            format="json",
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED)
        company = Entreprise.objects.get(pk=created.data["id"])
        self.assertEqual(
            (company.banque, company.numero_compte, company.rib,
             company.banque2, company.numero_compte2, company.rib2),
            ("BNA", "123", "111", "CPA", "456", "222"),
        )

    def test_company_api_supports_one_three_and_more_bank_accounts(self):
        for count in (1, 3, 5):
            payload = self.company_payload(
                f"Company with {count} banks",
                bank_accounts=[
                    {"bank_name": f"Bank {index}", "account_number": str(index)}
                    for index in range(1, count + 1)
                ],
            )
            response = self.client.post(self.list_url, payload, format="json")

            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            self.assertEqual(len(response.data["bank_accounts"]), count)
            self.assertEqual(
                [item["scf_account"]["numero_compte"] for item in response.data["bank_accounts"]],
                [f"512{index:03d}" for index in range(1, count + 1)],
            )
            company = Entreprise.objects.get(pk=response.data["id"])
            self.assertEqual(company.bank_accounts.count(), count)
            self.assertTrue(all(
                item.scf_account.entreprise_id == company.id
                for item in company.bank_accounts.select_related("scf_account")
            ))
            detail = self.client.get(f"{self.list_url}{company.id}/")
            self.assertEqual(detail.status_code, status.HTTP_200_OK)
            self.assertEqual(len(detail.data["bank_accounts"]), count)

    def test_company_api_creates_updates_and_rejects_bank_deletion(self):
        created = self.client.post(
            self.list_url, self.company_payload("Bank CRUD"), format="json"
        )
        company_id = created.data["id"]
        detail_url = f"{self.list_url}{company_id}/"

        added = self.client.put(
            detail_url,
            {"bank_accounts": [{"bank_name": "BNA", "account_number": "123"}]},
            format="json",
        )
        self.assertEqual(added.status_code, status.HTTP_200_OK)
        bank = added.data["bank_accounts"][-1]
        self.assertEqual(bank["bank_name"], "BNA")
        bank_id = bank["id"]

        updated = self.client.put(
            detail_url,
            {"bank_accounts": [{"id": bank_id, "rib": "123456"}]},
            format="json",
        )
        self.assertEqual(updated.status_code, status.HTTP_200_OK)
        updated_bank = next(b for b in updated.data["bank_accounts"] if b["id"] == bank_id)
        self.assertEqual(updated_bank["rib"], "123456")
        self.assertEqual(updated_bank["bank_name"], "BNA")

        company = Entreprise.objects.get(pk=company_id)
        bank_account = company.bank_accounts.get(pk=bank_id)
        scf_account = bank_account.scf_account
        exercise = company.exercices.get(annee=2026)
        journal = Journal.objects.create(
            entreprise=company,
            annee=exercise,
            type_journal=Journal.Type.BANQUE,
        )
        entry = Ecriture.objects.create(
            journal=journal,
            date_ecriture=date(2026, 1, 1),
            numero_piece="BANK-HISTORY",
        )
        bank_line = LigneEcriture.objects.create(
            ecriture=entry,
            numero_compte=scf_account.numero_compte,
            libelle="BNA transaction",
            montant_debit=10,
        )
        LigneEcriture.objects.create(
            ecriture=entry,
            numero_compte="581000",
            libelle="BNA transaction",
            montant_credit=10,
        )

        rejected_delete = self.client.put(
            detail_url,
            {"bank_accounts": [{"id": bank_id, "delete": True}]},
            format="json",
        )
        self.assertEqual(rejected_delete.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(BankAccount.objects.filter(pk=bank_id).exists())
        self.assertEqual(
            BankAccount.objects.get(pk=bank_id).scf_account_id,
            scf_account.pk,
        )
        self.assertEqual(
            SCFAccount.objects.get(pk=scf_account.pk).libelle,
            scf_account.libelle,
        )
        self.assertTrue(Ecriture.objects.filter(pk=entry.pk).exists())
        bank_line.refresh_from_db()
        self.assertEqual(bank_line.numero_compte, scf_account.numero_compte)
        self.assertEqual(bank_line.montant_debit, 10)
        self.assertEqual(bank_line.montant_credit, 0)
        self.assertEqual(entry.lignes.count(), 2)
        counterpart_line = entry.lignes.exclude(pk=bank_line.pk).get()
        self.assertEqual(
            (
                counterpart_line.numero_compte,
                counterpart_line.montant_debit,
                counterpart_line.montant_credit,
            ),
            ("581000", 0, 10),
        )

    def test_entreprise_updates_preserve_bank_accounts_when_omitted(self):
        created = self.client.post(
            self.list_url, self.company_payload("Preserve bank"), format="json"
        )
        company_id = created.data["id"]
        detail_url = f"{self.list_url}{company_id}/"
        added = self.client.put(
            detail_url,
            {"bank_accounts": [{"bank_name": "BNA", "account_number": "123"}]},
            format="json",
        )
        self.assertEqual(added.status_code, status.HTTP_200_OK)
        bank_id = added.data["bank_accounts"][-1]["id"]

        omitted = self.client.put(detail_url, {"nom": "Updated company"}, format="json")
        self.assertEqual(omitted.status_code, status.HTTP_200_OK)
        self.assertTrue(BankAccount.objects.filter(pk=bank_id).exists())

        empty_list = self.client.put(detail_url, {"bank_accounts": []}, format="json")
        self.assertEqual(empty_list.status_code, status.HTTP_200_OK)
        self.assertTrue(BankAccount.objects.filter(pk=bank_id).exists())

    def test_company_api_numbers_banks_in_order_even_when_legacy_fields_are_sent(self):
        response = self.client.post(
            self.list_url,
            self.company_payload(
                "Legacy bank mapping",
                banque="BNA",
                numero_compte="123",
                rib="111",
                banque2="CPA",
                numero_compte2="456",
                rib2="222",
                bank_accounts=[
                    {"bank_name": "BNA", "account_number": "123", "rib": "111"},
                    {"bank_name": "CPA", "account_number": "456", "rib": "222"},
                ],
            ),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            [item["scf_account"]["numero_compte"] for item in response.data["bank_accounts"]],
            ["512001", "512002"],
        )
        self.assertEqual(
            SCFAccount.objects.filter(
                entreprise_id=response.data["id"],
                numero_compte__in=["512001", "512002"],
            ).count(),
            2,
        )

    def test_bank_records_cannot_be_accessed_through_another_company(self):
        own_company = self.client.post(
            self.list_url, self.company_payload("Own company"), format="json"
        ).data
        other_company = Entreprise.objects.create(
            nom="Other accountant company",
            date_creation=date(2026, 1, 1),
            exercice_comptable="2026",
            accountant=self.other_accountant,
        )
        other_scf = SCFAccount.objects.create(
            entreprise=other_company,
            numero_compte="512001",
            libelle="BANQUE Other",
            classe=5,
        )
        other_bank = BankAccount.objects.create(
            entreprise=other_company,
            bank_name="Other",
            scf_account=other_scf,
        )
        own_detail_url = f"{self.list_url}{own_company['id']}/"

        foreign_record = self.client.put(
            own_detail_url,
            {"bank_accounts": [{"id": other_bank.id, "delete": True}]},
            format="json",
        )
        foreign_company = self.client.get(f"{self.list_url}{other_company.id}/")

        self.assertEqual(foreign_record.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(foreign_company.status_code, status.HTTP_404_NOT_FOUND)
        self.assertTrue(BankAccount.objects.filter(pk=other_bank.pk).exists())

    def test_bank_model_rejects_scf_account_from_another_company(self):
        own_company = Entreprise.objects.create(
            nom="Model guard owner",
            date_creation=date(2026, 1, 1),
            exercice_comptable="2026",
            accountant=self.accountant,
        )
        other_company = Entreprise.objects.create(
            nom="Model guard other",
            date_creation=date(2026, 1, 1),
            exercice_comptable="2026",
            accountant=self.other_accountant,
        )
        foreign_scf = SCFAccount.objects.create(
            entreprise=other_company,
            numero_compte="512001",
            libelle="BANQUE Other",
            classe=5,
        )

        with self.assertRaises(ValidationError):
            BankAccount.objects.create(
                entreprise=own_company,
                bank_name="BNA",
                scf_account=foreign_scf,
            )


@override_settings(STORAGES=TEST_STORAGES)
class BankStatementSubmissionAPITests(APITestCase):
    def setUp(self):
        PrivateDurableTestStorage.files.clear()
        super().setUp()
        User = get_user_model()
        self.accountant = User.objects.create_user(
            username="submission-accountant", password="secret", role="accountant"
        )
        self.other_accountant = User.objects.create_user(
            username="other-submission-accountant", password="secret", role="accountant"
        )
        self.client_user = User.objects.create_user(
            username="submission-client", password="secret", role="client"
        )
        self.other_client = User.objects.create_user(
            username="other-submission-client", password="secret", role="client"
        )
        self.unlinked_client = User.objects.create_user(
            username="unlinked-submission-client", password="secret", role="client"
        )
        self.enterprise = Entreprise.objects.create(
            nom="ACME Submission", date_creation=date(2026, 1, 1),
            exercice_comptable="2026", accountant=self.accountant,
        )
        self.other_enterprise = Entreprise.objects.create(
            nom="Other Submission", date_creation=date(2026, 1, 1),
            exercice_comptable="2026", accountant=self.other_accountant,
        )
        ClientAccess.objects.create(
            client=self.client_user, entreprise=self.enterprise, nom_client="ACME"
        )
        ClientAccess.objects.create(
            client=self.other_client, entreprise=self.enterprise, nom_client="Other client"
        )
        ClientAccess.objects.create(
            client=self.client_user, entreprise=self.other_enterprise, nom_client="Other company"
        )
        self.client_url = f"/api/client/entreprises/{self.enterprise.id}/releves-bancaires/"
        self.accountant_url = f"/api/entreprises/{self.enterprise.id}/releves-bancaires/received/"

    @staticmethod
    def pdf_upload(name="statement.pdf", content=b"%PDF-1.7 original statement"):
        return SimpleUploadedFile(name, content, content_type="application/pdf")

    def test_client_upload_is_pending_archived_and_does_not_post_entries(self):
        self.client.force_authenticate(self.client_user)
        response = self.client.post(
            self.client_url, {"file": self.pdf_upload()}, format="multipart"
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        submission = BankStatementSubmission.objects.get()
        self.assertEqual(submission.entreprise, self.enterprise)
        self.assertEqual(submission.client, self.client_user)
        self.assertEqual(submission.original_filename, "statement.pdf")
        self.assertEqual(submission.status, BankStatementSubmission.Status.PENDING)
        self.assertEqual(BankStatement.objects.count(), 0)
        self.assertEqual(Ecriture.objects.count(), 0)
        with submission.file.open("rb") as document:
            self.assertEqual(document.read(), b"%PDF-1.7 original statement")
        with self.assertRaises(NotImplementedError):
            submission.file.url

    @override_settings(DEBUG=False)
    def test_upload_removes_new_file_when_database_save_fails(self):
        self.client.force_authenticate(self.client_user)
        storage = BankStatementSubmission._meta.get_field("file").storage.backend

        with patch.object(BankStatementSubmission, "save", side_effect=RuntimeError("db failure")):
            with patch("django.core.handlers.base.log_response"):
                response = self.client.post(
                    self.client_url, {"file": self.pdf_upload()}, format="multipart"
                )

        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertEqual(BankStatementSubmission.objects.count(), 0)
        self.assertEqual(storage.files, {})

    def test_upload_rejects_bad_signature_and_oversized_file(self):
        self.client.force_authenticate(self.client_user)
        invalid = self.client.post(
            self.client_url,
            {"file": SimpleUploadedFile("statement.pdf", b"not a PDF")},
            format="multipart",
        )
        oversized = self.client.post(
            self.client_url,
            {"file": self.pdf_upload(content=b"%PDF-" + b"x" * MAX_BANK_STATEMENT_UPLOAD_BYTES)},
            format="multipart",
        )

        self.assertEqual(invalid.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(oversized.status_code, status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        self.assertEqual(BankStatementSubmission.objects.count(), 0)

    def test_client_company_list_and_history_are_access_scoped(self):
        self.client.force_authenticate(self.client_user)
        companies = self.client.get("/api/client/entreprises/")
        self.assertEqual(companies.status_code, status.HTTP_200_OK)
        self.assertEqual({item["id"] for item in companies.data}, {
            self.enterprise.id, self.other_enterprise.id
        })

        self.client.force_authenticate(self.unlinked_client)
        forbidden_history = self.client.get(self.client_url)
        forbidden_upload = self.client.post(
            self.client_url, {"file": self.pdf_upload()}, format="multipart"
        )
        self.assertEqual(forbidden_history.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(forbidden_upload.status_code, status.HTTP_404_NOT_FOUND)

    def test_accountant_received_list_is_limited_to_owned_company(self):
        self.client.force_authenticate(self.client_user)
        created = self.client.post(
            self.client_url, {"file": self.pdf_upload()}, format="multipart"
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED)

        self.client.force_authenticate(self.accountant)
        received = self.client.get(self.accountant_url)
        self.assertEqual(received.status_code, status.HTTP_200_OK)
        self.assertEqual(len(received.data), 1)
        self.assertEqual(received.data[0]["client"], self.client_user.id)

        self.client.force_authenticate(self.other_accountant)
        wrong_company = self.client.get(self.accountant_url)
        self.assertEqual(wrong_company.status_code, status.HTTP_404_NOT_FOUND)

    def test_download_allowed_only_to_submitter_or_owning_accountant(self):
        self.client.force_authenticate(self.client_user)
        created = self.client.post(
            self.client_url, {"file": self.pdf_upload()}, format="multipart"
        )
        submission_id = created.data["id"]
        download_url = f"/api/releves-bancaires/submissions/{submission_id}/download/"

        client_download = self.client.get(download_url)
        self.assertEqual(client_download.status_code, status.HTTP_200_OK)
        self.assertIn("attachment", client_download["Content-Disposition"])
        self.assertEqual(b"".join(client_download.streaming_content), b"%PDF-1.7 original statement")

        self.client.force_authenticate(self.accountant)
        accountant_download = self.client.get(download_url)
        self.assertEqual(accountant_download.status_code, status.HTTP_200_OK)

        for user in (self.other_client, self.unlinked_client, self.other_accountant):
            self.client.force_authenticate(user)
            response = self.client.get(download_url)
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_submission_status_changes_only_after_owned_import_succeeds(self):
        self.client.force_authenticate(self.client_user)
        uploaded = self.client.post(
            self.client_url, {"file": self.pdf_upload()}, format="multipart"
        )
        submission = BankStatementSubmission.objects.get(pk=uploaded.data["id"])
        self.client.force_authenticate(self.accountant)
        import_url = f"/api/entreprises/{self.enterprise.id}/releves-bancaires/import/"
        body = {"submission_id": submission.id, "data": {"lignes": []}}

        with patch("core.views.import_bank_statement", side_effect=BankStatementError("invalid")):
            failed = self.client.post(import_url, body, format="json")
        self.assertEqual(failed.status_code, status.HTTP_400_BAD_REQUEST)
        submission.refresh_from_db()
        self.assertEqual(submission.status, BankStatementSubmission.Status.PENDING)

        with patch("core.views.import_bank_statement", return_value=[]) as importer:
            imported = self.client.post(import_url, body, format="json")
            repeated = self.client.post(import_url, body, format="json")
        self.assertEqual(imported.status_code, status.HTTP_201_CREATED)
        self.assertEqual(repeated.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(importer.call_count, 1)
        submission.refresh_from_db()
        self.assertEqual(submission.status, BankStatementSubmission.Status.PROCESSED)


class ReportAccountLabelTests(APITestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(
            username="reports-comptable", password="test-password", role="accountant"
        )
        self.entreprise = Entreprise.objects.create(
            nom="SCF REPORTS",
            date_creation=date(2026, 1, 1),
            exercice_comptable="2026",
            accountant=user,
        )
        year = ExerciceAnnee.objects.create(
            entreprise=self.entreprise, annee=2026, is_active=True
        )
        journal = Journal.objects.create(
            entreprise=self.entreprise,
            annee=year,
            type_journal=Journal.Type.OD,
        )
        entry = Ecriture.objects.create(
            journal=journal,
            date_ecriture=date(2026, 1, 1),
        )

        SCFAccount.objects.create(
            numero_compte="401", libelle="Official SCF label", classe=4
        )
        SCFAccount.objects.create(
            entreprise=self.entreprise,
            numero_compte="401",
            libelle="Company override",
            classe=4,
        )
        SCFAccount.objects.create(
            entreprise=self.entreprise,
            numero_compte="4019",
            libelle="Company-only SCF label",
            classe=4,
        )
        LigneEcriture.objects.create(
            ecriture=entry,
            numero_compte="401",
            libelle="Journal line label",
            montant_debit=100,
        )
        LigneEcriture.objects.create(
            ecriture=entry,
            numero_compte="4019",
            libelle="Other journal line label",
            montant_credit=100,
        )

    def test_balance_and_grand_livre_use_global_scf_names(self):
        balance = build_balance(self.entreprise)
        balance_labels = {
            account["compte"]: account["libelle"]
            for group in balance["classes"]
            for account in group["comptes"]
        }
        ledger = build_grand_livre(self.entreprise)
        ledger_labels = {
            account["compte"]: account["libelle"]
            for account in ledger["comptes"]
        }

        self.assertEqual(balance_labels["401"], "Official SCF label")
        self.assertEqual(ledger_labels["401"], "Official SCF label")
        self.assertEqual(balance_labels["4019"], "Company-only SCF label")
        self.assertEqual(ledger_labels["4019"], "Company-only SCF label")


class ExcelReportExportTests(APITestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(
            username="excel-reports", password="export-test-password", role="accountant"
        )
        self.client.force_authenticate(user)
        self.entreprise = Entreprise.objects.create(
            nom="Excel Reports",
            activite="Commerce",
            adresse="12 rue des Fleurs",
            nin="NIN-01",
            nif="NIF-02",
            nis="RC-03",
            date_creation=date(2025, 1, 1),
            exercice_comptable="2025",
            accountant=user,
        )
        self._create_year(2025, date(2025, 1, 10), 80, 20)
        self._create_year(2026, date(2026, 1, 10), 100, 40)

    def _create_year(self, year, entry_date, revenue, expense):
        exercice = ExerciceAnnee.objects.create(
            entreprise=self.entreprise, annee=year, is_active=year == 2026
        )
        journal = Journal.objects.create(
            entreprise=self.entreprise,
            annee=exercice,
            type_journal=Journal.Type.OD,
        )
        revenue_entry = Ecriture.objects.create(
            journal=journal, date_ecriture=entry_date, numero_piece=f"V-{year}"
        )
        LigneEcriture.objects.create(
            ecriture=revenue_entry,
            numero_compte="512",
            libelle="Bank",
            montant_debit=revenue,
        )
        LigneEcriture.objects.create(
            ecriture=revenue_entry,
            numero_compte="707",
            libelle="Sales",
            montant_credit=revenue,
        )
        expense_entry = Ecriture.objects.create(
            journal=journal, date_ecriture=entry_date, numero_piece=f"A-{year}"
        )
        LigneEcriture.objects.create(
            ecriture=expense_entry,
            numero_compte="607",
            libelle="Purchases",
            montant_debit=expense,
        )
        LigneEcriture.objects.create(
            ecriture=expense_entry,
            numero_compte="401",
            libelle="Supplier",
            montant_credit=expense,
        )
        if year == 2026:
            transfer_entry = Ecriture.objects.create(
                journal=journal,
                date_ecriture=date(2026, 2, 10),
                numero_piece="V-TRANSFER",
            )
            LigneEcriture.objects.create(
                ecriture=transfer_entry,
                numero_compte="512",
                libelle="Bank transfer",
                montant_debit=5,
            )
            LigneEcriture.objects.create(
                ecriture=transfer_entry,
                numero_compte="530",
                libelle="Cash",
                montant_credit=5,
            )

    def _workbook(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.assertIn(".xlsx", response["Content-Disposition"])
        return load_workbook(BytesIO(response.content), data_only=True)

    def _header_row(self, sheet, label):
        return next(
            row for row in range(1, sheet.max_row + 1)
            if sheet.cell(row, 1).value == label
        )

    def _metadata(self, sheet, header_row):
        return {
            sheet.cell(row, 1).value: sheet.cell(row, 2).value
            for row in range(4, header_row - 1)
            if sheet.cell(row, 1).value
        }

    def test_long_company_details_are_wrapped_in_wide_metadata_cells(self):
        self.entreprise.adresse = "Long address information " * 8
        self.entreprise.save(update_fields=["adresse"])

        sheet = self._workbook(
            f"/api/entreprises/{self.entreprise.id}/compte-resultat/export/"
            "?annee=2026&presentation=nature"
        )["Compte de résultat"]
        address_row = next(
            row for row in range(4, sheet.max_row + 1)
            if sheet.cell(row, 1).value == "Adresse"
        )

        self.assertEqual(sheet.cell(address_row, 2).value, self.entreprise.adresse)
        self.assertIn(f"B{address_row}:D{address_row}", {
            str(merged_range) for merged_range in sheet.merged_cells.ranges
        })
        self.assertTrue(sheet.cell(address_row, 2).alignment.wrap_text)
        self.assertEqual(sheet.cell(address_row, 2).font.sz, 10)
        self.assertGreater(sheet.row_dimensions[address_row].height, 28)

    def test_balance_export_has_numeric_account_rows_and_balanced_totals(self):
        sheet = self._workbook(
            f"/api/entreprises/{self.entreprise.id}/balance/export/?annee=2026"
        )["Balance"]
        header = self._header_row(sheet, "Compte")
        account_rows = {
            sheet.cell(row, 1).value: row
            for row in range(header + 1, sheet.max_row + 1)
        }
        self.assertEqual(sheet.cell(account_rows["607"], 3).value, 40)
        self.assertEqual(sheet.cell(account_rows["401"], 4).value, 40)
        self.assertEqual(sheet.cell(sheet.max_row, 3).value, 145)
        self.assertEqual(sheet.cell(sheet.max_row, 4).value, 145)
        self.assertEqual(sheet.freeze_panes, f"A{header + 1}")
        self.assertEqual(
            [sheet.cell(header, column).value for column in range(1, 7)],
            ["Compte", "Libellé", "Débit (DZD)", "Crédit (DZD)", "Solde débiteur (DZD)", "Solde créditeur (DZD)"],
        )
        metadata = self._metadata(sheet, header)
        self.assertEqual(metadata["Entreprise"], "Excel Reports")
        self.assertEqual(metadata["Exercice"], 2026)
        self.assertTrue(any(
            value and value.startswith("Classe 6 —")
            for value in [
                sheet.cell(row, 1).value
                for row in range(header + 1, sheet.max_row)
            ]
        ))
        self.assertFalse(sheet.sheet_view.showGridLines)
        self.assertEqual(sheet.sheet_view.zoomScale, 90)
        workbook_view = sheet.parent.views[0]
        self.assertTrue(workbook_view.showHorizontalScroll)
        self.assertTrue(workbook_view.showVerticalScroll)
        self.assertEqual(sheet["A1"].fill.fgColor.rgb[-6:], "404040")
        self.assertEqual(sheet.cell(header, 1).fill.fgColor.rgb[-6:], "E7E6E6")
        self.assertEqual(sheet.cell(header, 1).font.color.rgb[-6:], "404040")
        self.assertEqual(sheet.cell(account_rows["607"], 3).number_format, "#,##0.00;[Red](#,##0.00);-")
        self.assertEqual(sheet.print_title_rows, f"$1:${header}")
        self.assertEqual(sheet.page_setup.orientation, "landscape")

    def test_income_statement_export_matches_current_and_prior_year_calculations(self):
        workbook = self._workbook(
            f"/api/entreprises/{self.entreprise.id}/compte-resultat/export/"
            "?annee=2026&presentation=nature"
        )
        sheet = workbook["Compte de résultat"]
        header = self._header_row(sheet, "Rubriques")
        rows = {
            sheet.cell(row, 1).value: row
            for row in range(header + 1, sheet.max_row + 1)
        }
        self.assertEqual(sheet.cell(rows["Chiffre d'affaires"], 3).value, 100)
        self.assertEqual(sheet.cell(rows["Chiffre d'affaires"], 4).value, 80)
        self.assertEqual(sheet.cell(rows["X - RÉSULTAT NET DE L'EXERCICE"], 3).value, 60)
        self.assertEqual(
            [sheet.cell(header, column).value for column in range(1, 5)],
            ["Rubriques", "Note", "Exercice 2026 (DZD)", "Exercice 2025 (DZD)"],
        )
        metadata = self._metadata(sheet, header)
        self.assertEqual(metadata["Désignation de l'entreprise"], "Excel Reports")
        self.assertEqual(metadata["Activité"], "Commerce")
        self.assertEqual(metadata["Adresse"], "12 rue des Fleurs")
        self.assertEqual(metadata["N° Article"], "NIN-01")
        self.assertEqual(metadata["N° NIF"], "NIF-02")
        self.assertEqual(metadata["N° RC"], "RC-03")
        self.assertEqual(metadata["Édition"], "ÉDITION PROVISOIRE")
        self.assertEqual(metadata["La période"], "Du : 01/01/2026 au : 31/12/2026")
        self.assertIn("Édition du", metadata)

        function_sheet = self._workbook(
            f"/api/entreprises/{self.entreprise.id}/compte-resultat/export/"
            "?annee=2026&presentation=fonction"
        )["Compte de résultat"]
        function_header = self._header_row(function_sheet, "Rubriques")
        function_rows = {
            function_sheet.cell(row, 1).value: row
            for row in range(function_header + 1, function_sheet.max_row + 1)
        }
        self.assertEqual(
            function_sheet.cell(function_rows["MARGE BRUTE"], 3).value, 60
        )

    def test_grand_livre_export_respects_account_and_date_filters(self):
        workbook = self._workbook(
            f"/api/entreprises/{self.entreprise.id}/grand-livre/export/"
            "?annee=2026&compte=512&start=2026-01-01&end=2026-01-31"
        )
        sheet = workbook["Grand livre"]
        header = self._header_row(sheet, "Date")
        movement_row = header + 1
        self.assertEqual(sheet.cell(movement_row, 1).value.date(), date(2026, 1, 10))
        self.assertEqual(sheet.cell(movement_row, 1).number_format, "dd/mm/yyyy")
        self.assertEqual(sheet.cell(movement_row, 2).value, "V-2026")
        self.assertEqual(sheet.cell(movement_row, 4).value, 100)
        self.assertEqual(sheet.cell(movement_row, 6).value, 100)
        self.assertEqual(sheet.cell(movement_row, 4).number_format, "#,##0.00;[Red](#,##0.00);-")
        self.assertEqual(sheet.cell(movement_row, 1).alignment.horizontal, "center")
        metadata = self._metadata(sheet, header)
        self.assertEqual(metadata["Entreprise"], "Excel Reports")
        self.assertEqual(metadata["Période"], "Du 01/01/2026 au 31/01/2026")
        self.assertEqual(metadata["Solde final"], 100)
        self.assertEqual(sheet.cell(sheet.max_row, 3).value, "SOLDE FINAL")
        self.assertEqual(sheet.cell(sheet.max_row, 6).value, 100)

    def test_bilan_export_matches_current_and_prior_year_account_balances(self):
        workbook = self._workbook(
            f"/api/entreprises/{self.entreprise.id}/bilan/export/?annee=2026"
        )
        asset_sheet = workbook["Actif"]
        asset_header = self._header_row(asset_sheet, "Rubrique")
        asset_rows = {
            asset_sheet.cell(row, 1).value.strip(): row
            for row in range(asset_header + 1, asset_sheet.max_row + 1)
        }
        self.assertEqual(asset_sheet.cell(asset_rows["Trésorerie"], 5).value, 100)
        self.assertEqual(asset_sheet.cell(asset_rows["Trésorerie"], 6).value, 80)
        liability_sheet = workbook["Passif"]
        liability_header = self._header_row(liability_sheet, "Rubrique")
        liability_rows = {
            liability_sheet.cell(row, 1).value.strip(): row
            for row in range(liability_header + 1, liability_sheet.max_row + 1)
        }
        self.assertEqual(
            liability_sheet.cell(liability_rows["Fournisseurs et comptes rattachés"], 3).value,
            40,
        )
        self.assertEqual(
            liability_sheet.cell(liability_rows["Fournisseurs et comptes rattachés"], 4).value,
            20,
        )
        self.assertFalse(asset_sheet.sheet_view.showGridLines)
        self.assertEqual(asset_sheet.cell(asset_header, 1).fill.fgColor.rgb[-6:], "E7E6E6")
        self.assertEqual(str(asset_sheet.page_setup.paperSize), asset_sheet.PAPERSIZE_A4)
        self.assertEqual(
            self._metadata(asset_sheet, asset_header)["Désignation de l'entreprise"],
            "Excel Reports",
        )
        self.assertEqual(
            self._metadata(liability_sheet, liability_header)["N° RC"],
            "RC-03",
        )

class BankStatementImportTests(APITestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(
            username="comptable", password="secret", role="accountant"
        )
        self.enterprise = Entreprise.objects.create(
            nom="ACME", nif="1", nis="2", date_creation=date(2026, 1, 1),
            exercice_comptable="2026", accountant=user,
        )
        self.bank = make_bank(self.enterprise, "BNA", "00123456")
        ExerciceAnnee.objects.create(entreprise=self.enterprise, annee=2026, is_active=True)
        self.client.force_authenticate(user)
        self.url = f"/api/entreprises/{self.enterprise.id}/releves-bancaires/import/"

    def test_import_sorts_lines_and_creates_balanced_inverse_entries(self):
        response = self.client.post(self.url, {
            "nom_banque": "BNA",
            "nom_entreprise": "ACME",
            "lignes": [
                {"date": "05/02/2026", "libelle": "Virement fournisseur", "montant": "100,50", "sens": "credit", "compte_contrepartie": "401000"},
                {"date": "04/02/2026", "libelle": "Chèque retour client", "montant": "200", "sens": "debit", "compte_contrepartie": "411000"},
            ],
        }, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["ecritures_creees"], 2)
        entries = list(Ecriture.objects.order_by("date_ecriture", "id").prefetch_related("lignes"))
        self.assertEqual([str(e.date_ecriture) for e in entries], ["2026-02-04", "2026-02-05"])
        first = list(entries[0].lignes.all())
        bank_line = next(line for line in first if line.numero_compte == "512001")
        self.assertEqual(bank_line.montant_debit + bank_line.montant_credit, 200)
        self.assertEqual(
            sum(line.montant_debit + line.montant_credit for line in first if line is not bank_line),
            200,
        )
        self.assertEqual(entries[0].total_debit, entries[0].total_credit)

    def test_mismatched_statement_account_is_rejected_before_creating_entries(self):
        response = self.client.post(self.url, {
            "nom_banque": "CPA",
            "nom_entreprise": "ACME",
            "lignes": [{"date": "04/02/2026", "libelle": "Test", "montant": 1, "sens": "debit", "compte_contrepartie": "401000"}],
        }, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Ecriture.objects.count(), 0)

    def test_import_without_identity_fields_is_rejected_not_filled_from_the_profile(self):
        response = self.client.post(self.url, {
            "lignes": [{
                "date": "04/02/2026",
                "libelle": "Frais bancaires",
                "montant": 50,
                "sens": "debit",
                "compte_contrepartie": "627000",
            }],
        }, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("nom de la banque n'a pas pu être extrait", response.data["error"])
        self.assertEqual(BankStatement.objects.count(), 0)
        self.assertEqual(Ecriture.objects.count(), 0)

    def test_import_resolves_named_tiers_to_their_own_dedicated_account(self):
        response = self.client.post(self.url, {
            "nom_banque": "BNA",
            "nom_entreprise": "ACME",
            "lignes": [
                {"date": "04/02/2026", "libelle": "Chèque retour fournisseur",
                 "montant": "866041.72", "sens": "credit", "compte_contrepartie": "401000",
                 "tiers": "Fournisseur Test"},
            ],
        }, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        fournisseur = Fournisseur.objects.get(entreprise=self.enterprise, nom="Fournisseur Test")
        self.assertNotEqual(fournisseur.numero_compte, "401000")
        entry = Ecriture.objects.get()
        lignes = {l.numero_compte: l for l in entry.lignes.all()}
        self.assertIn(fournisseur.numero_compte, lignes)
        self.assertNotIn("401000", lignes)

    def test_import_without_tiers_name_keeps_generic_counterpart_account(self):
        response = self.client.post(self.url, {
            "nom_banque": "BNA",
            "nom_entreprise": "ACME",
            "lignes": [
                {"date": "04/02/2026", "libelle": "Frais bancaires",
                 "montant": "50", "sens": "debit", "compte_contrepartie": "627000"},
            ],
        }, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        entry = Ecriture.objects.get()
        self.assertIn("627000", {l.numero_compte for l in entry.lignes.all()})
        self.assertEqual(ClientComptable.objects.count(), 0)
        self.assertEqual(Fournisseur.objects.count(), 0)


class EcritureScfValidationTests(APITestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(
            username="scf-comptable", password="secret", role="accountant"
        )
        SCFAccount.objects.create(numero_compte="512", libelle="Banques", classe=5)
        SCFAccount.objects.create(numero_compte="401", libelle="Fournisseurs", classe=4)
        SCFAccount.objects.create(numero_compte="411", libelle="Clients", classe=4)
        SCFAccount.objects.create(numero_compte="53", libelle="Caisse", classe=5)
        self.enterprise = Entreprise.objects.create(
            nom="SCF TEST", nif="11", nis="22", date_creation=date(2026, 1, 1),
            exercice_comptable="2026", accountant=user,
        )
        make_bank(self.enterprise, "BNA")
        year = ExerciceAnnee.objects.create(
            entreprise=self.enterprise, annee=2026, is_active=True
        )
        journal = Journal.objects.create(
            entreprise=self.enterprise, annee=year, type_journal=Journal.Type.OD
        )
        self.url = f"/api/entreprises/{self.enterprise.id}/journaux/{journal.id}/ecritures/"
        self.client.force_authenticate(user)

    def test_unknown_account_is_rejected(self):
        response = self.client.post(self.url, {
            "date_ecriture": "2026-01-01",
            "lignes": [
                {"numero_compte": "999999", "libelle": "Compte inconnu", "montant_debit": "10", "montant_credit": "0"},
                {"numero_compte": "512001", "libelle": "Banque", "montant_debit": "0", "montant_credit": "10"},
            ],
        }, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("SCF", str(response.data))
        self.assertEqual(Ecriture.objects.count(), 0)

    def test_bank_subaccount_uses_enterprise_bank_label(self):
        response = self.client.post(self.url, {
            "date_ecriture": "2026-01-01",
            "lignes": [
                {"numero_compte": "411", "libelle": "Client", "montant_debit": "10", "montant_credit": "0"},
                {"numero_compte": "512001", "libelle": "Banque", "montant_debit": "0", "montant_credit": "10"},
            ],
        }, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        account = SCFAccount.objects.get(entreprise=self.enterprise, numero_compte="512001")
        self.assertEqual(account.libelle, "BANQUE BNA")

    def test_scf_api_nests_dynamic_accounts_under_parent(self):
        Fournisseur.objects.create(
            entreprise=self.enterprise, nom="Fournisseur A", numero_compte="401001"
        )
        response = self.client.get(f"/api/entreprises/{self.enterprise.id}/scf/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        accounts = response.data["4"] + response.data["5"]
        self.assertEqual(
            [account for account in accounts if account["numero_compte"] == "401001"],
            [{"numero_compte": "401001", "libelle": "Fournisseur A", "parent": "401"}],
        )
        self.assertEqual(
            len([account for account in accounts if account["numero_compte"] == "512001"]),
            1,
        )

    def test_scf_api_nests_other_dynamic_accounts_under_their_master_parent(self):
        SCFAccount.objects.create(
            entreprise=self.enterprise, numero_compte="530001", libelle="Petite caisse", classe=5
        )
        response = self.client.get(f"/api/entreprises/{self.enterprise.id}/scf/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        caisse = next(account for account in response.data["5"] if account["numero_compte"] == "530001")
        self.assertEqual(caisse["parent"], "53")

    def test_invoice_scf_families_get_named_reusable_subaccounts(self):
        for numero, libelle in (
            ("380", "Produit A"),
            ("381", "Matiere B"),
            ("382", "Fourniture C"),
            ("355", "Produit fini D"),
            ("512", "BNA"),
        ):
            SCFAccount.objects.create(
                numero_compte=numero, libelle=libelle, classe=int(numero[0])
            )

        lines = [
            {"compte": numero, "libelle": libelle}
            for numero, libelle in (
                ("380", "Produit A"),
                ("381", "Matiere B"),
                ("382", "Fourniture C"),
                ("355", "Produit fini D"),
                ("512", "BNA"),
            )
        ]
        first = apply_scf_subaccounts(self.enterprise, lines)
        second = apply_scf_subaccounts(self.enterprise, lines)

        self.assertEqual(
            [line["compte"] for line in first],
            ["380001", "381001", "382001", "355001", "512001"],
        )
        self.assertEqual(first, second)
        self.assertEqual(
            SCFAccount.objects.filter(
                entreprise=self.enterprise,
                numero_compte__in=["380001", "381001", "382001", "355001", "512001"],
            ).count(),
            5,
        )
        self.assertEqual(
            SCFAccount.objects.get(
                entreprise=self.enterprise, numero_compte="512001"
            ).libelle,
            "BANQUE BNA",
        )

    def test_second_bank_gets_its_own_named_subaccount(self):
        make_bank(self.enterprise, "CPA")
        SCFAccount.objects.create(numero_compte="512", libelle="Banques", classe=5)

        first = apply_scf_subaccounts(
            self.enterprise, [{"compte": "512", "libelle": "Paiement BNA"}]
        )
        second = apply_scf_subaccounts(
            self.enterprise, [{"compte": "512", "libelle": "Paiement CPA"}]
        )

        self.assertEqual(first[0]["compte"], "512001")
        self.assertEqual(second[0]["compte"], "512002")
        self.assertEqual(
            SCFAccount.objects.get(
                entreprise=self.enterprise, numero_compte="512002"
            ).libelle,
            "BANQUE CPA",
        )

    def test_generic_512_line_with_several_banks_must_name_one(self):
        make_bank(self.enterprise, "CPA")

        with self.assertRaises(ValidationError):
            apply_scf_subaccounts(self.enterprise, [{"compte": "512", "libelle": "Paiement"}])
        self.assertEqual(
            SCFAccount.objects.filter(
                entreprise=self.enterprise, numero_compte__startswith="512"
            ).count(),
            2,
        )

    @patch("core.views.call_webhook")
    def test_scan_preview_contains_scf_subaccounts_before_confirmation(self, webhook):
        for numero in ("380", "512"):
            SCFAccount.objects.create(
                numero_compte=numero, libelle="Compte", classe=int(numero[0])
            )
        webhook.return_value = {
            "fournisseur": "Fournisseur A",
            "date_facture": "01/01/2026",
            "numero_facture": "FAC-1",
            "montant_ht": 100,
            "tva_pourcentage": 19,
            "montant_tva": 19,
            "montant_ttc": 119,
            "journal": "Achats",
            "confiance": 95,
            "lignes": [
                {"compte": "380", "libelle": "Produit A", "debit": 100, "credit": 0},
                {"compte": "512", "libelle": "BNA", "debit": 0, "credit": 100},
            ],
        }

        response = self.client.post(
            "/api/scanner/upload/",
            {"entreprise": self.enterprise.id, "image": "dGVzdA=="},
            format="multipart",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [line["compte"] for line in response.data["data"]["lignes"]],
            ["380001", "512001"],
        )
        self.assertEqual(Ecriture.objects.count(), 0)

    @patch("core.views.call_webhook")
    def test_scan_preview_replaces_generic_tier_account(self, webhook):
        SCFAccount.objects.create(numero_compte="401", libelle="Fournisseurs", classe=4)
        webhook.return_value = {
            "fournisseur": "Fournisseur Preview",
            "date_facture": "01/01/2026",
            "numero_facture": "FAC-2",
            "montant_ht": 100,
            "tva_pourcentage": 19,
            "montant_tva": 19,
            "montant_ttc": 119,
            "journal": "Achats",
            "confiance": 95,
            "lignes": [
                {"compte": "401000", "libelle": "Fournisseur Preview", "debit": 0, "credit": 119},
                {"compte": "6011", "libelle": "Achats", "debit": 119, "credit": 0},
            ],
        }

        response = self.client.post(
            "/api/scanner/upload/",
            {"entreprise": self.enterprise.id, "image": "dGVzdA=="},
            format="multipart",
        )

        self.assertEqual(response.status_code, 200)
        fournisseur = Fournisseur.objects.get(
            entreprise=self.enterprise, nom="Fournisseur Preview"
        )
        comptes = [line["compte"] for line in response.data["data"]["lignes"]]
        self.assertIn(fournisseur.numero_compte, comptes)
        self.assertNotIn("401000", comptes)
        self.assertEqual(Ecriture.objects.count(), 0)


class SCFReferenceDataTests(APITestCase):
    def test_class_5_labels_do_not_use_placeholder_me_s(self):
        csv_path = Path(__file__).resolve().parent.parent / "data" / "LA_TABLE_SCF.csv"
        with csv_path.open(encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))

        class_5_labels = [row["libelle"] for row in rows if row["classe"] == "5"]
        self.assertFalse(any("me-s" in label.lower() or "me-es" in label.lower() for label in class_5_labels))


class PurchaseInvoiceAccountingTests(APITestCase):
    def setUp(self):
        self.accountant = get_user_model().objects.create_user(
            username="purchase-accountant", role="accountant"
        )
        self.entreprise = Entreprise.objects.create(
            nom="Purchase Invoice Test", nif="purchase-1", nis="purchase-2",
            date_creation=date(2026, 1, 1), exercice_comptable="2026",
            accountant=self.accountant,
        )
        ExerciceAnnee.objects.create(
            entreprise=self.entreprise, annee=2026, is_active=True
        )
        load_scf_table()
        self.client.force_authenticate(self.accountant)

    def _create_invoice(self, type_facture):
        return Facture.objects.create(
            entreprise=self.entreprise,
            client=self.accountant,
            numero_facture=f"FAC-{type_facture.upper()}-1",
            date_facture=date(2026, 1, 15),
            montant_ht=100,
            montant_tva=19,
            montant_ttc=119,
            statut=Facture.Statut.EN_COURS,
            fournisseur_client="Tiers Test",
            type_facture=type_facture,
        )

    def test_purchase_invoice_validation_uses_scf_stock_account_without_duplicate_entries(self):
        facture = self._create_invoice("achat")

        response = self.client.post(f"/api/factures/{facture.id}/validate/", {}, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        ecriture = Ecriture.objects.get()
        comptes = list(ecriture.lignes.values_list("numero_compte", flat=True))
        self.assertIn("380000", comptes)
        self.assertNotIn("6011", comptes)
        self.assertEqual(Ecriture.objects.count(), 1)
        self.assertEqual(
            SCFAccount.objects.filter(
                entreprise__isnull=True, libelle__icontains="marchandises stock"
            ).count(),
            1,
        )

    def test_sales_invoice_accounting_is_unchanged(self):
        facture = self._create_invoice("vente")

        response = self.client.post(f"/api/factures/{facture.id}/validate/", {}, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        comptes = set(Ecriture.objects.get().lignes.values_list("numero_compte", flat=True))
        self.assertIn("700000", comptes)
        self.assertNotIn("380000", comptes)


class InvoiceJournalAndScfAccountTests(APITestCase):
    """Principal matter goes to Achats, charges to OD, every account follows the SCF table."""

    def setUp(self):
        self.accountant = get_user_model().objects.create_user(
            username="journal-rules-accountant", role="accountant"
        )
        self.entreprise = Entreprise.objects.create(
            nom="SARL PIECES DETACHEES", nif="rules-1", nis="rules-2",
            date_creation=date(2026, 1, 1), exercice_comptable="2026",
            activite="Commerce", marchandise="Pièces détachées",
            accountant=self.accountant,
        )
        ExerciceAnnee.objects.create(entreprise=self.entreprise, annee=2026, is_active=True)
        load_scf_table()
        self.client.force_authenticate(self.accountant)

    def invoice(self, compte, libelle, journal="Achats", numero="FA-1", **extra):
        return {
            "fournisseur": "EURL BUREAU PLUS",
            "date_facture": "05/11/2026",
            "numero_facture": numero,
            "montant_ht": 34300,
            "tva_pourcentage": 19,
            "montant_tva": 6517,
            "montant_ttc": 40817,
            "journal": journal,
            "confiance": 95,
            "lignes": [
                {"compte": compte, "libelle": libelle, "debit": 34300, "credit": 0},
                {"compte": "445600", "libelle": "TVA déductible", "debit": 6517, "credit": 0},
                {"compte": "401000", "libelle": "EURL BUREAU PLUS", "debit": 0, "credit": 40817},
            ],
            **extra,
        }

    def test_office_supplies_are_a_charge_posted_to_operations_diverses(self):
        ecriture = persist_extraction(
            self.entreprise, self.invoice("607000", "Achat fournitures de bureau")
        )

        self.assertEqual(ecriture.journal.type_journal, Journal.Type.OD)
        fournisseur = Fournisseur.objects.get(entreprise=self.entreprise, nom="EURL BUREAU PLUS")
        comptes = set(ecriture.lignes.values_list("numero_compte", flat=True))
        self.assertEqual(comptes, {"607000", "445600", fournisseur.numero_compte})
        self.assertFalse(Journal.objects.filter(
            entreprise=self.entreprise, type_journal=Journal.Type.ACHAT
        ).exists())

    def test_principal_matter_stays_in_journal_achats(self):
        for numero, compte in (("FA-380", "380000"), ("FA-381", "381000"), ("FA-382", "382000")):
            ecriture = persist_extraction(
                self.entreprise, self.invoice(compte, "Achat", journal="OD", numero=numero)
            )
            self.assertEqual(ecriture.journal.type_journal, Journal.Type.ACHAT, compte)

    def test_account_outside_the_scf_table_refuses_the_invoice(self):
        with self.assertRaisesMessage(WebhookError, "Le compte 999999 n'existe pas dans le plan comptable SCF"):
            persist_extraction(self.entreprise, self.invoice("999999", "Inconnu"))
        self.assertEqual(Ecriture.objects.count(), 0)
        self.assertEqual(Fournisseur.objects.count(), 0)

    def test_cash_paid_charge_settles_the_supplier_in_caisse(self):
        ecriture = persist_extraction(
            self.entreprise,
            self.invoice("626000", "Abonnement téléphone", mode_paiement="espèces"),
        )

        self.assertEqual(ecriture.journal.type_journal, Journal.Type.OD)
        fournisseur = Fournisseur.objects.get(entreprise=self.entreprise)
        reglement = Ecriture.objects.get(journal__type_journal=Journal.Type.CAISSE)
        self.assertEqual(
            set(reglement.lignes.values_list("numero_compte", flat=True)),
            {fournisseur.numero_compte, "530000"},
        )

    def test_sales_invoice_stays_in_ventes(self):
        data = self.invoice("700000", "Vente de pièces", journal="Ventes", fournisseur="SPA CLIENT")
        data["lignes"] = [
            {"compte": "411000", "libelle": "SPA CLIENT", "debit": 40817, "credit": 0},
            {"compte": "700000", "libelle": "Vente de pièces", "debit": 0, "credit": 34300},
            {"compte": "445700", "libelle": "TVA collectée", "debit": 0, "credit": 6517},
        ]

        ecriture = persist_extraction(self.entreprise, data)

        self.assertEqual(ecriture.journal.type_journal, Journal.Type.VENTE)

    @patch("core.views.call_webhook")
    def test_scan_preview_shows_the_real_journal_and_sends_the_scf_table(self, webhook):
        webhook.return_value = self.invoice("607000", "Achat fournitures de bureau")

        response = self.client.post(
            "/api/scanner/upload/",
            {"entreprise": self.entreprise.id, "image": "aGVsbG8="},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["data"]["journal"], "OD")
        self.assertEqual(response.data["erreurs"], [])
        comptes_scf = webhook.call_args.kwargs["context"]["comptes_scf"]
        self.assertIn("607 Achats non stockes de matieres et fournitures", comptes_scf)
        self.assertIn("380 Marchandises stockees", comptes_scf)
        self.assertIn("700 Ventes de marchandises", comptes_scf)
        self.assertNotIn("401 ", comptes_scf)

    @patch("core.views.call_webhook")
    def test_scan_preview_flags_accounts_outside_the_scf_table(self, webhook):
        webhook.return_value = self.invoice("999999", "Inconnu")

        response = self.client.post(
            "/api/scanner/upload/",
            {"entreprise": self.entreprise.id, "image": "aGVsbG8="},
            format="json",
        )

        self.assertTrue(any("999999" in error for error in response.data["erreurs"]))


class ClientInvoiceAiLinesTests(APITestCase):
    """A client's invoice keeps the AI's account lines and is posted from them at validation."""

    def setUp(self):
        self.accountant = get_user_model().objects.create_user(
            username="client-lines-accountant", role="accountant"
        )
        self.client_user = get_user_model().objects.create_user(
            username="client-lines-client", role="client"
        )
        self.entreprise = Entreprise.objects.create(
            nom="SARL CLIENT LIGNES", nif="client-lines-1", nis="client-lines-2",
            date_creation=date(2026, 1, 1), exercice_comptable="2026",
            accountant=self.accountant,
        )
        ExerciceAnnee.objects.create(entreprise=self.entreprise, annee=2026, is_active=True)
        ClientAccess.objects.create(
            client=self.client_user, entreprise=self.entreprise, nom_client="Client lignes"
        )
        load_scf_table()
        self.lines = [
            {"compte": "607000", "libelle": "Achat fournitures de bureau", "debit": 34300, "credit": 0},
            {"compte": "445600", "libelle": "TVA déductible", "debit": 6517, "credit": 0},
            {"compte": "401000", "libelle": "EURL BUREAU PLUS", "debit": 0, "credit": 40817},
        ]

    def submit(self, lignes, numero="CLI-1"):
        self.client.force_authenticate(self.client_user)
        response = self.client.post(
            "/api/factures/",
            {
                "numero_facture": numero,
                "date_facture": "2026-11-05",
                "fournisseur_client": "EURL BUREAU PLUS",
                "montant_ht": "34300",
                "tva_pourcentage": "19",
                "montant_tva": "6517",
                "montant_ttc": "40817",
                "confiance_ia": "95",
                "lignes": lignes,
            },
            format="json",
        )
        self.client.force_authenticate(self.accountant)
        return response

    def test_client_submission_keeps_the_ai_lines(self):
        response = self.submit(self.lines)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        facture = Facture.objects.get(numero_facture="CLI-1")
        self.assertEqual(
            [(l["compte"], l["debit"], l["credit"]) for l in facture.lignes_ia],
            [("607000", 34300, 0), ("445600", 6517, 0), ("401000", 0, 40817)],
        )

    def test_validation_posts_the_ai_charge_lines_to_operations_diverses(self):
        self.submit(self.lines)
        facture = Facture.objects.get(numero_facture="CLI-1")

        response = self.client.post(f"/api/factures/{facture.id}/validate/", {}, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        ecriture = Ecriture.objects.get(numero_piece="CLI-1")
        self.assertEqual(ecriture.journal.type_journal, Journal.Type.OD)
        comptes = set(ecriture.lignes.values_list("numero_compte", flat=True))
        self.assertIn("607000", comptes)
        self.assertNotIn("380000", comptes)
        self.assertTrue(Fournisseur.objects.filter(
            entreprise=self.entreprise, nom="EURL BUREAU PLUS"
        ).exists())

    def test_validation_refuses_an_account_outside_the_scf_table(self):
        bad = [dict(l) for l in self.lines]
        bad[0]["compte"] = "999999"
        self.submit(bad, numero="CLI-BAD")
        facture = Facture.objects.get(numero_facture="CLI-BAD")

        response = self.client.post(f"/api/factures/{facture.id}/validate/", {}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertIn("999999", response.data["error"])
        self.assertFalse(Ecriture.objects.filter(numero_piece="CLI-BAD").exists())
        facture.refresh_from_db()
        self.assertEqual(facture.statut, Facture.Statut.EN_COURS)


class FactureDeletionTests(APITestCase):
    def setUp(self):
        user_model = get_user_model()
        self.accountant = user_model.objects.create_user(
            username="delete-invoice-accountant", password="pass", role="accountant"
        )
        self.client_user = user_model.objects.create_user(
            username="delete-invoice-client", password="pass", role="client"
        )
        self.other_client = user_model.objects.create_user(
            username="other-delete-invoice-client", password="pass", role="client"
        )
        self.entreprise = Entreprise.objects.create(
            nom="Delete Invoice Test", nif="delete-1", nis="delete-2",
            date_creation=date(2026, 1, 1), exercice_comptable="2026",
            accountant=self.accountant,
        )
        year = ExerciceAnnee.objects.create(
            entreprise=self.entreprise, annee=2026, is_active=True
        )
        self.journal = Journal.objects.create(
            entreprise=self.entreprise, annee=year, type_journal=Journal.Type.ACHAT
        )
        self.facture = Facture.objects.create(
            entreprise=self.entreprise,
            client=self.client_user,
            numero_facture="FAC-DELETE-1",
            statut=Facture.Statut.VALIDE,
        )
        self.ecriture = Ecriture.objects.create(
            journal=self.journal,
            date_ecriture=date(2026, 1, 15),
            numero_piece="FAC-DELETE-1",
        )
        self.facture.ecriture = self.ecriture
        self.facture.save(update_fields=["ecriture"])
        LigneEcriture.objects.create(
            ecriture=self.ecriture, numero_compte="601000", montant_debit=100
        )
        LigneEcriture.objects.create(
            ecriture=self.ecriture, numero_compte="401000", montant_credit=100
        )
        self.unrelated_entry = Ecriture.objects.create(
            journal=self.journal,
            date_ecriture=date(2026, 1, 16),
            numero_piece="OTHER-ENTRY",
        )
        self.url = f"/api/factures/{self.facture.id}/"

    def test_deleting_invoice_removes_its_entry_and_lines_but_not_other_entries(self):
        self.client.force_authenticate(self.client_user)

        response = self.client.delete(self.url)

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Facture.objects.filter(pk=self.facture.pk).exists())
        self.assertFalse(Ecriture.objects.filter(pk=self.ecriture.pk).exists())
        self.assertFalse(LigneEcriture.objects.filter(ecriture_id=self.ecriture.pk).exists())
        self.assertTrue(Ecriture.objects.filter(pk=self.unrelated_entry.pk).exists())
        self.assertEqual(Ecriture.objects.filter(journal=self.journal).count(), 1)

    def test_deleting_invoice_removes_matching_caisse_entry_only(self):
        caisse_journal = Journal.objects.create(
            entreprise=self.entreprise,
            annee=self.journal.annee,
            type_journal=Journal.Type.CAISSE,
        )
        self.facture.date_facture = date(2026, 1, 15)
        self.facture.montant_ttc = 119
        self.facture.fournisseur_client = "Fournisseur Test"
        self.facture.mode_paiement = "espèces"
        self.facture.save(
            update_fields=[
                "date_facture",
                "montant_ttc",
                "fournisseur_client",
                "mode_paiement",
            ]
        )
        payment_entry = Ecriture.objects.create(
            journal=caisse_journal,
            date_ecriture=self.facture.date_facture,
            numero_piece=self.facture.numero_facture,
            fournisseur_client=self.facture.fournisseur_client,
            source=Ecriture.Source.IMPORT,
            mode_paiement=self.facture.mode_paiement,
        )
        LigneEcriture.objects.create(
            ecriture=payment_entry,
            numero_compte="411000",
            montant_debit=119,
        )
        LigneEcriture.objects.create(
            ecriture=payment_entry,
            numero_compte="530000",
            montant_credit=119,
        )
        unrelated_caisse_entry = Ecriture.objects.create(
            journal=caisse_journal,
            date_ecriture=date(2026, 1, 16),
            numero_piece="OTHER-CASH-ENTRY",
        )
        self.client.force_authenticate(self.client_user)

        response = self.client.delete(self.url)

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Facture.objects.filter(pk=self.facture.pk).exists())
        self.assertFalse(Ecriture.objects.filter(pk=self.ecriture.pk).exists())
        self.assertFalse(Ecriture.objects.filter(pk=payment_entry.pk).exists())
        self.assertFalse(
            LigneEcriture.objects.filter(ecriture_id=payment_entry.pk).exists()
        )
        self.assertTrue(
            Ecriture.objects.filter(pk=unrelated_caisse_entry.pk).exists()
        )

    def test_client_cannot_delete_another_clients_invoice(self):
        self.client.force_authenticate(self.other_client)

        response = self.client.delete(self.url)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertTrue(Facture.objects.filter(pk=self.facture.pk).exists())
        self.assertTrue(Ecriture.objects.filter(pk=self.ecriture.pk).exists())


class InvoiceReuseAfterEntryDeletionTests(APITestCase):
    def setUp(self):
        user_model = get_user_model()
        self.accountant = user_model.objects.create_user(
            username="invoice-accountant", password="secret", role="accountant"
        )
        self.other_accountant = user_model.objects.create_user(
            username="other-accountant", password="secret", role="accountant"
        )
        self.entreprise = Entreprise.objects.create(
            nom="Invoice Test", nif="invoice-1", nis="invoice-2",
            date_creation=date(2026, 1, 1), exercice_comptable="2026",
            accountant=self.accountant,
        )
        self.other_entreprise = Entreprise.objects.create(
            nom="Other Invoice Test", nif="other-invoice-1", nis="other-invoice-2",
            date_creation=date(2026, 1, 1), exercice_comptable="2026",
            accountant=self.other_accountant,
        )
        year = ExerciceAnnee.objects.create(
            entreprise=self.entreprise, annee=2026, is_active=True
        )
        self.journal = Journal.objects.create(
            entreprise=self.entreprise, annee=year, type_journal=Journal.Type.ACHAT
        )
        load_scf_table()
        self.client.force_authenticate(self.accountant)
        self.invoice_number = "FAC-RETRY-1"
        self.confirm_url = "/api/scanner/confirm/"

    def _confirm_data(self):
        return {
            "entreprise": self.entreprise.id,
            "data": {
                "numero_facture": self.invoice_number,
                "date_facture": "2026-01-15",
                "fournisseur": "Fournisseur Test",
                "montant_ht": 100,
                "tva_pourcentage": 19,
                "montant_tva": 19,
                "montant_ttc": 119,
                "journal": "Achats",
                "confiance": 95,
                "lignes": [],
            },
        }

    def _create_entry(self, entreprise, data, source="scanner"):
        return Ecriture.objects.create(
            journal=self.journal,
            date_ecriture=date(2026, 1, 15),
            numero_piece=data.get("numero_facture", ""),
            source=source,
        )

    def test_deleted_entry_allows_reaccounting_by_reusing_facture(self):
        old_entry = self._create_entry(self.entreprise, self._confirm_data()["data"])
        facture = Facture.objects.create(
            entreprise=self.entreprise,
            client=self.accountant,
            numero_facture=self.invoice_number,
            statut=Facture.Statut.VALIDE,
            ecriture=old_entry,
        )

        delete_response = self.client.delete(f"/api/ecritures/{old_entry.id}/")
        self.assertEqual(delete_response.status_code, status.HTTP_204_NO_CONTENT)
        facture.refresh_from_db()
        self.assertIsNone(facture.ecriture_id)

        with patch("core.views.persist_extraction", side_effect=self._create_entry):
            response = self.client.post(self.confirm_url, self._confirm_data(), format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        facture.refresh_from_db()
        self.assertEqual(facture.statut, Facture.Statut.VALIDE)
        self.assertEqual(facture.ecriture_id, response.data["id"])
        self.assertEqual(
            Facture.objects.filter(
                entreprise=self.entreprise, numero_facture=self.invoice_number
            ).count(),
            1,
        )

    def test_accountant_upload_reuses_facture_after_entry_deletion(self):
        old_entry = self._create_entry(self.entreprise, self._confirm_data()["data"])
        facture = Facture.objects.create(
            entreprise=self.entreprise,
            client=self.accountant,
            numero_facture=self.invoice_number,
            statut=Facture.Statut.VALIDE,
            ecriture=old_entry,
        )
        self.client.delete(f"/api/ecritures/{old_entry.id}/")

        payload = {
            "entreprise": self.entreprise.id,
            "numero_facture": self.invoice_number,
            "date_facture": "2026-01-15",
            "fournisseur_client": "Fournisseur Test",
            "montant_ht": "100",
            "tva_pourcentage": "19",
            "montant_tva": "19",
            "montant_ttc": "119",
            "confiance_ia": "95",
            "lignes": [],
        }
        with patch("core.views.persist_extraction", side_effect=self._create_entry):
            response = self.client.post("/api/factures/", payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        facture.refresh_from_db()
        self.assertEqual(facture.ecriture_id, response.data["ecriture"])
        self.assertEqual(
            Facture.objects.filter(
                entreprise=self.entreprise, numero_facture=self.invoice_number
            ).count(),
            1,
        )

    def test_scan_reuses_invoice_when_matching_virement_payment_remains(self):
        old_entry = self._create_entry(self.entreprise, self._confirm_data()["data"])
        facture = Facture.objects.create(
            entreprise=self.entreprise,
            client=self.accountant,
            numero_facture=self.invoice_number,
            date_facture=date(2026, 1, 15),
            montant_ttc=119,
            statut=Facture.Statut.VALIDE,
            ecriture=old_entry,
            mode_paiement="Virement",
            fournisseur_client="Fournisseur Test",
        )
        bank_journal = Journal.objects.create(
            entreprise=self.entreprise,
            annee=self.journal.annee,
            type_journal=Journal.Type.BANQUE,
        )
        payment_entry = Ecriture.objects.create(
            journal=bank_journal,
            date_ecriture=facture.date_facture,
            numero_piece=self.invoice_number,
            fournisseur_client=facture.fournisseur_client,
            source=Ecriture.Source.SCANNER,
            mode_paiement=facture.mode_paiement,
        )
        LigneEcriture.objects.create(
            ecriture=payment_entry,
            numero_compte="401000",
            montant_debit=119,
        )
        LigneEcriture.objects.create(
            ecriture=payment_entry,
            numero_compte="512000",
            montant_credit=119,
        )
        self.client.delete(f"/api/ecritures/{old_entry.id}/")

        payload = self._confirm_data()
        payload["data"]["mode_paiement"] = "Virement"
        persist_calls = []

        def persist_invoice_without_extra_payment(entreprise, data, source):
            persist_calls.append(data)
            return self._create_entry(entreprise, data, source)

        with patch(
            "core.views.persist_extraction",
            side_effect=persist_invoice_without_extra_payment,
        ):
            response = self.client.post(self.confirm_url, payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(persist_calls[0]["mode_paiement"], "")
        self.assertEqual(Ecriture.objects.filter(pk=payment_entry.pk).count(), 1)
        self.assertEqual(
            Ecriture.objects.filter(
                journal__type_journal=Journal.Type.BANQUE,
                numero_piece=self.invoice_number,
            ).count(),
            1,
        )
        facture.refresh_from_db()
        self.assertEqual(facture.ecriture_id, response.data["id"])
        self.assertEqual(facture.mode_paiement, "Virement")

    def test_sale_scan_reuses_invoice_when_matching_virement_payment_remains(self):
        sale_journal = Journal.objects.create(
            entreprise=self.entreprise,
            annee=self.journal.annee,
            type_journal=Journal.Type.VENTE,
        )
        old_entry = Ecriture.objects.create(
            journal=sale_journal,
            date_ecriture=date(2026, 1, 15),
            numero_piece=self.invoice_number,
            source=Ecriture.Source.SCANNER,
        )
        facture = Facture.objects.create(
            entreprise=self.entreprise,
            client=self.accountant,
            numero_facture=self.invoice_number,
            date_facture=date(2026, 1, 15),
            montant_ttc=119,
            statut=Facture.Statut.VALIDE,
            ecriture=old_entry,
            mode_paiement="Virement",
            fournisseur_client="Client Test",
            type_facture="vente",
        )
        bank_journal = Journal.objects.create(
            entreprise=self.entreprise,
            annee=self.journal.annee,
            type_journal=Journal.Type.BANQUE,
        )
        payment_entry = Ecriture.objects.create(
            journal=bank_journal,
            date_ecriture=facture.date_facture,
            numero_piece=self.invoice_number,
            fournisseur_client=facture.fournisseur_client,
            source=Ecriture.Source.SCANNER,
            mode_paiement=facture.mode_paiement,
        )
        LigneEcriture.objects.create(
            ecriture=payment_entry,
            numero_compte="512000",
            montant_debit=119,
        )
        LigneEcriture.objects.create(
            ecriture=payment_entry,
            numero_compte="411000",
            montant_credit=119,
        )
        self.client.delete(f"/api/ecritures/{old_entry.id}/")

        payload = self._confirm_data()
        payload["data"].update({
            "journal": "Ventes",
            "fournisseur": "Client Test",
            "mode_paiement": "Virement",
        })

        def persist_sale_without_extra_payment(entreprise, data, source):
            return Ecriture.objects.create(
                journal=sale_journal,
                date_ecriture=date(2026, 1, 15),
                numero_piece=data.get("numero_facture", ""),
                fournisseur_client=data.get("fournisseur", ""),
                source=source,
                mode_paiement=data.get("mode_paiement", ""),
            )

        with patch(
            "core.views.persist_extraction",
            side_effect=persist_sale_without_extra_payment,
        ) as persist:
            response = self.client.post(self.confirm_url, payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(persist.call_args.args[1]["mode_paiement"], "")
        self.assertEqual(Ecriture.objects.filter(pk=payment_entry.pk).count(), 1)
        self.assertEqual(
            Ecriture.objects.filter(
                journal__type_journal=Journal.Type.BANQUE,
                numero_piece=self.invoice_number,
            ).count(),
            1,
        )
        facture.refresh_from_db()
        self.assertEqual(facture.ecriture_id, response.data["id"])
        self.assertEqual(facture.type_facture, "vente")
        self.assertEqual(facture.mode_paiement, "Virement")

    def test_bank_mode_does_not_create_extra_bank_entry_for_invoice_payment(self):
        year = ExerciceAnnee.objects.get(entreprise=self.entreprise, annee=2026)
        data = {
            "numero_facture": self.invoice_number,
            "date_facture": "2026-01-15",
            "fournisseur": "Fournisseur Test",
            "montant_ht": 100,
            "tva_pourcentage": 19,
            "montant_tva": 19,
            "montant_ttc": 119,
            "journal": "Achats",
            "mode_paiement": "Virement",
            "confiance": 95,
            "lignes": [
                {"compte": "6011", "libelle": "Achats de marchandises", "debit": 100, "credit": 0},
                {"compte": "401000", "libelle": "Fournisseur Test", "debit": 0, "credit": 100},
            ],
        }

        created = persist_extraction(self.entreprise, data, source="scanner")

        self.assertEqual(created.journal.type_journal, Journal.Type.ACHAT)
        self.assertEqual(
            Ecriture.objects.filter(journal__entreprise=self.entreprise, journal__type_journal=Journal.Type.BANQUE).count(),
            0,
        )
        self.assertEqual(
            Ecriture.objects.filter(journal__entreprise=self.entreprise, journal__type_journal=Journal.Type.ACHAT).count(),
            1,
        )

    def test_bank_journal_api_returns_only_statement_entries(self):
        year = ExerciceAnnee.objects.get(entreprise=self.entreprise, annee=2026)
        bank_journal = Journal.objects.create(
            entreprise=self.entreprise,
            annee=year,
            type_journal=Journal.Type.BANQUE,
        )

        import_entry = Ecriture.objects.create(
            journal=bank_journal,
            date_ecriture=date(2026, 1, 15),
            numero_piece="RELEV-01",
            fournisseur_client="BNA",
            source=Ecriture.Source.IMPORT,
            mode_paiement="relevé bancaire",
        )
        LigneEcriture.objects.create(
            ecriture=import_entry,
            numero_compte="512000",
            libelle="Virement client",
            montant_debit=100,
            montant_credit=0,
        )
        LigneEcriture.objects.create(
            ecriture=import_entry,
            numero_compte="411000",
            libelle="Virement client",
            montant_debit=0,
            montant_credit=100,
        )

        payment_entry = Ecriture.objects.create(
            journal=bank_journal,
            date_ecriture=date(2026, 1, 16),
            numero_piece=self.invoice_number,
            fournisseur_client="Fournisseur Test",
            source=Ecriture.Source.SCANNER,
            mode_paiement="Virement",
        )
        LigneEcriture.objects.create(
            ecriture=payment_entry,
            numero_compte="401000",
            libelle="Règlement fournisseur Fournisseur Test",
            montant_debit=119,
            montant_credit=0,
        )
        LigneEcriture.objects.create(
            ecriture=payment_entry,
            numero_compte="512000",
            libelle="Règlement fournisseur Fournisseur Test",
            montant_debit=0,
            montant_credit=119,
        )

        response = self.client.get(
            f"/api/entreprises/{self.entreprise.id}/journaux/{bank_journal.id}/ecritures/"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        returned_ids = {item["id"] for item in response.data}
        self.assertIn(import_entry.id, returned_ids)
        self.assertNotIn(payment_entry.id, returned_ids)

    def test_active_invoice_is_still_rejected_as_duplicate(self):
        active_entry = self._create_entry(
            self.entreprise, self._confirm_data()["data"]
        )
        Facture.objects.create(
            entreprise=self.entreprise,
            client=self.accountant,
            numero_facture=self.invoice_number,
            statut=Facture.Statut.VALIDE,
            ecriture=active_entry,
        )

        with patch("core.views.persist_extraction") as persist:
            response = self.client.post(self.confirm_url, self._confirm_data(), format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        persist.assert_not_called()
        self.assertEqual(Ecriture.objects.count(), 1)

    def test_other_accountant_cannot_delete_or_create_for_company(self):
        entry = self._create_entry(self.entreprise, self._confirm_data()["data"])
        self.client.force_authenticate(self.other_accountant)

        delete_response = self.client.delete(f"/api/ecritures/{entry.id}/")
        create_response = self.client.post(
            "/api/factures/",
            {"entreprise": self.entreprise.id, "numero_facture": "FAC-FOREIGN"},
            format="json",
        )

        self.assertEqual(delete_response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(create_response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertTrue(Ecriture.objects.filter(pk=entry.pk).exists())
        self.assertFalse(
            Facture.objects.filter(
                entreprise=self.entreprise, numero_facture="FAC-FOREIGN"
            ).exists()
        )


@override_settings(STORAGES=TEST_STORAGES)
class MessageAttachmentAPITests(APITestCase):
    def setUp(self):
        PrivateDurableTestStorage.files.clear()
        super().setUp()
        User = get_user_model()
        self.accountant = User.objects.create_user(
            username="msg-accountant", password="StrongPass!123", role="accountant"
        )
        self.client_user = User.objects.create_user(
            username="msg-client", password="StrongPass!123", role="client"
        )
        self.other_client = User.objects.create_user(
            username="other-msg-client", password="StrongPass!123", role="client"
        )
        self.company = Entreprise.objects.create(
            nom="Messagerie SAS",
            date_creation=date(2026, 1, 1),
            exercice_comptable="2026",
            accountant=self.accountant,
        )
        ClientAccess.objects.create(client=self.client_user, entreprise=self.company, nom_client="Client Portal")

    def test_client_can_send_document_attachment_and_accountant_can_download_it(self):
        self.client.force_authenticate(self.client_user)
        pdf = SimpleUploadedFile("rapport.pdf", b"%PDF-1.4 hello", content_type="application/pdf")
        response = self.client.post(
            "/api/messages/",
            {"content": "", "file": pdf},
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        message = Message.objects.get()
        attachment = message.attachments.get()
        self.assertEqual(attachment.original_filename, "rapport.pdf")
        self.assertEqual(attachment.size, len(b"%PDF-1.4 hello"))

        self.client.force_authenticate(self.accountant)
        download = self.client.get(f"/api/messages/attachments/{attachment.id}/download/")
        self.assertEqual(download.status_code, status.HTTP_200_OK)
        self.assertIn("attachment", download["Content-Disposition"])
        self.assertEqual(b"".join(download.streaming_content), b"%PDF-1.4 hello")

        inline = self.client.get(
            f"/api/messages/attachments/{attachment.id}/download/?inline=1"
        )
        self.assertEqual(inline.status_code, status.HTTP_200_OK)
        self.assertEqual(inline["Content-Type"], "application/pdf")
        self.assertTrue(inline["Content-Disposition"].startswith("inline;"))

        self.client.force_authenticate(self.client_user)
        with self.settings(
            SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https")
        ):
            messages = self.client.get(
                "/api/messages/",
                HTTP_HOST="api.example.com",
                HTTP_X_FORWARDED_PROTO="https",
            )
        self.assertEqual(messages.status_code, status.HTTP_200_OK)
        open_url = messages.data[0]["attachments"][0]["open_url"]
        self.assertTrue(open_url.startswith("https://api.example.com/"))

    def test_invalid_or_oversized_attachment_is_rejected(self):
        self.client.force_authenticate(self.client_user)
        invalid = self.client.post(
            "/api/messages/",
            {"file": SimpleUploadedFile("bad.txt", b"not allowed", content_type="text/plain")},
            format="multipart",
        )
        office_document = self.client.post(
            "/api/messages/",
            {
                "file": SimpleUploadedFile(
                    "rapport.docx",
                    b"PK\x03\x04office document",
                    content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
            },
            format="multipart",
        )
        oversized = self.client.post(
            "/api/messages/",
            {"file": SimpleUploadedFile("large.pdf", b"%PDF-" + b"x" * (MAX_MESSAGE_ATTACHMENT_BYTES + 1), content_type="application/pdf")},
            format="multipart",
        )

        self.assertEqual(invalid.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(office_document.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(oversized.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(MessageAttachment.objects.count(), 0)

    def test_more_than_three_attachments_are_rejected(self):
        self.client.force_authenticate(self.client_user)
        files = [
            SimpleUploadedFile(
                f"rapport-{index}.pdf",
                b"%PDF-1.4 test",
                content_type="application/pdf",
            )
            for index in range(4)
        ]

        response = self.client.post(
            "/api/messages/",
            {"file": files},
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("3 fichiers maximum", str(response.data))
        self.assertEqual(Message.objects.count(), 0)
        self.assertEqual(MessageAttachment.objects.count(), 0)

    def test_attachment_access_is_limited_to_company_conversation(self):
        self.client.force_authenticate(self.client_user)
        pdf = SimpleUploadedFile("rapport.pdf", b"%PDF-1.4 hello", content_type="application/pdf")
        self.client.post("/api/messages/", {"file": pdf}, format="multipart")
        attachment = MessageAttachment.objects.get()

        self.client.force_authenticate(self.other_client)
        forbidden = self.client.get(f"/api/messages/attachments/{attachment.id}/download/")
        self.assertEqual(forbidden.status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(self.accountant)
        allowed = self.client.get(f"/api/messages/attachments/{attachment.id}/download/?inline=1")
        self.assertEqual(allowed.status_code, status.HTTP_200_OK)


class MessageSenderNameTests(APITestCase):
    """sender_name: the client's name for the company, else the person's name, else the login."""

    def setUp(self):
        User = get_user_model()
        self.accountant = User.objects.create_user(
            username="name-accountant", password="StrongPass!123", role="accountant"
        )
        self.client_user = User.objects.create_user(
            username="name-client", password="StrongPass!123", role="client"
        )
        self.company = Entreprise.objects.create(
            nom="Nom SAS",
            date_creation=date(2026, 1, 1),
            exercice_comptable="2026",
            accountant=self.accountant,
        )
        ClientAccess.objects.create(client=self.client_user, entreprise=self.company, nom_client="Société Belle")

    def test_client_messages_show_the_client_name_not_the_login(self):
        self.client.force_authenticate(self.client_user)
        self.client.post("/api/messages/", {"content": "Bonjour"}, format="multipart")

        message = self.client.get("/api/messages/").data[0]
        self.assertEqual(message["sender_name"], "Société Belle")
        self.assertEqual(message["sender_username"], "name-client")

    def test_accountant_message_shows_full_name_when_set_and_login_otherwise(self):
        self.client.force_authenticate(self.accountant)
        url = f"/api/entreprises/{self.company.id}/conversations/{self.client_user.id}/messages/"
        self.client.post(url, {"content": "Sans nom"}, format="multipart")

        self.client.force_authenticate(self.client_user)
        self.assertEqual(self.client.get("/api/messages/").data[0]["sender_name"], "name-accountant")

        self.accountant.first_name = "Karim"
        self.accountant.last_name = "Amrani"
        self.accountant.save()
        self.client.force_authenticate(self.accountant)
        self.client.post(url, {"content": "Avec nom"}, format="multipart")

        self.client.force_authenticate(self.client_user)
        self.assertEqual(self.client.get("/api/messages/").data[-1]["sender_name"], "Karim Amrani")


class UnreadMessageCountTests(APITestCase):
    """Badge count in the navigation: messages waiting for the current user."""

    def setUp(self):
        User = get_user_model()
        self.accountant = User.objects.create_user(
            username="badge-accountant", password="StrongPass!123", role="accountant"
        )
        self.client_user = User.objects.create_user(
            username="badge-client", password="StrongPass!123", role="client"
        )
        self.outsider = User.objects.create_user(
            username="badge-outsider", password="StrongPass!123", role="accountant"
        )
        self.company = Entreprise.objects.create(
            nom="Badge SAS",
            date_creation=date(2026, 1, 1),
            exercice_comptable="2026",
            accountant=self.accountant,
        )
        ClientAccess.objects.create(client=self.client_user, entreprise=self.company, nom_client="Client Badge")
        self.company_count_url = f"/api/entreprises/{self.company.id}/messages/unread-count/"

    def test_accountant_sees_unread_client_messages_until_the_thread_is_opened(self):
        self.client.force_authenticate(self.client_user)
        self.client.post("/api/messages/", {"content": "Bonjour"}, format="multipart")
        self.client.post("/api/messages/", {"content": "Vous êtes là ?"}, format="multipart")

        self.client.force_authenticate(self.accountant)
        self.assertEqual(self.client.get(self.company_count_url).data, {"unread": 2})

        self.client.get(
            f"/api/entreprises/{self.company.id}/conversations/{self.client_user.id}/messages/"
        )
        self.assertEqual(self.client.get(self.company_count_url).data, {"unread": 0})

    def test_accountant_does_not_count_their_own_messages(self):
        self.client.force_authenticate(self.accountant)
        self.client.post(
            f"/api/entreprises/{self.company.id}/conversations/{self.client_user.id}/messages/",
            {"content": "Réponse"},
            format="multipart",
        )
        self.assertEqual(self.client.get(self.company_count_url).data, {"unread": 0})

    def test_client_sees_unread_accountant_messages_only(self):
        self.client.force_authenticate(self.accountant)
        self.client.post(
            f"/api/entreprises/{self.company.id}/conversations/{self.client_user.id}/messages/",
            {"content": "Votre bilan est prêt"},
            format="multipart",
        )
        self.client.force_authenticate(self.client_user)
        self.client.post("/api/messages/", {"content": "Merci"}, format="multipart")
        self.assertEqual(self.client.get("/api/messages/unread-count/").data, {"unread": 1})

        self.client.get("/api/messages/")
        self.assertEqual(self.client.get("/api/messages/unread-count/").data, {"unread": 0})

    def test_other_accountants_and_roles_get_no_company_count(self):
        self.client.force_authenticate(self.outsider)
        self.assertEqual(self.client.get(self.company_count_url).status_code, status.HTTP_404_NOT_FOUND)

        self.client.force_authenticate(self.client_user)
        self.assertEqual(self.client.get(self.company_count_url).status_code, status.HTTP_403_FORBIDDEN)

    def test_client_without_company_gets_zero(self):
        User = get_user_model()
        lonely = User.objects.create_user(username="badge-lonely", password="StrongPass!123", role="client")
        self.client.force_authenticate(lonely)
        self.assertEqual(self.client.get("/api/messages/unread-count/").data, {"unread": 0})


class ChatRealtimeTests(APITestCase):
    """Live chat events: published on send, delivered over the SSE stream."""

    def setUp(self):
        from . import realtime

        self.realtime = realtime
        realtime.reset_broker()
        self.addCleanup(realtime.reset_broker)
        super().setUp()
        User = get_user_model()
        self.accountant = User.objects.create_user(
            username="rt-accountant", password="StrongPass!123", role="accountant"
        )
        self.client_user = User.objects.create_user(
            username="rt-client", password="StrongPass!123", role="client"
        )
        self.outsider = User.objects.create_user(
            username="rt-outsider", password="StrongPass!123", role="accountant"
        )
        self.company = Entreprise.objects.create(
            nom="Temps Réel SAS",
            date_creation=date(2026, 1, 1),
            exercice_comptable="2026",
            accountant=self.accountant,
        )
        ClientAccess.objects.create(client=self.client_user, entreprise=self.company, nom_client="Client RT")

    def subscribe(self, user):
        return self.realtime.get_broker().subscribe(self.realtime.user_channel(user.id))

    def test_sending_a_message_notifies_the_accountant_and_the_client_only(self):
        accountant_stream = self.subscribe(self.accountant)
        client_stream = self.subscribe(self.client_user)
        outsider_stream = self.subscribe(self.outsider)

        self.client.force_authenticate(self.client_user)
        response = self.client.post("/api/messages/", {"content": "Bonjour"}, format="multipart")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        expected = {
            "type": "message",
            "entreprise": self.company.id,
            "client_id": self.client_user.id,
            "message_id": response.data["id"],
        }
        self.assertEqual(json.loads(accountant_stream.get(timeout=1)), expected)
        self.assertEqual(json.loads(client_stream.get(timeout=1)), expected)
        self.assertIsNone(outsider_stream.get(timeout=0.05))

    def test_accountant_message_also_reaches_the_client(self):
        client_stream = self.subscribe(self.client_user)
        self.client.force_authenticate(self.accountant)

        response = self.client.post(
            f"/api/entreprises/{self.company.id}/conversations/{self.client_user.id}/messages/",
            {"content": "Réponse"},
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(json.loads(client_stream.get(timeout=1))["message_id"], response.data["id"])

    def test_broker_failure_does_not_block_sending(self):
        with patch.object(self.realtime, "get_broker", side_effect=RuntimeError("redis down")):
            self.client.force_authenticate(self.client_user)
            response = self.client.post("/api/messages/", {"content": "Toujours envoyé"}, format="multipart")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Message.objects.count(), 1)

    def test_event_stream_sends_events_and_keepalives_then_unsubscribes(self):
        stream = self.realtime.event_stream(self.accountant.id, heartbeat=0.05)

        self.assertEqual(next(stream), "retry: 3000\n\n")
        self.assertEqual(next(stream), ": connected\n\n")
        self.assertEqual(next(stream), ": keepalive\n\n")
        self.realtime.get_broker().publish(self.realtime.user_channel(self.accountant.id), '{"type": "message"}')
        self.assertEqual(next(stream), 'data: {"type": "message"}\n\n')

        stream.close()
        self.assertEqual(self.realtime.get_broker()._subscriptions, {})

    def test_stream_endpoint_requires_authentication(self):
        response = self.client.get("/api/chat/stream/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_stream_endpoint_returns_an_event_stream(self):
        self.client.force_authenticate(self.accountant)
        response = self.client.get("/api/chat/stream/", HTTP_ACCEPT="text/event-stream")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response["Content-Type"], "text/event-stream")
        self.assertIn("no-cache", response["Cache-Control"])
        self.assertEqual(response["X-Accel-Buffering"], "no")
        self.assertEqual(next(iter(response.streaming_content)), b"retry: 3000\n\n")
        response.close()

    def test_redis_broker_publishes_and_reads_through_redis(self):
        fake_client = MagicMock()
        fake_pubsub = fake_client.pubsub.return_value
        fake_pubsub.get_message.return_value = {"type": "message", "data": "payload"}

        with patch("redis.Redis.from_url", return_value=fake_client) as from_url:
            broker = self.realtime._RedisBroker("redis://example:6379/0")
            broker.publish("chan", "hello")
            subscription = broker.subscribe("chan")

        from_url.assert_called_once()
        fake_client.publish.assert_called_once_with("chan", "hello")
        fake_pubsub.subscribe.assert_called_once_with("chan")
        self.assertEqual(subscription.get(timeout=1), "payload")
        fake_pubsub.get_message.assert_called_once_with(ignore_subscribe_messages=True, timeout=1)
        subscription.close()
        fake_pubsub.close.assert_called_once()

    @override_settings(REDIS_URL="redis://example:6379/0")
    def test_broker_uses_redis_when_configured(self):
        self.realtime.reset_broker()
        with patch("redis.Redis.from_url", return_value=MagicMock()):
            self.assertIsInstance(self.realtime.get_broker(), self.realtime._RedisBroker)

    def test_messages_include_the_sender_photo_field(self):
        self.client.force_authenticate(self.client_user)
        self.client.post("/api/messages/", {"content": "Avec photo ?"}, format="multipart")

        data = self.client.get("/api/messages/").data

        self.assertIn("sender_photo", data[0])
        self.assertIsNone(data[0]["sender_photo"])


class CompanyDeletionWithBanksTests(APITestCase):
    """Deleting a company removes its banks and their 512 accounts; a bank's
    512 account still cannot be deleted on its own."""

    def setUp(self):
        self.accountant = get_user_model().objects.create_user(
            username="delete-company-accountant", role="accountant"
        )
        self.entreprise = Entreprise.objects.create(
            nom="SARL SUPPRIMER", nif="del-1", nis="del-2",
            date_creation=date(2026, 1, 1), exercice_comptable="2026",
            accountant=self.accountant,
        )
        ExerciceAnnee.objects.create(entreprise=self.entreprise, annee=2026, is_active=True)
        self.bank = make_bank(self.entreprise, "BNA", "00123456")
        self.client.force_authenticate(self.accountant)

    def test_deleting_the_company_deletes_its_banks_and_512_accounts(self):
        scf_number = self.bank.scf_account.numero_compte

        response = self.client.delete(f"/api/entreprises/{self.entreprise.id}/")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT, getattr(response, "data", ""))
        self.assertFalse(Entreprise.objects.filter(pk=self.entreprise.pk).exists())
        self.assertFalse(BankAccount.objects.filter(pk=self.bank.pk).exists())
        self.assertFalse(SCFAccount.objects.filter(entreprise_id=self.entreprise.pk, numero_compte=scf_number).exists())

    def test_a_bank_512_account_cannot_be_deleted_while_the_bank_exists(self):
        from django.db.models import RestrictedError

        with self.assertRaises(RestrictedError):
            self.bank.scf_account.delete()
        self.assertTrue(BankAccount.objects.filter(pk=self.bank.pk).exists())


class CompanyDeletionCleanupTests(APITestCase):
    """Deleting a company removes its rows, its stored files and the client logins
    that had no other company."""

    def setUp(self):
        self._media = TemporaryDirectory()
        self.addCleanup(self._media.cleanup)
        self.media_override = override_settings(MEDIA_ROOT=self._media.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)

        user_model = get_user_model()
        self.accountant = user_model.objects.create_user(
            username="cleanup-accountant", role="accountant"
        )
        self.only_client = user_model.objects.create_user(
            username="cleanup-only-client", role="client"
        )
        self.shared_client = user_model.objects.create_user(
            username="cleanup-shared-client", role="client"
        )
        self.entreprise = Entreprise.objects.create(
            nom="SARL NETTOYAGE", nif="clean-1", nis="clean-2",
            date_creation=date(2026, 1, 1), exercice_comptable="2026",
            accountant=self.accountant,
        )
        self.other = Entreprise.objects.create(
            nom="SARL GARDEE", nif="keep-1", nis="keep-2",
            date_creation=date(2026, 1, 1), exercice_comptable="2026",
            accountant=self.accountant,
        )
        ExerciceAnnee.objects.create(entreprise=self.entreprise, annee=2026, is_active=True)
        ClientAccess.objects.create(client=self.only_client, entreprise=self.entreprise, nom_client="Seul")
        ClientAccess.objects.create(client=self.shared_client, entreprise=self.entreprise, nom_client="Partagé")
        ClientAccess.objects.create(client=self.shared_client, entreprise=self.other, nom_client="Partagé")
        self.client.force_authenticate(self.accountant)

    def store(self, name, content=b"image"):
        return default_storage.save(name, ContentFile(content))

    def test_deleting_the_company_removes_its_stored_files_and_invoice_images(self):
        own_statement = self.store("bank_statement_submissions/own.pdf")
        own_attachment = self.store("message_attachments/own.pdf")
        own_invoice = self.store("factures/own.jpg")
        kept_invoice = self.store("factures/kept.jpg")
        BankStatementSubmission.objects.create(
            entreprise=self.entreprise, client=self.only_client,
            file=own_statement, original_filename="own.pdf",
        )
        Facture.objects.create(
            entreprise=self.entreprise, client=self.accountant,
            numero_facture="F-OWN", montant_ttc=10,
            image_url=settings.MEDIA_URL + own_invoice,
        )
        Facture.objects.create(
            entreprise=self.other, client=self.accountant,
            numero_facture="F-KEPT", montant_ttc=10,
            image_url=settings.MEDIA_URL + kept_invoice,
        )
        message = Message.objects.create(
            entreprise=self.entreprise, sender=self.accountant,
            client_user=self.only_client, content="Bonjour",
        )
        MessageAttachment.objects.create(message=message, file=own_attachment)

        response = self.client.delete(f"/api/entreprises/{self.entreprise.id}/")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT, getattr(response, "data", ""))
        self.assertFalse(default_storage.exists(own_statement))
        self.assertFalse(default_storage.exists(own_attachment))
        self.assertFalse(default_storage.exists(own_invoice))
        self.assertTrue(default_storage.exists(kept_invoice))

    def test_client_logins_without_another_company_are_removed_others_are_kept(self):
        response = self.client.delete(f"/api/entreprises/{self.entreprise.id}/")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(get_user_model().objects.filter(pk=self.only_client.pk).exists())
        self.assertTrue(get_user_model().objects.filter(pk=self.shared_client.pk).exists())
        self.assertTrue(get_user_model().objects.filter(pk=self.accountant.pk).exists())
        self.assertTrue(Entreprise.objects.filter(pk=self.other.pk).exists())

    def test_failed_file_delete_keeps_company_rows_and_files(self):
        statement = self.store("bank_statement_submissions/keep.pdf")
        BankStatementSubmission.objects.create(
            entreprise=self.entreprise, client=self.only_client,
            file=statement, original_filename="keep.pdf",
        )

        with patch("core.bank_statement_storage.BankStatementStorage.delete",
                   side_effect=OSError("disque indisponible")):
            response = self.client.delete(f"/api/entreprises/{self.entreprise.id}/")

        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertIn("Rien n'a été supprimé", response.data["detail"])
        self.assertTrue(Entreprise.objects.filter(pk=self.entreprise.id).exists())
        self.assertTrue(ClientAccess.objects.filter(entreprise=self.entreprise).exists())
        self.assertTrue(BankStatementSubmission.objects.filter(entreprise=self.entreprise).exists())
        self.assertTrue(get_user_model().objects.filter(pk=self.only_client.pk).exists())
        self.assertTrue(default_storage.exists(statement))

    def test_unreachable_cloudinary_image_keeps_company(self):
        invoice_url = "https://res.cloudinary.com/demo/image/upload/v1/factures/facture.jpg"
        Facture.objects.create(
            entreprise=self.entreprise, client=self.accountant,
            numero_facture="F-CLOUD", montant_ttc=10, image_url=invoice_url,
        )

        with patch.dict(os.environ, {"CLOUDINARY_URL": ""}, clear=False):
            response = self.client.delete(f"/api/entreprises/{self.entreprise.id}/")

        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertTrue(Entreprise.objects.filter(pk=self.entreprise.id).exists())
        self.assertTrue(Facture.objects.filter(numero_facture="F-CLOUD").exists())

    def media_files(self):
        found = []
        for root, _dirs, files in os.walk(self._media.name):
            found.extend(os.path.relpath(os.path.join(root, f), self._media.name) for f in files)
        return found

    def test_successful_delete_empties_the_trash(self):
        statement = self.store("bank_statement_submissions/gone.pdf")
        BankStatementSubmission.objects.create(
            entreprise=self.entreprise, client=self.only_client,
            file=statement, original_filename="gone.pdf",
        )

        response = self.client.delete(f"/api/entreprises/{self.entreprise.id}/")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(self.media_files(), [])

    def test_failure_after_files_moved_to_trash_puts_them_back(self):
        statement = self.store("bank_statement_submissions/back.pdf", b"contenu original")
        BankStatementSubmission.objects.create(
            entreprise=self.entreprise, client=self.only_client,
            file=statement, original_filename="back.pdf",
        )

        with patch("core.views.remove_orphan_clients", side_effect=RuntimeError("base en panne")):
            with self.assertRaises(RuntimeError):
                self.client.delete(f"/api/entreprises/{self.entreprise.id}/")

        self.assertTrue(Entreprise.objects.filter(pk=self.entreprise.id).exists())
        self.assertTrue(BankStatementSubmission.objects.filter(entreprise=self.entreprise).exists())
        self.assertTrue(default_storage.exists(statement))
        with default_storage.open(statement, "rb") as restored:
            self.assertEqual(restored.read(), b"contenu original")
        self.assertFalse(any(name.startswith("_company_trash") for name in self.media_files()))

    def test_cloudinary_image_is_moved_to_trash_then_destroyed(self):
        invoice_url = "https://res.cloudinary.com/demo/image/upload/v1/factures/facture.jpg"
        Facture.objects.create(
            entreprise=self.entreprise, client=self.accountant,
            numero_facture="F-CLOUD-OK", montant_ttc=10, image_url=invoice_url,
        )
        uploader = MagicMock()
        uploader.rename.return_value = {"public_id": "moved"}
        uploader.destroy.return_value = {"result": "ok"}

        with patch.dict(os.environ, {"CLOUDINARY_URL": "cloudinary://k:s@demo"}, clear=False), \
                patch("core.company_cleanup._cloudinary_uploader", return_value=uploader):
            response = self.client.delete(f"/api/entreprises/{self.entreprise.id}/")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        moved_to = uploader.rename.call_args.args[1]
        self.assertEqual(uploader.rename.call_args.args[0], "factures/facture")
        self.assertTrue(moved_to.startswith("smart-compta-trash/"))
        uploader.destroy.assert_called_once_with(moved_to, resource_type="image")

