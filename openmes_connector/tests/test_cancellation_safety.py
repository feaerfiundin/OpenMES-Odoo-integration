from datetime import timedelta
from unittest.mock import patch

from odoo import Command, fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from .common import FakeMes
from .test_cancellation import CancellationCase


@tagged("post_install", "-at_install")
class TestCancellationSafety(CancellationCase):
    """Who may cancel, and what survives when only part of a cancellation works."""

    def _user(self, group):
        return self.env["res.users"].with_context(no_reset_password=True).create({
            "name": group, "login": group, "email": f"{group}@example.com", "groups_id": [Command.set([self.env.ref(group).id])]})

    def _sale_lines(self, status="PENDING"):
        """Two confirmed sale orders with one work order each, known to a fake OpenMES."""
        self._configure(order_source="sale_lines")
        orders = self.env["sale.order"]
        for quantity in (3, 4):
            order = self._create_order([(self.bread, quantity, {})])
            order.action_confirm()
            orders |= order
        work_orders = orders.openmes_work_order_ids
        for number, work_order in enumerate(work_orders, 11):
            work_order.write({"state": "sent", "mes_id": number, "mes_status": status})
        mes = FakeMes(work_orders)
        for work_order in work_orders:
            mes.set(work_order, status=status)
        return orders, mes

    def _two_desks(self):
        desks = self.env["mrp.production"]
        for _number in range(2):
            desk = self.env["mrp.production"].create({"product_id": self.desk.id, "product_qty": 1})
            desk.action_confirm()
            desks |= desk
        frames = self.env["mrp.production"]
        for desk in desks:
            frames |= desk._openmes_generated_productions()
        work_orders = (desks | frames).openmes_work_order_ids
        for number, work_order in enumerate(work_orders, 21):
            work_order.write({"state": "sent", "mes_id": number, "mes_status": "PENDING"})
        return desks, FakeMes(work_orders)

    # ── Who may cancel ───────────────────────────────────────────────────────

    def test_read_only_users_cannot_cancel(self):
        desk, frame, tube, mes = self._orders()
        user = self._user("stock.group_stock_user")
        self.assertTrue(desk.with_user(user).has_access("read"))
        for method in ("action_cancel", "action_merge"):
            with self.assertRaises(AccessError):
                self._run(mes, getattr(desk.with_user(user), method))
        self.assertFalse(mes.calls, "OpenMES is not even asked")
        self.assertNotEqual(desk.state, "cancel")

    def test_portal_customer_cannot_cancel_their_order(self):
        orders, mes = self._sale_lines()
        order = orders[0]
        portal = self._user("base.group_portal")
        order.partner_id = portal.partner_id
        record = order.with_user(portal).with_context(disable_cancel_warning=True)
        self.assertTrue(record.has_access("read"))
        with self.assertRaises(AccessError):
            self._run(mes, record.action_cancel)
        self.assertFalse(mes.calls)
        self.assertEqual(order.state, "sale")

    def test_the_confirmed_flag_is_not_accepted_from_a_user(self):
        orders, mes = self._sale_lines()
        salesman = self._user("sales_team.group_sale_manager")
        record = orders[0].with_user(salesman).with_context(openmes_cancel_confirmed=True)
        self._run(mes, record._action_cancel)
        self.assertIn(("hold", orders[0].openmes_work_order_ids.name), mes.calls)

    # ── Nothing irreversible before every check ──────────────────────────────

    def test_a_merge_odoo_refuses_does_not_touch_openmes(self):
        desk, frame, tube, mes = self._orders()
        for records in (desk, desk | frame):
            with self.assertRaises(UserError):
                self._run(mes, records.action_merge)
        self.assertFalse(mes.calls)

    def test_a_merge_failing_half_way_keeps_what_openmes_cancelled(self):
        desks, mes = self._two_desks()
        first, second = desks.openmes_work_order_ids.sorted("id")
        mes.down = {("cancel", second.name)}
        result = self._run(mes, desks.action_merge)
        self.assertEqual(result["params"]["type"], "danger")
        self.assertEqual(first.state, "cancelled")
        self.assertNotEqual(second.state, "cancelled")
        self.assertFalse(mes.orders[second.name]["held"])

    def test_several_sale_orders_are_all_held_before_any_is_cancelled(self):
        orders, mes = self._sale_lines()
        last = orders[1].openmes_work_order_ids.name
        mes.down = {("hold", last)}
        with self.assertRaises(UserError):
            self._run(mes, orders._action_cancel)
        self.assertNotIn("cancel", [action for action, _name in mes.calls])
        self.assertFalse(any(o["held"] for o in mes.orders.values()))

    def test_several_work_orders_are_all_held_before_any_is_cancelled(self):
        orders, mes = self._sale_lines("IN_PROGRESS")
        work_orders = orders.openmes_work_order_ids
        mes.orders[work_orders[1].name]["status"] = "DONE"
        with self.assertRaises(UserError):
            self._run(mes, work_orders.action_openmes_cancel_in_mes)
        self.assertNotIn("cancel", [action for action, _name in mes.calls])
        self.assertFalse(any(o["held"] for o in mes.orders.values()))

    def test_odoo_failing_after_openmes_confirmed_is_retried_and_reported(self):
        desk, frame, tube, mes = self._orders()
        target = type(self.env["mrp.production"])
        original = target._action_cancel

        def failing(records):
            if records == desk:
                raise UserError("Blocked by something else")
            return original(records)

        with patch.object(target, "_action_cancel", failing):
            self._run(mes, desk.action_cancel)
        self.assertEqual(desk.openmes_work_order_ids.state, "cancelled", "what OpenMES did is kept")
        self.assertTrue(desk.openmes_cancelling)
        self.assertIn("Blocked by something else", "".join(self.env["openmes.alert"]._open_problems()))
        self._advance(mes)
        self.assertEqual(desk.state, "cancel")
        self.assertNotIn("Blocked by something else", "".join(self.env["openmes.alert"]._open_problems()))

    def test_refusal_of_one_order_keeps_the_ones_already_cancelled(self):
        desks, mes = self._two_desks()
        first, second = desks.sorted("id")
        mes.set(second, status="IN_PROGRESS")
        self._run(mes, desks.sorted("id").action_cancel)
        mes.get(second)["requests"] = [{"id": 5, "status": "REJECTED"}]
        self._advance(mes)
        self.assertEqual(first.state, "cancel")
        self.assertNotEqual(second.state, "cancel")

    # ── Telling and cleaning up ──────────────────────────────────────────────

    def test_a_cancellation_that_keeps_failing_raises_an_alert(self):
        desk, frame, tube, mes = self._orders()
        mes.down = {"cancel"}
        self._run(mes, desk.action_cancel)
        self.assertIn(desk.name, "".join(self.env["openmes.alert"]._open_problems()))
        mes.down = set()
        self._advance(mes)
        self.assertNotIn(desk.name, "".join(self.env["openmes.alert"]._open_problems()))

    def test_old_sync_logs_are_deleted_but_the_latest_of_each_stays(self):
        Log = self.env["openmes.sync.log"]
        Log.search([]).unlink()
        old, latest_stock, recent = (
            Log.create({"operation": operation, "state": "success"}) for operation in ("stock", "stock", "lines")
        )
        newer_lines = Log.create({"operation": "lines", "state": "success"})
        self.env.cr.execute(
            "UPDATE openmes_sync_log SET create_date = %s WHERE id IN %s",
            (fields.Datetime.now() - timedelta(days=200), (old.id, latest_stock.id)),
        )
        Log.invalidate_model()
        Log._gc_openmes_sync_logs()
        self.assertEqual(Log.search([]), latest_stock | recent | newer_lines)
