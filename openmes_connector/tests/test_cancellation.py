from unittest.mock import patch

import requests

from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import REQUEST_PATH, FakeMes, OpenmesCase


class CancellationCase(OpenmesCase):
    """Three manufacturing levels and the helpers to drive a fake OpenMES."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._configure(order_source="manufacturing_orders")
        warehouse = cls.env["stock.warehouse"].search([("company_id", "=", cls.env.company.id)], limit=1)
        mto = cls.env.ref("stock.route_warehouse0_mto")
        mto.active = True
        routes = mto | warehouse.manufacture_pull_id.route_id

        def product(name, code, component, **vals):
            record = cls.env["product.product"].create(
                {"name": name, "default_code": code, "is_storable": True, "openmes_manufacture": True, **vals}
            )
            cls.env["mrp.bom"].create({
                "product_tmpl_id": record.product_tmpl_id.id,
                "product_qty": 1,
                "bom_line_ids": [(0, 0, {"product_id": component.id, "product_qty": 1})],
            })
            return record

        # Desk <- frame <- tube: three manufacturing levels.
        cls.tube = product("Tube", "TUBE", cls.flour, route_ids=[(6, 0, routes.ids)])
        cls.frame = product("Frame", "FRAME", cls.tube, route_ids=[(6, 0, routes.ids)])
        cls.desk = product("Desk", "DESK", cls.frame, route_ids=[(6, 0, routes.ids)])

    def _orders(self):
        """(desk MO, frame MO, tube MO) known to a fake OpenMES."""
        desk = self.env["mrp.production"].create({"product_id": self.desk.id, "product_qty": 2})
        desk.action_confirm()
        return self._family(desk)

    def _family(self, desk):
        frame = desk._openmes_component_productions()
        tube = frame._openmes_component_productions()
        records = desk | frame | tube
        for number, work_order in enumerate(records.openmes_work_order_ids, 1):
            work_order.write({"state": "sent", "mes_id": number, "mes_status": "PENDING"})
        return desk, frame, tube, FakeMes(records.openmes_work_order_ids)

    def _run(self, mes, method):
        with patch(REQUEST_PATH, side_effect=mes):
            return method()

    def _advance(self, mes):
        self._run(mes, self.env["openmes.cancellation"]._cron_advance)


@tagged("post_install", "-at_install")
class TestCancellation(CancellationCase):
    def test_idle_orders_are_cancelled_once_openmes_confirms(self):
        desk, frame, tube, mes = self._orders()
        self._run(mes, desk.action_cancel)
        self.assertEqual((desk | frame | tube).mapped("state"), ["cancel"] * 3)
        self.assertFalse(any((desk | frame | tube).mapped("openmes_cancelling")))
        self.assertEqual({o["status"] for o in mes.orders.values()}, {"CANCELLED"})
        self.assertIn("1. Step 1: Pending", str(desk.message_ids.mapped("body")))
        self.assertFalse((frame | tube).activity_ids, "nothing left to do on the cancelled orders")

    def test_running_order_waits_and_idle_components_are_held(self):
        desk, frame, tube, mes = self._orders()
        mes.set(desk, status="IN_PROGRESS", steps=["IN_PROGRESS"])
        self._run(mes, desk.action_cancel)
        self.assertNotIn("cancel", (desk | frame | tube).mapped("state"))
        self.assertTrue(all((desk | frame | tube).mapped("openmes_cancelling")))
        self.assertTrue(all(o["held"] for o in mes.orders.values()))
        self.assertEqual(mes.get(frame)["status"], "PENDING", "components wait for the decision")
        with self.assertRaises(UserError):
            desk.button_mark_done()
        with self.assertRaises(UserError):
            desk.action_cancel()

        # The manager approves and applies.
        mes.get(desk).update(status="CANCELLED", held=False)
        self._advance(mes)
        self.assertEqual((desk | frame | tube).mapped("state"), ["cancel"] * 3)
        self.assertEqual({o["status"] for o in mes.orders.values()}, {"CANCELLED"})

    def test_rejection_releases_everything(self):
        desk, frame, tube, mes = self._orders()
        mes.set(desk, status="IN_PROGRESS")
        self._run(mes, desk.action_cancel)
        mes.get(desk)["requests"] = [{"id": 5, "status": "REJECTED"}]
        self._advance(mes)
        self.assertNotIn("cancel", (desk | frame | tube).mapped("state"))
        self.assertFalse(any((desk | frame | tube).mapped("openmes_cancelling")))
        self.assertFalse(any(o["held"] for o in mes.orders.values()))
        self.assertIn("Nothing was cancelled", str(desk.activity_ids.mapped("note")))

    def test_started_component_and_what_it_needs_stay_open(self):
        desk, frame, tube, mes = self._orders()
        mes.set(frame, status="ACCEPTED", steps=["DONE", "PENDING"])
        self._run(mes, desk.action_cancel)
        self.assertEqual(desk.state, "cancel")
        self.assertNotIn("cancel", (frame | tube).mapped("state"))
        self.assertFalse(mes.get(frame)["held"])
        self.assertFalse(mes.get(tube)["held"], "held to be checked, then released")
        todo = str(desk.activity_ids.mapped("note"))
        self.assertIn("production has started in OpenMES", todo)
        self.assertIn(f"also needed by {frame.name}", todo)

    def test_unreachable_openmes_cancels_nothing(self):
        desk, frame, tube, mes = self._orders()
        mes.down = {"hold"}
        with self.assertRaises(UserError):
            self._run(mes, desk.action_cancel)

    def test_failure_on_a_component_releases_the_holds(self):
        desk, frame, tube, mes = self._orders()
        mes.down = {"show"}
        with self.assertRaises(UserError):
            self._run(mes, desk.action_cancel)
        self.assertFalse(any(o["held"] for o in mes.orders.values()))

    def test_lost_confirmation_is_asked_again(self):
        desk, frame, tube, mes = self._orders()
        mes.down = {"cancel"}
        self._run(mes, desk.action_cancel)
        self.assertNotIn("cancel", (desk | frame | tube).mapped("state"))
        self.assertTrue(desk.openmes_cancelling)
        mes.down = set()
        self._advance(mes)
        self.assertEqual((desk | frame | tube).mapped("state"), ["cancel"] * 3)

    def test_other_paths_cannot_cancel_open_orders(self):
        desk = self._orders()[0]
        with self.assertRaises(UserError):
            desk._action_cancel()
        with self.assertRaises(UserError):
            desk.unlink()

    def _sale(self):
        order = self._create_order([(self.desk, 1, {})])
        order.order_line.product_id.route_ids |= self.env.ref("stock.route_warehouse0_mto")
        order.action_confirm()
        desk = self.env["mrp.production"].search([("product_id", "=", self.desk.id)], limit=1, order="id desc")
        return (order, *self._family(desk))

    def test_sale_cancellation_cancels_idle_production(self):
        order, desk, frame, tube, mes = self._sale()
        self._run(mes, order._action_cancel)
        self.assertEqual(order.state, "cancel")
        self.assertEqual((desk | frame | tube).mapped("state"), ["cancel"] * 3)

    def test_sale_cancellation_reaches_production_not_in_openmes(self):
        self.env["openmes.work.order"].search([]).unlink()
        self.desk.openmes_manufacture = False
        order = self._create_order([(self.desk, 1, {})])
        order.order_line.product_id.route_ids |= self.env.ref("stock.route_warehouse0_mto")
        self.frame.openmes_manufacture = self.tube.openmes_manufacture = False
        order.action_confirm()
        desk = self.env["mrp.production"].search([("product_id", "=", self.desk.id)], limit=1, order="id desc")
        self.assertFalse(desk.openmes_work_order_ids)
        order._action_cancel()
        self.assertEqual(desk.state, "cancel")

    def test_sale_cancellation_reports_started_production(self):
        order, desk, frame, tube, mes = self._sale()
        mes.set(desk, status="IN_PROGRESS")
        self._run(mes, order._action_cancel)
        self.assertEqual(order.state, "cancel")
        self.assertNotIn("cancel", (desk | frame | tube).mapped("state"))
        self.assertIn(order.name, str(desk.activity_ids.mapped("note")))
        self.assertFalse(any(o["held"] for o in mes.orders.values()))

        # Somebody cancels it: the to-do closes once OpenMES confirms, not before.
        self._run(mes, desk.action_cancel)
        self.assertIn(order.name, str(desk.activity_ids.mapped("note")))
        mes.get(desk).update(status="CANCELLED", held=False)
        self._advance(mes)
        self.assertEqual(desk.state, "cancel")
        self.assertFalse(desk.activity_ids.filtered("openmes_until_cancelled"))
        self.assertIn("Closed automatically", str(desk.message_ids.mapped("body")))

    def test_sale_waits_for_a_confirmation_that_did_not_arrive(self):
        order, desk, frame, tube, mes = self._sale()
        mes.down = {"cancel"}
        self._run(mes, order._action_cancel)
        self.assertEqual(order.state, "sale")
        self.assertTrue(order.openmes_cancelling)
        mes.down = set()
        self._advance(mes)
        self.assertEqual(order.state, "cancel")
        self.assertEqual((desk | frame | tube).mapped("state"), ["cancel"] * 3)

    def test_sale_line_order_in_production_is_notified_then_requested(self):
        self._configure(order_source="sale_lines")
        order = self._create_order([(self.bread, 3, {})])
        order.action_confirm()
        work_order = order.openmes_work_order_ids
        work_order.write({"state": "sent", "mes_id": 3, "mes_status": "IN_PROGRESS"})
        mes = FakeMes(work_order)
        mes.set(work_order, status="IN_PROGRESS")
        self._run(mes, order._action_cancel)
        self.assertEqual(order.state, "cancel")
        self.assertIn(work_order.name, str(order.activity_ids.mapped("note")))
        self.assertFalse(work_order.cancelling)
        self._run(mes, work_order.action_openmes_cancel_in_mes)
        self.assertTrue(work_order.cancelling)
        self.assertNotEqual(work_order.state, "cancelled")
        mes.orders[work_order.name]["requests"] = [{"id": 5, "status": "REJECTED"}]
        self._advance(mes)
        self.assertEqual(len(order.activity_ids.filtered("openmes_until_cancelled")), 2,
                         "needs cancelling, and refused: both stay")
        self._run(mes, work_order.action_openmes_cancel_in_mes)
        mes.orders[work_order.name].update(status="CANCELLED")
        self._advance(mes)
        self.assertEqual(work_order.state, "cancelled")
        self.assertFalse(order.activity_ids.filtered("openmes_until_cancelled"))

    def test_sale_todo_waits_for_every_work_order(self):
        self._configure(order_source="sale_lines")
        order = self._create_order([(self.bread, 3, {}), (self.bread, 4, {})])
        order.action_confirm()
        first, second = order.openmes_work_order_ids
        for number, work_order in enumerate(first | second, 3):
            work_order.write({"state": "sent", "mes_id": number, "mes_status": "IN_PROGRESS"})
        mes = FakeMes(first | second)
        mes.set(first, status="IN_PROGRESS")
        mes.set(second, status="IN_PROGRESS")
        self._run(mes, order._action_cancel)
        first._openmes_apply_status({"status": "CANCELLED"})
        self.assertTrue(order.activity_ids.filtered("openmes_until_cancelled"))
        second._openmes_apply_status({"status": "CANCELLED"})
        self.assertFalse(order.activity_ids.filtered("openmes_until_cancelled"))

    def test_event_arriving_before_the_check_clears_being_cancelled(self):
        self._configure(order_source="sale_lines")
        order = self._create_order([(self.bread, 3, {})])
        order.action_confirm()
        work_order = order.openmes_work_order_ids
        work_order.write({"state": "sent", "mes_id": 3, "mes_status": "IN_PROGRESS"})
        mes = FakeMes(work_order)
        mes.set(work_order, status="IN_PROGRESS")
        self._run(mes, work_order.action_openmes_cancel_in_mes)
        mes.orders[work_order.name].update(status="CANCELLED")
        work_order._openmes_apply_status({"status": "CANCELLED"})
        self.assertEqual(work_order.state, "cancelled")
        self._advance(mes)
        self.assertFalse(work_order.cancelling)
        self.assertEqual(work_order.change_request_status, "APPLIED")

    def test_completion_is_not_undone_by_an_event_of_the_same_second(self):
        work_order = self._orders()[2].openmes_work_order_ids
        stamp = "2026-12-01T10:00:00+00:00"
        work_order.write({"mes_status": "IN_PROGRESS"})
        work_order._openmes_apply_status({"status": "DONE", "updated_at": stamp, "produced_qty": 2})
        work_order._openmes_apply_status({"status": "IN_PROGRESS", "updated_at": stamp, "produced_qty": 2})
        self.assertEqual(work_order.mes_status, "DONE")
        work_order._openmes_apply_status({"status": "IN_PROGRESS", "updated_at": "2026-12-01T10:00:01+00:00"})
        self.assertEqual(work_order.mes_status, "IN_PROGRESS", "a later reopening still applies")
