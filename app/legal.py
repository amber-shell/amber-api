"""Version of the service rules the user accepts on first visit.

The rules text changed (the window on the frontend, amber-app/app/lib/terms.js) -> bump TERMS_VERSION: everyone who
accepted the old version sees the window again, and users.terms_version gets the new one. Format - revision date,
YYYY-MM-DD. The rules text is a draft for now; the final text is written/reviewed by a lawyer.
"""
TERMS_VERSION = "2026-11-21"   # a new date - when the meaning of the rules changes
