"""One browser instruction, and notes for the owner; launching the browser belongs to PowerShell."""

import sys


def instruction(url: str) -> None:
    print("+--------------------------------------------------+")
    print("Open this in your browser (Ctrl+click):")
    print(url)
    print("+--------------------------------------------------+", flush=True)


def tell_owner(text: str) -> None:
    """A note that must be seen while stopping. Standard output is the launcher's pipe, and after
    Ctrl+C PowerShell no longer reads it, so on Windows the note goes to the console itself.
    Without a console it is printed; a note that cannot be shown never stops anything."""
    try:
        if sys.platform != "win32":
            raise OSError
        with open("CONOUT$", "w", encoding="utf-8", errors="replace") as console:
            console.write(f"\n{text}\n")
        return
    except (OSError, ValueError):
        pass
    try:
        print(text, flush=True)
    except (OSError, ValueError):
        pass
