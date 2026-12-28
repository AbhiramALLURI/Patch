"""Try the sandbox by hand: python -m patch_harness.sandbox_demo"""

from .sandbox import Sandbox


def main() -> None:
    sandbox = Sandbox()
    try:
        sandbox.create()
        for cmd in (["echo", "hello"], ["python", "--version"]):
            exit_code, output = sandbox.exec(cmd)
            print(f"{cmd} -> exit {exit_code}: {output.strip()}")
    finally:
        sandbox.destroy()  # runs even if create() or exec() raised


if __name__ == "__main__":
    main()
