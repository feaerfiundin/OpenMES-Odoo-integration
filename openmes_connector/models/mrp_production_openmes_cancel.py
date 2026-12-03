"""Cancelling a manufacturing order also cancels the orders it generated.

Odoo leaves the manufacturing orders made for the components (semi-finished
products) open. Here they are looked up before the cancellation, OpenMES is
asked about each of them and of each of their steps, and only the ones nobody
has started, and nothing else needs, are cancelled. The others are listed in a
to-do on the cancelled order.
"""

from urllib.parse import quote

from markupsafe import Markup

from odoo import _, api, models

from .openmes_client import OpenmesApiError
from .openmes_work_order_attention import TODO_ACTIVITY

# Work order and batch step statuses meaning nobody has worked on it yet.
NOT_STARTED_STATUSES = ("PENDING", "ACCEPTED", "CANCELLED")
NOT_STARTED_STEP_STATUSES = ("PENDING", "READY")


class OpenmesClient(models.AbstractModel):
    _inherit = "openmes.client"

    @api.model
    def _get_work_order_progress(self, order_no):
        """``data`` of ``GET /work-orders/{order_no}`` with the status of every
        production step (``operations``)."""
        response = self._request(
            "GET",
            f"/work-orders/{quote(order_no, safe='')}",
            params={"by": "order_no", "include": "operations"},
        )
        data = response.get("data")
        return data if isinstance(data, dict) else {}


