"""Canonical bundle alias for the actual legacy ai_media directory."""
def ai_directory(root):
    legacy=root/"ai_media"
    bundle=root/"ai-media"
    if legacy.is_symlink() or bundle.is_symlink():raise ValueError("Symlink AI media root forbidden")
    if legacy.exists() and bundle.exists():raise ValueError("Ambiguous AI media roots")
    path=legacy if legacy.exists() else bundle
    if path.exists() and not path.is_dir():raise ValueError("Invalid AI media root")
    return path
