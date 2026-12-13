"""Phase 5: remediation loop (PROJECT.md §5.6–5.7).

verified diagnosis → planner → pre-flight safety check → human approval
→ executor (as the sentinel-remediator ServiceAccount) → recovery verifier
→ resolved | rolled back + escalated.
"""
