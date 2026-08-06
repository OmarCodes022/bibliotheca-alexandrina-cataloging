"""SDDL inspection.

We never author security descriptors, only capture them, decide whether they
carry anything explicit worth reapplying, and hand them back to icacls.

An item is "explicit" when its DACL is protected (inheritance broken, the `P`
flag) or it carries at least one ACE without the inherited flag `ID`.
Inherited-only items need nothing at publish: they inherit naturally at their
new location.
"""

from __future__ import annotations

from dataclasses import dataclass

_SECTIONS = ("O:", "G:", "D:", "S:")


@dataclass(frozen=True)
class DaclInfo:
    protected: bool
    aces: tuple[str, ...]
    explicit_aces: tuple[str, ...]

    @property
    def ace_count(self) -> int:
        return len(self.aces)

    @property
    def has_explicit(self) -> bool:
        return self.protected or bool(self.explicit_aces)


def split_sections(sddl: str) -> dict[str, str]:
    """Split an SDDL string into its O:/G:/D:/S: sections.

    Section markers inside parentheses (ACE bodies) are ignored.
    """
    out: dict[str, str] = {}
    if not sddl:
        return out
    depth = 0
    cuts: list[tuple[str, int]] = []
    for i, ch in enumerate(sddl):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and sddl[i:i + 2] in _SECTIONS:
            cuts.append((sddl[i:i + 2][0], i))
    for n, (tag, start) in enumerate(cuts):
        end = cuts[n + 1][1] if n + 1 < len(cuts) else len(sddl)
        out[tag] = sddl[start + 2:end]
    return out


def _aces(body: str) -> tuple[str, ...]:
    out, depth, buf = [], 0, []
    for ch in body:
        if ch == "(":
            depth += 1
            if depth == 1:
                buf = []
                continue
        elif ch == ")":
            depth -= 1
            if depth == 0:
                out.append("".join(buf))
                continue
        if depth >= 1:
            buf.append(ch)
    return tuple(out)


def _is_inherited(ace: str) -> bool:
    fields = ace.split(";")
    return len(fields) >= 2 and "ID" in fields[1].upper()


def parse_dacl(sddl: str) -> DaclInfo:
    body = split_sections(sddl).get("D", "")
    if not body:
        return DaclInfo(protected=False, aces=(), explicit_aces=())
    flags = body.split("(", 1)[0].upper()
    aces = _aces(body)
    return DaclInfo(
        protected="P" in flags,
        aces=aces,
        explicit_aces=tuple(a for a in aces if not _is_inherited(a)),
    )


def has_explicit(sddl: str) -> bool:
    return parse_dacl(sddl).has_explicit


def summarize(sddl: str) -> str:
    """Short human string for the permissions diff section."""
    info = parse_dacl(sddl)
    if not info.ace_count and not info.protected:
        return "no DACL"
    if not info.ace_count:
        return "inheritance broken, no ACEs"
    bits = [f"{info.ace_count} ACE" + ("s" if info.ace_count != 1 else "")]
    if info.protected:
        bits.append("inheritance broken")
    if info.explicit_aces:
        bits.append(f"{len(info.explicit_aces)} explicit")
    return ", ".join(bits)


def trustees(sddl: str) -> list[str]:
    """Trustee SIDs/aliases named by explicit ACEs, for the diff screen."""
    out = []
    for ace in parse_dacl(sddl).explicit_aces:
        fields = ace.split(";")
        if len(fields) >= 6 and fields[5]:
            out.append(fields[5])
    return out
