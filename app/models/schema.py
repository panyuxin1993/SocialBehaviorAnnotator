from __future__ import annotations

from dataclasses import dataclass


ROLE_COLUMNS = [
    "initiator",
    "victim",
    "winner",
    "loser",
    "intervenor",
    "observer",
]

AMBIGUOUS_EVENT_TYPE_COLUMN = "ambiguous_event_type"
AMBIGUOUS_INITIATION_COLUMN = "ambiguous_initiation_role"
AMBIGUOUS_OUTCOME_COLUMN = "ambiguous_outcome_role"

# Navigator filter keys mapped to the annotation columns they review.
AMBIGUITY_FILTER_COLUMNS = {
    "event_type": AMBIGUOUS_EVENT_TYPE_COLUMN,
    "initiation_role": AMBIGUOUS_INITIATION_COLUMN,
    "outcome_role": AMBIGUOUS_OUTCOME_COLUMN,
}

ANNOTATION_COLUMNS = [
    "event_id",
    "date",
    "start_time",
    "end_time",
    "ts_start",
    "ts_end",
    "type",
    "location",
    *ROLE_COLUMNS,
    AMBIGUOUS_EVENT_TYPE_COLUMN,
    AMBIGUOUS_INITIATION_COLUMN,
    AMBIGUOUS_OUTCOME_COLUMN,
    "other_notes",
]

METADATA_COLUMNS = ["animal_names", "id_images_dir"]


def is_true_flag(value: object) -> bool:
    """True only for a boolean ``True`` or the text ``true`` (any case)."""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() == "true"


def role_cell_assigned(value: object) -> bool:
    if value is None:
        return False
    text = str(value).strip()
    return bool(text) and text.lower() not in {"nan", "nat", "none"}


def ambiguity_cells(
    *,
    event_type_ambiguous: bool,
    initiation_ambiguous: bool,
    outcome_ambiguous: bool,
    winner_or_loser_assigned: bool,
) -> tuple[str, str, str]:
    """Return event-type, initiation, and outcome ambiguity cell text.

    Event type and initiation are ``TRUE`` when marked ambiguous and ``FALSE``
    otherwise. Outcome is ``TRUE`` when marked ambiguous, ``FALSE`` when a
    winner or loser is assigned, and blank when neither is assigned.
    """
    event_type = "TRUE" if event_type_ambiguous else "FALSE"
    initiation = "TRUE" if initiation_ambiguous else "FALSE"
    if outcome_ambiguous:
        outcome = "TRUE"
    elif winner_or_loser_assigned:
        outcome = "FALSE"
    else:
        outcome = ""
    return event_type, initiation, outcome


@dataclass(frozen=True)
class AnnotationSchema:
    annotation_sheet_name: str = "annotations"
    metadata_sheet_name: str = "metadata"

