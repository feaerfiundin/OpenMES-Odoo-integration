from odoo.tests import tagged

from .common import OpenmesCase


@tagged("post_install", "-at_install")
class TestAlerts(OpenmesCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Alert = cls.env["openmes.alert"]
        cls.channel = cls.env.ref("openmes_connector.channel_openmes_alerts")
        cls.Log = cls.env["openmes.sync.log"]
        cls.Document = cls.env["openmes.stock.document"]

    def setUp(self):
        super().setUp()
        # Start from a clean slate: no leftovers from other tests' runs.
        self.Log.search([]).unlink()
        self.Document.search([("state", "=", "error")]).write({"state": "pending"})
        self.env["ir.config_parameter"].sudo().set_param("openmes_connector.alert_fingerprint", "")

    def _messages(self):
        return self.channel.message_ids.filtered(lambda m: m.message_type == "comment")

    def _error_document(self, name="MI/2026/0099", error="Unit mismatch"):
        return self.Document.create({
            "mes_id": 9099,
            "name": name,
            "document_type": "material_issue",
            "state": "error",
            "error_message": error,
            "company_id": self.env.company.id,
        })

    def test_nothing_is_posted_without_problems(self):
        before = len(self._messages())
        self.Alert._cron_report_problems()
        self.assertEqual(len(self._messages()), before)

    def test_new_problem_is_posted_once(self):
        self._error_document()
        before = len(self._messages())

        self.Alert._cron_report_problems()
        self.assertEqual(len(self._messages()), before + 1)
        self.assertIn("MI/2026/0099", self._messages()[0].body)

        # Same open problem on the next run: no second message.
        self.Alert._cron_report_problems()
        self.assertEqual(len(self._messages()), before + 1)

    def test_resolution_is_posted(self):
        document = self._error_document()
        self.Alert._cron_report_problems()
        before = len(self._messages())

        document.write({"state": "acked", "error_message": False})
        self.Alert._cron_report_problems()
        self.assertEqual(len(self._messages()), before + 1)
        self.assertIn("resolved", self._messages()[0].body)

    def test_failed_sync_is_reported_until_a_later_run_succeeds(self):
        self.Log.create({
            "company_id": self.env.company.id, "operation": "stock", "state": "failed",
            "error_count": 1, "message": "Stock snapshot of warehouse 0100 not sent",
        })
        before = len(self._messages())
        self.Alert._cron_report_problems()
        self.assertEqual(len(self._messages()), before + 1)
        self.assertIn("0100", self._messages()[0].body)

        self.Log.create({"company_id": self.env.company.id, "operation": "stock", "state": "success"})
        self.Alert._cron_report_problems()
        self.assertEqual(len(self._messages()), before + 2)
        self.assertIn("resolved", self._messages()[0].body)

    def test_administrators_become_members(self):
        self._error_document()
        self.Alert._cron_report_problems()
        admin = self.env.ref("base.user_admin")
        self.assertIn(admin.partner_id, self.channel.channel_member_ids.partner_id)
