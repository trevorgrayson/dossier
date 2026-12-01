import json
import sys
from datetime import date, timedelta
from pathlib import Path
from uuid import uuid4

import duckdb

import click

from .store import Store, due_date, mailbox, normalize

STORE = Store()
AGENT_STATUS = "✦ Thinking…"
FIELDS = {
    "person": "name email phone role org tags",
    "org": "name website note",
    "followup": "title person org opportunity due",
    "opportunity": "title person org kind need offer next_step stage",
    "draft": "title person org opportunity kind body",
}
CHOICES = {
    ("opportunity", "kind"): ("consulting", "contracting", "employment"),
    ("opportunity", "stage"): ("exploring", "discussing", "proposed", "closed", "paused"),
    ("draft", "kind"): ("outreach", "proposal"),
}
LINKS = ("person", "org", "opportunity")


class Dispatch(click.Group):
    def resolve_command(self, ctx, args):
        if args[0] not in self.commands and not args[0].startswith("-"):
            return "lookup", self.commands["lookup"], args
        return super().resolve_command(ctx, args)


@click.group(cls=Dispatch, context_settings={"help_option_names": ["-h", "--help"]})
@click.option("--json", "machine", is_flag=True, help="Emit JSON.")
@click.option("--assist", is_flag=True, help="Enable Codex recovery in scripts.")
@click.option("--no-agent", is_flag=True, help="Disable Codex.")
@click.pass_context
def cli(ctx, machine, assist, no_agent):
    """Look up a contact by typing their name, email, or ID."""
    ctx.obj = dict(machine=machine, assist=assist, no_agent=no_agent,
                   request=uuid4().hex, operation=ctx.invoked_subcommand, source=ctx.meta.get("source", "cli"),
                   confirm=ctx.meta.get("confirm"), cancelled=ctx.meta.get("cancelled"),
                   pasted=ctx.meta.get("pasted"), selection=ctx.meta.get("selection"), agent_status=ctx.meta.get("agent_status"))


def state():
    return click.get_current_context().find_root().obj


def output(value, plain=False):
    if state()["machine"]:
        click.echo(json.dumps(value, default=str, ensure_ascii=False))
    elif plain:
        click.echo(value)
    else:
        render(value)


def render(value, indent=""):
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                fields = ("name", "title", "organization", "role", "email", "tags", "kind", "note", "count",
                          "due", "stage", "operation", "outcome", "id")
                summary = "  |  ".join(str(item[k]) for k in fields if item.get(k))
                if summary and "fields" not in item:
                    click.echo(indent + summary)
                else:
                    render(item, indent)
            else:
                click.echo(indent + str(item))
    elif isinstance(value, dict):
        for key, item in value.items():
            if key == "version" or item in (None, "", []):
                continue
            if isinstance(item, (list, dict)):
                click.echo(indent + key.replace("_", " ").title())
                render(item, indent + "  ")
            else:
                click.echo(indent + f"{key.replace('_', ' ').title()}  {item}")
    else:
        click.echo(indent + str(value))


def event(db, outcome, ids=(), category="audit", operation=None):
    context = state()
    STORE.event(db, category, context["request"], context.get("source", "cli"),
                operation or context["operation"], outcome, ids)


class Unresolved(click.ClickException):
    def __init__(self, kind, candidates=(), reference=None):
        super().__init__(f"Could not resolve {kind} uniquely.")
        self.candidates = list(candidates)
        self.reference = reference


def resolve(db, kind, reference, write=False):
    matches = STORE.matches(db, kind, reference)
    if len(matches) == 1:
        row = matches[0]
        exact = {row["id"], normalize(mailbox(row.get("email", ""))[1])}
        name = normalize(row.get("name", row.get("title", "")))
        exact.update((name, name.split()[0] if name else ""))
        if not write or normalize(reference) in exact or (
                kind == "person" and row.get("email")
                and normalize(mailbox(reference)[1]) == normalize(mailbox(row["email"])[1])):
            return row
    raise Unresolved(kind, matches, reference)


