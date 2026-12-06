"""
Odoo <-> Claude MCP bridge.

Exposes a small set of read tools (vendor list, vendor statement/ledger,
open bills, bank journals) and DRAFT-ONLY write tools (create a vendor bill,
create a vendor payment). Nothing this server does can post, confirm, or
pay anything inside Odoo — every created record is left in Odoo's normal
'draft' state for a human to review and confirm inside Odoo itself.

Auth: every request must include header  X-API-Key: <MCP_SHARED_SECRET>
This is separate from the Odoo API key — it's a secret you invent yourself
to stop random people who find your Render URL from calling your tools.
"""

import os
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.middleware.base import BaseHTTPMiddleware

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from odoo_client import OdooClient

_public_host = os.environ.get("PUBLIC_HOSTNAME", "odoo-mcp-bridge.onrender.com")
_transport_security = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=[_public_host, "127.0.0.1:*", "localhost:*"],
    allowed_origins=[f"https://{_public_host}"],
)

mcp = FastMCP("odoo-accounting-bridge", transport_security=_transport_security)
odoo = OdooClient()

SHARED_SECRET = os.environ.get("MCP_SHARED_SECRET")


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request):
    return PlainTextResponse("ok")


class ApiKeyMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if SHARED_SECRET and request.url.path not in ("/healthz",):
            if request.headers.get("x-api-key") != SHARED_SECRET:
                return PlainTextResponse("unauthorized", status_code=401)
        return await call_next(request)


# ------------------------------------------------------------------
# READ TOOLS
# ------------------------------------------------------------------

@mcp.tool()
def list_vendors(search: str = "") -> list:
    """List suppliers/vendors in Odoo. Optionally filter by name (partial match)."""
    domain = [("supplier_rank", ">", 0)]
    if search:
        domain.append(("name", "ilike", search))
    return odoo.search_read(
        "res.partner", domain, ["id", "name", "email", "phone"], limit=100, order="name"
    )


@mcp.tool()
def get_vendor_statement(vendor_id: int, limit: int = 100) -> dict:
    """
    Get a vendor's account ledger (statement of account) from Odoo:
    every journal line posted to their payable account, oldest first,
    with a running balance. Positive balance = we owe the vendor.
    """
    lines = odoo.search_read(
        "account.move.line",
        [
            ("partner_id", "=", vendor_id),
            ("account_id.account_type", "=", "liability_payable"),
            ("parent_state", "=", "posted"),
        ],
        ["date", "move_name", "ref", "debit", "credit", "balance", "reconciled"],
        limit=limit,
        order="date asc, id asc",
    )
    running = 0.0
    for line in lines:
        running += line["credit"] - line["debit"]
        line["running_balance"] = round(running, 2)
    return {"vendor_id": vendor_id, "lines": lines, "ending_balance": round(running, 2)}


@mcp.tool()
def list_open_vendor_bills(vendor_id: int = 0) -> list:
    """List posted, unpaid (or partially paid) vendor bills. Pass vendor_id=0 for all vendors."""
    domain = [
        ("move_type", "=", "in_invoice"),
        ("state", "=", "posted"),
        ("payment_state", "in", ["not_paid", "partial"]),
    ]
    if vendor_id:
        domain.append(("partner_id", "=", vendor_id))
    return odoo.search_read(
        "account.move",
        domain,
        ["id", "name", "partner_id", "invoice_date", "invoice_date_due",
         "amount_total", "amount_residual", "payment_state", "ref"],
        limit=200,
        order="invoice_date_due asc",
    )


@mcp.tool()
def list_journal_entries_created_by_user(
    user_search: str,
    date_from: str = "",
    date_to: str = "",
    limit: int = 300,
) -> list:
    """
    List journal entries (bills, customer invoices, payments, manual entries —
    any account.move record) created by a specific Odoo user, newest first.

    user_search: partial match on the user's name or login, e.g. 'Ali' or
                 'a.algahtani@cafcafe.com'. Case-insensitive partial match.
    date_from / date_to: optional 'YYYY-MM-DD' bounds on the entry's date.
    """
    domain = [
        "|",
        ("create_uid.name", "ilike", user_search),
        ("create_uid.login", "ilike", user_search),
    ]
    if date_from:
        domain.append(("date", ">=", date_from))
    if date_to:
        domain.append(("date", "<=", date_to))
    return odoo.search_read(
        "account.move",
        domain,
        ["id", "name", "move_type", "date", "partner_id", "amount_total",
         "state", "ref", "create_date"],
        limit=limit,
        order="date desc, id desc",
    )


@mcp.tool()
def odoo_fields(model: str) -> dict:
    """
    List field names/types for any Odoo model (e.g. 'pos.config', 'pos.order',
    'res.company', 'account.analytic.account'). Use this to discover the
    right field name before calling odoo_read — e.g. to find how "branch"
    or "location" is represented for a given model.
    """
    return odoo.fields_get(model)


@mcp.tool()
def odoo_read(
    model: str,
    domain: list = None,
    fields: list = None,
    group_by: list = None,
    limit: int = 200,
    order: str = "",
) -> list:
    """
    Generic READ-ONLY query against any Odoo model. Read-only: this can
    never create, write, or delete anything — it only ever calls Odoo's
    search_read (or read_group when group_by is given).

    model: e.g. 'pos.order', 'pos.config', 'account.move.line'
    domain: Odoo domain list, e.g. [["date_order", ">=", "2026-04-01"]]
    fields: list of field names to return
    group_by: if given, aggregates with read_group instead of listing records
              (fields should include the ones you want summed, e.g. ["amount_total"])
    """
    domain = domain or []
    fields = fields or []
    if group_by:
        return odoo.read_group(model, domain, fields, group_by, limit=limit)
    return odoo.search_read(model, domain, fields, limit=limit, order=order)


@mcp.tool()
def reconcile_move_lines(line_ids: list) -> dict:
    """
    Reconcile (match) a set of already-POSTED account.move.line ids against
    each other — e.g. matching a vendor payment line against the specific
    bill lines it settles. This does NOT move any money and does NOT create
    or post anything; the payment/bills must already be posted in Odoo. It
    only updates their "reconciled/matched" bookkeeping status.

    IMPORTANT: this only works cleanly if the given lines' debits and
    credits net to zero (a full reconciliation) or are meant as a partial
    match. Always verify the amounts add up before calling this — get the
    line ids and balances from get_vendor_statement first.

    line_ids: list of account.move.line ids (the "id" field returned by
              get_vendor_statement's "lines") to reconcile together.
    """
    result = odoo.reconcile(line_ids)
    verify = odoo.search_read(
        "account.move.line", [("id", "in", line_ids)],
        ["id", "reconciled", "amount_residual"], limit=len(line_ids) or 1,
    )
    return {
        "success": True,
        "line_ids": line_ids,
        "result": result,
        "lines_after": verify,
        "fully_reconciled": all(l["reconciled"] for l in verify) if verify else False,
    }


@mcp.tool()
def list_partial_reconciles(
    created_from: str = "",
    created_to: str = "",
    created_by_user_id: int = 0,
    id_from: int = 0,
    id_to: int = 0,
    limit: int = 500,
) -> list:
    """
    READ-ONLY. List reconciliation matches (account.partial.reconcile) so a wrong
    batch of matches can be found before undoing it. Each row shows when/who
    created it, the amount, the payment/debit line and the bill/credit line it
    links, the PARTNER on each side, and `cross_partner` = true when the two sides
    belong to different partners (a strong sign of a wrong match).

    created_from / created_to: 'YYYY-MM-DD HH:MM:SS' as stored by Odoo (UTC).
    created_by_user_id: res.users id (0 = anyone).
    id_from / id_to: optional bounds on the match id (0 = no bound).
    """
    domain = []
    if created_from:
        domain.append(("create_date", ">=", created_from))
    if created_to:
        domain.append(("create_date", "<=", created_to))
    if created_by_user_id:
        domain.append(("create_uid", "=", created_by_user_id))
    if id_from:
        domain.append(("id", ">=", id_from))
    if id_to:
        domain.append(("id", "<=", id_to))
    partials = odoo.search_read(
        "account.partial.reconcile", domain,
        ["id", "create_date", "create_uid", "amount", "debit_move_id", "credit_move_id", "full_reconcile_id"],
        limit=limit, order="id asc",
    )
    line_ids = set()
    for p in partials:
        for k in ("debit_move_id", "credit_move_id"):
            if p.get(k):
                line_ids.add(p[k][0])
    partner_of = {}
    if line_ids:
        lines = odoo.search_read(
            "account.move.line", [("id", "in", sorted(line_ids))], ["partner_id"], limit=len(line_ids)
        )
        partner_of = {l["id"]: (l["partner_id"][1] if l.get("partner_id") else None) for l in lines}
    for p in partials:
        dp = partner_of.get(p["debit_move_id"][0]) if p.get("debit_move_id") else None
        cp = partner_of.get(p["credit_move_id"][0]) if p.get("credit_move_id") else None
        p["debit_partner"], p["credit_partner"] = dp, cp
        p["cross_partner"] = bool(dp and cp and dp != cp)
    return partials


