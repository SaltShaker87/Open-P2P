"""Guess the request type from the UR nurse's message (spec section 11). The advisor confirms."""

from __future__ import annotations

import re

from advisor_prep.models import RequestType

_RULES: list[tuple[RequestType, list[str]]] = [
    (
        RequestType.DENIAL,
        [
            r"\bdenial\b",
            r"\bdenied\b",
            r"\bdenies\b",
            r"\bpeer[- ]to[- ]peer\b",
            r"\bp2p\b",
            r"\bappeal\b",
            r"\badverse determination\b",
        ],
    ),
    (RequestType.RECERT, [r"\brecert", r"\bre-cert", r"\bcertification\b", r"\blong stay\b"]),
    (
        RequestType.INPATIENT_TO_OBS,
        [
            r"\bcondition code 44\b",
            r"\bcc ?44\b",
            r"\b(?:change|convert|downgrade|switch)\w*\b.{0,40}\b(?:obs|observation)\b",
            r"\binpatient to (?:obs|observation)\b",
        ],
    ),
    (
        RequestType.CONTINUED_STAY,
        [
            r"\bcontinued stay\b",
            r"\bcontinue(?:d)? (?:stay|inpatient)\b",
            r"\bconcurrent review\b",
            r"\blength of stay\b",
            r"\bstill (?:need|require)",
        ],
    ),
    (
        RequestType.ADMISSION_STATUS,
        [
            r"\badmission status\b",
            r"\binpatient (?:vs\.?|versus|or) (?:obs|observation)\b",
            r"\b(?:obs|observation) (?:vs\.?|versus|or) inpatient\b",
            r"\bstatus review\b",
            r"\bdoes not meet\b.{0,30}\binpatient\b",
            r"\binpatient status\b",
            r"\bsecondary review\b",
        ],
    ),
]


def guess_request_type(message: str) -> RequestType:
    low = message.lower()
    for rtype, pats in _RULES:
        if any(re.search(p, low) for p in pats):
            return rtype
    return RequestType.OTHER
