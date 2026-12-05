"""Reminder text. Rendered at SEND time (not planning time) so a renamed payee
or changed amount shows up in the very next reminder."""

from datetime import date

LABELS = {"cook": "Cook", "cleaner": "Cleaner", "driver": "Driver", "dog_walker": "Dog walker",
          "rent": "Rent", "electricity": "Electricity", "other": "Other"}
SYMBOLS = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£"}


def _indian_grouping(n: int) -> str:
    """12345678 -> '1,23,45,678' (lakh/crore grouping)."""
    s = str(n)
    if len(s) <= 3:
        return s
    head, tail = s[:-3], s[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return ",".join([head, *groups, tail]) if head else ",".join([*groups, tail])


def format_money(minor: int, currency: str) -> str:
    major, paise = divmod(minor, 100)
    whole = _indian_grouping(major) if currency == "INR" else f"{major:,}"
    return f"{SYMBOLS.get(currency, currency + ' ')}{whole}{f'.{paise:02d}' if paise else ''}"


def render_message(*, job_kind: str, ob_kind: str, category: str, payee_name: str,
                   amount_minor: int | None, currency: str, due_date: date) -> str:
    amount = "" if amount_minor is None else f"{format_money(amount_minor, currency)} "
    label = LABELS.get(category, category)
    what = (f"{amount}salary for {payee_name} ({label})" if ob_kind == "salary"
            else f"{amount}{label.lower()} bill for {payee_name}")
    when = f"{due_date:%a}, {due_date.day} {due_date:%b}"

    if job_kind == "due_day":
        return f"Due today: {what}."
    if job_kind == "overdue":
        return f"Overdue: {what} was due on {when}. Mark it paid once done."
    if job_kind.startswith("before_"):
        days = int(job_kind.removeprefix("before_").removesuffix("d"))
        return f"Coming up: {what} is due in {days} day{'' if days == 1 else 's'} ({when})."
    return f"Reminder: {what} is due on {when}."  # snooze
