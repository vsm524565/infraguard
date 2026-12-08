"""Operating system families used by the onboarding API."""

OS_FAMILIES = ('ubuntu', 'debian', 'almalinux')
_LEGACY_OS = {'ubuntu-26.04': 'ubuntu', 'debian-13': 'debian',
              'almalinux-10.2': 'almalinux'}


def os_family(value):
    """Read historical API and storage values without exposing them as choices."""
    if not isinstance(value, str):
        return None
    return value if value in OS_FAMILIES else _LEGACY_OS.get(value)