def data_for(db, kind, values, existing=None):
    data = {key: item for key, item in (existing or {}).items()
            if key not in ("id", "version", "created", "organization")}
    for key, value in values.items():
        if value is None:
            continue
        if key in LINKS:
            value = resolve(db, key, value, write=True)["id"]
        if key == "due":
            value = due_date(value).isoformat()
        if key in ("title", "name") and not value.strip():
            raise ValueError(f"{key} cannot be blank.")
        data[key] = value
    if kind == "person" and "email" in data:
        display_name, data["email"] = mailbox(data["email"])
        if display_name and not data.get("name"):
            data["name"] = display_name
    required = "name" if kind in ("person", "org") else "title"
    if not data.get(required):
        raise ValueError(f"Provide --{required}.")
    for (entity, key), allowed in CHOICES.items():
        if entity == kind and key in data and data[key] not in allowed:
            raise ValueError(f"Choose {key} from {', '.join(allowed)}.")
    if kind in ("opportunity", "draft") and not any(data.get(link) for link in LINKS):
        raise ValueError("Link the record to a person, organization, or opportunity.")
    if kind == "opportunity":
        data.setdefault("stage", "exploring")
    return data


@cli.command()
@click.argument("text", nargs=-1, required=True)
def lookup(text):
    """Find contacts by name, email, organization, or ID."""
    with STORE.transaction() as db:
        rows = STORE.matches(db, "person", " ".join(text), broad=True)
        if len(rows) == 1:
            result = STORE.detail(db, rows[0])
        else:
            result = rows
        if rows:
            event(db, "ok", [row["id"] for row in rows])
    if not rows:
        raise Unresolved("contact")
    status = "match" if len(rows) == 1 else "matches"
    if state()["selection"] is not None:
        state()["selection"].extend(row["id"] for row in rows)
    output(dict(status=status, contacts=result) if state()["machine"] else result)


def fields(kind, callback):
    for field in reversed(FIELDS[kind].split()):
        options = {}
        if (kind, field) in CHOICES:
            options["type"] = click.Choice(CHOICES[kind, field])
        callback = click.option("--" + field.replace("_", "-"), **options)(callback)
    if kind == "draft":
        callback = click.option("--editor", is_flag=True)(callback)
        callback = click.option("--stdin", "from_stdin", is_flag=True)(callback)
    return callback


def record_group(kind):
    group = click.Group(kind, help=f"Manage {kind} records.")
    cli.add_command(group)

    def draft_body(values, existing=""):
        editor = values.pop("editor", False)
        stdin = values.pop("from_stdin", False)
        if editor or stdin:
            values["body"] = sys.stdin.read() if stdin else click.edit(existing)
            if values["body"] is None:
                raise click.Abort()

    def add(**values):
        draft_body(values)
        with STORE.transaction() as db:
            key = STORE.add(db, kind, data_for(db, kind, values))
            event(db, "added", [key], operation=kind + " add")
        output({"id": key})

    def edit(reference, **values):
        with STORE.transaction() as db:
            original = resolve(db, kind, reference, True)
        draft_body(values, original.get("body", ""))
        with STORE.transaction() as db:
            row = resolve(db, kind, original["id"], True)
            if row["version"] != original["version"]:
                raise ValueError("The record changed. Retry the edit.")
            STORE.update(db, row, data_for(db, kind, values, row))
            event(db, "edited", [row["id"]], operation=kind + " edit")
        output({"id": row["id"]})

    group.command("add")(fields(kind, add))
    group.command("edit")(click.argument("reference")(fields(kind, edit)))

    @group.command("list")
    @click.option("--archived", is_flag=True)
    def listing(archived):
        with STORE.transaction() as db:
            rows = STORE.rows(db, kind, archived)
            event(db, "ok", operation=kind + " list")
        output(rows)

    @group.command()
    @click.argument("reference")
    @click.option("--plain", is_flag=True)
    def show(reference, plain):
        with STORE.transaction() as db:
            row = resolve(db, kind, reference)
            result = STORE.detail(db, row)
            if kind == "person":
                result["nearby_matches"] = [item for item in STORE.matches(db, kind, reference, True)
                                            if item["id"] != row["id"]]
            event(db, "ok", [row["id"]], operation=kind + " show")
        output(result.get("body", "") if plain else result, plain)

    @group.command()
    @click.argument("reference")
    @click.option("--yes", is_flag=True)
    def archive(reference, yes):
        with STORE.transaction() as db:
            original = resolve(db, kind, reference, True)
        if not yes:
            callback = state()["confirm"]
            if callback:
                if not callback([(kind, "archive", original, original)]):
                    raise click.Abort()
            else:
                click.confirm(f"Archive {kind} {reference}?", abort=True)
        with STORE.transaction() as db:
            row = resolve(db, kind, original["id"], True)
            if row["version"] != original["version"]:
                raise ValueError("The record changed. Retry the archive.")
            data = {key: value for key, value in row.items()
                    if key not in ("id", "version", "created", "organization")}
            STORE.update(db, row, data, True)
            event(db, "archived", [row["id"]], operation=kind + " archive")
        output({"id": row["id"], "archived": True})

    return group


