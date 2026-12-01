"""BravePOS is where branches are managed; the CRM keeps a copy (since 2026-12).

The backoffice branch form calls :func:`after_save` once a branch has been
saved:

* a **new** branch is created in the CRM and linked (``Branch.crm_branch_id``);
* an **edited** branch is sent only when its name or its active flag changed —
  the two things the CRM keeps.  A linked branch is renamed / switched there; a
  branch not linked yet is created (or, when the CRM already has an unclaimed
  branch of exactly that name, linked to it) at that point.

Nothing here can stop a save.  The branch is already saved in BravePOS when
this runs; a CRM that is down or refuses costs a warning on the next page, and
``manage.py sync_crm_branches`` puts the copy right later.

Linking is not loyalty.  Which tills look customers up and award points is
still ``CRM_BRANCHES`` (``loyalty.enabled_for``) — a branch linked here but
outside that list behaves at the till exactly as before.

The nightly open/close-date job (``sync_branch_active``) switches the CRM
copy of a linked branch itself when it switches the branch here.
"""
from __future__ import annotations

import logging

from django.db import IntegrityError, transaction

from . import crm
from .models import Branch

logger = logging.getLogger(__name__)


def after_save(branch: Branch, *, created: bool, old_name: str = "",
               old_active: bool | None = None) -> str:
    """Bring the CRM copy of ``branch`` in step.  Returns ``""``, or a warning
    to show the admin.  Never raises."""
    if not crm.is_configured():
        return ""
    name_changed = created or (old_name or "").strip() != (branch.name or "").strip()
    active_changed = created or old_active is None or bool(old_active) != bool(branch.active)
    if not (name_changed or active_changed):
        return ""

    try:
        if branch.crm_branch_id:
            crm.update_branch(
                branch.crm_branch_id,
                name=branch.name if name_changed else None,
                active=branch.active if active_changed else None,
            )
            return ""
        crm_id = crm.create_branch(
            branch.name, active=branch.active, bravepos_branch_id=str(branch.id))
    except crm.CrmError as exc:
        logger.warning("CRM branch sync: %s (%s) not sent — %s",
                       branch.name, branch.id, exc)
        return (f"“{branch.name}” is saved, but the CRM wasn't updated: {exc} "
                f"It will be put right the next time the CRM branch sync runs "
                f"(manage.py sync_crm_branches --apply).")

    try:
        with transaction.atomic():
            Branch.objects.filter(pk=branch.pk).update(crm_branch_id=crm_id)
    except IntegrityError:
        # The CRM handed back a branch another BravePOS branch is already
        # linked to — the two lists disagree in a way a person must look at.
        holder = Branch.objects.filter(crm_branch_id=crm_id).exclude(pk=branch.pk).first()
        logger.error("CRM branch sync: CRM branch #%s for %s is already linked to %s",
                     crm_id, branch.name, holder.name if holder else "?")
        return (f"“{branch.name}” is saved, but not linked to the CRM: the CRM "
                f"answered with its branch #{crm_id}, which is already linked "
                f"to “{holder.name if holder else 'another branch'}”.")
    branch.crm_branch_id = crm_id
    logger.info("CRM branch sync: %s linked to CRM branch #%s", branch.name, crm_id)
    return ""
