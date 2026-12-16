"""Bring your own list in: ``sellbird import people.csv``.

A CSV with a header row. Only ``email`` is required; ``first_name``,
``last_name`` (or one ``name`` column), ``title``, ``company``, ``phone`` and
``linkedin_url`` are used when present, under the usual spellings. Each
address is checked the same way a found one is, so an imported person is
labelled verified, risky, invalid or guess, and a guess is never sent to.

Your own drafts: when the file also has ``subject`` and ``body`` columns
(``Email Subject`` and ``Email Body`` work too), each person with both filled
in and a verified or catch-all address gets that exact email waiting in the
Outbox for approval, in one campaign of its own with no follow-ups. Sellbird
writes nothing for them. It waits for approval even on autopilot.

What an import never does: email anyone (people land in People with the
source "import" and wait for a campaign), import someone who opted out or
bounced (the never-email list wins), or record consent to calls or texts. A
column saying someone agreed to texts is ignored: a yes is recorded one
person at a time, with how they agreed (sellbird.consent).
"""

from __future__ import annotations

import csv
import io
import re
from datetime import datetime, timezone

from sellbird.models.campaign import Campaign, EmailStep
from sellbird.models.prospect import Prospect

MAX_ROWS = 20_000
_EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z]{2,63}$", re.I)

# Header spellings, lower-cased with spaces, dashes and underscores removed.
_COLUMNS = {
    "email": ("email", "emailaddress", "workemail", "mail"),
    "first_name": ("firstname", "first", "givenname"),
    "last_name": ("lastname", "last", "surname", "familyname"),
    "name": ("name", "fullname", "contact", "contactname"),
    "title": ("title", "jobtitle", "role", "position"),
    "company": ("company", "companyname", "organization", "organisation", "account", "business"),
    "phone": ("phone", "phonenumber", "mobile", "cell", "telephone"),
    "linkedin_url": ("linkedin", "linkedinurl", "linkedinprofile"),
    "subject": ("subject", "emailsubject", "subjectline"),
    "body": ("body", "emailbody", "message", "emailtext"),
}

# Imported drafts are staged only to addresses that can be sent to.
_DRAFTABLE = ("verified", "risky")
DRAFT_CAMPAIGN_NAME = "Imported drafts"


def _key(header: str) -> str:
    return re.sub(r"[\s_\-]+", "", str(header or "").strip().lower())


def _clean(value, limit: int = 200) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def _clean_body(value, limit: int = 5000) -> str:
    """An email body keeps its line breaks; only the ends are trimmed."""
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:limit]


def read_rows(text: str) -> tuple[list[dict], list[str]]:
    """(people, problems). Each person is a dict of the fields above; a
    problem is one plain sentence about a row that was left out. A repeated
    address is kept once."""
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    if not reader.fieldnames:
        return [], ["The file is empty."]
    column = {}
    for header in reader.fieldnames:
        for field, spellings in _COLUMNS.items():
            if _key(header) in spellings and field not in column:
                column[field] = header
    if "email" not in column:
        return [], ["No email column. The first row must name the columns, and one must be 'email'."]
    people, problems, seen = [], [], set()
    for number, row in enumerate(reader, start=2):
        if len(people) >= MAX_ROWS:
            problems.append(f"Stopped at {MAX_ROWS} people. Split the file and import the rest.")
            break
        get = lambda field: _clean(row.get(column[field])) if field in column else ""  # noqa: E731
        email = get("email").lower()
        if not email:
            continue
        if not _EMAIL_RE.match(email):
            problems.append(f"Row {number}: not an email address.")
            continue
        if email in seen:
            continue
        seen.add(email)
        first, last = get("first_name"), get("last_name")
        if not first and not last and get("name"):
            first, _, last = get("name").partition(" ")
        subject, body = get("subject"), _clean_body(row.get(column["body"])) if "body" in column else ""
        if not (subject and body):
            subject = body = ""      # half a draft is no draft: Sellbird leaves it to you
        people.append({"email": email, "first_name": first, "last_name": last.strip(),
                       "title": get("title"), "company": get("company"),
                       "phone": get("phone")[:40], "linkedin_url": get("linkedin_url"),
                       "subject": subject, "body": body})
    return people, problems


async def import_people(state, people: list[dict], *, check=None, dry_run: bool = False) -> dict:
    """Add these people. ``check`` is an async function that grades one
    address (verified, risky, invalid or guess); without it every address is
    a guess, which is never sent to. Returns the counts."""
    counts = {"added": 0, "already_here": 0, "never_email": 0, "invalid": 0,
              "verified": 0, "risky": 0, "guess": 0, "drafts": 0, "drafts_unchecked": 0}
    drafts: list[tuple[str, dict]] = []
    blocked = await state.suppressed_among([p["email"] for p in people])
    for person in people:
        email = person["email"]
        if email in blocked:
            counts["never_email"] += 1
            continue
        if await state.get_prospect_by_email(email) is not None:
            counts["already_here"] += 1
            continue
        status = "guess"
        if check is not None and not dry_run:
            status = await check(email) or "guess"
        if status == "invalid":
            counts["invalid"] += 1
            continue
        if dry_run:
            counts["added"] += 1
            if person.get("subject"):
                counts["drafts"] += 1
            continue
        prospect = Prospect(
            first_name=person["first_name"], last_name=person["last_name"], email=email,
            email_status=status, email_verified=status == "verified", phone=person["phone"],
            linkedin_url=person["linkedin_url"], title=person["title"], company=person["company"],
            source="import")
        prospect_id = await state.add_prospect(prospect)
        await state.set_lead_source(prospect_id, "import")
        counts["added"] += 1
        counts[status if status in ("verified", "risky") else "guess"] += 1
        if person.get("subject"):
            if status in _DRAFTABLE:
                drafts.append((prospect_id, person))
            else:
                counts["drafts_unchecked"] += 1
    if drafts:
        counts["drafts"] = await _stage_drafts(state, drafts)
    if not dry_run and counts["added"]:
        await state.log_action("people_imported", "cli", {k: v for k, v in counts.items() if v})
    return counts


async def _stage_drafts(state, drafts: list[tuple[str, dict]]) -> int:
    """Put each person's own draft in the Outbox, waiting for approval.

    One campaign holds them, already active, so the Sender never renders a
    template over them, and each person is marked queued so the Writer never
    writes a sequence of its own for them. One step: no follow-ups."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    campaign_id = await state.add_campaign(Campaign(
        id="", name=f"{DRAFT_CAMPAIGN_NAME} {now:%Y-%m-%d %H:%M}", channel="email", status="active",
        sequence=[EmailStep(step=1, subject="(each person's own subject)",
                            body="Each person's own email, imported with them.")],
        prospect_ids=[pid for pid, _ in drafts]))
    staged = 0
    for prospect_id, person in drafts:
        item_id = await state.add_outbox_item(
            prospect_id=prospect_id, campaign_id=campaign_id, step=1, to_email=person["email"],
            subject=person["subject"], body=person["body"], send_at=now.isoformat(),
            status="pending_review")
        if item_id:
            staged += 1
            await state.queue_prospect_if_unsent(prospect_id)
    if staged:
        await state.log_action("imported_drafts_staged", "cli", {"campaign_id": campaign_id, "drafts": staged})
    return staged
