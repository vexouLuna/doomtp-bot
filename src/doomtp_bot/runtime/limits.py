"""How much one run may do: the limits a bot admin can change (ADR-0043)."""

from __future__ import annotations

from dataclasses import asdict, dataclass

# What no setting may exceed. Every body on the way down is Python stack, so depth has the lower ceiling.
MAX_COMMANDS = 100
MAX_NESTING = 12


@dataclass(frozen=True, slots=True)
class RunLimits:
    commands: int = 32  # invocations in one run, every custom command's body included (spec §5.2 row 7)
    nesting: int = 6  # custom commands inside each other (row 6)

    def as_dict(self) -> dict[str, int]:
        return asdict(self)
