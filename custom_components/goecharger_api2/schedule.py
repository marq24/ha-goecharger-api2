from typing import Any

from custom_components.goecharger_api2.pygoecharger_ha.const import (
    SCHEDULE_WEEKDAY_BITS,
    SCHEDULE_WEEKDAY_IN_WEEK_BITS,
)


def schedule_rule_summary(
    rules: list, index: int, lang_map: dict[str, Any], short: bool = False
) -> str | None:
    """Return a localized schedule summary (zero-based index)."""
    if not isinstance(rules, list) or not 0 <= index < len(rules):
        return None

    rule = rules[index]
    if not isinstance(rule, dict):
        return None
    weekdays = rule.get("weekdays", 0)
    if type(weekdays) is not int or not 0 <= weekdays <= 127:
        return None

    translations = lang_map["sch_rules"]
    days = [translations[day] for day, bit in SCHEDULE_WEEKDAY_BITS.items() if weekdays & bit]
    try:
        begin = rule["begin"]
        end = rule["end"]

        start_time = f"{begin[0]:02d}:{begin[1]:02d}"
        end_time = f"{end[0]:02d}:{end[1]:02d}"

    except (KeyError, IndexError, TypeError, ValueError):
        return None

    control = rule.get("control")
    if type(control) is not int or control not in (1, 2, 3, 4):
        return None

    behavior = "allow" if control in (1, 3) else "block"
    pv_surplus = control in (3, 4)

    prefix = "" if short else f"{lang_map.get(behavior, 'allow')} "
    suffix = f" ({lang_map['with_pv_plus']})" if pv_surplus and not short else ""

    return f"{prefix}{', '.join(days)}, {start_time} - {end_time}{suffix}"


def schedule_rule_attributes(
    rules: list, index: int, lang_map: dict[str, Any]
) -> dict[str, Any] | None:
    """Return the display attributes for one schedule rule (zero-based index)."""
    if not isinstance(rules, list) or not 0 <= index < len(rules):
        return None

    raw = rules[index]
    if not isinstance(raw, dict):
        return None

    rule = dict(raw)
    rule["short"] = schedule_rule_summary(rules, index, lang_map, short=True)

    mask = rule.pop("weekdays", None)
    if type(mask) is int and 0 <= mask <= 127:
        rule["days"] = [day for day, bit in SCHEDULE_WEEKDAY_BITS.items() if mask & bit]
        rule["days_in_week"] = [
            int(day) for day, bit in SCHEDULE_WEEKDAY_IN_WEEK_BITS.items() if mask & bit
        ]
    else:
        rule["days"] = []
        rule["days_in_week"] = []

    for api_field, display_field in (("begin", "start"), ("end", "end")):
        value = rule.pop(api_field, None)
        if (
            isinstance(value, (list, tuple))
            and len(value) >= 3
            and all(type(part) is int for part in value[:3])
            and 0 <= value[0] <= 23
            and 0 <= value[1] <= 59
            and 0 <= value[2] <= 59
        ):
            rule[display_field] = f"{value[0]:02d}:{value[1]:02d}:{value[2]:02d}"
        else:
            rule[display_field] = None

    control = rule.pop("control", None)
    if control in (1, 2, 3, 4):
        rule["behavior"] = "allow" if control in (1, 3) else "block"
        rule["pv_surplus"] = control in (3, 4)
    return {"index": index + 1, **rule}
