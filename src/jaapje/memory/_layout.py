"""The memory root's fixed skeleton: domains, fixed topics and the registry."""

from contextlib import ExitStack
from dataclasses import dataclass

from ._storage import directory, read_file, write_atomic

DOMAINS = ("people", "books", "preferences", "notes", "habits")
ATTRIBUTE_REGISTRY = "person-attributes.md"


@dataclass(frozen=True)
class FixedTopic:
    """A topic file whose identity ignores the optional leading ``_`` pin."""

    domain: str
    name: str
    heading: str
    initially_pinned: bool

    @property
    def record(self) -> str:
        """Pin-independent topic identity, e.g. ``preferences/kranten``."""
        return f"{self.domain}/{self.name}"

    @property
    def variants(self) -> tuple[str, str]:
        """(pinned, unpinned) filenames; startup and writers reuse whichever exists."""
        return f"_{self.name}.md", f"{self.name}.md"

    @property
    def initial_filename(self) -> str:
        return self.variants[0] if self.initially_pinned else self.variants[1]

    @property
    def empty_text(self) -> str:
        return f"# {self.heading}\n"


# Preference topics start pinned: they hold only short explicit settings, and
# the user expects a stored setting to apply from the first response.
PREFERENCE_TOPICS = tuple(
    FixedTopic("preferences", name, heading, initially_pinned=True)
    for name, heading in (
        ("defaults", "Standaardinstellingen"),
        ("kranten", "Kranten"),
        ("boeken", "Boeken"),
        ("radio", "Radio"),
        ("telefoon", "Telefoon"),
        ("bediening", "Bediening"),
    )
)
HABIT_TOPICS = tuple(
    FixedTopic("habits", name, heading, initially_pinned=name in {"dagritme", "bediening"})
    for name, heading in (
        ("kranten", "Kranten"),
        ("boeken", "Boeken"),
        ("radio", "Radio"),
        ("telefoon", "Telefoon"),
        ("dagritme", "Dagritme"),
        ("bediening", "Bediening"),
    )
)
FIXED_TOPICS = PREFERENCE_TOPICS + HABIT_TOPICS
DEFAULTS_TOPIC = PREFERENCE_TOPICS[0]

STARTER_ATTRIBUTES = """# Persoonsattributen

- phone: Telefoonnummer, internationaal met + of een Nederlands nummer
  - aliases: telefoon, telefoonnummer
- birthday: Verjaardag als JJJJ-MM-DD, of MM-DD als het jaar onbekend is
  - aliases: verjaardag, geboortedatum
- relationship: Relatie tot de gebruiker, bijvoorbeeld zoon of buurman
  - aliases: relatie
- partner: Naam van de partner
  - aliases: echtgenoot, echtgenote
- last_visit: Datum van het laatste bezoek
  - aliases: laatste_bezoek
- address: Adres
  - aliases: adres
- email: E-mailadres
  - aliases: e_mail
- note: Overige informatie die nergens anders onder valt
  - aliases: notitie
"""


def create_skeleton(root_fd: int) -> list[str]:
    """Create missing domains, empty fixed topics and the starter registry.

    Idempotent; never creates records, never overwrites a file, and reuses
    whichever pin variant of a topic exists. Returns topics present as both
    variants (``domain/name``): a conflict for the administrator, never merged.
    """
    split: list[str] = []
    with ExitStack() as stack:
        domains: dict[str, int] = {}
        for domain in DOMAINS:
            descriptor = stack.enter_context(directory(root_fd, domain, create=True))
            assert descriptor is not None
            domains[domain] = descriptor
        for topic in FIXED_TOPICS:
            dir_fd = domains[topic.domain]
            present = [name for name in topic.variants if read_file(dir_fd, name) is not None]
            if not present:
                write_atomic(dir_fd, topic.initial_filename, topic.empty_text.encode())
            elif len(present) > 1:
                split.append(topic.record)
        if read_file(root_fd, ATTRIBUTE_REGISTRY) is None:
            write_atomic(root_fd, ATTRIBUTE_REGISTRY, STARTER_ATTRIBUTES.encode())
    return split
