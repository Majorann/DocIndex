"""Extract explicitly evidenced Russian document details from a text fragment."""

import re
from datetime import date


_SPACE = r"[^\S\r\n]"
_SEP = rf"{_SPACE}{{0,8}}(?:[:=№]{_SPACE}{{0,8}})?"
_LINE = r"[^\r\n;]{1,240}"
_NUMBER = r"[\w]+(?:[./\-–][\w]+)*"
_AMOUNT = r"[0-9]{1,15}(?:[ \u00a0\u202f][0-9]{3}){0,4}(?:[,.][0-9]{1,2})?"
_CURRENCY = r"(?:рублей|рубля|рубль|руб\.?|RUB|₽|USD|доллар(?:ов|а)?(?: США)?|\$|EUR|евро|€|CNY|юан(?:ей|я|ь))"
_MONTHS = (
    "января февраля марта апреля мая июня июля августа сентября октября ноября декабря"
).split()
_ROLE = r"генеральный директор|директор|главный бухгалтер|представитель|подписант"
# Every party rule below needs a quote, a role label, an identifier label or a field delimiter.
# Keep this inexpensive guard in sync with the rules when adding new kinds of party.
PARTY_FIELDS = ("organizations", "parties", "inn", "ogrn", "ogrnip", "persons")
_PARTY_HINT = re.compile(rf'[«"“:=]|\b(?:ИНН|ОГРН|Ф\.?И\.?О|{_ROLE})', re.I)
_NAME_PART = r"[А-ЯЁ][а-яё]{1,39}(?:-[А-ЯЁ][а-яё]{1,39})?"
_NAME = rf"{_NAME_PART}{_SPACE}+(?:(?:{_NAME_PART}{_SPACE}+{_NAME_PART})|(?:[А-ЯЁ]\.{_SPACE}{{0,4}}[А-ЯЁ]\.))"


def _label(label: str, value: str) -> str:
    return rf"\b(?:{label}){_SEP}(?P<value>{value})"


def _digits(lengths: tuple[int, ...]) -> str:
    alternatives = "|".join(rf"[0-9]{{{length}}}" for length in lengths)
    return rf"(?:{alternatives})(?!\w)"


