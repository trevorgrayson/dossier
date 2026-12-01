import csv
import io

import click

from .store import mailbox, normalize

ALIASES = {
    "name": ("full name", "contact", "employee name"),
    "first": ("first name", "given name"),
    "last": ("last name", "surname", "family name"),
    "email": ("email address", "work email", "e-mail"),
    "org": ("organization", "organisation", "company", "employer"),
    "role": ("job title", "title", "position"),
    "phone": ("phone number", "telephone", "mobile"),
    "tags": ("relationship tags", "relationship"),
}


def parse(content, delimiter=None, mappings=()):
    source = io.StringIO(content.lstrip("\ufeff"), newline="")
    if delimiter is None:
        delimiter = "\t" if "\t" in source.readline() else ","
        source.seek(0)
    reader = csv.DictReader(source, delimiter=delimiter, strict=True)
    headers = {}
    for key in reader.fieldnames or []:
        canonical = normalize(key.replace("_", " "))
        for field, aliases in ALIASES.items():
            if canonical == field or canonical in aliases:
                headers.setdefault(field, key)
    for mapping in mappings:
        field, sep, column = mapping.partition("=")
        if not sep or field not in ALIASES or column not in (reader.fieldnames or []):
            raise ValueError("Map columns with --map FIELD=HEADER.")
        headers[field] = column
    if not {"name", "first", "last", "email"}.intersection(headers):
        raise ValueError("Provide a name column or an email column with display names.")
    for row in reader:
        data = {field: (row.get(column) or "").strip() for field, column in headers.items()}
        given, family = data.pop("first", ""), data.pop("last", "")
        display_name, data["email"] = mailbox(data.get("email", ""))
        data["name"] = data.get("name") or " ".join(filter(None, [given, family])) or display_name
        yield reader.line_num, data, None in row


def plan(store, db, rows, default_org, tag, include, choices):
    people = store.rows(db, "person") + store.rows(db, "person", True)
    orgs = store.rows(db, "org")
    names = {row["id"]: normalize(row["name"]) for row in orgs}
    emails = {normalize(mailbox(row["email"])[1]) for row in people if row.get("email")}
    identities = {(normalize(row["name"]), names.get(row.get("org"), "")) for row in people}
    result = []
    for number, original, extra in rows:
        data = {field: value for field, value in original.items() if value}
        organization = data.pop("org", default_org or "")
        if tag:
            data["tags"] = ", ".join(filter(None, [data.get("tags"), tag]))
        org_name = normalize(organization)
        org_matches = [row for row in orgs if row["id"] == organization or names[row["id"]] == org_name]
        selected = choices.get(number)
        if selected:
            org_matches = [row for row in org_matches if row["id"] == selected]
        email = normalize(data.get("email", ""))
        identity = (normalize(data.get("name", "")), names[org_matches[0]["id"]]
                    if len(org_matches) == 1 else org_name)
        status = "add"
        if extra or not data.get("name") or (email and ("@" not in email or " " in email)):
            status = "invalid row"
        elif email and email in emails:
            status = "duplicate email"
        elif len(org_matches) > 1 or (selected and not org_matches):
            status = "ambiguous organization"
        elif identity in identities and number not in include:
            status = "possible duplicate"
        if status == "add":
            identities.add(identity)
        if email and status != "invalid row":
            emails.add(email)
        if len(org_matches) == 1:
            data["org"] = org_matches[0]["id"]
        result.append(dict(row=number, status=status, data=data, organization=organization,
                           organizations=org_matches if len(org_matches) > 1 else []))
    return result


def summary(items):
    return dict(counts={status: sum(item["status"] == status for item in items)
                        for status in ("add", "duplicate email", "possible duplicate",
                                       "invalid row", "ambiguous organization")},
                organizations_to_create=len({normalize(item["organization"]) for item in items
                    if item["status"] == "add" and item["organization"] and not item["data"].get("org")}),
                rows=items)


def import_contacts(content, dry_run=False, apply=False, mappings=(), default_org=None,
                    tag=None, include=(), organizations=(), delimiter=None):
    from .cli import STORE, event, output, state

    try:
        rows = list(parse(content, delimiter, mappings))
        choices = {int(row): key for row, key in (choice.split("=", 1) for choice in organizations)}
    except (csv.Error, ValueError) as exc:
        raise ValueError(f"Import input error: {exc}") from exc

    def prepare(db):
        return plan(STORE, db, rows, default_org, tag, include, choices)

    with STORE.transaction() as db:
        preview = prepare(db)
        event(db, "preview", operation="person import")
    if dry_run or not apply:
        output(summary(preview))
    if dry_run:
        return
    if not apply and state()["confirm"]:
        changes = [("person", "add", None, item["data"]) for item in preview if item["status"] == "add"]
        if not changes or not state()["confirm"](changes):
            return
    elif not apply:
        if not click.get_text_stream("stdin").isatty() or state()["machine"]:
            return
        click.confirm("Add eligible contacts?", abort=True)
    with STORE.transaction() as db:
        if prepare(db) != preview:
            raise ValueError("Contacts changed since preview. Run the import again.")
        created, ids = {}, []
        for item in preview:
            if item["status"] != "add":
                continue
            data = dict(item["data"])
            org = item["organization"]
            if org and not data.get("org"):
                key = normalize(org)
                if key not in created:
                    created[key] = STORE.add(db, "org", {"name": org})
                data["org"] = created[key]
            ids.append(STORE.add(db, "person", data))
        counts = summary(preview)["counts"]
        event(db, "added " + str(len(ids)) + "; skipped " + str(len(preview) - len(ids)),
              ids + list(created.values()), operation="person import")
    output(dict(added=len(ids), organizations_created=len(created), counts=counts, ids=ids,
                skipped=[dict(row=item["row"], reason=item["status"])
                         for item in preview if item["status"] != "add"]))


def register(group):
    @group.command("import")
    @click.argument("source", type=click.File("r", encoding="utf-8-sig"))
    @click.option("--format", "format_", type=click.Choice(["csv", "tsv"]))
    @click.option("--map", "mappings", multiple=True, metavar="FIELD=HEADER")
    @click.option("--org", "default_org")
    @click.option("--tag")
    @click.option("--include-row", "include", multiple=True, type=int)
    @click.option("--org-choice", "organizations", multiple=True, metavar="ROW=ID")
    @click.option("--dry-run", is_flag=True)
    @click.option("--apply", is_flag=True)
    def command(source, format_, **options):
        """Preview or add contacts from CSV or TSV. Use - for stdin."""
        from .cli import state
        pasted = state()["pasted"]
        import_contacts(source.read() if pasted is None else pasted, delimiter={"csv": ",", "tsv": "\t"}.get(format_), **options)
