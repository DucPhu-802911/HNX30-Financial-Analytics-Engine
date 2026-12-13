"""Keep generated pytest scratch trees out of repository test collection."""

# These contain temporary fixture files, not repository tests. Windows may deny
# other users access to pytest-created directories, so exclude before traversal.
collect_ignore_glob = ["pytest-*"]