_RULES = (
    ("inn", _label(r"ИНН(?:/КПП)?", _digits((10, 12)))),
    ("kpp", _label("КПП", _digits((9,)))),
    ("kpp", rf"\bИНН/КПП{_SEP}[0-9]{{10}}{_SPACE}{{0,4}}/{_SPACE}{{0,4}}(?P<value>{_digits((9,))})"),
    ("ogrn", _label("ОГРН", _digits((13,)))),
    ("ogrnip", _label("ОГРНИП", _digits((15,)))),
    ("bik", _label("БИК", _digits((9,)))),
    ("settlement_account", _label(r"расч[её]тный сч[её]т|р\s*/\s*с\.?|р\.\s*с\.", _digits((20,)))),
    ("correspondent_account", _label(r"корреспондентский сч[её]т|корр\.? сч[её]т|к\s*/\s*с\.?", _digits((20,)))),
    ("bank", _label(r"(?:наименование|название) банка|банк получателя|банк(?=[ \t]*[:=])", _LINE)),
    ("organizations", rf'\b(?P<value>(?:ООО|АО|ПАО|ЗАО|ОАО|НКО|АНО|ФГУП|ГУП|МУП|ФГБУ|ГБУ){_SPACE}{{0,8}}(?:«[^»\r\n]{{1,180}}»|"[^"\r\n]{{1,180}}"|“[^”\r\n]{{1,180}}”))'),
    ("persons", _label(rf"Ф\.?И\.?О\.?|{_ROLE}", _NAME + r"(?![\w-])")),
    ("roles", rf"\b(?P<value>{_ROLE})(?={_SEP}{_NAME}(?![\w-]))"),
    ("dates", rf"(?<![\w.\-/])(?P<value>[0-9]{{1,2}}(?P<separator>[./-])[0-9]{{1,2}}(?P=separator)[0-9]{{4}}|[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}|[0-9]{{1,2}}{_SPACE}{{1,8}}(?:{'|'.join(_MONTHS)}){_SPACE}{{1,8}}[0-9]{{4}})(?![\w.\-/][0-9]|[\w\-/])"),
    ("contract_numbers", rf"\b(?:договор(?:а|у|ом)?|контракт(?:а|у|ом)?|соглашени[ея])(?:[ \t]+(?:поставки|аренды|подряда|оказания услуг|купли-продажи))?{_SPACE}{{0,8}}№{_SPACE}{{0,8}}(?P<value>{_NUMBER})"),
    ("document_numbers", rf"№{_SPACE}{{0,8}}(?P<value>{_NUMBER})"),
    ("amounts", rf"(?<![\w,.])(?P<value>{_AMOUNT}){_SPACE}{{0,8}}(?P<currency>{_CURRENCY})(?!\w)"),
    ("currency", rf"(?<![\w,.]){_AMOUNT}{_SPACE}{{0,8}}(?P<value>{_CURRENCY})(?!\w)"),
    ("vat_rate", _label(r"(?:ставка\s+)?НДС", r"(?:[0-9]{1,2}(?:[,.][0-9]{1,2})?[ \t]{0,4}%)")),
    ("vat_rate", r"\b(?P<value>без[ \t]{1,4}НДС)\b"),
    ("vat_amount", _label(r"(?:сумма\s+)?НДС", rf"{_AMOUNT}(?={_SPACE}{{0,8}}(?P<currency>{_CURRENCY})(?!\w))")),
    ("email", r"(?<![\w.+%-])(?P<value>[A-Z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Z0-9-]{1,63}(?:\.[A-Z0-9-]{1,63}){0,6}\.[A-Z]{2,63})(?![\w-])"),
    ("phone", rf"(?<![\w+])(?P<value>(?:\+7|8){_SPACE}{{0,4}}(?:\([0-9]{{3}}\)|[0-9]{{3}})[ \t.-]{{0,4}}[0-9]{{3}}[ \t.-]{{0,4}}[0-9]{{2}}[ \t.-]{{0,4}}[0-9]{{2}})(?!\w)"),
    ("address", _label(r"(?:юридический |почтовый |фактический )?адрес(?: местонахождения| регистрации)?(?=[ \t]*[:=])", _LINE)),
    ("contract_term", _label(r"срок (?:действия (?:договора|контракта)|исполнения|поставки|выполнения работ)(?=[ \t]*[:=])", _LINE)),
    ("contract_subject", _label(r"предмет(?: договора| контракта| соглашения)?(?=[ \t]*[:=])", _LINE)),
    ("payment_term", _label(r"срок оплаты(?=[ \t]*[:=])", _LINE)),
    ("document_status", _label(r"статус(?: документа| договора)?(?=[ \t]*[:=])", _LINE)),
    ("parties", rf"\b(?P<role>поставщик|покупатель|исполнитель|заказчик|подрядчик|арендатор|арендодатель)[ \t]*[:=][ \t]*(?P<value>{_LINE})"),
)

FIELDS = tuple(dict.fromkeys(field for field, _ in _RULES))
_PATTERNS = tuple((field, re.compile(pattern, re.IGNORECASE)) for field, pattern in _RULES)
_INLINE_LABEL = re.compile(
    r"[ \t]+(?=(?:ИНН|КПП|ОГРН(?:ИП)?|БИК|(?:р|к)/с|"
    r"(?:юридический |почтовый |фактический )?адрес|"
    r"предмет(?: договора| контракта| соглашения)?|"
    r"срок (?:действия (?:договора|контракта)|исполнения|поставки|выполнения работ)|"
    r"срок оплаты|статус(?: документа| договора)?|поставщик|покупатель|исполнитель|заказчик|подрядчик|"
    r"арендатор|арендодатель|тел(?:ефон)?\.?|e-?mail)[ \t]*[:=])",
    re.IGNORECASE,
)


