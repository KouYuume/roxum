"""Read integration package limits from the compatibility manifest."""


def unpacked_size_limit(integration):
    limit = integration.get("max_unpacked_bytes")
    if type(limit) is not int or limit <= 0:
        raise ValueError(f"{integration['name']}: max_unpacked_bytes must be a positive integer")
    return limit
