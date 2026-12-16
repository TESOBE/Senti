"""The ISO/IEC 27001:2022 Annex A controls about code, what every run that finds problems is told about them, and how a run's answer is read (iso27001.py uses them). Apart from iso27001.py so the store and the prompts can import them."""

import re

# The controls of Annex A that code can meet or break: number, name (as ISO/IEC 27001:2022 gives it), and what it
# means in code, for the prompt and the page
CONTROLS = (
    ("A.5.30", "ICT readiness for business continuity",
     "timeouts, retries, health checks, and behaving sensibly when something the service needs is down (where ISO 22301 meets ISO 27001)"),
    ("A.5.33", "Protection of records", "records such as audit trails that can be changed, lost or deleted when they must be kept"),
    ("A.5.34", "Privacy and protection of PII", "personal data collected, kept or shown beyond what is needed"),
    ("A.8.2", "Privileged access rights", "a Role, administrator right or other privilege that is missing, too broad or not checked"),
    ("A.8.3", "Information access restriction",
     "data reachable by someone who should not reach it, such as a record not checked against the bank, account or owner in the path"),
    ("A.8.4", "Access to source code", "source code, build or release files readable or changeable by more people than need it"),
    ("A.8.5", "Secure authentication", "logins, tokens, sessions and their checks"),
    ("A.8.6", "Capacity management", "work that grows without limit, slow queries and resources that run out under load"),
    ("A.8.8", "Management of technical vulnerabilities", "known vulnerabilities in dependencies, images or the platform"),
    ("A.8.9", "Configuration management", "unsafe defaults, debug switched on, open CORS, settings that weaken security"),
    ("A.8.10", "Information deletion", "data that is not deleted when it should be, or deleted incompletely"),
    ("A.8.11", "Data masking", "secrets or personal data not masked where they are shown or logged"),
    ("A.8.12", "Data leakage prevention", "data exposed in responses, errors, logs or messages to those who should not have it"),
    ("A.8.15", "Logging", "security events that are not logged, or logs that hold what they must not"),
    ("A.8.16", "Monitoring activities", "errors, failures and abuse that go unnoticed, metrics and alerts missing"),
    ("A.8.24", "Use of cryptography", "weak or breakable algorithms, keys and secrets handled badly"),
    ("A.8.25", "Secure development life cycle", "build, CI and release steps that let unsafe changes through"),
    ("A.8.26", "Application security requirements", "input not validated, wrong status codes or errors, a rule of the API not kept"),
    ("A.8.27", "Secure system architecture and engineering principles", "a design that cannot be made safe by fixing one place"),
    ("A.8.28", "Secure coding", "a coding mistake that a safe coding practice would prevent, when no control above fits better"),
    ("A.8.29", "Security testing in development and acceptance", "security rules no test checks"),
    ("A.8.31", "Separation of development, test and production environments", "test or development behaviour reachable in production"),
    ("A.8.32", "Change management", "changes that bypass review, or break callers without warning"),
    ("A.8.33", "Test information", "real personal or secret data in tests and test fixtures"),
)
NAMES = {number: name for number, name, _ in CONTROLS}
NONE = "-"  # judged, and no control fits: kept so it is not asked again
NUMBER = re.compile(r"\b(?:A\s*\.?\s*)?([58])\.(\d{1,2})\b")
PROMPT = ("About ISO/IEC 27001:2022, in any service: name the Annex A control each finding relates to as `iso_control`, "
          "its number only (\"A.8.3\"), or \"none\" when none fits. The bar for a finding stays where it is: a control "
          "is a label, never a reason to report something. The controls about code:\n"
          + "\n".join(f"- {number} {name}: {about}" for number, name, about in CONTROLS))


def control_of(value) -> str | None:
    """A control's number from what a run wrote ("A.8.3", "8.3", "A.8.3 Information access restriction"), NONE for
    "none", or None when it names no control of CONTROLS (not judged)."""
    text = str(value or "").strip()
    if not text:
        return None
    if text.lower() in ("none", "-", "n/a"):
        return NONE
    m = NUMBER.search(text)
    number = f"A.{m.group(1)}.{m.group(2)}" if m else None
    return number if number in NAMES else None
