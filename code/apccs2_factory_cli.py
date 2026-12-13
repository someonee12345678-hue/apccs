"""Run the factory with the complete repair prompt, including audit markers.

Inputs: The original check or repair command and arguments.
Outputs: Factory JSON and the factory exit code.
Errors: Invalid arguments and setup failures are reported by the factory.
"""

from apccs2_factory import main


if __name__ == "__main__":
    raise SystemExit(main())
