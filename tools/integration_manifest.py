"""Shared integration package inputs and size limits."""


VERSION_NUMBER = r"(?:0|[1-9][0-9]*)"
VERSION_CORE = rf"({VERSION_NUMBER})\.({VERSION_NUMBER})\.({VERSION_NUMBER})"
# A numeric prerelease identifier has no leading zero. Other identifiers
# must contain at least one letter or hyphen.
PRERELEASE_ID = rf"(?:{VERSION_NUMBER}|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
PRERELEASE_SUFFIX = rf"-{PRERELEASE_ID}(?:\.{PRERELEASE_ID})*"


def package_files(package_root):
    return sorted(
        path
        for path in package_root.parent.rglob("*")
        if path.is_file() and not any(part == "__pycache__" or part.endswith(".md")
                                      for part in path.relative_to(package_root.parent).parts)
    )


def unpacked_size_limit(integration):
    limit = integration.get("max_unpacked_bytes")
    if type(limit) is not int or limit <= 0:
        raise ValueError(f"{integration['name']}: max_unpacked_bytes must be a positive integer")
    return limit
