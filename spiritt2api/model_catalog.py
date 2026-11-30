"""Catalog-derived thinking aliases; never split arbitrary model names heuristically."""
from collections import defaultdict
from dataclasses import dataclass
import re


@dataclass(frozen=True)
class Selection:
    model: dict
    effort: str | None = None

    @property
    def base_id(self):
        return self.model["providerID"] + "/" + self.model["modelID"]


def levels(model):
    values = model.get("thinkingLevels")
    if not isinstance(values, list):
        return []
    return list(dict.fromkeys(v for v in values if isinstance(v, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", v)))


def model_index(models):
    # Real upstream IDs always win, including native names ending in -high etc.
    index = {m["providerID"] + "/" + m["modelID"]: Selection(m) for m in models}
    candidates = defaultdict(dict)
    for base, selection in list(index.items()):
        model = selection.model
        if model.get("directChatAuthoritative") and not model.get("directChat"):
            continue
        short = model["modelID"].rsplit("/", 1)[-1]
        for effort in levels(model):
            alias = Selection(model, effort)
            for name in (base + "-" + effort, short + "-" + effort):
                candidates[name][(base, effort)] = alias
    for name, choices in candidates.items():
        # An ambiguous short alias is omitted, not routed to an arbitrary provider.
        if name not in index and len(choices) == 1:
            index[name] = next(iter(choices.values()))
    return index


def public_models(models):
    output = []
    for name, selection in model_index(models).items():
        row = {"id": name, "object": "model", "created": 0, "owned_by": "spiritt",
               "direct_chat": selection.model.get("directChat", False),
               "base_model": selection.base_id, "thinking_levels": levels(selection.model)}
        if selection.effort is not None:
            row["reasoning_effort"] = selection.effort
        output.append(row)
    return output


def effective_effort(selection, requested=None):
    supported = levels(selection.model)
    if selection.effort is not None:
        return selection.effort  # A suffixed model explicitly fixes its thinking level.
    if requested in supported:
        return requested
    default = selection.model.get("defaultEffort")
    if default in supported:
        return default
    if "low" in supported:
        return "low"
    return supported[0] if supported else "off"
