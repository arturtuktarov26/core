import re
from dataclasses import dataclass

from worker_mind.consts import IS_CONFIRMATION_WORDS


LABEL = re.compile(
    r"(?<!\w)(?:(?P<street>улица|ул\.?|проспект|переулок|бульвар|шоссе)"
    r"|(?P<house>дом|д\.)|(?P<building>корпус|корп\.?|строение)"
    r"|(?P<apartment>квартира|кв\.?))(?=\s|\d)", re.I
)
NUMBER = re.compile(
    r"(?:\d+[а-яa-z]?(?:[/\-]\d+[а-яa-z]?)?|"
    r"(?:(?:ноль|один|одна|два|две|три|четыре|пять|шесть|семь|восемь|девять|"
    r"десять|одиннадцать|двенадцать|тринадцать|четырнадцать|пятнадцать|"
    r"шестнадцать|семнадцать|восемнадцать|девятнадцать|двадцать|тридцать|"
    r"сорок|пятьдесят|шестьдесят|семьдесят|восемьдесят|девяносто|сто|двести|"
    r"триста|четыреста|пятьсот|шестьсот|семьсот|восемьсот|девятьсот)\s*){1,4})"
    r"(?:\s+дробь\s+(?:\d+|один|два|три|четыре))?(?:\s+[а-я])?", re.I
)
CONFIRM_FILLERS = {"всё", "все", "совершенно", "абсолютно", "это", "так", "именно", "спасибо"}
TRIM = " ,;.!?"


def confirms_address(text: str) -> bool:
    words = set(re.findall(r"\w+", text.lower()))
    return bool(words & IS_CONFIRMATION_WORDS) and words <= IS_CONFIRMATION_WORDS | CONFIRM_FILLERS


@dataclass
class Address:
    prefix: str
    fields: dict[str, str]

    @classmethod
    def parse(cls, text: str) -> "Address | None":
        labels = list(LABEL.finditer(text))
        prefix = text[:labels[0].start()] if labels else text
        fields = {}
        for index, match in enumerate(labels):
            end = labels[index + 1].start() if index + 1 < len(labels) else len(text)
            name = match.lastgroup
            if name in fields:
                return None
            value = text[match.end():end].strip(TRIM)
            if name == "street":
                # A trailing number in "улица Ленина 12" denotes the house.
                street = re.fullmatch(r"(.+?)\s*,?\s+(" + NUMBER.pattern + r")", value, re.I)
                if street and "house" not in fields:
                    fields["house"] = "дом " + street[2]
                    value = street[1].strip(TRIM)
                if not value or re.search(r"[,;]|\b(?:или|вместо|не)\b", value, re.I):
                    return None
            elif not NUMBER.fullmatch(value):
                return None
            fields[name] = match[0].lower() + " " + value

        prefix = prefix.strip(TRIM)
        if "street" not in fields and "house" not in fields:
            implicit = re.fullmatch(r"(.+?)\s*,?\s+(" + NUMBER.pattern + r")", prefix, re.I)
            if implicit:
                prefix = implicit[1].strip(TRIM)
                fields["house"] = "дом " + implicit[2]
        return cls(prefix, fields)

    def render(self) -> str:
        ordered = [self.prefix]
        for name in ("street", "house", "building", "apartment"):
            if name in self.fields:
                ordered.append(self.fields[name])
        return ", ".join(filter(None, ordered))


def correct_address(original: str, answer: str) -> str | None:
    correction = re.sub(
        r"^(?:(?:да|нет|только|но|ещё|еще|неверно|неправильно|не правильно|и)\b[\s,.!?]*)+",
        "", answer, flags=re.I,
    )
    correction = re.sub(r",?\s+остальное (?:верно|правильно)[.!?]*$", "", correction, flags=re.I)
    update = Address.parse(correction)
    if not update or not update.fields:
        return None
    if update.prefix:
        # Only accept a standalone replacement with an explicit street and house.
        if "house" in update.fields and ("," in update.prefix or "street" in update.fields) and not re.search(
            r"\b(?:или|вместо|не|но|только|дом|квартира)\b", update.prefix, re.I
        ):
            return update.render()
        return None

    address = Address.parse(original)
    if not address:
        return None
    if "street" in update.fields and "street" not in address.fields:
        if "house" in address.fields and address.prefix.count(",") == 1:
            address.prefix = address.prefix.split(",")[0]
        else:
            return None
    if "house" in update.fields and "house" not in address.fields and "street" not in address.fields:
        return None
    if "street" in update.fields and "house" in update.fields:
        address.fields.clear()
    address.fields.update(update.fields)
    return address.render()