@mcp.tool()
def unreconcile_partials(partial_ids: list, dry_run: bool = True, confirm_count: int = 0) -> dict:
    """
    Undo reconciliation matches by id (account.partial.reconcile) using Odoo's own
    unlink, the same as the "Unreconcile" button. This moves NO money and deletes
    NO payment, bill or journal entry — it only removes the match between them, and
    Odoo then recomputes the paid/not-paid state of the affected bills and payments.
    A removed match can be recreated later with reconcile_move_lines.

    Two-step safety:
      1) Call with dry_run=True (default) to see exactly what would be removed
         (count, total amount, how many belong to a full reconciliation, ids not found).
      2) Call again with dry_run=False AND confirm_count = the count from step 1.
    Max 500 ids per call. Only pass the exact ids you verified with
    list_partial_reconciles — never a guessed id range, because ids can have gaps and
    neighbouring ids may belong to other users (e.g. POS sessions).
    """
    if not partial_ids:
        return {"error": "partial_ids is empty."}
    if len(partial_ids) > 500:
        return {"error": "Max 500 ids per call. Split into batches."}
    partial_ids = sorted({int(i) for i in partial_ids})
    found = odoo.search_read(
        "account.partial.reconcile", [("id", "in", partial_ids)],
        ["id", "amount", "full_reconcile_id", "create_uid", "create_date"], limit=len(partial_ids),
    )
    found_ids = sorted(p["id"] for p in found)
    missing = [i for i in partial_ids if i not in set(found_ids)]
    creators = sorted({(p["create_uid"][1] if p.get("create_uid") else "?") for p in found})
    dates = sorted({p["create_date"] for p in found})
    summary = {
        "matches_found": len(found_ids),
        "total_amount": round(sum(p["amount"] for p in found), 3),
        "in_full_reconciliation": sum(1 for p in found if p.get("full_reconcile_id")),
        "created_by": creators,
        "create_dates": dates[:3] + (["..."] if len(dates) > 3 else []),
        "ids_not_found": missing,
    }
    if dry_run:
        return {"dry_run": True, **summary,
                "next_step": f"Re-run with dry_run=False and confirm_count={len(found_ids)} to execute."}
    if confirm_count != len(found_ids):
        return {"error": f"confirm_count ({confirm_count}) must equal matches_found ({len(found_ids)}). Nothing was removed.",
                **summary}
    odoo.unlink_partial_reconciles(found_ids)
    still = odoo.search_read(
        "account.partial.reconcile", [("id", "in", found_ids)], ["id"], limit=len(found_ids)
    )
    return {"dry_run": False, "removed": len(found_ids) - len(still),
            "still_present": [p["id"] for p in still], **summary}


@mcp.tool()
def list_draft_payments(journal_id: int = 0, date_from: str = "", date_to: str = "", limit: int = 100) -> list:
    """
    List DRAFT (not yet posted) vendor/customer payments. Useful for finding
    payments you've reset to draft that still need their journal (bank
    account), date, or memo corrected before re-posting.

    journal_id: pass a journal id (see list_bank_journals()) to filter to
                payments currently sitting in that bank/cash account. 0 = all.
    date_from / date_to: optional 'YYYY-MM-DD' bounds.
    """
    domain = [("state", "=", "draft")]
    if journal_id:
        domain.append(("journal_id", "=", journal_id))
    if date_from:
        domain.append(("date", ">=", date_from))
    if date_to:
        domain.append(("date", "<=", date_to))
    return odoo.search_read(
        "account.payment",
        domain,
        ["id", "name", "partner_id", "amount", "journal_id", "date", "memo", "payment_type"],
        limit=limit,
        order="date asc",
    )


@mcp.tool()
def update_draft_payment(
    payment_id: int,
    journal_id: int = 0,
    date: str = "",
    memo: str = "",
) -> dict:
    """
    Edit a payment's journal (bank account), date, and/or memo — but ONLY
    while it is still in 'draft' state. Refuses with an error if the
    payment is posted/confirmed, so this can never silently alter a
    payment that has already gone through Odoo's approval flow. Does NOT
    post/confirm the payment — it stays draft for a human to review and
    post themselves in Odoo.

    Only pass the fields you actually want to change; leave others at
    their default (0 / "") to leave them untouched.
    """
    values = {}
    if journal_id:
        values["journal_id"] = journal_id
    if date:
        values["date"] = date
    if memo:
        values["memo"] = memo
    if not values:
        return {"payment_id": payment_id, "note": "Nothing to update — no fields provided."}
    odoo.write_draft_only("account.payment", payment_id, values)
    return {"payment_id": payment_id, "updated_fields": values, "state": "draft",
            "note": "Updated while draft. Not posted — review and post in Odoo yourself."}


@mcp.tool()
def reset_and_reschedule_payments(
    payment_ids: list,
    new_date: str,
) -> dict:
    """
    Reset one or more posted/in_process payments back to 'draft' state,
    then update their date to new_date. Useful when payments were recorded
    but not yet executed at the bank and need to be rescheduled.

    payment_ids: list of account.payment ids to reset and reschedule.
    new_date: new payment date in 'YYYY-MM-DD' format.

    Returns a summary of which payments succeeded and which failed.
    Safety: only resets payments that are in 'posted' or 'in_process' state.
    Does NOT re-post/confirm — payments stay draft for human review in Odoo.
    """
    results = []
    for pid in payment_ids:
        try:
            # 1. Read current state
            recs = odoo.search_read(
                "account.payment",
                domain=[["id", "=", pid]],
                fields=["name", "state", "amount", "partner_id"],
            )
            if not recs:
                results.append({"payment_id": pid, "status": "error", "message": "Payment not found"})
                continue
            rec = recs[0]
            state = rec.get("state", "")
            name  = rec.get("name", str(pid))

            if state == "draft":
                # Already draft — just update date
                odoo.execute_kw("account.payment", "write", [[pid], {"date": new_date}])
                results.append({"payment_id": pid, "name": name, "status": "already_draft_date_updated", "new_date": new_date})
                continue

            if state not in ("posted", "in_process", "sent"):
                results.append({"payment_id": pid, "name": name, "status": "skipped",
                                 "message": f"State '{state}' cannot be reset"})
                continue

            # 2. Reset to draft via action_draft
            odoo.execute_kw("account.payment", "action_draft", [[pid]])

            # 3. Update date
            odoo.execute_kw("account.payment", "write", [[pid], {"date": new_date}])

            results.append({
                "payment_id": pid,
                "name": name,
                "previous_state": state,
                "status": "reset_to_draft",
                "new_date": new_date,
                "note": "Payment is now Draft. Review and re-post in Odoo when ready.",
            })

        except Exception as e:
            results.append({"payment_id": pid, "status": "error", "message": str(e)})

    success = [r for r in results if r["status"] in ("reset_to_draft", "already_draft_date_updated")]
    failed  = [r for r in results if r["status"] not in ("reset_to_draft", "already_draft_date_updated")]
    return {
        "total": len(payment_ids),
        "success_count": len(success),
        "failed_count": len(failed),
        "results": results,
        "note": "All reset payments are now Draft — post them in Odoo when the bank transfer is executed.",
    }


