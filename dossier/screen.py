import curses
import io
import queue
import shlex
import threading
from contextlib import redirect_stderr, redirect_stdout

import click


def run():
    curses.wrapper(screen)


def screen(window):
    from .cli import AGENT_STATUS, invoke

    results = queue.Queue()
    confirmations = queue.Queue()
    cancelled = threading.Event()
    thinking = threading.Event()
    worker = None
    lines = ["Enter a name, email, or command. Use today to see follow-ups."]
    command = ""
    scroll = 0
    pending = False
    pasting = False
    selection = []

    def confirm(items):
        confirmations.put(items)
        while not cancelled.wait(.1):
            try:
                return decisions.get_nowait()
            except queue.Empty:
                continue
        return False

    decisions = queue.Queue()

    def agent_status(active):
        if active:
            thinking.set()
        else:
            thinking.clear()

    def execute(args, pasted):
        capture = io.StringIO()
        contacts = []
        try:
            with redirect_stdout(capture), redirect_stderr(capture):
                invoke(args, "tui", confirm=confirm, cancelled=cancelled.is_set, pasted=pasted, selection=contacts, agent_status=agent_status)
        except (Exception, click.Abort) as exc:
            capture.write(str(exc))
        results.put((capture.getvalue().splitlines(), contacts))

    window.timeout(100)
    while True:
        height, width = window.getmaxyx()
        if not results.empty():
            lines, selection = results.get()
            scroll = 0
            pending = False
            if worker:
                worker.join()
                worker = None
        if not confirmations.empty():
            items = confirmations.get()
            lines = [f"{verb} {kind}: {data}" for kind, verb, _, data in items]
            scroll = 0
            pending = True
        window.erase()

        def line(y, value):
            if 0 <= y < height and width > 1:
                window.addnstr(y, 0, value.replace("\t", " "), width - 1)

        line(0, "Dossier  |  F2 Today  F3 Paste  F4 Log  F5 Done  F6 Snooze  F7 Edit draft  Esc Cancel  F10 Quit")
        for index, value in enumerate(lines[scroll:scroll + max(0, height - 3)], 1):
            line(index, value)
        if pending:
            prompt = "Apply changes? y/n"
        elif thinking.is_set():
            prompt = AGENT_STATUS
        elif worker:
            prompt = "Working…"
        else:
            prompt = "Paste CSV/TSV. Press F3 to preview." if pasting else "> " + command
        line(height - 2, prompt)
        if pasting:
            line(height - 1, f"{len(command)} characters")
        window.refresh()
        try:
            key = window.get_wch()
        except curses.error:
            continue
        if key in (curses.KEY_F10, "\x04"):
            if worker:
                cancelled.set()
                continue
            return
        if key == "\x1b":
            if worker:
                cancelled.set()
                pending = False
            else:
                command = ""
                pasting = False
            continue
        if key in (curses.KEY_UP, curses.KEY_DOWN):
            scroll = min(max(0, len(lines) - 1), max(0, scroll + (1 if key == curses.KEY_DOWN else -1)))
            continue
        if pending:
            if isinstance(key, str) and key.lower() in ("y", "n"):
                decisions.put(key.lower() == "y")
                pending = False
            continue
        if worker:
            continue
        shortcuts = {curses.KEY_F4: "log ", curses.KEY_F5: "followup done ",
                     curses.KEY_F6: "followup snooze ", curses.KEY_F7: "draft edit "}
        if key in shortcuts and not pasting:
            command = shortcuts[key]
            if key == curses.KEY_F4 and selection:
                command += selection[min(scroll, len(selection) - 1)] + " --note "
            continue
        if key == curses.KEY_F3 and not pasting:
            command = ""
            pasting = True
            continue
        if pasting and key != curses.KEY_F3:
            if isinstance(key, str):
                command += key
            continue
        if key in ("\n", "\r", curses.KEY_ENTER, curses.KEY_F2, curses.KEY_F3):
            try:
                args = ["today"] if key == curses.KEY_F2 else (
                    ["person", "import", "-"] if pasting else shlex.split(command))
            except ValueError as exc:
                lines = [str(exc)]
                continue
            if not args and len(selection) > 1:
                args = ["person", "show", selection[min(scroll, len(selection) - 1)]]
            if not args:
                continue
            pasted = command if pasting else None
            command = ""
            pasting = False
            cancelled.clear()
            worker = threading.Thread(target=execute, args=(args, pasted), daemon=True)
            worker.start()
        elif key in (curses.KEY_BACKSPACE, "\b", "\x7f"):
            command = command[:-1]
        elif isinstance(key, str) and key.isprintable():
            command += key
