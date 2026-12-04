"""Cancelling in Odoo only what OpenMES has confirmed as cancelled.

The user's "Cancel" first holds the work orders in OpenMES, so nobody starts or
goes on with them, and only then asks OpenMES to cancel. An order that has not
started is cancelled at once; for one in production a manager decides, and until
then everything stays "being cancelled". Odoo cancels each document when OpenMES
says its work order is cancelled, never before.

Component orders (semi-finished products) generated for a cancelled order go
with it when nobody has started them and nothing else needs them.
"""

import logging
from urllib.parse import quote

from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from .openmes_client import CONCURRENCY_ERRORS, OpenmesApiError
from .openmes_work_order import MES_TERMINAL_STATUSES, in_user_lang
from .openmes_work_order_attention import TODO_ACTIVITY

_logger = logging.getLogger(__name__)

# Set when the cancellation goes through: OpenMES has confirmed it.
CONFIRMED = "openmes_cancel_confirmed"
STEP_NOT_STARTED = ("PENDING", "READY", "SKIPPED")


class OpenmesClient(models.AbstractModel):
    _inherit = "openmes.client"

    @api.model
    def _order_call(self, method, order_no, action="", payload=None, params=None):
        path = f"/work-orders/{quote(order_no, safe='')}"
        response = self._request(
            method,
            f"{path}/{action}" if action else path,
            payload=payload,
            params=dict(params or {}, by="order_no"),
        )
        data = response.get("data")
        return data if isinstance(data, dict) else {}

    @api.model
    def _get_work_order_progress(self, order_no):
        """State of a work order, of every production step and of its change requests."""
        return self._order_call("GET", order_no, params={"include": "operations"})

    @api.model
    def _hold_work_order(self, order_no, only_if_not_started=False, reason=None):
        """``result``: held, started (only with ``only_if_not_started``) or finished."""
        payload = {"only_if_not_started": only_if_not_started}
        if reason:
            payload["reason"] = reason[:1000]
        return self._order_call("POST", order_no, "hold", payload=payload)

    @api.model
    def _release_work_order(self, order_no):
        return self._order_call("POST", order_no, "release", payload={})


class MailActivity(models.Model):
    _inherit = "mail.activity"

    # To-dos asking for, or about, a cancellation that is still missing.
    openmes_until_cancelled = fields.Boolean(readonly=True, copy=False)

    def _openmes_close_cancelled(self):
        """Mark done the to-dos that the confirmed cancellation has answered."""
        root = self.env.ref("base.user_root")
        for activity in self.sudo().filtered("openmes_until_cancelled"):
            closing = activity.with_user(root).with_context(lang=activity.user_id.lang)
            closing.action_feedback(
                feedback=closing.env._("Closed automatically: OpenMES confirmed the cancellation."))


class OpenmesWorkOrder(models.Model):
    _inherit = "openmes.work.order"

    cancelling = fields.Boolean("Being Cancelled", readonly=True, copy=False, index=True)

    def _openmes_cancel_client(self):
        self.ensure_one()
        return self.env["openmes.client"].sudo().with_company(self.company_id or self.env.company)

    def _openmes_lock_for_cancel(self):
        """Reserve the rows before calling OpenMES: each call raises an event that
        updates them, and the cancellation must not be rolled back by it."""
        if len(self._openmes_try_lock()) < len(self):
            raise UserError(_("These OpenMES work orders are being updated right now: try again in a moment."))

    def _openmes_is_live(self):
        """Known to OpenMES and neither finished nor cancelled there."""
        self.ensure_one()
        return bool(self.mes_id) and self.state != "cancelled" and self.mes_status not in MES_TERMINAL_STATUSES

    def _openmes_mark_cancelled(self):
        vals = {"state": "cancelled", "cancelling": False, "pending_cancel": False,
                "mes_status": "CANCELLED", "last_error": False}
        for record in self:
            record.write(dict(vals, change_request_status="APPLIED")
                         if record.change_request_type == "CANCEL" else vals)

    def _openmes_send(self):
        # Sending would raise a change request on an order being cancelled.
        return super(OpenmesWorkOrder, self.filtered(lambda r: not r.cancelling))._openmes_send()

    def _openmes_request_update(self, vals):
        return super(OpenmesWorkOrder, self.filtered(lambda r: not r.cancelling))._openmes_request_update(vals)

    def write(self, vals):
        res = super().write(vals)
        if vals.get("state") == "cancelled":
            # A sale order's to-dos wait for all of its work orders.
            for sale in self.sudo().sale_order_id:
                if all(w.state == "cancelled" for w in sale.openmes_work_order_ids):
                    sale.activity_ids._openmes_close_cancelled()
        if {"mes_status", "change_request_status"} & set(vals) and any(self.mapped("cancelling")):
            self.env.ref("openmes_connector.ir_cron_openmes_send").sudo()._trigger()
        return res

    @api.model
    def _cron_openmes_send(self):
        super()._cron_openmes_send()
        self.env["openmes.cancellation"].sudo()._cron_advance()

    def action_openmes_cancel_in_mes(self):
        """Cancel a sale-line work order that was already in production."""
        self.check_access("write")
        orders = self.sudo().filtered(
            lambda w: w.source_type == "sale_line" and w._openmes_is_live() and not w.cancelling
        )
        orders._openmes_lock_for_cancel()
        Cancellation = self.env["openmes.cancellation"]
        held = orders.browse()
        try:
            for work_order in orders:
                if Cancellation._hold(work_order) != "held":
                    raise UserError(_("OpenMES has already finished work order %(order)s.", order=work_order.name))
                held |= work_order
        except OpenmesApiError as exc:
            Cancellation._release(held)
            raise UserError(_("Nothing was cancelled, because OpenMES could not be asked: %(error)s",
                              error=str(exc))) from exc
        except UserError:
            Cancellation._release(held)
            raise
        for work_order in held:
            Cancellation.sudo()._start(root_orders=work_order)
        return True