GROUPS = {kind: record_group(kind) for kind in FIELDS}


@cli.command()
@click.argument("person")
@click.option("--kind", type=click.Choice(["note", "meeting", "call", "email", "product-feedback"]), default="note")
@click.option("--note")
@click.option("--follow-up")
@click.option("--due")
@click.option("--stdin", "from_stdin", is_flag=True)
@click.option("--editor", is_flag=True)
def log(person, kind, note, follow_up, due, from_stdin, editor):
    if from_stdin:
        note = sys.stdin.read()
    if editor:
        note = click.edit(note or "")
    if not note or not note.strip():
        raise ValueError("Provide a note with --note, --stdin, or --editor.")
    if due and not follow_up:
        raise ValueError("--due requires --follow-up.")
    with STORE.transaction() as db:
        key = resolve(db, "person", person, True)["id"]
        ids = [STORE.add(db, "interaction", dict(person=key, kind=kind, note=note))]
        if follow_up:
            data = data_for(db, "followup", dict(person=key, title=follow_up, due=due))
            ids.append(STORE.add(db, "followup", data))
        event(db, "added", ids)
    output({"interaction": ids[0], "followup": ids[1:]})


def change_followup(reference, **values):
    with STORE.transaction() as db:
        row = resolve(db, "followup", reference, True)
        STORE.update(db, row, data_for(db, "followup", values, row))
        event(db, "updated", [row["id"]])
    output({"id": row["id"], **values})


@GROUPS["followup"].command()
@click.argument("reference")
def done(reference):
    change_followup(reference, completed=True)


@GROUPS["followup"].command()
@click.argument("reference")
@click.argument("date")
def snooze(reference, date):
    change_followup(reference, due=date)


@cli.command()
def today():
    """Show overdue and upcoming follow-ups."""
    now = date.today()
    end = (now + timedelta(days=7)).isoformat()
    with STORE.transaction() as db:
        rows = [row for row in STORE.rows(db, "followup")
                if not row.get("completed") and row.get("due") and row["due"] <= end]
        event(db, "ok")
    output(sorted(rows, key=lambda row: row["due"]))


def event_group(name, category):
    group = click.Group(name)
    cli.add_command(group)

    @group.command("list")
    def listing():
        with STORE.transaction() as db:
            result = db.execute("""SELECT CAST(stamp AS VARCHAR) AS stamp,request,source,operation,outcome,ids
                FROM events WHERE category=? ORDER BY stamp DESC LIMIT 100""", [category])
            columns = [column[0] for column in result.description]
            rows = [dict(zip(columns, row)) for row in result.fetchall()]
        output(rows)

    return group


event_group("audit", "audit")
misses = event_group("misses", "miss")


@misses.command()
def report():
    with STORE.transaction() as db:
        rows = db.execute("""SELECT operation,outcome,count(*) FROM events
            WHERE category='miss' GROUP BY ALL ORDER BY count(*) DESC""").fetchall()
    output([dict(operation=operation, outcome=outcome, count=count)
            for operation, outcome, count in rows])


@cli.command()
@click.argument("text", nargs=-1, required=True)
def feedback(text):
    with STORE.transaction() as db:
        event(db, " ".join(text), category="miss")
    output("Feedback saved.", True)


