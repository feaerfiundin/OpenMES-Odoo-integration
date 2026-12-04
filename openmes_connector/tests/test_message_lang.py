from odoo.tests import tagged

from .common import OpenmesCase


@tagged("post_install", "-at_install")
class TestMessageLanguage(OpenmesCase):
    def test_automatic_message_translates_states_and_units(self):
        """Crons and webhooks have no language in context: the labels follow the text."""
        self.env["res.lang"]._activate_lang("it_IT")
        self.env["ir.module.module"]._load_module_terms(["uom", "openmes_connector"], ["it_IT"])
        self.env.user.lang = "it_IT"
        order = self._create_order([(self.bread, 3, {})])
        order.action_confirm()
        work_order = order.openmes_work_order_ids.with_context({})
        work_order._openmes_apply_status({"status": "CHANGE_HOLD"})
        body = str(order.message_ids.sorted("id")[-1].body)
        self.assertIn("Blocco per modifica", body)
        self.assertNotIn("Units", body)
        self.assertIn("Unità", body)
