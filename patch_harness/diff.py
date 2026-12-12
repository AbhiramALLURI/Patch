import difflib


def generate_diff(
    file_path: str,
    original: str,
    modified: str
) -> bytes:

    # Initial scope: existing text files ending in a newline.
    for source in (original, modified):
        if source and not source.endswith("\n"):
            raise ValueError("Source must end with a newline")

    diff = difflib.unified_diff(
        original.splitlines(keepends=True),
        modified.splitlines(keepends=True),
        fromfile=f"a/{file_path}",
        tofile=f"b/{file_path}",
        lineterm="\n"
    )

    return "".join(diff).encode("utf-8")