def agent_request(text, reason=None):
    from .agent import assist

    context = state()

    def confirm(items):
        if context["confirm"]:
            return context["confirm"](items)
        if not sys.stdin.isatty() or context["machine"]:
            return False
        for kind, verb, row, data in items:
            click.echo(f"{verb} {kind}: {data}", err=True)
        return click.confirm("Apply these changes?", err=True)

    status = context["agent_status"]
    if status:
        status(True)
    elif not context["machine"]:
        click.echo(AGENT_STATUS, err=True)
    try:
        return assist(text, context, STORE, reason, confirm, context["cancelled"])
    finally:
        if status:
            status(False)


@cli.command()
@click.argument("text", nargs=-1, required=True)
def ask(text):
    if state()["no_agent"]:
        raise ValueError("Codex is disabled.")
    output(agent_request(" ".join(text)))


@cli.command()
def tui():
    from .screen import run
    run()


def invoke(args, source="cli", selected=None, confirm=None, cancelled=None, pasted=None, selection=None, agent_status=None):
    # Allow the common trailing spelling of the global output flag.
    args = list(args)
    if "--json" in args and args.index("--json") > 0 and "--" not in args:
        args.remove("--json")
        args.insert(0, "--json")
    program = Path(sys.argv[0]).name
    if program not in ("dossier", "doss"):
        program = "dossier"
    with cli.make_context(program, args.copy()) as ctx:
        try:
            ctx.meta.update(source=source, confirm=confirm, cancelled=cancelled, pasted=pasted, selection=selection, agent_status=agent_status)
            return cli.invoke(ctx) or 0
        except (click.ClickException, ValueError) as error:
            context = ctx.obj
            if not context:
                raise
            context["source"] = source
            tokens = [arg for arg in args if not arg.startswith("-")]
            if tokens and tokens[0] in GROUPS and len(tokens) > 1 and tokens[1] in GROUPS[tokens[0]].commands:
                context["operation"] = " ".join(tokens[:2])
            reason = "unresolved" if isinstance(error, Unresolved) else "invalid usage"
            candidates = getattr(error, "candidates", [])
            if candidates and not context["machine"]:
                for index, candidate in enumerate(candidates, 1):
                    click.echo(f"{index}. ", nl=False)
                    render([candidate])
                if sys.stdin.isatty() and source == "cli":
                    choice = click.prompt("Enter a result number, or 0 to ask Codex", type=click.IntRange(0, len(candidates)), default=0)
                    if choice:
                        chosen = candidates[choice - 1]["id"]
                        positions = [i for i, arg in enumerate(args) if arg == error.reference]
                        if len(positions) == 1 and selected is None:
                            args[positions[0]] = chosen
                            with STORE.transaction() as db:
                                event(db, "resolved by selection", [chosen], category="miss")
                            return invoke(args, source, selected=chosen)
            with STORE.transaction() as db:
                event(db, reason, category="miss")
                event(db, reason)
            if (not context["no_agent"] and context["operation"] not in ("ask", "tui")
                    and (context["assist"] or (sys.stdin.isatty() and not context["machine"]) or source == "tui")):
                try:
                    output(agent_request(" ".join(args), reason))
                    return 0
                except ValueError as exc:
                    click.echo(str(exc), err=True)
            if context["machine"]:
                output(dict(status="matches" if candidates else "no_match" if reason == "unresolved" else "error",
                            contacts=candidates, error=str(error)))
            else:
                click.echo(str(error), err=True)
            return 1


def main():
    try:
        program = "doss" if Path(sys.argv[0]).name == "doss" else "dossier"
        cli._main_shell_completion({}, program, None)
        sys.exit(invoke(sys.argv[1:]))
    except click.exceptions.Exit as exc:
        sys.exit(exc.exit_code)
    except click.ClickException as exc:
        exc.show()
        sys.exit(exc.exit_code)
    except click.Abort:
        sys.exit(1)
    except (OSError, RuntimeError, duckdb.Error) as exc:
        click.echo(f"Dossier storage error: {exc}", err=True)
        sys.exit(1)


from .imports import register

register(GROUPS["person"])
