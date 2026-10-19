"""Person-attribute registry (``person-attributes.md``): its canonical names.

Only unindented ``- name: beschrijving`` bullets are names; indented alias
bullets and rejected (``xxx``) lines are not.
"""

from ._layout import ATTRIBUTE_REGISTRY
from ._markdown import top_level_keys
from ._storage import StorageError, read_file


def attribute_names(root_fd: int | None) -> list[str] | None:
    """Registered canonical names in file order; None when the registry is
    unreadable (unsafe, oversized or not UTF-8), [] when it is absent."""
    if root_fd is None:
        return []
    try:
        data = read_file(root_fd, ATTRIBUTE_REGISTRY)
        return [] if data is None else top_level_keys(data.decode("utf-8"))
    except StorageError, UnicodeDecodeError:
        return None
