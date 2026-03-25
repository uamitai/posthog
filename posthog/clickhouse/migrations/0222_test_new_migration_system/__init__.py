# Compatibility bridge for new-style migration directory.
# This file allows the directory to be treated as a Python package
# by legacy tooling that expects importable migration modules.
# The empty operations list signals that the migration is handled
# by ch_migrate instead of the legacy infi runner.
operations = []
