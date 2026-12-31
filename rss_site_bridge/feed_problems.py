"""Explain a failed refresh in plain words, with the one step most likely to fix it."""
import re


def explain(profile, category: str) -> dict[str, str]:
    """Return a title, text and action: allow, address, assistant or retry. The recorded error stays available as detail."""
    error = profile.last_error
    status = re.search(r"http error: (\d{3})", error, re.IGNORECASE)
    code = int(status[1]) if status else 0

    def problem(title: str, text: str, action: str) -> dict[str, str]:
        return dict(title=title, text=text, action=action, host=profile.blocked_link_host if action == "allow" else "", detail=error)

    if category == "link_blocked" and profile.blocked_link_host:
        return problem("The links go to a new address.",
                       f"This site now sends its links to {profile.blocked_link_host}. Nightfeed blocks other addresses until you say they’re fine.", "allow")
    if code in {404, 410}:
        return problem("The page is gone.", "The site no longer has a page at this address. Find the new one and paste it below.", "address")
    if code in {401, 403, 429}:
        return problem("The site turned Nightfeed away.", "It may be blocking automatic visits or asking for a pause. Checking again later often works.", "retry")
    if category in {"selector", "extraction"}:
        return problem("The page looks different now.", "The site changed its layout, so Nightfeed can’t find the items on it.", "assistant")
    if category == "http_status" or "connection error" in error.lower() or "timed out" in error.lower():
        return problem("The site isn’t answering.", "This is usually on their side and clears up by itself.", "retry")
    if "expected html" in error.lower() or "response limit" in error.lower():
        return problem("This isn’t a page Nightfeed can read.", "The address opens a file or a very large page. Paste the address of the page that lists the items.", "address")
    return problem("The last check didn’t work.", "Try again. If it keeps happening, the details below say what went wrong.", "retry")


def explain_page(category: str, error: str = "") -> dict[str, object]:
    """Explain why a pasted page can't be followed yet. ``set_up`` offers the assistant and the manual editor."""
    def problem(title: str, text: str, set_up: bool = False) -> dict[str, object]:
        return dict(title=title, text=text, set_up=set_up, detail=error)

    if category == "address":
        return problem("That isn’t a web address.", "Paste the full address of the page, such as https://example.com/news.")
    if re.search(r"http error: (404|410)", error, re.IGNORECASE):
        return problem("There’s no page at this address.", "Check the address, or open the page in your browser and copy it from there.")
    if re.search(r"http error: (401|403|429)", error, re.IGNORECASE):
        return problem("The site turned Nightfeed away.", "It may block automatic visits, or want to know that you’re human. Open it in Safe Browser, answer what it asks, then try again. If it has an RSS feed, you can paste that address instead.")
    if "expected html" in error.lower() or "response limit" in error.lower():
        return problem("This isn’t a page Nightfeed can read.", "The address opens a file or a very large page. Paste the page that lists the items.")
    if category in {"http_status", "fetch"} or "timed out" in error.lower():
        return problem("The site isn’t answering.", "Check the address, or try again in a few minutes.")
    return problem("No list found on this page.", "Try the page that lists the newest items, or set it up another way.", True)
