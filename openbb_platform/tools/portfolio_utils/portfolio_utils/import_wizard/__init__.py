"""Document import wizard (#1488): evidence store, validators, importers, service.

Flow (owner's intake process): choose institution / document type / owner,
upload into a private inbox, validate (quarantine anything unsafe), hash and
detect exact duplicates, extract deterministically, preview side by side with
the source, then accept (one transaction + immutable receipt + content-addressed
original) or reject.

Privacy: raw bytes are read only by :mod:`validate` and :mod:`importers`.
Logs carry ids, states, counts and sha256 hashes, never row contents,
account numbers or amounts.
"""

IMPORTER_VERSION = "1.0.0"