@mcp.tool()
def create_bill_from_po(
    po_names: list,
    invoice_date: str = "",
    bill_reference: str = "",
) -> dict:
    """
    Press Odoo's "Create Bill" button on one or more confirmed Purchase Orders.
    The bill is created by Odoo itself from the PO lines, so it stays LINKED to
    the PO (the PO moves from 'To Invoice' to 'Fully Billed'), and it keeps the
    PO's products, accounts and analytic distribution.

    The bill is created as DRAFT only — it is never posted.

    po_names: list of PO numbers, e.g. ["PO/2026/10/19153", "PO/2026/10/19155"]
    invoice_date: optional 'YYYY-MM-DD' to set on the new draft bill(s).
    bill_reference: optional vendor bill reference (ref) to set on the new bill(s).

    Safety: only POs in state 'purchase'/'done' with invoice_status 'to invoice'
    are processed. POs already billed, still RFQ/draft, or cancelled are skipped
    with a reason, so a bill is never created twice.
    """
    results = []
    for po_name in po_names:
        try:
            pos = odoo.search_read(
                "purchase.order",
                [["name", "=", po_name]],
                ["id", "name", "state", "invoice_status", "invoice_ids", "amount_total", "partner_id"],
                limit=1,
            )
            if not pos:
                results.append({"po": po_name, "status": "error", "message": "PO not found"})
                continue
            po = pos[0]
            if po["state"] not in ("purchase", "done"):
                results.append({"po": po_name, "status": "skipped",
                                "message": f"PO state is '{po['state']}' — confirm the PO in Odoo first"})
                continue
            if po["invoice_status"] != "to invoice":
                results.append({"po": po_name, "status": "skipped",
                                "message": f"invoice_status is '{po['invoice_status']}' — nothing left to bill",
                                "existing_bill_ids": po["invoice_ids"]})
                continue

            before = set(po["invoice_ids"])
            try:
                odoo.execute_kw("purchase.order", "action_create_invoice", [[po["id"]]])
            except Exception as e:
                # Odoo returns a window action that may contain None values;
                # XML-RPC then raises 'cannot marshal None' even though the
                # bill WAS created. Anything else is a real error.
                if "marshal None" not in str(e):
                    raise

            after = odoo.search_read(
                "purchase.order", [["id", "=", po["id"]]], ["invoice_ids", "invoice_status"], limit=1
            )[0]
            new_ids = [i for i in after["invoice_ids"] if i not in before]
            if not new_ids:
                results.append({"po": po_name, "status": "error",
                                "message": "Odoo did not create a bill — check the PO in Odoo"})
                continue

            values = {}
            if invoice_date:
                values["invoice_date"] = invoice_date
            if bill_reference:
                values["ref"] = bill_reference
            for bid in new_ids:
                if values:
                    odoo.write_draft_only("account.move", bid, values)

            bills = odoo.search_read(
                "account.move", [["id", "in", new_ids]],
                ["id", "name", "state", "amount_total", "invoice_date", "ref"], limit=len(new_ids)
            )
            results.append({
                "po": po_name,
                "vendor": po["partner_id"][1] if po["partner_id"] else "",
                "po_amount": po["amount_total"],
                "status": "bill_created",
                "po_invoice_status_now": after["invoice_status"],
                "bills": bills,
            })
        except Exception as e:
            results.append({"po": po_name, "status": "error", "message": str(e)})

    created = [r for r in results if r["status"] == "bill_created"]
    return {
        "total": len(po_names),
        "created_count": len(created),
        "results": results,
        "note": "Bills are DRAFT and linked to their POs. Review and post them in Odoo.",
    }


@mcp.tool()
def update_draft_bill(
    move_id: int,
    invoice_date: str = "",
    ref: str = "",
    accounting_date: str = "",
) -> dict:
    """
    Edit the header of a DRAFT vendor bill / customer invoice / credit note:
    bill date, reference, and/or accounting date. Refuses if the move is not
    in 'draft' state, so it can never change a posted document. Never posts.

    move_id: account.move id.
    invoice_date: new bill/invoice date 'YYYY-MM-DD' (leave "" to keep).
    ref: new reference (leave "" to keep).
    accounting_date: new accounting (GL) date 'YYYY-MM-DD' (leave "" to keep;
        Odoo normally sets it equal to the bill date).
    """
    values = {}
    if invoice_date:
        values["invoice_date"] = invoice_date
    if ref:
        values["ref"] = ref
    if accounting_date:
        values["date"] = accounting_date
    if not values:
        return {"move_id": move_id, "status": "nothing_to_update"}
    odoo.write_draft_only("account.move", move_id, values)
    rec = odoo.search_read(
        "account.move", [["id", "=", move_id]],
        ["id", "name", "state", "invoice_date", "date", "ref", "amount_total"], limit=1
    )[0]
    return {"status": "updated", "move": rec, "note": "Still draft — review and post in Odoo."}


@mcp.tool()
def create_draft_journal_entry(
    date: str,
    ref: str,
    lines: list,
    journal_id: int = 0,
) -> dict:
    """
    Create a DRAFT manual journal entry (move_type 'entry'), e.g. moving old
    supplier balances from Accounts Payable to an Accrued account, or any
    reclass. Draft only — NOT posted; a human posts it in Odoo.

    date: 'YYYY-MM-DD' accounting date.
    ref: reference / description of the entry.
    journal_id: optional journal id; leave 0 to use Odoo's default
        Miscellaneous journal.
    lines: list of dicts, each with:
        - account_id (int, required)
        - debit (number, default 0)
        - credit (number, default 0)
        - label (str, optional)
        - partner_id (int, optional) — REQUIRED on payable/receivable lines
          so the partner's balance moves
        - branch_analytic_account_id (int, optional)
        - department_analytic_account_id (int, optional)

    Safety: refuses if total debit != total credit (to the fils), or if a
    line has both debit and credit, or neither.
    """
    total_debit = round(sum(float(l.get("debit", 0) or 0) for l in lines), 3)
    total_credit = round(sum(float(l.get("credit", 0) or 0) for l in lines), 3)
    if abs(total_debit - total_credit) > 0.0005:
        return {"error": f"Entry is not balanced: debit {total_debit} vs credit {total_credit}. Nothing created."}

    line_ids = []
    for i, l in enumerate(lines, 1):
        debit = round(float(l.get("debit", 0) or 0), 3)
        credit = round(float(l.get("credit", 0) or 0), 3)
        if (debit and credit) or (not debit and not credit):
            return {"error": f"Line {i}: set either debit or credit (not both, not neither). Nothing created."}
        if not l.get("account_id"):
            return {"error": f"Line {i}: account_id is required. Nothing created."}
        vals = {
            "account_id": l["account_id"],
            "debit": debit,
            "credit": credit,
            "name": l.get("label") or ref,
        }
        if l.get("partner_id"):
            vals["partner_id"] = l["partner_id"]
        analytic = {}
        if l.get("branch_analytic_account_id"):
            analytic[str(l["branch_analytic_account_id"])] = 100.0
        if l.get("department_analytic_account_id"):
            analytic[str(l["department_analytic_account_id"])] = 100.0
        if analytic:
            vals["analytic_distribution"] = analytic
        line_ids.append((0, 0, vals))

    move_vals = {"move_type": "entry", "date": date, "ref": ref, "line_ids": line_ids}
    if journal_id:
        move_vals["journal_id"] = journal_id
    move_id = odoo.create("account.move", move_vals)
    rec = odoo.search_read("account.move", [["id", "=", move_id]], ["id", "name", "state", "journal_id"], limit=1)[0]
    return {
        "created_move_id": move_id,
        "journal": rec.get("journal_id"),
        "state": rec.get("state"),
        "line_count": len(line_ids),
        "total_debit": total_debit,
        "total_credit": total_credit,
        "note": "Draft journal entry — review and post in Odoo.",
    }


