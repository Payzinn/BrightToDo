def pluralize_ru(count: int, one: str, few: str, many: str) -> str:
    value = abs(count) % 100
    if 11 <= value <= 14:
        return many
    value %= 10
    if value == 1:
        return one
    if 2 <= value <= 4:
        return few
    return many
