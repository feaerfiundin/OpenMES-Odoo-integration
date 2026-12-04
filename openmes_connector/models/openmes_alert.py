"""Problem alerts: a message in the "OpenMES" Discuss channel when the set of
open integration problems changes.

The connector records its problems where they happen — a stock document in
error, a work order that could not be sent, a webhook event that failed, a sync
run that failed (a stock snapshot held back by unbooked documents among them) —
but nothing draws anyone's attention to them. A blocked snapshot in particular
lets the two stocks drift apart until someone opens the sync log.

Every run lists the problems open now and compares the list with the one of the
previous run: only a change is posted (new problems, or "all resolved"), so a
problem that stays open is reported once, not every quarter of an hour.
"""

import hashlib
import json

from markupsafe import Markup, escape

from odoo import _, api, models

from .openmes_work_order import in_user_lang

FINGERPRINT_PARAM = "openmes_connector.alert_fingerprint"
MAX_LISTED = 30


class OpenmesAlert(models.AbstractModel):
    _name = "openmes.alert"
    _description = "OpenMES Problem Alerts"

    @api.model
    def _alert_channel(self):
        return self.env.ref("openmes_connector.channel_openmes_alerts", raise_if_not_found=False)

    @api.model
    def _alert_lang(self):
        admin = self.env.ref("base.user_admin", raise_if_not_found=False)
        return (admin and admin.lang) or self.env.lang or "en_US"

    @api.model
    def _open_problems(self):
        """One line per open problem, in a stable order."""
        problems = []
        sudo = self.sudo()

        for doc in sudo.env["openmes.stock.document"].search([("state", "=", "error")], order="id"):
            problems.append(_(
                "Stock document %(name)s (%(company)s): %(error)s",
                name=doc.name, company=doc.company_id.name, error=doc.error_message or "",
            ))

        for order in sudo.env["openmes.work.order"].search([("state", "=", "error")], order="id"):
            problems.append(_(
                "Work order %(name)s (%(company)s): %(error)s",
                name=order.name, company=order.company_id.name, error=order.last_error or "",
            ))

        for cancellation in sudo.env["openmes.cancellation"].search(
            [("state", "in", ("waiting", "releasing")), ("last_error", "!=", False)], order="id"
        ):
            documents = (
                cancellation.sale_order_id.mapped("name")
                + cancellation.root_production_ids.mapped("name")
                + cancellation.root_order_ids.mapped("name")
            )
            problems.append(_(
                "Cancellation of %(name)s (%(company)s): %(error)s",
                name=", ".join(documents), company=cancellation.company_id.name,
                error=cancellation.last_error,
            ))

        for event in sudo.env["openmes.webhook.event"].search([("state", "=", "error")], order="id"):
            problems.append(_(
                "Webhook event %(event)s %(order)s (%(company)s): %(error)s",
                event=event.event or "", order=event.order_no or "",
                company=event.company_id.name, error=event.last_error or "",
            ))

        # Only the latest run of each sync matters: a failure that a later run
        # fixed is not a problem any more.
        Log = sudo.env["openmes.sync.log"]
        self.env.cr.execute(
            "SELECT DISTINCT ON (company_id, operation) id FROM openmes_sync_log "
            "ORDER BY company_id, operation, id DESC"
        )
        latest = Log.browse([row[0] for row in self.env.cr.fetchall()])
        labels = dict(Log._fields["operation"]._description_selection(in_user_lang(Log).env))
        for log in latest.filtered(lambda l: l.state != "success").sorted("id"):
            problems.append(_(
                "Sync %(operation)s (%(company)s): %(message)s",
                operation=labels.get(log.operation, log.operation),
                company=log.company_id.name,
                message=log.message or _("%s error(s)", log.error_count),
            ))
        return problems

    @api.model
    def _ensure_admins_are_members(self, channel):
        admins = self.env.ref("base.group_system").sudo().users.filtered(lambda u: u.active and not u.share)
        missing = admins.partner_id - channel.channel_member_ids.partner_id
        if missing:
            channel.sudo().add_members(partner_ids=missing.ids, post_joined_message=False)

    @api.model
    def _cron_report_problems(self):
        """Post the open problems to the OpenMES channel when they changed."""
        channel = self._alert_channel()
        if not channel:
            return
        self = self.with_context(lang=self._alert_lang())
        problems = self._open_problems()
        fingerprint = hashlib.sha256(json.dumps(problems).encode()).hexdigest() if problems else ""

        params = self.env["ir.config_parameter"].sudo()
        previous = params.get_param(FINGERPRINT_PARAM, "")
        if fingerprint == previous:
            return
        params.set_param(FINGERPRINT_PARAM, fingerprint)

        if problems:
            items = Markup("").join(Markup("<li>%s</li>") % escape(p) for p in problems[:MAX_LISTED])
            more = (
                Markup("<p>%s</p>") % _("… and %s more.", len(problems) - MAX_LISTED)
                if len(problems) > MAX_LISTED else Markup("")
            )
            body = (
                Markup("<p><b>%s</b></p><ul>%s</ul>%s<p>%s</p>")
                % (
                    _("OpenMES integration: %s open problem(s).", len(problems)),
                    items,
                    more,
                    _("Details under Sales > OpenMES (Stock Documents, Work Orders, Sync Log)."),
                )
            )
        elif previous:
            body = Markup("<p>%s</p>") % _("OpenMES integration: all problems are resolved.")
        else:
            return

        self._ensure_admins_are_members(channel)
        channel.sudo().message_post(
            body=body,
            author_id=self.env.ref("base.partner_root").id,
            message_type="comment",
            subtype_xmlid="mail.mt_comment",
        )