class OpenmesCancellation(models.Model):
    _name = "openmes.cancellation"
    _description = "Cancellation waiting for OpenMES"
    _order = "id desc"

    state = fields.Selection(
        [("waiting", "Waiting for OpenMES"), ("done", "Cancelled"), ("rejected", "Rejected"),
         ("releasing", "Releasing")],
        required=True, default="waiting", index=True,
    )
    company_id = fields.Many2one("res.company", required=True)
    user_id = fields.Many2one("res.users", "Requested by", required=True, default=lambda self: self.env.user)
    root_production_ids = fields.Many2many("mrp.production", "openmes_cancel_root_mo_rel")
    child_production_ids = fields.Many2many("mrp.production", "openmes_cancel_child_mo_rel")
    root_order_ids = fields.Many2many("openmes.work.order", "openmes_cancel_root_wo_rel")
    child_order_ids = fields.Many2many("openmes.work.order", "openmes_cancel_child_wo_rel")
    sale_order_id = fields.Many2one("sale.order", ondelete="cascade")
    last_error = fields.Text(readonly=True)

    # ── Holding ──────────────────────────────────────────────────────────────

    @api.model
    def _hold(self, work_order, only_if_not_started=False):
        """Hold one work order: ``held``, ``started``, ``cancelled``, ``finished``
        or ``unsent`` (OpenMES never got it). Raises OpenmesApiError."""
        try:
            data = work_order._openmes_cancel_client()._hold_work_order(
                work_order.name, only_if_not_started, _("Cancellation requested in Odoo.")
            )
        except OpenmesApiError as exc:
            if exc.status_code == 404 and not work_order.mes_id:
                return "unsent"
            raise
        result = data.get("result")
        order = data.get("work_order") or {}
        if order.get("id") and not work_order.mes_id:
            work_order.mes_id = int(order["id"])
        if result == "finished":
            return "cancelled" if order.get("status") in ("CANCELLED", "REJECTED") else "finished"
        if result not in ("held", "started"):
            raise OpenmesApiError(_("Unexpected answer from OpenMES."))
        return result

    @api.model
    def _release(self, work_orders):
        """Release holds; returns the work orders it could not release."""
        failed = work_orders.browse()
        for work_order in work_orders:
            try:
                work_order._openmes_cancel_client()._release_work_order(work_order.name)
            except OpenmesApiError as exc:
                work_order.last_error = str(exc)
                failed |= work_order
            else:
                work_order.write({"cancelling": False, "last_error": False})
        return failed

    @api.model
    def _release_later(self, work_orders):
        """Keep trying to release holds that could not be released now."""
        if not work_orders:
            return
        work_orders.sudo().write({"cancelling": True})
        self.sudo().create({
            "state": "releasing",
            "company_id": work_orders[0].company_id.id,
            "root_order_ids": [(6, 0, work_orders.ids)],
        })

    # ── Running a cancellation ───────────────────────────────────────────────

    @api.model
    def _start(self, root_productions=None, child_productions=None, root_orders=None, child_orders=None,
               sale_order=None):
        """Everything given is held already. Record it and ask OpenMES to cancel."""
        productions = self.env["mrp.production"]
        orders = self.env["openmes.work.order"]
        root_productions = root_productions or productions
        child_productions = child_productions or productions
        root_orders = root_orders or orders
        child_orders = child_orders or orders
        records = sale_order or root_productions or root_orders
        record = self.sudo().create({
            "company_id": records[0].company_id.id,
            "user_id": self.env.uid,
            "root_production_ids": [(6, 0, root_productions.ids)],
            "child_production_ids": [(6, 0, child_productions.ids)],
            "root_order_ids": [(6, 0, root_orders.ids)],
            "child_order_ids": [(6, 0, child_orders.ids)],
            "sale_order_id": sale_order.id if sale_order else False,
        })
        (root_orders | child_orders).sudo().write({"cancelling": True})
        (root_productions | child_productions).sudo().write({"openmes_cancelling": True})
        if sale_order:
            sale_order.sudo().openmes_cancelling = True
        record._advance()
        return record

    @api.model
    def _cron_advance(self):
        for record in self.search([("state", "in", ("waiting", "releasing"))]):
            try:
                with self.env.cr.savepoint():
                    record.with_company(record.company_id)._advance()
            except CONCURRENCY_ERRORS:
                raise
            except Exception:
                _logger.exception("OpenMES cancellation %s could not be advanced", record.id)
                self.env.invalidate_all()
                record.last_error = _("Unexpected error; see the server log.")

    def _advance(self):
        self.ensure_one()
        orders = self.root_order_ids | self.child_order_ids
        if len(orders._openmes_try_lock()) < len(orders):
            return  # being updated elsewhere: the next run takes it
        # An event may have cancelled a work order before this check, which then
        # skips it: it is not waiting for anything any more.
        orders.filtered(lambda w: w.state == "cancelled" and w.cancelling)._openmes_mark_cancelled()
        if self.state == "releasing":
            failed = self._release(self.root_order_ids | self.child_order_ids)
            if not failed:
                self.state = "rejected"
            self._record_problems(failed)
            return
        # Without a decision on the requested orders, nothing else is cancelled.
        confirmed = True
        for work_order in self.root_order_ids.filtered(lambda w: w.state != "cancelled"):
            outcome = self._ask_cancel(work_order)
            if outcome == "refused":
                return self._refuse(work_order)
            confirmed &= outcome == "cancelled"
        if not confirmed:
            self._record_problems(orders)
            return
        for work_order in self.child_order_ids.filtered(lambda w: w.state != "cancelled"):
            if self._ask_cancel(work_order) != "cancelled":
                confirmed = False
        problems = self._cancel_confirmed_documents()
        if confirmed and not problems:
            self.state = "done"
        self._record_problems(orders, problems)

    def _record_problems(self, work_orders, problems=()):
        """What keeps this cancellation from finishing, for the problem alerts.
        Waiting for a manager's decision is not a problem."""
        errors = ["%s: %s" % (w.name, w.last_error) for w in work_orders
                  if w.state != "cancelled" and w.last_error]
        self.last_error = "\n".join(list(problems) + errors) or False

    def _ask_cancel(self, work_order):
        """``cancelled``, ``waiting`` or ``refused``."""
        client = work_order._openmes_cancel_client()
        requested = work_order.change_request_type == "CANCEL" and work_order.change_request_status in (
            "DRAFT", "SUBMITTED", "APPROVED")
        try:
            if requested:
                data = client._get_work_order_progress(work_order.name)
                work_order.last_error = False
                if data.get("status") in ("CANCELLED", "REJECTED"):
                    work_order._openmes_mark_cancelled()
                    return "cancelled"
                request = next((r for r in data.get("change_requests") or []
                                if r.get("id") == work_order.change_request_id), {})
                if data.get("status") == "DONE" or request.get("status") in ("REJECTED", "CANCELLED"):
                    if request.get("status"):
                        work_order.change_request_status = request["status"]
                    return "refused"
                return "waiting"
            data = client._cancel_work_order(work_order.name, _("Cancelled in Odoo."))
        except OpenmesApiError as exc:
            if exc.status_code == 404 and not work_order.mes_id:
                work_order._openmes_mark_cancelled()
                return "cancelled"
            if exc.status_code == 409:
                try:
                    status = client._get_work_order_progress(work_order.name).get("status")
                except OpenmesApiError:
                    status = None
                if status in ("CANCELLED", "REJECTED"):
                    work_order._openmes_mark_cancelled()
                    return "cancelled"
                if status == "DONE":
                    return "refused"
            work_order.last_error = str(exc)
            return "waiting"
        if data.get("result") == "cancelled":
            work_order._openmes_mark_cancelled()
            return "cancelled"
        if data.get("result") == "change_requested":
            work_order.write({
                "change_request_id": int(data.get("change_request_id") or 0),
                "change_request_type": "CANCEL",
                "change_request_status": (data.get("change_request") or {}).get("status") or "SUBMITTED",
                "last_error": False,
            })
            work_order._post_on_source(_(
                "OpenMES work order %(order)s is in production: it is on hold until a manager "
                "decides on the cancellation.", order=work_order.name))
            return "waiting"
        work_order.last_error = _("Unexpected answer from OpenMES to the cancellation.")
        return "waiting"

    def _cancel_document(self, record):
        """Cancel a document OpenMES agreed to. Returns why it could not be done:
        OpenMES cannot be undone, so the attempt is repeated instead of raised."""
        try:
            with self.env.cr.savepoint():
                record.openmes_cancelling = False
                record.with_context(**{CONFIRMED: True})._action_cancel()
        except CONCURRENCY_ERRORS:
            raise
        except Exception as exc:
            self.env.invalidate_all()
            if isinstance(exc, UserError):
                reason = str(exc.args[0]) if exc.args else str(exc)
            else:
                _logger.exception("%s %s could not be cancelled after OpenMES", record._name, record.id)
                reason = _("Unexpected error; see the server log.")
            problem = _(
                "OpenMES cancelled, but Odoo could not cancel %(document)s: %(error)s",
                document=record.display_name, error=reason)
            if problem not in (self.last_error or ""):
                record.message_post(body=problem)
            return problem
        return False

    def _cancel_confirmed_documents(self, productions=None):
        """Cancel the documents whose work orders OpenMES has all cancelled.
        Returns the problems met."""
        children = self.child_production_ids
        before = children.activity_ids
        problems = []
        if productions is None:
            productions = self.root_production_ids | children
        for production in productions:
            if production.state in ("done", "cancel"):
                production.openmes_cancelling = False
                continue
            if any(w._openmes_is_live() or w.cancelling for w in production.openmes_work_order_ids):
                continue
            problem = self._cancel_document(production)
            if problem:
                problems.append(problem)
            else:
                production.message_post(body=_("Cancelled: OpenMES confirmed it."))
        # Odoo asks the owners of the component orders to react to the parent's
        # cancellation; nothing is left to do on those cancelled with it.
        children.invalidate_recordset(["activity_ids"])
        warning = self.env.ref("mail.mail_activity_data_warning")
        (children.filtered(lambda p: p.state == "cancel").activity_ids - before).filtered(
            lambda a: a.automated and a.activity_type_id == warning
        ).unlink()
        # Not repeated while a document that failed is being tried again.
        for work_order in self.root_order_ids.filtered(lambda w: w.state == "cancelled" and not problems):
            work_order._post_on_source(_("OpenMES work order %(order)s was cancelled.", order=work_order.name))
        sale = self.sale_order_id
        orders = self.root_order_ids | self.child_order_ids
        if sale and sale.openmes_cancelling and not orders.filtered(lambda w: w.state != "cancelled"):
            problem = self._cancel_document(sale)
            if problem:
                problems.append(problem)
        return problems

    def _refuse(self, work_order):
        """The requested cancellation was turned down: put everything back."""
        orders = self.root_order_ids | self.child_order_ids
        failed = self._release(orders.filtered(lambda w: w.state != "cancelled"))
        self.state = "releasing" if failed else "rejected"
        (self.root_production_ids | self.child_production_ids).openmes_cancelling = False
        if self.sale_order_id:
            self.sale_order_id.openmes_cancelling = False
        cancelled = orders.filtered(lambda w: w.state == "cancelled")
        if cancelled:
            self._cancel_confirmed_documents(self.root_production_ids)
        record = work_order.production_id or work_order._source_document()
        note = _(
            "OpenMES did not cancel work order %(order)s. Nothing was cancelled and the orders "
            "put on hold are released.", order=work_order.name)
        if cancelled:
            note = _(
                "OpenMES did not cancel work order %(order)s. Work orders %(cancelled)s were already "
                "cancelled; the others put on hold are released.",
                order=work_order.name, cancelled=", ".join(cancelled.mapped("name")))
        record.sudo().activity_schedule(
            TODO_ACTIVITY,
            user_id=self.user_id.id,
            openmes_until_cancelled=True,
            summary=_("Cancellation refused by OpenMES"),
            note=Markup("<p>%s</p>") % note,
        )

    # ── Checking the component orders ────────────────────────────────────────

    @api.model
    def _hold_idle(self, productions):
        """Check each MO and hold those nobody has started. Returns
        ``({mo id: (blocker, step details)}, {"held": …, "unsent": …})``."""
        report = {}
        orders = {key: self.env["openmes.work.order"].sudo() for key in ("held", "unsent")}
        try:
            for production in productions.sudo():
                blocker, details = False, []
                if production.state == "done":
                    blocker = _("already done")
                elif production.openmes_cancelling:
                    blocker = _("already being cancelled")
                elif (
                    production.state in ("progress", "to_close")
                    or production.qty_producing
                    or any(m.picked and m.quantity for m in production.move_raw_ids if m.state != "cancel")
                ):
                    blocker = _("production has started in Odoo")
                work_orders = production.openmes_work_order_ids.filtered(lambda w: w.state != "cancelled")
                if not work_orders:
                    details.append(_("not in OpenMES"))
                for work_order in work_orders:
                    if blocker:
                        details.append(self._describe(work_order))
                        continue
                    result = self._hold(work_order, only_if_not_started=True)
                    if result == "unsent":
                        orders["unsent"] |= work_order
                        details.append(_("%(order)s: not sent to OpenMES yet", order=work_order.name))
                        continue
                    if result == "held":
                        orders["held"] |= work_order
                    elif result == "cancelled":
                        work_order._openmes_mark_cancelled()
                    else:
                        blocker = _("production has started in OpenMES")
                    details.append(self._describe(work_order))
                report[production.id] = (blocker, details)
        except OpenmesApiError:
            # The caller cannot know what was held here: undo it before giving up.
            self._release(orders["held"])
            raise
        return report, orders

    @api.model
    def _describe(self, work_order):
        """One line on a work order and every one of its steps, from OpenMES."""
        data = work_order._openmes_cancel_client()._get_work_order_progress(work_order.name)
        statuses = dict(work_order._fields["mes_status"]._description_selection(in_user_lang(work_order).env))
        step_statuses = {
            "PENDING": _("Pending"), "READY": _("Ready"), "IN_PROGRESS": _("In progress"),
            "DONE": _("Done"), "SKIPPED": _("Skipped"),
        }
        operations = data.get("operations") or []
        if operations:
            phases = _(
                "steps completed %(done)s of %(total)s (%(steps)s)",
                done=sum(1 for step in operations if step.get("status") == "DONE"),
                total=len(operations),
                steps="; ".join(
                    "%s. %s: %s" % (step.get("step_number"), step.get("name"),
                                    step_statuses.get(step.get("status"), step.get("status")))
                    for step in operations),
            )
        else:
            phases = _("no production step opened yet")
        return _(
            "%(order)s: %(status)s, produced %(produced)s, %(phases)s",
            order=work_order.name,
            status=statuses.get(data.get("status"), data.get("status")),
            produced="%g" % float(data.get("produced_qty") or 0.0),
            phases=phases,
        )

    @api.model
    def _pick(self, leaving_roots, candidates, report, sale_order=None):
        """The MOs that go: idle, and everything they make was for orders that go."""
        idle = candidates.filtered(lambda p: p.id in report and not report[p.id][0])
        cancel = candidates.browse()
        while True:
            leaving = leaving_roots | cancel
            more = (idle - cancel).filtered(lambda p: not p._openmes_other_consumer(leaving, sale_order))
            if not more:
                break
            cancel |= more
        for production in idle - cancel:
            consumer = production._openmes_other_consumer(leaving_roots | cancel, sale_order)
            report[production.id] = (_("also needed by %(order)s", order=consumer), report[production.id][1])
        return cancel


