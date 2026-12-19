"""Shared integration package inputs and size limits."""


def package_files(package_root):
    return sorted(
        path
        for path in package_root.parent.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    )


def unpacked_size_limit(integration):
    limit = integration.get("max_unpacked_bytes")
    if type(limit) is not int or limit <= 0:
        raise ValueError(f"{integration['name']}: max_unpacked_bytes must be a positive integer")
    return limit