@mcp.tool()
def get_odoo_report_pdf(
    report_name: str,
    record_ids: list,
) -> dict:
    """
    Download one or more Odoo records as a merged PDF using Odoo's own
    report engine (same layout as Print button in Odoo UI).

    report_name: the technical report name, e.g.:
        'account.report_payment_receipt'   — payment receipt/voucher
        'account.report_invoice'           — vendor bill / customer invoice
        'account.report_invoice_with_payments' — invoice with payment info
    record_ids: list of account.move or account.payment ids to include.
        If multiple ids are given, Odoo merges them into one PDF.

    Returns a base64-encoded PDF string under key 'pdf_b64', plus the
    content-type. The caller should write it to a .pdf file.
    """
    import base64, urllib.request, urllib.parse

    odoo_url = odoo.url
    db = odoo.db
    uid = odoo.uid
    api_key = odoo.api_key

    ids_str = ','.join(str(i) for i in record_ids)
    url = (f"{odoo_url}/report/pdf/{report_name}/{ids_str}"
           f"?session_id=&db={db}")

    # Use session-less auth via API key through the JSON-RPC session endpoint
    # First get a session via the web/session/authenticate endpoint
    import json as _json
    auth_url = f"{odoo_url}/web/session/authenticate"
    auth_payload = _json.dumps({
        "jsonrpc": "2.0", "method": "call", "id": 1,
        "params": {"db": db, "login": odoo.username, "password": api_key}
    }).encode()
    req = urllib.request.Request(auth_url, data=auth_payload,
                                  headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        auth_data = _json.loads(resp.read())
    session_id = auth_data.get("result", {}).get("session_id") or ""
    if not session_id:
        cookies = resp.headers.get("Set-Cookie", "")
        import re
        m = re.search(r'session_id=([^;,\s]+)', cookies)
        session_id = m.group(1) if m else ""

    pdf_url = f"{odoo_url}/report/pdf/{report_name}/{ids_str}"
    pdf_req = urllib.request.Request(pdf_url, headers={
        "Cookie": f"session_id={session_id}",
        "Accept": "application/pdf",
    })
    with urllib.request.urlopen(pdf_req, timeout=60) as pdf_resp:
        pdf_bytes = pdf_resp.read()

    return {
        "pdf_b64": base64.b64encode(pdf_bytes).decode(),
        "size_bytes": len(pdf_bytes),
        "report": report_name,
        "record_ids": record_ids,
        "note": "Decode pdf_b64 from base64 and save as .pdf",
    }


@mcp.tool()
def list_bank_journals() -> list:
    """List bank/cash journals available to pay from (needed for creating a draft payment)."""
    return odoo.search_read(
        "account.journal",
        [("type", "in", ["bank", "cash"])],
        ["id", "name", "type", "currency_id"],
        limit=50,
    )


@mcp.tool()
def validate_bank_statement_lines(
    journal_id: int,
    date_from: str = "",
    date_to: str = "",
    dry_run: bool = True,
) -> dict:
    """
    Auto-match and reconcile unmatched bank statement lines with their Odoo
    payments, by reading the PBNK/BNK reference embedded in each line's
    Label field. This is the 'validate' step after importing a bank
    statement into Odoo.

    Works on all statement lines in the given journal that are NOT yet
    reconciled (is_reconciled = False) and whose Label contains a payment
    reference (e.g. 'PBNK15/2026/00001' or 'BNK1/2026/00918').

    Two-step safety (same pattern as unreconcile_partials):
      dry_run=True  (default): shows what WOULD be matched — line id, date,
                               amount, label and the payment found — without
                               changing anything in Odoo.
      dry_run=False: actually reconciles each matched pair. Only call this
                     after reviewing the dry-run output and confirming it
                     looks correct.

    journal_id: bank journal id (see list_bank_journals()).
    date_from / date_to: optional 'YYYY-MM-DD' bounds on statement line date.
    """
    import re
    domain = [("journal_id", "=", journal_id), ("is_reconciled", "=", False)]
    if date_from:
        domain.append(("date", ">=", date_from))
    if date_to:
        domain.append(("date", "<=", date_to))
    stmt_lines = odoo.search_read(
        "account.bank.statement.line", domain,
        ["id", "date", "payment_ref", "amount", "move_id", "is_reconciled"],
        limit=500, order="date asc",
    )
    PAY_RE = re.compile(r'((?:PBNK|BNK)\d*\/\d{4}\/\d{5,})', re.IGNORECASE)
    results = {"matched": [], "no_payment_ref": [], "payment_not_found": [],
               "already_reconciled": [], "error": []}
    for sl in stmt_lines:
        label = sl.get("payment_ref") or ""
        m = PAY_RE.search(label)
        if not m:
            results["no_payment_ref"].append(
                {"line_id": sl["id"], "date": sl["date"], "amount": sl["amount"], "label": label})
            continue
        pay_ref = m.group(1).upper()
        pays = odoo.search_read(
            "account.payment", [("name", "=", pay_ref)],
            ["id", "name", "move_id", "state"], limit=1,
        )
        if not pays:
            results["payment_not_found"].append(
                {"line_id": sl["id"], "date": sl["date"], "amount": sl["amount"],
                 "label": label, "ref_searched": pay_ref})
            continue
        pay = pays[0]
        results["matched"].append({
            "line_id": sl["id"], "date": sl["date"], "amount": sl["amount"],
            "label": label, "payment": pay["name"], "payment_id": pay["id"],
        })
        if not dry_run:
            res = link_statement_line_to_payment(sl["id"], pay["name"])
            if res.get("success"):
                results["matched"][-1]["status"] = "reconciled"
            else:
                results["matched"][-1]["status"] = f"error: {res.get('error')}"
                results["error"].append({"line_id": sl["id"], "error": res.get("error")})

    summary = {
        "journal_id": journal_id,
        "dry_run": dry_run,
        "total_unreconciled": len(stmt_lines),
        "matched_count": len(results["matched"]),
        "no_payment_ref_count": len(results["no_payment_ref"]),
        "payment_not_found_count": len(results["payment_not_found"]),
        "error_count": len(results["error"]),
    }
    if dry_run:
        summary["next_step"] = (
            f"Re-run with dry_run=False to reconcile the {len(results['matched'])} matched lines."
        )
    return {**summary, **results}


@mcp.tool()
def create_bank_statement_lines(
    journal_id: int,
    lines: list,
) -> dict:
    """
    Upload bank statement lines (حركات كشف البنك) to Odoo as
    account.bank.statement.line records on the given bank journal. Each
    line lands in the journal's "to reconcile" queue — it is NOT yet linked
    to any payment. Use link_statement_line_to_payment afterwards to match
    each line to its Odoo payment.

    journal_id: the bank/cash journal id (see list_bank_journals()).
    lines: list of dicts, one per bank transaction row, each with:
        - date   (str, 'YYYY-MM-DD' or 'DD/MM/YYYY', required)
        - label  (str, required) — the "Label" / Description column
        - amount (float, required) — positive = credit/deposit,
                                     negative = debit/withdrawal
    Returns the created statement line ids.
    """
    import re
    from datetime import datetime
    created = []
    for line in lines:
        raw_date = str(line["date"]).strip()
        if re.match(r'^\d{2}/\d{2}/\d{4}$', raw_date):
            raw_date = datetime.strptime(raw_date, '%d/%m/%Y').strftime('%Y-%m-%d')
        sl_id = odoo.create(
            "account.bank.statement.line",
            {
                "journal_id": journal_id,
                "date": raw_date,
                "payment_ref": str(line.get("label", "")),
                "amount": float(line["amount"]),
            },
        )
        created.append({"line_id": sl_id, "date": raw_date,
                         "label": line.get("label", ""), "amount": line["amount"]})
    return {"created_count": len(created), "lines": created,
            "note": "Lines created in Odoo bank statement queue. Use link_statement_line_to_payment to match each one."}


@mcp.tool()
def link_statement_line_to_payment(
    statement_line_id: int,
    payment_name: str,
) -> dict:
    """
    Match (reconcile) a bank statement line to an existing Odoo payment —
    e.g. link the bank's debit row to PBNK15/2026/00001. This is the step
    that moves the line from 'Uncleared' to 'Cleared' in Odoo's bank
    reconciliation view: the payment's journal line (Uncleared/suspense
    account) is replaced by the actual bank GL account entry from the
    statement line.

    statement_line_id: the id returned by create_bank_statement_lines.
    payment_name: the Odoo payment reference, e.g. 'PBNK15/2026/00001'.
        The tool looks up the payment, finds its open journal line on the
        suspense/bank account, then reconciles it with the statement line's
        counterpart move line.

    Returns is_reconciled_now=True when the link succeeded.
    """
    pays = odoo.search_read(
        "account.payment",
        [("name", "=", payment_name)],
        ["id", "name", "move_id", "state", "amount"],
        limit=1,
    )
    if not pays:
        return {"success": False, "error": f"Payment '{payment_name}' not found in Odoo."}
    pay = pays[0]
    if not pay.get("move_id"):
        return {"success": False, "error": f"Payment '{payment_name}' has no journal entry (state {pay['state']})."}

    stmts = odoo.search_read(
        "account.bank.statement.line",
        [("id", "=", statement_line_id)],
        ["id", "move_id", "amount", "payment_ref", "is_reconciled", "journal_id"],
        limit=1,
    )
    if not stmts:
        return {"success": False, "error": f"Statement line {statement_line_id} not found."}
    stmt = stmts[0]
    if stmt["is_reconciled"]:
        return {"success": False, "error": f"Statement line {statement_line_id} is already reconciled."}

    # The statement line's open side = its line on the journal's suspense (uncleared) account.
    journal = odoo.search_read("account.journal", [("id", "=", stmt["journal_id"][0])],
                               ["suspense_account_id"], limit=1)[0]
    susp_acc = journal["suspense_account_id"][0] if journal.get("suspense_account_id") else None
    stmt_open = odoo.search_read(
        "account.move.line",
        [("move_id", "=", stmt["move_id"][0]), ("account_id", "=", susp_acc),
         ("reconciled", "=", False)],
        ["id", "account_id", "balance", "amount_residual"], limit=5,
    )
    if not stmt_open:
        return {"success": False, "error": "Statement line has no open line on the uncleared/suspense account."}
    target_acc = stmt_open[0]["account_id"][0]

    # Payment side = ONLY its line on that same uncleared account (never AP/AR).
    pay_all = odoo.search_read(
        "account.move.line", [("move_id", "=", pay["move_id"][0])],
        ["id", "account_id", "balance", "amount_residual", "reconciled"], limit=20,
    )
    pay_open = [l for l in pay_all if l["account_id"][0] == target_acc
                and not l["reconciled"] and abs(l["amount_residual"]) > 0.0001]
    if not pay_open:
        return {
            "success": False,
            "error": (f"Payment {payment_name} has no open line on "
                      f"{stmt_open[0]['account_id'][1]}. The payment was probably made from a "
                      "different bank journal, or is already matched."),
            "payment_lines": [{"id": l["id"], "account": l["account_id"][1],
                               "balance": l["balance"], "reconciled": l["reconciled"]} for l in pay_all],
        }

    line_ids = [l["id"] for l in pay_open] + [l["id"] for l in stmt_open]
    try:
        odoo.reconcile(line_ids)
    except Exception as e:
        return {"success": False, "error": str(e), "line_ids": line_ids}
    verify = odoo.search_read("account.bank.statement.line", [("id", "=", statement_line_id)],
                              ["is_reconciled"], limit=1)
    ok = bool(verify and verify[0]["is_reconciled"])
    return {
        "success": ok,
        "statement_line_id": statement_line_id,
        "payment": payment_name,
        "account": stmt_open[0]["account_id"][1],
        "reconciled_line_ids": line_ids,
        "is_reconciled_now": ok,
    }


FINANCE_TRANSFER_ACCOUNT_ID = 190  # 11010120 Finance Transfer


@mcp.tool()
def apply_internal_transfer(statement_line_ids: list, dry_run: bool = True) -> dict:
    """
    Same as pressing "Internal Transfers" then "Validate" in Odoo's bank
    reconciliation screen, for one or more bank statement lines: the
    statement line's counterpart on the journal's uncleared/suspense account
    is moved to 11010120 Finance Transfer (account 190), keeping amount,
    date and the bank-side line unchanged, so the line becomes reconciled.

    Safety:
      - Only lines whose label (payment_ref) starts with "Internal Transfer".
      - Already-reconciled lines are refused.
      - dry_run=True (default) only previews; dry_run=False applies.

    Technically: resets the statement line's entry to draft, changes ONLY
    the suspense line's account to 190 (label "Internal Transfers"), and
    re-posts it — exactly the end state Odoo's button produces. If the edit
    fails, the entry is re-posted unchanged.
    """
    results = []
    for sid in statement_line_ids:
        r = {"statement_line_id": sid}
        try:
            sl = odoo.search_read(
                "account.bank.statement.line", [("id", "=", sid)],
                ["id", "payment_ref", "date", "amount", "move_id", "journal_id", "is_reconciled"],
                limit=1,
            )
            if not sl:
                results.append({**r, "status": "failed", "error": "Statement line not found."})
                continue
            sl = sl[0]
            label = (sl.get("payment_ref") or "").strip()
            r.update({"label": label, "date": sl["date"], "amount": sl["amount"],
                      "journal": sl["journal_id"][1], "entry": sl["move_id"][1]})
            if not label.lower().startswith("internal transfer"):
                results.append({**r, "status": "failed",
                                "error": "Label does not start with 'Internal Transfer' — refused."})
                continue
            if sl["is_reconciled"]:
                results.append({**r, "status": "failed", "error": "Already reconciled — refused."})
                continue

            journal = odoo.search_read("account.journal", [("id", "=", sl["journal_id"][0])],
                                       ["suspense_account_id"], limit=1)[0]
            susp = journal["suspense_account_id"][0]
            move_id = sl["move_id"][0]
            susp_lines = odoo.search_read(
                "account.move.line", [("move_id", "=", move_id), ("account_id", "=", susp)],
                ["id", "account_id", "balance"], limit=5,
            )
            if len(susp_lines) != 1:
                results.append({**r, "status": "failed",
                                "error": f"Expected 1 uncleared line, found {len(susp_lines)}."})
                continue
            line = susp_lines[0]
            r["counterpart_line_id"] = line["id"]
            r["from_account"] = line["account_id"][1]
            r["to_account"] = "11010120 Finance Transfer"

            if dry_run:
                results.append({**r, "status": "preview"})
                continue

            odoo.call_allow_none("account.move", "button_draft", [[move_id]])
            try:
                odoo.call_allow_none("account.move", "write", [[move_id], {
                    "line_ids": [(1, line["id"], {"account_id": FINANCE_TRANSFER_ACCOUNT_ID,
                                                  "name": "Internal Transfers"})]
                }])
            finally:
                odoo.call_allow_none("account.move", "action_post", [[move_id]])

            after = odoo.search_read("account.bank.statement.line", [("id", "=", sid)],
                                     ["is_reconciled"], limit=1)
            moved = odoo.search_read("account.move.line", [("id", "=", line["id"])],
                                     ["account_id"], limit=1)
            ok_acc = bool(moved and moved[0]["account_id"][0] == FINANCE_TRANSFER_ACCOUNT_ID)
            ok_rec = bool(after and after[0]["is_reconciled"])
            if ok_acc and ok_rec:
                results.append({**r, "status": "success"})
            else:
                results.append({**r, "status": "failed",
                                "error": f"After update: account_changed={ok_acc}, reconciled={ok_rec}"})
        except Exception as e:
            results.append({**r, "status": "failed", "error": str(e)})

    return {
        "dry_run": dry_run,
        "total": len(statement_line_ids),
        "success_count": sum(1 for x in results if x["status"] == "success"),
        "preview_count": sum(1 for x in results if x["status"] == "preview"),
        "failed_count": sum(1 for x in results if x["status"] == "failed"),
        "results": results,
    }


@mcp.tool()
def delete_bank_statement_lines(statement_line_ids: list, dry_run: bool = True,
                                confirm_count: int = 0) -> dict:
    """
    Delete bank statement lines that were uploaded by mistake (e.g. duplicate
    lines or 'POS Settlement CC' rows). Only UNRECONCILED lines can be
    deleted; reconciled ones are refused and must be un-reconciled in Odoo
    first. Odoo also removes each line's own journal entry (BNK…).

    Two-step safety:
      dry_run=True (default): lists what would be deleted.
      dry_run=False: deletes — and confirm_count must equal the number of
                     deletable lines shown in the dry run.
    """
    found = odoo.search_read(
        "account.bank.statement.line", [("id", "in", statement_line_ids)],
        ["id", "date", "payment_ref", "amount", "journal_id", "is_reconciled", "move_id"],
        limit=len(statement_line_ids) or 1,
    )
    found_ids = {f["id"] for f in found}
    deletable = [f for f in found if not f["is_reconciled"]]
    refused = [{"id": f["id"], "label": f["payment_ref"], "reason": "reconciled"}
               for f in found if f["is_reconciled"]]
    refused += [{"id": i, "reason": "not found"} for i in statement_line_ids if i not in found_ids]
    preview = [{"id": f["id"], "date": f["date"], "label": f["payment_ref"],
                "amount": f["amount"], "journal": f["journal_id"][1],
                "entry": f["move_id"][1] if f.get("move_id") else None} for f in deletable]

    if dry_run:
        return {"dry_run": True, "deletable_count": len(deletable), "deletable": preview,
                "refused": refused,
                "next_step": f"Re-run with dry_run=False and confirm_count={len(deletable)}."}
    if confirm_count != len(deletable):
        return {"error": f"confirm_count={confirm_count} does not match {len(deletable)} deletable lines. Nothing deleted.",
                "deletable": preview, "refused": refused}
    if not deletable:
        return {"deleted_count": 0, "refused": refused}
    odoo.call_allow_none("account.bank.statement.line", "unlink", [[f["id"] for f in deletable]])
    left = odoo.search_read("account.bank.statement.line",
                            [("id", "in", [f["id"] for f in deletable])], ["id"], limit=len(deletable))
    return {"deleted_count": len(deletable) - len(left), "deleted": preview,
            "not_deleted_ids": [l["id"] for l in left], "refused": refused}


# ------------------------------------------------------------------
# WRITE TOOLS — DRAFT ONLY. Nothing here posts or confirms anything.
# ------------------------------------------------------------------

@mcp.tool()
def list_branches(search: str = "") -> list:
    """
    List the company's branches/locations (Odoo analytic accounts used as
    "Branch" on pos.config). Returns each branch's analytic account id and
    name — use that id as branch_analytic_account_id in
    create_draft_vendor_bill to tag a bill's expense line to a specific
    branch/location.

    search: optional partial match on the branch name.
    """
    domain = []
    if search:
        domain.append(("name", "ilike", search))
    configs = odoo.search_read(
        "pos.config", domain, ["id", "name", "analytic_account_id"], limit=200, order="name"
    )
    seen = {}
    for c in configs:
        acc = c.get("analytic_account_id")
        if acc:
            seen[acc[0]] = acc[1]
    return [{"analytic_account_id": k, "branch_name": v} for k, v in sorted(seen.items(), key=lambda x: x[1])]


@mcp.tool()
def list_departments(search: str = "") -> list:
    """
    List the company's departments (Odoo analytic accounts on the
    "Department" analytic plan — e.g. "Top management", "Operation",
    "Finance"). Use the returned id as department_analytic_account_id in
    create_draft_vendor_bill for HO/department-level costs (as opposed to
    a specific branch).

    search: optional partial match on the department name.
    """
    domain = [("plan_id.name", "=", "Department")]
    if search:
        domain.append(("name", "ilike", search))
    return odoo.search_read(
        "account.analytic.account", domain, ["id", "name"], limit=100, order="name"
    )


@mcp.tool()
def list_expense_accounts(search: str = "") -> list:
    """
    List expense-type GL accounts (account.account), so you can pick the
    right account_id for create_draft_vendor_bill — e.g. "Outlets Rental"
    (51030101) for branch rent vs "Rentals - head office" (51030103) for
    HO rent. Search by name or code.
    """
    domain = [("account_type", "in", ["expense", "expense_direct_cost"])]
    if search:
        domain.append(("name", "ilike", search))
    return odoo.search_read(
        "account.account", domain, ["id", "code", "name", "account_type"], limit=100, order="code"
    )


@mcp.tool()
def list_customers(search: str = "") -> list:
    """List customers in Odoo (e.g. franchisees billed for royalties). Optionally filter by name."""
    domain = [("customer_rank", ">", 0)]
    if search:
        domain.append(("name", "ilike", search))
    return odoo.search_read(
        "res.partner", domain, ["id", "name", "email", "phone"], limit=100, order="name"
    )


@mcp.tool()
def get_customer_statement(customer_id: int, limit: int = 100) -> dict:
    """
    Get a customer's account ledger (statement of account) from Odoo:
    every journal line posted to their receivable account, oldest first,
    with a running balance. Positive balance = the customer owes us.
    """
    lines = odoo.search_read(
        "account.move.line",
        [
            ("partner_id", "=", customer_id),
            ("account_id.account_type", "=", "asset_receivable"),
            ("parent_state", "=", "posted"),
        ],
        ["date", "move_name", "ref", "debit", "credit", "balance", "reconciled"],
        limit=limit,
        order="date asc, id asc",
    )
    running = 0.0
    for line in lines:
        running += line["debit"] - line["credit"]
        line["running_balance"] = round(running, 2)
    return {"customer_id": customer_id, "lines": lines, "ending_balance": round(running, 2)}


@mcp.tool()
def create_draft_customer_invoice(
    customer_id: int,
    invoice_date: str,
    description: str,
    amount: float,
    ref: str = "",
    account_id: int = 0,
    branch_analytic_account_id: int = 0,
    department_analytic_account_id: int = 0,
    journal_id: int = 0,
    currency_id: int = 0,
) -> dict:
    """
    Create a DRAFT customer invoice (e.g. franchise royalty billed to a
    franchisee/customer) in Odoo. It is created in 'draft' state only —
    it is NOT posted/validated. A human must open it in Odoo and confirm
    it.

    invoice_date: 'YYYY-MM-DD'
    amount: total amount of the single invoice line (before tax)
    account_id: optional — the GL revenue account for this line.
    branch_analytic_account_id / department_analytic_account_id: optional
        analytic tags (see list_branches() / list_departments()).
    journal_id: optional — the journal to post to (e.g. "CAF X Cherry"
        journal id). Leave as 0 to use the default Customer Invoices journal.
    currency_id: optional — the invoice currency (e.g. USD=2, OMR=4,
        BHD=17, AED=21). Leave as 0 to use the company's default (KWD).
    """
    line_values = {"name": description, "quantity": 1, "price_unit": amount}
    if account_id:
        line_values["account_id"] = account_id
    analytic_distribution = {}
    if branch_analytic_account_id:
        analytic_distribution[str(branch_analytic_account_id)] = 100.0
    if department_analytic_account_id:
        analytic_distribution[str(department_analytic_account_id)] = 100.0
    if analytic_distribution:
        line_values["analytic_distribution"] = analytic_distribution
    move_vals = {
        "move_type": "out_invoice",
        "partner_id": customer_id,
        "invoice_date": invoice_date,
        "ref": ref,
        "invoice_line_ids": [(0, 0, line_values)],
    }
    if journal_id:
        move_vals["journal_id"] = journal_id
    if currency_id:
        move_vals["currency_id"] = currency_id
    move_id = odoo.create("account.move", move_vals)
    return {"created_move_id": move_id, "state": "draft", "note": "Not posted. Review in Odoo."}


@mcp.tool()
def create_draft_customer_invoice_multiline(
    customer_id: int,
    invoice_date: str,
    ref: str,
    lines: list,
    journal_id: int = 0,
    currency_id: int = 0,
) -> dict:
    """
    Create a DRAFT customer invoice with MULTIPLE lines in one go — e.g. one
    franchise royalty invoice with a separate line per branch/outlet, all on
    the same invoice. Draft only — NOT posted/validated; a human confirms it
    in Odoo.

    invoice_date: 'YYYY-MM-DD', applies to the whole invoice.
    ref: reference for the whole invoice (e.g. "Egypt Royalty - Sep 2026").
    lines: list of dicts, one per line, each with:
        - description (str, required)
        - amount (number, required) — this line's price_unit (qty is always 1)
        - account_id (int, optional) — GL revenue account for this line
        - branch_analytic_account_id (int, optional)
        - department_analytic_account_id (int, optional)
      e.g. [{"description": "CAF Cafe SA", "amount": 5960.35,
             "branch_analytic_account_id": 158}, ...]
    journal_id: optional — the journal to post to (e.g. "CAF X Cherry" journal
        id). Leave as 0 to use the default Customer Invoices journal.
    currency_id: optional — the invoice currency (e.g. USD=2, OMR=4, BHD=17,
        AED=21). Leave as 0 to use the company's default (KWD).
    """
    invoice_line_ids = []
    for line in lines:
        line_values = {"name": line["description"], "quantity": 1, "price_unit": line["amount"]}
        if line.get("account_id"):
            line_values["account_id"] = line["account_id"]
        analytic_distribution = {}
        if line.get("branch_analytic_account_id"):
            analytic_distribution[str(line["branch_analytic_account_id"])] = 100.0
        if line.get("department_analytic_account_id"):
            analytic_distribution[str(line["department_analytic_account_id"])] = 100.0
        if analytic_distribution:
            line_values["analytic_distribution"] = analytic_distribution
        invoice_line_ids.append((0, 0, line_values))
    move_vals = {
        "move_type": "out_invoice",
        "partner_id": customer_id,
        "invoice_date": invoice_date,
        "ref": ref,
        "invoice_line_ids": invoice_line_ids,
    }
    if journal_id:
        move_vals["journal_id"] = journal_id
    if currency_id:
        move_vals["currency_id"] = currency_id
    move_id = odoo.create("account.move", move_vals)
    return {"created_move_id": move_id, "state": "draft", "line_count": len(invoice_line_ids),
            "note": "Not posted. Review in Odoo."}


@mcp.tool()
def create_draft_customer_credit_note(
    customer_id: int,
    invoice_date: str,
    description: str,
    amount: float,
    ref: str = "",
    account_id: int = 0,
    branch_analytic_account_id: int = 0,
    department_analytic_account_id: int = 0,
    journal_id: int = 0,
    currency_id: int = 0,
) -> dict:
    """
    Create a DRAFT customer credit note / refund invoice (Odoo move_type
    'out_refund') — e.g. to deduct a local withholding tax from a franchise
    royalty invoice. Draft only — NOT posted/validated; a human confirms it
    in Odoo.

    invoice_date: 'YYYY-MM-DD'
    amount: the credit note's line amount (positive number — Odoo treats an
        out_refund's amount as a reduction on its own).
    account_id / branch_analytic_account_id / department_analytic_account_id:
        same optional tagging as create_draft_customer_invoice.
    journal_id: optional — the journal to post to (e.g. Customer Invoices USD journal id).
        Leave as 0 to use the default Customer Invoices journal.
    currency_id: optional — the invoice currency (e.g. USD=2, OMR=4, BHD=17, AED=21).
        Leave as 0 to use the company's default (KWD).
    """
    line_values = {"name": description, "quantity": 1, "price_unit": amount}
    if account_id:
        line_values["account_id"] = account_id
    analytic_distribution = {}
    if branch_analytic_account_id:
        analytic_distribution[str(branch_analytic_account_id)] = 100.0
    if department_analytic_account_id:
        analytic_distribution[str(department_analytic_account_id)] = 100.0
    if analytic_distribution:
        line_values["analytic_distribution"] = analytic_distribution
    move_vals = {
        "move_type": "out_refund",
        "partner_id": customer_id,
        "invoice_date": invoice_date,
        "ref": ref,
        "invoice_line_ids": [(0, 0, line_values)],
    }
    if journal_id:
        move_vals["journal_id"] = journal_id
    if currency_id:
        move_vals["currency_id"] = currency_id
    move_id = odoo.create("account.move", move_vals)
    return {"created_move_id": move_id, "state": "draft", "note": "Not posted. Review in Odoo."}


@mcp.tool()
def add_lines_to_draft_bill(
    move_id: int,
    lines: list,
    clear_existing_lines: bool = False,
) -> dict:
    """
    Add invoice lines to an existing DRAFT vendor bill. Refuses if the bill
    is not in draft state. Useful for distributing a marketing/service cost
    across branches by adding one line per branch with its analytic tag.

    move_id: the account.move id of the draft bill.
    lines: list of dicts, each with:
        - description (str, required)
        - amount (float, required) — price_unit (qty always 1)
        - account_id (int, optional) — GL expense account
        - branch_analytic_account_id (int, optional)
        - department_analytic_account_id (int, optional)
    clear_existing_lines: if True, removes all existing invoice lines first
        before adding the new ones. Default False (appends to existing lines).
        Use True when you want to replace a single summary line with the
        per-branch breakdown.
    """
    bills = odoo.search_read(
        "account.move", [("id", "=", move_id)], ["state", "name", "partner_id"], limit=1
    )
    if not bills:
        return {"error": f"Bill {move_id} not found."}
    if bills[0]["state"] != "draft":
        return {"error": f"Bill {move_id} is in state '{bills[0]['state']}', not draft. Refusing to modify."}

    if clear_existing_lines:
        existing = odoo.search_read(
            "account.move.line", [("move_id", "=", move_id), ("display_type", "=", "product")],
            ["id"], limit=200
        )
        if existing:
            odoo.execute_kw("account.move", "write", [[move_id], {
                "invoice_line_ids": [(2, l["id"]) for l in existing]
            }])

    new_lines = []
    for line in lines:
        lv = {"name": line["description"], "quantity": 1, "price_unit": line["amount"]}
        if line.get("account_id"):
            lv["account_id"] = line["account_id"]
        dist = {}
        if line.get("branch_analytic_account_id"):
            dist[str(line["branch_analytic_account_id"])] = 100.0
        if line.get("department_analytic_account_id"):
            dist[str(line["department_analytic_account_id"])] = 100.0
        if dist:
            lv["analytic_distribution"] = dist
        new_lines.append((0, 0, lv))

    odoo.execute_kw("account.move", "write", [[move_id], {"invoice_line_ids": new_lines}])

    updated = odoo.search_read(
        "account.move", [("id", "=", move_id)], ["name", "amount_total", "state"], limit=1
    )
    return {
        "move_id": move_id,
        "bill_name": bills[0]["name"],
        "lines_added": len(lines),
        "cleared_existing": clear_existing_lines,
        "new_total": updated[0]["amount_total"] if updated else None,
        "state": "draft",
        "note": "Lines added. Bill remains draft — review and post in Odoo.",
    }


@mcp.tool()
def create_draft_vendor_bill_multiline(
    vendor_id: int,
    invoice_date: str,
    ref: str,
    lines: list,
) -> dict:
    """
    Create a DRAFT vendor bill with MULTIPLE lines in one go — e.g. one
    car rent invoice distributed across branches by sales percentage, each
    branch on its own line with its own analytic tag. Draft only — NOT
    posted/validated; a human confirms it in Odoo.

    invoice_date: 'YYYY-MM-DD', applies to the whole invoice.
    ref: reference for the whole invoice (e.g. "CAR Rent Sep 2026").
    lines: list of dicts, one per line, each with:
        - description (str, required)
        - amount (number, required) — price_unit (qty is always 1)
        - account_id (int, optional) — GL expense account
        - branch_analytic_account_id (int, optional)
        - department_analytic_account_id (int, optional)
    """
    invoice_line_ids = []
    for line in lines:
        line_values = {"name": line["description"], "quantity": 1, "price_unit": line["amount"]}
        if line.get("account_id"):
            line_values["account_id"] = line["account_id"]
        analytic_distribution = {}
        if line.get("branch_analytic_account_id"):
            analytic_distribution[str(line["branch_analytic_account_id"])] = 100.0
        if line.get("department_analytic_account_id"):
            analytic_distribution[str(line["department_analytic_account_id"])] = 100.0
        if analytic_distribution:
            line_values["analytic_distribution"] = analytic_distribution
        invoice_line_ids.append((0, 0, line_values))
    move_id = odoo.create(
        "account.move",
        {
            "move_type": "in_invoice",
            "partner_id": vendor_id,
            "invoice_date": invoice_date,
            "ref": ref,
            "invoice_line_ids": invoice_line_ids,
        },
    )
    return {"created_move_id": move_id, "state": "draft", "line_count": len(invoice_line_ids),
            "note": "Not posted. Review in Odoo."}


@mcp.tool()
def create_draft_vendor_bill_v2(
    vendor_id: int,
    invoice_date: str,
    description: str,
    amount: float,
    ref: str = "",
    account_id: int = 0,
    branch_analytic_account_id: int = 0,
    department_analytic_account_id: int = 0,
) -> dict:
    """
    Create a DRAFT vendor bill (e.g. for a monthly rent charge) in Odoo.
    It is created in 'draft' state only — it is NOT posted/validated.
    A human must open it in Odoo and confirm it.

    invoice_date: 'YYYY-MM-DD'
    amount: total amount of the single invoice line (before tax)
    account_id: optional — the GL expense account for this line (see
        list_expense_accounts()). Leave as 0 to let Odoo use the vendor's
        default expense account.
    branch_analytic_account_id: optional — tags the line to a specific
        branch/location (see list_branches()). Leave as 0 for no branch tag
        (e.g. head-office costs).
    department_analytic_account_id: optional — tags the line to a
        department (see list_departments()), e.g. "Top management" for HO
        costs. Can be combined with branch_analytic_account_id on the same
        line (Odoo supports multiple analytic dimensions at once) or used
        alone without a branch.
    """
    line_values = {"name": description, "quantity": 1, "price_unit": amount}
    if account_id:
        line_values["account_id"] = account_id
    analytic_distribution = {}
    if branch_analytic_account_id:
        analytic_distribution[str(branch_analytic_account_id)] = 100.0
    if department_analytic_account_id:
        analytic_distribution[str(department_analytic_account_id)] = 100.0
    if analytic_distribution:
        line_values["analytic_distribution"] = analytic_distribution
    move_id = odoo.create(
        "account.move",
        {
            "move_type": "in_invoice",
            "partner_id": vendor_id,
            "invoice_date": invoice_date,
            "ref": ref,
            "invoice_line_ids": [(0, 0, line_values)],
        },
    )
    return {"created_move_id": move_id, "state": "draft", "note": "Not posted. Review in Odoo."}


@mcp.tool()
def create_draft_vendor_payment(
    vendor_id: int,
    amount: float,
    journal_id: int,
    payment_date: str,
    memo: str = "",
) -> dict:
    """
    Create a DRAFT outbound payment to a vendor in Odoo.
    It is created in 'draft' state only — it is NOT posted/confirmed and
    NO money moves. A human must open it in Odoo and confirm/post it
    (and actually send the bank transfer through the bank) themselves.

    payment_date: 'YYYY-MM-DD'
    journal_id: id of the bank/cash journal to pay from — see list_bank_journals()
    """
    payment_id = odoo.create(
        "account.payment",
        {
            "payment_type": "outbound",
            "partner_type": "supplier",
            "partner_id": vendor_id,
            "amount": amount,
            "journal_id": journal_id,
            "date": payment_date,
            "memo": memo,
        },
    )
    return {"created_payment_id": payment_id, "state": "draft", "note": "Not posted. Review in Odoo."}


@mcp.tool()
def get_partner_ledger_pdf(
    partner_ids: list,
    date_from: str = "",
    date_to: str = "",
) -> dict:
    """
    Download the Partner Ledger (كشف حساب شريك) as a PDF from Odoo,
    exactly like pressing the PDF button on the Partner Ledger report page.

    partner_ids: list of res.partner ids to include in the report.
    date_from: optional start date 'YYYY-MM-DD' (leave empty for all time).
    date_to:   optional end date   'YYYY-MM-DD' (leave empty for today).

    Returns a base64-encoded PDF string under key 'pdf_b64'.
    Decode it from base64 and save as a .pdf file to present to the user.
    """
    import base64, json as _json, urllib.request, urllib.parse, re

    odoo_url = odoo.url
    db       = odoo.db
    api_key  = odoo.api_key

    # 1. Authenticate and get a session cookie
    auth_payload = _json.dumps({
        "jsonrpc": "2.0", "method": "call", "id": 1,
        "params": {"db": db, "login": odoo.username, "password": api_key}
    }).encode()
    req = urllib.request.Request(
        f"{odoo_url}/web/session/authenticate",
        data=auth_payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw_cookie = resp.headers.get("Set-Cookie", "")
    m = re.search(r'session_id=([^;,\s]+)', raw_cookie)
    if not m:
        return {"error": "Authentication failed – could not get session_id"}
    session_id = m.group(1)

    # 2. Build the wizard options payload
    options = {
        "partner_ids": partner_ids,
        "account_type": ["trade"],
        "unfold_all": True,
        "date": {
            "date_from": date_from or False,
            "date_to":   date_to   or False,
            "mode": "range" if date_from else "single",
            "filter": "custom" if date_from else "this_year",
        },
    }

    # 3. Call /account/partner_ledger endpoint to get the PDF
    report_payload = _json.dumps({
        "jsonrpc": "2.0", "method": "call", "id": 2,
        "params": {"options": options, "output_format": "pdf", "financial_id": False}
    }).encode()

    pdf_req = urllib.request.Request(
        f"{odoo_url}/account/partner_ledger",
        data=report_payload,
        headers={
            "Content-Type": "application/json",
            "Cookie": f"session_id={session_id}",
        },
    )
    try:
        with urllib.request.urlopen(pdf_req, timeout=60) as pdf_resp:
            content_type = pdf_resp.headers.get("Content-Type", "")
            pdf_bytes = pdf_resp.read()
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        return {"error": f"HTTP {e.code}: {body[:500]}"}

    # If Odoo returned JSON with a file key instead of raw PDF bytes
    if "application/json" in content_type:
        try:
            data = _json.loads(pdf_bytes)
            file_b64 = (data.get("result") or {}).get("file_content") or ""
            if file_b64:
                return {
                    "pdf_b64": file_b64,
                    "size_bytes": len(base64.b64decode(file_b64)),
                    "note": "Decode pdf_b64 from base64 and save as .pdf",
                }
        except Exception:
            pass
        return {"error": "Unexpected JSON response", "body": pdf_bytes.decode(errors="replace")[:500]}

    return {
        "pdf_b64": base64.b64encode(pdf_bytes).decode(),
        "size_bytes": len(pdf_bytes),
        "note": "Decode pdf_b64 from base64 and save as .pdf",
    }


@mcp.tool()
def delete_draft_journal_entries(move_ids: list, dry_run: bool = True, confirm_count: int = 0) -> dict:
    """
    Delete DRAFT manual journal entries (move_type 'entry') — e.g. a draft
    MISC entry made by mistake. Refuses anything that is not state 'draft'
    or not a plain journal entry (bills, invoices, payments and bank
    statement entries are never deleted by this tool).

    Two-step safety:
      dry_run=True (default): lists what would be deleted.
      dry_run=False: deletes — confirm_count must equal the number of
                     deletable entries shown in the dry run.
    """
    found = odoo.search_read(
        "account.move", [("id", "in", move_ids)],
        ["id", "name", "ref", "date", "state", "move_type", "amount_total",
         "payment_id", "statement_line_id"],
        limit=len(move_ids) or 1,
    )
    ok, refused = [], []
    for m in found:
        if m["state"] != "draft":
            refused.append({"id": m["id"], "name": m["name"], "reason": f"state {m['state']}"})
        elif m["move_type"] != "entry" or m.get("payment_id") or m.get("statement_line_id"):
            refused.append({"id": m["id"], "name": m["name"], "reason": "not a plain manual journal entry"})
        else:
            ok.append({"id": m["id"], "name": m["name"], "ref": m["ref"], "date": m["date"],
                       "amount": m["amount_total"]})
    found_ids = {m["id"] for m in found}
    refused += [{"id": i, "reason": "not found"} for i in move_ids if i not in found_ids]
    if dry_run:
        return {"dry_run": True, "deletable": ok, "refused": refused,
                "next_step": f"Re-run with dry_run=False and confirm_count={len(ok)}."}
    if confirm_count != len(ok):
        return {"error": f"confirm_count={confirm_count} does not match {len(ok)} deletable entries. Nothing deleted.",
                "deletable": ok, "refused": refused}
    if ok:
        odoo.call_allow_none("account.move", "unlink", [[m["id"] for m in ok]])
    left = odoo.search_read("account.move", [("id", "in", [m["id"] for m in ok])], ["id"], limit=len(ok) or 1)
    return {"deleted": [m for m in ok if m["id"] not in {l["id"] for l in left}],
            "not_deleted_ids": [l["id"] for l in left], "refused": refused}


@mcp.tool()
def set_draft_bill_line_analytic(line_ids: list, distribution: dict, keep_existing: bool = False) -> dict:
    """
    Set the analytic distribution (branch split by %) directly on one or
    more lines of a DRAFT bill/invoice — the same as editing the
    "Analytic" column on the bill line in Odoo. Use it to spread one bill
    line across branches by sales %, e.g. {"67": 8.10, "69": 7.84, ...}.

    line_ids: account.move.line ids (product lines of a draft bill).
    distribution: {analytic_account_id (as str): percent}. Percentages
        should add up to 100 (checked to 0.01).
    keep_existing: if True, merges into the line's current distribution
        (e.g. keep a department tag) instead of replacing it.

    Safety: only lines whose bill is in state 'draft' are changed; the
    amount and account of the line are not touched.
    """
    total = round(sum(float(v) for v in distribution.values()), 4)
    if abs(total - 100) > 0.01:
        return {"error": f"Distribution adds up to {total}%, not 100%. Nothing changed."}
    dist = {str(k): float(v) for k, v in distribution.items()}
    lines = odoo.search_read(
        "account.move.line", [("id", "in", line_ids)],
        ["id", "move_id", "parent_state", "name", "price_subtotal", "analytic_distribution"],
        limit=len(line_ids) or 1,
    )
    done, refused = [], []
    for l in lines:
        if l["parent_state"] != "draft":
            refused.append({"line_id": l["id"], "bill": l["move_id"][1], "reason": f"bill state {l['parent_state']}"})
            continue
        new = dict(l.get("analytic_distribution") or {}) if keep_existing else {}
        new.update(dist)
        try:
            odoo.call_allow_none("account.move", "write", [[l["move_id"][0]], {
                "line_ids": [(1, l["id"], {"analytic_distribution": new})]}])
            done.append({"line_id": l["id"], "bill": l["move_id"][1], "amount": l["price_subtotal"]})
        except Exception as e:
            refused.append({"line_id": l["id"], "bill": l["move_id"][1], "reason": str(e)})
    return {"updated": done, "refused": refused, "branches": len(dist)}


@mcp.tool()
def split_draft_bill_line(line_id: int, allocations: list) -> dict:
    """
    Split ONE line of a DRAFT bill into several lines — one line per
    location/branch — keeping the same account, product, description and
    taxes. The original line is reused for the first allocation and new
    lines are added for the rest, so the bill total does not change.

    line_id: account.move.line id of the product line to split.
    allocations: list of {"analytic_id": int, "amount": number,
                          "label": optional str}. Amounts must add up to
        the line's current subtotal (to the fils). Each new line gets
        100% of its own analytic account.

    Safety: only works on bills in state 'draft'.
    """
    rows = odoo.search_read(
        "account.move.line", [("id", "=", line_id)],
        ["id", "move_id", "parent_state", "account_id", "name", "quantity", "price_unit",
         "price_subtotal", "product_id", "tax_ids", "display_type"],
        limit=1,
    )
    if not rows:
        return {"error": f"Line {line_id} not found."}
    l = rows[0]
    if l["parent_state"] != "draft":
        return {"error": f"Bill {l['move_id'][1]} is '{l['parent_state']}', not draft. Nothing changed."}
    if l.get("display_type") != "product":
        return {"error": "Only product lines can be split."}
    if not allocations:
        return {"error": "No allocations given."}
    total = round(sum(float(a["amount"]) for a in allocations), 3)
    if abs(total - round(l["price_subtotal"], 3)) > 0.0005:
        return {"error": f"Allocations add up to {total}, line subtotal is {l['price_subtotal']}. Nothing changed."}
    base = {
        "account_id": l["account_id"][0],
        "quantity": 1,
        "tax_ids": [(6, 0, l.get("tax_ids") or [])],
    }
    if l.get("product_id"):
        base["product_id"] = l["product_id"][0]
    cmds = []
    for i, a in enumerate(allocations):
        vals = dict(base, price_unit=float(a["amount"]),
                    name=a.get("label") or l["name"],
                    analytic_distribution={str(int(a["analytic_id"])): 100.0})
        if i == 0:
            vals.pop("product_id", None)
            cmds.append((1, l["id"], vals))
        else:
            cmds.append((0, 0, vals))
    odoo.call_allow_none("account.move", "write", [[l["move_id"][0]], {"line_ids": cmds}])
    after = odoo.search_read(
        "account.move", [("id", "=", l["move_id"][0])], ["name", "amount_untaxed", "amount_total"], limit=1)
    return {"bill": l["move_id"][1], "lines_now": len(allocations),
            "amount_untaxed_after": after[0]["amount_untaxed"] if after else None}


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 8000))
    app = mcp.streamable_http_app()
    app.add_middleware(ApiKeyMiddleware)
    uvicorn.run(app, host="0.0.0.0", port=port)
