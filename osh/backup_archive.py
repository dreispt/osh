"""Write Odoo-format backup archives."""

import json
import zipfile
from pathlib import Path


def write_odoo_zip(output, dump_sql, *, manifest=None, filestore=None):
    """Write an Odoo ZIP to a caller-owned staging path.

    *dump_sql* is a plain SQL file. The optional *manifest* is a dict and
    *filestore* is the root directory of the attachment files.
    """
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        if manifest is not None:
            archive.writestr("manifest.json", json.dumps(manifest, indent=4))
        if filestore is not None:
            root = Path(filestore)
            for path in root.rglob("*"):
                if path.is_file():
                    archive.write(
                        path, "filestore/" + path.relative_to(root).as_posix()
                    )
        archive.write(dump_sql, "dump.sql")
