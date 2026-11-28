from rapidfuzz.fuzz import WRatio


def match_score(original: str, candidate: str) -> float:
    if not original or not candidate:
        return 0.0
    return round(float(WRatio(original.lower(), candidate.lower())), 1)


def classify(score: float) -> str:
    if score >= 90:
        return "accepted"
    if score >= 70:
        return "pending"
    return "rejected"
