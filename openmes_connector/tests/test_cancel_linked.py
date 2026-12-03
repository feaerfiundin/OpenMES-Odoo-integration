import requests

from odoo.tests import tagged

from .common import FakeResponse, OpenmesCase


def progress(status="PENDING", steps=("PENDING",), produced=0):
    return FakeResponse(200, {"data": {
        "status": status,
        "produced_qty": produced,
        "operations": [
            {"step_number": number, "name": f"Step {number}", "status": step}
            for number, step in enumerate(steps, 1)
        ],
    }})


@tagged("post_install", "-at_install")
class TestCancelLinkedProductions(OpenmesCase):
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
        cls.desk = product("Desk", "DESK", cls.frame)

    def _desk_order(self):
        """(desk MO, frame MO, tube MO)"""
        desk = self.env["mrp.production"].create({"product_id": self.desk.id, "product_qty": 2})
        desk.action_confirm()
        frame = desk._openmes_component_productions()
        tube = frame._openmes_component_productions()
        self.assertEqual((frame.product_id, tube.product_id), (self.frame, self.tube))
        return desk, frame, tube

    def _cancel(self, production, *responses):
        with self.mock_openmes(*responses) as calls:
            production.action_cancel()
        return calls

    def _todo(self, production):
        return str(production.activity_ids.mapped("note"))

    def _by_product(self, answers):
        """One mocked response per call, chosen by the order number asked."""
        def respond(method, url, **kwargs):
            self.assertEqual((method, kwargs["params"]["include"]), ("GET", "operations"))
            for production, response in answers.items():
                if url.endswith(production.openmes_work_order_ids.name):
                    return response
            raise AssertionError(url)
        return [respond] * len(answers)

    def test_not_started_orders_are_cancelled_at_every_level(self):
        desk, frame, tube = self._desk_order()
        (frame | tube).openmes_work_order_ids.write({"state": "sent", "mes_id": 5, "mes_status": "PENDING"})
        calls = self._cancel(desk, *self._by_product({frame: progress("ACCEPTED", ("READY",)), tube: progress()}))
        self.assertEqual(len(calls), 2)
        self.assertEqual((desk | frame | tube).mapped("state"), ["cancel"] * 3)
        self.assertTrue(all((frame | tube).openmes_work_order_ids.mapped("pending_cancel")))
        self.assertFalse(desk.activity_ids)
        self.assertFalse((frame | tube).activity_ids, "nothing left to do on the cancelled orders")
        self.assertIn("Step 1: Ready", str(desk.message_ids.mapped("body")))

    def test_a_started_order_and_what_it_needs_stay_open(self):
        desk, frame, tube = self._desk_order()
        self._cancel(desk, *self._by_product({
            frame: progress("IN_PROGRESS", ("DONE", "PENDING")),
            tube: progress(),
        }))
        self.assertEqual(desk.state, "cancel")
        self.assertNotIn("cancel", (frame | tube).mapped("state"))
        todo = self._todo(desk)
        self.assertIn(frame.name, todo)
        self.assertIn("production has started in OpenMES", todo)
        self.assertIn(f"also needed by {frame.name}", todo)

    def test_a_started_step_counts_even_if_the_order_status_does_not(self):
        desk, frame, tube = self._desk_order()
        self._cancel(desk, *self._by_product({frame: progress("ACCEPTED", ("IN_PROGRESS",)), tube: progress()}))
        self.assertNotEqual(frame.state, "cancel")

    def test_unreachable_openmes_cancels_only_the_requested_order(self):
        desk, frame, tube = self._desk_order()

        def down(*args, **kwargs):
            raise requests.ConnectionError("down")

        self._cancel(desk, down, down)
        self.assertEqual(desk.state, "cancel")
        self.assertNotIn("cancel", (frame | tube).mapped("state"))
        self.assertIn("could not be read", self._todo(desk))

    def test_order_never_sent_is_cancelled(self):
        desk, frame, tube = self._desk_order()
        missing = FakeResponse(404, {"message": "Not found"})
        self._cancel(desk, missing, missing)
        self.assertEqual((frame | tube).mapped("state"), ["cancel"] * 2)

    def test_order_shared_with_another_one_stays_open(self):
        desk, frame, tube = self._desk_order()
        other = self.env["mrp.production"].create({"product_id": self.desk.id, "product_qty": 1})
        other.move_raw_ids.write({"procure_method": "make_to_stock"})
        other.action_confirm()
        frame.move_finished_ids.write({"move_dest_ids": [(4, other.move_raw_ids.id)]})
        self._cancel(desk, progress(), progress())
        self.assertNotIn("cancel", (frame | tube).mapped("state"))
        self.assertIn(f"also needed by {other.name}", self._todo(desk))

    def test_completion_is_not_undone_by_an_event_of_the_same_second(self):
        desk, frame, tube = self._desk_order()
        work_order = tube.openmes_work_order_ids
        stamp = "2026-12-01T10:00:00+00:00"
        work_order.write({"state": "sent", "mes_id": 9, "mes_status": "IN_PROGRESS"})
        work_order._openmes_apply_status({"status": "DONE", "updated_at": stamp, "produced_qty": 2})
        work_order._openmes_apply_status({"status": "IN_PROGRESS", "updated_at": stamp, "produced_qty": 2})
        self.assertEqual(work_order.mes_status, "DONE")
        work_order._openmes_apply_status({"status": "IN_PROGRESS", "updated_at": "2026-12-01T10:00:01+00:00"})
        self.assertEqual(work_order.mes_status, "IN_PROGRESS", "a later reopening still applies")
