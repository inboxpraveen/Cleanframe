"""The recipe: CleanFrame's durable artifact.

A recipe is a small, human-reviewable YAML file that fully describes how to clean
a file. It is the thing you commit to git, review in a PR, and replay in CI with
**zero** AI calls. This module is the in-memory model plus a lenient loader and a
canonical serialiser.

Design notes
------------
* **Lenient in, canonical out.** The loader accepts the relaxed forms shown in the
  README (ops as sibling keys, ``allowed`` as an alias for ``formats``, a bare
  ``dedup`` list). :meth:`Recipe.to_dict` always emits one canonical shape, so a
  ``load`` → ``save`` round-trip normalises a hand-written recipe without changing
  its meaning.
* **Block-style YAML on purpose.** One op per line diffs cleanly in a PR — the
  whole point of "recipes are reviewed like code".
* **Fail loud on typos.** An unknown op name or an unexpected key raises
  :class:`~cleanframe.errors.RecipeError` at load time, not silently at run time.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ._util import load_yaml, read_text, token_set, write_text
from ._version import __version__
from .checks import check_is_known
from .errors import RecipeError
from .ops import _KNOWN_CODES, OP_REGISTRY, get_op, normalize_op, op_to_compact
from .types import Op

RECIPE_VERSION = 1

#: Keys allowed inside a column entry besides op names.
_COLUMN_RESERVED = {"rename_to", "ops", "source", "name", "currency"}

#: Allowed ValidationRule.on_fail values (typos must fail at load, not quarantine).
_VALID_ON_FAIL = frozenset({"quarantine", "error", "warn", "drop", "null"})

#: Keys the ``read:`` section may carry. An unknown key used to reach pandas and
#: surface as a parse error blaming the data file.
_READ_KEYS = frozenset(
    {
        "sheet", "columns", "nrows", "skiprows", "header_row",
        "encoding", "sep", "blank_lines", "text",
    }
)


@dataclass
class ValidationRule:
    """A single post-clean check with a failure policy.

    ``check`` is a compact expression understood by :mod:`cleanframe.validate`:
    a named check (``valid_email``, ``not_null``, ``unique``, ``valid_phone``), a
    comparison (``">= 0"``, ``"> 0"``), a membership test (``"in [a, b]"``), or a
    regex (``"matches: ^[A-Z]{3}$"``). ``on_fail`` is one of ``quarantine``
    (default), ``error``, ``warn``, ``drop``, or ``null``.
    """

    column: str
    check: str
    on_fail: str = "quarantine"
    params: dict[str, Any] = field(default_factory=dict)
    require_column: bool = False

    def to_dict(self) -> dict:
        out: dict[str, Any] = {"column": self.column, "check": self.check, "on_fail": self.on_fail}
        if self.require_column:
            out["require_column"] = True
        out.update(self.params)
        return out

    @classmethod
    def from_dict(cls, raw: dict) -> ValidationRule:
        if not isinstance(raw, dict) or "column" not in raw or "check" not in raw:
            raise RecipeError(f"Validation rule must have 'column' and 'check': {raw!r}")
        raw_on_fail = raw.get("on_fail", "quarantine")
        if raw_on_fail is None:
            raise RecipeError(
                "Validation on_fail is empty. YAML reads an unquoted `null` as no value - "
                f"write on_fail: \"null\" (or one of {sorted(_VALID_ON_FAIL - {'null'})})."
            )
        on_fail = str(raw_on_fail)
        if on_fail not in _VALID_ON_FAIL:
            raise RecipeError(
                f"Validation on_fail must be one of {sorted(_VALID_ON_FAIL)}, got {on_fail!r}."
            )
        check_is_known(str(raw["check"]))
        require_column = raw.get("require_column", False)
        if not isinstance(require_column, bool):
            raise RecipeError("Validation require_column must be true or false.")
        params = {k: v for k, v in raw.items() if k not in ("column", "check", "on_fail", "require_column")}
        return cls(
            column=str(raw["column"]),
            check=str(raw["check"]),
            on_fail=on_fail,
            params=params,
            require_column=require_column,
        )


@dataclass
class ColumnRecipe:
    """The cleaning plan for one source column: an optional rename plus ordered ops."""

    source: str
    rename_to: str | None = None
    ops: list[Op] = field(default_factory=list)
    currency: str | None = None

    @property
    def output_name(self) -> str:
        return self.rename_to or self.source

    def named_currency(self) -> str | None:
        codes = {token.upper() for token in token_set(self.output_name)} & _KNOWN_CODES
        return next(iter(codes)) if len(codes) == 1 else None

    def parses_amount(self) -> bool:
        return any(
            op.name in ("parse_number", "round") or (
                op.name == "cast" and str(op.params.get("to", "")).lower()
                in ("int", "integer", "int64", "float", "float64", "number")
            )
            for op in self.ops
        )

    def to_dict(self) -> dict:
        out: dict[str, Any] = {}
        if self.rename_to is not None:
            out["rename_to"] = self.rename_to
        if self.currency:
            out["currency"] = self.currency
        if self.ops:
            out["ops"] = [op_to_compact(op) for op in self.ops]
        return out

    @classmethod
    def from_dict(cls, source: str, raw: Any) -> ColumnRecipe:
        if raw is None:
            return cls(source=source)
        if not isinstance(raw, dict):
            raise RecipeError(f"Column {source!r} must map to a mapping, got {type(raw).__name__}.")

        rename_to = raw.get("rename_to")
        if rename_to is not None and (not isinstance(rename_to, str) or not rename_to.strip()):
            raise RecipeError(
                f"Column {source!r} rename_to must be a non-empty string, got {rename_to!r}."
            )
        ops: list[Op] = []

        # 1) explicit ops list
        raw_ops = raw.get("ops", []) or []
        if isinstance(raw_ops, (str, dict)):
            raw_ops = [raw_ops]  # `ops: strip_whitespace` is a one-op list
        if isinstance(raw_ops, (list, tuple)):
            raw_ops = _fuse_scalar_arguments(list(raw_ops))
        for entry in raw_ops:
            ops.append(_parse_op_entry(entry, scope="column", where=f"column {source!r}"))

        # 2) README-style sibling ops (e.g. `parse_date:` next to `rename_to:`)
        for key, value in raw.items():
            if key in _COLUMN_RESERVED:
                continue
            spec = _lookup_op(key, where=f"column {source!r}")
            if spec.scope != "column":
                raise RecipeError(f"Op {key!r} in column {source!r} is not a column op.")
            ops.append(normalize_op(key, value))

        currency = raw.get("currency")
        if currency is not None:
            if not isinstance(currency, str) or currency.upper() not in _KNOWN_CODES:
                raise RecipeError(f"Column {source!r} currency must be a supported ISO code, got {currency!r}.")
            currency = currency.upper()
        return cls(source=source, rename_to=rename_to, ops=ops, currency=currency)


@dataclass
class Recipe:
    """A complete, replayable cleaning plan."""

    version: int = RECIPE_VERSION
    columns: list[ColumnRecipe] = field(default_factory=list)
    frame_ops: list[Op] = field(default_factory=list)
    validations: list[ValidationRule] = field(default_factory=list)
    source_fingerprint: dict | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    #: Optional read/selection binding (sheet, columns, nrows, skiprows, and — from
    #: the read-time format corrector — delimiter/encoding). Present => recipe v2.
    read: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        # YAML serializes columns as a mapping. Two plans for the same
        # source would lose one plan on save and undercount parse losses.
        seen: set[str] = set()
        for col in self.columns:
            if col.source in seen:
                raise RecipeError(
                    f"Duplicate recipe source {col.source!r}. Combine its operations in one column."
                )
            seen.add(col.source)

    # -- equality ----------------------------------------------------------
    def __eq__(self, other: object) -> bool:
        """Two recipes are equal when they *serialise* identically.

        A planner leaves default parameters out and the loader fills them in, so the
        field-by-field comparison a dataclass gives would call a recipe unequal to
        its own save/load round trip. The canonical form is what is committed to git.
        """
        if not isinstance(other, Recipe):
            return NotImplemented
        return self.to_dict() == other.to_dict()

    __hash__ = None  # type: ignore[assignment]  # mutable, like the dataclass default

    # -- convenience -----------------------------------------------------
    def column(self, source: str) -> ColumnRecipe | None:
        for c in self.columns:
            if c.source == source:
                return c
        return None

    @property
    def dedup_op(self) -> Op | None:
        for op in self.frame_ops:
            if op.name == "dedup":
                return op
        return None

    def rename_map(self) -> dict[str, str]:
        return {c.source: c.rename_to for c in self.columns if c.rename_to}

    # -- serialisation ---------------------------------------------------
    def to_dict(self) -> dict:
        """Canonical dict form (block-style, README-shaped)."""
        # A recipe stays v1 unless it carries a read: section, so plain recipes remain
        # readable by older builds (forward-compat) and existing round-trips are stable.
        out: dict[str, Any] = {"version": 2 if self.read else 1}
        if self.read:
            out["read"] = dict(self.read)
        if self.source_fingerprint is not None:
            out["source_fingerprint"] = self.source_fingerprint
        if self.columns:
            out["columns"] = {c.source: c.to_dict() for c in self.columns}
        # Top-level dedup is a shorthand for the *first* frame op.
        frame_ops = self.frame_ops
        if frame_ops and frame_ops[0].name == "dedup":
            compact = op_to_compact(frame_ops[0])
            out["dedup"] = compact["dedup"] if isinstance(compact, dict) else True
            frame_ops = frame_ops[1:]
        if frame_ops:
            out["frame_ops"] = [op_to_compact(op) for op in frame_ops]
        if self.validations:
            out["validate"] = [v.to_dict() for v in self.validations]
        if self.meta:
            out["meta"] = self.meta
        return out

    def to_yaml(self) -> str:
        data = self.to_dict()
        header = (
            "# CleanFrame recipe — generated by CleanFrame, edited by you, owned by git.\n"
            f"# Docs: https://github.com/inboxpraveen/Cleanframe/wiki  |  format "
            f"v{data['version']}\n"
        )
        body = yaml.safe_dump(
            data,
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
            width=100,
        )
        return header + body

    def save(self, path: str | Path) -> Path:
        return write_text(path, self.to_yaml())

    @classmethod
    def from_dict(cls, raw: dict) -> Recipe:
        if not isinstance(raw, dict):
            raise RecipeError("A recipe must be a mapping at the top level.")
        if "sheets" in raw or "workbook" in raw:
            raise RecipeError(
                "This looks like a workbook recipe (it has a 'sheets' block). "
                "Load it with cleanframe.WorkbookRecipe.load() / cleanframe.load_recipe()."
            )

        raw_version = raw.get("version", RECIPE_VERSION)
        if isinstance(raw_version, bool):
            raise RecipeError(f"Recipe 'version' must be an integer, got {raw_version!r}.")
        try:
            version = int(raw_version)
        except (TypeError, ValueError) as exc:
            raise RecipeError(
                f"Recipe 'version' must be an integer, got {raw_version!r}."
            ) from exc
        if version not in (1, 2):
            raise RecipeError(
                f"Unsupported recipe version {version}. This build reads v1 and v2."
            )

        read = raw.get("read")
        if read is not None and not isinstance(read, dict):
            raise RecipeError("The recipe 'read' section must be a mapping of read options.")
        if read:
            unknown_read = sorted(str(k) for k in read if str(k) not in _READ_KEYS)
            if unknown_read:
                raise RecipeError(
                    f"Unknown key(s) {unknown_read} in the recipe 'read' section. "
                    f"Valid keys: {sorted(_READ_KEYS)}."
                )

        columns: list[ColumnRecipe] = []
        raw_columns = raw.get("columns", {}) or {}
        if isinstance(raw_columns, dict):
            for source, spec in raw_columns.items():
                columns.append(ColumnRecipe.from_dict(str(source), spec))
        elif isinstance(raw_columns, list):
            for spec in raw_columns:
                if not isinstance(spec, dict) or not (spec.get("source") or spec.get("name")):
                    raise RecipeError("List-form columns need a 'source' (or 'name') key.")
                source = str(spec.get("source") or spec.get("name"))
                columns.append(ColumnRecipe.from_dict(source, spec))
        else:
            raise RecipeError("'columns' must be a mapping or a list.")

        frame_ops: list[Op] = []
        # Top-level `dedup:` sugar (bare list, mapping, or `true`).
        dv = raw.get("dedup")
        if dv is not None and dv is not False:
            frame_ops.append(normalize_op("dedup", None if dv is True else dv))
        raw_frame_ops = raw.get("frame_ops", []) or []
        if isinstance(raw_frame_ops, (list, tuple)):
            raw_frame_ops = _fuse_scalar_arguments(list(raw_frame_ops))
        for entry in raw_frame_ops:
            frame_ops.append(_parse_op_entry(entry, scope="frame", where="frame_ops"))

        validations = [ValidationRule.from_dict(v) for v in raw.get("validate", []) or []]

        known_top = {
            "version", "source_fingerprint", "columns", "dedup", "frame_ops",
            "validate", "meta", "read",
        }
        unknown = set(raw) - known_top
        if unknown:
            raise RecipeError(f"Unknown top-level recipe key(s): {sorted(unknown)}.")

        meta = raw.get("meta", {}) or {}
        if not isinstance(meta, dict):
            raise RecipeError(f"The recipe 'meta' section must be a mapping, got {meta!r}.")
        # Older generated recipes wrote the sole currency only in the output label.
        # Recover unambiguous numeric plans without guessing for human-authored recipes.
        author = str(meta.get("generated_by", ""))
        if author == "rules" or author.startswith("llm:"):
            for col in columns:
                if col.currency is None and col.parses_amount():
                    col.currency = col.named_currency()

        return cls(
            version=version,
            columns=columns,
            frame_ops=frame_ops,
            validations=validations,
            source_fingerprint=raw.get("source_fingerprint"),
            meta=meta,
            read=read,
        )

    @classmethod
    def from_yaml(cls, text: str) -> Recipe:
        return cls.from_dict(load_yaml(text, error=RecipeError, what="recipe"))

    @classmethod
    def load(cls, path: str | Path) -> Recipe:
        path = Path(path)
        if not path.exists():
            raise RecipeError(f"Recipe not found: {path}")
        return cls.from_yaml(read_text(path))

    def stamp_meta(self, **kv: Any) -> Recipe:
        self.meta.setdefault("created_with", f"cleanframe {__version__}")
        self.meta.update({k: v for k, v in kv.items() if v is not None})
        return self


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _op_requires_a_value(name: str) -> bool:
    """True when the op cannot be written bare, e.g. ``cast`` needs a target."""
    spec = OP_REGISTRY.get(name)
    if spec is None or spec.coerce is None:
        return False
    try:
        spec.coerce(None)
    except Exception:  # noqa: BLE001 - any refusal means a value is required
        return True
    return False


def _fuse_scalar_arguments(entries: list) -> list:
    """Join ``["cast", "float"]`` into ``[{"cast": "float"}]``.

    Models regularly write an op and its single argument as two list items. The
    pairing is only applied when the first name cannot stand alone and the next
    item is not itself an op name, so an ordinary two-op list is untouched.
    """
    out: list = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        following = entries[index + 1] if index + 1 < len(entries) else None
        pairable = (
            isinstance(entry, str)
            and entry in OP_REGISTRY
            and _op_requires_a_value(entry)
            and isinstance(following, (str, int, float))
            and not isinstance(following, bool)
            and not (isinstance(following, str) and following in OP_REGISTRY)
        )
        if pairable:
            out.append({entry: following})
            index += 2
            continue
        out.append(entry)
        index += 1
    return out


def _lookup_op(name: str, where: str):
    try:
        return get_op(name)
    except RecipeError as exc:
        raise RecipeError(f"In {where}: {exc}") from exc


def _parse_op_entry(entry: Any, scope: str, where: str) -> Op:
    """Parse one op from the compact form (bare string, single-key mapping, or the
    ``[name]`` / ``[name, params]`` array shape some LLMs emit)."""
    if isinstance(entry, str):
        name, value = entry, None
    elif isinstance(entry, dict):
        if len(entry) != 1:
            raise RecipeError(
                f"In {where}: each op mapping must have exactly one key, got {sorted(entry)}."
            )
        name, value = next(iter(entry.items()))
    elif isinstance(entry, (list, tuple)) and 1 <= len(entry) <= 2 and isinstance(entry[0], str):
        # Lenient: models frequently write ops as ["remove_symbols", [","]] arrays.
        name = entry[0]
        value = entry[1] if len(entry) == 2 else None
    else:
        raise RecipeError(f"In {where}: op must be a string or single-key mapping, got {entry!r}.")

    spec = _lookup_op(name, where)
    if spec.scope != scope:
        raise RecipeError(f"In {where}: op {name!r} is a {spec.scope} op, expected {scope}.")
    return normalize_op(name, value)


__all__ = ["Recipe", "ColumnRecipe", "ValidationRule", "RECIPE_VERSION"]