class MrpProduction(models.Model):
    _inherit = "mrp.production"

    openmes_cancelling = fields.Boolean("Being Cancelled", readonly=True, copy=False, tracking=True)

    # ── Guards ───────────────────────────────────────────────────────────────

    def _openmes_live_orders(self):
        productions = self.sudo().filtered(
            lambda p: p.state not in ("done", "cancel") and p.company_id.openmes_enabled)
        return productions.openmes_work_order_ids.filtered(lambda w: w._openmes_is_live())

    def _openmes_check_not_cancelling(self):
        cancelling = self.filtered("openmes_cancelling")
        if cancelling:
            raise UserError(_(
                "%(orders)s: waiting for OpenMES to confirm the cancellation.",
                orders=", ".join(cancelling.mapped("name"))))

    def _action_cancel(self):
        if not (self.env.su and self.env.context.get(CONFIRMED)):
            live = self._openmes_live_orders()
            if live:
                raise UserError(_(
                    "OpenMES work orders %(orders)s are open: use Cancel on the manufacturing order, "
                    "which waits for OpenMES to confirm.", orders=", ".join(live.mapped("name"))))
        res = super()._action_cancel()
        self.sudo().filtered(lambda p: p.state == "cancel").activity_ids._openmes_close_cancelled()
        return res

    def button_mark_done(self):
        self._openmes_check_not_cancelling()
        return super().button_mark_done()

    def write(self, vals):
        if {"product_qty", "product_uom_id"} & set(vals):
            self._openmes_check_not_cancelling()
        return super().write(vals)

    def unlink(self):
        # Odoo cancels before deleting; a cancellation OpenMES has not confirmed
        # cannot be followed by a deletion.
        live = self._openmes_live_orders()
        if live:
            raise UserError(_(
                "Cancel these manufacturing orders and wait for OpenMES to confirm before deleting "
                "them: %(orders)s.", orders=", ".join(live.production_id.mapped("name"))))
        return super().unlink()

    def action_merge(self):
        live = self._openmes_live_orders()
        if not live:
            return super().action_merge()
        # OpenMES cannot be undone: everything that can refuse the merge comes first.
        self.check_access("write")
        self.check_access("create")
        self._pre_action_split_merge_hook(merge=True)
        Cancellation = self.env["openmes.cancellation"]
        live._openmes_lock_for_cancel()
        held = live.browse()
        try:
            for work_order in live:
                result = Cancellation._hold(work_order, only_if_not_started=True)
                if result != "held":
                    raise UserError(_(
                        "Not merged: production of %(order)s has started or finished in OpenMES.",
                        order=work_order.name))
                held |= work_order
        except OpenmesApiError as exc:
            Cancellation._release(held)
            raise UserError(_("Not merged: %(error)s", error=str(exc))) from exc
        except UserError:
            Cancellation._release(held)
            raise
        problem = False
        for work_order in held:
            if Cancellation._ask_cancel(work_order) != "cancelled":
                problem = _("Not merged: OpenMES did not confirm; try again.")
                break
        if not problem:
            try:
                with self.env.cr.savepoint():
                    return super().action_merge()
            except UserError as exc:
                self.env.invalidate_all()
                problem = _("Not merged: %(error)s", error=str(exc.args[0]) if exc.args else str(exc))
        cancelled = held.filtered(lambda w: w.state == "cancelled")
        Cancellation._release_later(Cancellation._release(held - cancelled))
        if not cancelled:
            raise UserError(problem)
        # Raising would make Odoo forget what OpenMES has already cancelled.
        problem += " " + _(
            "OpenMES had already cancelled work orders %(orders)s: send them again from the work "
            "order if still needed.", orders=", ".join(cancelled.mapped("name")))
        for production in self:
            production.message_post(body=problem)
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"message": problem, "type": "danger", "sticky": True},
        }

    # ── Cancelling ───────────────────────────────────────────────────────────

    def action_cancel(self):
        if any(production.state == "done" for production in self):
            return super().action_cancel()  # refused by Odoo
        managed = self.filtered(lambda p: p.state != "cancel" and p.company_id.sudo().openmes_enabled)
        res = True
        if self - managed:
            res = super(MrpProduction, self - managed).action_cancel()
        # Checked before anything: what follows works as superuser and calls OpenMES.
        managed.check_access("write")
        managed._openmes_check_not_cancelling()
        if managed:
            return managed._openmes_cancel() or res
        return res

    def _openmes_cancel(self):
        """Hold, then cancel what OpenMES confirms. Returns a notification when
        some of it has to wait."""
        Cancellation = self.env["openmes.cancellation"]
        children = self.sudo()._openmes_generated_productions().filtered(
            lambda p: p.state != "cancel") - self.sudo()
        held = self.env["openmes.work.order"].sudo()
        unsent = held
        root_orders = held
        (self | children).sudo().openmes_work_order_ids._openmes_lock_for_cancel()
        try:
            for work_order in self.sudo().openmes_work_order_ids.filtered(lambda w: w.state != "cancelled"):
                result = Cancellation._hold(work_order)
                if result == "finished":
                    raise UserError(_(
                        "Not cancelled: OpenMES has already finished work order %(order)s.",
                        order=work_order.name))
                if result == "unsent":
                    unsent |= work_order
                elif result == "cancelled":
                    work_order._openmes_mark_cancelled()
                else:
                    held |= work_order
                    root_orders |= work_order
            report, idle_orders = Cancellation._hold_idle(children)
            held |= idle_orders["held"]
            unsent |= idle_orders["unsent"]
            cancel = Cancellation._pick(self.sudo(), children, report)
            # Held only to be checked: their order stays.
            Cancellation._release(idle_orders["held"].filtered(lambda w: w.production_id not in cancel))
        except OpenmesApiError as exc:
            return self._openmes_give_up(held, exc)
        except UserError:
            Cancellation._release(held)
            raise
        unsent.filtered(lambda w: w.production_id in (self.sudo() | cancel)).write(
            {"state": "cancelled", "last_error": False})
        # Looked up now: cancelling unlinks the moves that lead to the components.
        linked = {parent.id: parent.sudo()._openmes_generated_productions().ids for parent in self}
        record = Cancellation._start(
            root_productions=self.sudo(),
            child_productions=cancel,
            root_orders=root_orders,
            child_orders=idle_orders["held"].filtered(lambda w: w.production_id in cancel),
        )
        for parent in self:
            ids = [i for i in children.ids if i in linked[parent.id]]
            if ids:
                parent._openmes_report_linked(ids, cancel, report)
        if record.state != "done":
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "message": _(
                        "Being cancelled: the orders are on hold in OpenMES and are cancelled in Odoo "
                        "when OpenMES confirms."),
                    "type": "warning",
                    "sticky": True,
                    "next": {"type": "ir.actions.client", "tag": "soft_reload"},
                },
            }
        return False

    def _openmes_give_up(self, held, exc):
        """OpenMES cannot be asked: cancel nothing."""
        failed = self.env["openmes.cancellation"]._release(held)
        if not failed:
            raise UserError(_("Nothing was cancelled, because OpenMES could not be asked: %(error)s",
                              error=str(exc))) from exc
        # Raising would forget which orders are still on hold: record them instead.
        self.env["openmes.cancellation"]._release_later(failed)
        message = _("Nothing was cancelled, because OpenMES could not be asked: %(error)s", error=str(exc))
        for production in self:
            production.message_post(body=message)
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"message": message, "type": "danger", "sticky": True},
        }

    # ── Component orders ─────────────────────────────────────────────────────

    def _openmes_component_productions(self):
        """The MOs producing what this one consumes (one level), also through the
        internal transfers of a multi-step warehouse."""
        self.ensure_one()
        return self._openmes_producing(self.move_raw_ids.move_orig_ids) - self

    def _openmes_producing(self, moves):
        """The MOs that produce what these moves carry."""
        found = self.browse()
        seen = self.env["stock.move"]
        while moves:
            seen |= moves
            found |= moves.production_id
            moves = moves.filtered(lambda m: not m.production_id).move_orig_ids - seen
        return found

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

    def _openmes_other_consumer(self, leaving, sale_order=None):
        """Name of an order outside ``leaving`` (and ``sale_order``) that needs
        what this MO makes."""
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
            elif sale_order and (move.sale_line_id.order_id == sale_order or move.group_id.sale_id == sale_order):
                continue
            elif move.move_dest_ids:
                moves |= move.move_dest_ids
            else:
                return move.picking_id.name or move.reference
        return False

    def _openmes_report_linked(self, ids, cancel, report):
        """Chatter note with every generated MO, and a to-do for those left open."""
        self.ensure_one()
        items, kept = [], []
        for production in self.env["mrp.production"].sudo().browse(ids):
            blocker, details = report.get(production.id, (False, []))
            label = "%s (%s, %g %s)" % (
                production.name, production.product_id.display_name, production.product_qty,
                in_user_lang(production.product_uom_id).name)
            if production in cancel:
                outcome = _("not started: cancelled with this order")
            else:
                blocker = blocker or _("also needed by another order")
                outcome = _("left as it is: %(reason)s", reason=blocker)
                if production.state != "done":
                    kept.append(Markup("<li><b>%s</b>: %s</li>") % (label, blocker))
            items.append(Markup("<li><b>%s</b>: %s%s</li>") % (
                label, outcome, Markup("").join(Markup("<br/>%s") % text for text in details)))
        self.message_post(body=Markup("<p>%s</p><ul>%s</ul>") % (
            _("Manufacturing orders generated by this one:"), Markup("").join(items)))
        if kept:
            self.activity_schedule(
                TODO_ACTIVITY,
                user_id=(self.user_id if self.user_id.active else self.env.user).id,
                summary=_("Generated manufacturing orders still open"),
                note=Markup("<p>%s</p><ul>%s</ul>") % (
                    _("These orders were not cancelled together with this one. "
                      "Check whether they are still needed."),
                    Markup("").join(kept)),
            )


