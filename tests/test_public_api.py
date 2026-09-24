import lab_storage


def test_public_api_is_exported():
    for name in ("list_external_drives", "Drive", "identify", "ensure_marker", "MarkerError",
                 "copy_tree", "move_dataset", "resolve_conflict", "cleanup_partial",
                 "find_leftovers", "Refused", "VerifyError", "ConflictError", "Cancelled",
                 "NotDurable", "SourceChanged", "SourceNotRemoved", "finish_source_removal",
                 "tree_hash", "diff_trees", "SymlinkInDataset",
                 "Catalog", "CatalogError", "JobStore", "JobBusy", "JobError"):
        assert name in lab_storage.__all__ and hasattr(lab_storage, name)
    assert lab_storage.__version__ == "0.1.0"
