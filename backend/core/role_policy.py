"""Shared role/page policy for legacy and native applications."""
ROLE_PERMISSION_DEFAULTS = {
    "agent": ["overview","cases","missed","kurtex_intelligence","fleet","fleet_intel","parts_manual","ai_assistant","report_issue","my_profile"],
    "super_admin": ["overview","cases","missed","leaderboard","kurtex_intelligence","trends","comparison","fleet","fleet_intel","parts_manual","ai_assistant","agents","shifts","users","bot_issues","report_issue","my_profile"],
    "developer": ["overview","cases","missed","leaderboard","kurtex_intelligence","trends","comparison","fleet","fleet_intel","parts_manual","ai_assistant","ai_knowledge","agents","shifts","bot_issues","report_issue","users","developer","my_profile"],
}
ROLE_PERMISSION_PAGES = ["overview","cases","missed","leaderboard","kurtex_intelligence","trends","comparison","fleet","fleet_intel","parts_manual","ai_assistant","ai_knowledge","agents","shifts","users","bot_issues","report_issue"]