class MrpWorkorder(models.Model):
    _inherit = "mrp.workorder"

    def button_start(self, *args, **kwargs):
        self.production_id._openmes_check_not_cancelling()
        return super().button_start(*args, **kwargs)


class SaleOrder(models.Model):
    _inherit = "sale.order"

    openmes_cancelling = fields.Boolean("Being Cancelled", readonly=True, copy=False, tracking=True)

    def _action_cancel(self):
        if self.env.su and self.env.context.get(CONFIRMED):
            return super()._action_cancel()
        if any(self.mapped("openmes_cancelling")):
            raise UserError(_("This order is already waiting for OpenMES to confirm its cancellation."))
        managed = self.filtered(lambda o: o.company_id.sudo().openmes_enabled)
        res = True
        if self - managed:
            res = super(SaleOrder, self - managed)._action_cancel()
        # Checked before anything: what follows works as superuser and calls OpenMES.
        managed.check_access("write")
        plans = []
        try:
            for order in managed:
                plans.append(order._openmes_prepare_sale_cancel())
        except UserError:
            for plan in plans:
                self.env["openmes.cancellation"]._release(plan["held"])
            raise
        for order, plan in zip(managed, plans):
            order._openmes_cancel_sale(plan)
        return res

    def _openmes_prepare_sale_cancel(self):
        """Check production and hold what has not started. Nothing is cancelled
        yet, so a failure leaves everything as it was."""
        self.ensure_one()
        Cancellation = self.env["openmes.cancellation"]
        order = self.sudo()
        line_orders = order.openmes_work_order_ids.filtered(lambda w: w.state != "cancelled")
        Production = self.env["mrp.production"].sudo()
        roots = (
            self.env["openmes.work.order"].sudo()
            .search([("origin_sale_order_id", "=", self.id)]).production_id
            | order.procurement_group_id.mrp_production_ids
            # Also the MOs OpenMES knows nothing about, found from the deliveries.
            | Production._openmes_producing(order.order_line.move_ids.move_orig_ids)
        )
        productions = (roots | roots._openmes_generated_productions()).filtered(
            lambda p: p.state not in ("cancel", "done"))
        held = self.env["openmes.work.order"].sudo()
        unsent, started = held, held
        (line_orders | productions.openmes_work_order_ids)._openmes_lock_for_cancel()
        try:
            for work_order in line_orders:
                result = Cancellation._hold(work_order, only_if_not_started=True)
                if result == "unsent":
                    unsent |= work_order
                elif result == "held":
                    held |= work_order
                elif result == "cancelled":
                    work_order._openmes_mark_cancelled()
                else:
                    started |= work_order
            report, idle = Cancellation._hold_idle(productions)
            held |= idle["held"]
            unsent |= idle["unsent"]
            cancel = Cancellation._pick(Production, productions, report, sale_order=self)
            Cancellation._release(idle["held"].filtered(lambda w: w.production_id not in cancel))
        except OpenmesApiError as exc:
            if not Cancellation._release(held):
                raise UserError(_(
                    "Nothing was cancelled, because OpenMES could not be asked: %(error)s",
                    error=str(exc))) from exc
            raise UserError(_(
                "Nothing was cancelled, because OpenMES could not be asked. Some work orders may still "
                "be on hold there: cancel again once OpenMES is reachable. %(error)s", error=str(exc))) from exc
        return {"held": held, "unsent": unsent, "started": started, "productions": productions,
                "report": report, "cancel": cancel}

    def _openmes_cancel_sale(self, plan):
        """Cancel what production has not started; tell about the rest."""
        self.ensure_one()
        Cancellation = self.env["openmes.cancellation"]
        order = self.sudo()
        held, unsent, cancel = plan["held"], plan["unsent"], plan["cancel"]
        going = held.filtered(lambda w: w.source_type == "sale_line" or w.production_id in cancel)
        unsent.filtered(lambda w: w.source_type == "sale_line" or w.production_id in cancel).write(
            {"state": "cancelled", "last_error": False})
        self._openmes_notify_started(plan["productions"] - cancel, plan["report"], plan["started"])
        # The sale order itself is cancelled once OpenMES confirmed all of these.
        Cancellation._start(child_productions=cancel, child_orders=going, sale_order=order)

    def _openmes_notify_started(self, productions, report, line_orders):
        """Production that goes on although the sale is cancelled needs a person."""
        for production in productions:
            blocker = report.get(production.id, (False, []))[0] or _("also needed by another order")
            user = production.user_id if production.user_id.active else self.env.user
            production.activity_schedule(
                TODO_ACTIVITY,
                user_id=user.id,
                openmes_until_cancelled=True,
                summary=_("Sale order cancelled: cancel this production?"),
                note=Markup("<p>%s</p>") % _(
                    "Sale order %(order)s was cancelled. This manufacturing order was not cancelled "
                    "(%(reason)s): cancel it if it is no longer needed.",
                    order=self.name, reason=blocker),
            )
            self.message_post(body=_(
                "Manufacturing order %(mo)s was not cancelled (%(reason)s): it needs to be cancelled "
                "by hand if no longer needed.", mo=production.name, reason=blocker))
        if line_orders:
            self.sudo().activity_schedule(
                TODO_ACTIVITY,
                user_id=(self.user_id if self.user_id.active else self.env.user).id,
                openmes_until_cancelled=True,
                summary=_("Production started: it needs to be cancelled"),
                note=Markup("<p>%s</p>") % _(
                    "OpenMES work orders %(orders)s are in production. Open each one and press "
                    "Cancel in OpenMES.", orders=", ".join(line_orders.mapped("name"))),
            )