class MrpProduction(models.Model):
    _inherit = "mrp.production"

    def action_cancel(self):
        # Only the user's cancellation: merging and splitting MOs also go through
        # _action_cancel, and their component orders are still needed there.
        if any(production.state == "done" for production in self):
            return super().action_cancel()  # refused by Odoo
        parents = self.filtered(lambda p: p.state != "cancel" and p.company_id.sudo().openmes_enabled)
        # Before cancelling: Odoo unlinks the moves that lead to the other orders.
        plan = parents._openmes_plan_linked_cancellation()
        generated = self.browse([entry[0] for entry in plan["entries"]] if plan else []).sudo()
        before = generated.activity_ids
        res = super().action_cancel()
        parents._openmes_apply_linked_cancellation(plan)
        # Odoo asks the cancelled orders' owners to react to the cancellation of
        # the parent; there is nothing left to do on those that went with it.
        generated.invalidate_recordset(["activity_ids"])
        warning = self.env.ref("mail.mail_activity_data_warning")
        (generated.filtered(lambda p: p.state == "cancel").activity_ids - before).filtered(
            lambda a: a.automated and a.activity_type_id == warning
        ).unlink()
        return res

    # ── Finding the orders ───────────────────────────────────────────────────

    def _openmes_component_productions(self):
        """The MOs producing what this one consumes (one level), also through the
        internal transfers of a multi-step warehouse."""
        self.ensure_one()
        found = self.browse()
        seen = self.env["stock.move"]
        moves = self.move_raw_ids.move_orig_ids
        while moves:
            seen |= moves
            found |= moves.production_id
            moves = moves.filtered(lambda m: not m.production_id).move_orig_ids - seen
        return found - self

    def _openmes_generated_productions(self):
        """Every MO generated for these ones, level by level."""
        found = self.browse()
        level = self
        while level:
            children = self.browse()
            for production in level:
                children |= production._openmes_component_productions()
            level = children - found - self
            found |= level
        return found

    def _openmes_other_consumer(self, leaving):
        """Name of an order outside ``leaving`` that needs what this MO makes."""
        self.ensure_one()
        seen = self.env["stock.move"]
        moves = self.move_finished_ids.filtered(lambda m: m.product_id == self.product_id).move_dest_ids
        while moves:
            move, moves = moves[0], moves[1:]
            if move in seen or move.state == "cancel":
                continue
            seen |= move
            consumer = move.raw_material_production_id
            if consumer:
                if consumer not in leaving and consumer.state != "cancel":
                    return consumer.name
            elif move.move_dest_ids:
                moves |= move.move_dest_ids
            else:
                return move.picking_id.name or move.reference
        return False

    # ── Asking how far they are ──────────────────────────────────────────────

    def _openmes_progress(self):
        """``(blocker, details)``: why this MO must be left open (False when
        nobody started it), and what OpenMES says about it and its steps."""
        self.ensure_one()
        production = self.sudo()
        blocker = False
        details = []
        started_in_odoo = (
            production.state in ("progress", "to_close")
            or production.qty_producing
            or any(m.picked and m.quantity for m in production.move_raw_ids if m.state != "cancel")
        )
        if started_in_odoo:
            blocker = _("production has started in Odoo")

        work_orders = production.openmes_work_order_ids.filtered(lambda w: w.state != "cancelled")
        if not work_orders:
            return blocker, [_("not in OpenMES")]

        client = self.env["openmes.client"].sudo().with_company(production.company_id)
        statuses = dict(work_orders._fields["mes_status"]._description_selection(self.env))
        step_statuses = {
            "PENDING": _("Pending"),
            "READY": _("Ready"),
            "IN_PROGRESS": _("In progress"),
            "DONE": _("Done"),
            "SKIPPED": _("Skipped"),
        }
        for work_order in work_orders:
            try:
                data = client._get_work_order_progress(work_order.name)
            except OpenmesApiError as exc:
                if exc.status_code == 404 and not work_order.mes_id:
                    details.append(_("%(order)s: not sent to OpenMES yet", order=work_order.name))
                    continue
                details.append(_("%(order)s: %(error)s", order=work_order.name, error=str(exc)))
                blocker = blocker or _("its state in OpenMES could not be read")
                continue
            status = data.get("status")
            operations = data.get("operations")
            if not status or not isinstance(operations, list):
                details.append(_("%(order)s: incomplete answer from OpenMES", order=work_order.name))
                blocker = blocker or _("its state in OpenMES could not be read")
                continue
            steps = [
                _(
                    "%(number)s. %(name)s: %(status)s",
                    number=step.get("step_number"),
                    name=step.get("name"),
                    status=step_statuses.get(step.get("status"), step.get("status")),
                )
                for step in operations
            ]
            if steps:
                phases = _(
                    "steps completed %(done)s of %(total)s (%(steps)s)",
                    done=sum(1 for step in operations if step.get("status") == "DONE"),
                    total=len(operations),
                    steps="; ".join(steps),
                )
            else:
                phases = _("no production step opened yet")
            details.append(
                _(
                    "%(order)s: %(status)s, produced %(produced)s, %(phases)s",
                    order=work_order.name,
                    status=statuses.get(status, status),
                    produced="%g" % float(data.get("produced_qty") or 0.0),
                    phases=phases,
                )
            )
            if (
                status not in NOT_STARTED_STATUSES
                or float(data.get("produced_qty") or 0.0) > 0
                or any(step.get("status") not in NOT_STARTED_STEP_STATUSES for step in operations)
            ):
                blocker = _("production has started in OpenMES")
        return blocker, details

    # ── Cancelling them ──────────────────────────────────────────────────────

    def _openmes_plan_linked_cancellation(self):
        """What to do with the MOs generated for these ones. Changes nothing."""
        generated = self.sudo()._openmes_generated_productions() - self.sudo()
        generated = generated.filtered(lambda p: p.state != "cancel")
        if not generated:
            return None
        finished = generated.filtered(lambda p: p.state == "done")
        progress = {p.id: p._openmes_progress() for p in generated - finished}
        idle = generated.browse([pid for pid, (blocker, _details) in progress.items() if not blocker])
        # An order goes only if everything it makes was for orders that go too.
        cancel = generated.browse()
        while True:
            leaving = self.sudo() | cancel
            more = (idle - cancel).filtered(lambda p: not p._openmes_other_consumer(leaving))
            if not more:
                break
            cancel |= more
        leaving = self.sudo() | cancel
        entries = []
        for production in generated:
            blocker, details = progress.get(production.id, (False, []))
            if production in finished:
                blocker = _("already done")
            elif production not in cancel and not blocker:
                blocker = _("also needed by %(order)s", order=production._openmes_other_consumer(leaving))
            entries.append((production.id, blocker, details))
        parents = {parent.id: parent.sudo()._openmes_generated_productions().ids for parent in self}
        return {"entries": entries, "cancel": cancel.ids, "parents": parents}

    def _openmes_apply_linked_cancellation(self, plan):
        if not plan:
            return
        Production = self.env["mrp.production"]
        # With the user's own rights, like the cancellation they asked for.
        cancel = Production.browse(plan["cancel"]).exists().filtered(lambda p: p.state not in ("done", "cancel"))
        if cancel:
            cancel._action_cancel()
        for production in cancel:
            production.message_post(
                body=_(
                    "Cancelled together with %(order)s: not started yet.",
                    order=", ".join(self.mapped("name")),
                )
            )
        for parent in self:
            ids = set(plan["parents"].get(parent.id, []))
            entries = [entry for entry in plan["entries"] if entry[0] in ids]
            if entries:
                parent._openmes_report_linked(entries)

    def _openmes_report_linked(self, entries):
        """Chatter note with every generated MO, and a to-do for the open ones."""
        self.ensure_one()
        items, kept = [], []
        for production_id, blocker, details in entries:
            production = self.env["mrp.production"].sudo().browse(production_id)
            label = "%s (%s, %g %s)" % (
                production.name,
                production.product_id.display_name,
                production.product_qty,
                production.product_uom_id.name,
            )
            if not blocker:
                outcome = _("cancelled, not started")
            else:
                outcome = _("left as it is: %(reason)s", reason=blocker)
                if production.state != "done":
                    kept.append(Markup("<li><b>%s</b>: %s</li>") % (label, blocker))
            items.append(
                Markup("<li><b>%s</b>: %s%s</li>")
                % (label, outcome, Markup("").join(Markup("<br/>%s") % text for text in details))
            )
        self.message_post(
            body=Markup("<p>%s</p><ul>%s</ul>")
            % (_("Manufacturing orders generated by this one:"), Markup("").join(items))
        )
        if kept:
            self.activity_schedule(
                TODO_ACTIVITY,
                user_id=(self.user_id if self.user_id.active else self.env.user).id,
                summary=_("Generated manufacturing orders still open"),
                note=Markup("<p>%s</p><ul>%s</ul>")
                % (
                    _("These orders were not cancelled together with this one. Check whether they are still needed."),
                    Markup("").join(kept),
                ),
            )
