"""Keep primary Telegram sign-in separate from optional saved-account verification."""

def select_login_view(accounts, requested="", method="", switch=False):
    selected = next((account for account in accounts if str(account["id"]) == requested), None)
    if selected is not None:
        return "verify", "code", selected
    if switch and not requested:
        return "choose", "", None
    return "new", "code" if method == "code" else "telegram", None
