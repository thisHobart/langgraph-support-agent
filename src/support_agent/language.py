"""Language selection for the demo's canned support messages."""

import re

_HAN = re.compile(r"[\u3400-\u9fff]")


def uses_chinese(text: str) -> bool:
    return _HAN.search(text) is not None


def chinese_amount(amount: object, currency: str) -> str:
    unit = "欧元" if currency == "EUR" else currency
    return f"{amount} {unit}"