def _normalize(field: str, raw: str) -> str | None:
    value = " ".join(raw.split())
    if field == "dates":
        try:
            if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                return date.fromisoformat(value).isoformat()
            parts = re.split(r"[./\- ]", value.lower())
            day, month, year = parts
            month_number = int(month) if month.isascii() else _MONTHS.index(month) + 1
            return date(int(year), month_number, int(day)).isoformat()
        except ValueError:
            return None
    if field in {"amounts", "vat_amount", "vat_rate"} and value.lower() != "без ндс":
        return value.replace(" ", "").replace(",", ".")
    if field == "currency":
        token = value.lower().rstrip(".")
        if token in {"₽", "rub"} or token.startswith("руб"):
            return "RUB"
        if token in {"$", "usd"} or token.startswith("доллар"):
            return "USD"
        if token.startswith("юан"):
            return "CNY"
        return "EUR" if token in {"€", "евро"} else token.upper()
    if field == "phone":
        return "+7" + re.sub(r"[^0-9]", "", value)[1:]
    if field == "email":
        local, domain = value.rsplit("@", 1)
        if local.startswith(".") or local.endswith(".") or ".." in local:
            return None
        if any(part.startswith("-") or part.endswith("-") for part in domain.split(".")):
            return None
        return local + "@" + domain.lower()
    return value


_AMOUNT_ROLES = {
    "vat": r"(?:сумма\s+)?ндс(?:\s+\d{1,2}\s*%)?|vat",
    "contract_total": r"(?:цена|сумма|стоимость)\s+(?:договора|контракта)|contract\s+(?:total|value)",
    "advance": r"аванс(?:овый\s+плат[её]ж)?|предоплата|advance\s+payment",
    "due": r"(?:итого\s+|всего\s+)?к\s+оплате|amount\s+due",
    "paid": r"оплачено|уплачено|amount\s+paid",
    "total": r"итого|всего|grand\s+total|total",
}
_AMOUNT_LABEL = re.compile(
    r"\b(?:" + "|".join(f"(?P<{role}>{pattern})" for role, pattern in _AMOUNT_ROLES.items())
    + r")[ \t]*[:=–—-]?[ \t]*\Z", re.I,
)


def extract(text: str, *, fields=None) -> list[dict]:
    """Return matches in text order, with half-open Python string offsets."""
    if fields == PARTY_FIELDS and not _PARTY_HINT.search(text):
        return []
    matches = {}
    contract_spans = set()
    for field, pattern in _PATTERNS:
        if fields is not None and field not in fields:
            continue
        for match in pattern.finditer(text):
            start, end = match.span("value")
            raw = text[start:end]
            if field in {"bank", "address", "contract_term", "contract_subject", "payment_term",
                         "document_status", "parties"}:
                raw = _INLINE_LABEL.split(raw, maxsplit=1)[0].rstrip(" \t,")
                if end - start == 240 and text[end:end + 1] not in {"", "\r", "\n", ";"}:
                    if len(raw) >= 239:
                        continue
                end = start + len(raw)
                start += len(raw) - len(raw.lstrip())
                raw = raw.lstrip()
            if field == "contract_numbers":
                contract_spans.add((start, end))
            if field == "document_numbers" and (start, end) in contract_spans:
                continue
            value = _normalize(field, raw)
            if value:
                item = {
                    "field": field, "value": value, "raw": raw, "start": start, "end": end,
                }
                currency = match.groupdict().get("currency")
                if currency:
                    item["currency"] = _normalize("currency", currency)
                if field == "amounts":
                    label = _AMOUNT_LABEL.search(text, max(0, start - 80), start)
                    if label:
                        item["role"] = label.lastgroup
                if field == "parties":
                    item["role"] = match["role"].casefold()
                matches[start, end, field] = item
    return [matches[key] for key in sorted(matches)]
